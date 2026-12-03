# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import random
import re
import unittest
from unittest import mock

from sos.cleaner.finders.reversed_domains import ReversedDomains
from sos.cleaner.finders.underscore_names import UnderscoreNames
from sos.cleaner.mapfile import FORMAT
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.mac_parser import SoSMacParser
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings import LineTokens
from sos.cleaner.parsers.claims import LineClaims
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _clean_in_place,
                                                         _fold_in, _frozen,
                                                         _pass_two, _thaw,
                                                         _workdir)


class CleanerParserTests(unittest.TestCase):

    def setUp(self):
        self.ip_parser = SoSIPParser(config={})
        self.ipv6_parser = SoSIPv6Parser(config={})
        self.mac_parser = SoSMacParser(config={})
        self.host_parser = SoSHostnameParser(config={})
        self.host_parser.mapping.add('foobar.com')
        self.kw_parser = SoSKeywordParser(config={})
        self.kw_parser.mapping.add('foobar')
        self.kw_parser_none = SoSKeywordParser(config={})
        self.kw_parser.generate_item_regexes()
        self.uname_parser = SoSUsernameParser(config={})
        self.uname_parser.mapping.add('DOMAIN\\myusername')
        self.uname_parser.mapping.add('foo')

    def test_ip_parser_valid_ipv4_line(self):
        line = 'foobar foo 10.0.0.1/24 barfoo bar'
        _test = self.ip_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)

    def test_ip_parser_invalid_ipv4_line(self):
        # test that invalid IP address is ignored
        line = 'foobar foo 10.1.2.350 barfoo bar'
        _test = self.ip_parser.parse_line(line)[0]
        self.assertEqual(line, _test)

    def test_ip_parser_package_version_line(self):
        line = 'mycoolpackage-1.2.3.4.5'
        _test = self.ip_parser.parse_line(line)[0]
        self.assertEqual(line, _test)

    def test_parser_skips_known_values(self):
        # as in an archive sos clean cleaned before
        self.ip_parser.mapping.run_pass.values_real = False
        fake = self.ip_parser.mapping.add('10.73.3.1')
        line = f'addr {fake} up'
        _test, _count = self.ip_parser.parse_line(line)
        self.assertEqual(line, _test)
        self.assertNotIn(fake.split('/')[0], self.ip_parser.mapping.dataset)

    def test_ip_parser_filename_boundary(self):
        fake = self.ip_parser.mapping.get('10.73.0.1')
        # another address beside the known one gets its own value
        for name in ('ip_neigh_10.73.0.100', 'ip_neigh_110.73.0.1'):
            _test = self.ip_parser.parse_string_for_keys(name)
            self.assertNotIn('73.0.1', _test)
            self.assertNotIn(fake, _test)
            self.assertEqual(_test, self.ip_parser.parse_line(name)[0])
        # nor is the known one taken from a longer run of octets
        name = 'ip_neigh_1.10.73.0.1'
        self.assertNotIn(fake, self.ip_parser.parse_string_for_keys(name))
        for prefix, suffix in (('ip_', '-eth0'), ('ping_', '.txt')):
            _test = self.ip_parser.parse_string_for_keys(
                f'{prefix}10.73.0.1{suffix}'
            )
            self.assertNotIn('10.73.0.1', _test)
            self.assertTrue(_test.startswith(prefix))
            self.assertTrue(_test.endswith(suffix))

    def test_mac_parser_filename_boundary(self):
        self.mac_parser.mapping.add('aa:bb:cc:dd:ee:ff')
        name = 'gibson_aa:bb:cc:dd:ee:ff0'
        self.assertEqual(self.mac_parser.parse_string_for_keys(name), name)
        _test = self.mac_parser.parse_string_for_keys(
            'gibson_aa:bb:cc:dd:ee:ff.txt'
        )
        self.assertNotIn('aa:bb:cc:dd:ee:ff', _test)
        self.assertTrue(_test.startswith('gibson_53:4f:53:'))
        self.assertTrue(_test.endswith('.txt'))

    def test_mac_parser_valid_ipv4_line(self):
        line = 'foobar foo 13:24:35:46:57:68 bar barfoo'
        _test = self.mac_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)

    def test_mac_parser_valid_ipv6_line(self):
        line = 'foobar foo AA:BB:CC:FF:FE:DD:EE:FF bar barfoo'
        _test = self.mac_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)

    def test_mac_parser_ignores_ipv6_fragments(self):
        for line in ('addr fd53:16e:16f::260a:260b:260c:260d scope global',
                     'addr 2001:0db8:0000:0000:0000:0000:0000:0001 scope',
                     'addr 2001:db8:260a:260b:260c:260d:1:2 scope',
                     'addr 260a:260b:260c:260d:1234:5678:9abc:def0 scope',
                     'net 260a:260b:260c:260d::/64 dev',
                     'addr ::260a:260b:260c:260d scope'):
            _test = self.mac_parser.parse_line(line)[0]
            self.assertEqual(line, _test)
        for key in ('260a:260b:260c:260d', '2001:0db8:0000:0000',
                    '0000:0000:0000:0001'):
            self.assertNotIn(key, self.mac_parser.mapping.dataset)

    def test_mac_parser_matches_standalone_guid(self):
        for line in ('0011:2233:4455:6677', 'guid 0011:2233:4455:6677 end',
                     'guid 0011-2233-4455-6677 end',
                     # after a label and its colon, and before one
                     'mac:0011:2233:4455:6677', 'uuid:0011-2233-4455-6677',
                     'port:0011-2233-4455-6677,up',
                     'GUID 0011:2233:4455:6677: registered'):
            _test = self.mac_parser.parse_line(line)[0]
            self.assertNotIn('0011:2233:4455:6677', _test)
            self.assertNotIn('0011-2233-4455-6677', _test)

    def test_mac_parser_with_quotes(self):
        line = "foobar foo '12:34:56:78:90:AA' bar barfoo"
        _test = self.mac_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)
        dline = 'foobar foo "aa:12:bb:34:cc:56" bar barfoo'
        _dtest = self.mac_parser.parse_line(dline)[0]
        self.assertNotEqual(dline, _dtest)

    def test_mac_parser_with_quotes_ipv6(self):
        line = "foobar foo 'FF:EE:DD:FF:FE:CC:BB:AA' bar barfoo"
        _test = self.mac_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)
        dline = 'foobar foo "DD:EE:FF:FF:FE:BB:CC:AA" bar barfoo'
        _dtest = self.mac_parser.parse_line(dline)[0]
        self.assertNotEqual(dline, _dtest)

    def test_mac_parser_with_quotes_ipv6_quad(self):
        line = "foobar foo 'AABB:CCDD:EEFF:FFAA' bar barfoo"
        _test = self.mac_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)
        dline = 'foobar foo "AAFF:FFEE:DDCC:BBAA" bar barfoo'
        _dtest = self.mac_parser.parse_line(dline)[0]
        self.assertNotEqual(dline, _dtest)

    def test_mac_parser_dhcp_id_prefix(self):
        # 'id:' ends in 'd:' where 'd' is a valid hex char; the lookbehind
        # must require two hex chars before ':' so that 'id:' is not
        # mistaken for a mid-MAC-address context and suppresses the match
        line = ('#dhcp-host=id:00:01:00:01:16:d2:83:fc:92:d4:19:e2:d8:b2,'
                ' fred, [1234::5]')
        _test = self.mac_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)

    def test_hostname_load_hostname_string(self):
        fqdn = 'myhost.subnet.example.com'
        self.host_parser.mapping.add(fqdn)

    def test_hostname_valid_domain_line(self):
        self.host_parser.mapping.add('myhost.subnet.example.com')
        line = 'testing myhost.subnet.example.com in a string'
        _test = self.host_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)

    def test_hostname_short_name_in_line(self):
        self.host_parser.mapping.add('myhost.subnet.example.com')
        line = 'testing just myhost in a line'
        _test = self.host_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)

    def test_a_hex_short_name_in_an_ipv6_address_is_left(self):
        # the IPv6 parser replaces the address whole
        mapping = self.host_parser.mapping
        mapping.add_domain('ellingson.net')
        for item in ('dc01.ellingson.net', 'dc01'):
            mapping.get(item)
        mapping.run_pass.freeze()
        self.host_parser.prepare_lookups()
        for line in ('2a02:c7f:77:20::dc01 up\n',
                     'client 2a02:c7f:77:20::dc01#53 query\n',
                     'via fe80::dc01:1%eth0\n'):
            self.assertEqual(self.host_parser.parse_line(line)[0], line)
        for line in ('dc01:8080 open\n', 'at dc01: up\n',
                     '2a02::dc01.ellingson.net\n'):
            self.assertNotIn('dc01', self.host_parser.parse_line(line)[0])

    def test_obfuscate_whole_fqdn_for_given_domainname(self):
        self.host_parser.mapping.add('sostestdomain.domain')
        line = 'let obfuscate soshost.sostestdomain.domain'
        _test = self.host_parser.parse_line(line)[0]
        self.assertFalse('soshost' in _test)
        self.assertFalse('sostestdomain' in _test)

    def test_hostname_filename_fqdn_substituted(self):
        fqdn = 'crashoverride.gibson.net'
        ob_fqdn = self.host_parser.mapping.add(fqdn)
        self.host_parser.generate_item_regexes()
        self.assertNotIn('gibson', ob_fqdn)
        _test = self.host_parser.parse_string_for_keys(f'messages-{fqdn}')
        self.assertEqual(_test, f'messages-{ob_fqdn}')
        # any other text before the known name makes a name of its own,
        # with no part of it left as written
        _test = self.host_parser.parse_string_for_keys(f'archive-{fqdn}')
        self.assertRegex(_test, r'^host\d+\.obfuscateddomain\d+\.net$')
        self.assertNotEqual(_test, ob_fqdn)
        _test = self.host_parser.parse_string_for_keys('crashoverride.log')
        self.assertEqual(_test, ob_fqdn.split('.')[0] + '.log')

    def test_hostname_filename_prefix_kept_in_names_only(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        gibson = parser.parse_line('gibson.ellingson.com')[0]
        for name, kept in (
                ('var/log/remote/messages-gibson.ellingson.com',
                 'var/log/remote/messages-'),
                ('messages_gibson.ellingson.com', 'messages_'),
                ('messages.gibson.ellingson.com', 'messages.'),
                ('Messages-gibson.ellingson.com', 'Messages-')):
            with self.subTest(name=name):
                self.assertEqual(parser.parse_string_for_keys(name),
                                 kept + gibson)
        # a new name after the word is allocated without it
        self.assertEqual(parser.scan_name('messages-cereal.ellingson.com'),
                         [('cereal.ellingson.com', 0)])
        cereal = parser.parse_string_for_keys(
            'messages-cereal.ellingson.com.log')
        self.assertEqual(cereal, 'messages-'
                         + parser.mapping.get('cereal.ellingson.com') + '.log')
        # only as a whole word at the start of a name in a loaded domain
        for name in ('oldmessages-gibson.ellingson.com',
                     'messagesgibson.ellingson.com'):
            self.assertNotIn('messages',
                             parser.parse_string_for_keys(name))
        for name in ('var/log/messages', 'messages-20240101.log',
                     'messages.log'):
            self.assertEqual(parser.parse_string_for_keys(name), name)
        # file content is not affected
        self.assertRegex(parser.parse_line('messages-gibson.ellingson.com')[0],
                         r'^host\d+\.obfuscateddomain0\.com$')

    def test_known_item_gets_its_stored_value_in_every_case(self):
        for parser, item in ((SoSKeywordParser(config={}), 'Ellingson'),
                             (SoSUsernameParser(config={}), 'ThePlague'),
                             (SoSHostnameParser({}), 'GIBSON')):
            with self.subTest(item=item):
                value = parser.mapping.add(item)
                parser.generate_item_regexes()
                keys = list(parser.mapping.dataset)
                line = f"{item} {item.lower()} {item.upper()} end\n"
                self.assertEqual(parser.parse_line(line)[0],
                                 f"{value} {value} {value} end\n")
                self.assertEqual(
                    parser.parse_string_for_keys(f"{item.lower()}-notes"),
                    f"{value}-notes")
                # no second value for another case of the item
                self.assertEqual(list(parser.mapping.dataset), keys)

    def test_known_item_lower_case_key_keeps_its_value(self):
        # a mapping file from before this rule holds both
        parser = SoSKeywordParser(config={'format': FORMAT, 'keyword_map': {
            'version': SoSKeywordMap.version,
            'entries': {'Ellingson': 'obfuscatedword0',
                        'ellingson': 'obfuscatedword1'}}})
        parser.generate_item_regexes()
        self.assertEqual(parser.parse_line('Ellingson ellingson\n')[0],
                         'obfuscatedword1 obfuscatedword1\n')

    def test_known_item_without_value_is_left_as_written(self):
        parser = SoSKeywordParser(config={})
        # a map that holds nothing is given no line to read
        value = parser.mapping.add('davinci')
        # a regex for an item the map never stored, as a prepper adds
        parser.mapping.add_regex_item('Ellingson')
        parser.mapping.generate_compiled_regexes()
        parser.mapping.ignore_matches = ['ellingson']
        self.assertEqual(parser.parse_line('ELLINGSON Ellingson\n'),
                         ('ELLINGSON Ellingson\n', 0))
        # nor beside an item with one
        self.assertEqual(parser.parse_line('Ellingson davinci\n'),
                         (f'Ellingson {value}\n', 1))
        self.assertEqual(list(parser.mapping.dataset), ['davinci'])

    def test_hostname_kept_short_names(self):
        self.assertEqual(SoSHostnameMap.skip_keys,
                         ['www', 'api', 'ldap', 'ldaps', 'localhost'])
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        domain = parser.mapping.get('ellingson.com')
        for word in parser.mapping.skip_keys:
            with self.subTest(word=word):
                self.assertEqual(
                    parser.parse_line(f'{word}.ellingson.com')[0],
                    f'{word}.{domain}')
        zero = parser.parse_line('zero.ellingson.com')[0]
        self.assertEqual(parser.parse_line('ldap ldaps www api zero')[0],
                         'ldap ldaps www api ' + zero.split('.')[0])
        self.assertTrue(all(word not in parser.mapping.hosts
                            for word in parser.mapping.skip_keys))
        # before a name that has a value, the word keeps that value, so the
        # two read as related wherever either is seen
        line = 'www.zero.ellingson.com zero.ellingson.com'
        self.assertEqual(parser.parse_line(line)[0], f'www.{zero} {zero}')
        self.assertEqual(parser.mapping.get('LDAP.ZERO.ELLINGSON.COM'),
                         f'ldap.{zero}'.upper())
        # before a name that has none, the rest is a domain, rebuilt from
        # the file
        lab = parser.mapping.get('ldap.lab.ellingson.com')
        self.assertRegex(lab, r'^ldap\.obfuscateddomain\d+\.com$')
        loaded = SoSHostnameMap(config=parser.mapping.export_section())
        self.assertEqual(loaded._domains, parser.mapping._domains)
        self.assertEqual(loaded.get('ldap.lab.ellingson.com'), lab)

    def test_hostname_match_edges_kept_for_known_name(self):
        # the '_' a match carries for word boundaries stays in the line,
        # whether the name is new or already known
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        for line in ('a_gibson.ellingson.com_b', 'a_gibson.ellingson.com_b',
                     'x _gibson.ellingson.com_ y'):
            out = parser.parse_line(line)[0]
            self.assertNotIn('gibson', out)
            self.assertEqual(out.replace(
                parser.mapping.get('gibson.ellingson.com'), 'NAME'),
                line.replace('gibson.ellingson.com', 'NAME'))
        zero = parser.parse_line('zero.ellingson.com')[0]
        self.assertEqual(
            parser.parse_string_for_keys('cereal_zero.ellingson.com_log'),
            f'cereal_{zero}_log')

    def test_hostname_containing_known_name_is_its_own_name(self):
        # whichever is seen first, a name that contains a known name gets
        # a value of its own, and no part of it is left as written
        names = ('plague-gibson.ellingson.com', 'labgibson.ellingson.com',
                 'cereal.gibson.ellingson.com', 'wwwgibson.ellingson.com')
        for order in (('gibson.ellingson.com',) + names,
                      names + ('gibson.ellingson.com',)):
            parser = SoSHostnameParser(config={})
            parser.mapping.add('ellingson.com')
            out = {name: parser.parse_line(name)[0] for name in order}
            for name in names:
                self.assertRegex(
                    out[name], r'^host\d+\.(host\d+\.)?obfuscateddomain\d+'
                               r'\.com$')
            self.assertEqual(len(set(out.values())), len(out))
            # the known name keeps the value it was first given
            self.assertEqual(parser.parse_line('gibson.ellingson.com')[0],
                             out['gibson.ellingson.com'])
        # with the host seen first, its short name after a hyphen is found
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        parser.parse_line('gibson.ellingson.com plague-gibson.ellingson.com')
        self.assertEqual(parser.parse_line('sosreport-gibson-2024')[0],
                         f"sosreport-{parser.mapping.get('gibson')}-2024")
        # as an allocation round gives them, a name under a host's is
        # written under its value, a common word as it is
        host = parser.mapping.get('gibson.ellingson.com')
        self.assertEqual(parser.parse_line('smtp.gibson.ellingson.com')[0],
                         f"smtp.{host}")
        self.assertRegex(parser.parse_line('cereal.gibson.ellingson.com')[0],
                         rf"^host\d+\.{re.escape(host)}$")

    def test_hostname_no_obfuscate_underscore(self):
        line = 'pam_env.so _why.not_'
        _test = self.host_parser.parse_line(line)[0]
        self.assertEqual(line, _test)

    def test_keyword_parser_valid_line(self):
        line = 'this is my foobar test line'
        _test = self.kw_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)

    def test_keyword_parser_fullword_only(self):
        line = 'notfoobar and foobars line'
        _test = self.kw_parser.parse_line(line)[0]
        self.assertEqual(line, _test)

    def test_keyword_parser_concurrently_changed(self):
        # a keyword self.kw_parser added in setUp reaches
        # self.kw_parser_none when its section is folded in, as what a
        # concurrent run wrote to the mapping file is
        _fold_in(self.kw_parser_none.mapping, self.kw_parser.mapping)
        line = 'this is my foobar test line'
        _test = self.kw_parser_none.parse_line(line)[0]
        self.assertNotEqual(line, _test)

    def test_ipv6_parser_strings(self):
        t1 = 'testing abcd:ef01::1234 as a compressed address'
        t2 = 'testing abcd:ef01::5678:1234 as a separate address'
        t3 = 'testing 2607:c540:8c00:3318::34/64 as another address'
        t4 = ('testing 2007:1234:5678:90ab:0987:6543:21fe:dcba as a full '
              'address')
        t1_test = self.ipv6_parser.parse_line(t1)[0]
        t2_test = self.ipv6_parser.parse_line(t2)[0]
        t3_test = self.ipv6_parser.parse_line(t3)[0]
        t4_test = self.ipv6_parser.parse_line(t4)[0]
        self.assertNotEqual(t1, t1_test,
                            f"Parser did not match and obfuscate '{t1}'")
        self.assertNotEqual(t2, t2_test,
                            f"Parser did not match and obfuscate '{t2}'")
        self.assertNotEqual(t3, t3_test,
                            f"Parser did not match and obfuscate '{t3}'")
        self.assertNotEqual(t4, t4_test,
                            f"Parser did not match and obfuscate '{t4}'")

    def test_ipv6_parser_uppercase_hex(self):
        line = 'testing 2001:DB8::ABCD as an uppercase address'
        _test = self.ipv6_parser.parse_line(line)[0]
        self.assertNotEqual(
            line, _test,
            f"Parser did not match and obfuscate '{line}'"
        )

    def test_ipv6_no_match_signature(self):
        modstr = '2D:4F:6E:55:4F:E8:5E:D2:D2:A3:73:62:AB:FD:F9:C5:A5:53:31:93'
        mod_test = self.ipv6_parser.parse_line(modstr)[0]
        self.assertEqual(modstr, mod_test,
                         "Parser matched module signature, and should not")

    def test_ipv6_no_match_log_false_positive(self):
        logln = ('Automatically imported trusted_ca::ca from trusted_ca/ca'
                 ' into production')
        log_test = self.ipv6_parser.parse_line(logln)[0]
        self.assertEqual(logln, log_test,
                         "IPv6 parser incorrectly matched a log line of"
                         "'trusted_ca::ca'")

    def test_ad_username(self):
        line = "DOMAIN\\myusername"
        _test = self.uname_parser.parse_line(line)[0]
        self.assertNotEqual(line, _test)

    def test_too_short_username(self):
        line = "but foo is too short username"
        _test = self.uname_parser.parse_line(line)[0]
        self.assertEqual(line, _test)

    def test_keyword_parser_all_keywords_obfuscated(self):
        for kw in ('alpha', 'beta', 'gamma'):
            self.kw_parser.mapping.add(kw)
        self.kw_parser.generate_item_regexes()
        line = 'alpha beta gamma all appear here'
        result = self.kw_parser.parse_line(line)[0]
        for kw in ('alpha', 'beta', 'gamma'):
            self.assertNotIn(kw, result,
                             f"Keyword '{kw}' was not obfuscated in: {result}")

    def test_keyword_parser_multiple_keywords_consistent(self):
        for kw in ('alpha', 'beta', 'gamma'):
            self.kw_parser.mapping.add(kw)
        self.kw_parser.generate_item_regexes()
        line = 'alpha beta gamma'
        first = self.kw_parser.parse_line(line)[0]
        second = self.kw_parser.parse_line(line)[0]
        self.assertEqual(first, second,
                         "Obfuscation was not consistent across calls")

    def test_username_parser_all_usernames_obfuscated(self):
        for name in ('alice', 'bobsmith', 'charlie'):
            self.uname_parser.mapping.add(name)
        line = 'alice bobsmith charlie were all logged in'
        result = self.uname_parser.parse_line(line)[0]
        for name in ('alice', 'bobsmith', 'charlie'):
            self.assertNotIn(name, result,
                             f"Username '{name}' was not obfuscated in:"
                             f" {result}")


