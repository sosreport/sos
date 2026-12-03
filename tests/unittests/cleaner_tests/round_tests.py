# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import contextlib
import errno
import fcntl
import json
import logging
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from ipaddress import ip_address, ip_interface, ip_network
from os.path import join
from unittest import mock

from sos.cleaner import SoSCleaner
from sos.cleaner.mapfile import MapFile, FORMAT
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.mac_map import SoSMacMap
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map
from sos.cleaner.mappings.username_map import SoSUsernameMap
from sos.cleaner.mappings import SoSMap
from sos.cleaner.engine.pipeline import ArchiveRun
from sos.cleaner.engine.scan import ScanResult, allocation_order
from sos.cleaner.preppers.ip import IPPrepper
from sos.cleaner.archives.sos import SoSReportArchive
from sos.cleaner.engine.rounds import AllocationRounds
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _clean_in_place,
                                                         _commit, _content,
                                                         _deny_creating,
                                                         _in_place_cleaner,
                                                         _stub_report, _thaw,
                                                         _workdir, _write_tree)


class _NextIPMap(SoSIPMap):
    """The IP map's next version, which takes a section of this one"""

    version = SoSIPMap.version + 1

    def upgrade(self, section):
        if section.get('version') == SoSIPMap.version:
            return dict(section, version=self.version)
        return None


