# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import os
import random
import time
import unittest
from os.path import join

from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.mac_parser import SoSMacParser, eui64_mac, with_eui64
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map
from sos.cleaner.engine.scan import ScanResult, allocation_order
from tests.unittests.cleaner_tests.cleaner_utils import _ArchiveFixture


class AddressPatternTests(unittest.TestCase):
    """The address parsers' patterns and finders, on the forms logs and
    command output write addresses in, and the time they take on lines
    built to be slow."""

    EMBEDDED_LINES = [
        'nat64 peer 2a02:1234:5678:9abc::10.20.30.50 end',
        'full 2a02:1234:5678:9abc:0:0:10.20.30.51 end',
        'inner fd12::7:0:10.20.30.52 end',
        'mapped ::ffff:10.20.30.53 end',
        'nat64 64:ff9b::10.20.30.54 end',
        'inet6 2a02:1234:5678:9abc::5/64',
    ]

    @staticmethod
    def _both_passes(lines, ipv6_first):
        """``lines`` cleaned by the IPv4 and IPv6 parsers: scanned, given
        values, then replaced in the order given; and the misses."""
        parsers = [SoSIPParser(config={}), SoSIPv6Parser(config={})]
        for line in lines:
            for parser in parsers:
                for item, _ in parser.scan_line(line):
                    parser.mapping.get(item)
        if ipv6_first:
            parsers.reverse()
        cleaned = []
        for parser in parsers:
            parser.mapping.freeze()
        for line in lines:
            for parser in parsers:
                line = parser.parse_line(line)[0]
            cleaned.append(line)
        return cleaned, [parser.mapping.thaw() for parser in parsers]

    def test_an_ipv4_address_in_an_ipv6_one(self):
        # its first 96 bits are the IPv6 map's and its last 32 the IPv4
        # map's, so neither parser leaves the other's part as it was
        cleaned, misses = self._both_passes(self.EMBEDDED_LINES, False)
        self.assertEqual((cleaned, misses),
                         self._both_passes(self.EMBEDDED_LINES, True))
        self.assertEqual(misses, [{}, {}])
        for line in cleaned:
            with self.subTest(line=line):
                self.assertNotIn('10.20.30.', line)
                self.assertNotIn('2a02', line)
                self.assertNotIn('fd12', line)
        # the parts that say nothing of a site are kept
        self.assertTrue(cleaned[3].startswith('mapped ::ffff:'))
        self.assertTrue(cleaned[4].startswith('nat64 64:ff9b::'))
        addresses = [line.split()[-2] for line in cleaned[:3]]
        for address in addresses:
            with self.subTest(address=address):
                self.assertIsInstance(ipaddress.ip_address(address),
                                      ipaddress.IPv6Address)
        # the same real /96, the same fake one
        self.assertEqual(addresses[0].rsplit(':', 1)[0],
                         addresses[1].rsplit(':', 1)[0])

    def test_an_ipv4_address_in_an_ipv6_one_stays_in_its_network(self):
        # the /96 an embedded form gives is seen before the /64 holding it
        lines = ['IPV6ADDR=2001:db8:11:12::10.11.12.13/64',
                 'IPV6_DEFAULTGW=2001:db8:11:12::1',
                 'inet6 2001:db8:11:12::a0b:c0d/64 scope global',
                 'from 2001:db8:11:12::77 via 2001:db8:11:12:0:1:10.11.12.1']
        parsers = [SoSIPParser(config={}), SoSIPv6Parser(config={})]
        result = ScanResult()
        for lineno, line in enumerate(lines):
            for parser in parsers:
                for item, column in parser.scan_line(line):
                    result.add(parser.map_file_key, item,
                               ('ifcfg', lineno, column))
        maps = {parser.map_file_key: parser.mapping for parser in parsers}
        # as an allocation round takes them
        for key, item in allocation_order(result, maps):
            maps[key].get(item)
        mapping = maps['ipv6_map']
        network = ipaddress.IPv6Network(
            mapping.dataset['2001:db8:11:12::/64'])

        def inside(value):
            return ipaddress.IPv6Interface(value).network.subnet_of(
                network) if '/' in value else \
                ipaddress.IPv6Address(value) in network

        sixes = ('2001:db8:11:12::/96', '2001:db8:11:12:0:1::/96')
        for item in sixes + ('2001:db8:11:12::1', '2001:db8:11:12::77'):
            with self.subTest(item=item):
                self.assertTrue(inside(mapping.dataset[item]))
        self.assertNotEqual(*(mapping.dataset[item] for item in sixes))
        # a later run places one more beside them, and a /96 of its own
        # where this run would, whichever order the file holds them in
        section = mapping.export_section()
        for entries in (section['entries'],
                        dict(reversed(section['entries'].items()))):
            again = SoSIPv6Map(config=dict(section, entries=entries))
            self.assertFalse(again.section_discarded)
            spans = again._occupied
            self.assertFalse([pair for pair in zip(spans, spans[1:])
                              if pair[0][1] >= pair[1][0]])
            value = again.get('2001:db8:11:12:0:2::/96')
            self.assertTrue(inside(value))
            self.assertNotIn(value, [again.dataset[item] for item in sixes])
            self.assertEqual(again.get('2001:db8:99::/96'),
                             mapping.get('2001:db8:99::/96'))

    def test_names_for_reverse_dns(self):
        lines = ['inet 10.11.12.13/24 brd 10.11.12.255',
                 'inet6 2001:db8:12::5/48',
                 '10.11.0.0/16 via 10.11.12.1 dev eth0',
                 'zone "12.11.10.in-addr.arpa" IN { type master; };',
                 'query: 13.12.11.10.in-addr.arpa IN PTR +',
                 'zone "2.1.0.0.8.b.d.0.1.0.0.2.ip6.arpa" IN {',
                 '5.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.'
                 '2.1.0.0.8.b.d.0.1.0.0.2.ip6.arpa. PTR gibson.',
                 'automatic empty zone: 11.10.IN-ADDR.ARPA',
                 'zone 2.1.0.0.8.B.D.0.1.0.0.2.IP6.ARPA/IN: loaded',
                 # after a '/'
                 'server=/12.11.10.in-addr.arpa/10.11.12.1',
                 'local=/2.1.0.0.8.b.d.0.1.0.0.2.ip6.arpa/',
                 'file "/var/named/12.11.10.in-addr.arpa.zone";',
                 # RFC 2317: the prefix length is no octet
                 '0/26.12.11.10.in-addr.arpa. IN NS ns1.',
                 # a /8 the map does not know, and what says nothing of a
                 # site
                 'automatic empty zone: 10.IN-ADDR.ARPA',
                 'automatic empty zone: D.F.IP6.ARPA']
        cleaned, misses = self._both_passes(lines, False)
        self.assertEqual((cleaned, misses), self._both_passes(lines, True))
        self.assertEqual(misses, [{}, {}])
        host = cleaned[0].split()[1].split('/')[0].split('.')
        six = ipaddress.IPv6Interface(cleaned[1].split()[1]).ip
        nibbles = f"{int(six):032x}"
        sixteen = cleaned[2].split('/')[0].split('.')
        zone = '.'.join(host[2::-1])
        self.assertEqual(cleaned[3:13], [
            f'zone "{zone}.in-addr.arpa" IN {{ type master; }};',
            f"query: {'.'.join(host[::-1])}.in-addr.arpa IN PTR +",
            f'zone "{".".join(nibbles[11::-1])}.ip6.arpa" IN {{',
            f"{'.'.join(nibbles[::-1])}.ip6.arpa. PTR gibson.",
            f"automatic empty zone: {'.'.join(sixteen[1::-1])}.IN-ADDR.ARPA",
            f"zone {'.'.join(nibbles[11::-1]).upper()}.IP6.ARPA/IN: loaded",
            f"server=/{zone}.in-addr.arpa/{cleaned[2].split()[2]}",
            f"local=/{'.'.join(nibbles[11::-1])}.ip6.arpa/",
            f'file "/var/named/{zone}.in-addr.arpa.zone";',
            f"0/26.{zone}.in-addr.arpa. IN NS ns1."])
        self.assertEqual(cleaned[13:], lines[13:])
        # the octets and digits of such a name are no address of their own
        self.assertEqual(SoSIPParser(config={}).scan_line(lines[4]),
                         [('10.11.12.13', 7)])
        self.assertEqual(SoSIPParser(config={}).scan_line(
            '4.3.2.1.b.d.0.1.0.0.2.ip6.arpa. IN NS ns1.'), [])

    def test_an_ipv6_address_with_a_port_after_a_dot(self):
        lines = ['12:00:01 IP6 2a02:1234:5678:9abc::5.22 > '
                 '2a02:1234:5678:9abc::9.51234: Flags [P.]',
                 '100000 4 tcp6 2a02:1234:5678:9abc::5.0.111 portmapper',
                 'inet6 2a02:1234:5678:9abc::5/64']
        cleaned, misses = self._both_passes(lines, False)
        self.assertEqual(misses, [{}, {}])
        for line in cleaned:
            with self.subTest(line=line):
                self.assertNotIn('2a02', line)
        # the address, and not the port, as ip(8) writes it alone
        host = cleaned[2].split()[1].split('/')[0]
        self.assertIn(f" {host}.22 > ", cleaned[0])
        self.assertIn(f" {host}.0.111 ", cleaned[1])
        self.assertRegex(cleaned[0], r' [0-9a-f:]+\.51234: ')

    def test_netstat_ipv6_sockets_keep_their_ports(self):
        lines = ['tcp6       0      0 2a02:1234:5678:9abc::5:22      '
                 '2a02:1234:5678:9abc::9:51234 ESTABLISHED 812/sshd',
                 'udp6       0      0 2a02:1234:5678:9abc::5:123     :::*',
                 'tcp6       0      0 :::22                   :::*'
                 '                    LISTEN',
                 'inet6 2a02:1234:5678:9abc::5/64',
                 'inet6 2a02:1234:5678:9abc::9/64']
        cleaned, misses = self._both_passes(lines, True)
        self.assertEqual(misses, [{}, {}])
        host, peer = (line.split()[1].split('/')[0] for line in cleaned[3:])
        self.assertEqual(cleaned[0].split()[3:6],
                         [f"{host}:22", f"{peer}:51234", 'ESTABLISHED'])
        self.assertEqual(cleaned[1].split()[3:], [f"{host}:123", ':::*'])
        self.assertEqual(cleaned[2], lines[2])
        self.assertNotIn('2a02', ' '.join(cleaned))

    def test_ss_ipv6_sockets_without_brackets_keep_their_ports(self):
        # as iproute2 wrote them before it put the address in brackets
        lines = ['tcp    ESTAB      0      0      2a02:1234:5678:9abc::5:22 '
                 '     2a02:1234:5678:9abc::9:51234     users:(("sshd"))',
                 'ESTAB      0      0      2a02:1234:5678:9abc::5:443 '
                 '   2a02:1234:5678:9abc::1:8443',
                 'LISTEN     0      128    :::22                 :::*',
                 'tcp    ESTAB  0  0  [2a02:1234:5678:9abc::5]:22  '
                 '[2a02:1234:5678:9abc::9]:4022',
                 'inet6 2a02:1234:5678:9abc::5/64',
                 'inet6 2a02:1234:5678:9abc::9/64',
                 'inet6 2a02:1234:5678:9abc::1/64']
        cleaned, misses = self._both_passes(lines, True)
        self.assertEqual(misses, [{}, {}])
        self.assertEqual(cleaned, self._both_passes(lines, False)[0])
        host, peer, gateway = (line.split()[1].split('/')[0]
                               for line in cleaned[4:])
        self.assertEqual(cleaned[0].split()[4:6],
                         [f"{host}:22", f"{peer}:51234"])
        self.assertEqual(cleaned[1].split()[3:],
                         [f"{host}:443", f"{gateway}:8443"])
        self.assertEqual(cleaned[2], lines[2])
        self.assertEqual(cleaned[3].split()[4:],
                         [f"[{host}]:22", f"[{peer}]:4022"])
        items = ('2a02:1234:5678:9abc::5', '2a02:1234:5678:9abc::1')
        self.assertEqual(SoSIPv6Parser(config={}).scan_line(lines[1]),
                         [(item, lines[1].index(item)) for item in items])

    def test_an_ipv6_address_in_full_with_a_port(self):
        # nine groups with no '::' are an address and a port, as Java
        # writes a socket address
        lines = ['Accepted connection from /2a02:1234:5678:9abc:0:0:0:5:51234',
                 'peer=/2a02:1234:5678:9abc:0:0:0:9%eth0:8080, closed',
                 'inet6 2a02:1234:5678:9abc::5/64',
                 'inet6 2a02:1234:5678:9abc::9/64']
        cleaned, misses = self._both_passes(lines, False)
        self.assertEqual(misses, [{}, {}])

        def in_full(address):
            return ':'.join(f"{int(group, 16):x}" for group in
                            ipaddress.IPv6Address(address).exploded
                            .split(':'))

        host, peer = (line.split()[1].split('/')[0] for line in cleaned[2:])
        self.assertEqual(cleaned[:2], [
            f"Accepted connection from /{in_full(host)}:51234",
            f"peer=/{in_full(peer)}%eth0:8080, closed"])

    def test_bytes_written_as_hex_are_no_address_with_a_port(self):
        # the last line of a 1024-bit modulus and a serial of nine bytes,
        # as openssl prints a certificate, and old ss output
        lines = ['    53:4f:00:00:01:00:00:00:01:09',
                 '        5e:a1:7c:00:3b:44:90:1d:12',
                 'Serial Number: 0a:0b:0c:0d:0e:0f:10:11:65535',
                 'ESTAB 0 0 2a02:1234:5678:9abc:0:0:0:5:22 '
                 '2a02:1234:5678:9abc:0:0:0:6:4022',
                 'inet6 2a02:1234:5678:9abc::5/64']
        cleaned, misses = self._both_passes(lines, False)
        self.assertEqual(misses, [{}, {}])
        self.assertEqual(cleaned[:3], lines[:3])
        self.assertNotIn('2a02', ' '.join(cleaned[3:]))
        # a socket column, as netstat writes it
        host = cleaned[-1].split()[1].split('/')[0]
        self.assertEqual(cleaned[3].split()[3], f"{host}:22")

    def test_ipv6_addresses_beside_colons(self):
        lines = ['ip=[2a02:1234:5678:9abc::5]::[2a02:1234:5678:9abc::1]:64:'
                 'gibson:eth0:none',
                 'dns=2a02:1234:5678:9abc::53;::1;',
                 'IP Address:2A02:1234:5678:9ABC:0:0:0:5, '
                 'IP Address:2a02:1234:5678:9abc::7',
                 'ipv6:2a02:1234:5678:9abc::8 and v6:2a02:1234:5678:9abc::9',
                 'inet6 2a02:1234:5678:9abc::5/64']
        cleaned, misses = self._both_passes(lines, False)
        self.assertEqual(misses, [{}, {}])
        self.assertNotIn('2a02', ' '.join(cleaned).lower())
        host = cleaned[-1].split()[1].split('/')[0]
        self.assertTrue(cleaned[0].startswith(f"ip=[{host}]::["))
        self.assertTrue(cleaned[1].endswith(';::1;'))
        self.assertEqual(cleaned[2].split(',')[0], f"IP Address:{host}")
        # after a word before the colon, not a group of the same address
        parser = SoSIPv6Parser(config={})
        for line, found in (('SomeFuncUsed::ADiffFunc and std::cout', []),
                            ('at 12:34:56 and abc:1::5', ['abc:1::5']),
                            ('release 1.2:abcd::1', [])):
            with self.subTest(line=line):
                self.assertEqual(
                    [item for item, _ in parser.scan_line(line)], found)

    def test_unspecified_and_loopback_kept_however_written(self):
        # a cgroup v2 line names its hierarchy 0, and '0::' is '::'
        lines = ['      1       0 root     root     0::/init.scope',
                 '0::/system.slice/sshd.service',
                 'inet6 0:0:0:0:0:0:0:1/128 scope host',
                 'default from 0::/0 via 2a02:1234:5678:9abc::1',
                 'inet6 2a02:1234:5678:9abc::5/64']
        cleaned, misses = self._both_passes(lines, False)
        self.assertEqual(misses, [{}, {}])
        self.assertEqual(cleaned[:3], lines[:3])
        self.assertTrue(cleaned[3].startswith('default from 0::/0 via '))
        self.assertNotIn('2a02', ' '.join(cleaned).lower())

    def test_address_after_a_colon_follows_a_label(self):
        parser = SoSIPv6Parser(config={})
        for line, found in (
                ('addr:2a02:1234::5 and IPv6-Addr:2a02::6',
                 ['2a02:1234::5', '2a02::6']),
                # records whose fields are empty
                ('chrony:x:992:987::/var/lib/chrony', []),
                ('root:!locked::0:99999:7:::', []),
                ('dead:x:bad:beef::/:/sbin/nologin', []),
                # a word longer than a label is no label
                ('x' * 33 + ':2a02::1', [])):
            with self.subTest(line=line):
                self.assertEqual([item for item, _ in parser.scan_line(line)],
                                 found)


