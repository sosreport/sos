# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import contextlib
import json
import logging
import os
import stat
import tarfile
import tempfile
import unittest
from os.path import join
from unittest import mock

from sos.cleaner import SoSCleaner
from sos.component import SoSComponent
from sos.cleaner.exceptions import (CleanerFatalError, EXIT_FAILED,
                                    EXIT_INCOMPLETE)
from sos.cleaner.archives import SoSObfuscationArchive
from sos.cleaner.engine.context import RunResults
from sos.collector import SoSCollector
from sos.report import SoSReport
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.engine.pipeline import ArchiveRun
from tests.unittests.cleaner_tests.cleaner_utils import (_as_sos_clean,
                                                         _in_place_cleaner,
                                                         _pack, _write_tree)


class CleanConfigSectionTests(unittest.TestCase):
    """The [clean] section of sos.conf, as report and collect read it for
    --clean"""

    DEFAULTS = {'dry_run': False, 'keywords': [], 'clean': False,
                'config_file': ''}

    def _load(self, cmdline, conf):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'sos.conf')
            with open(path, 'w', encoding='utf-8') as f:
                f.write(conf)
            component = mock.Mock(cmdline=cmdline,
                                  _arg_defaults=dict(self.DEFAULTS))
            component.parser._actions = []
            component.args.config_file = path
            component.args.component = cmdline[0]
            component.apply_options_from_cmdline.side_effect = lambda o: o
            with mock.patch('sos.component.os.getuid', return_value=0):
                return SoSComponent.load_options(component)

    def test_clean_dry_run_is_not_the_dry_run_of_report(self):
        conf = '[clean]\ndry-run = true\nkeywords = gibson\n'
        for flag in ('--clean', '--cleaner', '--mask'):
            with self.subTest(flag=flag):
                opts = self._load(['report', flag], conf)
                self.assertEqual(opts.keywords, ['gibson'])
                self.assertFalse(opts.dry_run)
        # the section is not read without the flag
        self.assertEqual(self._load(['report'], conf).keywords, [])

    def test_report_keeps_its_own_dry_run(self):
        opts = self._load(['report', '--clean'],
                          '[report]\ndry-run = true\n[clean]\n')
        self.assertTrue(opts.dry_run)

    def test_clean_reads_its_own_dry_run(self):
        opts = self._load(['clean'], '[clean]\ndry-run = true\n')
        self.assertTrue(opts.dry_run)


