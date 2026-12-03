# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ast
import contextlib
import ipaddress
import itertools
import os
import re
import shutil
import struct
import tempfile
import time
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.engine import CLEANED_LINE_MAX, FileEngine
from sos.cleaner.engine.audit import hex_fields, rewrite_hex_fields
from sos.cleaner.codecs.ipv6 import compact_form, socket_form
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.mac_parser import SoSMacParser
from sos.cleaner.codecs.mac import unpadded, with_eui64
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.finders import Finder, finder_classes, finders_for
from sos.cleaner.finders.octal_client_ids import quoted
from sos.cleaner.engine.scan import SCAN, FileAction, ScanResult
from sos.cleaner.preppers.mac import MacPrepper
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _clean_in_place,
                                                         _content, _frozen,
                                                         _in_place_cleaner,
                                                         _pass_two,
                                                         _stub_report,
                                                         _workdir)


class CleanedLineTests(_ArchiveFixture, unittest.TestCase):
    """Pass two gives a line it read before under the same setup of the
    parsers what it made of the line then, which is what cleaning it again
    gives: in each file, with the counts and the misses."""

    # cleaned in this order: where the IP map is only looked up, where the
    # finder of the forms ps cuts user names to runs, and twice where it
    # does not
    FILES = ('etc/hosts.allow', 'sos_commands/process/ps_auxwww',
             'var/log/messages', 'var/log/secure')
    LINES = ['crashov+  812  sshd: crashoverride\n',
             'peer 10.20.30.40 up\n',
             # a miss where misses are counted
             'peer 10.99.99.99 up\n',
             '\n',
             'crashov+  812  sshd: crashoverride\n',
             # too long to be remembered
             f"{'x' * 5000} 10.20.30.40\n"]

    def _clean(self, **limits):
        """Each file's content, the counts given the archive, the misses by
        map and the lines cleaned, with the engine's ``limits``"""
        root = _workdir(self)
        for rel_name in self.FILES:
            path = join(root, rel_name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as dest:
                dest.writelines(self.LINES)
        archive = mock.Mock(extracted_path=root)
        # the names here are short enough to keep as they are
        archive.fit_name_max.side_effect = lambda name: name
        engine = FileEngine(archive, False, 'obfuscate')
        users = SoSUsernameParser(config={})
        users.mapping.add('crashoverride')
        addresses = SoSIPParser(config={})
        addresses.mapping.get('10.20.30.40')
        engine.parsers = [addresses, users]
        engine.file_actions = {
            rel_name: FileAction(SCAN, ('ip_map', 'username_map'), ())
            for rel_name in self.FILES}
        engine.file_actions['etc/hosts.allow'] = FileAction(
            SCAN, ('username_map',), ('ip_map',))
        for parser in engine.parsers:
            parser.generate_item_regexes()
            parser.remember()
        engine.run_pass.freeze()
        cleaned = []
        clean_line = FileEngine.obfuscate_line

        def noted(self, line, parsers=None):
            cleaned.append(line)
            return clean_line(self, line, parsers)

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                FileEngine, 'obfuscate_line', noted))
            for name, limit in limits.items():
                stack.enter_context(mock.patch(
                    f"sos.cleaner.engine.{name}", limit))
            try:
                for rel_name in self.FILES:
                    engine.obfuscate_arc_file(join(root, rel_name))
            finally:
                thawed = engine.run_pass.thaw()
                misses = {parser.map_file_key: thawed.get(parser.mapping, {})
                          for parser in engine.parsers}
        self.assertEqual(engine.failed_files, [])
        contents = {}
        for rel_name in self.FILES:
            contents[rel_name] = _content(join(root, rel_name))
        return (contents, archive.update_sub_count.call_args_list, misses,
                cleaned, users.mapping.get('crashoverride'),
                engine.run_pass.missed_in,
                sum(map(len, engine._photographic.values())))

    def test_a_line_read_again_is_given_what_cleaning_it_gives(self):
        each = self._clean(CLEANED_LINE_MAX=-1)
        self.assertEqual(len(each[3]), len(self.FILES) * len(self.LINES))
        contents, _, misses, _, crash, *_ = each
        for rel_name, content in contents.items():
            # the forms ps cuts names to are names in its output alone
            self.assertEqual(content.startswith('crashov+ '),
                             rel_name != 'sos_commands/process/ps_auxwww')
            self.assertIn(crash, content)
            self.assertNotIn('10.20.30.40', content)
        # first where misses are counted
        self.assertEqual(misses, {
            'ip_map': {'10.99.99.99': 'sos_commands/process/ps_auxwww'},
            'username_map': {}})
        for limits in ({}, {'CLEANED_LINES': 2}, {'CLEANED_TEXT': 100}):
            with self.subTest(limits=limits):
                remembered = self._clean(**limits)
                self.assertEqual(remembered[:3], each[:3])
                # some are read again, and a miss is named in each file
                self.assertLess(len(remembered[3]), len(each[3]))
                self.assertEqual(remembered[5], set(self.FILES[1:]))
                # and no more are held than may be
                self.assertLessEqual(remembered[6],
                                     limits.get('CLEANED_LINES', 1 << 14))

    def test_every_parser_cleans_a_report_alike_without_it(self):
        # which holds only while no parser keeps state of the file it
        # cleans outside cleaning_setup(), see the parsers' guide: each
        # line is in a file of every finder, and in one that a parser only
        # looks up in
        rows = [row for rows in FinderTests.LINES.values() for row in rows]
        content = ''.join(f"{line}\n" for line in [
            *(line for _, line in rows), *self.LINES, AuditHexTests.RECORDS[1],
            'zerocool pts/0        crash-override.e Tue Nov 24 10:00',
            'gibson: ffff 10.20.30.42 10.20.30.40'])
        names = {name for name, _ in rows}.union(
            self.FILES, ('installed-rpms', 'sos_commands/login/who'))
        trees = []
        for limit in (-1, CLEANED_LINE_MAX):
            workdir, root = self._fixture({
                'etc/hosts': '10.9.9.9 crash-override.example.com\n',
                **{name: f"{number}\n{content * 2}"
                   for number, name in enumerate(sorted(names))}})
            cleaner, _ = _in_place_cleaner(
                self, join(workdir, 'run'), start=False, jobs=1, quiet=True,
                usernames=['crashoverride'], keywords=['gibson'],
                domains=['example.com'])
            cleaner.set_target_path(root)
            with mock.patch('sos.cleaner.engine.CLEANED_LINE_MAX', limit), \
                    self.assertLogs('sos_ui', level='INFO'):
                cleaner.execute()
            cleaner.finalize()
            trees.append({os.path.relpath(path, workdir): state[1]
                          for path, state in self._snapshot(root).items()
                          if state[0] == 'file'})
        self.assertEqual(sorted(trees[0]), sorted(trees[1]))
        for name, cleaned in trees[0].items():
            self.assertEqual(trees[1][name], cleaned, name)
            self.assertNotIn(b'crashoverride', cleaned, name)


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

    class DashedIPv4Parser(SoSIPParser):

        def finders(self):
            with mock.patch('sos.cleaner.finders.finder_classes',
                            return_value=(DashedIPv4,)):
                return finders_for(self.map_file_key, self.mapping)

    class Stand(Finder):
        """The item the test names, wherever 'STAND' is written"""

        item = None

        def find(self, line):
            return [(match.start(), match.end(), self.item)
                    for match in re.finditer(r'\bSTAND\b', line)]

    def test_every_parser_runs_its_finders_in_both_passes(self):
        line = 'x STAND y'
        for cls, item in ((SoSIPParser, '10.77.13.5'),
                          (SoSIPv6Parser, 'fd12:ab::7'),
                          (SoSMacParser, '52:54:00:12:34:56'),
                          (SoSHostnameParser, 'cereal.example.com'),
                          (SoSKeywordParser, 'blade'),
                          (SoSUsernameParser, 'razor')):
            emmanuel = type('Emmanuel', (self.Stand,),
                            {'map_file_key': cls.map_file_key, 'item': item})
            with mock.patch('sos.cleaner.finders.finder_classes',
                            return_value=finder_classes() + (emmanuel,)):
                parser = cls(config={})
            if cls is SoSHostnameParser:
                # pass one takes a name only in a domain the map holds
                parser.mapping.add('example.com')
            with self.subTest(parser=parser.name):
                self.assertEqual(parser.scan_line(line), [(item, 2)])
                value = parser.mapping.get(item)
                self.assertNotEqual(value, item)
                with _pass_two(self, parser):
                    cleaned = parser.parse_line(line)
                self.assertEqual(cleaned, (f"x {value} y", 1))

    def test_an_nfs_clients_servers_are_replaced_in_hex(self):
        rows = (
            ('servers', 'v4 0a4d0d1e  801   1 10.77.13.30'),
            ('servers', 'v4 20010db8007700130000000000000030  801   1 x'),
            ('volumes', 'v4 0a4d0d1f  801 0:52  d4e8fa38a1b2c3d4:0  no'),
            ('volumes', 'v3 20010db8007700130000000000000031  801 0:53  '
                        'd4e8fa38a1b2c3d5:0  no'))
        for cls, server in ((SoSIPParser, '10.77.13.31'),
                            (SoSIPv6Parser, '2001:db8:77:13::31')):
            parser = cls(config={})
            with self.subTest(parser=parser.name):
                for name, line in rows:
                    with parser.in_file(f"proc/fs/nfsfs/{name}"):
                        for item, _ in parser.scan_line(line):
                            parser.mapping.get(item)
                # the server of a share mounted by its name is given a
                # value from the hex alone
                self.assertIn(server, parser.mapping.dataset)
                with _pass_two(self, parser):
                    for name, line in rows:
                        with parser.in_file(f"proc/fs/nfsfs/{name}"):
                            cleaned = parser.parse_line(line)[0]
                        digits = line.split()[1]
                        if len(digits) == (8 if cls is SoSIPParser else 32):
                            self.assertNotIn(digits, cleaned)
                        # elsewhere such a row is no NFS client's
                        with parser.in_file('var/log/messages'):
                            self.assertIn(digits, parser.parse_line(line)[0])
        parser = SoSIPParser(config={})
        with parser.in_file('proc/fs/nfsfs/servers'):
            line = rows[0][1]
            for item, _ in parser.scan_line(line):
                parser.mapping.get(item)
            fake = parser.mapping.dataset['10.77.13.30']
            self.assertEqual(parser.parse_line(line)[0],
                             f"v4 {bytes(map(int, fake.split('.'))).hex()}"
                             f"  801   1 {fake}")

    LOG = 'var/log/messages'
    # a file each finder runs in, and a line it finds an item in; one
    # that only looks up replaces an item another line gives a value
    LINES = {
        SoSIPParser: [
            (LOG, 'Reference ID    : 0A141E28 (time.example.net)'),
            (LOG, 'query: 41.30.20.10.in-addr.arpa IN PTR'),
            ('proc/fs/nfsfs/volumes', 'v4 0a141e2d  801 0:52  1:0  no'),
            ('sos_commands/ntp/ntpq_-pn',
             '-10.20.30.42    .GPS.   1 u   33   64  377    0.211'),
            ('var/log/audit/audit.log',
             'saddr=020000160A141E2B0000000000000000'),
            (LOG, 'inet6 fe80::5efe:a14:1e28/64 scope link'),
            ('sos_commands/tc/tc_-s_filter_show_dev_eth0',
             '  match 0a141e2e/ffffffff at 16'),
            (LOG, r'if $fromhost-ip regex "^10\.20\.30\.40$" then stop'),
            (LOG, 'GID[  3]: 0000:0000:0000:0000:0000:ffff:0a14:1e2d, RoCE'),
            (LOG, 'route 86.59.0.0/16 via 86.59.1.1'),
            (LOG, '   2: 281E140A:0016 00000000:0000 01 00000000:00000000'),
            (LOG, 'reg1=0x0a141e28 actions=output:1'),
            (LOG, '  match 0a141e28/ff00ffff at 16'),
            (LOG, 'zone "59.86.in-addr.arpa" IN {'),
            (LOG, 'allow-query { 86.59/16; }')],
        SoSIPv6Parser: [
            (LOG, 'tcp6 0 0 fd12:3456:789a::5:22 fd12:3456:789a::6:4022'),
            (LOG, 'nat64 peer 2a02:1234:5678:9abc::10.20.30.50 end'),
            (LOG, '20010db8000000000000000000000009 01 40 00 80 eth0'),
            ('proc/fs/nfsfs/servers',
             'v4 fd123456789a000000000000000000aa  801   1 x'),
            (LOG, 'zone "c.b.a.9.8.7.6.5.4.3.2.1.2.1.d.f.ip6.arpa" IN {'),
            (LOG, 'from /fd12:3456:789a:0:0:0:0:7:51234'),
            ('sos_commands/ntp/ntpq_-pn',
             'xfd12:3456:789a::8  .GPS.   1 u   33   64  377'),
            ('sos_commands/ntp/ntpq_-pn',
             '*fd12:3456:789a: .GPS.   1 u   33   64  377'),
            ('var/log/audit/audit.log',
             'saddr=0A00001600000000FD123456789A00000000'
             '00000000000900000000'),
            ('var/log/haproxy.log', 'local=fd12:3456:789a::5:8443 x'),
            (LOG, 'Accepted from 2a02:8108:1c0:6e00::17 port 22'),
            ('sos_commands/login/last',
             'zerocool pts/1        2a02:8108:1c0:6e Tue Nov 19 10:00'),
            (LOG, '   0: FD123456789A00000000000000000005:0016 '
                  '00000000000000000000000000000000:0000 0A'),
            (LOG, 'xxreg0=0xfd123456789a00000000000000000005 actions=1')],
        SoSMacParser: [
            (LOG, 'inet6 fe80::5054:ff:fe12:3456/64 scope link'),
            (LOG, 'link/ether 00:16:3e:11:22:33 brd ff:ff:ff:ff:ff:ff'),
            (LOG, 'dev enx525400123457 up'),
            (LOG, 'client-id 1:52:54:0:12:34:58;'),
            (LOG, 'Port GUID: 0x0002c903000a1b2c'),
            ('sos_commands/networking/ip_-d_link',
             'bridge_id 8000.52:54:0:12:34:59 root_port 0'),
            ('var/lib/dhcp/dhclient6.leases',
             'option dhcp6.client-id 0:3:0:1:52:54:0:12:34:5a;'),
            ('var/lib/dhcpd/dhcpd.leases', r'uid "\001RT\000\0224X";'),
            (LOG, 'XMT: | X-- IA_NA 00:12:34:56'),
            ('sos_commands/networking/ip_-s_macsec_show',
             '    TXSC: 5254001234560001 on SA 0'),
            (LOG, 'mac 525400123456 up'),
            (LOG, '   0: FE80000000000000505400FFFE123456:0016 '
                  '00000000000000000000000000000000:0000 0A'),
            (LOG, 'actions=load:0x163e112233->NXM_OF_ETH_DST[]'),
            (LOG, 'fdb add:52:54:00:12:34:56 dev veth0')],
    }

    def test_each_finder_of_a_parser_is_scanned_where_it_is_replaced(self):
        for cls, cls_lines in self.LINES.items():
            parser = cls(config={})
            with self.subTest(parser=parser.name):
                # each finder that gives values finds an item in one of
                # the lines, and each that gives none replaces one
                giving = [finder for finder in parser.finders()
                          if finder.gives_values]
                for finder in giving:
                    self.assertTrue(any(finder.find(line)
                                        for _, line in cls_lines), finder)
                for rel_name, line in cls_lines:
                    with parser.in_file(rel_name):
                        for item, _ in parser.scan_line(line):
                            parser.mapping.get(item)
                with _pass_two(self, parser):
                    for finder in parser.finders():
                        if finder not in giving:
                            self.assertTrue(any(
                                finder.resolve(line, lambda *_: False)
                                for _, line in cls_lines), finder)
                    for rel_name, line in cls_lines:
                        with parser.in_file(rel_name):
                            cleaned = parser.parse_line(line)[0]
                        self.assertNotEqual(cleaned, line)
                        # each value is written in the form of its item
                        for finder in giving:
                            if not finder.runs_in(rel_name):
                                continue
                            found = {item[0] for item in finder.find(line)}
                            if found:
                                self.assertTrue(found & {
                                    item[0] for item in finder.find(cleaned)},
                                    (finder, line, cleaned))

    def test_every_finder_is_run_by_its_parser_and_none_tie(self):
        # every finder is a parser's, which runs it, and no two of a map tie
        run = {cls: set() for cls in finder_classes()}
        for parser in (SoSIPParser, SoSIPv6Parser, SoSMacParser,
                       SoSHostnameParser, SoSUsernameParser,
                       SoSKeywordParser):
            for finder in parser(config={}).finders():
                run[type(finder)].add(parser.map_file_key)
                self.assertIn(finder.stage, parser.finder_stages | {None})
        for cls, maps in run.items():
            self.assertEqual(maps, {cls.map_file_key}, cls)
            # each finds its items, or, giving no values, resolves them
            self.assertTrue(cls.find is not Finder.find or
                            not cls.gives_values and
                            cls.resolve is not Finder.resolve, cls)
        ranks = {}
        for cls in finder_classes():
            ranks.setdefault((cls.map_file_key, cls.priority),
                             []).append(cls.__name__)
        self.assertEqual({rank: names for rank, names in ranks.items()
                          if len(names) > 1}, {})

    def test_a_finder_of_a_stage_its_parser_does_not_run_stops_it(self):
        # of stage 'pattern', one with no pattern() to call
        for stage, cls, pattern in (
                ('held_word', SoSHostnameParser, None),
                ('pattern', SoSHostnameParser, None),
                ('pattern', SoSHostnameParser, re.compile('x')),
                ('known_forms', SoSIPParser, None)):
            razor = type('Razor', (self.Stand,), {
                'map_file_key': cls.map_file_key, 'gives_values': False,
                'stage': stage, 'pattern': pattern})
            with self.subTest(stage=stage, parser=cls.__name__,
                              pattern=pattern), \
                    mock.patch('sos.cleaner.finders.finder_classes',
                               return_value=finder_classes() + (razor,)):
                with self.assertRaisesRegex(TypeError, 'Razor of SoS'):
                    cls(config={})

    def test_a_twin_looks_up_elsewhere_what_the_files_give_values(self):
        parser = self.DashedIPv4Parser(config={})
        cyberdelia = parser.finders()
        self.assertEqual([finder.twin for finder in cyberdelia],
                         [False, True])
        tags, log = 'sos_commands/tags/list', 'var/log/messages'
        found = {}
        for rel_name, line in ((tags, 'v4=10-20-30-5 up'),
                               (log, 'v4=10-20-30-5 v4=10-99-0-7')):
            with parser.in_file(rel_name):
                found[rel_name] = parser.scan_line(line)
        # only its own files give values, in pass one
        self.assertEqual(found, {tags: [('10.20.30.5', 3)], log: []})
        value = parser.mapping.get('10.20.30.5')
        with _pass_two(self, parser):
            with parser.in_file(tags):
                self.assertEqual(
                    parser.parse_line('v4=10-20-30-5 up'),
                    (f"v4={value.replace('.', '-')} up", 1))
            # elsewhere the twin replaces what the map holds, and leaves
            # the rest as written, with no miss
            with parser.in_file(log):
                self.assertEqual(
                    parser.parse_line('v4=10-20-30-5 v4=10-99-0-7'),
                    (f"v4={value.replace('.', '-')} v4=10-99-0-7", 1))
            self.assertEqual(
                parser.parse_string_for_keys('host-v4=10-20-30-5'),
                f"host-v4={value.replace('.', '-')}")

    def test_pass_one_runs_the_finders_of_the_file_pass_two_cleans(self):
        parser = self.DashedIPv4Parser(config={})
        for cleaned_as, items in (
                (None, {}),
                ('sos_commands/tags/x.crt.text',
                 {'ip_map': {'10.20.30.5': ('etc/pki/x.crt', 1, 3)}})):
            result = ScanResult()
            engine = FileEngine(mock.Mock(), False, 'obfuscate')
            engine.parsers = [parser]
            engine._scan_lines(['v4=10-20-30-5'], [parser],
                               'etc/pki/x.crt', result, cleaned_as)
            self.assertEqual(result.items, items)
        # and runs those of a name again after the file
        self.assertEqual(parser._running.giving, ())