class PrefilterTests(unittest.TestCase):
    """The address parsers run their patterns only on lines a cheaper
    test passes, and that test passes every line the pattern matches in"""

    # a time of day, a date and a version: what most lines have
    PLAIN_LINES = [
        'up 12:30:45 load 0.52',
        'Nov 11 08:15:02 ellingson kernel: link up',
        '2026-11-14T08:15:02.123456+00:00 gibson sshd[1995]: ok',
        'kernel 6.12.5 on x86_64, 1.5 GiB',
    ]
    MATCHES = {
        SoSIPParser: [
            'inet 10.1.2.3/24 brd 10.1.2.255', 'from=10.1.2.4', '10.1.2.5',
            'range 10.1.2.6-10.1.2.9 end', 'x10.1.2.7:22',
        ],
        SoSIPv6Parser: [
            'addr fd12:3456:789a::1 end',
            'full fd12:3456:789a:0:0:0:0:2 end',
            'long 2001:0db8:0000:0000:0000:0000:0000:0003 end',
            'net fd12:3456:789a::/64 end',
            'host fd12:3456:789a::5/64 end',
            'url http://[fd12:3456:789a::6]:8080/ end',
            'upper FD12:3456:789A::7 end',
            'after a run and a slash eth0:1/2001:db8:5::9/64 end',
            'fd12::1', 'range fd12::1-fd12::9', 'a:b:c:d:e:f:1:2',
        ],
        SoSMacParser: [
            'link/ether 52:54:00:12:34:56 brd ff:ff:ff:ff:ff:ff',
            'mac 52-54-00-12-34-57 seen',
            'id 52_54_00_12_34_58 end',
            'seven 52:54:00:12:34:56:79 end',
            'eight 52:54:00:12:34:56:78:9a end',
            'quad abcd:ef01:2345:6789 end',
            'quaddash abcd-ef01-2345-678a end',
            'first x52:54:00:12:34:5b end',
            '52:54:00:12:34:56', '_52:54:00:12:34:56', 'x52-54-00-12-34-56',
            'abcd:ef01:2345:6789', 'abcd-ef01-2345-6789',
            '01-52-54-00-12-34-56', '12:30:45 52:54:00:12:34:56',
            '00:01:00:01:2c:5f:a0:b1:52:54:00:12:34:56',
        ],
    }
    # what the generated strings are made of: the groups, then the
    # separators, most of them ones an address has
    PIECES = {
        SoSIPParser: (['1', '10', '255', '1000', 'a'],
                      ['.'] * 12 + ['-', '/', ':', ' ']),
        SoSIPv6Parser: (['fd12', '0', '1', 'ABCD', 'g'],
                        [':'] * 12 + ['::', '::', '.', '-', '/', ' ']),
        SoSMacParser: (['52', 'aa', '0F', '52', 'abcd', '5', 'g'],
                       [':'] * 16 + ['-'] * 4 + ['_', '_', '::', '.', ' ']),
    }

    @staticmethod
    def passes(parser, line):
        if isinstance(parser, SoSMacParser):
            return parser._first_start(line) is not None
        return parser._may_match(line)

    def _strings(self, cls, count):
        # weighted so that matches are common
        razor = random.Random(1995)
        groups, seps = self.PIECES[cls]
        for _ in range(count):
            yield ''.join(razor.choice(groups) + razor.choice(seps)
                          for _ in range(razor.randint(2, 14)))

    def test_plain_lines_are_stopped_and_hold_no_match(self):
        for cls in self.MATCHES:
            parser = cls(config={})
            for line in self.PLAIN_LINES:
                with self.subTest(parser=parser.name, line=line):
                    self.assertIsNone(parser.regex_pattern.search(line))
                    self.assertEqual(parser.scan_line(line), [])
                    self.assertEqual(parser.parse_line(line), (line, 0))
        # all but the version, whose dots could be an address's
        for cls in self.MATCHES:
            parser = cls(config={})
            for line in self.PLAIN_LINES[:3]:
                self.assertFalse(self.passes(parser, line), line)

    def test_lines_with_a_match_pass(self):
        for cls, lines in self.MATCHES.items():
            parser = cls(config={})
            for line in lines + [line.upper() for line in lines]:
                with self.subTest(parser=parser.name, line=line):
                    self.assertIsNotNone(parser.regex_pattern.search(line))
                    self.assertTrue(self.passes(parser, line))
                    self.assertTrue(parser.scan_line(line))

    def test_no_generated_string_with_a_match_is_stopped(self):
        for cls in self.MATCHES:
            parser = cls(config={})
            hits = 0
            for text in self._strings(cls, 20000):
                if parser.regex_pattern.search(text):
                    hits += 1
                    self.assertTrue(self.passes(parser, text), text)
            self.assertGreater(hits, 100, parser.name)

    def test_mac_pattern_finds_the_same_from_where_it_starts(self):
        parser = SoSMacParser(config={})
        lines = self.MATCHES[SoSMacParser] + [
            f"{pad}{line} and {line}" for line in self.MATCHES[SoSMacParser]
            for pad in ('', 'a', 'ab:', '12:30:45 ', 'time 08:15:02: ')]
        for text in lines + list(self._strings(SoSMacParser, 20000)):
            first = parser._first_start(text)
            if first is None:
                self.assertIsNone(parser.regex_pattern.search(text), text)
                continue
            self.assertEqual(parser._mac_items(text, first),
                             parser._mac_items(text, 0), text)


