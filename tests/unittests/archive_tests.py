# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
import lzma
import unittest
import os
import tarfile
import tempfile
import shutil
from unittest import mock

from sos.archive import TarFileArchive
from sos.cleaner.archives.members import Meta, MemberLedger
from sos.utilities import tail, BlockXZFile
from sos.policies import Policy


class TarFileArchiveTest(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        enc = {'encrypt': False}
        self.tf = TarFileArchive('test', self.tmpdir, Policy(), 1, enc, '/')

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def check_for_file(self, filename):
        with tarfile.open(os.path.join(self.tmpdir, 'test.tar.xz')) as rtf:
            rtf.getmember(filename)

    def test_create(self):
        self.tf.finalize('auto')
        self.assertTrue(os.path.exists(os.path.join(self.tmpdir,
                                                    'test.tar.xz')))

    def test_add_file(self):
        self.tf.add_file('tests/unittests/ziptest')
        self.tf.finalize('auto')

        self.check_for_file('test/tests/unittests/ziptest')

    def test_add_file_that_cannot_be_copied(self):
        # logged and passed over, as a report's collections are; with
        # strict, raised
        missing = os.path.join(self.tmpdir, 'not-there')
        self.tf.add_file(missing, dest='kept')
        with self.assertRaises(FileNotFoundError):
            self.tf.add_file(missing, dest='kept', strict=True)

    def test_add_node_dev_null(self):
        st = os.lstat('/dev/null')
        dev_maj = os.major(st.st_rdev)
        dev_min = os.minor(st.st_rdev)
        self.tf.add_node('/dev/null', st.st_mode, os.makedev(dev_maj, dev_min))

    # when the string comes from tail() output
    def test_add_string_from_file(self):
        self.copy_strings = []
        with tempfile.NamedTemporaryFile(dir=self.tmpdir, delete=False) \
             as testfile:
            testfile.write(b"*" * 1000)
            testfile.flush()

        self.copy_strings.append((tail(testfile.name, 100), 'string_test.txt'))
        self.tf.add_string(self.copy_strings[0][0], 'tests/string_test.txt')
        self.tf.finalize('auto')

# Since commit 179d9bb add_file does not support recursive directory
# addition. Disable this test for now.
#    def test_add_dir(self):
#        self.tf.add_file('tests/')
#        self.tf.close()
#
#        self.check_for_file('test/tests/ziptest')

    def test_add_renamed(self):
        self.tf.add_file('tests/unittests/ziptest',
                         dest='tests/unittests/ziptest_renamed')
        self.tf.finalize('auto')

        self.check_for_file('test/tests/unittests/ziptest_renamed')

# Since commit 179d9bb add_file does not support recursive directory
# addition. Disable this test for now.
#    def test_add_renamed_dir(self):
#        self.tf.add_file('tests/', 'tests_renamed/')
#        self.tf.close()
#
#        self.check_for_file('test/tests_renamed/ziptest')

    def test_add_string(self):
        self.tf.add_string('this is content', 'tests/string_test.txt')
        self.tf.finalize('auto')

        self.check_for_file('test/tests/string_test.txt')

    def test_get_file(self):
        self.tf.add_string('this is my content', 'tests/string_test.txt')

        afp = self.tf.open_file('tests/string_test.txt')
        self.assertEqual('this is my content', afp.read())

    def test_rewrite_file(self):
        """Test that re-writing a file with add_string() modifies the content.
        """
        self.tf.add_string('this is my content', 'tests/string_test.txt')
        self.tf.add_string('this is my new content', 'tests/string_test.txt')

        afp = self.tf.open_file('tests/string_test.txt')
        self.assertEqual('this is my new content', afp.read())

    def test_make_link(self):
        self.tf.add_file('tests/ziptest')
        self.tf.add_link('tests/ziptest', 'link_name')

        self.tf.finalize('auto')
        self.check_for_file('test/link_name')

    def test_compress(self):
        self.tf.finalize("auto")

    def _xz_blocks(self, path):
        """How many blocks the one xz stream at ``path`` has"""
        with open(path, 'rb') as packed:
            data = packed.read()
        stream = lzma.LZMADecompressor()
        stream.decompress(data)
        self.assertTrue(stream.eof)
        self.assertEqual(stream.unused_data, b'')
        size = (int.from_bytes(data[-8:-4], 'little') + 1) * 4
        return BlockXZFile._read_number(data[-12 - size:-12], 1)[0]

    def test_xz_is_one_block_below_the_block_size(self):
        self.tf.add_file('tests/unittests/ziptest')
        self.tf.finalize('auto')
        self.check_for_file('test/tests/unittests/ziptest')
        self.assertEqual(
            self._xz_blocks(os.path.join(self.tmpdir, 'test.tar.xz')), 1)

    def test_xz_in_blocks_is_read_as_any_archive(self):
        self.tf.add_file('tests/unittests/ziptest')
        with mock.patch('sos.archive.BlockXZFile.BLOCK', 1024):
            self.tf.finalize('auto')
        self.check_for_file('test/tests/unittests/ziptest')
        self.assertGreater(
            self._xz_blocks(os.path.join(self.tmpdir, 'test.tar.xz')), 1)
        with tarfile.open(os.path.join(self.tmpdir, 'test.tar.xz'),
                          mode='r|xz') as rtf:
            self.assertIn('test/tests/unittests/ziptest', rtf.getnames())

    def test_xz_is_compressed_on_the_threads_of_the_archive(self):
        enc = {'encrypt': False}
        for threads, used in ((4, 4), (1, 1), (None, 1)):
            workdir = tempfile.mkdtemp(dir=self.tmpdir)
            archive = TarFileArchive('gibson', workdir, Policy(), threads,
                                     enc, '/')
            self.assertEqual(archive.xz_threads, used)
            archive.add_string('hack the planet', 'motd')
            with mock.patch('sos.archive.BlockXZFile',
                            wraps=BlockXZFile) as packed:
                archive.finalize('xz')
            packed.assert_called_once_with(
                os.path.join(workdir, 'gibson.tar.xz'), used, preset=3)
        # and on as many as whoever finalizes it says
        self.tf.xz_threads = 7
        with mock.patch('sos.archive.BlockXZFile',
                        wraps=BlockXZFile) as packed:
            self.tf.finalize('auto')
        self.assertEqual(packed.call_args[0][1], 7)

    def test_gzip_and_plain_archives_are_written_by_tarfile(self):
        enc = {'encrypt': False}
        for method, suffix in (('gzip', '.tar.gz'), ('none', '.tar')):
            workdir = tempfile.mkdtemp(dir=self.tmpdir)
            archive = TarFileArchive('gibson', workdir, Policy(), 4, enc,
                                     '/')
            archive.add_file('tests/unittests/ziptest')
            with mock.patch('sos.archive.BlockXZFile') as packed:
                archive.finalize(method)
            packed.assert_not_called()
            with tarfile.open(os.path.join(workdir,
                                           f"gibson{suffix}")) as rtf:
                rtf.getmember('gibson/tests/unittests/ziptest')


class CleanedTarFileArchiveTest(unittest.TestCase):
    """An archive sos clean obfuscated is written with what each member
    came with: from the file of this host it was collected from, under
    the name it had, or, for what another host collected, from the
    cleaner's ledger."""

    WHEN = 1_000_000_000

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir)

    def _archive(self, ledger):
        archive = TarFileArchive('gibson', self.tmpdir, Policy(), 1,
                                 {'encrypt': False}, '/')
        ledger.obfuscate = lambda name: name
        archive.ledger = ledger
        return archive

    @staticmethod
    def _members(tarball):
        with tarfile.open(tarball) as tar:
            return {member.name: member for member in tar.getmembers()}

    def test_a_renamed_member_is_given_what_its_host_file_has(self):
        host = os.path.join(self.tmpdir, 'host')
        os.makedirs(host)
        collected = os.path.join(host, 'crash-override.conf')
        with open(collected, 'w', encoding='utf-8') as f:
            f.write('hack the planet\n')
        os.chmod(collected, 0o604)
        os.utime(collected, (self.WHEN, self.WHEN))
        ledger = MemberLedger()
        archive = self._archive(ledger)
        archive.add_file(collected)
        # the copy as cleaning leaves it: renamed, and changed
        copy = archive.dest_path(collected)
        renamed = os.path.join(os.path.dirname(copy), 'host0.conf')
        os.rename(copy, renamed)
        os.chmod(renamed, 0o600)
        os.utime(renamed, (1, 1))
        ledger.note_rename(host.lstrip('/'), 'host0.conf',
                           'crash-override.conf')
        members = self._members(archive.finalize('gzip'))
        member = members[f"gibson{host}/host0.conf"]
        self.assertEqual((member.mode, member.mtime), (0o604, self.WHEN))

    def test_what_another_host_collected_is_given_what_the_ledger_has(self):
        ledger = MemberLedger()
        root = Meta(0o750, 0, 0, 'root', 'root', self.WHEN, {}, True)
        ledger.members[''] = root
        ledger.members['sos_logs'] = root
        ledger.members['sos_logs/sos.log'] = Meta(
            0o600, 0, 0, 'root', 'root', self.WHEN,
            {'RHT.security.selinux': 'system_u:object_r:var_log_t:s0'}, False)
        ledger.members['sosreport-zerocool.tar.xz'] = Meta(
            0o640, 1001, 1001, 'dade', 'dade', self.WHEN, {}, False)
        ledger.note_rename('', 'sosreport-host0.tar.xz',
                           'sosreport-zerocool.tar.xz')
        archive = self._archive(ledger)
        archive.stat_host = False
        archive.add_string('collected\n', 'sos_logs/sos.log')
        archive.add_string('packed\n', 'sosreport-host0.tar.xz')
        archive.add_string('new\n', 'checksums/sosreport-host0.tar.xz.md5')
        members = self._members(archive.finalize('gzip'))
        top = members['gibson']
        self.assertEqual((top.mode, top.uid, top.uname, top.mtime),
                         (0o750, 0, 'root', self.WHEN))
        log = members['gibson/sos_logs/sos.log']
        self.assertEqual((log.mode, log.uid, log.mtime),
                         (0o600, 0, self.WHEN))
        self.assertEqual(log.pax_headers['RHT.security.selinux'],
                         'system_u:object_r:var_log_t:s0')
        node = members['gibson/sosreport-host0.tar.xz']
        # a person's name no map knows: by the id alone
        self.assertEqual((node.mode, node.uid, node.uname, node.mtime),
                         (0o640, 1001, '', self.WHEN))
        # what the cleaner added keeps what it has
        self.assertNotEqual(
            members['gibson/checksums/sosreport-host0.tar.xz.md5'].mtime,
            self.WHEN)

    def test_a_packed_directory_is_written_as_the_cleaner_writes(self):
        archive = TarFileArchive('gibson', self.tmpdir, Policy(), 1,
                                 {'encrypt': False}, '/')
        archive.add_string('x\n', 'var/log/host0/messages')
        archive.add_string('y\n', 'proc/fs/a')
        ledger = MemberLedger()
        ledger.note_rename('var/log', 'host0', 'zerocool')
        ledger.obfuscate = lambda name: 'obfuscateduser0'
        # the directory by the name cleaning gave it, recorded by the one
        # it was collected from, which the manifest's cleaning translates
        self.assertEqual(archive.tar_subdirs(
            ['/var/log/zerocool', '/proc/fs/', '/etc/none'], ledger=ledger),
            ['/var/log/zerocool', '/proc/fs/'])
        root = archive.get_archive_path()
        self.assertFalse(os.path.exists(os.path.join(root, 'var/log/host0')))
        members = self._members(os.path.join(root, 'var/log/host0.tar'))
        self.assertEqual(sorted(members), ['host0', 'host0/messages'])
        self.assertEqual({(member.uname, member.gname)
                          for member in members.values()},
                         {('obfuscateduser0', 'obfuscateduser0')})
        # without sos clean, as it was
        archive.add_string('z\n', 'etc/sos/a')
        self.assertEqual(archive.tar_subdirs(['/etc/sos/']), ['/etc/sos/'])
        members = self._members(os.path.join(root, 'etc/sos.tar'))
        self.assertNotIn('obfuscateduser0', members['sos/a'].uname)


if __name__ == "__main__":
    unittest.main()

# vim: set et ts=4 sw=4 :