class FinderFormTests(_ArchiveFixture, unittest.TestCase):
    """Forms of items only a finder reads: given values where the finder
    is for, by pass one and pass two alike, and looked up elsewhere"""

    @staticmethod
    def _in(parser, rel_name, line):
        """What pass one finds in ``line`` of the file ``rel_name``, and
        what pass two writes in its place."""
        with parser.in_file(rel_name):
            return parser.scan_line(line), parser.parse_line(line)[0]

    def test_a_bridge_id_gives_its_mac_written_unpadded_a_value(self):
        parser = SoSMacParser(config={})
        ip_d = 'sos_commands/networking/ip_-d_address'
        line = ('    bridge forward_delay 1500 bridge_id 8000.c:c4:7a:9e:31:62'
                ' designated_root 8000.52:54:0:aa:1:2 root_port 0')
        found, written = self._in(parser, ip_d, line)
        self.assertEqual(found, [('0c:c4:7a:9e:31:62', line.index('c:c4')),
                                 ('52:54:00:aa:01:02', line.index('52:54'))])
        nic = parser.mapping.get('0c:c4:7a:9e:31:62')
        root = parser.mapping.get('52:54:00:aa:01:02')
        self.assertEqual(written, line.replace(
            'c:c4:7a:9e:31:62', unpadded(nic)).replace(
            '52:54:0:aa:1:2', unpadded(root)))
        # the same value as where it is written padded
        self.assertEqual(
            self._in(parser, ip_d, 'link/ether 0c:c4:7a:9e:31:62 brd')[1],
            f'link/ether {nic} brd')
        # in a namespace's output, and in iproute2's JSON
        for rel_name, form in (
                ('sos_commands/networking/namespaces/ns1/'
                 'ip_netns_exec_ns1_ip_-d_address_show',
                 'designated_bridge 8000.c:c4:7a:9e:31:62 '),
                ('sos_commands/networking/ip_-s_-d_link',
                 '"bridge_id":"8000.c:c4:7a:9e:31:62",')):
            with self.subTest(rel_name=rel_name):
                self.assertEqual(self._in(parser, rel_name, form)[1],
                                 form.replace('c:c4:7a:9e:31:62',
                                              unpadded(nic)))
        # padded, it is the pattern's alone
        padded = 'bridge_id 8000.52:54:00:aa:01:03 x'
        self.assertEqual(self._in(parser, ip_d, padded)[0],
                         [('52:54:00:aa:01:03', 15)])
        # elsewhere a known one is replaced and none is given a value
        journal = 'kernel: br0: bridge_id 8000.c:c4:7a:9e:31:62 up'
        self.assertEqual(self._in(parser, 'var/log/messages', journal),
                         ([], journal.replace('c:c4:7a:9e:31:62',
                                              unpadded(nic))))
        other = 'kernel: br1: bridge_id 8000.2:0:0:0:0:9 up'
        self.assertEqual(self._in(parser, 'var/log/messages', other),
                         ([], other))

    def test_the_mac_prepper_gives_bridge_ids_their_values(self):
        files = {'sos_commands/networking/ip_-d_address':
                 '3: br0: <BROADCAST,MULTICAST,UP> mtu 1500\n'
                 '    link/ether 0c:c4:7a:9e:31:62 brd ff:ff:ff:ff:ff:ff\n'
                 '    bridge forward_delay 1500 '
                 'bridge_id 8000.c:c4:7a:9e:31:62 '
                 'designated_root 8000.2:0:0:0:0:9 root_port 1\n'}
        archive = _stub_report(files)
        cleaner = self._cleaner(tempfile.mkdtemp(), start=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(cleaner.tmpdir))
        self.addCleanup(cleaner.finalize)
        cleaner.prep.prepare_archive(archive,
                                     MacPrepper(options=cleaner.opts))
        mac_map = {p.map_file_key: p.mapping
                   for p in cleaner.parsers}['mac_map']
        self.assertIn('0c:c4:7a:9e:31:62', mac_map.dataset)
        self.assertIn('02:00:00:00:00:09', mac_map.dataset)

    def test_a_duid_written_unpadded_gives_its_mac_a_value(self):
        parser = SoSMacParser(config={})
        lease = 'var/lib/dhcp/dhclient6.leases'
        for line, mac in (
                ('option dhcp6.client-id '
                 '0:1:0:1:2a:bb:cc:dd:52:54:0:77:72:2;', '52:54:00:77:72:02'),
                ('  option dhcp6.client-id 0:3:0:1:52:54:0:77:72:3;',
                 '52:54:00:77:72:03'),
                ('send dhcp-client-identifier ff:0:0:0:1:0:3:0:1:'
                 '52:54:0:77:72:4;', '52:54:00:77:72:04')):
            with self.subTest(line=line):
                found, written = self._in(parser, lease, line)
                cut = mac.replace(':0', ':')
                self.assertEqual(found, [(mac, line.index(cut))])
                self.assertEqual(written, line.replace(
                    cut, unpadded(parser.mapping.get(mac))))
        # a run with no layout that holds an address holds none
        for line in ('option dhcp6.client-id 0:2:0:0:ab:1:2:3:4:5;',
                     'key 1:2:3:4:5:6:7:8:9:a:b:c:d:e'):
            with self.subTest(line=line):
                self.assertEqual(self._in(parser, lease, line), ([], line))
        # elsewhere a known one is replaced and none is given a value
        line = 'dhclient: DUID 0:3:0:1:52:54:0:77:72:3 sent'
        self.assertEqual(
            self._in(parser, 'var/log/messages', line),
            ([], line.replace('52:54:0:77:72:3', unpadded(
                parser.mapping.get('52:54:00:77:72:03')))))
        line = 'dhclient: DUID 0:3:0:1:52:54:0:77:72:9 sent'
        self.assertEqual(self._in(parser, 'var/log/messages', line),
                         ([], line))

    def test_an_iaid_made_of_a_known_mac_is_written_from_its_value(self):
        lease = 'var/lib/dhcp/dhclient6.eth0.leases'
        duid = 'option dhcp6.client-id 0:1:0:1:28:bc:9c:a:52:54:0:9a:bc:de;'
        parser = SoSMacParser(config={})
        self._in(parser, lease, duid)
        fake = parser.mapping.get('52:54:00:9a:bc:de')
        iaid = fake[6:]
        with _pass_two(self, parser):
            for rel_name, line, written in (
                    (lease, '  ia-na 00:9a:bc:de {', f"  ia-na {iaid} {{"),
                    ('var/log/messages', 'XMT: | X-- IA_NA 00:9A:BC:DE',
                     f"XMT: | X-- IA_NA {iaid.upper()}"),
                    # in a client identifier written unpadded, as padded
                    (lease, 'send dhcp-client-identifier ff:0:9a:bc:de:0:1:'
                            '0:1:28:bc:9c:a:52:54:0:9a:bc:de;',
                     f"send dhcp-client-identifier ff:{unpadded(iaid)}:0:1:"
                     f"0:1:28:bc:9c:a:{unpadded(fake)};"),
                    # one made of no known address stays
                    (lease, '  ia-na 00:11:22:33 {', '  ia-na 00:11:22:33 {')):
                with self.subTest(line=line), parser.in_file(rel_name):
                    self.assertEqual(parser.parse_line(line)[0], written)
        # one that two known addresses end with is the first's, in order
        jumpin = SoSMacParser(config={})
        self._in(jumpin, lease, duid)
        first = jumpin.mapping.get('02:00:00:9a:bc:de')
        with _pass_two(self, jumpin), jumpin.in_file(lease):
            self.assertEqual(jumpin.parse_line('ia-na 00:9a:bc:de {')[0],
                             f"ia-na {first[6:]} {{")
        # nor is a run of that length that is no client identifier
        line = 'x 1:0:9a:bc:de:0:1:0:1:28:bc:9c:a:52:54:0:9a:bc:de y'
        with _pass_two(self, parser), parser.in_file(lease):
            self.assertEqual(parser.parse_line(line)[0], line)

    @staticmethod
    def _iaid_parser(*macs):
        """A MAC parser whose map holds ``macs``, real to fake, as loaded"""
        return SoSMacParser(config={'mac_map': {'version': 1,
                                                'entries': dict(macs)}})

    def test_the_iaid_of_a_later_lease_is_written_from_its_value(self):
        # 'dhclient -N -N': a later lease of an interface takes the IAID of
        # the address's last four octets with its index added to the last
        parser = self._iaid_parser(('52:54:00:9a:bc:de', '53:4f:53:00:00:10'),
                                   ('52:54:00:9a:bc:fe', '53:4f:53:00:00:fe'))
        lease = 'var/lib/dhcp/dhclient6.eth0.leases'
        with _pass_two(self, parser):
            for line, written in (
                    ('  ia-na 00:9a:bc:df {', '  ia-na 53:00:00:11 {'),
                    ('XMT: | X-- IA_PD 00:9A:BC:ED',
                     'XMT: | X-- IA_PD 53:00:00:1F'),
                    # the index wraps in the last octet, of the IAID and of
                    # the value alike, as dhclient adds it there alone
                    ('  ia-na 00:9a:bc:00 {', '  ia-na 53:00:00:00 {'),
                    ('  ia-na 00:9a:bd:00 {', '  ia-na 00:9a:bd:00 {'),
                    # an index past 15
                    ('  ia-na 00:9a:bc:ee {', '  ia-na 00:9a:bc:ee {')):
                with self.subTest(line=line), parser.in_file(lease):
                    self.assertEqual(parser.parse_line(line)[0], written)
        # one two known addresses may give stays, as does one of two that
        # end alike; one an address's own octets make is its first lease's
        for macs, line, written in (
                ((('52:54:00:9a:bc:de', '53:4f:53:00:00:10'),
                  ('52:54:00:9a:bc:e0', '53:4f:53:00:00:20')),
                 'ia-na 00:9a:bc:e2 {', 'ia-na 00:9a:bc:e2 {'),
                ((('52:54:00:9a:bc:de', '53:4f:53:00:00:10'),
                  ('52:54:00:9a:bc:df', '53:4f:53:00:00:20')),
                 'ia-na 00:9a:bc:df {', 'ia-na 53:00:00:20 {'),
                ((('52:54:00:9a:bc:de', '53:4f:53:00:00:10'),
                  ('02:00:00:9a:bc:de', '53:4f:53:00:00:20')),
                 'ia-na 00:9a:bc:df {', 'ia-na 00:9a:bc:df {')):
            parser = self._iaid_parser(*macs)
            with self.subTest(macs=macs), _pass_two(self, parser), \
                    parser.in_file(lease):
                self.assertEqual(parser.parse_line(line)[0], written)

    def test_an_iaid_libvirt_writes_in_decimal_is_written_from_its_value(self):
        parser = self._iaid_parser(('52:54:00:9a:bc:de', '53:4f:53:00:00:10'),
                                   ('52:56:00:00:00:02', '53:4f:53:00:00:20'))
        first, second = int('53000010', 16), int('53000011', 16)
        status = 'var/lib/libvirt/dnsmasq/virbr0.status'
        with _pass_two(self, parser), parser.in_file(status):
            for line, written in (
                    # 0x009abcde, then a later lease's, a temporary one's
                    ('    "iaid": "10140894",', f'    "iaid": "{first}",'),
                    ('"iaid":"10140895"', f'"iaid":"{second}"'),
                    ('    "iaid": "T10140894",', f'    "iaid": "T{first}",'),
                    # one of no known address, and a number past 32 bits
                    ('    "iaid": "12345",', '    "iaid": "12345",'),
                    ('    "iaid": "99999999999",',
                     '    "iaid": "99999999999",'),
                    # dnsmasq's own leases name no IAID, and a line of
                    # mountinfo is shaped alike: 5 is 2 with 3 added
                    ('1700000000 10140894 fd00::45 guest1 *',
                     '1700000000 10140894 fd00::45 guest1 *'),
                    ('6 5 0:5 / / rw,relatime - devtmpfs devtmpfs rw',
                     '6 5 0:5 / / rw,relatime - devtmpfs devtmpfs rw')):
                with self.subTest(line=line):
                    self.assertEqual(parser.parse_line(line)[0], written)

    def test_a_guid_named_after_an_upper_case_0x_is_replaced(self):
        parser = SoSMacParser(config={})
        ibstat = 'sos_commands/infiniband/ibstat'
        lines = ('Port GUID: 0x0002c90300a1b2c5',
                 'Port GUID: 0X0002C90300A1B2C6')
        for line in lines:
            with parser.in_file(ibstat):
                for item, _ in parser.scan_line(line):
                    parser.mapping.get(item)
        parser.prepare_lookups()
        with _pass_two(self, parser), parser.in_file(ibstat):
            for line in lines:
                with self.subTest(line=line):
                    written = parser.parse_line(line)[0]
                    self.assertEqual(written[:13], line[:13])
                    self.assertEqual(len(written), len(line))
                    self.assertNotIn(line[13:].lower(), written.lower())

    def test_ntpq_peer_rows_give_their_addresses_values(self):
        ip_parser, ipv6_parser = SoSIPParser(config={}), \
            SoSIPv6Parser(config={})
        ntpq = 'sos_commands/ntp/ntpq_-pn'
        rest = '  10.77.80.1   2 u   33   64  377    0.211   -0.104   0.044'
        for parser, first in ((ip_parser, '10.77.80.'),
                              (ipv6_parser, '2001:db8:77:80::')):
            for host, tally in enumerate('-.x+*', start=3):
                peer = f"{first}{host}"
                line = f"{tally}{peer}{rest}"
                with self.subTest(peer=peer, tally=tally):
                    found, written = self._in(parser, ntpq, line)
                    self.assertIn((peer, 1), found)
                    self.assertTrue(written.startswith(
                        f"{tally}{parser.mapping.get(peer)} "))
            # elsewhere a known one is replaced and none is given a value
            peer = f"{first}3"
            line = f"-{peer}{rest}"
            found, written = self._in(parser, 'var/log/messages', line)
            self.assertNotIn((peer, 1), found)
            self.assertTrue(written.startswith(
                f"-{parser.mapping.get(peer)} "))

    def test_an_ntpq_peer_cut_short_is_looked_up(self):
        # without -w, ntpq cuts the remote column to 15 characters
        parser = SoSIPv6Parser(config={})
        ntpq = 'sos_commands/ntp/ntpq_-pn'
        rest = ' .GPS.            1 u   33   64  377    0.123    0.004   0.010'
        server = parser.mapping.get('2001:470:1:258::123')
        net = parser.mapping.get('2610:20:6f15::/48').split('/')[0]
        for cut, value in (('2001:470:1:258:', server),
                           ('2610:20:6f15:15', net),
                           ('2620:fe:7:1:250', None)):
            # a space for the tally of a peer not taken
            for tally in '* ':
                line = f"{tally}{cut}{rest}"
                with self.subTest(cut=cut, tally=tally):
                    found, written = self._in(parser, ntpq, line)
                    self.assertEqual(found, [])
                    self.assertEqual(
                        written, line if value is None else
                        f"{tally}{value[:15].ljust(15)}{rest}")
        # a whole address is given a value, as NtpqPeersIPv6 gives one
        line = f"+2001:db8::1:2:3{rest}"
        self.assertIn(('2001:db8::1:2:3', 1), self._in(parser, ntpq, line)[0])

    def test_an_audit_socket_address_is_given_its_value(self):
        ip_parser, ipv6_parser = SoSIPParser(config={}), \
            SoSIPv6Parser(config={})
        audit = 'var/log/audit/audit.log'
        head = 'type=SOCKADDR msg=audit(1763550000.123:4521): saddr='
        v4 = f"{head}020000160A4D3C630000000000000000"
        mapped = (f"{head}0A0000160000000000000000000000000000FFFF0A4D3C07"
                  f"00000000")
        v6 = (f"{head}0A0000160000000020010DB8007700010000000000000099"
              f"00000000")
        found, written = self._in(ip_parser, audit, v4)
        self.assertEqual(found, [('10.77.60.99', len(head) + 8)])
        fake = ip_parser.mapping.get('10.77.60.99')
        self.assertEqual(written, v4.replace('0A4D3C63', bytes(
            int(octet) for octet in fake.split('.')).hex().upper()))
        found, written = self._in(ip_parser, audit, mapped)
        self.assertEqual(found, [('10.77.60.7', len(head) + 40)])
        # the IPv4 client of an AF_INET6 socket is the IPv4 map's alone
        self.assertEqual(self._in(ipv6_parser, audit, mapped), ([], mapped))
        found, written = self._in(ipv6_parser, audit, v6)
        self.assertEqual(found, [('2001:db8:77:1::99', len(head) + 16)])
        fake = ipv6_parser.mapping.get('2001:db8:77:1::99')
        self.assertEqual(written, v6.replace(
            '20010DB8007700010000000000000099',
            f"{int(ipaddress.IPv6Address(fake)):032X}"))
        # a big-endian host, as s390x, writes the family the other way
        for parser, line, real in (
                (ip_parser, v4.replace('=0200', '=0002'), '0A4D3C63'),
                (ip_parser, mapped.replace('=0A00', '=000A'), '0A4D3C07'),
                (ipv6_parser, v6.replace('=0A00', '=000A'),
                 '20010DB8007700010000000000000099')):
            with self.subTest(line=line):
                written = self._in(parser, audit, line)[1]
                self.assertNotIn(real, written)
                self.assertEqual(len(written), len(line))

    def test_an_ipv6_address_is_parted_from_the_port_after_it(self):
        parser = SoSIPv6Parser(config={})
        log = 'var/log/haproxy.log'
        # five digits are no group
        for line, address in (
                ('haproxy[1234]: 2001:db8:77:1::99:51234 [19/Nov/2026:10:00]',
                 '2001:db8:77:1::99'),
                ('[AF_INET6]2001:db8:77:1::98:61000 TLS: Initial packet',
                 '2001:db8:77:1::98'),
                ('peer fd00::7%eth0:40000 up', 'fd00::7')):
            with self.subTest(line=line):
                found, written = self._in(parser, log, line)
                self.assertEqual(set(found), {(address, line.index(address))})
                self.assertEqual(written, line.replace(
                    address, parser.mapping.get(address)))
        # up to four may be the last group of a longer address, which the
        # map may hold as well: the pattern takes the whole, known or not
        fake = parser.mapping.get('2001:db8:77:1::10')
        for line, whole in (
                ('inet6 2001:db8:77:1::10:1/64 scope global',
                 '2001:db8:77:1::10:1/64'),
                ('local=2001:db8:77:1::10:8443 x', '2001:db8:77:1::10:8443'),
                ('local=2001:db8:77:1::11:8443 x', '2001:db8:77:1::11:8443')):
            with self.subTest(line=line):
                found, written = self._in(parser, log, line)
                self.assertEqual([item for item, _ in found], [whole])
                self.assertEqual(written, line.replace(
                    whole, parser.mapping.get(whole)))
        # nor is a value the finder wrote, and the port after it, taken for
        # an address
        size = len(parser.mapping.dataset)
        line = 'local=2001:db8:77:1::10:51234'
        self.assertEqual(parser.parse_line(line), (f'local={fake}:51234', 1))
        self.assertEqual(len(parser.mapping.dataset), size)

    def test_an_ipv6_address_last_cut_short_is_looked_up(self):
        parser = SoSIPv6Parser(config={})
        last = 'sos_commands/login/last_-F'
        host = parser.mapping.get('2a02:8108:1c0:6e00::17')
        for client in ('2a02:8108:1c0:5e00::17', '2a02:8108:1c0:5e00::18'):
            parser.mapping.get(client)
        net = parser.mapping.dataset['2a02:8108:1c0:5e00::/64'].split('/')[0]
        row = 'zerocool pts/1        {} Tue Nov 19 10:00:01 2026   still in'
        # the start of one address, of two in a network, of none
        for cut, value in (('2a02:8108:1c0:6e', host),
                           ('2a02:8108:1c0:5e', net),
                           ('2a02:8108:1c0:7e', None)):
            line = row.format(cut)
            with self.subTest(cut=cut):
                found, written = self._in(parser, last, line)
                self.assertEqual(found, [])
                self.assertEqual(written, line if value is None else
                                 row.format(value[:16].ljust(16)))
        # or of a network that holds its whole groups, the narrowest, which
        # its text need not start
        wide = parser.mapping.get('2001:db8:77::/48')
        narrow = parser.mapping.get('2001:db8:77:1::/64')
        for cut, value in (('2001:db8:77:1:50', narrow),
                           ('2001:db8:77:2:50', wide),
                           ('2001:db8:78:1:50', None)):
            line = row.format(cut)
            with self.subTest(cut=cut):
                self.assertEqual(self._in(parser, last, line), ([], (
                    line if value is None else
                    row.format(value.split('/')[0][:16].ljust(16)))))
        # or of the network of an interface's address, until the map holds
        # another address that starts so
        parser.mapping.get('2001:db8:77:14:5054:ff:fe12:3456/64')
        line = row.format('2001:db8:77:14:5')
        for give, item in ((parser.mapping.known, '2001:db8:77:14::/64'),
                           (parser.mapping.get,
                            '2001:db8:77:14:5054:ff:fe99:2')):
            with self.subTest(item=item):
                value = give(item).split('/')[0]
                self.assertEqual(self._in(parser, last, line)[1],
                                 row.format(value[:16].ljust(16)))
        # nor in a last that writes the whole address, nor elsewhere
        for rel_name in ('sos_commands/login/last_-F_-w', 'var/log/secure'):
            line = row.format('2a02:8108:1c0:5e')
            with self.subTest(rel_name=rel_name):
                self.assertEqual(self._in(parser, rel_name, line)[1], line)

    def test_a_cut_ipv6_address_is_no_interfaces_value(self):
        rows = (('sos_commands/login/last',
                 'root     pts/0        {} Tue Aug  3 17:47   still in'),
                ('sos_commands/ntp/ntpq_-pn',
                 '*{} 10.77.13.124     2 u   35   64  377    0.123'))
        # as ip addr writes a host's addresses, each with the prefix length
        # of its network, and ip route the network; the host's one address;
        # and a DHCPv6 /128 beside the /64 route of the router's
        # advertisements
        for items, reload in itertools.product((
                ('2001:db8:77:13::21/64', '2001:db8:77:13::22/64',
                 '2001:db8:77:13::/64'),
                ('2001:db8:77:13::22/64',),
                ('2001:db8:77:13::/64', '2001:db8:77:13::22/128')),
                (False, True)):
            parser = SoSIPv6Parser(config={})
            hosts = [parser.mapping.get(item).split('/')[0] for item in items
                     if not item.startswith('2001:db8:77:13::/')]
            if reload:
                # which gives a host's address on its own too, and the
                # next run's ip addr its address with its prefix
                parser = SoSIPv6Parser(config={
                    'ipv6_map': parser.mapping.export_section()})
            for item in items:
                parser.mapping.get(item)
            net = parser.mapping.known('2001:db8:77:13::/64').split('/')[0]
            for rel_name, row in rows:
                cut = '2001:db8:77:13::' if 'last' in rel_name else \
                    '2001:db8:77:13:'
                with self.subTest(items=items, reload=reload,
                                  rel_name=rel_name):
                    self.assertEqual(
                        self._in(parser, rel_name, row.format(cut))[1],
                        row.format(net[:len(cut)].ljust(len(cut))))
                    for host in hosts:
                        self.assertNotEqual(net[:15], host[:15])
        # nor the network of such a key alone
        parser = SoSIPv6Parser(config={})
        for item in ('2001:db8:88:13::21/64', '2001:db8:88:13::22/64'):
            parser.mapping.get(item)
        line = rows[0][1].format('2001:db8:88:13::')
        written = self._in(parser, rows[0][0], line)[1]
        self.assertNotIn(parser.mapping.known('2001:db8:88:13::21')
                         or '-', written)
        self.assertNotIn(parser.mapping.known('2001:db8:88:13::22')
                         or '-', written)

    def test_a_whole_name_last_wrote_is_not_completed(self):
        parser = SoSHostnameParser(config={})
        for domain in ('ellingson.de', 'dev.ellingson.de'):
            parser.mapping.add_domain(domain)
        parser.generate_item_regexes()
        last = 'sos_commands/login/last'
        row = 'plague   pts/0        {} Tue Nov 19 10:00 - 11:00  (01:00)'
        # 16 characters, whose last label alone starts dev.ellingson.de
        line = row.format('db1.ellingson.de')
        found, written = self._in(parser, last, line)
        self.assertEqual(found, [('db1.ellingson.de', 22)])
        self.assertEqual(written, row.format(
            parser.mapping.get('db1.ellingson.de')))
        self.assertNotIn('db1.ellingson.dev.ellingson.de',
                         parser.mapping.dataset)
        line = row.format('cereal.ellingson')
        self.assertEqual(self._in(parser, last, line)[0],
                         [('cereal.ellingson.de', 22)])

    def test_a_cut_name_that_starts_two_domains_is_one_in_either(self):
        parser = SoSHostnameParser(config={})
        for domain in ('ellingson.net', 'ellingson.com'):
            parser.mapping.add_domain(domain)
        known = parser.mapping.get('plague.ellingson.net')
        parser.generate_item_regexes()
        last = 'sos_commands/login/last'
        row = 'razor    pts/0        {} Tue Nov 19 10:00 - 11:00  (01:00)'
        # the one the map knows, else the first in order
        for cut, name, found in (
                ('plague.ellingson', 'plague.ellingson.net', []),
                ('cereal.ellingson', 'cereal.ellingson.com',
                 [('cereal.ellingson.com', 22)])):
            with self.subTest(cut=cut):
                self.assertEqual(self._in(parser, last, row.format(cut)),
                                 (found, row.format(
                                     parser.mapping.get(name)[:16])))
        self.assertEqual(parser.mapping.get('plague.ellingson.net'), known)
        # nor is a kernel's version, cut after a dot, with one domain
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.com')
        parser.generate_item_regexes()
        line = row.format('5.14.0-284.11.1.')
        self.assertEqual(self._in(parser, last, line), ([], line))

    def test_a_kernel_release_in_last_is_no_host_name(self):
        parser = SoSHostnameParser(config={})
        for domain in ('ellingson.com', 'xenon-labs.com'):
            parser.mapping.add_domain(domain)
        parser.generate_item_regexes()
        size = len(parser.mapping.dataset)
        # its host column, as the rows of the system itself write it
        for row in ('reboot   system boot  {} Mon Jan  1 10:00   still '
                    'running',
                    'shutdown system down  {} Mon Jan  1 09:59 - 10:00  '
                    '(00:00)',
                    'runlevel (to lvl 3)   {} Mon Jan  1 10:00 - 10:01  '
                    '(00:01)'):
            for release in ('4.18.0-372.9.1.e', '4.18.0-305.el8.x'):
                line = row.format(release)
                with self.subTest(line=line):
                    self.assertEqual(self._in(
                        parser, 'sos_commands/login/last_-F', line),
                        ([], line))
        self.assertEqual(len(parser.mapping.dataset), size)
        # but a user's row is read, whatever is cut
        line = ('dade     pts/0        cereal.ellingson Mon Jan  1 10:00   '
                'still logged in')
        self.assertEqual(self._in(parser, 'sos_commands/login/last', line)[0],
                         [('cereal.ellingson.com', 22)])

    def test_an_ntpq_peer_name_cut_short_is_one_in_its_domain(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.com')
        parser.generate_item_regexes()
        ntpq = 'sos_commands/ntp/ntpq_-p'
        rest = ' 10.0.0.1         2 u   33   64  377    0.123    0.010   0.002'
        for tally, cut in (('*', 'cereal.ellingso'), (' ', 'cereal.ellingso'),
                           ('-', 'razor.ellingson')):
            line = f"{tally}{cut}{rest}"
            with self.subTest(tally=tally, cut=cut):
                written = self._in(parser, ntpq, line)[1]
                name = f"{cut.split('.', maxsplit=1)[0]}.ellingson.com"
                self.assertEqual(
                    written,
                    f"{tally}{parser.mapping.get(name)[:15].ljust(15)}{rest}")
        # a name not cut, and one in no loaded domain
        for field in ('gibson.local', 'ntp1.example.co'):
            line = f"*{field.ljust(15)}{rest}"
            with self.subTest(field=field):
                self.assertEqual(self._in(parser, ntpq, line)[0], [])

    def test_a_host_name_last_cut_short_is_one_in_its_domain(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.com')
        parser.mapping.add_domain('lab.quintarra.net')
        known = parser.mapping.get('cereal.ellingson.com')
        parser.generate_item_regexes()
        last = 'sos_commands/login/last'
        row = 'plague   pts/0        {} Tue Nov 19 10:00 - 11:00  (01:00)'
        for cut, name in (('cereal.ellingson', 'cereal.ellingson.com'),
                          ('joeypc.ellingson', 'joeypc.ellingson.com'),
                          ('nikon.lab.quinta', 'nikon.lab.quintarra.net'),
                          ('a.b.ellingson.co', 'a.b.ellingson.com')):
            line = row.format(cut)
            with self.subTest(cut=cut):
                fresh = name not in parser.mapping.dataset
                found, written = self._in(parser, last, line)
                self.assertEqual(found, [(name, 22)] if fresh else [])
                value = parser.mapping.get(name)
                self.assertEqual(written, row.format(value[:16]))
        self.assertEqual(parser.mapping.get('cereal.ellingson.com'), known)
        # a kernel's version is no name, and a field that is not cut, or
        # names no domain, is the pattern's
        for field, cleaned in (('5.14.0-284.11.1.', '5.14.0-284.11.1.'),
                               ('gibson.local', 'gibson.local')):
            line = row.format(field.ljust(16))
            with self.subTest(field=field):
                self.assertEqual(
                    self._in(parser, last, line),
                    ([], line.replace(field, cleaned)))
        # nor is it one in lastlog, but in lastlog2, which writes it whole
        row = 'plague           pts/0    {} Mon Nov 23 10:00:00 +0000 2026'
        line = row.format('cereal.ellingson')
        for rel_name, cuts in (('lastlog', True),
                               ('lastlog_-u_0-999', True),
                               ('lastlog_-u_1000-60000', True),
                               ('lastlog_-u_65537-4294967295', True),
                               ('lastlog2', False)):
            parser = SoSHostnameParser(config={})
            parser.mapping.add_domain('ellingson.com')
            parser.generate_item_regexes()
            with self.subTest(rel_name=rel_name):
                found, written = self._in(
                    parser, f"sos_commands/login/{rel_name}", line)
                self.assertEqual(found, [('cereal.ellingson.com', 26)]
                                 if cuts else [])
                if cuts:
                    self.assertEqual(written, row.format(
                        parser.mapping.get('cereal.ellingson.com')[:16]))

    def test_a_quoted_client_id_of_a_known_mac_is_replaced(self):
        parser = SoSMacParser(config={})
        leases = 'var/lib/dhcpd/dhcpd.leases'
        hardware = '  hardware ethernet 52:54:00:77:72:01;'
        self.assertEqual(self._in(parser, leases, hardware)[0],
                         [('52:54:00:77:72:01', 20)])
        fake = parser.mapping.get('52:54:00:77:72:01')
        octets = bytes.fromhex(fake.replace(':', ''))
        for line, before in (
                ('  uid "\\001RT\\000wr\\001";', b'\x01'),
                ('default-duid "\\000\\001\\000\\001*\\273\\314\\335'
                 'RT\\000wr\\001";', b'\x00\x01\x00\x01*\xbb\xcc\xdd'),
                # the server's own, and an IAID before a client's DUID
                ('server-duid "\\000\\001\\000\\001*\\273\\314\\335'
                 'RT\\000wr\\001";', b'\x00\x01\x00\x01*\xbb\xcc\xdd'),
                ('ia-na "\\0014Vx\\000\\001\\000\\001*\\273\\314\\335'
                 'RT\\000wr\\001";', b'\x014Vx\x00\x01\x00\x01*\xbb\xcc\xdd'),
                ('ia-pd "\\0014Vx\\000\\003\\000\\001RT\\000wr\\001";',
                 b'\x014Vx\x00\x03\x00\x01')):
            with self.subTest(line=line):
                found, written = self._in(parser, leases, line)
                self.assertEqual(found, [])
                start = line.index('"') + 1
                self.assertEqual(written, line[:start] + quoted(
                    before + octets) + '";')
        # an identity association's layouts are its own: a DUID-LLT of 14
        # bytes there has no IAID before it
        llt = ('ia-ta "\\000\\001\\000\\001*\\273\\314\\335'
               'RT\\000wr\\001";')
        self.assertEqual(self._in(parser, leases, llt), ([], llt))
        # a MAC the map does not hold is given a value in a lease file, as
        # in a server's lease of an IPv6 address, which names its client
        # nowhere else, and is left as written anywhere else
        for line, before in (
                ('  uid "\\001RT\\000wr\\011";', b'\x01'),
                ('ia-na "\\0014Vx\\000\\001\\000\\001*\\273\\314\\335'
                 'RT\\000\\253\\315\\357";',
                 b'\x014Vx\x00\x01\x00\x01*\xbb\xcc\xdd')):
            with self.subTest(line=line):
                self.assertEqual(self._in(parser, 'var/log/messages', line),
                                 ([], line))
                found, written = self._in(parser, 'var/lib/dhcpd/'
                                          'dhcpd6.leases', line)
                self.assertEqual(len(found), 1)
                start = line.index('"') + 1
                self.assertEqual(written, line[:start] + quoted(
                    before + bytes.fromhex(parser.mapping.get(
                        found[0][0]).replace(':', ''))) + '";')

    def test_an_iaid_of_the_last_octets_of_a_known_mac_is_replaced(self):
        # as dhclient makes one, from the MAC's last four octets
        parser = SoSMacParser(config={})
        leases = 'var/lib/dhcp/dhclient6.leases'
        fake = parser.mapping.get('52:54:00:77:72:01')
        octets = bytes.fromhex(fake.replace(':', ''))
        duid = b'\x00\x01\x00\x01*\xbb\xcc\xdd'
        for line, before in (
                ('ia-na "\\000wr\\001\\000\\001\\000\\001*\\273\\314\\335'
                 'RT\\000wr\\001";', b''),
                ('uid "\\377\\000wr\\001\\000\\001\\000\\001*\\273\\314\\335'
                 'RT\\000wr\\001";', b'\xff')):
            with self.subTest(line=line):
                start = line.index('"') + 1
                self.assertEqual(self._in(parser, leases, line)[1],
                                 line[:start] + quoted(
                                     before + octets[2:] + duid + octets) +
                                 '";')
        # and in the colon form, with its separators
        iaid = fake.split(':', 2)[2]
        line = ('dhcp-client-identifier ff:00:77:72:01:00:01:00:01:'
                '2a:bb:cc:dd:52:54:00:77:72:01;')
        self.assertEqual(parser.parse_line(line)[0],
                         f'dhcp-client-identifier ff:{iaid}:00:01:00:01:'
                         f'2a:bb:cc:dd:{fake};')
        line = 'client-id FF-00-77-72-01-00-03-00-01-52-54-00-77-72-01'
        self.assertTrue(parser.parse_line(line)[0].startswith(
            f"client-id FF-{iaid.replace(':', '-').upper()}-00-03-00-01-"))
        # an IAID of other octets is left as written
        line = ('dhcp-client-identifier ff:00:77:72:02:00:01:00:01:'
                '2a:bb:cc:dd:52:54:00:77:72:01;')
        self.assertEqual(parser.parse_line(line)[0],
                         line.replace('52:54:00:77:72:01', fake))
        # a quote and a backslash are escaped, and unprintable bytes octal
        self.assertEqual(quoted(b'"\\\x01A'), '\\"\\\\\\001A')


class KnownFormTests(unittest.TestCase):
    """Pass two replaces known items where they are written in other forms
    than their own, by lookup alone: nothing is given a value there and no
    miss is counted. Forms that say what they are, as an interface named
    after its MAC address or chronyc's hex, are also found in pass one."""

    MAC = '52:54:00:12:34:56'

    def _assert_cleaned(self, parser, cases):
        for line, cleaned in cases:
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
        self.assertEqual(parser.mapping.misses, {})

    def test_mac_address_forms(self):
        parser = _frozen(self, SoSMacParser(config={}),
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
        _frozen(self, parser)
        parser.mapping.run_pass.miss_context = 'udev'
        parser.parse_line('E: ID_NET_NAME_MAC=enx525400abcdef')
        self.assertEqual(parser.mapping.misses, {'52:54:00:ab:cd:ef': 'udev'})

    def test_the_mac_address_of_a_macsec_sci(self):
        parser = SoSMacParser(config={})
        self.assertEqual(parser.scan_line('TXSC: 525400abcdef0001 on SA 0'),
                         [])
        _frozen(self, parser, f"link/ether {self.MAC} brd",
                'link/ether 52:54:00:ab:cd:ef brd')
        fake = parser.mapping.dataset[self.MAC].replace(':', '')
        lettered = parser.mapping.dataset['52:54:00:ab:cd:ef'].replace(':', '')
        self._assert_cleaned(parser, (
            ('    TXSC: 5254001234560001 on SA 0',
             f"    TXSC: {fake}0001 on SA 0"),
            ('    RXSC: 525400ABCDEF0002, state on',
             f"    RXSC: {lettered.upper()}0002, state on"),
            ('    macsec sci 5254001234560001 protect on validate strict',
             f"    macsec sci {fake}0001 protect on validate strict"),
            ('offload SCI 5254001234560001', f"offload SCI {fake}0001"),
            # one the map does not know, runs of other lengths, and a word
            # that ends in 'SCI'
            ('TXSC: 5254001234570001 on SA 0',
             'TXSC: 5254001234570001 on SA 0'),
            ('TXSC: 525400123456001 on', 'TXSC: 525400123456001 on'),
            ('TXSC: 52540012345600010 on', 'TXSC: 52540012345600010 on'),
            ('InPktsNoSCI 5254001234560001', 'InPktsNoSCI 5254001234560001'),
        ))

    def test_a_mac_address_in_a_client_identifier_in_bare_hex(self):
        parser = SoSMacParser(config={})
        self.assertEqual(parser.scan_line('CLIENTID=01525400abcdef'), [])
        _frozen(self, parser, f"link/ether {self.MAC} brd",
                'link/ether 52:54:00:ab:cd:ef brd')
        fake = parser.mapping.dataset[self.MAC].replace(':', '')
        lettered = parser.mapping.dataset['52:54:00:ab:cd:ef'].replace(
            ':', '').upper()
        self._assert_cleaned(parser, (
            ('CLIENTID=01525400123456', f"CLIENTID=01{fake}"),
            ('DUID=00030001525400123456', f"DUID=00030001{fake}"),
            ('DUID=000100012abbccdd525400123456',
             f"DUID=000100012abbccdd{fake}"),
            # 'ff', an IAID and a DUID: an IAID made of the address's last
            # four octets is written from the value's, and another kept
            ('CLIENTID=FF00ABCDEF00030001525400ABCDEF',
             f"CLIENTID=FF{lettered[4:]}00030001{lettered}"),
            ('CLIENTID=ff4f3d2a1c000100012abbccdd525400123456',
             f"CLIENTID=ff4f3d2a1c000100012abbccdd{fake}"),
            # another hardware or DUID type, a run of another length, and
            # one the map does not know
            ('CLIENTID=02525400123456', 'CLIENTID=02525400123456'),
            ('DUID=00030002525400123456', 'DUID=00030002525400123456'),
            ('id 0001525400123456', 'id 0001525400123456'),
            ('CLIENTID=01525400123457', 'CLIENTID=01525400123457'),
        ))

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
        parser = _frozen(self, SoSMacParser(config={}),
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

    def test_the_ipv4_address_of_a_tunnels_link_local_address(self):
        parser = _frozen(self, SoSIPParser(config={}),
                         'inet 10.77.13.21/24 brd 10.77.13.255',
                         'link/gre 10.77.13.21 peer 198.51.100.9')
        fake = ipaddress.IPv4Address(parser.mapping.known('10.77.13.21'))
        other = ipaddress.IPv4Address(parser.mapping.known('198.51.100.9'))
        hexed = f"{int(fake) >> 16:x}:{int(fake) & 0xffff:x}"
        other_hexed = f"{int(other) >> 16:x}:{int(other) & 0xffff:x}"
        full = f"{int(fake) >> 16:04x}:{int(fake) & 0xffff:04x}"
        rest = ' 05 40 20 80     gre1'
        row = ':0016 00000000000000000000000000000000:0000 0A 00000000'
        # each value is a global address, for which the kernel sets the
        # universal/local bit of an ISATAP interface ID
        isatap = ipaddress.IPv6Address(f"fe80::200:5efe:{hexed}")
        self._assert_cleaned(parser, (
            ('inet6 fe80::5efe:a4d:d15/64 scope link',
             f"inet6 fe80::200:5efe:{hexed}/64 scope link"),
            ('inet6 fe80::a4d:d15/64 scope link',
             f"inet6 fe80::{hexed}/64 scope link"),
            ('inet6 fe80::200:5efe:c633:6409/64 scope link',
             f"inet6 fe80::200:5efe:{other_hexed}/64 scope link"),
            ('to fe80:0000:0000:0000:0000:5efe:0a4d:0d15 x',
             f"to fe80:0000:0000:0000:0200:5efe:{full} x"),
            ('to fe80:0:0:0:0:0:a4d:d15 x', f"to fe80:0:0:0:0:0:{hexed} x"),
            (f"fe8000000000000000005efe0a4d0d15{rest}",
             f"fe800000000000000200{int(isatap) & 0xffffffffffff:012x}"
             f"{rest}"),
            ('tcp6  0  0 fe80::5efe:a4d:d15:22  :::*  LISTEN',
             f"tcp6  0  0 fe80::200:5efe:{hexed}:22  :::*  LISTEN"),
            # /proc/net/tcp6, as a little endian host writes it
            (f"   0: 000080FE00000000FE5E0000150D4D0A{row}",
             f"   0: {socket_form(isatap, True)}{row}"),
            # only the address of a known IPv4 address is replaced
            ('via fe80::1 or fe80::5efe:a00:1 or fe80::5054:ff:fe12:3456',
             'via fe80::1 or fe80::5efe:a00:1 or fe80::5054:ff:fe12:3456'),
        ))

    def test_known_addresses_after_a_hyphen(self):
        parser = _frozen(self, SoSIPParser(config={}),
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
            # a log rotated by date, a resource and a connection
            ('log.10.20.30.71-20261125', f"log.{fake}-20261125"),
            ('messages-10.20.30.71-20261125', f"messages-{fake}-20261125"),
            ('vip-172.17.1.10-24 Started', f"vip-{other}-24 Started"),
            ('site-10.20.30.71-172.17.1.10', f"site-{fake}-{other}"),
            # after a gluster volume, and a host of nip.io
            ('--volfile-id gv0.10.20.30.71.data-brick1-gv0',
             f"--volfile-id gv0.{fake}.data-brick1-gv0"),
            ('vol3.172.17.1.10.data', f"vol3.{other}.data"),
            ('app1.10.20.30.71.nip.io', f"app1.{fake}.nip.io"),
            # a version is never given a value
            ('kernel-4.18.0.305.el8', 'kernel-4.18.0.305.el8'),
            ('pkg-1.10.20.30.71', 'pkg-1.10.20.30.71'),
            ('v1.2.3.4', 'v1.2.3.4'),
        ))
        # a list of packages writes a release after a version
        with parser.looking_up_only():
            self.assertEqual(parser.parse_line('pkg-10.20.30.71-1.el8')[0],
                             'pkg-10.20.30.71-1.el8')

    def test_a_known_address_that_ends_an_snmp_oid(self):
        parser = _frozen(self, SoSIPParser(config={}),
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

    def test_a_bridges_datapath_id_holds_its_mac(self):
        mac = _frozen(self, SoSMacParser(config={}), 'addr:52:54:00:12:34:56',
                      'addr:52:54:00:ab:cd:ef')
        bridge, port = (mac.mapping.known(item).replace(':', '') for item in
                        ('52:54:00:12:34:56', '52:54:00:ab:cd:ef'))
        self._assert_cleaned(mac, (
            ('OFPT_FEATURES_REPLY (xid=0x2): dpid:0000525400123456',
             f"OFPT_FEATURES_REPLY (xid=0x2): dpid:0000{bridge}"),
            ('datapath_id         : "0000525400123456"',
             f'datapath_id         : "0000{bridge}"'),
            ('DPID:00005254 00ABCDEF and dpid:0000525400ABCDEF',
             f"DPID:00005254 00ABCDEF and dpid:0000{port.upper()}"),
            # a MAC the map does not know, or no '0000' before it
            ('dpid:0000525400654321 and 1111525400123456',
             'dpid:0000525400654321 and 1111525400123456'),
        ))

    def test_addresses_an_ovs_flow_writes_as_numbers(self):
        ip = _frozen(self, SoSIPParser(config={}), 'inet 10.128.2.15/23',
                     'via 10.128.2.1', 'vip 172.30.0.10')
        mac = _frozen(self, SoSMacParser(config={}), 'ether 52:54:00:11:12:13',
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

    def test_ipv6_addresses_an_ovs_flow_writes_in_registers(self):
        six = _frozen(self, SoSIPv6Parser(config={}),
                      'address1=2001:db8:77:13::9/64',
                      'route 2001:db8:77:14::/64')
        ip = _frozen(self, SoSIPParser(config={}), 'inet 10.77.13.9/24')

        def number(item):
            return int(ipaddress.IPv6Interface(six.mapping.known(item)).ip)

        host = number('2001:db8:77:13::9')
        net = number('2001:db8:77:14::/64')
        upper, lower = f"{host >> 64:x}", f"{host & (1 << 64) - 1:x}"
        self._assert_cleaned(six, (
            ('ipv6,xxreg0=0x20010db8007700130000000000000009 actions=drop',
             f"ipv6,xxreg0=0x{host:x} actions=drop"),
            ('xxreg1=0x20010db8007700140000000000000000/0xffffffffffffffff'
             '0000000000000000',
             f"xxreg1=0x{net:x}/0xffffffffffffffff0000000000000000"),
            ('actions=set_field:0x20010db8007700130000000000000009->xxreg1,'
             'load:0x20010db8007700130000000000000009->NXM_NX_XXREG2[]',
             f"actions=set_field:0x{host:x}->xxreg1,"
             f"load:0x{host:x}->NXM_NX_XXREG2[]"),
            # the halves of one register, in either order, from the
            # address's value
            ('actions=load:0x20010db800770013->NXM_NX_XXREG0[64..127],'
             'load:0x9->NXM_NX_XXREG0[0..63]',
             f"actions=load:0x{upper}->NXM_NX_XXREG0[64..127],"
             f"load:0x{lower}->NXM_NX_XXREG0[0..63]"),
            ('actions=load:0x9->NXM_NX_XXREG3[0..63],'
             'load:0x20010db800770013->NXM_NX_XXREG3[64..127]',
             f"actions=load:0x{lower}->NXM_NX_XXREG3[0..63],"
             f"load:0x{upper}->NXM_NX_XXREG3[64..127]"),
            # two registers, each an upper half alone: the /64 it starts
            ('actions=load:0x20010db800770014->NXM_NX_XXREG0[64..127],'
             'load:0x9->NXM_NX_XXREG1[0..63]',
             f"actions=load:0x{net >> 64:x}->NXM_NX_XXREG0[64..127],"
             f"load:0x9->NXM_NX_XXREG1[0..63]"),
            # what the map does not know, and a lower half alone
            ('xxreg0=0x1 load:0x9->NXM_NX_XXREG0[0..63]',
             'xxreg0=0x1 load:0x9->NXM_NX_XXREG0[0..63]'),
        ))
        # a short lower half is no IPv4 address, though the IPv4 map knows
        # one of those digits; a 32-bit slice of the register holds one
        word = ipaddress.IPv4Interface(ip.mapping.known('10.77.13.9')).ip
        word = f"{int(word):x}"
        self._assert_cleaned(ip, (
            ('load:0xa4d0d09->NXM_NX_XXREG0[0..63]',
             'load:0xa4d0d09->NXM_NX_XXREG0[0..63]'),
            ('load:0xa4d0d09->NXM_NX_XXREG0[]',
             'load:0xa4d0d09->NXM_NX_XXREG0[]'),
            ('load:0xa4d0d09->NXM_NX_XXREG0[96..127],reg0=0x0a4d0d09',
             f"load:0x{word}->NXM_NX_XXREG0[96..127],reg0=0x{word}"),
        ))

    def test_addresses_a_u32_filter_matches_in_hex(self):
        ip = SoSIPParser(config={})
        # under a prefix, an address, or the network the prefix gives
        for line, item in (('  match 0a4d0d16/ffffffff at 12', '10.77.13.22'),
                           ('  match 0a4d0e00/ffffff00 at 16',
                            '10.77.14.0/24')):
            with self.subTest(line=line):
                self.assertEqual(ip.scan_line(line), [(item, 8)])
        # under another mask, at another offset, or with every bit masked
        for line in ('  match 0a4d0d15/ffff00ff at 12',
                     '  match 0a4d0d15/ffffffff at 20',
                     '  match 00000000/00000000 at 16'):
            with self.subTest(line=line):
                self.assertEqual(ip.scan_line(line), [])
        for line in ('inet 10.77.13.21/24', '  match 0a4d0d16/ffffffff at 12',
                     '  match 0a4d0e00/ffffff00 at 16'):
            for item, _ in ip.scan_line(line):
                ip.mapping.get(item)
        _frozen(self, ip)
        host, net, other, other_net = (
            ''.join(f"{int(octet):02x}" for octet in
                    ip.mapping.known(item).split('/')[0].split('.'))
            for item in ('10.77.13.21', '10.77.13.0/24', '10.77.13.22',
                         '10.77.14.0/24'))
        self._assert_cleaned(ip, (
            ('  match 0a4d0d15/ffffffff at 12',
             f"  match {host}/ffffffff at 12"),
            ('  match 0a4d0d00/ffffff00 at 16',
             f"  match {net}/ffffff00 at 16"),
            ('  match 0a4d0d16/ffffffff at 12',
             f"  match {other}/ffffffff at 12"),
            ('  match 0a4d0e00/ffffff00 at 16',
             f"  match {other_net}/ffffff00 at 16"),
            # under a mask that is no prefix, an address the map knows
            # alone, and another field's 32 bits
            ('  match 0a4d0d15/ffff00ff at 12',
             f"  match {host}/ffff00ff at 12"),
            ('  match 0a4d0d17/ffff00ff at 12',
             '  match 0a4d0d17/ffff00ff at 12'),
            ('  match 0a4d0d15/ffffffff at 20',
             '  match 0a4d0d15/ffffffff at 20'),
        ))

    def test_an_ipv4_address_escaped_for_a_regex(self):
        ip = _frozen(self, SoSIPParser(config={}), 'peer 10.44.17.24 up')
        fake = ip.mapping.known('10.44.17.24')
        one, two = fake.replace('.', '\\.'), fake.replace('.', '\\\\.')
        self.assertEqual(ip.scan_line(r'^10\.44\.17\.25$'), [])
        self._assert_cleaned(ip, (
            (r':fromhost-ip, regex, "^10\.44\.17\.24$"',
             f':fromhost-ip, regex, "^{one}$"'),
            (r'(10\.44\.17\.24|10\.44\.17\.25)',
             rf'({one}|10\.44\.17\.25)'),
            (r'"match": "^10\\.44\\.17\\.24$",', f'"match": "^{two}$",'),
            # in a longer run, and with a dot or an escape unlike the others
            (r'^1\.10\.44\.17\.24$', r'^1\.10\.44\.17\.24$'),
            (r'^10\.44\.17\.24\.5$', r'^10\.44\.17\.24\.5$'),
            (r'^10\.44\.17\.24.5$', r'^10\.44\.17\.24.5$'),
            (r'^10\.44.17\.24$', r'^10\.44.17\.24$'),
            (r'^10\\.44\.17\.24$', r'^10\\.44\.17\.24$'),
        ))

    def test_an_ipv4_mapped_address_written_in_hex(self):
        # pass one gives it a value, as the IPv4 address in it, and one
        # with a prefix length the address in its IPv4 network
        self.assertEqual(
            SoSIPParser(config={}).scan_line(
                'from ::ffff:a2c:1119 port 22 net ::ffff:a2c:1100/120 '
                'host ::ffff:a2c:1118/128'),
            [('10.44.17.25', 12), ('10.44.17.0/24', 40),
             ('10.44.17.24', 65)])
        ip = _frozen(self, SoSIPParser(config={}), 'peer 10.44.17.24 up',
                     'net 10.44.17.0/24')
        fake = int(ipaddress.IPv4Address(ip.mapping.known('10.44.17.24')))
        high, low = fake >> 16, fake & 0xffff
        net = int(ipaddress.IPv4Network(
            ip.mapping.known('10.44.17.0/24')).network_address)
        gid = 'GID[  3]:  0000:0000:0000:0000:0000:ffff:{}, RoCE v2'
        self._assert_cleaned(ip, (
            (gid.format('0a2c:1118'), gid.format(f"{high:04x}:{low:04x}")),
            ('from ::ffff:a2c:1118 port 22',
             f"from ::ffff:{high:x}:{low:x} port 22"),
            ('to 0:0:0:0:0:ffff:a2c:1118',
             f"to 0:0:0:0:0:ffff:{high:x}:{low:x}"),
            ('to ::FFFF:0A2C:1118.', f"to ::FFFF:{high:04X}:{low:04X}."),
            ('host ::ffff:a2c:1118/128',
             f"host ::ffff:{high:x}:{low:x}/128"),
            ('net ::ffff:a2c:1100/120',
             f"net ::ffff:{net >> 16:x}:{net & 0xffff:x}/120"),
            # addresses that are not mapped
            ('via fe80::ffff:a2c:1118', 'via fe80::ffff:a2c:1118'),
            ('via 2001:db8::ffff:a2c:1118', 'via 2001:db8::ffff:a2c:1118'),
            ('via ::1:ffff:a2c:1118', 'via ::1:ffff:a2c:1118'),
            ('via ::ffff:a2c:1118:1', 'via ::ffff:a2c:1118:1'),
            ('net ::ffff:a2c:1100/64', 'net ::ffff:a2c:1100/64'),
        ))
        # the IPv6 parser, which cleans a line after the IPv4 parser,
        # leaves the address in full alone
        v6 = SoSIPv6Parser(config={})
        for item, _ in v6.scan_line(gid.format('0a2c:1118')):
            v6.mapping.get(item)
        _frozen(self, v6)
        engine = FileEngine(mock.Mock(), False, 'obfuscate')
        engine.parsers = [ip, v6]
        self.assertEqual(engine.obfuscate_line(gid.format('0a2c:1118')),
                         (gid.format(f"{high:04x}:{low:04x}"), 1))

    def test_a_mac_mask_and_an_oui_under_one_are_kept(self):
        mac = SoSMacParser(config={})
        # as OpenFlow and ebtables match groups, a vendor's MACs and VRRP's
        for line in ('dl_dst=01:00:00:00:00:00/01:00:00:00:00:00 actions=1',
                     'dl_dst=00:00:00:00:00:00/01:00:00:00:00:00',
                     'dl_dst=00:00:00:00:00:00/fe:ff:ff:ff:ff:ff',
                     'dl_src=fa:16:3e:00:00:00/ff:ff:ff:00:00:00 actions=drop',
                     '-s fa:16:3e:00:00:00/ff:ff:ff:00:00:00 -j DROP',
                     'dl_dst=00:00:5e:00:01:33 actions=NORMAL',
                     'vrrp6 00:00:5e:00:02:07 up'):
            with self.subTest(line=line):
                self.assertEqual(mac.scan_line(line), [])
                self.assertEqual(mac.parse_line(line)[0], line)
        # a host's under a mask is replaced, and the mask kept
        cleaned = mac.parse_line(
            'dl_src=fa:16:3e:12:34:56/ff:ff:ff:ff:ff:00')[0]
        self.assertEqual(
            cleaned, f"dl_src={mac.mapping.known('fa:16:3e:12:34:56')}"
                     f"/ff:ff:ff:ff:ff:00")
        self.assertEqual(list(mac.mapping.dataset), ['fa:16:3e:12:34:56'])

    def test_addresses_the_kernel_writes_in_hex(self):
        parser = _frozen(self, SoSIPParser(config={}),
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
        parser = _frozen(self, SoSIPParser(config={}),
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
        # pass one finds the address of the socket address, too
        saddr = ('saddr=0A0001BB00000000'
                 '2A02123456780001000000000000000500000000')
        parser = _frozen(self, parser, 'inet6 2a02:1234:5678:1::5/64',
                         'anycast 2a02:1234:5678:1::', saddr)
        net = parser.mapping.known('2a02:1234:5678:1::')
        host = parser.mapping.known('2a02:1234:5678:1::5')
        self._assert_cleaned(parser, (
            (anycast, anycast.replace('2a021234567800010000000000000000',
                                      compact_form(net))),
            (saddr,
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
        parser = _frozen(self, parser, tracking, 'inet 10.0.2.15/24')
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
        ipv4 = _frozen(self, SoSIPParser(config={}), 'inet 10.20.30.71/24')
        ipv6 = _frozen(self, SoSIPv6Parser(config={}),
                       'addr fd12:3456:789a::5/64')
        mac = _frozen(self, SoSMacParser(config={}), f"ether {self.MAC}")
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


class AuditHexTests(unittest.TestCase):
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
        cleaner, _, cleaned = _clean_in_place(self, {
            name: ''.join(f"{line}\n" for line in self.RECORDS),
            'sos_commands/login/lastlog_-u_1000-60000':
                'Username Port From Latest\nzerocool pts/0 - Mon\n',
            'sos_logs/sos.log': 'quiet\n'}, domains=['example.com'])
        return cleaned[name].splitlines(), {
            p.map_file_key: p.mapping for p in cleaner.parsers}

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

    def test_the_hex_of_every_field_auditd_writes_so_is_cleaned(self):
        cleaner, _, cleaned = _clean_in_place(self, {
            'var/log/audit/audit.log':
                f"type=OBJ_PID {self.HEAD} opid=4242 oauid=1000 "
                f"ocomm={_hex('ssh zerocool')}\n"
                f"type=VIRT_RESOURCE {self.HEAD} msg='virt=kvm "
                f"resrc=disk vm={_hex('db zerocool')} "
                f"new-disk={_hex('/srv/zerocool.qcow2')} res=success'\n",
            'sos_commands/login/lastlog_-u_1000-60000':
                'Username Port From Latest\nzerocool pts/0 - Mon\n',
            'sos_logs/sos.log': 'quiet\n'})
        user = {p.map_file_key: p.mapping
                for p in cleaner.parsers}['username_map'].get('zerocool')
        lines = cleaned['var/log/audit/audit.log'].splitlines()
        self.assertEqual(self._text(lines[0]), f"ssh {user}")
        texts = [bytes.fromhex(hexed).decode() for hexed in
                 re.findall(r'(?:vm|new-disk)=([0-9A-F]+)', lines[1])]
        self.assertEqual(texts, [f"db {user}", f"/srv/{user}.qcow2"])

    def test_hex_named_by_a_keyword_is_cleaned_all_the_same(self):
        # the field names, as keywords, are replaced in the line: its
        # hex is read first, as pass one reads it
        cleaner, _, cleaned = _clean_in_place(self, {
            'var/log/audit/audit.log':
                f"type=USER_CMD {self.HEAD} msg='cwd=\"/root\" "
                f"cmd={_hex('ssh admin@10.44.13.200')} res=success'\n"
                f"type=TTY {self.HEAD} data={_hex('ping 10.44.13.201')}\n",
            'sos_logs/sos.log': 'quiet\n'}, keywords=['data', 'cmd'])
        ips = {p.map_file_key: p.mapping for p in cleaner.parsers}['ip_map']
        lines = cleaned['var/log/audit/audit.log'].splitlines()
        for line, text in zip(lines, (
                f"ssh admin@{ips.get('10.44.13.200')}",
                f"ping {ips.get('10.44.13.201')}")):
            with self.subTest(text=text):
                self.assertNotIn('cmd=', line)
                self.assertNotIn('data=', line)
                hexed = re.search(r'=([0-9A-F]{8,})', line).group(1)
                self.assertEqual(bytes.fromhex(hexed).decode(), text)

    def test_audit_records_in_any_file_are_read_for_hex(self):
        # the kernel's, as it writes them when auditd does not take them
        lines, maps = self._clean('var/log/messages')
        user = maps['username_map'].get('zerocool')
        self.assertEqual(self._text(lines[2]), f"sshd: {user} [priv]")
        # an address only the hex holds is found before values are given
        self.assertNotIn('10.44.13.', self._text(lines[3]))
        title = _hex('sshd: zerocool [priv]')
        _, _, cleaned = _clean_in_place(self, {
            'var/log/messages':
                f"Nov 18 12:00:01 kernel: audit: type=1327 "
                f"audit(1700000000.123:456): proctitle={title}\n"
                f"Nov 18 12:00:02 kernel: name={title}\n",
            'sos_commands/login/lastlog_-u_1000-60000':
                'Username Port From Latest\nzerocool pts/0 - Mon\n',
            'sos_logs/sos.log': 'quiet\n'})
        lines = cleaned['var/log/messages'].splitlines()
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
        _, parsers, cleaned = _clean_in_place(self, {
            'var/log/audit/audit.log': f"{line}\n",
            'sos_logs/sos.log': 'quiet\n'}, domains=['example.com'])
        host = parsers['hostname_map'].mapping.get('nfs01.example.com')
        address = parsers['ip_map'].mapping.get('10.44.13.204')
        self.assertNotEqual(host, 'nfs01.example.com')
        self.assertEqual(self._text(cleaned['var/log/audit/audit.log']),
                         text.replace('nfs01.example.com', host)
                         .replace('10.44.13.204', address))


class CodecLayerTests(unittest.TestCase):
    """``sos.cleaner.codecs`` is a leaf package and ``sos.cleaner.finders``
    depends only downward (``codecs`` <- ``finders`` <- ``parsers``), never
    importing ``sos.cleaner.parsers`` or ``sos.cleaner.engine``.
    """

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

    def test_finders_do_not_import_parsers_or_engine(self):
        forbidden = (
            'sos.cleaner.archives',
            'sos.cleaner.engine',
            'sos.cleaner.parsers',
            'sos.cleaner.preppers',
        )
        for name, target in self._package_imports('finders'):
            self.assertFalse(
                target.startswith(forbidden),
                f"finders/{name} must not import {target}")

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

    def test_finder_in_names_and_prepare_hooks(self):
        prepared = []

        class TableOnlyFinder(Finder):
            map_file_key = 'ip_map'
            priority = 99
            gives_values = False
            in_names = False

            def prepare(self):
                prepared.append('ok')

            def find(self, line):
                return [(0, len(line), '10.20.30.40')] if line == 'tag' else []

        class CustomResolveFinder(Finder):
            map_file_key = 'ip_map'
            priority = 101
            gives_values = False

            def resolve(self, line, claimed):
                if line == 'pair' and not claimed(0, 4):
                    value = self.mapping.known('10.20.30.40')
                    if value is not None:
                        return [(0, 4, value)]
                return []

        extra = (TableOnlyFinder, CustomResolveFinder)
        with mock.patch('sos.cleaner.finders.finder_classes',
                        return_value=finder_classes() + extra):
            parser = SoSIPParser(config={})
            fake = parser.mapping.get('10.20.30.40')
            parser.prepare_lookups()
            self.assertEqual(prepared, ['ok'])
            with _pass_two(self, parser):
                self.assertEqual(parser.parse_line('tag')[0], fake)
                # in_names=False keeps the finder out of filename cleaning
                self.assertEqual(parser.parse_string_for_keys('tag'), 'tag')
                self.assertEqual(parser.parse_line('pair')[0], fake)
