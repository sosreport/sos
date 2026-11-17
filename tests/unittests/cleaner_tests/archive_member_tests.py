# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import io
import os
import shutil
import tarfile
import tempfile
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.archives import NAME_MAX
from sos.cleaner.archives.sos import SoSReportArchive
from tests.unittests.cleaner_tests.cleaner_utils import _FakeCleaner


class PackedDirTarballTests(unittest.TestCase):
    """Verify the cleaner only keeps tarballs that the manifest's
    'packed_dirs' list records as produced by the report '--pack-dir'
    option, rather than any tarball found in the archive."""

    def setUp(self):
        self.archive = SoSReportArchive(
            archive_path='tests/test_data/'
                         'sosreport-cleanertest-2021-08-03-qpkxdid.tar.xz',
            keep_binary_files=[],
            tmpdir='/tmp',
            treat_certificates='obfuscate'
        )

    def test_manifest_listed_tarball_is_kept(self):
        self.archive.packed_dirs = ['proc/fs.tar']
        self.assertTrue(self.archive.is_packed_dir_tarball('proc/fs.tar'))

    def test_unlisted_tarball_is_not_kept(self):
        # a tarball collected from the host, e.g. etc/foreman/backup.tar,
        # is not packed-dir output and must follow normal removal logic
        self.archive.packed_dirs = ['proc/fs.tar']
        self.assertFalse(
            self.archive.is_packed_dir_tarball('etc/foreman/backup.tar'))

    def test_no_packed_dirs_keeps_nothing(self):
        # archives with no manifest, or one without packed_dirs
        self.archive.packed_dirs = []
        self.assertFalse(self.archive.is_packed_dir_tarball('proc/fs.tar'))

    def test_packed_dirs_loaded_from_manifest(self):
        manifest = (
            '{"components": {"report": '
            '{"packed_dirs": ["/proc/fs", "/etc/foreman/"]}}}'
        )
        with mock.patch.object(self.archive, 'get_file_content',
                               return_value=manifest):
            self.assertEqual(self.archive._load_packed_dirs(),
                             ['proc/fs.tar', 'etc/foreman.tar'])

    def test_packed_dirs_empty_without_manifest(self):
        with mock.patch.object(self.archive, 'get_file_content',
                               return_value=''):
            self.assertEqual(self.archive._load_packed_dirs(), [])

    def test_packed_dirs_empty_for_premature_manifest(self):
        # manifests from sos versions predating --pack-dir
        with mock.patch.object(self.archive, 'get_file_content',
                               return_value='{"components": {"report": {}}}'):
            self.assertEqual(self.archive._load_packed_dirs(), [])


class NameMaxTests(unittest.TestCase):
    """Verify that obfuscated names which would exceed NAME_MAX are
    shortened without retaining the unshortened name."""

    def setUp(self):
        self.archive = SoSReportArchive(
            archive_path='tests/test_data/'
                         'sosreport-cleanertest-2021-08-03-qpkxdid.tar.xz',
            keep_binary_files=[],
            tmpdir='/tmp',
            treat_certificates='obfuscate'
        )
        self.long_name = '-'.join(['obfuscatedword0'] * 30) + '.txt'

    def test_short_name_unchanged(self):
        self.assertEqual(self.archive.fit_name_max('host0.conf'),
                         'host0.conf')

    def test_long_name_shortened(self):
        short = self.archive.fit_name_max(self.long_name)
        self.assertLessEqual(len(short.encode('utf-8')), NAME_MAX)
        self.assertTrue(self.long_name.startswith(short.rsplit('-', 1)[0]))

    def test_extension_kept(self):
        short = self.archive.fit_name_max(self.long_name)
        self.assertEqual(len(short.encode('utf-8')), NAME_MAX)
        self.assertRegex(short, r'-[0-9a-f]{12}\.txt$')

    def test_long_extension_not_kept(self):
        # e.g. command output named after a path, with '/' replaced by '.'
        name = 'ls_.etc.' + self.long_name.replace('.', '-')
        short = self.archive.fit_name_max(name)
        self.assertEqual(len(short.encode('utf-8')), NAME_MAX)
        self.assertRegex(short, r'^ls_\.etc\.obfuscatedword0.*-[0-9a-f]{12}$')

    def test_shortening_is_deterministic(self):
        self.assertEqual(self.archive.fit_name_max(self.long_name),
                         self.archive.fit_name_max(self.long_name))

    def test_shared_prefix_names_stay_distinct(self):
        self.assertNotEqual(self.archive.fit_name_max(self.long_name + '1'),
                            self.archive.fit_name_max(self.long_name + '2'))

    def test_multibyte_name_not_split(self):
        # the odd leading byte forces the cut into a multibyte character
        short = self.archive.fit_name_max('a' + 'æ' * 200)
        self.assertLessEqual(len(short.encode('utf-8')), NAME_MAX)
        self.assertNotIn('�', short)

    def test_only_long_path_components_shortened(self):
        path = f"etc/{self.long_name}/host0"
        parts = self.archive.fit_path_name_max(path, 'etc/gibson/host0')
        parts = parts.split('/')
        self.assertEqual(parts[0], 'etc')
        self.assertEqual(parts[2], 'host0')
        self.assertLessEqual(len(parts[1].encode('utf-8')), NAME_MAX)

    def test_unchanged_path_components_kept(self):
        # e.g. a dangling link target that is already too long
        path = f"missing/{'x' * 300}/{self.long_name}"
        parts = self.archive.fit_path_name_max(
            path, f"missing/{'x' * 300}/gibson").split('/')
        self.assertEqual(parts[1], 'x' * 300)
        self.assertLessEqual(len(parts[2].encode('utf-8')), NAME_MAX)

    def test_non_utf8_name(self):
        # as returned by os.listdir() for a name that is not valid UTF-8
        name = os.fsdecode(b'caf\xe9-host0')
        self.assertEqual(self.archive.fit_name_max(name), name)
        short = self.archive.fit_name_max(name + self.long_name)
        self.assertLessEqual(
            len(short.encode('utf-8', 'surrogateescape')), NAME_MAX)
        self.assertTrue(short.startswith(name))

    def test_name_max_from_filesystem(self):
        self.archive.extracted_path = '/tmp'
        for limit, expected in ((143, 143), (1024, NAME_MAX), (-1, NAME_MAX)):
            self.archive._name_max = None
            with mock.patch('os.pathconf', return_value=limit):
                short = self.archive.fit_name_max(self.long_name)
            self.assertEqual(len(short.encode('utf-8')), expected)


