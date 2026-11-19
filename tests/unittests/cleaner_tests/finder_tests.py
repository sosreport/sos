# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ast
import ipaddress
import os
import re
import struct
import time
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.engine import FileEngine
from sos.cleaner.engine.audit import hex_fields, rewrite_hex_fields
from sos.cleaner.codecs.ipv6 import compact_form
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.mac_parser import SoSMacParser, with_eui64
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.finders import Finder, finder_classes, finders_for
from sos.cleaner.engine.scan import ScanResult
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _run_cleaner)


class DashedIPv4(Finder):
    """A finder for the tests: an address after 'v4=' with dashes for its
    dots, in the files under sos_commands/tags alone, and looked up in
    every other file and name."""

    map_file_key = 'ip_map'
    priority = 90
    files = re.compile(r'sos_commands/tags/')
    looked_up_elsewhere = True

    def find(self, line):
        return [(match.start(1), match.end(1),
                 match.group(1).replace('-', '.'))
                for match in re.finditer(r'v4=([0-9-]+)', line)]

    def write(self, value, written, how=None):
        return value.replace('.', '-')


class FinderTests(unittest.TestCase):
    """The ways a parser finds items other than its pattern are each a
    finder of sos.cleaner.finders, and both passes run the same ones in a
    file."""

    class DashedIPv6(Finder):
        """One more form: an address after 'v6addr=' with dashes for its
        colons"""

        map_file_key = 'ipv6_map'

        def find(self, line):
            return [(match.start(1), match.end(1),
                     match.group(1).replace('-', ':'))
                    for match in re.finditer(r'v6addr=([0-9a-f-]+)', line)]

        def write(self, value, written, how=None):
            return value.replace(':', '-')

    class DashedIPv6Parser(SoSIPv6Parser):

        def finders(self):
            return super().finders() + (
                FinderTests.DashedIPv6(self.mapping),)

    class DashedIPv4Parser(SoSIPParser):

        def finders(self):
            with mock.patch('sos.cleaner.finders.finder_classes',
                            return_value=(DashedIPv4,)):
                return finders_for(self.map_file_key, self.mapping)

    def test_a_finder_listed_is_run_by_both_passes(self):
        parser = self.DashedIPv6Parser(config={})
        line = 'libby0 v6addr=fd12-ab--7 up'
        found = parser.scan_line(line)
        self.assertEqual(found, [('fd12:ab::7', 14)])
        for item, _ in found:
            parser.mapping.get(item)
        parser.mapping.freeze()
        try:
            cleaned, count = parser.parse_line(line)
        finally:
            misses = parser.mapping.thaw()
        value = parser.mapping.dataset['fd12:ab::7']
        self.assertEqual(cleaned,
                         f"libby0 v6addr={value.replace(':', '-')} up")
        self.assertEqual(count, 1)
        self.assertEqual(misses, {})

    def test_each_finder_of_a_parser_is_scanned_where_it_is_replaced(self):
        lines = {
            SoSIPParser: ['Reference ID    : 0A141E28 (time.example.net)',
                          'query: 41.30.20.10.in-addr.arpa IN PTR'],
            SoSIPv6Parser: [
                'tcp6 0 0 fd12:3456:789a::5:22 fd12:3456:789a::6:4022 EST',
                'nat64 peer 2a02:1234:5678:9abc::10.20.30.50 end',
                '20010db8000000000000000000000009 01 40 00 80 eth0',
                'zone "c.b.a.9.8.7.6.5.4.3.2.1.2.1.d.f.ip6.arpa" IN {',
                'from /fd12:3456:789a:0:0:0:0:7:51234'],
            SoSMacParser: [
                'inet6 fe80::5054:ff:fe12:3456/64 scope link',
                'dev enx525400123457 up',
                'client-id 1:52:54:0:12:34:58;',
                'Port GUID: 0x0002c903000a1b2c'],
        }
        for cls, cls_lines in lines.items():
            parser = cls(config={})
            with self.subTest(parser=parser.name):
                # each finder finds an item in one of the lines
                for finder in parser.finders():
                    self.assertTrue(any(finder.find(line)
                                        for line in cls_lines), finder)
                for line in cls_lines:
                    found = parser.scan_line(line)
                    self.assertTrue(found, line)
                    for item, _ in found:
                        parser.mapping.get(item)
                parser.mapping.freeze()
                try:
                    for line in cls_lines:
                        self.assertNotEqual(parser.parse_line(line)[0], line)
                finally:
                    self.assertEqual(parser.mapping.thaw(), {})

    def test_every_finder_is_run_by_its_parser_and_none_tie(self):
        # every finder is a parser's, which runs it, and no two of a map tie
        run = {cls: set() for cls in finder_classes()}
        for parser in (SoSIPParser, SoSIPv6Parser, SoSMacParser,
                       SoSHostnameParser, SoSUsernameParser,
                       SoSKeywordParser):
            for finder in parser(config={}).finders():
                run[type(finder)].add(parser.map_file_key)
        for cls, maps in run.items():
            self.assertEqual(maps, {cls.map_file_key}, cls)
        ranks = [(cls.map_file_key, cls.priority) for cls in finder_classes()]
        self.assertEqual(len(ranks), len(set(ranks)))

    def test_a_twin_looks_up_elsewhere_what_the_files_give_values(self):
        parser = self.DashedIPv4Parser(config={})
        cyberdelia = parser.finders()
        self.assertEqual([finder.twin for finder in cyberdelia],
                         [False, True])
        tags, log = 'sos_commands/tags/list', 'var/log/messages'
        found = {}
        for rel_name, line in ((tags, 'v4=10-20-30-5 up'),
                               (log, 'v4=10-20-30-5 v4=10-99-0-7')):
            with parser.cleaning_file(rel_name):
                found[rel_name] = parser.scan_line(line)
        # only its own files give values, in pass one
        self.assertEqual(found, {tags: [('10.20.30.5', 3)], log: []})
        value = parser.mapping.get('10.20.30.5')
        parser.mapping.freeze()
        try:
            with parser.cleaning_file(tags):
                self.assertEqual(
                    parser.parse_line('v4=10-20-30-5 up'),
                    (f"v4={value.replace('.', '-')} up", 1))
            # elsewhere the twin replaces what the map holds, and leaves
            # the rest as written, with no miss
            with parser.cleaning_file(log):
                self.assertEqual(
                    parser.parse_line('v4=10-20-30-5 v4=10-99-0-7'),
                    (f"v4={value.replace('.', '-')} v4=10-99-0-7", 1))
            self.assertEqual(
                parser.parse_string_for_keys('host-v4=10-20-30-5'),
                f"host-v4={value.replace('.', '-')}")
        finally:
            self.assertEqual(parser.mapping.thaw(), {})

    def test_pass_one_runs_the_finders_of_the_file_pass_two_cleans(self):
        parser = self.DashedIPv4Parser(config={})
        for cleaned_as, items in (
                (None, {}),
                ('sos_commands/tags/x.crt.text',
                 {'ip_map': {'10.20.30.5': ('etc/pki/x.crt', 1, 3)}})):
            result = ScanResult()
            FileEngine._scan_lines(['v4=10-20-30-5'], [parser],
                                   'etc/pki/x.crt', result, cleaned_as)
            self.assertEqual(result.items, items)
        # and runs those of a name again after the file
        self.assertEqual(parser._running.scanning, ())


