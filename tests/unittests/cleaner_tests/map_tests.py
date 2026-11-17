# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import os
import tempfile
import unittest
from ipaddress import ip_address, ip_interface, ip_network
from os.path import join
from unittest import mock

import sos.policies
from sos.cleaner.mapfile import FORMAT
from sos.cleaner.parsers.mac_parser import SoSMacParser
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.mac_map import SoSMacMap
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map
from sos.cleaner.mappings.username_map import SoSUsernameMap


class CleanerMapTests(unittest.TestCase):

    def setUp(self):
        workdir = join(sos.policies.load().get_tmp_dir(None),
                       'sos_avocado_testing')
        self.mac_map = SoSMacMap(workdir)
        self.ip_map = SoSIPMap(workdir)
        self.host_map = SoSHostnameMap(workdir)
        self.host_map.sanitize_item('redhat.com')
        self.kw_map = SoSKeywordMap(workdir)
        self.ipv6_map = SoSIPv6Map(workdir)
        # required for test_hostname_concurrently* tests
        self.host_parser = SoSHostnameParser(config={}, workdir=workdir)
        self.host_parser.mapping.add('foobar.com')

    def test_mac_map_obfuscate_valid_v4(self):
        _test = self.mac_map.get('12:34:56:78:90:ab')
        self.assertNotEqual(_test, '12:34:56:78:90:ab')

    def test_mac_map_obfuscate_valid_v6(self):
        _test = self.mac_map.get('12:34:56:ff:fe:78:90:ab')
        self.assertNotEqual(_test, '12:34:56:ff:fe:78:90:ab')

    def test_mac_map_obfuscate_valid_v6_quad(self):
        _test = self.mac_map.get('1234:56ff:fe78:90ab')
        self.assertNotEqual(_test, '1234:56ff:fe78:90ab')

    def test_mac_map_skip_ignores(self):
        _test = self.mac_map.get('ff:ff:ff:ff:ff:ff')
        self.assertEqual(_test, 'ff:ff:ff:ff:ff:ff')

    def test_mac_map_avoid_duplicate_obfuscation(self):
        _test = self.mac_map.get('ab:cd:ef:fe:dc:ba')
        _dup = self.mac_map.get(_test)
        self.assertEqual(_test, _dup)

    def test_map_value_set_tracks_inserts(self):
        # private workdir: the items added here must not reach the cache the
        # other tests in this class share
        with tempfile.TemporaryDirectory() as workdir:
            mac_map = SoSMacMap(workdir)
            ip_map = SoSIPMap(workdir)
            host_map = SoSHostnameMap(workdir)
            kw_map = SoSKeywordMap(workdir)
            ipv6_map = SoSIPv6Map(workdir)
            for _map in (mac_map, ip_map, host_map, kw_map, ipv6_map):
                _map.insert_to_dataset('plague', 'razor')
                self.assertTrue(_map.value_known('razor'))
            for _map in (mac_map, ip_map, host_map, kw_map):
                _map.load_config({'blade': 'phreak'})
                self.assertTrue(_map.value_known('phreak'))
            ipv6_map.load_config({'fd73:2::/64': {
                'obfuscated': '534f:7302::/64',
                'hosts': {'fd73:2::5': '534f:7302::5'}
            }})
            self.assertTrue(ipv6_map.value_known('534f:7302::/64'))
            self.assertTrue(ipv6_map.value_known('534f:7302::5'))
            for _map, item in ((mac_map, 'de:ad:be:ef:ca:fe'),
                               (ip_map, '10.73.1.1'),
                               (host_map, 'acidburn.gibson.example.com'),
                               (kw_map, 'cerealkiller'),
                               (ipv6_map, 'fd73::1')):
                _ob = _map.add(item)
                self.assertNotEqual(_ob, item)
                self.assertTrue(_map.value_known(_ob))
                self.assertTrue(_map.ignore_item(_ob))

    def test_ip_value_known_with_or_without_prefix(self):
        self.ip_map.insert_to_dataset('10.73.2.0/24', '100.73.2.0/24')
        self.assertTrue(self.ip_map.value_known('100.73.2.0'))
        self.assertTrue(self.ip_map.value_known('100.73.2.0/24'))
        self.assertTrue(self.ip_map.ip_in_dataset(
            ip_interface('100.73.2.0/24')))
        self.assertFalse(self.ip_map.value_known('100.73.2.1'))

    def test_ip_map_obfuscate_v4_with_cidr(self):
        _test = self.ip_map.get('192.168.1.0/24')
        self.assertNotEqual(_test, '192.168.1.0/24')

    def test_ip_map_obfuscate_no_cidr(self):
        _test = self.ip_map.get('192.168.2.2')
        self.assertNotEqual(_test, '192.168.2.2')

    def test_ip_map_obfuscate_same_subnet(self):
        _net = ip_interface(self.ip_map.get('192.168.3.0/24'))
        _test = ip_interface(self.ip_map.get('192.168.3.1'))
        self.assertTrue(_test.ip in _net.network)

    def test_ip_map_get_same_with_or_without_cidr(self):
        _hostwsub = self.ip_map.get('192.168.4.1/24')
        _hostnosub = self.ip_map.get('192.168.4.1')
        self.assertEqual(_hostwsub.split('/')[0], _hostnosub)

    def test_ip_map_bare_lookup_exact_key(self):
        host10 = self.ip_map.add('10.73.4.10/24').split('/')[0]
        # same host without its netmask resolves to the same fake address
        self.assertEqual(self.ip_map.get('10.73.4.10'), host10)
        # a different host that is a string prefix of it must not
        _test = self.ip_map.get('10.73.4.1')
        self.assertNotEqual(_test.split('/')[0], host10)
        self.assertNotEqual(ip_interface(_test).ip, ip_interface(host10).ip)

    def test_ip_skip_ignores(self):
        _test = self.ip_map.get('127.0.0.1')
        self.assertEqual(_test, '127.0.0.1')

    def test_ip_skip_multicast(self):
        for addr in ('224.0.0.1', '224.0.0.251', '239.255.255.250'):
            _test = self.ip_map.get(addr)
            self.assertEqual(_test, addr,
                             f'Multicast address {addr} was incorrectly '
                             f'obfuscated to {_test}')

    def test_hostname_obfuscate_domain_options(self):
        _test = self.host_map.get('www.redhat.com')
        self.assertNotEqual(_test, 'www.redhat.com')

    def test_hostname_obfuscate_same_item(self):
        _test1 = self.host_map.get('example.redhat.com')
        _test2 = self.host_map.get('example.redhat.com')
        self.assertEqual(_test1, _test2)

    def test_hostname_obfuscate_just_domain(self):
        _test = self.host_map.get('redhat.com')
        self.assertNotEqual(_test, 'redhat.com')

    def test_hostname_concurrently_obfuscate_non_loaded_domain(self):
        # the domain was added through another map instance in setUp;
        # a map learns of it the way a concurrent worker does, by
        # reloading the shared cache directory
        self.host_map.load_entries()
        _test = self.host_map.get('foobar.com')
        self.assertNotEqual(_test, 'foobar.com')

    def test_hostname_concurrently_obfuscate_non_loaded_fqdn(self):
        # the domain was added through another map instance in setUp;
        # a map learns of it the way a concurrent worker does, by
        # reloading the shared cache directory
        self.host_map.load_entries()
        _test = self.host_map.get('example.foobar.com')
        self.assertNotEqual(_test, 'example.foobar.com')

    def test_hostname_map_state_is_per_instance(self):
        # domains and hosts learned by one map must not leak into another
        # map in the same process through shared class attributes
        with tempfile.TemporaryDirectory() as first_dir, \
                tempfile.TemporaryDirectory() as second_dir:
            first = SoSHostnameMap(first_dir)
            first.sanitize_item('plague.ellingson.net')
            second = SoSHostnameMap(second_dir)
            self.assertIn('ellingson', first._domains)
            self.assertNotIn('ellingson', second._domains)
            self.assertNotIn('plague', second.hosts)
            self.assertFalse(
                second.domain_name_in_loaded_domains('razor.ellingson.net'))

    def test_hostname_domain_match_on_label_boundary(self):
        self.host_map.sanitize_item('gibson.net')
        for name in ('us-agibson.map.gz', 'thegibson.ko.xz',
                     'graphical-session.target.wants'):
            self.assertEqual(self.host_map.get(name), name)
        self.assertNotIn('map', self.host_map._domains)
        self.assertNotEqual(self.host_map.get('plague.gibson.net'),
                            'plague.gibson.net')
        self.assertNotEqual(self.host_map.get('razor.sub.gibson.net'),
                            'razor.sub.gibson.net')

    def test_hostname_domain_match_requires_known_tld(self):
        # with centos.org loaded, names that end on a 'centos' label but
        # carry a different tail are file names or D-Bus names, not hosts
        self.host_map.sanitize_item('centos.org')
        self.host_map.sanitize_item('fedoraproject.org')
        for name in ('chrony.conf.centos.tmpl', 'hosts.centos.tmpl',
                     'org.fedoraproject.Anaconda.Boss',
                     'dbus-org.fedoraproject.FirewallD1.service',
                     'build.centos.txt'):
            self.assertEqual(self.host_map.get(name), name)
        self.assertNotIn('conf.centos', self.host_map._domains)
        self.assertNotIn('org.fedoraproject', self.host_map._domains)
        self.assertNotIn('org', self.host_map.hosts)
        # the same labels with the loaded top-level domain are still hosts
        self.assertNotEqual(self.host_map.get('mirrors.centos.org'),
                            'mirrors.centos.org')
        self.assertNotEqual(self.host_map.get('koji.stg.fedoraproject.org'),
                            'koji.stg.fedoraproject.org')
        # a domain seen with two top-level domains accepts both
        self.host_map.sanitize_item('gibson.net')
        self.host_map.sanitize_item('gibson.org')
        self.assertNotEqual(self.host_map.get('plague.gibson.org'),
                            'plague.gibson.org')
        self.assertEqual(self.host_map.get('plague.gibson.io'),
                         'plague.gibson.io')

    def test_hostname_dotted_regex_item_escaping(self):
        reg = self.host_map.get_regex_result('192.168.7.100')
        self.assertTrue(reg.search('ping 192.168.7.100 ok'))
        self.assertTrue(reg.search('ping 192_168_7_100 ok'))
        self.assertFalse(reg.search('ping 192x168x7x100 ok'))

    def test_hostname_counter_numeric_sort(self):
        # host9 sorts above host11 as a string; the counter must not
        # restart at 10 and hand out duplicates
        self.host_map.hosts = {f'h{i}': f'host{i}' for i in range(12)}
        self.host_map.set_initial_counts()
        self.assertEqual(self.host_map.host_count, 12)
        self.assertEqual(self.host_map.sanitize_short_name('zerocool'),
                         'host12')

    def test_hostname_domain_counter_numeric_sort(self):
        self.host_map._domains = {
            f'd{i}': f'obfuscateddomain{i}' for i in range(13)
        }
        self.host_map.set_initial_counts()
        self.assertEqual(self.host_map.domain_count, 13)
        self.assertEqual(self.host_map._new_obfuscated_domain('gibson'),
                         'obfuscateddomain13')

    def test_keyword_single(self):
        _test = self.kw_map.get('foobar')
        self.assertEqual(_test, 'obfuscatedword0')

    def test_ipv6_obfuscate_global(self):
        _net = '2022:1104:abcd::'
        _ob_net = self.ipv6_map.get(_net)
        self.assertNotEqual(_net, _ob_net, 'Address was unchanged')
        self.assertTrue(_ob_net.startswith('534f'),
                        'Global address does not start with identifier')
        _host = '2022:1104:abcd::1234'
        _ob_host = self.ipv6_map.get(_host)
        self.assertNotEqual(_host, _ob_host, 'Host address was unchanged')
        self.assertIn(ip_address(_ob_host),
                      ip_network(f'{_ob_net}/64'),
                      'Fake host not in the fake network')

    def test_ipv6_link_local(self):
        _test = 'fe80::1234'
        _ob_test = self.ipv6_map.get(_test)
        self.assertTrue(_ob_test.startswith('fe80'),
                        'Link-local identifier not maintained')
        self.assertEqual(_test, _ob_test, 'Device address was changed')

    def test_ipv6_private(self):
        _net = 'fd00:abcd::'
        _host = 'fd00:abcd::1234'
        _ob_net = self.ipv6_map.get(_net).split('/')[0]
        _ob_host = self.ipv6_map.get(_host)
        self.assertTrue(_ob_net.startswith('fd53'),
                        'Private network does not start with identifier')
        self.assertTrue(_ob_host.startswith(_ob_net),
                        'Private address not in same network')
        self.assertNotEqual(_net, _ob_net, 'Private network was unchanged')

    def test_ipv6_short_network(self):
        _net = 'ff02::'
        _ob_net = self.ipv6_map.get(_net)
        self.assertTrue(_ob_net.startswith(('53', '54')),
                        f'Short network does not start with identifier: '
                        f'{_ob_net}')

    def test_ipv6_consistent_obfuscation(self):
        _test = '2022:1104:abcd::ef09'
        _new = self.ipv6_map.get(_test)
        _second = self.ipv6_map.get(_test)
        self.assertEqual(_new, _second,
                         "Same address produced two different results")

    def test_ipv6_global_no_collision(self):
        """Tests that generating more than 256 global network obfuscations does
        not produce any repeats"""
        _nets = []
        for i in range(1, 300):
            _nets.append(self.ipv6_map.get(f"f{i:03}::abcd"))
        # if there are any duplicates, then the length of the set will not
        # match
        self.assertTrue(len(set(_nets)) == len(_nets),
                        "Duplicate global network obfuscations produced")
        for _net in _nets:
            self.assertTrue(_net.startswith('534f:'), _net)
            ip_address(_net)