class RememberedAnswerTests(unittest.TestCase):
    """A worker keeps what the IPv4 and IPv6 maps answer for the text of
    a match, and the answers are those asking again would give"""

    KNOWN = [
        'inet 10.1.2.3/24 brd 10.1.2.255 scope global',
        'addr fd12:3456:789a::1 end',
        'net fd12:3456:789a::/64 via 10.9.9.1',
    ]
    LINES = KNOWN + [
        'from 10.1.2.3 port 22 and 10.1.2.4', '10.9.9.1 10.9.9.2 10.9.9.1',
        '127.0.0.1 localhost', 'version 1.2.3.4.5', '300.1.2.3 =10.1.2.3',
        'range 10.1.2.6-10.1.2.9 and fd12::1-fd12::9',
        'upper FD12:3456:789A::1 and fd12:3456:789a::2/64',
        'fe80::1 dev eth0', 'route ::/0', 'gibson 1::2::3 end',
        # a miss beside a key
        'known fd12:3456:789a::1 not fd12:3456:789a::77',
        'time 12:30:45 up',
    ]

    def _pair(self, cls):
        """Two parsers that know the same items, the second remembering"""
        pair = cls(config={}), cls(config={})
        for parser in pair:
            for line in self.KNOWN:
                parser.parse_line(line)
        pair[1].remember()
        return pair

    def test_remembered_scan_is_the_scan(self):
        # with every answer kept, and with a few
        for cls, limit in ((SoSIPParser, SoSIPParser.ANSWER_LIMIT),
                           (SoSIPv6Parser, SoSIPv6Parser.ANSWER_LIMIT),
                           (SoSIPParser, 3), (SoSIPv6Parser, 3)):
            plain, keeping = self._pair(cls)
            keeping.ANSWER_LIMIT = limit
            found = 0
            for line in self.LINES * 2:
                items = plain.scan_line(line)
                found += len(items)
                self.assertEqual(keeping.scan_line(line), items, line)
                self.assertLessEqual(len(keeping._answers), limit)
            self.assertTrue(found, plain.name)
            self.assertTrue(keeping._answers, plain.name)

    def test_remembered_second_pass_is_the_second_pass(self):
        for cls in (SoSIPParser, SoSIPv6Parser):
            plain, keeping = self._pair(cls)
            for parser in (plain, keeping):
                parser.mapping.freeze()
            for at, line in enumerate(self.LINES * 2):
                for parser in (plain, keeping):
                    parser.mapping.miss_context = f"file{at}"
                self.assertEqual(keeping.parse_line(line),
                                 plain.parse_line(line), line)
            self.assertTrue(keeping._answers, plain.name)
            misses = plain.mapping.thaw()
            self.assertTrue(misses, plain.name)
            # each miss noted once, under the file that had it first
            self.assertEqual(keeping.mapping.thaw(), misses)

    def test_answers_of_one_pass_do_not_answer_the_other(self):
        for cls in (SoSIPParser, SoSIPv6Parser):
            plain, keeping = self._pair(cls)
            for line in self.LINES:
                self.assertEqual(keeping.scan_line(line),
                                 plain.scan_line(line), line)
            for parser in (plain, keeping):
                parser.mapping.freeze()
            for line in self.LINES:
                self.assertEqual(keeping.parse_line(line),
                                 plain.parse_line(line), line)


