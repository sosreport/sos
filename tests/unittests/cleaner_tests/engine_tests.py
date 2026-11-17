# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ast
import os
import shutil
import sys
import tempfile
import unittest
from os.path import join
from unittest import mock

from sos.cleaner import SoSCleaner
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.mac_map import SoSMacMap
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _certificate_to_text)


class PassOneScanTests(_ArchiveFixture, unittest.TestCase):
    """Pass one classifies every file and finds every item a map would
    allocate, with where it is first seen, and changes nothing."""

    def test_scan_finds_items_and_changes_nothing(self):
        workdir, root = self._fixture(self.FILES)
        os.symlink('../var/log/remote/acid-burn.example.com',
                   join(root, 'etc/remote-host'))
        before = self._snapshot(root)
        _, result = self._scan(workdir, root)
        self.assertEqual(self._snapshot(root), before)

        hosts = result.items['hostname_map']
        self.assertEqual(hosts['crash-override.example.com'],
                         ('etc/hosts', 1, 9))
        self.assertEqual(hosts['zero-cool.example.com'],
                         ('etc/pki/tls/certs/site.pem', 1, 12))
        self.assertEqual(hosts['db-myhost.example.com'],
                         ('sos_commands/host/db-myhost.example.com', 0, 0))
        # the symlink's target is seen before the file named by it
        self.assertEqual(hosts['acid-burn.example.com'][:2],
                         ('etc/remote-host', 0))
        for false_positive in ('org.apache.catalina.Valve', 'Valve.java',
                               'build.example.org', 'example.com'):
            self.assertNotIn(false_positive, hosts)

        ips = result.items['ip_map']
        self.assertEqual(ips['10.0.0.1'], ('etc/hosts', 1, 0))
        self.assertEqual(ips['192.168.1.0/24'], ('etc/hosts', 2, 0))
        self.assertEqual(ips['10.0.0.5/24'],
                         ('sos_commands/networking/ip_addr', 1, 5))
        self.assertNotIn('1.2.3.4', ips)
        self.assertEqual(set(result.items['mac_map']), {'52:54:00:12:34:56'})

        files = result.files
        self.assertEqual(files['boot/blob.bin'].action, 'remove')
        self.assertEqual(files['etc/pki/tls/certs/site.pem'].action,
                         'certificate')
        self.assertEqual(files['etc/hosts'],
                         ('scan', tuple(p for p in (
                             'hostname_map', 'ip_map', 'ipv6_map', 'mac_map',
                             'keyword_map', 'username_map'))))
        self.assertNotIn('ip_map', files['installed-rpms'].parsers)
        self.assertNotIn('etc/remote-host', files)

    def _assert_candidate_matches_get(self, new_map, items, in_name=False):
        for item in items:
            with self.subTest(item=item):
                mapping = new_map()
                before = set(mapping.dataset)
                if in_name:
                    found = mapping.candidate_in_name(item)
                    given = mapping.get_in_name(item)
                else:
                    found = mapping.candidate(item)
                    given = mapping.get(item)
                self.assertIsInstance(given, str)
                added = set(mapping.dataset) - before
                if found is None:
                    self.assertEqual(added, set())
                else:
                    self.assertIn(found, added)

    def test_candidate_is_what_get_stores(self):
        def hosts():
            mapping = SoSHostnameMap()
            mapping.add('example.com')
            mapping.add('example.conf')
            mapping.add('cereal-killer.example.com')
            return mapping

        self._assert_candidate_matches_get(hosts, (
            '_lord-nikon.example.com.', 'lord-nikon.example.com.conf',
            'lord-nikon.example.conf', 'lord-nikon.example.conf.conf',
            'cereal-killer.example.com', 'cereal-killer.example.com.conf',
            'lord-nikon.example.org', 'example.com', '._.'))
        self._assert_candidate_matches_get(hosts, (
            'messages-lord-nikon.example.com',
            '_messages.cereal-killer.example.com',
            'messages-lord-nikon.example.com.log', 'messages-example.com',
            'oldmessages-lord-nikon.example.com', 'messages-', '._.'),
            in_name=True)
        self._assert_candidate_matches_get(SoSMacMap, (
            '52-54-00-AB-CD-EF.', '52:54:00:ab:cd:ef', 'ff:ff:ff:ff:ff:ff'))

        def ips():
            mapping = SoSIPMap()
            mapping.get('10.9.8.7/24')
            return mapping

        self._assert_candidate_matches_get(ips, (
            '10.9.8.7', '=10.9.8.7/24', '=10.9.8.6', '10.9.8.0/24',
            '172.16.0.1', '0.0.0.0'))