class MapSectionTests(unittest.TestCase):
    """Loading and exporting a map's section of the mapping file"""

    mac_section = {
        'version': 1,
        'entries': {'de:ad:be:ef:ca:fe': '53:4f:53:00:00:aa',
                    'ca:fe:ba:be:00:01': '53:4f:53:00:00:bb'},
    }

    def test_map_section_loads_entries(self):
        with tempfile.TemporaryDirectory() as workdir:
            mac_map = SoSMacMap(workdir, config=self.mac_section)
            self.assertFalse(mac_map.section_discarded)
            self.assertEqual(mac_map.dataset, self.mac_section['entries'])
            self.assertTrue(mac_map.value_known('53:4f:53:00:00:bb'))
            self.assertEqual(mac_map.export_section(), self.mac_section)

    def test_map_section_loads_before_cache_replay(self):
        # an item in both the file and the cache keeps the file's value
        with tempfile.TemporaryDirectory() as workdir:
            first = SoSMacMap(workdir)
            cached = first.get('de:ad:be:ef:ca:fe')
            self.assertNotEqual(cached, '53:4f:53:00:00:aa')
            second = SoSMacMap(workdir, config=self.mac_section)
            self.assertEqual(second.dataset['de:ad:be:ef:ca:fe'],
                             '53:4f:53:00:00:aa')

    def test_map_section_version_mismatch_discards(self):
        with tempfile.TemporaryDirectory() as workdir:
            cache = join(workdir, 'cleaner_cache', 'sosmacmap')
            os.makedirs(cache)
            with open(join(cache, '1'), 'w', encoding='utf-8') as cf:
                cf.write('de:ad:be:ef:ca:fe')
            section = dict(self.mac_section, version=99)
            mac_map = SoSMacMap(workdir, config=section)
            self.assertTrue(mac_map.section_discarded)
            self.assertIn('99', mac_map.section_error)
            self.assertEqual(mac_map.dataset, {})
            self.assertFalse(mac_map.value_known('53:4f:53:00:00:aa'))
            # the discarded values' cache went aside, not into the map
            self.assertTrue(mac_map.cache_backup_path.endswith(
                '.mismatch.bak'))
            self.assertTrue(os.path.exists(join(mac_map.cache_backup_path,
                                                '1')))
            self.assertEqual(os.listdir(cache), [])

    def test_map_section_malformed_discards(self):
        with tempfile.TemporaryDirectory() as workdir:
            for bad in ({'version': 1}, ['de:ad:be:ef:ca:fe'], 'x',
                        {'version': 1, 'entries': 'de:ad:be:ef:ca:fe'}):
                mac_map = SoSMacMap(workdir, config=bad)
                self.assertTrue(mac_map.section_discarded, bad)
                self.assertEqual(mac_map.section_error, 'malformed section')
                self.assertEqual(mac_map.dataset, {})

    def test_map_section_upgrade_hook_migrates(self):
        class UpgradingKeywordMap(SoSKeywordMap):
            version = 2

            def upgrade(self, section):
                if section.get('version') != 1:
                    return None
                return {
                    'version': 2,
                    'entries': {k: v.upper()
                                for k, v in section['entries'].items()},
                }

        with tempfile.TemporaryDirectory() as workdir:
            kw_map = UpgradingKeywordMap(workdir, config={
                'version': 1,
                'entries': {'cerealkiller': 'obfuscatedword0',
                            'phantomphreak': 'obfuscatedword1'},
            })
            self.assertFalse(kw_map.section_discarded)
            self.assertEqual(kw_map.dataset['cerealkiller'],
                             'OBFUSCATEDWORD0')
            self.assertTrue(kw_map.value_known('OBFUSCATEDWORD1'))
            self.assertEqual(kw_map.export_section()['version'], 2)
            stale = UpgradingKeywordMap(workdir, config={'version': 0,
                                                         'entries': {}})
            self.assertTrue(stale.section_discarded)

    def test_parser_loads_only_its_section(self):
        config = {
            'format': FORMAT,
            'mac_map': self.mac_section,
            'hostname_map': {'version': 99,
                             'entries': {'razor.gibson.net': 'host0'}},
        }
        with tempfile.TemporaryDirectory() as workdir:
            mac_parser = SoSMacParser(config=config, workdir=workdir)
            host_parser = SoSHostnameParser(config=config, workdir=workdir)
            kw_parser = SoSKeywordParser(config=config, workdir=workdir)
            self.assertFalse(mac_parser.mapping.section_discarded)
            self.assertEqual(mac_parser.get_map_contents(), self.mac_section)
            self.assertTrue(host_parser.mapping.section_discarded)
            self.assertEqual(host_parser.mapping.dataset, {})
            self.assertFalse(kw_parser.mapping.section_discarded)
            self.assertEqual(kw_parser.get_map_contents(),
                             {'version': 1, 'entries': {}})

    def test_ipv6_section_round_trips(self):
        entries = {
            'fd73:2::/64': {
                'obfuscated': '534f:7302::/64',
                'hosts': {'fd73:2::5': '534f:7302::5',
                          'fd73:2::6': '534f:7302::6'},
            },
            '2620:52:0:2d80::/64': {
                'obfuscated': '534f:1:2:3::/64',
                'hosts': {},
            },
        }
        with tempfile.TemporaryDirectory() as workdir:
            ipv6_map = SoSIPv6Map(workdir, config={'version': 1,
                                                   'entries': entries})
            self.assertTrue(ipv6_map.value_known('534f:7302::6'))
            self.assertTrue(ipv6_map.value_known('534f:1:2:3::/64'))
            self.assertEqual(ipv6_map.export_entries(), entries)
            self.assertEqual(ipv6_map.get('fd73:2::5'), '534f:7302::5')
            parser = SoSIPv6Parser(
                config={'ipv6_map': {'version': 1, 'entries': entries}},
                workdir=workdir)
            self.assertEqual(parser.get_map_contents()['entries'], entries)


