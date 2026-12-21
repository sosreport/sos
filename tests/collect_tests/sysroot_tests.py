# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from importlib.util import find_spec

from sos_tests import StageOneOutputTest


class CollectWithSysrootTest(StageOneOutputTest):
    """Ensure that passing --sysroot to sos collect does not load the local
    policy against that sysroot, as --sysroot is a report option forwarded to
    nodes.

    :avocado: tags=stageone
    """

    _exception_expected = find_spec('pexpect') is None
    sos_cmd = 'collect --list-options --sysroot /nonexistent/gibson-sysroot'

    def test_collect_starts_with_sysroot(self):
        output = self.cmd_output.stdout + self.cmd_output.stderr
        if 'The collect command is unavailable' in output:
            self.cancel('collect cannot be run on this installation')
        self.assertEqual(self.cmd_output.exit_status, 0)
        self.assertNotIn('Could not obtain installed package list', output)
        self.assertIn('The following cluster options are available:',
                      self.cmd_output.stdout)
