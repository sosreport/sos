# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import argparse
import contextlib
import errno
import fcntl
import io
import itertools
import json
import logging
import multiprocessing
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from os.path import join
from unittest import mock

import sos.cleaner
from sos.cleaner import (SoSCleaner, move_out, put_in_place,
                         quiet_when_unread, tree_size, write_whole)
from sos.cleaner.mapfile import MapFile, FORMAT
from sos.cleaner.exceptions import (CleanerFatalError, CleanerTerminated,
                                    EXIT_FAILED, EXIT_TERMINATED)
from sos.cleaner.archives import MANIFEST, SoSObfuscationArchive
from sos.cleaner.engine import TEMP_PREFIX, FileEngine, FilePart
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.mac_map import SoSMacMap
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map
from sos.cleaner.mappings.username_map import SoSUsernameMap
from sos.cleaner.engine.context import RunContext, RunOptions, RunResults
from sos.cleaner.engine.pipeline import ArchivePipeline, ArchiveRun
from sos.cleaner.engine.workers import WorkerPool
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _as_sos_clean,
                                                         _big_log,
                                                         _certificate_to_text,
                                                         _commit, _content,
                                                         _in_place_cleaner,
                                                         _leaving, _pack,
                                                         _stop_after, _workdir,
                                                         _write_tree)


class NoteCleanedTests(unittest.TestCase):
    """sos clean notes in a report's manifest that it cleaned it, which is
    how a later run knows to take the values in it for values."""

    def _archive(self, manifest=None, link=False):
        workdir = _workdir(self)
        root = join(workdir, 'sosreport-fixture')
        os.makedirs(join(root, 'sos_reports'))
        if manifest is not None:
            path = (join(workdir, 'manifest.json') if link
                    else join(root, MANIFEST))
            with open(path, 'w', encoding='utf-8') as f:
                f.write(manifest)
            if link:
                os.symlink(path, join(root, MANIFEST))
        archive = DataDirArchive(root, workdir, False, 'obfuscate')
        archive.extract()
        return archive, join(root, MANIFEST)

    def test_a_cleaning_is_noted_once(self):
        archive, path = self._archive('{"components": {"report": {}}}')
        self.assertFalse(archive.cleaned_before)
        archive.note_cleaned()
        noted = json.loads(_content(path))
        self.assertEqual(noted['components']['report'], {})
        self.assertEqual(noted['components']['cleaner']['cleaned_by'],
                         'sos clean')
        again = DataDirArchive(archive.archive_path, archive.tmpdir, False,
                               'obfuscate')
        again.extract()
        self.assertTrue(again.cleaned_before)
        written = _content(path)
        again.note_cleaned()
        self.assertEqual(_content(path), written)

    def test_a_write_that_fails_leaves_the_manifest_whole(self):
        manifest = json.dumps({'components': {'report': {
            'devices': ['x' * 60] * 3000}}}, indent=4)
        archive, path = self._archive(manifest)
        os.chmod(path, 0o640)

        def disk_full(data, out, **_kwargs):
            out.write(json.dumps(data)[:4096])
            raise OSError(errno.ENOSPC, 'No space left on device')

        with mock.patch('sos.cleaner.archives.json.dump',
                        side_effect=disk_full):
            with self.assertRaises(CleanerFatalError):
                archive.note_cleaned()
        self.assertEqual(_content(path), manifest)
        self.assertEqual(os.listdir(os.path.dirname(path)), ['manifest.json'])
        # and once there is room, it is replaced whole, with its mode
        archive.note_cleaned()
        self.assertIn('cleaner', json.loads(_content(path))['components'])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
        self.assertEqual(os.listdir(os.path.dirname(path)), ['manifest.json'])

    def test_what_is_no_manifest_is_left_alone(self):
        for manifest, link in (('{"components": {"report": {}}}', True),
                               ('not json', False), ('[]', False),
                               (None, False)):
            with self.subTest(manifest=manifest, link=link):
                archive, path = self._archive(manifest, link=link)
                self.assertFalse(archive.cleaned_before)
                archive.note_cleaned()
                if manifest is None:
                    self.assertFalse(os.path.exists(path))
                else:
                    self.assertEqual(_content(path), manifest)


def _uncleaned_target():
    """A stand-in for the target execute() sets, for a cleaner that names
    what it writes after it: a report sos clean has not cleaned before.
    """
    return mock.Mock(spec=['cleaned_before'], cleaned_before=False)


def _stubborn_worker(ready):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    ready.set()
    time.sleep(60)


