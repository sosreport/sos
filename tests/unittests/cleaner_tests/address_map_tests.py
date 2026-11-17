# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import json
import logging
import random
import tempfile
import unittest
from ipaddress import ip_address, ip_interface, ip_network
from unittest import mock

from sos.cleaner.mappings.ip_map import (SoSIPMap, IPv4PoolExhausted,
                                         SINGLE_END, RESERVED)
from sos.cleaner.mappings.ipv6_map import (SoSIPv6Map, GLOBAL_PREFIX,
                                           PRIVATE_PREFIX)


class IPMapRebuildTests(unittest.TestCase):
    """IPv4 placement through the prefix-length index and the bare-to-CIDR
    table, the output form, and the rebuild of all of it from a section"""

    def test_ip_map_hosts_inside_network(self):
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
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
        with tempfile.TemporaryDirectory() as workdir, \
                tempfile.TemporaryDirectory() as other:
            live = SoSIPMap(workdir)
            for item in seen:
                live.get(item)
            section = json.loads(json.dumps(live.export_section()))
            loaded = SoSIPMap(other, config=section)
            # a network's broadcast and network addresses took no host
            # offset, so the next hosts still land inside each fake network
            for item in ('10.73.5.12', '10.73.9.1/24', '10.73.9.2'):
                fake = live.get(item)
                self.assertTrue(fake.startswith('100.0.'), fake)
                self.assertEqual(loaded.get(item), fake)

    def test_ip_map_single_keeps_its_fake_when_network_appears(self):
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
            single = ip_map.get('10.73.20.5')
            self.assertTrue(single.startswith('98.'))
            self.assertEqual(ip_map.get('10.73.20.0/24'), '100.0.0.0/24')
            # the address seen first as a single is not renumbered into the
            # network; consistency of one real address wins until pass two
            self.assertEqual(ip_map.get('10.73.20.5/24'), f'{single}/24')
            self.assertEqual(ip_map.get('10.73.20.6/24'), '100.0.0.1/24')

    def test_ip_map_small_prefixes(self):
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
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
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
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
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir, config={'version': 1, 'entries': {
                '10.73.1.5': '98.0.1.7', '10.73.1.6': '98.0.0.9',
                '10.73.2.0/24': '100.0.0.0/24', '10.73.2.7': '100.0.0.1',
            }})
            self.assertEqual(ip_map.get('10.73.1.9'), '98.0.1.8')
            # a known value is stepped over
            ip_map.insert_to_dataset('10.73.1.10/32', '98.0.1.9/32')
            self.assertEqual(ip_map.get('10.73.1.11'), '98.0.1.10')

    def test_ip_map_single_pool_exhaustion_raises(self):
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
            ip_map._single_cursor = SINGLE_END - 2
            self.assertEqual(ip_map.get('10.73.3.1'), '99.255.255.253')
            self.assertEqual(ip_map.get('10.73.3.2'), '99.255.255.254')
            with self.assertRaises(IPv4PoolExhausted):
                ip_map.sanitize_item('10.73.3.3')

    def test_ip_map_enclosing_network_is_longest_prefix(self):
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
            # 100.0.0.0/8 holds the reserved 100.64.0.0/10, so the first
            # /8 block lands on 101; the first /16 region is 100.0.0.0/8
            self.assertEqual(ip_map.get('10.0.0.0/8'), '101.0.0.0/8')
            self.assertEqual(ip_map.get('10.1.0.0/16'), '100.0.0.0/16')
            self.assertEqual(ip_map.get('10.1.2.3'), '100.0.0.1')
            self.assertEqual(ip_map.get('10.9.9.9'), '101.0.0.1')
            self.assertEqual(ip_map.get('10.1.0.0'), '100.0.0.0')
            self.assertEqual(ip_map.get('10.255.255.255'), '101.255.255.255')

    def _populate(self, ip_map):
        for item in ('10.73.8.0/24', '10.73.8.10/24', '10.73.8.11/24',
                     '10.73.8.12', '10.73.8.13/32', '10.0.0.0/8',
                     '10.9.8.7', '198.51.100.5', '203.0.113.9/32',
                     '10.73.9.0/23', '10.73.9.200/23'):
            ip_map.get(item)

    def test_ip_map_load_config_rebuilds_indexes(self):
        with tempfile.TemporaryDirectory() as one, \
                tempfile.TemporaryDirectory() as two:
            fresh = SoSIPMap(one)
            self._populate(fresh)
            loaded = SoSIPMap(two, config=fresh.export_section())
            self.assertEqual(loaded.dataset, fresh.dataset)
            self.assertEqual(loaded._networks, fresh._networks)
            self.assertEqual(loaded._net_index, fresh._net_index)
            self.assertEqual(loaded._bare_to_cidr, fresh._bare_to_cidr)
            self.assertEqual(loaded._host_cursor, fresh._host_cursor)
            self.assertEqual(loaded._occupied, fresh._occupied)
            self.assertEqual(loaded._regions, fresh._regions)
            self.assertEqual(loaded._region_cursor, fresh._region_cursor)
            self.assertEqual(loaded._claimed_regions, fresh._claimed_regions)
            self.assertEqual(loaded._single_cursor, fresh._single_cursor)
            # and so the next allocations agree, whatever the kind
            for item in ('10.73.8.50', '10.73.8.51/24', '10.73.10.0/24',
                         '192.0.2.1', '10.200.0.1', '10.73.9.201'):
                self.assertEqual(loaded.get(item), fresh.get(item), item)

    def test_ip_map_load_config_is_order_independent(self):
        with tempfile.TemporaryDirectory() as one, \
                tempfile.TemporaryDirectory() as two:
            fresh = SoSIPMap(one)
            self._populate(fresh)
            section = fresh.export_section()
            items = list(section['entries'].items())
            random.Random(1337).shuffle(items)
            section['entries'] = dict(items)
            loaded = SoSIPMap(two, config=section)
            self.assertEqual(loaded._net_index, fresh._net_index)
            self.assertEqual(loaded._host_cursor, fresh._host_cursor)
            self.assertEqual(loaded._occupied, fresh._occupied)
            self.assertEqual(loaded._regions, fresh._regions)
            self.assertEqual(loaded._region_cursor, fresh._region_cursor)
            self.assertEqual(loaded._single_cursor, fresh._single_cursor)


