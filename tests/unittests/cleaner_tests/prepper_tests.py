# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import tempfile
import unittest
from os.path import join

import sos.policies
from sos.cleaner import SoSCleaner
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.preppers import SoSPrepper
from sos.cleaner.preppers.hostname import HostnamePrepper
from sos.cleaner.preppers.ip import IPPrepper
from sos.cleaner.preppers.usernames import UsernamePrepper
from sos.cleaner.archives.sos import SoSReportArchive
from sos.options import SoSOptions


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

    def test_hostname_prepper_etc_hosts_short_name_obfuscated(self):
        """Verify that short hostnames added from /etc/hosts are actually
        obfuscated during file parsing."""
        workdir = join(sos.policies.load().get_tmp_dir(None),
                       'sos_avocado_testing')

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
        parser = SoSHostnameParser(config={}, workdir=workdir)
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

            def get_file_content(self, _path):
                return ''

            def set_parsers(self, parsers):
                pass

        class StubCleaner:
            def __init__(self, parser):
                self.parsers = [parser]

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
            with tempfile.TemporaryDirectory() as workdir:
                parser = SoSUsernameParser(config={}, workdir=workdir)
                SoSCleaner._prepare_archive_with_prepper(
                    StubCleaner(parser), StubArchive(),
                    OrderedPrepper(SoSOptions(), order)
                )
                results.append(dict(parser.mapping.dataset))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]['acidburn'], 'obfuscateduser0')
        self.assertEqual(results[0]['zerocool'], 'obfuscateduser2')

    def test_local_hostname_seeded_first(self):
        """The report's own hostname is host0 and its domain is
        obfuscateddomain0 even when /etc/hosts entries sort ahead of it"""
        class StubArchive:
            ui_name = 'stub'
            is_sos = True
            is_insights = False
            is_extracted = False
            archive_path = ''

            def get_file_content(self, path):
                if path == 'sos_commands/host/hostname_-f':
                    return 'zerocool.gibson.net'
                if path == 'etc/hosts':
                    return ('10.73.1.5 acidburn.ellingson.net acidburn\n'
                            '10.73.1.6 cerealkiller.gibson.net\n')
                return ''

            def set_parsers(self, parsers):
                pass

        class StubCleaner:
            def __init__(self, parser):
                self.parsers = [parser]

            def log_debug(self, msg, caller=None):
                pass

        with tempfile.TemporaryDirectory() as workdir:
            parser = SoSHostnameParser(config={}, workdir=workdir)
            SoSCleaner._prepare_archive_with_prepper(
                StubCleaner(parser), StubArchive(),
                HostnamePrepper(SoSOptions(domains=[]))
            )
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
        workdir = join(sos.policies.load().get_tmp_dir(None),
                       'sos_avocado_testing')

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
        parser = SoSHostnameParser(config={}, workdir=workdir)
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
        workdir = join(sos.policies.load().get_tmp_dir(None),
                       'sos_avocado_testing')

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
        parser = SoSHostnameParser(config={}, workdir=workdir)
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

    def test_username_prepper_sssd_conf_values_are_obfuscated(self):
        """Login names sourced from SSSD config must actually be obfuscated
        by the username parser."""
        workdir = join(sos.policies.load().get_tmp_dir(None),
                       'sos_avocado_testing')

        class MockArchive:
            is_sos = True
            is_insights = False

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
        parser = SoSUsernameParser(config={}, workdir=workdir)
        for item in items:
            parser.mapping.add(item)

        line = 'users = goldberl'
        result = parser.parse_line(line)[0]
        self.assertNotIn('goldberl', result,
                         'SSSD login name was not obfuscated')
