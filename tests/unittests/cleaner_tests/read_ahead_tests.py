# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import os
import shutil
import tarfile
import tempfile
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.engine.harvest import Harvest, harvest_file
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.engine.prep import Prepping
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _in_place_cleaner,
                                                         _write_tree)


class ReadAheadParserTests(_ArchiveFixture, unittest.TestCase):
    """The read-ahead reads for every parser that says it reads ahead, and
    keeps what each finds apart."""

    def test_every_parser_that_reads_ahead_is_read_for(self):
        files = {'var/log/messages': 'ping 10.73.1.5 gibson.example.com\n',
                 'var/log/plague-10.73.1.9.log': 'nothing here\n'}
        workdir, root = self._fixture(files)
        hosts, addresses = SoSHostnameParser({}), SoSIPParser({})
        archive = DataDirArchive(root, workdir, False, 'obfuscate')
        archive.set_parsers([hosts, addresses])
        archive.extracted_path = root
        harvest = Harvest('sosreport-fixture')
        for name in files:
            harvest_file(archive, [hosts, addresses], join(root, name),
                         harvest)
        self.assertEqual(harvest.names, {
            'hostname_map': {'gibson.example.com': 'var/log/messages'},
            'ip_map': {'10.73.1.5': 'var/log/messages'}})
        self.assertEqual(harvest.in_names['hostname_map'], {
            'plague-10.73.1.9.log': 'var/log/plague-10.73.1.9.log'})
        self.assertTrue(SoSHostnameParser.reads_ahead)
        self.assertFalse(SoSIPParser.reads_ahead)

    def test_only_short_names_can_be_late(self):
        self.assertEqual(SoSHostnameMap().late_items(
            ['gibson', 'gibson.example.com']), ['gibson'])
        self.assertEqual(SoSIPMap().late_items(['10.73.1.5']), [])