class DryRunTests(_ArchiveFixture, unittest.TestCase):
    """sos clean --dry-run scans and allocates as a real run does, writes
    the mapping that run would use, and changes nothing else."""

    FILES = dict(_ArchiveFixture.FILES, **{'boot/blob.bin': 'x\x00\x01'})

    def _run(self, workdir, target, dry, openssl=True, **opts):
        """Run a cleaner on ``target`` as sos clean would, ``dry`` or not;
        return the cleaner and the proposed or private map's path. A
        stand-in for openssl converts certificates, whether this host has
        it or not, unless ``openssl`` is False: they are then removed, as
        where there is none.
        """
        patcher = mock.patch.object(SoSCleaner, 'dry_run', return_value=dry,
                                    new_callable=mock.PropertyMock)
        patcher.start()
        self.addCleanup(patcher.stop)
        opts.setdefault('domains', ['example.com'])
        cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                       quiet=True, **opts)
        cleaner.set_target_path(target)
        with mock.patch.object(FileEngine, 'certificate_text',
                               return_value=self.CERT_TEXT), \
                mock.patch.object(FileEngine, 'certificate_to_text',
                                  _certificate_to_text), \
                mock.patch('sos.cleaner.is_executable',
                           return_value=openssl):
            path = cleaner.execute()
            if not dry:
                path = path[0]
                cleaner.finalize()
        patcher.stop()
        return cleaner, path

    @staticmethod
    def _load(path):
        with open(path, encoding='utf-8') as f:
            return json.load(f)

    @staticmethod
    def _sections(content):
        return content['maps']

    def test_certificates_are_removed_where_there_is_no_openssl(self):
        workdir, root = self._fixture(self.FILES)
        run = mock.Mock(side_effect=AssertionError('openssl was run'))
        with mock.patch('sos.cleaner.engine.sos_get_command_output', run), \
                self.assertLogs('sos_ui', level='WARNING') as logs:
            cleaner, _ = self._run(join(workdir, 'run'), root, dry=False,
                                   openssl=False)
        run.assert_not_called()
        self.assertTrue(any('No `openssl` command' in line
                            for line in logs.output))
        self.assertEqual(cleaner.results.failed_files, [])
        self.assertEqual(os.listdir(join(root, 'etc/pki/tls/certs')), [])

    def test_a_proposed_mapping_that_cannot_be_written_ends_the_run(self):
        workdir, root = self._fixture(self.FILES)
        before = self._snapshot(root)
        write = MapFile.write

        def full(map_file, sections, path=None, extra=None):
            if path is not None:
                raise OSError(errno.ENOSPC, 'No space left on device')
            return write(map_file, sections, path, extra)

        with mock.patch.object(MapFile, 'write', full), \
                self.assertLogs('sos_ui', level='ERROR') as logs, \
                self.assertRaises(SystemExit) as ended:
            self._run(join(workdir, 'run'), root, dry=True)
        self.assertEqual(ended.exception.code, 1)
        self.assertIn('could not be written', logs.output[-1])
        self.assertIn('No space left on device', logs.output[-1])
        self.assertEqual(self._snapshot(root), before)
        self.assertFalse([name for name in os.listdir(join(workdir, 'run'))
                          if name.endswith('-proposed_map')])

    def test_dry_run_changes_nothing_and_proposes_a_mapping(self):
        workdir, root = self._fixture(self.FILES)
        # a real run as non-root would make these writable
        os.chmod(join(root, 'etc/hosts'), 0o444)
        os.chmod(join(root, 'etc/pki'), 0o555)
        self.addCleanup(os.chmod, join(root, 'etc/pki'), 0o700)
        before = self._snapshot(root)
        _, path = self._run(join(workdir, 'run'), root, dry=True)
        self.assertEqual(self._snapshot(root), before)
        # no mapping file and no lock
        self.assertEqual(os.listdir(join(workdir, 'run', 'cleaner')), [])
        self.assertTrue(path.endswith('-proposed_map'))
        proposal = self._load(path)
        self.assertEqual(proposal['format'], FORMAT)
        hosts = proposal['maps']['hostname_map']['entries']
        self.assertNotIn('crash-override', hosts['crash-override.example.com'])
        found = proposal['dry_run']['hostname_map']
        self.assertEqual(found['count'], len(found['first_seen']))
        self.assertEqual(sorted(found['first_seen']), sorted(hosts))
        self.assertNotIn(None, found['first_seen'].values())
        for item, where in (
                ('zero-cool.example.com', 'etc/pki/tls/certs/site.pem'),
                ('acid-burn.example.com',
                 'var/log/remote/acid-burn.example.com')):
            self.assertEqual(found['first_seen'][item],
                             f"sosreport-fixture/{where}")
        # the hostname prepper's own list, from etc/hosts and --domains,
        # gave these their values before pass one
        for item in ('crash-override.example.com', 'crash-override',
                     'example.com'):
            self.assertEqual(found['first_seen'][item],
                             'sosreport-fixture (hostname prepper)')
        addresses = proposal['dry_run']['ip_map']['first_seen']
        # a network is seen where the address that made it is
        self.assertEqual(
            addresses['10.0.0.0/24'], addresses['10.0.0.5/24'])

    def test_an_address_after_a_host_name_is_proposed_where_seen(self):
        workdir, root = self._fixture(dict(self.FILES, **{
            'var/log/rsyslog.log':
                'writing /var/log/remote/crash-override.81.169.9.12.log\n'}))
        _, path = self._run(join(workdir, 'run'), root, dry=True)
        proposal = self._load(path)
        self.assertIn('81.169.9.12',
                      proposal['maps']['ip_map']['entries'])
        self.assertEqual(
            proposal['dry_run']['ip_map']['first_seen']['81.169.9.12'],
            'sosreport-fixture/var/log/rsyslog.log')

    def test_pass_one_starts_with_the_maps_as_they_are(self):
        # a domain another run commits as this one starts is in the map by
        # its pass one, and names its organization in pass two too
        workdir, root = self._fixture({
            'var/log/messages': 'mail to ops@initech.co.uk\n'})
        cleaner, _ = _in_place_cleaner(self, join(workdir, 'run'),
                                       start=False, quiet=True)
        other = SoSHostnameMap()
        other.add_domain('initech.com')
        _commit(MapFile(cleaner.opts.map_file),
                {'hostname_map': other.export_section()})
        cleaner.set_target_path(root)
        cleaner.execute()
        cleaner.finalize()
        with open(join(root, 'var/log/messages'), encoding='utf-8') as f:
            self.assertEqual(
                f.read(), f"mail to ops@{other.known('initech')}.co.uk\n")

    def test_relative_target_under_a_directory_is_cleaned(self):
        for dry in (True, False):
            with self.subTest(dry=dry):
                workdir, root = self._fixture(self.FILES)
                # as 'sos clean somewhere/sosreport-fixture'
                self.addCleanup(os.chdir, os.getcwd())
                os.chdir(os.path.dirname(workdir))
                target = os.path.relpath(root)
                self.assertEqual(os.path.dirname(target),
                                 os.path.basename(workdir))
                cleaner, path = self._run(join(workdir, 'run'), target, dry)
                self.assertEqual(cleaner.results.unscanned, [])
                addresses = self._load(path)['maps']['ip_map']['entries']
                self.assertIn('10.0.0.5/24', addresses)
                self.assertEqual(len(cleaner.results.completed_reports),
                                 int(not dry))

    def test_dry_run_says_what_it_could_not_scan(self):
        workdir, root = self._fixture(self.FILES)
        with mock.patch.object(ArchiveRun, 'scan_names',
                               side_effect=OSError('hack the planet')), \
                self.assertLogs('sos_ui', level='ERROR') as logs:
            with self.assertRaises(SystemExit) as err:
                self._run(join(workdir, 'run'), root, dry=True)
        self.assertEqual(err.exception.code, 1)
        self.assertIn('1 of 1 archive could not be scanned, so the proposed '
                      'mapping leaves out what it holds', logs.output[0])
        self.assertIn('sosreport-fixture', logs.output[0])
        # what the preppers found was still proposed
        proposed = [name for name in os.listdir(join(workdir, 'run'))
                    if name.endswith('-proposed_map')]
        self.assertEqual(len(proposed), 1)

    def test_a_fatal_error_is_said_as_a_failed_scan(self):
        workdir, root = self._fixture(self.FILES)
        full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        with mock.patch.object(SoSIPParser, 'scan_line', side_effect=full), \
                self.assertLogs('sos_ui', level='INFO') as logs, \
                self.assertRaises(CleanerFatalError):
            self._run(join(workdir, 'run'), root, dry=True)
        said = [line.split(':', 2)[2] for line in logs.output]
        self.assertTrue(said[-1].endswith(' Scan failed'), said)
        self.assertFalse(any('Obfuscation failed' in line for line in said))

    def test_proposal_is_the_private_map_of_a_real_run(self):
        dry_dir, dry_root = self._fixture(self.FILES)
        real_dir, real_root = self._fixture(self.FILES)
        _, proposed = self._run(join(dry_dir, 'run'), dry_root, dry=True)
        _, private = self._run(join(real_dir, 'run'), real_root, dry=False)
        self.assertEqual(self._sections(self._load(proposed)),
                         self._sections(self._load(private)))

    def test_proposal_loads_through_map_file(self):
        dry_dir, dry_root = self._fixture(self.FILES)
        real_dir, real_root = self._fixture(self.FILES)
        _, proposed = self._run(join(dry_dir, 'run'), dry_root, dry=True)
        sections = self._sections(self._load(proposed))
        cleaner, private = self._run(join(real_dir, 'run'), real_root,
                                     dry=False, map_file=proposed)
        self.assertNotIn('dry_run', cleaner.cleaner_mapping)
        # nothing new to allocate: the real run used the proposed values
        self.assertEqual(self._sections(self._load(private)), sections)
        self.assertNotIn('dry_run', self._load(private))
        # the real run's rounds rewrote the file it was given without it
        self.assertNotIn('dry_run', self._load(proposed))

    def test_summary_lists_only_items_new_to_the_mapping(self):
        workdir, root = self._fixture({
            'etc/hosts': '10.0.0.1 cereal.example.com\n',
            'var/log/net.log': 'peer fd12:3456:789a::5 and '
                               'fd12:3456:789a::9 up\n'})
        mapping = join(workdir, 'mapping')
        known = SoSIPv6Map()
        known.get('fd12:3456:789a::5')
        hosts = SoSHostnameMap()
        hosts.add_domain('example.com')
        hosts.add('cereal.example.com')
        MapFile(mapping).write({'ipv6_map': known.export_section(),
                                'hostname_map': hosts.export_section()})
        _, path = self._run(join(workdir, 'run'), root, dry=True,
                            map_file=mapping)
        summary = self._load(path)['dry_run']
        # a new host in a network the file holds is new
        self.assertEqual(summary['ipv6_map'], {'count': 1, 'first_seen': {
            'fd12:3456:789a::9': 'sosreport-fixture/var/log/net.log'}})
        self.assertNotIn('hostname_map', summary)
        self.assertIn('10.0.0.1', summary['ip_map']['first_seen'])

    def test_summary_counts_an_address_the_mapping_holds_in_one_form(self):
        # what an earlier run left
        nikons_memory = SoSIPv6Map()
        nikons_memory.get('2001:db8:77::5/64')
        for line, new in (
                ('inet6 2001:db8:77::5/64 scope global', {}),
                ('inet6 2001:db8:77::6/64 scope global',
                 {'2001:db8:77::6': 'sosreport-fixture/sos_commands/'
                                    'networking/ip_-o_addr'})):
            with self.subTest(line=line):
                workdir, root = self._fixture({
                    'sos_commands/networking/ip_-o_addr': f"2: eth0 {line}\n"})
                mapping = join(workdir, 'mapping')
                MapFile(mapping).write(
                    {'ipv6_map': nikons_memory.export_section()})
                with self.assertLogs('sos_ui', level='INFO') as logs:
                    _, path = self._run(join(workdir, 'run'), root, dry=True,
                                        map_file=mapping)
                summary = self._load(path)['dry_run']
                said = '\n'.join(logs.output)
                if new:
                    self.assertEqual(summary['ipv6_map'], {
                        'count': 1, 'first_seen': new})
                    self.assertIn('ipv6_map 1', said)
                else:
                    self.assertNotIn('ipv6_map', summary)
                    self.assertNotIn('ipv6_map', said)

    def test_dry_run_leaves_unloadable_sections_alone(self):
        workdir, root = self._fixture({'etc/hosts': '10.0.0.1 phreak\n'})
        mapping = join(workdir, 'mapping')
        content = json.dumps({'format': FORMAT, 'maps': {'hostname_map': {
            'version': 0, 'entries': {'phreak.example.com': 'host0'}}}})
        with open(mapping, 'w', encoding='utf-8') as f:
            f.write(content)
        with self.assertLogs('sos_ui', level='WARNING') as logs:
            self._run(join(workdir, 'run'), root, dry=True, map_file=mapping)
        self.assertTrue(any('start fresh in this run' in line
                            for line in logs.output))
        self.assertEqual(sorted(os.listdir(workdir)),
                         ['mapping', 'run', 'sosreport-fixture'])
        self.assertEqual(_content(mapping), content)

    def test_dry_run_of_a_collect_names_where_values_were_found(self):
        workdir = _workdir(self)
        outer = join(workdir, 'sos-collector-gibson')
        for node, line in (('acidburn', '10.0.0.2 acidburn.example.com'),
                           ('zerocool', '10.0.0.3 zerocool.example.com')):
            root = join(workdir, f"sosreport-{node}")
            _write_tree(root, {'etc/hosts': f"{line}\n"})
            os.makedirs(outer, exist_ok=True)
            _pack(root, join(outer, f"sosreport-{node}.tar.xz"))
        _write_tree(outer, {
            'sos_logs/sos.log': 'collected from the-plague.example.com\n'})
        target = f"{outer}.tar.xz"
        _pack(outer, target)
        with open(target, 'rb') as f:
            before = f.read()

        # where archives are extracted, and streamed
        tmp = join(workdir, 'run', 'tmp', 'cleaner')
        _, path = self._run(join(workdir, 'run'), target, dry=True)
        self.assertEqual([d for d in os.listdir(tmp)
                          if d.startswith(('sos', 'scan-'))], [])
        with open(target, 'rb') as f:
            self.assertEqual(f.read(), before)
        first_seen = self._load(path)['dry_run']['hostname_map']['first_seen']
        # the hostname prepper reads etc/hosts itself
        self.assertEqual(first_seen['acidburn.example.com'],
                         'sosreport-acidburn (hostname prepper)')
        self.assertEqual(first_seen['zerocool.example.com'],
                         'sosreport-zerocool (hostname prepper)')
        self.assertEqual(first_seen['the-plague.example.com'],
                         'sos-collector-gibson/sos_logs/sos.log')


