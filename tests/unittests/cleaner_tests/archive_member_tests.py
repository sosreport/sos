# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import bz2
import contextlib
import errno
import gzip
import io
import json
import logging
import lzma
import os
import shutil
import stat
import tarfile
import tempfile
import time
import unittest
from os.path import join
from unittest import mock

from sos.cleaner import SoSCleaner
from sos.cleaner.archives.members import Meta, MemberLedger, member_parts
from sos.cleaner.exceptions import CleanerFatalError
from sos.cleaner.archives import (SoSObfuscationArchive, extract_archive,
                                  top_directory, unpack_dir)
from sos.cleaner.engine.context import RunContext, RunOptions
from sos.cleaner.engine import FileEngine
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.archives import NAME_MAX
from sos.cleaner.archives.sos import SoSReportArchive
from sos.cleaner.engine.pipeline import ArchiveRun
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _as_sos_clean,
                                                         _certificate_to_text,
                                                         _clean_in_place,
                                                         _content,
                                                         _in_place_cleaner,
                                                         _workdir, _write_tree)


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

    def test_a_tarball_outside_the_archive_is_left_alone(self):
        # a manifest is read from the archive, which may come from anywhere
        with tempfile.TemporaryDirectory() as workdir:
            outside = os.path.join(workdir, 'outside')
            root = os.path.join(workdir, 'root')
            os.makedirs(os.path.join(outside, 'backup'))
            os.makedirs(root)
            with open(os.path.join(outside, 'backup', 'data'), 'w',
                      encoding='utf-8') as f:
                f.write('kept\n')
            victim = os.path.join(outside, 'backup.tar')
            with tarfile.open(victim, 'w') as tar:
                tar.add(os.path.join(outside, 'backup'), arcname='backup')
            shutil.rmtree(os.path.join(outside, 'backup'))
            os.symlink('../outside', os.path.join(root, 'link'))
            self.archive.extracted_path = root
            self.archive.ledger = MemberLedger()
            for rel_tar in ('link/backup.tar', '../outside/backup.tar'):
                self.archive.packed_dirs = [rel_tar]
                self.archive.unpack_dirs()
                self.assertTrue(os.path.isfile(victim), rel_tar)
            self.assertEqual(self.archive.unpacked_dirs, [])
            self.assertEqual(os.listdir(outside), ['backup.tar'])

    def test_a_tarball_packed_again_is_kept_whatever_the_directory(self):
        for error, fatal in (
                (PermissionError(errno.EACCES, 'Permission denied'), False),
                (OSError(errno.ENOSPC, 'No space left on device'), True)):

            def part_way(path, *_args, error=error, **_kwargs):
                # as rmtree is stopped after it removed a file
                with contextlib.suppress(FileNotFoundError):
                    os.remove(join(path, 'acid'))
                raise error

            with self.subTest(fatal=fatal), \
                    tempfile.TemporaryDirectory() as root:
                _write_tree(root, {'proc/fs/acid': 'burn\n',
                                   'proc/fs/crash': 'override\n'})
                self.archive.extracted_path = root
                self.archive.ledger = MemberLedger()
                self.archive.unpacked_dirs = ['proc/fs']
                with mock.patch('sos.cleaner.archives.shutil.rmtree',
                                part_way):
                    if fatal:
                        with self.assertRaises(CleanerFatalError):
                            self.archive.repack_dirs()
                    else:
                        with self.assertLogs('sos', level='WARNING') as said:
                            self.archive.repack_dirs()
                        self.assertIn("is beside 'proc/fs.tar'",
                                      said.output[0])
                with tarfile.open(join(root, 'proc/fs.tar')) as tar:
                    self.assertEqual(sorted(tar.getnames()),
                                     ['fs', 'fs/acid', 'fs/crash'])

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
            self.assertEqual(self.archive.load_packed_dirs(),
                             ['proc/fs.tar', 'etc/foreman.tar'])

    def test_packed_dirs_empty_without_manifest(self):
        with mock.patch.object(self.archive, 'get_file_content',
                               return_value=''):
            self.assertEqual(self.archive.load_packed_dirs(), [])

    def test_packed_dirs_empty_for_premature_manifest(self):
        # manifests from sos versions predating --pack-dir
        with mock.patch.object(self.archive, 'get_file_content',
                               return_value='{"components": {"report": {}}}'):
            self.assertEqual(self.archive.load_packed_dirs(), [])

    def test_packed_dirs_outside_the_archive_are_dropped(self):
        manifest = json.dumps({'components': {'report': {'packed_dirs': [
            '/proc/fs', '/' + '../' * 6 + 'srv/backup', 'proc/../../backup',
            '..', '/']}}})
        with mock.patch.object(self.archive, 'get_file_content',
                               return_value=manifest):
            self.assertEqual(self.archive.load_packed_dirs(), ['proc/fs.tar'])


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

    map_file_key = 'keyword_map'
    skip_patterns = []

    def __init__(self):
        # the archive names the path it cleans on each parser's map
        self.mapping = mock.Mock(miss_context=None)

    def claim_name(self, claims):
        start = claims.line.find('gibson')
        while start >= 0:
            claims.claim([(start, start + 6, 'obfuscatedword0' * 20)], self)
            start = claims.line.find('gibson', start + 6)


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
        self.archive.engine.parsers = [parser]
        # no other run shares these maps, so there is no lock to take
        self.context = RunContext(RunOptions(), [parser], mock.MagicMock(),
                                  None, mock.MagicMock(), mock.Mock(),
                                  mock.Mock())
        self._clean()

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _clean(self):
        files = [
            join(root, fname) for root, _, fnames in os.walk(self.tmpdir)
            for fname in fnames if not os.path.islink(join(root, fname))
        ]
        for fname in files:
            self.archive.engine.obfuscate_filename(
                os.path.relpath(fname, self.tmpdir))
        run = ArchiveRun(self.context, 0, self.archive)
        run.rename_directories()
        run.rename_symlinks()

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


class RenameFailureTests(unittest.TestCase):
    """A name that cannot be changed for an error of the system, as a full
    disk, fails the run; one that cannot for any other keeps its name"""

    def _run(self):
        root = _workdir(self)
        os.makedirs(join(root, 'etc', 'gibson-dir'))
        os.symlink('../motd', join(root, 'etc', 'gibson-link'))
        archive = SoSReportArchive(
            archive_path='tests/test_data/'
                         'sosreport-cleanertest-2021-08-03-qpkxdid.tar.xz',
            keep_binary_files=[], tmpdir='/tmp',
            treat_certificates='obfuscate')
        archive.extracted_path = root
        parser = _LongKeywordParser()
        archive.engine.parsers = [parser]
        context = RunContext(RunOptions(), [parser], mock.MagicMock(), None,
                             mock.MagicMock(), mock.Mock(), mock.Mock())
        return ArchiveRun(context, 0, archive)

    def test_a_full_disk_fails_the_run(self):
        for step, call in (('rename_directories', 'rename'),
                           ('rename_symlinks', 'symlink')):
            for errno_, fatal in ((errno.ENOSPC, True), (errno.EPERM, False)):
                run = self._run()
                failing = OSError(errno_, os.strerror(errno_))
                with self.subTest(step=step, errno=errno_), \
                        mock.patch(f"sos.cleaner.engine.pipeline.os.{call}",
                                   side_effect=failing):
                    if fatal:
                        with self.assertRaises(CleanerFatalError) as err:
                            getattr(run, step)()
                        self.assertIn('No space left on device',
                                      str(err.exception))
                    else:
                        self.assertEqual(len(getattr(run, step)()), 1)


class FileRenameTests(unittest.TestCase):
    """A file whose obfuscated name something beside it has already is
    given a free one, as a directory or a symlink is, the same one on
    every run."""

    FILES = {
        'sos_logs/sos.log': 'quiet\n',
        'var/log/gibson.log': 'one\n',
        'var/log/GIBSON.log': 'two\n',
        # already named as the others are to be
        'var/log/obfuscatedword0.log': 'three\n',
    }

    def test_names_that_obfuscate_to_one_are_all_kept(self):
        runs = []
        for jobs in (1, 4):
            with self.subTest(jobs=jobs):
                cleaner, _, cleaned = _clean_in_place(
                    self, self.FILES, keywords=['gibson'], jobs=jobs)
                self.assertEqual(cleaner.results.failed_files, [])
                self.assertEqual(cleaned, {
                    'sos_logs/sos.log': 'quiet\n',
                    'var/log/obfuscatedword0.log': 'three\n',
                    'var/log/obfuscatedword0.log-1': 'two\n',
                    'var/log/obfuscatedword0.log-2': 'one\n'})
                runs.append(cleaned)
        self.assertEqual(runs[0], runs[1])


class CertificateLinkTests(_ArchiveFixture, unittest.TestCase):
    """A link to a certificate written as text points at the text, from
    where it is or from the archive's root, as it pointed at the
    certificate."""

    def test_a_link_to_a_certificate_points_at_its_text(self):
        workdir, root = self._fixture({
            'etc/hosts': '10.0.0.1 crash-override.example.com\n',
            'etc/pki/tls/certs/crash-override.example.com.pem': self.CERT,
            'etc/pki/tls/certs/site.pem': self.CERT})
        for link, target in (
                ('etc/pki/tls/cert.pem', 'certs/site.pem'),
                ('etc/pki/tls/crash-override.pem',
                 'certs/crash-override.example.com.pem'),
                ('etc/pki/site.pem', '/etc/pki/tls/certs/site.pem'),
                ('etc/pki/missing.pem', 'tls/certs/missing.pem'),
                ('etc/pki/hosts', '../hosts')):
            os.symlink(target, join(root, link))
        self._clean_root(workdir, root)
        links = {}
        for dirpath, _, files in os.walk(root):
            for name in files:
                path = join(dirpath, name)
                if os.path.islink(path):
                    links[os.path.relpath(path, root)] = os.readlink(path)
        self.assertEqual(len(links), 5, links)
        self.assertEqual(links.pop('etc/pki/tls/cert.pem'),
                         'certs/site.pem.text')
        self.assertEqual(links.pop('etc/pki/site.pem'),
                         '/etc/pki/tls/certs/site.pem.text')
        self.assertEqual(links.pop('etc/pki/missing.pem'),
                         'tls/certs/missing.pem')
        self.assertEqual(links.pop('etc/pki/hosts'), '../hosts')
        self.assertEqual(len(links), 1, links)
        link, target = links.popitem()
        self.assertNotIn('crash-override', link + target)
        self.assertTrue(target.endswith('.pem.text'), target)
        self.assertTrue(os.path.isfile(join(root, link)), target)