class MatchSubstitutionTests(unittest.TestCase):
    """A match is replaced where the pattern found it and nowhere else in
    the line, and an address is found after a hyphen that ends another and
    before a slash that starts no prefix length."""

    def test_only_the_match_is_replaced(self):
        ip_parser = SoSIPParser(config={})
        fake = ip_parser.mapping.get('10.0.0.1')
        # the same digits inside a package version are not an address
        self.assertEqual(
            ip_parser.parse_line('pkg-2.10.0.0.1-3 from 10.0.0.1')[0],
            f'pkg-2.10.0.0.1-3 from {fake}')
        host_parser = SoSHostnameParser(config={})
        host_parser.mapping.add('example.com')
        cleaned = host_parser.parse_line(
            'ask gibson.example.com, not xexample.com')[0]
        self.assertTrue(cleaned.endswith(', not xexample.com'), cleaned)
        self.assertNotIn('gibson.example.com', cleaned)
        mac_parser = SoSMacParser(config={})
        line = 'link/ether 52:54:00:12:34:56 id=52:54:00:12:34:5'
        cleaned = mac_parser.parse_line(line)[0]
        self.assertTrue(cleaned.endswith(' id=52:54:00:12:34:5'), cleaned)
        self.assertNotIn('52:54:00:12:34:56', cleaned)

    def test_every_address_of_a_range_is_replaced(self):
        for parser, lines in (
                (SoSIPParser(config={}),
                 (('range 192.168.1.10-192.168.1.20', 2),
                  ('--src-range 10.9.8.7-10.9.8.70', 2),
                  ('10.0.0.1-10.0.0.2-10.0.0.3', 3),
                  ('10.1.1.1/24-10.1.1.9/24', 2),
                  # as OVN writes one, and strongSwan's two ends
                  ('exclude_ips="10.77.13.2..10.77.13.8"', 2),
                  ('10.77.13.9[CN=a]...203.0.113.77[CN=b]', 2))),
                (SoSIPv6Parser(config={}),
                 (('2001:db8::5-2001:db8::9', 2),
                  ('pool fd12:3456::10/64-fd12:3456::20/64', 2),
                  ('exclude_ips="2001:db8:77::2..2001:db8:77::8"', 2)))):
            for line, addresses in lines:
                with self.subTest(line=line):
                    found = [item for item, _ in parser.scan_line(line)]
                    self.assertEqual(len(found), addresses, found)
                    cleaned = parser.parse_line(line)[0]
                    for item in found:
                        self.assertNotIn(item.split('/')[0], cleaned)
                    self.assertEqual(cleaned.count('-'), line.count('-'))
                    # pass two finds them all with the map frozen
                    parser.mapping.run_pass.freeze()
                    self.assertEqual(parser.parse_line(line)[0], cleaned)
                    self.assertEqual(_thaw(parser.mapping), {})

    def test_an_ipv6_key_after_a_hyphen_is_replaced(self):
        parser = SoSIPv6Parser(config={})
        fake = parser.mapping.get('2001:db8::9')
        parser.mapping.run_pass.freeze()
        # the first address of the range is not one the map holds
        self.assertEqual(parser.parse_line('fe80::1-2001:db8::9')[0],
                         f'fe80::1-{fake}')

    def test_an_ipv6_range_is_taken_only_with_its_start(self):
        parser = SoSIPv6Parser(config={})
        for line, found in (
                ('addr:fd12::5-fd12::9 x', ['fd12::5', 'fd12::9']),
                # a start that is a field of a record, as chrony's gid is,
                # or the end of a longer run, is no address, nor its end
                ('chrony:x:992:fd12::5-fd12::9:/var', []),
                ('run x::fd12::5-fd12::9 x', [])):
            with self.subTest(line=line):
                self.assertEqual([item for item, _ in parser.scan_line(line)],
                                 found)
                cleaned = parser.parse_line(line)[0]
                self.assertEqual(cleaned == line, not found)

    def test_version_strings_are_not_ranges(self):
        parser = SoSIPParser(config={})
        for line in ('kernel-5.14.0-427.13.1.el9', 'v 1.2.3-4.5.6.7',
                     'host-10.3.3.3',
                     # nor are the first digits of a longer number an
                     # address's last
                     'build 9.2.0.20230414', 'serial 10.1.2.3456 x'):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])
                self.assertEqual(parser.parse_line(line), (line, 0))

    def test_slash_that_starts_no_prefix_length_ends_the_address(self):
        ip_parser = SoSIPParser(config={})
        for line, item in (('http://10.1.2.3/99/x', '10.1.2.3'),
                           ('http://192.168.50.77/8080/x', '192.168.50.77'),
                           ('GET 10.1.2.4/404.html', '10.1.2.4'),
                           ('net 192.168.5.0/255.255.255.0', '192.168.5.0'),
                           ('a 10.0.0.5/33 b', '10.0.0.5'),
                           ('route 10.7.0.0/16 via', '10.7.0.0/16'),
                           ('host 10.8.0.9/32.', '10.8.0.9/32')):
            with self.subTest(line=line):
                self.assertEqual(ip_parser.scan_line(line), [
                    (item, line.index(item))])
                self.assertNotIn(item, ip_parser.parse_line(line)[0])
        ipv6_parser = SoSIPv6Parser(config={})
        full = '2001:db8:77:14:5054:ff:fe12:3456'
        for line, item in (('at 2001:db8:a::6/443 x', '2001:db8:a::6'),
                           ('at 2001:db8:c::7/129', '2001:db8:c::7'),
                           ('net 2001:db8:b::/48 up', '2001:db8:b::/48'),
                           # nor is one of eight groups written in full cut
                           (f'inet6 {full}/64 scope', f'{full}/64'),
                           (f'GET /{full}/443/x', full)):
            with self.subTest(line=line):
                self.assertEqual(ipv6_parser.scan_line(line), [
                    (item, line.index(item))])
                self.assertNotIn(item, ipv6_parser.parse_line(line)[0])

    def test_an_address_after_another_and_a_slash_is_one_of_its_own(self):
        parser = SoSIPParser(config={})
        for line, items in (
                ('tunnel 10.77.70.1/10.77.70.2 up',
                 ('10.77.70.1', '10.77.70.2')),
                ('GET http://10.77.70.6/10.77.70.7/ks.cfg',
                 ('10.77.70.6', '10.77.70.7'))):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line),
                                 [(item, line.index(item)) for item in items])
                cleaned = parser.parse_line(line)[0]
                for item in items:
                    self.assertNotIn(item, cleaned)
        # and no /10 enters the map
        self.assertFalse([key for key in parser.mapping.dataset
                          if '/' in key])

    def test_a_version_is_only_looked_up(self):
        parser = SoSIPParser(config={})
        # ethtool -i, modinfo and the kernel's line of the same driver
        lines = ('version: 1.5.0.0-k-NAPI', 'version:        1.5.0.0-k-NAPI',
                 'kernel: VMware vmxnet3 virtual NIC driver - version '
                 '1.5.0.0-k-NAPI', 'firmware-version: 1.2.3.4',
                 'driver=1.2.3.5', 'release v4.5.6.7 out', 'x 1.2.3.6-rc1',
                 'pvscsi 1.0.7.0-k', '"Version" : "1.0.0.12",',
                 "{'driver_version': '12.8.0.10'}",
                 # where no version named it, a library's stays as well
                 '/usr/lib64/libfoo.so.1.5.0.0',
                 # as qede, bnx2x, bnxt_en, mpt3sas, ACPI, hpsa and
                 # dmidecode write their firmware's
                 'qede 0000:3b:00.0: Storm FW 8.37.7.0, Management FW '
                 '8.37.11.0 [eth0]', 'bnx2x 0000:01:00.0: fw 7.13.15.0',
                 'bnxt_en 0000:19:00.0: FW ver 218.0.219.13',
                 'mpt3sas_cm0: FWVersion(16.17.1.0), BiosVersion(8.37.0.0)',
                 'ACPI: BIOS version 2.12.1 rev 3.0.0.1',
                 'hpsa 0000:03:00.0: fw rev 7.00.0.0',
                 'firmware-version: mfw 8.37.7.0 storm 8.37.2.0',
                 'firmware-version: 218.0.219.13/pkg 21.85.21.92',
                 '\tFirmware Revision: 3.4.0.0',
                 # ibv_devinfo's, as bnxt_re and qedr write it
                 '\tfw_ver:\t\t\t\t218.0.219.13')
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])
        # an address of a network of hosts is never a version, nor one
        # before a hyphen and a word no driver's version ends in
        for line, item in (('Version    : 10.0.2.15', '10.0.2.15'),
                           ('snmp agent version 172.17.81.14', '172.17.81.14'),
                           ('"Firmware": "192.168.82.2"', '192.168.82.2'),
                           ('v100.64.80.10 up', '100.64.80.10'),
                           ('version 10.0.3.0/24', '10.0.3.0/24'),
                           ('copied to 10.77.80.9-k', '10.77.80.9'),
                           ('conn 203.0.113.5-to-office', '203.0.113.5'),
                           ('at 198.51.100.11-k8s-web-eth0',
                            '198.51.100.11'),
                           # and a word that ends in one that names a
                           # version names none
                           ('fw 10.0.2.15 up', '10.0.2.15'),
                           ('server 203.0.113.9 up', '203.0.113.9'),
                           ('prev 203.0.113.7 hop', '203.0.113.7'),
                           # nor a host's name that ends in 'fw', nor a
                           # match with a port, as no version has
                           ('server edge-fw 198.51.100.7:443 check',
                            '198.51.100.7'),
                           ('core-fw 198.51.100.8 dropped', '198.51.100.8'),
                           ('upstream_fw: 198.51.100.10', '198.51.100.10'),
                           ('server fw 203.0.113.9:443 check',
                            '203.0.113.9')):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line),
                                 [(item, line.index(item))])
        # an address the map knows is replaced there, and none is missed
        known = parser.mapping.get('198.51.100.15')
        net = parser.mapping.get('198.51.100.0/24')
        with _pass_two(self, parser):
            for line in lines:
                with self.subTest(line=line):
                    self.assertEqual(parser.parse_line(line), (line, 0))
            self.assertEqual(parser.parse_line('Version    : 198.51.100.15'),
                             (f"Version    : {known}", 1))
            self.assertEqual(parser.parse_line('at 198.51.100.15-k'),
                             (f"at {known}-k", 1))
            for line, value in (('version 198.51.100.0/24', net),
                                ('version 198.51.100.15/24',
                                 f"{known}/24")):
                with self.subTest(line=line):
                    self.assertEqual(parser.parse_line(line),
                                     (f"version {value}", 1))
        # the word is one of its own
        for line in ('subversion 10.0.2.16 x', 'dev 10.0.2.17 up'):
            with self.subTest(line=line):
                self.assertEqual([item for item, _ in parser.scan_line(line)],
                                 [line.split()[1]])

    def test_what_names_a_version_reads_the_same_backwards(self):
        parser = SoSIPParser(config={})

        def forwards(line, at):
            return parser._version_before.search(
                line, max(0, at - 64), at) is not None

        # a word cut by the first of the 64 characters, one that fills
        # them, and a '$' before a line's end
        for line, at, named in (('x' + 'version:' + ' ' * 56, 65, False),
                                (' version:' + ' ' * 56, 65, True),
                                ('version:' + ' ' * 56, 64, True),
                                ('x' * 60 + 'FWVersion(', 70, True),
                                ('edge-fw ' + ' ' * 57, 65, False),
                                ('v\n', 2, True), ('x', 0, False)):
            with self.subTest(line=line, at=at):
                self.assertEqual(forwards(line, at), named)
                self.assertEqual(parser._version_named(line, at), named)
        trash = ('version', 'VerSion', 'driver', 'firmware', 'revision',
                 'rev', 'ver', 'fw', 'MFW', 'storm', 'version(', '/pkg',
                 'v', 'V', '"', "'", ' ', '\t', '\n', ':', '=', '(', '/',
                 '-', '.', '_', '0', 'x', '\xe9', '\u017f', '\u212a')
        dice = random.Random(2600)
        for _ in range(400):
            words = [dice.choice(trash) for _ in range(dice.randint(1, 12))]
            words.insert(dice.randrange(len(words) + 1),
                         dice.choice('x ') * dice.randint(0, 70))
            line = ''.join(words)
            for at in range(len(line) + 1):
                self.assertEqual(parser._version_named(line, at),
                                 forwards(line, at), (line, at))

    def test_a_netmask_and_a_network_of_under_8_bits_are_kept(self):
        parser = SoSIPParser(config={})
        # OpenVPN's routes that cover the internet in two halves
        for line in ('route 0.0.0.0 128.0.0.0', 'route 128.0.0.0 128.0.0.0',
                     'ip route add 128.0.0.0/1 via 10.8.0.1',
                     'netmask 192.0.0.0 and 240.0.0.0 and 254.0.0.0',
                     'net 64.0.0.0/2 and 2.0.0.0/7', 'host 128.0.0.1 up'):
            with self.subTest(line=line):
                self.assertEqual(
                    [item for item, _ in parser.scan_line(line)],
                    [word for word in ('10.8.0.1', '128.0.0.1')
                     if word in line])