class AllocationRoundTests(_ArchiveFixture, unittest.TestCase):
    """The allocation round gives values in an order fixed by where items
    are first seen, so they do not depend on the order workers meet them."""

    def _round(self, found, known=()):
        """Allocate ``found``, ``{map key: [item, ...]}`` in order of first
        position, in a fresh cleaner; return the proposal and its maps."""
        result = ScanResult()
        for key, items in found.items():
            for num, item in enumerate(items):
                result.add(key, item, (f"file{num:03}", 1, 0))
        cleaner = self._cleaner(tempfile.mkdtemp(), known=known, start=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(cleaner.tmpdir))
        summary = cleaner.rounds.allocate(result)
        return summary, {p.map_file_key: p.mapping for p in cleaner.parsers}

    def test_order_puts_networks_first_and_names_before_longer_names(self):
        result = ScanResult()
        for num, (key, item) in enumerate((
                ('mac_map', '52:54:00:12:34:56'),
                ('hostname_map', 'db-gibson.example.com'),
                ('ip_map', '10.20.30.5'),
                ('ipv6_map', 'fd12:3456:789a::5'),
                ('hostname_map', 'gibson.example.com'),
                ('hostname_map', 'ellingson.com'),
                ('ipv6_map', 'fd12:3456:789a::/48'),
                ('ip_map', '10.20.30.0/24'))):
            result.add(key, item, ('file', num, 0))
        maps = {'mac_map': SoSMacMap(), 'hostname_map': SoSHostnameMap(),
                'ip_map': SoSIPMap(), 'ipv6_map': SoSIPv6Map(),
                'keyword_map': SoSKeywordMap()}
        ordered = allocation_order(result, maps)
        self.assertEqual([item for _, item in ordered], [
            '10.20.30.0/24', 'fd12:3456:789a::/48', '10.20.30.5',
            'fd12:3456:789a::5', 'ellingson.com', 'gibson.example.com',
            'db-gibson.example.com', '52:54:00:12:34:56'])

    def test_a_map_places_its_own_steps(self):
        class EarlyKeywordMap(SoSKeywordMap):
            allocation_steps = ((5, None, None),)

        result = ScanResult()
        result.add('username_map', 'zerocool', ('file', 0, 0))
        result.add('ip_map', '10.20.30.5', ('file', 1, 0))
        result.add('keyword_map', 'davinci', ('file', 2, 0))
        maps = {'ip_map': SoSIPMap(), 'username_map': SoSUsernameMap()}
        for keywords, first in ((SoSKeywordMap, 'ip_map'),
                                (EarlyKeywordMap, 'keyword_map')):
            with self.subTest(keywords=keywords.__name__):
                maps['keyword_map'] = keywords()
                ordered = allocation_order(result, maps)
                self.assertEqual(ordered[0][0], first)
                # a map with no steps of its own comes last, by key
                self.assertEqual(ordered[-1], ('username_map', 'zerocool'))
        # what is on disk wins for an entry both hold, unless the map
        # merges its entries
        self.assertEqual(SoSMap.merge_entry('theirs', 'ours'), 'theirs')

    def test_an_item_no_step_takes_is_still_taken(self):
        class PickyKeywordMap(SoSKeywordMap):
            allocation_steps = ((5, lambda item, kind=None:
                                 item.endswith('0'), None),
                                (6, lambda item, kind=None:
                                 item.startswith('t'), None))

        result = ScanResult()
        for num, item in enumerate(('tkt-100', 'tkt-123', 'case-77',
                                    'case-80')):
            result.add('keyword_map', item, ('file', num, 0))
        result.add('username_map', 'zerocool', ('file', 9, 0))
        ordered = allocation_order(result, {'keyword_map': PickyKeywordMap()})
        # each once, those no step takes after every step, by position
        self.assertEqual(ordered, [
            ('keyword_map', 'tkt-100'), ('keyword_map', 'case-80'),
            ('keyword_map', 'tkt-123'), ('keyword_map', 'case-77'),
            ('username_map', 'zerocool')])

    def test_address_falls_in_its_network_in_either_order(self):
        # an IPv6 address under a network shorter than /64 in its /64,
        # which is given a value inside the network's
        for key, network, address, implied in (
                ('ip_map', '10.20.30.0/24', '10.20.30.5', set()),
                ('ipv6_map', 'fd12:3456:789a::/48', 'fd12:3456:789a::5',
                 {'fd12:3456:789a::/64'})):
            for items in ([network, address], [address, network]):
                with self.subTest(items=items):
                    summary, maps = self._round({key: items})
                    dataset = maps[key].dataset
                    self.assertIn(ip_address(dataset[address]),
                                  ip_network(dataset[network]))
                    self.assertEqual(set(summary[key]),
                                     {network, address} | implied)

    def test_a_network_an_address_implies_is_placed_with_the_others(self):
        # 10.0.5.7/16 names the /16 between the /8 and the /24
        _, maps = self._round({'ip_map': ['10.0.5.7/16', '10.0.5.0/24',
                                          '10.0.0.0/8']})
        ip_map = maps['ip_map']
        nets = [ip_network(ip_map.get(net))
                for net in ('10.0.0.0/8', '10.0.0.0/16', '10.0.5.0/24')]
        self.assertTrue(nets[1].subnet_of(nets[0]))
        self.assertTrue(nets[2].subnet_of(nets[1]))
        self.assertIn(ip_interface(ip_map.get('10.0.5.7/16')).ip, nets[2])
        self.assertEqual(ip_map.implied_items('10.0.5.0/24'), ())
        self.assertEqual(ip_map.implied_items('10.0.5.7'), ())
        self.assertEqual(ip_map.implied_items('10.0.5.7/0'), ())

    def test_a_round_places_networks_inside_the_networks_holding_them(self):
        # as fib_trie lists them: a trie node inside the interface's
        # network, a host with its prefix, then addresses in and out of
        # the node
        items = ['192.168.1.0/26', '192.168.1.50/24', '192.168.1.0/24',
                 '192.168.1.1', '192.168.1.200', '192.168.1.255']
        _, maps = self._round({'ip_map': items})
        given = maps['ip_map'].dataset
        outer = ip_network(given['192.168.1.0/24'])
        inner = ip_network(given['192.168.1.0/26'])
        self.assertTrue(inner.subnet_of(outer))
        # sharing its network address, as the real one does
        self.assertEqual(inner.network_address, outer.network_address)
        for host in ('192.168.1.50', '192.168.1.1'):
            self.assertIn(ip_address(maps['ip_map'].get(host)), inner)
        self.assertIn(ip_interface(given['192.168.1.50/24']).ip, inner)
        # the /24's own hosts are given past the /26's block
        self.assertIn(ip_address(given['192.168.1.200']), outer)
        self.assertNotIn(ip_address(given['192.168.1.200']), inner)
        self.assertEqual(given['192.168.1.255'],
                         str(outer.broadcast_address))

    def test_a_preload_leaves_addresses_to_pass_one(self):
        # pass one scans 'ip -o addr' with every other file, so its
        # networks nest with theirs: in a round of their own they were
        # placed before chrony's /25, which took a block apart from eth0's
        # network, and so did the default route through it
        files = {'sos_commands/networking/ip_-o_addr':
                 '2: eth0    inet 10.77.5.200/24 brd 10.77.5.255 scope '
                 'global eth0\n',
                 'etc/chrony.conf': 'allow 10.77.5.0/25\n',
                 'sos_commands/networking/ip_route':
                 'default via 10.77.5.1 dev eth0\n'}
        archive = _stub_report(files)
        workdir, root = self._fixture(files)
        cleaner = self._cleaner(workdir, start=True)
        self.addCleanup(cleaner.finalize)
        cleaner.prep.prepare_archive(archive, IPPrepper(options=cleaner.opts))
        ip_map = {p.map_file_key: p.mapping
                  for p in cleaner.parsers}['ip_map']
        self.assertEqual(ip_map.dataset, {})
        cleaner.generate_parser_item_regexes()
        self._clean_with(cleaner, root)
        eth0 = ip_interface(ip_map.get('10.77.5.200/24')).network
        gateway = ip_map.get('10.77.5.1')
        self.assertIn(ip_address(gateway), eth0)
        self.assertTrue(ip_network(ip_map.get('10.77.5.0/25')).subnet_of(
            eth0))
        self.assertEqual(
            _content(join(root, 'sos_commands/networking/ip_route')),
            f"default via {gateway} dev eth0\n")

    def test_a_preload_leaves_ipv6_addresses_to_pass_one(self):
        # as for IPv4: the host's own /64 nests in the /48 a zone names
        files = {'sos_commands/networking/ip_-o_addr':
                 '2: ens192    inet6 2a0e:b1c7:44:17::5/64 scope global\n',
                 'etc/firewalld/zones/site.xml':
                 '<source address="2a0e:b1c7:44::/48"/>\n',
                 'sos_commands/networking/ip_-6_route':
                 '2a0e:b1c7:44:99::/64 via fe80::1 dev ens192\n'}
        archive = _stub_report(files)
        workdir, root = self._fixture(files)
        cleaner = self._cleaner(workdir, start=True)
        self.addCleanup(cleaner.finalize)
        cleaner.prep.prepare_archive(archive, IPPrepper(options=cleaner.opts))
        v6_map = {p.map_file_key: p.mapping
                  for p in cleaner.parsers}['ipv6_map']
        self.assertEqual(v6_map.dataset, {})
        cleaner.generate_parser_item_regexes()
        self._clean_with(cleaner, root)
        site = ip_network(v6_map.get('2a0e:b1c7:44::/48'))
        for network in ('2a0e:b1c7:44:17::/64', '2a0e:b1c7:44:99::/64'):
            with self.subTest(network=network):
                self.assertTrue(
                    ip_network(v6_map.get(network)).subnet_of(site))
        self.assertIn(ip_interface(v6_map.get('2a0e:b1c7:44:17::5/64')).ip,
                      ip_network(v6_map.get('2a0e:b1c7:44:17::/64')))

    def test_a_subnet_takes_the_block_of_its_preloaded_hosts(self):
        cleaner = self._cleaner(tempfile.mkdtemp(), start=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(cleaner.tmpdir))
        names = {p.map_file_key: p.mapping for p in cleaner.parsers}['ip_map']
        # the preload gives the host its value with its prefix; then
        # 'ip route', fib_trie's /28 node and its first address, and
        # 'route -n', which writes the network bare
        names.get('10.44.12.5/24')
        result = ScanResult()
        for num, item in enumerate(('10.44.12.0/24', '10.44.12.0/28',
                                    '10.44.12.0', '10.44.12.5',
                                    '10.44.12.255')):
            result.add('ip_map', item, ('fib_trie', num, 0))
        cleaner.rounds.allocate(result)
        outer = ip_network(names.get('10.44.12.0/24'))
        node = ip_network(names.get('10.44.12.0/28'))
        self.assertEqual(node.network_address, outer.network_address)
        self.assertEqual(names.get('10.44.12.0'), str(outer.network_address))
        self.assertIn(ip_address(names.get('10.44.12.5')), node)
        # a block that holds another network's host is not taken
        names.get('10.44.12.20/24')
        node = ip_network(names.get('10.44.12.16/28'))
        self.assertIn(ip_address(names.get('10.44.12.20')), outer)
        self.assertNotIn(ip_address(names.get('10.44.12.5')), node)

    def test_hostnames_give_one_map_in_any_order(self):
        names = ['www.gibson.example.com', 'db-gibson.example.com',
                 'GIBSON.EXAMPLE.COM', 'gibson.example.com']
        sections = []
        for items in (names, names[::-1]):
            _, maps = self._round({'hostname_map': items})
            sections.append(maps['hostname_map'].export_section())
        self.assertEqual(sections[0], sections[1])
        entries = sections[0]['entries']
        # the shorter name is allocated first and stays a host, and a
        # longer name that contains it has a value of its own
        self.assertRegex(entries['gibson.example.com'], r'^host\d+\.')
        self.assertRegex(entries['db-gibson.example.com'], r'^host\d+\.')
        self.assertNotEqual(entries['db-gibson.example.com'],
                            entries['gibson.example.com'])
        self.assertNotIn('gibson', entries['www.gibson.example.com'])

    def test_a_value_a_node_cleaned_before_holds_is_no_real_item(self):
        parser = SoSIPv6Parser(config={})
        host = 'fec0::5054:ff:fe53:642b'
        value = parser.mapping.get(host)
        # the first node was cleaned with the map before, the second not
        result = ScanResult()
        result.add('ipv6_map', f"{value}/64", (0, 'ip_-6_addr', 3, 9))
        result.add('ipv6_map', f"{host}/64", (1, 'ip_-6_addr', 3, 9))
        AllocationRounds(None, [parser], mock.Mock(), mock.Mock()).allocate(
            result, real=lambda at: at[0] != 0)
        # the raw node's address takes the value its host has, and the
        # value gives no key
        self.assertEqual(parser.mapping.known(f"{host}/64"), f"{value}/64")
        self.assertIsNone(parser.mapping.known(f"{value}/64"))

    def test_no_item_is_given_a_value_a_node_cleaned_before_holds(self):
        parser = SoSHostnameParser(config={})
        domain = parser.mapping.add('example.com')
        result = ScanResult()
        result.add('hostname_map', 'gibson.example.com',
                   (1, 'etc/hosts', 1, 9))
        # what pass one took for values by their shape alone, in a node
        # cleaned with another mapping file
        result.hold('hostname_map', {'host0', f"host1.{domain}"})
        AllocationRounds(None, [parser], mock.Mock(), mock.Mock()).allocate(
            result)
        self.assertEqual(parser.mapping.known('gibson.example.com'),
                         f"host2.{domain}")
        for held in ('host0', f"host1.{domain}"):
            self.assertIsNone(parser.mapping.known(held))

    def test_usernames_number_the_same_in_every_process(self):
        workdir, root = self._fixture({'etc/cron.allow': '\n'.join(
            ('dade', 'kate', 'emmanuel', 'ramon', 'paul', 'joey',
             'eugene')) + '\n'})
        script = """
import json, os, sys
from unittest import mock
from sos.cleaner import SoSCleaner
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.preppers.usernames import UsernamePrepper
from sos.options import SoSOptions
workdir = sys.argv[2]
options = SoSOptions(arg_defaults=SoSCleaner.arg_defaults)
options.map_file = os.path.join(workdir, 'mapping')
policy = mock.Mock()
policy.get_preferred_hash_name.return_value = 'sha256'
cleaner = SoSCleaner(in_place=True, hook_commons={
    'options': options, 'tmpdir': workdir, 'sys_tmp': workdir,
    'policy': policy, 'manifest': mock.MagicMock()})
archive = DataDirArchive(sys.argv[1], workdir, False, 'obfuscate')
cleaner.prep.prepare_archive(
    archive, UsernamePrepper(options=cleaner.opts))
mapping = [p.mapping for p in cleaner.parsers
           if p.map_file_key == 'username_map'][0]
print(json.dumps(mapping.dataset, sort_keys=True))
"""
        outputs = set()
        for seed in ('1', '2', '3'):
            run = join(workdir, f"seed{seed}")
            os.makedirs(run)
            env = dict(os.environ, PYTHONHASHSEED=seed,
                       PYTHONPATH=os.pathsep.join(sys.path))
            proc = subprocess.run(
                [sys.executable, '-c', script, root, run], env=env,
                capture_output=True, text=True, check=True)
            outputs.add(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(len(outputs), 1)
        self.assertEqual(len(json.loads(outputs.pop())), 7)


class LockedRoundTests(unittest.TestCase):
    """Every value a run commits is allocated in a round that holds the
    mapping file's lock and first takes in what other runs committed, so
    runs sharing the file never give one value to two items."""

    @staticmethod
    def _entries(path):
        with open(path, encoding='utf-8') as mf:
            content = json.load(mf)['maps']
        return {key: content[key]['entries']
                for key in ('hostname_map', 'ip_map', 'mac_map')}

    @staticmethod
    def _lock_free(path):
        fd = os.open(f"{path}.lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    def test_nothing_is_written_once_the_rounds_stop(self):
        cleaner, parsers = _in_place_cleaner(self, _workdir(self))
        addresses = parsers['ip_map'].mapping
        path = cleaner.opts.map_file
        with cleaner.rounds.locked():
            addresses.get('10.1.1.1')
        written = _content(path)
        # a round a call outside late() opened, open when they stop
        addresses.get('10.2.2.2')
        self.assertFalse(self._lock_free(path))
        cleaner.rounds.stop()
        self.assertTrue(self._lock_free(path))
        with cleaner.rounds.late():
            late = addresses.get('10.3.3.3')
        outside = addresses.get('10.4.4.4')
        self.assertFalse(cleaner.rounds.is_open)
        self.assertTrue(self._lock_free(path))
        with cleaner.rounds.locked():
            joey = addresses.get('10.5.5.5')
            self.assertTrue(self._lock_free(path))
        # still given values, which are this run's alone
        for item, value in (('10.3.3.3', late), ('10.4.4.4', outside),
                            ('10.5.5.5', joey)):
            self.assertNotEqual(value, item)
        cleaner.rounds.close()
        self.assertEqual(_content(path), written)

    def test_a_domain_another_run_commits_meanwhile_names_no_host(self):
        cleaner, parsers = _in_place_cleaner(self, _workdir(self))
        names = parsers['hostname_map']
        mapping = names.mapping
        with cleaner.rounds.locked():
            for domain in ('ellingson.com', 'hackers'):
                mapping.add_domain(domain)
        # another run, which cleaned a report configuring these, commits
        # after this one's pass one, from what this one committed
        other = SoSHostnameMap(config=mapping.export_section())
        for domain in ('initech.com', 'ellingson.net', 'lan'):
            other.add_domain(domain)
        alpha = other.add('alpha.initech.com')
        _commit(MapFile(cleaner.opts.map_file),
                {'hostname_map': other.export_section()})
        with cleaner.rounds.locked():
            pass
        self.assertEqual(mapping.known('alpha.initech.com'), alpha)
        cases = (('srv.initech.com', False), ('srv.ellingson.net', False),
                 ('razor.lan', False), ('initech', False),
                 ('srv.ellingson.com', True), ('razor.hackers', True),
                 ('ellingson', True))
        mapping.run_pass.freeze()
        names.prepare_lookups()
        try:
            for name, host in cases:
                self.assertEqual(mapping.domain_name_in_loaded_domains(name),
                                 host, name)
            self.assertEqual(mapping.domains_after('ellingson.'),
                             ['ellingson.com'])
            line = names.parse_line('to srv.initech.com, alpha.initech.com')
        finally:
            misses = _thaw(mapping)
        # pass two takes no more than pass one took, as when the other run
        # commits after this one: a name under the domain stays as written
        self.assertEqual(line[0], f"to srv.initech.com, {alpha}")
        self.assertEqual(misses, {})
        # a later pass one, and allocation, take them
        for name, _ in cases:
            self.assertTrue(mapping.domain_name_in_loaded_domains(name), name)
        self.assertEqual(len(mapping.domains_after('ellingson.')), 2)

    def test_a_round_takes_in_what_another_run_committed(self):
        cleaner, parsers = _in_place_cleaner(self, _workdir(self))
        addresses = parsers['ip_map'].mapping
        path = cleaner.opts.map_file
        with cleaner.rounds.locked():
            addresses.get('10.1.1.1')
        with cleaner.rounds.locked():
            addresses.get('10.1.1.2')
        # another run commits, and the next round takes in its value
        other = SoSIPMap(config=addresses.export_section())
        theirs = other.get('10.1.1.3')
        _commit(MapFile(path), {'ip_map': other.export_section()})
        for _ in range(2):
            with cleaner.rounds.locked():
                pass
        self.assertEqual(addresses.known('10.1.1.3'), theirs)
        self.assertEqual(set(self._entries(path)['ip_map']),
                         {'10.1.1.1', '10.1.1.2', '10.1.1.3'})

    def test_a_domain_committed_before_pass_one_names_hosts(self):
        cleaner, parsers = _in_place_cleaner(self, _workdir(self))
        mapping = parsers['hostname_map'].mapping
        other = SoSHostnameMap()
        other.add_domain('initech.com')
        _commit(MapFile(cleaner.opts.map_file),
                {'hostname_map': other.export_section()})
        with cleaner.rounds.locked():
            pass
        # the pass one starting now runs with the domain, and so takes
        # names under it; so does its pass two
        cleaner.context.scan_starts()
        garbage_file = SoSHostnameMap()
        garbage_file.add_domain('ellingson.net')
        _commit(MapFile(cleaner.opts.map_file),
                {'hostname_map': garbage_file.export_section()})
        with cleaner.rounds.locked():
            pass
        mapping.run_pass.freeze()
        try:
            self.assertTrue(
                mapping.domain_name_in_loaded_domains('srv.initech.com'))
            # one committed after it started is not
            self.assertFalse(
                mapping.domain_name_in_loaded_domains('srv.ellingson.net'))
        finally:
            _thaw(mapping)

    def test_a_section_an_older_release_rewrote_meanwhile_is_backed_up(self):
        workdir = _workdir(self)
        path = join(workdir, 'shared', 'mapping')
        os.makedirs(os.path.dirname(path))
        # backed up once at start-up already, for a section of its own
        with open(path, 'w', encoding='utf-8') as mf:
            json.dump({'format': 2, 'maps': {'mac_map': {
                'version': 0, 'entries': {}}}}, mf)
        cleaner, parsers = _in_place_cleaner(self, workdir, map_file=path)
        eugene = cleaner.map_file.backup_path
        self.assertIsNotNone(eugene)
        addresses = parsers['ip_map'].mapping
        with cleaner.rounds.locked():
            addresses.get('10.1.1.1')
        with open(path, encoding='utf-8') as mf:
            content = json.load(mf)
        # an earlier release writes the section in a version of its own
        theirs = {'version': 0, 'entries': {'10.9.9.9': {'v': '98.0.0.2'}}}
        content['maps']['ip_map'] = theirs
        with open(path, 'w', encoding='utf-8') as mf:
            json.dump(content, mf)
        with self.assertLogs('sos', level='INFO') as logs:
            with cleaner.rounds.locked():
                addresses.get('10.2.2.2')
        said = '\n'.join(logs.output)
        self.assertIn(f"ip_map: section version 0 does not match map "
                      f"version {SoSIPMap.version}", said)
        backup = cleaner.map_file.backup_path
        self.assertNotEqual(backup, eugene)
        # by its base name, as the log ships
        self.assertIn(f"backed up to {os.path.basename(backup)} because",
                      said)
        self.assertNotIn(os.path.dirname(backup), said)
        with open(backup, encoding='utf-8') as mf:
            self.assertEqual(json.load(mf)['maps']['ip_map'], theirs)
        # this run's section takes its place, and is told of once
        with open(path, encoding='utf-8') as mf:
            content = json.load(mf)
        self.assertEqual(content['maps']['ip_map']['version'],
                         SoSIPMap.version)
        content['maps']['ip_map'] = theirs
        with open(path, 'w', encoding='utf-8') as mf:
            json.dump(content, mf)
        with mock.patch.object(cleaner.map_file, 'backup') as again:
            with cleaner.rounds.locked():
                addresses.get('10.3.3.3')
        again.assert_not_called()

    def test_a_section_an_older_release_wrote_meanwhile_is_upgraded(self):
        # what the run before this map's next version wrote
        elder = SoSIPMap()
        elder.get('10.9.9.9')
        workdir = _workdir(self)
        path = join(workdir, 'shared', 'mapping')
        os.makedirs(os.path.dirname(path))
        with mock.patch.object(SoSIPParser, 'map_class', _NextIPMap):
            cleaner, parsers = _in_place_cleaner(self, workdir,
                                                 map_file=path)
            addresses = parsers['ip_map'].mapping
            _commit(MapFile(path), {'ip_map': elder.export_section()})
            with cleaner.rounds.locked():
                addresses.get('10.1.1.1')
        self.assertEqual(addresses.get('10.9.9.9'), elder.get('10.9.9.9'))
        self.assertIsNone(cleaner.map_file.backup_path)
        self.assertEqual([name for name in os.listdir(os.path.dirname(path))
                          if '.bak' in name], [])
        with open(path, encoding='utf-8') as mf:
            section = json.load(mf)['maps']['ip_map']
        self.assertEqual(section['version'], _NextIPMap.version)
        self.assertEqual(sorted(section['entries']), ['10.1.1.1', '10.9.9.9'])

    def test_a_section_a_newer_release_wrote_is_left_as_it_is(self):
        theirs = {'version': SoSIPMap.version + 1,
                  'entries': {'10.9.9.9': {'v': '98.0.0.2'}}, 'networks': []}
        hal_stiles = SoSHostnameMap()
        hal_stiles.add_domain('ellingson.net')
        for meanwhile in (False, True):
            with self.subTest(meanwhile=meanwhile):
                workdir = _workdir(self)
                path = join(workdir, 'shared', 'mapping')
                os.makedirs(os.path.dirname(path))
                maps = {'hostname_map': hal_stiles.export_section()}
                if not meanwhile:
                    maps['ip_map'] = theirs
                with open(path, 'w', encoding='utf-8') as mf:
                    json.dump({'format': FORMAT, 'maps': maps}, mf)
                with self.assertLogs('sos', level='INFO') as logs:
                    cleaner, parsers = _in_place_cleaner(self, workdir,
                                                         map_file=path)
                    if meanwhile:
                        with open(path, encoding='utf-8') as mf:
                            content = json.load(mf)
                        content['maps']['ip_map'] = theirs
                        with open(path, 'w', encoding='utf-8') as mf:
                            json.dump(content, mf)
                    for host in ('acid.ellingson.net', 'nikon.ellingson.net'):
                        with cleaner.rounds.locked():
                            parsers['ip_map'].mapping.get('10.1.1.1')
                            parsers['hostname_map'].mapping.get(host)
                said = [line for line in logs.output
                        if 'newer release' in line]
                self.assertEqual(len(said), 1, logs.output)
                self.assertIn('ip_map', said[0])
                # the section is carried as it is, the other maps are
                # loaded and written, and nothing is backed up
                with open(path, encoding='utf-8') as mf:
                    content = json.load(mf)
                self.assertEqual(content['maps']['ip_map'], theirs)
                hosts = content['maps']['hostname_map']['entries']
                self.assertIn('ellingson.net', hosts)
                self.assertIn('nikon.ellingson.net', hosts)
                self.assertIsNone(cleaner.map_file.backup_path)
                self.assertFalse(cleaner.rounds.gave_up)
                self.assertTrue(cleaner.rounds.file_updated)

    def test_a_file_this_run_must_leave_alone_is_reported_once(self):
        legacy = json.dumps({'hostname_map': {'plague.ellingson.net': 'h0'}})
        newer = json.dumps({'format': FORMAT + 1, 'maps': {}})
        goldstein = PermissionError(13, 'Permission denied')
        # what reading the file at start-up meets, and what it says
        cases = (
            ('not backed up', legacy,
             ('sos.cleaner.mapfile.os.open', _deny_creating(goldstein)),
             'could not be backed up'),
            ('newer', newer, None, 'written by a newer release'),
            ('not read', legacy,
             ('sos.cleaner.mapfile.open', mock.Mock(side_effect=goldstein)),
             'could not be read'),
        )
        for case, content, failing, said in cases:
            with self.subTest(case=case):
                workdir = _workdir(self)
                shared = join(workdir, 'shared_mapping')
                with open(shared, 'w', encoding='utf-8') as mf:
                    mf.write(content)
                heard = logging.Handler(level=logging.WARNING)
                records = []
                heard.emit = records.append
                for name in ('sos', 'sos_ui'):
                    logging.getLogger(name).addHandler(heard)
                    self.addCleanup(logging.getLogger(name).removeHandler,
                                    heard)
                with contextlib.ExitStack() as stack:
                    if failing:
                        stack.enter_context(mock.patch(*failing,
                                                       create=True))
                    cleaner, parsers = _in_place_cleaner(
                        self, workdir, map_file=shared)
                with cleaner.rounds.locked():
                    value = parsers['ip_map'].mapping.get('10.0.0.8')
                cleaner.finalize()
                # the run goes on, and writing the file would lose what
                # it holds
                self.assertNotEqual(value, '10.0.0.8')
                messages = [r.getMessage() for r in records]
                self.assertEqual(len(messages), 1, messages)
                self.assertIn(said, messages[0])
                self.assertEqual(_content(shared), content)
                if os.path.exists(f"{shared}.lock"):
                    self.assertTrue(self._lock_free(shared))

    def test_a_malformed_map_is_said_with_where_it_was_backed_up(self):
        for quiet in (False, True):
            with self.subTest(quiet=quiet):
                workdir = _workdir(self)
                path = join(workdir, 'lord_nikon.json')
                with open(path, 'w', encoding='utf-8') as mf:
                    mf.write('{not json')
                heard = logging.Handler(level=logging.WARNING)
                records = []
                heard.emit = records.append
                for name in ('sos', 'sos_ui'):
                    logging.getLogger(name).addHandler(heard)
                    self.addCleanup(logging.getLogger(name).removeHandler,
                                    heard)
                # as sos clean runs, with the file named on the command line
                cleaner = SoSCleaner.__new__(SoSCleaner)
                cleaner.opts = mock.Mock(map_file=path, quiet=quiet)
                cleaner.in_place = False
                cleaner.ui_log = logging.getLogger('sos_ui')
                cleaner.soslog = logging.getLogger('sos')
                mapped = MapFile(path, log=cleaner._map_file_log,
                                 explicit=True)
                mapped.read()
                said = [(r.name, r.getMessage()) for r in records]
                self.assertEqual(len(said), 1, said)
                # the console says it whole, but under --quiet, where the
                # ui log has none and the sos log's says it as it logs it
                self.assertEqual(said[0][0], 'sos' if quiet else 'sos_ui')
                if not quiet:
                    self.assertIn(mapped.backup_path, said[0][1])

    def test_fold_in_of_an_unreadable_section_stops_rounds(self):
        workdir = _workdir(self)
        shared = join(workdir, 'shared_mapping')
        cleaner, parsers = _in_place_cleaner(self, workdir, map_file=shared)
        with cleaner.rounds.locked():
            mine = parsers['ip_map'].mapping.get('10.0.0.8')
            word = parsers['keyword_map'].mapping.get('ellingson')
        with open(shared, encoding='utf-8') as mf:
            content = json.load(mf)
        # as edited by hand between two rounds of this run
        content['maps']['ip_map']['entries']['10.0.0.9'] = None
        content['maps']['keyword_map']['entries']['plague'] = \
            'obfuscatedword9'
        with open(shared, 'w', encoding='utf-8') as mf:
            json.dump(content, mf)
        with self.assertLogs('sos', level='ERROR') as logs:
            with cleaner.rounds.locked():
                other = parsers['ip_map'].mapping.get('10.0.0.7')
        self.assertIn('cannot be loaded', logs.output[0])
        self.assertIn('ip_map', logs.output[0])
        # the run goes on with its own maps and leaves the file alone
        self.assertEqual(parsers['ip_map'].mapping.get('10.0.0.8'), mine)
        self.assertNotIn(other, ('10.0.0.7', mine))
        self.assertEqual(parsers['keyword_map'].mapping.get('ellingson'),
                         word)
        # a section that could be read was still taken in
        self.assertEqual(parsers['keyword_map'].mapping.get('plague'),
                         'obfuscatedword9')
        with cleaner.rounds.locked():
            parsers['ip_map'].mapping.get('10.0.0.6')
        with open(shared, encoding='utf-8') as mf:
            self.assertEqual(json.load(mf), content)
        # and the lock is not left held: an exclusive lock taken without
        # blocking (LOCK_EX | LOCK_NB) would raise if it were
        with open(f'{shared}.lock', 'r+', encoding='utf-8') as lockf:
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_section_with_an_unreadable_entry_is_replaced_once(self):
        workdir = _workdir(self)
        shared = join(workdir, 'shared_mapping')
        # as edited by hand before this run
        maps = {
            'ip_map': {'version': SoSIPMap.version,
                       'entries': {'10.0.0.9': None}},
            'keyword_map': {'version': SoSKeywordMap.version,
                            'entries': {'gibson': 'obfuscatedword4'}},
        }
        with open(shared, 'w', encoding='utf-8') as mf:
            json.dump({'format': FORMAT, 'maps': maps}, mf)
        cleaner, parsers = _in_place_cleaner(self, workdir, map_file=shared)
        self.assertTrue(parsers['ip_map'].mapping.section_discarded)
        with mock.patch.object(cleaner, 'log_error') as log_error:
            with cleaner.rounds.locked():
                mine = parsers['ip_map'].mapping.get('10.0.0.8')
        log_error.assert_not_called()
        with open(shared, encoding='utf-8') as mf:
            maps = json.load(mf)['maps']
        self.assertNotIn('10.0.0.9', json.dumps(maps['ip_map']))
        self.assertEqual(maps['keyword_map']['entries']['gibson'],
                         'obfuscatedword4')
        # the next run loads the whole file, and backs nothing up
        _, again = _in_place_cleaner(self, join(workdir, 'again'),
                                     map_file=shared)
        self.assertFalse(again['ip_map'].mapping.section_discarded)
        self.assertEqual(again['ip_map'].mapping.get('10.0.0.8'), mine)
        self.assertEqual(
            len([f for f in os.listdir(workdir) if f.endswith('.bak')]), 1)

    def test_fold_in_keeps_values_this_run_gave_out(self):
        cleaner, parsers = _in_place_cleaner(self, _workdir(self),
                                             no_update=True)
        words = parsers['keyword_map'].mapping
        mine = words.get('ellingson')
        cleaner.rounds.fold_in({'keyword_map': {
            'version': SoSKeywordMap.version,
            'entries': {'ellingson': 'obfuscatedword7',
                        'plague': 'obfuscatedword3'}}})
        self.assertEqual(words.get('ellingson'), mine)
        self.assertEqual(words.get('plague'), 'obfuscatedword3')
        self.assertNotIn(words.get('cereal'), (mine, 'obfuscatedword3'))

    def _run(self, workdir, name, shared, events, delay):
        """One run of sos clean as report and collect drive it, in a
        forked process; the delayed run holds its archive's round open."""
        cleaner, _ = _in_place_cleaner(
            self, join(workdir, name), start=False, map_file=shared, jobs=2,
            quiet=True, domains=['example.com'])
        cleaner.set_target_path(join(workdir, name, 'target'))
        allocated, ready = events
        if delay:
            ready.wait(60)
            allocate = AllocationRounds.allocate

            def slow(this, result):
                summary = allocate(this, result)
                allocated.set()
                time.sleep(delay)
                return summary
            with mock.patch.object(AllocationRounds, 'allocate', slow):
                cleaner.execute()
        else:
            # this run has read the file; it starts once the other has
            # allocated and not yet committed
            ready.set()
            allocated.wait(60)
            cleaner.execute()
        cleaner.finalize()

    def test_concurrent_runs_never_share_a_value(self):
        workdir = _workdir(self)
        shared = join(workdir, 'shared', 'mapping')
        runs = {
            'zero': ('10.0.0.2 zerocool.example.com\n', '52:54:00:00:00:0a'),
            'acid': ('10.0.0.3 acidburn.example.com\n', '52:54:00:00:00:0b'),
        }
        for name, (host, mac) in runs.items():
            _write_tree(join(workdir, name, 'target'), {
                'etc/hosts': '10.0.0.1 gibson.example.com\n' + host,
                'ip_addr': f"link/ether {mac} brd\n"})
        events = (multiprocessing.Event(), multiprocessing.Event())
        procs = [multiprocessing.Process(target=self._run, args=(
            workdir, name, shared, events, delay))
            for name, delay in (('zero', 1.5), ('acid', 0))]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(120)
            self.assertEqual(proc.exitcode, 0)
        private = {}
        for name in runs:
            found = [f for f in os.listdir(join(workdir, name))
                     if f.endswith('private_map')]
            self.assertEqual(len(found), 1)
            private[name] = self._entries(join(workdir, name, found[0]))
        on_disk = self._entries(shared)
        for key in on_disk:
            with self.subTest(key=key):
                reals = {}
                for entries in private.values():
                    for real, fake in entries[key].items():
                        reals.setdefault(fake, set()).add(real)
                        # every value a run used is in the shared file
                        self.assertEqual(on_disk[key].get(real), fake)
                self.assertEqual(
                    [fake for fake, items in reals.items() if len(items) > 1],
                    [])
        for key, item in (('hostname_map', 'gibson.example.com'),
                          ('ip_map', '10.0.0.1')):
            self.assertEqual(private['zero'][key][item],
                             private['acid'][key][item])
        # the second run took in what the first committed
        self.assertIn('zerocool.example.com', private['acid']['hostname_map'])

    def _late_cleaner(self, workdir):
        cleaner, parsers = _in_place_cleaner(self, workdir, start=False)
        parsers['hostname_map'].mapping.add('example.com')
        cleaner.start_allocation()
        root = join(workdir, 'report')
        _write_tree(root, {'sos_logs/sos.log':
                           'connected to acidburn.example.com\n'})
        cleaner.main_archive = DataDirArchive(root, cleaner.tmpdir, False,
                                              'keep')
        cleaner.main_archive.extract()
        cleaner.main_archive.engine.parsers = cleaner.parsers
        return cleaner, parsers, root

    def test_late_call_commits_its_round(self):
        workdir = _workdir(self)
        cleaner, parsers, root = self._late_cleaner(workdir)
        lock_path = f"{cleaner.opts.map_file}.lock"
        with mock.patch.object(MapFile, 'lock', autospec=True,
                               side_effect=MapFile.lock) as lock:
            self.assertEqual(cleaner.obfuscate_string('nothing to see'),
                             'nothing to see')
            self.assertEqual(lock.call_count, 0)
            name = cleaner.obfuscate_string('report of gibson.example.com')
            cleaner.obfuscate_file(join(root, 'sos_logs/sos.log'))
            self.assertEqual(lock.call_count, 2)
        # committed when each call returned, and the lock is free
        hosts = self._entries(cleaner.opts.map_file)['hostname_map']
        self.assertEqual(name, f"report of {hosts['gibson.example.com']}")
        with open(join(root, 'sos_logs/sos.log'), encoding='utf-8') as f:
            self.assertEqual(
                f.read(),
                f"connected to {hosts['acidburn.example.com']}\n")
        # an exclusive lock taken without blocking (LOCK_EX | LOCK_NB)
        # would raise if the lock were still held
        with open(lock_path, 'rb') as lockf:
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertFalse(cleaner.rounds.is_open)
        cleaner.finalize()
        self.assertEqual(
            parsers['hostname_map'].mapping.get('gibson.example.com'),
            hosts['gibson.example.com'])

    def test_an_fqdn_brings_its_domain_and_short_name_in_one_round(self):
        workdir = _workdir(self)
        cleaner, parsers = _in_place_cleaner(self, workdir, start=False)
        hosts = parsers['hostname_map'].mapping
        hosts.add('example.com')
        cleaner.start_allocation()
        with mock.patch.object(MapFile, 'lock', autospec=True,
                               side_effect=MapFile.lock) as lock:
            fqdn = hosts.get('acidburn.lab.example.com')
            self.assertEqual(lock.call_count, 1)
            # both were given in that round, and are found without another
            short, domain = hosts.get('acidburn'), hosts.get('lab.example.com')
            self.assertEqual(lock.call_count, 1)
        self.assertEqual(fqdn, f"{short}.{domain}")
        self.assertNotIn('acidburn', fqdn)
        cleaner.finalize()
        on_disk = self._entries(cleaner.opts.map_file)['hostname_map']
        for item, value in (('acidburn.lab.example.com', fqdn),
                            ('acidburn', short),
                            ('lab.example.com', domain)):
            self.assertEqual(on_disk[item], value)

    def test_prep_files_are_read_before_the_lock_is_taken(self):
        workdir = _workdir(self)
        cleaner, parsers = _in_place_cleaner(self, workdir, start=False,
                                             quiet=True)
        _write_tree(join(workdir, 'target'), {
            'etc/hosts': '10.0.0.1 gibson.ellingson.example gibson\n',
            'sos_commands/host/hostname_-f': 'gibson.ellingson.example\n',
            'var/log/audit/audit.log':
                'type=USER_LOGIN msg=audit(1): pid=1 uid=0 auid=1000 '
                'msg=\'op=login acct="zerocool" res=success\' '
                'UID="root" AUID="zerocool"\n',
            'sos_logs/sos.log': 'quiet\n',
        })
        cleaner.set_target_path(join(workdir, 'target'))
        read_in_round = {}
        get_content = SoSReportArchive.get_file_content

        def reading(archive, path):
            content = get_content(archive, path)
            if content:
                read_in_round[path] = cleaner.rounds.is_open
            return content

        # a directory holding sos_logs is a report
        with mock.patch.object(SoSReportArchive, 'get_file_content',
                               reading):
            cleaner.execute()
        cleaner.finalize()
        self.assertIn('etc/hosts', read_in_round)
        self.assertIn('var/log/audit/audit.log', read_in_round)
        self.assertEqual([path for path, held in read_in_round.items()
                          if held], [])
        # what the files held was still given its values in a round
        hosts = self._entries(cleaner.opts.map_file)['hostname_map']
        self.assertEqual(hosts['gibson'],
                         parsers['hostname_map'].mapping.get('gibson'))
        with open(cleaner.opts.map_file, encoding='utf-8') as mf:
            self.assertIn('zerocool',
                          json.load(mf)['maps']['username_map']['entries'])

    def test_no_update_leaves_an_unloadable_file_alone(self):
        workdir = _workdir(self)
        legacy = json.dumps({'hostname_map': {'plague.ellingson.net': 'h0'}})
        shared = join(workdir, 'legacy_mapping')
        with open(shared, 'w', encoding='utf-8') as mf:
            mf.write(legacy)
        _clean_in_place(self, {'etc/hosts': '10.0.0.1 phreak\n'},
                        map_file=shared, no_update=True)
        # no backup, however many runs there are, and nothing replaced
        self.assertEqual(os.listdir(workdir), ['legacy_mapping'])
        self.assertEqual(_content(shared), legacy)

    def test_no_update_creates_no_lock(self):
        workdir = _workdir(self)
        cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                       no_update=True, quiet=True)
        _write_tree(join(workdir, 'target'),
                    {'etc/hosts': '10.0.0.1 phreak\n'})
        cleaner.set_target_path(join(workdir, 'target'))
        cleaner.execute()
        cleaner.obfuscate_string('10.0.0.7')
        cleaner.finalize()
        self.assertEqual(os.listdir(join(workdir, 'cleaner')), [])
        self.assertFalse(cleaner.rounds.file_updated)

    @unittest.skipIf(os.getuid() == 0, 'root can write anywhere')
    def test_unwritable_mapping_file_is_left_alone(self):
        workdir = _workdir(self)
        cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                       quiet=True)
        os.chmod(join(workdir, 'cleaner'), 0o500)
        self.addCleanup(os.chmod, join(workdir, 'cleaner'), 0o700)
        _write_tree(join(workdir, 'target'),
                    {'etc/hosts': '10.0.0.1 phreak\n'})
        cleaner.set_target_path(join(workdir, 'target'))
        with self.assertLogs('sos', level='ERROR') as logs:
            map_path, _ = cleaner.execute()
        # and the run says so again at its end
        with self.assertLogs('sos_ui', level='WARNING') as said:
            cleaner.finalize()
        self.assertTrue(any('Could not update mapping config file' in line
                            for line in logs.output))
        self.assertIn('was not updated with this run', said.output[-1])
        self.assertIn('could not be locked or written', said.output[-1])
        self.assertNotIn('Clean the original report again', said.output[-1])
        self.assertEqual(os.listdir(join(workdir, 'cleaner')), [])
        self.assertFalse(cleaner.rounds.file_updated)
        with open(map_path, encoding='utf-8') as mf:
            self.assertIn('10.0.0.1',
                          json.load(mf)['maps']['ip_map']['entries'])

    def test_a_full_or_failing_disk_at_a_commit_is_named(self):
        real_write = MapFile.write
        for code in (errno.ENOSPC, errno.EIO):
            with self.subTest(code=errno.errorcode[code]):
                workdir = _workdir(self)
                cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                               quiet=True)
                _write_tree(join(workdir, 'target'),
                            {'etc/hosts': '10.0.0.1 phreak\n'})
                cleaner.set_target_path(join(workdir, 'target'))

                def full(map_file, sections, path=None, extra=None, *,
                         failure=code):
                    if path is None:
                        raise OSError(failure, os.strerror(failure),
                                      map_file.path)
                    return real_write(map_file, sections, path, extra)

                with mock.patch.object(MapFile, 'write', full), \
                        self.assertLogs('sos', level='ERROR'):
                    map_path, _ = cleaner.execute()
                with self.assertLogs('sos_ui', level='WARNING') as said:
                    cleaner.finalize()
                self.assertIn(f"was not updated with this run's values, as "
                              f"updating it failed: {os.strerror(code)}. "
                              f"Later runs", said.output[-1])
                self.assertNotIn('could not be locked or written',
                                 said.output[-1])
                self.assertFalse(cleaner.rounds.file_updated)
                self.assertTrue(os.path.isfile(map_path))

    def test_a_run_that_refuses_another_runs_entries_says_so(self):
        cleaner, parsers = _in_place_cleaner(self, _workdir(self))
        other, others = _in_place_cleaner(self, _workdir(self),
                                          map_file=cleaner.opts.map_file)
        with other.rounds.locked():
            given = others['ip_map'].mapping.get('203.0.113.1')
        other.finalize()
        # a real item of this run, which the other run gave out as a value
        parsers['ip_map'].mapping.reserve([given])
        with self.assertLogs('sos', level='ERROR'):
            with cleaner.rounds.locked():
                parsers['ip_map'].mapping.get('192.0.2.77')
        self.assertTrue(cleaner.rounds.refused)
        with self.assertLogs('sos_ui', level='WARNING') as said:
            cleaner.finalize()
        self.assertIn('another run this run cannot take in. Later runs',
                      said.output[-1])
        self.assertIn('Clean the original report again', said.output[-1])
        self.assertNotIn('203.0.113.1', '\n'.join(said.output))
        self.assertNotIn('192.0.2.77', _content(cleaner.opts.map_file))