class ExtractionRemovalTests(unittest.TestCase):
    """An extraction is removed whatever modes its directories came with,
    the top one's included."""

    def test_an_extraction_with_closed_directories_is_removed(self):
        workdir = _workdir(self)
        top = join(workdir, 'extracted-x', 'sosreport-gibson')
        _write_tree(top, {'etc/hosts': 'x\n',
                          'proc/fs/nfsd/exports': 'y\n'})

        def opened(path):
            os.chmod(path, 0o700)
            for entry in os.scandir(path):
                if entry.is_dir(follow_symlinks=False):
                    opened(entry.path)
        self.addCleanup(opened, workdir)
        for path, mode in (('proc/fs/nfsd', 0o500), ('proc/fs', 0o100),
                           ('etc', 0o500), ('', 0o500)):
            os.chmod(join(top, path), mode)
        archive = DataDirArchive(top, workdir, False, 'obfuscate')
        archive.extracted_path = top
        archive.remove_extracted_path()
        self.assertFalse(os.path.lexists(top))


class CompressedNameTests(unittest.TestCase):
    """A file named as a compressed one is removed as one only if its
    content starts as one does; a text file so named is cleaned."""

    def test_compression_is_told_by_content(self):
        workdir = _workdir(self)
        root = join(workdir, 'sosreport-gibson')
        text = b'gibson.example.com up\n'
        files = {
            'notes.gz': (text, False),
            'notes.xz': (text, False),
            'notes.bzip2': (text, False),
            'notes.tgz': (text, False),
            'notes.txz': (text, False),
            'notes.tar.gz.sha256': (text, False),
            'empty.gz': (b'', False),
            'messages.gz': (gzip.compress(text), True),
            'messages.xz': (lzma.compress(text), True),
            'messages.bzip2': (bz2.compress(text), True),
            'messages.tar.zst': (b'\x28\xb5\x2f\xfd' + text, True),
            'messages.tgz': (gzip.compress(text), True),
            # an uncompressed tarball so named
            'packed.tar.gz': (None, True),
            # removed by name whatever they hold
            'firmware.bin': (text, True),
            'system.journal': (text, True),
        }
        os.makedirs(root)
        for name, (data, _) in files.items():
            path = join(root, name)
            if data is None:
                with tarfile.open(path, 'w') as tar:
                    info = tarfile.TarInfo('hosts')
                    info.size = len(text)
                    tar.addfile(info, io.BytesIO(text))
                continue
            with open(path, 'wb') as f:
                f.write(data)
        archive = DataDirArchive(root, workdir, False, 'obfuscate')
        archive.extracted_path = root
        for name, (_, removed) in files.items():
            with self.subTest(name=name):
                self.assertEqual(bool(archive.should_remove_file(name)),
                                 removed)