class WordItemBoundaryTests(unittest.TestCase):
    """Keywords and usernames are replaced as whole words whatever
    characters they are made of."""

    ITEMS = ('müller', '東京支社', 'c++', 'corp.', 'acme inc.', 'pass$',
             'gibson')

    def _parser(self, parser_cls, **kwargs):
        parser = parser_cls(config={}, **kwargs)
        for item in self.ITEMS:
            parser.mapping.add(item)
        parser.generate_item_regexes()
        return parser

    def test_a_keyword_after_a_java_define_is_replaced(self):
        parser = SoSKeywordParser(config={})
        for word in ('nightjar', 'nightjar-svc'):
            parser.mapping.get(word)
        parser.generate_item_regexes()
        word, svc = (parser.mapping.get('nightjar'),
                     parser.mapping.get('nightjar-svc'))
        for line, cleaned in (
                ('java -Dnightjar.db.host=db1 -jar app.jar',
                 f'java -D{word}.db.host=db1 -jar app.jar'),
                ('JAVA_OPTS="-Dnightjar-svc.port=8080"',
                 f'JAVA_OPTS="-D{svc}.port=8080"'),
                ('Environment=-Dfoo=1 -DNIGHTJAR.x',
                 f'Environment=-Dfoo=1 -D{word}.x')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line), (cleaned, 1))
        # only after a '-D' that starts a word, and before none
        for line in ('x -dnightjar y', 'a-Dnightjar', '-Dnightjars'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line), (line, 0))

    def test_a_hyphen_is_found_doubled_and_escaped(self):
        for strict in (False, True):
            hosts, users, words = (
                cls(config={}, strict_tokenisation=strict) for cls in (
                    SoSHostnameParser, SoSUsernameParser, SoSKeywordParser))
            hosts.mapping.add_domain('ellingson.com')
            host, gibson = (
                hosts.mapping.get(f"{name}.ellingson.com").split('.')[0]
                for name in ('plague-db01', 'gibson'))
            user, word, two = (users.mapping.get('crash-override'),
                               words.mapping.get('da-vinci-virus'),
                               words.mapping.get('garbage file'))
            for parser in (hosts, users, words):
                parser.generate_item_regexes()
            for line, cleaned in (
                    # as LVM names a volume group's volume, and as systemd
                    # escapes that or a '-'
                    ('/dev/mapper/rhel_plague--db01-root',
                     f'/dev/mapper/rhel_{host}-root'),
                    ('dev-mapper-rhel_PLAGUE\\x2d\\x2dDB01\\x2droot.device',
                     f'dev-mapper-rhel_{host}\\x2droot.device'),
                    ('dev-rhel_plague\\x2ddb01-root.device',
                     f'dev-rhel_{host}-root.device'),
                    ('/dev/rhel_plague-db01/root', f'/dev/rhel_{host}/root'),
                    # right after an escape
                    ('machine-qemu\\x2d1\\x2dgibson.scope',
                     f'machine-qemu\\x2d1\\x2d{gibson}.scope'),
                    ('x\\x2dgibson.ellingson.com',
                     f"x\\x2d{hosts.mapping.get('gibson.ellingson.com')}"),
                    ('user\\x2dcrash\\x2doverride.slice crash--override',
                     f'user\\x2d{user}.slice {user}'),
                    ('vg_da--vinci--virus-lv da\\x2dvinci\\x2dvirus',
                     f'vg_{word}-lv {word}'),
                    ('garbage--file garbage\\x2dfile', f'{two} {two}'),
                    # no such escape, no such name
                    ('plague---db01', 'plague---db01'),
                    ('plague\\\\x2ddb01', 'plague\\\\x2ddb01'),
                    ('xplague--db01 plague--db012',
                     'xplague--db01 plague--db012'),
                    ('--gibson-file', f'--{gibson}-file')):
                for parser in (hosts, users, words):
                    line = parser.parse_line(line)[0]
                with self.subTest(strict=strict, line=cleaned):
                    self.assertEqual(line, cleaned)
            self.assertEqual(
                hosts.parse_string_for_keys(
                    'by-id/dm-name-rhel_plague--db01-root'),
                f'by-id/dm-name-rhel_{host}-root')

    def test_a_word_after_a_color_is_found(self):
        for strict in (False, True):
            hosts, users = (cls(config={}, strict_tokenisation=strict)
                            for cls in (SoSHostnameParser, SoSUsernameParser))
            hosts.mapping.add_domain('ellingson.com')
            full = hosts.mapping.get('gibson.ellingson.com')
            user = users.mapping.get('dade')
            users.mapping.get('andy')
            for parser in (hosts, users):
                parser.generate_item_regexes()
            for line, cleaned in (
                    ('#033[32mdade#033[0m', f'#033[32m{user}#033[0m'),
                    ('\x1b[01;32mgibson\x1b[0m',
                     f"\x1b[01;32m{full.split('.')[0]}\x1b[0m"),
                    ('\\u001b[1mDADE\\u001b[m', f'\\u001b[1m{user}\\u001b[m'),
                    ('[38;5;12mgibson.ellingson.com', f'[38;5;12m{full}'),
                    ('#033[mgibson.ellingson.com', f'#033[m{full}'),
                    ('\x1b[mdade', f'\x1b[m{user}'),
                    # no such sequence
                    ('[mandy] a[0]mdade x1mdade', '[mandy] a[0]mdade x1mdade'),
                    ('[mgibson.ellingson.com]',
                     f"[{hosts.mapping.get('mgibson.ellingson.com')}]")):
                for parser in (hosts, users):
                    line = parser.parse_line(line)[0]
                with self.subTest(strict=strict, cleaned=cleaned):
                    self.assertEqual(line, cleaned)

    def test_items_with_letters_outside_ascii_are_replaced(self):
        for parser_cls in (SoSKeywordParser, SoSUsernameParser):
            parser = self._parser(parser_cls)
            fake = parser.mapping.get('müller')
            with self.subTest(parser=parser.name):
                self.assertEqual(
                    parser.parse_line('contact müller at ellingson')[0],
                    f'contact {fake} at ellingson')
                self.assertEqual(parser.parse_line('Müller, MÜLLER.')[0],
                                 f'{fake}, {fake}.')
                self.assertEqual(
                    parser.parse_line('東京支社 から')[0],
                    f"{parser.mapping.get('東京支社')} から")

    def test_items_that_end_in_punctuation_are_replaced(self):
        for strict in (False, True):
            parser = self._parser(SoSKeywordParser,
                                  strict_tokenisation=strict)
            words = parser.mapping
            for line, cleaned in (
                    ('written in c++ mostly',
                     f"written in {words.get('c++')} mostly"),
                    ('Corp. said, corp.', f"{words.get('corp.')} said, "
                                          f"{words.get('corp.')}"),
                    ('for Acme Inc. only',
                     f"for {words.get('acme inc.')} only"),
                    ('the pass$ word', f"the {words.get('pass$')} word")):
                with self.subTest(strict=strict, line=line):
                    self.assertEqual(parser.parse_line(line)[0], cleaned)

    def test_items_inside_a_longer_word_are_left(self):
        for strict in (False, True):
            parser = self._parser(SoSKeywordParser,
                                  strict_tokenisation=strict)
            fake = parser.mapping.get('gibson')
            with self.subTest(strict=strict):
                for line in ('c++x and xc++', 'corp.x', 'acme inc.x',
                             'gibsons gibson9 thegibson'):
                    self.assertEqual(parser.parse_line(line)[0], line)
                # an underscore or a hyphen does not join two words
                self.assertEqual(
                    parser.parse_line('gibson_x gibson-y x_gibson')[0],
                    f'{fake}_x {fake}-y x_{fake}')