class _LongKeywordParser:
    """Replaces a keyword with a value long enough to exceed NAME_MAX"""

    skip_patterns = []

    def __init__(self):
        # the archive names the path it cleans on each parser's map
        self.mapping = mock.Mock(miss_context=None)

    def parse_string_for_keys(self, string_data):
        return string_data.replace('gibson', 'obfuscatedword0' * 20)


class LongNameRenameTests(unittest.TestCase):
    """Run the file, directory and symlink renaming passes of the cleaner on
    names that exceed NAME_MAX once obfuscated"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.makedirs(join(self.tmpdir, 'etc', 'gibson-dir'))
        with open(join(self.tmpdir, 'etc', 'gibson-dir', 'gibson.conf'), 'w',
                  encoding='utf-8') as cfile:
            cfile.write('hack the planet\n')
        # names that are not valid UTF-8 must not prevent obfuscation
        os.makedirs(os.path.join(os.fsencode(self.tmpdir),
                                 b'etc/caf\xe9-gibson-dir'))
        links = {
            'etc/gibson-link': 'gibson-dir/gibson.conf',
            'etc/dir-link': 'gibson-dir',
            'etc/gibson-dir/abs-link': '/etc/gibson-dir/gibson.conf',
            'etc/dangling': f"missing/{'x' * 300}",
        }
        for link, target in links.items():
            os.symlink(target, join(self.tmpdir, link))
        parser = _LongKeywordParser()
        self.archive = SoSReportArchive(
            archive_path='tests/test_data/'
                         'sosreport-cleanertest-2021-08-03-qpkxdid.tar.xz',
            keep_binary_files=[],
            tmpdir='/tmp',
            treat_certificates='obfuscate'
        )
        self.archive.extracted_path = self.tmpdir
        self.archive.parsers = [parser]
        self.cleaner = _FakeCleaner([parser])
        self._clean()

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _clean(self):
        files = [
            join(root, fname) for root, _, fnames in os.walk(self.tmpdir)
            for fname in fnames if not os.path.islink(join(root, fname))
        ]
        for fname in files:
            self.archive.obfuscate_filename(
                os.path.relpath(fname, self.tmpdir), fname)
        self.cleaner.obfuscate_directory_names(self.archive)
        self.cleaner.obfuscate_symlinks(self.archive)

    def _names(self):
        for root, dirs, files in os.walk(self.tmpdir):
            yield from (join(root, name) for name in dirs + files)

    def test_names_obfuscated_and_shortened(self):
        for path in self._names():
            name = os.path.basename(path)
            self.assertNotIn('gibson', name)
            self.assertLessEqual(
                len(name.encode('utf-8', 'surrogateescape')), NAME_MAX)

    def test_links_resolve(self):
        links = [path for path in self._names() if os.path.islink(path)]
        self.assertEqual(len(links), 4)
        for link in links:
            target = os.readlink(link)
            if target.startswith('missing/'):
                # the unchanged, already too long, component is kept as-is
                self.assertEqual(target, f"missing/{'x' * 300}")
            elif target.startswith('/'):
                self.assertTrue(os.path.exists(self.tmpdir + target))
            else:
                self.assertTrue(os.path.exists(link))


class ExtractArchiveSafetyTests(unittest.TestCase):
    """Out-of-tree symlink members must not write outside dest."""

    def _write_tar(self, members):
        with tempfile.NamedTemporaryFile(
                suffix='.tar', delete=False) as handle:
            tar_path = handle.name
        with tarfile.open(tar_path, 'w') as tf:
            for name, kind, extra in members:
                info = tarfile.TarInfo(name=name)
                if kind == 'symlink':
                    info.type = tarfile.SYMTYPE
                    info.linkname = extra
                    tf.addfile(info)
                elif kind == 'chrdev':
                    info.type = tarfile.CHRTYPE
                    info.devmajor, info.devminor = extra
                    tf.addfile(info)
                elif kind == 'dir':
                    info.type = tarfile.DIRTYPE
                    info.mode = extra
                    tf.addfile(info)
                elif kind == 'filemode':
                    info.mode = extra
                    tf.addfile(info)
                else:
                    payload = extra
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
        return tar_path

    def test_a_data_filter_that_reads_links_from_the_top_is_not_used(self):
        from sos.cleaner.archives import extract_archive

        real = getattr(tarfile, 'data_filter', None)
        if real is None:
            raise unittest.SkipTest('no extraction filters here')

        def from_the_top(member, dest_path):
            # a link's target read from the destination, as Python 3.10.12
            # on Ubuntu 22.04 reads it
            if member.issym() and not os.path.isabs(member.linkname):
                dest = os.path.realpath(dest_path)
                target = os.path.realpath(join(dest, member.linkname))
                if os.path.commonpath([target, dest]) != dest:
                    raise tarfile.LinkOutsideDestinationError(member,
                                                              target)
            return real(member, dest_path)

        tar_path = self._write_tar([
            ('sosreport-host/usr/lib', 'dir', 0o755),
            ('sosreport-host/usr/lib/os-release', 'file', b'ID=gibson\n'),
            ('sosreport-host/etc', 'dir', 0o755),
            ('sosreport-host/etc/os-release', 'symlink',
             '../usr/lib/os-release'),
        ])
        self.addCleanup(os.remove, tar_path)
        dest = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dest)
        with mock.patch.object(tarfile, 'data_filter', from_the_top):
            extract_archive(tar_path, dest)
        links = [join(dirname, name)
                 for dirname, _, names in os.walk(dest)
                 for name in names if name == 'os-release'
                 and dirname.endswith('/etc')]
        self.assertEqual(len(links), 1, links)
        self.assertEqual(os.readlink(links[0]), '../usr/lib/os-release')
        with open(links[0], encoding='utf-8') as release:
            self.assertEqual(release.read(), 'ID=gibson\n')

    def test_absolute_symlink_does_not_write_outside_dest(self):
        from sos.cleaner.archives import extract_archive

        victim_dir = tempfile.mkdtemp()
        victim = os.path.join(victim_dir, 'pwned')
        tar_path = self._write_tar([
            ('sosreport-host/var/log/link', 'symlink', victim_dir),
            ('sosreport-host/var/log/link/pwned', 'file', b'PWNED\n'),
        ])
        dest = tempfile.mkdtemp()
        with self.assertLogs('sos', level='WARNING') as logcm:
            extract_archive(tar_path, dest)
        self.assertFalse(
            os.path.exists(victim),
            'extraction followed an out-of-tree symlink',
        )
        self.assertTrue(
            any('skipping tar member' in rec for rec in logcm.output),
            logcm.output,
        )
        os.remove(tar_path)

    def test_without_tarfile_filters_nothing_is_written_through_a_link(self):
        from sos.cleaner.archives import extract_archive

        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        dest = join(workdir, 'dest')
        os.makedirs(dest)
        tar_path = self._write_tar([
            ('sosreport-host/etc', 'dir', 0o755),
            ('sosreport-host/etc/hostname', 'file', b'gibson\n'),
            # each target stays inside as written; followed one after the
            # other they lead two directories above the report
            ('sosreport-host/here', 'symlink', '.'),
            ('sosreport-host/up', 'symlink', 'here/here/here/../..'),
            ('sosreport-host/up/garbage', 'file', b'cookie\n'),
            # and a file that would be set-user-id and world-writable
            ('sosreport-host/sbin', 'dir', 0o755),
            ('sosreport-host/sbin/davinci', 'filemode', 0o6777),
        ])
        self.addCleanup(os.remove, tar_path)
        # as on a Python older than the extraction filters
        with mock.patch.object(tarfile, 'data_filter', None, create=True), \
                self.assertLogs('sos', level='WARNING') as logs:
            extract_archive(tar_path, dest)
        root = join(dest, 'cleaner', 'sosreport-host')
        self.assertTrue(any('path leads through a link' in line
                            for line in logs.output), logs.output)
        self.assertTrue(os.path.islink(join(root, 'up')))
        # 'up' leads from the report to dest itself
        written = [join(dirname, name)
                   for dirname, _, names in os.walk(workdir)
                   for name in names if name == 'garbage']
        self.assertEqual(written, [])
        with open(join(root, 'etc/hostname'), encoding='utf-8') as f:
            self.assertEqual(f.read(), 'gibson\n')
        # 0o7777 keeps the set-user-id and set-group-id bits of the 0o6777
        # member too, to show they were cleared
        self.assertEqual(os.stat(join(root, 'sbin/davinci')).st_mode & 0o7777,
                         0o755)

    def test_absolute_symlink_when_extractall_ignores_filter(self):
        """Debian 12 / Python 3.11.2 ignores TarFile.extraction_filter."""
        from sos.cleaner.archives import extract_archive

        orig_extractall = tarfile.TarFile.extractall

        def extractall_ignore_filter(self, *args, **kwargs):
            self.extraction_filter = (lambda member, path: member)
            return orig_extractall(self, *args, **kwargs)

        victim_dir = tempfile.mkdtemp()
        victim = os.path.join(victim_dir, 'pwned')
        tar_path = self._write_tar([
            ('sosreport-host/var/log/link', 'symlink', victim_dir),
            ('sosreport-host/var/log/link/pwned', 'file', b'PWNED\n'),
        ])
        dest = tempfile.mkdtemp()
        with mock.patch.object(tarfile.TarFile, 'extractall',
                               extractall_ignore_filter):
            with self.assertLogs('sos', level='WARNING'):
                extract_archive(tar_path, dest)
        self.assertFalse(
            os.path.exists(victim),
            'extraction followed an out-of-tree symlink',
        )
        os.remove(tar_path)

    def test_in_tree_relative_symlink_is_kept(self):
        from sos.cleaner.archives import extract_archive

        tar_path = self._write_tar([
            ('sosreport-host/etc/motd', 'file', b'hello\n'),
            ('sosreport-host/etc/motd.link', 'symlink', 'motd'),
        ])
        dest = tempfile.mkdtemp()
        extract_archive(tar_path, dest)
        found_link = None
        for root, _, files in os.walk(dest):
            if 'motd.link' in files:
                found_link = os.path.join(root, 'motd.link')
                break
        self.assertTrue(found_link and os.path.islink(found_link))
        self.assertEqual(os.readlink(found_link), 'motd')
        os.remove(tar_path)

    def test_non_root_skips_device_and_keeps_later_files(self):
        from sos.cleaner.archives import extract_archive

        tar_path = self._write_tar([
            ('sosreport-host/etc/hostname', 'file', b'testhost\n'),
            ('sosreport-host/dev/null', 'chrdev', (1, 3)),
            ('sosreport-host/etc/hosts', 'file', b'127.0.0.1 localhost\n'),
        ])
        dest = tempfile.mkdtemp()
        with mock.patch('sos.cleaner.archives.os.getuid', return_value=1000):
            with self.assertLogs('sos', level='WARNING'):
                extract_archive(tar_path, dest)

        found_hostname = found_hosts = found_null = None
        for root, _, files in os.walk(dest):
            if 'hostname' in files:
                found_hostname = os.path.join(root, 'hostname')
            if 'hosts' in files:
                found_hosts = os.path.join(root, 'hosts')
            if 'null' in files and os.path.basename(root) == 'dev':
                found_null = os.path.join(root, 'null')
        self.assertTrue(found_hostname)
        self.assertTrue(found_hosts)
        self.assertIsNone(found_null)
        os.remove(tar_path)

    def test_non_root_extracts_files_under_read_only_directory(self):
        from sos.cleaner.archives import extract_archive

        tar_path = self._write_tar([
            ('sosreport-host/etc', 'dir', 0o555),
            ('sosreport-host/etc/hostname', 'file', b'testhost\n'),
        ])
        self.addCleanup(os.remove, tar_path)
        dest = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dest)
        with mock.patch('sos.cleaner.archives.os.getuid', return_value=1000):
            extract_archive(tar_path, dest)
        hostname = join(dest, 'cleaner', 'sosreport-host', 'etc', 'hostname')
        with open(hostname, 'rb') as f:
            self.assertEqual(f.read(), b'testhost\n')
