# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.archives.members import FIRST_USER_ID, MemberLedger
from sos.cleaner.engine.context import RunContext
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.username_map import SoSUsernameMap
from sos.cleaner.engine.scan import plugins_in, plugins_of
from sos.cleaner.preppers.hostname import HostnamePrepper
from sos.cleaner.preppers.usernames import UsernamePrepper
from sos.cleaner.archives.sos import SoSReportArchive
from sos.cleaner.engine.prep import Prepping
from sos.options import SoSOptions
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _in_place_cleaner,
                                                         _run_cleaner,
                                                         _write_tree)


class CommonWordHostTests(unittest.TestCase):
    """The short name of a host is replaced wherever it stands alone,
    unless it is a common word and the host is only named in a file"""

    def test_common_word_is_replaced_in_the_full_name_only(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        self.assertEqual(
            parser.parse_line('server time.ellingson.com iburst')[0],
            'server host0.obfuscateddomain0.com iburst')
        self.assertEqual(
            parser.parse_line('relayhost = MAIL.ellingson.com')[0],
            'relayhost = host1.obfuscateddomain0.com')
        # an OpenShift cluster's ingress domain
        self.assertEqual(
            parser.parse_line('domain: apps.ellingson.com')[0],
            'domain: host2.obfuscateddomain0.com')
        for line in ('chronyd: system time adjusted; real-time; time_t',
                     'postfix: mail queue empty; /var/spool/mail/root',
                     'Mail and TIME',
                     'apiVersion: apps/v1; apiGroups: ["apps"]'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)
                self.assertEqual(parser.parse_string_for_keys(line), line)
        # the short name still has its value, for the names it is part of
        self.assertEqual(parser.mapping.hosts['time'], 'host0')
        # nor is any other word of the same list replaced on its own
        for name in ('services', 'metadata', 'directory', 'jenkins'):
            parser.parse_line(f"{name}.ellingson.com")
        for line in ('systemd: started 142 services',
                     'GET /computeMetadata from the metadata server',
                     'active directory join; jenkins job done'):
            with self.subTest(line=line):
                self.assertEqual(parser.parse_line(line)[0], line)

    def test_other_names_found_in_files_are_replaced_as_before(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        parser.parse_line('peers gibson.ellingson.com node2.ellingson.com '
                          'timeserver.ellingson.com')
        self.assertEqual(
            parser.parse_line('gibson unreachable, node2 and timeserver '
                              'online at the time')[0],
            'host0 unreachable, host1 and host2 online at the time')

    def test_common_word_naming_a_host_of_the_report_is_replaced(self):
        for names in (['mail.ellingson.com'], ['mail']):
            with self.subTest(names=names):
                parser = SoSHostnameParser(config={})
                parser.mapping.add('ellingson.com')
                # as the cleaner feeds what the hostname prepper found
                parser.mapping.mark_known(['mail'])
                for name in names:
                    parser.mapping.add(name)
                parser.mapping.add_regex_item('mail')
                self.assertEqual(
                    parser.parse_line('Nov 12 mail postfix: queue')[0],
                    'Nov 12 host0 postfix: queue')

    def test_prepper_marks_own_names(self):
        files = {
            'sos_commands/host/hostname_-f': 'mail.ellingson.com\n',
            'etc/hosts': '10.1.1.2 proxy.ellingson.com\n'
                         '10.1.1.3 backup\n'
                         '10.1.1.4 gibson.ellingson.com gibson\n',
        }
        archive = mock.Mock(
            spec_set=('is_sos', 'is_insights', 'get_file_content'),
            is_sos=True, is_insights=False,
            get_file_content=lambda name: files.get(name, ''))
        prepper = HostnamePrepper(SoSOptions(domains=[]))
        prepper.get_items_for_map('hostname', archive)
        # a hosts file's names are taken as any found in a file are
        self.assertEqual(prepper.regex_items['hostname'], {'mail'})

    def test_report_keeps_common_words_of_names_found_in_files(self):
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)
        target = join(workdir, 'sosreport-mail')
        files = {
            'sos_logs/sos.log': '',
            'sos_commands/host/hostname_-f': 'mail.ellingson.com\n',
            'etc/hosts': '10.1.1.2 proxy.ellingson.com\n',
            'etc/chrony.conf': 'server time.ellingson.com iburst\n'
                               'server gibson.ellingson.com\n',
            'var/log/messages':
                'mail chronyd: system time set from gibson\n'
                'mail squid: proxy is up; http_proxy unset\n',
        }
        for name, content in files.items():
            os.makedirs(os.path.dirname(join(target, name)), exist_ok=True)
            with open(join(target, name), 'w', encoding='utf-8') as f:
                f.write(content)
        cleaner, parsers = _in_place_cleaner(self, workdir, start=False,
                                             jobs=1, quiet=True)
        cleaner.set_target_path(target)
        cleaner.execute()
        cleaner.finalize()
        hosts = parsers['hostname_map'].mapping.hosts
        with open(join(target, 'var/log/messages'), encoding='utf-8') as f:
            self.assertEqual(f.read(), (
                f"{hosts['mail']} chronyd: system time set from "
                f"{hosts['gibson']}\n"
                # a hosts file's name is no reason to replace the word
                f"{hosts['mail']} squid: proxy is up; http_proxy unset\n"))
        with open(join(target, 'etc/chrony.conf'), encoding='utf-8') as f:
            self.assertNotIn('ellingson', f.read())

    def test_a_cloud_metadata_server_is_no_host(self):
        files = {'etc/hosts': '169.254.169.254 metadata.google.internal '
                              'metadata  # Added by Google\n'}
        archive = mock.Mock(
            spec_set=('is_sos', 'is_insights', 'get_file_content'),
            is_sos=True, is_insights=False,
            get_file_content=lambda name: files.get(name, ''))
        prepper = HostnamePrepper(SoSOptions(domains=[]))
        self.assertEqual(prepper.get_items_for_map('hostname', archive), [])
        # nor is Google's domain, which a GCE instance searches, the site's
        files['etc/resolv.conf'] = (
            'domain c.ellingson-prod.internal\n'
            'search c.ellingson-prod.internal. google.internal.\n')
        prepper = HostnamePrepper(SoSOptions(domains=[]))
        items = prepper.get_items_for_map('hostname', archive)
        self.assertIn('c.ellingson-prod.internal', items)
        self.assertEqual([item for item in items if 'google' in item], [])

    def test_common_word_from_the_mapping_file_stays_a_word(self):
        section = {'version': 1, 'entries': {
            'ellingson.com': 'obfuscateddomain0.com', 'time': 'host0',
            'time.ellingson.com': 'host0.obfuscateddomain0.com',
            'gibson': 'host1',
            'gibson.ellingson.com': 'host1.obfuscateddomain0.com'}}
        parser = SoSHostnameParser(config={'hostname_map': section})
        parser.generate_item_regexes()
        self.assertEqual(parser.parse_line('time on gibson')[0],
                         'time on host1')
        self.assertEqual(parser.parse_line('ntp: time.ellingson.com')[0],
                         'ntp: host0.obfuscateddomain0.com')


class ReportWordTests(_ArchiveFixture, unittest.TestCase):
    """A host's short name that is a word sos itself writes in a report's
    paths, or a word of the name of a plugin that ran, is replaced only
    where it stands with more than the word"""

    def test_only_fixed_words_and_plugin_names_are_kept_as_words(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        # as the cleaner feeds what the hostname prepper found
        parser.mapping.mark_known(['gibson'])
        for name in ('system.ellingson.com', 'razor.ellingson.com',
                     'gibson.ellingson.com', 'samba.ellingson.com',
                     'zerocool.ellingson.com', 'nova.ellingson.com'):
            parser.mapping.add(name)
        held = parser.mapping.leave_plugin_words(
            {'samba', 'openstack_nova', 'ceph_mon'})
        # a guest named after its host names a file after the host, but
        # no path holds a name back any more; the report's own host is
        # replaced wherever it stands
        self.assertEqual(held, {'system', 'samba', 'nova'})
        self.assertEqual(
            parser.parse_line('system samba nova by razor, zerocool and '
                              'gibson')[0],
            'system samba nova by host1, host4 and host2')
        self.assertEqual(
            parser.parse_string_for_keys('etc/libvirt/qemu/zerocool.xml'),
            'etc/libvirt/qemu/host4.xml')
        for path in ('usr/lib/systemd/system', 'etc/samba/smb.conf'):
            self.assertEqual(parser.parse_string_for_keys(path), path)
        parser.mapping.add_regex_item('samba')
        self.assertEqual(parser.parse_line('samba')[0], 'samba')

    def test_plugin_names_come_from_the_manifest_and_sos_commands(self):
        report = {'components': {'report': {'plugins': {
            'samba': {'files': [{'specification': '/srv/zerocool/x'}]},
            'openstack_nova': {}}}}}
        self.assertEqual(plugins_of(json.dumps(report)),
                         {'samba', 'openstack_nova'})
        # a collect's manifest names no plugin, nor does one that is cut
        self.assertEqual(plugins_of(json.dumps(
            {'components': {'collect': {'nodes': ['zerocool']}}})), set())
        self.assertEqual(plugins_of('{"components": {"rep'), set())
        self.assertEqual(plugins_in([
            'sos_commands/virsh/virsh_-r_dominfo_zerocool',
            'sos_commands/kubernetes/razor/pods',
            'sos_commands/top_level_file', 'etc/samba/smb.conf']),
            {'virsh', 'kubernetes'})

    def test_a_line_with_the_full_name_has_its_short_name_replaced(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        for name in ('mail.ellingson.com', 'system.ellingson.com'):
            parser.mapping.add(name)
        self.assertEqual(
            parser.parse_line('10.0.0.5 mail.ellingson.com mail')[0],
            '10.0.0.5 host0.obfuscateddomain0.com host0')
        self.assertEqual(
            parser.parse_line('system.ellingson.com,system ssh-rsa AAAA')[0],
            'host1.obfuscateddomain0.com,host1 ssh-rsa AAAA')
        # with no full name on the line, or one of another domain's host
        self.assertEqual(parser.parse_line('mail system')[0], 'mail system')
        self.assertEqual(parser.parse_line('mail.example.org mail')[0],
                         'mail.example.org mail')

    def test_a_report_keeps_the_words_and_says_which_on_the_console(self):
        manifest = json.dumps(
            {'components': {'report': {'plugins': {'samba': {}}}}})
        workdir, root = self._fixture({
            'etc/hosts': '10.0.0.5 system.example.com system\n'
                         '10.0.0.6 zerocool.example.com\n'
                         '10.0.0.7 samba.example.com\n',
            'etc/libvirt/qemu/zerocool.xml': '<name>zerocool</name>\n',
            'sos_reports/manifest.json': manifest,
            'usr/lib/systemd/system/sshd.service': 'WantedBy=multi-user\n',
            'var/log/messages': 'system booted; samba up; zerocool on\n'})
        cleaner = self._cleaner(workdir, start=True)
        self.addCleanup(cleaner.finalize)
        cleaner.generate_parser_item_regexes()
        cleaner.context.options.quiet = False
        with self.assertLogs('sos_ui', level='WARNING') as console, \
                self.assertLogs('sos', level='INFO') as logs, \
                mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            _ArchiveFixture._clean_with(cleaner, root)
        self.assertTrue([line for line in console.output
                         if 'words sos itself writes' in line and
                         ': 2 of them' in line])
        self.assertTrue([line for line in logs.output
                         if line.startswith('INFO:') and
                         line.endswith('obfuscated wherever it stands.')])
        # the logs ship in the archive, so the names are printed alone
        for line in console.output + logs.output:
            self.assertNotIn('samba,', line)
        self.assertIn('The names, which no log holds: samba, system\n',
                      out.getvalue())
        read = _ArchiveFixture._read
        hosts = read(join(root, 'etc/hosts')).splitlines()
        self.assertRegex(hosts[0], r'^\S+ (host\d+)\.obfuscateddomain0\.com '
                                   r'\1$')
        self.assertRegex(read(join(root, 'var/log/messages')),
                         r'^system booted; samba up; host\d+ on\n$')
        guests = os.listdir(join(root, 'etc/libvirt/qemu'))
        self.assertEqual(len(guests), 1)
        self.assertRegex(guests[0], r'^host\d+\.xml$')
        self.assertEqual(read(join(root, 'etc/libvirt/qemu', guests[0])),
                         f"<name>{guests[0][:-4]}</name>\n")
        self.assertTrue(os.path.isfile(
            join(root, 'usr/lib/systemd/system/sshd.service')))


class AuditNameTests(unittest.TestCase):
    """A name only an audit record gives is replaced in full, but its short
    name is not replaced where it stands alone"""

    SCANNER = 'static.88.99.1.2.clients.example.net'
    RECORD = ("type=USER_LOGIN msg=audit(1700000000.379:101): pid=1 uid=0 "
              "auid=4294967295 msg='op=login acct=\"root\" "
              "exe=\"/usr/sbin/sshd\" hostname=%s addr=10.1.2.3 "
              "terminal=ssh res=failed'\n")

    def test_its_short_name_has_a_value_but_no_key(self):
        parser = SoSHostnameParser(config={})
        mapping = parser.mapping
        value = mapping.add_item(self.SCANNER, 'audit')
        self.assertEqual(mapping.add_item(self.SCANNER, 'audit'), value)
        self.assertNotIn('static', mapping.dataset)
        self.assertEqual(parser.parse_line('proto static')[0],
                         'proto static')
        # met again in a record, the name gives nothing; anywhere else, the
        # short name, for the round to give its key
        record = self.RECORD % self.SCANNER
        self.assertEqual(parser.scan_record(record), [])
        self.assertEqual(
            parser.scan_line(f"Invalid user admin from {self.SCANNER}"),
            [('static', 24)])
        # and so after a mapping file, which holds no key for it
        section = mapping.export_section()
        self.assertNotIn('static', section['entries'])
        again = SoSHostnameParser(config={'hostname_map': section})
        self.assertEqual(again.scan_record(record), [])
        self.assertEqual(
            again.scan_line(f"Invalid user admin from {self.SCANNER}"),
            [('static', 24)])
        again.mapping.freeze()
        for item in (self.SCANNER, 'static'):
            again.mapping.get(item)
            self.assertNotIn('static', again.mapping.dataset)
        self.assertEqual(again.mapping.get(self.SCANNER), value)
        again.mapping.thaw()
        self.assertEqual(
            again.scan_line(f"Invalid user admin from {self.SCANNER}"),
            [('static', 24)])
        # a name from anywhere else gives the short name its key, with the
        # value the name has
        again = SoSHostnameParser(config={'hostname_map': section})
        again.mapping.add('static.ellingson.com')
        self.assertEqual(again.mapping.get('static'),
                         value.split('.', maxsplit=1)[0])
        again.generate_item_regexes()
        self.assertEqual(again.parse_line('proto static')[0],
                         f"proto {value.split('.', maxsplit=1)[0]}")

    def test_a_login_line_names_its_client_as_an_audit_record_does(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add_item(self.SCANNER, 'audit')
        for line in (
                f"Nov 17 10:00:01 gibson sshd[812]: Invalid user admin from "
                f"{self.SCANNER} port 41022",
                f"Nov 17 10:00:02 gibson sshd-session[813]: Connection "
                f"closed by {self.SCANNER} port 41022 [preauth]",
                f"Nov 17 10:00:03 gibson vsftpd[90]: pam_unix(vsftpd:auth): "
                f"authentication failure; logname= uid=0 euid=0 tty=ftp "
                f"ruser= rhost={self.SCANNER}  user=root",
                f"2026-11-17 10:00:04 RHOST {self.SCANNER}{' ' * 16}V"):
            with self.subTest(line=line):
                self.assertEqual(parser.scan_line(line), [])
                self.assertEqual(
                    parser.match_kind(line, line.index(self.SCANNER)),
                    'audit')
        # the host that wrote the line is no client
        line = (f"Nov 17 10:00:01 {self.SCANNER} sshd[812]: Server "
                f"listening on :: port 22.")
        self.assertEqual(parser.scan_line(line), [('static', 16)])
        self.assertIsNone(parser.match_kind(line, 16))
        # nor is a host a rule of hosts.allow names for sshd
        line = f"sshd: {self.SCANNER}"
        self.assertEqual(parser.scan_line(line), [('static', 6)])
        self.assertIsNone(parser.match_kind(line, 6))

    def _clean(self, files):
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)
        target = join(workdir, 'sosreport-gibson')
        for name, content in files.items():
            os.makedirs(os.path.dirname(join(target, name)), exist_ok=True)
            with open(join(target, name), 'w', encoding='utf-8') as f:
                f.write(content)
        cleaner, parsers = _in_place_cleaner(self, workdir, start=False,
                                             jobs=1, quiet=True)
        cleaner.set_target_path(target)
        with mock.patch('sys.stdout', io.StringIO()):
            cleaner.execute()
        cleaner.finalize()
        cleaned = {}
        for name in files:
            with open(join(target, name), encoding='utf-8') as f:
                cleaned[name] = f.read()
        return cleaned, parsers['hostname_map'].mapping

    def test_a_report_keeps_the_word_unless_another_file_names_the_host(self):
        files = {
            'sos_logs/sos.log': '',
            'sos_commands/host/hostname': 'gibson.ellingson.com\n',
            'var/log/audit/audit.log': self.RECORD % self.SCANNER,
            'var/log/messages':
                'kernel: audit: type=1112 ' + self.RECORD % self.SCANNER +
                'NetworkManager: route proto static metric 100\n',
        }
        cleaned, mapping = self._clean(files)
        value = mapping.dataset[self.SCANNER]
        self.assertNotIn(self.SCANNER, ''.join(cleaned.values()))
        self.assertIn(value, cleaned['var/log/audit/audit.log'])
        self.assertIn('route proto static metric', cleaned['var/log/messages'])
        # sshd and PAM name the scanner too, and a host under the report's
        # domain the audit logs do not hold
        other = 'static.vpn.ellingson.com'
        files['var/log/secure'] = (
            f"Nov 17 10:00:01 gibson sshd[812]: Invalid user admin from "
            f"{self.SCANNER} port 41022\n"
            f"Nov 17 10:00:02 gibson sshd[814]: pam_unix(sshd:auth): "
            f"authentication failure; logname= uid=0 euid=0 tty=ssh ruser= "
            f"rhost={other}  user=root\n")
        files['sos_commands/pam/faillock'] = (
            f"root:\nWhen                Type  Source{' ' * 43}Valid\n"
            f"2026-11-17 10:00:03 RHOST {self.SCANNER}{' ' * 16}V\n")
        cleaned, mapping = self._clean(files)
        text = ''.join(cleaned.values())
        for name in (self.SCANNER, other):
            with self.subTest(name=name):
                self.assertNotIn(name, text)
                self.assertIn(mapping.dataset[name], text)
        self.assertIn('route proto static metric', cleaned['var/log/messages'])
        # a file that names the scanner otherwise, as last's list of the
        # logins that got in, gives the short name its key
        files['sos_commands/login/last_-F_-w'] = (
            f"admin    pts/0        {self.SCANNER} Mon Nov 17 10:00:05 2026"
            f"   still logged in\n")
        cleaned, mapping = self._clean(files)
        value = mapping.dataset[self.SCANNER]
        self.assertIn(f"route proto {value.split('.', maxsplit=1)[0]} metric",
                      cleaned['var/log/messages'])


class CutShortNameTests(_ArchiveFixture, unittest.TestCase):
    """The forms ps, w and the like cut a long user name to are that name
    in their output alone"""

    def test_a_cut_form_that_is_a_word_stays_a_word_elsewhere(self):
        workdir, root = self._fixture({
            'etc/security/limits.conf': '# Security policy for this host\n',
            'etc/passwd': 'operator:x:11:0:operator:/root:/sbin/nologin\n',
            'sos_commands/process/ps_auxwwwm':
                'securit+ 812 0.0 sshd\noperato+ 9 0.0 cron\n'
                'operator 10 0.0 cron\n',
            'var/log/secure': 'session opened for user security01\n'})
        cleaner = self._cleaner(workdir, start=True,
                                known=(('username_map', 'security01'),
                                       ('username_map', 'operator1')))
        self.addCleanup(cleaner.finalize)
        cleaner.generate_parser_item_regexes()
        _ArchiveFixture._clean_with(cleaner, root)
        read = _ArchiveFixture._read
        self.assertEqual(read(join(root, 'etc/security/limits.conf')),
                         '# Security policy for this host\n')
        self.assertEqual(read(join(root, 'etc/passwd')),
                         'operator:x:11:0:operator:/root:/sbin/nologin\n')
        self.assertRegex(read(join(root, 'sos_commands/process/ps_auxwwwm')),
                         r'^obfuscateduser(\d+) 812 0\.0 sshd\n'
                         r'obfuscateduser(?!\1)\d+ 9 0\.0 cron\n'
                         r'operator 10 0\.0 cron\n$')
        self.assertRegex(read(join(root, 'var/log/secure')),
                         r'^session opened for user obfuscateduser\d+\n$')

    def test_a_table_cleaned_in_parts_has_its_cut_forms_replaced(self):
        table = 'sos_commands/process/ps_auxwwwm'
        workdir, root = self._fixture({
            table: ''.join(f"securit+ {pid} 0.0 sshd\n"
                           for pid in range(400))})
        engine = DataDirArchive(root, workdir, False, 'obfuscate').engine
        engine.archive.extract()
        cleaner = self._cleaner(join(workdir, 'run'), jobs=2, start=True,
                                known=(('username_map', 'security01'),))
        self.addCleanup(cleaner.finalize)
        cleaner.generate_parser_item_regexes()
        engine.parsers = cleaner.parsers
        parts = engine.cut(join(root, table), 2)
        self.assertEqual(len(parts), 2)
        for part in parts:
            written = engine.obfuscate_part(part)
            self.addCleanup(os.remove, written.temp)
            self.assertIsNone(written.error)
            with open(written.temp, encoding='utf-8') as f:
                content = f.read()
            self.assertNotIn('securit', content)
            self.assertIn('obfuscateduser', content)


class ShortNameTests(unittest.TestCase):
    """A host or user name of three characters or fewer is left as written
    unless the user named it, and is never left without a word said"""

    FILES = {
        'sos_logs/sos.log': '',
        'sos_commands/host/hostname_-f': 'db1.ellingson.com\n',
        'sos_commands/login/lastlog_-u_1000-60000':
            'Username Port From Latest\n'
            'joe pts/0 10.1.1.1 Mon\n'
            'zerocool pts/1 10.1.1.2 Tue\n',
        'var/log/secure':
            'db1 sshd: session opened for user joe by (uid=0)\n'
            'db1.ellingson.com sshd: session opened for user amy\n'
            'db1 sshd: session opened for user zerocool, cwd /home/al\n'
            'x marks the spot for q\n',
    }

    def _clean(self, quiet=False, **opts):
        """Clean FILES; the ui log's lines are kept with the sos log's in
        ``logged``, and what was printed in ``printed``."""
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)
        target = join(workdir, 'sosreport-db1')
        for name, content in self.FILES.items():
            os.makedirs(os.path.dirname(join(target, name)), exist_ok=True)
            with open(join(target, name), 'w', encoding='utf-8') as f:
                f.write(content)
        cleaner, parsers = _in_place_cleaner(self, workdir, start=False,
                                             jobs=1, quiet=quiet, **opts)
        cleaner.set_target_path(target)
        printed = io.StringIO()
        with self.assertLogs('sos_ui', level='INFO') as logs, \
                self.assertLogs('sos', level='INFO') as soslogs, \
                mock.patch('sys.stdout', printed):
            cleaner.execute()
        cleaner.finalize()
        self.logged = logs.output + soslogs.output
        self.printed = printed.getvalue()
        with open(join(target, 'var/log/secure'), encoding='utf-8') as f:
            return f.read().splitlines(), logs.output, parsers

    def test_short_names_found_are_left_and_warned_of(self):
        secure, said, parsers = self._clean()
        # the name with its domain is replaced, and the long name
        self.assertEqual(
            secure,
            ['db1 sshd: session opened for user joe by (uid=0)',
             'host0.obfuscateddomain0.com sshd: session opened for user amy',
             'db1 sshd: session opened for user obfuscateduser0, '
             'cwd /home/al',
             'x marks the spot for q'])
        warned = [line for line in said if 'three characters' in line]
        self.assertEqual(len(warned), 1)
        self.assertIn('WARNING: 2 host or user names', warned[0])
        self.assertIn('--usernames', warned[0])
        self.assertIn('--keywords', warned[0])
        self.assertNotIn('joe', parsers['username_map'].mapping.dataset)
        # the names are on the console, and in no log, which ships in the
        # archive with them as written
        self.assertIn('names, which no log holds: db1, joe\n', self.printed)
        logged = [line for line in self.logged if 'three char' in line]
        self.assertEqual(len(logged), 2)
        self.assertNotRegex('\n'.join(logged), r'\b(db1|joe)\b')
        # nor under --quiet
        self._clean(quiet=True)
        self.assertNotIn('db1', self.printed)

    def test_short_username_given_is_obfuscated(self):
        secure, said, parsers = self._clean(usernames=['joe', 'al', 'q'])
        users = parsers['username_map'].mapping.dataset
        self.assertEqual(
            secure,
            [f"db1 sshd: session opened for user {users['joe']} by (uid=0)",
             'host0.obfuscateddomain0.com sshd: session opened for user amy',
             f"db1 sshd: session opened for user {users['zerocool']}, "
             f"cwd /home/{users['al']}",
             'x marks the spot for q'])
        self.assertRegex(users['al'], r'^obfuscateduser\d+$')
        # one character is never a name, and is said to be left
        self.assertNotIn('q', users)
        self.assertTrue([line for line in said if 'three characters' in line])
        self.assertIn('names, which no log holds: db1, q\n', self.printed)

    def test_short_usernames_the_map_file_holds_are_named(self):
        # an earlier run was given 'pm' and 'dev' with --usernames, and
        # this one 'dev' again
        parser = SoSUsernameParser(config={'username_map': {
            'version': 1, 'entries': {'pm': 'obfuscateduser0',
                                      'dev': 'obfuscateduser1',
                                      'zerocool': 'obfuscateduser2'}}})
        parser.mapping.named = frozenset(['dev'])
        self.assertEqual(parser.mapping.named_before(), {'pm'})
        for quiet in (False, True):
            context = mock.Mock(parsers=[parser])
            context.options.quiet = quiet
            printed = io.StringIO()
            with self.subTest(quiet=quiet), \
                    mock.patch('sys.stdout', printed):
                Prepping(context).say_named_before()
                self.assertEqual(printed.getvalue(), '' if quiet else (
                    'User names of three characters or fewer that the '
                    'mapping file holds, obfuscated wherever they stand: '
                    'pm\n'))
                # in no log, which ships in the archive
                context.log_info.assert_not_called()
                context.ui_log.warning.assert_not_called()
        parser.generate_item_regexes()
        self.assertEqual(parser.parse_line('at 10:00 PM')[0],
                         'at 10:00 obfuscateduser0')

    def test_no_warning_without_short_names(self):
        files = dict(self.FILES)
        files['sos_commands/host/hostname_-f'] = 'gibson.ellingson.com\n'
        files['sos_commands/login/lastlog_-u_1000-60000'] = 'zerocool x\n'
        # a domain of one label is kept as a domain is, whatever its length
        files['etc/resolv.conf'] = 'search lan\n'
        with mock.patch.object(self, 'FILES', files):
            _, said, _ = self._clean()
        self.assertFalse([line for line in said if 'three char' in line])

    def test_given_items_survive_a_fold_in(self):
        _map = SoSUsernameMap()
        self.assertTrue(_map.too_short('joe'))
        _map.given_items = frozenset(['joe'])
        self.assertFalse(_map.too_short('joe'))
        self.assertTrue(_map.too_short('amy'))
        self.assertFalse(SoSKeywordMap().too_short('hp'))
        _map.fold_in({'version': 1, 'entries': {}})
        self.assertEqual(_map.add('joe'), 'obfuscateduser0')
        self.assertEqual(_map.add('amy'), 'amy')

    def test_short_name_from_the_mapping_file_is_replaced_given_or_not(self):
        # the pair is loaded before the cleaner tells the map what the
        # user named; the name still gets its regex
        section = {'version': 1, 'entries': {'joe': 'obfuscateduser4'}}
        parser = SoSUsernameParser(config={'username_map': section})
        parser.mapping.given_items = frozenset(['joe'])
        parser.generate_item_regexes()
        self.assertEqual(parser.parse_line('user joe')[0],
                         'user obfuscateduser4')
        # only --usernames gives a name that short a value, so a later run
        # that names it no more replaces it too, as when another run's
        # section is folded in
        again = SoSUsernameParser(config={'username_map': section})
        again.generate_item_regexes()
        folded = SoSUsernameParser(config={})
        folded.mapping.fold_in(section)
        folded.generate_item_regexes()
        for parser in (again, folded):
            self.assertEqual(parser.parse_line('user joe, JOE and amy')[0],
                             'user obfuscateduser4, obfuscateduser4 and amy')
            self.assertTrue(parser.mapping.too_short('amy'))


class WholeWordTests(unittest.TestCase):
    """A host's short name inside a user name or a keyword is left to the
    map that holds the longer word, whose parser runs after the hostname
    parser's and replaces it whole."""

    @staticmethod
    def _context(parsers):
        context = mock.Mock(parsers=parsers)
        context._whole_words = lambda: RunContext._whole_words(context)
        return context

    @staticmethod
    def _clean(parsers, line):
        for parser in parsers:
            line = parser.parse_line(line)[0]
        return line

    def test_a_short_name_inside_a_user_name_or_keyword_is_left(self):
        hosts, users, words = (SoSHostnameParser(config={}),
                               SoSUsernameParser(config={}),
                               SoSKeywordParser(config={}))
        hosts.mapping.add_domain('ellingson.com')
        for name in ('cereal.ellingson.com', 'nikon.ellingson.com',
                     'libby.ellingson.com'):
            hosts.mapping.get(name)
        for name in ('cereal_killer', 'lord.nikon'):
            users.mapping.get(name)
        for word in ('Kate Libby', 'Project Cereal'):
            words.mapping.get(word)
        parsers = (hosts, users, words)
        for parser in parsers:
            parser.generate_item_regexes()
        RunContext.prepare_lookups(self._context(parsers))
        host, user, gecos = (hosts.mapping.get('cereal'),
                             users.mapping.get('cereal_killer'),
                             words.mapping.get('Kate Libby'))
        for line, cleaned in (
                ('home /home/cereal_killer', f"home /home/{user}"),
                ('ELLINGSON\\cereal_killer on cereal',
                 f"{hosts.mapping.get('ellingson')}\\{user} on {host}"),
                ('login lord.nikon',
                 f"login {users.mapping.get('lord.nikon')}"),
                ('gecos Kate Libby', f"gecos {gecos}"),
                ('mail kate.libby@x and Kate_Libby',
                 f"mail {gecos}@x and {gecos}"),
                ('Project Cereal ships',
                 f"{words.mapping.get('Project Cereal')} ships")):
            with self.subTest(line=line):
                self.assertEqual(self._clean(parsers, line), cleaned)
        # and in a name
        self.assertEqual(hosts.parse_string_for_keys('home_cereal_killer'),
                         'home_cereal_killer')

    def test_a_short_name_is_left_only_where_the_longer_word_is_found(
            self):
        unit = 'Started kafka-broker.service, Kafka Broker, kafka.broker'
        path = 'etc/systemd/system/kafka-broker.service'
        ellingson_mineral = 'ellingson.com'
        for named in (('libby',), ('libby', 'broker')):
            hosts, words = (SoSHostnameParser(config={}),
                            SoSKeywordParser(config={}))
            hosts.mapping.add_domain(ellingson_mineral)
            for name in named:
                hosts.mapping.get(f"{name}.{ellingson_mineral}")
            # full names from GECOS, which are found joined by '.' or '_'
            # but not by '-', as a service account's unit is named
            kate = words.mapping.add_item('Kate Libby', 'person')
            kafka = words.mapping.add_item('Kafka Broker', 'person')
            parsers = (hosts, words)
            for parser in parsers:
                parser.generate_item_regexes()
            RunContext.prepare_lookups(self._context(parsers))
            libby = hosts.mapping.get('libby')
            broker = hosts.mapping.get('broker') if 'broker' in named \
                else 'broker'
            for line, cleaned in (
                    ('backup to kate-libby:/srv and libby:/srv',
                     f"backup to kate-{libby}:/srv and {libby}:/srv"),
                    ('mail kate.libby@x, Kate_Libby, Kate Libby',
                     f"mail {kate}@x, {kate}, {kate}"),
                    (unit, f"Started kafka-{broker}.service, {kafka}, "
                           f"{kafka}")):
                with self.subTest(line=line, named=named):
                    self.assertEqual(self._clean(parsers, line), cleaned)
            self.assertEqual(hosts.parse_string_for_keys(path),
                             path.replace('broker', broker))

    def test_a_word_kept_for_a_host_and_given_as_a_keyword_has_one_value(
            self):
        hosts, words = (SoSHostnameParser(config={}),
                        SoSKeywordParser(config={}))
        hosts.mapping.add_domain('ellingson.com')
        hosts.mapping.get('backup.ellingson.com')
        words.mapping.get('backup')
        parsers = (hosts, words)
        for parser in parsers:
            parser.generate_item_regexes()
        context = self._context(parsers)
        RunContext.leave_plugin_words(context, [], [])
        # not counted among the words left as written
        context.ui_log.warning.assert_not_called()
        RunContext.prepare_lookups(context)
        host = hosts.mapping.get('backup')
        for line, cleaned in (
                ('backup.ellingson.com backup',
                 f"{hosts.mapping.get('backup.ellingson.com')} {host}"),
                ('root@backup', f"root@{host}"),
                ('nightly backup ran', f"nightly {host} ran")):
            with self.subTest(line=line):
                self.assertEqual(self._clean(parsers, line), cleaned)

    def test_a_word_kept_for_a_host_and_a_user_name_is_the_users(self):
        hosts, users = (SoSHostnameParser(config={}),
                        SoSUsernameParser(config={}))
        hosts.mapping.add_domain('ellingson.com')
        hosts.mapping.get('jenkins.ellingson.com')
        user = users.mapping.get('jenkins')
        parsers = (hosts, users)
        for parser in parsers:
            parser.generate_item_regexes()
        RunContext.prepare_lookups(self._context(parsers))
        for line, cleaned in (
                ('Accepted publickey for jenkins',
                 f"Accepted publickey for {user}"),
                ('jenkins:x:1003:1003::/var/lib/jenkins:/bin/bash',
                 f"{user}:x:1003:1003::/var/lib/{user}:/bin/bash"),
                ('jenkins.ellingson.com',
                 hosts.mapping.get('jenkins.ellingson.com'))):
            with self.subTest(line=line):
                self.assertEqual(self._clean(parsers, line), cleaned)


class GecosNameTests(_ArchiveFixture, unittest.TestCase):
    """The full names of the people with accounts are replaced wherever
    they stand, and nothing else of their GECOS fields is."""

    GECOS = {
        'sos_commands/getent/getent_passwd':
            'root:x:0:0:root:/root:/bin/bash\n'
            'dbus:x:81:81:System message bus:/:/sbin/nologin\n'
            'dmurphy:x:1000:1000:Dade Murphy,12,555-0100,,B:/home/dmurphy:'
            '/bin/bash\n'
            'jenkins:x:1002:1002:Jenkins:/var/lib/jenkins:/bin/false\n'
            'svcbackup:x:1003:1003:Backup Service Account:/:/bin/false\n'
            'joey:x:1004:1004:joey pardella:/home/joey:/bin/bash\n'
            # products that service accounts run
            'gitlab-runner:x:1005:1005:GitLab Runner:/home/gitlab-runner:'
            '/bin/bash\n'
            'tomcat:x:1006:1006:Apache Tomcat:/opt/tomcat:/bin/false\n'
            'rhel:x:1007:1007:Red Hat:/home/rhel:/bin/bash\n'
            'awx:x:1008:1008:Ansible Automation Platform:/var/lib/awx:'
            '/bin/bash\n'
            'nobody:x:65534:65534:Kernel Overflow User:/:/sbin/nologin\n',
        'sos_commands/login/lslogins':
            '  UID USER       PROC PWD-LOCK PWD-DENY  LAST-LOGIN GECOS\n'
            '    0 root        151        0        0       11:20 root\n'
            ' 1001 klibby        0        0        0             '
            "Kate O'Brien-Libby,Room 101\n"
            ' 1003 svcbackup     0        0        1             '
            'Backup Service Account\n',
    }

    def test_full_names_in_gecos_are_keywords(self):
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        root = join(workdir, 'sosreport-gibson')
        for name, content in self.GECOS.items():
            os.makedirs(os.path.dirname(join(root, name)), exist_ok=True)
            with open(join(root, name), 'w', encoding='utf-8') as f:
                f.write(content)
        archive = SoSReportArchive(root, workdir, False, 'keep')
        archive.extracted_path = root
        archive.is_extracted = True
        prepper = UsernamePrepper(SoSOptions(usernames=[]))
        # the full name alone: not a room, a phone, a name of one word, a
        # service account's, the product it runs or a system account's
        # a name that holds the login is a person's too
        self.assertEqual(prepper.get_items_for_map('keyword', archive),
                         ['Dade Murphy', "Kate O'Brien-Libby",
                          'joey pardella'])
        self.assertEqual(prepper.regex_items['keyword'],
                         {'Dade Murphy', "Kate O'Brien-Libby",
                          'joey pardella'})
        # people's names, which the keyword map joins by dots or '_' only
        self.assertEqual(prepper.item_kinds('keyword'),
                         {'Dade Murphy': 'person',
                          "Kate O'Brien-Libby": 'person',
                          'joey pardella': 'person'})
        self.assertEqual(prepper.item_kinds('username'), {})

    def test_a_full_name_is_found_however_its_words_are_joined(self):
        for strict in (False, True):
            words = SoSKeywordParser(config={}, strict_tokenisation=strict)
            dade = words.mapping.get('Dade Murphy')
            kate = words.mapping.get("Kate O'Brien-Libby")
            eugene = words.mapping.add_item('Eugene Belford', 'person')
            words.generate_item_regexes()
            escaped = 'mailto%3Adade.murphy%40ellingson.com'
            for line, cleaned in (
                    ('Dade Murphy', dade),
                    ('to dade.murphy@ellingson.com',
                     f"to {dade}@ellingson.com"),
                    ('Dade_Murphy dade-murphy', f"{dade} {dade}"),
                    ('DADE  MURPHY\tand Dade\tMurphy', f"{dade}\tand {dade}"),
                    ("kate.o'brien-libby", kate),
                    # a person's is not joined by a '-'
                    ('eugene_belford eugene-belford',
                     f"{eugene} eugene-belford"),
                    (escaped, escaped.replace('dade.murphy', dade)
                     if strict else escaped),
                    # no other text, and the words in another order
                    ('dademurphy xdade murphy', 'dademurphy xdade murphy'),
                    ('Murphy, Dade', 'Murphy, Dade')):
                with self.subTest(line=line, strict=strict):
                    self.assertEqual(words.parse_line(line)[0], cleaned)
            self.assertEqual(
                words.parse_string_for_keys('home/dade_murphy/x'),
                f"home/{dade}/x")

    def test_a_persons_name_is_found_joined_by_dots_or_underscores(self):
        words = SoSKeywordParser(config={})
        # a regex made before the name is known to be a person's is made
        # again
        dade = words.mapping.add_item('Dade Murphy')
        words.generate_item_regexes()
        self.assertEqual(words.parse_line('dade-murphy')[0], dade)
        words = SoSKeywordParser(config={})
        dade = words.mapping.add_item('Dade Murphy', 'person')
        kafka = words.mapping.add_item('Kafka Broker', 'person')
        words.generate_item_regexes()
        for line, cleaned in (
                ('to dade.murphy@ellingson.com', f"to {dade}@ellingson.com"),
                ('Dade_Murphy and DADE  MURPHY', f"{dade} and {dade}"),
                # a service account's name, as a unit file writes it
                ('dade-murphy', 'dade-murphy'),
                ('Started kafka-broker.service, Kafka Broker',
                 f"Started kafka-broker.service, {kafka}")):
            with self.subTest(line=line):
                self.assertEqual(words.parse_line(line)[0], cleaned)
        self.assertEqual(
            words.parse_string_for_keys('etc/systemd/kafka-broker.service'),
            'etc/systemd/kafka-broker.service')
        # asked for as well, it is found as a keyword is
        words.mapping.add_item('Kafka Broker')
        self.assertEqual(words.parse_line('kafka-broker.service')[0],
                         f"{kafka}.service")

    def test_full_name_is_replaced_and_room_and_phone_stay(self):
        files = dict(self.GECOS)
        files.update({
            'var/log/messages': 'Dade Murphy (room 12, ext 555-0100, wing '
                                'B) at 12:00; kate o\'brien-libby too\n',
            'sos_logs/sos.log': 'quiet\n'})
        workdir, root = self._fixture(files)
        cleaner, _ = _run_cleaner(self, join(workdir, 'run'), root,
                                  False)
        with open(join(root, 'var/log/messages'), encoding='utf-8') as f:
            line = f.read()
        keywords = {p.map_file_key: p.mapping for p in cleaner.parsers}[
            'keyword_map']
        dade, kate = (keywords.get(name) for name in
                      ('Dade Murphy', "Kate O'Brien-Libby"))
        self.assertEqual(line, f"{dade} (room 12, ext 555-0100, wing B) at "
                               f"12:00; {kate} too\n")
        with open(join(root, 'sos_commands/getent/getent_passwd'),
                  encoding='utf-8') as f:
            passwd = f.read().splitlines()
        self.assertEqual(passwd[0], 'root:x:0:0:root:/root:/bin/bash')
        self.assertTrue(passwd[2].endswith(',12,555-0100,,B:/home/'
                                           f"{passwd[2].split(':')[0]}:"
                                           '/bin/bash'))
        self.assertNotIn('Dade', passwd[2])
        self.assertNotIn('pardella', '\n'.join(passwd))


class UsernameTests(unittest.TestCase):
    """A name given with --usernames as user@domain or DOMAIN\\user has its
    login name replaced too; what the OS calls itself in os-release, and
    the cloud images' default users, are no usernames."""

    OS_RELEASE = ('NAME="Gibson OS"\nID=gibsonos\nID_LIKE="rhel centos"\n'
                  'VERSION_ID=9\n')
    LASTLOG = ('Username         Port     From       Latest\n'
               'gibsonos         pts/0    10.0.0.1   Mon Nov 16 10:00\n'
               'fedora           pts/1    10.0.0.1   Mon Nov 16 10:00\n'
               'samantha         pts/2    10.0.0.1   Mon Nov 16 10:00\n')
    FILES = {
        'etc/os-release': OS_RELEASE,
        'sos_commands/login/lastlog_-u_1000-60000': LASTLOG,
        'var/log/secure': 'session opened for user gibsonos\n'
                          'session opened for user fedora\n'
                          'session opened for user samantha\n'
                          'home /home/eugene /home/plague /home/joe\n'
                          'ID_LIKE rhel centos\n',
    }

    def _clean(self, **opts):
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        cleaner, parsers = _in_place_cleaner(self, workdir, start=False,
                                             quiet=True, **opts)
        target = join(workdir, 'target')
        _write_tree(target, self.FILES)
        cleaner.set_target_path(target)
        cleaner.execute()
        cleaner.finalize()
        cleaned = {}
        for name in ('etc/os-release', 'var/log/secure'):
            with open(join(target, name), encoding='utf-8') as f:
                cleaned[name] = f.read().splitlines()
        return cleaner, cleaned, parsers['username_map'].mapping

    def test_the_os_names_and_the_login_names_given(self):
        cleaner, cleaned, users = self._clean(usernames=[
            'ELLINGSON\\eugene', 'plague@ellingson.com', 'joe@ellingson.com'])
        self.assertEqual(cleaned['etc/os-release'],
                         self.OS_RELEASE.splitlines())
        secure = cleaned['var/log/secure']
        self.assertEqual(secure[0], 'session opened for user gibsonos')
        self.assertEqual(secure[1], 'session opened for user fedora')
        self.assertEqual(secure[2], 'session opened for user '
                                    f"{users.get('samantha')}")
        self.assertRegex(users.get('samantha'), r'^obfuscateduser\d+$')
        # the login name alone of each name given, short as it may be
        self.assertEqual(secure[3], 'home ' + ' '.join(
            f"/home/{users.get(name)}" for name in ('eugene', 'plague',
                                                    'joe')))
        self.assertNotIn('joe', ' '.join(secure))
        self.assertEqual(secure[4], 'ID_LIKE rhel centos')
        for name in ('gibsonos', 'fedora', 'rhel', 'centos'):
            self.assertNotIn(name, users.dataset)
            self.assertIn(name, users.kept_names)
        # an owner of that name, with the id of a person, keeps it too
        ledger = cleaner.context.dress_ledger(MemberLedger())
        self.assertEqual(ledger.written_name('gibsonos', FIRST_USER_ID),
                         'gibsonos')
        self.assertEqual(ledger.written_name('GIBSONOS', FIRST_USER_ID), '')

    def test_an_os_name_given_by_name_is_replaced(self):
        _, cleaned, users = self._clean(usernames=['gibsonos'])
        self.assertNotIn('gibsonos', users.kept_names)
        value = users.get('gibsonos')
        self.assertRegex(value, r'^obfuscateduser\d+$')
        self.assertIn(f"ID={value}", cleaned['etc/os-release'])
        self.assertEqual(cleaned['var/log/secure'][0],
                         f"session opened for user {value}")

    def test_an_os_name_one_node_has_is_kept_in_every_node(self):
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        outer = join(workdir, 'sos-collector-gibson')
        os.makedirs(join(outer, 'sos_logs'))
        with open(join(outer, 'sos_logs/sos.log'), 'w',
                  encoding='utf-8') as f:
            f.write('collected\n')
        # the user is read in the first node, the OS name in the second
        lastlog = 'sos_commands/login/lastlog_-u_1000-60000'
        for node, files in (('acidburn', {lastlog: self.LASTLOG}),
                            ('zerocool', {'etc/os-release': self.OS_RELEASE})):
            root = join(workdir, f"sosreport-{node}")
            _write_tree(root, files)
            with tarfile.open(join(outer, f"sosreport-{node}.tar.xz"),
                              'w:xz') as tar:
                tar.add(root, arcname=os.path.basename(root))
            shutil.rmtree(root)
        cleaner, parsers = _in_place_cleaner(self, join(workdir, 'run'),
                                             start=False, quiet=True, jobs=1)
        cleaner.set_target_path(outer)
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(len(tarballs), 2)
        self.assertNotIn('gibsonos', parsers['username_map'].mapping.dataset)
        found = []
        for tarball in tarballs:
            with tarfile.open(tarball) as tar:
                found.extend(tar.extractfile(member).read().decode()
                             for member in tar.getmembers()
                             if member.name.endswith('/etc/os-release'))
        self.assertEqual(found, [self.OS_RELEASE])
