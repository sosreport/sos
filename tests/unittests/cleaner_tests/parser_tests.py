# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import unittest
from os.path import join

import sos.policies
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.mac_parser import SoSMacParser
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.keyword_map import SoSKeywordMap


class CleanerParserTests(unittest.TestCase):

    def setUp(self):
        workdir = join(sos.policies.load().get_tmp_dir(None),
                       'sos_avocado_testing')
        self.ip_parser = SoSIPParser(config={}, workdir=workdir)
        self.ipv6_parser = SoSIPv6Parser(config={}, workdir=workdir)
        self.mac_parser = SoSMacParser(config={}, workdir=workdir)
        self.host_parser = SoSHostnameParser(config={}, workdir=workdir)
        self.host_parser.mapping.add('foobar.com')
        self.kw_parser = SoSKeywordParser(config={}, workdir=workdir)
        self.kw_parser.mapping.add('foobar')
        self.kw_parser_none = SoSKeywordParser(config={}, workdir=workdir)
        self.kw_parser.generate_item_regexes()
        self.uname_parser = SoSUsernameParser(config={}, workdir=workdir)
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
        fake = self.ip_parser.mapping.add('10.73.3.1')
        line = f'addr {fake} up'
        _test, _count = self.ip_parser.parse_line(line)
        self.assertEqual(line, _test)
        self.assertNotIn(fake.split('/')[0], self.ip_parser.mapping.dataset)

    def test_ip_parser_filename_boundary(self):
        self.ip_parser.mapping.add('10.73.0.1')
        for name in ('ip_neigh_10.73.0.100', 'ip_neigh_110.73.0.1',
                     'ip_neigh_1.10.73.0.1'):
            self.assertEqual(self.ip_parser.parse_string_for_keys(name),
                             name)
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
        _test = self.host_parser.parse_string_for_keys('crashoverride.log')
        self.assertEqual(_test, ob_fqdn.split('.')[0] + '.log')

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
        # a change done to self.kw_parser in setUp will be loaded by
        # self.kw_parser_none as well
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


class StrictTokenisationTests(unittest.TestCase):
    """Tests for the --strict-tokenisation feature.

    Covers the split regex, word-boundary regex, hostname-map
    compiled_search, and end-to-end parser behaviour.
    """

    def setUp(self):
        workdir = join(sos.policies.load().get_tmp_dir(None),
                       'sos_strict_testing')

        # Keyword maps -- use_token_lookup=True, match_full_words_only=True
        self.kw_strict = SoSKeywordMap(workdir, strict_tokenisation=True)
        self.kw_nonstrict = SoSKeywordMap(workdir, strict_tokenisation=False)
        for m in (self.kw_strict, self.kw_nonstrict):
            m.add('secret')
            m.generate_compiled_regexes()

        # Hostname maps -- use_token_lookup with strict_token_lookup,
        # match_full_words_only=True
        self.host_strict = SoSHostnameMap(workdir, strict_tokenisation=True)
        self.host_nonstrict = SoSHostnameMap(
            workdir, strict_tokenisation=False)
        for m in (self.host_strict, self.host_nonstrict):
            m.add('secret.example.com')
            m.generate_compiled_regexes()

        # Parsers
        self.kw_parser_strict = SoSKeywordParser(
            config={}, workdir=workdir, strict_tokenisation=True)
        self.kw_parser_strict.mapping.add('secret')
        self.kw_parser_strict.generate_item_regexes()

        self.kw_parser_nonstrict = SoSKeywordParser(
            config={}, workdir=workdir, strict_tokenisation=False)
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

    def test_strict_split_uri_percent_encoded(self):
        """URI percent-encoded boundary (%20) isolates the adjacent token."""
        self.assertIn('secret', self._split_tokens('%20secret%20'))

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