class TokenIndexTests(unittest.TestCase):
    """Complex token-lookup items (hyphenated short names, keywords with a
    space) are found through their first token, and one split of a line
    serves every parser cleaning it.
    """

    HOSTS = ('crash-override', 'db-myhost', 'web_01', 'mail-relay-2')
    LINES = (
        'ping crash-override ok',
        'CRASH-OVERRIDE: up',
        'x-crash-override-y',
        'acrash-override',
        '%41crash-override',
        'crash-overrides crash-override.',
        '(db-myhost)', 'db-myhost:22', 'mydb-myhost', 'db_myhost',
        'vg_crash--override-lv', 'x\\x2dcrash\\x2doverride', 'a--db-myhost',
        'web_01 web_011 web_01_a', '-web_01',
        'mail-relay-2 mail-relay-20 mail-relay',
        'db crash override', 'no hosts here', '',
    )

    def _map(self, **kwargs):
        _map = SoSHostnameMap(**kwargs)
        for host in self.HOSTS:
            _map.add(host)
        _map.add('-leading')
        _map.generate_compiled_regexes()
        return _map

    def _substituted(self, _map, line, scan=False):
        # the items whose regex matches the line, which is what the parser
        # substitutes
        index = _map._index_complex
        if scan:
            _map._index_complex = False
        try:
            return {item for item, reg in _map.get_matched_items(line)
                    if reg.search(line)}
        finally:
            _map._index_complex = index

    def test_index_finds_what_the_scan_finds(self):
        _map = self._map()
        for line in self.LINES + ('a -leading b', 'x-leading'):
            self.assertEqual(self._substituted(_map, line),
                             self._substituted(_map, line, scan=True), line)

    def test_index_follows_items_added_after_init(self):
        _map = self._map()
        _map.add_regex_item('zero-cool')
        self.assertEqual(self._substituted(_map, 'is zero-cool here'),
                         {'zero-cool'})

    def test_basic_tokens_are_what_the_splitter_gives(self):
        splitter = SoSHostnameMap._token_split_re
        lines = [
            'Crash-Override.example.com runs crash_override', '', '   ',
            'caf\u00e9 na\u00efve \u00fcber-user \u4e2d\u6587host9',
            'tab\there\r\n', 'a', '0', '__init__', 'x' * 500 + ' y9',
            # bytes that were not UTF-8, as a file is read, and surrogates
            # no file gives
            '\udcff\udc80abc def', '\ud800lone \udfffend',
            # letters whose lower case is not one character, or is ASCII
            'I\u0307stanbul \u0130zmir \u212aelvin stra\u00dfe',
        ]
        razor = random.Random(1995)
        alphabet = 'abcXYZ019 -_.:/\u00e9\u00df\u0130\u212a\udc80\ud800\t'
        lines += [''.join(razor.choices(alphabet, k=razor.randint(0, 40)))
                  for _ in range(5000)]
        for line in lines:
            tokens = set(splitter.split(line.lower()))
            tokens.discard('')
            self.assertEqual(LineTokens(line).get(splitter), tokens,
                             repr(line))

    def test_a_long_lines_tokens_are_those_of_the_line_whole(self):
        # a long line's tokens are split from pieces of it, which give
        # those the line gives whole, under each splitter
        splitters = (SoSHostnameMap._token_split_re,
                     SoSHostnameMap._token_split_re_strict)
        razor = random.Random(1989)
        alphabet = 'ab9 ,"\t%2F#01\x1b[;m\\n-_.\u00e9\udc80'
        for _ in range(2000):
            line = ''.join(razor.choices(alphabet, k=razor.randint(0, 60)))
            whole = LineTokens(line)
            wanted = [whole.get(splitter) for splitter in splitters]
            for size in (1, 3, 8):
                with mock.patch('sos.cleaner.mappings._PIECE', size):
                    tokens = LineTokens(line)
                    self.assertEqual(
                        [tokens.get(splitter) for splitter in splitters],
                        wanted, repr((line, size)))

    def _fleet(self):
        """A map with more hosts under one first word than are looked
        for one by one, of several lengths, and a few under others"""
        _map = SoSHostnameMap()
        hosts = [f"node-{num:03}" for num in range(40)]
        hosts += ['node-a', 'node-7', 'node-007-b', 'node_x', 'nodes-1',
                  'no-de', 'gibson-1', 'gibson-2']
        # a first word that can overlap itself in a line
        hosts += [f"aa-{num}" for num in range(20)]
        for host in hosts:
            _map.add_regex_item(host)
        _map.generate_compiled_regexes()
        return _map

    FLEET_LINES = (
        'node-001 up', 'x node-001 node-039 node-a', 'NODE-010.',
        'nodenode-005 and node', 'node node node node-007-b node_x',
        'node-7 node-007 node-0071', 'node', 'node- 001', 'nodes-1 no-de',
        'gibson-1 node-020 gibson-2', 'a node-00', 'node-039node-038',
        'xaaa-7 aa-19 aa-190',
        ' '.join(['node'] * 30) + ' node-015', 'nothing here',
        ' '.join(f"word{num}" for num in range(60)) + ' node-033',
    )

    def test_large_group_index_finds_what_the_scan_finds(self):
        _map = self._fleet()
        for line in self.FLEET_LINES:
            self.assertEqual(self._substituted(_map, line),
                             self._substituted(_map, line, scan=True), line)
        self.assertEqual(
            self._substituted(_map, 'x node-001 node-039 node-a'),
            {'node-001', 'node-039', 'node-a'})

    def test_strict_maps_keep_scanning(self):
        # a strict boundary admits a match inside a token, after %XX
        for _map in (self._map(strict_tokenisation=True),
                     SoSKeywordMap(strict_tokenisation=True)):
            _map.add('ad-min')
            _map.generate_compiled_regexes()
            self.assertFalse(_map._index_complex)
            self.assertIn('ad-min', self._substituted(_map, 'x%41ad-min'))

    def test_shared_claims_give_the_same_line(self):
        parsers = [SoSHostnameParser({}), SoSKeywordParser({}),
                   SoSUsernameParser({})]
        hosts, words, users = (p.mapping for p in parsers)
        hosts.add('example.com')
        for line in ('crash-override.example.com', 'db-myhost.example.com'):
            parsers[0].parse_line(line)
        words.add('pump-up the-jam')
        users.add('acid-burn')
        for p in parsers:
            p.generate_item_regexes()
        for line in ('crash-override.example.com runs crash-override',
                     'db-myhost.example.com acid-burn pump-up the-jam',
                     'ACID-BURN on crash-override:22', 'nothing'):
            alone = line
            claims = LineClaims(line, LineTokens(line))
            for p in parsers:
                alone = p.parse_line(alone)[0]
                p.claim_line(claims)
            shared = claims.text()
            self.assertEqual(shared, alone)
            self.assertNotIn('crash-override', shared.lower())
            self.assertNotIn('acid-burn', shared.lower())

    def test_a_stage_that_finds_nothing_claims_nothing(self):
        # a stage's items may come one by one, and none may come: the
        # claims are then never asked, which is most stages on most lines
        parsers = [SoSHostnameParser({}), SoSKeywordParser({}),
                   SoSUsernameParser({}), SoSIPParser({}), SoSMacParser({}),
                   SoSIPv6Parser({})]
        parsers[0].mapping.add('example.com')
        parsers[0].parse_line('crash-override.example.com')
        parsers[1].mapping.add('the-jam')
        for p in parsers:
            p.generate_item_regexes()
        for line, jam_is_pumping in (
                ('nothing to see in 10.0 or 1.2.3', False),
                ('crash-override up', True),
                ('the-jam at 10.0.0.1', True)):
            with self.subTest(line=line), \
                    mock.patch.object(
                        LineClaims, 'claim', autospec=True,
                        side_effect=LineClaims.claim) as claim, \
                    mock.patch.object(
                        LineClaims, 'claim_over', autospec=True,
                        side_effect=LineClaims.claim_over) as over:
                claims = LineClaims(line, LineTokens(line))
                for p in parsers:
                    p.claim_line(claims)
                self.assertEqual(claim.called or over.called, jam_is_pumping)

    def test_an_address_after_a_known_short_name_is_replaced(self):
        hosts = SoSHostnameParser({})
        hosts.mapping.add('example.com')
        _frozen(self, hosts, 'web-1.example.com')
        ips = _frozen(self, SoSIPParser({}), 'inet 10.20.30.71/24')
        name = hosts.mapping.known('web-1')
        address = ips.mapping.known('10.20.30.71')
        self.assertIsNotNone(name)
        # the address stands after a dot that follows a digit, where the
        # name as read is no label the address is looked up after
        for line, cleaned in (
                ('peer web-1.10.20.30.71 up', f"peer {name}.{address} up"),
                ('web-1.10.20.30.71.data', f"{name}.{address}.data"),
                ('pkg-1.10.20.30.71', 'pkg-1.10.20.30.71')):
            with self.subTest(line=line):
                claims = LineClaims(line, LineTokens(line))
                for parser in (hosts, ips):
                    parser.claim_line(claims)
                self.assertEqual(claims.text(), cleaned)

    def test_an_address_after_a_name_is_noted_unless_a_version(self):
        ips = SoSIPParser({})
        for line, noted in (
                ('remote/jumpbox.81.169.9.12.log',
                 [('81.169.9.12', 15, 'jumpbox')]),
                ('remote/Jumpbox.Ellingson.com.81.169.9.13.log',
                 [('81.169.9.13', 29, 'jumpbox.ellingson.com')]),
                ('peer web-1.10.20.30.71:514', [('10.20.30.71', 11, 'web-1')]),
                ('libibverbs.so.1.12.34.0',
                 [('1.12.34.0', 14, 'libibverbs.so')]),
                # the tail of a longer run of numbers, an OID's or a
                # reversed address
                ('a.1.2.3.4.5', []), ('1.2.3.4.5.6.7.8', []),
                ('jumpbox.12.2.0.1.0', []), ('x.4.3.2.1.in-addr.arpa', []),
                # written as a version, before the name too
                ('jumpbox.5.14.0.1-rc1', []), ('jumpbox.1.7.0.0-k', []),
                ('firmware-version: jumpbox.5.14.0.1', []),
                ('"Version" : "jumpbox.1.0.0.12"', []),
                ('iwl1000-firmware-1:jumpbox.39.31.5.1-119.fc34', [])):
            with self.subTest(line=line):
                self.assertEqual(list(ips.scan_noted(line)), noted)
                # none is an item of the round
                self.assertEqual(ips.scan_line(line), [])
        # an address a line names alone is
        line = 'peer 81.169.9.12 jumpbox.81.169.9.14'
        self.assertEqual(ips.scan_line(line), [('81.169.9.12', 5)])
        self.assertEqual(list(ips.scan_noted(line)),
                         [('81.169.9.14', 25, 'jumpbox')])
        # nor in a file the parser skips, as pass two cleans it
        with ips.looking_up_only():
            self.assertEqual(list(ips.scan_noted('jumpbox.81.169.9.12')), [])

    def test_an_address_after_a_host_name_the_round_missed_is_a_miss(self):
        hosts = SoSHostnameParser({})
        hosts.mapping.add('ellingson.com')
        _frozen(self, hosts, 'jumpbox.ellingson.com proxy.ellingson.com')
        ips = _frozen(self, SoSIPParser({}), 'inet 10.20.30.71/24')
        for line, missed in (
                ('remote/jumpbox.81.169.9.12.log', True),
                # in the open tail of the full name's value
                ('remote/jumpbox.ellingson.com.81.169.9.12.log', True),
                ('remote/jumpbox.10.20.30.71.log', False),
                ('proxy.81.169.9.12', False),
                # HeldWords replaces the held name, which is no host's here
                ('proxy.ellingson.com is proxy.81.169.9.12', False),
                ('jumpbox.5.14.0.1-rc1', False),
                ('libfoo.so.81.169.9.12', False)):
            with self.subTest(line=line):
                claims = LineClaims(line, LineTokens(line))
                for parser in (hosts, ips):
                    parser.claim_line(claims)
                self.assertEqual(dict(ips.mapping.misses),
                                 {'81.169.9.12': ''} if missed else {})
                ips.mapping.misses.clear()