class IPv6MapTests(unittest.TestCase):
    """The integer-based IPv6 map: fake networks under 534f::/16 and
    fd53::/16 that never nest, hosts inside them, and a rebuild from the
    mapping file that continues every cursor"""

    def _assert_disjoint(self, nets):
        ordered = sorted(nets, key=lambda n: int(n.network_address))
        for first, second in zip(ordered, ordered[1:]):
            self.assertFalse(first.overlaps(second), f'{first} {second}')

    def test_ipv6_networks_keep_prefix_and_never_nest(self):
        with tempfile.TemporaryDirectory() as workdir:
            ipv6_map = SoSIPv6Map(workdir)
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
                self.assertEqual(int(net.network_address) & (0xffff << 112),
                                 PRIVATE_PREFIX if item.startswith('fd')
                                 else GLOBAL_PREFIX)
            self._assert_disjoint([ip_network(f) for f in fakes])
            self.assertEqual(ipv6_map.fallback, [])

    def test_ipv6_hosts_inside_their_fake_network(self):
        with tempfile.TemporaryDirectory() as workdir:
            ipv6_map = SoSIPv6Map(workdir)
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

    def test_ipv6_short_prefixes_unchanged_and_hosts_distinct(self):
        with tempfile.TemporaryDirectory() as workdir:
            ipv6_map = SoSIPv6Map(workdir)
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
        with tempfile.TemporaryDirectory() as workdir:
            ipv6_map = SoSIPv6Map(workdir)
            for item in ('::1', '::1/128', '::', '::/0', 'fe80::1',
                         'fe80::5054:ff:fe12:3456/64', 'FE80::1'):
                self.assertTrue(ipv6_map.ignore_item(item), item)
                self.assertEqual(ipv6_map.get(item), item)
            # a real address under the private marker prefix is not a fake
            fake = ipv6_map.get('fd53:abcd::1')
            self.assertNotEqual(fake, 'fd53:abcd::1')
            self.assertTrue(fake.startswith('fd53:'))
            self.assertFalse(ipv6_map.ignore_item('534f:abcd::1'))

    def test_ipv6_fake_recognized_in_every_spelling(self):
        with tempfile.TemporaryDirectory() as workdir:
            ipv6_map = SoSIPv6Map(workdir)
            fake = ipv6_map.get('2a02:6b8:1337::c0de/64')
            bare = fake.split('/')[0]
            forms = (fake, bare, bare.upper(), ip_address(bare).exploded,
                     f'{bare}/128', ip_address(bare).exploded.upper())
            for form in forms:
                self.assertTrue(ipv6_map.ignore_item(form), form)
                self.assertEqual(ipv6_map.get(form), form)

    def test_ipv6_many_networks_valid_and_distinct(self):
        with tempfile.TemporaryDirectory() as workdir:
            ipv6_map = SoSIPv6Map(workdir)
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
        with tempfile.TemporaryDirectory() as workdir:
            ipv6_map = SoSIPv6Map(workdir)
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
        with tempfile.TemporaryDirectory() as one, \
                tempfile.TemporaryDirectory() as two:
            fresh = SoSIPv6Map(one)
            self._populate(fresh)
            section = fresh.export_section()
            self.assertEqual(section['fallback'], ['2a02:8000::/17'])
            loaded = SoSIPv6Map(two, config=section)
            for attr in ('_hosts', '_occupied', '_net_cursor',
                         '_single_cursor', 'fallback'):
                self.assertEqual(getattr(loaded, attr), getattr(fresh, attr),
                                 attr)
            self.assertEqual(self._index(loaded), self._index(fresh))
            self.assertEqual(self._records(loaded), self._records(fresh))
            for item in ('2a02:6b8:1337::2', '2a02:6b8:1337:9::/64',
                         '2a02:6b8:cafe::/48', 'fd00:abcd::a',
                         'fd00:cafe::1', '2a02:8000::6/17',
                         '2a02:6b8:1337:1::6', '2a02:6b8:1337:4::1/127'):
                self.assertEqual(loaded.get(item), fresh.get(item), item)

    def test_ipv6_reload_is_order_independent(self):
        with tempfile.TemporaryDirectory() as one, \
                tempfile.TemporaryDirectory() as two:
            fresh = SoSIPv6Map(one)
            self._populate(fresh)
            section = fresh.export_section()
            items = list(section['entries'].items())
            random.Random(1337).shuffle(items)
            section['entries'] = dict(items)
            loaded = SoSIPv6Map(two, config=section)
            for attr in ('_occupied', '_net_cursor', '_single_cursor'):
                self.assertEqual(getattr(loaded, attr), getattr(fresh, attr),
                                 attr)
            self.assertEqual(self._index(loaded), self._index(fresh))
            self.assertEqual(self._records(loaded), self._records(fresh))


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
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
            items = ['10.0.0.0/8', '11.0.0.0/8', '172.20.0.0/16',
                     '172.21.0.0/16', '192.168.7.0/24', '192.168.8.0/24',
                     '10.9.8.0/30', '12.0.0.0/7', '172.22.0.0/15']
            nets = self._nets(ip_map, items)
            self._assert_disjoint(nets)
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
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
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
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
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
            more = self._nets(ip_map, (f'11.{i}.0.0/16' for i in range(50)))
            self._assert_disjoint(nets + more + [ip_interface(
                '101.0.0.0/10').network])
            self.assertEqual(str(more[-1]), '102.7.0.0/16')

    def test_ip_allocator_small_pool_falls_back(self):
        with tempfile.TemporaryDirectory() as workdir, \
                mock.patch('sos.cleaner.mappings.ip_map.POOL_END',
                           int(ip_interface('100.255.255.255').ip)):
            ip_map = SoSIPMap(workdir)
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
        with tempfile.TemporaryDirectory() as workdir:
            ip_map = SoSIPMap(workdir)
            with self.assertLogs('sos', level='WARNING'):
                fallen = ip_map.get('8.0.0.0/2')
            self.assertTrue(fallen.startswith('98.') and fallen.endswith('/2'))
            self.assertNotIn('8.0.0.0/2', [str(n) for n in ip_map._networks])
            self.assertTrue(ip_map.get('9.1.1.1').startswith('98.'))
            # the real value never leaks
            self.assertNotEqual(ip_map.get('8.0.0.0/2'), '8.0.0.0/2')

    def _populate(self, ip_map):
        for item in ('10.73.8.0/24', '10.73.8.10/24', '10.73.8.11/24',
                     '10.73.8.12', '10.73.8.13/32', '10.0.0.0/8',
                     '10.9.8.7', '198.51.100.5', '203.0.113.9/32',
                     '10.73.9.0/23', '10.73.9.200/23', '172.30.0.0/16',
                     '172.30.4.4', '8.0.0.0/2', '8.1.1.1', '8.1.1.2/2'):
            with mock.patch.object(logging.getLogger('sos'), 'warning'):
                ip_map.get(item)

    def test_ip_allocator_reload_continues_every_cursor(self):
        with tempfile.TemporaryDirectory() as one, \
                tempfile.TemporaryDirectory() as two:
            fresh = SoSIPMap(one)
            self._populate(fresh)
            section = fresh.export_section()
            # the network is recorded in its normalized form
            self.assertEqual(section['fallback'], ['0.0.0.0/2'])
            loaded = SoSIPMap(two, config=section)
            for attr in ('dataset', '_networks', '_net_index',
                         '_bare_to_cidr', '_host_cursor', '_occupied',
                         '_regions', '_region_cursor', '_claimed_regions',
                         '_fallback_nets', 'fallback', '_single_cursor'):
                self.assertEqual(getattr(loaded, attr), getattr(fresh, attr),
                                 attr)
            for item in ('10.73.10.0/24', '172.31.0.0/16', '11.0.0.0/8',
                         '10.73.8.50', '10.73.9.201', '192.0.2.1',
                         '8.2.2.2', '8.2.2.3/2', '10.0.0.0/12'):
                self.assertEqual(loaded.get(item), fresh.get(item), item)

    def test_ip_allocator_reload_is_order_independent(self):
        with tempfile.TemporaryDirectory() as one, \
                tempfile.TemporaryDirectory() as two:
            fresh = SoSIPMap(one)
            self._populate(fresh)
            section = fresh.export_section()
            items = list(section['entries'].items())
            random.Random(1337).shuffle(items)
            section['entries'] = dict(items)
            loaded = SoSIPMap(two, config=section)
            for attr in ('_net_index', '_host_cursor', '_occupied',
                         '_regions', '_region_cursor', '_claimed_regions',
                         '_fallback_nets', '_single_cursor'):
                self.assertEqual(getattr(loaded, attr), getattr(fresh, attr),
                                 attr)
