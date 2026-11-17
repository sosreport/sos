# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import shutil
import tempfile
import unittest
from os.path import join

from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from tests.unittests.cleaner_tests.cleaner_utils import (_in_place_cleaner,
                                                         _write_tree)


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
        workdir = tempfile.mkdtemp()
        case.addCleanup(shutil.rmtree, workdir)
        cleaner, parsers = _in_place_cleaner(
            case, workdir, start=False, quiet=True,
            domains=['internal.ellingson.com', 'ellingson.co.uk'])
        target = join(workdir, 'target')
        _write_tree(target, cls.FILES)
        cleaner.set_target_path(target)
        cleaner.execute()
        cleaner.finalize()
        with open(join(target, 'var/log/messages'), encoding='utf-8') as f:
            lines = f.read().splitlines()
        cls.cleaned = lines, parsers['hostname_map'].mapping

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
