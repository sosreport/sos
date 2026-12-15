# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos_tests import StageOneReportTest

# another path to the root of the host, so that what is there to collect is
# what a report without a sysroot would find
SYSROOT = '/proc/self/root'


class SysrootOptionTest(StageOneReportTest):
    """Ensure that a sysroot given on the command line is the one that the
    report is collected from

    :avocado: tags=stageone
    """

    sos_cmd = f"--sysroot {SYSROOT} -o release"

    def test_sysroot_is_the_one_given(self):
        report = self.manifest['components']['report']
        self.assertEqual(report['sysroot'], SYSROOT)

    def test_collected_from_sysroot(self):
        self.assertFileCollected('/etc/os-release')
