# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import tempfile
import unittest
from ipaddress import ip_interface
from os.path import join

import sos.policies
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.mac_map import SoSMacMap
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map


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
                _map.conf_update({'blade': 'phreak'})
                self.assertTrue(_map.value_known('phreak'))
            ipv6_map.conf_update({'networks': {'fd73:2::/64': {
                'obfuscated': '534f:7302::/64',
                'hosts': {'fd73:2::5': '534f:7302::5'}
            }}})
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
        self.assertTrue(_host.startswith(_net), 'Host address not in network')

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
            _nets.append(self.ipv6_map.get(f"f{i:03}::abcd").split('::')[0])
        # if there are any duplicates, then the length of the set will not
        # match
        self.assertTrue(len(set(_nets)) == len(_nets),
                        "Duplicate global network obfuscations produced")
        self.assertTrue(_nets[-1].startswith('54'),
                        "First hextet of global network obfuscation over 256"
                        " not expected '54'")
