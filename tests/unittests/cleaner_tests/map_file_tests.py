# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import errno
import fcntl
import json
import os
import stat
import struct
import tempfile
import threading
import time
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.mapfile import (MapFile, FORMAT, BACKUP_TRIES, check_kind,
                                 log_text, merge_section)
from sos.cleaner.exceptions import MappingLockError
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map
from tests.unittests.cleaner_tests.cleaner_utils import (_commit, _content,
                                                         _deny_creating,
                                                         _workdir)


class MapFileTests(unittest.TestCase):
    """The format 2 mapping file reader and writer in sos.cleaner.mapfile"""

    def setUp(self):
        self.notices = []
        self.workdir = _workdir(self)

    def _log(self, level, msg):
        self.notices.append((level, msg))

    def _write(self, content, name='mapping'):
        path = join(self.workdir, name)
        with open(path, 'w', encoding='utf-8') as mf:
            mf.write(content)
        return path

    def _read(self, path, explicit=False):
        mf = MapFile(path, log=self._log, explicit=explicit)
        mf.read()
        return mf

    def test_mapfile_missing_file_is_fresh(self):
        # as is an empty one
        for there in ([], ['mapping']):
            with self.subTest(there=there):
                self.workdir = _workdir(self)
                for name in there:
                    self._write('', name)
                mf = self._read(join(self.workdir, 'mapping'))
                self.assertEqual(mf.sections, {})
                self.assertIsNone(mf.backup_path)
                self.assertEqual(self.notices, [])
                self.assertEqual(os.listdir(self.workdir), there)

    def test_mapfile_that_cannot_be_parsed_is_backed_up_and_fresh(self):
        # a file cut short, one that is not text, and maps that are none
        for garbage in (b'{"format": 2, "hostname_map": ', b'\xff\xfe\x00',
                        b'{"format": 2, "maps": []}',
                        b'{"format": 2, "maps": "gibson"}',
                        b'{"format": 2, "maps": 7}'):
            with self.subTest(garbage=garbage):
                self.workdir = _workdir(self)
                self.notices = []
                path = join(self.workdir, 'mapping')
                with open(path, 'wb') as mf:
                    mf.write(garbage)
                mf = self._read(path)
                self.assertEqual(mf.sections, {})
                self.assertTrue(mf.backup_path.endswith('.malformed.bak'))
                with open(mf.backup_path, 'rb') as bf:
                    self.assertEqual(bf.read(), garbage)
                self.assertEqual([lvl for lvl, _ in self.notices],
                                 ['error'])
                self.assertIn(mf.backup_path, self.notices[0][1])

    def test_mapfile_backup_is_private_and_follows_no_link(self):
        path = self._write(json.dumps({'mac_map': {}}))
        os.chmod(path, 0o644)
        mf = self._read(path)
        # the permission bits alone
        self.assertEqual(os.stat(mf.backup_path).st_mode & 0o777, 0o600)
        # a link left where the next backup will go is not written through,
        # by a run that finds no backup of the file as it is
        os.remove(mf.backup_path)
        target = self._write('gibson', name='elsewhere')
        again = MapFile(path, log=self._log)
        stamp = mock.Mock()
        stamp.now.return_value.strftime.return_value = 'davinci'
        os.symlink(target, f'{path}.davinci.format1.bak')
        with mock.patch('sos.cleaner.mapfile.datetime', stamp):
            again.read()
        self.assertEqual(_content(target), 'gibson')
        # as for another run's backup in the same second, it goes beside it
        # under this run's PID
        self.assertEqual(again.backup_path,
                         f'{path}.davinci.{os.getpid()}.format1.bak')
        self.assertFalse(os.path.islink(again.backup_path))
        self.assertFalse(again.read_only)
        # with that name taken too, as by a second backup this run made in
        # that second, it goes under a count as well
        third = MapFile(path, log=self._log)
        os.remove(again.backup_path)
        os.symlink(target, again.backup_path)
        with mock.patch('sos.cleaner.mapfile.datetime', stamp):
            third.read()
        self.assertEqual(third.backup_path,
                         f'{path}.davinci.{os.getpid()}.1.format1.bak')
        self.assertFalse(third.read_only)
        # and with every name it tries taken, the file is left as it is
        os.remove(third.backup_path)
        for count in range(1, BACKUP_TRIES):
            os.symlink(target,
                       f'{path}.davinci.{os.getpid()}.{count}.format1.bak')
        fourth = MapFile(path, log=self._log)
        with mock.patch('sos.cleaner.mapfile.datetime', stamp):
            fourth.read()
        self.assertEqual(_content(target), 'gibson')
        self.assertIsNone(fourth.backup_path)
        self.assertTrue(fourth.read_only)
        self.assertIn('could not be backed up', self.notices[-1][1])

    def test_mapfile_round_writes_nothing_it_could_not_back_up(self):
        path = self._write(json.dumps({'format': FORMAT, 'maps': {}}))
        mf = self._read(path)
        # another run, of an older release, writes the file meanwhile
        legacy = json.dumps({'hostname_map': {'plague.example': 'h0'}})
        self._write(legacy)
        with mock.patch('sos.cleaner.mapfile.shutil.copyfileobj',
                        side_effect=OSError(28, 'No space left')):
            with self.assertRaisesRegex(OSError, 'could not be backed'):
                with mf.round(lambda: {'keyword_map': {
                        'version': 1, 'entries': {}}}):
                    pass
        self.assertEqual(_content(path), legacy)

    def test_mapfile_startup_read_waits_for_the_lock(self):
        path = self._write(json.dumps({'mac_map': {}}))
        other = MapFile(path, log=self._log)
        with other.lock(), \
                mock.patch('sos.cleaner.mapfile.LOCK_TIMEOUT', 0.2):
            with self.assertRaises(MappingLockError):
                MapFile(path, log=self._log).read(locked=True)
            # no reset was made while another run held the lock
            self.assertEqual(sorted(os.listdir(self.workdir)),
                             ['mapping', 'mapping.lock'])
            # a run that never writes the file does not wait
            MapFile(path, log=self._log, read_only=True).read(
                locked=True)

    def test_mapfile_that_cannot_be_backed_up_is_left_alone(self):
        legacy = json.dumps({'hostname_map': {'plague.ellingson.net': 'h0'}})
        denied = PermissionError(13, 'Permission denied')
        path = self._write(legacy)
        # as in a directory this run may not write
        with mock.patch('sos.cleaner.mapfile.os.open',
                        _deny_creating(denied)):
            mf = self._read(path)
        self.assertEqual(mf.sections, {})
        self.assertIsNone(mf.backup_path)
        self.assertEqual(mf.unbacked, 'Permission denied')
        self.assertIsNone(mf.backup('mismatch'))
        self.assertEqual([lvl for lvl, _ in self.notices], ['warning'])
        self.assertIn(path, self.notices[0][1])
        self.assertIn('Permission denied', self.notices[0][1])
        self.assertEqual(os.listdir(self.workdir), ['mapping'])
        self.assertEqual(_content(path), legacy)
        # a backup that fails part way leaves no part of it behind
        with mock.patch('sos.cleaner.mapfile.shutil.copyfileobj',
                        side_effect=OSError(28, 'No space left')):
            self._read(path)
        self.assertEqual(os.listdir(self.workdir), ['mapping'])

    def test_mapfile_format_numbers(self):
        section = {'version': 1, 'entries': {'gibson': 'obfuscatedword0'}}
        # a lower number, or none, is a file from before the format, and
        # one that is not an integer is from no release; a JSON true is no
        # number. Either is backed up and not loaded
        for number, said in ((0, 'predates'), (1, 'predates'),
                             (-7, 'predates'), (None, 'predates'),
                             (True, 'not an integer'), ('2', 'not an integer'),
                             (2.0, 'not an integer')):
            with self.subTest(number=number):
                self.workdir = _workdir(self)
                self.notices = []
                mf = self._read(self._write(json.dumps(
                    {'format': number, 'keyword_map': section})))
                self.assertEqual(mf.sections, {})
                self.assertTrue(mf.backup_path.endswith('.format1.bak'))
                self.assertIsNone(mf.newer_format)
                self.assertEqual([lvl for lvl, _ in self.notices],
                                 ['warning'])
                self.assertIn(said, self.notices[0][1])
                self.assertNotIn('integer' if said == 'predates'
                                 else 'predates', self.notices[0][1])

    def test_mapfile_of_a_newer_format_is_never_written(self):
        content = json.dumps({'format': FORMAT + 1, 'keyword_map': {
            'version': 1, 'entries': {'gibson': 'obfuscatedword0'}}})
        path = self._write(content)
        mf = self._read(path)
        self.assertEqual(mf.sections, {})
        self.assertEqual(mf.newer_format, FORMAT + 1)
        self.assertIsNone(mf.backup_path)
        self.assertEqual([lvl for lvl, _ in self.notices], ['warning'])
        self.assertIn('newer release', self.notices[0][1])
        with self.assertRaises(OSError) as err:
            with mf.round(lambda: {}):
                self.fail('a round opened on a newer file')
        self.assertIn('newer than this release', str(err.exception))
        self.assertEqual(_content(path), content)
        self.assertEqual(sorted(os.listdir(self.workdir)),
                         ['mapping', 'mapping.lock'])

    def test_mapfile_reset_is_backed_up_and_reported_once(self):
        path = self._write(json.dumps({'mac_map': {}}))
        mf = self._read(path)
        # the first round reads the file again before replacing it
        with mf.round(lambda: {}):
            pass
        with mf.round(lambda: {}):
            pass
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(
            [f for f in os.listdir(self.workdir) if f.endswith('.bak')],
            [os.path.basename(mf.backup_path)])
        self.assertEqual(json.loads(_content(path)),
                         {'format': FORMAT, 'maps': {}})

    def test_a_file_written_again_after_its_backup_is_backed_up_too(self):
        valid = json.dumps({'format': FORMAT, 'maps': {}})
        for first in ('format1', 'mismatch'):
            with self.subTest(first=first):
                self.workdir = _workdir(self)
                self.notices = []
                path = self._write(json.dumps({'mac_map': {}}) if
                                   first == 'format1' else valid)
                mf = self._read(path)
                if first == 'mismatch':
                    mf.backup('mismatch', move_cache=False)
                made = mf.backup_path
                with mf.round(lambda: {}):
                    pass
                # an older release, run meanwhile, writes the file again
                legacy = json.dumps({'hostname_map': {'phantom': 'host9'}})
                self._write(legacy)
                with mf.round(lambda: {}):
                    pass
                backups = sorted(f for f in os.listdir(self.workdir)
                                 if f.endswith('.bak'))
                self.assertEqual(len(backups), 2)
                again = [join(self.workdir, f) for f in backups
                         if join(self.workdir, f) != made]
                self.assertEqual(_content(again[0]), legacy)
                self.assertIn(again[0], self.notices[-1][1])
                self.assertEqual(json.loads(_content(path)),
                                 {'format': FORMAT, 'maps': {}})

    def test_a_backup_is_not_made_of_a_file_another_run_wrote(self):
        path = self._write(json.dumps({'format': FORMAT, 'maps': {}}))
        mf = self._read(path)
        self.assertTrue(mf.matches_disk())
        self._write(json.dumps({'format': FORMAT, 'maps': {
            'ip_map': {'version': 1, 'entries': {}}}}))
        self.assertFalse(mf.matches_disk())
        # and a backup never reads through a link put at the file's name
        target = self._write('gibson', name='elsewhere')
        os.remove(path)
        os.symlink(target, path)
        self.assertIsNone(mf.backup('mismatch', move_cache=False))
        self.assertEqual([f for f in os.listdir(self.workdir)
                          if f.endswith('.bak')], [])

    def test_mapfile_follows_a_link_to_the_file(self):
        os.makedirs(join(self.workdir, 'shared'))
        real = self._write('', name='shared/mapping')
        link = join(self.workdir, 'default_mapping')
        os.symlink(real, link)
        mf = self._read(link)
        section = {'version': 1, 'entries': {'gibson': 'razor'}}
        with mf.round(lambda: {'keyword_map': section}):
            pass
        # the file the link names is replaced and locked, not the link
        self.assertTrue(os.path.islink(link))
        self.assertEqual(json.loads(_content(real))['maps']['keyword_map'],
                         section)
        self.assertEqual(sorted(os.listdir(join(self.workdir, 'shared'))),
                         ['mapping', 'mapping.lock'])

    def test_mapfile_lock_is_not_taken_through_a_link(self):
        for link, said in ((os.symlink, ''), (os.link, 'hard link')):
            with self.subTest(link=link.__name__):
                self.workdir = _workdir(self)
                path = join(self.workdir, 'mapping')
                target = self._write('gibson', name='elsewhere')
                link(target, f'{path}.lock')
                mf = self._read(path)
                with self.assertRaises(OSError) as err:
                    with mf.round(lambda: {}):
                        self.fail('the lock was taken through a link')
                self.assertIn(said, str(err.exception))
                self.assertEqual(_content(target), 'gibson')
                self.assertFalse(os.path.exists(path))

    def test_mapfile_format1_is_backed_up_and_fresh(self):
        legacy = json.dumps({
            'hostname_map': {'plague.ellingson.net': 'host0'},
            'ipv6_map': {'version': 1, 'networks': {}},
        })
        # a warning for the default file too, the first run after an
        # upgrade
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                self.workdir = _workdir(self)
                self.notices = []
                path = self._write(legacy)
                cache = join(self.workdir, 'cleaner_cache', 'soshostnamemap')
                os.makedirs(cache)
                mf = self._read(path, explicit=explicit)
                self.assertEqual(mf.sections, {})
                self.assertTrue(mf.backup_path.startswith(path + '.'))
                self.assertTrue(mf.backup_path.endswith('.format1.bak'))
                self.assertEqual(_content(mf.backup_path), legacy)
                # an earlier release's cache goes aside with its file
                self.assertFalse(os.path.exists(cache))
                moved = [d for d in os.listdir(self.workdir)
                         if d.startswith('cleaner_cache.')]
                self.assertEqual(len(moved), 1)
                self.assertTrue(moved[0].endswith('.format1.bak'))
                self.assertEqual(len(self.notices), 1)
                self.assertEqual(self.notices[0][0], 'warning')
                self.assertIn(mf.backup_path, self.notices[0][1])
                self.assertIn(path, self.notices[0][1])

    def test_mapfile_read_only_format1_is_left_as_it_is(self):
        legacy = json.dumps({'hostname_map': {'plague.ellingson.net': 'h0'}})
        path = self._write(legacy)
        cache = join(self.workdir, 'cleaner_cache', 'soshostnamemap')
        os.makedirs(cache)
        mf = MapFile(path, log=self._log, read_only=True)
        mf.read()
        self.assertEqual(mf.sections, {})
        self.assertIsNone(mf.backup('mismatch'))
        self.assertEqual(sorted(os.listdir(self.workdir)),
                         ['cleaner_cache', 'mapping'])
        self.assertTrue(os.path.isdir(cache))
        self.assertEqual(_content(path), legacy)
        self.assertEqual([lvl for lvl, _ in self.notices], ['warning'])
        self.assertIn(path, self.notices[0][1])

    def test_mapfile_format1_it_cannot_rewrite_is_backed_up_once(self):
        # by every run, each of which finds it as it was
        legacy = json.dumps({'hostname_map': {'plague.ellingson.net': 'h0'}})
        path = self._write(legacy)
        os.chmod(path, 0o444)
        stamp = mock.Mock()
        backups = []
        for second in ('davinci', 'gibson'):
            stamp.now.return_value.strftime.return_value = second
            with mock.patch('sos.cleaner.mapfile.datetime', stamp):
                backups.append(self._read(path).backup_path)
        self.assertEqual(backups, [f"{path}.davinci.format1.bak"] * 2)
        self.assertEqual(
            sorted(os.listdir(self.workdir)),
            ['mapping', 'mapping.davinci.format1.bak'])
        self.assertIn(backups[0], self.notices[-1][1])
        # one of other content, or a link to the file, is not taken for one
        os.chmod(path, 0o644)
        self._write(json.dumps({'hostname_map': {}}))
        os.symlink(path, f"{path}.cereal.format1.bak")
        stamp.now.return_value.strftime.return_value = 'killer'
        with mock.patch('sos.cleaner.mapfile.datetime', stamp):
            self.assertEqual(self._read(path).backup_path,
                             f"{path}.killer.format1.bak")

    def test_mapfile_drops_a_dry_run_summary(self):
        path = self._write(json.dumps({
            'format': FORMAT,
            'maps': {'keyword_map': {
                'version': 1, 'entries': {'gibson': 'obfuscatedword0'}}},
            'dry_run': {'keyword_map': {'count': 1, 'first_seen': {
                'gibson': 'sosreport-ellingson/etc/motd'}}},
        }))
        mf = self._read(path)
        self.assertEqual(list(mf.sections), ['keyword_map'])
        mf.write({})
        self.assertNotIn('dry_run', json.loads(_content(path)))

    def test_mapfile_backup_is_taken_once(self):
        path = self._write(json.dumps({'format': FORMAT}))
        mf = self._read(path)
        first = mf.backup('mismatch')
        self.assertEqual(mf.backup('mismatch'), first)
        self.assertEqual(mf.backup('format1'), first)
        self.assertTrue(first.endswith('.mismatch.bak'))
        backups = [f for f in os.listdir(self.workdir) if f.endswith('.bak')]
        self.assertEqual(len(backups), 1)

    def test_mapfile_that_cannot_be_read_is_never_written(self):
        content = json.dumps({'format': FORMAT, 'maps': {'keyword_map': {
            'version': 1, 'entries': {'gibson': 'obfuscatedword0'}}}})
        ours = {'keyword_map': {'version': 1, 'entries': {
            'plague': 'obfuscatedword0'}}}
        eio = OSError(errno.EIO, 'Input/output error')
        path = self._write(content)
        with mock.patch('sos.cleaner.mapfile.json.loads', side_effect=eio):
            mf = self._read(path)
        self.assertEqual(mf.sections, {})
        self.assertIsNone(mf.digest)
        self.assertTrue(mf.read_only)
        self.assertEqual([lvl for lvl, _ in self.notices], ['error'])
        self.assertIn('left as it is', self.notices[0][1])
        with self.assertRaises(OSError):
            with mf.round(lambda: ours):
                pass
        # nor when the file could be read first, and not in the round
        readable = self._read(path)
        with mock.patch('sos.cleaner.mapfile.json.loads', side_effect=eio):
            with self.assertRaises(OSError):
                with readable.round(lambda: ours):
                    pass
        self.assertEqual(_content(path), content)
        self.assertEqual(sorted(os.listdir(self.workdir)),
                         ['mapping', 'mapping.lock'])

    def test_mapfile_format2_sections_load(self):
        maps = {
            'mac_map': {
                'version': 1,
                'entries': {'de:ad:be:ef:ca:fe': '53:4f:53:00:00:aa'},
            },
            'ip_map': {'version': 1, 'entries': {},
                       'fallback': ['10.0.0.0/2']},
        }
        content = {'format': FORMAT, 'maps': maps}
        mf = self._read(self._write(json.dumps(content)))
        self.assertEqual(mf.sections, maps)
        self.assertIsNone(mf.backup_path)
        self.assertEqual(self.notices, [])
        self.assertEqual(mf.section('mac_map'), maps['mac_map'])
        self.assertEqual(mf.section('ip_map')['fallback'],
                         ['10.0.0.0/2'])
        self.assertIsNone(mf.section('hostname_map'))
        self.assertNotIn('format', mf.sections)

    def test_mapfile_write_output_shape(self):
        path = join(self.workdir, 'mapping')
        mf = self._read(path)
        sections = {
            'hostname_map': {
                'version': 1,
                'entries': {'gibson.net': 'obfuscateddomain0.net'},
            },
            'mac_map': {'version': 1, 'entries': {}},
        }
        self.assertEqual(mf.write(sections), path)
        self.assertEqual(os.listdir(self.workdir), ['mapping'])
        raw = _content(path)
        written = json.loads(raw)
        # an older release reads each map's key at the top level and finds
        # none
        self.assertEqual(list(written), ['format', 'maps'])
        self.assertEqual(list(written['maps']), ['hostname_map', 'mac_map'])
        self.assertEqual(written['format'], FORMAT)
        # in the order given, which is the cleaner's parsers'
        mf.write({'mac_map': sections['mac_map'],
                  'hostname_map': sections['hostname_map']})
        self.assertEqual(list(json.loads(_content(path))['maps']),
                         ['mac_map', 'hostname_map'])
        self.assertEqual(written['maps']['hostname_map'],
                         sections['hostname_map'])
        # indented, so the file stays readable by hand
        self.assertIn('\n    "format": 2,', raw)

    def test_mapfile_write_to_other_path(self):
        mf = self._read(join(self.workdir, 'mapping'))
        other = join(self.workdir, 'private_map')
        mf.write({'keyword_map': {'version': 1, 'entries': {}}}, other)
        self.assertFalse(os.path.exists(join(self.workdir, 'mapping')))
        self.assertEqual(json.loads(_content(other))['format'], FORMAT)

    def test_mapfile_unknown_sections_round_trip(self):
        maps = {
            'mac_map': {'version': 1, 'entries': {}},
            'pump_up_the_jam_map': {'version': 7, 'entries': {'a': 'b'},
                                    'extra': [1, 2]},
        }
        path = self._write(json.dumps({'format': FORMAT, 'maps': maps}))
        mf = self._read(path)
        mf.write({'mac_map': {'version': 1,
                              'entries': {'de:ad:be:ef:ca:fe': 'x'}}})
        written = json.loads(_content(path))['maps']
        self.assertEqual(written['pump_up_the_jam_map'],
                         maps['pump_up_the_jam_map'])
        self.assertEqual(written['mac_map']['entries'],
                         {'de:ad:be:ef:ca:fe': 'x'})
        self.assertEqual(list(written), ['mac_map', 'pump_up_the_jam_map'])

    def test_mapfile_write_carries_forward_sections_not_rewritten(self):
        # a run with a parser disabled must not drop that map's section
        maps = {
            'ip_map': {'version': 1, 'entries': {'10.0.0.1': '98.0.0.1'}},
            'hostname_map': {'version': 1, 'entries': {}},
        }
        path = self._write(json.dumps({'format': FORMAT, 'maps': maps}))
        mf = self._read(path)
        mf.write({'hostname_map': {
            'version': 1,
            'entries': {'razor.gibson.net': 'host0'},
        }})
        written = json.loads(_content(path))['maps']
        self.assertEqual(written['ip_map'], maps['ip_map'])
        self.assertEqual(written['hostname_map']['entries'],
                         {'razor.gibson.net': 'host0'})
        # known sections keep their fixed order whichever maps ran
        self.assertEqual(list(written), ['hostname_map', 'ip_map'])

    def test_mapfile_write_failure_leaves_no_temp_file(self):
        mf = self._read(join(self.workdir, 'mapping'))
        with self.assertRaises(TypeError):
            mf.write({'mac_map': {'version': 1, 'entries': {1j: 'x'}}})
        self.assertEqual(os.listdir(self.workdir), [])

    def test_a_map_path_that_is_no_regular_file_is_refused(self):
        fifo = join(self.workdir, 'mapping')
        os.mkfifo(fifo)
        os.symlink(fifo, join(self.workdir, 'default_mapping'))
        for path, said in ((fifo, 'not a regular file'),
                           (join(self.workdir, 'default_mapping'),
                            'not a regular file'),
                           (self.workdir, 'is a directory')):
            for read_only in (False, True):
                mf = MapFile(path, log=self._log, read_only=read_only)
                with self.assertRaises(OSError) as crash:
                    mf.read(locked=True)
                self.assertIn(said, str(crash.exception))
        # neither read, locked nor replaced
        self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))
        self.assertEqual(sorted(os.listdir(self.workdir)),
                         ['default_mapping', 'mapping'])
        with self.assertRaises(OSError):
            check_kind(os.devnull)

    def test_the_log_names_a_mapping_file_by_its_base_name(self):
        self.assertEqual(
            log_text('read /srv/maps/map.json, lock /srv/maps/map.json.lock',
                     '/srv/maps/map.json'),
            'read map.json, lock map.json.lock')
        # of one in '/', no '/' is cut, as of a network's prefix length
        for text in ('bad value 534f::/64 in /map.json', 'read /map.json'):
            self.assertEqual(log_text(text, '/map.json'), text)