class KnownFormTests(unittest.TestCase):
    """Pass two replaces known items where they are written in other forms
    than their own, by lookup alone: nothing is given a value there and no
    miss is counted. Forms that say what they are, as an interface named
    after its MAC address or chronyc's hex, are also found in pass one."""

    MAC = '52:54:00:12:34:56'

    def _frozen(self, parser, *known):
        """``parser`` holding the items of the lines ``known``, as pass
        two runs it."""
        for line in known:
            parser.parse_line(line)
        parser.mapping.freeze()
        self.addCleanup(parser.mapping.thaw)
        return parser

    def _assert_cleaned(self, parser, cases):
        for line, cleaned in cases:
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
        self.assertEqual(parser.mapping.misses, {})

    def test_mac_address_forms(self):
        parser = self._frozen(SoSMacParser(config={}),
                              f"link/ether {self.MAC} brd",
                              'link/ether 52:54:00:ab:cd:ef brd')
        fake = parser.mapping.dataset[self.MAC].replace(':', '')
        lettered = parser.mapping.dataset['52:54:00:ab:cd:ef'].replace(':', '')
        self._assert_cleaned(parser, (
            ('E: ID_NET_NAME_MAC=enx525400123456',
             f"E: ID_NET_NAME_MAC=enx{fake}"),
            ('3: wlx525400123456: <BROADCAST>', f"3: wlx{fake}: <BROADCAST>"),
            ('HWaddr 525400123456 seen', f"HWaddr {fake} seen"),
            ('MAC: 525400123456', f"MAC: {fake}"),
            ('MAC: 525400ABCDEE', 'MAC: 525400ABCDEE'),
            ('BMC MAC 525400ABCDEF', f"BMC MAC {lettered.upper()}"),
            ('bmc mac 525400abcdef', f"bmc mac {lettered}"),
            ('2    enp1s0  1     0     525400123456',
             f"2    enp1s0  1     0     {fake}"),
            ('mac-address 5254.0012.3456 port',
             f"mac-address {fake[:4]}.{fake[4:8]}.{fake[8:]} port"),
            # inside longer runs of hex, not an address
            ('id 0x525400123456ff', 'id 0x525400123456ff'),
            ('sum abc525400123456', 'sum abc525400123456'),
            ('v 1.5254.0012.3456', 'v 1.5254.0012.3456'),
        ))

    def test_a_mac_address_in_an_interface_name_is_found_in_pass_one(self):
        parser = SoSMacParser(config={})
        self.assertEqual(
            parser.scan_line('E: ID_NET_NAME_MAC=enx525400abcdef'),
            [('52:54:00:ab:cd:ef', 22)])
        # the bare digits alone could be anything
        self.assertEqual(parser.scan_line('HWaddr 525400abcdef'), [])
        parser.mapping.freeze()
        self.addCleanup(parser.mapping.thaw)
        parser.mapping.miss_context = 'udev'
        parser.parse_line('E: ID_NET_NAME_MAC=enx525400abcdef')
        self.assertEqual(parser.mapping.misses, {'52:54:00:ab:cd:ef': 'udev'})

    def test_a_dhclient_client_identifier_is_found_and_replaced(self):
        parser = SoSMacParser(config={})
        for line, mac, column in (
                ('option dhcp-client-identifier 1:0:c:29:7c:d1:5e;',
                 '00:0c:29:7c:d1:5e', 32),
                ('send dhcp-client-identifier 1:3C:FD:FE:A1:B2:C4;',
                 '3c:fd:fe:a1:b2:c4', 30)):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [(mac, column)])
        fake = parser.mapping.get('00:0c:29:7c:d1:5e')
        # as dhclient writes it, with no leading zeros, and in upper case
        # where it was written so
        self.assertEqual(
            parser.parse_line('option dhcp-client-identifier '
                              '1:0:c:29:7c:d1:5e;')[0],
            'option dhcp-client-identifier 1:' + ':'.join(
                f"{int(octet, 16):x}" for octet in fake.split(':')) + ';')
        upper = parser.mapping.get('3c:fd:fe:a1:b2:c4').upper()
        self.assertEqual(
            parser.parse_line('send dhcp-client-identifier '
                              '1:3C:FD:FE:A1:B2:C4;')[0],
            f"send dhcp-client-identifier 1:{upper};")
        for line in ('id 1:3c:fd:fe:a1:b2:c3:d4', 'at 2:1:3c:fd:fe:a1:b2:c3',
                     'v 1:2:3:4:5:6'):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])

    def test_a_time_stamp_is_not_a_mac_address(self):
        parser = SoSMacParser(config={})
        for line in ('backup-2021-04-23-10-53-02-00.tar',
                     '2021-04-23-10-53-02-00', '1-52-54-00-12-34-56'):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])
                self.assertEqual(parser.parse_line(line), (line, 0))

    def test_eui64_address_in_a_socket_table(self):
        parser = self._frozen(SoSMacParser(config={}),
                              f"link/ether {self.MAC} brd")
        fake = parser.mapping.dataset[self.MAC]
        address = ipaddress.IPv6Address('fe80::5054:ff:fe12:3456')
        faked = ipaddress.IPv6Address(with_eui64(str(address), fake))
        digits = f"{int(address):032X}"
        swapped = ''.join(bytes.fromhex(digits[at:at + 8])[::-1].hex().upper()
                          for at in range(0, 32, 8))
        fake_digits = f"{int(faked):032X}"
        fake_swapped = ''.join(
            bytes.fromhex(fake_digits[at:at + 8])[::-1].hex().upper()
            for at in range(0, 32, 8))
        rest = ':0222 00000000000000000000000000000000:0000 07 00000000'
        self._assert_cleaned(parser, (
            (f"  12: {swapped}{rest}", f"  12: {fake_swapped}{rest}"),
            (f"  12: {digits}{rest}", f"  12: {fake_digits}{rest}"),
        ))

    def test_known_addresses_after_a_hyphen(self):
        parser = self._frozen(SoSIPParser(config={}),
                              'inet 10.20.30.71/24 brd 10.20.30.255',
                              'peer 172.17.1.10')
        fake = parser.mapping.known('10.20.30.71')
        other = parser.mapping.known('172.17.1.10')
        self._assert_cleaned(parser, (
            ('host-10.20.30.71 is up', f"host-{fake} is up"),
            ('<primitive id="ip-172.17.1.10-instance_attributes"',
             f'<primitive id="ip-{other}-instance_attributes"'),
            ('by-path/ip-10.20.30.71:3260-iscsi-iqn',
             f"by-path/ip-{fake}:3260-iscsi-iqn"),
            ('name x.10.20.30.71', f"name x.{fake}"),
            # a version is never given a value
            ('kernel-4.18.0.305.el8', 'kernel-4.18.0.305.el8'),
            ('pkg-1.10.20.30.71', 'pkg-1.10.20.30.71'),
        ))

    def test_a_known_address_that_ends_an_snmp_oid(self):
        parser = self._frozen(SoSIPParser(config={}),
                              'inet 10.20.30.71/24 brd 10.20.30.255')
        fake = parser.mapping.known('10.20.30.71')
        self._assert_cleaned(parser, (
            ('iso.3.6.1.2.1.4.20.1.1.10.20.30.71 = IpAddress: 10.20.30.71',
             f"iso.3.6.1.2.1.4.20.1.1.{fake} = IpAddress: {fake}"),
            ('.1.3.6.1.2.1.4.22.1.2.2.10.20.30.71 = Hex-STRING: 52 54',
             f".1.3.6.1.2.1.4.22.1.2.2.{fake} = Hex-STRING: 52 54"),
            # as a MIB names it
            ('IP-MIB::ipNetToMediaPhysAddress.2.10.20.30.71 = STRING: 52:54',
             f"IP-MIB::ipNetToMediaPhysAddress.2.{fake} = STRING: 52:54"),
            ('SNMPv2-SMI::mib-2.4.20.1.1.10.20.30.71 = IpAddress: x',
             f"SNMPv2-SMI::mib-2.4.20.1.1.{fake} = IpAddress: x"),
            ('IP-MIB::ipAdEntIfIndex.10.20.30.71.5 = INTEGER: 2',
             'IP-MIB::ipAdEntIfIndex.10.20.30.71.5 = INTEGER: 2'),
            # four numbers that do not end the OID, and a version's
            ('iso.3.6.1.2.1.4.20.1.1.10.20.30.71.5 = 1',
             'iso.3.6.1.2.1.4.20.1.1.10.20.30.71.5 = 1'),
            ('v 2.10.20.30.71', 'v 2.10.20.30.71'),
        ))

    def test_addresses_an_ovs_flow_writes_as_numbers(self):
        ip = self._frozen(SoSIPParser(config={}), 'inet 10.128.2.15/23',
                          'via 10.128.2.1', 'vip 172.30.0.10')
        mac = self._frozen(SoSMacParser(config={}), 'ether 52:54:00:11:12:13',
                           'ether 00:16:3e:11:22:33')

        def number(item):
            fake = ip.mapping.known(item)
            return f"0x{int(ipaddress.IPv4Address(fake.split('/')[0])):x}"

        host, router, vip = (number(item) for item in
                             ('10.128.2.15', '10.128.2.1', '172.30.0.10'))
        zero_cool, other = (mac.mapping.known(item).replace(':', '')
                            for item in ('00:16:3e:11:22:33',
                                         '52:54:00:11:12:13'))
        self._assert_cleaned(ip, (
            ('priority=100,ip,reg14=0x2,metadata=0x5 actions=load:0xa80020f'
             '->NXM_NX_XXREG0[96..127],load:0xa800201->NXM_NX_XXREG0[64..95]',
             f"priority=100,ip,reg14=0x2,metadata=0x5 actions=load:{host}"
             f"->NXM_NX_XXREG0[96..127],load:{router}->NXM_NX_XXREG0[64..95]"),
            ('ct_state=+new+trk,tcp,reg1=0xac1e000a,reg2=0x1bb/0xffff',
             f"ct_state=+new+trk,tcp,reg1={vip},reg2=0x1bb/0xffff"),
            ('arp,reg0=0xa800201/0xffffffff actions=set_field:0xac1e000a'
             '->ip_dst',
             f"arp,reg0={router}/0xffffffff actions=set_field:{vip}->ip_dst"),
            # a number that is no register's, and one the map does not know
            ('cookie=0xa80020f, xreg0=0xa80020f id=0xa80020f reg3=0xa80020e',
             'cookie=0xa80020f, xreg0=0xa80020f id=0xa80020f reg3=0xa80020e'),
        ))
        self._assert_cleaned(mac, (
            ('actions=load:0x163e112233->NXM_OF_ETH_DST[],'
             'set_field:0x163e112233->eth_src',
             f"actions=load:0x{zero_cool.lstrip('0')}->NXM_OF_ETH_DST[],"
             f"set_field:0x{zero_cool.lstrip('0')}->eth_src"),
            ('load:0x525400111213->NXM_NX_ARP_SHA[]',
             f"load:0x{other}->NXM_NX_ARP_SHA[]"),
            # a number loaded into a field that holds no address
            ('load:0x163e112233->NXM_NX_REG0[]',
             'load:0x163e112233->NXM_NX_REG0[]'),
        ))

    def test_addresses_the_kernel_writes_in_hex(self):
        parser = self._frozen(SoSIPParser(config={}),
                              '10.0.2.0/24 dev enp1s0', 'via 10.0.2.2',
                              'inet 10.0.2.15/24', 'peer 64.250.112.70')
        net, gateway, host, peer = (
            bytes(int(p) for p in parser.mapping.known(a).split('/')[0]
                  .split('.'))
            for a in ('10.0.2.0/24', '10.0.2.2', '10.0.2.15',
                      '64.250.112.70'))
        rest = '\t0003\t0\t0\t100\t00FFFFFF\t0\t0\t0'
        self._assert_cleaned(parser, (
            # little endian, as on x86_64
            (f"enp1s0\t0002000A\t0202000A{rest}",
             f"enp1s0\t{net[::-1].hex().upper()}\t"
             f"{gateway[::-1].hex().upper()}{rest}"),
            # big endian, as on s390x
            (f"enc1\t0A000200\t0A000202{rest}",
             f"enc1\t{net.hex().upper()}\t{gateway.hex().upper()}{rest}"),
            ('   2: 0F02000A:0016 4670FA40:D2F4 01 00000000:00000000',
             f"   2: {host[::-1].hex().upper()}:0016 "
             f"{peer[::-1].hex().upper()}:D2F4 01 00000000:00000000"),
            ('10002: 0F02000A:0016 00000000:0000 0A 00000000:00000000',
             f"10002: {host[::-1].hex().upper()}:0016 00000000:0000 0A "
             f"00000000:00000000"),
            # an IPv4 client of an IPv6 socket
            ('   0: 0000000000000000FFFF00000F02000A:0016 '
             '00000000000000000000000000000000:0000 0A',
             f"   0: 0000000000000000FFFF0000{host[::-1].hex().upper()}:0016 "
             f"00000000000000000000000000000000:0000 0A"),
            # not a route or socket line
            ('Flags 0F02000A', 'Flags 0F02000A'),
        ))

    def test_ipvs_tables_and_audit_socket_addresses(self):
        parser = self._frozen(SoSIPParser(config={}),
                              'vip 10.0.2.100 real 10.0.2.15 client '
                              '64.250.112.70')
        vip, real, client = (
            bytes(int(p) for p in parser.mapping.known(a).split('.'))
            .hex().upper()
            for a in ('10.0.2.100', '10.0.2.15', '64.250.112.70'))
        self._assert_cleaned(parser, (
            # /proc/net/ip_vs and ip_vs_conn, in network byte order
            ('TCP  0A000264:0050 rr ', f"TCP  {vip}:0050 rr "),
            ('  -> 0A00020F:0050      Masq    1      0          0',
             f"  -> {real}:0050      Masq    1      0          0"),
            ('TCP 40FA7046 D2F4 0A000264 0050 0A00020F 0050 ESTABLISHED',
             f"TCP {client} D2F4 {vip} 0050 {real} 0050 ESTABLISHED"),
            # an AF_INET sockaddr, and an AF_INET6 one of an IPv4 client
            ('type=SOCKADDR msg=audit(1.2:3): '
             'saddr=020000500A00020F0000000000000000',
             'type=SOCKADDR msg=audit(1.2:3): '
             f"saddr=02000050{real}0000000000000000"),
            ('saddr=0A0001BB0000000000000000000000000000FFFF0A00020F00000000',
             'saddr=0A0001BB0000000000000000000000000000FFFF'
             f"{real}00000000"),
            # a firewall mark is no address
            ('FWM  0A00020F rr ', 'FWM  0A00020F rr '),
        ))

    def test_anycast6_and_audit_socket_addresses(self):
        parser = SoSIPv6Parser(config={})
        anycast = '2    eth0            2a021234567800010000000000000000     1'
        self.assertEqual(parser.scan_line(anycast),
                         [('2a02:1234:5678:1::', 21)])
        parser = self._frozen(parser, 'inet6 2a02:1234:5678:1::5/64',
                              'anycast 2a02:1234:5678:1::')
        net = parser.mapping.known('2a02:1234:5678:1::')
        host = parser.mapping.known('2a02:1234:5678:1::5')
        self._assert_cleaned(parser, (
            (anycast, anycast.replace('2a021234567800010000000000000000',
                                      compact_form(net))),
            ('saddr=0A0001BB000000002A02123456780001000000000000000500000000',
             f"saddr=0A0001BB00000000{compact_form(host).upper()}"
             '00000000'),
        ))
        # a socket table, as a little endian host writes it and a big one
        row = ('   0: {}:0016 00000000000000000000000000000000:0000 0A '
               '00000000:00000000')
        for word in ('<4I', '>4I'):
            real, fake, other = (
                ''.join(f"{part:08X}" for part in struct.unpack(
                    word, ipaddress.IPv6Address(address).packed))
                for address in ('2a02:1234:5678:1::5', host.split('/')[0],
                                '2a02:1234:5678:2::7'))
            self._assert_cleaned(parser, (
                (row.format(real), row.format(fake)),
                # that of an address the map does not know
                (row.format(other), row.format(other))))

    def test_chronyc_hex(self):
        parser = SoSIPParser(config={})
        tracking = 'Reference ID    : 563B50AA (palmers.nobody.at)'
        clock = 'Reference ID    : 47505300 (GPS)'
        self.assertEqual(parser.scan_line(tracking), [('86.59.80.170', 18)])
        self.assertEqual(parser.scan_line(clock), [])
        parser = self._frozen(parser, tracking, 'inet 10.0.2.15/24')
        refid = bytes(int(p) for p in
                      parser.mapping.known('86.59.80.170').split('.'))
        local = parser.mapping.known('10.0.2.15')
        self._assert_cleaned(parser, (
            (tracking, f"Reference ID    : {refid.hex().upper()} "
                       f"(palmers.nobody.at)"),
            (clock, clock),
            ('Local address   : 10.0.2.15 (0A00020F)',
             f"Local address   : {local} "
             f"({bytes(int(p) for p in local.split('.')).hex().upper()})"),
        ))

    def test_known_items_in_names_are_looked_up(self):
        ipv4 = self._frozen(SoSIPParser(config={}), 'inet 10.20.30.71/24')
        ipv6 = self._frozen(SoSIPv6Parser(config={}),
                            'addr fd12:3456:789a::5/64')
        mac = self._frozen(SoSMacParser(config={}), f"ether {self.MAC}")
        fake = mac.mapping.dataset[self.MAC]
        for parser, name, expected in (
                (ipv4, 'ping-10.20.30.71',
                 f"ping-{ipv4.mapping.known('10.20.30.71')}"),
                (ipv6, 'x_fd12:3456:789a::5',
                 f"x_{ipv6.mapping.known('fd12:3456:789a::5')}"),
                (mac, 'ethtool_-i_enx525400123456',
                 f"ethtool_-i_enx{fake.replace(':', '')}"),
                (mac, f"x_{self.MAC}", f"x_{fake}")):
            with self.subTest(name=name):
                self.assertEqual(parser.parse_string_for_keys(name), expected)

    def test_names_are_not_matched_against_every_key(self):
        parser = SoSIPParser(config={})
        for third in range(200):
            for fourth in range(1, 251):
                parser.mapping.dataset[f"10.1.{third}.{fourth}"] = \
                    f"100.0.{third}.{fourth}"
        name = 'sos_commands/networking/ping_-c1_10.1.199.250'
        start = time.process_time()
        for _ in range(200):
            cleaned = parser.parse_string_for_keys(name)
        self.assertLess(time.process_time() - start, 2)
        self.assertEqual(cleaned,
                         'sos_commands/networking/ping_-c1_100.0.199.250')


