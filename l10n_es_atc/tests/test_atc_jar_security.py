# Copyright 2026 Tecnativa - Carlos Lopez
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html).

import hashlib
import io
import zipfile
from unittest import mock

from odoo_test_helper import FakeModelLoader

from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged

from odoo.addons.base.tests.common import BaseCommon
from odoo.addons.l10n_es_atc.models import l10n_es_atc_report
from odoo.addons.l10n_es_atc.models.l10n_es_atc_report import ATC_JAR_URL

TEST_MODEL_NAME = "l10n.es.atc.test.report"
TEST_AEAT_NUMBER = "999"
JAR_FILENAME = "test-atc.jar"


def _zip_with_jar(content, name=JAR_FILENAME):
    """Build an in-memory ZIP holding a file whose name ends with ``name``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zip_file:
        zip_file.writestr(f"grecasa/dist/{name}", content)
    return buf.getvalue()


def _fake_get_response(content):
    response = mock.Mock()
    response.content = _zip_with_jar(content)
    response.raise_for_status.return_value = None
    return response


@tagged("post_install", "-at_install")
class TestAtcJarSecurity(BaseCommon):
    """Guard the JAR execution flow against planted JARs and shell injection.

    The hardened logic lives in the abstract model ``l10n.es.atc.report``, so
    it is exercised here through a test-only concrete model, covering every
    report that inherits the base.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.loader = FakeModelLoader(cls.env, cls.__module__)
        cls.loader.backup_registry()
        from .models import L10nEsAtcTestReport

        cls.loader.update_registry((L10nEsAtcTestReport,))
        ATC_JAR_URL[TEST_AEAT_NUMBER] = "http://atc.example/test.zip"
        cls.model = cls.env[TEST_MODEL_NAME]
        cls.Param = cls.env["ir.config_parameter"].sudo()
        cls.Attachment = cls.env["ir.attachment"].sudo()
        cls.param_key = cls.model._atc_jar_sha256_param_key(JAR_FILENAME)
        cls.employee = new_test_user(
            cls.env, login="atc_jar_employee", groups="base.group_user"
        )

    @classmethod
    def tearDownClass(cls):
        ATC_JAR_URL.pop(TEST_AEAT_NUMBER, None)
        cls.loader.restore_registry()
        super().tearDownClass()

    def _plant_jar(self, raw):
        """Simulate a user-planted ``ir.attachment`` with the expected name."""
        return self.Attachment.create(
            {
                "name": JAR_FILENAME,
                "raw": raw,
                "res_model": self.model._name,
                "res_id": 0,
            }
        )

    def test_jar_cache_lifecycle(self):
        """Exercise the whole hash-verified JAR cache flow end to end.

        1. With no trusted hash and a planted JAR present, the module forces a
           fresh download from the official URL and stores its SHA-256.
        2. A newer planted JAR cannot displace the hash-verified cached one,
           and no re-download happens.
        3. If the cached JAR is tampered with, it no longer matches its hash
           and is re-downloaded.
        """
        official = b"OFFICIAL-JAR-BYTES"
        # 1. No trusted hash yet: a planted JAR must be ignored and a fresh
        # copy downloaded, recording its hash.
        self._plant_jar(b"MALICIOUS-JAR-BYTES")
        self.assertFalse(self.Param.get_param(self.param_key))
        with mock.patch.object(
            l10n_es_atc_report.requests,
            "get",
            return_value=_fake_get_response(official),
        ) as mock_get, mock.patch.object(l10n_es_atc_report.requests, "head"):
            first = self.model._get_or_download_atc_jar(JAR_FILENAME)
        mock_get.assert_called_once()
        self.assertEqual(first.raw, official)
        self.assertEqual(
            self.Param.get_param(self.param_key),
            hashlib.sha256(official).hexdigest(),
        )

        # 2. A newer planted JAR must not displace the trusted cached one,
        # and HEAD reporting no newer version must avoid any re-download.
        planted = self._plant_jar(b"MALICIOUS-JAR-BYTES")
        self.assertGreater(planted.id, first.id)
        head_response = mock.Mock()
        head_response.raise_for_status.return_value = None
        head_response.headers = {}
        with mock.patch.object(
            l10n_es_atc_report.requests, "get"
        ) as mock_get, mock.patch.object(
            l10n_es_atc_report.requests, "head", return_value=head_response
        ):
            reused = self.model._get_or_download_atc_jar(JAR_FILENAME)
        mock_get.assert_not_called()
        self.assertEqual(reused.id, first.id)
        self.assertEqual(reused.raw, official)

        # 3. Tampering with the cached content breaks the hash match and must
        # force a re-download.
        first.write({"raw": b"TAMPERED-BYTES"})
        with mock.patch.object(
            l10n_es_atc_report.requests,
            "get",
            return_value=_fake_get_response(official),
        ) as mock_get, mock.patch.object(l10n_es_atc_report.requests, "head"):
            redownloaded = self.model._get_or_download_atc_jar(JAR_FILENAME)
        mock_get.assert_called_once()
        self.assertEqual(redownloaded.raw, official)

    def test_make_cmd_does_not_allow_shell_injection(self):
        """``java_parameters`` cannot inject extra commands (no shell is used)."""
        self.Param.set_param(
            "l10n_es_atc.java_parameters", "-Xmx64M; touch /tmp/atc_pwn"
        )
        record = self.model.new({})
        dir_paths = record._atc_make_tmp_dir("modelo999")
        fake_jar = mock.Mock()
        fake_jar._full_path.return_value = "/data/filestore/test-atc.jar"
        fake_jar.store_fname = "ab/abcdef"
        with mock.patch.object(
            type(record), "_get_or_download_atc_jar", return_value=fake_jar
        ):
            cmd = record._atc_make_cmd(
                dir_paths, "modelo999", JAR_FILENAME, "org.grecasa.Main"
            )
        self.assertIsInstance(cmd, list)
        self.assertEqual(cmd[0], "java")
        # The injected payload is split into separate, harmless tokens.
        self.assertIn("-Xmx64M;", cmd)
        self.assertIn("touch", cmd)
        self.assertIn("/tmp/atc_pwn", cmd)
        # No single argument carries the whole shell string.
        self.assertNotIn("-Xmx64M; touch /tmp/atc_pwn", cmd)

    def _pick_jar_offline(self, user):
        """Select the JAR as ``user`` with the network disabled.

        If nothing trusted is found the download fails, which is the safe
        outcome; return an empty recordset so the planted attachment can be
        compared against it.
        """
        report = self.env[TEST_MODEL_NAME].with_user(user)
        with mock.patch.object(l10n_es_atc_report, "requests") as requests:
            requests.head.side_effect = Exception("network disabled in test")
            requests.get.side_effect = Exception("network disabled in test")
            try:
                return report._get_or_download_atc_jar(JAR_FILENAME)
            except UserError:
                return self.env["ir.attachment"]

    def test_public_attachment_of_other_user_not_used(self):
        """A public attachment planted by another user is never executed."""
        foreign = (
            self.env["ir.attachment"]
            .with_user(self.employee)
            .create({"name": JAR_FILENAME, "raw": b"not the ATC jar", "public": True})
        )
        self.assertFalse(self.Param.get_param(self.param_key))
        self.assertNotEqual(self._pick_jar_offline(self.env.user), foreign)

    def test_orphan_attachment_of_other_user_not_used_by_admin(self):
        """An orphan attachment planted by a user is not picked, even by admin."""
        foreign = (
            self.env["ir.attachment"]
            .with_user(self.employee)
            .create({"name": JAR_FILENAME, "raw": b"not the ATC jar"})
        )
        self.assertFalse(self.Param.get_param(self.param_key))
        self.assertNotEqual(
            self._pick_jar_offline(self.env.ref("base.user_admin")), foreign
        )
