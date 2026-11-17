# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import json
import os
import tempfile
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.mapfile import MapFile, FORMAT


class MapFileTests(unittest.TestCase):
    """The format 2 mapping file reader and writer in sos.cleaner.mapfile"""

    def setUp(self):
        self.notices = []

    def _log(self, level, msg):
        self.notices.append((level, msg))

    def _write(self, workdir, content, name='mapping'):
        path = join(workdir, name)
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
            with self.subTest(there=there), \
                    tempfile.TemporaryDirectory() as workdir:
                for name in there:
                    self._write(workdir, '', name)
                mf = self._read(join(workdir, 'mapping'))
                self.assertTrue(mf.fresh)
                self.assertEqual(mf.sections, {})
                self.assertIsNone(mf.backup_path)
                self.assertEqual(self.notices, [])
                self.assertEqual(os.listdir(workdir), there)

    def test_mapfile_that_cannot_be_parsed_is_backed_up_and_fresh(self):
        # a file cut short, one that is not text, and maps that are none
        for garbage in (b'{"format": 2, "hostname_map": ', b'\xff\xfe\x00',
                        b'{"format": 2, "maps": []}',
                        b'{"format": 2, "maps": "gibson"}',
                        b'{"format": 2, "maps": 7}'):
            with self.subTest(garbage=garbage), \
                    tempfile.TemporaryDirectory() as workdir:
                self.notices = []
                path = join(workdir, 'mapping')
                with open(path, 'wb') as mf:
                    mf.write(garbage)
                mf = self._read(path)
                self.assertTrue(mf.fresh)
                self.assertEqual(mf.sections, {})
                self.assertTrue(mf.backup_path.endswith('.malformed.bak'))
                with open(mf.backup_path, 'rb') as bf:
                    self.assertEqual(bf.read(), garbage)
                self.assertEqual([lvl for lvl, _ in self.notices],
                                 ['error'])
                self.assertIn(mf.backup_path, self.notices[0][1])

    def test_mapfile_backup_is_private_and_follows_no_link(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = self._write(workdir, json.dumps({'mac_map': {}}))
            os.chmod(path, 0o644)
            mf = self._read(path)
            # the permission bits alone
            self.assertEqual(os.stat(mf.backup_path).st_mode & 0o777, 0o600)
            # a link left where the next backup will go is not written
            # through
            target = self._write(workdir, 'gibson', name='elsewhere')
            again = MapFile(path, log=self._log)
            stamp = mock.Mock()
            stamp.now.return_value.strftime.return_value = 'davinci'
            os.symlink(target, f'{path}.davinci.format1.bak')
            with mock.patch('sos.cleaner.mapfile.datetime', stamp):
                again.read()
            with open(target, encoding='utf-8') as f:
                self.assertEqual(f.read(), 'gibson')
            # as for another run's backup in the same second, it goes
            # beside it under this run's PID
            self.assertEqual(again.backup_path,
                             f'{path}.davinci.{os.getpid()}.format1.bak')
            self.assertFalse(os.path.islink(again.backup_path))
            self.assertFalse(again.read_only)
            # and with that name taken too, the file is left as it is
            third = MapFile(path, log=self._log)
            os.remove(again.backup_path)
            os.symlink(target, again.backup_path)
            with mock.patch('sos.cleaner.mapfile.datetime', stamp):
                third.read()
            with open(target, encoding='utf-8') as f:
                self.assertEqual(f.read(), 'gibson')
            self.assertIsNone(third.backup_path)
            self.assertTrue(third.read_only)
            self.assertIn('could not be backed up', self.notices[-1][1])

    def test_mapfile_that_cannot_be_backed_up_is_left_alone(self):
        legacy = json.dumps({'hostname_map': {'plague.ellingson.net': 'h0'}})
        denied = PermissionError(13, 'Permission denied')
        with tempfile.TemporaryDirectory() as workdir:
            path = self._write(workdir, legacy)
            # as in a directory this run may not write
            with mock.patch('sos.cleaner.mapfile.os.open',
                            side_effect=denied):
                mf = self._read(path)
            self.assertTrue(mf.fresh)
            self.assertEqual(mf.sections, {})
            self.assertIsNone(mf.backup_path)
            self.assertEqual(mf.unbacked, 'Permission denied')
            self.assertIsNone(mf.backup('mismatch'))
            self.assertEqual([lvl for lvl, _ in self.notices], ['warning'])
            self.assertIn(path, self.notices[0][1])
            self.assertIn('Permission denied', self.notices[0][1])
            self.assertEqual(os.listdir(workdir), ['mapping'])
            with open(path, encoding='utf-8') as f:
                self.assertEqual(f.read(), legacy)
            # a backup that fails part way leaves no part of it behind
            with mock.patch('sos.cleaner.mapfile.shutil.copyfileobj',
                            side_effect=OSError(28, 'No space left')):
                self._read(path)
            self.assertEqual(os.listdir(workdir), ['mapping'])

    def test_mapfile_format_numbers(self):
        section = {'version': 1, 'entries': {'gibson': 'obfuscatedword0'}}
        # anything that is not this release's number or a later one is a
        # file from before the format; a JSON true is no number
        for number in (0, 1, -7, True, None, '2', 2.0):
            with tempfile.TemporaryDirectory() as workdir:
                mf = self._read(self._write(workdir, json.dumps(
                    {'format': number, 'keyword_map': section})))
                self.assertTrue(mf.fresh, number)
                self.assertEqual(mf.sections, {})
                self.assertTrue(mf.backup_path.endswith('.format1.bak'))
                self.assertIsNone(mf.newer_format)

    def test_mapfile_format1_is_backed_up_and_fresh(self):
        legacy = json.dumps({
            'hostname_map': {'plague.ellingson.net': 'host0'},
            'ipv6_map': {'version': 1, 'networks': {}},
        })
        # a warning for the default file too, the first run after an
        # upgrade
        for explicit in (False, True):
            with self.subTest(explicit=explicit), \
                    tempfile.TemporaryDirectory() as workdir:
                self.notices = []
                path = self._write(workdir, legacy)
                cache = join(workdir, 'cleaner_cache', 'soshostnamemap')
                os.makedirs(cache)
                mf = self._read(path, explicit=explicit)
                self.assertTrue(mf.fresh)
                self.assertEqual(mf.sections, {})
                self.assertTrue(mf.backup_path.startswith(path + '.'))
                self.assertTrue(mf.backup_path.endswith('.format1.bak'))
                with open(mf.backup_path, encoding='utf-8') as bf:
                    self.assertEqual(bf.read(), legacy)
                # an earlier release's cache goes aside with its file
                self.assertFalse(os.path.exists(cache))
                moved = [d for d in os.listdir(workdir)
                         if d.startswith('cleaner_cache.')]
                self.assertEqual(len(moved), 1)
                self.assertTrue(moved[0].endswith('.format1.bak'))
                self.assertEqual(len(self.notices), 1)
                self.assertEqual(self.notices[0][0], 'warning')
                self.assertIn(mf.backup_path, self.notices[0][1])
                self.assertIn(path, self.notices[0][1])

    def test_mapfile_backup_is_taken_once(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = self._write(workdir, json.dumps({'format': FORMAT}))
            mf = self._read(path)
            first = mf.backup('mismatch')
            self.assertEqual(mf.backup('mismatch'), first)
            self.assertEqual(mf.backup('format1'), first)
            self.assertTrue(first.endswith('.mismatch.bak'))
            backups = [f for f in os.listdir(workdir) if f.endswith('.bak')]
            self.assertEqual(len(backups), 1)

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
        with tempfile.TemporaryDirectory() as workdir:
            mf = self._read(self._write(workdir, json.dumps(content)))
            self.assertFalse(mf.fresh)
            self.assertIsNone(mf.backup_path)
            self.assertEqual(self.notices, [])
            self.assertEqual(mf.section('mac_map'), maps['mac_map'])
            self.assertEqual(mf.section('ip_map')['fallback'],
                             ['10.0.0.0/2'])
            self.assertIsNone(mf.section('hostname_map'))
            self.assertNotIn('format', mf.sections)

    def test_mapfile_write_output_shape(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'mapping')
            mf = self._read(path)
            sections = {
                'hostname_map': {
                    'version': 1,
                    'entries': {'gibson.net': 'obfuscateddomain0.net'},
                },
                'mac_map': {'version': 1, 'entries': {}},
            }
            self.assertEqual(mf.write(sections), path)
            self.assertEqual(os.listdir(workdir), ['mapping'])
            with open(path, encoding='utf-8') as wf:
                raw = wf.read()
            written = json.loads(raw)
            # an older release reads each map's key at the top level and
            # finds none
            self.assertEqual(list(written), ['format', 'maps'])
            self.assertEqual(list(written['maps']), ['hostname_map',
                                                     'mac_map'])
            self.assertEqual(written['format'], FORMAT)
            mf.write({'mac_map': sections['mac_map'],
                      'hostname_map': sections['hostname_map']})
            with open(path, encoding='utf-8') as wf:
                self.assertEqual(list(json.load(wf)['maps']),
                                 ['hostname_map', 'mac_map'])
            self.assertEqual(written['maps']['hostname_map'],
                             sections['hostname_map'])
            # indented, so the file stays readable by hand
            self.assertIn('\n    "format": 2,', raw)

    def test_mapfile_write_to_other_path(self):
        with tempfile.TemporaryDirectory() as workdir:
            mf = self._read(join(workdir, 'mapping'))
            other = join(workdir, 'private_map')
            mf.write({'keyword_map': {'version': 1, 'entries': {}}}, other)
            self.assertFalse(os.path.exists(join(workdir, 'mapping')))
            with open(other, encoding='utf-8') as wf:
                self.assertEqual(json.load(wf)['format'], FORMAT)

    def test_mapfile_unknown_sections_round_trip(self):
        maps = {
            'mac_map': {'version': 1, 'entries': {}},
            'pump_up_the_jam_map': {'version': 7, 'entries': {'a': 'b'},
                                    'extra': [1, 2]},
        }
        with tempfile.TemporaryDirectory() as workdir:
            path = self._write(workdir, json.dumps(
                {'format': FORMAT, 'maps': maps}))
            mf = self._read(path)
            mf.write({'mac_map': {'version': 1,
                                  'entries': {'de:ad:be:ef:ca:fe': 'x'}}})
            with open(path, encoding='utf-8') as wf:
                written = json.load(wf)['maps']
            self.assertEqual(written['pump_up_the_jam_map'],
                             maps['pump_up_the_jam_map'])
            self.assertEqual(written['mac_map']['entries'],
                             {'de:ad:be:ef:ca:fe': 'x'})
            self.assertEqual(list(written), ['mac_map',
                                             'pump_up_the_jam_map'])

    def test_mapfile_write_carries_forward_sections_not_rewritten(self):
        # a run with a parser disabled must not drop that map's section
        maps = {
            'ip_map': {'version': 1, 'entries': {'10.0.0.1': '98.0.0.1'}},
            'hostname_map': {'version': 1, 'entries': {}},
        }
        with tempfile.TemporaryDirectory() as workdir:
            path = self._write(workdir, json.dumps(
                {'format': FORMAT, 'maps': maps}))
            mf = self._read(path)
            mf.write({'hostname_map': {
                'version': 1,
                'entries': {'razor.gibson.net': 'host0'},
            }})
            with open(path, encoding='utf-8') as wf:
                written = json.load(wf)['maps']
            self.assertEqual(written['ip_map'], maps['ip_map'])
            self.assertEqual(written['hostname_map']['entries'],
                             {'razor.gibson.net': 'host0'})
            # known sections keep their fixed order whichever maps ran
            self.assertEqual(list(written), ['hostname_map', 'ip_map'])

    def test_mapfile_write_failure_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as workdir:
            mf = self._read(join(workdir, 'mapping'))
            with self.assertRaises(TypeError):
                mf.write({'mac_map': {'version': 1, 'entries': {1j: 'x'}}})
            self.assertEqual(os.listdir(workdir), [])

    def test_mapfile_directory_raises(self):
        with tempfile.TemporaryDirectory() as workdir:
            with self.assertRaises(OSError):
                self._read(workdir)
