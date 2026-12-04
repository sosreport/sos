# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import json
import os
import tarfile
import tempfile
import threading
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.engine import MANIFEST
from sos.cleaner.engine.context import RunOptions, RunResults
from sos.cleaner.engine.harvest import PrepPaths, harvest_node
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.finders.cut_login_names import CutLoginNames
from sos.cleaner.finders.cut_user_names import CutUserNames
from sos.cleaner.preppers import SoSPrepper
from sos.cleaner.preppers.hostname import HostnamePrepper
from sos.cleaner.preppers.ip import IPPrepper
from sos.cleaner.preppers.keywords import KeywordPrepper
from sos.cleaner.preppers.usernames import UsernamePrepper
from sos.cleaner.archives.sos import SoSReportArchive
from sos.cleaner.engine.prep import Prepping, get_preppers, prep_material
from sos.options import SoSOptions
from tests.unittests.cleaner_tests.cleaner_utils import (_clean_in_place,
                                                         _globbed,
                                                         _in_place_cleaner,
                                                         _stub_report,
                                                         _workdir, _write_tree)


class PrepperTests(unittest.TestCase):
    """
    Ensure that the translations for different parser/mapping methods are
    working
    """

    def setUp(self):
        self.prepper = SoSPrepper(SoSOptions())
        self.archive = SoSReportArchive(
            archive_path='tests/test_data/'
                         'sosreport-cleanertest-2021-08-03-qpkxdid.tar.xz',
            keep_binary_files=[],
            tmpdir='/tmp',
            treat_certificates='obfuscate'
        )
        self.host_prepper = HostnamePrepper(SoSOptions(domains=[]))
        self.ipv4_prepper = IPPrepper(SoSOptions())

    def test_parser_method_translation(self):
        self.assertEqual([],
                         self.prepper.get_parser_file_list('hostname', None))

    def test_mapping_method_translation(self):
        self.assertEqual([], self.prepper.get_items_for_map('foobar', None))

    def test_hostname_prepper_map_items(self):
        self.assertEqual(
            ['cleanertest'],
            self.host_prepper.get_items_for_map('hostname', self.archive)
        )

    def test_hostname_prepper_etc_hosts_short_name_in_items(self):
        """Short hostnames from /etc/hosts must appear in items so that
        mapping.add() is called and self.hosts is populated, allowing proper
        obfuscation."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/hosts':
                    return ('192.168.1.100 other.example.com otherhost\n'
                            '10.0.0.1 shortonly\n')
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertIn('otherhost', items,
                      'Short hostname from /etc/hosts must be in items')
        self.assertIn('shortonly', items,
                      'Short-name-only /etc/hosts entry must be in items')

    def _host_items(self, files, **kwargs):
        prepper = HostnamePrepper(SoSOptions(domains=[]))
        return prepper, prepper.get_items_for_map(
            'hostname', _stub_report(files, **kwargs))

    def test_own_name_is_not_what_a_failed_command_printed(self):
        prepper, items = self._host_items({
            'sos_commands/host/hostname_-f':
                'hostname: Name or service not known\n',
            'sos_commands/host/hostname': 'plague01\n',
            'etc/hostname': 'plague01.ellingson.example\n',
        })
        self.assertEqual(prepper.local_hostnames,
                         ['plague01', 'ellingson.example',
                          'plague01.ellingson.example'])
        self.assertEqual(items, prepper.local_hostnames)
        # the first to be seeded, so the first to be numbered
        self.assertEqual(prepper.sort_items('hostname', items + ['acid']),
                         ['plague01', 'ellingson.example',
                          'plague01.ellingson.example', 'acid'])

    def test_own_name_sources_are_read_as_one_name(self):
        for content, names in (
                ('gibson.ellingson.example\n',
                 ['gibson', 'ellingson.example', 'gibson.ellingson.example']),
                ('gibson.ellingson.example.',
                 ['gibson', 'ellingson.example', 'gibson.ellingson.example']),
                ('gibson\n', ['gibson']),
                ('localhost\n', []),
                ('localhost.localdomain\n', []),
                ('10.0.0.5\n', []),
                ('', [])):
            with self.subTest(content=content):
                prepper, items = self._host_items(
                    {'sos_commands/host/hostname_-f': content})
                self.assertEqual(items, names)
                self.assertEqual(prepper.local_hostnames, names)

    def test_own_name_without_the_host_plugin_is_the_kernels(self):
        uname = 'sos_commands/kernel/uname_-a'
        proc = 'proc/sys/kernel/hostname'
        linux = 'Linux {} 6.1.0-1 #1 SMP x86_64 GNU/Linux\n'.format
        plague = ['plague01', 'ellingson.example',
                  'plague01.ellingson.example']
        for files, names in (
                ({uname: linux(plague[2])}, plague),
                ({proc: f"{plague[2]}\n"}, plague),
                ({uname: linux('localhost'), proc: f"{plague[2]}\n"}, plague),
                ({uname: linux('plague01')}, ['plague01']),
                ({uname: linux('localhost.localdomain')}, []),
                ({uname: 'uname: command not found'}, []),
                ({uname: '\n', proc: ''}, []),
                # only where no file gives the name
                ({'etc/hostname': 'gibson\n', uname: linux(plague[2])},
                 ['gibson'])):
            with self.subTest(files=files):
                prepper, items = self._host_items(files)
                self.assertEqual(items, names)
                self.assertEqual(prepper.local_hostnames, names)
        _, items = self._host_items(
            {'data/insights_commands/uname_-a': linux('plague01')},
            is_insights=True)
        self.assertEqual(items, ['plague01'])

    def test_own_domain_is_loaded_whole_for_its_label(self):
        # with no search domain, as systemd-resolved writes 'search .'. A
        # domain under a country's second level is loaded whole, so that
        # co.uk is never a domain of its own
        for name, domain in (('gibson.ellingson.com', 'ellingson.com'),
                             ('web01.lon.acme.co.uk', 'acme.co.uk'),
                             ('db.ellingson.com.au', 'ellingson.com.au'),
                             ('web01.lon.gibson.example', 'gibson.example'),
                             ('a.b.c.razor.de', 'razor.de'),
                             ('gibson.co.uk', None),
                             ('laptop.redhat.com', None)):
            with self.subTest(name=name):
                prepper, items = self._host_items({
                    'sos_commands/host/hostname_-f': name,
                    'etc/resolv.conf': 'nameserver 127.0.0.53\nsearch .\n'})
                self.assertEqual(
                    items, [name.split('.', maxsplit=1)[0]] +
                    ([domain] if domain else []) + [name])
                self.assertEqual(domain in prepper.domains['hostname'],
                                 domain is not None)
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.com')
        parser.mapping.add('gibson.ellingson.com')
        parser.generate_item_regexes()
        org = parser.mapping.get('ellingson')
        self.assertEqual(parser.parse_line('ellingson.repo')[0],
                         f"{org}.repo")

    def test_hosts_file_gives_the_names_of_real_hosts(self):
        _, items = self._host_items({'etc/hosts': (
            # a host's own name beside the loopback names
            '127.0.0.1 plague01.ellingson.example plague01 localhost '
            'localhost.localdomain localhost4\n'
            '127.0.1.1 nikon\n'
            '::1 ip6-localhost ip6-loopback cereal\n'
            'ff02::1 ip6-allnodes\n'
            # a comment that names localhost drops nothing
            '10.0.0.7 joey.ellingson.example joey # not localhost\n'
            'fe80::1%eth0 phreak\n'
            # a block list of other people's names
            '0.0.0.0 static.adnet.example update.adnet.example\n'
            ':: metrics.adnet.example\n'
            # the name first, and no address at all
            'acidburn 10.0.0.5\n'
            'just some words\n'
            '# 10.0.0.9 commented.ellingson.example\n'
            '10.0.0.8 10.0.0.9 razor\n'
            # a name of two labels, which the map takes for a domain
            '10.0.0.10 crashpad.lan\n'
            # the services an OpenShift node's resolver names
            '172.30.12.34 image-registry.openshift-image-registry.svc '
            'image-registry.openshift-image-registry.svc.cluster.local '
            '# openshift-generated-node-resolver\n'
        )})
        self.assertEqual(items, [
            'plague01.ellingson.example', 'plague01', 'nikon', 'cereal',
            'joey.ellingson.example', 'joey', 'phreak', 'razor',
            'crashpad.lan', 'crashpad'])

    def test_a_public_name_of_two_labels_gives_no_short_name(self):
        _, items = self._host_items({
            'etc/hosts': '140.82.112.3 github.com\n'
                         '10.77.1.20 quay.io\n'
                         '10.77.1.12 pbx.lan printer.local\n'})
        for name in ('github.com', 'quay.io', 'pbx', 'printer'):
            self.assertIn(name, items)
        for label in ('github', 'quay'):
            self.assertNotIn(label, items)

    def test_a_name_with_a_trailing_dot_is_given_without_it(self):
        _, items = self._host_items({
            'etc/hosts': '10.77.1.11 razor.ellingson.com. razor\n'
                         '10.77.1.12 pbx.lan.\n',
            'etc/ipa/default.conf':
                '[global]\nserver = ipa01.ellingson.com.\n',
            'etc/rhsm/rhsm.conf': '[server]\nhostname = sat.ellingson.com.\n',
        })
        for name in ('razor.ellingson.com', 'pbx.lan', 'pbx',
                     'ipa01.ellingson.com', 'sat.ellingson.com'):
            self.assertIn(name, items)
        self.assertEqual([item for item in items if item.endswith('.')], [])
        # an OpenShift service's name is none, with the dot as without it
        _, items = self._host_items({
            'etc/hosts': '172.30.12.34 image-registry.openshift-image-'
                         'registry.svc.cluster.local. registry.svc.\n'})
        self.assertEqual([item for item in items if 'registry' in item], [])

    def test_hostname_prepper_etc_hosts_short_name_obfuscated(self):
        """Verify that short hostnames added from /etc/hosts are actually
        obfuscated during file parsing."""

        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/hosts':
                    return '10.0.0.1 shortonly\n'
                return ''

        prepper = HostnamePrepper(SoSOptions(domains=[]))
        items = prepper.get_items_for_map('hostname', MockArchive())
        parser = SoSHostnameParser(config={})
        for item in items:
            parser.mapping.add(item)
        for ritem in prepper.regex_items['hostname']:
            parser.mapping.add_regex_item(ritem)
        parser.generate_item_regexes()

        line = 'connected to shortonly for configuration'
        result = parser.parse_line(line)[0]
        self.assertNotEqual(line, result,
                            'Short hostname from /etc/hosts was not '
                            'obfuscated')
        self.assertNotIn('shortonly', result,
                         'shortonly still present after obfuscation')

    def test_hostname_prepper_etc_hosts_inline_comment_stripped(self):
        """Inline comments in /etc/hosts lines must not be treated as
        hostnames."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/hosts':
                    return '192.168.1.100 otherhost # production server\n'
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertNotIn('production', items,
                         'Comment word "production" must not be treated as a '
                         'hostname')
        self.assertNotIn('server', items,
                         'Comment word "server" must not be treated as a '
                         'hostname')
        self.assertNotIn('production',
                         self.host_prepper.regex_items['hostname'],
                         'Comment word "production" must not be in '
                         'regex_items')

    def test_prepper_items_seeded_in_sorted_order(self):
        """Set-typed prepper items are seeded in sorted order so the counter
        based fake values do not depend on set iteration order"""
        class StubArchive:
            ui_name = 'stub'

            engine = mock.Mock()

            def get_file_content(self, _path):
                return ''

        class StubContext:
            options = RunOptions()

            def __init__(self, parser):
                self.parsers = [parser]
                self.results = RunResults()

            def log_debug(self, msg, caller=None):
                pass

        class OrderedPrepper(SoSPrepper):
            name = 'ordered'

            def __init__(self, options, items):
                super().__init__(options)
                self.items = items

            def _get_items_for_username(self, _archive):
                return list(self.items)

        names = ['zerocool', 'acidburn', 'crashoverride']
        results = []
        for order in (names, list(reversed(names))):
            parser = SoSUsernameParser(config={})
            Prepping(StubContext(parser)).prepare_archive(
                StubArchive(), OrderedPrepper(SoSOptions(), order))
            results.append(dict(parser.mapping.dataset))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]['acidburn'], 'obfuscateduser0')
        self.assertEqual(results[0]['zerocool'], 'obfuscateduser2')

    def test_a_kind_no_parser_has_is_a_type_error(self):
        class StubArchive:
            ui_name = 'stub'
            engine = mock.Mock()

            @staticmethod
            def get_file_content(_path):
                return ''

        class HostPrepper(SoSPrepper):
            name = 'host'

            def _get_items_for_hostname(self, _archive):
                self.regex_items[self.given].add('gibson')
                return []

        hosts = SoSHostnameParser(config={})
        prepper = HostPrepper(SoSOptions())
        prepper.given = 'hostname'
        # by default, the kinds of the parsers given
        prep_material([hosts], StubArchive(), prepper)
        # and the kind of a parser the run disabled is one
        prepper.given = 'ip'
        prep_material([hosts], StubArchive(), prepper, {'hostname', 'ip'})
        prepper.given = 'host'
        with self.assertRaisesRegex(TypeError, 'HostPrepper'):
            prep_material([hosts], StubArchive(), prepper, {'hostname', 'ip'})
        prepper = SoSPrepper(SoSOptions())
        prepper.domains['host'].add('ellingson.com')
        with self.assertRaises(TypeError):
            prep_material([hosts], StubArchive(), prepper)

        # a method named for a kind no parser has, as for the plural
        class AssetsPrepper(SoSPrepper):
            name = 'assets'

            def _get_items_for_assets(self, _archive):
                return ['XYZ-777']

            def _get_asset_file_list(self, _archive):
                return []

        with self.assertRaisesRegex(TypeError, "'asset', 'assets'"):
            prep_material([hosts], StubArchive(), AssetsPrepper(SoSOptions()))

    NAMED = {'etc/hostname': 'gibson.ellingson.com\n',
             'var/log/messages': 'connect to gibson.ellingson.com\n',
             'sos_logs/sos.log': 'quiet\n'}

    def test_a_renamed_parser_is_still_prepped(self):
        with mock.patch.object(SoSHostnameParser, 'name',
                               'Host Name Parser'):
            _, _, cleaned = _clean_in_place(self, self.NAMED, jobs=1)
        self.assertEqual(cleaned['var/log/messages'],
                         'connect to host0.obfuscateddomain0.com\n')

    def test_a_kind_a_disabled_parser_has_is_no_error(self):
        # the usernames prepper keeps the accounts' names whatever runs
        _, parsers, cleaned = _clean_in_place(self, self.NAMED, jobs=1,
                                              disable_parsers=['username'])
        self.assertNotIn('username_map', parsers)
        self.assertNotIn('gibson', cleaned['var/log/messages'])

    def test_local_hostname_seeded_first(self):
        """The report's own hostname is host0 and its domain is
        obfuscateddomain0 even when /etc/hosts entries sort ahead of it"""
        class StubArchive:
            ui_name = 'stub'
            is_sos = True
            is_insights = False
            is_extracted = False
            archive_path = ''
            engine = mock.Mock()

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'zerocool.gibson.net'
                if path == 'etc/hosts':
                    return ('10.73.1.5 acidburn.ellingson.net acidburn\n'
                            '10.73.1.6 cerealkiller.gibson.net\n')
                return ''

        class StubContext:
            options = RunOptions()

            def __init__(self, parser):
                self.parsers = [parser]
                self.results = RunResults()

            def log_debug(self, msg, caller=None):
                pass

        parser = SoSHostnameParser(config={})
        Prepping(StubContext(parser)).prepare_archive(
            StubArchive(), HostnamePrepper(SoSOptions(domains=[])))
        ds = parser.mapping.dataset
        self.assertEqual(ds['zerocool'], 'host0')
        self.assertEqual(ds['zerocool.gibson.net'],
                         'host0.obfuscateddomain0.net')
        self.assertEqual(ds['acidburn'], 'host1')
        self.assertEqual(ds['acidburn.ellingson.net'],
                         'host1.obfuscateddomain1.net')
        self.assertEqual(ds['cerealkiller'], 'host2')

    def test_hostname_prepper_sssd_conf_values_in_items(self):
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/hosts':
                    return ''
                if path == 'etc/sssd/sssd.conf':
                    return ('[sssd]\n'
                            'domains = example.com, corp.example.com\n'
                            'krb5_realm = EXAMPLE.COM\n'
                            'ad_domain = ad.example.com\n')
                if path == 'etc/sssd/conf.d/extra.conf':
                    return ('[sssd]\n'
                            '# ad_server = commented.example.com\n'
                            'domains = anotherexample.com, secret.com\n')
                return ''

        self.host_prepper._get_conf_files = lambda archive: {
            'etc/sssd/sssd.conf',
            'etc/sssd/conf.d/extra.conf'
            }

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        expected = {
            'myhost',
            'myhost.example.com',
            'example.com',
            'corp.example.com',
            'EXAMPLE.COM',
            'ad.example.com',
            'commented.example.com',
            'anotherexample.com',
            'secret.com',
        }
        self.assertTrue(expected.issubset(set(items)))

    def test_hostname_prepper_sssd_conf_labels_not_seeded(self):
        """sssd's own labels and non-name values are not hostnames and must
        not be seeded; the DNS names in the same file still are"""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/hosts':
                    return ''
                if path == 'etc/sssd/sssd.conf':
                    return ('[sssd]\n'
                            'domains = default, LDAP\n'
                            '[domain/default]\n'
                            'ipa_domain = ipa.gibson.net\n'
                            'ldap_uri = ldap://ldap.gibson.net:389/, _srv_\n'
                            'krb5_server = kdc.gibson.net:88\n'
                            'ad_server = 10.0.0.5\n')
                return ''

        self.host_prepper._get_conf_files = lambda archive: {
            'etc/sssd/sssd.conf'
            }

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        for label in ('default', 'LDAP', '_srv_', '10.0.0.5'):
            self.assertNotIn(label, items)
        for name in ('ipa.gibson.net', 'ldap.gibson.net', 'kdc.gibson.net'):
            self.assertIn(name, items)
        self.assertFalse(
            [i for i in items if '://' in i or ':' in i or '/' in i]
        )

    def test_hostname_prepper_sssd_conf_values_are_obfuscated(self):

        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/hosts':
                    return ''
                if path == 'etc/sssd/sssd.conf':
                    return ('[domain/example.com]\n'
                            'krb5_realm = EXAMPLE.COM\n')
                return ''

        self.host_prepper._get_conf_files = lambda archive: {
            'etc/sssd/sssd.conf',
            'etc/sssd/conf.d/extra.conf'
            }

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        parser = SoSHostnameParser(config={})
        for item in items:
            parser.mapping.add(item)
        for ritem in self.host_prepper.regex_items['hostname']:
            parser.mapping.add_regex_item(ritem)
        parser.generate_item_regexes()

        line = 'krb5_realm = EXAMPLE.COM'
        result = parser.parse_line(line)[0]
        self.assertNotEqual(line, result,
                            'SSSD realm value was not obfuscated')
        self.assertNotIn('EXAMPLE.COM', result,
                         'Original SSSD realm still present after '
                         'obfuscation')

    def test_hostname_prepper_sssd_fqdn_fully_obfuscated(self):
        """Verify that an FQDN from sssd.conf domains= is fully obfuscated,
        not just its hostname part."""

        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/hosts':
                    return ''
                if path == 'etc/sssd/sssd.conf':
                    return ('[sssd]\n'
                            'domains = bryan.ad.domain\n'
                            '[domain/bryan.ad.domain]\n'
                            'ad_domain = bryan.ad.domain\n'
                            'krb5_realm = bryan.AD.DOMAIN\n')
                return ''

        self.host_prepper._get_conf_files = lambda archive: {
            'etc/sssd/sssd.conf',
            'etc/sssd/conf.d/extra.conf'
            }

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        parser = SoSHostnameParser(config={})
        for item in items:
            parser.mapping.add(item)
        for ritem in self.host_prepper.regex_items['hostname']:
            parser.mapping.add_regex_item(ritem)
        parser.generate_item_regexes()

        line = 'domains = bryan.ad.domain'
        result = parser.parse_line(line)[0]
        self.assertNotIn('bryan', result,
                         'Short hostname "bryan" still present in output')
        self.assertNotIn('ad.domain', result,
                         'Domain "ad.domain" still present after obfuscation')

    def test_hostname_prepper_resolv_conf_search(self):
        """'search' directive entries from /etc/resolv.conf must be seeded."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/resolv.conf':
                    return ('# generated by NetworkManager\n'
                            'search corp.example.com dev.example.com\n'
                            'nameserver 10.0.0.1\n')
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertIn('corp.example.com', items,
                      'First search domain from resolv.conf must be in items')
        self.assertIn('dev.example.com', items,
                      'Second search domain from resolv.conf must be in items')

    def test_hostname_prepper_resolv_conf_domain(self):
        """'domain' directive from /etc/resolv.conf must be seeded."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/resolv.conf':
                    return ('domain internal.acme.org\n'
                            'nameserver 192.168.1.1\n')
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertIn('internal.acme.org', items,
                      'Domain directive from resolv.conf must be in items')

    def test_hostname_prepper_resolv_conf_missing(self):
        """Missing /etc/resolv.conf must not raise an exception."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                return ''

        # Must complete without raising
        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertIsInstance(items, list)

    def test_hostname_re_rejects_ipv4(self):
        """hostname_re must not match bare IPv4 addresses."""
        for addr in ('192.168.1.1', '10.0.0.1', '172.16.0.254'):
            self.assertFalse(
                self.host_prepper.hostname_re.fullmatch(addr),
                f"hostname_re must reject IPv4 address '{addr}'"
            )

    def test_hostname_re_rejects_bare_dot(self):
        """hostname_re must not match the bare '.' placeholder."""
        self.assertFalse(
            self.host_prepper.hostname_re.fullmatch('.'),
            "hostname_re must reject bare '.'"
        )

    def test_hostname_re_accepts_valid_domains(self):
        """hostname_re must match well-formed hostnames and domain names."""
        for domain in ('corp.example.com', 'CORP.EXAMPLE.COM',
                       'kdc1.corp.example.com', 'my-host.example.com'):
            self.assertTrue(
                self.host_prepper.hostname_re.fullmatch(domain),
                f"hostname_re must accept '{domain}'"
            )

    def test_audit_logs_re_derived_from_hostname_re(self):
        """audit_logs_re must embed hostname_re.pattern so both share the
        same validation rule."""
        self.assertIn(
            self.host_prepper.hostname_re.pattern,
            self.host_prepper.audit_logs_re,
            "audit_logs_re must contain hostname_re.pattern verbatim"
        )

    def test_audit_names_under_a_vendor_domain_are_not_seeded(self):
        line = ("type=USER_LOGIN msg=audit(1.379:101): pid=1 uid=0 msg='op="
                'login acct="root" exe="/usr/sbin/sshd" hostname=%s '
                "addr=10.1.2.3 terminal=ssh res=failed'")
        for name, items in (('access.redhat.com', []),
                            ('metadata.google.internal', []),
                            ('gibson.ellingson.com',
                             ['gibson.ellingson.com'])):
            with self.subTest(name=name):
                self.assertEqual(
                    self.host_prepper.get_audit_items(line % name), items)

    def test_hostname_prepper_resolv_conf_no_ip_addresses(self):
        """IP addresses that appear in search/domain directives must not be
        seeded as hostname domains — they are handled by the IP prepper."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/resolv.conf':
                    return ('search 192.168.1.0\n'
                            'domain 10.0.0.1\n'
                            'nameserver 8.8.8.8\n')
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertNotIn('192.168.1.0', items,
                         'IPv4 address must not be seeded as a domain')
        self.assertNotIn('10.0.0.1', items,
                         'IPv4 address must not be seeded as a domain')

    def test_hostname_prepper_resolv_conf_comments_ignored(self):
        """Comment and nameserver lines in resolv.conf must not produce
        items."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/resolv.conf':
                    return ('# search commented.example.com\n'
                            'nameserver 8.8.8.8\n'
                            'options ndots:5\n')
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertNotIn('commented.example.com', items,
                         'Commented-out resolv.conf entry must not be seeded')
        self.assertNotIn('8.8.8.8', items,
                         'Nameserver address must not be seeded as a domain')

    def test_hostname_prepper_krb5_conf_default_realm(self):
        """default_realm from /etc/krb5.conf must be seeded."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/krb5.conf':
                    return ('[libdefaults]\n'
                            'default_realm = CORP.EXAMPLE.COM\n'
                            'dns_lookup_realm = false\n')
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertIn('CORP.EXAMPLE.COM', items,
                      'default_realm from krb5.conf must be in items')

    def test_hostname_prepper_krb5_conf_kdc_hostnames(self):
        """kdc and admin_server FQDNs from /etc/krb5.conf must be seeded."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/krb5.conf':
                    return ('[realms]\n'
                            'CORP.EXAMPLE.COM = {\n'
                            '  kdc = kdc1.corp.example.com:88\n'
                            '  admin_server = kadmin.corp.example.com\n'
                            '}\n')
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertIn('kdc1.corp.example.com', items,
                      'kdc FQDN from krb5.conf must be in items')
        self.assertIn('kadmin.corp.example.com', items,
                      'admin_server FQDN from krb5.conf must be in items')

    def test_hostname_prepper_krb5_conf_domain_realm(self):
        """[domain_realm] suffix keys and realm values must be seeded."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/krb5.conf':
                    return ('[domain_realm]\n'
                            '.corp.example.com = CORP.EXAMPLE.COM\n'
                            'corp.example.com = CORP.EXAMPLE.COM\n')
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertIn('CORP.EXAMPLE.COM', items,
                      'Realm value from [domain_realm] must be in items')
        self.assertIn('corp.example.com', items,
                      'Domain suffix key from [domain_realm] must be in items')

    def test_hostname_prepper_krb5_conf_missing(self):
        """Missing /etc/krb5.conf must not raise an exception."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertIsInstance(items, list)

    def test_hostname_prepper_krb5_conf_port_stripped(self):
        """Port numbers appended to kdc values must be stripped."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'myhost.example.com'
                if path == 'etc/krb5.conf':
                    return ('[realms]\n'
                            'REALM.EXAMPLE.COM = {\n'
                            '  kdc = kdc.realm.example.com:88\n'
                            '}\n')
                return ''

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        self.assertIn('kdc.realm.example.com', items,
                      'kdc hostname with port must be seeded without the port')
        self.assertNotIn('kdc.realm.example.com:88', items,
                         'kdc entry must not include the port number')

    def test_kdcs_written_with_a_transport_or_a_comment_and_server_lists(self):
        cyber_delia = {
            'etc/krb5.conf': (
                '[realms]\n'
                'CORP.EXAMPLE.COM = {\n'
                '  kdc = tcp/kdc2.corp.example.com\n'
                '  kdc = https://kdcproxy.corp.example.com/KdcProxy\n'
                '  admin_server = kadmin2.corp.example.com # the primary\n'
                '}\n'
                '[domain_realm]\n'
                '.lab.example.com = LAB.EXAMPLE.COM # the lab\n'),
            'etc/samba/smb.conf': (
                '[global]\n'
                'password server = *, dc5.corp.example.com '
                'dc6.corp.example.com:389\n'),
        }

        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                return cyber_delia.get(path, '')

        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        for name in ('kdc2.corp.example.com', 'kdcproxy.corp.example.com',
                     'kadmin2.corp.example.com', 'LAB.EXAMPLE.COM',
                     'dc5.corp.example.com', 'dc6.corp.example.com'):
            self.assertIn(name, items)
        self.assertEqual([item for item in items
                          if ' ' in item or '/' in item or '#' in item], [])

    def test_hostname_prepper_vendor_domains_not_seeded(self):
        """Realms, KDCs, search domains and sssd servers under a vendor or
        public project domain must not be seeded; the customer's own are."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'zerocool.gibson.net'
                if path == 'etc/hosts':
                    return '10.73.1.5 mirror.centos.org cereal\n'
                if path == 'etc/krb5.conf':
                    return ('[libdefaults]\n'
                            'default_realm = GIBSON.NET\n'
                            '[realms]\n'
                            'GIBSON.NET = {\n'
                            '  kdc = kerberos.gibson.net\n'
                            '  admin_server = kerberos.gibson.net\n'
                            '}\n'
                            'FEDORAPROJECT.ORG = {\n'
                            '  kdc = https://id.fedoraproject.org/KdcProxy\n'
                            '}\n'
                            'REDHAT.COM = {\n'
                            '  admin_server = kerberos.corp.redhat.com\n'
                            '}\n'
                            '[domain_realm]\n'
                            ' .fedoraproject.org = FEDORAPROJECT.ORG\n'
                            ' .centos.org = FEDORAPROJECT.ORG\n'
                            ' .gibson.net = GIBSON.NET\n')
                if path == 'etc/resolv.conf':
                    return 'search gibson.net redhat.com\n'
                if path == 'etc/sssd/sssd.conf':
                    return ('[domain/gibson]\n'
                            'ldap_uri = ldap://ldap.corp.redhat.com, '
                            'ldaps://ldap.gibson.net:636\n')
                if path == 'etc/rhsm/rhsm.conf':
                    return ('[server]\n'
                            'hostname = subscription.rhsm.redhat.com\n')
                return ''

        self.host_prepper._get_conf_files = lambda archive: {
            'etc/sssd/sssd.conf'
        }
        self.host_prepper.regex_items['hostname'] = set()
        items = self.host_prepper.get_items_for_map('hostname', MockArchive())
        for kept in ('zerocool.gibson.net', 'GIBSON.NET', 'gibson.net',
                     'kerberos.gibson.net', 'ldap.gibson.net',
                     'mirror.centos.org', 'cereal'):
            self.assertIn(kept, items, f'{kept} must be seeded')
        for dropped in ('FEDORAPROJECT.ORG', 'fedoraproject.org',
                        'centos.org', 'REDHAT.COM', 'redhat.com',
                        'kerberos.corp.redhat.com', 'ldap.corp.redhat.com',
                        'subscription.rhsm.redhat.com'):
            self.assertNotIn(dropped, items, f'{dropped} must not be seeded')
        self.assertNotIn('ldap.corp.redhat.com',
                         self.host_prepper.regex_items['hostname'])

    def test_hostname_prepper_is_vendor_domain(self):
        self.assertTrue(self.host_prepper.is_vendor_domain('REDHAT.COM'))
        self.assertTrue(self.host_prepper.is_vendor_domain('a.b.redhat.com'))
        self.assertTrue(self.host_prepper.is_vendor_domain('redhat.com.'))
        self.assertFalse(self.host_prepper.is_vendor_domain('notredhat.com'))
        self.assertFalse(self.host_prepper.is_vendor_domain('gibson.net'))
        self.assertFalse(self.host_prepper.is_vendor_domain(
            'redhat.com.gibson.net'))

    def test_ipv4_prepper_parser_files(self):
        self.assertEqual(
            ['sos_commands/networking/ip_-o_addr'],
            self.ipv4_prepper.get_parser_file_list('ip', self.archive)
        )

    def test_ipv4_prepper_invalid_parser_files(self):
        self.assertEqual(
            [],
            self.ipv4_prepper.get_parser_file_list('foobar', self.archive)
        )

    def test_username_prepper_rhoso_skip_list(self):
        """Verify that RHOSO service usernames are in the skip list and will
        not be obfuscated."""
        username_prepper = UsernamePrepper(SoSOptions())
        rhoso_usernames = [
            'nova',
            'ceilometer',
            'ceph',
            'libvirt',
            'openvswitch',
            'cloud-admin'
        ]
        for username in rhoso_usernames:
            self.assertIn(username, username_prepper.skip_list,
                          f"RHOSO service username '{username}' should be in "
                          f"skip_list to prevent obfuscation")

    def test_username_prepper_rhoso_not_collected(self):
        """Verify that RHOSO service usernames found in mock lastlog output
        are not included in the items to obfuscate."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def glob_files(self, _pattern):
                return []

            def latest_manifest(self):
                return {}

            def get_file_content(self, path):
                if 'lastlog' in path or 'last' in path:
                    return ('nova                     pts/0    10.0.0.1'
                            '         Mon Jan 01 10:00:00 +0000 2024\n'
                            'ceilometer               pts/1    10.0.0.2'
                            '         Mon Jan 01 11:00:00 +0000 2024\n'
                            'ceph                     pts/2    10.0.0.3'
                            '         Mon Jan 01 12:00:00 +0000 2024\n'
                            'libvirt                  pts/3    10.0.0.4'
                            '         Mon Jan 01 13:00:00 +0000 2024\n'
                            'openvswitch              pts/4    10.0.0.5'
                            '         Mon Jan 01 14:00:00 +0000 2024\n'
                            'cloud-admin              pts/5    10.0.0.6'
                            '         Mon Jan 01 15:00:00 +0000 2024\n'
                            'testuser                 pts/6    10.0.0.7'
                            '         Mon Jan 01 16:00:00 +0000 2024\n')
                return ''

        username_prepper = UsernamePrepper(SoSOptions(usernames=[]))
        items = username_prepper.get_items_for_map('username', MockArchive())

        # RHOSO usernames should NOT be in the items list
        rhoso_usernames = ['nova', 'ceilometer', 'ceph', 'libvirt',
                           'openvswitch', 'cloud-admin']
        for username in rhoso_usernames:
            self.assertNotIn(username, items,
                             f"RHOSO service username '{username}' should not "
                             f"be collected for obfuscation")

        # Regular users should still be collected
        self.assertIn('testuser', items,
                      "Regular username 'testuser' should be collected for "
                      "obfuscation")

    def test_username_prepper_sssd_conf_values_in_items(self):
        """Login names listed in SSSD config files must be collected as
        items so that the username mapping obfuscates them."""
        class MockArchive:
            is_sos = True
            is_insights = False

            def glob_files(self, _pattern):
                return []

            def latest_manifest(self):
                return {}

            def get_file_content(self, path):
                if path == 'etc/sssd/sssd.conf':
                    return ('[sssd]\n'
                            'services = nss, pam\n'
                            '[domain/example.com]\n'
                            'access_provider = simple\n'
                            'users = myuser, exampleuser\n'
                            'simple_allow_users = alloweduser\n'
                            'simple_deny_users = denieduser\n'
                            'pam_trusted_users = 0, secretuser0\n')
                if path == 'etc/sssd/conf.d/extra.conf':
                    return ('[domain/example.com]\n'
                            '# excluded_users = hiddenuser\n')
                return ''

        username_prepper = UsernamePrepper(SoSOptions(usernames=[]))
        username_prepper._get_conf_files = lambda archive: {
            'etc/sssd/sssd.conf',
            'etc/sssd/conf.d/extra.conf'
            }

        items = username_prepper.get_items_for_map('username', MockArchive())
        expected = {
            'myuser',
            'exampleuser',
            'alloweduser',
            'denieduser',
            'secretuser0',
            'hiddenuser',
        }
        self.assertTrue(expected.issubset(set(items)),
                        f"Expected SSSD login names missing from items: "
                        f"{expected - set(items)}")
        # numeric UIDs must not be treated as login names
        self.assertNotIn('0', items,
                         "Numeric UID must not be collected as a username")

    def test_audit_records_give_the_names_of_people_only(self):
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        for record, names in (
                # an enriched record: the names follow the numeric ids
                ('type=USER_LOGIN msg=audit(1.2:3): pid=9 uid=0 auid=1000 '
                 'ses=3 msg=\'op=login acct="zerocool"\'\x1dUID="root" '
                 'AUID="zerocool"', ['zerocool']),
                # the whole name, dots and hyphens included
                ('type=SYSCALL auid=1001 uid=1002 gid=1002 AUID="crash.'
                 'override" UID="svc-backup" GID="svc-backup"',
                 ['crash.override', 'svc-backup']),
                # system accounts, and a session nobody has logged in to
                ('type=SERVICE_START uid=0 auid=4294967295 UID="root" '
                 'AUID="unset"', []),
                ('type=SYSCALL auid=4294967295 uid=81 euid=81 UID="dbus" '
                 'AUID="unset" EUID="dbus"', []),
                ('type=USER_ACCT uid=193 auid=4294967295 '
                 'UID="systemd-resolve" AUID="unset"', []),
                # skip-listed however it logged in, and no ids at all
                ('type=USER_START uid=1000 auid=1000 UID="ubuntu" '
                 'AUID="ubuntu"', []),
                ('type=PROCTITLE proctitle="UID=joey"', []),
                # the login alone of a directory user's name
                ('type=USER_LOGIN uid=0 auid=1500001 '
                 'AUID="acidburn@ellingson.example.com"', ['acidburn']),
                ('type=USER_START uid=0 auid=1003 AUID="ELLINGSON\\plague"',
                 ['plague']),
                # a login's old id, which was never set
                ('type=LOGIN pid=9 uid=0 old-auid=4294967295 auid=1000 '
                 'ses=3 OLD-AUID="unset" AUID="zerocool"', ['zerocool'])):
            with self.subTest(record=record[:30]):
                self.assertEqual(prepper.get_audit_items(record), names)

    def test_an_audit_log_gives_the_names_of_its_enriched_records(self):
        workdir = _workdir(self)
        cleaner, parsers = _in_place_cleaner(self, workdir, quiet=True)
        prepper = [prepper for prepper in get_preppers(cleaner.opts)
                   if prepper.name == 'username'][0]
        content = (
            'type=USER_START msg=audit(1.2:3): pid=1 uid=0 auid=1002 '
            'msg=\'op=PAM:session_open acct="zerocool"\'\x1dUID="root" '
            'AUID="zerocool"\n'
            'type=USER_LOGIN msg=audit(1.2:4): pid=1 uid=0 auid=1500001 '
            'msg=\'op=login id=1500001\'\x1dUID="root" '
            'AUID="acidburn@ellingson.example.com"\n'
            'type=SERVICE_START msg=audit(1.2:5): pid=1 uid=0 '
            'auid=4294967295\x1dUID="root" AUID="unset"\n')
        with cleaner.rounds.late():
            cleaner.prep.audit_content(
                content, [(prepper, parsers['username_map'])],
                'var/log/audit/audit.log')
        self.assertEqual(sorted(parsers['username_map'].mapping.dataset),
                         ['acidburn', 'zerocool'])

    def test_a_prepper_error_is_logged_by_its_type_and_place(self):
        # its message may quote the line it failed on, and the log may
        # ship in the archive
        workdir = _workdir(self)
        cleaner, parsers = _in_place_cleaner(self, workdir, quiet=True)
        prepper = [prepper for prepper in get_preppers(cleaner.opts)
                   if prepper.name == 'username'][0]
        record = 'type=USER_START uid=0 auid=1002 AUID="zerocool"'
        ips = parsers['ip_map']
        with self.assertLogs('sos', level='DEBUG') as logs:
            with mock.patch.object(prepper, 'get_audit_items',
                                   side_effect=ValueError(record)), \
                    cleaner.rounds.late():
                cleaner.prep.audit_content(
                    record, [(prepper, parsers['username_map'])],
                    'var/log/audit/audit.log')
            with mock.patch.object(type(ips), 'scan_line',
                                   side_effect=KeyError('10.0.0.9')), \
                    cleaner.rounds.late():
                cleaner.prep._allocate_file(ips, 'etc/hosts',
                                            '10.0.0.9 cookie\n')
        failed = [line for line in logs.output if 'Failed to prep' in line]
        self.assertEqual(len(failed), 2)
        self.assertRegex(failed[0], r'Failed to prep content from '
                                    r'var/log/audit/audit\.log: ValueError '
                                    r'at sos/cleaner/engine/prep\.py:\d+, '
                                    r'an error in sos$')
        self.assertRegex(failed[1], r'Failed to prep ip map from etc/hosts: '
                                    r'KeyError at sos/cleaner/engine/'
                                    r'prep\.py:\d+, an error in sos$')
        for line in logs.output:
            self.assertNotIn('zerocool', line)
            self.assertNotIn('10.0.0.9', line)

    def test_names_asked_for_are_taken_and_qualified_names_split(self):
        files = {
            'sos_commands/login/lastlog_-u_1000-60000':
                'Username         Port     From             Latest\n'
                'joey@ellingson.example pts/0 10.0.0.1 Mon\n'
                'ELLINGSON\\cereal pts/1 10.0.0.2 Tue\n',
        }
        archive = mock.Mock(spec_set=('get_file_content', 'glob_files',
                                      'latest_manifest'),
                            get_file_content=lambda path: files.get(path,
                                                                    ''),
                            glob_files=lambda pattern: _globbed(files,
                                                                pattern),
                            latest_manifest=dict)
        prepper = UsernamePrepper(SoSOptions(usernames=['test', 'ubuntu',
                                                        'razor']))
        items = prepper.get_items_for_map('username', archive)
        # what the option names is not held against the skip list
        self.assertTrue({'test', 'ubuntu', 'razor'}.issubset(items))
        self.assertTrue({'joey@ellingson.example', 'joey',
                         'ellingson\\cereal', 'cereal'}.issubset(items))
        self.assertNotIn('username', items)

    def test_username_prepper_sssd_conf_values_are_obfuscated(self):
        """Login names sourced from SSSD config must actually be obfuscated
        by the username parser."""

        class MockArchive:
            is_sos = True
            is_insights = False

            def glob_files(self, _pattern):
                return []

            def latest_manifest(self):
                return {}

            def get_file_content(self, path):
                if path == 'etc/sssd/sssd.conf':
                    return ('[domain/example.com]\n'
                            'access_provider = simple\n'
                            'users = goldberl\n')
                return ''

        username_prepper = UsernamePrepper(SoSOptions(usernames=[]))
        username_prepper._get_conf_files = lambda archive: {
            'etc/sssd/sssd.conf'
            }

        items = username_prepper.get_items_for_map('username', MockArchive())
        parser = SoSUsernameParser(config={})
        for item in items:
            parser.mapping.add(item)

        line = 'users = goldberl'
        result = parser.parse_line(line)[0]
        self.assertNotIn('goldberl', result,
                         'SSSD login name was not obfuscated')


