# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos_tests import StageTwoReportTest

CONFIG = "/var/snap/candid/current/config.yaml"
ACCESS_LOG = "/var/snap/candid/common/logs/candid.access.log"
ADMIN_KEYS = "/var/snap/candid/current/admin.keys"


class CandidTest(StageTwoReportTest):
    """Ensure the candid configuration and access log are collected, that
    secrets are obfuscated, and that key files are never collected

    :avocado: tags=stagetwo
    """

    files = [
        ("config.yaml", CONFIG),
        ("candid.access.log", ACCESS_LOG),
        ("admin.keys", ADMIN_KEYS),
    ]
    ubuntu_only = True
    sos_cmd = "-o candid"

    def test_plugin_ran(self):
        self.assertPluginIncluded("candid")

    def test_files_collected(self):
        self.assertFileCollected(CONFIG)
        self.assertFileCollected(ACCESS_LOG)

    def test_key_file_not_collected(self):
        self.assertFileNotCollected(ADMIN_KEYS)

    def test_config_scrubbed(self):
        for secret in (
            "ADMINPASSWORDVALUE",
            "PRIVATEKEYVALUE",
            "DBCONNSTRINGSECRET",
            "URLPASSWORDVALUE",
        ):
            self.assertFileNotHasContent(CONFIG, secret)
        self.assertFileHasContent(CONFIG, r"private-key: \*\*\*\*\*\*\*\*")
        self.assertFileHasContent(CONFIG, r"password: \*\*\*\*\*\*\*\*")
        self.assertFileHasContent(CONFIG, r"candid:\*\*\*\*\*\*\*\*@localhost")

    def test_config_non_secrets_kept(self):
        self.assertFileHasContent(CONFIG, "PUBLICKEYVALUE")
        self.assertFileHasContent(CONFIG, "listen-address")

    def test_access_log_tokens_scrubbed(self):
        self.assertFileNotHasContent(ACCESS_LOG, "TOKENSECRETVALUE")
        self.assertFileNotHasContent(ACCESS_LOG, "CAVEATSECRETVALUE")
        self.assertFileHasContent(ACCESS_LOG, r"token64=\*\*\*\*\*\*\*\*")
        self.assertFileHasContent(ACCESS_LOG, r"caveat64=\*\*\*\*\*\*\*\*")

    def test_access_log_context_kept(self):
        self.assertFileHasContent(ACCESS_LOG, "POST /discharge")
        self.assertFileHasContent(ACCESS_LOG, "wait-token")
