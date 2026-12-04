# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import os
import re
import time
import unittest
from ipaddress import ip_address, ip_interface, ip_network
from unittest import mock

from sos.cleaner.mapfile import FORMAT, merge_section
from sos.cleaner.exceptions import CleanerFatalError
from sos.cleaner.engine import FileEngine
from sos.cleaner.engine.context import RunContext, RunOptions
from sos.cleaner.engine.rounds import AllocationRounds
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.mac_parser import SoSMacParser
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.mac_map import SoSMacMap
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map
from sos.cleaner.mappings.username_map import SoSUsernameMap
from sos.cleaner.mappings import LineTokens, SoSMap, WholeWord, shared_pass
from sos.cleaner.parsers import SoSCleanerParser, parser_classes
from sos.cleaner.parsers.claims import LineClaims
from tests.unittests.cleaner_tests.cleaner_utils import (_fold_in,
                                                         _in_place_cleaner,
                                                         _take_shaped, _thaw,
                                                         _workdir)


class CleanerMapTests(unittest.TestCase):

    def setUp(self):
        self.mac_map = SoSMacMap()
        self.ip_map = SoSIPMap()
        self.host_map = SoSHostnameMap()
        self.host_map.add('redhat.com')
        self.kw_map = SoSKeywordMap()
        self.ipv6_map = SoSIPv6Map()
        # required for test_hostname_concurrently* tests: another run,
        # which read what this one committed
        self.host_parser = SoSHostnameParser(
            config={'hostname_map': self.host_map.export_section()})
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
        # as in an archive sos clean cleaned before
        self.mac_map.run_pass.values_real = False
        _test = self.mac_map.get('ab:cd:ef:fe:dc:ba')
        _dup = self.mac_map.get(_test)
        self.assertEqual(_test, _dup)

    def test_map_value_set_tracks_inserts(self):
        # private workdir: the items added here must not reach the cache the
        # other tests in this class share
        mac_map = SoSMacMap()
        ip_map = SoSIPMap()
        host_map = SoSHostnameMap()
        kw_map = SoSKeywordMap()
        ipv6_map = SoSIPv6Map()
        for _map in (mac_map, ip_map, host_map, kw_map, ipv6_map):
            # as in an archive sos clean cleaned before
            _map.run_pass.values_real = False
            _map.insert_to_dataset('plague', 'razor')
            self.assertTrue(_map.value_known('razor'))
        for _map in (mac_map, host_map, kw_map):
            _map.load_config({'blade': 'phreak'})
            self.assertTrue(_map.value_known('phreak'))
        ip_map.load_config({'10.73.1.9': '98.0.0.9'})
        self.assertTrue(ip_map.value_known('98.0.0.9'))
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
        # the domain was added through another map instance in setUp; a
        # map learns of it the way it learns of what a concurrent run
        # wrote to the mapping file, by folding that section in
        _fold_in(self.host_map, self.host_parser.mapping)
        _test = self.host_map.get('foobar.com')
        self.assertNotEqual(_test, 'foobar.com')

    def test_hostname_concurrently_obfuscate_non_loaded_fqdn(self):
        # the domain was added through another map instance in setUp; a
        # map learns of it the way it learns of what a concurrent run
        # wrote to the mapping file, by folding that section in
        _fold_in(self.host_map, self.host_parser.mapping)
        _test = self.host_map.get('example.foobar.com')
        self.assertNotEqual(_test, 'example.foobar.com')

    def test_hostname_map_state_is_per_instance(self):
        # domains and hosts learned by one map must not leak into another
        # map in the same process through shared class attributes
        first = SoSHostnameMap()
        first.sanitize_item('plague.ellingson.net')
        second = SoSHostnameMap()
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

    def test_hostname_with_file_extension_is_obfuscated(self):
        # a name followed by a file extension, as in
        # 'certs/myhost.example.com.crt', is found although the extension
        # is not a top-level domain the loaded domain was seen with, and
        # the extension is kept as written
        _map = SoSHostnameMap()
        _map.add('ellingson.com')
        known = _map.get('gibson.ellingson.com')
        # as is whatever else follows a name after a '.' or a '-', however
        # many parts it has
        exts = ('.yaml', '.crt', '.key', '.pem', '.log', '.conf', '.txt',
                '.json', '.keytab', '.rpmsave', '.log.gz', '-key.pem',
                '-1.0-3.noarch', '.tar.xz', '-2026-11-12', '.au')
        for num, ext in enumerate(exts):
            with self.subTest(ext=ext):
                self.assertEqual(_map.get(f'gibson.ellingson.com{ext}'),
                                 known + ext)
                self.assertEqual(_map.get(f'ellingson.com{ext}'),
                                 _map.get('ellingson.com') + ext)
                self.assertEqual(
                    _map.candidate(f'joey.ellingson.com{ext}'),
                    'joey.ellingson.com')
                new = _map.get(f'phreak{num}.ellingson.com{ext}')
                self.assertRegex(
                    new,
                    rf'^host\d+\.obfuscateddomain0\.com{re.escape(ext)}$')
                self.assertEqual(_map.get(f'phreak{num}.ellingson.com'),
                                 new[:-len(ext)])
        self.assertNotIn('joey.ellingson.com', _map.dataset)
        # the package Red Hat Satellite names after its own host
        nvr = _map.get('katello-ca-consumer-plague.ellingson.com-1.0-3')
        self.assertRegex(nvr, r'^host\d+\.obfuscateddomain0\.com-1\.0-3$')
        self.assertEqual(
            _map.get('katello-ca-consumer-plague.ellingson.com'),
            nvr[:-len('-1.0-3')])
        # the edges a pattern match carries stay outside the extension,
        # and the longest name in the loaded domain is the one taken
        self.assertEqual(_map.get('_gibson.ellingson.com.conf_'),
                         f'_{known}.conf_')
        self.assertEqual(_map.get('cereal.log.ellingson.com.log'),
                         _map.get('cereal.log.ellingson.com') + '.log')
        # without the extension, the name must still be a loaded one, and
        # a first label alone is not a name in the domain
        for name in ('ellingson.conf', 'gibson.ellingson.org.log',
                     'org.ellingson.Anaconda.conf', 'gibson-key.pem',
                     'ellingson-1.0.noarch'):
            self.assertEqual(_map.get(name), name)

    def test_hostname_domain_is_not_matched_inside_another(self):
        # 'www.ellingson.evil.com' is a host in 'evil.com', which is not
        # loaded; a loaded domain is matched at the end of a name only
        _map = SoSHostnameMap()
        _map.add('ellingson.com')
        for name in ('www.ellingson.evil.com', 'gibson.ellingson.evil.com',
                     'ellingson.evil.com'):
            self.assertFalse(_map.domain_name_in_loaded_domains(name))
            self.assertEqual(_map.get(name), name)
        self.assertNotIn('ellingson.evil', _map._domains)

    def test_hostname_parser_keeps_the_rest_of_a_file_name(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('gibson.ellingson.com')
        line = ('cp /etc/pki/gibson.ellingson.com-key.pem '
                '/root/razor.ellingson.com.keytab.bak '
                'katello-ca-consumer-gibson.ellingson.com-1.0-3.noarch')
        cleaned = parser.parse_line(line)[0]
        self.assertNotIn('ellingson', cleaned)
        self.assertNotIn('gibson', cleaned)
        self.assertNotIn('razor', cleaned)
        self.assertRegex(
            cleaned,
            r'^cp /etc/pki/host0\.obfuscateddomain0\.com-key\.pem '
            r'/root/host\d+\.obfuscateddomain0\.com\.keytab\.bak '
            r'host\d+\.obfuscateddomain0\.com-1\.0-3\.noarch$')
        # and in a name
        self.assertRegex(
            parser.parse_string_for_keys('cereal.ellingson.com.pem'),
            r'^host\d+\.obfuscateddomain0\.com\.pem$')
        # pass one finds the same names
        scanner = SoSHostnameParser(config={})
        scanner.mapping.add('gibson.ellingson.com')
        self.assertEqual(
            [item for item, _ in scanner.scan_line(line)],
            ['razor.ellingson.com',
             'katello-ca-consumer-gibson.ellingson.com'])

    def test_hostname_keeps_host_value_under_a_longer_name(self):
        # 'cereal.gibson.ellingson.com' makes 'gibson.ellingson' a domain;
        # the host 'gibson.ellingson.com' keeps its value, and a file
        # holding both gives the same domain back
        _map = SoSHostnameMap()
        _map.add('ellingson.com')
        gibson = _map.get('gibson.ellingson.com')
        cereal = _map.get('cereal.gibson.ellingson.com')
        self.assertRegex(gibson, r'^host\d+\.')
        self.assertEqual(_map.get('gibson.ellingson.com'), gibson)
        loaded = SoSHostnameMap(config=_map.export_section())
        self.assertEqual(loaded._domains, _map._domains)
        self.assertEqual(loaded.domain_count, _map.domain_count)
        self.assertEqual(loaded.get('cereal.gibson.ellingson.com'), cereal)
        self.assertEqual(loaded.get('nikon.gibson.ellingson.com'),
                         _map.get('nikon.gibson.ellingson.com'))

    def test_hostname_dotted_regex_item_escaping(self):
        reg = self.host_map.get_regex_result('192.168.7.100')
        self.assertTrue(reg.search('ping 192.168.7.100 ok'))
        # a name joined with '_' is looked up instead, see
        # SkippedFileTests.test_names_joined_with_underscores
        self.assertFalse(reg.search('ping 192_168_7_100 ok'))
        self.assertFalse(reg.search('ping 192x168x7x100 ok'))

    def test_an_item_written_as_found_finds_what_its_regex_finds(self):
        lines = ('dade dade.murphy x', 'DADE.MURPHY,dade.murphyx',
                 '\\ndade.murphy \\\\ndade.murphy \\u00e9dade.murphy',
                 '\x1b[31mdade.murphy\x1b[0m [1;32mdade.murphy',
                 '%1Bdade.murphy #033dade.murphy v2mdade.murphy',
                 'dade.murphyB;1m x.x.x yx.x.x c++ ac++ c++d c++',
                 'ELLINGSON\\Dade.Murphy xellingson\\dade.murphy '
                 '\\nellingson\\dade.murphy\\ellingson\\dade.murphy')
        for strict in (False, True):
            for mapping in (SoSUsernameMap(strict_tokenisation=strict),
                            SoSHostnameMap(strict_tokenisation=strict)):
                self.assertIsInstance(
                    mapping.get_regex_result('crash-override'), re.Pattern)
                for item in ('dade.murphy', 'ellingson\\dade.murphy', 'x.x',
                             'c++'):
                    found = mapping.get_regex_result(item)
                    self.assertIsInstance(found, WholeWord)
                    regex = re.compile(mapping._apply_word_boundaries(
                        re.escape(item)), re.I)
                    for line in lines:
                        with self.subTest(map=type(mapping), strict=strict,
                                          item=item, line=line):
                            self.assertEqual(
                                [m.span() for m in found.finditer(line)],
                                [m.span() for m in regex.finditer(line)])
                            self.assertEqual(bool(found.search(line)),
                                             bool(regex.search(line)))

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
        self.assertEqual(
            self.host_map._new_obfuscated_domain('gibson', 'com'),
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
        # a unicast one: a multicast group is kept as written
        _net = '2602::'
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
        mac_map = SoSMacMap(config=self.mac_section)
        self.assertFalse(mac_map.section_discarded)
        self.assertEqual(mac_map.dataset, self.mac_section['entries'])
        self.assertTrue(mac_map.value_known('53:4f:53:00:00:bb'))
        self.assertEqual(mac_map.export_section(), self.mac_section)

    def test_a_section_is_loaded_once_the_map_is_whole(self):
        class StateAfter(SoSMacMap):
            """sets its own state after the base's, as any map may"""

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.loaded = []

            def load_config(self, entries, section=None):
                self.loaded.extend(entries)
                super().load_config(entries, section)

        mac_map = StateAfter(config=self.mac_section)
        self.assertFalse(mac_map.section_discarded)
        self.assertFalse(mac_map.initializing)
        self.assertEqual(sorted(mac_map.loaded),
                         sorted(self.mac_section['entries']))
        self.assertEqual(mac_map.dataset, self.mac_section['entries'])
        # and so is the map a fold-in makes of another run's section
        self.assertEqual(mac_map.fold_in({
            'version': 1,
            'entries': {**self.mac_section['entries'],
                        '52:54:00:00:00:01': '53:4f:53:00:00:cc'}}), 1)
        self.assertEqual(mac_map.dataset['52:54:00:00:00:01'],
                         '53:4f:53:00:00:cc')

    def test_map_section_version_mismatch_discards(self):
        section = dict(self.mac_section, version=0)
        mac_map = SoSMacMap(config=section)
        self.assertTrue(mac_map.section_discarded)
        self.assertIn('section version 0', mac_map.section_error)
        self.assertEqual(mac_map.dataset, {})
        self.assertFalse(mac_map.value_known('53:4f:53:00:00:aa'))

    def test_a_section_giving_two_items_one_value_is_loaded_and_counted(self):
        for cls, entries, shared in (
                # an address with and without its prefix length is one
                (SoSIPMap, {'10.0.0.0/24': '100.0.0.0/24',
                            '10.0.0.0': '100.0.0.0',
                            '10.0.0.5': '100.0.0.5',
                            '10.0.0.6': '100.0.0.5/24'}, 1),
                # 'unknown' under a domain's value is every cut name's
                (SoSHostnameMap, {
                    'example.com': 'obfuscateddomain0.com',
                    'ab.example.com': 'unknown.obfuscateddomain0.com',
                    'cd.example.com': 'unknown.obfuscateddomain0.com',
                    'x1.example.com': 'host0.obfuscateddomain0.com',
                    'X1.example.com': 'HOST0.obfuscateddomain0.com',
                    'x2.example.com': 'Host0.obfuscateddomain0.com'}, 1),
                (SoSKeywordMap, {'zero cool': 'obfuscatedword0',
                                 'Zero-Cool': 'obfuscatedword0'}, 0)):
            with self.subTest(map=cls.__name__):
                mapping = cls(config={'version': cls.version,
                                      'entries': entries})
                self.assertFalse(mapping.section_discarded)
                self.assertEqual(mapping.dataset, entries)
                self.assertEqual(mapping.section_shared, shared)

    def test_map_section_of_a_newer_version_is_left_alone(self):
        # a newer release's, in whatever shape, is not this map's to replace
        for section in (dict(self.mac_section, version=2),
                        {'version': 2, 'rows': []}):
            mac_map = SoSMacMap(config=section)
            self.assertTrue(mac_map.section_newer)
            self.assertFalse(mac_map.section_discarded)
            self.assertEqual(mac_map.dataset, {})

    def test_map_section_malformed_discards(self):
        for bad in ({'version': 1}, ['de:ad:be:ef:ca:fe'], 'x',
                    {'version': 1, 'entries': 'de:ad:be:ef:ca:fe'}):
            mac_map = SoSMacMap(config=bad)
            self.assertTrue(mac_map.section_discarded, bad)
            self.assertEqual(mac_map.section_error, 'malformed section')
            self.assertEqual(mac_map.dataset, {})

    def test_map_section_with_unreadable_entry_discards(self):
        good_v6 = {'obfuscated': '534f:7302::/64',
                   'hosts': {'fd73:2::5': '534f:7302::5'}}
        cases = (
            (SoSMacMap, {'de:ad:be:ef:ca:fe': None}),
            (SoSHostnameMap, {'gibson.example.com': None}),
            (SoSKeywordMap, {'ellingson': 1995}),
            (SoSUsernameMap, {'joey': ['obfuscateduser0']}),
            (SoSIPMap, {'10.73.1.0/24': '100.0.0.0/24',
                        '10.73.1.9/24': None}),
            (SoSIPMap, {'10.73.1.9/24': 'garbage'}),
            (SoSIPMap, {'davinci': '98.0.0.1'}),
            # a network as the older flat pair, without its hosts, and
            # with host bits set
            (SoSIPv6Map, {'fd73:2::/64': good_v6,
                          'fd73:3::/64': '534f:7303::/64'}),
            (SoSIPv6Map, {'fd73:2::/64': {'obfuscated': '534f:7302::/64'}}),
            (SoSIPv6Map, {'fd73:2::1/64': good_v6}),
        )
        for map_cls, entries in cases:
            with self.subTest(map=map_cls.__name__, entries=entries):
                loaded = map_cls(config={'version': map_cls.version,
                                         'entries': entries})
                self.assertTrue(loaded.section_discarded)
                self.assertIn('unreadable entry', loaded.section_error)
                # which the logs may ship: no entry is named
                for item in entries:
                    self.assertNotIn(item, loaded.section_error)
                # nothing read before the bad entry is kept, and the map
                # allocates as a new one does
                fresh = map_cls()
                self.assertEqual(loaded.dataset, {})
                self.assertEqual(loaded.values, {})
                self.assertEqual(loaded.export_section(),
                                 fresh.export_section())
                for item in ('10.73.1.0/24', '10.73.1.5', 'fd73:2::9',
                             'zerocool.example.com', 'de:ad:be:ef:ca:fe',
                             'cereal'):
                    self.assertEqual(loaded.add(item), fresh.add(item))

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

        kw_map = UpgradingKeywordMap(config={
            'version': 1,
            'entries': {'cerealkiller': 'obfuscatedword0',
                        'phantomphreak': 'obfuscatedword1'},
        })
        self.assertFalse(kw_map.section_discarded)
        self.assertEqual(kw_map.dataset['cerealkiller'],
                         'OBFUSCATEDWORD0')
        self.assertTrue(kw_map.value_known('OBFUSCATEDWORD1'))
        self.assertEqual(kw_map.export_section()['version'], 2)
        stale = UpgradingKeywordMap(config={'version': 0,
                                            'entries': {}})
        self.assertTrue(stale.section_discarded)

    def test_parser_loads_only_its_section(self):
        config = {
            'format': FORMAT,
            'mac_map': self.mac_section,
            'hostname_map': {'version': 0,
                             'entries': {'razor.gibson.net': 'host0'}},
        }
        mac_parser = SoSMacParser(config=config)
        host_parser = SoSHostnameParser(config=config)
        kw_parser = SoSKeywordParser(config=config)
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
        ipv6_map = SoSIPv6Map(config={'version': 1,
                                      'entries': entries})
        self.assertTrue(ipv6_map.value_known('534f:7302::6'))
        self.assertTrue(ipv6_map.value_known('534f:1:2:3::/64'))
        self.assertEqual(ipv6_map.export_entries(), entries)
        self.assertEqual(ipv6_map.get('fd73:2::5'), '534f:7302::5')
        parser = SoSIPv6Parser(
            config={'ipv6_map': {'version': 1, 'entries': entries}})
        self.assertEqual(parser.get_map_contents()['entries'], entries)


class RunPassTests(unittest.TestCase):
    """The maps of a run share one pass, which the engine sets once for
    all of them, and which counts what each map misses"""

    def test_the_maps_of_a_run_share_the_pass_the_engine_sets(self):
        pink_shirt = SoSKeywordMap()
        self.assertIsNot(pink_shirt.run_pass, SoSKeywordMap().run_pass)
        addresses = SoSIPParser({})
        words = SoSKeywordParser({})
        words.mapping.add('davinci')
        rounds = AllocationRounds(None, [addresses, words], mock.Mock(),
                                  mock.Mock())
        engine = FileEngine(mock.Mock(), False, 'obfuscate')
        engine.parsers = [addresses, words]
        self.assertIs(engine.run_pass, rounds.run_pass)
        self.assertIs(words.mapping.run_pass, engine.run_pass)
        self.assertEqual(addresses.mapping.run_pass.allocator_pid,
                         os.getpid())
        engine.run_pass.freeze()
        self.assertTrue(addresses.mapping.frozen and words.mapping.frozen)
        self.assertFalse(pink_shirt.frozen)
        engine.set_miss_context('var/log/messages')
        self.assertEqual(words.mapping.add('cereal'), 'cereal')
        self.assertEqual(addresses.mapping.add('192.0.2.7'), '192.0.2.7')
        self.assertEqual(words.mapping.misses,
                         {'cereal': 'var/log/messages'})
        self.assertEqual(engine.pass_misses(), (
            {'ip_map': {'192.0.2.7': 'var/log/messages'},
             'keyword_map': {'cereal': 'var/log/messages'}},
            {'var/log/messages'}))
        engine.run_pass.thaw()
        self.assertFalse(words.mapping.frozen)
        self.assertEqual(words.mapping.misses, {})
        self.assertNotEqual(words.mapping.add('cereal'), 'cereal')


class MapInstanceStateTests(unittest.TestCase):
    """Every map keeps its state per instance, so two maps in one process
    share nothing and the same input gives the same output in each"""

    @staticmethod
    def _pair(map_cls):
        return map_cls(), map_cls()

    def test_ip_map_state_is_per_instance(self):
        first, second = self._pair(SoSIPMap)
        net = first.get('10.13.37.0/24')
        single = first.get('192.0.2.7')
        self.assertEqual(second._networks, {})
        # an independent map walks the same sequence from the start
        self.assertEqual(second.get('172.31.0.0/16').split('/')[0],
                         net.split('/')[0])
        self.assertEqual(second.get('198.51.100.9'), single)

    def test_ip_map_bad_item_is_ignored_per_instance(self):
        first, second = self._pair(SoSIPMap)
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
        first, second = self._pair(SoSIPv6Map)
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
            first, second = self._pair(cls)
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
        host_map = SoSHostnameMap(config=self._hostname_section())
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

    def test_a_held_host_under_a_hosts_name_is_loaded_with_its_value(self):
        # in a domain, and in a domain of one label, whose value writes it
        # as it is: 'host1.host0.lan'
        for domain in ('ellingson.com', 'lan'):
            with self.subTest(domain=domain):
                self._held_host_loaded(domain)

    def _held_host_loaded(self, domain):
        fresh = SoSHostnameMap()
        with fresh.run_pass.values_as_real(True):
            fresh.add_item(domain, 'domain')
            fresh.get(f'gibson.{domain}')
            # an audit record's name, whose short name is held back
            fresh.add_item(f'zeuss.gibson.{domain}', 'audit')
            loaded = SoSHostnameMap(config=fresh.export_section())
            self.assertEqual(loaded.hosts, fresh.hosts)
            self.assertEqual(loaded.host_count, fresh.host_count)
            for names in (fresh, loaded):
                names.get(f'zeuss.gibson.{domain}')
                # the next host takes a value of its own
                plague = names.get(f'plague.{domain}').split('.')[0]
                self.assertNotEqual(names.known('zeuss'), plague)
                self.assertEqual(names.known('zeuss'),
                                 fresh.known('zeuss'))

    def test_mac_load_config_continues_counter(self):
        entries = {
            '52:54:00:00:00:01': '53:4f:53:00:00:01',
            '52:54:00:00:00:02': '53:4f:53:ff:fe:00:01:2c',
            '5254:00ff:fe00:0003': '534f:53ff:fe00:0105',
        }
        mac_map = SoSMacMap(config={'version': 1,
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
            _map = cls(config={'version': 1,
                               'entries': entries})
            self.assertEqual(getattr(_map, counter), 8, cls.__name__)
            self.assertEqual(_map.get('cerealkiller'), f'{prefix}8')
            self.assertEqual(_map.get('acidburn'), f'{prefix}7')


class MapBadItemTests(unittest.TestCase):
    """An item a map cannot obfuscate is returned unchanged, remembered so it
    is not retried, and never written as its own obfuscation"""

    def test_bad_item_is_not_stored_or_exported(self):
        ip_map = SoSIPMap()
        ipv6_map = SoSIPv6Map()
        for _map, item in ((ip_map, '2.16.840.1'),
                           (ipv6_map, 'dade:murphy::zer0:c00l')):
            with self.assertLogs('sos', level='DEBUG') as logs:
                self.assertEqual(_map.get(item), item)
            self.assertIn(item, logs.output[0])
            self.assertTrue(_map.ignore_item(item))
            self.assertNotIn(item, _map.dataset)
            self.assertNotIn(item, _map.export_section()['entries'])

    def test_identity_entry_is_never_written(self):
        kw_map = SoSKeywordMap()
        kw_map.insert_to_dataset('crashoverride', 'crashoverride')
        kw_map.add('acidburn')
        with self.assertLogs('sos', level='WARNING') as logs:
            entries = kw_map.export_section()['entries']
        self.assertIn('crashoverride', logs.output[0])
        self.assertNotIn('crashoverride', entries)
        self.assertEqual(entries, {'acidburn': 'obfuscatedword0'})

    def test_an_identity_entry_in_the_mapping_file_is_dropped(self):
        for _map, section, item in (
                (SoSKeywordMap, {'version': 1, 'entries': {
                    'crashoverride': 'crashoverride',
                    'acidburn': 'obfuscatedword0'}}, 'crashoverride'),
                (SoSIPv6Map, {'version': 1, 'entries': {
                    '2001:db8:5::/64': {'obfuscated': '2001:db8:5::/64',
                                        'hosts': {}},
                    '2001:db8:6::/64': {
                        'obfuscated': '534f:0:0:1::/64',
                        'hosts': {'2001:db8:6::9': '2001:db8:6::9',
                                  '2001:db8:6::7': '534f:0:0:1::1'}}}},
                 '2001:db8:6::9')):
            with self.subTest(map=_map.__name__):
                with self.assertLogs('sos', level='WARNING') as logs:
                    loaded = _map(config=section)
                self.assertFalse(loaded.section_discarded)
                self.assertTrue(any(
                    re.search(r'gives (1 \S+ item as its|2 \S+ items as their)'
                              r' own obfuscation', line)
                    for line in logs.output))
                self.assertFalse(any(item in line for line in logs.output))
                self.assertNotEqual(loaded.get(item), item)
                # nor is one taken in from another run
                fresh = _map()
                fresh.fold_in(section)
                self.assertNotEqual(fresh.get(item), item)
        ipv6 = SoSIPv6Map(config=section)
        self.assertNotIn(ip_network('2001:db8:5::/64'), ipv6.networks)
        self.assertEqual(ipv6.known('2001:db8:6::7'), '534f:0:0:1::1')

    def test_a_merge_drops_identity_entries_of_either_side(self):
        disk = {'version': 1, 'entries': {'crashoverride': 'crashoverride',
                                          'cereal': 'obfuscatedword1'}}
        ours = {'version': 1, 'entries': {'acidburn': 'acidburn',
                                          'joey': 'obfuscatedword2'}}
        self.assertEqual(merge_section(disk, ours)['entries'],
                         {'cereal': 'obfuscatedword1',
                          'joey': 'obfuscatedword2'})

    def test_a_merge_keeps_each_item_of_a_list_once_in_order(self):
        disk = {'version': 1, 'entries': {},
                'named_under_label': ['joey', 'cereal']}
        ours = {'version': 1, 'entries': {},
                'named_under_label': ['nikon', 'cereal', 'phreak']}
        self.assertEqual(merge_section(disk, ours)['named_under_label'],
                         ['joey', 'cereal', 'nikon', 'phreak'])
        # a list in the list, as a file may hold
        for section in (disk, ours):
            section['named_under_label'].append(['plague'])
        self.assertEqual(merge_section(disk, ours)['named_under_label'],
                         ['joey', 'cereal', ['plague'], 'nikon', 'phreak'])


class AllocationFailureTests(unittest.TestCase):
    """A loaded value at the end of a range leaves the rest of it free,
    and an item that cannot be given a value all the same is left as
    written, counted and named, never silently."""

    def test_a_loaded_value_at_the_end_of_a_range_leaves_its_start(self):
        ip_map = SoSIPMap()
        ip_map.load_config({'10.9.9.9': '99.255.255.254'}, {})
        self.assertEqual(ip_map.get('10.1.1.1'), '98.0.0.1')
        mac_map = SoSMacMap()
        mac_map.load_config({'aa:bb:cc:dd:ee:ff': '53:4f:53:ff:ff:ff'}, {})
        self.assertEqual(mac_map.get('aa:bb:cc:dd:ee:01'),
                         '53:4f:53:00:00:01')
        self.assertEqual(ip_map.unallocated, {})
        self.assertEqual(mac_map.unallocated, {})

    def test_an_item_with_no_value_left_is_counted(self):
        ip_map = SoSIPMap()
        with mock.patch('sos.cleaner.mappings.ip_map.SINGLE_END',
                        int(ip_address('98.0.0.3'))):
            given = [ip_map.get(f'10.0.0.{n}') for n in range(1, 4)]
            self.assertEqual(given, ['98.0.0.1', '98.0.0.2', '98.0.0.3'])
            self.assertEqual(ip_map.get('10.0.0.4'), '10.0.0.4')
            self.assertEqual(ip_map.get('10.0.0.4'), '10.0.0.4')
        self.assertEqual(list(ip_map.unallocated), ['10.0.0.4'])
        self.assertIn('IPv4PoolExhausted', ip_map.unallocated['10.0.0.4'])
        self.assertNotIn('10.0.0.4', ip_map.dataset)

    def test_an_item_left_without_a_value_makes_the_run_incomplete(self):
        workdir = _workdir(self)
        cleaner, parsers = _in_place_cleaner(self, workdir, start=False,
                                             quiet=True)
        self.assertFalse(cleaner.incomplete)
        mac_map = parsers['mac_map'].mapping
        with mock.patch.object(SoSMacMap, 'sanitize_item',
                               side_effect=RuntimeError('out of hextets')):
            self.assertEqual(mac_map.get('aa:bb:cc:dd:ee:01'),
                             'aa:bb:cc:dd:ee:01')
        self.assertTrue(cleaner.incomplete)
        self.assertIn('1 item could not be given an obfuscated value and '
                      'was left as written wherever it stands: '
                      'aa:bb:cc:dd:ee:01.', cleaner.incomplete_msg())
        # taken into the map another run's entries rebuild
        mac_map.fold_in({'version': 1, 'entries': {
            'aa:bb:cc:dd:ee:02': '53:4f:53:00:00:09'}})
        self.assertIn('aa:bb:cc:dd:ee:01', cleaner.unallocated)


class FoldInPlaceTests(unittest.TestCase):
    """Another run's entries are loaded onto a map as it stands: the map
    keeps all it held and set, and allocates from there as a map loaded
    from the merged section would."""

    def test_a_domain_loaded_while_a_round_opens_stays_a_domain(self):
        hosts = SoSHostnameParser({}).mapping
        hosts.add_domain('example.com')

        def round_opens():
            # another run committed an entry since this run read the file
            held = hosts.export_section()
            hosts.fold_in(merge_section(held, {
                'version': held['version'],
                'entries': dict(held['entries'], **{
                    'zerocool.org': 'obfuscateddomain7.org'})}))

        hosts.run_pass.before_allocate = round_opens
        hosts.add_domain('corp.example.com')
        self.assertEqual(hosts.dataset['zerocool.org'],
                         'obfuscateddomain7.org')
        self.assertEqual(hosts.dataset['corp.example.com'],
                         'obfuscateddomain8.com')
        # no host 'corp', which would be replaced wherever it stands
        self.assertNotIn('corp', hosts.dataset)

    def test_a_folded_map_allocates_as_a_loaded_one(self):
        cases = [
            (SoSIPMap, ['10.73.1.0/24', '10.73.1.5', '192.168.9.9'],
             ['10.80.0.0/16', '10.80.3.4', '172.16.5.5'],
             ['10.73.1.6', '10.90.0.0/24', '10.90.0.7', '192.168.9.10',
              '10.80.3.5']),
            (SoSIPv6Map, ['fd73:2::/64', 'fd73:2::5', '2001:db8:9::9'],
             ['2001:db8:1::/64', '2001:db8:1::9', 'fd73:3::1'],
             ['fd73:2::6', 'fd73:4::/64', '2001:db8:7::1', '2001:db8:1::a']),
            (SoSHostnameMap, ['gibson.example.com', 'plague.example.com'],
             ['cereal.example.com', 'nikon.ellingson.example.com'],
             ['joey.example.com', 'razor.ellingson.example.com',
              'blade.example.com']),
            (SoSMacMap, ['52:54:00:12:34:56'], ['52:54:00:ab:cd:ef'],
             ['52:54:00:00:00:01', '52:54:00:ab:cd:ef']),
            (SoSKeywordMap, ['ellingson'], ['davinci'], ['gibson', 'davinci']),
            (SoSUsernameMap, ['zerocool'], ['acidburn'],
             ['cereal', 'acidburn']),
        ]
        for cls, ours, theirs, after in cases:
            with self.subTest(map=cls.__name__):
                mine = cls()
                if cls is SoSHostnameMap:
                    mine.add_domain('example.com')
                for item in ours:
                    mine.get(item)
                # the other run reads what this one committed, then gives
                # its own items values
                other = cls(config=mine.export_section())
                for item in theirs:
                    other.get(item)
                merged = merge_section(mine.export_section(),
                                       other.export_section())
                before = set(mine.dataset)
                gained = mine.fold_in(merged)
                loaded = cls(config=merged)
                self.assertTrue(gained)
                self.assertEqual(gained, len(set(mine.dataset) - before))
                self.assertEqual(set(mine.dataset), set(loaded.dataset))
                self.assertEqual([mine.get(item) for item in after],
                                 [loaded.get(item) for item in after])
                self.assertEqual(mine.unallocated, {})

    def test_a_nested_network_another_run_placed_is_folded_in(self):
        mine = SoSIPMap()
        parent = ip_network(mine.get('10.20.0.0/16'))
        other = SoSIPMap(config=mine.export_section())
        child = ip_network(other.get('10.20.5.0/24'))
        self.assertTrue(child.subnet_of(parent))
        _fold_in(mine, other)
        loaded = SoSIPMap(config=mine.export_section())
        for item in ('10.20.9.0/24', '10.20.0.7', '10.20.5.9', '10.20.0.8'):
            self.assertEqual(mine.get(item), loaded.get(item))
        # no host of the parent is given an address in the child's block
        hosts = [ip_address(mine.get(f'10.20.0.{n}')) for n in range(9, 40)]
        self.assertFalse([host for host in hosts if host in child])
        self.assertEqual(mine.unallocated, {})

    def test_what_a_section_holds_beside_new_entries_is_taken_in(self):
        # another run, which holds no entry this one lacks, found the short
        # name of razorblade.lan named on its own, and a person's name
        hosts = SoSHostnameMap()
        hosts.add_domain('lan')
        hosts.get('razorblade.lan')
        held = hosts.export_section()
        self.assertEqual(hosts.get_matched_items('ssh razorblade now'), [])
        self.assertEqual(hosts.fold_in(merge_section(
            held, dict(held, named_under_label=['razorblade']),
            hosts.merge_entry)), 0)
        self.assertNotIn('razorblade', hosts._label_held)
        self.assertEqual(
            [item for item, _ in
             hosts.get_matched_items('ssh razorblade now')], ['razorblade'])
        words = SoSKeywordMap()
        words.add_item('dade murphy')
        held = words.export_section()
        self.assertEqual(words.fold_in(merge_section(
            held, dict(held, people=['dade murphy']), words.merge_entry)), 0)
        self.assertEqual(words._people, {'dade murphy'})

    def test_folding_in_the_same_section_twice_gains_nothing(self):
        mine = SoSIPMap()
        mine.get('10.20.0.0/16')
        other = SoSIPMap(config=mine.export_section())
        other.get('10.20.5.0/24')
        other.get('10.30.0.1')
        merged = merge_section(mine.export_section(),
                               other.export_section())
        self.assertEqual(mine.fold_in(merged), 2)
        state = (dict(mine.dataset), list(mine._occupied),
                 {k: list(v) for k, v in mine._children.items()})
        self.assertEqual(mine.fold_in(merged), 0)
        self.assertEqual((dict(mine.dataset), list(mine._occupied),
                          {k: list(v) for k, v in mine._children.items()}),
                         state)

    def test_a_value_held_here_for_another_item_is_not_taken_in(self):
        # as where the mapping file was removed while this run held it, and
        # another run gave its values out from the start again
        for cls, ours, theirs in (
                (SoSIPMap, '10.1.0.0/16', '10.2.0.0/16'),
                (SoSIPv6Map, '2001:db8:1::/64', '2001:db8:2::/64'),
                (SoSMacMap, '52:54:00:aa:00:01', '52:54:00:bb:00:01'),
                (SoSHostnameMap, 'alpha.example.com', 'beta.example.com'),
                (SoSKeywordMap, 'ellingson', 'davinci')):
            with self.subTest(map=cls.__name__):
                mine, other = cls(), cls()
                if cls is SoSHostnameMap:
                    mine.add_domain('example.com')
                    other.add_domain('example.com')
                self.assertEqual(mine.get(ours), other.get(theirs))
                before = dict(mine.dataset)
                with self.assertRaisesRegex(
                        ValueError, 'where another item holds it') as err:
                    mine.fold_in(merge_section(mine.export_section(),
                                               other.export_section()))
                self.assertEqual(mine.dataset, before)
                # what is said names no item, as it reaches the console
                self.assertNotIn(theirs.split('.', 1)[0].split('/')[0],
                                 str(err.exception))

    def test_a_value_inside_a_network_held_here_is_its_items_alone(self):
        mine = SoSIPMap()
        parent = ip_network(mine.get('10.20.0.0/16'))
        blocks = list(parent.subnets(new_prefix=24))
        held = mine.export_section()
        for entry, why in (
                # in the network as the item is in the real one
                ({'10.20.6.0/24': str(blocks[6])}, None),
                ({'10.20.0.9': str(parent[77])}, None),
                # outside it
                ({'10.30.5.0/24': str(blocks[5])},
                 'meets that of a network it is not in'),
                ({'10.30.0.9': str(parent[78])},
                 'meets that of a network it is not in'),
                # a block that holds it starts where it does
                ({'10.0.0.0/8': '100.0.0.0/8'}, 'another item holds it')):
            with self.subTest(entry=entry):
                merged = merge_section(held, dict(
                    held, entries=dict(held['entries'], **entry)))
                folded = SoSIPMap(config=held)
                if why is None:
                    self.assertEqual(folded.fold_in(merged), 1)
                else:
                    with self.assertRaisesRegex(ValueError, why):
                        folded.fold_in(merged)

    def test_values_the_maps_give_themselves_are_taken_in(self):
        for cls, mine, theirs in (
                # a /96 shares the value of the /64 it starts
                (SoSIPv6Map, ['2001:db8:5::/96'], ['2001:db8:5::9']),
                (SoSIPv6Map, ['2001:db8:5::5', '2001:db8:5:9::1/48'],
                 ['2001:db8:5:7::101/48']),
                # networks given a single address
                (SoSIPv6Map, ['2a00::/17'], ['2a00:8000::/17']),
                (SoSIPv6Map, ['2a00::/17'], ['2a00::77/17', '2a00:5::1']),
                (SoSIPMap, ['10.1.0.0/16'], ['172.16.0.1/2']),
                (SoSIPMap, ['172.16.0.1/2', '10.1.0.0/16'], ['10.2.0.0/16'])):
            with self.subTest(mine=mine, theirs=theirs):
                ours = cls()
                for item in mine:
                    ours.get(item)
                other = cls(config=ours.export_section())
                for item in theirs:
                    other.get(item)
                ours.fold_in(merge_section(
                    ours.export_section(), other.export_section(),
                    cls.merge_entry))
                for item in theirs:
                    self.assertEqual(ours.get(item), other.get(item))

    def test_a_real_address_of_the_file_is_no_value_after_a_reload(self):
        ours = SoSIPMap()
        ours.run_pass.values_real = True
        ours.reserve(['98.0.0.4/30'])
        ours.get('98.0.0.4/30')
        other = SoSIPMap(config=ours.export_section())
        other.run_pass.values_real = True
        values = [other.get(f"10.9.9.{host}") for host in range(1, 6)]
        self.assertNotIn('98.0.0.4', values)
        self.assertEqual(ours.fold_in(merge_section(
            ours.export_section(), other.export_section())), 5)

    def test_a_fold_in_takes_time_in_proportion_to_its_entries(self):
        def clients(first):
            return [str(ip_address((0x2a02 << 112) | (host << 64) | 5))
                    for host in range(first, first + 3000)]
        ours = SoSIPv6Map()
        for item in clients(0):
            ours.get(item)
        other = SoSIPv6Map(config=ours.export_section())
        for item in clients(10000):
            other.get(item)
        networks = [f"2a02:0:0:{net:x}::/64" for net in range(5000, 8000)]
        for item in networks:
            other.get(item)
        merged = merge_section(ours.export_section(), other.export_section())
        new = len(set(other.dataset) - set(ours.dataset))
        started = time.monotonic()
        self.assertEqual(ours.fold_in(merged), new)
        # walking every network held for each entry took minutes
        self.assertLess(time.monotonic() - started, 10)

    def test_a_worker_asked_for_a_value_stops_before_a_round_opens(self):
        # which would take the mapping file's lock, and read it
        words = SoSKeywordMap()
        words.run_pass.allocator_pid = os.getpid() + 1
        words.run_pass.before_allocate = mock.Mock()
        with self.assertRaises(CleanerFatalError):
            words.add('zerocool')
        words.run_pass.before_allocate.assert_not_called()
        self.assertNotIn('zerocool', words.dataset)


class MapHookTests(unittest.TestCase):
    """What the cleaner once decided per map by its key, each map and
    parser now says for itself."""

    def test_the_parsers_are_found_in_the_order_they_clean_a_line_in(self):
        look_ahead = parser_classes()
        self.assertEqual([cls.__name__ for cls in look_ahead], [
            'SoSHostnameParser', 'SoSIPParser', 'SoSIPv6Parser',
            'SoSMacParser', 'SoSKeywordParser', 'SoSUsernameParser'])
        self.assertEqual(len({cls.priority for cls in look_ahead}), 6)
        self.assertEqual(len({cls.map_file_key for cls in look_ahead}), 6)
        # one with no priority, or a name --disable-parsers cannot give,
        # is named
        for name, priority in (('SoSPhreakParser', None),
                               ('PhreakCleaner', 70)):
            ultra_laser = type(name, (SoSCleanerParser,),
                               {'priority': priority})
            with self.subTest(name=name), mock.patch(
                    'sos.cleaner.parsers.import_module',
                    return_value=[ultra_laser]):
                with self.assertRaisesRegex(TypeError, name):
                    parser_classes.__wrapped__()

    def test_a_map_says_which_names_end_in_a_hosts(self):
        hosts = SoSHostnameMap()
        hosts.add_domain('ellingson.com')
        for name in ('backup.ellingson.com', 'zerocool.ellingson.com',
                     'web-1.ellingson.com', 'proxy.ellingson.com'):
            hosts.get(name)
        for name, named in (
                ('zerocool', True), ('web-1', True),
                ('zerocool.ellingson.com', True), ('ellingson.com', True),
                # after a '.', '-' or '_', where the short name is replaced
                ('ip-zerocool', True), ('x_zerocool', True),
                ('mirror.zerocool', True),
                # a common word, replaced only beside more of the name
                ('backup', False), ('proxy', False),
                ('proxy.ellingson.com', True),
                ('acidburn', False), ('libfoo.so', False), ('com', False),
                ('zerocool-1', False)):
            with self.subTest(name=name):
                self.assertEqual(hosts.names_host(name), named)
        # a common word given as a keyword is replaced wherever it stands
        hosts.heed_keywords({'proxy'})
        self.assertTrue(hosts.names_host('proxy'))
        addresses = SoSIPMap()
        addresses.get('10.20.30.40')
        self.assertFalse(addresses.names_host('10.20.30.40'))
        keywords = SoSKeywordMap()
        keywords.get('secretbox')
        self.assertFalse(keywords.names_host('secretbox'))
        self.assertEqual(
            [cls.obfuscated_everywhere for cls in (
                SoSHostnameMap, SoSIPMap, SoSIPv6Map, SoSMacMap,
                SoSKeywordMap, SoSUsernameMap)],
            [False, False, False, False, True, False])

    def test_a_map_reviews_its_own_options(self):
        opts = mock.Mock(domains=['.ellingson.com', 'ellingson', 'lan',
                                  'office'],
                         keywords=['davinci'], disable_parsers=[])
        self.assertEqual(SoSKeywordMap.review_options(opts), [])
        green_book = SoSHostnameMap.review_options(opts)
        self.assertEqual(opts.domains, ['ellingson.com', 'ellingson', 'lan',
                                        'office'])
        self.assertEqual(opts.keywords, ['davinci', 'ellingson'])
        self.assertEqual(green_book, [
            "Domains of one label kept as written, as words a report also "
            "writes, and only the names under them obfuscated: office",
            "Domains of one label, also obfuscated as keywords wherever "
            "they stand: ellingson"])
        for bad in ('ellingson..com', 'io'):
            with self.subTest(domain=bad), self.assertRaises(Exception):
                SoSHostnameMap.review_options(mock.Mock(
                    domains=[bad], keywords=[], disable_parsers=[]))

    def test_only_a_map_that_keeps_names_takes_them(self):
        users = SoSUsernameMap()
        users.named = frozenset(['fedora'])
        users.keep({'fedora', 'root'})
        users.keep({'centos'})
        self.assertEqual(users.kept_names, {'root', 'centos'})
        self.assertEqual(users.add('root'), 'root')
        SoSKeywordMap().keep(set())
        with self.assertRaises(ValueError):
            SoSKeywordMap().keep({'root'})

    def test_owner_names_are_cleaned_by_the_parsers_that_say_so(self):
        class OwnerBlindKeywordParser(SoSKeywordParser):
            cleans_owner_names = False

        for parser_cls, written in ((SoSKeywordParser, 'obfuscatedword0'),
                                    (OwnerBlindKeywordParser, 'davinci')):
            with self.subTest(parser=parser_cls.__name__):
                words = parser_cls({})
                words.mapping.add('davinci')
                words.generate_item_regexes()
                parsers = [words, SoSHostnameParser({})]
                context = mock.Mock(parsers=parsers, run_pass=shared_pass(
                    p.mapping for p in parsers))
                self.assertEqual(RunContext.owner_name(context, 'davinci'),
                                 written)

    def test_an_owner_with_a_domain_is_written_by_its_login(self):
        users = SoSUsernameParser({})
        for login in ('kate', 'plague', 'ellingson\\acidburn'):
            users.mapping.add(login)
        users.generate_item_regexes()
        hosts = SoSHostnameParser({})
        hosts.mapping.add_domain('ellingson.com')
        parsers = [users, hosts]
        context = mock.Mock(parsers=parsers, run_pass=shared_pass(
            p.mapping for p in parsers))
        get = users.mapping.get
        for name, written in (
                ('kate@ELLINGSON.COM', get('kate')),
                ('ELLINGSON\\plague', get('plague')),
                ('ELLINGSON+plague', get('plague')),
                # known whole, as the maps write it
                ('ELLINGSON\\acidburn', get('ellingson\\acidburn')),
                # a login no map knows, which a person's id then leaves out
                ('ELLINGSON\\joey', 'ELLINGSON\\joey')):
            with self.subTest(name=name):
                self.assertEqual(RunContext.owner_name(context, name),
                                 written)
                self.assertNotIn('ELLINGSON', written.upper()
                                 if written != name else '')

    def test_a_map_takes_only_the_kinds_of_item_it_has(self):
        words = SoSKeywordMap()
        self.assertEqual(words.add_item('ellingson'), 'obfuscatedword0')
        with self.assertRaises(ValueError) as err:
            words.add_item('example.com', 'domain')
        self.assertIn("no items of kind 'domain'", str(err.exception))
        self.assertNotIn('example.com', words.dataset)
        hosts = SoSHostnameMap()
        hosts.add_item('corp.example.com', 'domain')
        # and the label of its organization, kept as a word
        self.assertEqual(hosts.dataset, {
            'corp.example.com': 'obfuscateddomain0.com',
            'example': 'obfuscateddomain0'})
        self.assertRegex(hosts.add_item('gibson.corp.example.com'),
                         r'^host0\.obfuscateddomain0\.com$')


class _CountingMap(SoSMap):
    """serialN for each item, counting from 0 whatever a mapping file
    holds, as a map without its own load_config() would"""

    def __init__(self, *args, **kwargs):
        self.count = 0
        super().__init__(*args, **kwargs)

    def sanitize_item(self, item):
        value = f"serial{self.count}"
        self.count += 1
        return value


class MapRuleTests(unittest.TestCase):
    """The base classes hold every parser and map to what the cleaner
    relies on: a parser has a map of its own, and no value is the item
    itself, a real item or another item's value. An item refused a value
    is left as written and counted, so the run exits 3 and names it."""

    def test_a_parser_without_a_map_class_is_refused(self):
        class SerialParser(SoSCleanerParser):
            name = 'Serial Parser'
            regex_pattern = re.compile(r'\b(SN-[A-Z0-9]{8})\b')
            map_file_key = 'serial_map'

        with self.assertRaises(TypeError):
            SerialParser({})

    def test_a_parser_with_compiled_regexes_looks_up_by_token(self):
        class SerialParser(SoSCleanerParser):
            name = 'Serial Parser'
            regex_pattern = re.compile(r'\b(SN-[A-Z0-9]{8})\b')
            map_file_key = 'serial_map'
            map_class = _CountingMap

        with self.assertRaises(TypeError):
            SerialParser({})

        class TokenMap(_CountingMap):
            use_token_lookup = True

        class TokenParser(SerialParser):
            map_class = TokenMap

        # the map that does not look items up by token finds none
        for cls, found in ((_CountingMap, []), (TokenMap, ['sn-7g4k2q9x'])):
            serials = cls()
            serials.get('SN-7G4K2Q9X')
            self.assertEqual([item for item, _ in
                              serials.get_matched_items('x SN-7G4K2Q9X')],
                             found)

        class PatternMap(_CountingMap):
            compile_regexes = False

        class PatternParser(SerialParser):
            compile_regexes = False
            map_class = PatternMap

        for cls in (TokenParser, PatternParser):
            with self.subTest(parser=cls.__name__):
                self.assertIsInstance(cls({}).mapping, _CountingMap)

        # the parser and its map say alike whether the map's regexes are
        # made and run, or an item is left as written
        class HalfParser(TokenParser):
            map_class = PatternMap

        class OtherHalfParser(PatternParser):
            map_class = TokenMap

        for cls in (HalfParser, OtherHalfParser):
            with self.subTest(parser=cls.__name__):
                with self.assertRaisesRegex(TypeError, 'compile_regexes'):
                    cls({})

    def test_two_parsers_with_one_map_key_are_refused(self):
        class NicParser(SoSMacParser):
            name = 'NIC Parser'

        others = [mock.Mock()] * 5
        with self.assertRaisesRegex(TypeError, "'mac_map'"):
            RunContext(RunOptions(), [NicParser(config={}),
                                      SoSMacParser(config={})], *others)
        RunContext(RunOptions(), [SoSMacParser(config={}),
                                  SoSIPParser(config={})], *others)

    def test_a_map_with_no_values_to_give_counts_the_item(self):
        # pylint: disable-next=abstract-method
        class NoValues(SoSMap):
            pass

        no_values = NoValues()
        self.assertEqual(no_values.get('SN-7G4K2Q9X'), 'SN-7G4K2Q9X')
        self.assertIn('NotImplementedError',
                      no_values.unallocated['SN-7G4K2Q9X'])
        self.assertEqual(no_values.dataset, {})

    def test_a_value_that_is_the_item_is_refused(self):
        class Same(SoSMap):
            def sanitize_item(self, item):
                return item

        same = Same()
        self.assertEqual(same.get('SN-7G4K2Q9X'), 'SN-7G4K2Q9X')
        self.assertIn('the item itself', same.unallocated['SN-7G4K2Q9X'])
        self.assertEqual(same.export_entries(), {})

    def test_a_count_a_load_did_not_carry_on_is_refused(self):
        serials = _CountingMap(config={'version': 1, 'entries': {
            'SN-7G4K2Q9X': 'serial0'}})
        self.assertEqual(serials.get('SN-AAAAAAAA'), 'SN-AAAAAAAA')
        self.assertIn('another item holds it already',
                      serials.unallocated['SN-AAAAAAAA'])
        self.assertNotIn('SN-AAAAAAAA', serials.dataset)
        # the next count is free
        self.assertEqual(serials.get('SN-BBBBBBBB'), 'serial1')

    def test_a_value_that_is_a_real_item_is_refused(self):
        serials = _CountingMap()
        serials.reserve(['serial0'])
        self.assertEqual(serials.get('SN-7G4K2Q9X'), 'SN-7G4K2Q9X')
        self.assertIn('a real item', serials.unallocated['SN-7G4K2Q9X'])

    def test_a_real_domain_shaped_as_a_value_is_given_a_free_one(self):
        for real in (['obfuscateddomain0.com'],
                     ['example.com', 'obfuscateddomain1.net',
                      'obfuscateddomain0.com'],
                     ['obfuscateddomain1.com', 'obfuscateddomain0.com']):
            with self.subTest(real=real):
                names = SoSHostnameMap()
                with names.run_pass.values_as_real(True):
                    names.reserve(real)
                    for domain in real:
                        names.add_domain(domain)
                    names.get(f"cereal.{real[0]}")
                values = [names.dataset[domain] for domain in real]
                self.assertEqual(len(set(values)), len(values))
                for domain, value in zip(real, values):
                    self.assertNotIn(value, real, domain)
                self.assertNotIn(real[0], names.dataset[f"cereal.{real[0]}"])
                self.assertEqual(names.unallocated, {})
        # as a round reserves the name it finds, the domain the name makes a
        # key of with it
        names = SoSHostnameMap()
        with names.run_pass.values_as_real(True):
            names.reserve(['host0.obfuscateddomain0.com'])
            virus = names.add('host0.obfuscateddomain0.com')
        self.assertNotIn('obfuscateddomain0.com', virus)
        self.assertNotEqual(virus.split('.')[0], 'host0')
        self.assertEqual(names.unallocated, {})
        # where a known domain's value under another top-level domain is a
        # real one, the domain is left as written, and stored with none
        names = SoSHostnameMap()
        with names.run_pass.values_as_real(True):
            names.add_domain('ellingson.com')
            names.reserve(['obfuscateddomain0.net'])
            names.add_domain('ellingson.net')
        self.assertNotIn('ellingson.net', names.dataset)
        self.assertIn('it is a real item', names.unallocated['ellingson.net'])

    def test_names_cut_short_share_the_domains_unknown_value(self):
        names = SoSHostnameMap()
        names.add_domain('example.com')
        shared = names.get('mx.example.com')
        self.assertEqual(shared, 'unknown.obfuscateddomain0.com')
        self.assertEqual(names.get('ns.example.com'), shared)
        self.assertEqual(names.unallocated, {})
        self.assertEqual(names.get('example.com'), 'obfuscateddomain0.com')

    def test_a_refused_name_leaves_no_entry(self):
        names = SoSHostnameMap()
        names.add_domain('example.com')
        names.reserve(['unknown.obfuscateddomain0.com'])
        self.assertEqual(names.get('ns.example.com'), 'ns.example.com')
        self.assertIn('a real item', names.unallocated['ns.example.com'])
        self.assertNotIn('ns.example.com', names.dataset)
        self.assertNotIn('ns.example.com', names.export_entries())


class ValueEqualItemTests(unittest.TestCase):
    """In a report sos clean has not cleaned, an item equal to a value is
    a real item and is given its own value, while the values a parser
    writes in a line are not looked at again. In one it has cleaned, the
    item is taken for the value and left as written."""

    @staticmethod
    def _frozen(parser, line, real):
        parser.mapping.run_pass.values_real = real
        parser.mapping.run_pass.freeze()
        try:
            return (parser.parse_line(line, LineTokens(line))[0],
                    dict(parser.mapping.misses))
        finally:
            _thaw(parser.mapping)

    def test_an_address_equal_to_a_value_gets_its_own(self):
        for parser, real in ((SoSIPParser(config={}), '10.0.0.1'),
                             (SoSIPv6Parser(config={}), '2001:db8:1::5'),
                             (SoSMacParser(config={}), '52:54:00:12:34:56')):
            with self.subTest(parser=parser.name):
                with parser.mapping.run_pass.values_as_real():
                    fake = parser.mapping.get(real)
                    own = parser.mapping.get(fake)
                self.assertNotIn(own, (real, fake))
                line = f"from {real} to {fake} and {real}"
                self.assertEqual(self._frozen(parser, line, True),
                                 (f"from {fake} to {own} and {fake}", {}))
                self.assertEqual(self._frozen(parser, line, False),
                                 (f"from {fake} to {fake} and {fake}", {}))

    def test_a_value_in_another_form_is_left_only_where_cleaned(self):
        ip_parser = SoSIPParser(config={})
        mac_parser = SoSMacParser(config={})
        with ip_parser.mapping.run_pass.values_as_real(), \
                mac_parser.mapping.run_pass.values_as_real():
            fake = ip_parser.mapping.get('10.0.0.1')
            own = ip_parser.mapping.get(fake)
            fake_mac = mac_parser.mapping.get('52:54:00:12:34:56')
            own_mac = mac_parser.mapping.get(fake_mac)

        def little(address):
            return bytes(int(part) for part in
                         address.split('.'))[::-1].hex().upper()

        tcp = ('   3: {}:A08C 0A000062:0050 06 00000000:00000000 '
               '03:000000AA 00000000     0        0 0 3 0000000089e0ced8')
        name = 'E: ID_NET_NAME_MAC=enx{}'
        for parser, line, cleaned in (
                (ip_parser, tcp.format(little(fake)),
                 tcp.format(little(own))),
                (mac_parser, name.format(fake_mac.replace(':', '')),
                 name.format(own_mac.replace(':', '')))):
            with self.subTest(parser=parser.name):
                self.assertEqual(self._frozen(parser, line, True),
                                 (cleaned, {}))
                self.assertEqual(self._frozen(parser, line, False),
                                 (line, {}))

    def test_a_text_of_a_values_shape_is_one_only_where_cleaned(self):
        # as an archive cleaned with another mapping file holds them
        shaped = {
            SoSHostnameMap: ('host0', 'host3.obfuscateddomain1.net',
                             'OBFUSCATEDDOMAIN2.IO', 'host4.lan',
                             'www.obfuscateddomain0.com',
                             'unknown.obfuscateddomain0.com',
                             'host1.host2.obfuscateddomain0.net',
                             'obfuscateddomain3', 'obfuscateduser4'),
            # and those of the other maps of words: a login that is a
            # person's name joined is written with the keyword map's value
            SoSUsernameMap: ('obfuscateduser4', 'obfuscatedword0',
                             'OBFUSCATEDDOMAIN3'),
            SoSKeywordMap: ('obfuscatedword0', 'ObfuscatedWord12',
                            'obfuscateduser4', 'obfuscateddomain3'),
        }
        real = ('gibson.example.com', 'hostess', 'host3x', 'host-3',
                'obfuscateduser', 'obfuscatedworder1', 'dade',
                'obfuscateddomain', 'obfuscatedhost1', 'xobfuscateduser1')
        for kind, texts in shaped.items():
            with self.subTest(kind=kind.__name__):
                mapping = kind()
                with mapping.run_pass.values_as_real(True):
                    for item in texts + real:
                        self.assertFalse(mapping.taken_as_fake(item), item)
                self.assertEqual(_take_shaped(mapping), set())
                with mapping.run_pass.values_as_real(False):
                    for item in texts:
                        self.assertTrue(mapping.taken_as_fake(item), item)
                    for item in real:
                        self.assertFalse(mapping.taken_as_fake(item), item)
                self.assertEqual(_take_shaped(mapping), set(texts))
                self.assertEqual(_take_shaped(mapping), set())
                self.assertEqual(len(mapping.dataset), 0)
        # an address has no shape of its own
        self.assertFalse(SoSIPMap().value_shaped('100.0.0.1'))

    def test_in_a_cleaned_report_a_value_is_given_nothing(self):
        ip_map = SoSIPMap()
        fake = ip_map.get('10.0.0.1')
        # a map no pass has told takes nothing for a value
        self.assertIsNone(ip_map.run_pass.values_real)
        self.assertEqual(ip_map.candidate(fake), fake)
        self.assertFalse(ip_map.ignore_item(fake))
        ip_map.run_pass.values_real = False
        self.assertIsNone(ip_map.candidate(fake))
        self.assertEqual(ip_map.get(fake), fake)
        self.assertNotIn(fake, ip_map.dataset)
        ip_map.run_pass.values_real = True
        self.assertEqual(ip_map.candidate(fake), fake)

    def test_a_short_name_equal_to_a_value_is_looked_for_after_a_load(self):
        hosts = SoSHostnameParser(config={})
        hosts.mapping.add('example.com')
        fake = hosts.mapping.get('web.example.com')
        short = fake.split('.')[0]
        # a host whose short name is the value web's was given
        hosts.mapping.get(f"{short}.example.com")
        loaded = SoSHostnameParser(
            config={'hostname_map': hosts.mapping.export_section()})
        loaded.generate_item_regexes()
        own = loaded.mapping.dataset[short]
        self.assertNotEqual(own, short)
        line = f"web.example.com {short}"
        self.assertEqual(self._frozen(loaded, line, True),
                         (f"{fake} {own}", {}))
        self.assertEqual(self._frozen(loaded, line, False),
                         (f"{fake} {short}", {}))

    def test_the_first_claim_on_a_span_of_the_line_stands(self):
        claims = LineClaims('aa bb cc dd')
        # of two found at once that overlap, the first, or the shorter
        self.assertEqual(claims.claim(
            [(6, 8, 'Z'), (3, 8, 'YYY'), (3, 5, 'XX')], 'one'), 2)
        self.assertFalse(claims.free(4, 7))
        self.assertTrue(claims.free(5, 6))
        # a later claim on any of a span claimed before is refused
        self.assertEqual(claims.claim([(0, 4, 'Q'), (9, 11, 'W')], 'two'),
                         1)
        self.assertEqual(claims.ending_at(8), (6, 8, 'Z', 'one', 8))
        self.assertIsNone(claims.ending_at(7))
        self.assertEqual(claims.text(), 'aa XX Z W')
        feet_stomping = LineClaims('aa')
        self.assertTrue(feet_stomping.free(0, 2))
        self.assertEqual(feet_stomping.text(), 'aa')

    def test_claims_given_in_order_are_read_as_they_come(self):
        line = 'ab ' * 5000
        claims = LineClaims(line)
        # as a pattern's matches come, more than text() joins at once
        self.assertEqual(claims.claim(
            ((at, at + 2, 'XY') for at in range(3, len(line), 3)), 'one',
            ordered=True), 4999)
        self.assertEqual(claims.text(), 'ab ' + 'XY ' * 4999)
        # one out of order is claimed after the rest, where it is free
        claims = LineClaims('aa bb cc dd')
        self.assertEqual(claims.claim(
            iter([(3, 5, 'B'), (0, 2, 'A'), (6, 8, 'C'), (4, 7, 'D')]),
            'one', ordered=True), 3)
        self.assertEqual(claims.text(), 'A B C dd')
        # and a later stage's claims fall in among the earlier ones
        self.assertEqual(claims.claim([(9, 10, 'E'), (2, 3, '_')], 'two'),
                         2)
        self.assertEqual(claims.text(), 'A_B C Ed')
        self.assertEqual(claims.ending_at(3), (2, 3, '_', 'two', 3))
        # many fall in among them as a few do, each in its place
        line = 'a b ' * 40
        for every in (1, 13):
            with self.subTest(every=every):
                claims = LineClaims(line)
                claims.claim([(at, at + 1, 'A')
                              for at in range(0, len(line), 4)], 'one')
                self.assertEqual(claims.claim(
                    [(at, at + 1, 'B')
                     for at in range(2, len(line), 4 * every)], 'two'),
                    len(range(0, 40, every)))
                self.assertEqual(claims.text(), ''.join(
                    'A B ' if i % every == 0 else 'A b ' for i in range(40)))
                self.assertEqual(claims.ending_at(159),
                                 (158, 159, 'B', 'two', 159))

    def test_a_longer_claim_takes_the_place_only_of_those_that_give_way(
            self):
        def gives_way(owner):
            return owner == 'word'

        survival_trait = 'cereal_killer cereal'
        for earlier, later, cleaned, count in (
                # a word it holds whole gives way
                ([(0, 6, 'W')], [(0, 13, 'U')], 'U cereal', 0),
                ([(0, 6, 'W'), (14, 20, 'W')], [(0, 13, 'U')], 'U W', 0),
                # not one of an owner that does not, nor beside one, nor
                # one it holds only part of, nor one as long
                ([(0, 6, 'H')], [(0, 13, 'U')], 'H_killer cereal', 0),
                ([(0, 6, 'W'), (7, 13, 'H')], [(0, 13, 'U')],
                 'W_H cereal', 0),
                ([(0, 6, 'W')], [(3, 13, 'U')], 'W_killer cereal', 0),
                ([(14, 20, 'W')], [(14, 20, 'U')], 'cereal_killer W', 0),
                # and what is free is claimed as by claim()
                ([], [(0, 13, 'U'), (6, 20, 'X')], 'U cereal', 1)):
            claims = LineClaims(survival_trait)
            for start, end, value in earlier:
                claims.claim([(start, end, value)],
                             'word' if value == 'W' else value)
            with self.subTest(earlier=earlier, later=later):
                self.assertEqual(
                    claims.claim_over(later, 'user', gives_way), count)
                self.assertEqual(claims.text(), cleaned)

    def test_a_later_claim_may_cut_a_claims_open_tail(self):
        devil_book = 'gibson.ELLINGSON x'
        for later, cleaned in (
                ([], 'host0.ellingson x'),
                ([(7, 16, 'obfuscatedword0')], 'host0.obfuscatedword0 x'),
                ([(6, 7, '_'), (8, 10, 'II')], 'host0_eIIingson x'),
                ([(5, 8, 'no')], 'host0.ellingson x'),
                # and from there past its end
                ([(7, 18, 'U')], 'host0.U')):
            with self.subTest(later=later):
                claims = LineClaims(devil_book)
                # the value's tail, '.ellingson', is the text's
                claims.claim([(0, 16, 'host0.ellingson', 6)], 'hosts')
                claims.claim(later, 'words')
                self.assertEqual(claims.text(), cleaned)

    def test_a_claim_from_an_open_tail_past_its_end_cuts_it(self):
        def gives_way(owner):
            return owner == 'word'

        kernel_panic = 'ellingson.com.cereal_killer'
        domain = 'obfuscateddomain0.com.cereal_'
        for after, over, cleaned, count in (
                ([], False, 'obfuscateddomain0.com.U', 1),
                ([], True, 'obfuscateddomain0.com.U', 1),
                # not where a claim stands between, but one that gives way
                # to a claim it holds whole
                ([(21, 27, 'W', 'word')], False,
                 'obfuscateddomain0.com.cereal_W', 0),
                ([(21, 27, 'W', 'word')], True, 'obfuscateddomain0.com.U',
                 0),
                ([(21, 27, 'H', 'hosts')], True,
                 'obfuscateddomain0.com.cereal_H', 0)):
            claims = LineClaims(kernel_panic)
            # the value's tail, '.com.cereal_', is the text's
            claims.claim([(0, 21, domain, 9)], 'hosts')
            for start, end, value, owner in after:
                claims.claim([(start, end, value)], owner)
            later = [(14, 27, 'U')]
            with self.subTest(after=after, over=over):
                self.assertEqual(
                    claims.claim_over(later, 'user', gives_way) if over
                    else claims.claim(later, 'user'), count)
                self.assertEqual(claims.text(), cleaned)
        # a claim cut in the tail leaves the rest of the tail as a piece of
        # its own, the text as written, which a claim that holds it whole
        # takes whoever's it is, and does not count; one that does not
        # hold it whole, or holds a claim that does not give way, does not
        for tail, cut, later, cleaned in (
                (21, 'word', (14, 27), 'obfuscateddomain0.com.U'),
                (27, 'word', (14, 27), 'obfuscateddomain0.com.U'),
                (27, 'word', (14, 24), 'obfuscateddomain0.com.W_killer'),
                (21, 'hosts', (14, 27), 'obfuscateddomain0.com.W_killer')):
            claims = LineClaims(kernel_panic)
            claims.claim([(0, tail, 'obfuscateddomain0.com.'
                           + kernel_panic[14:tail], 9)], 'hosts')
            claims.claim([(14, 20, 'W')], cut)
            with self.subTest(tail=tail, cut=cut, later=later):
                self.assertEqual(claims.free_over(*later, gives_way),
                                 cleaned.endswith('.U'))
                self.assertEqual(claims.claim_over([(*later, 'U')], 'user',
                                                   gives_way), 0)
                self.assertEqual(claims.text(), cleaned)
        # a claim that runs past the end of the one that would take its
        # place is not held whole, and stays
        claims = LineClaims('janet.doe-labs')
        claims.claim([(6, 14, 'W')], 'word')
        self.assertFalse(claims.free_over(0, 9, gives_way))
        self.assertEqual(claims.claim_over([(0, 9, 'U')], 'user', gives_way),
                         0)
        self.assertEqual(claims.text(), 'janet.W')


class FrozenMapTests(unittest.TestCase):
    """A frozen map gives out no value, and is frozen by one caller at a
    time."""

    def test_a_frozen_map_is_not_frozen_again(self):
        ip_map = SoSIPMap()
        ip_map.run_pass.values_real = True
        ip_map.run_pass.freeze()
        self.assertEqual(ip_map.get('10.20.30.40'), '10.20.30.40')
        with self.assertRaises(CleanerFatalError):
            ip_map.run_pass.freeze()
        # the inner caller's thaw() would have ended the outer freeze and
        # dropped its misses
        self.assertEqual(ip_map.get('10.20.30.41'), '10.20.30.41')
        self.assertEqual(sorted(_thaw(ip_map)),
                         ['10.20.30.40', '10.20.30.41'])
        self.assertNotIn('10.20.30.40', ip_map.dataset)
        ip_map.run_pass.freeze()
        _thaw(ip_map)


class MapAllocationTests(unittest.TestCase):
    """A map gives a new item its value itself, after telling the cleaner,
    and takes in what another run committed without losing what it holds"""

    _domain_section = {
        'version': 1,
        'entries': {'gibson.example.com': 'obfuscateddomain0.com'},
    }

    def test_only_a_new_valid_item_is_announced(self):
        ip_map, mac_map = SoSIPMap(), SoSMacMap()
        # as in an archive sos clean cleaned before
        ip_map.run_pass.values_real = False
        ip_map.run_pass.before_allocate = mock.Mock()
        mac_map.run_pass.before_allocate = mock.Mock()
        for item in ('127.0.0.1', '999.1.1.1', '2.16.840.1'):
            self.assertEqual(ip_map.get(item), item)
            self.assertNotIn(item, ip_map.dataset)
        self.assertEqual(mac_map.get('ff:ff:ff:ff:ff:ff'),
                         'ff:ff:ff:ff:ff:ff')
        self.assertEqual(mac_map.add('zz:zz:zz:zz:zz:zz'),
                         'zz:zz:zz:zz:zz:zz')
        ip_map.run_pass.before_allocate.assert_not_called()
        mac_map.run_pass.before_allocate.assert_not_called()
        fake = ip_map.get('10.66.6.6')
        # neither the item again nor its obfuscated value is
        self.assertEqual(ip_map.get('10.66.6.6'), fake)
        self.assertEqual(ip_map.get(fake), fake)
        ip_map.run_pass.before_allocate.assert_called_once_with()

    def test_fqdn_brings_its_domain_and_short_name(self):
        parser = SoSHostnameParser(
            config={'hostname_map': self._domain_section})
        line, _ = parser.parse_line('zerocool.gibson.example.com logged in\n')
        self.assertEqual(line, 'host0.obfuscateddomain0.com logged in\n')
        _map = parser.mapping
        self.assertEqual(_map.dataset['zerocool'], 'host0')
        self.assertEqual(_map.hosts, {'zerocool': 'host0'})
        # no static-regex match: only the short name's regex changes it
        self.assertEqual(parser.parse_line('login from zerocool\n')[0],
                         'login from host0\n')
        # a name under a new domain brings that domain as well
        _map.get('acidburn.lab.gibson.example.com')
        self.assertLessEqual({'acidburn', 'lab.gibson.example.com',
                              'acidburn.lab.gibson.example.com'},
                             set(_map.dataset))

    def test_entries_folded_in_during_an_allocation_are_seen_by_it(self):
        theirs = SoSUsernameMap()
        self.assertEqual(theirs.get('acidburn'), 'obfuscateduser0')
        self.assertEqual(theirs.get('cereal'), 'obfuscateduser1')
        ours = SoSUsernameMap()

        def round_opens():
            # as the cleaner's round does, once
            ours.run_pass.before_allocate = None
            _fold_in(ours, theirs)

        ours.run_pass.before_allocate = round_opens
        # the item is new to this run and to the other: it gets a value
        # the other run gave to nothing
        self.assertEqual(ours.get('zerocool'), 'obfuscateduser2')
        self.assertEqual(ours.dataset['acidburn'], 'obfuscateduser0')
        ours.run_pass.before_allocate = round_opens
        # the other run takes in what this one committed, and gives an
        # item a value before this run meets it: that value is used
        _fold_in(theirs, ours)
        self.assertEqual(theirs.get('nikon'), 'obfuscateduser3')
        self.assertEqual(ours.get('nikon'), 'obfuscateduser3')
        self.assertEqual(ours.get('joey'), 'obfuscateduser4')
        self.assertEqual(len(set(ours.dataset.values())), 5)

    def test_fold_in_keeps_what_the_map_was_told_and_what_it_made(self):
        parser = SoSHostnameParser(
            config={'hostname_map': self._domain_section})
        _map = parser.mapping
        # a common word is replaced only as a host the preppers named
        _map.mark_known(['mail'])
        _map.run_pass.before_allocate = hook = mock.Mock()
        _map.run_pass.miss_context = 'etc/hosts'
        self.assertEqual(_map.get('zerocool.gibson.example.com'),
                         'host0.obfuscateddomain0.com')
        other = SoSHostnameMap(config=self._domain_section)
        other.get('zerocool.gibson.example.com')
        self.assertEqual(other.get('mail.gibson.example.com'),
                         'host1.obfuscateddomain0.com')
        self.assertEqual(_fold_in(_map, other), 2)
        self.assertIs(parser.mapping, _map)
        self.assertIs(_map.run_pass.before_allocate, hook)
        self.assertEqual(_map.run_pass.miss_context, 'etc/hosts')
        self.assertEqual(
            parser.parse_line('zerocool and mail logged in\n')[0],
            'host0 and host1 logged in\n')
        # the next host gets a value neither run has given
        self.assertEqual(_map.get('plague.gibson.example.com'),
                         'host2.obfuscateddomain0.com')

    def test_section_that_cannot_be_loaded_leaves_the_map_as_it_is(self):
        _map = SoSIPMap()
        fake = _map.get('10.20.30.40')
        for bad in ('davinci', None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as err:
                    _map.fold_in({'version': SoSIPMap.version, 'entries': {
                        '10.20.30.40': fake, '10.20.31.0/24': '100.0.1.0/24',
                        '10.20.30.41': bad}})
                self.assertIn('unreadable entry', str(err.exception))
                self.assertNotIn('davinci', str(err.exception))
                # nothing of it is taken in
                self.assertEqual(_map.dataset, {'10.20.30.40': fake})
        self.assertNotEqual(_map.get('10.20.30.41'), 'davinci')