class RunawayLineTests(unittest.TestCase):
    """Lines that patterns tried on every line of a report once took far
    too long to read"""

    def test_they_are_read_in_linear_time(self):
        addresses = SoSIPv6Parser(config={})
        macs = SoSMacParser(config={})
        macs.mapping.get(MacLongRunTests.MAC)
        macs.generate_item_regexes()
        octets = 'x ' + ':'.join(['6b'] * 20000) + ':6 end'
        for read, line, expected in (
                (lambda line: len(addresses.scan_line(line)),
                 'x' * 16384 + ' ' + ' '.join(f"ip:2a02:1234::{n:x}"
                                              for n in range(4000)), 4000),
                (macs.parse_line, octets, (octets, 0)),
                (macs.scan_line, octets, [])):
            with self.subTest(line=line[:20]):
                start = time.process_time()
                self.assertEqual(read(line), expected)
                self.assertLess(time.process_time() - start, 1)


class MacLongRunTests(unittest.TestCase):
    """A run of more octets than a MAC address has is never cut to the
    length of one; the address it holds is found where it stands"""

    MAC = '52:54:00:c0:ff:ee'
    FAKE = '53:4f:53:00:00:01'
    # lines of a certificate's text dump, and fingerprints
    NOT_ADDRESSES = [
        '        00:db:69:fe:c7:74:fa:5e:a4:a1:f6:68:a6:51:2e:',
        '        db:1f:d5:12:52:be:c1:13:35:d7:f6:8f:6c:cb:a6:',
        '        8a:43:96:6c:9a:a6:d7:fc:60:22',
        '    68:BC:83:58:8B:FA:86:97:D6:D2:EA:40:F4:89:E7:2F:FA:D6:58:D4',
        'SHA1 Fingerprint=5F:3B:8C:F2:F8:10:B3:7D:78:B4:CE:EC:19:19:C3:73:'
        '34:B9:C7:74',
        'MD5 16:27:ac:a5:76:28:2d:36:63:1b:56:4d:eb:df:a6:48 (RSA)',
        # the layout's length without its marks, and its marks at
        # another length
        'duid 00:02:00:01:2b:9f:1c:7d:52:54:00:aa:bb:cc end',
        'duid 00:01:00:01:2b:9f:1c:7d:52:54:00:aa:bb:cc:dd end',
        'brd 00:ff:ff:ff:ff:12:40:1b:ff:ff:00:00:00:00:00:00:ff:ff:ff:ff',
        # a client identifier's length and DUID without its first octet,
        # one of a DUID type that holds no address, and one an octet long
        'id fe:00:00:00:02:00:03:00:01:52:54:00:aa:bb:cc end',
        'id ff:00:00:00:02:00:04:00:01:52:54:00:aa:bb:cc end',
        # whatever separates the octets
        'key ab_cd_ef_01_23_45_67_89_ab_cd end',
        'id ff:00:00:00:02:00:01:00:01:2b:9f:1c:7d:52:54:00:aa:bb:cc:dd end',
        'id ff:00:00:00:00:00:02:00:00:02:c8:00:f4:52:14:03:00:28:05:81 end',
    ]

    def _parser(self):
        parser = SoSMacParser(config={})
        self.assertEqual(
            parser.parse_line(f'link/ether {self.MAC} brd')[0],
            f'link/ether {self.FAKE} brd')
        return parser

    def test_an_address_after_a_word_of_hex_digits_is_replaced(self):
        parser = self._parser()
        dashed, dashes = (mac.replace(':', '-')
                          for mac in (self.MAC, self.FAKE))
        upper, upper_fake = self.MAC.upper(), self.FAKE.upper()
        for line, cleaned in (
                # the pattern takes the word for the start of a longer run
                (f'fdb add:{self.MAC} vlan 1', f'fdb add:{self.FAKE} vlan 1'),
                (f'x a:{self.MAC} y', f'x a:{self.FAKE} y'),
                (f'vlan-1-{dashed} y', f'vlan-1-{dashes} y'),
                (f'x cafe-{upper} y', f'x cafe-{upper_fake} y'),
                # a word's last two letters are no octet
                (f'Wired_{self.MAC} added', f'Wired_{self.FAKE} added'),
                (f'failed:{self.MAC} x', f'failed:{self.FAKE} x'),
                (f'device-{self.MAC} x', f'device-{self.FAKE} x')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
                name = line.split()[1]
                self.assertEqual(parser.parse_string_for_keys(name),
                                 cleaned.split()[1])
        self.assertEqual(parser.scan_line('Wired_52:54:00:aa:bb:cd added'),
                         [('52:54:00:aa:bb:cd', 6)])
        # where the pattern finds nothing, only what the map knows is
        self.assertEqual(parser.parse_line('fdb add:52:54:00:aa:bb:cc')[0],
                         'fdb add:52:54:00:aa:bb:cc')
        self.assertEqual(list(parser.mapping.dataset), [self.MAC])
        # an octet before an address that is no word's end is one of seven
        self.assertEqual(parser.scan_line(f'x be:{self.MAC} y'),
                         [(f'be:{self.MAC}', 2)])

    def test_long_runs_that_hold_no_address_are_left_whole(self):
        parser = self._parser()
        for line in self.NOT_ADDRESSES:
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)
                self.assertEqual(parser.scan_line(line), [])
        self.assertEqual(list(parser.mapping.dataset), [self.MAC])

    def test_duid_gets_the_value_of_the_address_it_ends_in(self):
        parser = self._parser()
        for line, cleaned in (
                (f'option dhcp6.client-id 00:01:00:01:2b:9f:1c:7d:{self.MAC};',
                 f'option dhcp6.client-id 00:01:00:01:2b:9f:1c:7d:'
                 f'{self.FAKE};'),
                (f'DUID 00:03:00:01:{self.MAC}',
                 f'DUID 00:03:00:01:{self.FAKE}'),
                (f'DUID 00-03-00-01-{self.MAC.replace(":", "-").upper()} x',
                 f'DUID 00-03-00-01-{self.FAKE} x'),
                # as dnsmasq writes a client's
                (f'dhcp-host=id:00:01:00:01:16:d2:83:fc:{self.MAC},10.1.1.5',
                 f'dhcp-host=id:00:01:00:01:16:d2:83:fc:{self.FAKE},'
                 f'10.1.1.5')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
        self.assertEqual(list(parser.mapping.dataset), [self.MAC])

    def test_a_logged_frame_header_holds_two_addresses(self):
        source = '52:54:00:0d:ad:e0'
        for header in (f'ff:ff:ff:ff:ff:ff:{source}:08:00',
                       f'{self.MAC}:{source}:86:dd',
                       f'{self.MAC}:{source}:81:00:00:64:08:00'):
            with self.subTest(header=header):
                parser = self._parser()
                line = (f'kernel: IN=eth0 OUT= MAC={header} SRC=10.0.0.9 '
                        f'DST=10.0.0.255 LEN=78')
                start = line.index('MAC=') + 4
                self.assertIn((source, start + 18), parser.scan_line(line))
                cleaned = parser.parse_line(line)[0]
                self.assertNotIn(source, cleaned)
                self.assertNotIn(self.MAC, cleaned)
                # the ethertype, and a tag, are kept
                self.assertEqual(cleaned[start + 35:],
                                 line[start + 35:])
                self.assertIn(source, parser.mapping.dataset)
        # without 'MAC=' before it, a run of that length is no header
        parser = self._parser()
        line = f'hdr {self.MAC}:{source}:08:00'
        self.assertEqual(parser.scan_line(line), [])
        self.assertEqual(parser.parse_line(line)[0],
                         f'hdr {self.FAKE}:{source}:08:00')

    def test_client_id_holds_the_address_of_its_duid(self):
        guid = 'f4:52:14:03:00:28:05:81'
        for line, held in (
                # 'ff', the IAID, then the DUID: with a time, without one,
                # and as dnsmasq.conf writes the one of an IPoIB port
                ('option dhcp-client-identifier ff:00:c0:ff:ee:00:01:00:01:'
                 '2b:9f:1c:7d:52:54:00:0d:ad:e0;', '52:54:00:0d:ad:e0'),
                ('client-id FF-B6-22-0F-EB-00-03-00-01-52-54-00-0D-AD-E0 x',
                 '52-54-00-0D-AD-E0'),
                (f'#dhcp-host=id:ff:00:00:00:00:00:02:00:00:02:c9:00:{guid},'
                 f'192.168.0.61', guid),
                # or the DUID alone
                ('duid 00:01:00:01:2b:9f:1c:7d:52:54:00:0d:ad:e0;',
                 '52:54:00:0d:ad:e0')):
            with self.subTest(line=line):
                parser = SoSMacParser(config={})
                key = held.lower().replace('-', ':')
                self.assertEqual(parser.scan_line(line),
                                 [(key, line.index(held))])
                cleaned = parser.parse_line(line)[0]
                fake = parser.mapping.dataset[key]
                self.assertEqual(cleaned, line.replace(held, fake))
                self.assertEqual(list(parser.mapping.dataset), [key])

    def test_infiniband_address_has_its_port_guid_replaced(self):
        parser = SoSMacParser(config={})
        guid = 'f4:52:14:03:00:7b:cb:a1'
        line = (f'link/infiniband 80:00:02:08:fe:80:00:00:00:00:00:00:{guid}'
                f' brd 00:ff:ff:ff:ff:12:40:1b:ff:ff:00:00:00:00:00:00:'
                f'ff:ff:ff:ff')
        cleaned = parser.parse_line(line)[0]
        self.assertEqual(cleaned, line.replace(guid,
                                               '53:4f:53:ff:fe:00:00:01'))
        self.assertEqual(list(parser.mapping.dataset), [guid])
        # the same GUID on its own gets the same value
        self.assertEqual(parser.parse_line(f'guid {guid} ')[0],
                         'guid 53:4f:53:ff:fe:00:00:01 ')

    def test_known_address_is_replaced_inside_any_long_run(self):
        parser = self._parser()
        # a DUID of another type that happens to hold the address
        line = f'DUID 00:02:00:00:ab:11:{self.MAC}:dd:ee end'
        self.assertEqual(parser.parse_line(line)[0],
                         f'DUID 00:02:00:00:ab:11:{self.FAKE}:dd:ee end')
        # also one written with underscores
        written = self.MAC.replace(':', '_')
        fake = parser.mapping.add(written)
        self.assertNotEqual(fake, written)
        line = f'DUID 00_02_00_00_ab_11_{written}_dd_ee end'
        self.assertEqual(parser.parse_line(line)[0],
                         f'DUID 00_02_00_00_ab_11_{fake}_dd_ee end')
        # one not known is not taken out of such a run
        other = 'DUID 00:02:00:00:ab:11:52:54:00:0d:ad:e0:dd:ee end'
        self.assertEqual(parser.parse_line(other)[0], other)
        self.assertEqual(parser.scan_line(other), [])
        # and the digits of a known one across octet boundaries are not it
        digits = self.MAC.replace(':', '')
        apart = (f'x {digits[1:3]}:{digits[3:5]}:{digits[5:7]}:{digits[7:9]}'
                 f':{digits[9:11]}:a{digits[0]}:11:22:33:44:55 end')
        self.assertEqual(parser.parse_line(apart)[0], apart)

    def test_known_address_of_any_length_is_replaced_in_a_long_run(self):
        parser = self._parser()
        guid = 'f4:52:14:03:00:28:05:81'
        # the second value the map gives out, in the 64-bit form
        fake_guid = '53:4f:53:ff:fe:00:00:02'
        seven = '52:54:00:12:34:56:79'
        self.assertEqual(
            parser.parse_line(
                f'# 80:00:00:48:fe:80:00:00:00:00:00:00:{guid} the')[0],
            f'# 80:00:00:48:fe:80:00:00:00:00:00:00:{fake_guid} the')
        fake_seven = parser.parse_line(f'seven {seven} end')[0].split()[1]
        self.assertNotEqual(fake_seven, seven)
        for line, cleaned in (
                # the client id of the same port, as dnsmasq.conf has it
                (f'#dhcp-host=id:ff:00:00:00:00:00:02:00:00:02:c9:00:{guid},'
                 f'192.168.0.61',
                 f'#dhcp-host=id:ff:00:00:00:00:00:02:00:00:02:c9:00:'
                 f'{fake_guid},192.168.0.61'),
                (f'id ff:00:00:00:00:{guid.upper().replace(":", "-")}:00 x',
                 f'id ff:00:00:00:00:{fake_guid}:00 x'),
                (f'run 00:02:00:00:ab:11:{seven}:dd end',
                 f'run 00:02:00:00:ab:11:{fake_seven}:dd end'),
                # the longest one known at a place is the one replaced,
                # and the known one after it is still found
                (f'run 11:22:{guid}:{self.MAC}:33 end',
                 f'run 11:22:{fake_guid}:{self.FAKE}:33 end')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
                # what the map knows is no candidate
                self.assertEqual(parser.scan_line(line), [])
        # an address one octet short of a known one is not it
        short = f'run 11:22:33:{guid[:-3]} end'
        self.assertEqual(parser.parse_line(short)[0], short)
        self.assertEqual(sorted(parser.mapping.dataset),
                         sorted([self.MAC, guid, seven]))

    def test_hardware_type_before_an_address_is_kept(self):
        parser = self._parser()
        # as in an archive sos clean cleaned before
        parser.mapping.values_real = False
        dashed = self.MAC.replace(':', '-')
        for line, cleaned in (
                (f'pxelinux.cfg/01-{dashed}', f'pxelinux.cfg/01-{self.FAKE}'),
                (f'client 01:{self.MAC} ', f'client 01:{self.FAKE} ')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
                # cleaning what was written changes nothing
                self.assertEqual(parser.parse_line(cleaned)[0], cleaned)
        self.assertEqual(list(parser.mapping.dataset), [self.MAC])
        # seven octets that do not start with the type stay one item
        parser.parse_line('seven 52:54:00:12:34:56:79 end')
        self.assertIn('52:54:00:12:34:56:79', parser.mapping.dataset)

    def test_frozen_second_pass_replaces_what_the_first_found(self):
        scanner = SoSMacParser(config={})
        lines = [
            f'duid 00:01:00:01:2b:9f:1c:7d:{self.MAC};',
            'link/infiniband 80:00:02:08:fe:80:00:00:00:00:00:00:'
            'f4:52:14:03:00:7b:cb:a1 brd',
            f'pxelinux.cfg/01-{self.MAC.replace(":", "-")}',
        ]
        for line in lines:
            for item, _ in scanner.scan_line(line):
                scanner.mapping.add(item)
        scanner.mapping.freeze()
        self.addCleanup(scanner.mapping.thaw)
        cleaned = [scanner.parse_line(line)[0] for line in lines]
        self.assertEqual(cleaned, [
            f'duid 00:01:00:01:2b:9f:1c:7d:{self.FAKE};',
            'link/infiniband 80:00:02:08:fe:80:00:00:00:00:00:00:'
            '53:4f:53:ff:fe:00:00:02 brd',
            f'pxelinux.cfg/01-{self.FAKE}',
        ])
        self.assertEqual(scanner.mapping.misses, {})
        for line in self.NOT_ADDRESSES:
            self.assertEqual(scanner.parse_line(line)[0], line)


class LinkLocalMacTests(_ArchiveFixture, unittest.TestCase):
    """A link-local IPv6 address whose interface ID was formed from a MAC
    address by EUI-64 names that MAC; its interface ID is formed from the
    MAC's value instead, so the two still agree"""

    MAC = '52:54:00:12:34:56'
    LINK_LOCAL = 'fe80::5054:ff:fe12:3456'

    def test_interface_id_follows_the_fake_mac(self):
        parser = SoSMacParser(config={})
        # as in an archive sos clean cleaned before
        parser.mapping.values_real = False
        line, _ = parser.parse_line(
            f'inet6 {self.LINK_LOCAL}/64 scope link\n')
        fake = parser.mapping.dataset[self.MAC]
        self.assertTrue(fake.startswith('53:4f:53'))
        self.assertEqual(line, f'inet6 {with_eui64(self.LINK_LOCAL, fake)}'
                               '/64 scope link\n')
        self.assertEqual(eui64_mac(line.split()[1].split('/')[0]), fake)
        self.assertEqual(parser.parse_line(f'link/ether {self.MAC} brd')[0],
                         f'link/ether {fake} brd')
        # an address already cleaned is left as it is
        self.assertEqual(parser.parse_line(line), (line, 1))

    def test_spellings_and_zones_keep_their_form(self):
        parser = SoSMacParser(config={})
        fake = parser.mapping.get(self.MAC)
        iid = with_eui64(self.LINK_LOCAL, fake).split('::')[1]
        for written, cleaned in (
                (f'{self.LINK_LOCAL}%eth0', f'fe80::{iid}%eth0'),
                ('FE80::5054:FF:FE12:3456', f'fe80::{iid}'),
                ('fe80:0000:0000:0000:5054:00ff:fe12:3456',
                 ipaddress.IPv6Address(f'fe80::{iid}').exploded)):
            with self.subTest(written=written):
                self.assertEqual(parser.parse_line(f'via {written} dev')[0],
                                 f'via {cleaned} dev')

    def test_only_eui64_link_local_addresses_are_taken(self):
        parser = SoSMacParser(config={})
        for line in ('fe80::1 is the router',
                     'fe80::8d4c:13ff:1a2b:3c4d/64 is stable privacy',
                     '2001:db8::5054:ff:fe12:3456 is no link-local'):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])
                self.assertEqual(parser.parse_line(line)[0], line)
        self.assertEqual(parser.mapping.dataset, {})

    def test_both_passes_clean_a_mac_seen_only_in_an_address(self):
        workdir, root = self._fixture({
            'sos_commands/networking/ip_-6_neigh':
                f'{self.LINK_LOCAL} dev eth0 router STALE\n',
            'sos_commands/networking/ip_-o_addr':
                f'2: eth0 inet6 {self.LINK_LOCAL}/64 scope link\n',
        })
        cleaner = self._cleaner(workdir, start=True)
        cleaner.generate_parser_item_regexes()
        _ArchiveFixture._clean_with(cleaner, root)
        macs = {p.map_file_key: p for p in cleaner.parsers}['mac_map']
        fake = macs.mapping.dataset[self.MAC]
        cleaned = with_eui64(self.LINK_LOCAL, fake)
        for name in ('ip_-6_neigh', 'ip_-o_addr'):
            with open(join(root, 'sos_commands/networking', name),
                      encoding='utf-8') as f:
                content = f.read()
            self.assertNotIn(self.LINK_LOCAL, content)
            self.assertIn(cleaned, content)
        self.assertEqual(_ArchiveFixture._misses(cleaner), [{}])
        cleaner.finalize()

    def test_netstat_link_local_sockets_without_a_zone(self):
        parser = SoSMacParser(config={})
        line = (f'tcp6       0      0 {self.LINK_LOCAL}:22      '
                'fe80::5054:ff:fe12:9999:51234 ESTABLISHED')
        self.assertEqual([mac for mac, _ in parser.scan_line(line)],
                         [self.MAC, '52:54:00:12:99:99'])
        cleaned = parser.parse_line(line)[0]
        local, remote = cleaned.split()[3:5]
        self.assertEqual(local, with_eui64(
            self.LINK_LOCAL, parser.mapping.dataset[self.MAC]) + ':22')
        self.assertTrue(remote.endswith(':51234'))
        self.assertNotIn('5054', cleaned)

    def test_pass_one_finds_the_mac_of_a_link_local_address(self):
        parser = SoSMacParser(config={})
        # as in an archive sos clean cleaned before
        parser.mapping.values_real = False
        line = f'neighbor {self.LINK_LOCAL} reachable'
        self.assertEqual(parser.scan_line(line),
                         [(self.MAC, line.index('fe80'))])
        # an address cleaned already gives nothing to allocate
        parser.mapping.get(self.MAC)
        cleaned = parser.parse_line(line)[0]
        self.assertEqual(parser.scan_line(cleaned), [])


class InfinibandGuidTests(_ArchiveFixture, unittest.TestCase):
    """A GUID gets the value of its octets in every form it is written
    in: IPoIB's hardware address, ibstat's and ibv_devinfo's, a GID, and
    the link-local address IPoIB forms from it."""

    IPOIB = ('link/infiniband 80:00:02:08:fe:80:00:00:00:00:00:00:00:02:c9:'
             '03:00:a1:b2:c5 brd 00:ff:ff:ff:ff:12:40:1b:ff:ff:00:00:00:00:'
             '00:00:ff:ff:ff:ff')
    FORMS = (
        'Port GUID: 0x0002c90300a1b2c5',
        'Port GUID: 0x0002C90300A1B2C5',
        'port_guid: 0002:c903:00a1:b2c5',
        'inet6 fe80::202:c903:a1:b2c5/64 scope link',
        'GID[  0]:  fe80:0000:0000:0000:0002:c903:00a1:b2c5',
        'fe800000000000000202c90300a1b2c5 03 40 20 80     ib0',
        'ib0 0002c90300a1b2c5 ACTIVE',
    )

    def test_every_form_of_a_guid_gets_one_value(self):
        parser = SoSMacParser(config={})
        for line in (self.IPOIB,) + self.FORMS:
            parser.scan_line(line)
            parser.parse_line(line)
        self.assertEqual(list(parser.mapping.dataset),
                         ['00:02:c9:03:00:a1:b2:c5'])
        fake = parser.mapping.dataset['00:02:c9:03:00:a1:b2:c5']
        digits = fake.replace(':', '')
        quads = ':'.join(digits[at:at + 4] for at in range(0, 16, 4))
        flipped = f"{int(digits[:2], 16) ^ 2:02x}{digits[2:]}"
        local = ipaddress.IPv6Address(int('fe80' + '0' * 12 + flipped, 16))
        parser.mapping.freeze()
        for line, cleaned in zip(self.FORMS, (
                f'Port GUID: 0x{digits}',
                f'Port GUID: 0x{digits.upper()}',
                f'port_guid: {quads}',
                f'inet6 {local}/64 scope link',
                f'GID[  0]:  fe80:0000:0000:0000:{quads}',
                f'fe80000000000000{flipped} 03 40 20 80     ib0',
                f'ib0 {digits} ACTIVE')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
        self.assertEqual(parser.mapping.misses, {})

    def test_only_known_guids_and_named_ones_are_taken(self):
        parser = SoSMacParser(config={})
        # ibstat names its GUIDs, which may be in no other file
        named = 'System image GUID: 0x0002c90300a1b2c4'
        self.assertEqual(parser.scan_line(named),
                         [('00:02:c9:03:00:a1:b2:c4', named.index('0002'))])
        # whether the map knows no GUID or another
        for _ in range(2):
            for line in ('inet6 fe80::1c2b:3d4e:5f60:7182/64 scope link',
                         'checksum 0x1c2b3d4e5f607182',
                         'GID[  1]:  '
                         'fe80:0000:0000:0000:1c2b:3d4e:5f60:7182'):
                with self.subTest(line=line):
                    self.assertEqual(parser.scan_line(line), [])
                    self.assertEqual(parser.parse_line(line)[0], line)
            parser.mapping.get('00:02:c9:03:00:a1:b2:c4')
        self.assertEqual(len(parser.mapping.guid_values()), 1)

    def test_both_passes_clean_every_form(self):
        workdir, root = self._fixture({
            'sos_commands/networking/ip_addr': f'{self.IPOIB}\n'
                                               f'{self.FORMS[3]}\n',
            'sos_commands/infiniband/ibstat':
                'Node GUID: 0x0002c90300a1b2c4\n'
                f'{self.FORMS[0]}\n',
            'sos_commands/infiniband/ibv_devinfo_-v':
                'node_guid: 0002:c903:00a1:b2c4\n'
                f'{self.FORMS[4]}\n',
            'proc/net/if_inet6': f'{self.FORMS[5]}\n',
        })
        cleaner = self._cleaner(workdir, start=True)
        cleaner.generate_parser_item_regexes()
        _ArchiveFixture._clean_with(cleaner, root)
        for dirname, _, files in os.walk(root):
            for name in files:
                with open(join(dirname, name), encoding='utf-8') as f:
                    content = f.read().lower().replace(':', '')
                for guid in ('0002c90300a1b2c4', '0002c90300a1b2c5',
                             '0202c90300a1b2c5', '202c903a1b2c5'):
                    self.assertNotIn(guid, content, name)
        self.assertEqual(_ArchiveFixture._misses(cleaner), [{}])
        cleaner.finalize()


class MulticastTests(_ArchiveFixture, unittest.TestCase):
    """A multicast group names no host and is kept as written, apart from a
    host's solicited-node group, which follows its host's value, and an
    IPv6 group that holds a network's prefix."""

    KEPT = ('ff02::1', 'ff02::2', 'ff02::fb', 'ff05::1:3', 'ff0e::1234',
            'ff15::db8:1', 'FF02::1:2', '01:00:5e:00:00:fb',
            '01:00:5e:7f:ff:fa', '33:33:00:00:00:01', '33:33:00:01:00:03',
            '01:80:c2:00:00:0e')

    def test_groups_are_kept_as_written(self):
        parsers = (SoSIPv6Parser(config={}), SoSMacParser(config={}))
        for group in self.KEPT:
            line = f'inet6 {group} users 1' if '::' in group else \
                f'link  {group} users 1'
            with self.subTest(group=group):
                for parser in parsers:
                    self.assertEqual(parser.scan_line(line), [])
                    self.assertEqual(parser.parse_line(line)[0], line)
        for parser in parsers:
            self.assertEqual(parser.mapping.dataset, {})

    def test_a_group_with_underscores_is_kept_in_every_form(self):
        parser = SoSMacParser(config={})
        lines = ('dev 01_00_5e_00_00_fb and 33_33_00_00_00_01',
                 'dev_mcast 2 eth0 1 0 01005e0000fb',
                 'cisco 0100.5e00.00fb')
        # a host's address with underscores is still replaced
        host = 'eth 52_54_00_12_34_56'
        for line in lines + (host,):
            for item, _ in parser.scan_line(line):
                parser.mapping.get(item)
        parser.mapping.freeze()
        parser.prepare_lookups()
        self.assertEqual(list(parser.mapping.dataset), ['52_54_00_12_34_56'])
        for line in lines:
            self.assertEqual(parser.parse_line(line)[0], line)
        self.assertNotIn('12_34_56', parser.parse_line(host)[0])
        parser.mapping.thaw()

    def test_a_group_that_holds_a_prefix_is_replaced(self):
        parser = SoSIPv6Parser(config={})
        line = 'inet6 ff3e:30:2001:db8:1::1234'
        self.assertNotIn('2001:db8', parser.parse_line(line)[0])

    def test_solicited_node_groups_follow_their_hosts(self):
        workdir, root = self._fixture({
            'sos_commands/networking/ip_maddr':
                '2: eth0\n'
                '    link  33:33:ff:12:34:56\n'
                '    link  33:33:ff:0d:ad:e0 users 2\n'
                '    inet6 ff02::1:ff00:5\n'
                '    inet6 ff02::1:ff0d:ade0\n',
            'sos_commands/networking/ip_neigh':
                '2001:db8:1::5 dev eth0 lladdr 52:54:00:12:34:56 STALE\n',
        })
        cleaner = self._cleaner(workdir, start=True)
        cleaner.generate_parser_item_regexes()
        _ArchiveFixture._clean_with(cleaner, root)
        maps = {p.map_file_key: p.mapping for p in cleaner.parsers}
        mac = maps['mac_map'].dataset['52:54:00:12:34:56']
        host = maps['ipv6_map'].known('2001:db8:1::5')
        low = int(ipaddress.IPv6Address(host)) & 0xffffff
        with open(join(root, 'sos_commands/networking/ip_maddr'),
                  encoding='utf-8') as f:
            lines = f.read().splitlines()
        # the group of a host the map knows, though seen before the host
        self.assertEqual(lines[1], f'    link  33:33:ff:{mac[-8:]}')
        self.assertEqual(lines[3], '    inet6 ' + str(ipaddress.IPv6Address(
            int(ipaddress.IPv6Address('ff02::1:ff00:0')) | low)))
        # one of no host it knows has a value of its own, as before
        self.assertNotIn('0d:ad:e0', lines[2])
        self.assertNotIn('ade0', lines[4])
        self.assertEqual(_ArchiveFixture._misses(cleaner), [{}])
        cleaner.finalize()


class CompactIPv6Tests(_ArchiveFixture, unittest.TestCase):
    """/proc/net/if_inet6 and ipv6_route write an address as 32 hex
    digits; it gets the value it gets as ip(8) writes it"""

    IF_INET6 = 'fd120000000000015054000000123456 02 40 00 00   eth0\n'
    LINK_LOCAL = 'fe80000000000000505400fffe123456 02 40 20 80   eth0\n'
    ROUTE = ('00000000000000000000000000000000 00 '
             '00000000000000000000000000000000 00 '
             'fd120000000000010000000000000001 00000064 00000005 00000000 '
             '00000003   eth0\n')
    HASH = 'd41d8cd98f00b204e9800998ecf8427e  etc/fstab\n'

    def test_compact_addresses_take_the_values_of_ip_forms(self):
        parser = SoSIPv6Parser(config={})
        # as in an archive sos clean cleaned before
        parser.mapping.values_real = False
        addr = parser.parse_line(
            'inet6 fd12::1:5054:0:12:3456/64 scope global\n')[0]
        fake = addr.split()[1]
        line = parser.parse_line(self.IF_INET6)[0]
        self.assertEqual(
            line.split()[0],
            f"{int(ipaddress.IPv6Interface(fake).ip):032x}")
        self.assertEqual(line.split()[1:], self.IF_INET6.split()[1:])
        hop = parser.parse_line(self.ROUTE)[0].split()[4]
        self.assertEqual(ipaddress.IPv6Address(int(hop, 16)),
                         ipaddress.IPv6Address(
                             parser.mapping.get('fd12:0:0:1::1')))
        for kept in (self.LINK_LOCAL, self.HASH):
            self.assertEqual(parser.parse_line(kept)[0], kept)
        # cleaned once, the line is left as it is
        self.assertEqual(parser.parse_line(line)[0], line)

    def test_pass_one_finds_compact_addresses(self):
        parser = SoSIPv6Parser(config={})
        self.assertEqual(parser.scan_line(self.IF_INET6),
                         [('fd12::1:5054:0:12:3456/64', 0)])
        self.assertEqual(parser.scan_line(self.ROUTE),
                         [('fd12:0:0:1::1', 72)])
        self.assertEqual(parser.scan_line(self.HASH), [])
        # an interface index from 0x100 takes more than two digits
        self.assertEqual(parser.scan_line(
            'fd120000000000015054000000123457 1a3 40 00 00 veth9f2\n'),
            [('fd12::1:5054:0:12:3457/64', 0)])

    def test_compact_link_local_follows_the_fake_mac(self):
        parser = SoSMacParser(config={})
        self.assertEqual(parser.scan_line(self.LINK_LOCAL),
                         [('52:54:00:12:34:56', 0)])
        fake = parser.mapping.get('52:54:00:12:34:56')
        line = parser.parse_line(self.LINK_LOCAL)[0]
        address = ipaddress.IPv6Address(int(line.split()[0], 16))
        self.assertEqual(eui64_mac(address.compressed), fake)
        self.assertEqual(line.split()[1:], self.LINK_LOCAL.split()[1:])

    def test_both_passes_clean_proc_net(self):
        workdir, root = self._fixture({
            'proc/988/net/if_inet6': self.IF_INET6 + self.LINK_LOCAL,
            'proc/988/net/ipv6_route': self.ROUTE,
            'sos_commands/networking/ip_-o_addr':
                '2: eth0 inet6 fd12::1:5054:0:12:3456/64 scope global\n',
        })
        cleaner = self._cleaner(workdir, start=True)
        cleaner.generate_parser_item_regexes()
        _ArchiveFixture._clean_with(cleaner, root)
        with open(join(root, 'proc/988/net/if_inet6'),
                  encoding='utf-8') as f:
            content = f.read()
        for real in ('fd12000000000001', '505400fffe123456'):
            self.assertNotIn(real, content)
        with open(join(root, 'proc/988/net/ipv6_route'),
                  encoding='utf-8') as f:
            self.assertNotIn('fd12', f.read())
        self.assertEqual(_ArchiveFixture._misses(cleaner), [{}])
        cleaner.finalize()


class OIDRunTests(unittest.TestCase):
    """A run of five or more numbers that starts as an OID does is not
    taken for an address and what follows it, unless its numbers can only
    be an address and a port. One that may be either, an address with a
    port up to 255 or an RPC universal address, has its address replaced
    only if the map knows it.
    """

    def setUp(self):
        self.parser = SoSIPParser(config={})

    def test_oids_are_kept(self):
        for oid in ('1.3.6.1.4.1.2021.8.1', '1.3.6.1.4.1.311.21.7',
                    '1.3.6.1.4.1.44947.1.1.1', '1.3.6.1.2.1.1.5.0',
                    '2.23.140.1.2.1', '2.23.140.1.1', '1.3.132.0.34',
                    '2.5.29.32.0', '2.3.4.5.70000', '1.3.6.1234.5000',
                    '1.2.840.1.5', '2.16.840.1.113883.3'):
            with self.subTest(oid=oid):
                line = f"Policy: {oid}\n"
                self.assertEqual(self.parser.scan_line(line), [])
                self.assertEqual(self.parser.parse_line(line)[0], line)
        self.assertEqual(self.parser.mapping.dataset, {})

    def test_an_address_with_a_port_above_255_is_obfuscated(self):
        line = 'IP 2.3.4.5.51234 > 1.20.30.40.40000: Flags'
        self.assertEqual([item for item, _ in self.parser.scan_line(line)],
                         ['2.3.4.5', '1.20.30.40'])
        get = self.parser.mapping.get
        self.assertEqual(
            self.parser.parse_line(line)[0],
            f"IP {get('2.3.4.5')}.51234 > {get('1.20.30.40')}.40000: Flags")

    def test_an_address_with_a_low_port_is_replaced_only_if_known(self):
        lines = ('IP 2.3.4.5.22 > x', 'tcp 2.3.4.6.8.1 nfs')
        for line in lines:
            self.assertEqual(self.parser.scan_line(line), [])
            self.assertEqual(self.parser.parse_line(line)[0], line)
        self.assertEqual(self.parser.mapping.dataset, {})
        self.parser.parse_line('inet 2.3.4.5 and 2.3.4.6')
        get = self.parser.mapping.get
        fakes = (get('2.3.4.5'), get('2.3.4.6'))
        self.parser.mapping.freeze()
        self.addCleanup(self.parser.mapping.thaw)
        self.parser.mapping.miss_context = 'var/log/messages'
        self.assertEqual(self.parser.parse_line(lines[0])[0],
                         f"IP {fakes[0]}.22 > x")
        self.assertEqual(self.parser.parse_line(lines[1])[0],
                         f"tcp {fakes[1]}.8.1 nfs")
        # one the map does not know is left, and is no miss
        self.assertEqual(self.parser.parse_line('IP 2.3.4.7.22 > x')[0],
                         'IP 2.3.4.7.22 > x')
        self.assertEqual(self.parser.mapping.misses, {})

    def test_an_oid_is_kept_even_where_its_start_is_known(self):
        self.parser.parse_line('peer 1.3.6.1 and 2.3.4.5 up')
        self.assertIn('1.3.6.1', self.parser.mapping.dataset)
        self.assertIn('2.3.4.5', self.parser.mapping.dataset)
        # seven numbers, or six that are no universal address
        for oid in ('1.3.6.1.4.1.2021', '2.3.4.5.300.1'):
            with self.subTest(oid=oid):
                self.assertEqual(self.parser.parse_line(f"oid {oid}")[0],
                                 f"oid {oid}")

    def test_other_runs_are_taken_as_before(self):
        for line, address in (('IP 10.0.0.1.22 > x', '10.0.0.1'),
                              ('udp 192.168.1.5.0.111 rpcbind',
                               '192.168.1.5'),
                              ('at 1.200.3.4.22', '1.200.3.4')):
            with self.subTest(line=line):
                cleaned = self.parser.parse_line(line)[0]
                self.assertEqual(
                    cleaned,
                    line.replace(address, self.parser.mapping.get(address)))
                self.assertNotIn(address, cleaned)
