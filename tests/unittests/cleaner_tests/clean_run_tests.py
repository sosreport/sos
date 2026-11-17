# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import json
import multiprocessing
import os
import signal
import sys
import tempfile
import time
import unittest
from os.path import join
from unittest import mock

from sos.cleaner import SoSCleaner
from sos.cleaner.mapfile import MapFile, FORMAT
from sos.cleaner.exceptions import CleanerFatalError
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.mac_map import SoSMacMap
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map
from sos.cleaner.mappings.username_map import SoSUsernameMap
from tests.unittests.cleaner_tests.cleaner_utils import _in_place_cleaner


def _stubborn_worker(ready):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    ready.set()
    time.sleep(60)


class CleanerLifetimeTests(unittest.TestCase):
    """The cleaner gives out values from execute() until finalize(), and
    the mapping file is the only thing it writes beside itself"""

    def _cleaner(self, workdir, start=True, **opts):
        return _in_place_cleaner(self, workdir, start, **opts)

    @staticmethod
    def _caches(workdir):
        return [d for d, dirs, _ in os.walk(workdir) if 'cleaner_cache' in d
                or 'cleaner_cache' in dirs]

    def test_items_found_after_execute_reach_the_mapping_file(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, parsers = self._cleaner(workdir)
            parsers['hostname_map'].mapping.add('gibson.example.com')
            private = cleaner.write_map_for_archive(
                cleaner.compile_mapping_dict())
            # as obfuscating sos.log does with a name it first sees there
            name = parsers['hostname_map'].mapping.add(
                'zerocool.gibson.example.com')
            self.assertNotIn('zerocool', name)
            cleaner.finalize()
            for path in (private, cleaner.opts.map_file):
                with open(path, encoding='utf-8') as mf:
                    entries = \
                        json.load(mf)['maps']['hostname_map']['entries']
                self.assertEqual(entries['zerocool.gibson.example.com'],
                                 name)
            self.assertEqual(self._caches(workdir), [])
            # a second call has nothing left to do
            cleaner.finalize()

    def test_a_private_map_that_cannot_be_rewritten_fails_nothing(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, parsers = self._cleaner(workdir)
            parsers['hostname_map'].mapping.add('gibson.example.com')
            private = cleaner.write_map_for_archive(
                cleaner.compile_mapping_dict())
            with open(private, 'rb') as mf:
                written = mf.read()
            parsers['hostname_map'].mapping.add(
                'zerocool.gibson.example.com')
            # the archive is written by now, so it stands
            write = cleaner.write_map_to_file

            def full(_map, path):
                if path == private:
                    raise OSError(28, 'No space left on device')
                return write(_map, path)

            with mock.patch.object(cleaner, 'write_map_to_file', full), \
                    self.assertLogs('sos', level='ERROR') as logs:
                cleaner.finalize()
            self.assertIn('No space left on device', '\n'.join(logs.output))
            with open(private, 'rb') as mf:
                self.assertEqual(mf.read(), written)
            with open(cleaner.opts.map_file, encoding='utf-8') as mf:
                entries = json.load(mf)['maps']['hostname_map']['entries']
            self.assertIn('zerocool.gibson.example.com', entries)

    def test_new_items_of_every_map_after_a_load_get_new_values(self):
        hosts = SoSHostnameMap()
        # a domain the run was told of, as the preppers give it
        hosts.add('example.com')
        loaded = {
            'hostname_map': (hosts, ('cereal.example.com',)),
            'ip_map': (SoSIPMap(), ('10.0.0.1', '10.0.1.0/24',
                                    '10.0.1.5/24')),
            'ipv6_map': (SoSIPv6Map(), ('fd12:3456:789a::5',)),
            'mac_map': (SoSMacMap(), ('52:54:00:00:00:01',)),
            'keyword_map': (SoSKeywordMap(), ('ellingson',)),
            'username_map': (SoSUsernameMap(), ('phreak',)),
        }
        new = {
            'hostname_map': ('nikon.example.com',),
            'ip_map': ('10.0.0.2', '10.0.2.0/24', '10.0.1.6/24'),
            'ipv6_map': ('fd12:3456:789a::6', 'fd12:3456:789b::1'),
            'mac_map': ('52:54:00:00:00:02',),
            'keyword_map': ('gibson',),
            'username_map': ('joey',),
        }
        sections = {}
        for key, (_map, items) in loaded.items():
            for item in items:
                _map.get(item)
            sections[key] = _map.export_section()
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'shared')
            MapFile(path).write(sections)
            cleaner, parsers = self._cleaner(workdir, map_file=path)
            for key, (_map, _) in loaded.items():
                self.assertEqual(parsers[key].mapping.dataset, _map.dataset)
            given = set()
            for key, items in new.items():
                mapping = parsers[key].mapping
                taken = set(loaded[key][0].dataset.values())
                for item in items:
                    with self.subTest(key=key, item=item):
                        value = mapping.get(item)
                        self.assertNotEqual(value, item)
                        self.assertNotIn(value, taken)
                        self.assertNotIn(value, given)
                        given.add(value)
            cleaner.finalize()
            self.assertEqual(self._caches(workdir), [])

    def test_a_format1_file_is_replaced_with_fresh_sections(self):
        legacy = {
            'hostname_map': {'zerocool.example.com': 'host0.example.com'},
            'ip_map': {'10.0.0.1': '98.0.0.1'},
        }
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'shared')
            with open(path, 'w', encoding='utf-8') as mf:
                json.dump(legacy, mf)
            with self.assertLogs('sos_ui', level='WARNING'):
                cleaner, parsers = self._cleaner(workdir, map_file=path)
            self.assertEqual(len([f for f in os.listdir(workdir)
                                  if f.endswith('.format1.bak')]), 1)
            fake = parsers['ip_map'].mapping.get('10.0.0.1')
            cleaner.finalize()
            with open(path, encoding='utf-8') as mf:
                written = json.load(mf)
            self.assertEqual(written['format'], FORMAT)
            self.assertEqual(sorted(written['maps']),
                             sorted(p.map_file_key for p in cleaner.parsers))
            for key, section in written['maps'].items():
                self.assertEqual(section['version'], 1, key)
            self.assertEqual(written['maps']['ip_map']['entries'],
                             {'10.0.0.1': fake})
            self.assertEqual(written['maps']['hostname_map']['entries'], {})

    def test_a_discarded_section_is_backed_up_and_named_alone(self):
        hosts, ips, words = SoSHostnameMap(), SoSIPMap(), SoSKeywordMap()
        hosts.add('example.com')
        hosts.get('cereal.example.com')
        ips.get('10.0.0.1')
        words.get('ellingson')
        stale = dict(hosts.export_section(), version=99)

        def upgrade(_self, section):
            if section.get('version') != 1:
                return None
            return dict(section, version=2)

        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'shared')
            MapFile(path).write({'hostname_map': stale,
                                 'ip_map': ips.export_section(),
                                 'keyword_map': words.export_section()})
            with open(path, 'rb') as mf:
                original = mf.read()
            # the keyword map migrates its section rather than discard it
            with mock.patch.object(SoSKeywordMap, 'version', 2), \
                    mock.patch.object(SoSKeywordMap, 'upgrade', upgrade), \
                    self.assertLogs('sos_ui', level='WARNING') as logs:
                cleaner, parsers = self._cleaner(workdir, map_file=path)
            backups = [f for f in os.listdir(workdir)
                       if f.endswith('.bak')]
            self.assertEqual(len(backups), 1)
            self.assertTrue(backups[0].endswith('.mismatch.bak'))
            with open(join(workdir, backups[0]), 'rb') as bf:
                self.assertEqual(bf.read(), original)
            # one notice, after the backup it names, naming that map alone
            self.assertEqual(len(logs.output), 1)
            self.assertIn(backups[0], logs.output[0])
            self.assertIn('hostname_map', logs.output[0])
            for key in ('ip_map', 'keyword_map'):
                self.assertNotIn(key, logs.output[0])
            self.assertTrue(parsers['hostname_map'].mapping.section_discarded)
            self.assertNotIn('cereal.example.com',
                             parsers['hostname_map'].mapping.dataset)
            self.assertEqual(parsers['ip_map'].mapping.dataset, ips.dataset)
            self.assertFalse(parsers['keyword_map'].mapping.section_discarded)
            self.assertEqual(parsers['keyword_map'].mapping.dataset,
                             words.dataset)
            cleaner.finalize()

    def test_no_update_writes_nothing_beside_the_mapping_file(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, parsers = self._cleaner(workdir, no_update=True)
            fake = parsers['ip_map'].mapping.get('10.13.37.1')
            self.assertNotEqual(fake, '10.13.37.1')
            cleaner.finalize()
            self.assertEqual(os.listdir(join(workdir, 'cleaner')), [])
            self.assertEqual(self._caches(workdir), [])

    @staticmethod
    def _target(workdir):
        target = join(workdir, 'target')
        os.makedirs(target)
        with open(join(target, 'ifcfg-eth0'), 'w', encoding='utf-8') as f:
            f.write('IPADDR=10.20.30.40\n')
        return target

    def _archive(self, cleaner, target):
        archive = DataDirArchive(target, cleaner.tmpdir, False, 'keep')
        archive.set_parsers(cleaner.parsers)
        cleaner.completed_reports = []
        return archive

    def test_failed_worker_fails_the_archive(self):
        with tempfile.TemporaryDirectory() as workdir:
            target = self._target(workdir)
            cleaner, _ = self._cleaner(workdir, jobs=2, quiet=True)
            archive = self._archive(cleaner, target)
            # the workers are forked after this is patched
            with mock.patch.object(DataDirArchive, 'obfuscate_arc_file',
                                   side_effect=CleanerFatalError('gone')):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.obfuscate_report(archive)
            # only the worker given the one file fails
            self.assertIn('1 of 2 workers failed', str(err.exception))
            self.assertEqual(cleaner.completed_reports, [])

    def test_worker_that_stops_without_a_result_fails_the_archive(self):
        with tempfile.TemporaryDirectory() as workdir:
            target = self._target(workdir)
            cleaner, _ = self._cleaner(workdir, jobs=2, quiet=True)
            archive = self._archive(cleaner, target)
            # a clean exit, as from a KeyboardInterrupt in the worker
            with mock.patch.object(DataDirArchive, 'obfuscate_arc_file',
                                   side_effect=SystemExit(0)):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.obfuscate_report(archive)
            self.assertIn('1 of 2 workers stopped before finishing',
                          str(err.exception))
            self.assertEqual(cleaner.completed_reports, [])

    def test_worker_stopped_by_sigterm_fails_the_archive(self):
        def terminated(_file):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(30)

        with tempfile.TemporaryDirectory() as workdir:
            target = self._target(workdir)
            cleaner, _ = self._cleaner(workdir, jobs=2, quiet=True)
            archive = self._archive(cleaner, target)
            # sos exits 0 on a SIGTERM, and a worker inherits the handler
            self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(
                signal.SIGTERM, lambda *_: sys.exit(0)))
            with mock.patch.object(DataDirArchive, 'obfuscate_arc_file',
                                   side_effect=terminated):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.obfuscate_report(archive)
            self.assertIn('1 of 2 workers failed', str(err.exception))
            self.assertIn(str(-signal.SIGTERM), str(err.exception))
            self.assertEqual(cleaner.completed_reports, [])

    def test_dead_scan_worker_does_not_block_the_others(self):
        def scan(filename, result):
            if filename.endswith('davinci'):
                # pylint: disable=protected-access
                os._exit(3)
            # more than a pipe holds, so sending it blocks until it is read
            result.add('ip_map', 'garbage' * 100000, (filename, 1, 0))
            time.sleep(1)

        def blocked(*_):
            raise AssertionError('the pool is waiting on a blocked worker')

        with tempfile.TemporaryDirectory() as workdir:
            target = self._target(workdir)
            with open(join(target, 'davinci'), 'w', encoding='utf-8') as f:
                f.write('virus\n')
            cleaner, _ = self._cleaner(workdir, jobs=2, quiet=True)
            archive = self._archive(cleaner, target)
            self.addCleanup(cleaner.stop_workers)
            self.addCleanup(signal.signal, signal.SIGALRM,
                            signal.signal(signal.SIGALRM, blocked))
            self.addCleanup(signal.alarm, 0)
            signal.alarm(30)
            # the larger file is taken first, and its worker is still busy
            # when the other takes the file it dies on
            with mock.patch.object(DataDirArchive, 'scan_arc_file',
                                   side_effect=scan):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.scan_report(archive)
            self.assertIn('1 of 2 workers failed', str(err.exception))

    def test_worker_that_cannot_start_fails_the_archive(self):
        with tempfile.TemporaryDirectory() as workdir:
            target = self._target(workdir)
            cleaner, _ = self._cleaner(workdir, jobs=2, quiet=True)
            archive = self._archive(cleaner, target)
            started = []
            start = multiprocessing.Process.start

            def start_one(proc):
                if started:
                    raise BlockingIOError(11, 'Resource temporarily '
                                              'unavailable')
                start(proc)
                started.append(proc)

            with mock.patch.object(multiprocessing.Process, 'start',
                                   start_one):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.scan_report(archive)
            self.assertIn('could not start a worker', str(err.exception))
            # the worker that did start is not left waiting for files
            self.assertFalse(started[0].is_alive())

    def test_fatal_error_fails_execute_and_nothing_more_is_written(self):
        with tempfile.TemporaryDirectory() as workdir:
            target = self._target(workdir)
            cleaner, parsers = self._cleaner(workdir, start=False, jobs=1,
                                             quiet=True)
            cleaner.set_target_path(target)
            with mock.patch.object(
                    SoSCleaner, 'obfuscate_report_paths',
                    side_effect=CleanerFatalError('the gibson is down')):
                with self.assertRaises(CleanerFatalError) as crash:
                    cleaner.execute()
            self.assertIn('the gibson is down', str(crash.exception))
            written = os.path.exists(cleaner.opts.map_file)
            # what report or collect still obfuscates on its way out
            fake = parsers['ip_map'].mapping.get('10.13.37.1')
            self.assertNotEqual(fake, '10.13.37.1')
            cleaner.finalize()
            self.assertEqual(os.path.exists(cleaner.opts.map_file), written)
            if written:
                with open(cleaner.opts.map_file, encoding='utf-8') as mf:
                    self.assertNotIn('10.13.37.1', mf.read())

    def _cancel_during(self, cleaner, workers):
        """Run obfuscate_report_paths() with obfuscate_report() interrupted
        while ``workers`` run, as a SIGINT to the cleaner's process alone
        would. Returns the mocked os._exit and the captured UI log.
        """
        def interrupted(_archive):
            # pylint: disable=protected-access
            cleaner._workers = workers
            raise KeyboardInterrupt

        cleaner.report_paths = [mock.Mock(archive_path='sosreport-zerocool')]
        cleaner.nested_archive = None
        # the workers were forked before os._exit is patched
        with mock.patch.object(cleaner, 'obfuscate_report',
                               side_effect=interrupted), \
                mock.patch('sos.cleaner.os._exit',
                           side_effect=SystemExit) as _exit, \
                self.assertLogs('sos_ui', level='ERROR') as logs:
            with self.assertRaises(SystemExit):
                cleaner.obfuscate_report_paths()
        return _exit, logs

    def test_cancel_stops_workers_and_keeps_the_tmpdir(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, quiet=True)
            workers = [multiprocessing.Process(target=time.sleep, args=(60,))
                       for _ in range(2)]
            for proc in workers:
                proc.start()
                # never signals a worker it has already reaped
                self.addCleanup(proc.kill)
            _exit, logs = self._cancel_during(cleaner, workers)
            _exit.assert_called_once_with(130)
            self.assertEqual([p.is_alive() for p in workers], [False, False])
            self.assertTrue(os.path.isdir(cleaner.tmpdir))
            self.assertIn(f"temporary directory {cleaner.tmpdir} was left "
                          "in place", logs.output[-1])

    def test_cancel_kills_a_worker_that_ignores_sigterm(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, quiet=True)
            ready = multiprocessing.Event()
            stubborn = multiprocessing.Process(target=_stubborn_worker,
                                               args=(ready,))
            stubborn.start()
            self.addCleanup(stubborn.kill)
            self.assertTrue(ready.wait(30))
            with mock.patch('sos.cleaner.WORKER_STOP_TIMEOUT', 0.5):
                self._cancel_during(cleaner, [stubborn])
            self.assertEqual(stubborn.exitcode, -signal.SIGKILL)