def _made_by_another_user(link):
    """An ``os.lstat()`` that says ``link`` belongs to a user other than
    root and the one running the tests, which a test cannot make it as
    root: patched in for the ``os`` module, it reads every other path as
    it is.
    """
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        found = real_lstat(path, *args, **kwargs)
        if os.fspath(path) != link:
            return found
        fields = list(found)
        fields[stat.ST_UID] = max(os.geteuid(), 1000) + 1
        return os.stat_result(fields)
    return lstat


class MapFileCommitTests(unittest.TestCase):
    """Every commit merges into the file as it is on disk, under a lock on a
    sidecar file, and never overwrites a key already there"""

    @staticmethod
    def _section(entries, **extra):
        return dict({'version': 1, 'entries': entries}, **extra)

    @staticmethod
    def _entries(path, key='ip_map'):
        with open(path, encoding='utf-8') as mf:
            return json.load(mf)['maps'][key]['entries']

    def test_commit_keeps_keys_on_disk(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            loaded = MapFile(path)
            loaded.read()
            # another run commits while this one works
            _commit(MapFile(path), {'ip_map': self._section(
                {'10.0.0.1': '98.0.0.1'})})
            _commit(loaded, {'ip_map': self._section(
                {'10.0.0.1': '98.0.0.9', '10.0.0.2': '98.0.0.10'})})
            self.assertEqual(self._entries(path), {
                '10.0.0.1': '98.0.0.1', '10.0.0.2': '98.0.0.10'})
            self.assertEqual(_content(loaded.lock_path), f'{os.getpid()}\n')

    def test_concurrent_commits_lose_nothing(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            threads = [
                threading.Thread(target=_commit, args=(
                    MapFile(path),
                    {'ip_map': self._section({f'10.0.1.{n}': f'98.0.1.{n}'})},
                ))
                for n in range(1, 9)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(len(self._entries(path)), 8)

    def test_waiter_reads_the_map_replaced_while_it_waited(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            holder = MapFile(path)
            waiter = MapFile(path)
            thread = threading.Thread(target=_commit, args=(
                waiter, {'ip_map': self._section({'10.0.2.2': '98.0.2.2'})}))
            with holder.lock():
                thread.start()
                time.sleep(0.5)
                self.assertTrue(thread.is_alive())
                # a commit replaces the map with a new file
                holder.write({'ip_map': self._section(
                    {'10.0.2.1': '98.0.2.1'})})
            thread.join()
            self.assertEqual(self._entries(path), {
                '10.0.2.1': '98.0.2.1', '10.0.2.2': '98.0.2.2'})

    def test_commit_keeps_the_files_acl(self):
        acl_name = 'system.posix_acl_access'
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            _commit(MapFile(path), {'ip_map': self._section(
                {'10.0.0.1': '98.0.0.1'})})
            # read for the user nobody, and nothing for the owning group,
            # as 'setfacl -m u:nobody:r' gives a file of mode 0600; the
            # mode then shows the mask, r--, in its group bits
            none, lauren = 0xffffffff, 65534
            acl = struct.pack('<I', 2) + b''.join(
                struct.pack('<HHI', tag, perm, ident) for tag, perm, ident in
                ((0x01, 6, none), (0x02, 4, lauren), (0x04, 0, none),
                 (0x10, 4, none), (0x20, 0, none)))
            try:
                os.setxattr(path, acl_name, acl)
            except OSError:
                self.skipTest('no POSIX ACLs where temporary files are')
            given = os.getxattr(path, acl_name)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
            _commit(MapFile(path), {'ip_map': self._section(
                {'10.0.0.2': '98.0.0.2'})})
            self.assertEqual(os.getxattr(path, acl_name), given)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
            # where it cannot be set, the group gains nothing
            with mock.patch('os.setxattr',
                            side_effect=OSError(errno.ENOTSUP, 'no')):
                _commit(MapFile(path), {'ip_map': self._section(
                    {'10.0.0.3': '98.0.0.3'})})
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(len(self._entries(path)), 3)

    def test_commit_keeps_the_files_modes_group_and_links(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            _commit(MapFile(path), {'ip_map': self._section(
                {'10.0.0.1': '98.0.0.1'})})
            # a new file is its owner's alone
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            groups = []
            for gid in os.getgroups():
                if gid == os.getgid():
                    continue
                try:
                    os.chown(path, -1, gid)
                except OSError as err:
                    # a group a rootless container shows as the overflow
                    # gid is one no file may be given
                    if err.errno not in (errno.EINVAL, errno.EPERM):
                        raise
                    continue
                groups.append(gid)
                break
            os.chmod(path, 0o660)
            _commit(MapFile(path), {'ip_map': self._section(
                {'10.0.0.2': '98.0.0.2'})})
            mapped = os.stat(path)
            self.assertEqual(stat.S_IMODE(mapped.st_mode), 0o660)
            if groups:
                self.assertEqual(mapped.st_gid, groups[0])
            # whoever may write the map may open its lock
            locked = os.stat(f'{path}.lock')
            self.assertEqual(stat.S_IMODE(locked.st_mode), 0o660)
            self.assertEqual(locked.st_gid, mapped.st_gid)

    def test_a_hard_linked_map_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            alias = join(workdir, 'acid_burn')
            _commit(MapFile(path), {'ip_map': self._section(
                {'10.0.0.1': '98.0.0.1'})})
            os.link(path, alias)
            before = _content(path)
            # runs naming it by each name would lock it apart, and a write
            # in place could leave it half written
            for name in (path, alias):
                with self.assertRaises(OSError) as err:
                    _commit(MapFile(name), {'ip_map': self._section(
                        {'10.0.0.2': '98.0.0.2'})})
                self.assertIn('more than one hard link', str(err.exception))
                self.assertFalse(os.path.exists(f'{alias}.lock'))
            loaded = MapFile(path)
            loaded.read()
            self.assertEqual(loaded.section('ip_map')['entries'],
                             {'10.0.0.1': '98.0.0.1'})
            # a write that finds it so, as one other run's link made since
            # the round began, refuses too, even where the map is another
            # user's in a directory anyone may write to
            for shared in (False, True):
                if shared:
                    os.chmod(workdir, 0o1777)
                with mock.patch('sos.cleaner.mapfile.os.geteuid',
                                return_value=os.geteuid() + 1), \
                        self.assertRaises(OSError) as err:
                    loaded.write(loaded.sections)
                self.assertIn('more than one hard link', str(err.exception))
            os.chmod(workdir, 0o700)
            for name in (path, alias):
                self.assertEqual(_content(name), before)
            self.assertEqual(os.stat(path).st_nlink, 2)

    def test_a_private_map_is_this_users_alone(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            _commit(MapFile(path), {'ip_map': self._section(
                {'10.0.0.1': '98.0.0.1'})})
            os.chmod(path, 0o664)
            loaded = MapFile(path)
            loaded.read()
            planted = join(workdir, 'sosreport-host0-private_map')
            elsewhere = join(workdir, 'elsewhere')
            for kind in ('file', 'hard link', 'symlink'):
                for name in (planted, elsewhere):
                    if os.path.lexists(name):
                        os.unlink(name)
                with open(elsewhere, 'w', encoding='utf-8') as other:
                    other.write('theirs')
                os.chmod(elsewhere, 0o666)
                if kind == 'file':
                    os.rename(elsewhere, planted)
                elif kind == 'hard link':
                    os.link(elsewhere, planted)
                else:
                    os.symlink(elsewhere, planted)
                loaded.write(loaded.sections, planted)
                written = os.lstat(planted)
                self.assertTrue(stat.S_ISREG(written.st_mode), kind)
                self.assertEqual(stat.S_IMODE(written.st_mode), 0o600, kind)
                self.assertEqual(written.st_nlink, 1, kind)
                self.assertEqual(self._entries(planted),
                                 {'10.0.0.1': '98.0.0.1'})
                if kind != 'file':
                    self.assertEqual(_content(elsewhere), 'theirs', kind)
            # the mapping file itself keeps its mode
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o664)

    def test_another_users_map_where_anyone_may_write_is_not_copied(self):
        notices = []
        with tempfile.TemporaryDirectory() as workdir:
            for shared in (False, True):
                where = join(workdir, f'shared{shared}')
                os.mkdir(where, 0o700)
                path = join(where, 'mapping')
                _commit(MapFile(path), {'ip_map': self._section(
                    {'10.0.0.1': '98.0.0.1'})})
                os.chmod(path, 0o666)
                if shared:
                    os.chmod(where, 0o1777)
                the_plague = os.geteuid() + 1
                with mock.patch('sos.cleaner.mapfile.os.geteuid',
                                return_value=the_plague):
                    _commit(MapFile(path,
                                    log=lambda *note: notices.append(note)),
                            {'ip_map': self._section(
                                {'10.0.0.2': '98.0.0.2'})})
                self.assertEqual(len(self._entries(path)), 2)
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode),
                                 0o600 if shared else 0o666)
                # the lock is the owner's, made as the map was new, which
                # another user may not change
                self.assertEqual(stat.S_IMODE(os.stat(f'{path}.lock').st_mode),
                                 0o600)
                os.chmod(where, 0o700)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][0], 'warning')
        self.assertIn('belongs to another user', notices[0][1])

    def test_a_link_another_user_made_is_not_followed(self):
        with tempfile.TemporaryDirectory() as workdir:
            for shared in (False, True):
                own, where = (join(workdir, f'{name}{shared}')
                              for name in ('own', 'shared'))
                for directory in (own, where):
                    # whatever the umask, only this user may write there
                    os.mkdir(directory, 0o700)
                their_map = join(own, 'mapping')
                with open(their_map, 'w', encoding='utf-8') as theirs:
                    theirs.write('gibson')
                path = join(where, 'map.json')
                os.symlink(their_map, path)
                if shared:
                    os.chmod(where, 0o1777)
                # this user's own link, where only they may write
                if not shared:
                    check_kind(path)
                with mock.patch('sos.cleaner.mapfile.os.lstat',
                                _made_by_another_user(path)):
                    with self.assertRaises(OSError) as err:
                        check_kind(path)
                self.assertIn('another user', str(err.exception))
                if shared:
                    with self.assertRaises(OSError) as err:
                        check_kind(path)
                    self.assertIn('anyone may write', str(err.exception))
                os.chmod(where, 0o700)
                self.assertEqual(_content(their_map), 'gibson')

    def test_a_link_put_at_the_path_during_a_run_is_not_followed(self):
        with tempfile.TemporaryDirectory() as workdir:
            target = join(workdir, 'elsewhere')
            with open(target, 'w', encoding='utf-8') as theirs:
                theirs.write('gibson')
            for planted in ('before', 'in'):
                path = join(workdir, f'mapping-{planted}')
                loaded = MapFile(path)
                loaded.read()
                if planted == 'before':
                    os.symlink(target, path)
                    commit = _commit
                else:
                    # in the round, once its checks are made
                    def commit(map_file, sections, path=path):
                        with map_file.round(lambda: sections):
                            os.symlink(target, path)
                with self.assertRaises(OSError):
                    commit(loaded, {'ip_map': self._section(
                        {'10.0.0.1': '98.0.0.1'})})
                self.assertTrue(os.path.islink(path))
                self.assertEqual(_content(target), 'gibson')
            # one found before the round is refused before the lock
            self.assertEqual(sorted(os.listdir(workdir)),
                             ['elsewhere', 'mapping-before', 'mapping-in',
                              'mapping-in.lock'])

    def test_a_read_only_map_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            _commit(MapFile(path), {'ip_map': self._section(
                {'10.0.0.1': '98.0.0.1'})})
            os.chmod(path, 0o444)
            with open(path, 'rb') as mf:
                before = mf.read()
            loaded = MapFile(path)
            loaded.read()
            self.assertEqual(self._entries(path), {'10.0.0.1': '98.0.0.1'})
            with self.assertRaises(OSError) as err:
                _commit(loaded, {'ip_map': self._section(
                    {'10.0.0.2': '98.0.0.2'})})
            self.assertIn('read-only', str(err.exception))
            with open(path, 'rb') as mf:
                self.assertEqual(mf.read(), before)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o444)

    def test_lock_expiry_names_the_file_and_holder(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            with mock.patch('sos.cleaner.mapfile.LOCK_TIMEOUT', 0.3), \
                    MapFile(path).lock():
                with self.assertRaises(MappingLockError) as crash:
                    _commit(MapFile(path), {'ip_map': self._section({})})
            self.assertIn(f'{path}.lock', str(crash.exception))
            self.assertIn(f'PID {os.getpid()}', str(crash.exception))
            self.assertFalse(os.path.exists(path))

    def test_a_long_wait_for_the_lock_is_said_once(self):
        feet_stompin = []
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            with mock.patch('sos.cleaner.mapfile.LOCK_TIMEOUT', 0.6), \
                    mock.patch('sos.cleaner.mapfile.LOCK_NOTICE', 0.2), \
                    MapFile(path).lock():
                with self.assertRaises(MappingLockError):
                    _commit(MapFile(
                        path, log=lambda *msg: feet_stompin.append(msg)),
                        {'ip_map': self._section({})})
        self.assertEqual(len(feet_stompin), 1)
        self.assertEqual(feet_stompin[0][0], 'warning')
        self.assertIn(f"{path}.lock, held by PID {os.getpid()}",
                      feet_stompin[0][1])

    def test_the_wait_for_the_lock_is_said_while_the_lock_may_come(self):
        said = []
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            # another run's lock, given up once this run says it waits
            held = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(held, fcntl.LOCK_EX)

            def log(level, msg):
                said.append((level, msg))
                os.close(held)

            with mock.patch('sos.cleaner.mapfile.LOCK_TIMEOUT', 5), \
                    mock.patch('sos.cleaner.mapfile.LOCK_NOTICE', 0.1):
                _commit(MapFile(path, log=log),
                        {'ip_map': self._section({'10.0.0.1': '98.0.0.1'})})
            with open(path, encoding='utf-8') as f:
                written = json.load(f)
        self.assertEqual([level for level, _ in said], ['warning'])
        self.assertIn('this run gives up after 5 seconds', said[0][1])
        self.assertEqual(written['maps']['ip_map']['entries'],
                         {'10.0.0.1': '98.0.0.1'})

    def test_merge_ipv6_hosts_under_the_same_network(self):
        theirs = self._section({
            'fd53:1::/64': {'obfuscated': 'fd53:0:0:1::/64',
                            'hosts': {'fd53:1::1': 'fd53:0:0:1::1'}},
            'fd53:2::/64': {'obfuscated': 'fd53:0:0:2::/64', 'hosts': {}},
        }, fallback=[])
        ours = self._section({
            'fd53:1::/64': {'obfuscated': 'fd53:0:0:1::/64',
                            'hosts': {'fd53:1::1': 'fd53:0:0:1::9',
                                      'fd53:1::2': 'fd53:0:0:1::2'}},
            'fd53:2::/64': {'obfuscated': 'fd53:0:0:9::/64',
                            'hosts': {'fd53:2::5': 'fd53:0:0:9::1'}},
        }, fallback=[])
        merged = merge_section(theirs, ours,
                               SoSIPv6Map.merge_entry)['entries']
        self.assertEqual(merged['fd53:1::/64']['hosts'], {
            'fd53:1::1': 'fd53:0:0:1::1', 'fd53:1::2': 'fd53:0:0:1::2'})
        # a network allocated differently keeps the disk's whole entry
        self.assertEqual(merged['fd53:2::/64'], theirs['entries'][
            'fd53:2::/64'])

    def test_merge_container_lists_and_versions(self):
        theirs = self._section({'10.0.0.0/2': '98.0.0.1/2'},
                               fallback=['0.0.0.0/2'])
        ours = self._section({'64.0.0.0/2': '98.0.0.2/2'},
                             fallback=['64.0.0.0/2', '0.0.0.0/2'])
        merged = merge_section(theirs, ours)
        self.assertEqual(merged['fallback'], ['0.0.0.0/2', '64.0.0.0/2'])
        self.assertEqual(len(merged['entries']), 2)
        newer = dict(theirs, version=2)
        self.assertEqual(merge_section(newer, ours), ours)
        self.assertEqual(merge_section(None, ours), ours)