class LineClaimsTests(unittest.TestCase):
    """A span is free of the claims on a line up to where each ends, and
    in a claim's open tail."""

    def test_a_span_is_free_from_where_a_claim_ends(self):
        claims = LineClaims('cereal killer at the gibson')
        claims.claim([(0, 5, 'X')], owner='p')
        self.assertTrue(claims.free(5, 8))
        self.assertFalse(claims.free(4, 8))

    def test_a_span_that_starts_in_an_open_tail_is_free(self):
        claims = LineClaims('host0.example.com.cereal killer')
        claims.claim([(0, 18, 'host0.example.com.', 11)], owner='p')
        self.assertTrue(claims.free(12, 18))
        self.assertTrue(claims.free(11, 20))
        self.assertFalse(claims.free(10, 20))
        self.assertFalse(claims.free(5, 8))


class StrictTokenisationTests(unittest.TestCase):
    """Tests for the --strict-tokenisation feature.

    Covers the split regex, word-boundary regex, hostname-map token
    lookup, and end-to-end parser behaviour.
    """

    def setUp(self):

        # Keyword maps -- use_token_lookup=True, match_full_words_only=True
        self.kw_strict = SoSKeywordMap(strict_tokenisation=True)
        self.kw_nonstrict = SoSKeywordMap(strict_tokenisation=False)
        for m in (self.kw_strict, self.kw_nonstrict):
            m.add('secret')
            m.generate_compiled_regexes()

        # Hostname maps -- use_token_lookup=True,
        # match_full_words_only=True
        self.host_strict = SoSHostnameMap(strict_tokenisation=True)
        self.host_nonstrict = SoSHostnameMap(
            strict_tokenisation=False)
        for m in (self.host_strict, self.host_nonstrict):
            m.add('secret.example.com')
            m.generate_compiled_regexes()

        # Parsers
        self.kw_parser_strict = SoSKeywordParser(
            config={}, strict_tokenisation=True)
        self.kw_parser_strict.mapping.add('secret')
        self.kw_parser_strict.generate_item_regexes()

        self.kw_parser_nonstrict = SoSKeywordParser(
            config={}, strict_tokenisation=False)
        self.kw_parser_nonstrict.mapping.add('secret')
        self.kw_parser_nonstrict.generate_item_regexes()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _split_tokens(self, line):
        """Return the non-empty tokens from _token_split_re_strict on line."""
        return (set(self.kw_strict._token_split_re_strict.split(line.lower()))
                - {''})

    # ------------------------------------------------------------------
    # A. _token_split_re_strict : does strict tokenisation work well?
    # ------------------------------------------------------------------

    def test_a_name_after_a_literal_percent_is_found(self):
        """A sudoers group, as '%dade', is found though the strict split
        takes '%da' for an escape: a name that starts with two hex
        digits is still a token of the basic split."""
        users = SoSUsernameParser(config={}, strict_tokenisation=True)
        for name in ('dade', 'eddie'):
            users.mapping.add(name)
        users.generate_item_regexes()
        hosts = SoSHostnameParser(config={}, strict_tokenisation=True)
        hosts.mapping.add('acidburn.ellingson.com')
        hosts.generate_item_regexes()
        sudoers_jam = (
            (users, '%dade ALL=(ALL) ALL', 'dade'),
            (users, '%eddie ALL=(ALL) NOPASSWD: ALL', 'eddie'),
            (users, '%2Fdade%2F', 'dade'),
            (hosts, '%acidburn ALL=(ALL) ALL', 'acidburn'))
        for parser, line, name in sudoers_jam:
            with self.subTest(line=line):
                self.assertEqual(
                    parser.parse_line(line, LineTokens(line))[0],
                    line.replace(name, parser.mapping.get(name)))

    def test_strict_split_uri_percent_encoded(self):
        """URI percent-encoded boundary (%20) isolates the adjacent token."""
        self.assertIn('secret', self._split_tokens('%20secret%20'))

    def test_names_after_an_escape_are_replaced_when_strict(self):
        for strict in (False, True):
            parsers = [SoSUsernameParser(config={},
                                         strict_tokenisation=strict),
                       SoSKeywordParser(config={},
                                        strict_tokenisation=strict),
                       SoSHostnameParser(config={},
                                         strict_tokenisation=strict)]
            for parser, item in zip(parsers, ('dade', 'ellingson',
                                              'nfs-vault02.example.com')):
                parser.mapping.add(item)
                parser.generate_item_regexes()
            line = ('mnt %2Fdade%2F #011ellingson %2F%2Fnfs-vault02%2F '
                    'administrator')
            for parser in parsers:
                line = parser.parse_line(line)[0]
            with self.subTest(strict=strict):
                found = [word for word in ('dade', 'ellingson', 'vault02')
                         if word in line]
                self.assertEqual(found, [] if strict else
                                 ['dade', 'ellingson', 'vault02'])
                self.assertIn('administrator', line)

    def test_names_after_a_backslash_escape_are_replaced(self):
        for strict in (False, True):
            users = SoSUsernameParser(config={}, strict_tokenisation=strict)
            names = SoSHostnameParser(config={}, strict_tokenisation=strict)
            for item in ('zerocool', 'nikon'):
                users.mapping.add(item)
            for item in ('ellingson.com', 'razor.ellingson.com', 'gibson'):
                names.mapping.add(item)
            for parser in (users, names):
                parser.generate_item_regexes()
            # JSON as a container log writes it
            line = ('{"log":"one\\ngibson login: \\tzerocool\\nrazor.'
                    'ellingson.com\\r\\nellingson.com\\u0027s",'
                    '"user":"ELLINGSON\\nikon","raw":"\\\\ngibson"}')
            with self.subTest(strict=strict):
                self.assertEqual(
                    [item for item, _ in names.scan_line(
                        line + ' \\nnewhost.ellingson.com')],
                    ['newhost.ellingson.com'])
                for parser in (users, names):
                    line = parser.parse_line(line)[0]
                get = names.mapping.get
                self.assertEqual(
                    line,
                    f'{{"log":"one\\n{get("gibson")} login: '
                    f'\\t{users.mapping.get("zerocool")}'
                    f'\\n{get("razor.ellingson.com")}'
                    f'\\r\\n{get("ellingson.com")}\\u0027s",'
                    f'"user":"ELLINGSON\\{users.mapping.get("nikon")}",'
                    f'"raw":"\\\\ngibson"}}')

    def test_the_pattern_for_a_line_finds_what_the_plain_one_does(self):
        names = SoSHostnameParser(config={})
        plain = names.plain_pattern

        def spans(pattern, line):
            return [tuple(match.span(group)
                          for group in range(plain.groups + 1))
                    for match in pattern.finditer(line)]

        lines = ['ip_gibson.example.com', '_msdcs.example.com',
                 'a__b.example.com', '__init__.py.example.com', 'x_.y_.com',
                 '\u00e9_razor.example.com', '\u0131_blade.example.com',
                 'kernel.org_', 'foo-_bar.example.com', '_.a_b',
                 'id_rollerblades.ellingson.com:443 _nikon.ellingson.com']
        # and at the bounds of a name's length and its last label's
        for size in (199, 200, 201):
            lines += [f"{'a' * size}.com", f"x_{'b' * size}.com",
                      f"_{'c' * size}.example.com"]
        for size in (63, 64):
            lines += [f"gibson.{'z' * size}", f"id_gibson.{'z' * size}_"]
        dice = random.Random(1995)
        lines += [''.join(dice.choice('aZ09-._ :/\u00e9\u0131')
                          for _ in range(dice.randint(1, 30)))
                  for _ in range(5000)]
        # long runs of a name's characters
        lines += [''.join(dice.choice('aaaaaaaa0-...__ ')
                          for _ in range(dice.randint(150, 320)))
                  for _ in range(500)]
        self.assertEqual([line for line in lines
                          if spans(names._pattern(line), line) !=
                          spans(plain, line)], [])

    def test_strict_split_rsyslog_decimal_009(self):
        """rsyslog #009 (TAB) is recognised as a split boundary."""
        self.assertIn('secret', self._split_tokens('#009secret#009'))

    def test_strict_split_corrupted_ansi_prefix(self):
        """Corrupted ANSI b;N;Nm at a word boundary isolates the token."""
        self.assertIn('secret', self._split_tokens('b;1;32msecret b;0m'))

    def test_strict_split_real_ansi_prefix(self):
        """Real ESC-based ANSI sequence is recognised as a split boundary."""
        self.assertIn('secret',
                      self._split_tokens('\x1b[1;32msecret\x1b[0m'))

    def test_strict_split_no_false_split_blob10m(self):
        """'blob10m' must not be split: b+digits+m without ';' is not ANSI."""
        toks = self._split_tokens('blob10m')
        self.assertIn('blob10m', toks,
                      "'blob10m' should remain a single token")
        self.assertNotIn('10m', toks,
                         "False split detected inside 'blob10m'")

    # ------------------------------------------------------------------
    # B. Word-boundary regex (_regex_dict per-item pattern)
    # ------------------------------------------------------------------

    def test_strict_wb_regex_matches_after_uri_encoded(self):
        """Strict mode matches a keyword immediately after a %XX sequence."""
        reg = self.kw_strict._regex_dict['secret']
        self.assertRegex('%20secret%20', reg)

    def test_strict_wb_regex_matches_after_rsyslog_decimal(self):
        """Strict mode matches a keyword immediately after a #NNN sequence."""
        reg = self.kw_strict._regex_dict['secret']
        self.assertRegex('#009secret', reg)

    def test_strict_wb_regex_matches_after_corrupted_ansi(self):
        """Strict mode matches a keyword after a corrupted ANSI B;N;Nm."""
        reg = self.kw_strict._regex_dict['secret']
        self.assertRegex('B;1;32msecret B;0m', reg)

    def test_strict_lookup_finds_a_word_before_a_corrupted_ansi(self):
        """Strict mode finds a keyword, or a host name, right before a
        corrupted ANSI B;N;Nm, which lower case joins to the word."""
        for mapping, line, item in (
                (self.kw_strict, 'B;1;32msecretB;0m up', 'secret'),
                (self.kw_strict, 'is secretB;1;32m', 'secret'),
                (self.host_strict, 'at secret.example.comB;0m',
                 'secret.example.com')):
            with self.subTest(line=line):
                found = dict(mapping.get_matched_items(line))
                self.assertIn(item, found)
                self.assertTrue(found[item].search(line))
        self.assertNotIn('secret', dict(
            self.kw_nonstrict.get_matched_items('is secretB;1;32m')))

    def test_strict_wb_regex_matches_after_real_ansi(self):
        """Strict mode matches a keyword after a real ESC ANSI sequence."""
        reg = self.kw_strict._regex_dict['secret']
        self.assertRegex('\x1b[32msecret', reg)

    def test_both_modes_match_plain_space_boundary(self):
        """Both modes match a keyword delimited by plain spaces."""
        reg_s = self.kw_strict._regex_dict['secret']
        reg_n = self.kw_nonstrict._regex_dict['secret']
        self.assertRegex(' secret ', reg_s)
        self.assertRegex(' secret ', reg_n)

    def test_both_modes_no_match_embedded_in_word(self):
        """Neither mode matches a keyword embedded in an alphanumeric word."""
        reg_s = self.kw_strict._regex_dict['secret']
        reg_n = self.kw_nonstrict._regex_dict['secret']
        self.assertNotRegex('notsecrethere', reg_s)
        self.assertNotRegex('notsecrethere', reg_n)

    # ------------------------------------------------------------------
    # C. Hostname map token lookup
    # ------------------------------------------------------------------

    def test_strict_hostname_token_lookup_uri_encoded(self):
        """Strict mode finds a short hostname immediately after a %XX
        sequence, and its regex matches there; non-strict mode does not,
        matching the plain word-boundary regex it substitutes with."""
        line = '%22secret%20'
        strict = dict(self.host_strict.get_matched_items(line))
        self.assertIn('secret', strict,
                      'token lookup should find a hostname preceded by %XX '
                      'in strict mode')
        self.assertTrue(strict['secret'].search(line))
        nonstrict = dict(self.host_nonstrict.get_matched_items(line))
        self.assertNotIn('secret', nonstrict)

    def test_both_modes_hostname_token_lookup_plain_boundary(self):
        """Both modes find a hostname at a plain word boundary."""
        for _map in (self.host_strict, self.host_nonstrict):
            found = dict(_map.get_matched_items('secret.example.com '))
            self.assertIn('secret', found)
            self.assertTrue(found['secret'].search('secret.example.com '))

    # ------------------------------------------------------------------
    # D. Parser integration (end-to-end)
    # ------------------------------------------------------------------

    def test_kw_parser_strict_obfuscates_plain_keyword(self):
        """Keyword parser (strict) obfuscates a space-delimited keyword."""
        result, count = self.kw_parser_strict.parse_line('the secret is here')
        self.assertGreater(count, 0)
        self.assertNotIn('secret', result)

    def test_kw_parser_strict_no_false_positive_embedded(self):
        """Keyword parser (strict) does not obfuscate a keyword in a word."""
        result, count = self.kw_parser_strict.parse_line('supersecretpassword')
        self.assertEqual(count, 0)
        self.assertEqual(result, 'supersecretpassword')

    def test_kw_parser_obfuscation_consistent_across_modes(self):
        """Plain keyword is removed in both strict and non-strict mode."""
        line = 'the secret is here'
        rs, _ = self.kw_parser_strict.parse_line(line)
        rn, _ = self.kw_parser_nonstrict.parse_line(line)
        self.assertNotIn('secret', rs)
        self.assertNotIn('secret', rn)


