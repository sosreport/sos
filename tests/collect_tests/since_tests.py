# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos_tests import StageTwoReportTest


class CollectSinceBadConfigTest(StageTwoReportTest):
    """Ensure that a --since value from sos.conf that is not valid stops sos
    collect at startup, before it connects to any node

    :avocado: tags=stagetwo
    """

    sos_component = 'collect'
    _exception_expected = True
    files = [('since_tests_bad_sos.conf', '/etc/sos/sos.conf')]
    sos_cmd = '--list-options'

    def test_bad_since_from_config_reported(self):
        self.assertOutputContains('since value from sos.conf or a preset')

    def test_nonzero_return_code(self):
        self.assertNotEqual(self.cmd_output.exit_status, 0)

    def test_archive_created(self):
        # replaces the inherited check, and like it must be defined last so
        # that tearDown restores sos.conf
        self.end_of_test_case = True
        self.assertFalse(self.archive)