class CleanerLifetimeTests(unittest.TestCase):
    """The cleaner gives out values from execute() until finalize(), and
    the mapping file is the only thing it writes beside itself"""

    def _cleaner(self, workdir, start=True, **opts):
        return _in_place_cleaner(self, workdir, start, **opts)

    @staticmethod
    def _caches(workdir):
        return [d for d, dirs, _ in os.walk(workdir) if 'cleaner_cache' in d
                or 'cleaner_cache' in dirs]

    def test_a_file_a_parser_skips_has_known_addresses_in_any_form(self):
        workdir = _workdir(self)
        target = join(workdir, 'target')
        # as the parsers skip these files, they replace only what the
        # maps know, in whichever form it is written
        _write_tree(target, {
            'sos_commands/networking/ip_addr':
                'inet 10.0.0.1/24 brd 10.0.0.255\ninet 10.0.1.7 peer\n'
                'inet6 2001:db8::1/64 scope global\ninet6 2001:db8:5::7\n',
            'etc/dnsmasq.conf.d': 'b 2001:0db8::/64\nd 2001:DB8::1\n'
                                  'e 2001:db8:5::7/128\nf 2001:db8:5::7/64\n'
                                  'h 2001:0db8:0000::1\n',
            'var/log/dnf.log': 'b 10.0.0.0/24\nd 10.0.1.7/32\n'
                               'e 10.0.1.7/24\ng 10.0.0.1/16\n'})
        cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                       quiet=True)
        cleaner.set_target_path(target)
        cleaner.execute()
        cleaner.finalize()
        cleaned = _content(join(target, 'etc/dnsmasq.conf.d')) + \
            _content(join(target, 'var/log/dnf.log'))
        for real in ('2001:0db8', '2001:DB8', '2001:db8', '10.0.'):
            self.assertNotIn(real, cleaned)
        # the length as written
        for plen in ('/64\n', '/128\n', '/32\n', '/24\n', '/16\n'):
            self.assertIn(plen, cleaned)

    def test_a_mac_missed_before_gets_a_value_no_other_has(self):
        workdir = _workdir(self)
        target = join(workdir, 'target')
        _write_tree(target, {
            MANIFEST: json.dumps({'components': {
                'cleaner': {'cleaned_by': 'sos clean'}}}),
            'sos_commands/networking/ip_addr':
                'link/ether 53:4f:53:00:00:01 brd ff:ff:ff:ff:ff:ff\n',
            'var/log/jam': 'missed 52:54:00:12:34:56 earlier\n'})
        # cleaned before, with no mapping file kept
        cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                       quiet=True)
        cleaner.set_target_path(target)
        cleaner.execute()
        cleaner.finalize()
        self.assertIn('53:4f:53:00:00:01', _content(
            join(target, 'sos_commands/networking/ip_addr')))
        given, = re.findall(r'missed (\S+) earlier',
                            _content(join(target, 'var/log/jam')))
        self.assertTrue(given.startswith('53:4f:53:'), given)
        self.assertNotEqual(given, '53:4f:53:00:00:01')

    def test_the_files_report_cleans_last_keep_their_names(self):
        workdir = _workdir(self)
        target = join(workdir, 'target')
        _write_tree(target, {'etc/hosts': '10.0.0.3 zerocool\n'})
        cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                       quiet=True, keywords=['manifest'])
        cleaner.set_target_path(target)
        cleaner.execute()
        # as report cleans its logs and manifest once the rest is cleaned
        logs = {'sos_logs/sos.log': 'wrote the manifest\n',
                'sos_logs/ui.log': 'manifest written\n',
                'manifest.json': '{"manifest": 1}\n'}
        _write_tree(target, logs)
        for name in logs:
            cleaner.obfuscate_file(join(target, name))
        cleaner.finalize()
        for name in logs:
            self.assertNotIn('manifest', _content(join(target, name)))
        self.assertEqual(cleaner.results.failed_files, [])

    def test_a_skipped_link_in_a_renamed_directory_keeps_its_name(self):
        workdir = _workdir(self)
        target = join(workdir, 'target')
        remote = 'var/log/remote/gibson.ellingson.com'
        _write_tree(target, {f"{remote}/messages": 'from 10.0.0.9\n',
                             'etc/hosts': '10.0.0.9 gibson.ellingson.com\n'})
        os.symlink('messages', join(target, remote, 'cur-razor.ellingson.com'))
        cleaner, _ = _in_place_cleaner(
            self, workdir, start=False, quiet=True,
            domains=['ellingson.com'], skip_cleaning_files=[f"{remote}/*"])
        cleaner.set_target_path(target)
        cleaner.execute()
        cleaner.finalize()
        # as pass one saw it, by the name it had: no item is found only by
        # pass two, and the link is left as it was, in the directory renamed
        self.assertFalse(cleaner.incomplete)
        renamed, = os.listdir(join(target, 'var/log/remote'))
        self.assertNotIn('gibson', renamed)
        self.assertEqual(
            os.readlink(join(target, 'var/log/remote', renamed,
                             'cur-razor.ellingson.com')), 'messages')

    def test_items_found_after_execute_reach_the_mapping_file(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, parsers = self._cleaner(workdir)
            cleaner.main_archive = _uncleaned_target()
            parsers['hostname_map'].mapping.add('gibson.example.com')
            private = cleaner.write_map_for_archive(
                cleaner.rounds.mapping_dict())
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
            cleaner.main_archive = _uncleaned_target()
            parsers['hostname_map'].mapping.add('gibson.example.com')
            private = cleaner.write_map_for_archive(
                cleaner.rounds.mapping_dict())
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
        stale = dict(hosts.export_section(), version=0)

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

    def test_a_section_another_run_rewrote_since_is_not_backed_up(self):
        hosts, ips = SoSHostnameMap(), SoSIPMap()
        hosts.add('example.com')
        hosts.get('cereal.example.com')
        ips.get('10.0.0.1')
        report = SoSCleaner.report_discarded_sections
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'shared')
            MapFile(path).write({
                'hostname_map': dict(hosts.export_section(), version=0),
                'ip_map': ips.export_section()})

            def rewritten_first(cleaner):
                # another run, which read the same file, commits first
                MapFile(path).write({'hostname_map': hosts.export_section(),
                                     'ip_map': ips.export_section()})
                return report(cleaner)

            with mock.patch.object(SoSCleaner, 'report_discarded_sections',
                                   rewritten_first), \
                    self.assertLogs('sos_ui', level='WARNING') as logs:
                cleaner, parsers = self._cleaner(workdir, map_file=path)
            self.assertEqual([f for f in os.listdir(workdir)
                              if f.endswith('.bak')], [])
            self.assertEqual(len(logs.output), 1)
            self.assertIn('another run has written the file since',
                          logs.output[0])
            self.assertTrue(parsers['hostname_map'].mapping.section_discarded)
            self.assertEqual(cleaner.map_file.replaced, {})
            cleaner.finalize()

    def test_a_section_giving_two_items_one_value_is_loaded_and_named(self):
        sections = {}
        for key, cls, items in (
                ('ip_map', SoSIPMap, ('10.0.0.1', '10.0.0.2')),
                ('keyword_map', SoSKeywordMap,
                 ('ellingson', 'gibson', 'zero cool')),
                ('mac_map', SoSMacMap, ('aa:bb:cc:dd:ee:01',)),
                ('username_map', SoSUsernameMap, ('dade',)),
                ('hostname_map', SoSHostnameMap, ('cereal.example.com',))):
            mapping = cls()
            if key == 'hostname_map':
                mapping.add('example.com')
            for item in items:
                mapping.get(item)
            sections[key] = mapping.export_section()
        entries = {key: section['entries']
                   for key, section in sections.items()}
        # each of these two items is written alike
        entries['ip_map']['10.0.0.2'] = entries['ip_map']['10.0.0.1']
        entries['keyword_map']['gibson'] = entries['keyword_map']['ellingson']
        # and each of these is a spelling of one item
        entries['keyword_map']['zero_cool'] = \
            entries['keyword_map']['zero cool']
        entries['mac_map']['aa_bb_cc_dd_ee_01'] = \
            entries['mac_map']['aa:bb:cc:dd:ee:01'].replace(':', '_')
        entries['username_map']['ELLINGSON\\dade'] = \
            entries['username_map']['dade']
        hosts = entries['hostname_map']
        hosts['CEREAL.example.com'] = \
            hosts['cereal.example.com'].upper()
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'shared')
            MapFile(path).write(sections)
            with self.assertLogs('sos_ui', level='WARNING') as logs, \
                    self.assertLogs('sos', level='INFO') as soslogs:
                cleaner, parsers = self._cleaner(workdir, map_file=path)
            warned = [line for line in logs.output if 'one value' in line]
            logged = [line for line in soslogs.output if 'one value' in line]
            self.assertEqual((len(warned), len(logged)), (1, 1))
            # by its base name, as the console of a run in place ships
            for line in warned + logged:
                self.assertIn('Mapping file shared gives one value to more '
                              'than one item', line)
                self.assertTrue(line.endswith(
                    ': ip_map: 1 value; keyword_map: 1 value'), line)
            for line in warned + logged:
                for text in ('10.0.0', 'ellingson', 'gibson',
                             entries['ip_map']['10.0.0.1'],
                             entries['keyword_map']['ellingson']):
                    self.assertNotIn(text, line)
            # loaded as they are, not backed up
            for key, held in entries.items():
                self.assertEqual(parsers[key].mapping.dataset, held, key)
            self.assertEqual([f for f in os.listdir(workdir)
                              if f.endswith('.bak')], [])
            cleaner.finalize()

    @staticmethod
    def _target(workdir):
        target = join(workdir, 'target')
        os.makedirs(target)
        _write_tree(target, {'ifcfg-eth0': 'IPADDR=10.20.30.40\n'})
        return target

    def _archive(self, cleaner, target):
        archive = DataDirArchive(target, cleaner.tmpdir, False, 'keep')
        archive.engine.parsers = cleaner.parsers
        cleaner.results.completed_reports = []
        return archive

    def test_job_count_below_one_is_refused_or_raised_to_one(self):
        parser = argparse.ArgumentParser()
        SoSCleaner.add_parser_options(parser)
        self.assertEqual(parser.parse_args(['-j', '2', 'gibson']).jobs, 2)
        for count in ('0', '-1', 'none'):
            with self.subTest(count=count), \
                    mock.patch('sys.stderr', new_callable=io.StringIO) as err:
                with self.assertRaises(SystemExit):
                    parser.parse_args(['-j', count, 'gibson'])
                self.assertIn('--jobs', err.getvalue())
        # a count from a configuration file, or from report's --threads
        with tempfile.TemporaryDirectory() as workdir:
            target = self._target(workdir)
            cleaner, _ = self._cleaner(workdir, jobs=0, quiet=True)
            cleaner.clean_archives([self._archive(cleaner, target)], 1)
            self.assertEqual(len(cleaner.results.completed_reports), 1)
            with open(join(target, 'ifcfg-eth0'), encoding='utf-8') as f:
                self.assertNotIn('10.20.30.40', f.read())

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
            with mock.patch.object(FileEngine, 'obfuscate_arc_file',
                                   side_effect=terminated):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.clean_archives([archive], 1)
            self.assertIn('1 of 1 worker failed', str(err.exception))
            self.assertIn(str(-signal.SIGTERM), str(err.exception))
            self.assertEqual(cleaner.results.completed_reports, [])

    def test_dead_scan_worker_does_not_block_the_others(self):
        def scan(filename, result):
            if filename.endswith('davinci'):
                # pylint: disable=protected-access
                os._exit(3)
            # more than a pipe holds, so sending it blocks until it is read
            result.add('ip_map', 'garbage' * 100000, (filename, 1, 0))
            time.sleep(1)

        with tempfile.TemporaryDirectory() as workdir:
            target = self._target(workdir)
            _write_tree(target, {'davinci': 'virus\n'})
            cleaner, _ = self._cleaner(workdir, jobs=2, quiet=True)
            archive = self._archive(cleaner, target)
            self.addCleanup(cleaner.stop_workers)
            _stop_after(self, 30, 'the pool is waiting on a blocked worker')
            # the larger file is taken first, and its worker is still busy
            # when the other takes the file it dies on
            with mock.patch.object(FileEngine, 'scan_arc_file',
                                   side_effect=scan):
                with self.assertRaises(CleanerFatalError) as err:
                    cleaner.clean_archives([archive], 1)
            self.assertIn('1 of 2 workers failed', str(err.exception))

    def test_worker_that_cannot_start_fails_the_archive(self):
        with tempfile.TemporaryDirectory() as workdir:
            target = self._target(workdir)
            # a second file, for a second worker
            _write_tree(target, {'davinci': 'virus\n'})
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
                    cleaner.clean_archives([archive], 1)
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
                self.assertNotIn('10.13.37.1', _content(cleaner.opts.map_file))

    def _cancel_during(self, cleaner, workers, signum=signal.SIGINT):
        """Run obfuscate_report_paths() with clean_archives() interrupted
        while ``workers`` run, as a SIGINT, or with ``signum`` a SIGTERM,
        to the cleaner's process alone would. Returns the mocked os._exit
        and the captured UI log.
        """
        def interrupted(_archives, _at_once, _scan=None):
            cleaner.children.processes = workers
            if signum in (signal.SIGTERM, signal.SIGHUP):
                raise CleanerTerminated(signal.Signals(signum).name)
            raise KeyboardInterrupt

        cleaner.report_paths = [mock.Mock(archive_path='sosreport-zerocool')]
        cleaner.nested_archive = None
        # the workers were forked before os._exit is patched
        with mock.patch.object(cleaner, 'clean_archives',
                               side_effect=interrupted), \
                mock.patch('sos.cleaner.os._exit',
                           side_effect=SystemExit) as _exit, \
                self.assertLogs('sos_ui', level='ERROR') as logs:
            with self.assertRaises(SystemExit):
                cleaner.obfuscate_report_paths()
        return _exit, logs

    def test_a_cancel_undoes_what_collect_made_on_the_cluster(self):
        for signum, status in ((signal.SIGINT, 130),
                               (signal.SIGTERM, EXIT_TERMINATED)):
            for fails in (False, True):
                with self.subTest(signum=signum, fails=fails), \
                        tempfile.TemporaryDirectory() as workdir:
                    cleaner, _ = self._cleaner(workdir, quiet=True)
                    cleaner.on_cancel = mock.Mock(side_effect=OSError(
                        errno.ETIMEDOUT, 'oc delete project timed out')
                        if fails else None)
                    # beneath what the cancel says as errors
                    with mock.patch.object(cleaner.ui_log, 'info') as info, \
                            mock.patch.object(cleaner.ui_log,
                                              'warning') as warning:
                        _exit, _ = self._cancel_during(cleaner, [], signum)
                    cleaner.on_cancel.assert_called_once_with()
                    _exit.assert_called_once_with(status)
                    self.assertIn('Removing what sos collect made',
                                  str(info.call_args_list))
                    self.assertEqual(
                        'could not all be removed' in
                        str(warning.call_args_list), fails)

    def test_cancel_stops_workers_and_keeps_the_tmpdir(self):
        for signum, status, said in (
                (signal.SIGINT, 130, ''),
                (signal.SIGTERM, EXIT_TERMINATED, 'Exiting on SIGTERM'),
                (signal.SIGHUP, EXIT_TERMINATED, 'Exiting on SIGHUP')):
            with self.subTest(signum=signum), \
                    tempfile.TemporaryDirectory() as workdir:
                cleaner, _ = self._cleaner(workdir, quiet=True)
                workers = [multiprocessing.Process(target=time.sleep,
                                                   args=(60,))
                           for _ in range(2)]
                for proc in workers:
                    proc.start()
                    # never signals a worker it has already reaped
                    self.addCleanup(proc.kill)
                _exit, logs = self._cancel_during(cleaner, workers, signum)
                _exit.assert_called_once_with(status)
                self.assertEqual([p.is_alive() for p in workers],
                                 [False, False])
                self.assertTrue(os.path.isdir(cleaner.tmpdir))
                self.assertIn(said, logs.output[-1])
                self.assertIn(f"temporary directory {cleaner.tmpdir} was "
                              "left in place", logs.output[-1])

    def test_a_cancel_restores_with_signals_ignored(self):
        # another one would stop the restore, and the messages, part way
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, quiet=True)
            order = []
            with mock.patch('sos.cleaner.signal.signal',
                            side_effect=lambda signum, _: order.append(
                                signum)), \
                    mock.patch.object(cleaner, 'restore_targets',
                                      side_effect=lambda: order.append(
                                          'restore')):
                self._cancel_during(cleaner, [])
            self.assertEqual(order, [signal.SIGINT, signal.SIGTERM,
                                     signal.SIGHUP, 'restore'])

    def test_a_failed_run_restores_with_signals_held(self):
        # one sent then would stop the restore, and the messages, part way
        class HungUp(Exception):
            pass

        def hang_up(*_):
            raise HungUp()

        restored = []

        def davinci_virus():
            os.kill(os.getpid(), signal.SIGHUP)
            restored.append(True)

        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        for stop, in_place in itertools.product(
                (CleanerFatalError('disk full'), BrokenPipeError(32, 'pipe')),
                (False, True)):
            with self.subTest(stop=type(stop).__name__, in_place=in_place), \
                    tempfile.TemporaryDirectory() as workdir:
                signal.signal(signal.SIGHUP, hang_up)
                cleaner, _ = self._cleaner(workdir, quiet=True)
                cleaner.in_place = in_place
                restored.clear()
                with mock.patch.object(cleaner, '_execute',
                                       side_effect=stop), \
                        mock.patch.object(cleaner, 'restore_targets',
                                          side_effect=davinci_virus), \
                        mock.patch.object(cleaner, 'ui_error'), \
                        mock.patch.object(cleaner, 'cleanup'), \
                        mock.patch.object(cleaner, '_exit',
                                          side_effect=SystemExit):
                    with self.assertRaises(BaseException) as raised:
                        cleaner.execute()
                self.assertEqual(restored, [True])
                # report and collect take it once the restore is done; sos
                # clean ignores it as it ends, failed
                fatal = isinstance(stop, CleanerFatalError)
                self.assertIsInstance(
                    raised.exception, HungUp if in_place else
                    SystemExit if fatal else BrokenPipeError)
                self.assertIs(signal.getsignal(signal.SIGHUP),
                              hang_up if in_place else signal.SIG_IGN)
                cleaner.finalize()

    def test_a_cancel_before_any_archive_is_cleaned_is_a_cancel(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, start=False, quiet=True)
            top = join(workdir, 'sosreport-zerocool')
            _write_tree(top, {'etc/hosts': '10.20.30.40 gibson\n'})
            with tarfile.open(f'{top}.tar.xz', 'w:xz') as tar:
                tar.add(top, arcname='sosreport-zerocool')
            cleaner.set_target_path(f'{top}.tar.xz')
            # the extraction of a tarball given alone comes first
            with mock.patch.object(SoSObfuscationArchive, 'extract',
                                   side_effect=KeyboardInterrupt), \
                    mock.patch('sos.cleaner.os._exit',
                               side_effect=SystemExit) as _exit, \
                    self.assertLogs('sos_ui', level='ERROR') as logs:
                with self.assertRaises(SystemExit):
                    cleaner.execute()
            _exit.assert_called_once_with(130)
            self.assertIn(f"temporary directory {cleaner.tmpdir} was left "
                          "in place", logs.output[-1])

    def test_a_directory_target_stopped_part_way_is_given_back(self):

        for stop, status in ((CleanerFatalError('disk full'), EXIT_FAILED),
                             (KeyboardInterrupt(), 130)):
            with self.subTest(stop=type(stop).__name__), \
                    tempfile.TemporaryDirectory() as workdir:
                cleaner, _ = self._cleaner(workdir, start=False, jobs=1,
                                           quiet=True)
                # as sos clean runs, not report or collect
                cleaner.in_place = False
                target = join(workdir, 'sosreport-zerocool')
                _write_tree(target, {'etc/hosts': '10.20.30.40 gibson\n'})
                os.chmod(join(target, 'etc', 'hosts'), 0o400)
                os.makedirs(join(target, 'sos_reports'))
                with open(join(target, MANIFEST), 'w',
                          encoding='utf-8') as f:
                    json.dump({'components': {'report': {}}}, f)
                cleaner.set_target_path(target)
                # once pass two has rewritten its files where they are
                with mock.patch.object(ArchiveRun, 'rename',
                                       side_effect=stop), \
                        _leaving() as _exit, \
                        mock.patch.object(cleaner, '_exit',
                                          side_effect=SystemExit) as fail, \
                        self.assertLogs('sos_ui', level='ERROR') as logs:
                    with self.assertRaises(SystemExit):
                        cleaner.execute()
                (fail if status == EXIT_FAILED else _exit) \
                    .assert_called_once_with(status)
                self.assertEqual(stat.S_IMODE(
                    os.stat(join(target, 'etc', 'hosts')).st_mode), 0o400)
                said = logs.output[-1]
                self.assertIn(f"{target} was changed in place and is only "
                              "partly cleaned", said)
                self.assertIn(f"--map-file {cleaner.opts.map_file}", said)
                # so that, cleaned again, the values in it are values
                with open(join(target, MANIFEST), encoding='utf-8') as f:
                    self.assertIn('cleaner', json.load(f)['components'])

    def test_a_directory_target_is_given_back_after_any_error(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, start=False, jobs=1,
                                       quiet=True)
            cleaner.in_place = False
            target = join(workdir, 'sosreport-zerocool')
            _write_tree(target, {'etc/hosts': '10.20.30.40 gibson\n'})
            hosts = join(target, 'etc', 'hosts')
            os.chmod(hosts, 0o400)
            cleaner.set_target_path(target)

            modes = []

            # pylint: disable-next=unused-argument
            def gone(pipeline):
                # as a progress bar writing to a pipe whose reader is gone,
                # once the file was made writable to be cleaned; root,
                # who needs no owner bits to write, is never given them
                modes.append(stat.S_IMODE(os.stat(hosts).st_mode))
                if modes[-1] != 0o400 or os.geteuid() == 0:
                    raise BrokenPipeError(32, 'Broken pipe')

            with mock.patch.object(ArchivePipeline, '_show_progress', gone):
                with self.assertRaises(BrokenPipeError):
                    cleaner.execute()
            self.assertEqual(stat.S_IMODE(os.stat(hosts).st_mode), 0o400)

    def test_a_target_that_cannot_be_moved_out_says_where_it_is(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, start=False, jobs=1,
                                       quiet=True)
            cleaner.in_place = False
            cleaner.sos_log_file = io.StringIO('cleaned\n')
            target = join(workdir, 'sosreport-zerocool')
            _write_tree(target, {'etc/hosts': '10.20.30.40 gibson\n'})
            cleaner.set_target_path(target)
            move = sos.cleaner.move_out

            def no_space(src, dst):
                if src != target:
                    return move(src, dst)
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

            with mock.patch('sos.cleaner.move_out', no_space), \
                    mock.patch.object(cleaner, '_exit',
                                      side_effect=SystemExit) as fail, \
                    self.assertLogs('sos_ui', level='ERROR') as logs:
                with self.assertRaises(SystemExit):
                    cleaner.execute()
            fail.assert_called_once_with(EXIT_FAILED)
            # nor is the log, nor a checksum, left beside where it was to go
            self.assertEqual(
                [name for name in os.listdir(workdir)
                 if name.endswith(('.log', '.sha256'))], [])
            said = '\n'.join(logs.output)
            # the target is cleaned, and nothing says otherwise
            self.assertRegex(
                said, f"{re.escape(target)} is obfuscated where it is, but "
                      f"could not be moved to {re.escape(workdir)}/\\S+: "
                      f"\\[Errno 28\\] No space left on device")
            self.assertNotIn('not fully obfuscated', said)
            self.assertNotIn('partly cleaned', said)
            with open(join(target, 'etc', 'hosts'), encoding='utf-8') as f:
                self.assertNotIn('10.20.30.40', f.read())
            # the private map written before stays, and is named
            private = cleaner.private_map[0]
            self.assertTrue(os.path.isfile(private))
            self.assertIn(f"A mapping of obfuscated elements was left at "
                          f"{private}; keep it private", said)

    def test_a_cancel_once_a_directory_target_is_moved_names_it_there(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, start=False, jobs=1,
                                       quiet=True)
            cleaner.in_place = False
            cleaner.sos_log_file = io.StringIO('cleaned\n')
            target = join(workdir, 'sosreport-zerocool')
            _write_tree(target, {'etc/hosts': '10.20.30.40 gibson\n'})
            cleaner.set_target_path(target)
            # a Ctrl-C once the cleaned directory is where it is written
            with mock.patch('sos.cleaner.tree_size',
                            side_effect=KeyboardInterrupt), \
                    _leaving() as _exit, \
                    self.assertLogs('sos_ui', level='ERROR') as logs:
                with self.assertRaises(SystemExit):
                    cleaner.execute()
            _exit.assert_called_once_with(130)
            moved = cleaner.moved_to
            self.assertFalse(os.path.exists(target))
            self.assertTrue(os.path.isdir(moved))
            said = logs.output[-1]
            self.assertIn(f"{moved} was changed in place", said)
            self.assertNotIn(f"{target} was", said)

    @staticmethod
    def _as_sos_clean(cleaner, target):
        _as_sos_clean(cleaner, target)
        cleaner.sos_log_file = io.StringIO('cleaned\n')
        # as the cleaner sos clean makes has, which cleanup() takes
        cleaner.archive = cleaner.tempfile_util = None
        cleaner.set_target_path(target)

    def test_a_console_whose_reader_is_gone_goes_to_devnull(self):
        # as one piped to 'head': the run goes on, and its forks with it
        record = logging.makeLogRecord({'msg': 'mess with the best'})
        read_end, write_end = os.pipe()
        os.close(read_end)
        with open(write_end, 'w', encoding='utf-8') as console, \
                mock.patch.object(logging.StreamHandler,
                                  'handleError') as said:
            handler = logging.StreamHandler(console)
            quiet_when_unread(handler)
            quiet_when_unread(handler)
            handler.handle(record)
            handler.handle(record)
            self.assertTrue(os.path.samestat(os.fstat(console.fileno()),
                                             os.stat(os.devnull)))
        said.assert_not_called()
        # any other failure is said as logging says it
        closed = mock.Mock(write=mock.Mock(side_effect=ValueError('closed')))
        with mock.patch.object(logging.StreamHandler,
                               'handleError') as said:
            handler = logging.StreamHandler(closed)
            quiet_when_unread(handler)
            handler.handle(record)
        said.assert_called_once_with(record)

    def test_a_link_to_a_directory_target_cleans_the_directory(self):
        # as 'sos clean sosreport-link', a link relative to where it is
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, start=False, jobs=1,
                                       quiet=True)
            target = join(workdir, 'reports', 'sosreport-zerocool')
            _write_tree(target, {'etc/hosts': '10.20.30.40 gibson\n'})
            link = join(workdir, 'sosreport-link')
            os.symlink(join('reports', 'sosreport-zerocool'), link)
            self._as_sos_clean(cleaner, link)
            with self.assertLogs('sos_ui', level='INFO'):
                cleaner.execute()
            self.assertEqual(os.readlink(link),
                             join('reports', 'sosreport-zerocool'))
            self.assertFalse(os.path.lexists(target))
            moved = join(workdir, 'sosreport-zerocool', 'etc', 'hosts')
            self.assertNotIn('10.20.30.40', _content(moved))

    def test_a_directory_target_that_cannot_be_read_stops_at_once(self):
        if os.geteuid() == 0:
            # root reads it all the same
            return
        # one that cannot be listed, and one whose files cannot be opened
        for mode in (0o300, 0o600):
            with self.subTest(mode=oct(mode)), \
                    tempfile.TemporaryDirectory() as workdir:
                cleaner, _ = self._cleaner(workdir, start=False, jobs=1,
                                           quiet=True)
                target = join(workdir, 'sosreport-zerocool')
                _write_tree(target, {'sos_logs/sos.log': 'quiet\n'})
                self._as_sos_clean(cleaner, target)
                os.chmod(target, mode)
                try:
                    with mock.patch.object(cleaner, '_exit',
                                           side_effect=SystemExit) as fail, \
                            self.assertLogs('sos_ui', level='ERROR') as logs:
                        with self.assertRaises(SystemExit):
                            cleaner.execute()
                finally:
                    os.chmod(target, 0o700)
                fail.assert_called_once_with(1, None)
                self.assertEqual(logs.output, [
                    "ERROR:sos_ui:Invalid target: permission denied reading "
                    f"directory {target}"])
                self.assertEqual(_content(join(target, 'sos_logs/sos.log')),
                                 'quiet\n')

    def test_a_checksum_or_log_that_cannot_be_written_stops_the_run(self):
        write = sos.cleaner.write_whole
        for beside, what in (('.sha256', 'the checksum of the obfuscated '
                                         'archive'),
                             ('-obfuscation.log', 'the log of the run')):
            with self.subTest(beside=beside), \
                    tempfile.TemporaryDirectory() as workdir:
                cleaner, _ = self._cleaner(workdir, start=False, jobs=1,
                                           quiet=True)
                source = join(workdir, 'src', 'sosreport-zerocool')
                _write_tree(source, {'etc/hosts': '10.20.30.40 gibson\n'})
                target = join(workdir, 'sosreport-zerocool.tar.xz')
                with tarfile.open(target, 'w:xz') as tar:
                    tar.add(source, arcname='sosreport-zerocool')
                shutil.rmtree(join(workdir, 'src'))
                self._as_sos_clean(cleaner, target)

                def full(path, data, beside=beside):
                    if path.endswith(beside):
                        raise OSError(errno.ENOSPC,
                                      os.strerror(errno.ENOSPC))
                    return write(path, data)

                with mock.patch('sos.cleaner.write_whole', full), \
                        mock.patch.object(cleaner, '_exit',
                                          side_effect=SystemExit) as fail, \
                        self.assertLogs('sos_ui', level='ERROR') as logs:
                    with self.assertRaises(SystemExit):
                        cleaner.execute()
                fail.assert_called_once_with(EXIT_FAILED)
                self.assertRegex(
                    '\n'.join(logs.output),
                    f"{what} could not be written to {re.escape(workdir)}/"
                    f"\\S+{beside}: \\[Errno 28\\] No space left on device")
                # nor the obfuscated archive, where nothing names it
                left = sorted(os.path.relpath(join(top, name), workdir)
                              for top, _, files in os.walk(workdir)
                              for name in files
                              if not name.endswith('-private_map'))
                self.assertEqual(left, ['cleaner/mapping',
                                        'cleaner/mapping.lock',
                                        'sosreport-zerocool.tar.xz'])

    def test_a_directory_whose_log_cannot_be_written_is_said_cleaned(self):
        write = sos.cleaner.write_whole
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, start=False, jobs=1,
                                       quiet=True)
            target = join(workdir, 'sosreport-zerocool')
            _write_tree(target, {'etc/hosts': '10.20.30.40 gibson\n'})
            self._as_sos_clean(cleaner, target)

            def full(path, data):
                if path.endswith('-obfuscation.log'):
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                return write(path, data)

            with mock.patch('sos.cleaner.write_whole', full), \
                    mock.patch.object(cleaner, '_exit',
                                      side_effect=SystemExit) as fail, \
                    self.assertLogs('sos_ui', level='ERROR') as logs:
                with self.assertRaises(SystemExit):
                    cleaner.execute()
            fail.assert_called_once_with(EXIT_FAILED)
            said = '\n'.join(logs.output)
            self.assertRegex(
                said, f"{re.escape(target)} is obfuscated where it is, but "
                      f"the log of the run could not be written to "
                      f"{re.escape(workdir)}/\\S+-obfuscation\\.log: "
                      f"\\[Errno 28\\] No space left on device")
            self.assertNotIn('not fully obfuscated', said)
            with open(join(target, 'etc', 'hosts'), encoding='utf-8') as f:
                self.assertNotIn('10.20.30.40', f.read())

    def test_a_private_map_that_cannot_be_written_is_said(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, start=False, jobs=1,
                                       quiet=True)
            target = join(workdir, 'sosreport-zerocool')
            _write_tree(target, {'etc/hosts': '10.20.30.40 gibson\n'})
            self._as_sos_clean(cleaner, target)
            denied = OSError(errno.EACCES, os.strerror(errno.EACCES))
            with mock.patch.object(cleaner, 'write_map_to_file',
                                   side_effect=denied), \
                    mock.patch.object(cleaner, 'write_cleaner_log'), \
                    self.assertLogs('sos_ui', level='INFO') as logs:
                cleaner.execute()
            said = '\n'.join(logs.output)
            self.assertIn('WARNING: No mapping of obfuscated elements was '
                          'written: [Errno 13] Permission denied', said)
            self.assertNotIn('A mapping of obfuscated elements', said)
            self.assertIn('The obfuscated archive is available at', said)

    @staticmethod
    @contextlib.contextmanager
    def _sos_log_in(path):
        """The sos log written to ``path`` at debug level, as a run writes
        it: by the workers forked meanwhile too"""
        soslog = logging.getLogger('sos')
        handler = logging.FileHandler(path, encoding='utf-8')
        was = (soslog.level, soslog.propagate)
        soslog.addHandler(handler)
        soslog.setLevel(logging.DEBUG)
        soslog.propagate = False
        try:
            yield
        finally:
            soslog.removeHandler(handler)
            handler.close()
            soslog.level, soslog.propagate = was

    def test_no_log_line_names_where_the_run_works(self):
        # the log ships, and in report and collect so does the console's:
        # files are named by their paths in the report, and the mapping
        # file, its backup and the scratch directory by their base names
        files = {
            'etc/hosts': '10.20.30.40 gibson.example.com\n',
            'var/log/big.log': '10.20.30.40 gibson.example.com\n' * 4096,
            'etc/pki/tls/certs/site.pem': _ArchiveFixture.CERT,
            'var/log/denied.log': '10.20.30.40\n',
            'var/log/remote/gibson.example.com/messages': 'x\n',
        }
        real_open = open

        def denying(file, *args, **kwargs):
            if str(file).endswith('denied.log'):
                raise PermissionError(errno.EACCES,
                                      os.strerror(errno.EACCES), file)
            return real_open(file, *args, **kwargs)

        def openssl(cmd, **_):
            # openssl names the file it cannot read by its path
            return {'status': 1, 'output': f"Could not read certificates "
                                           f"from {cmd.rsplit(' ', 1)[-1]}"}

        logdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, logdir)
        for in_place in (False, True):
            sos_log = join(logdir, f"sos-{in_place}.log")
            with self.subTest(in_place=in_place), \
                    tempfile.TemporaryDirectory() as workdir:
                cleaner, parsers = self._cleaner(workdir, start=False,
                                                 jobs=2, quiet=True)
                parsers['hostname_map'].mapping.add('gibson.example.com')
                target = join(workdir, 'sosreport-zerocool')
                _write_tree(target, files)
                os.symlink('gibson.example.com/messages',
                           join(target, 'var/log/remote/gibson.example.com'
                                        '.log'))
                if in_place:
                    cleaner.set_target_path(target)
                else:
                    self._as_sos_clean(cleaner, target)
                linking = OSError(errno.EPERM, os.strerror(errno.EPERM),
                                  join(target, 'here'), join(target, 'there'))
                with mock.patch('builtins.open', denying), \
                        mock.patch('os.symlink', side_effect=linking), \
                        mock.patch('sos.cleaner.engine.sos_get_command_output',
                                   openssl), \
                        mock.patch('sos.cleaner.is_executable',
                                   return_value=True), \
                        mock.patch('sos.cleaner.engine.SPLIT_SIZE', 16384), \
                        mock.patch('sos.cleaner.engine.collect.SPLIT_SIZE',
                                   16384), \
                        mock.patch.object(cleaner, '_exit',
                                          side_effect=SystemExit), \
                        self._sos_log_in(sos_log), \
                        self.assertLogs('sos_ui', level='INFO') as console:
                    with contextlib.suppress(SystemExit):
                        cleaner.execute()
                    # a mapping file of format 1 is backed up
                    write_whole(cleaner.opts.map_file, '{}')
                    cleaner.load_map_file()
                said = _content(sos_log)
                shipped = said.splitlines()
                if in_place:
                    shipped += console.output
                for line in shipped:
                    self.assertNotIn(workdir, line)
                for line in ("'var/log/denied.log' could not be scanned and "
                             "is to be removed: [Errno 13] Permission denied",
                             "could not convert it to text: Could not read "
                             "certificates from etc/pki/tls/certs/site.pem",
                             "obfuscating part 2 of 2 of var/log/big.log",
                             "could not rename symlink 'var/log/remote/"
                             "gibson.example.com.log': [Errno 1] Operation "
                             "not permitted",
                             "Mapping file mapping predates mapping format "
                             "2 and cannot be loaded. It was backed up to "
                             "mapping."):
                    self.assertIn(line, said)
                if not in_place:
                    # the console of sos clean names the mapping file
                    self.assertIn(cleaner.opts.map_file,
                                  '\n'.join(console.output))

    def test_a_target_stopped_before_its_parts_are_joined_keeps_none(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, start=False, jobs=2,
                                       quiet=True)
            cleaner.in_place = False
            target = join(workdir, 'sosreport-zerocool')
            os.makedirs(join(target, 'var', 'log'))
            with open(join(target, 'var', 'log', 'messages'), 'wb') as f:
                f.write(_big_log(1200))
            cleaner.set_target_path(target)
            cut = []
            plan_work = FileEngine.plan_work

            def planned(engine, *args):
                work = plan_work(engine, *args)
                cut.extend(isinstance(item[0], FilePart) for item in work)
                return work

            # every part is written; the parent stops before it puts them
            # together
            with mock.patch('sos.cleaner.engine.SPLIT_SIZE', 2048), \
                    mock.patch.object(FileEngine, 'plan_work', planned), \
                    mock.patch.object(
                        ArchiveRun, 'rename',
                        side_effect=CleanerFatalError('disk full')), \
                    mock.patch.object(cleaner, '_exit',
                                      side_effect=SystemExit), \
                    self.assertLogs('sos_ui', level='ERROR'):
                with self.assertRaises(SystemExit):
                    cleaner.execute()
            self.assertIn(True, cut)
            self.assertEqual([name for _, _, names in os.walk(target)
                              for name in names
                              if name.startswith(TEMP_PREFIX)], [])

    def test_sighup_is_a_cancel_unless_the_run_ignores_it(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, quiet=True)
            self.addCleanup(signal.signal, signal.SIGHUP,
                            signal.getsignal(signal.SIGHUP))
            signal.signal(signal.SIGHUP, signal.SIG_DFL)
            # as a SIGTERM is one, in each only while it cleans
            for signum in (signal.SIGTERM, signal.SIGHUP):
                before = signal.getsignal(signum)
                with self.subTest(signum=signum):
                    with self.assertRaises(CleanerTerminated) as raised:
                        with cleaner.sigterm_cancels():
                            os.kill(os.getpid(), signum)
                            # the handler raises before the next line runs
                            time.sleep(5)
                    self.assertEqual(raised.exception.signal_name,
                                     signal.Signals(signum).name)
                    self.assertIs(signal.getsignal(signum), before)
            # as nohup starts a run
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            with cleaner.sigterm_cancels():
                self.assertIs(signal.getsignal(signal.SIGHUP),
                              signal.SIG_IGN)
                os.kill(os.getpid(), signal.SIGHUP)
            self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            cleaner.finalize()

    def test_sigterm_outside_the_passes_exits_as_canceled(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, quiet=True)
            with mock.patch.object(cleaner, '_execute',
                                   side_effect=CleanerTerminated), \
                    mock.patch('sos.cleaner.os._exit',
                               side_effect=SystemExit) as _exit, \
                    self.assertLogs('sos_ui', level='ERROR'):
                with self.assertRaises(SystemExit):
                    cleaner.execute()
            _exit.assert_called_once_with(EXIT_TERMINATED)
            # as does one before it cleans
            with mock.patch.object(cleaner, '_exit') as left:
                cleaner.get_exit_handler()(signal.SIGTERM, None)
            left.assert_called_once_with(EXIT_TERMINATED)

    def test_sigterm_at_the_prompt_exits_terminated(self):
        # the prompt's Ctrl-C arm must not take it for a cancel
        cleaner = mock.Mock()
        cleaner.opts.batch = False
        for raised, status in ((CleanerTerminated, EXIT_TERMINATED),
                               (KeyboardInterrupt, 130)):
            cleaner.reset_mock()
            with mock.patch('builtins.input', side_effect=raised):
                SoSCleaner.print_disclaimer(cleaner)
            # with the temporary directory, which holds nothing yet
            cleaner.exit_before_cleaning.assert_called_once_with(status)

    def test_cancel_kills_a_worker_that_ignores_sigterm(self):
        with tempfile.TemporaryDirectory() as workdir:
            cleaner, _ = self._cleaner(workdir, quiet=True)
            ready = multiprocessing.Event()
            stubborn = multiprocessing.Process(target=_stubborn_worker,
                                               args=(ready,))
            stubborn.start()
            self.addCleanup(stubborn.kill)
            self.assertTrue(ready.wait(30))
            with mock.patch('sos.cleaner.engine.workers.STOP_TIMEOUT', 0.5):
                self._cancel_during(cleaner, [stubborn])
            self.assertEqual(stubborn.exitcode, -signal.SIGKILL)


