# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import json
import logging
import random
import time
import unittest
from ipaddress import ip_address, ip_interface, ip_network
from unittest import mock

from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.mappings.ip_map import SoSIPMap, RESERVED
from sos.cleaner.mappings.ipv6_map import (SoSIPv6Map, GLOBAL_PREFIX,
                                           PRIVATE_PREFIX)


class IPMapRebuildTests(unittest.TestCase):
    """IPv4 placement through the prefix-length index and the bare-to-CIDR
    table, the output form, and the rebuild of all of it from a section"""

    def test_ip_map_hosts_inside_network(self):
        ip_map = SoSIPMap()
        self.assertEqual(ip_map.get('10.73.5.0/24'), '100.0.0.0/24')
        # hosts take the next offset, bare in gives bare out
        self.assertEqual(ip_map.get('10.73.5.1'), '100.0.0.1')
        self.assertEqual(ip_map.get('10.73.5.2/24'), '100.0.0.2/24')
        self.assertEqual(ip_map.get('10.73.5.2'), '100.0.0.2')
        # network and broadcast addresses map to their fake counterparts
        self.assertEqual(ip_map.get('10.73.5.0'), '100.0.0.0')
        self.assertEqual(ip_map.get('10.73.5.255'), '100.0.0.255')
        self.assertEqual(ip_map.get('10.73.5.255/24'), '100.0.0.255/24')
        # a /32 inside the network is a host of it and keeps its prefix
        self.assertEqual(ip_map.get('10.73.5.7/32'), '100.0.0.3/32')
        self.assertEqual(ip_map.get('10.73.5.7'), '100.0.0.3')
        # one real address has one fake whichever form arrives first
        self.assertEqual(ip_map.get('10.73.5.1/24'), '100.0.0.1/24')
        self.assertEqual(ip_map.get('10.73.5.1/32'), '100.0.0.1/32')
        self.assertEqual(ip_map.get('10.73.5.2/32'), '100.0.0.2/32')

    def test_ip_map_reloaded_places_hosts_as_the_live_map_does(self):
        seen = ('10.73.5.10/24', '10.73.5.255', '10.73.5.0', '10.73.5.11',
                '10.73.9.255/24', '10.73.9.0/24', '10.73.8.1/31',
                '10.73.8.0/31')
        live = SoSIPMap()
        for item in seen:
            live.get(item)
        section = json.loads(json.dumps(live.export_section()))
        loaded = SoSIPMap(config=section)
        # a network's broadcast and network addresses took no host offset,
        # so the next hosts still land inside each fake network
        for item in ('10.73.5.12', '10.73.9.1/24', '10.73.9.2'):
            fake = live.get(item)
            self.assertTrue(fake.startswith('100.0.'), fake)
            self.assertEqual(loaded.get(item), fake)

    def test_ip_map_single_keeps_its_fake_when_network_appears(self):
        ip_map = SoSIPMap()
        single = ip_map.get('10.73.20.5')
        self.assertTrue(single.startswith('98.'))
        self.assertEqual(ip_map.get('10.73.20.0/24'), '100.0.0.0/24')
        # the address seen first as a single is not renumbered into the
        # network; consistency of one real address wins until pass two
        self.assertEqual(ip_map.get('10.73.20.5/24'), f'{single}/24')
        self.assertEqual(ip_map.get('10.73.20.6/24'), '100.0.0.1/24')

    def test_ip_map_small_prefixes(self):
        ip_map = SoSIPMap()
        self.assertEqual(ip_map.get('10.73.6.0/31'), '100.0.0.0/31')
        self.assertEqual(ip_map.get('10.73.6.1/31'), '100.0.0.1/31')
        self.assertEqual(ip_map.get('10.73.6.1'), '100.0.0.1')
        # a /32 outside any known network is a single address
        single = ip_map.get('10.73.7.9/32')
        self.assertTrue(single.endswith('/32'))
        self.assertTrue(single.startswith('98.'))
        self.assertEqual(ip_map.get('10.73.7.9'), single.split('/')[0])
        # a /30 has two hosts; the broadcast is still the broadcast
        self.assertEqual(ip_map.get('10.73.8.4/30'), '101.0.0.0/30')
        self.assertEqual(ip_map.get('10.73.8.5'), '101.0.0.1')
        self.assertEqual(ip_map.get('10.73.8.6'), '101.0.0.2')
        self.assertEqual(ip_map.get('10.73.8.7'), '101.0.0.3')

    def test_ip_map_singles_range_and_octets(self):
        ip_map = SoSIPMap()
        seen = set()
        # enough to cross two .255/.0 boundaries
        for i in range(600):
            single = ip_map.get(f'10.{i // 256}.{i % 256}.{(i * 7) % 251}'
                                + ('' if i % 2 else '/32'))
            bare = single.split('/')[0]
            addr = ip_interface(bare).ip
            self.assertTrue(ip_interface('98.0.0.0/7').network.
                            supernet_of(ip_interface(bare).network))
            self.assertNotIn(int(addr) % 256, (0, 255), bare)
            self.assertNotIn(bare, seen)
            seen.add(bare)
        self.assertEqual(ip_map.get('10.73.1.1'), '98.0.2.93')

    def test_ip_map_single_cursor_continues_from_file(self):
        ip_map = SoSIPMap(config={'version': 1, 'entries': {
            '10.73.1.5': '98.0.1.7', '10.73.1.6': '98.0.0.9',
            '10.73.2.0/24': '100.0.0.0/24', '10.73.2.7': '100.0.0.1',
        }})
        self.assertEqual(ip_map.get('10.73.1.9'), '98.0.1.8')
        # a known value is stepped over
        ip_map.insert_to_dataset('10.73.1.10/32', '98.0.1.9/32')
        self.assertEqual(ip_map.get('10.73.1.11'), '98.0.1.10')

    def test_ip_map_enclosing_network_is_longest_prefix(self):
        ip_map = SoSIPMap()
        # 100.0.0.0/8 holds the reserved 100.64.0.0/10, so the first
        # /8 block lands on 101; the /16 in it is placed in its fake, in
        # the first block that has neither its network address nor a host
        self.assertEqual(ip_map.get('10.0.0.0/8'), '101.0.0.0/8')
        self.assertEqual(ip_map.get('10.1.0.0/16'), '101.1.0.0/16')
        self.assertEqual(ip_map.get('10.1.2.3'), '101.1.0.1')
        self.assertEqual(ip_map.get('10.9.9.9'), '101.0.0.1')
        self.assertEqual(ip_map.get('10.1.0.0'), '101.1.0.0')
        self.assertEqual(ip_map.get('10.255.255.255'), '101.255.255.255')

    def test_a_network_that_fits_nowhere_claims_no_region(self):
        ip_map = SoSIPMap()
        # a real address first in every /12 of the pool: no fake /12 can
        # be placed, even where each holds a real one, see
        # test_networks_are_placed_where_every_block_holds_a_real_address
        ip_map.reserve([str(ip_address(start)) for start in range(
            int(ip_address('100.0.0.0')), int(ip_address('224.0.0.0')),
            1 << 20)])
        with self.assertLogs('sos', level='WARNING'):
            self.assertRegex(ip_map.get('172.16.0.0/12'),
                             r'^98\.0\.0\.\d+/12$')
        self.assertEqual(ip_map._claimed_regions, set())
        self.assertEqual(ip_map.fallback, ['172.16.0.0/12'])
        # every network of another length is still placed
        for network in ('10.20.0.0/16', '10.30.40.0/24', '10.30.40.64/26'):
            with self.subTest(network=network):
                fake = ip_network(ip_map.get(network))
                self.assertFalse(str(fake).startswith('98.'))
        self.assertEqual(len(ip_map._claimed_regions), 2)

    def test_a_network_is_nested_by_the_values_given_before_it(self):
        # a value below a network's, given after it, is put before it once
        # a network is nested: one where its parent starts takes the first
        # block of its parent's value
        ip_map = SoSIPMap()
        parent = ip_network(ip_map.get('10.73.0.0/16'))
        ip_map.get('10.80.6.202')
        nested = ip_network(ip_map.get('10.73.0.0/20'))
        self.assertEqual(nested.network_address, parent.network_address)
        # and an address after one higher: a network found later takes the
        # block that holds its address's value, which the network nested
        # before it could not
        ip_map = SoSIPMap()
        for item in ('10.73.0.0/16', '10.73.32.66', '10.73.60.127',
                     '10.73.230.121', '10.73.187.152', '10.73.194.104/30'):
            ip_map.get(item)
        self.assertIn(ip_address(ip_map.get('10.73.187.152')),
                      ip_network(ip_map.get('10.73.187.152/30')))


