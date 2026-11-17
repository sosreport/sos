# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import fnmatch
import os
import shutil
import tarfile
import tempfile
import unittest
from os.path import join
from unittest import mock

from sos.cleaner import SoSCleaner
from sos.cleaner.exceptions import CleanerFatalError
from sos.cleaner.archives.sos import (SoSReportArchive, SoSReportDirectory,
                                      SoSCollectorArchive,
                                      SoSCollectorDirectory)
from tests.unittests.cleaner_tests.cleaner_utils import _in_place_cleaner


class NestedArchiveTests(unittest.TestCase):
    """A sos collect tarball is cleaned node by node, and nothing of a node
    that could not be cleaned is written; archive types are told apart by
    the target's own name and content."""

    NODES = (('acidburn', '10.0.0.2'), ('plague', '10.0.0.4'),
             ('zerocool', '10.0.0.3'))

    def _workdir(self):
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        return workdir

    @staticmethod
    def _tar(source, dest):
        with tarfile.open(dest, 'w:xz') as tar:
            tar.add(source, arcname=os.path.basename(source))
        shutil.rmtree(source)

    def _collect_dir(self, workdir, nodes=NODES):
        """An extracted sos collect tarball: one report tarball a node,
        and the collector's own log."""
        outer = join(workdir, 'sos-collector-gibson')
        os.makedirs(join(outer, 'sos_logs'))
        for node, address in nodes:
            root = join(workdir, f"sosreport-{node}")
            os.makedirs(join(root, 'etc'))
            with open(join(root, 'etc/hosts'), 'w', encoding='utf-8') as f:
                f.write(f"{address} {node}.example.com\n")
            self._tar(root, join(outer, f"sosreport-{node}.tar.xz"))
        with open(join(outer, 'sos_logs/sos.log'), 'w',
                  encoding='utf-8') as f:
            f.write('collected from plague.example.com at 10.0.0.4\n')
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

    def test_a_node_that_fails_is_not_written_as_collected(self):
        workdir = self._workdir()
        outer = self._collect_dir(workdir)
        target = f"{outer}.tar.xz"
        self._tar(outer, target)
        compress = SoSReportArchive.compress

        def crash(archive, method):
            if 'plague' in archive.archive_path:
                raise OSError(28, 'No space left on device')
            return compress(archive, method)

        cleaner = self._clean(workdir, target)
        with mock.patch.object(SoSReportArchive, 'compress', crash), \
                self.assertLogs('sos_ui', level='WARNING') as logs:
            _, written = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, ['sosreport-plague.tar.xz'])
        self.assertTrue(cleaner.incomplete)
        self.assertIn('1 of 3 reports could not be obfuscated',
                      cleaner.incomplete_msg())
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
        for tarball in written:
            for name, content in self._members(tarball).items():
                self.assertNotIn('example.com', content, name)
        with open(join(packed, 'sos_logs/sos.log'), encoding='utf-8') as f:
            log = f.read()
        self.assertNotIn('plague', log)
        self.assertNotIn('10.0.0.4', log)

    def test_collect_keeps_its_failed_nodes(self):
        compress = SoSReportArchive.compress

        def crash(archive, method):
            if any(node in archive.archive_path for node in failing):
                raise OSError(28, 'No space left on device')
            return compress(archive, method)

        # one node: it is moved out of the tmp dir that collect removes,
        # as collected, and named
        failing = ('plague',)
        workdir = self._workdir()
        outer = self._collect_dir(workdir)
        node = join(outer, 'sosreport-plague.tar.xz')
        with open(node, 'rb') as f:
            collected = f.read()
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
        self.assertTrue(any(kept[0] in line for line in logs.output))
        self.assertFalse(os.path.exists(node))
        # the permission bits alone
        self.assertEqual(
            os.stat(os.path.dirname(kept[0])).st_mode & 0o777, 0o700)
        # every node: nothing is moved, removed or cleaned, so that all
        # is where collect says it kept it
        failing = ('acidburn', 'plague', 'zerocool')
        workdir = self._workdir()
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

    def test_a_failure_on_the_collect_archive_itself_is_fatal(self):
        workdir = self._workdir()
        outer = self._collect_dir(workdir)
        target = f"{outer}.tar.xz"
        self._tar(outer, target)
        scan = SoSCleaner.scan_report

        def crash(cleaner, archive):
            if archive is cleaner.nested_archive:
                raise PermissionError(13, 'Permission denied')
            return scan(cleaner, archive)

        cleaner = self._clean(workdir, target)
        with mock.patch.object(SoSCleaner, 'scan_report', crash), \
                self.assertRaises(CleanerFatalError) as err:
            cleaner.execute()
        # its own files would otherwise be written as collected, with
        # every node cleaned and nothing to say they were not
        self.assertIn('PermissionError', str(err.exception))
        self.assertEqual(cleaner.report_errors, [])

    def test_cleaned_nodes_are_skipped_by_name_only(self):
        workdir = self._workdir()
        outer = self._collect_dir(workdir, nodes=self.NODES[:1])
        # a file whose name merely starts as a node's tarball does
        with open(join(outer, 'sosreport-notes.txt'), 'w',
                  encoding='utf-8') as f:
            f.write('ask acidburn.example.com about 10.0.0.2\n')
        cleaner = self._clean(workdir, outer)
        _, written = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.left_out, [])
        self.assertEqual(cleaner.nested_archive.cleaned_archives,
                         {os.path.basename(written[0])})
        with open(join(outer, 'sosreport-notes.txt'),
                  encoding='utf-8') as f:
            notes = f.read()
        self.assertNotIn('acidburn', notes)
        self.assertNotIn('10.0.0.2', notes)

    def test_report_tree_inside_a_data_directory_is_cleaned(self):
        workdir = self._workdir()
        data = join(workdir, 'cases')
        os.makedirs(join(data, 'sosreport-joey/etc'))
        with open(join(data, 'sosreport-joey/etc/motd'), 'w',
                  encoding='utf-8') as f:
            f.write('welcome to 10.0.0.9\n')
        cleaner = self._clean(workdir, data)
        cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.main_archive.type_name, 'data_dir')
        with open(join(data, 'sosreport-joey/etc/motd'),
                  encoding='utf-8') as f:
            self.assertNotIn('10.0.0.9', f.read())

    def test_archive_type_comes_from_the_target_itself(self):
        workdir = self._workdir()
        # a collect tarball kept under a directory named like a report
        cases = join(workdir, 'sosreport-cases')
        os.makedirs(cases)
        outer = self._collect_dir(cases, nodes=self.NODES[:1])
        tarball = f"{outer}.tar.xz"
        shutil.copytree(outer, join(workdir, 'extracted'))
        self._tar(outer, tarball)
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

    def test_one_completed_node_is_still_repacked_as_a_collect_archive(self):
        workdir = self._workdir()
        outer = self._collect_dir(workdir, nodes=self.NODES[:1])
        target = f"{outer}.tar.xz"
        self._tar(outer, target)
        cleaner = self._clean(workdir, target)
        # as sos clean runs it
        cleaner.in_place = False
        cleaner.from_cmdline = False
        cleaner.opts.target = target
        rebuilt = join(workdir, 'rebuilt.tar')
        with open(rebuilt, 'w', encoding='utf-8'):
            pass
        with mock.patch.object(SoSCleaner, 'rebuild_nested_archive',
                               return_value=rebuilt) as rebuild, \
                mock.patch.object(SoSCleaner, 'cleanup'):
            cleaner.execute()
        rebuild.assert_called_once()