# sos clean as bin/sos runs it from a shell, with a short wait for the
# mapping file's lock, that says at once that it waits; the tests of a run
# in this process leave SIGINT ignored, as a run does, which a child keeps
_SOS_CLEAN = """
import os, signal, sys
signal.signal(signal.SIGINT, signal.default_int_handler)
from sos.cleaner import mapfile
mapfile.LOCK_TIMEOUT = float(sys.argv[1])
mapfile.LOCK_NOTICE = 0
from sos import SoS
SoS(['clean'] + sys.argv[2:]).execute()
os._exit(0)
"""


class StartupTests(unittest.TestCase):
    """A run of sos clean that stops before it cleans anything changes no
    mapping file and leaves no temporary directory, and one that waits
    for the mapping file's lock is told so and can be stopped."""

    LEGACY = json.dumps({'hostname_map': {'plague.ellingson.net': 'h0'}})

    def _fixture(self):
        workdir = _workdir(self)
        os.mkdir(join(workdir, 'tmp'))
        os.mkdir(join(workdir, 'maps'))
        map_file = join(workdir, 'maps', 'mapping')
        with open(map_file, 'w', encoding='utf-8') as mf:
            mf.write(self.LEGACY)
        target = join(workdir, 'target')
        _write_tree(target, {'etc/hosts': '10.0.0.3 zerocool.example.com\n'})
        return workdir, target, map_file

    @staticmethod
    def _sos_clean(workdir, target, map_file, lock_timeout=60):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1',
                   PYTHONUNBUFFERED='1',
                   PYTHONPATH=os.pathsep.join(os.path.abspath(p)
                                              for p in sys.path))
        return subprocess.Popen(
            [sys.executable, '-c', _SOS_CLEAN, str(lock_timeout), target,
             '--batch', '--tmp-dir', join(workdir, 'tmp'), '--map-file',
             map_file], cwd=workdir, env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def _left_alone(self, workdir, map_file):
        self.assertEqual(os.listdir(join(workdir, 'tmp')), [])
        self.assertLessEqual(set(os.listdir(join(workdir, 'maps'))),
                             {'mapping', 'mapping.lock'})
        self.assertEqual(_content(map_file), self.LEGACY)

    def _hold_lock(self, map_file):
        fd = os.open(f"{map_file}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)

    def test_a_lock_held_too_long_ends_the_run_before_any_change(self):
        workdir, target, map_file = self._fixture()
        self._hold_lock(map_file)
        proc = self._sos_clean(workdir, target, map_file, lock_timeout=1)
        out, _ = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, EXIT_FAILED, out)
        self.assertIn('timed out after 1.0 seconds', out)
        self.assertIn('Nothing was changed', out)
        self.assertNotIn('not fully obfuscated', out)
        self.assertNotIn('Traceback', out)
        self._left_alone(workdir, map_file)
        self.assertEqual(_content(join(target, 'etc/hosts')),
                         '10.0.0.3 zerocool.example.com\n')

    def test_a_run_waiting_for_the_lock_can_be_canceled(self):
        workdir, target, map_file = self._fixture()
        self._hold_lock(map_file)
        proc = self._sos_clean(workdir, target, map_file)
        said = []
        for line in proc.stdout:
            said.append(line)
            if 'Waiting for' in line:
                proc.send_signal(signal.SIGINT)
                break
        out, _ = proc.communicate(timeout=120)
        out = ''.join(said) + out
        self.assertEqual(proc.returncode, 130, out)
        self.assertIn('Exiting on user cancel', out)
        self.assertNotIn('Traceback', out)
        self._left_alone(workdir, map_file)

    def test_a_target_not_there_leaves_the_mapping_file_alone(self):
        workdir, _, map_file = self._fixture()
        proc = self._sos_clean(workdir, join(workdir, 'phreak'), map_file)
        out, _ = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn('no such file or directory', out)
        self.assertNotIn('format1', out)
        self.assertEqual(os.listdir(join(workdir, 'maps')), ['mapping'])
        self._left_alone(workdir, map_file)

    def test_a_map_file_that_can_be_none_stops_the_run_first(self):
        workdir, target, _ = self._fixture()
        proc = self._sos_clean(workdir, target, os.devnull)
        out, _ = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn('is not a regular file', out)
        self.assertNotIn('This command will attempt', out)
        self.assertEqual(os.listdir(join(workdir, 'tmp')), [])

    def test_a_collect_of_unreadable_nodes_leaves_nothing_extracted(self):
        workdir, _, map_file = self._fixture()
        outer = join(workdir, 'sos-collector-cereal')
        _write_tree(outer, {'sos_logs/sos.log': 'collected\n',
                            'sosreport-acidburn.tar.xz': '',
                            'sosreport-zerocool.tar.xz': ''})
        _pack(outer, f"{outer}.tar.xz")
        proc = self._sos_clean(workdir, f"{outer}.tar.xz", map_file)
        out, _ = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn('No valid archives', out)
        self.assertEqual(os.listdir(join(workdir, 'maps')), ['mapping'])
        self._left_alone(workdir, map_file)


class MoveOutTests(unittest.TestCase):
    """What a run writes is moved to where it is written in one step, to
    another filesystem too: renamed where it can be, else copied under a
    temporary name and renamed into place once whole."""

    def setUp(self):
        self.workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.workdir, ignore_errors=True)
        self.out = join(self.workdir, 'out')
        os.makedirs(self.out)

    def _tree(self):
        tree = join(self.workdir, 'sosreport-zerocool')
        _write_tree(tree, {'run/systemd/sessions/1': 'UID=1000\n'})
        os.chmod(join(tree, 'run', 'systemd', 'sessions', '1'), 0o640)
        os.mkfifo(join(tree, 'run', 'systemd', 'sessions', '1.ref'))
        os.symlink('sessions/1', join(tree, 'run', 'systemd', 'last'))
        return tree

    @staticmethod
    def _across(fail=None):
        """os.rename and os.replace as across filesystems for what is not
        under a temporary name, and ``fail`` raised copying a file named
        so."""
        rename, replace, copy2 = os.rename, os.replace, shutil.copy2

        def moved(real):
            def move(src, dst):
                if '.sos-clean-' not in str(src):
                    raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
                return real(src, dst)
            return move

        def copy(src, dst, **kwargs):
            if fail and os.path.basename(src) == fail:
                with open(dst, 'w', encoding='utf-8') as part:
                    part.write('part')
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            return copy2(src, dst, **kwargs)
        return (mock.patch('sos.cleaner.os.rename', moved(rename)),
                mock.patch('sos.cleaner.os.replace', moved(replace)),
                mock.patch('sos.cleaner.shutil.copy2', copy))

    def test_a_directory_on_one_filesystem_is_renamed(self):
        tree = self._tree()
        inode = os.stat(tree).st_ino
        dest = join(self.out, 'sosreport-host0')
        self.assertIsNone(move_out(tree, dest))
        self.assertEqual(os.stat(dest).st_ino, inode)
        self.assertFalse(os.path.lexists(tree))

    def test_a_directory_with_a_fifo_moves_to_another_filesystem(self):
        tree = self._tree()
        dest = join(self.out, 'sosreport-host0')
        patches = self._across()
        with patches[0], patches[1], patches[2]:
            self.assertIsNone(move_out(tree, dest))
        self.assertFalse(os.path.lexists(tree))
        sessions = join(dest, 'run', 'systemd', 'sessions')
        self.assertTrue(stat.S_ISFIFO(os.lstat(join(sessions,
                                                    '1.ref')).st_mode))
        self.assertEqual(os.readlink(join(dest, 'run', 'systemd', 'last')),
                         'sessions/1')
        self.assertEqual(stat.S_IMODE(os.stat(join(sessions, '1')).st_mode),
                         0o640)
        self.assertEqual(os.listdir(self.out), ['sosreport-host0'])

    def test_a_directory_that_cannot_be_copied_leaves_nothing(self):
        tree = self._tree()
        dest = join(self.out, 'sosreport-host0')
        patches = self._across(fail='1')
        with patches[0], patches[1], patches[2]:
            with self.assertRaises(OSError):
                move_out(tree, dest)
        self.assertEqual(os.listdir(self.out), [])
        self.assertTrue(os.path.isfile(join(tree, 'run', 'systemd',
                                            'sessions', '1')))

    def test_a_file_is_renamed_or_copied_whole(self):
        for across in (False, True):
            with self.subTest(across=across):
                cleaned = join(self.workdir, 'host0-obfuscated.tar.xz')
                with open(cleaned, 'wb') as f:
                    f.write(b'x' * 4096)
                dest = join(self.out, 'host0-obfuscated.tar.xz')
                patches = self._across() if across else ()
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    put_in_place(cleaned, dest)
                self.assertFalse(os.path.lexists(cleaned))
                self.assertEqual(os.path.getsize(dest), 4096)
                os.remove(dest)

    def test_a_file_that_cannot_be_copied_leaves_no_part(self):
        cleaned = join(self.workdir, 'host0-obfuscated.tar.xz')
        with open(cleaned, 'wb') as f:
            f.write(b'x' * 4096)
        dest = join(self.out, 'host0-obfuscated.tar.xz')
        patches = self._across(fail='host0-obfuscated.tar.xz')
        with patches[0], patches[1], patches[2]:
            with self.assertRaises(OSError):
                put_in_place(cleaned, dest)
        self.assertEqual(os.listdir(self.out), [])
        self.assertTrue(os.path.isfile(cleaned))

    def test_a_file_is_written_whole_or_not_at_all(self):
        dest = join(self.out, 'host0-obfuscated.tar.xz.sha256')
        write_whole(dest, 'abc\n')
        self.assertEqual(_content(dest), 'abc\n')
        # fails once the file is open, as a full disk does
        with self.assertRaises(UnicodeEncodeError):
            write_whole(dest, 'abc\udcff\n')
        self.assertEqual(os.listdir(self.out), [])
        if os.geteuid() != 0:
            write_whole(dest, b'abc\n')
            os.chmod(dest, 0o400)
            with self.assertRaises(PermissionError):
                write_whole(dest, 'def\n')
            with open(dest, 'rb') as f:
                self.assertEqual(f.read(), b'abc\n')

    def test_a_tree_is_as_big_as_its_files(self):
        tree = self._tree()
        self.assertEqual(tree_size(tree), len('UID=1000\n'))