class IPv6MapTests(unittest.TestCase):
    """The integer-based IPv6 map: fake networks under 534f::/16 and
    fd53::/16 that never nest, hosts inside them, and a rebuild from the
    mapping file that continues every cursor"""

    def _fake_nets(self, ipv6_map):
        return [ipaddress.IPv6Network((net.fake_int, net.prefixlen))
                for net in ipv6_map.networks.values() if not net.fallen]

    def _assert_disjoint(self, nets):
        ordered = sorted(nets, key=lambda n: int(n.network_address))
        for first, second in zip(ordered, ordered[1:]):
            self.assertFalse(first.overlaps(second), f'{first} {second}')

    def test_an_address_with_a_short_prefix_is_placed_in_its_64(self):
        ipv6_map = SoSIPv6Map()
        values = {item: ipv6_map.get(item) for item in (
            '2001:db8:0:3::17/48', '2001:db8::5', '2001:db8:0:3::99',
            '2001:db8:0:3::17')}
        sixty_four = {item: ip_interface(value.split('/')[0] + '/64').network
                      for item, value in values.items()}
        self.assertEqual(values['2001:db8:0:3::17/48'],
                         values['2001:db8:0:3::17'] + '/48')
        self.assertEqual(sixty_four['2001:db8:0:3::17'],
                         sixty_four['2001:db8:0:3::99'])
        self.assertNotEqual(sixty_four['2001:db8:0:3::17'],
                            sixty_four['2001:db8::5'])
        # and in the value of its network
        self.assertTrue(ip_interface(values['2001:db8:0:3::17/48']).ip in
                        ip_network(ipv6_map.get('2001:db8::/48')))

    def test_ipv6_networks_keep_prefix_and_those_of_64_or_more_nest(self):
        ipv6_map = SoSIPv6Map()
        items = ['2a02:6b8::/32', '2a02:6b8:1337::/48',
                 '2a02:6b8:1337:1::/64', '2a02:6b8:1337:2::/64',
                 '2a02:6b8:1337:2:0:1::/96', '2001:4860::/40',
                 '2a02:6b8:1337:300::/56', '2a02:6b8:1337:4::/127',
                 'fd00:abcd::/48', 'fd00:abcd:1::/64']
        fakes = [ipv6_map.get(item) for item in items]
        for item, fake in zip(items, fakes):
            self.assertEqual(fake.split('/')[1], item.split('/')[1])
            net = ip_network(fake)
            prefix = 'fd53:' if item.startswith('fd') else '534f:'
            self.assertTrue(fake.startswith(prefix), fake)
            # the top 16 bits, the fake prefix
            self.assertEqual(int(net.network_address) & (0xffff << 112),
                             PRIVATE_PREFIX if item.startswith('fd')
                             else GLOBAL_PREFIX)
        # a /64 is placed inside the shorter network that holds it, and a
        # longer one inside its /64, and no other network inside or around
        # another
        value = dict(zip(items, fakes))
        nested = {'2a02:6b8:1337:1::/64': '2a02:6b8:1337::/48',
                  '2a02:6b8:1337:2::/64': '2a02:6b8:1337::/48',
                  '2a02:6b8:1337:2:0:1::/96': '2a02:6b8:1337:2::/64',
                  '2a02:6b8:1337:4::/127': '2a02:6b8:1337::/48'}
        for item, holder in nested.items():
            self.assertTrue(ip_network(value[item]).subnet_of(
                ip_network(value[holder])), item)
        self._assert_disjoint([ip_network(value[item]) for item in items
                               if item not in nested])
        self.assertEqual(ipv6_map.fallback, [])

    def test_a_network_longer_than_64_is_inside_its_64s_value(self):
        nets = ('2001:db8:77:13:1::/80', '2001:db8:77:13::1:0/112',
                '2001:db8:77:13::fc/126', '2001:db8:77:13::a/127')
        inside = {'2001:db8:77:13:1::5': nets[0],
                  '2001:db8:77:13::1:5': nets[1],
                  '2001:db8:77:13::fd': nets[2],
                  '2001:db8:77:13::b': nets[3], '2001:db8:77:13::a': nets[3]}
        hosts = ('2001:db8:77:13::5', '2001:db8:77:13:5054:ff:fe12:3456')
        # under a known /64, and under a /48 with no /64 known
        for known in ('2001:db8:77:13::/64', '2001:db8:77::/48'):
            with self.subTest(known=known):
                ipv6_map = SoSIPv6Map()
                held = ip_network(ipv6_map.get(known))
                before = ip_address(ipv6_map.get('2001:db8:77:13::9'))
                values = {net: ip_network(ipv6_map.get(net)) for net in nets}
                subnet = ip_network(ipv6_map.get('2001:db8:77:13::/64'))
                self.assertTrue(subnet.subnet_of(held))
                for net, value in values.items():
                    self.assertTrue(value.subnet_of(subnet), net)
                    self.assertEqual(value.prefixlen,
                                     ip_network(net).prefixlen)
                self._assert_disjoint(values.values())
                for host, net in inside.items():
                    self.assertIn(ip_address(ipv6_map.get(host)), values[net],
                                  host)
                # the two of a point-to-point link are its value's two
                self.assertEqual(
                    {ip_address(ipv6_map.get(host)) for host in
                     ('2001:db8:77:13::a', '2001:db8:77:13::b')},
                    set(values[nets[3]]))
                # the /64's own hosts, given before or after, are around them
                for fake in [before] + [ip_address(ipv6_map.get(host))
                                        for host in hosts]:
                    self.assertIn(fake, subnet)
                    self.assertFalse(any(fake in value
                                         for value in values.values()), fake)
                # a mapping file gives each again, and places the next ones
                # as the map that wrote it does
                loaded = SoSIPv6Map(config=ipv6_map.export_section())
                for item in nets + hosts + tuple(inside):
                    self.assertEqual(loaded.get(item), ipv6_map.get(item))
                for item in ('2001:db8:77:13::f0/127', '2001:db8:77:13::7',
                             '2001:db8:77:13:2::/80'):
                    self.assertEqual(loaded.get(item), ipv6_map.get(item),
                                     item)

    def test_a_network_at_its_64s_start_holds_no_other_host(self):
        ipv6_map = SoSIPv6Map()
        subnet = ip_network(ipv6_map.get('2001:db8:77:13::/64'))
        other = ip_address(ipv6_map.get('2001:db8:77:13::9'))
        # a host the /64 gave before is not taken into the link's value,
        # which keeps the link's two together
        link = ip_network(ipv6_map.get('2001:db8:77:13::/127'))
        self.assertTrue(link.subnet_of(subnet))
        self.assertNotIn(other, link)
        self.assertEqual({ip_address(ipv6_map.get(host)) for host in
                          ('2001:db8:77:13::', '2001:db8:77:13::1')},
                         set(link))
        # a /96 there is, holding a host it holds, given before it; the
        # /64's other hosts are given past it
        gateway = ip_address(ipv6_map.get('2001:db8:77:14::1'))
        embedded = ip_network(ipv6_map.get('2001:db8:77:14::/96'))
        subnet = ip_network(ipv6_map.get('2001:db8:77:14::/64'))
        self.assertEqual(embedded.network_address, subnet.network_address)
        self.assertIn(gateway, embedded)
        self.assertIn(ip_address(ipv6_map.get('2001:db8:77:14::5')), embedded)
        outside = ip_address(ipv6_map.get('2001:db8:77:14:1::5'))
        self.assertIn(outside, subnet)
        self.assertNotIn(outside, embedded)

    def test_a_network_a_mapping_file_placed_apart_keeps_its_value(self):
        written = SoSIPv6Map()
        written.get('2001:db8:77:13::/64')
        section = written.export_section()
        # as a map before this one placed a /112: in a range of its own
        section['entries']['2001:db8:77:13::1:0/112'] = {
            'obfuscated': '534f::1:0/112',
            'hosts': {'2001:db8:77:13::1:5': '534f::1:1'}}
        loaded = SoSIPv6Map(config=section)
        self.assertEqual(loaded.get('2001:db8:77:13::1:0/112'),
                         '534f::1:0/112')
        self.assertEqual(loaded.get('2001:db8:77:13::1:5'), '534f::1:1')
        self.assertEqual(loaded.get('2001:db8:77:13::1:6'), '534f::1:2')
        # a new one is placed inside its /64's value
        self.assertTrue(ip_network(loaded.get('2001:db8:77:13::2:0/112'))
                        .subnet_of(ip_network(
                            loaded.get('2001:db8:77:13::/64'))))

    def test_a_hand_edited_value_past_its_length_holds_none_inside(self):
        written = SoSIPv6Map()
        written.get('2001:db8:77::/48')
        written.get('2001:db8:77:1::5')
        section = written.export_section()
        entries = section['entries']
        # the /48 written as a /64's address, and the /64 one bit off
        entries['2001:db8:77::/48']['obfuscated'] = '534f:0:1:1::/48'
        entries['2001:db8:77:1::/64']['obfuscated'] = '534f:0:9:0:1::/64'
        plagued = SoSIPv6Map(config=section)
        host = ip_address(plagued.get('2001:db8:77:1::5'))
        values = []
        for item in ('2001:db8:77:3::/64', '2001:db8:77:1::/120',
                     '2001:db8:77:1:0:1::/96'):
            with self.subTest(item=item):
                value = ip_network(plagued.get(item))
                self.assertEqual(value.prefixlen, ip_network(item).prefixlen)
                self.assertNotIn(host, value)
                values.append(value)
        self._assert_disjoint(values)

    def test_ipv6_hosts_inside_their_fake_network(self):
        ipv6_map = SoSIPv6Map()
        net = ip_network(ipv6_map.get('2a02:6b8:1337::/48'))
        hosts = ['2a02:6b8:1337::1', '2a02:6b8:1337:0:5054:ff:fe12:3456',
                 '2a02:6b8:1337:7:a1b2:c3d4:e5f6:789a/48',
                 '2a02:6b8:1337:ffff::dead:beef',
                 '2a02:6b8:1337:ffff:0000:0000:0000:0002']
        fakes = [ipv6_map.get(h) for h in hosts]
        self.assertEqual(len(set(fakes)), len(fakes))
        for host, fake in zip(hosts, fakes):
            if '/' in host:
                self.assertTrue(fake.endswith('/48'), fake)
            else:
                self.assertNotIn('/', fake)
            self.assertIn(ip_interface(fake).ip, net, f'{host} {fake}')
        # the network address itself maps to the fake network address
        self.assertEqual(ipv6_map.get('2a02:6b8:1337::'),
                         net.network_address.compressed)
        # a host of a bare /64 lands in a fresh /64, not the /48
        other = ipv6_map.get('2a02:6b8:1338::9')
        self.assertNotIn(ip_address(other), net)
        self.assertIn(
            ip_network('2a02:6b8:1338::/64'),
            list(ipv6_map.networks))

    def test_a_host_under_a_network_shorter_than_64_is_in_its_64(self):
        ipv6_map = SoSIPv6Map()
        site = ip_network(ipv6_map.get('2001:db8:77::/48'))
        hosts = ('2001:db8:77:40::47', '2001:db8:77:41::47',
                 '2001:db8:77:1::53', '2001:db8:77:40::48')
        fakes = [ip_address(ipv6_map.get(host)) for host in hosts]

        def subnet(fake):
            return ip_network((int(fake) >> 64 << 64, 64))

        # one /64 inside the /48's value for each /64, as with main, where
        # these read as one subnet
        self.assertTrue(all(fake in site for fake in fakes))
        self.assertEqual(len({subnet(fake) for fake in fakes[:3]}), 3)
        self.assertEqual(subnet(fakes[0]), subnet(fakes[3]))
        # so a /64 a file names, and a /96 inside the value of its /64
        own = ip_network(ipv6_map.get('2001:db8:77:13::/64'))
        self.assertTrue(own.subnet_of(site))
        self.assertNotIn(own, {subnet(fake) for fake in fakes})
        embedded = ip_network(ipv6_map.get('2001:db8:77:50:0:1::/96'))
        gateway = ip_address(ipv6_map.get('2001:db8:77:50::1'))
        self.assertTrue(embedded.subnet_of(subnet(gateway)))
        self.assertTrue(subnet(gateway).subnet_of(site))
        values = list(ipv6_map.dataset.values())
        self.assertEqual(len(values), len(set(values)))
        # and from a mapping file, which places a new /64 apart
        loaded = SoSIPv6Map(config=ipv6_map.export_section())
        for host in hosts:
            self.assertEqual(loaded.get(host), ipv6_map.get(host))
        held = {subnet(ip_address(value)) for value in loaded.values}
        dade = ip_address(loaded.get('2001:db8:77:42::1'))
        self.assertIn(dade, site)
        self.assertNotIn(subnet(dade), held)

    def test_ipv6_short_prefixes_unchanged_and_hosts_distinct(self):
        ipv6_map = SoSIPv6Map()
        for item in ('2a02::/16', '2000::/3', '2A02::/16'):
            self.assertEqual(ipv6_map.get(item), item)
            self.assertNotIn(item, ipv6_map.dataset)
        self.assertEqual(ipv6_map.export_entries(), {})
        # a host carrying a site prefix is still obfuscated, with the
        # prefix kept as text, in its own /64
        fake = ipv6_map.get('2a02:6b8::5/16')
        self.assertTrue(fake.startswith('534f:') and fake.endswith('/16'))
        self.assertEqual(ipv6_map.get('2a02:6b8::5'), fake.split('/')[0])
        # hosts under distinct real /16s get distinct fake networks
        first = ipv6_map.get('2a02:1::1')
        second = ipv6_map.get('2a03:1::1')
        self.assertNotEqual(ip_address(first).packed[:8],
                            ip_address(second).packed[:8])

    def test_ipv6_special_addresses(self):
        ipv6_map = SoSIPv6Map()
        self.assertIsNone(SoSIPv6Map().known('not:an:address'))
        for item in ('::1', '::1/128', '::', '::/0', 'fe80::1',
                     'fe80::5054:ff:fe12:3456/64', 'FE80::1'):
            self.assertIsNone(SoSIPv6Map().known(item))
            self.assertTrue(ipv6_map.ignore_item(item), item)
            self.assertEqual(ipv6_map.get(item), item)
        # a real address under the private marker prefix is not a fake
        fake = ipv6_map.get('fd53:abcd::1')
        self.assertNotEqual(fake, 'fd53:abcd::1')
        self.assertTrue(fake.startswith('fd53:'))
        self.assertFalse(ipv6_map.ignore_item('534f:abcd::1'))

    def test_a_tc_filter_handle_is_no_address(self):
        parser = SoSIPv6Parser(config={})
        line = ('filter parent 1: protocol ip pref 1 u32 chain 0 fh 800::800 '
                'order 2048 key ht 800 bkt 0 flowid 1:10')
        self.assertEqual(parser.scan_line(line), [])
        self.assertEqual(parser.parse_line(line), (line, 0))
        # an address in the same reserved range is a host's elsewhere, as
        # a lab may give one
        self.assertEqual(parser.scan_line('inet6 800::800/64 scope global'),
                         [('800::800/64', 6)])

    def test_ipv6_fake_recognized_in_every_spelling(self):
        ipv6_map = SoSIPv6Map()
        # as in an archive sos clean cleaned before
        ipv6_map.run_pass.values_real = False
        fake = ipv6_map.get('2a02:6b8:1337::c0de/64')
        bare = fake.split('/')[0]
        forms = (fake, bare, bare.upper(), ip_address(bare).exploded,
                 f'{bare}/128', ip_address(bare).exploded.upper())
        for form in forms:
            self.assertTrue(ipv6_map.ignore_item(form), form)
            self.assertEqual(ipv6_map.get(form), form)

    def test_ipv6_many_networks_valid_and_distinct(self):
        ipv6_map = SoSIPv6Map()
        fakes = set()
        for i in range(1, 600):
            fake = ipv6_map.get(f'{i:x}::/64')
            ip_network(fake)
            fakes.add(fake)
            host = ipv6_map.get(f'{i:x}::{i:x}')
            self.assertIn(ip_address(host), ip_network(fake))
        self.assertEqual(len(fakes), 599)
        self._assert_disjoint([ip_network(f) for f in fakes])
        for entry in ipv6_map.export_entries().values():
            ip_network(entry['obfuscated'])
            for fake_host in entry['hosts'].values():
                ip_address(fake_host)

    def test_ipv6_exhausted_length_falls_back(self):
        ipv6_map = SoSIPv6Map()
        # a /17 has one candidate, the top half, which the single
        # block occupies
        with self.assertLogs('sos', level='WARNING') as logs:
            fallen = ipv6_map.get('2a02:8000::/17')
        self.assertIn('2a02:8000::/17', logs.output[0])
        self.assertTrue(fallen.startswith('534f:ffff:'), fallen)
        self.assertTrue(fallen.endswith('/17'), fallen)
        ip_interface(fallen)
        self.assertEqual(ipv6_map.fallback, ['2a02:8000::/17'])
        host = ipv6_map.get('2a02:8000::5/17')
        self.assertTrue(host.startswith('534f:ffff:'), host)
        self.assertTrue(host.endswith('/17'), host)
        self.assertNotEqual(host.split('/')[0], fallen.split('/')[0])
        # the fallen network is never retried, and the real prefix of
        # it still does not block real networks from being placed
        self.assertEqual(ipv6_map.get('2a02:8000::/17'), fallen)
        self.assertEqual(ipv6_map.fallback, ['2a02:8000::/17'])
        ip_network(ipv6_map.get('2a02:8000:1::/48'))

    @staticmethod
    def _index(ipv6_map):
        return {plen: {net_int: str(net.real) for net_int, net in nets.items()}
                for plen, nets in ipv6_map._net_index.items()}

    @staticmethod
    def _records(ipv6_map):
        return {str(real): (net.fake_int, net.fallen, net.host_cursor,
                            net.hosts)
                for real, net in ipv6_map.networks.items()}

    def _populate(self, ipv6_map):
        for item in ('2a02:6b8:1337::/48', '2a02:6b8:1337::1',
                     '2a02:6b8:1337:7::7/48', '2a02:6b8:1337:1::/64',
                     '2a02:6b8:1337:1::5', '2a02:6b8:f00d::1',
                     'fd00:abcd::/48', 'fd00:abcd::9', 'fd00:beef::1',
                     '2a02:8000::/17', '2a02:8000::5/17',
                     '2a02:6b8:1337:4::/127', '2a02:6b8:1337:4::1'):
            with mock.patch.object(logging.getLogger('sos'), 'warning'):
                ipv6_map.get(item)

    def test_ipv6_reload_continues_every_cursor(self):
        fresh = SoSIPv6Map()
        self._populate(fresh)
        section = fresh.export_section()
        self.assertEqual(section['fallback'], ['2a02:8000::/17'])
        loads = {}
        for order in ('as given', 'shuffled'):
            entries = list(section['entries'].items())
            if order == 'shuffled':
                random.Random(1337).shuffle(entries)
            loaded = SoSIPv6Map(config=dict(section, entries=dict(entries)))
            loads[order] = loaded
            for attr in ('_hosts', '_occupied', '_net_cursor',
                         '_single_cursor', 'fallback'):
                with self.subTest(order=order, attr=attr):
                    self.assertEqual(getattr(loaded, attr),
                                     getattr(fresh, attr))
            self.assertEqual(self._index(loaded), self._index(fresh))
            self.assertEqual(self._records(loaded), self._records(fresh))
        for item in ('2a02:6b8:1337::2', '2a02:6b8:1337:9::/64',
                     '2a02:6b8:cafe::/48', 'fd00:abcd::a',
                     'fd00:cafe::1', '2a02:8000::6/17',
                     '2a02:6b8:1337:1::6', '2a02:6b8:1337:4::1/127'):
            value = fresh.get(item)
            for order, loaded in loads.items():
                with self.subTest(order=order, item=item):
                    self.assertEqual(loaded.get(item), value)

    def test_a_real_address_under_a_fake_prefix_is_never_a_value(self):
        # a site's ULA prefix may be drawn under fd53::/16 too
        for items in (['fd53:0:0:1::5'], ['fd53:0:0:1::/64', 'fd00:1::/64'],
                      ['fd00:1::/64', 'fd53:0:0:1::/64'],
                      ['fd53:0:1::/48', 'fd53:0:1::9']):
            with self.subTest(items=items):
                # as a round of an archive not cleaned before gives them
                ipv6_map = SoSIPv6Map()
                ipv6_map.run_pass.values_real = True
                ipv6_map.reserve(items)
                values = [ipv6_map.get(item) for item in items]
                self.assertEqual(ipv6_map.unallocated, {})
                for item, value in zip(items, values):
                    self.assertNotEqual(item, value)
                fakes = self._fake_nets(ipv6_map)
                for item in items:
                    real = ip_interface(item).ip
                    self.assertFalse([net for net in fakes if real in net])

    def test_a_real_address_under_a_fake_prefix_is_never_a_value_later(self):
        # the mapping file holds it: a later run, which does not reserve
        # it, places what is new as the run that did would
        first = SoSIPv6Map()
        first.reserve(['fd53:0:0:5::7'])
        first.get('fd53:0:0:5::7')
        section = json.loads(json.dumps(first.export_section()))
        later = SoSIPv6Map(config=section)
        items = ['fd00:a::/64', 'fd00:b::/64', 'fd00:c::/64', 'fd00:d::/64']
        for ipv6_map in (first, later):
            ipv6_map.reserve(items)
        self.assertEqual([later.get(item) for item in items],
                         [first.get(item) for item in items])
        self.assertEqual(later.unallocated, {})
        self.assertNotIn('fd53:0:0:5::/64', later.dataset.values())

    def test_an_ipv6_identity_entry_is_never_written(self):
        ipv6_map = SoSIPv6Map()
        ipv6_map.get('2001:db8:5::7/64')
        net = ipv6_map.networks[ip_network('2001:db8:5::/64')]
        net.hosts['2001:db8:5::9'] = '2001:db8:5::9'
        with self.assertLogs('sos', level='WARNING') as logs:
            entries = ipv6_map.export_section()['entries']
        self.assertIn('2001:db8:5::9', logs.output[0])
        self.assertNotIn('2001:db8:5::9', entries['2001:db8:5::/64']['hosts'])
        self.assertIn('2001:db8:5::7', entries['2001:db8:5::/64']['hosts'])