class ExtractArchiveSafetyTests(unittest.TestCase):
    """Out-of-tree symlink members must not write outside dest."""

    def _write_tar(self, members):
        with tempfile.NamedTemporaryFile(
                suffix='.tar', delete=False) as handle:
            tar_path = handle.name
        with tarfile.open(tar_path, 'w') as tf:
            for name, kind, extra in members:
                info = tarfile.TarInfo(name=name)
                if kind in ('symlink', 'hardlink'):
                    info.type = tarfile.SYMTYPE if kind == 'symlink' \
                        else tarfile.LNKTYPE
                    info.linkname = extra
                    tf.addfile(info)
                elif kind == 'chrdev':
                    info.type = tarfile.CHRTYPE
                    info.devmajor, info.devminor = extra
                    tf.addfile(info)
                elif kind == 'fifo':
                    info.type = tarfile.FIFOTYPE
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

    def _damaged(self, how):
        """A tarball of a report, damaged ``how``, and where its tenth
        member's header is."""
        tar_path = self._write_tar([('sosreport-host', 'dir', 0o755)] + [
            (f'sosreport-host/f{num}', 'file', b'10.0.0.1 phreak\n' * 50)
            for num in range(30)])
        self.addCleanup(os.remove, tar_path)
        with open(tar_path, 'rb') as f:
            data = bytearray(f.read())
        with tarfile.open(tar_path) as tar:
            at = tar.getmembers()[10].offset
        if how == 'header':
            data[at:at + 60] = b'\xff' * 60
        elif how == 'zeroed':
            # read as the end of it, with the rest after
            data[at:at + tarfile.BLOCKSIZE] = bytes(tarfile.BLOCKSIZE)
        elif how == 'cut':
            del data[at:]
        elif how == 'concatenated':
            data += bytes(data)
        with lzma.open(f'{tar_path}.xz', 'wb') as f:
            f.write(data)
        self.addCleanup(os.remove, f'{tar_path}.xz')
        if how == 'cut xz':
            os.truncate(f'{tar_path}.xz', os.path.getsize(tar_path) // 50)
        return f'{tar_path}.xz', at

    def test_a_tarball_not_under_one_top_directory_is_no_report(self):
        for shape, members in (
                ('flat', [('hosts', 'file', b'10.0.0.1 gibson\n'),
                          ('motd', 'file', b'hack the planet\n')]),
                ('two tops', [('sosreport-host/etc/hosts', 'file', b'x\n'),
                              ('extra/notes', 'file', b'y\n')]),
                ('one file', [('sosreport-host', 'file', b'x\n')]),
                # one of them named as the tarball is
                ('stem and more', [('stem/etc/hosts', 'file', b'x\n'),
                                   ('more/etc/hosts', 'file', b'y\n')])):
            with self.subTest(shape=shape), \
                    tempfile.TemporaryDirectory() as dest:
                stem = join(dest, 'stem.tar')
                shutil.move(self._write_tar(members), stem)
                with self.assertRaises(ValueError) as err:
                    extract_archive(stem, dest)
                self.assertEqual(str(err.exception),
                                 'stem.tar is not a report: its members are '
                                 'not under one top directory')
                self.assertEqual(os.listdir(join(dest, 'cleaner')), [])

    def test_a_damaged_tarball_is_never_taken_for_a_whole_one(self):
        for how, said in (('header', 'cannot be read'),
                          ('zeroed', 'data past its end'),
                          ('concatenated', 'data past its end'),
                          ('cut', 'cut short'), ('cut xz', '')):
            with self.subTest(how=how), \
                    tempfile.TemporaryDirectory() as dest:
                tar_path, at = self._damaged(how)
                with self.assertRaises((tarfile.ReadError, EOFError)) as err:
                    extract_archive(tar_path, dest)
                self.assertIn(said, str(err.exception))
                if how == 'header':
                    self.assertIn(f'at byte {at}', str(err.exception))
                # nothing of it is left extracted
                self.assertEqual(os.listdir(join(dest, 'cleaner')), [])
        with tempfile.TemporaryDirectory() as dest:
            tar_path, _ = self._damaged('none')
            root, _ = extract_archive(tar_path, dest)
            self.assertEqual(len(os.listdir(root)), 30)

    def test_a_streamed_tarball_ends_where_its_compression_does(self):
        from sos.cleaner.archives import tarball_damage
        from sos.cleaner.engine.collect import _keep_last_read
        tar_path, _ = self._damaged('none')
        with lzma.open(tar_path) as f:
            data = f.read()
        # each cut in the end of its compression, past the tarball: bz2
        # gives nothing of a block before the marker after it
        for comp, pack, cut in (('xz', lzma.compress, 12),
                                ('gz', gzip.compress, 12),
                                ('bz2', bz2.compress, 2)):
            whole = pack(data)
            for packed, said in ((whole, None),
                                 (whole[:-cut], 'it is cut short'),
                                 (whole + whole, 'data past its end')):
                for at_end in ('returns', 'raises'):
                    with self.subTest(comp=comp, said=said, at_end=at_end), \
                            tarfile.open(fileobj=io.BytesIO(packed),
                                         mode=f'r|{comp}') as tar:
                        last = _keep_last_read(tar)
                        self.assertEqual(len(list(tar)), 31)
                        if at_end == 'raises':
                            tar.fileobj.read = self._as_315(tar.fileobj)
                        damage = tarball_damage(tar, last[0])
                        if said is None:
                            self.assertIsNone(damage)
                        else:
                            self.assertIn(said, damage)

    @staticmethod
    def _as_315(stream):
        """The read of ``stream`` as Python 3.15 reads where the
        compression ends"""
        read = stream.read

        def reading(size):
            chunk = read(size)
            if len(chunk) < size and stream.cmp.eof:
                raise EOFError('Already at end of stream')
            return chunk
        return reading

    def test_a_damaged_tarball_given_to_clean_fails_the_run(self):
        tar_path, _ = self._damaged('header')
        with tempfile.TemporaryDirectory() as tmpdir:
            archive = SoSReportArchive(tar_path, tmpdir, [], 'obfuscate')
            with self.assertRaises(CleanerFatalError) as err:
                archive.extract(quiet=True)
            self.assertIn('the tarball is damaged', str(err.exception))

    def test_a_data_filter_that_reads_links_from_the_top_is_not_used(self):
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

        workdir = _workdir(self)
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
            root, _ = extract_archive(tar_path, dest)
        self.assertEqual(os.path.basename(root), 'sosreport-host')
        self.assertTrue(any('path leads through a link' in line
                            for line in logs.output), logs.output)
        self.assertTrue(os.path.islink(join(root, 'up')))
        # 'up' leads from the report to dest itself
        written = [join(dirname, name)
                   for dirname, _, names in os.walk(workdir)
                   for name in names if name == 'garbage']
        self.assertEqual(written, [])
        self.assertEqual(_content(join(root, 'etc/hostname')), 'gibson\n')
        # 0o7777 keeps the set-user-id and set-group-id bits of the 0o6777
        # member too, to show they were cleared
        self.assertEqual(os.stat(join(root, 'sbin/davinci')).st_mode & 0o7777,
                         0o755)

    @staticmethod
    def _filters(filters):
        """Patch the extraction filters away where ``filters`` is None"""
        if filters is None:
            return mock.patch.object(tarfile, 'data_filter', None,
                                     create=True)
        return contextlib.nullcontext()

    def test_a_leading_slash_is_dropped_with_or_without_filters(self):
        for filters in ('as this Python has them', None):
            with self.subTest(filters=filters):
                dest = join(_workdir(self), 'dest')
                os.makedirs(dest)
                tar_path = self._write_tar([
                    ('/sosreport-host/etc', 'dir', 0o755),
                    ('/sosreport-host/etc/hostname', 'file', b'gibson\n'),
                ])
                self.addCleanup(os.remove, tar_path)
                with self._filters(filters):
                    root, _ = extract_archive(tar_path, dest)
                self.assertTrue(root.startswith(dest + os.sep), root)
                self.assertEqual(os.path.basename(root), 'sosreport-host')
                self.assertEqual(_content(join(root, 'etc/hostname')),
                                 'gibson\n')

    def test_a_report_nothing_of_which_is_safe_is_refused(self):
        # each member climbs out of the report as its name is read
        name = 'sosreport-host/../sosreport-host/../../{}'
        for filters in ('as this Python has them', None):
            with self.subTest(filters=filters):
                workdir = _workdir(self)
                dest = join(workdir, 'dest')
                os.makedirs(dest)
                tar_path = self._write_tar([
                    (name.format('garbage'), 'file', b'cookie\n'),
                    (name.format('plague'), 'file', b'cereal\n'),
                ])
                self.addCleanup(os.remove, tar_path)
                with self._filters(filters), \
                        self.assertLogs('sos', level='WARNING'), \
                        self.assertRaisesRegex(ValueError,
                                               'extracted safely'):
                    extract_archive(tar_path, dest)
                self.assertEqual([found for _, _, names in os.walk(workdir)
                                  for found in names], [])

    def test_without_tarfile_filters_no_dot_dot_leads_out_through_a_link(self):
        for shape, (reason, members) in _ESCAPES.items():
            with self.subTest(shape=shape):
                workdir = _workdir(self)
                dest = join(workdir, 'l1/l2/l3/dest')
                os.makedirs(dest)
                # where four '..' from the report lead: extraction is into
                # dest/cleaner/extracted-*/<report>
                secret = join(workdir, 'l1/l2/l3/secret')
                with open(secret, 'w', encoding='utf-8') as f:
                    f.write('cereal\n')
                os.chmod(secret, 0o600)
                os.utime(secret, (1000000, 1000000))
                tar_path = join(workdir, 'escape.tar')
                _escape_tar(tar_path, members)
                with mock.patch.object(tarfile, 'data_filter', None,
                                       create=True), \
                        self.assertLogs('sos', level='WARNING') as logs:
                    root, _ = extract_archive(tar_path, dest)
                # a directory or hard link over a link does not write
                # through it on this Python, so for those the skip is the
                # check
                skipped = f"skipping tar member {members[-1][0]!r}: {reason}"
                self.assertTrue(any(skipped in line for line in logs.output),
                                logs.output)
                written = [join(dirname, name)
                           for dirname, _, names in os.walk(workdir)
                           for name in names if name == 'pwned.txt']
                self.assertEqual(written, [])
                self.assertEqual(_content(secret), 'cereal\n')
                held = os.stat(secret)
                self.assertEqual((held.st_mode & 0o7777, held.st_mtime,
                                  held.st_nlink), (0o600, 1000000, 1))
                if reason == _OVER_A_LINK:
                    self.assertTrue(os.path.islink(join(root, 's')))
                self.assertEqual(_content(join(root, 'etc/hostname')),
                                 'gibson\n')

    def test_without_tarfile_filters_links_within_the_report_are_kept(self):
        workdir = _workdir(self)
        dest = join(workdir, 'dest')
        os.makedirs(dest)
        tar_path = join(workdir, 'links.tar')
        _escape_tar(tar_path, [
            (f'{_TOP}/etc/hosts', 'hardlink', f'{_TOP}/etc/hostname'),
            (f'{_TOP}/etc/name', 'symlink', 'hostname'),
            # as a report of a host whose /lib is a link to /usr/lib holds
            # them, a link through 'lib' coming before 'lib' itself
            (f'{_TOP}/etc/unit', 'symlink', '../lib/systemd/a.service'),
            (f'{_TOP}/usr/lib/systemd/a.service', 'file', b'unit\n'),
            (f'{_TOP}/lib', 'symlink', 'usr/lib')])
        with mock.patch.object(tarfile, 'data_filter', None, create=True), \
                self.assertLogs('sos', level='WARNING') as logs:
            root, _ = extract_archive(tar_path, dest)
            # assertNoLogs() is newer than Python 3.9
            logging.getLogger('sos').warning('nothing else')
        self.assertEqual(logs.output, ['WARNING:sos:nothing else'])
        self.assertEqual(_content(join(root, 'etc/hosts')), 'gibson\n')
        self.assertEqual(os.stat(join(root, 'etc/hosts')).st_nlink, 2)
        self.assertEqual(os.readlink(join(root, 'etc/name')), 'hostname')
        self.assertEqual(_content(join(root, 'etc/unit')), 'unit\n')

    def test_without_tarfile_filters_a_link_leads_where_its_text_says(self):
        # each link's target is inside as text, and on disk would lead
        # from where a link before its '..' leads, out of the destination
        for shape, members in {
                'through a link before it': [
                    (f'{_TOP}/a1/a2/l', 'symlink', '../..'),
                    (f'{_TOP}/s', 'symlink', 'a1/a2/l/../../../../secret')],
                'through a link made after it': [
                    (f'{_TOP}/s', 'symlink', 'a1/a2/d/../../../secret'),
                    (f'{_TOP}/a1/a2/d', 'symlink', '../../..')],
                'through a link made before it': [
                    (f'{_TOP}/a1/a2/d', 'symlink', '../../..'),
                    (f'{_TOP}/s', 'symlink', 'a1/a2/d/../../../secret')],
        }.items():
            with self.subTest(shape=shape):
                workdir = _workdir(self)
                dest = join(workdir, 'l1/l2/l3/dest')
                os.makedirs(dest)
                with open(join(workdir, 'l1/l2/l3/secret'), 'w',
                          encoding='utf-8') as f:
                    f.write('cereal\n')
                tar_path = join(workdir, 'links.tar')
                _escape_tar(tar_path, members)
                with mock.patch.object(tarfile, 'data_filter', None,
                                       create=True):
                    root, _ = extract_archive(tar_path, dest)
                self.assertTrue(os.path.islink(join(root, 's')))
                led_to = os.path.realpath(join(root, 's'))
                self.assertTrue(
                    led_to.startswith(os.path.realpath(dest) + os.sep),
                    led_to)

    def test_without_tarfile_filters_a_link_not_made_is_not_made_of_another(
            self):
        # when it cannot make a link, a tarfile without filters extracts in
        # its place the member the link names, as the archive has it: here
        # a refused link out of the destination, or a refused hard link to
        # one, whose mode and mtime would then be set on what it leads to
        tapeworm = '/'.join(['a'] * 2100)
        for shape, members in {
                'empty target, a link where it leads': [
                    (f'{_TOP}/s', 'symlink', ''),
                    (_TOP, 'symlink', '../../../secret')],
                'empty target, a hard link where it leads': [
                    (f'{_TOP}/bad', 'symlink', '../../../../secret'),
                    (_TOP, 'hardlink', f'{_TOP}/bad'),
                    (f'{_TOP}/s', 'symlink', '')],
                'target too long to make': [
                    (f'{_TOP}/s', 'symlink', tapeworm),
                    (f'{_TOP}/bad', 'symlink', '../../../../secret'),
                    (f'{_TOP}/{tapeworm}', 'hardlink', f'{_TOP}/bad')],
        }.items():
            with self.subTest(shape=shape):
                workdir = _workdir(self)
                dest = join(workdir, 'l1/l2/l3/dest')
                os.makedirs(dest)
                secret = join(workdir, 'l1/l2/l3/secret')
                with open(secret, 'w', encoding='utf-8') as f:
                    f.write('cereal\n')
                os.chmod(secret, 0o600)
                os.utime(secret, (1000000, 1000000))
                tar_path = join(workdir, 'links.tar')
                _escape_tar(tar_path, members)
                with mock.patch.object(tarfile, 'data_filter', None,
                                       create=True), \
                        self.assertLogs('sos', level='WARNING') as logs:
                    root, _ = extract_archive(tar_path, dest)
                skipped = (f"skipping tar member '{_TOP}/s': "
                           "link tarfile could not make")
                self.assertTrue(any(skipped in line for line in logs.output),
                                logs.output)
                # this Python filters that member again, so these hold
                # without the check above too
                self.assertFalse(os.path.lexists(join(root, 's')))
                held = os.stat(secret)
                self.assertEqual((held.st_mode & 0o7777, held.st_mtime),
                                 (0o600, 1000000))

    def test_absolute_symlink_when_extractall_ignores_filter(self):
        """Debian 12 / Python 3.11.2 ignores TarFile.extraction_filter."""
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

    def test_non_root_keeps_a_fifo(self):

        members = [('sosreport-host/run/systemd/sessions/1.ref', 'fifo',
                    None),
                   ('sosreport-host/etc/hosts', 'file', b'127.0.0.1 x\n')]
        tar_path = self._write_tar(members)
        self.addCleanup(os.remove, tar_path)
        packed = self._write_tar([('run/systemd/sessions/1.ref', 'fifo',
                                   None)])
        self.addCleanup(os.remove, packed)
        dest = _workdir(self)
        with mock.patch('sos.cleaner.archives.os.getuid', return_value=1000):
            extracted = extract_archive(tar_path, dest)[0]
            os.makedirs(join(dest, 'packed'))
            unpack_dir(packed, join(dest, 'packed'), 'run')
        for path in (join(extracted, 'run/systemd/sessions/1.ref'),
                     join(dest, 'packed/run/systemd/sessions/1.ref')):
            with self.subTest(path=path):
                self.assertTrue(stat.S_ISFIFO(os.lstat(path).st_mode))

    def test_a_packed_tarball_tarfile_could_not_write_is_refused(self):
        for case, members in (
                ('dot', [('fs', 'dir', 0o755),
                         ('./fs/sub', 'symlink', '../../etc'),
                         ('fs/sub/hosts', 'file', b'pwned\n')]),
                ('hard link', [('fs', 'dir', 0o755),
                               ('fs/hl', 'hardlink', 'fs/../../etc/hosts')]),
                ('twice', [('fs', 'dir', 0o755),
                           ('fs/sub', 'symlink', '../../etc/hosts'),
                           ('fs/sub', 'file', b'pwned\n')])):
            with self.subTest(case=case):
                root = _workdir(self)
                _write_tree(root, {'etc/hosts': '10.0.0.1 gibson\n',
                                   'proc/kept': 'x\n'})
                packed = self._write_tar(members)
                self.addCleanup(os.remove, packed)
                with self.assertRaises(ValueError):
                    unpack_dir(packed, root, 'proc/fs')
                self.assertEqual(_content(join(root, 'etc/hosts')),
                                 '10.0.0.1 gibson\n')
                self.assertEqual(os.stat(join(root, 'etc/hosts')).st_nlink, 1)
                self.assertFalse(os.path.lexists(join(root, 'proc/fs')))
        # as /sys/class holds links to ../../devices: where they point is
        # the extraction filter's to judge
        root = _workdir(self)
        os.makedirs(join(root, 'proc'))
        packed = self._write_tar([
            ('fs', 'dir', 0o755), ('fs/class', 'dir', 0o755),
            ('fs/class/eth0', 'symlink', '../../devices/eth0'),
            ('fs/data', 'file', b'cereal\n')])
        self.addCleanup(os.remove, packed)
        unpack_dir(packed, root, 'proc/fs')
        self.assertEqual(os.readlink(join(root, 'proc/fs/class/eth0')),
                         '../../devices/eth0')
        self.assertEqual(_content(join(root, 'proc/fs/data')), 'cereal\n')

    def test_without_tarfile_filters_a_packed_link_not_made_is_not_made(
            self):
        # as test_without_tarfile_filters_a_link_not_made_is_not_made_of_
        # another, for a tarball sos report packed a directory into
        long_target = '/'.join(['a'] * 2100)
        for shape, members in {
                'empty target, a hard link where it leads': [
                    ('fs/s', 'symlink', ''),
                    ('fs/bad', 'symlink', '../../../secret'),
                    ('fs', 'hardlink', 'fs/bad')],
                'empty target, a link where it leads': [
                    ('fs/s', 'symlink', ''),
                    ('fs', 'symlink', '../../secret')],
                'target too long to make': [
                    ('fs/s', 'symlink', long_target),
                    ('fs/bad', 'symlink', '../../../secret'),
                    (f'fs/{long_target}', 'hardlink', 'fs/bad')],
        }.items():
            with self.subTest(shape=shape):
                workdir = _workdir(self)
                root = join(workdir, 'root')
                os.makedirs(join(root, 'proc'))
                secret = join(workdir, 'secret')
                with open(secret, 'w', encoding='utf-8') as f:
                    f.write('cereal\n')
                os.chmod(secret, 0o600)
                os.utime(secret, (1000000, 1000000))
                packed = self._write_tar(members)
                self.addCleanup(os.remove, packed)
                with mock.patch.object(tarfile, 'data_filter', None,
                                       create=True), \
                        self.assertLogs('sos', level='WARNING') as logs:
                    unpack_dir(packed, root, 'proc/fs')
                skipped = ("skipping tar member 'proc/fs/s': "
                           "link tarfile could not make")
                self.assertTrue(any(skipped in line for line in logs.output),
                                logs.output)
                # this Python filters that member again, so these hold
                # without the check above too
                self.assertFalse(os.path.lexists(join(root, 'proc/fs/s')))
                held = os.stat(secret)
                self.assertEqual((held.st_mode & 0o7777, held.st_mtime),
                                 (0o600, 1000000))

    def test_non_root_extracts_files_under_read_only_directory(self):

        tar_path = self._write_tar([
            ('sosreport-host/etc', 'dir', 0o555),
            ('sosreport-host/etc/hostname', 'file', b'testhost\n'),
        ])
        self.addCleanup(os.remove, tar_path)
        dest = _workdir(self)
        with mock.patch('sos.cleaner.archives.os.getuid', return_value=1000):
            root, _ = extract_archive(tar_path, dest)
        hostname = join(root, 'etc', 'hostname')
        with open(hostname, 'rb') as f:
            self.assertEqual(f.read(), b'testhost\n')


_TOP = 'sosreport-host'
_OVER_A_LINK = 'path is a link the archive made'
_NOT_EXTRACTED = 'hard link to a member not extracted'
# ways a name with '..' could lead out of the destination through a link
# the same archive made, each written inside it as text: from dest/top,
# each 'l' or 'a' is dest/top again, and four '..' climb to l1/l2/l3, above
# dest. Each gives the reason its last member is skipped for, and its
# members
_ESCAPES = {
    'file under a link': ("path has a '..' part", [
        (f'{_TOP}/p/q/a', 'symlink', '../..'),
        (f'{_TOP}/p/q/a/../../../../pwned.txt', 'file', b'crash\n')]),
    'hard link through a link': ("path has a '..' part", [
        (f'{_TOP}/a1/a2/l', 'symlink', '../..'),
        (f'{_TOP}/h', 'hardlink', f'{_TOP}/a1/a2/l/../../../../secret')]),
    'hard link to a link': ('hard link to a link', [
        (f'{_TOP}/a1/a2/l', 'symlink', '../..'),
        (f'{_TOP}/s', 'symlink', 'a1/a2/l/../../../../secret'),
        (f'{_TOP}/h', 'hardlink', f'{_TOP}/s')]),
    'file over a link': (_OVER_A_LINK, [
        (f'{_TOP}/a1/a2/l', 'symlink', '../..'),
        (f'{_TOP}/s', 'symlink', 'a1/a2/l/../../../../secret'),
        (f'{_TOP}/s', 'file', b'crash\n')]),
    'directory over a link': (_OVER_A_LINK, [
        (f'{_TOP}/a1/a2/l', 'symlink', '../..'),
        (f'{_TOP}/s', 'symlink', 'a1/a2/l/../../../../secret'),
        (f'{_TOP}/s', 'dir', None)]),
    'hard link over a link': (_OVER_A_LINK, [
        (f'{_TOP}/a1/a2/l', 'symlink', '../..'),
        (f'{_TOP}/s', 'symlink', 'a1/a2/l/../../../../secret'),
        (f'{_TOP}/s', 'hardlink', f'{_TOP}/etc/hostname')]),
    # a tarfile without filters that cannot make a hard link extracts the
    # member it names as the archive has it: these show on this Python as
    # their warning, as it filters that member again
    'hard link to a refused link': (_NOT_EXTRACTED, [
        (f'{_TOP}/bad', 'symlink', '../../../../secret'),
        (f'{_TOP}/h', 'hardlink', f'{_TOP}/bad')]),
    'file over a hard link to a refused link': (_NOT_EXTRACTED, [
        (f'{_TOP}/bad', 'symlink', '../../../../secret'),
        (f'{_TOP}/h', 'hardlink', f'{_TOP}/bad'),
        (f'{_TOP}/h', 'file', b'crash\n')]),
    'hard link to a file a refused link replaced': (_NOT_EXTRACTED, [
        (f'{_TOP}/f', 'file', b'gibson\n'),
        (f'{_TOP}/f', 'symlink', '../../../../secret'),
        (f'{_TOP}/h', 'file', b'gibson\n'),
        (f'{_TOP}/h', 'hardlink', f'{_TOP}/f')]),
}


def _escape_tar(path, members, mode='w'):
    """Write a tar of a report at ``path`` with ``members``, each ``(name,
    kind, link name or data)``; its directories and links ask for mode
    0o6777 and an mtime of 12345, which extraction would set on what they
    lead to."""
    with tarfile.open(path, mode) as tar:
        for name in (_TOP, f'{_TOP}/etc', f'{_TOP}/p', f'{_TOP}/p/q',
                     f'{_TOP}/a1', f'{_TOP}/a1/a2'):
            info = tarfile.TarInfo(name)
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(info)
        info = tarfile.TarInfo(f'{_TOP}/etc/hostname')
        info.size = 7
        tar.addfile(info, io.BytesIO(b'gibson\n'))
        for name, kind, extra in members:
            info = tarfile.TarInfo(name)
            if kind == 'file':
                info.size = len(extra)
                tar.addfile(info, io.BytesIO(extra))
                continue
            info.type = {'dir': tarfile.DIRTYPE, 'symlink': tarfile.SYMTYPE,
                         'hardlink': tarfile.LNKTYPE}[kind]
            info.linkname = extra or ''
            info.mode, info.mtime = 0o6777, 12345
            tar.addfile(info)


def _craft_tarball(path, top, members, when, compression='xz'):
    """Write a tarball at ``path`` of ``members``, each ``(name, type,
    mode, uid, uname, data)`` under the directory ``top``, the ids and
    names standing for owner and group alike, all with the mtime
    ``when``. ``data`` is a file's content or a link's target, a hard
    link's as its path under ``top``.
    """
    mode = f"w:{compression}" if compression else 'w'
    with tarfile.open(path, mode, format=tarfile.PAX_FORMAT) as tar:
        for name, kind, mode, uid, uname, data in members:
            info = tarfile.TarInfo(f"{top}/{name}" if name else top)
            info.type = kind
            info.mode = mode
            info.uid = info.gid = uid
            info.uname = info.gname = uname
            info.mtime = when
            body = None
            if kind == tarfile.SYMTYPE:
                info.linkname = data
            elif kind == tarfile.LNKTYPE:
                info.linkname = f"{top}/{data}"
            elif kind == tarfile.REGTYPE:
                body = data if isinstance(data, bytes) else data.encode()
                info.size = len(body)
            if name == 'etc/hosts':
                info.pax_headers = {
                    'RHT.security.selinux': MemberLedgerTests.CONTEXT,
                    'atime': f"{when}.25",
                }
            tar.addfile(info, io.BytesIO(body) if body is not None else None)


def _craft_tree(root, members, when):
    """Make the directory tree at ``root`` of ``members``, as
    ``_craft_tarball()`` takes them, with their modes and the mtime
    ``when``, and, as root, their owners; otherwise their owner is whoever
    runs the tests.
    """
    for name, kind, _, _, _, data in members:
        path = join(root, name)
        if kind == tarfile.DIRTYPE:
            os.makedirs(path, exist_ok=True)
        elif kind == tarfile.SYMTYPE:
            os.symlink(data, path)
        else:
            with open(path, 'wb') as f:
                f.write(data if isinstance(data, bytes) else data.encode())
    # what is in a directory before the directory
    for name, kind, mode, uid, _, _ in reversed(members):
        path = join(root, name)
        if os.geteuid() == 0:
            try:
                os.lchown(path, uid, uid)
            except OSError as err:
                # root in a user namespace, as a rootless container, has
                # no such ids to give
                if err.errno != errno.EINVAL:
                    raise
                raise unittest.SkipTest(f"uid {uid} is not mapped here")
        if kind != tarfile.SYMTYPE:
            os.chmod(path, mode)
        os.utime(path, (when, when), follow_symlinks=False)


def _headers(tarball):
    """``{path under the top directory: TarInfo}`` of ``tarball``, '' for
    the top directory."""
    with tarfile.open(tarball) as tar:
        return {(member.name.split('/', 1) + [''])[1]: member
                for member in tar.getmembers()}


def _writable(root):
    """Let the test's cleanup remove ``root``, whose modes were restored."""
    for dirpath, _, _ in os.walk(root):
        os.chmod(dirpath, 0o700)


class MemberLedgerTests(unittest.TestCase):
    """The ledger traces a path written back to the member it was made
    from, and writes owner names as the maps do."""

    WHEN = 1_000_000_000
    CONTEXT = 'system_u:object_r:net_conf_t:s0'

    def test_a_renamed_path_is_traced_back_to_its_member(self):
        ledger = MemberLedger()
        # deepest first, as the cleaner renames
        ledger.note_rename('crash-override/logs', 'host0.log',
                           'crash-override.log')
        ledger.note_rename('crash-override', 'logs', 'logs')
        ledger.note_rename('', 'host0', 'crash-override')
        self.assertEqual(ledger.original('host0/logs/host0.log'),
                         'crash-override/logs/crash-override.log')
        self.assertEqual(ledger.original('host0'), 'crash-override')
        self.assertEqual(ledger.original('etc/hosts'), 'etc/hosts')
        self.assertEqual(ledger.original(''), '')
        # a symlink, by the path its directory has now
        ledger.note_rename('host0/logs', 'host0.link', 'crash-override.link',
                           current=True)
        self.assertEqual(ledger.original('host0/logs/host0.link'),
                         'crash-override/logs/crash-override.link')
        # one name in two directories is two members
        self.assertEqual(ledger.original('logs/host0.log'), 'logs/host0.log')

    def test_owner_names_are_written_as_the_maps_write_them(self):
        ledger = MemberLedger()
        ledger.obfuscate = lambda name: {'dade': 'obfuscateduser0'}.get(
            name, name)
        ledger.kept_names = {'nobody', 'stack'}
        cases = (('dade', 1001, 'obfuscateduser0'),
                 # an account of the system
                 ('root', 0, 'root'),
                 ('systemd-resolve', 193, 'systemd-resolve'),
                 # kept by name whatever its id
                 ('nobody', 65534, 'nobody'),
                 ('stack', 1000, 'stack'),
                 # a person no map knows: by the id alone
                 ('razor', 1002, ''),
                 ('', 1003, ''))
        for name, ident, written in cases:
            self.assertEqual(ledger.written_name(name, ident), written, name)
        # one name with a system id and a person's, in either order, as
        # two hosts of a collect may give it
        for ids in ((993, 1993), (1993, 993)):
            ledger._written.clear()
            for ident in ids:
                self.assertEqual(ledger.written_name('phreak', ident),
                                 'phreak' if ident < 1000 else '', ids)
        info = tarfile.TarInfo('x')
        info.uid, info.uname, info.gid, info.gname = 1001, 'dade', 0, 'root'
        ledger.name_only(info)
        self.assertEqual((info.uid, info.uname, info.gid, info.gname),
                         (1001, 'obfuscateduser0', 0, 'root'))

    def test_names_are_read_as_the_extraction_filter_reads_them(self):
        names = ('/gibson', '/gibson/etc', 'gibson//etc/hosts',
                 './gibson/./etc/motd', './gibson/var/', '/other/x',
                 '../gibson/x')
        self.assertEqual([member_parts(name) for name in names],
                         [('gibson',), ('gibson', 'etc'),
                          ('gibson', 'etc', 'hosts'),
                          ('gibson', 'etc', 'motd'), ('gibson', 'var'),
                          ('other', 'x'), ('..', 'gibson', 'x')])
        self.assertEqual(top_directory(names[:5], 'fallback'), 'gibson')
        self.assertEqual(top_directory(names, 'fallback'), 'fallback')
        self.assertEqual(top_directory(['../x', '/../y'], 'fallback'),
                         'fallback')
        members = []
        for name in names:
            info = tarfile.TarInfo(name)
            info.mode, info.uid, info.mtime = 0o640, 1001, self.WHEN
            members.append(info)
        ledger = MemberLedger.from_tar(members, 'gibson')
        self.assertEqual(sorted(ledger.members),
                         ['', 'etc', 'etc/hosts', 'etc/motd', 'var'])
        self.assertEqual({(meta.mode, meta.uid, meta.mtime)
                          for meta in ledger.members.values()},
                         {(0o640, 1001, self.WHEN)})

    def test_a_member_is_dressed_only_as_one_of_its_kind(self):
        ledger = MemberLedger.from_tar([], 'gibson')
        ledger.members['etc'] = ledger.members['etc/hosts'] = \
            Meta(0o555, 0, 0, 'root', 'root', self.WHEN, {}, True)
        directory = tarfile.TarInfo('gibson/etc')
        directory.type = tarfile.DIRTYPE
        ledger.dress(directory, 'etc')
        self.assertEqual((directory.mode, directory.mtime),
                         (0o555, self.WHEN))
        # not a directory: left as it is, but for its names
        plain = tarfile.TarInfo('gibson/etc/hosts')
        plain.mode, plain.uid, plain.uname = 0o600, 1002, 'razor'
        ledger.dress(plain, 'etc/hosts')
        self.assertEqual((plain.mode, plain.uid, plain.uname),
                         (0o600, 1002, ''))
        # nor is what the archive did not have
        new = tarfile.TarInfo('gibson/checksums')
        new.mode = 0o644
        self.assertEqual(ledger.dress(new, 'checksums').mode, 0o644)

    def test_a_tree_is_given_back_what_its_paths_came_with(self):
        # and what it did not come with is left as it is, as a whole run
        # in MemberMetadataTests does not show
        workdir = _workdir(self)
        root = join(workdir, 'sosreport-gibson')
        hosts, link, new, outside = (
            join(root, 'hosts'), join(root, 'outside'), join(root, 'new'),
            join(workdir, 'outside'))
        os.makedirs(root)
        for path in (hosts, outside):
            with open(path, 'w', encoding='utf-8') as f:
                f.write('hack the planet\n')
        os.symlink(outside, link)
        os.chmod(hosts, 0o604)
        os.chmod(outside, 0o640)
        for path in (hosts, link, root):
            os.utime(path, (self.WHEN, self.WHEN), follow_symlinks=False)
        ledger = MemberLedger.from_tree(root)
        os.chmod(hosts, 0o600)
        for path in (hosts, new):
            with open(path, 'a', encoding='utf-8') as f:
                f.write('again\n')
        self.assertEqual(ledger.restore(root), 0)
        self.assertEqual(stat.S_IMODE(os.stat(hosts).st_mode), 0o604)
        for path in (hosts, link, root):
            self.assertEqual(os.lstat(path).st_mtime, self.WHEN, path)
        self.assertNotEqual(os.stat(new).st_mtime, self.WHEN)
        # a link is not followed out of the tree
        self.assertEqual(stat.S_IMODE(os.stat(outside).st_mode), 0o640)
        self.assertNotEqual(os.stat(outside).st_mtime, self.WHEN)


class MemberMetadataTests(unittest.TestCase):
    """What an archive's members come with, their modes, owners, times and
    SELinux contexts, is what the archive cleaned from them is written
    with, under whatever names cleaning gave them, with owner names as the
    maps write them."""

    WHEN = MemberLedgerTests.WHEN
    CERT = _ArchiveFixture.CERT
    D, F, L = tarfile.DIRTYPE, tarfile.REGTYPE, tarfile.SYMTYPE
    MEMBERS = (
        ('', D, 0o750, 0, 'root', None),
        ('etc', D, 0o555, 0, 'root', None),
        ('etc/hosts', F, 0o644, 0, 'root',
         '10.0.0.1 crash-override.example.com crash-override\n'),
        ('etc/gshadow', F, 0o000, 0, 'root', 'root:::\n'),
        ('etc/crash-override.conf', L, 0o777, 0, 'root', 'hosts'),
        ('etc/pki', D, 0o755, 0, 'root', None),
        ('etc/pki/site.pem', F, 0o444, 1001, 'dade', CERT),
        ('usr', D, 0o755, 0, 'root', None),
        ('usr/bin', D, 0o755, 0, 'root', None),
        ('usr/bin/su', F, 0o4755, 0, 'root', 'su\n'),
        ('tmp', D, 0o1777, 0, 'root', None),
        ('home', D, 0o755, 0, 'root', None),
        ('home/dade', D, 0o700, 1001, 'dade', None),
        ('home/dade/notes', F, 0o600, 1001, 'dade', 'dade was here\n'),
        ('home/razor', D, 0o700, 1002, 'razor', None),
        ('var', D, 0o755, 0, 'root', None),
        ('var/lib', D, 0o755, 0, 'root', None),
        ('var/lib/resolved', F, 0o640, 193, 'systemd-resolve', 'up\n'),
        ('var/log', D, 0o755, 0, 'root', None),
        ('var/log/crash-override.example.com.log', F, 0o600, 0, 'root',
         'up\n'),
        ('sos_logs', D, 0o700, 0, 'root', None),
        ('sos_commands', D, 0o755, 0, 'root', None),
        ('sos_commands/host', D, 0o755, 0, 'root', None),
        ('sos_commands/host/crash-override.example.com', D, 0o750, 0,
         'root', None),
        ('sos_commands/host/crash-override.example.com/hostname', F, 0o640,
         0, 'root', 'crash-override\n'),
    )
    # what the paths named after the host or the user are written as
    RENAMED = {
        'etc/crash-override.conf': 'etc/host0.conf',
        'etc/pki/site.pem': 'etc/pki/site.pem.text',
        'home/dade': 'home/obfuscateduser0',
        'home/dade/notes': 'home/obfuscateduser0/notes',
        'var/log/crash-override.example.com.log':
            'var/log/host0.obfuscateddomain0.com.log',
        'sos_commands/host/crash-override.example.com':
            'sos_commands/host/host0.obfuscateddomain0.com',
        'sos_commands/host/crash-override.example.com/hostname':
            'sos_commands/host/host0.obfuscateddomain0.com/hostname',
    }

    def _cleaner(self, workdir, target, **opts):
        cleaner, _ = _in_place_cleaner(
            self, join(workdir, 'run'), start=False, quiet=True, jobs=1,
            domains=['example.com'], usernames=['dade'], **opts)
        cleaner.set_target_path(target)
        return cleaner

    def _clean(self, cleaner, as_sos_clean=False):
        """Run ``cleaner``, as report and collect do, or ``as_sos_clean``
        does, which writes the result beside the cleaner's mapping file. A
        stand-in for openssl converts certificates, whether this host has
        it or not.
        """
        if as_sos_clean:
            _as_sos_clean(cleaner, cleaner.opts.target)
        with mock.patch.object(FileEngine, 'certificate_text',
                               return_value=_ArchiveFixture.CERT_TEXT), \
                mock.patch.object(FileEngine,
                                  'certificate_to_text',
                                  _certificate_to_text), \
                mock.patch.object(SoSCleaner, 'write_cleaner_log'), \
                mock.patch.object(SoSCleaner, 'cleanup'), \
                mock.patch('sos.cleaner.is_executable', return_value=True):
            return cleaner.execute()

    def _wrapped(self, workdir, packed, log='collected\n'):
        """A collect tarball of one node, whose tarball is ``packed``"""
        target = join(workdir, 'sos-collector-zerocool.tar.xz')
        _craft_tarball(target, 'sos-collector-zerocool', (
            ('', self.D, 0o700, 0, 'root', None),
            ('sos_logs', self.D, 0o750, 0, 'root', None),
            ('sos_logs/sos.log', self.F, 0o600, 0, 'root', log),
            ('sosreport-gibson.tar.xz', self.F, 0o640, 0, 'root', packed),
        ), self.WHEN)
        return target

    def _assert_written_as_collected(self, written, members=MEMBERS):
        """Each of ``members`` is in ``written``, ``{path: TarInfo}``,
        under the name cleaning gave it, with what it came with."""
        self.assertEqual(len(written), len(members), sorted(written))
        names = {'root': 'root', 'dade': 'obfuscateduser0', 'razor': '',
                 'systemd-resolve': 'systemd-resolve'}
        for name, kind, mode, uid, uname, _ in members:
            info = written.get(self.RENAMED.get(name, name))
            self.assertIsNotNone(info, name)
            self.assertEqual(
                (info.mode, info.uid, info.gid, info.uname, info.gname,
                 info.mtime),
                (mode, uid, uid, names[uname], names[uname], self.WHEN),
                name)
            if kind != self.F or not name.endswith('.pem'):
                self.assertEqual(info.type, kind, name)
        hosts = written['etc/hosts'].pax_headers
        self.assertEqual(hosts['RHT.security.selinux'],
                         MemberLedgerTests.CONTEXT)
        self.assertEqual(hosts['atime'], f"{self.WHEN}.25")

    def test_a_tarball_is_written_with_what_its_members_came_with(self):
        workdir = _workdir(self)
        target = join(workdir, 'sosreport-gibson.tar.xz')
        _craft_tarball(target, 'sosreport-gibson', self.MEMBERS, self.WHEN)
        cleaner = self._cleaner(workdir, target)
        _, written = self._clean(cleaner)
        cleaner.finalize()
        headers = _headers(written[0])
        self._assert_written_as_collected(headers)
        self.assertFalse([n for n in headers if 'crash-override' in n])

    def test_a_directory_is_left_with_what_its_paths_came_with(self):
        workdir = _workdir(self)
        target = join(workdir, 'sosreport-gibson')
        self.addCleanup(_writable, target)
        _craft_tree(target, self.MEMBERS, self.WHEN)
        cleaner = self._cleaner(workdir, target)
        self._clean(cleaner)
        cleaner.finalize()
        for name, kind, mode, uid, _, _ in self.MEMBERS:
            now = os.lstat(join(target, self.RENAMED.get(name, name)))
            self.assertEqual(now.st_mtime, self.WHEN, name)
            if kind != self.L:
                self.assertEqual(stat.S_IMODE(now.st_mode), mode, name)
            # the certificate's text is a file the cleaner made
            if os.geteuid() == 0:
                self.assertEqual((now.st_uid, now.st_gid), (uid, uid), name)

    def test_copies_a_killed_run_left_in_a_directory_are_removed(self):
        workdir = _workdir(self)
        target = join(workdir, 'sosreport-gibson')
        os.makedirs(join(target, 'sos_logs'))
        os.makedirs(join(target, 'var', 'log'))
        # what a run stopped by SIGKILL left beside the files it cleaned,
        # and names that are no such copy
        left = ('.sos-clean-4242-k3_x9zqa', '.sos-clean-7-abcdefgh')
        kept = ('.sos-clean-notes', '.sos-clean-4242-short', 'messages',
                'sos-clean-4242-abcdefgh')
        for name in left + kept:
            with open(join(target, 'var', 'log', name), 'w',
                      encoding='utf-8') as f:
                f.write('crash-override.example.com up\n')
        # a dry run leaves the target as it is
        dry = DataDirArchive(target, workdir, False, 'obfuscate')
        dry.read_only = True
        dry.extract()
        self.assertEqual(len(os.listdir(join(target, 'var', 'log'))), 6)
        cleaner = self._cleaner(workdir, target)
        with self.assertLogs('sos', level='INFO') as logs:
            self._clean(cleaner)
        cleaner.finalize()
        self.assertEqual(sorted(os.listdir(join(target, 'var', 'log'))),
                         sorted(kept))
        self.assertEqual(len([line for line in logs.output
                              if 'Removed 2 cleaned copies' in line]), 1)

    @unittest.skipIf(os.getuid() == 0, 'root reads any file')
    def test_a_directory_target_is_read_before_prep_as_it_is_cleaned(self):
        # its only file that names the domain lacks owner read
        workdir = _workdir(self)
        target = join(workdir, 'sosreport-gibson')
        os.makedirs(join(target, 'sos_logs'))
        _write_tree(target, {
            'hostname': 'gibson\n',
            'etc/hosts': '10.77.13.21 gibson.ellingson.com gibson\n',
            'var/log/messages': 'dade from gibson.ellingson.com\n'})
        os.chmod(join(target, 'etc', 'hosts'), 0)
        self.addCleanup(_writable, target)
        cleaner = self._cleaner(workdir, target)
        self._clean(cleaner, as_sos_clean=True)
        # moved under its obfuscated name, with its modes
        moved, = [join(workdir, 'run', name)
                  for name in os.listdir(join(workdir, 'run'))
                  if name.startswith('sosreport-') and
                  os.path.isdir(join(workdir, 'run', name))]
        self.addCleanup(_writable, moved)
        self.assertNotIn('gibson', moved)
        self.assertEqual(
            stat.S_IMODE(os.stat(join(moved, 'etc', 'hosts')).st_mode), 0)
        os.chmod(join(moved, 'etc', 'hosts'), 0o600)
        for name in ('etc/hosts', 'var/log/messages'):
            with open(join(moved, name), encoding='utf-8') as f:
                self.assertNotIn('ellingson', f.read(), name)
        self.assertIn('ellingson.com',
                      cleaner.parsers[0].mapping.dataset)

    @unittest.skipIf(os.getuid() == 0, 'root reads any file')
    def test_a_directory_target_is_set_up_once(self):
        # as a collect directory is, for its nodes and again for itself:
        # its ledger has the modes it came with, not those the cleaner gave
        workdir = _workdir(self)
        target = join(workdir, 'sos-collector-gibson')
        _write_tree(target, {'sos_logs/ui.log': 'collected\n'})
        os.chmod(join(target, 'sos_logs', 'ui.log'), 0o400)
        self.addCleanup(_writable, target)
        archive = DataDirArchive(target, workdir, False, 'obfuscate')
        archive.extract()
        archive.extract()
        self.assertEqual(
            stat.S_IMODE(archive.ledger.meta('sos_logs/ui.log').mode),
            0o400)
        self.assertEqual(
            stat.S_IMODE(os.stat(join(target, 'sos_logs', 'ui.log')).st_mode),
            0o600)

    def test_a_directory_target_given_up_is_given_back_its_modes(self):
        # an error no step catches, after pass two rewrote its files
        workdir = _workdir(self)
        target = join(workdir, 'sosreport-gibson')
        os.makedirs(join(target, 'sos_logs'))
        _write_tree(target, {
            'etc/hosts': '10.0.0.1 crash-override.example.com\n'})
        os.chmod(join(target, 'etc', 'hosts'), 0o444)
        self.addCleanup(_writable, target)
        cleaner = self._cleaner(workdir, target)
        with mock.patch.object(ArchiveRun, 'report_misses',
                               side_effect=ValueError('cookie')), \
                mock.patch.object(cleaner, 'ui_error') as mr_the_plague, \
                self.assertRaises(SystemExit):
            self._clean(cleaner, as_sos_clean=True)
        with open(join(target, 'etc', 'hosts'), encoding='utf-8') as f:
            self.assertNotIn('crash-override', f.read())
        self.assertEqual(
            stat.S_IMODE(os.stat(join(target, 'etc', 'hosts')).st_mode),
            0o444)
        self.assertIn('is only partly cleaned',
                      mr_the_plague.call_args.args[0])

    def test_a_link_out_of_a_directory_target_is_not_followed(self):
        workdir = _workdir(self)
        target = join(workdir, 'sosreport-gibson')
        outside = join(workdir, 'outside')
        os.makedirs(join(target, 'sos_logs'))
        os.makedirs(outside)
        os.chmod(outside, 0o500)
        os.symlink(outside, join(target, 'elsewhere'))
        cleaner = self._cleaner(workdir, target)
        self._clean(cleaner)
        cleaner.finalize()
        self.assertEqual(stat.S_IMODE(os.stat(outside).st_mode), 0o500)

    def test_a_directory_moved_by_sos_clean_is_given_back_its_modes(self):
        workdir = _workdir(self)
        target = join(workdir, 'sosreport-gibson')
        os.makedirs(join(target, 'sos_logs'))
        _write_tree(target, {
            'etc/hosts': '10.0.0.1 crash-override.example.com\n'})
        _write_tree(target, {'etc/gshadow': 'root:::\n'})
        os.chmod(join(target, 'etc', 'gshadow'), 0)
        os.chmod(join(target, 'etc'), 0o555)
        for path in ('etc/hosts', 'etc/gshadow', 'etc', 'sos_logs', ''):
            os.utime(join(target, path), (self.WHEN, self.WHEN))
        moved = join(workdir, 'run', 'sosreport-gibson')
        self.addCleanup(_writable, target)
        self.addCleanup(_writable, moved)
        cleaner = self._cleaner(workdir, target)
        self._clean(cleaner, as_sos_clean=True)
        self.assertFalse(os.path.exists(target))
        self.assertEqual(stat.S_IMODE(os.stat(join(moved, 'etc')).st_mode),
                         0o555)
        self.assertEqual(
            stat.S_IMODE(os.stat(join(moved, 'etc', 'gshadow')).st_mode), 0)
        for path in ('etc/hosts', 'etc/gshadow', 'etc', ''):
            self.assertEqual(os.stat(join(moved, path)).st_mtime, self.WHEN,
                             path)

    def test_a_directory_cleaned_again_is_moved_beside_the_first(self):
        workdir = _workdir(self)
        target = join(workdir, 'sosreport-gibson')
        _write_tree(target, {
            'etc/hosts': '10.0.0.1 crash-override.example.com\n',
            'sos_logs/sos.log': 'quiet\n'})
        # what cleaning the same directory wrote before
        first = join(workdir, 'run', 'sosreport-gibson')
        _write_tree(first, {'etc/hosts': 'cleaned before\n'})
        cleaner = self._cleaner(workdir, target)
        self._clean(cleaner, as_sos_clean=True)
        self.assertFalse(os.path.exists(target))
        self.assertEqual(sorted(os.listdir(first)), ['etc'])
        with open(join(workdir, 'run', 'sosreport-gibson-1', 'etc', 'hosts'),
                  encoding='utf-8') as f:
            self.assertNotIn('crash-override', f.read())

    def test_a_full_disk_while_extracting_fails_the_run(self):
        workdir = _workdir(self)
        report = join(workdir, 'sosreport-gibson.tar.xz')
        _craft_tarball(report, 'sosreport-gibson', self.MEMBERS, self.WHEN)
        with open(report, 'rb') as f:
            collect = self._wrapped(workdir, f.read())

        def no_space(archive):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

        for number, target in enumerate((report, collect)):
            cleaner = self._cleaner(join(workdir, str(number)), target)
            cleaner.in_place = False
            cleaner.from_cmdline = False
            with self.subTest(target=os.path.basename(target)), \
                    mock.patch.object(SoSObfuscationArchive, 'extract_self',
                                      no_space), \
                    mock.patch.object(SoSCleaner, 'cleanup') as cleanup, \
                    self.assertLogs('sos_ui', level='ERROR') as logs:
                with self.assertRaises(SystemExit) as stop:
                    cleaner.execute()
                self.assertEqual(stop.exception.code, 4)
                cleanup.assert_called_once_with()
                self.assertIn('No space left on device', '\n'.join(
                    logs.output))

    # a directory sos report --pack-dir packed into proc/fs.tar
    PACKED = (
        ('', D, 0o555, 0, 'root', None),
        ('nfsd', D, 0o555, 0, 'root', None),
        ('nfsd/exports', F, 0o444, 0, 'root',
         '/srv crash-override.example.com(ro)\n'),
        ('crash-override.example.com', D, 0o500, 0, 'root', None),
        ('crash-override.example.com/stats', F, 0o400, 1001, 'dade',
         'dade on crash-override\n'),
        ('peer', L, 0o777, 0, 'root', 'crash-override.example.com/stats'),
    )

    def _packed_report(self, workdir, top='fs', packed=None):
        """MEMBERS, with PACKED packed under ``top`` into proc/fs.tar, or
        ``packed`` there, and the manifest that lists it."""
        if packed is None:
            inner = join(workdir, 'inner.tar')
            _craft_tarball(inner, top, self.PACKED, self.WHEN,
                           compression=None)
            with open(inner, 'rb') as f:
                packed = f.read()
            os.remove(inner)
        manifest = json.dumps({'components': {'report': {
            'packed_dirs': ['/proc/fs']}}})
        return self.MEMBERS + (
            ('proc', self.D, 0o555, 0, 'root', None),
            ('proc/fs.tar', self.F, 0o640, 0, 'root', packed),
            ('sos_reports', self.D, 0o700, 0, 'root', None),
            ('sos_reports/manifest.json', self.F, 0o600, 0, 'root',
             manifest),
        )

    def _clean_packed(self, workdir, kind, **report):
        """Clean the report of ``_packed_report()`` as the ``kind`` of
        target, 'tarball', 'directory', or 'collect' for the node of a sos
        collect tarball, and return the cleaner and ``{path: TarInfo}`` of
        what was written, with the bytes of proc/fs.tar if it was."""
        members = self._packed_report(workdir, **report)
        if kind == 'tarball':
            target = join(workdir, 'sosreport-gibson.tar.xz')
            _craft_tarball(target, 'sosreport-gibson', members, self.WHEN)
        elif kind == 'collect':
            node = join(workdir, 'node.tar.xz')
            _craft_tarball(node, 'sosreport-gibson', members, self.WHEN)
            with open(node, 'rb') as f:
                target = self._wrapped(workdir, f.read())
            os.remove(node)
        else:
            target = join(workdir, 'sosreport-gibson')
            _craft_tree(target, members, self.WHEN)
            self.addCleanup(_writable, target)
            self.addCleanup(_writable, join(workdir, 'run'))
        cleaner = self._cleaner(workdir, target, compression_type='xz')
        self._clean(cleaner, as_sos_clean=True)
        run = join(workdir, 'run')
        packed = None
        if kind != 'directory':
            written = [n for n in os.listdir(run) if n.endswith('.tar.xz')]
            self.assertEqual(len(written), 1, written)
            written = join(run, written[0])
            if kind == 'collect':
                with tarfile.open(written) as tar:
                    nodes = [member for member in tar.getmembers()
                             if member.name.endswith('.tar.xz')]
                    self.assertEqual(len(nodes), 1)
                    written = join(workdir, 'node-out.tar.xz')
                    with open(written, 'wb') as f:
                        f.write(tar.extractfile(nodes[0]).read())
            headers = _headers(written)
            if 'proc/fs.tar' in headers:
                with tarfile.open(written) as tar:
                    packed = tar.extractfile(
                        headers['proc/fs.tar']).read()
        else:
            moved = join(run, 'sosreport-gibson')
            headers = {}
            for dirpath, dirs, files in os.walk(moved):
                for name in dirs + files:
                    path = join(dirpath, name)
                    info = os.lstat(path)
                    headers[os.path.relpath(path, moved)] = mock.Mock(
                        mode=stat.S_IMODE(info.st_mode),
                        mtime=info.st_mtime)
            if os.path.isfile(join(moved, 'proc', 'fs.tar')):
                with open(join(moved, 'proc', 'fs.tar'), 'rb') as f:
                    packed = f.read()
        return cleaner, headers, packed

    def test_a_packed_directory_is_cleaned_and_packed_again(self):
        renamed = 'host0.obfuscateddomain0.com'
        for kind in ('tarball', 'directory', 'collect'):
            workdir = _workdir(self)
            with self.subTest(kind=kind):
                cleaner, headers, packed = self._clean_packed(workdir, kind)
                self.assertEqual(cleaner.results.failed_files, [])
                self.assertFalse([name for name in headers
                                  if name.startswith('proc/fs/')])
                self.assertEqual((headers['proc/fs.tar'].mode,
                                  headers['proc/fs.tar'].mtime),
                                 (0o640, self.WHEN))
                inner = join(workdir, 'fs-out.tar')
                with open(inner, 'wb') as f:
                    f.write(packed)
                written = _headers(inner)
                self.assertEqual(sorted(written), [
                    '', renamed, f"{renamed}/stats", 'nfsd', 'nfsd/exports',
                    'peer'])
                self.assertTrue(all(info.name.startswith('fs')
                                    for info in written.values()))
                for name, _, mode, uid, uname, _ in self.PACKED:
                    info = written[name.replace('crash-override.example.com',
                                                renamed)]
                    self.assertEqual(
                        (info.mode, info.uid, info.uname, info.mtime),
                        (mode, uid, 'obfuscateduser0' if uname == 'dade'
                         else uname, self.WHEN), name)
                self.assertEqual(written['peer'].linkname,
                                 f"{renamed}/stats")
                with tarfile.open(inner) as tar:
                    text = ''.join(
                        tar.extractfile(info).read().decode()
                        for info in tar.getmembers() if info.isfile())
                for raw in ('crash-override', 'example.com', 'dade'):
                    self.assertNotIn(raw, text)
                self.assertIn('host0', text)

    def test_a_name_only_a_packed_directory_holds_is_found(self):
        inner = tempfile.mktemp(dir=_workdir(self))
        _craft_tarball(inner, 'fs', (
            ('', self.D, 0o555, 0, 'root', None),
            ('exports', self.F, 0o444, 0, 'root',
             '/srv cereal.example.com(ro)\n'),
        ), self.WHEN, compression=None)
        with open(inner, 'rb') as f:
            inner = f.read()
        for kind in ('tarball', 'collect'):
            workdir = _workdir(self)
            with self.subTest(kind=kind):
                cleaner, _, packed = self._clean_packed(workdir, kind,
                                                        packed=inner)
                self.assertFalse(cleaner.incomplete)
                with open(join(workdir, 'fs-out.tar'), 'wb') as f:
                    f.write(packed)
                with tarfile.open(join(workdir, 'fs-out.tar')) as tar:
                    text = tar.extractfile('fs/exports').read().decode()
                self.assertRegex(text, r'^/srv host\d+\.obfuscateddomain'
                                       r'\d+\.com\(ro\)\n$')

    def test_a_dry_run_of_a_directory_scans_its_packed_directories(self):
        # as a real run, which unpacks them in the directory to clean them,
        # or a dry run of a tarball, which unpacks them in its extraction
        inner = tempfile.mktemp(dir=_workdir(self))
        _craft_tarball(inner, 'fs', (
            ('', self.D, 0o555, 0, 'root', None),
            ('exports', self.F, 0o444, 0, 'root',
             '/srv cereal.example.com(ro)\n'),
        ), self.WHEN, compression=None)
        with open(inner, 'rb') as f:
            inner = f.read()
        proposed = []
        for kind in ('tarball', 'directory'):
            workdir = _workdir(self)
            members = self._packed_report(workdir, packed=inner)
            target = join(workdir, 'sosreport-gibson')
            if kind == 'tarball':
                target += '.tar.xz'
                _craft_tarball(target, 'sosreport-gibson', members,
                               self.WHEN)
            else:
                _craft_tree(target, members, self.WHEN)
                self.addCleanup(_writable, target)
            with self.subTest(kind=kind), \
                    mock.patch.object(SoSCleaner, 'dry_run',
                                      return_value=True,
                                      new_callable=mock.PropertyMock):
                cleaner = self._cleaner(workdir, target)
                path = self._clean(cleaner, as_sos_clean=True)
                with open(path, encoding='utf-8') as f:
                    proposal = json.load(f)
                self.assertEqual(
                    proposal['dry_run']['hostname_map']['first_seen']
                    ['cereal.example.com'],
                    'sosreport-gibson/proc/fs/exports')
                proposed.append(proposal['maps'])
                if kind == 'directory':
                    self.assertEqual(os.listdir(join(target, 'proc')),
                                     ['fs.tar'])
                    self.assertEqual(
                        os.listdir(join(workdir, 'run', 'tmp', 'cleaner')),
                        [])
        self.assertEqual(proposed[0], proposed[1])

    def test_names_of_one_file_cleaned_alike_are_written_as_one(self):
        members = (
            ('', self.D, 0o750, 0, 'root', None),
            ('var', self.D, 0o755, 0, 'root', None),
            ('var/log', self.D, 0o755, 0, 'root', None),
            ('var/log/peer', self.F, 0o644, 0, 'root',
             '10.0.0.9 crash-override.example.com\n'),
            # one renamed, and one --skip-cleaning-files leaves as it is
            ('var/log/crash-override.example.com', tarfile.LNKTYPE, 0o644,
             0, 'root', 'var/log/peer'),
            ('installed-rpms', tarfile.LNKTYPE, 0o644, 0, 'root',
             'var/log/peer'),
        )
        link = os.link

        def across(source, dest):
            if f"{os.sep}.sos-link-" in dest:
                raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
            return link(source, dest)

        for fails in (False, True):
            workdir = _workdir(self)
            target = join(workdir, 'sosreport-gibson.tar.xz')
            _craft_tarball(target, 'sosreport-gibson', members, self.WHEN)
            cleaner = self._cleaner(workdir, target,
                                    skip_cleaning_files=['installed-rpms'])
            with self.subTest(fails=fails), \
                    mock.patch('sos.cleaner.archives.os.link',
                               across if fails else link):
                _, written = self._clean(cleaner)
                cleaner.finalize()
                with tarfile.open(written[0]) as tar:
                    infos = {m.name.split('/', 1)[1]: m
                             for m in tar.getmembers() if '/' in m.name}
                    text = {name: tar.extractfile(m).read().decode()
                            for name, m in infos.items()
                            if m.isfile() or m.islnk()}
                renamed = [n for n in infos if n.startswith('var/log/host')]
                self.assertEqual(len(renamed), 1, sorted(infos))
                self.assertEqual(sorted(infos), sorted([
                    'var', 'var/log', 'var/log/peer', renamed[0],
                    'installed-rpms']))
                self.assertNotIn('10.0.0.9', text['var/log/peer'])
                self.assertEqual(text[renamed[0]], text['var/log/peer'])
                self.assertNotEqual(text['installed-rpms'],
                                    text['var/log/peer'])
                self.assertTrue(infos['installed-rpms'].isfile())
                links = {name: m.linkname.split('/', 1)[1]
                         for name, m in infos.items() if m.islnk()}
                # the name packed second is the link
                self.assertEqual(links, {} if fails else
                                 {'var/log/peer': renamed[0]})

    def _collect_of(self, workdir, members):
        """A sos collect tarball with one node, sosreport-gibson, of
        ``members``, each ``(name, type, data)``, a link's data its
        target"""
        node = io.BytesIO()
        with tarfile.open(fileobj=node, mode='w:xz') as tar:
            for name, kind, data in members:
                info = tarfile.TarInfo(f"sosreport-gibson/{name}".rstrip('/'))
                info.type, info.mtime = kind, self.WHEN
                info.mode = 0o755 if kind == self.D else 0o644
                body = None
                if kind in (tarfile.LNKTYPE, self.L):
                    info.linkname = data
                elif kind == self.F:
                    body = data.encode()
                    info.size = len(body)
                tar.addfile(info, io.BytesIO(body) if body else None)
        return self._wrapped(workdir, node.getvalue())

    def test_a_node_s_hard_links_and_files_written_twice_are_scanned(self):
        members = (
            ('', self.D, None), ('etc', self.D, None),
            ('etc/hosts', self.F, '10.0.0.1 crash-override.example.com\n'),
            ('var', self.D, None), ('var/log', self.D, None),
            ('var/log/peer', self.F, 'peer zerocool.example.com\n'),
            # its name, a host's, is nowhere else, and so are those of
            # the other two: the stream gives the file once for all three
            ('var/log/plague.example.com', tarfile.LNKTYPE,
             'sosreport-gibson/var/log/peer'),
            ('var/log/joey.example.com', tarfile.LNKTYPE,
             'sosreport-gibson/var/log/peer'),
            ('var/log/nikon.example.com', tarfile.LNKTYPE,
             'sosreport-gibson/var/log/peer'),
            # an extraction keeps the last
            ('var/log/last', self.F, 'old acidburn.example.com\n'),
            ('var/log/last', self.F, 'new razor.example.com\n'),
            # a link over a file, to a host found nowhere else
            ('var/log/turn', self.F, 'old\n'),
            ('var/log/turn', self.L, 'cereal.example.com'),
        )
        link = os.link

        def gone_first(source, dest):
            # as when a scanner removed the file before its link came: the
            # reader's own link, not one to what it wrote again
            if f"{os.sep}scan-" in dest and \
                    f"{os.sep}parts{os.sep}" not in source:
                raise FileNotFoundError(errno.ENOENT, 'gone')
            return link(source, dest)

        scan = FileEngine.scan_arc_file
        replaced = {}

        def slow(engine, path, result):
            # the file the link replaces is not scanned before it comes,
            # and is not replaced while it is
            if path.endswith('turn'):
                time.sleep(0.5)
                if os.path.islink(path):
                    with open(replaced['at'], 'w', encoding='utf-8'):
                        pass
            return scan(engine, path, result)

        for gone in (False, True):
            workdir = _workdir(self)
            target = self._collect_of(workdir, members)
            cleaner = self._cleaner(workdir, target, compression_type='xz')
            replaced['at'] = join(workdir, 'replaced')
            with self.subTest(gone=gone), \
                    mock.patch('sos.cleaner.engine.collect.os.link',
                               gone_first if gone else link), \
                    mock.patch.object(FileEngine, 'scan_arc_file', slow):
                self._clean(cleaner, as_sos_clean=True)
                self.assertFalse(cleaner.incomplete)
                self.assertFalse(os.path.exists(replaced['at']))
                written = [n for n in os.listdir(join(workdir, 'run'))
                           if n.endswith('.tar.xz')]
                with tarfile.open(join(workdir, 'run', written[0])) as tar:
                    node = [m for m in tar.getmembers()
                            if m.name.endswith('.tar.xz')][0]
                    node = io.BytesIO(tar.extractfile(node).read())
                with tarfile.open(fileobj=node) as tar:
                    text = {m.name.split('/', 1)[1]:
                            tar.extractfile(m).read().decode()
                            for m in tar.getmembers()
                            if m.isfile() or m.islnk()}
                    links = {m.name.split('/', 1)[1]: m.linkname
                             for m in tar.getmembers() if m.issym()}
                peer = text.pop('var/log/peer')
                self.assertRegex(peer, r'^peer host\d+\.obfuscateddomain\d+'
                                       r'\.com\n$')
                self.assertRegex(text.pop('var/log/last'), r'^new host\d+\.')
                text.pop('etc/hosts')
                # the links, renamed, with what their file was cleaned to
                self.assertEqual(len(text), 3)
                for name, linked in text.items():
                    self.assertRegex(name, r'^var/log/host\d+\.'
                                           r'obfuscateddomain\d+\.com$')
                    self.assertEqual(linked, peer)
                self.assertNotIn('razor', peer)
                self.assertRegex(links['var/log/turn'],
                                 r'^host\d+\.obfuscateddomain\d+\.com$')

    def test_a_member_a_node_skips_is_said_once(self):
        members = (('', self.D, None), ('etc', self.D, None),
                   ('etc/hosts', self.F, '10.0.0.1 crash-override\n'),
                   ('etc/host.conf', self.L, '/etc/host.conf'))
        for dry in (False, True):
            workdir = _workdir(self)
            target = self._collect_of(workdir, members)
            cleaner = self._cleaner(workdir, target, compression_type='xz')
            with self.subTest(dry=dry), \
                    mock.patch.object(SoSCleaner, 'dry_run', return_value=dry,
                                      new_callable=mock.PropertyMock), \
                    self.assertLogs('sos', level='WARNING') as logs:
                self._clean(cleaner, as_sos_clean=True)
            said = [line for line in logs.output
                    if 'skipping tar member' in line]
            self.assertEqual(len(said), 1, said)
            self.assertIn('etc/host.conf', said[0])

    def test_a_packed_directory_that_cannot_be_unpacked_is_removed(self):
        through = tempfile.mktemp(dir=_workdir(self))
        _craft_tarball(through, 'fs', (
            ('', self.D, 0o755, 0, 'root', None),
            ('up', self.L, 0o777, 0, 'root', '../..'),
            ('up/etc/hosts', self.F, 0o644, 0, 'root', 'overwritten\n'),
        ), self.WHEN, compression=None)
        with open(through, 'rb') as f:
            through = f.read()
        # not a tarball, one whose members are not all in fs/, and one
        # that writes through a link of its own
        for report in ({'packed': b'garbage'}, {'top': 'nfsd'},
                       {'packed': through}):
            for kind in ('tarball', 'collect'):
                workdir = _workdir(self)
                with self.subTest(kind=kind, **report):
                    cleaner, headers, packed = self._clean_packed(
                        workdir, kind, **report)
                    self.assertIsNone(packed)
                    self.assertEqual(cleaner.results.failed_files,
                                     ['proc/fs.tar'])
                    self.assertEqual(
                        sorted(name for name in headers
                               if name.startswith('proc')), ['proc'])
                    # the archive's own, cleaned, and not what came through
                    self.assertNotEqual(headers['etc/hosts'].size,
                                        len('overwritten\n'))

    def test_a_collect_tarball_is_written_with_what_its_members_came_with(
            self):
        workdir = _workdir(self)
        node = join(workdir, 'node.tar.xz')
        _craft_tarball(node, 'sosreport-gibson', self.MEMBERS, self.WHEN)
        with open(node, 'rb') as f:
            target = self._wrapped(workdir, f.read(),
                                   'collected crash-override.example.com\n')
        cleaner = self._cleaner(workdir, target, compression_type='xz')
        self._clean(cleaner, as_sos_clean=True)
        written = [n for n in os.listdir(join(workdir, 'run'))
                   if n.endswith('.tar.xz')]
        self.assertEqual(len(written), 1, written)
        headers = _headers(join(workdir, 'run', written[0]))
        for name, mode in (('', 0o700), ('sos_logs', 0o750),
                           ('sos_logs/sos.log', 0o600)):
            self.assertEqual(
                (headers[name].mode, headers[name].uid,
                 headers[name].uname, headers[name].mtime),
                (mode, 0, 'root', self.WHEN), name)
        nodes = [n for n in headers if n.startswith('sosreport-')]
        self.assertEqual(len(nodes), 1, nodes)
        info = headers[nodes[0]]
        self.assertEqual((info.mode, info.uid, info.uname, info.mtime),
                         (0o640, 0, 'root', self.WHEN))
        with tarfile.open(join(workdir, 'run', written[0])) as tar:
            with open(join(workdir, 'node-out.tar.xz'), 'wb') as f:
                f.write(tar.extractfile(info).read())
        self._assert_written_as_collected(
            _headers(join(workdir, 'node-out.tar.xz')))
