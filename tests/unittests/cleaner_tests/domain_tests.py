# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import unittest
from os.path import join
from unittest import mock

from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.finders.held_words import HeldWords
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.engine.scan import ScanResult, module_words_in
from sos.cleaner.preppers.hostname import HostnamePrepper
from sos.cleaner.engine.rounds import AllocationRounds
from sos.options import SoSOptions
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _clean_in_place,
                                                         _content, _frozen,
                                                         _pass_two,
                                                         _stub_report)


class WildcardDomainTests(_ArchiveFixture, unittest.TestCase):
    """A name right after '*.' is a domain: the wildcard, the name and the
    hosts the wildcard stands for are written under one domain value."""

    PROBE = ['domain: apps.ocp.example.com',
             'san: DNS:*.apps.ocp.example.com, DNS:api.ocp.example.com',
             'url: https://grafana.apps.ocp.example.com/login']

    def _clean(self, lines, known=()):
        """Clean ``lines`` as a file of one archive, with example.com
        loaded; return the lines written and the hostname map."""
        workdir, root = self._fixture(
            {'etc/ingress.yaml': ''.join(f"{line}\n" for line in lines)})
        cleaner = self._cleaner(join(workdir, 'run'), known=known,
                                start=True)
        cleaner.generate_parser_item_regexes()
        archive = DataDirArchive(root, cleaner.tmpdir, False, 'obfuscate')
        archive.engine.parsers = cleaner.parsers
        cleaner.results.completed_reports = []
        cleaner.clean_archives([archive], 1)
        self.assertEqual(cleaner.results.report_errors, [])
        names = {p.map_file_key: p.mapping
                 for p in cleaner.parsers}['hostname_map']
        return _content(join(root, 'etc/ingress.yaml')).splitlines(), names

    def test_a_wildcard_makes_a_domain_of_its_name(self):
        # the wildcard after the bare name, and before it
        for lines in (self.PROBE, self.PROBE[1:] + self.PROBE[:1]):
            with self.subTest(first=lines[0]):
                written, names = self._clean(lines)
                domain = names.known('apps.ocp.example.com')
                self.assertRegex(domain, r'^obfuscateddomain\d+\.com$')
                self.assertIn(f"domain: {domain}", written)
                self.assertIn(f"DNS:*.{domain},", ' '.join(written))
                grafana = names.known('grafana.apps.ocp.example.com')
                self.assertRegex(grafana, rf'^host\d+\.{domain}$')
                self.assertIn(f"url: https://{grafana}/login", written)

    def test_the_short_name_of_a_host_with_a_wildcard_is_replaced(self):
        written, names = self._clean([
            'san: DNS:razorblade.example.com, DNS:*.razorblade.example.com',
            'rsync to razorblade finished'])
        domain = names.known('razorblade.example.com')
        self.assertRegex(domain, r'^obfuscateddomain\d+\.com$')
        short = names.known('razorblade')
        self.assertRegex(short, r'^host\d+$')
        self.assertEqual(written, [f"san: DNS:{domain}, DNS:*.{domain}",
                                   f"rsync to {short} finished"])

    def test_a_wildcard_under_an_unknown_domain_is_left_as_written(self):
        line = 'other: *.dev.zerocool.org web.dev.zerocool.org'
        written, names = self._clean([line])
        self.assertEqual(written, [line])
        self.assertIsNone(names.known('dev.zerocool.org'))

    def test_a_name_held_as_a_host_keeps_its_value(self):
        # as a mapping file written before wildcards were known has it
        written, names = self._clean(
            self.PROBE, known=[('hostname_map', 'apps.ocp.example.com')])
        held = names.known('apps.ocp.example.com')
        self.assertRegex(held, r'^host\d+\.obfuscateddomain\d+\.com$')
        self.assertIn(f"DNS:*.{held},", ' '.join(written))
        self.assertIn(f"domain: {held}", written)

    def test_a_host_kind_gives_way_to_any_but_a_yielding_one(self):
        name = 'apps.home'
        for label, kinds, kind in (
                ('wildcard first', ('wildcard', 'host'), 'wildcard'),
                ('wildcard last', ('host', 'wildcard'), 'wildcard'),
                ('audit first', ('audit', 'host'), 'host'),
                ('audit last', ('host', 'audit'), 'host'),
                ('plain last', ('host', None), 'host')):
            result = ScanResult()
            for num, each in enumerate(kinds):
                result.add('hostname_map', name, ('a', num, 0), each)
            with self.subTest(label):
                self.assertEqual(result.kind('hostname_map', name), kind)

    def test_an_audit_kind_is_kept_only_while_no_match_is_plain(self):
        name = 'static.88.99.1.2.clients.example.net'
        plain, audit, wild = ScanResult(), ScanResult(), ScanResult()
        plain.add('hostname_map', name, ('a', 1, 0))
        audit.add('hostname_map', name, ('b', 1, 2), 'audit')
        audit.add('hostname_map', name, ('b', 2, 2), 'audit')
        wild.add('hostname_map', name, ('c', 1, 2), 'wildcard')
        self.assertEqual(audit.kind('hostname_map', name), 'audit')
        for label, results, kind in (
                ('plain first', (plain, audit), None),
                ('plain last', (audit, plain), None),
                ('wildcard first', (wild, audit), 'wildcard'),
                ('wildcard last', (audit, wild), 'wildcard'),
                # a wildcard is kept whatever else was found
                ('plain, then wildcard', (plain, wild), 'wildcard'),
                ('wildcard, then plain', (wild, plain), 'wildcard'),
                ('audit alone', (audit, audit), 'audit')):
            merged = ScanResult()
            for result in results:
                merged.merge(result)
            with self.subTest(label):
                self.assertEqual(merged.kind('hostname_map', name), kind)
                self.assertEqual(
                    merged.items['hostname_map'],
                    {name: min(result.items['hostname_map'][name]
                               for result in results)})