class NestedNetworkTests(unittest.TestCase):
    """A network inside a known network gets its fake inside that
    network's fake, the outer network's hosts are given around it, and a
    loaded map keeps both."""

    def test_a_network_inside_another_keeps_its_place_at_the_edges(self):
        ip_map = SoSIPMap()
        outer = ip_network(ip_map.get('10.20.0.0/16'))
        host = ip_address(ip_map.get('10.20.99.1'))
        # at the outer network's start, at its end, and at neither
        start = ip_network(ip_map.get('10.20.0.0/24'))
        end = ip_network(ip_map.get('10.20.255.0/24'))
        middle = ip_network(ip_map.get('10.20.7.0/24'))
        for inner in (start, end, middle):
            self.assertTrue(inner.subnet_of(outer), inner)
        self.assertEqual(end.broadcast_address, outer.broadcast_address)
        for inner in (start, middle):
            self.assertNotEqual(inner.broadcast_address,
                                outer.broadcast_address)
        self.assertNotEqual(middle.network_address, outer.network_address)
        # the first block holds a host the /16 already gave, so a network
        # at its start cannot have it and is placed past its hosts
        self.assertNotIn(host, start)
        self.assertNotIn(host, middle)
        self.assertEqual(len({start, end, middle}), 3)

    def test_the_outer_networks_hosts_are_given_around_those_inside(self):
        ip_map = SoSIPMap()
        outer = ip_network(ip_map.get('10.30.0.0/24'))
        inner = ip_network(ip_map.get('10.30.0.0/30'))
        self.assertEqual(inner, ip_network((outer.network_address, 30)))
        hosts = [ip_address(ip_map.get(f'10.30.0.{n}')) for n in range(4, 9)]
        for host in hosts:
            self.assertIn(host, outer)
            self.assertNotIn(host, inner)
        inside = ip_address(ip_map.get('10.30.0.2'))
        self.assertIn(inside, inner)
        self.assertEqual(len(set(hosts + [inside])), 6)

    def test_a_loaded_map_keeps_the_networks_inside_others(self):
        ip_map = SoSIPMap()
        for item in ('10.40.0.0/16', '10.40.0.0/24', '10.40.0.9',
                     '10.40.200.0/24', '10.40.9.9', '10.41.0.0/16'):
            ip_map.get(item)
        loaded = SoSIPMap()
        loaded.load_config(dict(ip_map.dataset),
                           {'fallback': list(ip_map.fallback)})
        self.assertEqual(loaded._occupied, ip_map._occupied)
        self.assertEqual(loaded._children, ip_map._children)
        # what comes next is what the map it was saved from would give
        for item in ('10.40.9.10', '10.40.0.10', '10.40.50.0/24',
                     '10.42.0.0/16', '10.40.0.0/26'):
            self.assertEqual(loaded.get(item), ip_map.get(item), item)
        self.assertEqual(loaded._children, ip_map._children)

    @staticmethod
    def _values_held_twice(ip_map):
        held = {}
        for item, value in ip_map.dataset.items():
            held.setdefault(ip_map.value_key(value), set()).add(
                ip_map.value_key(item))
        return {value: reals for value, reals in held.items()
                if len(reals) > 1}

    def test_a_network_found_later_takes_no_block_another_host_is_in(self):
        # the /16's hosts were given values before the /17 that holds them
        # was known, and the /28 is not where they are
        first = SoSIPMap()
        first.get('10.20.0.0/16')
        for num in range(1, 21):
            first.get(f'10.20.1.{num}')
        for ip_map in (first, SoSIPMap(config=first.export_section())):
            with self.subTest(loaded=ip_map is not first):
                half = ip_network(ip_map.get('10.20.0.0/17'))
                node = ip_network(ip_map.get('10.20.32.0/28'))
                self.assertTrue(node.subnet_of(half))
                hosts = [ip_address(ip_map.get(f'10.20.1.{num}'))
                         for num in range(1, 21)]
                self.assertTrue(all(host in half for host in hosts))
                self.assertFalse([host for host in hosts if host in node])
                self.assertIn(ip_address(ip_map.get('10.20.32.1')), node)
                self.assertEqual(self._values_held_twice(ip_map), {})
                self.assertEqual(ip_map.unallocated, {})

    def test_many_networks_are_placed_inside_one(self):
        ip_map = SoSIPMap()
        outer = ip_network(ip_map.get('10.128.0.0/14'))
        base = int(ip_address('10.128.0.0'))
        nodes = [ip_network(ip_map.get(f"{ip_address(base + 64 * num)}/26"))
                 for num in range(3000)]
        self.assertTrue(all(node.subnet_of(outer) for node in nodes))
        self.assertEqual(len(set(nodes)), 3000)

    def test_a_large_block_is_not_read_address_by_address(self):
        ip_map = SoSIPMap()
        for item in ('10.0.0.0/8', '10.0.0.5'):
            ip_map.get(item)
        start = time.process_time()
        ip_map.get('10.0.0.0/9')
        self.assertLess(time.process_time() - start, 1)


