# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import io
import os
import re
import tarfile

from sos_tests import StageTwoReportTest

ARCHIVE = 'sosreport-cleanertest-2021-08-03-qpkxdid'
# a name under a subdomain only another name reveals, written bare: the
# second pass finds it, and leaves it as written
LOOKUPS = 'cereal.corp.ellingson.com up\nrazor.corp.ellingson down\n'


class IncompleteCleanTest(StageTwoReportTest):
    """Clean a copy of the test archive that holds a name the first pass
    cannot know, a known limit: the run must say the obfuscation is
    INCOMPLETE, name the log that lists the file, and exit 3.

    :avocado: tags=stagetwo
    """

    sos_cmd = '--domains ellingson.com'
    sos_component = 'clean'
    _exception_expected = True

    def pre_sos_setup(self):
        self.setup_isolated_map_file()
        # out of the tmpdir's top, where the cleaned archive is looked for
        that_place = os.path.join(self.tmpdir, 'given')
        os.mkdir(that_place)
        crafted = os.path.join(that_place, f"{ARCHIVE}.tar.xz")
        with tarfile.open(f"tests/test_data/{ARCHIVE}.tar.xz") as src, \
                tarfile.open(crafted, 'w:xz') as dst:
            for member in src:
                dst.addfile(member, src.extractfile(member)
                            if member.isfile() else None)
            data = LOOKUPS.encode()
            info = tarfile.TarInfo(f"{ARCHIVE}/var/log/lookups.log")
            info.size = len(data)
            dst.addfile(info, io.BytesIO(data))
        self.sos_cmd += f" {crafted}"

    def test_exit_status_is_incomplete(self):
        self.assertEqual(self.cmd_output.exit_status, 3)

    def test_obfuscation_said_incomplete(self):
        self.assertOutputContains(
            'Obfuscated 1 report; the obfuscation is INCOMPLETE')

    def test_log_named_lists_the_file(self):
        named = re.search(r'See (/\S+-obfuscation\.log) for details',
                          self.cmd_output.stdout)
        self.assertIsNotNone(named, self.cmd_output.stdout)
        self.assertFileExists(named.group(1))
        with open(named.group(1), encoding='utf-8') as log:
            self.assertIn("incomplete obfuscation in 'var/log/lookups.log'",
                          log.read())

    def test_cleaned_archive_written(self):
        self.assertTrue(self.archive and os.path.exists(self.archive))
        self.assertFileCollected('var/log/lookups.log')
