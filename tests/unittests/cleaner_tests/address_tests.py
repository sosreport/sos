# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import time
import unittest

from sos.cleaner.parsers.mac_parser import SoSMacParser


class RunawayLineTests(unittest.TestCase):
    """Lines that patterns tried on every line of a report once took far
    too long to read"""

    def test_they_are_read_in_linear_time(self):
        macs = SoSMacParser(config={})
        macs.mapping.get(MacLongRunTests.MAC)
        macs.generate_item_regexes()
        octets = 'x ' + ':'.join(['6b'] * 20000) + ':6 end'
        for read, line, expected in (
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