class RealItemValueTests(_ArchiveFixture, unittest.TestCase):
    """No obfuscated value given is itself a real item of the run, so two
    different items never read as one in what is written"""

    def test_real_hosts_named_like_values_keep_apart(self):
        _map = SoSHostnameMap()
        _map.add('ellingson.com')
        names = [f'{name}.ellingson.com' for name in
                 ('host1', 'host2', 'host0', 'gibson')]
        _map.reserve(names)
        given = [_map.get(name).split('.')[0] for name in names]
        self.assertEqual(given, ['host3', 'host4', 'host5', 'host6'])
        self.assertFalse(set(given) & set(_map.hosts))

    def test_item_is_never_given_itself(self):
        # without being told of anything ahead
        self.assertEqual(SoSIPMap().get('98.0.0.1'), '98.0.0.2')
        hosts = SoSHostnameMap()
        hosts.add('ellingson.com')
        self.assertEqual(hosts.get('host0.ellingson.com'),
                         'host1.obfuscateddomain0.com')
        self.assertEqual(SoSKeywordMap().get('obfuscatedword0'),
                         'obfuscatedword1')

    def test_counter_maps_skip_reserved_items(self):
        users = SoSUsernameMap()
        users.reserve(['obfuscateduser0', 'obfuscateduser2', 'zerocool'])
        self.assertEqual(users.get('zerocool'), 'obfuscateduser1')
        self.assertEqual(users.get('crashoverride'), 'obfuscateduser3')
        words = SoSKeywordMap()
        words.reserve(['obfuscatedword0'])
        self.assertEqual(words.get('davinci'), 'obfuscatedword1')
        # and more in a row than Python's recursion limit: the item still
        # gets a value and is not left as written
        for _map, prefix in ((users, 'obfuscateduser'),
                             (words, 'obfuscatedword')):
            _map.reserve([f'{prefix}{n}' for n in range(5000)])
            self.assertEqual(_map.get('cereal'), f'{prefix}5000')

    def test_addresses_skip_reserved_items(self):
        ip_map = SoSIPMap()
        ip_map.reserve(['98.0.0.1', '98.0.0.3/24', '10.1.1.1'])
        self.assertEqual(ip_map.get('10.1.1.1'), '98.0.0.2')
        self.assertEqual(ip_map.get('10.1.1.2'), '98.0.0.4')
        # a host placed in a fake network skips a real address there too
        net = SoSIPMap()
        fake_net = ip_network(net.get('10.20.30.0/24'))
        first = str(fake_net.network_address + 1)
        net.reserve([first])
        self.assertEqual(net.get('10.20.30.7'),
                         str(fake_net.network_address + 2))
        ipv6 = SoSIPv6Map()
        plain = SoSIPv6Map().get('2001:db8:1::5')
        ipv6.reserve([plain.upper()])
        self.assertNotEqual(ipv6.get('2001:db8:1::5'), plain)

    def test_reserved_items_survive_a_fold_in(self):
        _map = SoSUsernameMap()
        _map.reserve(['obfuscateduser0'])
        _map.fold_in({'version': 1, 'entries': {'joey': 'obfuscateduser3'}})
        self.assertEqual(_map.get('zerocool'), 'obfuscateduser4')
        self.assertEqual(_map.get('acidburn'), 'obfuscateduser5')
        _map.reserve(['obfuscateduser6'])
        _map.fold_in({'version': 1, 'entries': {}})
        self.assertEqual(_map.get('cereal'), 'obfuscateduser7')

    def test_round_gives_no_value_that_is_an_item_of_the_round(self):
        result = ScanResult()
        found = {
            'hostname_map': ['host1.example.com', 'host0.example.com',
                             'gibson.example.com'],
            'ip_map': ['10.9.8.7', '98.0.0.2', '98.0.0.1'],
        }
        for key, items in found.items():
            for num, item in enumerate(items):
                result.add(key, item, (f"file{num:03}", 1, 0))
        cleaner = self._cleaner(tempfile.mkdtemp(), start=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(cleaner.tmpdir))
        cleaner.rounds.allocate(result)
        maps = {p.map_file_key: p.mapping for p in cleaner.parsers}
        hosts = maps['hostname_map'].hosts
        self.assertEqual(hosts, {'host1': 'host2', 'host0': 'host3',
                                 'gibson': 'host4'})
        addresses = maps['ip_map'].dataset
        self.assertEqual(sorted(addresses.values()),
                         ['98.0.0.3', '98.0.0.4', '98.0.0.5'])
        self.assertFalse(set(addresses) & set(addresses.values()))

    def test_prep_items_of_every_archive_are_reserved_first(self):
        _, parsers, cleaned = _clean_in_place(self, {
            'sos_logs/sos.log': '',
            'sos_commands/host/hostname_-f': 'host1.ellingson.com\n',
            'etc/hosts': '10.1.1.1 host1.ellingson.com host1\n'
                         '10.1.1.2 host0.ellingson.com host0\n',
            'var/log/messages': 'host1 pinged host0 and gibson\n',
        }, jobs=1)
        hosts = parsers['hostname_map'].mapping.hosts
        self.assertEqual(hosts, {'host1': 'host2', 'host0': 'host3'})
        self.assertEqual(cleaned['var/log/messages'],
                         'host2 pinged host3 and gibson\n')