class CountTests(unittest.TestCase):
    """A message that counts gives a count of one in the singular"""

    def test_the_summary_of_a_run(self):
        for count, left_out, kept in (
                (1, "1 of 1 report could not be obfuscated and was left out",
                 "1 directory or symlink could not be renamed and keeps a "
                 "name that was to be obfuscated. It is listed"),
                (2, "2 of 3 reports could not be obfuscated and were left "
                    "out",
                 "2 directories or symlinks could not be renamed and keep "
                 "names that were to be obfuscated. They are listed")):
            with self.subTest(count=count):
                cleaner = mock.Mock(
                    left_out=[f"sosreport-{n}.tar.xz" for n in range(count)],
                    report_paths=['node'] * (2 * count - 1),
                    unreadable_nodes=[], unscanned=[], unallocated={},
                    results=RunResults())
                cleaner.results.unrenamed = count
                said = SoSCleaner.incomplete_msg(cleaner)
                self.assertIn(left_out, said)
                self.assertIn(kept, said)

    def test_the_reports_a_run_obfuscated(self):
        for count, reports in ((1, '1 report'), (2, '2 reports')):
            for incomplete, said in (
                    (False, f"\nSuccessfully obfuscated {reports}\n"),
                    (True, f"\nObfuscated {reports}; the obfuscation is "
                           f"INCOMPLETE")):
                with self.subTest(count=count, incomplete=incomplete):
                    cleaner = mock.Mock(incomplete=incomplete)
                    results = RunResults()
                    results.completed_reports = ['sosreport-joey'] * count
                    SoSCleaner.say_obfuscated(cleaner, results)
                    self.assertEqual(
                        cleaner.ui_log.info.call_args_list[0].args[0], said)

    def test_the_reports_a_run_found(self):
        class Said(Exception):
            """Stops the run once the count is said"""

        for count, reports in ((1, '1 total report'), (2, '2 total reports')):
            for dry, doing in ((False, 'obfuscate'), (True, 'scan')):
                with self.subTest(count=count, dry=dry):
                    cleaner = mock.Mock(
                        overlap=False, dry_run=dry,
                        report_paths=['sosreport-joey'] * count)
                    # as sos.conf may give it, past argparse
                    cleaner.opts.jobs = 0
                    cleaner.context.options = RunOptions(jobs=0)
                    cleaner.ui_log.info.side_effect = Said
                    with self.assertRaises(Said):
                        SoSCleaner.obfuscate_report_paths(cleaner)
                    said = cleaner.ui_log.info.call_args.args[0]
                    self.assertEqual(
                        said, f"Found {reports} to {doing}, processing up "
                              f"to\n1 file concurrently within one "
                              f"archive.\n")
                    self.assertLess(max(map(len, said.splitlines())), 80)

    def test_a_count_of_jobs_that_is_no_number_is_said_so(self):
        for value, why in (('abc', "'abc' is not a whole number"),
                           ('0', 'at least one worker')):
            with self.subTest(value=value), \
                    self.assertRaises(argparse.ArgumentTypeError) as err:
                sos.cleaner._job_count(value)
            self.assertIn(why, str(err.exception))

    def test_what_a_directory_target_is_given_back(self):
        for count, paths, copies in ((1, '1 path in', '1 cleaned copy'),
                                     (2, '2 paths in', '2 cleaned copies')):
            with self.subTest(count=count):
                archive = mock.Mock(read_only=False, is_tarfile=False,
                                    archive_name='sosreport-zerocool')
                archive.ledger.restore.return_value = count
                archive.engine.remove_temps.return_value = count
                cleaner = mock.Mock(in_place=True, main_archive=archive,
                                    nested_archive=None, report_paths=[])
                SoSCleaner.restore_targets(cleaner)
                cleaner.log_debug.assert_called_once_with(
                    f"Removed {copies} left in sosreport-zerocool")
                SoSCleaner.restore_tree(cleaner, archive)
                one = count == 1
                cleaner.ui_log.warning.assert_called_once_with(
                    f"WARNING: {paths} sosreport-zerocool could not be given "
                    f"back the mode, owner or times "
                    f"{'it' if one else 'they'} came with")

    def test_the_stale_copies_a_target_held(self):
        for count, copies in ((1, '1 cleaned copy'), (2, '2 cleaned copies')):
            with self.subTest(count=count), \
                    tempfile.TemporaryDirectory() as workdir:
                target = join(workdir, 'sosreport-zerocool')
                _write_tree(target, {
                    f"var/log/.sos-clean-{n}-k3_x9zqa": 'x\n'
                    for n in range(count)})
                archive = DataDirArchive(target, workdir, False, 'obfuscate')
                archive.extracted_path = target
                with self.assertLogs('sos', level='INFO') as logs:
                    archive.remove_stale_copies()
                self.assertIn(f"Removed {copies} that an earlier run was "
                              f"stopped before it removed", logs.output[0])

    def test_what_an_archive_lost(self):
        for count, files, kept in (
                (1, '1 file could not be obfuscated and was removed',
                 '1 directory or symlink could not be renamed and keeps a '
                 'name'),
                (2, '2 files could not be obfuscated and were removed',
                 '2 directories or symlinks could not be renamed and keep '
                 'names')):
            with self.subTest(count=count):
                context = mock.Mock()
                archive = mock.Mock(ui_name='sosreport-joey')
                archive.engine.failed_files = []
                RunContext.report_failed_files(
                    context, archive, failed=[f"f{n}" for n in range(count)])
                self.assertIn(f"WARNING: sosreport-joey: {files}: ",
                              context.ui_log.warning.call_args.args[0])
                run = mock.Mock()
                run.archive.ui_name = 'sosreport-joey'
                ArchiveRun.report_unrenamed(run, ['d'] * count)
                self.assertIn(f"WARNING: sosreport-joey: {kept}",
                              run.context.ui_log.warning.call_args.args[0])

    def test_the_short_names_left_as_written(self):
        for names, said in (
                ({'db1'}, '1 host or user name of three characters or '
                          'fewer is left as written wherever it stands '
                          'alone'),
                ({'db1', 'db2'}, '2 host or user names of three characters '
                                 'or fewer are left as written wherever '
                                 'they stand alone')):
            with self.subTest(names=names):
                context = mock.Mock(parsers=[], results=RunResults())
                context.results.short_names.update(names)
                context.options.quiet = True
                RunContext.warn_of_short_names(context)
                self.assertIn(said, context.ui_log.warning.call_args.args[0])

    def test_the_short_names_are_said_once_every_archive_is_scanned(self):
        # by the last archive's round, which the collect's scan has done
        # for one of its reports
        pipeline = ArchivePipeline.__new__(ArchivePipeline)
        first, second, node = (mock.Mock(found=None, stage=ArchiveRun.SCANNED)
                               for _ in range(3))
        node.found = {}
        for run in (first, second):
            run.allocate.return_value = False
        pipeline.runs = [first, node, second]
        ArchivePipeline._allocate(pipeline, first)
        ArchivePipeline._allocate(pipeline, second)
        first.allocate.assert_called_once_with(False)
        second.allocate.assert_called_once_with(True)

    def test_the_workers_of_a_broken_pool(self):
        for count, workers, codes in ((1, '1 worker', 'exit code [3]'),
                                      (2, '2 workers', 'exit codes [3, 3]')):
            with self.subTest(count=count):
                pool = mock.Mock(failed=[3] * count, errors=[],
                                 processes=[None] * count)
                pool.archive.archive_name = 'sosreport-zerocool'
                self.assertEqual(
                    WorkerPool.why_broken(pool),
                    f"{count} of {workers} failed on sosreport-zerocool "
                    f"({codes})")
                pool.failed, pool.unheard = [], count
                self.assertEqual(
                    WorkerPool.why_broken(pool),
                    f"{count} of {workers} stopped before finishing "
                    f"sosreport-zerocool")