class MapInstanceStateTests(unittest.TestCase):
    """Every map keeps its state per instance, so two maps in one process
    share nothing and the same input gives the same output in each"""

    def _pair(self, cls, workdirs):
        return cls(workdirs[0]), cls(workdirs[1])

    def test_ip_map_state_is_per_instance(self):
        with tempfile.TemporaryDirectory() as one, \
                tempfile.TemporaryDirectory() as two:
            first, second = self._pair(SoSIPMap, (one, two))
            net = first.get('10.13.37.0/24')
            single = first.get('192.0.2.7')
            self.assertEqual(second._networks, {})
            # an independent map walks the same sequence from the start
            self.assertEqual(second.get('172.31.0.0/16').split('/')[0],
                             net.split('/')[0])
            self.assertEqual(second.get('198.51.100.9'), single)

    def test_ip_map_bad_item_is_ignored_per_instance(self):
        with tempfile.TemporaryDirectory() as one, \
                tempfile.TemporaryDirectory() as two:
            first, second = self._pair(SoSIPMap, (one, two))
            skips = list(SoSIPMap.ignore_matches)
            with self.assertRaises(ValueError):
                first.sanitize_item('plague.thegibson')
            self.assertEqual(first.add('plague.thegibson'),
                             'plague.thegibson')
            self.assertTrue(first.ignore_item('plague.thegibson'))
            self.assertEqual(first.get('plague.thegibson'),
                             'plague.thegibson')
            self.assertNotIn('plague.thegibson', first.dataset)
            # the failure is remembered by this map, not by the class
            self.assertEqual(SoSIPMap.ignore_matches, skips)
            self.assertFalse(second.ignore_item('plague.thegibson'))

    def test_ipv6_map_state_is_per_instance(self):
        with tempfile.TemporaryDirectory() as one, \
                tempfile.TemporaryDirectory() as two:
            first, second = self._pair(SoSIPv6Map, (one, two))
            # both networks are global unicast; 2001:db8::/32 would be
            # classed as private by ipaddress and take the fd53 prefix
            net = first.get('2a02:6b8:1337::/64')
            host = first.get('2a02:6b8:1337::c0de')
            self.assertEqual(second.networks, {})
            self.assertEqual(second._net_cursor, {})
            self.assertEqual(len(second._occupied), 2)
            self.assertEqual(second.get('2a02:6b8:f00d::/64'), net)
            self.assertEqual(second.get('2a02:6b8:f00d::c0de'), host)
            self.assertEqual(len(first.networks), 1)

    def test_counter_maps_state_is_per_instance(self):
        cases = (
            (SoSMacMap, '52:54:00:ab:cd:ef', 'ob_hextets_cnt'),
            (SoSUsernameMap, 'zerocool', 'name_count'),
            (SoSKeywordMap, 'crashoverride', 'word_count'),
            (SoSHostnameMap, 'plague.ellingson.net', 'host_count'),
        )
        for cls, item, counter in cases:
            with tempfile.TemporaryDirectory() as one, \
                    tempfile.TemporaryDirectory() as two:
                first, second = self._pair(cls, (one, two))
                value = first.sanitize_item(item)
                self.assertNotEqual(value, item)
                self.assertNotEqual(getattr(first, counter), 0, cls.__name__)
                self.assertEqual(getattr(second, counter), 0, cls.__name__)
                self.assertEqual(second.sanitize_item(item), value,
                                 cls.__name__)


