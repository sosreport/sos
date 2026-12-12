# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import collections
import contextlib
import errno
import fnmatch
import io
import json
import logging
import lzma
import multiprocessing
import os
import stat
import re
import shutil
import signal
import tarfile
import time
import unittest
from os.path import join
from unittest import mock

import sos.cleaner.engine.collect
import sos.cleaner.engine.harvest
import sos.utilities
from sos.cleaner import SoSCleaner
from sos.cleaner.mapfile import MapFile
from sos.cleaner.exceptions import (CleanerFatalError, EXIT_FAILED,
                                    EXIT_INCOMPLETE)
from sos.cleaner.archives import extract_archive
from sos.cleaner.engine.collect import AHEAD, CollectScan
from sos.cleaner.engine import FileEngine, part_count
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.archives.sos import (SoSReportArchive, SoSReportDirectory,
                                      SoSCollectorArchive,
                                      SoSCollectorDirectory, node_tarballs)
from sos.cleaner.engine.pipeline import (ArchivePipeline, ArchiveRun,
                                         link_name)
from sos.cleaner.engine.workers import Children, Step
from tests.unittests.cleaner_tests.archive_member_tests import (_ESCAPES,
                                                                _escape_tar)
from tests.unittests.cleaner_tests.cleaner_utils import (_as_sos_clean,
                                                         _commit, _content,
                                                         _in_place_cleaner,
                                                         _leaving, _pack,
                                                         _stop_after,
                                                         _warn_then_return,
                                                         _workdir, _write_tree)


def _extracted_tops(top):
    """The top directories of the tarballs extracted under ``top``, the
    cleaner's own directory of its tmp dir."""
    return [name for where in os.listdir(top)
            if os.path.isdir(join(top, where))
            for name in os.listdir(join(top, where))
            if os.path.isdir(join(top, where, name))]