class NotedItemTests(_ArchiveFixture, unittest.TestCase):
    """An address right after a host's name and a dot, as rsyslog's
    remote/<host>.<address>.log writes it, is given its value after the
    round, once the words a map keeps as words are settled, where the
    name is one the run replaces; after any other name, or one kept as a
    word, it stays as written, as versions are written so."""

    HOSTS = ('10.44.16.50 jumpbox.ellingson.com jumpbox\n'
             '10.44.16.51 web-1.ellingson.com web-1\n'
             '10.44.16.52 proxy.ellingson.com proxy\n'
             '10.44.16.53 foreman.ellingson.com foreman\n')

    def _clean(self, lines, names=(), **opts):
        """Clean a report holding ``lines`` and files named ``names``;
        return its maps, the files as cleaned and the misses of pass two.
        """
        files = {'sos_logs/sos.log': '', 'etc/hosts': self.HOSTS,
                 # the foreman plugin ran, so 'foreman' is kept as a word
                 'sos_commands/foreman/foreman-debug': 'done\n',
                 'var/log/rsyslog.log': ''.join(f"{line}\n"
                                                for line in lines)}
        for name in names:
            files[f"var/log/remote/{name}"] = 'quiet\n'
        with mock.patch.object(ArchiveRun, 'report_misses', autospec=True,
                               side_effect=ArchiveRun.report_misses) as told:
            _, parsers, cleaned = _clean_in_place(self, files, jobs=1, **opts)
        maps = {key: parser.mapping for key, parser in parsers.items()}
        misses = {key: found for key, found in told.call_args.args[1].items()
                  if found}
        return maps, cleaned['var/log/rsyslog.log'].splitlines(), cleaned, \
            misses

    def test_an_address_after_a_host_name_is_replaced(self):
        maps, lines, cleaned, misses = self._clean((
            'writing /var/log/remote/jumpbox.81.169.9.12.log',
            'writing /var/log/remote/jumpbox.ellingson.com.81.169.9.13.log',
            'peer web-1.81.169.9.14 up',
            'from ip-jumpbox.81.169.9.15:514'),
            names=('jumpbox.81.169.9.17.log',))
        hosts, ips = maps['hostname_map'], maps['ip_map']
        host = hosts.known('jumpbox')
        values = {address: ips.known(address) for address in (
            '81.169.9.12', '81.169.9.13', '81.169.9.14', '81.169.9.15',
            '81.169.9.17')}
        self.assertNotIn(None, values.values())
        self.assertEqual(lines, [
            f"writing /var/log/remote/{host}.{values['81.169.9.12']}.log",
            f"writing /var/log/remote/"
            f"{hosts.known('jumpbox.ellingson.com')}."
            f"{values['81.169.9.13']}.log",
            f"peer {hosts.known('web-1')}.{values['81.169.9.14']} up",
            f"from ip-{host}.{values['81.169.9.15']}:514"])
        self.assertIn(f"var/log/remote/{host}.{values['81.169.9.17']}.log",
                      cleaned)
        self.assertEqual(misses, {})

    def test_after_a_name_kept_as_a_word_or_no_host_it_stays(self):
        kept = ('proxy.81.169.9.20 up', 'foreman.81.169.9.21 up',
                'libfoo.so.81.169.9.23')
        # a host's short name heads a name in a domain the run does not
        # know: that name is no host the run replaces
        unknown = 'jumpbox.example.net.81.169.9.25 up'
        versions = ('firmware-version: jumpbox.5.14.0.1',
                    'jumpbox.5.14.0.2-rc1',
                    'iwl1000-firmware-1:jumpbox.39.31.5.1-119.fc34')
        maps, lines, _, misses = self._clean(
            kept + versions + ('proxy.ellingson.com.81.169.9.22 up',
                               unknown))
        ips = maps['ip_map']
        # a held name, one a plugin that ran names, no host's name
        self.assertEqual(lines[:3], list(kept))
        for address in ('81.169.9.20', '81.169.9.21', '81.169.9.23',
                        '81.169.9.25', '5.14.0.1', '5.14.0.2', '39.31.5.1'):
            with self.subTest(address=address):
                self.assertIsNone(ips.known(address))
        for line, version in zip(lines[3:6], ('5.14.0.1', '5.14.0.2',
                                              '39.31.5.1')):
            self.assertIn(f".{version}", line)
            self.assertNotIn('jumpbox', line)
        # the full name of a host whose short name is held is no word
        full = maps['hostname_map'].known('proxy.ellingson.com')
        self.assertEqual(lines[6],
                         f"{full}.{ips.known('81.169.9.22')} up")
        self.assertTrue(lines[7].endswith('.example.net.81.169.9.25 up'))
        self.assertEqual(misses, {})

    def test_a_held_name_given_as_a_keyword_is_a_host_name(self):
        maps, lines, _, misses = self._clean(
            ('proxy.81.169.9.20 up', 'secretbox.81.169.9.24 up'),
            keywords=['proxy', 'secretbox'])
        ips = maps['ip_map']
        self.assertIsNotNone(ips.known('81.169.9.20'))
        self.assertNotIn('81.169.9.20', lines[0])
        self.assertNotIn('proxy', lines[0])
        # a name only the keywords replace names no host
        self.assertIsNone(ips.known('81.169.9.24'))
        self.assertTrue(lines[1].endswith('.81.169.9.24 up'))
        self.assertEqual(misses, {})

    def test_the_round_gives_its_own_values_as_without_them(self):
        def give(noted):
            result = ScanResult()
            result.add('hostname_map', 'jumpbox.example.com', ('b', 1, 0))
            result.add('ip_map', '10.20.30.5', ('c', 1, 0))
            result.add('ip_map', '10.20.30.0/24', ('d', 1, 0))
            for position, (address, name) in enumerate(noted):
                result.note('ip_map', address, ('a', position, 0), name)
            cleaner = self._cleaner(tempfile.mkdtemp(), start=True)
            self.addCleanup(shutil.rmtree, os.path.dirname(cleaner.tmpdir))
            cleaner.rounds.allocate(result)
            added = cleaner.rounds.allocate_noted(result)
            return {p.map_file_key: p.mapping
                    for p in cleaner.parsers}['ip_map'], added

        plain, _ = give(())
        ips, added = give((('81.169.9.12', 'jumpbox'),
                           ('81.169.9.13', 'libfoo.so'),
                           ('10.20.30.6', 'jumpbox.example.com'),
                           ('81.169.9.14', 'mail')))
        for item in ('10.20.30.5', '10.20.30.0/24'):
            self.assertEqual(ips.known(item), plain.known(item))
        self.assertEqual(added, {'ip_map': {'81.169.9.12': ('a', 0, 0),
                                            '10.20.30.6': ('a', 2, 0)}})
        self.assertIn(ip_address(ips.known('10.20.30.6')),
                      ip_network(ips.known('10.20.30.0/24')))
        self.assertIsNone(ips.known('81.169.9.13'))
        self.assertIsNone(ips.known('81.169.9.14'))

    def test_no_value_is_one_that_may_be_an_item_after_the_round(self):
        result = ScanResult()
        result.add('ip_map', '81.169.9.30', ('b', 1, 0))
        result.add('ip_map', '81.169.9.31', ('c', 1, 0))
        cleaner = self._cleaner(tempfile.mkdtemp(), start=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(cleaner.tmpdir))
        cleaner.rounds.allocate(result)
        ips = {p.map_file_key: p.mapping for p in cleaner.parsers}['ip_map']
        first = ips.known('81.169.9.30')
        # the value the round gave first, written after no host's name
        noted = ScanResult()
        noted.add('ip_map', '81.169.9.30', ('b', 1, 0))
        noted.add('ip_map', '81.169.9.31', ('c', 1, 0))
        noted.note('ip_map', first, ('a', 1, 0), 'libfoo.so')
        cleaner = self._cleaner(tempfile.mkdtemp(), start=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(cleaner.tmpdir))
        cleaner.rounds.allocate(noted)
        cleaner.rounds.allocate_noted(noted)
        ips = {p.map_file_key: p.mapping for p in cleaner.parsers}['ip_map']
        self.assertNotIn(first, ips.dataset.values())
        self.assertIsNone(ips.known(first))