class MapLoadConfigTests(unittest.TestCase):
    """Maps rebuild their derived state and counters from a loaded section
    alone, without the cache directory"""

    def _hostname_section(self):
        entries = {}
        for i, name in enumerate(('zerocool', 'acidburn', 'cerealkiller',
                                  'phantomphreak', 'lordnikon', 'joey',
                                  'razor', 'blade', 'plague', 'thegibson',
                                  'dade', 'kate')):
            entries[name] = f'host{i}'
        entries['gibson.example.com'] = 'obfuscateddomain0.com'
        entries['zerocool.gibson.example.com'] = \
            'host0.obfuscateddomain0.com'
        entries['ellingson.net'] = 'obfuscateddomain1.net'
        entries['ellingson.org'] = 'obfuscateddomain1.org'
        entries['PLAGUE.ELLINGSON.NET'] = 'HOST8.OBFUSCATEDDOMAIN1.NET'
        entries['example.com'] = 'obfuscateddomain2.com'
        entries['xx.example.com'] = 'unknown.obfuscateddomain2.com'
        return {'version': 1, 'entries': entries}

    def test_hostname_load_config_rebuilds_state(self):
        with tempfile.TemporaryDirectory() as workdir:
            host_map = SoSHostnameMap(workdir,
                                      config=self._hostname_section())
            self.assertEqual(host_map.host_count, 12)
            self.assertEqual(host_map.domain_count, 3)
            self.assertEqual(host_map.hosts['plague'], 'host8')
            self.assertNotIn('xx', host_map.hosts)
            self.assertEqual(host_map._domains['gibson.example'],
                             'obfuscateddomain0')
            self.assertEqual(host_map._domain_tlds['ellingson'],
                             {'net', 'org'})
            # a new name under a loaded domain is found without the cache
            self.assertTrue(host_map.domain_name_in_loaded_domains(
                'crashoverride.gibson.example.com'))
            self.assertTrue(host_map.domain_name_in_loaded_domains(
                'razor.ellingson.org'))
            self.assertFalse(host_map.domain_name_in_loaded_domains(
                'razor.ellingson.io'))
            self.assertEqual(host_map.get('crashoverride.gibson.example.com'),
                             'host12.obfuscateddomain0.com')
            self.assertEqual(host_map.sanitize_item('newdomain.net'),
                             'obfuscateddomain3.net')
            # loaded pairs are returned as loaded
            self.assertEqual(host_map.get('zerocool.gibson.example.com'),
                             'host0.obfuscateddomain0.com')

    def test_mac_load_config_continues_counter(self):
        entries = {
            '52:54:00:00:00:01': '53:4f:53:00:00:01',
            '52:54:00:00:00:02': '53:4f:53:ff:fe:00:01:2c',
            '5254:00ff:fe00:0003': '534f:53ff:fe00:0105',
        }
        with tempfile.TemporaryDirectory() as workdir:
            mac_map = SoSMacMap(workdir, config={'version': 1,
                                                 'entries': entries})
            self.assertEqual(mac_map.ob_hextets_cnt, 0x12c)
            new = mac_map.get('de:ad:be:ef:ca:fe')
            self.assertEqual(new, '53:4f:53:00:01:2d')
            self.assertNotIn(new, entries.values())

    def test_username_and_keyword_load_config_continue_counters(self):
        cases = (
            (SoSUsernameMap, 'obfuscateduser', 'name_count'),
            (SoSKeywordMap, 'obfuscatedword', 'word_count'),
        )
        for cls, prefix, counter in cases:
            entries = {'zerocool': f'{prefix}0', 'acidburn': f'{prefix}7',
                       'joey': f'{prefix}3'}
            with tempfile.TemporaryDirectory() as workdir:
                _map = cls(workdir, config={'version': 1,
                                            'entries': entries})
                self.assertEqual(getattr(_map, counter), 8, cls.__name__)
                self.assertEqual(_map.get('cerealkiller'), f'{prefix}8')
                self.assertEqual(_map.get('acidburn'), f'{prefix}7')