class NestedArchiveTests(unittest.TestCase):
    """A sos collect tarball is cleaned node by node, and nothing of a node
    that could not be cleaned is written; archive types are told apart by
    the target's own name and content."""

    NODES = (('acidburn', '10.0.0.2'), ('plague', '10.0.0.4'),
             ('zerocool', '10.0.0.3'))

    def _collect_dir(self, workdir, nodes=NODES):
        """An extracted sos collect tarball: one report tarball a node,
        and the collector's own log."""
        outer = join(workdir, 'sos-collector-gibson')
        os.makedirs(join(outer, 'sos_logs'))
        for node, address in nodes:
            root = join(workdir, f"sosreport-{node}")
            _write_tree(root, {'etc/hosts': f"{address} {node}.example.com\n"})
            _pack(root, join(outer, f"sosreport-{node}.tar.xz"))
        _write_tree(outer, {'sos_logs/sos.log': 'collected from '
                            'plague.example.com at 10.0.0.4\n'})
        return outer

    def _clean(self, workdir, target, **opts):
        cleaner, _ = _in_place_cleaner(self, join(workdir, 'run'),
                                       start=False, quiet=True, jobs=1,
                                       domains=['example.com'], **opts)
        cleaner.set_target_path(target)
        return cleaner

    @staticmethod
    def _members(tarball):
        """``{member name: content}`` of the files in ``tarball``."""
        with tarfile.open(tarball) as tar:
            return {member.name: tar.extractfile(member).read().decode()
                    for member in tar.getmembers() if member.isfile()}

    def test_the_nodes_of_a_collect_hold_no_file_open(self):
        workdir = _workdir(self)
        outer = self._collect_dir(workdir, nodes=tuple(
            (f"node{num}", f"10.0.1.{num}") for num in range(12)))
        before = len(os.listdir('/proc/self/fd'))
        nodes = SoSCollectorDirectory(outer, workdir, False,
                                      'obfuscate').get_nested_archives()
        self.assertEqual(len(nodes), 12)
        self.assertEqual(len(os.listdir('/proc/self/fd')), before)
        # one read before it is extracted opens it
        node3, = [node for node in nodes if 'node3' in node.archive_name]
        self.assertIn('10.0.1.3 ', node3.get_file_content('etc/hosts'))
        self.assertEqual(len(os.listdir('/proc/self/fd')), before + 1)

    def test_no_more_files_to_open_stops_the_run(self):
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        tarball = join(outer, 'sosreport-plague.tar.xz')
        full = OSError(errno.EMFILE, 'Too many open files')
        with mock.patch('tarfile.is_tarfile', side_effect=full):
            # not a node to leave out, nor a tarball taken for a directory
            with self.assertRaises(CleanerFatalError):
                node_tarballs(outer)
            with self.assertRaises(CleanerFatalError):
                SoSReportArchive.check_is_type(tarball)
            with self.assertRaises(CleanerFatalError):
                SoSReportArchive(tarball, workdir, False, 'obfuscate')

    def test_a_collect_preps_with_a_parser_disabled(self):
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        cleaner = self._clean(workdir, target,
                              disable_parsers=['username'])
        _, written = cleaner.execute()
        cleaner.finalize()
        for tarball in written:
            for name, content in self._members(tarball).items():
                self.assertNotIn('plague.example.com', content, name)

    def _clean_without_plague(self, **opts):
        """Clean a collect whose node plague cannot be packed.

        :returns:   The directory of the run, the cleaner, what it wrote and
                    the warnings it gave
        """
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        compress = SoSReportArchive.compress

        def crash(archive, method, threads=1):
            if 'plague' in archive.archive_path:
                raise PermissionError(13, 'Permission denied')
            return compress(archive, method, threads)

        cleaner = self._clean(workdir, target, **opts)
        with mock.patch.object(SoSReportArchive, 'compress', crash), \
                self.assertLogs('sos_ui', level='WARNING') as logs:
            _, written = cleaner.execute()
        cleaner.finalize()
        return workdir, cleaner, written, logs

    def test_a_node_that_fails_is_not_kept_as_a_binary_file(self):
        # a tarball would be, under a name of its own
        _, cleaner, written, _ = self._clean_without_plague(
            keep_binary_files=True)
        self.assertEqual(
            sorted(os.listdir(cleaner.nested_archive.extracted_path)),
            ['sos_logs'] + sorted(map(os.path.basename, written)))

    def test_the_checksums_of_collected_nodes_are_written_anew(self):
        # a collect's checksums no longer hold once its nodes are cleaned
        for packed in (True, False):
            workdir = _workdir(self)
            outer = self._collect_dir(workdir)
            _write_tree(outer, {
                'sosreport-acidburn.tar.xz.sha256': 'a' * 64 + '\n',
                'checksums/sosreport-plague.tar.xz.sha256': 'b' * 64 + '\n',
                'checksums/sosreport-zerocool.tar.xz.md5': 'c' * 32 + '\n'})
            target = outer
            if packed:
                target = f"{outer}.tar.xz"
                _pack(outer, target)
            cleaner = _as_sos_clean(
                self._clean(workdir, target, compression_type='xz'), target)
            with self.subTest(packed=packed), \
                    mock.patch.object(SoSCleaner, 'cleanup'), \
                    mock.patch.object(SoSCleaner, 'write_cleaner_log'), \
                    self.assertLogs('sos_ui', level='INFO') as logs:
                cleaner.execute()
            self.assertEqual(cleaner.results.failed_files, [])
            self.assertFalse([line for line in logs.output
                              if 'could not' in line or 'removed' in line])
            written, = [name for name in os.listdir(join(workdir, 'run'))
                        if name.endswith('-obfuscated.tar.xz')]
            with tarfile.open(join(workdir, 'run', written)) as tar:
                names = [member.name.split('/', 1)[1]
                         for member in tar.getmembers() if member.isfile()]
            nodes = sorted(name for name in names
                           if name.endswith('.tar.xz'))
            self.assertEqual(len(nodes), 3)
            self.assertEqual(
                sorted(name for name in names if 'sha256' in name or
                       name.endswith('.md5')),
                [f"checksums/{node}.sha256" for node in nodes])
            if not packed:
                self.assertEqual(os.listdir(join(outer, 'checksums')), [])
                self.assertFalse([name for name in os.listdir(outer)
                                  if name.endswith('.sha256')])

    def test_a_collect_cleaned_before_keeps_its_name(self):
        # its top directory too; it is never written over
        for where, written in (('run', 'sos-collector-gibson-obfuscated-1'),
                               ('', 'sos-collector-gibson-obfuscated')):
            with self.subTest(where=where):
                workdir = _workdir(self)
                outer = self._collect_dir(workdir)
                os.makedirs(join(workdir, 'run'))
                target = join(workdir, where,
                              'sos-collector-gibson-obfuscated.tar.xz')
                _pack(outer, target)
                cleaner = self._clean(join(workdir, 'staging'), target,
                                      compression_type='xz')
                cleaner.sys_tmp = join(workdir, 'run')
                _as_sos_clean(cleaner, target)
                with mock.patch.object(SoSCleaner, 'cleanup'), \
                        mock.patch.object(SoSCleaner, 'write_cleaner_log'), \
                        self.assertLogs('sos_ui', level='INFO'):
                    cleaner.execute()
                again = join(workdir, 'run', f"{written}.tar.xz")
                with tarfile.open(again) as tar:
                    tops = {member.name.split('/')[0]
                            for member in tar.getmembers()}
                self.assertEqual(tops, {'sos-collector-gibson-obfuscated'})
                self.assertTrue(os.path.isfile(target))

    def test_a_node_that_fails_is_not_written_as_collected(self):
        workdir, cleaner, written, logs = self._clean_without_plague()
        self.assertEqual(cleaner.left_out, ['sosreport-plague.tar.xz'])
        self.assertTrue(cleaner.incomplete)
        self.assertIn('1 of 3 reports could not be obfuscated',
                      cleaner.incomplete_msg())
        # every value was given before the node failed
        self.assertNotIn('may remain', cleaner.incomplete_msg())
        self.assertTrue(any('sosreport-plague.tar.xz could not be '
                            'obfuscated'
                            in line for line in logs.output))
        # what would be repacked: the two cleaned nodes and the
        # collector's log, and nothing of the node as it was collected
        packed = cleaner.nested_archive.extracted_path
        names = sorted(os.listdir(packed))
        self.assertEqual(len(names), 3, names)
        self.assertEqual(sorted(map(os.path.basename, written)), names[1:])
        self.assertFalse([name for name in names if 'plague' in name])
        # only a copy is removed, so none is kept
        self.assertFalse([d for d in os.listdir(join(workdir, 'run'))
                          if d.startswith('sos-left-out-')])
        for tarball in written:
            for name, content in self._members(tarball).items():
                self.assertNotIn('example.com', content, name)
        log = _content(join(packed, 'sos_logs/sos.log'))
        self.assertNotIn('plague', log)
        self.assertNotIn('10.0.0.4', log)

    def test_the_log_a_collect_ships_names_no_tmp_dir(self):
        tmpdir = join(_workdir(self), 'sos.q1w2e3r4')
        os.makedirs(tmpdir)
        cleaner = mock.Mock(tmpdir=tmpdir, sos_log_file=io.StringIO(
            "initialised empty FileCacheArchive at "
            f"'{tmpdir}/sos-collector-obfuscated'\n"))
        cleaner._log_beside.return_value = join(tmpdir, 'beside.log')
        SoSCleaner.write_cleaner_log(cleaner, archive=True)
        shipped, = cleaner._add_to_archive.call_args[0][:1]
        for path in (shipped, join(tmpdir, 'beside.log')):
            self.assertEqual(_content(path),
                             "initialised empty FileCacheArchive at "
                             "'sos-collector-obfuscated'\n")

    def test_a_stop_after_the_nodes_are_moved_restores_no_node(self):
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        run = ArchivePipeline.run

        def stopped(pipeline, *args, **kwargs):
            # the collect's own files, once its nodes are in place
            if pipeline.runs[0].archive is cleaner.nested_archive:
                raise KeyboardInterrupt
            return run(pipeline, *args, **kwargs)

        cleaner = self._clean(workdir, outer)
        heard = logging.Handler(level=logging.WARNING)
        records = []
        heard.emit = records.append
        logging.getLogger('sos_ui').addHandler(heard)
        self.addCleanup(logging.getLogger('sos_ui').removeHandler, heard)
        with mock.patch.object(ArchivePipeline, 'run', autospec=True,
                               side_effect=stopped), \
                _leaving() as _exit, \
                self.assertRaises(SystemExit):
            cleaner.execute()
        _exit.assert_called_with(130)
        self.assertEqual(len([name for name in os.listdir(outer)
                              if name.endswith('.tar.xz')]),
                         len(self.NODES))
        self.assertFalse([record.getMessage() for record in records
                          if 'could not be given back' in record.getMessage()])

    def test_a_plugin_word_of_one_node_is_kept_in_every_node(self):
        workdir = _workdir(self)
        outer = join(workdir, 'sos-collector-gibson')
        os.makedirs(join(outer, 'sos_logs'))
        manifest = json.dumps(
            {'components': {'report': {'plugins': {'samba': {}}}}})
        nodes = {
            'acidburn': {
                'etc/hosts': '10.0.0.2 acidburn.example.com\n',
                'sos_reports/manifest.json': manifest},
            'plague': {
                'etc/hosts': '10.0.0.4 plague.example.com\n'
                             '10.0.0.9 samba.example.com\n',
                'var/log/messages':
                    'samba: share up\nconnected to samba.example.com\n'}}
        for node, files in nodes.items():
            root = join(workdir, f"sosreport-{node}")
            _write_tree(root, files)
            _pack(root, join(outer, f"sosreport-{node}.tar.xz"))
        _write_tree(outer, {
            'sos_logs/sos.log': 'collected from plague.example.com\n'})
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        cleaner = self._clean(workdir, target)
        _, written = cleaner.execute()
        cleaner.finalize()
        members = {}
        for tarball in written:
            for name, content in self._members(tarball).items():
                members[name.split('/', 1)[1]] = content
        self.assertRegex(members['var/log/messages'],
                         r'^samba: share up\nconnected to host\d+\.'
                         r'obfuscateddomain\d+\.com\n$')

    def test_an_address_after_a_host_another_node_names_is_replaced(self):
        workdir = _workdir(self)
        outer = join(workdir, 'sos-collector-gibson')
        os.makedirs(join(outer, 'sos_logs'))
        nodes = {
            'acidburn': {
                'etc/hosts': '10.0.0.2 acidburn.example.com\n'
                             '10.0.0.7 jumpbox.example.com jumpbox\n'},
            'plague': {
                'etc/hosts': '10.0.0.4 plague.example.com\n',
                'var/log/messages':
                    'writing /var/log/remote/jumpbox.81.169.9.12.log\n'}}
        for node, files in nodes.items():
            root = join(workdir, f"sosreport-{node}")
            _write_tree(root, files)
            _pack(root, join(outer, f"sosreport-{node}.tar.xz"))
        _write_tree(outer, {'sos_logs/sos.log': 'collected\n'})
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        cleaner = self._clean(workdir, target)
        _, written = cleaner.execute()
        cleaner.finalize()
        members = {}
        for tarball in written:
            for name, content in self._members(tarball).items():
                members[name.split('/', 1)[1]] = content
        self.assertRegex(members['var/log/messages'],
                         r'^writing /var/log/remote/host\d+\.'
                         r'\d+\.\d+\.\d+\.\d+\.log\n$')
        self.assertNotIn('81.169.9.12', members['var/log/messages'])

    def test_clean_exits_non_zero_after_leaving_a_node_out(self):
        from sos.archive import TarFileArchive
        from sos.policies import Policy
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        cleaner = self._clean(workdir, target)
        extract = sos.cleaner.engine.pipeline.extract_archive

        def no_extract(path, tmpdir):
            if 'plague' in path:
                raise EOFError('Compressed file ended before the '
                               'end-of-stream marker was reached')
            return extract(path, tmpdir)

        def setup_archive(name=''):
            cleaner.archive = TarFileArchive(name, cleaner.tmpdir, Policy(),
                                             1, {'encrypt': False}, '/')

        cleaner.in_place = False
        cleaner.opts.compression_type = 'auto'
        with mock.patch.object(cleaner, 'setup_archive', setup_archive), \
                mock.patch.object(cleaner, 'write_cleaner_log'), \
                mock.patch('sos.cleaner.engine.pipeline.extract_archive',
                           no_extract), \
                mock.patch('sos.cleaner.engine.collect.extract_archive',
                           no_extract), \
                self.assertLogs('sos_ui', level='INFO') as logs, \
                self.assertRaises(SystemExit) as err:
            cleaner.execute()
        self.assertEqual(err.exception.code, EXIT_INCOMPLETE)
        self.assertEqual(cleaner.left_out, ['sosreport-plague.tar.xz'])
        written = [name for name in os.listdir(join(workdir, 'run'))
                   if name.startswith('sos-collector') and
                   name.endswith('.tar.xz')]
        self.assertEqual(len(written), 1, written)
        output = '\n'.join(logs.output)
        for said in ("1 of 3 reports could not be obfuscated and was left "
                     "out of what was written: sosreport-plague.tar.xz",
                     "the obfuscation is INCOMPLETE"):
            self.assertIn(said, output)

    def test_links_and_fifos_among_the_collects_own_files_are_kept(self):
        from sos.archive import TarFileArchive
        from sos.policies import Policy
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        # dangling, to a node's tarball, which is moved before the links
        # are copied, and to a directory
        os.symlink('../nothing/here', join(outer, 'sos_logs/dangling'))
        os.symlink('../sosreport-plague.tar.xz', join(outer, 'sos_logs/node'))
        os.symlink('sos_logs', join(outer, 'logs'))
        os.mkfifo(join(outer, 'sos_logs/pipe'))
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        cleaner = self._clean(workdir, target)

        def setup_archive(name=''):
            cleaner.archive = TarFileArchive(name, cleaner.tmpdir, Policy(),
                                             1, {'encrypt': False}, '/')

        # as sos clean runs, which writes the collect's tarball anew
        cleaner.in_place = False
        cleaner.opts.compression_type = 'auto'
        with mock.patch.object(cleaner, 'setup_archive', setup_archive), \
                mock.patch.object(cleaner, 'write_cleaner_log'):
            cleaner.execute()
        self.assertFalse(cleaner.incomplete)
        rebuilt = [name for name in os.listdir(join(workdir, 'run'))
                   if name.startswith('sos-collector') and
                   name.endswith('.tar.xz')]
        self.assertEqual(len(rebuilt), 1, rebuilt)
        with tarfile.open(join(workdir, 'run', rebuilt[0])) as tar:
            links = {member.name.split('/', 1)[1]: member.linkname
                     for member in tar.getmembers() if member.issym()}
            fifos = [member.name.split('/', 1)[1]
                     for member in tar.getmembers() if member.isfifo()]
        self.assertEqual(fifos, ['sos_logs/pipe'])
        self.assertEqual(links['sos_logs/dangling'], '../nothing/here')
        self.assertRegex(links['sos_logs/node'],
                         r'^\.\./sosreport-host\d+\.tar\.xz$')
        self.assertEqual(links['logs'], 'sos_logs')

    @unittest.skipIf(os.getuid() == 0, 'root reads any file')
    def test_a_collect_directory_keeps_the_modes_it_came_with(self):
        # in the archive written, and where it stays, see sos-clean(1)
        from sos.archive import TarFileArchive
        from sos.policies import Policy
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        os.chmod(join(outer, 'sos_logs', 'sos.log'), 0o400)
        os.chmod(join(outer, 'sos_logs'), 0o500)
        self.addCleanup(os.chmod, join(outer, 'sos_logs'), 0o700)
        cleaner = self._clean(workdir, outer)

        def setup_archive(name=''):
            cleaner.archive = TarFileArchive(name, cleaner.tmpdir, Policy(),
                                             1, {'encrypt': False}, '/')

        cleaner.in_place = False
        cleaner.opts.compression_type = 'auto'
        with mock.patch.object(cleaner, 'setup_archive', setup_archive), \
                mock.patch.object(cleaner, 'write_cleaner_log'):
            cleaner.execute()
        rebuilt, = [name for name in os.listdir(join(workdir, 'run'))
                    if name.startswith('sos-collector') and
                    name.endswith('.tar.xz')]
        with tarfile.open(join(workdir, 'run', rebuilt)) as tar:
            modes = {member.name.split('/', 1)[1]: member.mode
                     for member in tar.getmembers() if '/' in member.name}
        for at in (modes, {name: stat.S_IMODE(os.stat(join(outer, name))
                                              .st_mode)
                           for name in ('sos_logs', 'sos_logs/sos.log')}):
            self.assertEqual(at['sos_logs'], 0o500)
            self.assertEqual(at['sos_logs/sos.log'], 0o400)

    def test_a_failed_node_that_cannot_be_moved_out_stops_the_run(self):
        compress = SoSReportArchive.compress
        move = shutil.move

        def crash(archive, method, threads=1):
            if 'zerocool' not in archive.archive_path:
                raise PermissionError(13, 'Permission denied')
            return compress(archive, method, threads)

        for moved in (0, 1):
            with self.subTest(moved=moved):
                calls = []

                def full(src, dst, calls=calls, moved=moved):
                    if 'sos-left-out-' not in dst:
                        return move(src, dst)
                    calls.append(src)
                    if len(calls) > moved:
                        raise OSError(errno.ENOSPC, 'No space left on device')
                    return move(src, dst)

                workdir = _workdir(self)
                outer = self._collect_dir(workdir)
                cleaner = self._clean(workdir, outer)
                with mock.patch.object(SoSReportArchive, 'compress', crash), \
                        mock.patch('sos.cleaner.shutil.move', full), \
                        self.assertRaises(CleanerFatalError) as err:
                    cleaner.execute()
                said = str(err.exception)
                left = ('sosreport-acidburn.tar.xz', 'sosreport-plague.tar.xz')
                self.assertIn(f"{left[moved]}, which could not be obfuscated",
                              said)
                kept = [join(workdir, 'run', d)
                        for d in os.listdir(join(workdir, 'run'))
                        if d.startswith('sos-left-out-')]
                # an empty one is gone; one that holds a report is named
                self.assertEqual(len(kept), moved)
                if moved:
                    self.assertIn(kept[0], said)
                    self.assertEqual(os.listdir(kept[0]), [left[0]])
                self.assertTrue(os.path.exists(join(outer, left[moved])))

    def test_collect_keeps_its_failed_nodes(self):
        compress = SoSReportArchive.compress

        def crash(archive, method, threads=1):
            if any(node in archive.archive_path for node in failing):
                raise PermissionError(13, 'Permission denied')
            return compress(archive, method, threads)

        # one node: it is moved out of the tmp dir that collect removes,
        # as collected, and named
        failing = ('plague',)
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        node = join(outer, 'sosreport-plague.tar.xz')
        with open(node, 'rb') as f:
            collected = f.read()
        os.chmod(node, 0o400)
        mtime = os.stat(node).st_mtime
        cleaner = self._clean(workdir, outer)
        with mock.patch.object(SoSReportArchive, 'compress', crash), \
                self.assertLogs('sos_ui', level='WARNING') as logs:
            cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, ['sosreport-plague.tar.xz'])
        # the cleaner's sys_tmp, where collect writes its archive
        run = join(workdir, 'run')
        kept = [join(run, d, 'sosreport-plague.tar.xz')
                for d in os.listdir(run) if d.startswith('sos-left-out-')]
        self.assertEqual(len(kept), 1)
        with open(kept[0], 'rb') as f:
            self.assertEqual(f.read(), collected)
        # named in the tmp dir, as the console ships with the logs
        told = os.path.relpath(kept[0], run)
        self.assertTrue(any(f"to {told} in the temporary directory" in line
                            for line in logs.output))
        self.assertFalse(any(run in line for line in logs.output))
        self.assertFalse(os.path.exists(node))
        self.assertEqual(os.stat(kept[0]).st_mode & 0o777, 0o400)
        self.assertEqual(os.stat(kept[0]).st_mtime, mtime)
        # the permission bits alone
        self.assertEqual(
            os.stat(os.path.dirname(kept[0])).st_mode & 0o777, 0o700)
        # every node: nothing is moved, removed or cleaned, so that all
        # is where collect says it kept it
        failing = ('acidburn', 'plague', 'zerocool')
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        before = {}
        for name in fnmatch.filter(os.listdir(outer), '*.tar.xz'):
            with open(join(outer, name), 'rb') as f:
                before[name] = f.read()
        cleaner = self._clean(workdir, outer)
        with mock.patch.object(SoSReportArchive, 'compress', crash), \
                self.assertRaises(CleanerFatalError) as err:
            cleaner.execute()
        self.assertIn('no report could be obfuscated', str(err.exception))
        for name, content in before.items():
            with open(join(outer, name), 'rb') as f:
                self.assertEqual(f.read(), content, name)
        self.assertFalse([d for d in os.listdir(join(workdir, 'run'))
                          if d.startswith('sos-left-out-')])
        with open(join(outer, 'sos_logs/sos.log'), encoding='utf-8') as f:
            self.assertIn('plague.example.com', f.read())

    def test_a_failed_node_is_copied_out_as_collected(self):
        # where it is moved to another file system, it is read before it
        # is given the mode it came with
        compress = SoSReportArchive.compress
        rename = os.rename

        def plague_tanker(archive, method, threads=1):
            if 'plague' in archive.archive_path:
                raise PermissionError(13, 'Permission denied')
            return compress(archive, method, threads)

        def cross_device(src, dest, *args, **kwargs):
            if 'sos-left-out-' in str(dest):
                raise OSError(errno.EXDEV, 'Invalid cross-device link')
            return rename(src, dest, *args, **kwargs)

        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        node = join(outer, 'sosreport-plague.tar.xz')
        os.chmod(node, 0o200)
        mtime = os.stat(node).st_mtime
        cleaner = self._clean(workdir, outer)
        with mock.patch.object(SoSReportArchive, 'compress', plague_tanker), \
                mock.patch.object(os, 'rename', cross_device), \
                self.assertLogs('sos_ui', level='WARNING'):
            cleaner.execute()
        cleaner.finalize()
        run = join(workdir, 'run')
        kept = [join(run, d, 'sosreport-plague.tar.xz')
                for d in os.listdir(run) if d.startswith('sos-left-out-')]
        self.assertEqual(len(kept), 1)
        self.assertFalse(os.path.exists(node))
        self.assertEqual(os.stat(kept[0]).st_mode & 0o777, 0o200)
        self.assertAlmostEqual(os.stat(kept[0]).st_mtime, mtime, delta=0.001)

    def test_a_truncated_node_is_left_out_and_kept(self):
        # one whose list of members breaks off, and one that cannot be
        # opened as a tarball at all
        for blob in (os.urandom(300000), b''):
            with self.subTest(opens=bool(blob)):
                workdir = _workdir(self)
                outer = self._collect_dir(workdir, nodes=self.NODES[:2])
                root = join(workdir, 'sosreport-zerocool')
                os.makedirs(join(root, 'var/log'))
                _write_tree(root, {
                    'etc/hosts': '10.0.0.3 zerocool.example.com\n'})
                with open(join(root, 'var/log/blob'), 'wb') as f:
                    f.write(blob)
                node = join(outer, 'sosreport-zerocool.tar.xz')
                _pack(root, node)
                with open(node, 'rb') as f:
                    collected = f.read()[:len(blob) // 2 or 40]
                with open(node, 'wb') as f:
                    f.write(collected)
                self.assertEqual(tarfile.is_tarfile(node), bool(blob))
                cleaner = self._clean(workdir, outer)
                with self.assertLogs('sos_ui', level='WARNING') as logs:
                    _, written = cleaner.execute()
                cleaner.finalize()
                self.assertEqual(cleaner.left_out,
                                 ['sosreport-zerocool.tar.xz'])
                self.assertTrue(cleaner.incomplete)
                self.assertIn('1 of 3 reports could not be obfuscated',
                              cleaner.incomplete_msg())
                self.assertEqual(len(written), 2)
                run = join(workdir, 'run')
                kept = [join(run, d, 'sosreport-zerocool.tar.xz')
                        for d in os.listdir(run)
                        if d.startswith('sos-left-out-')]
                self.assertEqual(len(kept), 1, logs.output)
                with open(kept[0], 'rb') as f:
                    self.assertEqual(f.read(), collected)

    def test_an_encrypted_node_is_left_out_by_name(self):
        workdir = _workdir(self)
        outer = self._collect_dir(workdir, nodes=self.NODES[:2])
        node = 'secured-sosreport-zerocool-2026-11-25-abcdefg.tar.xz.gpg'
        # as gpg writes a symmetrically encrypted file
        pump_it_up = b'\x8c\x0d' + os.urandom(3000)
        with open(join(outer, node), 'wb') as f:
            f.write(pump_it_up)
        # and its checksum, which is no node
        with open(join(outer, f"{node}.sha256"), 'w', encoding='utf-8') as f:
            f.write('0' * 64 + '\n')
        cleaner = self._clean(workdir, outer)
        with self.assertLogs('sos_ui', level='WARNING'):
            _, written = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, [node])
        self.assertTrue(cleaner.incomplete)
        self.assertEqual(len(written), 2)

    def test_the_name_of_a_node_left_out_is_cleaned_from_the_collect(self):
        # the collect's own files name a node that cannot be read, or that
        # is cut short, as its manifest, or else its report's name, gives
        # it. sos collect --clean holds its manifest in memory
        from sos.component import SoSMetadata
        manifest = {'components': {'collect': {
            'primary': 'acidburn', 'node_list': ['plague', 'zerocool'],
            'nodes': {'acidburn': {'hostname': 'acidburn.example.com'},
                      '10.0.0.3': {'hostname': 'zerocool'}}}}}
        given = SoSMetadata()
        collect = given.add_section('components').add_section('collect')
        collect.add_field('primary', 'acidburn')
        collect.add_list('node_list', ['plague', 'zerocool'])
        collect.add_section('nodes').add_section('10.0.0.3').add_field(
            'hostname', 'zerocool')
        plain = 'sosreport-zerocool.tar.xz'
        stamped = 'sosreport-zerocool-2026-11-18-abcdefg.tar.xz'
        # one named in full is known by its short name, though that is a
        # word: nothing else is kept of it
        full = {'components': {'collect': {'nodes': {
            '10.0.0.3': {'hostname': 'gateway.example.com'}}}}}
        for named, node, opens in (('file', plain, False),
                                   ('full', plain, False),
                                   ('memory', plain, False),
                                   (None, stamped, False),
                                   (None, stamped, True)):
            with self.subTest(manifest=named, opens=opens):
                workdir = _workdir(self)
                outer = self._collect_dir(workdir, nodes=self.NODES[:2])
                if opens:
                    root = join(workdir, 'sosreport-zerocool')
                    os.makedirs(join(root, 'var/log'))
                    with open(join(root, 'var/log/blob'), 'wb') as f:
                        f.write(os.urandom(300000))
                    _pack(root, join(outer, node))
                    with open(join(outer, node), 'rb') as f:
                        collected = f.read()[:150000]
                else:
                    collected = b'\xfd7zXZ\x00 cut short'
                with open(join(outer, node), 'wb') as f:
                    f.write(collected)
                self.assertEqual(tarfile.is_tarfile(join(outer, node)), opens)
                host = 'gateway' if named == 'full' else 'zerocool'
                own = {'sos_logs/sos.log': f"connected to {host} at "
                       f"10.0.0.3 in 10 s\n",
                       'sos_logs/ui.log': f"{host}: wrote {node}\n"}
                if named in ('file', 'full'):
                    own['sos_reports/manifest.json'] = json.dumps(
                        manifest if named == 'file' else full)
                for name, content in own.items():
                    os.makedirs(os.path.dirname(join(outer, name)),
                                exist_ok=True)
                    with open(join(outer, name), 'w', encoding='utf-8') as f:
                        f.write(content)
                cleaner = self._clean(workdir, outer)
                if named == 'memory':
                    cleaner.manifest = given
                with self.assertLogs('sos_ui', level='WARNING'):
                    cleaner.execute()
                cleaner.finalize()
                self.assertEqual(cleaner.left_out, [node])
                self.assertIn(f"what could not be read of {node}, so a "
                              f"name or address that only it writes in full "
                              f"may remain in the other reports",
                              cleaner.incomplete_msg())
                self.assertNotIn('at least', cleaner.incomplete_msg())
                packed = cleaner.nested_archive.extracted_path
                for name in own:
                    with open(join(packed, name), encoding='utf-8') as f:
                        cleaned = f.read()
                    self.assertNotIn(host, cleaned, name)
                    # an address the manifest names is no host name
                    if name == 'sos_logs/sos.log':
                        self.assertRegex(
                            cleaned, r' at \d+\.\d+\.\d+\.\d+ in 10 s$')

    def test_a_failure_on_the_collect_archive_itself_is_fatal(self):
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        cleaner = self._clean(workdir, target)
        scan = sos.cleaner.engine.collect.scan_names

        def crash(archive, parsers, result):
            # in the child that walks the collect archive's own files
            if archive is cleaner.nested_archive:
                raise PermissionError(13, 'Permission denied')
            return scan(archive, parsers, result)

        with mock.patch('sos.cleaner.engine.collect.scan_names', crash), \
                self.assertRaises(CleanerFatalError) as err:
            cleaner.execute()
        # its own files would otherwise be written as collected, with
        # every node cleaned and nothing to say they were not
        self.assertIn('PermissionError', str(err.exception))
        self.assertEqual(cleaner.results.report_errors, [])

    def test_cleaned_nodes_are_skipped_by_name_only(self):
        workdir = _workdir(self)
        outer = self._collect_dir(workdir, nodes=self.NODES[:1])
        # a file whose name merely starts as a node's tarball does
        _write_tree(outer, {'sosreport-notes.txt': 'ask acidburn.example.com '
                                                   'about 10.0.0.2\n'})
        cleaner = self._clean(workdir, outer)
        _, written = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, [])
        self.assertEqual(cleaner.nested_archive.cleaned_archives,
                         {os.path.basename(written[0])})
        notes = _content(join(outer, 'sosreport-notes.txt'))
        self.assertNotIn('acidburn', notes)
        self.assertNotIn('10.0.0.2', notes)

    def test_report_tree_inside_a_data_directory_is_cleaned(self):
        workdir = _workdir(self)
        data = join(workdir, 'cases')
        _write_tree(data, {'sosreport-joey/etc/motd': 'welcome to 10.0.0.9\n'})
        cleaner = self._clean(workdir, data)
        cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.main_archive.type_name, 'data_dir')
        with open(join(data, 'sosreport-joey/etc/motd'),
                  encoding='utf-8') as f:
            self.assertNotIn('10.0.0.9', f.read())

    def test_archive_type_comes_from_the_target_itself(self):
        workdir = _workdir(self)
        # a collect tarball kept under a directory named like a report
        cases = join(workdir, 'sosreport-cases')
        os.makedirs(cases)
        outer = self._collect_dir(cases, nodes=self.NODES[:1])
        tarball = f"{outer}.tar.xz"
        shutil.copytree(outer, join(workdir, 'extracted'))
        _pack(outer, tarball)
        self.assertFalse(SoSReportArchive.check_is_type(tarball))
        self.assertTrue(SoSCollectorArchive.check_is_type(tarball))
        cleaner = self._clean(workdir, tarball)
        cleaner.report_paths = []
        cleaner.inspect_target_archive()
        self.assertEqual(cleaner.main_archive.type_name, 'collect')
        # the same tarball extracted has sos_logs, as a report has
        extracted = join(workdir, 'extracted')
        self.assertFalse(SoSReportDirectory.check_is_type(extracted))
        self.assertTrue(SoSCollectorDirectory.check_is_type(extracted))
        # a report directory is still one
        report = join(workdir, 'sosreport-cereal')
        os.makedirs(join(report, 'sos_logs'))
        self.assertTrue(SoSReportDirectory.check_is_type(report))
        self.assertFalse(SoSCollectorDirectory.check_is_type(report))

    def test_a_collect_named_after_a_host_is_repacked_cleaned(self):
        # as a collect, of one node too
        for nodes in (self.NODES, self.NODES[1:2]):
            with self.subTest(nodes=len(nodes)):
                self._repacked_cleaned(nodes)

    def test_names_in_a_target_named_as_its_paths_are_kept(self):
        # a relative target, whose name the paths in it hold again
        self.assertEqual(
            link_name(mock.Mock(extracted_path='sos'),
                      'sos/sos_commands/sos/sos.link'),
            'sos_commands/sos/sos.link')
        workdir = _workdir(self)
        os.rename(self._collect_dir(workdir), join(workdir, 'collect'))
        _write_tree(join(workdir, 'collect'),
                    {'sos_logs/sos-collector.log': 'collected\n'})
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(workdir)
        cleaner = _as_sos_clean(
            self._clean(workdir, 'collect', compression_type='xz'),
            'collect')
        cleaner.sos_log_file = io.StringIO('ran\n')
        with mock.patch.object(SoSCleaner, 'cleanup'), \
                self.assertLogs('sos_ui', level='INFO'):
            cleaner.execute()
        done, = [name for name in os.listdir(join(workdir, 'run'))
                 if name.endswith('.tar.xz')]
        with tarfile.open(join(workdir, 'run', done)) as tar:
            names = {name.split('/', 1)[1] for name in tar.getnames()
                     if '/' in name}
        self.assertIn('sos_logs/sos-collector.log', names)
        self.assertIn('sos_logs/sos.log', names)

    def test_the_log_keeps_its_name_when_its_name_is_a_keyword(self):
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        cleaner = _as_sos_clean(
            self._clean(workdir, target, compression_type='xz',
                        keywords=['cleaner']), target)
        cleaner.sos_log_file = io.StringIO('the cleaner ran on plague\n')
        with mock.patch.object(SoSCleaner, 'cleanup'), \
                self.assertLogs('sos_ui', level='INFO') as said:
            cleaner.execute()
        done, = [name for name in os.listdir(join(workdir, 'run'))
                 if name.endswith('.tar.xz')]
        beside, = [join(workdir, 'run', name)
                   for name in os.listdir(join(workdir, 'run'))
                   if name.endswith('-obfuscation.log')]
        # named as the run ends, as the archive is
        self.assertIn(f"INFO:sos_ui:The log of the run is available at\n\t"
                      f"{beside}", said.output)
        with tarfile.open(join(workdir, 'run', done)) as tar:
            log, = [name for name in tar.getnames()
                    if name.startswith(done[:-len('.tar.xz')] + '/sos_logs/')
                    and 'sos.log' not in name]
            self.assertTrue(log.endswith('/sos_logs/cleaner.log'), log)
            text = tar.extractfile(log).read().decode()
        self.assertNotIn('cleaner', text)
        self.assertNotIn('plague', text)
        self.assertEqual(cleaner.results.failed_files, [])

    def test_a_log_the_clean_fails_on_ends_the_run(self):
        workdir = _workdir(self)
        outer = self._collect_dir(workdir)
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        cleaner = _as_sos_clean(
            self._clean(workdir, target, compression_type='xz'), target)
        cleaner.sos_log_file = io.StringIO('the cleaner ran\n')
        rewrite = FileEngine._rewrite_file

        def fails_on_the_log(engine, filename, *args, **kwargs):
            if os.path.basename(filename) == 'cleaner.log':
                raise ValueError('not this one')
            return rewrite(engine, filename, *args, **kwargs)

        with mock.patch.object(FileEngine, '_rewrite_file',
                               fails_on_the_log), \
                mock.patch.object(SoSCleaner, 'cleanup'), \
                self.assertLogs('sos_ui', level='ERROR') as logs, \
                self.assertRaises(SystemExit) as ended:
            cleaner.execute()
        self.assertEqual(ended.exception.code, EXIT_FAILED)
        self.assertIn('the log of the run could not be obfuscated',
                      '\n'.join(logs.output))
        self.assertEqual([name for name in os.listdir(join(workdir, 'run'))
                          if name.endswith(('.tar.xz', '.log'))], [])

    def _repacked_cleaned(self, nodes):
        workdir = _workdir(self)
        named = join(workdir, 'sos-collector-plague-2021-08-03-kfjrw')
        os.rename(self._collect_dir(workdir, nodes), named)
        target = f"{named}.tar.xz"
        _pack(named, target)
        cleaner = _as_sos_clean(
            self._clean(workdir, target, compression_type='xz'), target)
        cleaner.sos_log_file = io.StringIO(
            'Obfuscating sosreport-plague at 10.0.0.4\n'
            'Obfuscation completed\n')
        with mock.patch.object(SoSCleaner, 'cleanup'):
            cleaner.execute()
        done = [name for name in os.listdir(join(workdir, 'run'))
                if name.endswith('.tar.xz')]
        self.assertEqual(len(done), 1, done)
        self.assertNotIn('plague', done[0])
        with tarfile.open(join(workdir, 'run', done[0])) as tar:
            names = tar.getnames()
            tops = {name.split('/')[0] for name in names}
            self.assertEqual(tops, {done[0][:-len('.tar.xz')]})
            log = tar.extractfile(
                f"{tops.pop()}/sos_logs/cleaner.log").read().decode()
        self.assertEqual(
            len([name for name in names if name.endswith('.tar.xz')]),
            len(nodes))
        self.assertIn('Obfuscation completed', log)
        self.assertNotIn('plague', log)
        self.assertNotIn('10.0.0.4', log)
        self.assertFalse(cleaner.incomplete)