def _hex(text):
    return text.encode('utf-8').hex().upper()


class AuditHexTests(_ArchiveFixture, unittest.TestCase):
    """auditd writes a field's value as hex when it holds a space, a quote
    or a byte it would not print: such text is scanned and cleaned as any
    other, and written back as hex."""

    HEAD = 'msg=audit(1700000000.123:456): pid=812 uid=0 auid=1000 ses=3'
    RECORDS = (
        f"type=USER_CMD {HEAD} msg='cwd=\"/root\" "
        f"cmd={_hex('ssh admin@10.44.13.200')} exe=\"/usr/bin/sudo\" "
        "hostname=10.44.13.200 terminal=pts/0 res=success'",
        f"type=PROCTITLE {HEAD} proctitle=" +
        _hex('mount\x00-t\x00nfs\x00nfs01.example.com:/x\x00/mnt'),
        f"type=PROCTITLE {HEAD} proctitle={_hex('sshd: zerocool [priv]')}",
        f"type=EXECVE {HEAD} argc=3 a0=\"ping\" a1=\"-c1\" "
        f"a2={_hex('-I 10.44.13.201')}",
        # keystrokes, one of them no UTF-8, and a system call's arguments,
        # which are no text
        f"type=TTY {HEAD} data=1B5B41FF0D",
        f"type=SYSCALL {HEAD} a0=41 a1=7FFD12340000 a2=3 exe=\"/bin/ls\"",
        f"type=PROCTITLE {HEAD} proctitle=6C73",
        # a typed line, with the keys it would not print
        f"type=USER_TTY {HEAD} data={_hex('ssh root@10.44.13.202' + chr(13))}",
        f"type=TTY {HEAD} "
        f"data={_hex(chr(27) + '[Aping 10.44.13.203' + chr(127))}",
    )

    def _clean(self, name='var/log/audit/audit.log'):
        workdir, root = self._fixture({
            name: ''.join(f"{line}\n" for line in self.RECORDS),
            'sos_commands/login/lastlog_-u_1000-60000':
                'Username Port From Latest\nzerocool pts/0 - Mon\n',
            'sos_logs/sos.log': 'quiet\n'})
        cleaner, _ = _run_cleaner(self, join(workdir, 'run'), root,
                                  False)
        parsers = {p.map_file_key: p.mapping for p in cleaner.parsers}
        with open(join(root, name), encoding='utf-8') as f:
            return f.read().splitlines(), parsers

    @staticmethod
    def _text(line):
        return bytes.fromhex(line.rsplit('=', 1)[1].split()[0]).decode()

    def test_text_in_hex_is_cleaned_as_written(self):
        lines, maps = self._clean()
        address = maps['ip_map'].get('10.44.13.200')
        user = maps['username_map'].get('zerocool')
        host = maps['hostname_map'].get('nfs01.example.com')
        cmd = lines[0].split('cmd=')[1].split()[0]
        self.assertEqual(bytes.fromhex(cmd).decode(),
                         f"ssh admin@{address}")
        self.assertIn(f"hostname={address} ", lines[0])
        self.assertEqual(self._text(lines[1]).split('\x00'),
                         ['mount', '-t', 'nfs', f"{host}:/x", '/mnt'])
        self.assertEqual(self._text(lines[2]), f"sshd: {user} [priv]")
        self.assertEqual(
            self._text(lines[3]),
            f"-I {maps['ip_map'].get('10.44.13.201')}")
        self.assertEqual(lines[4:7], list(self.RECORDS[4:7]))
        self.assertEqual(cmd, cmd.upper())
        self.assertEqual(
            self._text(lines[7]),
            f"ssh root@{maps['ip_map'].get('10.44.13.202')}\r")
        self.assertEqual(
            self._text(lines[8]),
            f"\x1b[Aping {maps['ip_map'].get('10.44.13.203')}\x7f")

    def test_audit_records_in_any_file_are_read_for_hex(self):
        # the kernel's, as it writes them when auditd does not take them
        lines, maps = self._clean('var/log/messages')
        user = maps['username_map'].get('zerocool')
        self.assertEqual(self._text(lines[2]), f"sshd: {user} [priv]")
        # an address only the hex holds is found before values are given
        self.assertNotIn('10.44.13.', self._text(lines[3]))
        title = _hex('sshd: zerocool [priv]')
        workdir, root = self._fixture({
            'var/log/messages':
                f"Nov 18 12:00:01 kernel: audit: type=1327 "
                f"audit(1700000000.123:456): proctitle={title}\n"
                f"Nov 18 12:00:02 kernel: name={title}\n",
            'sos_commands/login/lastlog_-u_1000-60000':
                'Username Port From Latest\nzerocool pts/0 - Mon\n',
            'sos_logs/sos.log': 'quiet\n'})
        _run_cleaner(self, join(workdir, 'run'), root, False)
        with open(join(root, 'var/log/messages'), encoding='utf-8') as f:
            lines = f.read().splitlines()
        self.assertNotIn(title, lines[0])
        self.assertEqual(self._text(lines[0]), f"sshd: {user} [priv]")
        # and no field of a line that is no audit record
        self.assertTrue(lines[1].endswith(f"name={title}"))

    def test_execve_arguments_are_read_as_every_writer_writes_them(self):
        argument = _hex('ping -c1 10.44.13.205')
        for line in (
                # the kernel's, and the journal's
                'Nov 18 12:00:01 kernel: audit: type=1309 audit(1700000000.'
                f'123:456): argc=3 a0="sh" a1="-c" a2={argument}',
                'Nov 18 12:00:01 audit[812]: EXECVE argc=3 a0="sh" a1="-c" '
                f'a2={argument}',
                # 'commit' starts with 'comm', and '/srv/data' ends in
                # 'data', and neither is a field
                f'type=EXECVE {self.HEAD} argc=4 a0="git" a1="commit" '
                f'a2="/srv/data" a3={argument}',
                'Nov 18 12:00:01 kernel: audit: type=1309 audit(1700000000.'
                f'123:456): argc=4 a0="git" a1="commit" a2="/srv/data" '
                f'a3={argument}',
                'Nov 18 12:00:01 audit[812]: EXECVE argc=4 a0="git" '
                f'a1="commit" a2="/srv/data" a3={argument}'):
            with self.subTest(line=line):
                self.assertEqual(
                    [parts for _, _, parts in hex_fields(line)],
                    [['ping -c1 10.44.13.205']])
                self.assertEqual(
                    rewrite_hex_fields(line, lambda part: (
                        part.replace('10.44.13.205', '98.0.0.9'), 1)),
                    (line.replace(argument, _hex('ping -c1 98.0.0.9')), 1))
        # a system call's arguments stay numbers
        self.assertEqual(list(hex_fields(
            'audit[812]: SYSCALL arch=c000003e syscall=59 a0=41 a1=7FFD1234')),
            [])

    def test_bytes_that_are_no_utf8_are_written_back_as_they_were(self):
        # the kernel cuts a proctitle at 128 bytes, inside a character as
        # may be, and an argument may be Latin-1
        for text, address in (
                (b'curl\x00http://10.44.13.206/caf\xc3', b'10.44.13.206'),
                (b'wget http://10.44.13.207/caf\xe9', b'10.44.13.207')):
            line = f"type=PROCTITLE {self.HEAD} proctitle={text.hex().upper()}"
            with self.subTest(line=line):
                parts = [part for _, _, found in hex_fields(line)
                         for part in found]
                self.assertTrue(parts[-2].endswith(
                    f"http://{address.decode()}/caf"))
                cleaned, _ = rewrite_hex_fields(
                    line, lambda part, address=address: (
                        part.replace(address.decode(), '98.0.0.9'), 1))
                self.assertEqual(
                    bytes.fromhex(cleaned.rsplit('=', 1)[1]),
                    text.replace(address, b'98.0.0.9'))
                self.assertEqual(rewrite_hex_fields(
                    line, lambda part: (part, 0)), (line, 0))

    def test_text_with_what_it_would_not_print_outside_ascii(self):
        # a no-break space pasted with a command, a zero-width space and a
        # line separator split the text as a NUL does, and stay as written
        text = ('ssh\u00a0nfs01.example.com\u200b:/x\u2028'
                'ping 10.44.13.204')
        line = f"type=PROCTITLE {self.HEAD} proctitle={_hex(text)}"
        self.assertEqual([parts for _, _, parts in hex_fields(line)], [
            ['ssh', 'nfs01.example.com', ':/x', 'ping 10.44.13.204']])
        workdir, root = self._fixture({
            'var/log/audit/audit.log': f"{line}\n",
            'sos_logs/sos.log': 'quiet\n'})
        cleaner, _ = _run_cleaner(self, join(workdir, 'run'), root,
                                  False)
        maps = {p.map_file_key: p.mapping for p in cleaner.parsers}
        with open(join(root, 'var/log/audit/audit.log'),
                  encoding='utf-8') as f:
            cleaned = self._text(f.read())
        host = maps['hostname_map'].get('nfs01.example.com')
        address = maps['ip_map'].get('10.44.13.204')
        self.assertNotEqual(host, 'nfs01.example.com')
        self.assertEqual(cleaned, text.replace('nfs01.example.com', host)
                         .replace('10.44.13.204', address))


class CodecLayerTests(unittest.TestCase):
    """``sos.cleaner.codecs`` is a leaf package."""

    @staticmethod
    def _package_imports(package):
        pkg_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), '..', '..', '..',
                         'sos', 'cleaner', package))
        for name in sorted(os.listdir(pkg_dir)):
            if not name.endswith('.py'):
                continue
            path = os.path.join(pkg_dir, name)
            with open(path, encoding='utf-8') as src:
                tree = ast.parse(src.read(), filename=path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        yield name, alias.name
                elif isinstance(node, ast.ImportFrom) and node.module:
                    yield name, node.module

    def test_codecs_is_a_leaf_package(self):
        acid_burn = (
            'sos.cleaner.archives',
            'sos.cleaner.engine',
            'sos.cleaner.finders',
            'sos.cleaner.mappings',
            'sos.cleaner.parsers',
            'sos.cleaner.preppers',
        )
        for name, target in self._package_imports('codecs'):
            self.assertFalse(
                target.startswith(acid_burn),
                f"codecs/{name} must not import {target}")