class IPAllocatorTests(unittest.TestCase):
    """The per-prefix-length region allocator for fake IPv4 networks, its
    reserved ranges, and the fallback for networks that cannot be placed"""

    def _nets(self, ip_map, items):
        return [ip_interface(ip_map.get(item)).network for item in items]

    def _assert_disjoint(self, nets):
        ordered = sorted(nets, key=lambda n: int(n.network_address))
        for first, second in zip(ordered, ordered[1:]):
            self.assertFalse(first.overlaps(second), f'{first} {second}')
        for net in nets:
            for res in RESERVED:
                self.assertFalse(net.overlaps(res), f'{net} in {res}')

    def test_ip_allocator_mixed_lengths_never_overlap(self):
        ip_map = SoSIPMap()
        items = ['10.0.0.0/8', '11.0.0.0/8', '172.20.0.0/16',
                 '172.21.0.0/16', '192.168.7.0/24', '192.168.8.0/24',
                 '10.9.8.0/30', '12.0.0.0/7', '172.22.0.0/15']
        nets = self._nets(ip_map, items)
        # the /30 is in 10.0.0.0/8, and so is its fake in the /8's fake
        self._assert_disjoint(nets[:6] + nets[7:])
        self.assertTrue(nets[6].subnet_of(nets[0]))
        for item, net in zip(items, nets):
            self.assertEqual(net.prefixlen, int(item.split('/')[1]))
        # the /16s share one region and the /24s another
        self.assertEqual(nets[2].network_address.packed[0],
                         nets[3].network_address.packed[0])
        self.assertEqual(nets[4].network_address.packed[0],
                         nets[5].network_address.packed[0])
        self.assertNotEqual(nets[2].network_address.packed[0],
                            nets[4].network_address.packed[0])

    def test_ip_allocator_alternating_sizes_do_not_fragment(self):
        ip_map = SoSIPMap()
        nets = []
        for i in range(500):
            nets.append(ip_interface(
                ip_map.get(f'10.{i // 256}.{i % 256}.0/24')).network)
            nets.append(ip_interface(
                ip_map.get(f'{(i // 256) + 20}.{i % 256}.0.0/16')).network)
        self.assertEqual(len(set(nets)), 1000)
        self._assert_disjoint(nets)
        self.assertEqual(ip_map.fallback, [])
        # 500 /24s fit one region; 500 /16s need two (192 of 256 slots
        # per region are usable in 100.0.0.0/8); four /8s at most
        firsts = {n.network_address.packed[0] for n in nets}
        self.assertLessEqual(len(firsts), 4)
        self.assertEqual(len({n.network_address.packed[0]
                              for n in nets if n.prefixlen == 24}), 1)

    def test_ip_allocator_skips_reserved_ranges(self):
        ip_map = SoSIPMap()
        # 100.0.0.0/8 has 192 /16 slots once 100.64.0.0/10 is skipped
        nets = self._nets(ip_map, (f'10.{i}.0.0/16' for i in range(150)))
        self._assert_disjoint(nets)
        self.assertIn(ip_interface('100.63.0.0/16').network, nets)
        self.assertNotIn(ip_interface('100.64.0.0/16').network, nets)
        self.assertIn(ip_interface('100.128.0.0/16').network, nets)
        self.assertTrue(all(str(n).startswith('100.') for n in nets))
        # a direct /10 avoids both the reserved block and the region
        self.assertEqual(ip_map.get('11.0.0.0/10'), '101.0.0.0/10')
        # the 193rd /16 opens a second region
        more = self._nets(ip_map, (f'12.{i}.0.0/16' for i in range(50)))
        self._assert_disjoint(nets + more + [ip_interface(
            '101.0.0.0/10').network])
        self.assertEqual(str(more[-1]), '102.7.0.0/16')

    def test_no_fake_network_holds_a_real_address(self):
        ip_map = SoSIPMap()
        # what pass one found in two rounds: a real network and a real
        # address where the first fake /24s would go, and the network to
        # place
        ip_map.reserve(['100.0.1.7', '10.50.0.0/24', 'phreak'])
        ip_map.reserve(['100.0.0.0/24', '100.0.1.7'])
        fake = ip_network(ip_map.get('10.50.0.0/24'))
        self.assertEqual(str(fake), '100.0.2.0/24')
        # a real network in the pool is never given itself
        real = ip_map.get('100.0.0.0/24')
        self.assertNotEqual(real, '100.0.0.0/24')
        self.assertFalse(ip_network(real).overlaps(fake))
        self.assertNotIn(ip_address('100.0.1.7'), ip_network(real))
        # nor is one that pass one did not find, where the next fake /24
        # would go
        self.assertEqual(real, '100.0.3.0/24')
        self.assertEqual(ip_map.get('100.0.4.0/24'), '100.0.5.0/24')

    def test_networks_are_placed_where_every_block_holds_a_real_address(self):
        # as a host open to the internet logs thousands of public addresses:
        # one in each quarter of every /8 of the pool, the first of
        # 101.0.0.0/8, and one where the first hosts of 102.0.0.0/8 go
        reals = [f"{first}.{second}.7.9" for first in range(100, 224)
                 for second in (1, 70, 130, 200)]
        reals += ['101.0.0.0', '102.0.0.2']
        nets = ('10.0.0.0/8', '10.0.0.0/9', '10.1.2.0/24', '44.0.0.0/10')
        hosts = ('10.9.9.1', '10.9.9.2', '10.1.2.3', '44.1.1.1')

        def placed(ip_map):
            fakes = {item: ip_network(ip_map.get(item)) for item in nets}
            self.assertEqual(ip_map.fallback, [])
            self.assertEqual(ip_map._real_in_pool,
                             sorted(set(ip_map._real_in_pool)))
            self.assertTrue(fakes['10.0.0.0/9'].subnet_of(fakes['10.0.0.0/8']))
            self.assertTrue(
                fakes['10.1.2.0/24'].subnet_of(fakes['10.0.0.0/9']))
            for host in hosts:
                self.assertIn(ip_address(ip_map.get(host)),
                              fakes['44.0.0.0/10' if host[:2] == '44'
                                    else '10.0.0.0/8'])
            # no value is a real address, nor the first or last of a fake
            values = {value.split('/')[0]
                      for value in ip_map.dataset.values()}
            self.assertTrue(values.isdisjoint(reals), values & set(reals))
            for fake in fakes.values():
                self.assertNotIn(str(fake.network_address), reals)
                self.assertNotIn(str(fake.broadcast_address), reals)
            return fakes

        ip_map = SoSIPMap()
        ip_map.reserve(reals[::2] + list(nets))
        ip_map.reserve(reals + list(hosts))
        fakes = placed(ip_map)
        self.assertEqual(fakes['10.0.0.0/8'], ip_network('102.0.0.0/8'))
        self.assertEqual(ip_map.get('10.9.9.2'), '102.0.0.3')
        # and in a run that loads the mapping file
        again = SoSIPMap(config=json.loads(json.dumps(
            ip_map.export_section())))
        again.reserve(reals + ['10.2.0.0/16', '10.9.9.3'])
        self.assertEqual(placed(again), fakes)
        self.assertTrue(ip_network(again.get('10.2.0.0/16')).subnet_of(
            fakes['10.0.0.0/8']))
        self.assertNotIn(again.get('10.9.9.3'), reals)

    def test_ip_allocator_small_pool_falls_back(self):
        with mock.patch('sos.cleaner.mappings.ip_map.POOL_END',
                        int(ip_interface('100.255.255.255').ip)):
            ip_map = SoSIPMap()
            # 100.0.0.0/9 holds the reserved /10, so one /9 fits the pool
            self.assertEqual(ip_map.get('10.0.0.0/9'), '100.128.0.0/9')
            with self.assertLogs('sos', level='WARNING') as logs:
                fallen = ip_map.get('11.0.0.0/9')
            self.assertTrue(fallen.startswith('98.'), fallen)
            self.assertTrue(fallen.endswith('/9'), fallen)
            self.assertIn('11.0.0.0/9', logs.output[0])
            self.assertEqual(ip_map.fallback, ['11.0.0.0/9'])
            # hosts under it are singles, with the prefix kept on output
            host = ip_map.get('11.1.2.3')
            self.assertTrue(host.startswith('98.'))
            self.assertNotIn('/', host)
            self.assertEqual(ip_map.get('11.1.2.3/9'), f'{host}/9')
            self.assertTrue(ip_map.get('11.1.2.4/9').startswith('98.'))
            # asked again, the network keeps its single and is not retried
            self.assertEqual(ip_map.get('11.0.0.0/9'), fallen)
            self.assertEqual(ip_map.fallback, ['11.0.0.0/9'])

    def test_ip_allocator_too_short_prefix_falls_back(self):
        ip_map = SoSIPMap()
        with self.assertLogs('sos', level='WARNING'):
            fallen = ip_map.get('72.0.0.0/2')
        self.assertTrue(fallen.startswith('98.') and fallen.endswith('/2'))
        self.assertNotIn('64.0.0.0/2', [str(n) for n in ip_map._networks])
        self.assertTrue(ip_map.get('73.1.1.1').startswith('98.'))
        # the real value never leaks
        self.assertNotEqual(ip_map.get('72.0.0.0/2'), '72.0.0.0/2')

    def _populate(self, ip_map):
        for item in ('10.73.8.0/24', '10.73.8.10/24', '10.73.8.11/24',
                     '10.73.8.12', '10.73.8.13/32', '10.0.0.0/8',
                     '10.9.8.7', '198.51.100.5', '203.0.113.9/32',
                     '10.73.9.0/23', '10.73.9.200/23', '172.30.0.0/16',
                     '172.30.4.4', '72.0.0.0/2', '72.1.1.1', '72.1.1.2/2'):
            with mock.patch.object(logging.getLogger('sos'), 'warning'):
                ip_map.get(item)

    def test_ip_allocator_reload_continues_every_cursor(self):
        fresh = SoSIPMap()
        self._populate(fresh)
        section = fresh.export_section()
        # the network is recorded in its normalized form
        self.assertEqual(section['fallback'], ['64.0.0.0/2'])
        loads = {}
        for order in ('as given', 'shuffled'):
            entries = list(section['entries'].items())
            if order == 'shuffled':
                random.Random(1337).shuffle(entries)
            loads[order] = SoSIPMap(config=dict(section,
                                                entries=dict(entries)))
            for attr in ('dataset', '_networks', '_net_index',
                         '_bare_to_cidr', '_host_cursor', '_occupied',
                         '_regions', '_region_cursor', '_claimed_regions',
                         '_fallback_nets', 'fallback', '_single_cursor'):
                with self.subTest(order=order, attr=attr):
                    self.assertEqual(getattr(loads[order], attr),
                                     getattr(fresh, attr))
        # and so the next allocations agree, whatever the kind
        for item in ('10.73.10.0/24', '172.31.0.0/16', '11.0.0.0/8',
                     '10.73.8.50', '10.73.8.51/24', '10.73.9.201',
                     '192.0.2.1', '10.200.0.1', '72.2.2.2', '72.2.2.3/2',
                     '10.0.0.0/12'):
            value = fresh.get(item)
            for order, loaded in loads.items():
                with self.subTest(order=order, item=item):
                    self.assertEqual(loaded.get(item), value)

    def test_ip_map_never_obfuscates_zero_with_a_prefix(self):
        ip_map = SoSIPMap()
        # a host written with the default route's prefix, or any other
        # that makes its network start at 0.0.0.0, is still obfuscated
        hacked = {item: ip_map.get(item)
                  for item in ('10.13.37.1/0', '10.13.37.2/2')}
        for item, fake in hacked.items():
            prefix = item.split('/')[1]
            self.assertTrue(fake.startswith('98.'), fake)
            self.assertTrue(fake.endswith(f'/{prefix}'), fake)
        self.assertEqual(ip_map.get('10.13.37.1'),
                         hacked['10.13.37.1/0'].split('/')[0])
        zeros = ('0.0.0.0', '0.0.0.0/0', '0.0.0.0/2', '0.0.0.0/8',
                 '0.0.0.0/32')
        for item in zeros:
            self.assertEqual(ip_map.get(item), item)
        self.assertEqual(ip_map.fallback, [])
        self.assertFalse([key for key in ip_map.dataset
                          if key.startswith('0.')])
        # nor does a mapping file that holds a value for one bring it back
        section = ip_map.export_section()
        section['entries']['0.0.0.0/0'] = '98.0.0.99/0'
        section['fallback'] = ['0.0.0.0/0']
        loaded = SoSIPMap(config=section)
        for item in zeros:
            self.assertEqual(loaded.get(item), item)
        self.assertEqual(loaded.get('10.13.37.3/0'),
                         ip_map.get('10.13.37.3/0'))