class PrepSourceReadingTests(unittest.TestCase):
    """What the preppers read is read leniently, and what the user points
    them at must be readable."""

    HOSTS = (b'# le r\xe9seau\n'
             b'10.0.0.1 gibson.ellingson.example gibson\n')

    def _report(self, workdir):
        root = join(workdir, 'sosreport-gibson')
        os.makedirs(join(root, 'etc/sssd'))
        with open(join(root, 'etc/hosts'), 'wb') as f:
            f.write(self.HOSTS)
        return root

    def test_stray_byte_does_not_empty_a_prep_file(self):
        with tempfile.TemporaryDirectory() as workdir:
            root = self._report(workdir)
            tarball = join(workdir, 'sosreport-gibson.tar')
            with tarfile.open(tarball, 'w') as tar:
                tar.add(root, arcname='sosreport-gibson')
            extracted = SoSReportArchive(tarball, workdir, False, 'keep')
            extracted.extracted_path = root
            extracted.is_extracted = True
            # a node of a collect archive is read from its tarball
            packed = SoSReportArchive(tarball, workdir, False, 'keep')
            for archive in (extracted, packed):
                with self.subTest(extracted=archive.is_extracted):
                    content = archive.get_file_content('etc/hosts')
                    self.assertIn('gibson.ellingson.example', content)
                    self.assertIn('\ufffd', content)
                    # a directory where a file is expected, and no file
                    self.assertEqual(archive.get_file_content('etc/sssd'),
                                     '')
                    self.assertEqual(archive.get_file_content('etc/motd'),
                                     '')

    def test_a_fifo_is_read_as_empty(self):
        with tempfile.TemporaryDirectory() as workdir:
            root = self._report(workdir)
            fifo = join(root, 'etc/resolv.conf')
            os.mkfifo(fifo)
            archive = SoSReportArchive(join(workdir, 'sosreport-gibson.tar'),
                                       workdir, False, 'keep')
            archive.extracted_path = root
            archive.is_extracted = True

            done = threading.Event()

            def write_late():
                # a read that waits on the FIFO gets this, and returns
                if not done.wait(3):
                    writer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
                    os.write(writer, b'search ellingson.example\n')
                    os.close(writer)
            late = threading.Thread(target=write_late)
            late.start()
            self.addCleanup(late.join)
            self.assertEqual(archive.get_file_content('etc/resolv.conf'), '')
            done.set()

    def test_own_name_is_in_the_name_of_the_report_at_the_last(self):
        uname = {'sos_commands/kernel/uname_-a':
                 'Linux plague01 6.1.0 x86_64 GNU/Linux\n'}
        stamp = '2026-11-25-joeyxyz'
        for files, top, tar, cmdline, name in (
                ({}, f"sosreport-plague01-{stamp}", None, '', 'plague01'),
                ({}, 'sosreport-plague01-20261125101010', None, '',
                 'plague01'),
                ({}, 'sosreport-plague01.12345-20261125101010', None, '',
                 'plague01'),
                ({}, f"sosreport-plague-01-lab-12345-{stamp}", None,
                 'report --batch --case-id 12345 --label=lab', 'plague-01'),
                ({}, f"sosreport-plague-mylab-{stamp}", None,
                 'report --name my lab --batch', 'plague'),
                # either of the two names
                ({}, 'x', f"sosreport-plague01-{stamp}", '', 'plague01'),
                ({}, f"sosreport-plague01-{stamp}", 'sosreport-x', '',
                 'plague01'),
                # which the kernel's comes before
                (uname, f"sosreport-crash-{stamp}", None, '', 'plague01'),
                ({}, f"sosreport-localhost-{stamp}", None, '', ''),
                ({}, f"sosreport-host0-{stamp}-obfuscated", None, '', None),
                ({}, 'sosreport-plague', None, '', None)):
            workdir = _workdir(self)
            root = join(workdir, top)
            _write_tree(root, {'etc/motd': 'razor\n', **files})
            if cmdline:
                _write_tree(root, {'sos_reports/manifest.json':
                                   json.dumps({'cmdline': cmdline})})
            tarball = join(workdir, f"{tar or top}.tar")
            with tarfile.open(tarball, 'w') as packed:
                packed.add(root, arcname=top)
            archive, node = (SoSReportArchive(tarball, workdir, False, 'keep')
                             for _ in range(2))
            archive.extracted_path = root
            archive.is_extracted = True
            # what a collect's read-ahead hands over of a node
            wanted = PrepPaths()
            wanted.paths.add(MANIFEST)
            HostnamePrepper(SoSOptions(domains=[])).get_items_for_map(
                'hostname', wanted)
            found = harvest_node(node, wanted)
            node.prep_files, node.top_read = found.prep_files, found.top
            node.members_read = frozenset(found.members)
            for read in (archive, node):
                with self.subTest(top=top, tar=tar, packed=read is node):
                    prepper = HostnamePrepper(SoSOptions(domains=[]))
                    self.assertEqual(
                        prepper.get_items_for_map('hostname', read),
                        [name] if name else [])
                    self.assertEqual(
                        ['nothing in the report gives its host\'s own name'
                         in msg for msg in prepper.warnings],
                        [True] if name is None else [])

        # sos report --clean writes the manifest after cleaning
        archive.archive_name = f"sosreport-plague01-lab-{stamp}"
        archive.given_manifest = '{"cmdline": "report --clean --label lab"}'
        self.assertEqual(archive.host_in_name(), 'plague01')

    DROP_INS = {
        'sos_commands/host/hostname_-f': 'gibson.ellingson.example\n',
        'etc/krb5.conf': '[libdefaults]\n default_realm = ELLINGSON.EXAMPLE\n',
        'etc/krb5.conf.d/plague': '[domain_realm]\n'
                                  ' .plague.example = PLAGUE.EXAMPLE\n',
        'etc/sssd/sssd.conf': '[sssd]\ndomains = ellingson\n',
        'etc/sssd/conf.d/ldap.conf': '[domain/ellingson]\n'
                                     'ldap_uri = ldap://ldap7.razor.example\n'
                                     'simple_allow_users = acidburn\n',
    }

    def test_drop_ins_are_read_from_a_node_left_packed(self):
        with tempfile.TemporaryDirectory() as workdir:
            root = join(workdir, 'sosreport-gibson')
            _write_tree(root, self.DROP_INS)
            tarball = join(workdir, 'sosreport-gibson.tar')
            with tarfile.open(tarball, 'w') as tar:
                tar.add(root, arcname='sosreport-gibson')
            extracted = SoSReportArchive(tarball, workdir, False, 'keep')
            extracted.extracted_path = root
            extracted.is_extracted = True
            # a node of a collect archive is prepped from its tarball
            packed = SoSReportArchive(tarball, workdir, False, 'keep')
            for archive in (extracted, packed):
                with self.subTest(extracted=archive.is_extracted):
                    self.assertEqual(archive.glob_files('etc/krb5.conf.d/*'),
                                     ['etc/krb5.conf.d/plague'])
                    # a wildcard does not reach into a directory
                    self.assertEqual(archive.glob_files('etc/*'),
                                     ['etc/krb5.conf'])
                    hosts = HostnamePrepper(
                        SoSOptions(domains=[])).get_items_for_map(
                            'hostname', archive)
                    for name in ('plague.example', 'ldap7.razor.example'):
                        self.assertIn(name, hosts)
                    users = UsernamePrepper(
                        SoSOptions(usernames=[])).get_items_for_map(
                            'username', archive)
                    self.assertIn('acidburn', users)

    def test_full_names_from_last_are_usernames(self):
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        items = prepper.get_items_for_map('username', _stub_report({
            'sos_commands/login/last_-F_-w':
                'cerealkiller pts/0  10.0.0.5  Sun Nov 15 10:01:02 2026'
                '   still logged in\n',
            'sos_commands/login/last_-F':
                'acidburn pts/1  10.0.0.6  Sun Nov 15 10:01:02 2026'
                '   still logged in\n',
        }))
        self.assertIn('cerealkiller', items)
        self.assertIn('acidburn', items)

    def test_a_session_last_names_no_user_for_is_no_name(self):
        line = ':0  :0  Sun Nov 15 10:01 - 10:02  (00:01)'
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        items = prepper.get_items_for_map('username', _stub_report({
            'sos_commands/login/last': f"(unknown {line}\nzerocool {line}\n",
            'sos_commands/login/last_-F': f"(unknown {line}\n",
        }))
        self.assertEqual(sorted(items), ['zerocool'])

    def test_a_comment_or_a_commands_error_is_no_name(self):
        line = 'pts/0  10.0.0.5  Sun Nov 15 10:01:02 2026   still logged in'
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        items = prepper.get_items_for_map('username', _stub_report({
            'sos_commands/login/last_-F_-w':
                f"zerocool {line}\n\n"
                'wtmpdb begins Sun Nov 15 09:00:00 2026\n',
            'sos_commands/login/last':
                'last: cannot open /var/log/wtmp: No such file\n',
            'etc/cron.allow': '#crash\n# the operators\nacidburn\n',
        }))
        self.assertEqual(sorted(items), ['acidburn', 'zerocool'])

    def test_a_cloud_images_default_user_admin_is_no_name(self):
        line = 'pts/0    10.0.0.5         Mon Jan  1 10:00:00 +0000 2024'
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        items = prepper.get_items_for_map('username', _stub_report({
            'sos_commands/login/lastlog_-u_1000-60000':
                f"admin            {line}\nzerocool         {line}\n"}))
        self.assertEqual(sorted(items), ['zerocool'])

    def test_a_domains_users_and_the_members_of_groups_are_names(self):
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        directory = {
            'sos_commands/samba/wbinfo_--domain_._--domain-users':
                'ELLINGSON\\lord.nikon\nELLINGSON\\Administrator\n'
                'ELLINGSON\\krbtgt\nELLINGSON\\info\nELLINGSON\\backup\n'
                'ELLINGSON\\GIBSON$\nELLINGSON\\active\nELLINGSON\\will\n',
            'sos_commands/getent/getent_group':
                'wheel:x:10:ELLINGSON\\acidburn,zerocool\n'
                'mail:x:12:postfix\nusers:x:100:\n',
        }
        # a login that is a word of logs, as 'active', only with its domain
        domain = ['acidburn', 'ellingson\\acidburn', 'ellingson\\active',
                  'ellingson\\backup', 'ellingson\\info',
                  'ellingson\\lord.nikon', 'ellingson\\will', 'lord.nikon']
        items = prepper.get_items_for_map('username', _stub_report({
            **directory,
            'sos_commands/getent/getent_passwd':
                'postfix:x:89:89::/var/spool/postfix:/sbin/nologin\n',
        }))
        self.assertEqual(sorted(items), sorted(domain + ['zerocool']))
        # a member with no domain may be a system's account where the
        # accounts are not listed
        items = prepper.get_items_for_map('username',
                                          _stub_report(directory))
        self.assertEqual(sorted(items), domain)
        # what wbinfo writes where winbind cannot answer
        items = prepper.get_items_for_map('username', _stub_report({
            'sos_commands/samba/wbinfo_--domain_._--domain-users':
                'failed to call wbcListUsers: WBC_ERR_WINBIND_NOT_AVAILABLE\n'
                'Error looking up domain users\n'}))
        self.assertEqual(sorted(items), [])

    def test_the_full_names_of_directory_ids_past_60000_are_keywords(self):
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        passwd = 'sos_commands/getent/getent_passwd'
        items = prepper.get_items_for_map('keyword', _stub_report({
            passwd: ''.join(f"{line}\n" for line in (
                # as SSSD and systemd-homed give them
                'kate:*:1234600005:1234600005:Kate Libby:/home/kate:/bin/zsh',
                'dade:x:60010:60010:Dade Murphy:/home/dade:/bin/bash',
                'eugene:x:1001:1001:Eugene Belford:/home/eugene:/bin/bash',
                # no person's
                'nobody:x:65534:65534:Kernel Overflow User:/:/sbin/nologin',
                'systemd-dyn:x:61184:61184:Dynamic User:/:/usr/sbin/nologin',
                'root:x:0:0:Super User:/root:/bin/bash',
                'unset:x:4294967295:4294967295:Hal Unset:/:/sbin/nologin'))}))
        self.assertEqual(sorted(items),
                         ['Dade Murphy', 'Eugene Belford', 'Kate Libby'])

    def test_a_domain_login_named_as_a_plugin_that_ran_keeps_its_domain(self):
        # as the manifest lists the plugins, though some wrote no command
        # output, and as sos_commands/ holds the others
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        manifest = {'components': {'report': {'plugins': {
            'sssd': {}, 'ldap': {}, 'ovirt_engine': {}}}}}
        items = prepper.get_items_for_map('username', _stub_report({
            'sos_reports/manifest.json': json.dumps(manifest),
            'sos_commands/kdump/kdumpctl_status': 'ok\n',
            'sos_commands/samba/wbinfo_--domain_._--domain-users': ''.join(
                f"ELLINGSON\\{login}\n" for login in (
                    'sssd', 'ldap', 'engine', 'kdump', 'vmware', 'reports',
                    'dade')),
        }))
        self.assertEqual(sorted(items), [
            'dade', 'ellingson\\dade', 'ellingson\\engine',
            'ellingson\\kdump', 'ellingson\\ldap', 'ellingson\\reports',
            'ellingson\\sssd', 'ellingson\\vmware'])

    def test_a_name_older_last_cuts_short_is_the_cut_form_of_its_name(self):
        line = 'pts/0  10.0.0.5  Sun Nov 15 10:01:02 2026   still logged in'
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        items = prepper.get_items_for_map('username', _stub_report({
            'sos_commands/login/last': ''.join(
                f"{name} {line}\n" for name in (
                    'security', 'rgoodfel', 'cerealki', 'database',
                    'zerocool')),
            'sos_commands/login/last_-F': f"acidburn {line}\n",
            'sos_commands/login/lastlog_-u_1000-60000':
                'security01 pts/0\nrgoodfellow pts/1\ncerealkiller pts/2\n'
                'cerealkilled pts/3\n',
            'sos_commands/getent/getent_passwd':
                'acidburnout:x:1009:1009::/home/acidburnout:/bin/bash\n',
        }))
        # a word sos keeps is the cut form of the one longer name it starts,
        # and any other a name of its own, as a login of eight characters is
        self.assertEqual(sorted(items), [
            'acidburn', 'acidburnout', 'cerealki', 'cerealkilled',
            'cerealkiller', 'rgoodfel', 'rgoodfellow', 'security01',
            'zerocool'])
        parser = SoSUsernameParser(config={})
        for item in items:
            parser.mapping.add(item)
        parser.generate_item_regexes()
        get = parser.mapping.get
        with parser.in_file('sos_commands/login/last_-F'):
            self.assertEqual(
                parser.parse_line('security pts/0; acidburn pts/1')[0],
                f"{get('security01')} pts/0; {get('acidburn')} pts/1")
        for name in ('etc/security/limits.conf',
                     'sos_commands/networking/iptables_-t_security_-nvL'):
            self.assertEqual(parser.parse_string_for_keys(name), name)
        self.assertEqual(parser.parse_line('a security hole')[0],
                         'a security hole')

    def test_a_login_of_eight_characters_beside_a_longer_one_is_a_name(self):
        # a directory user sssd keeps out of lastlog and getent, beside a
        # local account
        line = 'pts/0  10.0.0.5  Sun Nov 15 10:01:02 2026   still logged in'
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        items = prepper.get_items_for_map('username', _stub_report({
            'sos_commands/login/last_-F': f"rgoodfel {line}\n",
            'sos_commands/login/lastlog_-u_1000-60000':
                'rgoodfel-adm pts/0\n',
        }))
        self.assertEqual(sorted(items), ['rgoodfel', 'rgoodfel-adm'])
        parser = SoSUsernameParser(config={})
        for item in items:
            parser.mapping.add(item)
        parser.generate_item_regexes()
        get = parser.mapping.get
        self.assertEqual(
            parser.parse_line('Accepted password for rgoodfel from')[0],
            f"Accepted password for {get('rgoodfel')} from")
        self.assertEqual(parser.parse_string_for_keys('home/rgoodfel/x'),
                         f"home/{get('rgoodfel')}/x")
        with parser.in_file('sos_commands/login/last_-F'):
            self.assertEqual(parser.parse_line(f"rgoodfel {line}")[0],
                             f"{get('rgoodfel')} {line}")

    def test_a_cut_name_that_names_a_plugin_or_module_is_a_word(self):
        line = 'pts/0  10.0.0.5  Sun Nov 15 10:01:02 2026   still logged in'
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        items = prepper.get_items_for_map('username', _stub_report({
            'sos_commands/login/last_-F': ''.join(
                f"{name} {line}\n" for name in (
                    'watchdog', 'thinkpad', 'database')),
            'sos_commands/getent/getent_passwd':
                'watchdog01:x:1201:1201::/home/watchdog01:/bin/bash\n'
                'thinkpad01:x:1202:1202::/home/thinkpad01:/bin/bash\n'
                'database01:x:1203:1203::/home/database01:/bin/bash\n'
                # a system account is no person
                'database:x:27:27::/var/lib/database:/sbin/nologin\n',
            'sos_commands/watchdog/wdctl': 'Device: /dev/watchdog\n',
            'sos_commands/kernel/lsmod':
                'Module                  Size  Used by\n'
                'thinkpad_acpi         163840  0\n',
        }))
        self.assertEqual(sorted(items),
                         ['database01', 'thinkpad01', 'watchdog01'])

    def test_a_long_name_is_found_as_ps_and_w_cut_it(self):
        parser = SoSUsernameParser(config={})
        for name in ('CrashOverride', 'phantom_phreak', 'acidburn',
                     'acidburnout', 'cerealkiller', 'cerealkilled'):
            parser.mapping.add(name)
        parser.generate_item_regexes()
        get = parser.mapping.get
        crash, phreak = get('CrashOverride'), get('phantom_phreak')
        line = ('crashov+  1234  0.0 bash; crashove pts/0; phantom+ 99; '
                'phantom_ pts/1 phantom_phreak')
        with parser.in_file('sos_commands/login/w'):
            self.assertEqual(
                parser.parse_line(line)[0],
                f"{crash}  1234  0.0 bash; {crash} pts/0; {phreak} 99; "
                f"{phreak} pts/1 {phreak}")
        # ps writes a name of eight characters whole, so there the first
        # eight of a longer one are none
        with parser.in_file('sos_commands/process/ps_auxwwwm'):
            self.assertEqual(
                parser.parse_line(line)[0],
                f"{crash}  1234  0.0 bash; crashove pts/0; {phreak} 99; "
                f"phantom_ pts/1 {phreak}")
            # a name of its own keeps its value, and a form two names are
            # cut short to is left as written
            self.assertEqual(
                parser.parse_line('acidburn acidbur+ cerealki cerealk+ '
                                  'cerealkiller')[0],
                f"{get('acidburn')} {get('acidburnout')} cerealki cerealk+ "
                f"{get('cerealkiller')}")
            self.assertEqual(parser.parse_string_for_keys('etc/crashove'),
                             'etc/crashove')
        # anywhere else the forms are no names, in a file or a path
        self.assertEqual(parser.parse_line(line)[0],
                         f"crashov+  1234  0.0 bash; crashove pts/0; "
                         f"phantom+ 99; phantom_ pts/1 {phreak}")
        self.assertEqual(parser.parse_string_for_keys('etc/crashove/x'),
                         'etc/crashove/x')
        # nor is one a name sos keeps, as what the OS calls itself, in w
        parser.mapping.keep({'opensuse'})
        parser.mapping.add('opensuse-adm')
        parser.generate_item_regexes()
        with parser.in_file('sos_commands/login/w'):
            self.assertEqual(parser.parse_line('opensuse pts/0 x')[0],
                             'opensuse pts/0 x')
            self.assertEqual(parser.parse_line('opensus+ pts/0 x')[0],
                             f"{get('opensuse-adm')} pts/0 x")

    def test_names_are_cut_short_in_the_tables_of_processes_and_logins(self):
        processes = ('sos_commands/process/ps_auxwwwm',
                     'sos_commands/process/ps_axo_pid_ppid_user',
                     'sos_commands/process/iotop_-b_-o',
                     'sos_commands/process/pidstat_-tl',
                     'sos_commands/kvm/top_-b_-d_1_-n_5',
                     'sos_commands/selinux/ps_auxZww')
        logins = ('sos_commands/login/w', 'sos_commands/login/who_-a',
                  'sos_commands/login/last', 'sos_commands/login/last_-F')
        for cls, paths in ((CutUserNames, processes),
                           (CutLoginNames, logins)):
            for path in processes + logins:
                self.assertEqual(bool(cls.files.match(path)),
                                 path in paths, (cls, path))
            for path in ('sos_commands/login/lastlog',
                         'sos_commands/login/lslogins', 'etc/passwd',
                         'var/log/secure', 'sos_commands/login/wtmp', 'ps',
                         'sos_commands/podman/podman_ps',
                         'sos_commands/process/pstree_-lp',
                         'sos_commands/ceph_mon/ceph/ps_x'):
                self.assertFalse(cls.files.match(path), path)

    def test_tarball_cut_short_gives_no_content(self):
        with tempfile.TemporaryDirectory() as workdir:
            root = self._report(workdir)
            with open(join(root, 'etc/garbage'), 'wb') as f:
                f.write(os.urandom(200000))
            tarball = join(workdir, 'sosreport-gibson.tar.xz')
            with tarfile.open(tarball, 'w:xz') as tar:
                tar.add(join(root, 'etc/hosts'),
                        arcname='sosreport-gibson/etc/hosts')
                tar.add(join(root, 'etc/garbage'),
                        arcname='sosreport-gibson/etc/garbage')
            with open(tarball, 'r+b') as f:
                f.truncate(os.path.getsize(tarball) // 2)
            archive = SoSReportArchive(tarball, workdir, False, 'keep')
            self.assertEqual(archive.get_file_content('etc/garbage'), '')

    def test_keyword_file_lines_are_keywords(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'keywords')
            with open(path, 'wb') as f:
                # with the byte order mark an editor may write first
                f.write(b'\xef\xbb\xbfacidburn \n\n  zero cool\ncl\xc3\xa9\n')
            prepper = KeywordPrepper(SoSOptions(
                keywords=['gibson'], keyword_file=path))
            self.assertEqual(prepper.get_items_for_map('keyword', None),
                             ['gibson', 'acidburn', 'zero cool', 'cl\xe9'])
            # as Windows editors save "Unicode" text
            for encoding in ('utf-16', 'utf-32', 'utf-16-be', 'utf-32-be'):
                with self.subTest(encoding=encoding):
                    with open(path, 'wb') as f:
                        if encoding.endswith('-be'):
                            f.write('\ufeff'.encode(encoding))
                        f.write('M\xfcller\r\nphreak\r\n'.encode(encoding))
                    prepper = KeywordPrepper(SoSOptions(
                        keywords=[], keyword_file=path))
                    self.assertEqual(
                        prepper.get_items_for_map('keyword', None),
                        ['M\xfcller', 'phreak'])

    def test_a_search_domain_of_one_label(self):
        # of three letters, and of two, as a country's code is
        for one in ('lan', 'io'):
            with self.subTest(domain=one):
                workdir = _workdir(self)
                root = self._report(workdir)
                for name, content in (
                        ('etc/resolv.conf',
                         f"search {one} ellingson.com\ndomain {one}\n"),
                        ('etc/sssd/sssd.conf',
                         '[sssd]\ndomains = default\n')):
                    with open(join(root, name), 'w', encoding='utf-8') as f:
                        f.write(content)
                archive = SoSReportArchive(root, workdir, False, 'keep')
                archive.extracted_path = root
                archive.is_extracted = True
                prepper = HostnamePrepper(SoSOptions(domains=[]))
                items = prepper.get_items_for_map('hostname', archive)
                self.assertIn(one, items)
                self.assertIn('ellingson.com', items)
                self.assertNotIn('default', items)
                self.assertEqual(prepper.item_kinds('hostname').get(one),
                                 'domain')

    def test_keyword_file_that_cannot_be_read_is_an_error(self):
        with tempfile.TemporaryDirectory() as workdir:
            for number, path in enumerate((join(workdir, 'nothing'),
                                           workdir)):
                with self.subTest(path=path):
                    with self.assertRaises(Exception) as err:
                        _in_place_cleaner(self, join(workdir, str(number)),
                                          start=False, keyword_file=path)
                    self.assertIn('--keyword-file', str(err.exception))

    def test_keyword_file_that_is_not_text_is_an_error(self):
        with tempfile.TemporaryDirectory() as workdir:
            path = join(workdir, 'keywords')
            # Latin-1, and UTF-16 with no byte order mark
            for number, content in enumerate((
                    b'acidburn\nM\xfcller\n',
                    'phreak\n'.encode('utf-16-le'))):
                with self.subTest(content=content):
                    with open(path, 'wb') as f:
                        f.write(content)
                    with self.assertRaises(Exception) as err:
                        _in_place_cleaner(self, join(workdir, str(number)),
                                          start=False, keyword_file=path)
                    self.assertIn(f"--keyword-file {path}: byte ",
                                  str(err.exception))

    def test_listed_values_are_taken_without_the_space_around_them(self):
        # as --keywords 'gibson, plague' and sos.conf's lists give them
        cleaner, parsers, cleaned = _clean_in_place(
            self, {'var/log/messages': 'plague at /home/kate on '
                                       'www.razor.example\n',
                   'sos_logs/sos.log': 'quiet\n'},
            keywords=['gibson', ' plague', ' '],
            usernames=['dade', ' kate '],
            domains=[' ellingson.example', '.razor.example',
                     'initech.example.'])
        self.assertEqual(cleaner.opts.keywords, ['gibson', 'plague'])
        self.assertEqual(cleaner.opts.usernames, ['dade', 'kate'])
        self.assertEqual(cleaner.opts.domains, ['ellingson.example',
                                                'razor.example',
                                                'initech.example'])
        line = cleaned['var/log/messages']
        for map_key, item in (('keyword_map', 'plague'),
                              ('username_map', 'kate'),
                              ('hostname_map', 'www.razor.example')):
            self.assertNotIn(item, line)
            self.assertIn(parsers[map_key].mapping.get(item), line)

    def test_a_domain_with_an_empty_label_is_refused(self):
        with tempfile.TemporaryDirectory() as workdir:
            # and one of one label that is a public one, or too short
            for number, domain in enumerate(('ellingson..example', '.',
                                             'com', 'ab')):
                with self.subTest(domain=domain):
                    with self.assertRaises(Exception) as err:
                        _in_place_cleaner(self, join(workdir, str(number)),
                                          start=False, domains=[domain])
                    self.assertIn('--domains', str(err.exception))