class KnownItemSubstitutionTests(unittest.TestCase):
    """Known items are replaced where they stand in the line as read"""

    @staticmethod
    def _parser(pairs):
        parser = SoSHostnameParser(config={})
        for item, value in pairs.items():
            parser.mapping.insert_to_dataset(item, value)
            # as pairs made by an earlier release may be: a key that is
            # also another key's value gets no regex of its own today
            parser.mapping._regexes_made.add(item)
        parser.mapping.generate_compiled_regexes()
        return parser

    def test_value_just_written_is_not_searched(self):
        parser = self._parser({'gibson': 'razor', 'razor': 'blade'})
        # in a report sos clean has not cleaned, 'razor' as it stands is a
        # real item: only the value written where 'gibson' stood is not
        parser.mapping.run_pass.values_real = True
        self.assertEqual(parser.parse_line('gibson and razor')[0],
                         'razor and blade')
        self.assertEqual(parser.parse_string_for_keys('gibson_razor.log'),
                         'razor_blade.log')
        # in one it has, 'razor' is taken for the value it equals
        parser.mapping.run_pass.values_real = False
        self.assertEqual(parser.parse_line('gibson and razor')[0],
                         'razor and razor')

    def test_overlapping_items_are_settled_by_length_then_name(self):
        parser = self._parser({'zero-cool': 'word1', 'cool-zero': 'word2',
                               'cool-zero-cool': 'word3', 'zero': 'word4'})
        for line, cleaned, count in (
                # the same length: by name
                ('zero-cool-zero', 'word4-word2', 2),
                # the longest first
                ('cool-zero-cool-zero', 'word3-word4', 2),
                ('zero cool-zero', 'word4 word2', 2),
                ('nothing here', 'nothing here', 0)):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line), (cleaned, count))

    def test_one_item_is_replaced_every_time_it_stands(self):
        parser = self._parser({'gibson': r'ra\1zor'})
        self.assertEqual(parser.parse_line('gibson Gibson xgibson'),
                         (r'ra\1zor ra\1zor xgibson', 2))