class DomainPathTests(unittest.TestCase):
    """Domains the configuration names are loaded whole, so that no label
    of theirs becomes a host word; names and domains are looked up in any
    case; a service label stays; a domain written as an LDAP DN is
    replaced as a DN."""

    FILES = {
        'etc/resolv.conf': 'search cloud.ellingson.com\n',
        'etc/krb5.conf': '[libdefaults]\n default_realm = CORP.INITECH.COM\n'
                         '[domain_realm]\n .corp.initech.com = '
                         'CORP.INITECH.COM\n',
        'etc/sssd/sssd.conf': '[domain/ad]\nad_domain = ad.initech.com\n'
                              'ldap_search_base = dc=ad,dc=initech,dc=com\n',
        'var/log/messages':
            'cloud-init[812]: up on gibson.cloud.ellingson.com\n'
            'internal network up\n'
            'kinit admin@CORP.INITECH.COM for corp.initech.com\n'
            'srv _ldap._tcp.dc._msdcs.corp.initech.com '
            '_kerberos._udp.corp.initech.com\n'
            'sites-enabled msdcs\n'
            'base dc=ad,dc=initech,dc=com DC=CORP, DC=INITECH, DC=COM '
            'dc=example,dc=org\n'
            'news bbc.co.uk www.ellingson.co.uk\n'
            'ip_gibson.cloud.ellingson.com\n'
            'sso via https://sso.ellingson.com/auth for alice@initech.com\n',
    }

    @classmethod
    def setUpClass(cls):
        # cleaned once, with the cleanups of a case of its own
        case = unittest.TestCase()
        cls.addClassCleanup(case.doCleanups)
        _, parsers, cleaned = _clean_in_place(
            case, cls.FILES,
            domains=['internal.ellingson.com', 'ellingson.co.uk'])
        cls.cleaned = (cleaned['var/log/messages'].splitlines(),
                       parsers['hostname_map'].mapping)

    def test_configured_domains_are_loaded_whole_in_any_case(self):
        lines, names = self.cleaned
        corp = names.known('corp.initech.com')
        self.assertRegex(corp, r'^obfuscateddomain\d+\.com$')
        self.assertEqual(names.known('CORP.INITECH.COM'), corp.upper())
        # no label of a domain the configuration names is a host word
        for word in ('cloud', 'internal', 'corp', 'ad'):
            self.assertNotIn(word, names.hosts)
            self.assertIsNone(names.known(word))
        self.assertEqual(lines[0], 'cloud-init[812]: up on '
                         f"{names.known('gibson.cloud.ellingson.com')}")
        self.assertRegex(lines[0], r' host\d+\.obfuscateddomain\d+\.com$')
        self.assertEqual(lines[1], 'internal network up')
        self.assertEqual(lines[2], f"kinit admin@{corp.upper()} for {corp}")
        # a domain of two labels under a country's own is no domain
        self.assertNotIn('co', names._domains)
        self.assertEqual(lines[6], 'news bbc.co.uk '
                         f"www.{names.known('ellingson.co.uk')}")
        # a '_' after a word still parts it from a name
        self.assertEqual(lines[7], 'ip_' + names.known(
            'gibson.cloud.ellingson.com'))

    def test_a_countrys_second_levels_hold_organizations(self):
        for domain, organization in (
                ('lab.ellingson.com', 'ellingson.com'),
                ('www.ellingson.co.uk', 'ellingson.co.uk'),
                ('mail.royalfree.nhs.uk', 'royalfree.nhs.uk'),
                ('ellingson.ltd.uk', 'ellingson.ltd.uk'),
                ('www.dia.govt.nz', 'dia.govt.nz'),
                ('www.interieur.gouv.fr', 'interieur.gouv.fr'),
                ('portal.sat.gob.mx', 'sat.gob.mx'),
                ('nhs.uk', None)):
            with self.subTest(domain=domain):
                self.assertEqual(
                    SoSHostnameMap._organization_domain(domain),
                    organization)

    def test_a_configured_domain_brings_its_organization_domain(self):
        lines, names = self.cleaned
        # the parents of cloud.ellingson.com and corp.initech.com, loaded
        # whole as well; ellingson.co.uk is its organization's own
        for parent in ('ellingson.com', 'initech.com'):
            self.assertRegex(names.known(parent),
                             r'^obfuscateddomain\d+\.com$')
        self.assertNotIn('ellingson', names.hosts)
        self.assertEqual(
            lines[8], f"sso via https://{names.known('sso.ellingson.com')}"
                      f"/auth for alice@{names.known('initech.com')}")

    def test_a_name_after_a_percent_escape_starts_after_its_digits(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.example.com')
        parser.mapping.add('gibson.ellingson.example.com')
        gibson = parser.mapping.get('gibson.ellingson.example.com')
        for line, expected in (
                ('redirect=https%3A%2F%2Fgibson.ellingson.example.com%2Fx',
                 f"redirect=https%3A%2F%2F{gibson}%2Fx"),
                ('q=%22gibson.ellingson.example.com%22',
                 f"q=%22{gibson}%22"),
                ('user%40plague.ellingson.example.com',
                 'user%40' +
                 parser.mapping.get('plague.ellingson.example.com'))):
            with self.subTest(line=line):
                # pass one finds the name the escape's digits come before
                self.assertNotIn('2f', ' '.join(
                    item for item, _ in parser.scan_line(line)))
                self.assertEqual(parser.parse_line(line)[0], expected)
        self.assertEqual([key for key in parser.mapping.dataset
                          if key[:2] in ('2f', '22', '40')], [])

    def test_a_name_whose_first_letters_are_hex_digits_is_whole(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.example.com')
        for name in ('dbserver', 'dev01', 'cache02', 'ad', 'fe'):
            whole = f"{name}.ellingson.example.com"
            for line in (f"%{whole}", f"LIKE '%{whole}'", f"%2F{whole}",
                         f"%3a%2f%2f{whole}", f"%40{whole}", f"%7E{whole}"):
                with self.subTest(line=line):
                    # pass one finds no name but the whole one
                    self.assertLessEqual(
                        {item for item, _ in parser.scan_line(line)},
                        {whole})
                    self.assertEqual(
                        parser.parse_line(line)[0],
                        line.replace(whole, parser.mapping.get(whole)))
        names = ('dbserver', 'dev01', 'cache02', 'ad', 'fe')
        full = {f"{name}.ellingson.example.com" for name in names}
        # no name made of what follows the first two letters
        self.assertLessEqual(full, set(parser.mapping.dataset))
        # and the label of the domain under 'example.com', see
        # OrganizationLabelTests
        self.assertLessEqual(set(parser.mapping.dataset),
                             full | set(names) |
                             {'ellingson.example.com', 'example', 'ellingson'})

    def test_a_name_after_a_literal_percent_starts_after_it(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.example.com')
        domain = parser.mapping.get('ellingson.example.com')
        lines = ("WHERE email LIKE '%ellingson.example.com'",
                 '%ELLINGSON.EXAMPLE.COM\\admins ALL=(ALL) ALL',
                 'allow %newhost.ellingson.example.com',
                 'printf("%s.ellingson.example.com", h); %H.ellingson.'
                 'example.com')
        self.assertEqual(
            [item for line in lines for item, _ in parser.scan_line(line)
             if 'newhost' in item], ['newhost.ellingson.example.com'])
        newhost = parser.mapping.get('newhost.ellingson.example.com')
        cleaned = [parser.parse_line(line)[0] for line in lines]
        self.assertEqual(cleaned[0], f"WHERE email LIKE '%{domain}'")
        self.assertEqual(cleaned[1].lower(),
                         f"%{domain}\\admins all=(all) all")
        self.assertEqual(cleaned[2], f"allow %{newhost}")
        # a one-letter directive is no host
        self.assertEqual(cleaned[3], f'printf("%s.{domain}", h); '
                                     f'%H.{domain}')

    def test_service_labels_stay(self):
        lines, names = self.cleaned
        corp = names.known('corp.initech.com')
        self.assertEqual(lines[3], f"srv _ldap._tcp.dc._msdcs.{corp} "
                                   f"_kerberos._udp.{corp}")
        self.assertEqual(lines[4], 'sites-enabled msdcs')
        for label in ('msdcs', 'tcp', 'sites', 'kerberos'):
            self.assertNotIn(label, names.hosts)

    def test_a_domain_written_as_a_dn_is_replaced_as_one(self):
        lines, names = self.cleaned
        ad_labels = names.known('ad.initech.com').split('.')
        corp_labels = names.known('corp.initech.com').upper().split('.')
        # label by label, in the attribute's case and with its separator;
        # a DN of a domain no file names stays
        self.assertEqual(
            lines[5],
            'base ' + ','.join(f"dc={label}" for label in ad_labels) + ' '
            + ', '.join(f"DC={label}" for label in corp_labels)
            + ' dc=example,dc=org')
        # a DN is stored in its dotted form only
        self.assertFalse([key for key in names.dataset if '=' in key])
        # and so is one that is a value, in any case
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('corp.initech.com')
        for line in ('ldap_search_base=dc=corp,dc=initech,dc=com',
                     'searchBase=DC=corp,DC=initech,DC=com',
                     'LDAP_BASE_DN=dc=corp, dc=initech, dc=com',
                     'ldap.base=DC=CORP,DC=INITECH,DC=COM',
                     'base=Dc=corp,dC=initech,DC=com'):
            with self.subTest(line=line):
                key, dn = line.split('=', 1)
                self.assertEqual(parser.parse_line(line)[0],
                                 f"{key}={parser.mapping.get(dn)}")
                self.assertNotIn('initech', parser.parse_line(line)[0].lower())
        # 'xdc=' is no attribute of a DN
        self.assertEqual(parser.scan_line('xdc=corp,dc=initech,dc=com'), [])

    def test_a_dn_under_a_loaded_domain_gets_the_value_of_its_name(self):
        names = SoSHostnameMap()
        corp = names.add_domain('corp.initech.com')
        for dn, dotted in (('dc=sales,dc=corp,dc=initech,dc=com',
                            'sales.corp.initech.com'),
                           ('DC=HR,DC=CORP,DC=INITECH,DC=COM',
                            'HR.CORP.INITECH.COM')):
            with self.subTest(dn=dn):
                self.assertEqual(names.candidate(dn), dn.lower())
                value = names.get(dn)
                self.assertEqual(value, names._as_dn(dn, names.known(dotted)))
                self.assertNotIn(dotted.split('.', maxsplit=1)[0].lower(),
                                 value.lower())
                self.assertTrue(value.lower().endswith(
                    ','.join(f"dc={label}" for label in corp.split('.')[1:])))
                self.assertIn(dotted.lower(), names.dataset)
                self.assertNotIn(dn, names.dataset)
                self.assertNotIn(dn.lower(), names.dataset)
        # a DN of a domain no loaded one holds is no candidate
        self.assertIsNone(names.candidate('dc=example,dc=org'))
        self.assertEqual(names.get('dc=example,dc=org'), 'dc=example,dc=org')

    def test_a_name_a_search_list_made_of_a_dot_com_is_replaced(self):
        # as a resolver writes 'github.com' with each domain of its list
        for domain in ('ellingson.org', 'lab.ellingson.com',
                       'ellingson.co.uk'):
            with self.subTest(domain=domain):
                names = [f"github.com.{domain}",
                         f"mirror.centos.com.{domain}", f"cdn.com.{domain}"]
                _, parsers, cleaned = _clean_in_place(self, {
                    'etc/resolv.conf': f"search {domain}\n",
                    'var/log/messages': ''.join(
                        f"query[A] {name}\n" for name in names)})
                mapping = parsers['hostname_map'].mapping
                lines = cleaned['var/log/messages'].splitlines()
                self.assertEqual(
                    lines, [f"query[A] {mapping.get(name)}" for name in names])
                self.assertNotIn('ellingson', ' '.join(lines))
                self.assertEqual(mapping.unallocated, {})

    def test_a_name_a_search_list_doubled_is_replaced_whole(self):
        for search, names in (
                ('ellingson.com', [
                    'mirror.ellingson.com.ellingson.com',
                    'gibson.ellingson.com.ellingson.com',
                    'shop-ellingson-com.ellingson.com',
                    'ellingson.com.ellingson.com']),
                ('ellingson.com lab.ellingson.com', [
                    'mirror.lab.ellingson.com.ellingson.com',
                    'lab.ellingson.com.ellingson.com',
                    'dc1.lab.ellingson.com.lab.ellingson.com'])):
            with self.subTest(search=search):
                _, parsers, cleaned = _clean_in_place(self, {
                    'etc/resolv.conf': f"search {search}\n",
                    'var/log/messages': ''.join(
                        f"query[A] {name}\n" for name in names) +
                    'at com.ellingson.db.Pool(Pool.java:12)\n'})
                mapping = parsers['hostname_map'].mapping
                lines = cleaned['var/log/messages'].splitlines()
                self.assertEqual(lines[:-1], [
                    f"query[A] {mapping.get(name)}" for name in names])
                # a Java package's reversed domain is replaced still
                self.assertEqual(
                    lines[-1],
                    f"at com.{mapping.get('ellingson.com').split('.')[0]}"
                    f".db.Pool(Pool.java:12)")
                self.assertNotIn('ellingson', ' '.join(lines))
                self.assertEqual(mapping.unallocated, {})

    def test_no_value_holds_a_loaded_domain(self):
        mapping = SoSHostnameMap()
        for domain in ('ellingson.com', 'initech.co.uk'):
            mapping.add_domain(domain)
        for value in ('host1.ellingson.com', 'ellingson.com.obfuscateddomain2',
                      'x.ellingson.com.obfuscateddomain2.com',
                      'host1.initech.co.uk'):
            with self.subTest(value=value):
                self.assertEqual(mapping.refusal('acid.burn', value),
                                 "it holds a real domain")
        for value in ('host1.obfuscateddomain0.com', 'host1.com',
                      'ellingson.host1.org', 'host1.ellingsoncom.com',
                      'co.uk.host1'):
            with self.subTest(value=value):
                self.assertIsNone(mapping.refusal('acid.burn', value))
        # what is no name of the site stays as written
        for item in ('com.redhat.Anaconda', 'com.ellingson.app',
                     'localhost.localdomain', 'gibson.localdomain',
                     'com.lan'):
            with self.subTest(item=item):
                self.assertEqual(mapping.get(item), item)

    def test_a_name_stored_in_another_case_is_found(self):
        # a mapping file from before names were stored in lower case
        names = SoSHostnameMap(config={
            'version': SoSHostnameMap.version,
            'entries': {'GIBSON.EXAMPLE.COM': 'HOST0.OBFUSCATEDDOMAIN0.COM',
                        'EXAMPLE.COM': 'OBFUSCATEDDOMAIN0.COM'}})
        self.assertEqual(names.known('gibson.example.com'),
                         'host0.obfuscateddomain0.com')
        self.assertEqual(names.get('Gibson.Example.com'),
                         'host0.obfuscateddomain0.com')
        self.assertIsNone(names.candidate('gibson.example.com'))
        # a new name is stored in lower case, and written in its own
        names.add('ACIDBURN.EXAMPLE.COM')
        self.assertIn('acidburn.example.com', names.dataset)
        self.assertNotIn('ACIDBURN.EXAMPLE.COM', names.dataset)
        self.assertEqual(names.get('ACIDBURN.EXAMPLE.COM'),
                         names.get('acidburn.example.com').upper())


class OrganizationLabelTests(unittest.TestCase):
    """The label of the organization a loaded domain is registered by, as
    'quintarra' of 'lab.quintarra.net', is replaced where it stands alone"""

    def test_the_label_is_replaced_where_it_names_the_domain(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('lab.quintarra.net')
        parser.mapping.add_domain('quintarra.net')
        parser.mapping.add_domain('core.net')
        parser.generate_item_regexes()
        # with the first label of the first domain's value
        org = parser.mapping.get('lab.quintarra.net').split('.')[0]
        self.assertEqual(parser.mapping.get('quintarra'), org)
        cases = (
            ('[quintarra-base]', f"[{org}-base]"),
            ('Domain=[QUINTARRA] OS=[Unix]', f"Domain=[{org}] OS=[Unix]"),
            ('joined domain QUINTARRA', f"joined domain {org}"),
            ('   workgroup = QUINTARRA', f"   workgroup = {org}"),
            ('QUINTARRA\\dade logged in', f"{org}\\dade logged in"),
            ('"user": "quintarra\\\\dade"', f'"user": "{org}\\\\dade"'),
            ('quintarra.repo', f"{org}.repo"),
            # a word, or in another context, the label is no domain's
            ('quintarras and xquintarra', 'quintarras and xquintarra'),
            ('Quintarra Ltd, quintarra-dc01', 'Quintarra Ltd, quintarra-dc01'),
            ('domain quintarra', 'domain quintarra'),
            ('Core(s) per socket:  4', 'Core(s) per socket:  4'))
        for line, cleaned in cases:
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
        # nor is a path renamed for it
        for name in ('etc/yum.repos.d/quintarra.repo',
                     'etc/cloud/cloud.cfg.d/90-quintarra.cfg',
                     'proc/sys/kernel/core_pattern'):
            with self.subTest(name=name):
                self.assertEqual(parser.parse_string_for_keys(name), name)
        # where a mapping file gives it, and in pass two
        again = SoSHostnameParser(config={
            'hostname_map': parser.mapping.export_section()})
        again.generate_item_regexes()
        with _pass_two(self, again):
            again.prepare_lookups()
            for line, cleaned in cases:
                with self.subTest(line=line, loaded=True):
                    self.assertEqual(again.parse_line(line)[0], cleaned)

    def test_the_label_is_replaced_in_the_forms_that_name_its_domain(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('quintarra.net')
        parser.generate_item_regexes()
        org = parser.mapping.get('quintarra')
        kept = (
            # a C or JSON escape in lower case is no Windows domain's
            '"0 kB quintarra\\nretry"',
            # a file's name, one of sysctl's keys, prose, a longer name
            'quintarra.conf, quintarra.py and quintarra.service',
            'vm.quintarra.ratio = 10', 'org.quintarra',
            'Quintarra support portal', 'quintarra-dc01 is up',
            'the domain quintarra')
        cases = (
            # Samba, winbind and sssd
            ('idmap config QUINTARRA : range = 10000-999999',
             f"idmap config {org} : range = 10000-999999"),
            ('QUINTARRA : active connection', f"{org} : active connection"),
            ('QUINTARRA', org),
            ('[domain/QUINTARRA]', f"[domain/{org}]"),
            ('domains = ad.example.com, QUINTARRA',
             f"domains = ad.example.com, {org}"),
            ('ntlm_auth --domain=QUINTARRA', f"ntlm_auth --domain={org}"),
            ('QUINTARRA+dade', f"{org}+dade"),
            ('QUINTARRA\\nancy', f"{org}\\nancy"),
            ('workgroup = Quintarra', f"workgroup = {org}"),
            ('winbindd: joined domain QUINTARRA.',
             f"winbindd: joined domain {org}."),
            # the organization's other domains, and names under them
            ('relay to mx1.quintarra.org', f"relay to mx1.{org}.org"),
            ('ops@quintarra.co.uk', f"ops@{org}.co.uk"),
            ('base dc=quintarra,dc=local', f"base dc={org},dc=local"),
            ('default_realm = AD.QUINTARRA.LOCAL',
             f"default_realm = AD.{org}.LOCAL"),
            ('at org.quintarra.app.Main', f"at org.{org}.app.Main"),
            ('vpn.quintarra.intra: up', f"vpn.{org}.intra: up"),
            ('mount api-gw.quintarra.prod.east.cluster.zzt:/srv',
             f"mount api-gw.{org}.prod.east.cluster.zzt:/srv"),
            ('joined vpn.quintarra.intra.', f"joined vpn.{org}.intra.")
        ) + tuple((line, line) for line in kept)
        for line, cleaned in cases:
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
        self.assertEqual(
            parser.parse_string_for_keys('etc/pki/vpn.quintarra.intra.crt'),
            'etc/pki/vpn.quintarra.intra.crt')

    def test_a_child_domains_label_is_replaced_where_windows_names_it(self):
        parser = SoSHostnameParser(config={})
        for domain in ('newyork.ellingson.com', 'global.ellingson.com',
                       'ellingson.com'):
            parser.mapping.add_domain(domain)
        parser.generate_item_regexes()
        child = parser.mapping.get('newyork.ellingson.com').split('.')[0]
        org = parser.mapping.get('ellingson.com').split('.')[0]
        self.assertNotEqual(child, org)
        self.assertEqual(parser.mapping.get('ellingson'), org)
        # a label kept as a word is given no value
        self.assertNotIn('global', parser.mapping.dataset)
        mineral = parser.mapping.get('ellingson.com').upper()
        cases = (
            ('NEWYORK\\dade logged in', f"{child}\\dade logged in"),
            ('NEWYORK+dade', f"{child}+dade"),
            ('   workgroup = NEWYORK', f"   workgroup = {child}"),
            ('idmap config NEWYORK : backend = rid',
             f"idmap config {child} : backend = rid"),
            ('rw,domain=NEWYORK,username=dade',
             f"rw,domain={child},username=dade"),
            ('NEWYORK : active connection', f"{child} : active connection"),
            ('krbtgt/NEWYORK@ELLINGSON.COM', f"krbtgt/{child}@{mineral}"),
            # a subject as OpenSSL before 3.2 prints it, and LDIF
            ('Issuer: DC = com, DC = ellingson, DC = newyork, CN = NYCA',
             f"Issuer: DC = com, DC = {org}, DC = {child}, CN = NYCA"),
            ('DC = ellingson, DC = com', f"DC = {org}, DC = com"),
            ('dc: newyork', f"dc: {child}"),
            ('dc: ellingson', f"dc: {org}"),
            # where the label is more often a word than a domain's
            ('newyork.repo [newyork] newyork-base',
             'newyork.repo [newyork] newyork-base'),
            ('mx1.newyork.org, newyork.net', 'mx1.newyork.org, newyork.net'),
            ('flights to newyork', 'flights to newyork'),
            ('GLOBAL\\dade', 'GLOBAL\\dade'))
        for line, cleaned in cases:
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)
        # with no domain of the organization's own, a value for its label
        # that the domain is given once loaded
        alone = SoSHostnameMap(config={})
        alone.add_domain('newyork.ellingson.com')
        self.assertRegex(alone.get('ellingson'), r'^obfuscateddomain\d+$')
        self.assertNotEqual(alone.get('ellingson'), alone.get('newyork'))
        # where a mapping file gives them, and in pass two
        again = SoSHostnameParser(config={
            'hostname_map': alone.export_section()})
        again.generate_item_regexes()
        child, org = (alone.get(label) for label in ('newyork', 'ellingson'))
        new = again.mapping.add_domain('zerocool.net').split('.')[0]
        self.assertNotIn(new, (child, org))
        with _pass_two(self, again):
            again.prepare_lookups()
            self.assertEqual(
                again.parse_line('NEWYORK\\dade ELLINGSON+dade')[0],
                f"{child}\\dade {org}+dade")
        self.assertEqual(alone.add_domain('ellingson.org'),
                         f"{alone.get('ellingson')}.org")

    def test_a_host_named_as_the_label_is_replaced_wherever_it_stands(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('quintarra.net')
        parser.mapping.add_domain('nightjar.net')
        parser.mapping.leave_report_words((), {'nightjar'})
        org = parser.mapping.get('quintarra')
        # as /etc/hosts' '10.77.1.5 quintarra' and '10.77.1.6 nightjar'
        # give them, after the host's own name loaded its domain
        for host in ('quintarra', 'nightjar'):
            parser.mapping.add_item(host)
        parser.generate_item_regexes()
        for line in ('ssh quintarra', 'nfs: server quintarra not responding',
                     'quintarra:/export/home /home nfs defaults 0 0'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0],
                                 line.replace('quintarra', org))
        self.assertEqual(parser.parse_string_for_keys('mnt/quintarra/x'),
                         f"mnt/{org}/x")
        # a kernel module's word stays one
        line = 'hid_nightjar 0003:1B1C:1B3D.0001: probe failed'
        self.assertEqual(parser.parse_line(line)[0], line)

    def test_a_mapping_files_label_in_another_case_is_replaced(self):
        # a mapping file edited by hand, or merged from another tool
        parser = SoSHostnameParser(config={})
        parser.mapping = SoSHostnameMap(config={'version': 1, 'entries': {
            'quintarra.co.uk': 'obfuscateddomain0.co.uk',
            'Quintarra': 'obfuscateddomain0'}})
        parser.generate_item_regexes()
        with _pass_two(self, parser):
            parser.prepare_lookups()
            for line in ('workgroup = QUINTARRA', 'Quintarra\\dade'):
                with self.subTest(line=line):
                    self.assertEqual(
                        parser.parse_line(line)[0],
                        line.replace(line.split()[-1].split('\\')[0],
                                     'obfuscateddomain0'))

    def test_a_label_in_a_case_outside_ascii_is_left_as_written(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.net')
        parser.generate_item_regexes()
        org = parser.mapping.get('ellingson')
        # what the pattern's re.I matches and lower() makes no label of: a
        # capital I with a dot, a dotless i, and a long s
        for other in ('ELL\u0130NGSON', 'ell\u0131ngson', 'ellings\u017fon'):
            for line in (f'ELLINGSON\\dade, {other}\\zerocool',
                         f'[ellingson-base] [{other}-base]',
                         f'mx1.ellingson.org mx2.{other}.org',
                         f'dc=ellingson,dc=net dc={other},dc=net'):
                with self.subTest(line=line):
                    cleaned = parser.parse_line(line)[0]
                    self.assertIn(org, cleaned)
                    self.assertNotIn('ellingson', cleaned.lower())
                    self.assertIn(other, cleaned)

    def test_a_label_named_as_a_keyword_is_replaced_wherever_it_stands(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('quintarra.net')
        parser.generate_item_regexes()
        org = parser.mapping.get('quintarra')
        parser.mapping.heed_whole_words(set(), keywords={'quintarra'})
        self.assertEqual(parser.parse_line('Quintarra Ltd')[0], f"{org} Ltd")
        self.assertEqual(
            parser.parse_string_for_keys('etc/yum.repos.d/quintarra.repo'),
            f"etc/yum.repos.d/{org}.repo")

    def test_a_generic_label_or_a_vendors_is_no_organization(self):
        parser = SoSHostnameParser(config={})
        for domain in ('home.ellingson.co.uk', 'corp.example.com',
                       'internal.net', 'backup.org', 'access.redhat.com',
                       'mail.gibson.localdomain'):
            parser.mapping.add_domain(domain)
        parser.mapping.get('cloud.ellingson.co.uk')
        parser.generate_item_regexes()
        # under a country's second-level domain, the label before it
        org = parser.mapping.get('home.ellingson.co.uk').split('.')[0]
        self.assertEqual(parser.parse_line('ELLINGSON\\dade')[0],
                         f"{org}\\dade")
        # and none of a domain that is not obfuscated
        for label in ('redhat', 'gibson'):
            self.assertNotIn(label, parser.mapping.dataset)
        for line in ('example code', 'internal error', 'nightly backup',
                     'redhat-release', 'home corp'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)
        # and a host's short name that is one is kept as a word too
        for name in ('etc/redhat-release', 'etc/cloud/cloud.cfg'):
            with self.subTest(name=name):
                self.assertEqual(parser.parse_string_for_keys(name), name)

    def test_a_vendors_label_or_a_kernel_modules_word_is_kept(self):
        parser = SoSHostnameParser(config={})
        for domain in ('reddog.microsoft.com', 'hq.target.com',
                       'internal.cloudapp.net', 'lab.nightjar.net'):
            parser.mapping.add_domain(domain)
        parser.generate_item_regexes()
        for line in ('Manufacturer: Microsoft Corporation',
                     'systemd[1]: Reached target Basic System.',
                     'cloudapp agent started'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)
        for name in ('etc/yum.repos.d/microsoft-prod.repo',
                     'etc/systemd/system/basic.target.wants/a.service'):
            with self.subTest(name=name):
                self.assertEqual(parser.parse_string_for_keys(name), name)
        # names under them are still a site's
        self.assertNotIn(
            'reddog', parser.parse_line('vm1.reddog.microsoft.com')[0])
        # a word of a kernel module's name, once the report names the module
        org = parser.mapping.get('nightjar')
        line = '[nightjar] hid_nightjar 0003:1B1C:1B3D.0001: probe failed'
        self.assertEqual(parser.parse_line(line)[0],
                         line.replace('[nightjar]', f"[{org}]"))
        words = module_words_in(['sys/module/hid_nightjar/refcnt',
                                 'sys/module/snd_hda_intel/parameters/x',
                                 'sys/module/kvm/initstate', 'sys/kernel'])
        self.assertEqual(words, {'nightjar', 'intel'})
        parser.mapping.leave_report_words((), words)
        self.assertEqual(parser.parse_line(line)[0], line)
        self.assertEqual(parser.parse_line('a.lab.nightjar.net')[0].count(
            'nightjar'), 0)
        # and from a mapping file
        again = SoSHostnameParser(config={
            'hostname_map': parser.mapping.export_section()})
        again.generate_item_regexes()
        self.assertEqual(again.parse_line('Microsoft Corporation')[0],
                         'Microsoft Corporation')

    def test_a_host_named_as_a_generic_label_is_replaced_alone(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.com')
        host = parser.mapping.get('devel.ellingson.com').split('.')[0]
        parser.mapping.add_domain('vpn.labs.com')
        parser.generate_item_regexes()
        line = '[root@devel ~]# ssh devel'
        self.assertEqual(parser.parse_line(line)[0],
                         line.replace('devel', host))
        # where the label is one, it stays; and so from a mapping file
        again = SoSHostnameParser(config={
            'hostname_map': parser.mapping.export_section()})
        again.generate_item_regexes()
        for each in (parser, again):
            self.assertEqual(each.parse_line(line)[0],
                             line.replace('devel', host))
            self.assertEqual(each.parse_line('labs and devel')[0],
                             f'labs and {host}')

    def test_a_common_word_before_a_host_s_name_is_a_keyword_given(self):
        files = {
            'etc/hostname': 'myhost.example.com\n',
            'etc/hosts': '10.0.0.1 myhost.example.com myhost\n',
            'var/log/messages': 'lookup vault.myhost.example.com ok\n'
                                'lookup db.myhost.example.com ok\n'
                                'the vault said\n'}
        for keywords in ([], ['vault']):
            with self.subTest(keywords=keywords):
                _, parsers, cleaned = _clean_in_place(
                    self, files, keywords=keywords)
                lines = cleaned['var/log/messages'].splitlines()
                host = parsers['hostname_map'].mapping.get(
                    'myhost.example.com')
                words = parsers['keyword_map'].mapping
                vault = words.get('vault') if keywords else 'vault'
                self.assertEqual(lines[0], f"lookup {vault}.{host} ok")
                self.assertEqual(lines[2], f"the {vault} said")
                # a label the value does not keep is claimed as before
                db = parsers['hostname_map'].mapping.get(
                    'db.myhost.example.com')
                self.assertEqual(lines[1], f"lookup {db} ok")

    def test_a_host_named_corp_is_kept_as_a_common_word(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_domain('ellingson.com')
        host = parser.mapping.get('corp.ellingson.com')
        parser.generate_item_regexes()
        # as lsusb and lspci name vendors, and an AD unit
        for line in ('ID 8087:0024 Intel Corp. Integrated Rate Matching Hub',
                     'CN=svc-backup,OU=Corp,DC=example,DC=com',
                     'ssh corp'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)
        # but not on a line that holds the full name
        self.assertEqual(
            parser.parse_line('[root@corp ~]# ping corp.ellingson.com')[0],
            f"[root@{host.split('.')[0]} ~]# ping {host}")

    def test_a_domain_written_without_its_tld_is_its_value_without_one(self):
        line = ('realm lab.ellingson, host db1.lab.ellingson, '
                'db lab.ellingson_x')
        parser = SoSHostnameParser(config={})
        # in the order of a run's round, which gives a domain of two labels
        # its value first, see SoSHostnameMap.allocation_steps
        for domain in ('ellingson.com', 'lab.ellingson.com'):
            parser.mapping.add_domain(domain)
        parser.generate_item_regexes()
        lab = parser.mapping.get('lab.ellingson.com').split('.')[0]
        cleaned = parser.parse_line(line)[0]
        self.assertEqual(cleaned,
                         f"realm {lab}, host host0.{lab}, db {lab}_x")
        self.assertNotEqual(parser.mapping.get('ellingson'), lab)
        self.assertEqual(parser.mapping.unallocated, {})
        # and so in pass two, from a mapping file
        nikon = SoSHostnameParser(config={
            'hostname_map': parser.mapping.export_section()})
        nikon.generate_item_regexes()
        with _pass_two(self, nikon):
            nikon.prepare_lookups()
            self.assertEqual(nikon.parse_line(line)[0], cleaned)

    def test_a_subdomain_loaded_first_shares_no_value_with_its_label(self):
        # which no run does: the label takes the subdomain's value, which
        # is also that of the subdomain without its TLD
        mapping = SoSHostnameMap()
        lab = mapping.add_domain('lab.ellingson.com').split('.')[0]
        self.assertEqual(mapping.get('ellingson'), lab)
        self.assertEqual(mapping.get('lab.ellingson'), 'lab.ellingson')
        self.assertIn('lab.ellingson', mapping.unallocated)
        values = list(mapping.dataset.values())
        self.assertEqual(len(values), len(set(values)))


class SingleLabelDomainTests(unittest.TestCase):
    """A name under a domain of one label, as 'razor.lan' under resolv.conf's
    'search lan', is a host's"""

    @staticmethod
    def _parser(*labels):
        parser = SoSHostnameParser(config={})
        for label in labels:
            parser.mapping.add_item(label, 'domain')
        return parser

    def test_a_name_under_one_is_a_host(self):
        parser = self._parser('lan')
        for line in ('razor.lan is up', 'GIBSON.LAN', 'ab.lan'):
            parser.parse_line(line)
        self.assertEqual(parser.parse_line('razor.lan is up; RAZOR.LAN')[0],
                         'host0.lan is up; HOST0.LAN')
        self.assertEqual(parser.mapping.get('gibson.lan'), 'host1.lan')
        # a short name cut short, as for any domain
        self.assertEqual(parser.mapping.get('ab.lan'), 'unknown.lan')
        # its short name is a host's, replaced where it stands alone once
        # more than such names give it
        self.assertEqual(parser.mapping.hosts['razor'], 'host0')
        line = 'Nov 18 razor sshd[1]: ok'
        self.assertEqual(parser.parse_line(line)[0], line)
        parser.mapping.add_item('razor.lan', 'host')
        self.assertEqual(parser.parse_line(line)[0],
                         'Nov 18 host0 sshd[1]: ok')

    def test_what_only_looks_like_a_name_under_one_stays(self):
        parser = self._parser('lan', 'home', 'internal', 'de')
        for line in ('-Djava.home=/usr/lib/jvm -Dcatalina.home=/opt/tc',
                     'user.home=/root ipmitool lan print www.lan',
                     '${user.home}/.m2 and ${catalina.home}/conf',
                     'GET metadata.google.internal/computeMetadata',
                     'restored file.lan.bak and nas01.lan-1.tar',
                     'gibson.de'):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])
                self.assertEqual(parser.parse_line(line)[0], line)
        # a name the map knows is one before an '=' too
        parser.parse_line('razor.home is up')
        self.assertEqual(parser.parse_line('razor.home=1')[0],
                         'host0.home=1')
        self.assertEqual(
            [item for item, _ in parser.scan_line('razor.internal up')],
            ['razor.internal'])
        # and so is one in braces that no '$' stands before
        self.assertEqual(
            [item for item, _ in parser.scan_line('host {gibson.home}')],
            ['gibson.home'])
        # or before a file's extension, found once in any case
        self.assertEqual(
            [item for item, _ in parser.scan_line(
                'razor.lan and nas01.lan.log; NAS01.LAN')],
            ['razor.lan', 'nas01.lan'])

    def test_one_is_kept_in_the_mapping_file(self):
        parser = self._parser('lan')
        parser.parse_line('razor.lan is up')
        # and the short names more than names under it gave
        parser.mapping.add_item('razor.lan', 'host')
        section = parser.mapping.export_section()
        self.assertEqual(section['single_labels'], ['lan'])
        self.assertEqual(section['named_under_label'], ['razor'])
        # as a file written without the key has it, from its hosts
        for loaded in (section, dict(section, single_labels=[])):
            with self.subTest(single_labels=loaded['single_labels']):
                again = SoSHostnameParser(config={'hostname_map': loaded})
                self.assertFalse(again.mapping.section_discarded)
                # as the cleaner does once every map is loaded
                again.generate_item_regexes()
                self.assertEqual(
                    [item for item, _ in again.scan_line('nas03.lan up')],
                    ['nas03.lan'])
                again.parse_line('nas03.lan up')
                self.assertEqual(again.mapping.get('nas03.lan'), 'host1.lan')
                self.assertEqual(again.parse_line('razor')[0], 'host0')
                self.assertEqual(again.parse_line('nas03')[0], 'nas03')
        self.assertNotIn('single_labels',
                         self._parser().mapping.export_section())
        # a run that did not name nas03 so, and one that did
        for named in (['razor'], ['nas03', 'razor']):
            with self.subTest(named=named):
                again = SoSHostnameMap(config=dict(
                    section, named_under_label=named,
                    entries=dict(section['entries'],
                                 **{'nas03.lan': 'host1.lan',
                                    'nas03': 'host1'})))
                self.assertEqual(again.export_section()['named_under_label'],
                                 named)

    def test_one_released_stays_so_when_a_section_is_folded_in(self):
        parser = self._parser('lan')
        parser.generate_item_regexes()
        for line in ('razor.lan is up', 'nas01.lan is up'):
            parser.parse_line(line)
        # as /etc/hosts names it
        parser.mapping.add_item('nas01.lan', 'host')
        section = parser.mapping.export_section()
        self.assertEqual(section['named_under_label'], ['nas01'])
        # another run's, which did not name it so, and met one more
        parser.mapping.fold_in(dict(
            section, named_under_label=[],
            entries=dict(section['entries'],
                         **{'nas03.lan': 'host2.lan', 'nas03': 'host2'})))
        self.assertEqual(parser.mapping.export_section()['named_under_label'],
                         ['nas01'])
        self.assertEqual(parser.parse_line('mount nas01:/srv')[0],
                         f"mount {parser.mapping.get('nas01')}:/srv")
        self.assertEqual(parser.parse_line('razor nas03')[0], 'razor nas03')

    def test_a_short_name_met_only_under_one_is_kept_as_a_word(self):
        parser = self._parser('home')
        parser.generate_item_regexes()
        # Elasticsearch's YAML under resolv.conf's 'search home'
        parser.parse_line('path.home: /usr/share/elasticsearch')
        value = parser.mapping.get('path.home')
        self.assertRegex(value, r'^host\d+\.home$')
        for line in ('dev/disk/by-path/pci-0000:00:1f.2-ata-1',
                     'the PATH is set; search path ok'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)
        self.assertEqual(parser.parse_string_for_keys('dev/disk/by-path'),
                         'dev/disk/by-path')
        # where the line holds its full name too, it is the host's
        self.assertEqual(parser.parse_line('path.home is path')[0],
                         f"{value} is {value.split('.')[0]}")

    def test_held_names_beside_their_full_names_are_found_however_many(self):
        # a few are looked for one by one, thousands by the line's names
        for count in (3, 40):
            parser = self._parser('lan')
            for num in range(count):
                parser.mapping.add(f"nas{num:03d}.lan")
            parser.generate_item_regexes()
            self.assertEqual(len(parser.mapping.held_words()) >
                             HeldWords.one_by_one, count == 40)
            value = parser.mapping.get('nas002.lan')
            short = value.split('.')[0]
            for line, cleaned in (
                    ('10.0.0.5 nas002.lan nas002',
                     f"10.0.0.5 {value} {short}"),
                    ('nas002 at NAS002.LAN.', f"{short} at {value.upper()}."),
                    ('nas002 alone; nas002.lan.bak',
                     'nas002 alone; nas002.lan.bak'),
                    ('nas002 and nas003', 'nas002 and nas003')):
                with self.subTest(count=count, line=line):
                    self.assertEqual(parser.parse_line(line)[0], cleaned)

    def test_a_held_name_joined_to_a_word_by_an_underscore_is_left(self):
        # there it is part of an identifier, not the host's name
        parser = self._parser()
        for name in ('proxy.halcyonix.net', 'smtp.halcyonix.net'):
            parser.mapping.add(name)
        parser.generate_item_regexes()
        self.assertEqual(parser.mapping.held_words(), {'proxy', 'smtp'})
        proxy = parser.mapping.get('proxy.halcyonix.net')
        smtp = parser.mapping.get('smtp.halcyonix.net')
        word, mail = proxy.split('.')[0], smtp.split('.')[0]
        for line, cleaned in (
                ('http_proxy=http://proxy.halcyonix.net:3128 '
                 'https_proxy=http://proxy.halcyonix.net:3128 '
                 'no_proxy=localhost',
                 f"http_proxy=http://{proxy}:3128 "
                 f"https_proxy=http://{proxy}:3128 no_proxy=localhost"),
                ('smtp_tls_security_level=may for smtp.halcyonix.net',
                 f"smtp_tls_security_level=may for {smtp}"),
                ('proxy_hostname = proxy.halcyonix.net',
                 f"proxy_hostname = {proxy}"),
                # standing alone beside its full name it is the host's,
                # and so it is still where joined otherwise
                ('proxy.halcyonix.net is proxy', f"{proxy} is {word}"),
                ('postfix/smtp[3011]: relay=smtp.halcyonix.net',
                 f"postfix/{mail}[3011]: relay={smtp}"),
                ('proxy=http://proxy.halcyonix.net:3128',
                 f"{word}=http://{proxy}:3128")):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], cleaned)

    def test_a_held_name_that_holds_another_is_replaced_whole(self):
        # the held names a line holds are claimed at once: of two that
        # overlap, the one that starts first stands, as 'x-postfix' does
        # over the word 'postfix' it ends in
        parser = self._parser('lan')
        parser.mapping.leave_report_words({'postfix'}, ())
        for name in ('x-postfix.lan', 'postfix.example.com'):
            parser.mapping.add(name)
        parser.generate_item_regexes()
        self.assertEqual(parser.mapping.held_words(),
                         {'postfix', 'x-postfix'})
        value = parser.mapping.get('x-postfix.lan')
        line = 'x-postfix.lan postfix.example.com x-postfix'
        self.assertEqual(parser.parse_line(line)[0].split()[-1],
                         value.split('.')[0])

    def test_a_short_name_a_hosts_like_source_gives_is_replaced(self):
        parser = self._parser('home')
        parser.generate_item_regexes()
        lines = ('path.home: /usr/share/elasticsearch',
                 'url: https://cereal.home/x', 'ssh root@razor.home',
                 'nikon.home and gibson.home and phreak.home',
                 'from @blade.home', 'margo.home and joey.home')
        result = ScanResult()
        for num, line in enumerate(lines):
            for item, column in parser.scan_line(line):
                # as pass one records them
                result.add(parser.map_file_key, item, ('f', num, column),
                           parser.match_kind(line, column))
        AllocationRounds(None, [parser], mock.Mock(),
                         mock.Mock()).allocate(result)
        # as /etc/hosts gives a short name, and a host's own name; a name
        # under another domain, but not one an audit record gave
        parser.mapping.add_item('gibson')
        parser.mapping.mark_known(['nikon'])
        parser.mapping.add_domain('ellingson.com')
        parser.mapping.get('margo.ellingson.com')
        parser.mapping.add_item('joey.ellingson.com', 'audit')
        for word in ('cereal', 'razor', 'gibson', 'nikon', 'margo'):
            with self.subTest(word=word):
                self.assertEqual(parser.parse_line(f"at {word}")[0],
                                 f"at {parser.mapping.get(word)}")
        for word in ('path', 'phreak', 'blade', 'joey'):
            with self.subTest(word=word):
                self.assertEqual(parser.parse_line(f"at {word}")[0],
                                 f"at {word}")
        # nor is one given so while the map is frozen
        _frozen(self, parser)
        parser.mapping.mark_known(['phreak'])
        self.assertEqual(parser.parse_line('at phreak')[0], 'at phreak')

    def test_the_last_label_of_an_own_name_of_two_is_one(self):
        files = {
            'sos_commands/host/hostname_-f': 'gibson.lan\n',
            'etc/hosts': '10.1.1.2 razor.lan razor\n',
        }
        archive = _stub_report(files)
        prepper = HostnamePrepper(SoSOptions(domains=[]))
        items = prepper.sort_items(
            'hostname', prepper.get_items_for_map('hostname', archive))
        kinds = prepper.item_kinds('hostname')
        # as prepare_archive() hands them to the map
        parser = SoSHostnameParser(config={})
        for item in items:
            parser.mapping.add_item(item, kinds.get(item))
        self.assertEqual(parser.mapping.get('gibson.lan'), 'host0.lan')
        self.assertEqual(parser.mapping.get('razor.lan'), 'host1.lan')
        self.assertEqual(parser.parse_line('nas01.lan up')[0], 'host2.lan up')