class CleanerHookFatalTests(unittest.TestCase):
    """Report and collect never package what a failed cleaner touched, and
    exit non-zero"""

    def test_report_exits_non_zero_on_fatal_error(self):
        for quiet in (False, True):
            with self.subTest(quiet=quiet):
                report = mock.Mock()
                report.opts = mock.Mock(
                    list_plugins=False, list_profiles=False,
                    list_presets=False, add_preset='', del_preset='',
                    no_env_vars=True, no_report=True, no_postproc=True,
                    quiet=quiet)
                report.final_work.side_effect = CleanerFatalError('gone')
                report._exit.side_effect = SystemExit
                report.archive.get_archive_path.return_value = \
                    '/var/tmp/sos.davinci/sosreport-zerocool'
                with self.assertRaises(SystemExit):
                    SoSReport.execute(report)
                # what was collected is kept, and named, to be cleaned later
                report.cleanup.assert_not_called()
                said = report.ui_log.error.call_args[0][0]
                self.assertIn('/var/tmp/sos.davinci/sosreport-zerocool', said)
                self.assertIn('sos clean', said)
                report._exit.assert_called_once_with(EXIT_FAILED)
                # --quiet takes the console off the UI log; errors of the
                # sos log still reach stderr, once
                if quiet:
                    report.soslog.error.assert_called_once_with(said)
                else:
                    report.soslog.error.assert_not_called()

    def test_report_does_not_package_after_any_cleaner_error(self):
        # not only after a fatal one: the report was asked for obfuscated
        for stage, virus in (('execute', CleanerFatalError('davinci')),
                             ('start', ValueError('davinci')),
                             ('execute', KeyError('davinci')),
                             ('execute', OSError(28, 'No space left'))):
            report = mock.Mock()
            report.opts.clean = True
            with self.subTest(stage=stage, virus=virus), \
                    mock.patch('sos.report.SoSCleaner') as cleaner:
                if stage == 'start':
                    cleaner.side_effect = virus
                else:
                    cleaner.return_value.execute.side_effect = virus
                with self.assertRaises(CleanerFatalError) as err:
                    SoSReport.final_work(report)
                if not isinstance(virus, CleanerFatalError):
                    self.assertIs(err.exception.__cause__, virus)
                    self.assertIn(type(virus).__name__, str(err.exception))
                report.archive.finalize.assert_not_called()
                report.archive.add_final_manifest_data.assert_not_called()
                report.policy.display_results.assert_not_called()

    def test_collector_does_not_package_after_any_cleaner_error(self):
        for stage, virus in (('execute', CleanerFatalError('davinci')),
                             ('start', ValueError('davinci')),
                             ('execute', KeyError('davinci')),
                             ('execute', OSError(28, 'No space left'))):
            collector = mock.Mock()
            collector.client_list = [
                mock.Mock(file_list=['sosreport-joey.tar.xz'])]
            collector.opts.clean = True
            collector.tmpdir = '/var/tmp/sos-collector-phreak'
            collector.kept_msg = lambda c=collector: \
                SoSCollector.kept_msg(c)
            collector.exit.side_effect = SystemExit
            with self.subTest(stage=stage, virus=virus), \
                    mock.patch('sos.collector.SoSCleaner') as cleaner:
                if stage == 'start':
                    cleaner.side_effect = virus
                else:
                    cleaner.return_value.execute.side_effect = virus
                with self.assertRaises(SystemExit):
                    SoSCollector.create_cluster_archive(collector)
                collector.exit.assert_called_once()
                said, status = collector.exit.call_args[0]
                self.assertEqual(status, EXIT_FAILED)
                if not isinstance(virus, CleanerFatalError):
                    self.assertIn(type(virus).__name__, said)
                self.assertIn('No archive was created', said)
                # the reports collected are kept, and named
                self.assertTrue(collector.exit.call_args[1]['keep'])
                self.assertIn('/var/tmp/sos-collector-phreak', said)
                collector.archive.add_file.assert_not_called()
                collector.archive.finalize.assert_not_called()

    def test_collector_stops_when_it_cannot_package_a_report(self):
        # as on a disk that fills: the reports, removed from the nodes, are
        # kept where they were collected
        def full(*_args, strict=False, **_kwargs):
            if strict:
                raise OSError(28, 'No space left on device')
            return '/var/tmp/sos-collector-phreak/sos-collector-phreak.tar'

        for failing in ('add_file', 'finalize'):
            collector = mock.Mock()
            collector.client_list = [
                mock.Mock(file_list=['sosreport-joey.tar.xz'])]
            collector.opts.clean = False
            collector.tmpdir = '/var/tmp/sos-collector-phreak'
            collector.exit.side_effect = SystemExit
            getattr(collector.archive, failing).side_effect = full
            with self.subTest(failing=failing), \
                    mock.patch('os.rename') as rename, \
                    self.assertRaises(SystemExit):
                SoSCollector.create_cluster_archive(collector)
            rename.assert_not_called()
            said, status = collector.exit.call_args[0]
            self.assertEqual(status, 2)
            self.assertIn('No space left on device', said)
            self.assertTrue(collector.exit.call_args[1]['keep'])

    def test_collector_exit_keeps_what_was_collected_when_asked(self):
        for keep, error, cleaned in ((True, EXIT_FAILED, False),
                                     (False, EXIT_FAILED, True),
                                     (False, 130, False)):
            collector = mock.Mock(cluster=None)
            with self.subTest(keep=keep, error=error), \
                    self.assertRaises(SystemExit) as stop:
                SoSCollector.exit(collector, 'gone', error, keep=keep)
            self.assertEqual(stop.exception.code, error)
            self.assertEqual(collector.cleanup.called, cleaned)

    def test_in_place_cleaner_raises_when_no_report_is_obfuscated(self):
        # report and collect have nothing to package then, and are told
        # so with the reason, instead of being handed nothing to unpack
        with tempfile.TemporaryDirectory() as workdir:
            target = join(workdir, 'sosreport-zerocool')
            os.makedirs(join(target, 'sos_logs'))
            _write_tree(target, {'hosts': '10.20.30.40 gibson\n'})
            cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                           jobs=1, quiet=True)
            cleaner.set_target_path(target)
            with mock.patch.object(ArchiveRun, 'rename',
                                   side_effect=RuntimeError('garbage file')):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.execute()
            self.assertIn('no report could be obfuscated',
                          str(err.exception))
            self.assertIn('RuntimeError: garbage file', str(err.exception))

    @staticmethod
    def _unlisted_walk(name):
        """``os.walk()`` as where the directory ``name`` cannot be listed,
        as for one another user owns, whoever runs the test."""
        walk = os.walk

        def unlisted(top, topdown=True, onerror=None, followlinks=False):
            if os.path.basename(top) == name:
                if onerror is not None:
                    onerror(PermissionError(13, 'Permission denied', top))
                return
            for dirpath, dirs, files in walk(top, topdown, onerror,
                                             followlinks):
                found = [d for d in dirs if d == name]
                if found and topdown:
                    dirs.remove(name)
                    if onerror is not None:
                        onerror(PermissionError(
                            13, 'Permission denied', join(dirpath, name)))
                yield dirpath, dirs, files
        return unlisted

    def _directory_target(self, workdir, secret):
        target = join(workdir, 'sosreport-zerocool')
        os.makedirs(join(target, 'sos_logs'))
        os.makedirs(join(target, 'etc', 'davinci'))
        _write_tree(target, {'etc/hosts': '10.20.30.40 gibson\n'})
        if secret:
            _write_tree(target, {'etc/davinci/secret': '10.20.30.40 gibson\n'})
        cleaner, _ = _in_place_cleaner(self, workdir, start=False, jobs=1,
                                       quiet=True)
        cleaner.set_target_path(target)
        return cleaner, target

    def test_a_directory_that_cannot_be_listed_is_never_shipped(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._directory_target(workdir, secret=True)
            with mock.patch('os.walk', self._unlisted_walk('davinci')):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.execute()
            self.assertIn("'etc/davinci' could not be listed",
                          str(err.exception))

    def test_an_empty_directory_that_cannot_be_listed_is_removed(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, target = self._directory_target(workdir, secret=False)
            with mock.patch('os.walk', self._unlisted_walk('davinci')), \
                    self.assertLogs('sos', level='WARNING') as logs:
                cleaner.execute()
            cleaner.finalize()
            self.assertFalse(os.path.exists(join(target, 'etc', 'davinci')))
            self.assertIn('etc/davinci/', cleaner.results.failed_files)
            self.assertTrue(any("Removed 'etc/davinci'" in line
                                for line in logs.output))
            with open(join(target, 'etc', 'hosts'), encoding='utf-8') as f:
                self.assertNotIn('10.20.30.40', f.read())

    def test_a_path_that_cannot_be_made_readable_is_warned_of(self):
        with tempfile.TemporaryDirectory() as workdir:
            target = join(workdir, 'sosreport-zerocool')
            os.makedirs(join(target, 'etc'))
            for name in ('hosts', 'motd'):
                with open(join(target, 'etc', name), 'w',
                          encoding='utf-8') as f:
                    f.write('10.20.30.40 gibson\n')
                os.chmod(join(target, 'etc', name), 0o200)
            archive = SoSObfuscationArchive(target, workdir, [], [])
            chmod = os.chmod

            def denied(path, mode, *args, **kwargs):
                if path.endswith('hosts'):
                    raise PermissionError(1, 'Operation not permitted')
                return chmod(path, mode, *args, **kwargs)
            with mock.patch('sos.cleaner.archives.os.getuid',
                            return_value=1000), \
                    mock.patch('sos.cleaner.archives.os.chmod', denied), \
                    self.assertLogs('sos', level='WARNING') as logs:
                archive.set_extracted(None)
            # each path on its own: one that fails stops no other
            self.assertTrue(any("access to 'etc/hosts'" in line
                                for line in logs.output))
            self.assertEqual(
                stat.S_IMODE(os.stat(join(target, 'etc', 'motd')).st_mode),
                0o600)

    def test_exit_statuses_tell_incomplete_from_failed(self):
        self.assertEqual((EXIT_INCOMPLETE, EXIT_FAILED), (3, 4))
        cleaner = mock.Mock(left_out=[], unreadable_nodes=[], unallocated={},
                            results=RunResults())
        cleaner.results.failed_files = ['garbage']
        incomplete = SoSCleaner.incomplete.fget
        # a file removed because it could not be obfuscated is not one
        self.assertFalse(incomplete(cleaner))
        cleaner.left_out = ['sosreport-joey.tar.xz']
        self.assertTrue(incomplete(cleaner))
        cleaner.left_out, cleaner.results.missed = [], 2
        self.assertTrue(incomplete(cleaner))
        cleaner.results.missed, cleaner.results.unrenamed = 0, 1
        self.assertTrue(incomplete(cleaner))
        self.assertIn('1 directory or symlink could not be renamed and '
                      'keeps a name that was to be obfuscated. It is listed',
                      SoSCleaner.incomplete_msg(cleaner))
        cleaner.results.unrenamed = 0
        cleaner.unallocated = {'10.0.0.4': 'full'}
        self.assertTrue(incomplete(cleaner))
        self.assertIn('1 item could not be given an obfuscated value',
                      SoSCleaner.incomplete_msg(cleaner))

    def test_clean_exits_failed_when_no_report_is_obfuscated(self):
        with tempfile.TemporaryDirectory() as workdir:
            target = join(workdir, 'sosreport-zerocool')
            os.makedirs(join(target, 'sos_logs'))
            cleaner = _as_sos_clean(_in_place_cleaner(
                self, workdir, start=False, jobs=1, quiet=True)[0], target)
            with mock.patch.object(ArchiveRun, 'rename',
                                   side_effect=RuntimeError('garbage')), \
                    mock.patch.object(SoSCleaner, 'cleanup'), \
                    self.assertRaises(SystemExit) as err:
                cleaner.execute()
            self.assertEqual(err.exception.code, EXIT_FAILED)

    @staticmethod
    def _rename_dirs(root, paths, names, kept=()):
        """rename_directories() over a tree of ``paths`` under ``root``,
        with ``names`` as what obfuscate_name() gives, or raises if it is
        an exception, and the archive's ``kept_dirs`` as ``kept`` names
        them under ``root``."""
        for path in paths:
            os.makedirs(join(root, path))

        def obfuscated(name):
            new = names.get(name, name)
            if isinstance(new, Exception):
                raise new
            return new

        context = mock.Mock()
        context.obfuscate_name.side_effect = obfuscated
        archive = mock.Mock(extracted_path=root,
                            kept_dirs=tuple(join(root, path) for path in kept))
        # the names here are short enough to keep as they are
        archive.fit_name_max.side_effect = lambda name: name
        archive.get_directory_list.return_value = [
            path for path, _, _ in os.walk(root)]
        return ArchiveRun.rename_directories(
            mock.Mock(context=context, archive=archive))

    def test_a_directory_whose_new_name_is_taken_gets_a_free_one(self):
        # net/host0 is not empty and host1 is: neither is replaced, and
        # neither stops a rename
        with tempfile.TemporaryDirectory() as root:
            unrenamed = self._rename_dirs(
                root, ('net/gibson/x', 'net/host0/y', 'kate/z', 'host1'),
                {'gibson': 'host0', 'kate': 'host1'})
            self.assertEqual(unrenamed, [])
            self.assertEqual(sorted(os.listdir(root)),
                             ['host1', 'host1-1', 'net'])
            self.assertEqual(os.listdir(join(root, 'host1')), [])
            self.assertEqual(os.listdir(join(root, 'host1-1')), ['z'])
            self.assertEqual(os.listdir(join(root, 'net', 'host0')), ['y'])
            self.assertEqual(os.listdir(join(root, 'net', 'host0-1')),
                             ['x'])

    def test_names_that_obfuscate_to_one_are_settled_in_name_order(self):
        # whatever order the file system lists them in
        listdir = os.listdir
        with tempfile.TemporaryDirectory() as root, \
                mock.patch('sos.cleaner.engine.pipeline.os.listdir',
                           side_effect=lambda p: sorted(listdir(p),
                                                        reverse=True)):
            self._rename_dirs(root, ('gibson/b', 'Gibson/a'),
                              {'gibson': 'host0', 'Gibson': 'host0'})
            self.assertEqual(os.listdir(join(root, 'host0')), ['a'])
            self.assertEqual(os.listdir(join(root, 'host0-1')), ['b'])

    def test_a_directory_that_cannot_be_renamed_keeps_the_rest_going(self):
        # net/gibson is renamed before kate: it keeps its name and is
        # named, and kate is still renamed
        rename = os.rename

        def refused(src, dst):
            if os.path.basename(src) == 'gibson':
                raise PermissionError(13, 'Permission denied')
            rename(src, dst)

        with tempfile.TemporaryDirectory() as root, \
                mock.patch('sos.cleaner.engine.pipeline.os.rename',
                           side_effect=refused):
            unrenamed = self._rename_dirs(
                root, ('net/gibson/x', 'kate/z'),
                {'gibson': 'host0', 'kate': 'host1'})
            self.assertEqual(unrenamed, [join('net', 'gibson')])
            self.assertEqual(sorted(os.listdir(root)), ['host1', 'net'])
            self.assertEqual(os.listdir(join(root, 'net')), ['gibson'])

    def test_a_collects_own_root_is_left_for_it_to_rename(self):
        with tempfile.TemporaryDirectory() as root:
            self._rename_dirs(
                root, ('sos-collector-gibson-2026/sos_logs/gibson', 'gibson'),
                {'gibson': 'host0', 'sos-collector-gibson-2026':
                 'sos-collector-host0-2026'},
                kept=('sos-collector-gibson-2026',))
            self.assertEqual(sorted(os.listdir(root)),
                             ['host0', 'sos-collector-gibson-2026'])
            self.assertEqual(os.listdir(join(root, 'sos-collector-gibson-2026',
                                             'sos_logs')), ['host0'])

    def test_a_directory_name_a_parser_fails_on_is_not_renamed(self):
        with tempfile.TemporaryDirectory() as root:
            unrenamed = self._rename_dirs(
                root, ('net/gibson/x', 'kate/z'),
                {'gibson': RuntimeError('garbage'), 'kate': 'host1'})
            self.assertEqual(unrenamed, [join('net', 'gibson')])
            self.assertEqual(sorted(os.listdir(root)), ['host1', 'net'])

    def test_clean_exits_non_zero_after_leaving_a_name_or_an_item(self):
        rename = os.rename

        def refused(src, dst):
            if os.path.basename(src) == 'zerocool.example.com':
                raise PermissionError(13, 'Permission denied')
            rename(src, dst)

        def skimmed(mapping, item):
            raise ValueError(f"no {mapping.cname} values left for {item}")

        for left, patch, said in (
                ('directory',
                 mock.patch('sos.cleaner.engine.pipeline.os.rename',
                            side_effect=refused),
                 "1 directory or symlink could not be renamed and keeps a "
                 "name that was to be obfuscated. It is listed in the log"),
                ('item',
                 mock.patch.object(SoSIPMap, 'sanitize_item', skimmed),
                 "1 item could not be given an obfuscated value and was "
                 "left as written wherever it stands: 10.20.30.40.")):
            with self.subTest(left=left), \
                    tempfile.TemporaryDirectory() as workdir:
                root = join(workdir, 'sosreport-zerocool')
                os.makedirs(join(root, 'sos_logs'))
                _write_tree(root, {
                    'ifcfg-eth0': 'IPADDR=10.20.30.40\n',
                    'var/log/remote/zerocool.example.com/messages': 'up\n'})
                tarball = join(workdir, 'sosreport-zerocool.tar')
                _pack(root, tarball, 'w')
                cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                               jobs=1, quiet=True,
                                               domains=['example.com'])
                _as_sos_clean(cleaner, tarball)
                with patch, \
                        mock.patch.object(SoSCleaner, 'cleanup'), \
                        mock.patch.object(SoSCleaner, 'write_cleaner_log'), \
                        self.assertLogs('sos_ui', level='INFO') as logs, \
                        self.assertRaises(SystemExit) as err:
                    cleaner.execute()
                self.assertEqual(err.exception.code, EXIT_INCOMPLETE)
                self.assertEqual(len([name for name in os.listdir(workdir)
                                      if '-obfuscated.tar' in name]), 2)
                output = '\n'.join(logs.output)
                for text in (said, "Obfuscated 1 report; the obfuscation "
                             "is INCOMPLETE", "Review what the log names "
                             "before you send"):
                    self.assertIn(text, output)
                self.assertNotIn("found only by the second pass", output)

    def test_clean_exits_non_zero_after_writing_an_archive_with_misses(self):
        # pass one of the second run does not find the address
        for virus, no_update in ((False, False), (True, False), (True, True)):
            status = EXIT_INCOMPLETE if virus else None
            with self.subTest(virus=virus, no_update=no_update), \
                    tempfile.TemporaryDirectory() as workdir:
                root = join(workdir, 'sosreport-zerocool')
                os.makedirs(join(root, 'sos_logs'))
                _write_tree(root, {'ifcfg-eth0': 'IPADDR=10.20.30.40\n'})
                tarball = join(workdir, 'sosreport-zerocool.tar')
                _pack(root, tarball, 'w')
                cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                               jobs=1, quiet=True,
                                               no_update=no_update)
                _as_sos_clean(cleaner, tarball)
                scan = SoSIPParser.scan_items
                with mock.patch.object(SoSIPParser, 'scan_items',
                                       (lambda *args: []) if virus
                                       else scan), \
                        mock.patch.object(SoSCleaner, 'cleanup'), \
                        mock.patch.object(SoSCleaner, 'write_cleaner_log'), \
                        self.assertLogs('sos_ui', level='INFO') as logs:
                    if status:
                        with self.assertRaises(SystemExit) as err:
                            cleaner.execute()
                        self.assertEqual(err.exception.code, status)
                    else:
                        self.assertIsNone(cleaner.execute())
                # the archive is written either way
                self.assertEqual(len([name for name in os.listdir(workdir)
                                      if '-obfuscated.tar' in name]), 2)
                output = '\n'.join(logs.output)
                for said in ("WARNING: sosreport-zerocool: 1 item found "
                             "only by the second pass was left",
                             "1 item was found only by the second pass",
                             "Obfuscated 1 report; the obfuscation is "
                             "INCOMPLETE",
                             "There is 1 file with incomplete obfuscations.",
                             "Review what the log names before you send"):
                    self.assertEqual(said in output, virus, output)
                # which only a run that updates the mapping file may cure
                self.assertEqual("A second run with the same mapping file "
                                 "may replace it" in output,
                                 virus and not no_update, output)
                for said in ("Successfully obfuscated 1 report\n",
                             "Please send the obfuscated archive"):
                    self.assertEqual(said in output, not virus, output)

    @unittest.skipIf(os.getuid() == 0, 'root can write anywhere')
    def test_a_mapping_file_not_updated_is_said_after_the_success(self):
        def type_cookie(src, dest):
            raise OSError(28, 'No space left on device')

        # said last, and said too where the archive cannot be moved out
        for moved in (True, False):
            with self.subTest(moved=moved), \
                    tempfile.TemporaryDirectory() as workdir:
                root = join(workdir, 'sosreport-zerocool')
                os.makedirs(join(root, 'sos_logs'))
                _write_tree(root, {'ifcfg-eth0': 'IPADDR=10.20.30.40\n'})
                tarball = join(workdir, 'sosreport-zerocool.tar')
                _pack(root, tarball, 'w')
                cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                               jobs=1, quiet=True)
                os.chmod(join(workdir, 'cleaner'), 0o500)
                _as_sos_clean(cleaner, tarball)
                try:
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(
                            mock.patch.object(SoSCleaner, 'cleanup'))
                        stack.enter_context(mock.patch.object(
                            SoSCleaner, 'write_cleaner_log'))
                        logs = stack.enter_context(
                            self.assertLogs('sos_ui', level='INFO'))
                        if not moved:
                            stack.enter_context(mock.patch(
                                'sos.cleaner.move_out', type_cookie))
                            stack.enter_context(
                                self.assertRaises(SystemExit))
                        cleaner.execute()
                finally:
                    os.chmod(join(workdir, 'cleaner'), 0o700)
                said = [line for line in logs.output
                        if 'was not updated with this run' in line or
                        'Please send the obfuscated archive' in line]
                self.assertEqual(len(said), 2 if moved else 1, logs.output)
                self.assertIn('was not updated with this run', said[-1])

    def test_a_run_whose_last_writes_fail_says_no_success(self):
        with tempfile.TemporaryDirectory() as workdir:
            root = join(workdir, 'sosreport-zerocool')
            os.makedirs(join(root, 'sos_logs'))
            _write_tree(root, {'ifcfg-eth0': 'IPADDR=10.20.30.40\n'})
            tarball = join(workdir, 'sosreport-zerocool.tar')
            _pack(root, tarball, 'w')
            cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                           jobs=1, quiet=True)
            _as_sos_clean(cleaner, tarball)
            full = CleanerFatalError('the log of the run could not be written')
            with mock.patch.object(SoSCleaner, 'cleanup'), \
                    mock.patch.object(SoSCleaner, 'write_cleaner_log',
                                      side_effect=full), \
                    self.assertLogs('sos_ui', level='INFO') as logs, \
                    self.assertRaises(SystemExit) as err:
                cleaner.execute()
            self.assertEqual(err.exception.code, EXIT_FAILED)
            output = '\n'.join(logs.output)
            self.assertIn('the log of the run could not be written', output)
            self.assertNotIn('obfuscated 1 report', output)

    def test_an_incomplete_run_names_its_files_in_a_log_kept_private(self):
        # the log beside the archive is named as the archive is, and names
        # each file left with an item at info
        with tempfile.TemporaryDirectory() as workdir:
            root = join(workdir, 'sosreport-cereal')
            _write_tree(root, {
                'sos_commands/host/hostname_-f': 'cereal.ellingson.com',
                'etc/sysconfig/network-scripts/ifcfg-eth0':
                    'IPADDR=10.20.30.40\n',
                'etc/hosts': '10.20.30.40 cereal\n'})
            tarball = join(workdir, 'sosreport-cereal.tar.gz')
            _pack(root, tarball, 'w:gz')
            cleaner = _as_sos_clean(_in_place_cleaner(
                self, workdir, start=False, jobs=1, quiet=True)[0], tarball)
            # as the sos log of a run from the command line is kept
            cleaner.sos_log_file = tempfile.TemporaryFile(mode='w+')
            self.addCleanup(cleaner.sos_log_file.close)
            handler = logging.StreamHandler(cleaner.sos_log_file)
            handler.setFormatter(logging.Formatter(
                '%(asctime)s %(levelname)s: %(message)s'))
            handler.setLevel(logging.INFO)
            soslog = logging.getLogger('sos')
            soslog.addHandler(handler)
            self.addCleanup(soslog.removeHandler, handler)
            self.addCleanup(soslog.setLevel, soslog.level)
            soslog.setLevel(logging.DEBUG)
            with mock.patch.object(SoSIPParser, 'scan_items',
                                   lambda *args: []), \
                    mock.patch.object(SoSCleaner, 'cleanup'), \
                    self.assertLogs('sos_ui', level='INFO') as logs, \
                    self.assertRaises(SystemExit):
                cleaner.execute()
            cereal = {p.map_file_key: p.mapping for p in cleaner.parsers}[
                'hostname_map'].known('cereal')
            garbage_file = join(workdir,
                                f"sosreport-{cereal}-obfuscation.log")
            self.assertIn(f"There are 2 files with incomplete obfuscations. "
                          f"See {garbage_file} for details, and keep it "
                          f"private",
                          '\n'.join(logs.output))
            self.assertEqual([name for name in os.listdir(workdir)
                              if 'cereal' in name],
                             ['sosreport-cereal.tar.gz'])
            with open(garbage_file, encoding='utf-8') as f:
                named = [line.split('] ', 1)[1].strip() for line in f
                         if 'incomplete obfuscation in' in line]
            self.assertEqual(named, [
                "incomplete obfuscation in 'etc/hosts'",
                "incomplete obfuscation in "
                "'etc/sysconfig/network-scripts/ifcfg-eth0'"])

    def test_the_tarball_is_named_for_its_top_directory_once(self):
        # a real host named as a value the prepper round gave another
        with tempfile.TemporaryDirectory() as workdir:
            root = join(workdir, 'sosreport-cereal')
            _write_tree(root, {
                'sos_commands/host/hostname_-f': 'cereal.ellingson.com',
                'var/log/messages': 'from host0.ellingson.com\n'})
            tarball = join(workdir, 'sosreport-cereal.tar.gz')
            _pack(root, tarball, 'w:gz')
            cleaner = _as_sos_clean(_in_place_cleaner(
                self, workdir, start=False, jobs=1, quiet=True)[0], tarball)
            with mock.patch.object(SoSCleaner, 'cleanup'), \
                    mock.patch.object(SoSCleaner, 'write_cleaner_log'), \
                    self.assertLogs('sos_ui', level='INFO'):
                self.assertIsNone(cleaner.execute())
            hosts = {p.map_file_key: p.mapping for p in cleaner.parsers}[
                'hostname_map']
            cereal = hosts.known('cereal')
            # the real host0, given a value of its own
            mess_with_the_best = hosts.known('host0')
            self.assertNotEqual(mess_with_the_best, cereal)
            written = sorted(name for name in os.listdir(workdir)
                             if name != 'sosreport-cereal.tar.gz' and
                             name.startswith('sosreport-'))
            # as the private map is
            self.assertEqual(written, [
                f"sosreport-{cereal}-obfuscated.tar.gz",
                f"sosreport-{cereal}-obfuscated.tar.gz.sha256",
                f"sosreport-{cereal}-private_map"])
            with tarfile.open(join(workdir, written[0])) as tar:
                self.assertEqual({member.name.split('/')[0]
                                  for member in tar.getmembers()},
                                 {f"sosreport-{cereal}"})

    def test_clean_takes_an_archive_it_wrote_again(self):
        # as sos clean names what it writes, and notes in its manifest:
        # the top directory has no '-obfuscated'
        for given, written in (('', 'sosreport-zerocool-obfuscated-1'),
                               ('given', 'sosreport-zerocool-obfuscated')):
            with self.subTest(given=given), \
                    tempfile.TemporaryDirectory() as workdir:
                root = join(workdir, 'sosreport-zerocool')
                os.makedirs(join(root, 'sos_logs'))
                os.makedirs(join(root, 'sos_reports'))
                _write_tree(root, {'ifcfg-eth0': 'IPADDR=10.20.30.40\n'})
                with open(join(root, 'sos_reports/manifest.json'), 'w',
                          encoding='utf-8') as f:
                    json.dump({'components': {'report': {}, 'cleaner': {
                        'cleaned_by': 'sos clean'}}}, f)
                os.chmod(join(root, 'ifcfg-eth0'), 0o640)
                os.makedirs(join(workdir, given), exist_ok=True)
                tarball = join(workdir, given,
                               'sosreport-zerocool-obfuscated.tar.gz')
                _pack(root, tarball, 'w:gz')
                cleaner = _as_sos_clean(_in_place_cleaner(
                    self, join(workdir, 'run'), start=False, jobs=1,
                    quiet=True)[0], tarball)
                cleaner.sys_tmp = workdir
                with mock.patch.object(SoSCleaner, 'cleanup'), \
                        mock.patch.object(SoSCleaner, 'write_cleaner_log'), \
                        self.assertLogs('sos_ui', level='INFO'):
                    self.assertIsNone(cleaner.execute())
                # named as the archive it was given, never written over it,
                # and under the top directory it had
                again = join(workdir, f"{written}.tar.gz")
                self.assertTrue(os.path.isfile(f"{again}.sha256"))
                with tarfile.open(again) as tar:
                    member = tar.getmember('sosreport-zerocool/ifcfg-eth0')
                    content = tar.extractfile(member).read()
                self.assertNotIn(b'10.20.30.40', content)
                self.assertEqual(member.mode, 0o640)
                with tarfile.open(tarball) as tar:
                    self.assertIn(b'10.20.30.40', tar.extractfile(
                        'sosreport-zerocool/ifcfg-eth0').read())

    def test_clean_says_why_it_failed_under_quiet(self):
        for quiet in (False, True):
            with self.subTest(quiet=quiet), \
                    tempfile.TemporaryDirectory() as workdir:
                cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                               quiet=quiet)
                # as sos clean runs it
                cleaner.in_place = False
                cleaner.opts.target = 'sosreport-gibson.tar'
                cleaner.soslog = mock.Mock()
                with mock.patch.object(SoSCleaner, '_execute',
                                       side_effect=CleanerFatalError(
                                           'hack the planet')), \
                        mock.patch.object(SoSCleaner, 'cleanup'), \
                        self.assertLogs('sos_ui', level='ERROR') as logs:
                    with self.assertRaises(SystemExit) as err:
                        cleaner.execute()
                self.assertEqual(err.exception.code, EXIT_FAILED)
                self.assertIn('hack the planet', logs.output[0])
                # --quiet takes the console off the UI log; errors of the
                # sos log still reach stderr
                self.assertEqual(cleaner.soslog.error.called, quiet)
                if quiet:
                    self.assertIn('hack the planet',
                                  cleaner.soslog.error.call_args[0][0])

    @staticmethod
    @contextlib.contextmanager
    def _packaged(name='sosreport-x', incomplete=False, **opts):
        """A report for final_work() to clean and package as ``name``, the
        cleaner it makes, and what it renames with."""
        report = mock.Mock(tmpdir='/gibson/tmp', sys_tmp='/gibson')
        report.opts = mock.Mock(**{
            'clean': True, 'build': False, 'pack_dir': [], 'quiet': True,
            'estimate_only': False, 'encrypt_pass': None,
            'encrypt_key': None, 'upload': False, 'upload_url': None,
            'upload_s3_endpoint': None, 'debug': False, **opts})
        report.archive._name = name
        report.archive.get_archive_path.return_value = f"/gibson/tmp/{name}"
        report.archive.finalize.return_value = f"/gibson/tmp/{name}.tar.xz"
        report.policy.get_preferred_hash_name.return_value = 'sha256'
        report._exit.side_effect = SystemExit
        with mock.patch('sos.report.SoSCleaner') as made, \
                mock.patch('sos.report.os.rename') as rename, \
                mock.patch('sos.report.os.stat',
                           return_value=os.stat(__file__)), \
                mock.patch('sos.report.os.umask'), \
                mock.patch('sos.report.logging'):
            cleaner = made.return_value
            cleaner.execute.return_value = ('map', [])
            cleaner.incomplete = incomplete
            cleaner.obfuscate_string.side_effect = str
            yield report, cleaner, rename

    def test_report_exits_non_zero_after_packaging_with_misses(self):
        for missed in (False, True):
            with self.subTest(missed=missed), self._packaged(
                    incomplete=missed, build=True,
                    quiet=False) as (report, _, _):
                if missed:
                    with self.assertRaises(SystemExit):
                        SoSReport.final_work(report)
                    self.assertEqual(report._exit.call_args[0][0],
                                     EXIT_INCOMPLETE)
                else:
                    self.assertTrue(SoSReport.final_work(report))
                    report._exit.assert_not_called()
                # the report was put in place and shown first
                report.policy.display_results.assert_called_once()

    @staticmethod
    def _collector(missed, nodes):
        """A collector after collect(), with the real incomplete, and
        what it would say of it."""
        collector = mock.Mock(
            clean_incomplete=bool(missed), client_list=nodes,
            clean_incomplete_msg=f"{missed} items were found only by the "
                                 f"second pass")
        collector.incomplete_nodes.side_effect = \
            lambda: SoSCollector.incomplete_nodes(collector)
        # pylint: disable-next=assignment-from-no-return
        collector.incomplete = SoSCollector.incomplete.fget(collector)
        collector.incomplete_msg.side_effect = \
            lambda: SoSCollector.incomplete_msg(collector)
        return collector

    def test_collector_exits_non_zero_after_packaging_with_misses(self):
        node = mock.Mock(incomplete=False, retrieved=True, address='joey')
        # a node whose own sos report exited 3, collected or not
        partial = mock.Mock(incomplete=True, retrieved=True,
                            address='plague')
        lost = mock.Mock(incomplete=True, retrieved=False, address='nikon')
        for missed, nodes, status in ((0, [node, lost], None),
                                      (3, [node], EXIT_INCOMPLETE),
                                      (0, [node, partial], EXIT_INCOMPLETE)):
            collector = self._collector(missed, nodes)
            collector.opts = mock.Mock(list_options=False, batch=False)
            collector.exit.side_effect = SystemExit
            with self.subTest(missed=missed, nodes=len(nodes)):
                with self.assertRaises(SystemExit):
                    SoSCollector.execute(collector)
                collector.collect.assert_called_once()
                self.assertEqual(collector.exit.call_args[1].get('error'),
                                 status)
                if not status:
                    continue
                # it says why, as report and sos clean do
                said = collector.exit.call_args[0][0]
                self.assertEqual('second pass' in said, bool(missed))
                self.assertEqual('plague' in said, partial in nodes)
                self.assertNotIn('joey', said)
                self.assertNotIn('nikon', said)

    def test_collector_does_not_upload_an_incomplete_archive(self):
        node = mock.Mock(incomplete=False, retrieved=True, address='joey')
        partial = mock.Mock(incomplete=True, retrieved=True,
                            address='plague')
        for missed, nodes, withheld in ((0, [node], False),
                                        (3, [node], True),
                                        (0, [node, partial], True)):
            collector = self._collector(missed, nodes)
            collector.arc_name = '/gibson/sos-collector-gibson.tar.xz'
            with self.subTest(missed=missed, nodes=len(nodes)), \
                    mock.patch('sos.collector.SoSUpload') as upload:
                SoSCollector.upload_archive(collector)
                self.assertEqual(upload.called, not withheld)
                if not withheld:
                    upload.return_value.execute.assert_called_once()
                    continue
                said = collector.ui_log.warning.call_args[0][0]
                self.assertIn('not uploaded', said)
                self.assertIn("'sos upload "
                              "/gibson/sos-collector-gibson.tar.xz'", said)

    def test_report_does_not_upload_an_incomplete_archive(self):
        for missed in (False, True):
            with self.subTest(missed=missed), \
                    mock.patch('sos.report.SoSUpload') as upload, \
                    self._packaged(incomplete=missed,
                                   upload=True) as (report, _, _):
                if not missed:
                    self.assertTrue(SoSReport.final_work(report))
                    upload.return_value.execute.assert_called_once()
                    continue
                with self.assertRaises(SystemExit):
                    SoSReport.final_work(report)
                upload.assert_not_called()
                self.assertEqual(report._exit.call_args[0][0],
                                 EXIT_INCOMPLETE)
                said = report.ui_log.warning.call_args[0][0]
                self.assertIn('not uploaded', said)
                self.assertIn("'sos upload "
                              "/gibson/sosreport-x-obfuscated.tar.xz'", said)

    @staticmethod
    def _again(text):
        """What obfuscating a name again may make of it: a real host was
        named as the value another got, 'host0'."""
        return text.replace('host0', 'host7')

    def test_report_names_its_cleaned_archive_once(self):
        # its root was renamed as obfuscated, see rename_archive_root()
        with self._packaged('sosreport-host0-2026') as packaged:
            report, cleaner, rename = packaged
            cleaner.obfuscate_string.side_effect = self._again
            self.assertTrue(SoSReport.final_work(report))
        self.assertEqual(
            rename.call_args_list[:2],
            [mock.call('/gibson/tmp/sosreport-host0-2026.tar.xz',
                       '/gibson/sosreport-host0-2026-obfuscated.tar.xz'),
             mock.call('/gibson/tmp/sosreport-host0-2026.tar.xz.sha256',
                       '/gibson/sosreport-host0-2026-obfuscated.tar.xz.'
                       'sha256')])
        cleaner.finalize.assert_called_once()

    def test_collector_renames_its_own_root_once(self):
        # the cleaner leaves it, see kept_dirs, and the label in its name
        # is obfuscated as report obfuscates its root's name
        collector = mock.Mock(tmpdir='/gibson/tmp', sys_tmp='/gibson',
                              manifest=None)
        collector.client_list = []
        collector.opts.clean = True
        collector.archive.get_archive_path.return_value = \
            '/gibson/tmp/sos-collector-gibson-2026'
        # as rename_archive_root() leaves it
        collector.archive._name = 'sos-collector-host0-2026'
        collector.archive.finalize.return_value = \
            '/gibson/tmp/sos-collector-host0-2026.tar'
        with mock.patch('sos.collector.SoSCleaner') as cleaner, \
                mock.patch('sos.collector.os.rename') as rename:
            cleaner.return_value.execute.return_value = (None, [])
            cleaner.return_value.incomplete = False
            cleaner.return_value.obfuscate_string.side_effect = self._again
            SoSCollector.create_cluster_archive(collector)
        self.assertEqual(cleaner.call_args[1]['hook_commons']['own_root'],
                         '/gibson/tmp/sos-collector-gibson-2026')
        # what a cancel in the cleaner, which exits there, undoes
        self.assertIs(cleaner.call_args[1]['hook_commons']['on_cancel'],
                      collector.cluster.cleanup)
        collector.archive.rename_archive_root.assert_called_once_with(
            cleaner.return_value)
        rename.assert_called_once_with(
            '/gibson/tmp/sos-collector-host0-2026.tar',
            '/gibson/sos-collector-host0-2026-obfuscated.tar')

    def test_collect_writes_where_its_tmp_dir_names_it(self):
        # a --tmp-dir whose path holds an item the run obfuscates, and a
        # '.tar' of its own
        top = '/home/kate/x.tarballs'
        cleaned = f"{top}/tmp/sosreport-host0-2026-obfuscated.tar.xz"
        for private in (f"{top}/tmp/cleaner/map", None):
            with self.subTest(private=private):
                collector = mock.Mock(tmpdir=f"{top}/tmp", sys_tmp=top,
                                      manifest=None)
                collector.client_list = [
                    mock.Mock(file_list=['sosreport-cereal-2026.tar.xz'])]
                collector.opts.clean = True
                collector.archive._name = 'sos-collector-host0-2026'
                collector.archive.finalize.return_value = \
                    f"{top}/tmp/sos-collector-host0-2026.tar.xz"
                with mock.patch('sos.collector.SoSCleaner') as cleaner, \
                        mock.patch('sos.collector.os.rename') as rename:
                    ran = cleaner.return_value
                    ran.execute.return_value = (private, [cleaned])
                    ran.incomplete = False
                    ran.hash_name = 'sha512'
                    ran.get_new_checksum.return_value = 'cafe\n'
                    ran.obfuscate_string.side_effect = \
                        lambda text: text.replace('kate', 'obfuscateduser0')
                    SoSCollector.create_cluster_archive(collector)
                renamed = [mock.call(
                    f"{top}/tmp/sos-collector-host0-2026.tar.xz",
                    f"{top}/sos-collector-host0-2026-obfuscated.tar.xz")]
                if private:
                    renamed.append(mock.call(
                        private,
                        f"{top}/sos-collector-host0-2026_private_map"))
                self.assertEqual(rename.call_args_list, renamed)
                # whether or not the run wrote a private map
                collector.archive.add_string.assert_any_call(
                    'cafe\n', 'checksums/sosreport-host0-2026-obfuscated.'
                    'tar.xz.sha512')

    def test_collector_names_its_cleaned_reports_once(self):
        collector = mock.Mock(tmpdir='/gibson/tmp', sys_tmp='/gibson',
                              manifest=None)
        collector.client_list = [
            mock.Mock(file_list=['sosreport-cereal-2026.tar.xz'])]
        collector.opts.clean = True
        collector.archive.finalize.return_value = \
            '/gibson/tmp/sos-collector-2026.tar'
        cleaned = '/gibson/tmp/sosreport-host0-2026-obfuscated.tar.xz'
        with mock.patch('sos.collector.SoSCleaner') as cleaner, \
                mock.patch('sos.collector.os.rename'):
            cleaner.return_value.execute.return_value = (None, [cleaned])
            cleaner.return_value.incomplete = False
            cleaner.return_value.obfuscate_string.side_effect = self._again
            SoSCollector.create_cluster_archive(collector)
        collector.archive.add_file.assert_any_call(
            cleaned, dest='sosreport-host0-2026-obfuscated.tar.xz',
            strict=True)