class TwoPassObfuscationTests(_ArchiveFixture, unittest.TestCase):
    """obfuscate_report() allocates everything pass one finds before pass
    two, which only substitutes, so the output does not depend on which
    worker cleans which file, and anything pass two would have had to
    allocate is left as written and counted."""

    def _clean(self, workdir, root, jobs=1, known=(), keep_binary=False):
        """Clean ``root`` in place as one archive of a run, in a cleaner
        set up as report and collect run it; return the cleaner and its
        maps by key."""
        cleaner = self._cleaner(join(workdir, f"j{jobs}"), jobs=jobs,
                                known=known, start=True)
        cleaner.generate_parser_item_regexes()
        self._clean_with(cleaner, root, keep_binary)
        return cleaner, {p.map_file_key: p.mapping for p in cleaner.parsers}

    @staticmethod
    def _clean_with(cleaner, root, keep_binary=False):
        archive = DataDirArchive(root, cleaner.tmpdir, keep_binary,
                                 'obfuscate')
        archive.set_parsers(cleaner.parsers)
        cleaner.completed_reports = []
        with mock.patch.object(DataDirArchive, 'certificate_text',
                               return_value=_ArchiveFixture.CERT_TEXT), \
                mock.patch.object(DataDirArchive, 'certificate_to_text',
                                  _certificate_to_text):
            cleaner.obfuscate_report(archive)
        return archive

    @staticmethod
    def _misses(cleaner):
        """Every ``pass_two_misses`` written to the manifest, in order."""
        section = cleaner.cleaner_md.add_section.return_value
        return [call.args[1] for call in section.add_field.call_args_list
                if call.args[0] == 'pass_two_misses']

    @staticmethod
    def _tree(root):
        tree = {}
        for path, state in _ArchiveFixture._snapshot(root).items():
            tree[os.path.relpath(path, root)] = state
        return tree

    @staticmethod
    def _read(path):
        with open(path, encoding='utf-8') as f:
            return f.read()

    def test_known_items_alone_are_substituted(self):
        workdir, root = self._fixture({
            'etc/motd': 'Welcome to ELLINGSON\n',
            'etc/cron.allow': 'plague\n',
            'etc/hostname': 'gibson\n',
        })
        cleaner, maps = self._clean(workdir, root, known=(
            ('keyword_map', 'Ellingson'), ('username_map', 'plague'),
            ('hostname_map', 'gibson.example.com')))
        # pass one finds nothing to allocate in any of them, and another
        # case of a keyword takes the keyword's value
        word = maps['keyword_map'].dataset['Ellingson']
        self.assertEqual(self._read(join(root, 'etc/motd')),
                         f"Welcome to {word}\n")
        self.assertEqual(self._read(join(root, 'etc/cron.allow')),
                         f"{maps['username_map'].get('plague')}\n")
        self.assertEqual(self._read(join(root, 'etc/hostname')),
                         f"{maps['hostname_map'].get('gibson')}\n")
        self.assertEqual(self._misses(cleaner), [{}])

    def test_cleaning_a_cleaned_report_again_adds_nothing(self):
        workdir, root = self._fixture(self.FILES)
        cleaner, maps = self._clean(workdir, root)
        found = {key: dict(_map.dataset) for key, _map in maps.items()}
        self.assertTrue(found['hostname_map'] and found['ip_map'])
        cleaned = self._snapshot(root)
        self._clean_with(cleaner, root)
        self.assertEqual({key: dict(_map.dataset)
                          for key, _map in maps.items()}, found)
        self.assertEqual(self._snapshot(root), cleaned)
        self.assertEqual(self._misses(cleaner), [{}, {}])
        cleaner.finalize()

    def test_names_alone_are_renamed(self):
        cereal = 'cereal.example.com'
        workdir, root = self._fixture({
            'var/log/remote/acid-burn.example.com': 'quiet\n',
            'sos_commands/host/db-myhost.example.com/hostname': 'quiet\n',
            f"boot/{cereal}": 'x\x00\x01',
        })
        _, maps = self._clean(workdir, root, keep_binary=True)
        hosts = maps['hostname_map']
        tree = self._tree(root)
        self.assertFalse([path for path in tree if 'example.com' in path])
        self.assertEqual(tree[join(
            'var/log/remote', hosts.get('acid-burn.example.com'))][1],
            b'quiet\n')
        self.assertIn(join('sos_commands/host',
                           hosts.get('db-myhost.example.com'), 'hostname'),
                      tree)
        # a kept binary keeps its content and loses the name
        self.assertEqual(tree[join('boot', hosts.get(cereal))][1],
                         b'x\x00\x01')

    def test_certificate_names_are_allocated_before_pass_two(self):
        workdir, root = self._fixture(
            {'etc/pki/tls/certs/site.pem': self.CERT})
        cleaner, maps = self._clean(workdir, root)
        value = maps['hostname_map'].dataset['zero-cool.example.com']
        self.assertFalse(os.path.exists(join(root,
                                             'etc/pki/tls/certs/site.pem')))
        # the workers are frozen, so only the round could have given it
        self.assertEqual(
            self._read(join(root, 'etc/pki/tls/certs/site.pem.text')),
            f"Subject: CN={value}\n")
        self.assertEqual(self._misses(cleaner), [{}])

    def test_a_miss_is_left_as_written_and_counted(self):
        workdir, root = self._fixture({
            'etc/hosts': '10.0.0.1 crash-override.example.com\n',
            'sos_commands/host/phreak.example.com/nikon': 'quiet\n',
        })
        # pass one finds neither the address nor the directory name
        with mock.patch.object(SoSIPParser, 'scan_line', return_value=[]), \
                mock.patch.object(SoSCleaner, 'scan_names'), \
                self.assertLogs('sos', level='DEBUG') as logs:
            cleaner, maps = self._clean(workdir, root, jobs=2)
        self.assertNotIn('10.0.0.1', maps['ip_map'].dataset)
        self.assertNotIn('phreak.example.com', maps['hostname_map'].dataset)
        crash = maps['hostname_map'].get('crash-override.example.com')
        self.assertEqual(self._read(join(root, 'etc/hosts')),
                         f"10.0.0.1 {crash}\n")
        self.assertTrue(os.path.isdir(
            join(root, 'sos_commands/host/phreak.example.com')))
        self.assertEqual(self._misses(cleaner),
                         [{'hostname_map': 1, 'ip_map': 1}])
        self.assertEqual(cleaner.missed, 2)
        self.assertIn('2 items', cleaner.incomplete_msg())
        self.assertTrue(any("missed ip_map item '10.0.0.1' in 'etc/hosts'"
                            in line for line in logs.output))
        self.assertTrue(any(
            "missed hostname_map item 'phreak.example.com' in "
            "'sos_commands/host/phreak.example.com'" in line
            for line in logs.output))
        # the maps allocate again after pass two
        self.assertNotEqual(maps['ip_map'].get('10.0.0.1'), '10.0.0.1')

    def test_collector_files_use_the_last_node_values(self):
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        roots = []
        for _name, files in (
                ('node1', {'etc/hosts': '10.0.0.1 crash-override.example.com'
                                        '\n'}),
                ('node2', {'etc/hosts': '10.0.0.2 acid-burn.example.com\n'}),
                ('collector', {'sos_logs/sos.log':
                               'collected crash-override.example.com and '
                               'acid-burn.example.com at 10.0.0.2\n'})):
            _, root = self._fixture(files)
            roots.append(root)
        cleaner = self._cleaner(join(workdir, 'run'), jobs=2, start=True)
        cleaner.generate_parser_item_regexes()
        maps = {p.map_file_key: p.mapping for p in cleaner.parsers}
        # in the order obfuscate_report_paths() takes a collect archive
        for root in roots:
            self._clean_with(cleaner, root)
        hosts = maps['hostname_map']
        self.assertEqual(
            self._read(join(roots[2], 'sos_logs/sos.log')),
            f"collected {hosts.get('crash-override.example.com')} and "
            f"{hosts.get('acid-burn.example.com')} at "
            f"{maps['ip_map'].get('10.0.0.2')}\n")
        self.assertEqual(self._misses(cleaner), [{}, {}, {}])

    def test_trees_are_the_same_at_any_job_count(self):
        files = dict(self.FILES)
        for num in range(40):
            files[f"var/log/node{num}.log"] = (
                f"10.1.{num}.1 phreak{num}.example.com "
                f"db-phreak{num}.example.com 10.1.{num}.0/24 "
                f"52:54:00:12:34:{num:02x}\n" * (num + 1))
        # both before the first cleaner sets its umask
        fixtures = [self._fixture(files) for _ in range(2)]
        trees = []
        sections = []
        for jobs, (workdir, root) in zip((1, 8), fixtures):
            os.symlink('../var/log/remote/acid-burn.example.com',
                       join(root, 'etc/remote-host'))
            cleaner, _ = self._clean(workdir, root, jobs=jobs)
            trees.append(self._tree(root))
            sections.append(cleaner.compile_mapping_dict())
            self.assertEqual(self._misses(cleaner), [{}])
        self.assertEqual(trees[0], trees[1])
        self.assertEqual(sections[0], sections[1])
        self.assertFalse([path for path in trees[0] if 'phreak' in path or
                          'acid-burn' in path])
        self.assertNotIn('acid-burn', trees[0]['etc/remote-host'][1])


class EnginePackageTests(unittest.TestCase):
    """What is found and replaced never depends on how a run is carried
    out: no module of a plug-in package imports sos.cleaner.engine."""

    def test_no_plugin_package_imports_the_engine(self):
        cleaner_dir = os.path.dirname(sys.modules['sos.cleaner'].__file__)
        found = []
        for package in ('mappings', 'parsers', 'preppers'):
            directory = join(cleaner_dir, package)
            for name in sorted(os.listdir(directory)):
                if not name.endswith('.py'):
                    continue
                with open(join(directory, name), encoding='utf-8') as src:
                    tree = ast.parse(src.read())
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imported = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        imported = [f"{node.module}.{alias.name}"
                                    for alias in node.names]
                    else:
                        continue
                    found.extend(
                        (f"{package}/{name}", what) for what in imported
                        if what.startswith('sos.cleaner.engine'))
        self.assertEqual(found, [])
