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

from sos.cleaner.finders.ipv6_reverse_dns import IPv6ReverseDNS
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.mac_parser import SoSMacParser
from sos.cleaner.codecs.mac import eui64_mac, with_eui64
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map
from sos.cleaner.finders.ipv6_with_port import IPv6WithPort
from sos.cleaner.finders.octal_client_ids import OctalClientIDs
from sos.cleaner.finders.reversed_domains import ReversedDomains
from sos.cleaner.engine.scan import ScanResult, allocation_order
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _content, _frozen,
                                                         _pass_two,
                                                         _take_shaped, _thaw)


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

    def test_an_address_right_after_an_escape_is_found(self):
        # rsyslog's newline, an octal and a hex escape of a space, a URL's
        # and JSON's
        ya_kid = ('#012', '\\040', '\\x20', '%20', '\\u0027')
        for cls, address, left in (
                (SoSIPParser, '10.77.13.9', (
                    '#012 10', '#0121.2.3', '%201.2', 'x#01210-20')),
                (SoSIPv6Parser, '2001:db8:77:13::9', (
                    'x#012Some::Class', '\\x20fooled::b')),
                (SoSMacParser, '52:54:00:12:34:56', (
                    '#01252:54', '\\x2010-11-12',
                    # no part of a longer run
                    '#0122020-11-25-10-53-02',
                    '#01200:02:00:00:ab:11:5c:aa:bb:cc:dd:ee'))):
            parser = cls(config={})
            fake = parser.mapping.get(address)
            for escape in ya_kid:
                line = f"a{escape}{address}{escape}b {escape}{address}"
                with self.subTest(line=line):
                    self.assertEqual(
                        parser.parse_line(line)[0],
                        f"a{escape}{fake}{escape}b {escape}{fake}")
                    # and pass one finds it there
                    fresh = cls(config={})
                    self.assertEqual(
                        fresh.scan_line(line)[:1],
                        [(parser.mapping.normalize(address)
                          if cls is SoSMacParser else address,
                          len(f"a{escape}"))])
            for line in left:
                with self.subTest(left=line):
                    self.assertEqual(parser.parse_line(line)[0], line)
        # the MAC address a DUID after an escape holds, and no other
        macs = SoSMacParser(config={})
        duid = '00:01:00:01:2a:3b:4c:5d:52:54:00:12:34:56'
        self.assertEqual(macs.parse_line(f"#012{duid}")[0],
                         f"#012{duid[:24]}{macs.mapping.get(duid[24:])}")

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
            parser.mapping.run_pass.freeze()
        for line in lines:
            for parser in parsers:
                line = parser.parse_line(line)[0]
            cleaned.append(line)
        return cleaned, [_thaw(parser.mapping) for parser in parsers]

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

    def test_a_known_address_before_a_port_in_a_name_is_replaced(self):
        parser = SoSIPv6Parser(config={})
        parser.parse_line('inet6 2001:db8::1/64 scope global')
        fake = parser.mapping.known('2001:db8::1')
        # as udev names an iSCSI disk under /dev/disk/by-path
        name = 'ip-2001:db8::1:3260-iscsi-iqn.2001-04.com.example:lun-0'
        self.assertEqual(parser.parse_string_for_keys(name),
                         name.replace('2001:db8::1', fake))

    def test_a_reverse_name_is_written_in_the_case_it_was(self):
        finder = IPv6ReverseDNS(None)
        # digits alone are no upper case
        self.assertEqual(finder.write('534f:0:0:1::/32', '0.0.0.0.1.0.0.2'),
                         '0.0.0.0.f.4.3.5')
        self.assertEqual(finder.write('534f:0:0:1::/32', '8.B.D.0.1.0.0.2'),
                         '0.0.0.0.F.4.3.5')
        self.assertEqual(finder.write('534f:0:0:1::/32', '8.b.d.0.1.0.0.2'),
                         '0.0.0.0.f.4.3.5')

    def test_names_for_reverse_dns(self):
        lines = ['inet 10.11.12.13/24 brd 10.11.12.255',
                 'inet6 2001:db8:12::5/48',
                 '64.250.0.0/16 via 10.11.12.1 dev eth0',
                 'zone "12.11.10.in-addr.arpa" IN { type master; };',
                 'query: 13.12.11.10.in-addr.arpa IN PTR +',
                 'zone "2.1.0.0.8.b.d.0.1.0.0.2.ip6.arpa" IN {',
                 '5.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.'
                 '2.1.0.0.8.b.d.0.1.0.0.2.ip6.arpa. PTR gibson.',
                 'automatic empty zone: 250.64.IN-ADDR.ARPA',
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

    def test_networks_written_by_their_first_octets(self):
        # what the map learns the networks from
        rainbow_books = ['allow 10.77.13.0/24;',
                         '172.20.0.0/16 via 10.77.13.1', 'host 203.0.113.45']
        lines = rainbow_books + [
            'allow-query { localhost; 10.77.13/24; 172.20/16; };',
            'Match Address 10.77.13.*,172.20.*',
            '+:root:10.77.13. 172.20.',
            'sshd: 10.77.13., 172.20.',
            'zone "13.77.10.in-addr.arpa" IN { file "db.10.77.13"; };',
            # what holds no such network, or holds it in a longer word
            'version 1.2.3. of 10.77.13.example.com, a-10.77.13. x10.77.13.',
            '10.77.13/25 172.20/24 172.20/8 10.77/16 db.10.77.13.zone',
            # a network the map knows by a host alone
            '203.0.113. 203.0.113/24']
        cleaned, misses = self._both_passes(lines, False)
        self.assertEqual(misses, [{}, {}])
        network = cleaned[0].split()[1].split('/')[0].split('.')
        three, two = '.'.join(network[:3]), '.'.join(
            cleaned[1].split('/')[0].split('.')[:2])
        self.assertEqual(cleaned[3:8], [
            f'allow-query {{ localhost; {three}/24; {two}/16; }};',
            f'Match Address {three}.*,{two}.*',
            f'+:root:{three}. {two}.',
            f'sshd: {three}., {two}.',
            f'zone "{".".join(network[2::-1])}.in-addr.arpa" IN {{ file '
            f'"db.{three}"; }};'])
        self.assertEqual(cleaned[8:], lines[8:])
        # a zone file named after its network is renamed as named.conf
        # names it
        parser = SoSIPParser(config={})
        fake = parser.mapping.get('10.77.13.0/24').split('.')
        self.assertEqual(
            parser.parse_string_for_keys('var/named/db.10.77.13'),
            f"var/named/db.{'.'.join(fake[:3])}")
        # none of them is an item of its own
        for line in lines[3:]:
            self.assertEqual([item for item, _ in
                              SoSIPParser(config={}).scan_line(line)
                              if item.count('.') < 3], [])

    def test_the_zones_of_private_ranges_are_kept(self):
        # networks a host's interfaces, and examples that chrony.conf and
        # dnsmasq.conf ship, name; then resolved's trust anchors at boot
        lines = ['inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0',
                 'inet 100.72.0.5/16 scope global tailscale0',
                 '#allow 192.168.0.0/16',
                 '#dhcp-option=121,192.168.1.0/24,1.2.3.4,10.0.0.0/8,5.6.7.8',
                 'Negative trust anchors: 10.in-addr.arpa 17.172.in-addr.arpa '
                 '168.192.in-addr.arpa 72.100.in-addr.arpa',
                 'zone "254.169.in-addr.arpa" { type master; };']
        cleaned, misses = self._both_passes(lines, False)
        self.assertEqual(misses, [{}, {}])
        for line, kept in zip(lines[:4], cleaned[:4]):
            with self.subTest(line=line):
                self.assertNotEqual(line, kept)
        self.assertEqual(cleaned[4:], lines[4:])
        # a /24's zone is a site's
        cleaned = self._both_passes(['inet 172.17.0.1/24',
                                     'zone "0.17.172.in-addr.arpa"'],
                                    False)[0]
        self.assertNotIn('0.17.172', cleaned[1])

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
                 # an address after the columns is one of its own
                 'ESTAB 0 0 2a02:1234:5678:9abc::5:22 '
                 '2a02:1234:5678:9abc::9:4022 users:(("sshd",pid=1,fd=3)) '
                 'peer [2a02:1234:5678:9abc::1]:9',
                 'inet6 2a02:1234:5678:9abc::5/64',
                 'inet6 2a02:1234:5678:9abc::9/64',
                 'inet6 2a02:1234:5678:9abc::1/64']
        cleaned, misses = self._both_passes(lines, True)
        self.assertEqual(misses, [{}, {}])
        self.assertEqual(cleaned, self._both_passes(lines, False)[0])
        host, peer, gateway = (line.split()[1].split('/')[0]
                               for line in cleaned[5:])
        self.assertEqual(cleaned[0].split()[4:6],
                         [f"{host}:22", f"{peer}:51234"])
        self.assertEqual(cleaned[1].split()[3:],
                         [f"{host}:443", f"{gateway}:8443"])
        self.assertEqual(cleaned[2], lines[2])
        self.assertEqual(cleaned[3].split()[4:],
                         [f"[{host}]:22", f"[{peer}]:4022"])
        self.assertEqual(cleaned[4].split()[3:],
                         [f"{host}:22", f"{peer}:4022",
                          'users:(("sshd",pid=1,fd=3))', 'peer',
                          f"[{gateway}]:9"])
        items = ('2a02:1234:5678:9abc::5', '2a02:1234:5678:9abc::9',
                 '2a02:1234:5678:9abc::1')
        for line, held in ((lines[1], items[::2]), (lines[4], items)):
            self.assertEqual(SoSIPv6Parser(config={}).scan_line(line),
                             [(item, line.index(item)) for item in held])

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

    def test_an_address_after_an_escape_is_read_whole(self):
        # JSON writes a newline or a tab before each address of a list
        cleaned, misses = self._both_passes([
            '"hosts": "\\n2001:db8:77:1::10 web1\\t2001:db8:77:1::11"',
            'via 2001:db8:77:1::10 dev eth0'], False)
        self.assertEqual(misses, [{}, {}])
        value = cleaned[1].split()[1]
        self.assertTrue(cleaned[0].startswith(f'"hosts": "\\n{value} web1'))
        self.assertNotIn('2001', cleaned[0])
        parser = SoSIPv6Parser(config={})
        self.assertEqual(parser.scan_line('id \\u00272001:db8::6\\u0027'),
                         [('2001:db8::6', 9)])
        # a label that ends in what may be the address's first group is
        # none, and what follows it no address of its own
        for line in ('ip_route_get_2001:db8:77:1::1', 'host-fd12:3456::7 up',
                     'x2001:db8:77:80::4  .GPS.  1 u', 'a \\\\n2001:db8::5 b'):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])
                self.assertEqual(parser.parse_line(line), (line, 0))
        for line in ('src:2001:db8::2', 'inet6:2001:db8::3'):
            with self.subTest(line=line):
                self.assertEqual([item for item, _ in parser.scan_line(line)],
                                 [line.split(':', 1)[1]])

    def test_an_address_after_a_color_sequence_is_read(self):
        # as rsyslog writes the escape, as JSON does, and the 256-color
        # and reset forms
        parser = SoSIPv6Parser(config={})
        for start in ('#033[1m', '\\u001b[1m', '\x1b[1m', '[38;5;12m',
                      '\x1b[m'):
            line = f'peer={start}2a02:c7f:77:40::90#033[0m done'
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line),
                                 [('2a02:c7f:77:40::90', 5 + len(start))])
        # nor does one start inside a word that ends in an 'm'
        for line in ('dm2a02:c7f:77:40::90', 'v2m2a02:c7f:77:40::90'):
            with self.subTest(line=line):
                self.assertNotIn(('2a02:c7f:77:40::90', len(line) - 18),
                                 parser.scan_line(line))

    def test_an_address_glued_to_a_label_is_looked_up(self):
        parser = SoSIPv6Parser(config={})
        peer = parser.mapping.get('2001:db8:77:63::96')
        host = parser.mapping.get('2001:db8:77:1::5')
        slaac = parser.mapping.get('2001:db8:77:63:5054:ff:fe12:3456')
        with _pass_two(self, parser):
            # the group glued to the label is the address's first, where
            # the map knows it so, and else the label's
            for line, cleaned in (
                    ('peer-2001:db8:77:63::96', f'peer-{peer}'),
                    ('vip_2001:db8:77:63::96 up', f'vip_{peer} up'),
                    ('ip_route_get_2001:db8:77:63::96',
                     f'ip_route_get_{peer}'),
                    ('br0_2001:db8:77:1::5/64 scope', f'br0_{host}/64 scope'),
                    ('peer node-01:2001:db8:77:1::5', f'peer node-01:{host}'),
                    ('x1234:2001:db8:77:1::5', f'x1234:{host}'),
                    # with all its eight groups, and before a port
                    ('ip-2001:db8:77:63:5054:ff:fe12:3456',
                     f'ip-{slaac}'),
                    ('ip-2001:db8:77:63::96:3260-iscsi-iqn.2026-11.com.x',
                     f'ip-{peer}:3260-iscsi-iqn.2026-11.com.x')):
                with self.subTest(line=line):
                    self.assertEqual(parser.parse_line(line), (cleaned, 1))
            # an address the map does not know stays, and is no miss
            for line in ('vip_2001:db8:77:99::1', 'node-01:2001:db8:77:1::6'):
                with self.subTest(line=line):
                    self.assertEqual(parser.parse_line(line), (line, 0))

    def test_a_mask_is_kept(self):
        parser = SoSIPv6Parser(config={})
        line = ('ipv6(src=2001:db8:77:13::9/ffff:ffff:ffff:ffff::,'
                'dst=2001:db8:77:13::10/'
                'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff)')
        cleaned = parser.parse_line(line)[0]
        self.assertNotIn('2001:db8:77:13::', cleaned)
        self.assertIn('/ffff:ffff:ffff:ffff::,', cleaned)
        self.assertTrue(cleaned.endswith(
            '/ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff)'), cleaned)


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
                parser.mapping.run_pass.freeze()
            for at, line in enumerate(self.LINES * 2):
                for parser in (plain, keeping):
                    parser.mapping.run_pass.miss_context = f"file{at}"
                self.assertEqual(keeping.parse_line(line),
                                 plain.parse_line(line), line)
            self.assertTrue(keeping._answers, plain.name)
            misses = _thaw(plain.mapping)
            self.assertTrue(misses, plain.name)
            # each miss noted once, under the file that had it first
            self.assertEqual(_thaw(keeping.mapping), misses)

    def test_answers_of_one_pass_do_not_answer_the_other(self):
        for cls in (SoSIPParser, SoSIPv6Parser):
            plain, keeping = self._pair(cls)
            for line in self.LINES:
                self.assertEqual(keeping.scan_line(line),
                                 plain.scan_line(line), line)
            for parser in (plain, keeping):
                parser.mapping.run_pass.freeze()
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
        names = SoSHostnameMap()
        names.add_item('sub.ellingson.com', 'domain')
        for read, line, expected in (
                # each escape could be read two ways, which doubled the
                # time with each one when no quote closed the string
                (OctalClientIDs(None).find, 'uid "' + '\\001' * 24, []),
                (lambda line: len(addresses.scan_line(line)),
                 'x' * 16384 + ' ' + ' '.join(f"ip:2a02:1234::{n:x}"
                                              for n in range(4000)), 4000),
                (macs.parse_line, octets, (octets, 0)),
                (macs.scan_line, octets, []),
                # each '::' of the run was tried against each colon after it
                (IPv6WithPort(None).find, ' ' + 'a:b::c:' * 4000, []),
                # each address of the range started a walk of the rest
                (lambda line: len(addresses.scan_line(line)),
                 '-'.join(f"2001:db8::{n:x}" for n in range(2000)), 2000),
                # each label of the run started a read of all of it, and
                # each read tried all its first labels
                (lambda line: [line[start:end] for start, end, _
                               in ReversedDomains(names).find(line)],
                 'com.' * 2000 + 'ellingson.sub', ['com.ellingson.sub'])):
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

    def test_a_client_id_after_an_ip_address_keeps_no_mac(self):
        # pass one reads the real address, pass two its value, and the
        # last octet of either may have one, two or three digits
        mac = '52:54:00:aa:bb:cc'
        for octet in ('5', '21', '121'):
            for given in (0, 12, 105):
                for joiner in (':', '-'):
                    with self.subTest(octet=octet, given=given,
                                      joiner=joiner):
                        ips = SoSIPParser(config={})
                        macs = SoSMacParser(config={})
                        for num in range(given):
                            ips.mapping.get(f"10.200.0.{num + 1}")
                        line = (f"lease 10.77.13.{octet}{joiner}"
                                f"{joiner.join(['01'] + mac.split(':'))} up")
                        for parser in (ips, macs):
                            for item, _ in parser.scan_line(line):
                                parser.mapping.get(item)
                            parser.mapping.run_pass.values_real = True
                            parser.mapping.run_pass.freeze()
                        cleaned = line
                        for parser in (ips, macs):
                            cleaned = parser.parse_line(cleaned)[0]
                        for parser in (ips, macs):
                            self.assertFalse(_thaw(parser.mapping))
                        self.assertNotIn(f"52{joiner}54", cleaned)

    def test_an_address_glued_to_an_ip_address_is_found_in_both_passes(
            self):
        traffic_jam = {
            # after an IPv4 address, whatever its last octet's width
            '10.77.13.21-52:54:00:11:22:01': 12,
            '10.77.13.21:52:54:00:11:22:02': 12,
            '10.77.13.21_52:54:00:11:22:03': 12,
            '10.77.13.5-52:54:00:11:22:04': 11,
            '10.77.13.121-52:54:00:11:22:05': 13,
            '10.77.13.250:52:54:00:11:22:0c': 13,
            '10.77.13.5:52:54:00:11:22:0d': 11,
            'qemu-6.2-52:54:00:11:22:06': 9,
            # a client id after one, whatever its last octet's width
            '10.77.13.21:01:52:54:00:11:22:0e': 15,
            '10.77.13.21-01-52-54-00-11-22-0f': 15,
            '10.77.13.5:01:52:54:00:11:22:10': 14,
            # after an IPv6 address that ends in a hex group or a digit
            '2001:db8:77:13::6aa5-52:54:00:CC:DC:07': 21,
            '2001:db8:77:13::21_52:54:00:11:22:08': 19,
            # before an IPv4 address
            '52:54:00:11:22:09-10.77.13.21': 0,
            '52:54:00:11:22:0a_10.77.13.21': 0,
            '52-54-00-11-22-0b-10.77.1.99': 0,
        }
        parsers = [SoSIPParser(config={}), SoSIPv6Parser(config={}),
                   SoSMacParser(config={})]
        macs = parsers[2].mapping
        for line, column in traffic_jam.items():
            with self.subTest(line=line):
                found = parsers[2].scan_line(line)
                self.assertEqual(len(found), 1)
                mac, at = found[0]
                self.assertEqual(at, column)
                self.assertEqual(mac, line[at:at + 17].lower().replace(
                    '-', ':'))
                for parser in parsers:
                    for item, _ in parser.scan_line(line):
                        parser.mapping.get(item)
        for line, column in traffic_jam.items():
            with self.subTest(line=line):
                fake = macs.dataset[line[column:column + 17].lower().replace(
                    '-', ':')]
                cleaned, count = line, 0
                for parser in parsers:
                    cleaned, more = parser.parse_line(cleaned)
                    count += more
                self.assertIn(fake, cleaned.lower().replace('-', ':'))
                self.assertNotIn('52:54', cleaned.replace('-', ':'))
        # a key of six octets each, and no miss
        self.assertEqual(len(macs.dataset), len(traffic_jam))
        self.assertEqual(sum(len(mapping.misses) for mapping in
                             (parser.mapping for parser in parsers)), 0)

    def test_long_runs_that_hold_no_address_are_left_whole(self):
        parser = self._parser()
        for line in self.NOT_ADDRESSES:
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)
                self.assertEqual(parser.scan_line(line), [])
        self.assertEqual(list(parser.mapping.dataset), [self.MAC])

    def test_an_eui64_address_is_replaced_whole_whatever_follows(self):
        parser = self._parser()
        eui = '00:02:c9:03:00:11:22:33'
        fake = parser.mapping.get(eui)
        for sep in (':', '-'):
            written = eui.replace(':', sep)
            for before, after in (('', '}'), ('', ']'), ('(', ')'),
                                  ('"', '";'), ('eui.', ';')):
                line = f"guid {before}{written}{after} end"
                with self.subTest(line=line):
                    self.assertEqual(parser.parse_line(line)[0],
                                     f"guid {before}{fake}{after} end")
        # what the six-octet forms were, they are
        get = parser.mapping.get
        for line, cleaned in (
                ('r=52:54:00:77:bb:00-52:54:00:77:bb:ff',
                 f"r={get('52:54:00:77:bb:00')}-{get('52:54:00:77:bb:ff')}"),
                (f'name {self.MAC}-eth0', f'name {self.FAKE}-eth0'),
                (f'name {self.MAC}-5', f'name {self.FAKE}-5'),
                ('host 52-54-00-77-38-44-10.77.1.99',
                 f"host {get('52:54:00:77:38:44')}-10.77.1.99"),
                ('pxe 01-52-54-00-c0-ff-ee', f'pxe 01-{self.FAKE}')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)

    def test_each_address_of_a_range_is_its_own(self):
        # as oVirt's engine-config writes its pools
        line = ('MacPoolRanges=00:1a:4a:16:01:51-00:1a:4a:16:01:e6,'
                '02:00:00:00:00:00-02:00:00:00:00:10')
        items = ('00:1a:4a:16:01:51', '00:1a:4a:16:01:e6',
                 '02:00:00:00:00:00', '02:00:00:00:00:10')
        parser = self._parser()
        self.assertEqual(parser.scan_line(line),
                         [(item, line.index(item)) for item in items])
        cleaned = line
        for item in items:
            cleaned = cleaned.replace(item, parser.mapping.get(item))
        self.assertEqual(parser.parse_line(line)[0], cleaned)
        # a run whose octets one separator parts is still one
        line = 'id 52-54-00-12-34-58-52-54-00-12-34-59 x'
        self.assertEqual(parser.scan_line(line), [])

    def test_one_separator_parts_the_octets_of_an_address(self):
        parser = self._parser()
        # a range glued to a word, of addresses with an octet in common
        line = 'x3c:fd:fe:9a:12:44-3c:fd:fe:9a:12:45 y'
        self.assertEqual(parser.scan_line(line),
                         [('3c:fd:fe:9a:12:44', 1), ('3c:fd:fe:9a:12:45', 19)])
        for line in ('id 52:54-00:12:34:56 x', 'id 52:54:00:fe:ff-12:34:56 x'):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])
                self.assertEqual(parser.parse_line(line)[0], line)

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
        parser.mapping.run_pass.values_real = False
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
        _frozen(self, scanner)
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
        parser.mapping.run_pass.values_real = False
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
                 ipaddress.IPv6Address(f'fe80::{iid}').exploded),
                ('fe80:0:0:0:5054:ff:fe12:3456', ':'.join(
                    f"{int(group, 16):x}" for group in
                    ipaddress.IPv6Address(f'fe80::{iid}').exploded.split(
                        ':')))):
            with self.subTest(written=written):
                self.assertEqual(parser.parse_line(f'via {written} dev')[0],
                                 f'via {cleaned} dev')

    def test_an_address_next_to_a_colon(self):
        parser = SoSMacParser(config={})
        fake = with_eui64(self.LINK_LOCAL, parser.mapping.get(self.MAC))
        for line, cleaned in (
                (f'IP6 fe80::1 > {self.LINK_LOCAL}: ICMP6, echo',
                 f'IP6 fe80::1 > {fake}: ICMP6, echo'),
                (f'64 bytes from {self.LINK_LOCAL}: icmp_seq=1',
                 f'64 bytes from {fake}: icmp_seq=1'),
                (f'IP Address:{self.LINK_LOCAL}', f'IP Address:{fake}'),
                # a group of a longer run, and a field of a record
                (f'{self.LINK_LOCAL}:1:2', f'{self.LINK_LOCAL}:1:2'),
                (f'x:12ab:{self.LINK_LOCAL} y',
                 f'x:12ab:{self.LINK_LOCAL} y')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)

    def test_only_eui64_link_local_addresses_are_taken(self):
        parser = SoSMacParser(config={})
        for line in ('fe80::1 is the router',
                     'fe80::8d4c:13ff:1a2b:3c4d/64 is stable privacy',
                     '2001:db8::5054:ff:fe12:3456 is no link-local'):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])
                self.assertEqual(parser.parse_line(line)[0], line)
        self.assertEqual(parser.mapping.dataset, {})

    def test_a_link_local_name_for_reverse_dns_agrees_with_its_mac(self):
        parser = SoSMacParser(config={})
        fake = parser.parse_line(
            'link/ether 52:54:00:12:34:56 brd ff:ff:ff:ff:ff:ff')[0].split()[1]
        address = ipaddress.IPv6Address('fe80::5054:ff:fe12:3456')
        written = ipaddress.IPv6Address(
            parser.parse_line(f"ll {address} x")[0].split()[1])
        self.assertIn(fake.replace(':', '')[6:], written.exploded.replace(
            ':', ''))
        for name in (address.reverse_pointer,
                     address.reverse_pointer.upper()):
            line = f"{name}. IN PTR host."
            with self.subTest(name=name):
                # found by pass one, as the address is
                self.assertEqual(SoSMacParser(config={}).scan_line(line),
                                 [('52:54:00:12:34:56', 0)])
                cleaned = written.reverse_pointer
                if name.isupper():
                    cleaned = cleaned.upper()
                self.assertEqual(parser.parse_line(line)[0],
                                 f"{cleaned}. IN PTR host.")

    def test_both_passes_clean_a_mac_seen_only_in_an_address(self):
        workdir, root = self._fixture({
            'sos_commands/networking/ip_-6_neigh':
                f'{self.LINK_LOCAL} dev eth0 router STALE\n',
            'sos_commands/networking/ip_-o_addr':
                f'2: eth0 inet6 {self.LINK_LOCAL}/64 scope link\n',
        })
        cleaner, maps = self._clean_root(workdir, root)
        fake = maps['mac_map'].dataset[self.MAC]
        cleaned = with_eui64(self.LINK_LOCAL, fake)
        for name in ('ip_-6_neigh', 'ip_-o_addr'):
            content = _content(join(root, 'sos_commands/networking', name))
            self.assertNotIn(self.LINK_LOCAL, content)
            self.assertIn(cleaned, content)
        self.assertEqual(self._misses(cleaner), [{}])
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
        parser.mapping.run_pass.values_real = False
        line = f'neighbor {self.LINK_LOCAL} reachable'
        self.assertEqual(parser.scan_line(line),
                         [(self.MAC, line.index('fe80'))])
        # an address cleaned already gives nothing to allocate
        parser.mapping.get(self.MAC)
        cleaned = parser.parse_line(line)[0]
        self.assertEqual(parser.scan_line(cleaned), [])

    def test_a_fake_macs_link_local_stays_where_the_map_lacks_the_mac(self):
        # cleaned before without the mapping file kept, or with another:
        # its MAC is a value by its shape alone, as the parser takes the
        # MAC itself
        parser = SoSMacParser(config={})
        parser.mapping.run_pass.values_real = False
        acid_burn = '53:4f:53:00:00:01'
        line = f'neighbor {with_eui64(self.LINK_LOCAL, acid_burn)} reachable'
        self.assertEqual(parser.scan_line(line), [])
        self.assertEqual(parser.parse_line(line)[0], line)
        self.assertEqual(parser.parse_line(f'lladdr {acid_burn}')[0],
                         f'lladdr {acid_burn}')
        # no MAC is given it, nor the 64-bit forms of the values
        self.assertEqual(_take_shaped(parser.mapping), {acid_burn})
        for value in ('53:4f:53:ff:fe:00:00:01', '534f:53ff:fe00:0001'):
            self.assertTrue(parser.mapping.taken_as_fake(value))
        self.assertEqual(parser.mapping.dataset, {})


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
        parser.mapping.run_pass.freeze()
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

    def test_the_subnet_prefix_of_a_port_is_kept(self):
        # rdma link show's, which every IPoIB address holds after its flags
        parser = SoSMacParser(config={})
        rdma = ('link mlx5_0/1 subnet_prefix fe80:0000:0000:0000 lid 2 '
                'sm_lid 1 lmc 0 state ACTIVE physical_state LINK_UP '
                'netdev ib0')
        for line in (rdma, self.IPOIB):
            parser.scan_line(line)
            parser.parse_line(line)
        self.assertEqual(list(parser.mapping.dataset),
                         ['00:02:c9:03:00:a1:b2:c5'])
        fake = parser.mapping.dataset['00:02:c9:03:00:a1:b2:c5']
        parser.mapping.run_pass.freeze()
        try:
            self.assertEqual(parser.parse_line(rdma)[0], rdma)
            # nor does a GUID on its own get another value
            for line in (self.IPOIB, 'guid 00:02:c9:03:00:a1:b2:c5 '):
                self.assertEqual(
                    parser.parse_line(line)[0],
                    line.replace('00:02:c9:03:00:a1:b2:c5', fake))
        finally:
            _thaw(parser.mapping)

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
        cleaner, _ = self._clean_root(workdir, root)
        for dirname, _, files in os.walk(root):
            for name in files:
                with open(join(dirname, name), encoding='utf-8') as f:
                    content = f.read().lower().replace(':', '')
                for guid in ('0002c90300a1b2c4', '0002c90300a1b2c5',
                             '0202c90300a1b2c5', '202c903a1b2c5'):
                    self.assertNotIn(guid, content, name)
        self.assertEqual(self._misses(cleaner), [{}])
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
        parser.mapping.run_pass.freeze()
        parser.prepare_lookups()
        self.assertEqual(list(parser.mapping.dataset), ['52_54_00_12_34_56'])
        for line in lines:
            self.assertEqual(parser.parse_line(line)[0], line)
        self.assertNotIn('12_34_56', parser.parse_line(host)[0])
        _thaw(parser.mapping)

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
        cleaner, maps = self._clean_root(workdir, root)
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
        # one of no host it knows has a value of its own, a group too
        self.assertNotIn('0d:ad:e0', lines[2])
        self.assertEqual(lines[4], '    inet6 ff02::1:ffff:ffff')
        self.assertEqual(self._misses(cleaner), [{}])
        cleaner.finalize()

    @staticmethod
    def _group_of(address):
        return str(ipaddress.IPv6Address(
            int(ipaddress.IPv6Address('ff02::1:ff00:0'))
            | int(ipaddress.IPv6Address(address)) & 0xffffff))

    def test_the_group_of_several_hosts_follows_the_lowest(self):
        written = SoSIPv6Map()
        with written.run_pass.values_as_real(True):
            written.get('2001:db8:77:2::5')
            written.get('2001:db8:77:1::9')
            lowest = written.get('2001:db8:77:1::5')
        # as the map loaded from the file holds its hosts, in another order
        for groups in (written, SoSIPv6Map(config=written.export_section())):
            with groups.run_pass.values_as_real(True):
                self.assertEqual(groups.get('ff02::1:ff00:5'),
                                 self._group_of(lowest))

    def test_a_group_of_no_known_host_is_a_group_in_the_file(self):
        groups = SoSIPv6Map()
        with groups.run_pass.values_as_real(True):
            host = groups.get('2001:db8:77:1::10')
            other = groups.get('2001:db8:77:1::11')
            # the groups of link-local addresses, which it leaves alone
            first = groups.get('ff02::1:ff77:aa01')
            second = groups.get('ff02:0:0:0:0:1:ff77:aa02')
            self.assertEqual(groups.get('FF02:0:0:0:0:1:FF77:AA01'), first)
            self.assertEqual(groups.known('ff02::1:ff77:aa02'), second)
            hosts = groups.get('ff02::1:ff00:10')
        # from a counter that counts down, as hosts count up
        self.assertEqual((first, second),
                         ('ff02::1:ffff:ffff', 'ff02::1:ffff:fffe'))
        self.assertEqual(hosts, self._group_of(host))
        self.assertEqual([str(net) for net in groups.networks],
                         ['2001:db8:77:1::/64'])
        section = groups.export_section()
        for group, value in (('ff02::1:ff77:aa01', first),
                             ('ff02::1:ff77:aa02', second),
                             ('ff02::1:ff00:10', hosts)):
            self.assertEqual(section['entries'][group], value)
        loaded = SoSIPv6Map(config=section)
        self.assertFalse(loaded.section_discarded, loaded.section_error)
        for real, fake in (('ff02::1:ff77:aa01', '534f::1'),
                           ('2001:db8:77:1::12', 'ff02::1:ff00:9')):
            odd = SoSIPv6Map(config={'version': 1, 'entries': {real: fake}})
            self.assertTrue(odd.section_discarded, (real, fake))
        with loaded.run_pass.values_as_real(True):
            self.assertEqual(loaded.get('ff02::1:ff77:aa01'), first)
            self.assertEqual(loaded.get('ff02::1:ff77:aa03'),
                             'ff02::1:ffff:fffd')
        # a report cleaned before holds the values, and the group of a
        # fake host it was not seen with
        with loaded.run_pass.values_as_real(False):
            for value in (first, hosts, self._group_of(other)):
                self.assertTrue(loaded.taken_as_fake(value), value)
            self.assertFalse(loaded.taken_as_fake('ff02::1:ff00:77'))
        with loaded.run_pass.values_as_real(True):
            self.assertFalse(loaded.taken_as_fake(self._group_of(other)))
        # a spelling seen later keeps its group's value, though a real
        # group of that text has turned up since
        with groups.run_pass.values_as_real(True):
            self.assertNotEqual(groups.get(hosts), hosts)
            self.assertEqual(groups.get('ff02:0:0:0:0:1:ff00:10'), hosts)
        self.assertEqual(groups.unallocated, {})
        # never the group itself, however it is spelled
        last = SoSIPv6Map()
        self.assertEqual(last.get('FF02:0:0:0:0:1:FFFF:FFFF'),
                         'ff02::1:ffff:fffe')
        # and none once the counter has given every group
        last._group_cursor = -1
        self.assertEqual(last.get('ff02::1:ff77:aa09'), 'ff02::1:ff77:aa09')
        self.assertIn('ff02::1:ff77:aa09', last.unallocated)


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
        parser.mapping.run_pass.values_real = False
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
        cleaner, _ = self._clean_root(workdir, root)
        content = _content(join(root, 'proc/988/net/if_inet6'))
        for real in ('fd12000000000001', '505400fffe123456'):
            self.assertNotIn(real, content)
        with open(join(root, 'proc/988/net/ipv6_route'),
                  encoding='utf-8') as f:
            self.assertNotIn('fd12', f.read())
        self.assertEqual(self._misses(cleaner), [{}])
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
        _frozen(self, self.parser)
        self.parser.mapping.run_pass.miss_context = 'var/log/messages'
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