class SkippedFileTests(unittest.TestCase):
    """A file a parser skips by its own list still has the items its map
    holds replaced, by lookup alone; a file the user names with
    --skip-cleaning-files is left as it is, content and name."""

    FILES = {
        'etc/yum.repos.d/acme.repo':
            'baseurl=http://10.20.30.40/repo\nproxy=http://10.20.30.41:3128\n',
        'sos_commands/dnf/dnf_-C_repolist_--verbose':
            'Repo-baseurl : http://10.20.30.40/repo\n'
            'Repo-mirrors : http://10.20.30.42/mirrors\n',
        'sos_commands/dnf/dnf_list_installed':
            'libreoffice-core.x86_64  1:6.4.7.2-5.el8  @10.20.30.40\n',
        'installed-rpms': 'libreoffice-core-6.4.7.2-5.el8.x86_64\n',
        'etc/dnsmasq.conf': 'dhcp-range=fd12:3456:789a::10,fd12:3456:789a::9\n'
                            'server=fd12:3456:789a::1\n',
        'sos_commands/networking/ip_-6_addr':
            'inet6 fd12:3456:789a::1/64 scope global\n',
        'var/log/packaging.log': 'fetched from 10.20.30.41 version 9.8.7.6\n',
        'etc/myapp/10.20.30.40.conf': 'peer 10.20.30.40\n',
    }

    def test_known_items_are_replaced_in_files_skipped_by_a_parser(self):
        _, parsers, cleaned = _clean_in_place(self, self.FILES)
        ips = parsers['ip_map'].mapping
        ipv6 = parsers['ipv6_map'].mapping
        repo, proxy = ips.get('10.20.30.40'), ips.get('10.20.30.41')
        # the repolist is no package list: an address only it has is
        # found there
        self.assertEqual(
            cleaned['sos_commands/dnf/dnf_-C_repolist_--verbose'],
            f"Repo-baseurl : http://{repo}/repo\n"
            f"Repo-mirrors : http://{ips.get('10.20.30.42')}/mirrors\n")
        # in a package list, a version is no address, and a known address
        # is still one
        self.assertEqual(
            cleaned['sos_commands/dnf/dnf_list_installed'],
            f"libreoffice-core.x86_64  1:6.4.7.2-5.el8  @{repo}\n")
        self.assertEqual(cleaned['installed-rpms'],
                         self.FILES['installed-rpms'])
        self.assertEqual(cleaned['var/log/packaging.log'],
                         f"fetched from {proxy} version 9.8.7.6\n")
        self.assertNotIn('6.4.7.2', ips.dataset)
        self.assertNotIn('9.8.7.6', ips.dataset)
        # a host known with its prefix length is known without it; one no
        # other file holds is left as written, as nothing is allocated here
        self.assertEqual(
            cleaned['etc/dnsmasq.conf'],
            "dhcp-range=fd12:3456:789a::10,fd12:3456:789a::9\n"
            f"server={ipv6.known('fd12:3456:789a::1')}\n")
        self.assertNotIn('fd12:3456:789a::10', ipv6.dataset)

    def test_a_file_the_user_names_is_left_as_it_is(self):
        _, parsers, cleaned = _clean_in_place(
            self, self.FILES,
            skip_cleaning_files=['etc/myapp/*', 'installed-rpms'])
        fake = parsers['ip_map'].mapping.get('10.20.30.40')
        self.assertEqual(cleaned['etc/myapp/10.20.30.40.conf'],
                         'peer 10.20.30.40\n')
        self.assertEqual(cleaned['etc/yum.repos.d/acme.repo'].split('\n')[0],
                         f"baseurl=http://{fake}/repo")
        self.assertEqual(cleaned['installed-rpms'],
                         self.FILES['installed-rpms'])

    def test_no_miss_and_no_remembered_answer_from_a_skipped_file(self):
        parser = SoSIPParser(config={})
        parser.parse_line('inet 10.20.30.40/24')
        _frozen(self, parser)
        parser.remember()
        with parser.looking_up_only():
            self.assertEqual(
                parser.parse_line('pkg 6.4.7.2 from 10.20.30.40')[0],
                f"pkg 6.4.7.2 from {parser.mapping.get('10.20.30.40')}")
        self.assertEqual(parser.mapping.misses, {})
        # the same text in a file the parser cleans is a miss
        parser.mapping.run_pass.miss_context = 'var/log/messages'
        parser.parse_line('peer 6.4.7.2')
        self.assertEqual(parser.mapping.misses,
                         {'6.4.7.2': 'var/log/messages'})

    def test_anchored_ignores(self):
        parser = SoSIPParser(config={})
        for kept in ('8.8.8.8', '8.8.4.4', '1.1.1.1', '1.0.0.1', '127.0.0.5',
                     '169.254.1.1', '0.0.0.0', '224.0.0.251', '1.2.3.4'):
            with self.subTest(kept=kept):
                self.assertEqual(parser.parse_line(f"dns {kept} up")[0],
                                 f"dns {kept} up")
        for real in ('8.8.8.85', '8.8.4.45', '1.2.3.5', '1.2.3.45',
                     '1.10.20.30'):
            with self.subTest(real=real):
                self.assertNotIn(real, parser.parse_line(f"at {real} up")[0])
        # the stock openssl.cnf: its example address, then OIDs under it
        for line in ('# testoid1=1.2.3.4', 'tsa_policy1 = 1.2.3.4.1',
                     'tsa_policy2 = 1.2.3.4.5.6'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)

    def test_localhost_is_kept_only_as_itself(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        domain = parser.mapping.get('ellingson.com')
        self.assertEqual(parser.parse_line('localhost.ellingson.com')[0],
                         f"localhost.{domain}")
        cleaned = parser.parse_line('localhost-db.ellingson.com')[0]
        self.assertTrue(cleaned.startswith('host'))
        self.assertTrue(cleaned.endswith(f".{domain}"))
        self.assertEqual(parser.parse_line('ping localhost')[0],
                         'ping localhost')
        self.assertNotIn('localhost', parser.mapping.dataset)

    def test_names_joined_with_underscores(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        fqdn = parser.parse_line('gibson.ellingson.com')[0]
        domain = parser.mapping.get('ellingson.com')
        _frozen(self, parser)
        for line, cleaned in (
                ('cert gibson_ellingson_com.pem',
                 f"cert {fqdn.replace('.', '_')}.pem"),
                ('cert gibson_ellingson_com-key.pem',
                 f"cert {fqdn.replace('.', '_')}-key.pem"),
                ('x_GIBSON_ELLINGSON_COM y',
                 f"x_{fqdn.replace('.', '_')} y"),
                ('realm ellingson_com', f"realm {domain.replace('.', '_')}"),
                ('net_ipv4_conf_all_com', 'net_ipv4_conf_all_com'),
                ('zz_ellingson_community', 'zz_ellingson_community')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
        for name in ('ssl-build/gibson_ellingson_com',
                     'certs/gibson_ellingson_com-key.pem'):
            with self.subTest(name=name):
                self.assertEqual(parser.parse_string_for_keys(name),
                                 name.replace('gibson_ellingson_com',
                                              fqdn.replace('.', '_')))
        self.assertEqual(parser.mapping.misses, {})

    def test_names_joined_escaped_and_reversed(self):
        parser = SoSHostnameParser(config={})
        for domain in ('ellingson.com', 'plaguecorp.net'):
            parser.mapping.add_item(domain, 'domain')
        fqdn = parser.parse_line('razor-blade.ellingson.com')[0]
        domain = parser.mapping.get('ellingson.com')
        plague = parser.mapping.get('plaguecorp.net')
        _frozen(self, parser)
        org, tld = domain.split('.')
        for line, cleaned in (
                # Kubernetes and OpenShift resource names
                ('secret x-ellingson-com-tls',
                 f"secret x-{org}-{tld}-tls"),
                ('wildcard-apps-ellingson-com',
                 f"wildcard-apps-{org}-{tld}"),
                ('router-razor-blade-ellingson-com',
                 f"router-{fqdn.replace('.', '-')}"),
                # a pattern
                (r'acl ^razor-blade\.ellingson\.com$',
                 f"acl ^{fqdn.replace('.', chr(92) + '.')}$"),
                (r'key razor-blade\.ellingson\.com-key\.pem',
                 f"key {fqdn.replace('.', chr(92) + '.')}-key\\.pem"),
                # a pattern in a JSON string
                (r'"^razor-blade\\.ellingson\\.com$"',
                 f'"^{fqdn.replace(".", chr(92) * 2 + ".")}$"'),
                # from the top-level domain
                ('at com.ellingson.app.Main', f"at {tld}.{org}.app.Main"),
                ('iqn.2021-08.net.plaguecorp:storage',
                 f"iqn.2021-08.{'.'.join(reversed(plague.split('.')))}"
                 ':storage'),
                # in any case, and in a line that is not ASCII
                ('at COM.Ellingson.App', f"at {tld}.{org}.App"),
                ('at com.ellingson.été',
                 f"at {tld}.{org}.été"),
                # a joined form and a reversed one that overlap: the
                # one that starts first stands, and the next is free
                ('com.ellingson_com.ellingson',
                 f"{tld}.{org}_{tld}.{org}"),
                # what is no name the map knows stays, as does the
                # organization's label in no context of its own
                ('my-net and example-com and x-com', 'my-net and '
                 'example-com and x-com'),
                ('com.example.app and org.ellingson',
                 'com.example.app and org.ellingson')):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
        self.assertEqual(parser.mapping.misses, {})

    def test_a_sysctl_key_is_no_reversed_domain(self):
        parser = SoSHostnameParser(config={})
        for domain in ('core.net', 'ipv4.net', 'raid.dev'):
            parser.mapping.add_item(domain, 'domain')
        core = parser.mapping.get('core.net')
        _frozen(self, parser)
        # as sysctl -a writes them and a file of /etc/sysctl.d sets them
        for line in ('net.core.somaxconn = 4096', 'net.ipv4.ip_forward=1',
                     '-net.core.netdev_max_backlog = 5000',
                     'dev.raid.speed_limit_min = 1000'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)
        # elsewhere, as in a Java package's name, it is the domain's
        self.assertEqual(parser.parse_line('at net.core.app.Main')[0],
                         f"at {'.'.join(reversed(core.split('.')))}.app.Main")
        self.assertEqual(parser.mapping.misses, {})

    def test_the_longest_reversed_domain_is_found_in_any_case(self):
        names = SoSHostnameMap()
        for domain in ('ellingson0.com', 'ellingson1.com',
                       'sub.ellingson0.com', 'plague.net'):
            names.add_item(domain, 'domain')
        line = ('at COM.Ellingson0.sub.App, net.com.ellingson1 and '
                'com.ellingson1-x, org.ellingson0')
        on_the_floor = {
            line[start:end]: domain
            for start, end, domain in ReversedDomains(names).find(line)}
        # the longest from where a label starts, in any case
        self.assertEqual(on_the_floor, {
            'COM.Ellingson0.sub': 'sub.ellingson0.com',
            'com.ellingson1': 'ellingson1.com'})

    def test_a_domain_with_an_empty_label_starts_no_reversed_domain(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        # as an older map holds it, or a name the preppers did not strip
        parser.mapping.add('razor.ellingson.com.')
        name = parser.mapping.get('razor.ellingson.com')
        self.assertEqual(parser.parse_line('(x) .y and razor.ellingson.com'),
                         (f"(x) .y and {name}", 1))
        org, tld = parser.mapping.get('ellingson.com').split('.')
        self.assertEqual(parser.parse_line('at com.ellingson.app')[0],
                         f"at {tld}.{org}.app")

    def test_names_that_hold_an_underscore_are_found_whole(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_item('ellingson.com', 'domain')
        for name in ('cereal_01.ellingson.com', 'cereal_01'):
            parser.mapping.add(name)
        line = 'up cereal_01.ellingson.com, as CEREAL_01.ELLINGSON.COM'
        self.assertEqual([line[start:end] for start, end, _
                          in UnderscoreNames(parser.mapping).find(line)],
                         ['cereal_01.ellingson.com',
                          'CEREAL_01.ELLINGSON.COM'])
        # pass one finds nothing to give a value to
        self.assertEqual(parser.scan_line(line), [])
        _frozen(self, parser)
        fqdn = parser.mapping.get('cereal_01.ellingson.com')
        self.assertEqual(parser.parse_line(line)[0],
                         f"up {fqdn}, as {fqdn.upper()}")
        self.assertEqual(parser.parse_line('ssh ip_cereal_01.ellingson.com')
                         [0], 'ssh ip_cereal_01.ellingson.com'.replace(
                             'cereal_01.ellingson.com', fqdn))
        self.assertEqual(parser.mapping.misses, {})

    def test_a_name_right_after_a_name_and_an_underscore_is_found_whole(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_item('ellingson.com', 'domain')
        lines = ('iqn.1995-09.com.ellingson_razor-01.corp.ellingson.com',
                 'blade.ellingson.com_plague.corp.ellingson.com')
        # the '_' after the first name is where the next one starts, so
        # pass one finds it from its first label
        found = [[item for item, _ in parser.scan_line(line)]
                 for line in lines]
        self.assertEqual(found, [['razor-01.corp.ellingson.com'],
                                 ['blade.ellingson.com',
                                  'plague.corp.ellingson.com']])
        for item in found[0] + found[1]:
            parser.mapping.get(item)
        _frozen(self, parser)
        mapping = parser.mapping
        domain = '.'.join(reversed(mapping.get('ellingson.com').split('.')))
        self.assertEqual(
            [parser.parse_line(line)[0] for line in lines],
            [f"iqn.1995-09.{domain}_"
             f"{mapping.get('razor-01.corp.ellingson.com')}",
             f"{mapping.get('blade.ellingson.com')}_"
             f"{mapping.get('plague.corp.ellingson.com')}"])
        self.assertEqual(mapping.misses, {})

    def test_a_known_name_holding_an_underscore_stays_whole_after_a_name(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_item('ellingson.com', 'domain')
        parser.mapping.add_item('lan', 'domain')
        parser.mapping.add('web.cereal_01.ellingson.com')
        lines = ('blade.ellingson.com_web.cereal_01.ellingson.com',
                 'razor.lan_=1')
        # the name after the '_' is the known one, not one from the '_'
        # on, and a name right before '_=' is a setting's
        self.assertEqual([[item for item, _ in parser.scan_line(line)]
                          for line in lines],
                         [['blade.ellingson.com'], []])
        parser.mapping.get('blade.ellingson.com')
        _frozen(self, parser)
        mapping = parser.mapping
        self.assertEqual(
            [parser.parse_line(line)[0] for line in lines],
            [f"{mapping.get('blade.ellingson.com')}_"
             f"{mapping.get('web.cereal_01.ellingson.com')}",
             'razor.lan_=1'])
        self.assertEqual(mapping.misses, {})

    def test_a_version_is_not_looked_up_as_an_address(self):
        parser = SoSIPParser(config={})
        # an RPM epoch, as a package list has it, makes a version look like
        # one out of the files skipped
        parser.parse_line('fw.noarch  1:39.31.5.1-119.fc34  @anaconda')
        parser.parse_line('inet 10.20.30.40/24')
        _frozen(self, parser)
        fake = parser.mapping.get('10.20.30.40')
        version = parser.mapping.get('39.31.5.1')
        # elsewhere, the value it was given stands for it after a hyphen,
        # as a known address's does
        self.assertEqual(parser.parse_line('fw-39.31.5.1-119.fc34')[0],
                         f"fw-{version}-119.fc34")
        with parser.looking_up_only():
            for line, cleaned in (
                    ('fw.noarch  1:39.31.5.1-119.fc34  @anaconda',
                     'fw.noarch  1:39.31.5.1-119.fc34  @anaconda'),
                    ('fw-39.31.5.1-119.fc34.noarch',
                     'fw-39.31.5.1-119.fc34.noarch'),
                    ('baseurl=http://10.20.30.40/repo',
                     f"baseurl=http://{fake}/repo")):
                with self.subTest(line=line):
                    self.assertEqual(parser.parse_line(line)[0], cleaned)
        # out of the file skipped, what a hyphen and a digit follow is an
        # address again
        self.assertEqual(
            parser.parse_line('fw.noarch  1:39.31.5.1-119.fc34  @anaconda')[0],
            f"fw.noarch  1:{parser.mapping.get('39.31.5.1')}-119.fc34  "
            "@anaconda")

    def test_a_version_after_a_packages_epoch_gets_no_value(self):
        parser = SoSIPParser(config={})
        for line in ('Installed: iwl1000-firmware-1:39.31.5.1-119.fc34',
                     'qemu-kvm-17:8.2.0.1-11.el9_4.x86_64',
                     'peer web-2:203.0.113.5 up'):
            parser.parse_line(line)
        _frozen(self, parser)
        self.assertNotIn('39.31.5.1', parser.mapping.dataset)
        self.assertNotIn('8.2.0.1', parser.mapping.dataset)
        # with no release after it, a run after a name and a number is an
        # address
        self.assertIn('203.0.113.5', parser.mapping.dataset)
        line = 'Installed: iwl100-firmware-39.31.5.1-119.fc34.noarch'
        self.assertEqual(parser.parse_line(line)[0], line)

    def test_an_unknown_mac_keeps_its_case(self):
        parser = SoSMacParser(config={})
        parser.parse_line('link/ether 52:54:00:12:34:56 brd')
        _frozen(self, parser)
        line = 'link/ether 52:54:00:12:34:56 brd FF:FF:FF:FF:FF:FF'
        self.assertTrue(parser.parse_line(line)[0].endswith(
            ' brd FF:FF:FF:FF:FF:FF'))
        signature = 'sig 30:B7:9D:BA:C3:E9:91:8A:'
        with parser.looking_up_only():
            self.assertEqual(parser.parse_line(signature)[0], signature)


class MustStayTests(_ArchiveFixture, unittest.TestCase):
    """Text that only looks like an item stays as written: records,
    versions, identifiers, times, scopes and device addresses, beside the
    items of the same report that are cleaned."""

    KNOWN = (('hostname_map', 'crash-override.example.com'),
             ('ip_map', '10.0.0.5'),
             ('ipv6_map', '2a02:1234:5678:9abc::5'),
             ('mac_map', '52:54:00:12:34:56'),
             ('username_map', 'zerocool'),
             ('keyword_map', 'acidburn'))
    POSITIVE = {
        'sos_commands/networking/ip_addr':
            'inet 10.0.0.5/24 brd 10.0.0.255 scope global eth0\n'
            'inet6 2a02:1234:5678:9abc::5/64 scope global\n'
            'link/ether 52:54:00:12:34:56 brd ff:ff:ff:ff:ff:ff\n',
        'etc/hosts': '10.0.0.1 crash-override.example.com crash-override\n',
        'sos_commands/host/hostname': 'crash-override.example.com\n',
        'sos_commands/login/lastlog_-u_1000-60000':
            'Username Port From Latest\nzerocool pts/0 10.0.0.9 Mon\n',
    }
    STAY = {
        'sos_commands/getent/getent_passwd': (
            'root:x:0:0:root:/root:/bin/bash',
            'bin:x:1:1:bin:/bin:/sbin/nologin',
            'dbus:x:81:81:System message bus:/:/sbin/nologin',
            'chrony:x:992:987::/var/lib/chrony:/sbin/nologin',
            'polkitd:x:114:114::/var/lib/polkit-1:/sbin/nologin',
            'systemd-oom:x:999:999:systemd Userspace OOM Killer:/:'
            '/usr/sbin/nologin',
            'nobody:x:65534:65534:Kernel Overflow User:/:/sbin/nologin',
            'avahi:x:70:70:Avahi mDNS/DNS-SD Stack:/var/run/avahi-daemon:'
            '/sbin/nologin',
            'cafe:x:4294967294:4294967294::/:/sbin/nologin',
            'dead:x:bad:beef::/:/sbin/nologin',
        ),
        'etc/group': ('wheel:x:10:', 'kvm:x:36:qemu', 'docker:x:988:',
                      'ace:x:173:', 'fad:x:1:2:3'),
        'etc/shadow': ('root:!locked::0:99999:7:::',
                       'bin:*:19820:0:99999:7:::',
                       'chrony:!!:19820::::::',
                       'abc:*:19820:0:99999:7:::',
                       'beef:!*:19820::::::'),
        'etc/gshadow': ('wheel:::', 'kvm:!::qemu', 'add:!::'),
        'installed-rpms': (
            'kernel-5.14.0-427.13.1.el9_4.x86_64  Mon 01 Jan 2024 10:15:01',
            'openssl-libs-3.0.7-27.el9.x86_64',
            'glibc-2.34-100.el9_4.2.x86_64',
        ),
        'var/log/versions.log': (
            'Linux version 5.14.0-427.13.1.el9_4.x86_64 #1 SMP',
            'package 1:openssl-1.1.1k-9.el8_7.x86_64 and '
            'qemu-kvm-17:8.2.0-11.el9_4',
            'ii  libc6:amd64  2.35-0ubuntu3.8  amd64  GNU C Library',
            'ii  libssl3:amd64  1:3.0.2-0ubuntu1.15  amd64',
            'firmware-version: 22.31.1014 (MT_0000000359)',
            'bios_version 2.19.1 and release 1.2:abcd::1',
            'version 2.4.1-3.el9 build 10:2.4.1, epoch 2:1.0',
        ),
        'var/log/ids.log': (
            '1.3.6.1.4.1.311.21.8.1234567.7654321.1.2',
            'Extended Key Usage 1.3.6.1.5.5.7.3.1',
            'iso.3.6.1.2.1.1.3.0 = Timeticks: (12345) 0:02:03.45',
            'UUID=3e6f1b2a-9c4d-4e8f-a1b2-c3d4e5f60718 / xfs defaults 0 0',
            'ARRAY /dev/md0 metadata=1.2 '
            'UUID=4a3b2c1d:5e6f7a8b:9c0d1e2f:3a4b5c6d',
            'machine-id 0123456789abcdef0123456789abcdef',
            'LV UUID ZD2xYv-f5bN-PzqR-9z8h-3Hc0-TtV1-3eX1Yp',
            'sha1: da39a3ee5e6b4b0d3255bfef95601890afd80709',
            'MD5:3c:5a:7b:91:aa:bb:cc:dd:ee:ff:00:11:22:33:44:55 key',
            'SHA256:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU root',
        ),
        'var/log/times.log': (
            '2026-11-17 20:25:11,957 INFO: [cleaner] started',
            'at 12:34:56.789 and 12:34:56:789 then 23:59:59',
            'uptime 10:15:01 up 3 days, load 0.15',
            'Elapsed 1:18.36 and duration 01:02:03:04',
            '[  123.456789] usb 1-1: new high-speed USB device number 2',
            'Timestamp: 2026-11-17T20:25:11+00:00 or 20:25:11.957Z',
        ),
        'var/log/scopes.log': (
            '0::/system.slice/sshd.service',
            '12:cpuset:/',
            '1:name=systemd:/user.slice/user-1000.slice/session-2.scope',
            'std::vector<std::string>::iterator and std::cout',
            'SomeFuncUsed::ADiffFunc and boost::asio::ip::tcp::socket',
            'Foo::Bar() at ceph::buffer::list::iterator',
            'OLD-AUID="unset" AUID="unset" and unset HISTFILE',
        ),
        'var/log/devices.log': (
            '0000:3b:00.0 Ethernet controller [0200]: Intel E810-C '
            '[8086:1592] (rev 02)',
            '00:1f.6 Ethernet controller: Intel Corporation',
            '[0:0:0:0]    disk    ATA      Samsung SSD 860  4B6Q  /dev/sda',
            'scsi 2:0:0:0: Direct-Access     ATA  ST1000DM003  CC45',
            'Bus 001 Device 002: ID 8087:0024 Intel Corp. Hub',
            'pci 0000:00:02.0: [8086:9a49] type 00 class 0x030000',
            'PCI_SLOT_NAME=0000:3b:00.1',
            'link/ether 00:00:00:00:00:00 brd ff:ff:ff:ff:ff:ff',
            'inet6 ::1/128 scope host and inet 127.0.0.1/8 and 0.0.0.0',
            'Listen [::]:443 and ports 22:tcp, ssh:22, 8080:80, ratio 16:9',
        ),
    }

    def _lines(self):
        return [line for lines in self.STAY.values() for line in lines]

    def test_no_parser_finds_an_item_in_a_line(self):
        workdir = _workdir(self)
        cleaner = self._cleaner(workdir, known=self.KNOWN)
        cleaner.generate_parser_item_regexes()
        lines = self._lines()
        for parser in cleaner.parsers:
            for line in lines:
                with self.subTest(parser=parser.name, line=line):
                    self.assertEqual(parser.scan_line(line), [])
            with _pass_two(self, parser):
                for line in lines:
                    with self.subTest(parser=parser.name, line=line):
                        self.assertEqual(parser.parse_line(line)[0], line)

    def test_a_cleaned_report_keeps_every_line(self):
        files = {name: ''.join(f"{line}\n" for line in lines)
                 for name, lines in self.STAY.items()}
        for name, content in self.POSITIVE.items():
            files[name] = files.get(name, '') + content
        cleaner, _, cleaned = _clean_in_place(self, files,
                                              domains=['example.com'])
        self.assertFalse(cleaner.incomplete)
        for name, lines in self.STAY.items():
            out = cleaned[name].splitlines()
            for line in lines:
                with self.subTest(name=name, line=line):
                    self.assertIn(line, out)
        replaced = ''.join(cleaned[name] for name in self.POSITIVE)
        for item in ('10.0.0.5', '2a02:1234', '52:54:00:12', 'zerocool',
                     'crash-override'):
            self.assertNotIn(item, replaced)