def _by_root(member):
    """``member`` of a fixture tarball, owned by root if under
    var/log/remote"""
    if '/var/log/remote/' in member.name:
        member.uid = member.gid = 0
        member.uname = member.gname = 'root'
    return member


def _noting(method, path, name):
    """``method``, which first notes ``name`` in the file at ``path``, as
    the child processes that call it cannot tell a mock"""
    def noted(engine, *args):
        with open(path, 'a', encoding='utf-8') as f:
            f.write(f"{name}\n")
        return method(engine, *args)
    return noted


class NodePipelineTests(unittest.TestCase):
    """The nodes of a sos collect archive are cleaned two at a time, and
    what is written is what cleaning them one at a time writes."""

    NODES = ('acidburn', 'cereal', 'joey', 'nikon', 'plague')
    # for what does not take them all: two cleaned at a time, and the next
    FEW = NODES[:3]

    def _collect_dir(self, workdir, nodes=NODES, big=False):
        """An extracted sos collect tarball. Every node's log names the
        other nodes, and addresses of its own that no other file has; if
        ``big``, a copy of it is named after the next node and owned by
        root."""
        outer = join(workdir, 'sos-collector-gibson')
        os.makedirs(join(outer, 'sos_logs'))
        for number, node in enumerate(nodes):
            root = join(workdir, f"sosreport-{node}")
            files = {
                'etc/hosts': f"10.0.0.{number + 2} {node}.example.com\n",
                'etc/motd': f"welcome to {node}\n",
                'var/log/messages': ''.join(
                    f"{node} sshd: from {other}.example.com "
                    f"10.0.0.{place + 2} port {line} "
                    f"via 172.{16 + number}.{line}.{place + 1} "
                    f"52:54:00:{number:02x}:{line:02x}:{place:02x}\n"
                    for line in range(40)
                    for place, other in enumerate(nodes)),
                'var/log/secure': f"{node}: 192.168.{number}.7 refused\n",
            }
            if big:
                after = nodes[(number + 1) % len(nodes)]
                files[f"var/log/remote/{after}.example.com"] = \
                    files['var/log/messages']
            _write_tree(root, files)
            _pack(root, join(outer, f"sosreport-{node}.tar.xz"),
                  tar_filter=_by_root)
        with open(join(outer, 'sos_logs/sos.log'), 'w',
                  encoding='utf-8') as f:
            f.write(f"last of all {nodes[-1]}.example.com at "
                    f"172.{16 + len(nodes) - 1}.39.1\n")
        return outer

    def _cleaner(self, workdir, nodes=NODES, big=False, **opts):
        opts.setdefault('jobs', 3)
        cleaner, _ = _in_place_cleaner(self, join(workdir, 'run'),
                                       start=False, quiet=True,
                                       domains=['example.com'], **opts)
        cleaner.set_target_path(self._collect_dir(workdir, nodes, big))
        return cleaner

    @staticmethod
    def _written(cleaner, tarballs):
        """What a run wrote: the mapping file's sections, each node's
        files by tarball name, and the collector's own log."""
        with open(cleaner.opts.map_file, encoding='utf-8') as f:
            mapping = json.load(f)['maps']
        nodes = {}
        for tarball in tarballs:
            with tarfile.open(tarball) as tar:
                nodes[os.path.basename(tarball)] = {
                    member.name: tar.extractfile(member).read().decode()
                    for member in tar.getmembers() if member.isfile()}
        with open(join(cleaner.nested_archive.extracted_path,
                       'sos_logs/sos.log'), encoding='utf-8') as f:
            return mapping, nodes, f.read()

    def _no_children_left(self):
        self.assertEqual(multiprocessing.active_children(), [])

    def test_without_tarfile_filters_no_node_leads_out_through_a_link(self):
        for shape, (reason, members) in _ESCAPES.items():
            with self.subTest(shape=shape):
                workdir = _workdir(self)
                cleaner = self._cleaner(workdir, nodes=self.FEW)
                outer = cleaner.opts.target
                os.remove(join(outer, f"sosreport-{self.FEW[-1]}.tar.xz"))
                _escape_tar(join(outer, 'sosreport-host.tar.xz'), members,
                            mode='w:xz')
                # where four '..' from a node lead: its stream is read into
                # tmp/cleaner/scan-*/<node>, and pass two extracts it into
                # cleaner/extracted-*/<node>
                secrets = [join(workdir, 'run/tmp/secret'),
                           join(workdir, 'run/secret')]
                for secret in secrets:
                    with open(secret, 'w', encoding='utf-8') as f:
                        f.write('cereal at 10.66.77.88\n')
                    os.chmod(secret, 0o600)
                    os.utime(secret, (1000000, 1000000))
                with mock.patch.object(tarfile, 'data_filter', None,
                                       create=True), \
                        self.assertLogs('sos', level='WARNING') as logs:
                    cleaner.execute()
                    cleaner.finalize()
                skipped = f"skipping tar member {members[-1][0]!r}: {reason}"
                self.assertTrue(any(skipped in line for line in logs.output),
                                logs.output)
                with open(cleaner.opts.map_file, encoding='utf-8') as f:
                    self.assertNotIn('10.66.77.88', f.read())
                written = [join(dirname, name)
                           for dirname, _, names in os.walk(workdir)
                           for name in names if name == 'pwned.txt']
                self.assertEqual(written, [])
                for secret in secrets:
                    self.assertEqual(_content(secret),
                                     'cereal at 10.66.77.88\n')
                    held = os.stat(secret)
                    self.assertEqual((held.st_mode & 0o7777, held.st_mtime,
                                      held.st_nlink), (0o600, 1000000, 1))
                self._no_children_left()

    def test_pass_one_starts_with_the_maps_as_they_are(self):
        # as for one report, see DryRunTests
        workdir = _workdir(self)
        cleaner = self._cleaner(workdir, nodes=self.FEW)
        with open(join(cleaner.opts.target, 'sos_logs/sos.log'), 'a',
                  encoding='utf-8') as f:
            f.write('mail to ops@initech.co.uk\n')
        other = SoSHostnameMap()
        other.add_domain('initech.com')
        _commit(MapFile(cleaner.opts.map_file),
                {'hostname_map': other.export_section()})
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertIn(f"mail to ops@{other.known('initech')}.co.uk\n",
                      self._written(cleaner, tarballs)[2])

    def test_overlap_writes_what_one_node_at_a_time_writes(self):
        runs = {}
        for name, opts in (('apart', {'no_overlap': True}),
                           ('overlapped', {}),
                           ('one worker', {'jobs': 1})):
            cleaner = self._cleaner(_workdir(self), **opts)
            piped = mock.Mock(wraps=ArchivePipeline.run)
            # how many nodes were read as each was started in pass one
            reading = []
            start = CollectScan._start

            def jammed(scan, tag, work, args):
                # pylint: disable=cell-var-from-loop
                if tag[0] == 'stream':
                    # pylint: disable=protected-access
                    reading.append(scan._streaming)
                return start(scan, tag, work, args)

            with mock.patch.object(ArchivePipeline, 'run', autospec=True,
                                   side_effect=piped), \
                    mock.patch.object(CollectScan, '_start', jammed):
                _, tarballs = cleaner.execute()
            cleaner.finalize()
            # the nodes, then the collect archive's own files
            self.assertEqual(
                [(len(call.args[0].runs), call.args[0].at_once)
                 for call in piped.call_args_list],
                [(len(self.NODES), 1 if opts.get('no_overlap') else 2),
                 (1, 1)])
            self.assertEqual(len(reading), len(self.NODES))
            self.assertEqual(max(reading), 0 if opts.get('no_overlap')
                             else cleaner.opts.jobs)
            self.assertEqual(len(tarballs), len(self.NODES))
            runs[name] = self._written(cleaner, tarballs)
        mapping, nodes, log = runs['apart']
        # the fixture does have the nodes share items
        self.assertGreater(len(mapping['hostname_map']['entries']),
                           len(self.NODES))
        self.assertGreater(len(mapping['ip_map']['entries']),
                           40 * len(self.NODES))
        for content in list(nodes.values())[0].values():
            self.assertNotIn('example.com', content)
            self.assertNotIn('52:54:00', content)
        self.assertNotIn('172.', log)
        for name in ('overlapped', 'one worker'):
            with self.subTest(run=name):
                self.assertEqual(runs[name][0], mapping)
                self.assertEqual(runs[name][1], nodes)
                self.assertEqual(runs[name][2], log)

    def test_large_files_of_nodes_are_scanned_and_cleaned_in_parts(self):
        runs = {}
        for limit in (None, 512):
            workdir = _workdir(self)
            cleaner = self._cleaner(workdir, self.FEW, big=True)
            noted = join(workdir, 'parts')
            with contextlib.ExitStack() as stack:
                # a part for each worker
                stack.enter_context(mock.patch(
                    'sos.cleaner.engine.collect.part_count',
                    _noting(part_count, noted, 'part_count')))
                if limit is not None:
                    # pass two's, and pass one's for files that stream in
                    stack.enter_context(mock.patch(
                        'sos.cleaner.engine.SPLIT_SIZE', limit))
                    stack.enter_context(mock.patch(
                        'sos.cleaner.engine.collect.SPLIT_SIZE', limit))
                for name in ('scan_part', 'obfuscate_part'):
                    stack.enter_context(mock.patch.object(
                        FileEngine, name,
                        _noting(getattr(FileEngine, name), noted, name)))
                _, tarballs = cleaner.execute()
            cleaner.finalize()
            runs[limit] = self._written(cleaner, tarballs) + (
                self._members(tarballs),)
            took = set()
            if os.path.exists(noted):
                took = set(_content(noted).split())
            self.assertEqual(took, {'scan_part', 'obfuscate_part',
                                    'part_count'} if limit else set())
        self.assertEqual(runs[512], runs[None])
        for members in runs[512][3].values():
            # renamed, and written as the member it was made from
            self.assertEqual(
                [m[3:] for m in members if '/var/log/remote/' in m[0]],
                [(0, 0, 'root', 'root')])
            self.assertFalse([m for m in members if 'example.com' in m[0]])
        self._no_children_left()

    @staticmethod
    def _members(tarballs):
        """Each member's name, type, mode and owners, by tarball"""
        members = {}
        for tarball in tarballs:
            with tarfile.open(tarball) as tar:
                members[os.path.basename(tarball)] = sorted(
                    (m.name, m.type, m.mode, m.uid, m.gid, m.uname, m.gname)
                    for m in tar.getmembers())
        return members

    def test_nodes_with_one_top_directory_keep_their_own_files(self):
        workdir = _workdir(self)
        cleaner = self._cleaner(workdir)
        outer = cleaner.opts.target
        for tarball in os.listdir(outer):
            if tarball.endswith('.tar.xz'):
                os.remove(join(outer, tarball))
        # as nodes collected under one name, whose tarballs' are cleaned to
        # one name too
        planted = {'sosreport-plague.tar.xz': ['etc/motd'],
                   'sosreport-Plague.tar.xz': [
                       f'var/log/zero{num}' for num in range(30)],
                   'sosreport-PLAGUE.tar.xz': ['etc/issue']}
        for tarball, names in planted.items():
            with tarfile.open(join(outer, tarball), 'w:xz') as tar:
                for name in names:
                    data = b'from 10.0.0.9 to plague.example.com\n'
                    info = tarfile.TarInfo(f'sosreport-gibson/{name}')
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        names = sorted(map(os.path.basename, tarballs))
        self.assertEqual(names, [
            names[0].replace('-1.tar.xz', f"{number}.tar.xz")
            for number in ('-1', '-2', '')])
        held = {}
        for tarball in tarballs:
            with tarfile.open(tarball) as tar:
                held[os.path.basename(tarball)] = sorted(
                    member.name.split('/', 1)[1]
                    for member in tar.getmembers() if member.isfile())
        self.assertEqual(sorted(held.values()), sorted(
            sorted(names) for names in planted.values()))
        self._no_children_left()

    def test_no_walk_of_a_collect_cleaned_in_place_enters_the_scratch(self):
        # sos collect --clean cleans its own directory, which holds the
        # cleaner's scratch, in place
        workdir = _workdir(self)
        for name in ('etc/hosts', 'cleaner/scan-x/0/sosreport-a/messages',
                     'cleaner/scan-x/parts/x'):
            os.makedirs(os.path.dirname(join(workdir, name)), exist_ok=True)
            with open(join(workdir, name), 'w', encoding='utf-8') as f:
                f.write('quiet\n')
        os.symlink('hosts', join(workdir, 'cleaner/scan-x/link'))
        for top in (workdir, workdir + '/'):
            archive = DataDirArchive(top, workdir, False, 'obfuscate')
            archive.extract()
            with self.subTest(top=top):
                self.assertEqual(list(archive.get_files()),
                                 [join(top, 'etc/hosts')])
                self.assertEqual(list(archive.get_symlinks()), [])
                walked = [os.path.normpath(dirpath) for dirpath, _, _ in
                          archive.walk()]
                self.assertEqual(sorted(walked),
                                 [workdir, join(workdir, 'etc')])
        # elsewhere a directory of that name is the archive's
        tmpdir = _workdir(self)
        archive = DataDirArchive(workdir, tmpdir, False, 'obfuscate')
        archive.extract()
        self.assertEqual(len(list(archive.get_files())), 3)

    def test_a_nodes_fifos_have_their_names_scanned(self):
        workdir = _workdir(self)
        cleaner = self._cleaner(workdir, self.FEW)
        outer = cleaner.opts.target
        with tarfile.open(join(outer, 'sosreport-cereal.tar.xz'),
                          'w:xz') as tar:
            data = b'quiet\n'
            info = tarfile.TarInfo('sosreport-cereal/run/motd')
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            for name in ('peer_10.77.1.5.fifo', 'zeuss.example.com.ref'):
                info = tarfile.TarInfo(f'sosreport-cereal/run/{name}')
                info.type = tarfile.FIFOTYPE
                tar.addfile(info)
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        with open(cleaner.opts.map_file, encoding='utf-8') as f:
            maps = json.load(f)['maps']
        hosts = maps['hostname_map']['entries']
        peer = maps['ip_map']['entries']['10.77.1.5'].split('/')[0]
        fifos = []
        for tarball in tarballs:
            with tarfile.open(tarball) as tar:
                fifos.extend(member.name.split('/', 1)[1]
                             for member in tar.getmembers()
                             if member.isfifo())
        self.assertEqual(sorted(fifos), sorted((
            f"run/peer_{peer}.fifo",
            f"run/{hosts['zeuss.example.com']}.ref")))
        self._no_children_left()

    @staticmethod
    def _damage(cleaner, name):
        """Damage the last member of the node ``name``"""
        node = join(cleaner.opts.target, f"sosreport-{name}.tar.xz")
        with lzma.open(node) as f:
            data = bytearray(f.read())
        with tarfile.open(fileobj=io.BytesIO(bytes(data))) as tar:
            at = tar.getmembers()[-1].offset
        # tarfile reads the members before it as all there is
        data[at:at + 60] = b'\xff' * 60
        with lzma.open(node, 'wb') as f:
            f.write(data)

    def test_a_damaged_node_is_left_out(self):
        cleaner = self._cleaner(_workdir(self), self.FEW)
        self._damage(cleaner, 'cereal')
        with self.assertLogs('sos_ui', level='INFO') as logs:
            _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, ['sosreport-cereal.tar.xz'])
        self.assertEqual(len(tarballs), len(self.FEW) - 1)
        self.assertIn('the tarball is damaged', '\n'.join(logs.output))
        self._no_children_left()

    def test_a_node_given_up_mid_member_stops_no_other_node(self):
        cleaner = self._cleaner(_workdir(self), self.FEW, no_overlap=True)
        write = sos.cleaner.engine.collect._write

        def cut_short(tar, member, path):
            if 'sosreport-cereal/var/log/messages' in path:
                raise tarfile.ReadError('unexpected end of data')
            return write(tar, member, path)

        # a node whose reader stopped with a file in hand kept its slot,
        # and --no-overlap then waited for it for good
        _stop_after(self, 120, 'the next node was never read')
        with mock.patch.object(sos.cleaner.engine.collect, '_write',
                               cut_short), \
                self.assertLogs('sos_ui', level='INFO') as logs:
            _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, ['sosreport-cereal.tar.xz'])
        self.assertEqual(len(tarballs), len(self.FEW) - 1)
        self.assertIn('unexpected end of data', '\n'.join(logs.output))
        self._no_children_left()

    def test_the_parent_deals_each_file_to_the_least_busy_scanner(self):
        scan = mock.Mock(_handed=collections.deque('abcde'),
                         _ahead={0: 0, 1: AHEAD - 1}, _broken=set())
        CollectScan._deal(scan)
        # none is handed more than AHEAD it is not done with
        self.assertEqual(scan._send.call_args_list,
                         [mock.call(0, 'a'), mock.call(0, 'b'),
                          mock.call(1, 'c')])
        self.assertEqual(scan._ahead, {0: AHEAD, 1: AHEAD})
        self.assertEqual(list(scan._handed), ['d', 'e'])
        scan._ahead[1] -= 1
        CollectScan._deal(scan)
        self.assertEqual(scan._send.call_args_list[-1], mock.call(1, 'd'))

    def test_a_file_whose_scanner_is_gone_is_dealt_to_the_next(self):
        scan = mock.Mock(_handed=collections.deque('ab'),
                         _ahead={0: 0, 1: AHEAD - 1}, _broken=set())

        def send(number, _):
            if number == 0:
                scan._broken.add(number)
                return False
            return True

        scan._send.side_effect = send
        CollectScan._deal(scan)
        self.assertEqual(scan._send.call_args_list,
                         [mock.call(0, 'a'), mock.call(1, 'a')])
        self.assertEqual(scan._ahead, {0: 0, 1: AHEAD})
        self.assertEqual(list(scan._handed), ['b'])

    def test_a_reader_hands_a_large_manifest_whole(self):
        workdir = _workdir(self)
        sent = []
        for rel in ('var/log/messages', 'sos_reports/manifest.json'):
            path = join(workdir, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                f.write('x\n' * 600)
        scan = mock.Mock(jobs=4, split_at=512, archives=[mock.Mock()],
                         _cut=iter(range(2)))
        engine = scan.archives[0].engine
        engine.cut.return_value = None
        with mock.patch('sos.cleaner.engine.collect.send_up', sent.append):
            for rel in ('sos_reports/manifest.json', 'var/log/messages'):
                CollectScan.hand(scan, 0, workdir, join(workdir, rel))
        self.assertEqual([call.args[0] for call in engine.cut.call_args_list],
                         [join(workdir, 'var/log/messages')])
        self.assertEqual(len(sent), 2)

    def test_a_scanner_that_is_killed_fails_the_run(self):
        scan = FileEngine.scan_arc_file

        def killed(engine, path, found):
            # as the OOM killer stops one, with a file in hand
            if path.endswith('sosreport-cereal/var/log/messages'):
                os._exit(9)
            return scan(engine, path, found)

        def gone(*_):
            # before the parent hands it one
            os._exit(9)

        for name, patched in (('FileEngine.scan_arc_file', killed),
                              ('collect.scan_worker', gone)):
            cleaner = self._cleaner(_workdir(self), self.FEW)
            with self.subTest(name=name), \
                    mock.patch(f"sos.cleaner.engine.{name}", patched):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.execute()
                self.assertEqual(
                    str(err.exception), 'a scanner exited with code 9; some '
                                        'files were not scanned')
                self.assertEqual(cleaner.results.completed_reports, [])
            self._no_children_left()

    def test_a_scanner_killed_with_files_in_hand_stops_the_scan(self):
        cleaner = self._cleaner(_workdir(self), jobs=2)
        scan = FileEngine.scan_arc_file
        hear = Children.hear
        heard = []

        def killed(engine, path, found):
            # the first scanner to take it, with the next file in hand,
            # is handed no more: only the end of its pipe tells it is gone
            if path.endswith('sosreport-acidburn/var/log/messages'):
                os._exit(9)
            time.sleep(0.3)
            return scan(engine, path, found)

        def kept(children, *args, **kwargs):
            got = hear(children, *args, **kwargs)
            heard.append(got)
            return got

        with mock.patch.object(FileEngine, 'scan_arc_file', killed), \
                mock.patch.object(Children, 'hear', kept), \
                self.assertRaises(CleanerFatalError) as err:
            cleaner.execute()
        self.assertIn('a scanner exited with code 9', str(err.exception))
        # the scan stopped as the end was heard, however long the other
        # scanner took meanwhile
        tag, sent = heard[-1]
        self.assertEqual((tag[0], sent), ('scanner', (Children.ENDED, 9)))
        self._no_children_left()

    def test_a_step_of_the_parent_the_system_fails_ends_the_run(self):
        rewritten = ArchivePipeline._rewritten
        for error, fatal in ((MemoryError(), True),
                             (RuntimeError('garbage'), False)):

            def failing(pipeline, run, parts, error=error):
                if 'cereal' in run.archive.archive_name:
                    raise error
                return rewritten(pipeline, run, parts)

            cleaner = self._cleaner(_workdir(self), self.FEW)
            with self.subTest(error=error), \
                    mock.patch.object(ArchivePipeline, '_rewritten', failing):
                if fatal:
                    # no other node would fare better
                    with self.assertRaises(CleanerFatalError) as err:
                        cleaner.execute()
                    self.assertIn('MemoryError', str(err.exception))
                else:
                    with self.assertLogs('sos_ui', level='INFO'):
                        cleaner.execute()
                    cleaner.finalize()
                    self.assertEqual(cleaner.left_out,
                                     ['sosreport-cereal.tar.xz'])
            self._no_children_left()

    def test_a_scanner_is_heard_of_at_once_wherever_it_ends(self):
        worker = sos.cleaner.engine.collect.scan_worker
        hear = Children.hear
        heard = []

        def killed(*_):
            os._exit(9)

        def failing(*_):
            raise CleanerFatalError('No space left on device')

        def done_then_killed(*args):
            worker(*args)
            os._exit(9)

        def kept(children, *args, **kwargs):
            got = hear(children, *args, **kwargs)
            heard.append(got)
            return got

        lost = 'a scanner exited with code 9; some files were not scanned'
        collect = sos.cleaner.engine.collect
        cases = {
            'before its first file': (collect, 'scan_worker', killed, lost),
            'part way through a file': (FileEngine, 'scan_arc_file', killed,
                                        lost),
            'once it sent why it failed': (
                FileEngine, 'scan_arc_file', failing,
                'a scanner failed: No space left on device'),
            'after its results': (collect, 'scan_worker', done_then_killed,
                                  None),
        }
        for case, (owner, name, ending, why) in cases.items():
            heard.clear()
            cleaner = self._cleaner(_workdir(self), self.FEW)
            with self.subTest(case=case), \
                    mock.patch.object(owner, name, ending), \
                    mock.patch.object(Children, 'hear', kept):
                if why is None:
                    cleaner.execute()
                    cleaner.finalize()
                    # the end of each is heard, and nothing of one is left
                    # for the passes after the scan
                    ended = [sent for tag, sent in filter(None, heard)
                             if tag[0] == 'scanner'
                             and sent[0] == Children.ENDED]
                    self.assertEqual(ended, [(Children.ENDED, 9)] *
                                     cleaner.opts.jobs)
                else:
                    with self.assertRaises(CleanerFatalError) as err:
                        cleaner.execute()
                    self.assertEqual(str(err.exception), why)
                    # the run ended on what it heard of the scanner, with
                    # no wait after it
                    tag, (outcome, _) = heard[-1]
                    self.assertEqual(tag[0], 'scanner')
                    self.assertIn(outcome, (Step.FATAL, Children.ENDED))
                self._no_children_left()

    def test_a_scanner_handed_a_file_after_it_failed_still_says_why(self):
        def failing(*_):
            raise CleanerFatalError('No space left on device')

        scans = []
        init = CollectScan.__init__
        hear = Children.hear

        def kept(scan, *args, **kwargs):
            init(scan, *args, **kwargs)
            scans.append(scan)

        def late(children, *args, **kwargs):
            # a parent slower than the scanner hands it a file once it has
            # exited, before it hears why it failed
            heard = hear(children, *args, **kwargs)
            if heard is not None and heard[0][0] == 'scanner' \
                    and heard[1][0] == Step.FATAL:
                scan, number = scans[0], heard[0][1]
                scan._scanners[number].join()
                self.assertFalse(scan._send(number, None))
            return heard

        cleaner = self._cleaner(_workdir(self), self.FEW)
        with mock.patch.object(FileEngine, 'scan_arc_file', failing), \
                mock.patch.object(CollectScan, '__init__', kept), \
                mock.patch.object(Children, 'hear', late), \
                self.assertRaises(CleanerFatalError) as err:
            cleaner.execute()
        self.assertEqual(str(err.exception),
                         'a scanner failed: No space left on device')
        self._no_children_left()

    def test_a_scanner_that_cannot_start_ends_the_run(self):
        start = Children.start

        def no_scanner(children, target, args, tag, **kwargs):
            if tag == ('scanner', 1):
                raise BlockingIOError(errno.EAGAIN, 'Resource temporarily '
                                                    'unavailable')
            return start(children, target, args, tag, **kwargs)

        cleaner = self._cleaner(_workdir(self), self.FEW)
        with mock.patch.object(Children, 'start', no_scanner), \
                self.assertRaises(CleanerFatalError) as err:
            cleaner.execute()
        self.assertIn('could not start a process to scan the reports',
                      str(err.exception))
        self._no_children_left()

    def test_a_node_whose_reader_is_killed_stops_no_other_node(self):
        cleaner = self._cleaner(_workdir(self), self.FEW, no_overlap=True)
        write = sos.cleaner.engine.collect._write

        def killed(tar, member, path):
            # in the reader's process, as the OOM killer stops one with a
            # file in hand: no except clause gives its slot back
            if 'sosreport-cereal/var/log/messages' in path:
                os._exit(9)
            return write(tar, member, path)

        _stop_after(self, 300, 'the next node was never read')
        with mock.patch.object(sos.cleaner.engine.collect, '_write', killed), \
                self.assertLogs('sos_ui', level='INFO'):
            _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, ['sosreport-cereal.tar.xz'])
        self.assertEqual(len(tarballs), len(self.FEW) - 1)
        # which collect exits with EXIT_INCOMPLETE for
        self.assertTrue(cleaner.incomplete)
        self._no_children_left()

    def test_a_damaged_node_is_left_out_of_a_dry_run(self):
        # no node is extracted: the stream alone can tell
        for damaged, what in ((['joey'], '1 of 3 archives could not be '
                                         'scanned, so the proposed mapping '
                                         'leaves out what it holds'),
                              (['cereal', 'joey'], '2 of 3 archives could '
                                                   'not be scanned, so the '
                                                   'proposed mapping leaves '
                                                   'out what they hold')):
            with self.subTest(damaged=damaged), \
                    mock.patch.object(SoSCleaner, 'dry_run',
                                      return_value=True,
                                      new_callable=mock.PropertyMock):
                cleaner = self._cleaner(_workdir(self), self.FEW)
                for name in damaged:
                    self._damage(cleaner, name)
                with self.assertLogs('sos_ui', level='INFO') as logs, \
                        self.assertRaises(SystemExit) as stop:
                    cleaner.execute()
                self.assertEqual(stop.exception.code, 1)
                self.assertEqual(cleaner.results.unscanned,
                                 [f"sosreport-{name}" for name in damaged])
                said = '\n'.join(logs.output)
                self.assertIn('the tarball is damaged', said)
                self.assertIn(what, said)
                self._no_children_left()

    def test_a_node_that_is_no_archive_fails_a_dry_run(self):
        with mock.patch.object(SoSCleaner, 'dry_run', return_value=True,
                               new_callable=mock.PropertyMock):
            cleaner = self._cleaner(_workdir(self), self.FEW)
            # as the empty blob of a node collect could not fetch
            with open(join(cleaner.opts.target, 'sosreport-phreak.tar.xz'),
                      'wb'):
                pass
            with self.assertLogs('sos_ui', level='INFO') as logs, \
                    self.assertRaises(SystemExit) as stop:
                cleaner.execute()
        self.assertEqual(stop.exception.code, 1)
        self.assertEqual(cleaner.results.unscanned, [])
        self.assertIn("1 of the reports in sos-collector-gibson could not be "
                      "read, so the proposed mapping leaves out what it "
                      "holds: sosreport-phreak.tar.xz", '\n'.join(logs.output))
        self._no_children_left()

    def test_two_nodes_extracted_and_jobs_workers_at_most(self):
        for jobs in (1, 3):
            with self.subTest(jobs=jobs):
                cleaner = self._cleaner(_workdir(self), jobs=jobs)
                seen = {'nodes': 0, 'workers': 0, 'pools': 0}

                def look(pipeline, seen=seen, cleaner=cleaner):
                    top = join(cleaner.tmpdir, 'cleaner')
                    dirs = [name for name in _extracted_tops(top)
                            if name.startswith('sosreport-')]
                    pools = [run.pool for run in pipeline.runs
                             if run.pool is not None]
                    seen['nodes'] = max(seen['nodes'], len(dirs))
                    seen['pools'] = max(seen['pools'], len(pools))
                    # a node being packed takes a worker's place for each
                    # thread it is packed with
                    seen['workers'] = max(
                        seen['workers'], sum(pool.alive for pool in pools) +
                        sum(run.pack_threads for run in pipeline.runs
                            if run.stage == ArchiveRun.PACKING))

                def then_look(method, look=look):
                    def looked(pipeline, *args):
                        method(pipeline, *args)
                        look(pipeline)
                    return mock.patch.object(ArchivePipeline,
                                             method.__name__, looked)

                # at every step, and as each node's pack starts beside the
                # workers of the next
                with then_look(ArchivePipeline._show_progress), \
                        then_look(ArchivePipeline._rewritten), \
                        self.assertLogs('sos', level='INFO') as logs:
                    cleaner.execute()
                cleaner.finalize()
                self.assertEqual(seen['nodes'], 2)
                self.assertLessEqual(seen['workers'], jobs)
                self.assertGreaterEqual(seen['workers'], 1)
                self.assertLessEqual(seen['pools'], 2)
                self.assertTrue(any(
                    'At most 2 nodes were extracted at one time' in line
                    for line in logs.output))
                self._no_children_left()

    def _xz_blocks(self, path):
        """How many blocks the one xz stream at ``path`` has"""
        with open(path, 'rb') as packed:
            data = packed.read()
        stream = lzma.LZMADecompressor()
        stream.decompress(data)
        self.assertTrue(stream.eof)
        self.assertEqual(stream.unused_data, b'')
        size = (int.from_bytes(data[-8:-4], 'little') + 1) * 4
        return sos.utilities.BlockXZFile._read_number(
            data[-12 - size:-12], 1)[0]

    def test_nodes_are_packed_in_blocks_on_as_many_threads_as_jobs(self):
        cleaner = self._cleaner(_workdir(self), self.FEW, no_overlap=True)
        packs = []

        class NotingStep(Step):
            """A step that notes what a pack step is given"""
            def __init__(self, work, args, tag, children):
                if work.__name__ == '_pack_node':
                    packs.append(args[1:])
                super().__init__(work, args, tag, children)

        with mock.patch('sos.cleaner.engine.workers.Step', NotingStep), \
                mock.patch.object(sos.utilities.BlockXZFile, 'BLOCK', 512):
            _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(packs, [('xz', 3)] * len(self.FEW))
        # each one stream of several blocks
        for tarball in tarballs:
            self.assertGreater(self._xz_blocks(tarball), 1, tarball)
        self._no_children_left()

    def test_a_file_that_cannot_be_copied_into_the_collect_is_fatal(self):
        workdir = _workdir(self)
        cleaner = self._cleaner(workdir, compression_type='auto')
        cleaner.results.completed_reports = []
        collect = join(workdir, 'sos-collector-cleanertest')
        _write_tree(collect, {
            'sosreport-acidburn-obfuscated.tar.xz': 'x',
            'sos_logs/sos.log': 'quiet\n'})
        cleaner.nested_archive = mock.Mock(extracted_path=collect,
                                           is_tarfile=False)
        cleaner.main_archive = cleaner.nested_archive
        archive = mock.Mock()

        # pylint: disable-next=unused-argument
        def copy(path, dest, strict=False):
            if dest.endswith('.tar.xz') and strict:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

        archive.add_file.side_effect = copy

        # pylint: disable-next=unused-argument
        def setup(name):
            cleaner.archive = archive

        with mock.patch.object(cleaner, 'setup_archive', setup), \
                mock.patch.object(cleaner, 'write_cleaner_log'), \
                self.assertRaises(CleanerFatalError) as err:
            cleaner.rebuild_nested_archive()
        self.assertEqual(
            str(err.exception),
            'could not copy sosreport-acidburn-obfuscated.tar.xz into the '
            'obfuscated archive: No space left on device')
        archive.finalize.assert_not_called()

    def test_a_collect_archive_that_cannot_be_written_is_fatal(self):
        for target_is_tarball in (False, True):
            workdir = _workdir(self)
            cleaner = self._cleaner(workdir, compression_type='auto')
            cleaner.results.completed_reports = []
            collect = join(workdir, 'sos-collector-cleanertest')
            _write_tree(collect, {
                'sosreport-acidburn-obfuscated.tar.xz': 'x',
                'sos_logs/sos.log': 'quiet\n'})
            cleaner.nested_archive = mock.Mock(
                extracted_path=collect, is_tarfile=target_is_tarball)
            cleaner.main_archive = cleaner.nested_archive
            tarball = join(workdir, 'sos-collector-obfuscated.tar.xz')
            archive = mock.Mock()
            archive.name.return_value = tarball

            # pylint: disable-next=unused-argument
            def no_space(method, strict=False):
                # pylint: disable=cell-var-from-loop
                with open(tarball, 'w', encoding='utf-8') as part:
                    part.write('part')
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

            archive.finalize.side_effect = no_space

            # pylint: disable-next=unused-argument
            def setup(name):
                # pylint: disable=cell-var-from-loop
                cleaner.archive = archive

            with self.subTest(tarball=target_is_tarball), \
                    mock.patch.object(cleaner, 'setup_archive', setup), \
                    mock.patch.object(cleaner, 'write_cleaner_log'):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.rebuild_nested_archive()
                self.assertIn('No space left on device', str(err.exception))
                self.assertFalse(os.path.exists(tarball))
                # a directory target keeps its files; an extraction of
                # ours gives each up as it is copied
                left = sorted(os.listdir(collect))
                self.assertEqual(left, ['sos_logs'] if target_is_tarball
                                 else ['sos_logs',
                                       'sosreport-acidburn-obfuscated.tar.xz'])
                self.assertEqual(os.listdir(join(collect, 'sos_logs')),
                                 [] if target_is_tarball else ['sos.log'])

    @staticmethod
    def _extracting(func):
        """Extract each node with ``func``: in the pipeline, and in the
        collect's scan, which extracts the first nodes meanwhile"""
        stack = contextlib.ExitStack()
        for where in ('engine.pipeline', 'engine.collect'):
            stack.enter_context(
                mock.patch(f"sos.cleaner.{where}.extract_archive", func))
        return stack

    def test_a_pack_gone_without_a_word_is_given_up_while_one_talks(self):
        workdir = _workdir(self)
        cleaner = self._cleaner(workdir, self.FEW)
        compress = SoSReportArchive.compress
        gone = join(workdir, 'cereal-gone')

        def packing(archive, method, threads=1):
            if 'cereal' in archive.archive_path:
                with open(gone, 'w', encoding='utf-8') as f:
                    f.write(str(time.time()))
                os._exit(0)
            if 'acidburn' in archive.archive_path:
                # until four seconds after cereal's pack is gone
                end = time.monotonic() + 60
                while time.monotonic() < end:
                    if os.path.exists(gone):
                        end = min(end, time.monotonic() + 4)
                    logging.getLogger('sos').warning('still packing')
                    time.sleep(0.2)
            return compress(archive, method, threads)

        with mock.patch.object(SoSReportArchive, 'compress', packing), \
                self.assertLogs('sos_ui', level='INFO') as logs:
            _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, ['sosreport-cereal.tar.xz'])
        self.assertEqual(len(tarballs), 2)
        gave_up = [rec.created for rec in logs.records
                   if 'pack process exited with code 0' in rec.getMessage()]
        self.assertEqual(len(gave_up), 1, logs.output)
        with open(gone, encoding='utf-8') as f:
            died = float(f.read())
        # two looks a tick apart, not once acidburn's pack stops talking
        self.assertLess(gave_up[0] - died, 2.5)
        self._no_children_left()

    def test_a_node_whose_steps_said_a_lot_before_they_ended_is_kept(self):
        cleaner = self._cleaner(_workdir(self), self.FEW)
        collect = sos.cleaner.engine.collect

        def talking(work):
            def said_a_lot(*args, **kwargs):
                value = work(*args, **kwargs)
                for _ in range(200):
                    logging.getLogger('sos').warning('a member skipped')
                return value
            return said_a_lot

        class Slow(logging.Handler):
            """The parent, slowed by each message: what each step sent
            before it ended is still on its way once it has"""

            def emit(self, record):
                if record.getMessage() == 'a member skipped':
                    time.sleep(0.01)

        slow = Slow()
        logging.getLogger('sos').addHandler(slow)
        self.addCleanup(logging.getLogger('sos').removeHandler, slow)
        with mock.patch.object(collect, 'stream_node',
                               talking(collect.stream_node)), \
                mock.patch('sos.cleaner.engine.harvest.harvest_node',
                           talking(sos.cleaner.engine.harvest.harvest_node)), \
                mock.patch.object(SoSReportArchive, 'compress',
                                  talking(SoSReportArchive.compress)):
            _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, [])
        self.assertEqual(len(tarballs), len(self.FEW))
        self.assertFalse(cleaner.incomplete)
        self._no_children_left()

    def test_node_that_cannot_be_extracted_or_packed_is_left_out(self):
        for opts in ({}, {'no_overlap': True}):
            with self.subTest(**opts):
                self._left_out(opts)

    def _left_out(self, opts):
        cleaner = self._cleaner(_workdir(self), **opts)
        extract = sos.cleaner.engine.pipeline.extract_archive
        compress = SoSReportArchive.compress

        def no_extract(path, tmpdir):
            if 'cereal' in path:
                raise EOFError('Compressed file ended before the '
                               'end-of-stream marker was reached')
            return extract(path, tmpdir)

        def no_compress(archive, method, threads=1):
            if 'nikon' in archive.archive_path:
                os.kill(os.getpid(), signal.SIGKILL)
            return compress(archive, method, threads)

        with self._extracting(no_extract), \
                mock.patch.object(SoSReportArchive, 'compress',
                                  no_compress), \
                self.assertLogs('sos_ui', level='INFO') as logs:
            _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, ['sosreport-cereal.tar.xz',
                                            'sosreport-nikon.tar.xz'])
        self.assertEqual(len(tarballs), 3)
        said = '\n'.join(logs.output)
        self.assertIn('Exception while processing sosreport-cereal: '
                      'EOFError: Compressed file ended', said)
        self.assertIn('Failed to re-compress archive: the pack process '
                      'exited with code -9', said)
        self.assertEqual(len(cleaner.results.report_errors), 2)
        # the nodes after them were cleaned all the same
        for tarball in tarballs:
            with tarfile.open(tarball) as tar:
                for member in tar.getmembers():
                    if member.isfile():
                        self.assertNotIn(
                            b'example.com', tar.extractfile(member).read())
        # nothing of either is left extracted
        top = join(cleaner.tmpdir, 'cleaner')
        self.assertEqual([name for name in os.listdir(top)
                          if os.path.isdir(join(top, name))], [])
        self._no_children_left()

    def test_a_full_disk_on_a_node_fails_the_run(self):
        extract = sos.cleaner.engine.pipeline.extract_archive
        compress = SoSReportArchive.compress

        def full(where):
            def failing(*args, **kwargs):
                target = args[0]
                path = getattr(target, 'archive_path', target)
                if 'cereal' in path:
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                return where(*args, **kwargs)
            return failing

        for step, opts in (('extract', {}), ('pack', {}),
                           ('pack', {'no_overlap': True})):
            cleaner = self._cleaner(_workdir(self), self.FEW, **opts)
            with self.subTest(step=step, **opts), \
                    self._extracting(full(extract) if step == 'extract'
                                     else extract), \
                    mock.patch.object(SoSReportArchive, 'compress',
                                      full(compress) if step == 'pack'
                                      else compress):
                # no other node would fare better, and none is left out
                with self.assertLogs('sos_ui', level='INFO') as logs, \
                        self.assertRaises(CleanerFatalError) as err:
                    cleaner.execute()
                self.assertIn('No space left on device', str(err.exception))
                self.assertEqual(cleaner.left_out, [])
                failed = [line for line in logs.output
                          if line.endswith(' Obfuscation failed')]
                self.assertEqual(len(failed), 1, logs.output)
                self.assertIn('cereal', failed[0])
            self._no_children_left()

    def test_what_an_extraction_logs_is_logged_by_the_parent(self):
        cleaner = self._cleaner(_workdir(self), self.FEW)
        text = 'mess with the best, hack'
        events = []
        heard = logging.Handler()
        heard.emit = events.append
        soslog = logging.getLogger('sos')
        soslog.addHandler(heard)
        self.addCleanup(soslog.removeHandler, heard)

        def loud(*args):
            return _warn_then_return(text, *args)

        # pylint: disable-next=unused-argument
        def hide(pipeline):
            events.append('hide')

        with self._extracting(loud), \
                mock.patch.object(ArchivePipeline, '_hide_bar', hide), \
                mock.patch.object(CollectScan, '_hide_bar', hide):
            _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(len(tarballs), len(self.FEW))
        said = [place for place, event in enumerate(events)
                if event != 'hide'
                and event.getMessage() == f"{text} the planet"]
        # once a node, by this process, with the progress bar out of the way
        self.assertEqual(len(said), len(self.FEW))
        for place in said:
            self.assertEqual(events[place].process, os.getpid())
            self.assertEqual(events[place - 1], 'hide')

    def test_failed_worker_stops_every_child(self):
        _stop_after(self, 120, 'a worker that is gone was waited for')
        for effect, said, jobs in (
                (CleanerFatalError('gone'), 'workers failed on sosreport-', 3),
                (OSError(27, 'File too large'), 'File too large', 3),
                (SystemExit(0), 'workers stopped before finishing', 3),
                # the one there is, gone without a result
                (SystemExit(0), '1 of 1 worker stopped before finishing',
                 1)):
            with self.subTest(said=said):
                cleaner = self._cleaner(_workdir(self), self.FEW, jobs=jobs)
                started = mock.Mock(wraps=Children.start_worker)
                with mock.patch.object(FileEngine,
                                       'obfuscate_arc_file',
                                       side_effect=effect), \
                        mock.patch.object(Children, 'start_worker',
                                          autospec=True,
                                          side_effect=started):
                    with self.assertRaises(CleanerFatalError) as err:
                        cleaner.execute()
                self.assertIn(said, str(err.exception))
                if isinstance(effect, CleanerFatalError):
                    self.assertIn('): gone', str(err.exception))
                # two scans and one pass two at the most: no worker is
                # started in place of one that is gone
                self.assertLessEqual(started.call_count, 3 * 3)
                self.assertIn('some files were not obfuscated',
                              str(err.exception))
                self.assertEqual(cleaner.results.completed_reports, [])
                self._no_children_left()

    def test_a_node_not_put_in_place_is_still_there_as_collected(self):
        copy2 = shutil.copy2
        replace = os.replace

        for stop, status in (
                (OSError(errno.ENOSPC, os.strerror(errno.ENOSPC)),
                 EXIT_FAILED),
                (KeyboardInterrupt(), 130)):
            with self.subTest(stop=type(stop).__name__):
                cleaner = self._cleaner(_workdir(self), self.FEW)
                cleaner.in_place = False
                collect = cleaner.opts.target
                copied = []

                def copy(src, dst, **kwargs):
                    # pylint: disable=cell-var-from-loop
                    if '.sos-clean-' in dst:
                        copied.append(dst)
                        if len(copied) == 2:
                            with open(dst, 'w', encoding='utf-8') as part:
                                part.write('part')
                            raise stop
                    return copy2(src, dst, **kwargs)

                # the collect directory is on another filesystem
                def across(src, dst, collect=collect):
                    if str(dst).startswith(f"{collect}/") and \
                            '.sos-clean-' not in str(src):
                        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
                    return replace(src, dst)

                with mock.patch('sos.cleaner.shutil.copy2', copy), \
                        mock.patch('sos.cleaner.os.replace', across), \
                        _leaving() as _exit, \
                        mock.patch.object(cleaner, '_exit',
                                          side_effect=SystemExit) as fail, \
                        self.assertLogs('sos_ui', level='ERROR') as logs:
                    with self.assertRaises(SystemExit):
                        cleaner.execute()
                (fail if status == EXIT_FAILED else _exit) \
                    .assert_called_once_with(status)
                # one node cleaned, the others as collected, and no part
                collected = [f"sosreport-{node}.tar.xz" for node in self.FEW]
                there = os.listdir(collect)
                self.assertNotIn('part', ''.join(there))
                kept = sorted(set(there) & set(collected))
                self.assertEqual(len(kept), len(self.FEW) - 1)
                cleaned = [name for name in there
                           if name.endswith('-obfuscated.tar.xz')]
                self.assertEqual(len(cleaned), 1)
                said = '\n'.join(logs.output)
                self.assertIn(f"{collect} was changed in place", said)
                if status == EXIT_FAILED:
                    self.assertIn('No space left on device; it holds these '
                                  f"as collected: {', '.join(kept)}", said)
                    continue
                listed = re.findall(r'\n\t(sosreport-\w+\.tar\.xz): (\S+)',
                                    said)
                self.assertEqual(sorted(name for name, _ in listed), kept)
                for _, copy_left in listed:
                    self.assertTrue(os.path.isfile(copy_left), copy_left)

    def test_a_console_gone_stops_every_child(self):
        _stop_after(self, 120, 'a worker was left running')
        # each place a run of workers stops, with a bar that could not be
        # blanked either, as one writing to a pipe whose reader is gone
        children = []

        def gone(*_):
            children.extend(multiprocessing.active_children())
            raise BrokenPipeError(32, 'Broken pipe')

        for stage, method in ((CollectScan, '_hear'),
                              (ArchivePipeline, '_take')):
            with self.subTest(stage=stage.__name__):
                cleaner = self._cleaner(_workdir(self))
                children.clear()
                with mock.patch.object(stage, method, gone), \
                        mock.patch.object(ArchivePipeline, '_hide_bar',
                                          gone), \
                        mock.patch.object(CollectScan, '_hide_bar', gone):
                    with self.assertRaises(BrokenPipeError):
                        cleaner.execute()
                for proc in children:
                    # so that one left running fails the test, not its exit
                    self.addCleanup(proc.kill)
                self.assertGreater(len(children), 0)
                self.assertEqual([proc.is_alive() for proc in children],
                                 [False] * len(children))

    def test_cancel_stops_every_child(self):
        cleaner = self._cleaner(_workdir(self))
        children = []

        # pylint: disable-next=unused-argument
        def interrupted(pipeline, *_):
            children.extend(multiprocessing.active_children())
            raise KeyboardInterrupt

        def slow_for_one(path, tmpdir):
            # still being extracted when the first node's extraction is
            # taken, which is when the interrupt comes
            if 'cereal' in path:
                time.sleep(60)
            return extract_archive(path, tmpdir)

        with mock.patch.object(ArchivePipeline, '_take', interrupted), \
                mock.patch('sos.cleaner.engine.pipeline.extract_archive',
                           slow_for_one), \
                _leaving() as _exit, \
                self.assertLogs('sos_ui', level='ERROR'):
            with self.assertRaises(SystemExit):
                cleaner.execute()
        _exit.assert_called_once_with(130)
        # at least the extraction that was not over
        self.assertGreater(len(children), 0)
        self.assertEqual([proc.is_alive() for proc in children],
                         [False] * len(children))