class MapBadItemTests(unittest.TestCase):
    """An item a map cannot obfuscate is returned unchanged, remembered so it
    is not retried, and never written as its own obfuscation"""

    def test_bad_item_is_not_stored_or_exported(self):
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
            ipv6_map = SoSIPv6Map(workdir)
            for _map, item in ((ip_map, '2.16.840.1'),
                               (ipv6_map, 'dade:murphy::zer0:c00l')):
                with self.assertLogs('sos', level='DEBUG') as logs:
                    self.assertEqual(_map.get(item), item)
                self.assertIn(item, logs.output[0])
                self.assertIn(item, _map._bad_items)
                self.assertTrue(_map.ignore_item(item))
                self.assertNotIn(item, _map.dataset)
                self.assertNotIn(item, _map.export_section()['entries'])
                # a second lookup is answered from the bad set, without a
                # new attempt
                with mock.patch.object(_map, 'sanitize_item') as sanitize:
                    self.assertEqual(_map.get(item), item)
                sanitize.assert_not_called()

    def test_identity_entry_is_never_written(self):
        with tempfile.TemporaryDirectory() as workdir:
            kw_map = SoSKeywordMap(workdir)
            kw_map.insert_to_dataset('crashoverride', 'crashoverride')
            kw_map.add('acidburn')
            with self.assertLogs('sos', level='WARNING') as logs:
                entries = kw_map.export_section()['entries']
            self.assertIn('crashoverride', logs.output[0])
            self.assertNotIn('crashoverride', entries)
            self.assertEqual(entries, {'acidburn': 'obfuscatedword0'})

    def test_bad_item_from_cache_replay_is_not_stored(self):
        with tempfile.TemporaryDirectory() as workdir:
            first = SoSIPMap(workdir)
            first.add('2.16.840.1')
            first.add('10.73.1.1')
            # the cache file was written; a second map replays it
            second = SoSIPMap(workdir)
            self.assertIn('10.73.1.1', second.dataset)
            self.assertNotIn('2.16.840.1', second.dataset)
            self.assertTrue(second.ignore_item('2.16.840.1'))