class ReadAheadTests(unittest.TestCase):
    """Every node of a sos collect archive is read once before any is
    prepped: a short name that only a later node, or the collect archive's
    own log, writes in full is known when the first node is cleaned, and
    the preppers read a packed node's files from what was read."""

    NODES = {
        'acidburn': {
            'var/lib/hosts': '10.0.0.2 acidburn.example.com\n',
            'var/log/messages': 'ping crash-01 ok\nphreak is up\n',
            'etc/sssd/conf.d/ad.conf': '[domain/ad]\nad_server = '
                                       'dc1.corp.example.com\n',
            'usr/lib/os-release': 'NAME="Gibson OS"\nID=gibsonos\n',
            'sos_commands/networking/ip_-d_address':
                'link/ether 52:54:00:13:37:01 brd ff:ff:ff:ff:ff:ff\n',
        },
        'zerocool': {
            'etc/hosts': '10.0.0.3 zerocool.example.com\n',
            # an address that would be the value of the first node's
            'sos_commands/networking/ip_-d_address':
                'link/ether 53:4f:53:00:00:01 brd ff:ff:ff:ff:ff:ff\n',
            'var/log/messages': 'connected to crash-01.example.com\n',
        },
    }
    # symlinks of a node, (target, path), besides its files
    LINKS = {}

    def _collect(self, workdir):
        outer = join(workdir, 'sos-collector-gibson')
        os.makedirs(join(outer, 'sos_logs'))
        with open(join(outer, 'sos_logs/sos.log'), 'w',
                  encoding='utf-8') as f:
            f.write('collected from phreak.example.com\n')
        for node, files in self.NODES.items():
            root = join(workdir, f"sosreport-{node}")
            _write_tree(root, files)
            if 'usr/lib/os-release' in files:
                # links the preppers read, one to a file they read too
                os.symlink('../usr/lib/os-release',
                           join(root, 'etc/os-release'))
                os.symlink('../var/lib/hosts', join(root, 'etc/hosts'))
            for target, path in self.LINKS.get(node, ()):
                os.symlink(target, join(root, path))
            with tarfile.open(join(outer, f"sosreport-{node}.tar.xz"),
                              'w:xz') as tar:
                tar.add(root, arcname=os.path.basename(root))
            shutil.rmtree(root)
        return outer

    def _clean(self, **opts):
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        outer = self._collect(workdir)
        cleaner, parsers = _in_place_cleaner(
            self, join(workdir, 'run'), start=False, quiet=True, jobs=2,
            domains=['example.com'], **opts)
        cleaner.set_target_path(outer)
        return cleaner, parsers['hostname_map'].mapping

    @staticmethod
    def _messages(tarballs):
        found = {}
        for tarball in tarballs:
            with tarfile.open(tarball) as tar:
                for member in tar.getmembers():
                    if member.name.endswith('/var/log/messages'):
                        found[os.path.basename(tarball)] = \
                            tar.extractfile(member).read().decode()
        return found

    def test_a_wildcard_in_one_node_makes_a_domain_of_a_name_in_another(self):
        self.NODES = {
            'acidburn': {'var/log/messages': 'domain: apps.ocp.example.com\n'},
            'zerocool': {'var/log/messages':
                         'san: DNS:*.apps.ocp.example.com\n'
                         'route: grafana.apps.ocp.example.com\n'},
        }
        cleaner, names = self._clean()
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        domain = names.known('apps.ocp.example.com')
        self.assertRegex(domain, r'^obfuscateddomain\d+\.com$')
        grafana = names.known('grafana.apps.ocp.example.com')
        self.assertRegex(grafana, rf'^host\d+\.{domain}$')
        self.assertEqual(sorted(self._messages(tarballs).values()),
                         [f"domain: {domain}\n",
                          f"san: DNS:*.{domain}\nroute: {grafana}\n"])

    def test_a_short_name_a_later_archive_names_is_replaced_everywhere(self):
        cleaner, names = self._clean()
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        crash, phreak = names.known('crash-01'), names.known('phreak')
        self.assertRegex(crash, r'^host\d+$')
        self.assertRegex(phreak, r'^host\d+$')
        messages = self._messages(tarballs)
        self.assertEqual(len(messages), 2)
        self.assertIn(f"ping {crash} ok\n{phreak} is up\n",
                      messages.values())
        self.assertEqual(cleaner.rounds.late_names, set())
        self.assertFalse(cleaner.incomplete)

    def test_names_in_a_later_nodes_directories_and_links_are_read(self):
        self.NODES = {node: dict(files)
                      for node, files in ReadAheadTests.NODES.items()}
        self.NODES['acidburn']['var/log/messages'] += \
            'crash-02 crash-03 crash-04 up\n'
        # the second node names them in full only where pass one reads
        # names: a directory, a link's target and a link's own path
        self.NODES['zerocool']['var/lib/crash-02.example.com/state'] = '1\n'
        self.LINKS = {'zerocool': (
            ('../srv/crash-03.example.com', 'etc/peer'),
            ('../var/log/messages', 'etc/crash-04.example.com.log'))}
        cleaner, names = self._clean()
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(cleaner.rounds.late_names, set())
        self.assertFalse(cleaner.incomplete)
        fakes = [names.known(f"crash-0{number}") for number in (2, 3, 4)]
        for fake in fakes:
            self.assertRegex(fake or '', r'^host\d+$')
        self.assertIn(f"{' '.join(fakes)} up\n",
                      ''.join(self._messages(tarballs).values()))

    def test_a_short_name_learned_late_is_counted(self):

        def unreadable(*_args):
            raise RuntimeError('garbage')

        for no_overlap in (False, True):
            with self.subTest(no_overlap=no_overlap):
                cleaner, names = self._clean(no_overlap=no_overlap)
                with mock.patch('sos.cleaner.engine.harvest.harvest_node',
                                unreadable):
                    _, tarballs = cleaner.execute()
                cleaner.finalize()
                # read from its tarball, as before: the first node is
                # cleaned before the second names the host in full
                self.assertIn('ping crash-01 ok\n',
                              ''.join(self._messages(tarballs).values()))
                self.assertEqual(cleaner.rounds.late_names, {'crash-01'})
                self.assertTrue(cleaner.incomplete)
                self.assertIn('1 short host names were first found after '
                              'a report was obfuscated, which may hold them '
                              'as written: crash-01.',
                              cleaner.incomplete_msg())
                self.assertIsNotNone(names.known('crash-01'))

    def test_a_packed_node_is_prepped_from_what_was_read(self):
        cleaner, names = self._clean()
        preload = Prepping.preload
        tars = []

        def preload_untarred(prep):
            for archive in prep.cleaner.report_paths:
                self.assertIsNotNone(archive.prep_files)
                archive.tarobj = mock.Mock()
                tars.append(archive.tarobj)
            preload(prep)

        with mock.patch.object(Prepping, 'preload', preload_untarred):
            cleaner.execute()
        cleaner.finalize()
        self.assertEqual(len(tars), 2)
        for tar in tars:
            self.assertEqual(tar.mock_calls, [])
        # a drop-in found by its pattern, and files read through links
        self.assertIsNotNone(names.known('dc1.corp.example.com'))
        users = {p.map_file_key: p.mapping
                 for p in cleaner.parsers}['username_map']
        self.assertIn('gibsonos', users.kept_names)
        self.assertRegex(names.known('acidburn.example.com'),
                         r'^host\d+\.obfuscateddomain0\.com$')
        for archive in cleaner.report_paths:
            self.assertIsNone(archive.prep_files)
            self.assertIsNone(archive.members_read)
