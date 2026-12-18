# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos_tests import StageTwoReportTest

CONF_DIR = "/var/snap/canonical-rbac/current/conf"
CRBS = f"{CONF_DIR}/crbs.py"
UWSGI = f"{CONF_DIR}/uwsgi.ini"
ACCESS_LOG = "/var/snap/canonical-rbac/current/nginx/access_log"


class CanonicalRBACTest(StageTwoReportTest):
    """Ensure the canonical-rbac configuration and nginx access log are
    collected, and that secrets in the configuration are obfuscated

    :avocado: tags=stagetwo
    """

    files = [
        ("crbs.py", CRBS),
        ("uwsgi.ini", UWSGI),
        ("access_log", ACCESS_LOG),
    ]
    ubuntu_only = True
    sos_cmd = "-o canonical_rbac"

    def test_plugin_ran(self):
        self.assertPluginIncluded("canonical_rbac")

    def test_files_collected(self):
        self.assertFileCollected(CRBS)
        self.assertFileCollected(UWSGI)
        self.assertFileCollected(ACCESS_LOG)

    def test_crbs_scrubbed(self):
        for secret in (
            "DBPASSWORDVALUE",
            "SECRETKEYVALUE",
            "CANDIDPRIVATEKEYVALUE",
        ):
            self.assertFileNotHasContent(CRBS, secret)
        self.assertFileHasContent(CRBS, r"rbac:\*\*\*\*\*\*\*\*@localhost")
        self.assertFileHasContent(CRBS, r"SECRET_KEY = \*\*\*\*\*\*\*\*")
        self.assertFileHasContent(
            CRBS, r"CANDID_PRIVATE_KEY = \*\*\*\*\*\*\*\*")

    def test_crbs_non_secrets_kept(self):
        self.assertFileHasContent(CRBS, "CRBS_LOG_LEVEL")

    def test_uwsgi_non_secrets_kept(self):
        self.assertFileHasContent(UWSGI, "processes")
