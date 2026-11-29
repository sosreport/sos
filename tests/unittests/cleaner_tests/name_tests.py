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
import re
import string
import tarfile
import time
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.archives.members import FIRST_USER_ID, MemberLedger
from sos.cleaner.engine.context import RunContext, RunOptions
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.mac_parser import SoSMacParser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.parsers.claims import LineClaims
from sos.cleaner.mappings import LineTokens
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.username_map import SoSUsernameMap, bare_name
from sos.cleaner.engine.scan import plugins_in, plugins_of
from sos.cleaner.preppers.hostname import HostnamePrepper
from sos.cleaner.preppers.usernames import UsernamePrepper
from sos.cleaner.archives.sos import SoSReportArchive
from sos.cleaner.engine.prep import Prepping
from sos.cleaner.engine.rounds import AllocationRounds
from sos.options import SoSOptions
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _clean_in_place,
                                                         _content, _fold_in,
                                                         _in_place_cleaner,
                                                         _pack, _stub_report,
                                                         _thaw, _workdir,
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
        archive = _stub_report(files)
        prepper = HostnamePrepper(SoSOptions(domains=[]))
        prepper.get_items_for_map('hostname', archive)
        # a hosts file's names are taken as any found in a file are
        self.assertEqual(prepper.regex_items['hostname'], {'mail'})

    def test_report_keeps_common_words_of_names_found_in_files(self):
        _, parsers, cleaned = _clean_in_place(self, {
            'sos_logs/sos.log': '',
            'sos_commands/host/hostname_-f': 'mail.ellingson.com\n',
            'etc/hosts': '10.1.1.2 proxy.ellingson.com\n',
            'etc/chrony.conf': 'server time.ellingson.com iburst\n'
                               'server gibson.ellingson.com\n',
            'var/log/messages':
                'mail chronyd: system time set from gibson\n'
                'mail squid: proxy is up; http_proxy unset\n',
        }, jobs=1)
        hosts = parsers['hostname_map'].mapping.hosts
        self.assertEqual(cleaned['var/log/messages'], (
            f"{hosts['mail']} chronyd: system time set from "
            f"{hosts['gibson']}\n"
            # a hosts file's name is no reason to replace the word
            f"{hosts['mail']} squid: proxy is up; http_proxy unset\n"))
        self.assertNotIn('ellingson', cleaned['etc/chrony.conf'])

    def test_a_cloud_metadata_server_is_no_host(self):
        files = {'etc/hosts': '169.254.169.254 metadata.google.internal '
                              'metadata  # Added by Google\n'}
        archive = _stub_report(files)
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
        held = parser.mapping.leave_report_words(
            {'samba', 'openstack_nova', 'ceph_mon'}, ())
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

    def test_the_words_kept_are_those_given_in_any_order(self):
        # a plugin's word is no organization's label, which names no file,
        # and a kernel module's is, whichever the map is given first
        flu_shot = 'QUINTARRA\\dade [nightjar-base]'
        for words_first in (True, False):
            parser = SoSHostnameParser(config={})
            if words_first:
                parser.mapping.leave_report_words({'quintarra'}, {'nightjar'})
            for domain in ('quintarra.org', 'nightjar.net'):
                parser.mapping.add_domain(domain)
            if not words_first:
                parser.mapping.leave_report_words({'quintarra'}, {'nightjar'})
            parser.heed_whole_words({}, set())
            with self.subTest(words_first=words_first):
                self.assertEqual(
                    parser.parse_line(flu_shot)[0],
                    flu_shot.replace('QUINTARRA',
                                     parser.mapping.get('quintarra')))
        # a keyword is replaced wherever it stands, given before the words
        # of the report or after them
        for words_first in (True, False):
            parser = SoSHostnameParser(config={})
            parser.mapping.add('ellingson.com')
            host = parser.mapping.add('samba.ellingson.com').split('.')[0]
            if words_first:
                parser.mapping.leave_report_words({'samba'}, ())
            parser.heed_whole_words({}, {'samba'})
            if not words_first:
                parser.mapping.leave_report_words({'samba'}, ())
            with self.subTest(words_first=words_first):
                self.assertEqual(parser.parse_line('host samba up')[0],
                                 f"host {host} up")
        # and the words of a report cleaned before are kept no more
        parser.heed_whole_words({}, set())
        self.assertEqual(parser.parse_line('host samba up')[0],
                         'host samba up')
        parser.mapping.leave_report_words({'kernel'}, ())
        parser.heed_whole_words({}, set())
        self.assertEqual(parser.parse_line('host samba up')[0],
                         f"host {host} up")

    def test_a_host_named_as_a_directory_of_sos_leaves_it_alone(self):
        parser = SoSHostnameParser(config={})
        parser.mapping.add('ellingson.com')
        for name in ('reports', 'commands', 'strings'):
            parser.mapping.add(f"{name}.ellingson.com")
        for path in ('sos_reports/manifest.json', 'sos_commands/host/uptime',
                     'sos_strings/logs/journal.tailed'):
            self.assertEqual(parser.parse_string_for_keys(path), path)
        self.assertEqual(parser.parse_line('commands in sos_reports')[0],
                         'commands in sos_reports')

    def test_the_directories_sos_writes_keep_their_names(self):
        # the host's own short name and a local login are replaced wherever
        # they stand, so path words alone do not keep them
        _, _, cleaned = _clean_in_place(self, {
            'etc/hostname': 'reports.ellingson.com\n',
            'sos_commands/host/hostname': 'reports.ellingson.com\n',
            'sos_commands/login/lastlog_-u_1000-60000':
                'Username Port From Latest\n'
                'commands pts/0 10.0.0.9 Mon Nov 23 09:00:00 +0000 2026\n',
            'sos_reports/manifest.json': '{}\n',
            'sos_logs/sos.log': 'reports and commands\n',
            'sos_strings/logs/journal.tailed': 'x\n',
            'var/log/reports/commands/a.log': 'reports by commands\n',
        }, jobs=1)
        self.assertEqual(sorted({path.split('/')[0] for path in cleaned}),
                         ['etc', 'sos_commands', 'sos_logs', 'sos_reports',
                          'sos_strings', 'var'])
        self.assertNotIn('var/log/reports/commands/a.log', cleaned)
        self.assertNotIn('reports', cleaned['sos_logs/sos.log'])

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

    def test_a_report_cleaned_as_it_is_made_keeps_its_plugins_words(self):
        # sos report --clean writes its manifest once it is cleaned
        workdir = _workdir(self)
        target = join(workdir, 'target')
        _write_tree(target, {
            'etc/hosts': '10.0.0.5 kdump.ellingson.com\n',
            'etc/kdump.conf': 'path /var/crash\n',
            'var/log/messages': 'kdump: started\n'})
        cleaner, _ = _in_place_cleaner(self, workdir, start=False,
                                       quiet=True)
        cleaner.manifest.get_json.return_value = json.dumps(
            {'components': {'report': {'plugins': {'kdump': {}}}}})
        cleaner.set_target_path(target)
        cleaner.execute()
        cleaner.finalize()
        self.assertTrue(os.path.exists(join(target, 'etc/kdump.conf')))
        self.assertEqual(_content(join(target, 'var/log/messages')),
                         'kdump: started\n')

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
            self._clean_with(cleaner, root)
        self.assertTrue([line for line in console.output
                         if 'words sos itself writes' in line and
                         ': 2 of them' in line])
        self.assertTrue([line for line in logs.output
                         if line.startswith('INFO:') and
                         line.endswith('obfuscated wherever it stands.')])
        # the logs ship in the archive, so the names are printed alone
        for line in console.output + logs.output:
            self.assertNotIn('samba,', line)
        self.assertIn('Names kept as words, listed here and in no log: '
                      'samba, system\n',
                      out.getvalue())
        hosts = _content(join(root, 'etc/hosts')).splitlines()
        self.assertRegex(hosts[0], r'^\S+ (host\d+)\.obfuscateddomain0\.com '
                                   r'\1$')
        self.assertRegex(_content(join(root, 'var/log/messages')),
                         r'^system booted; samba up; host\d+ on\n$')
        guests = os.listdir(join(root, 'etc/libvirt/qemu'))
        self.assertEqual(len(guests), 1)
        self.assertRegex(guests[0], r'^host\d+\.xml$')
        self.assertEqual(_content(join(root, 'etc/libvirt/qemu', guests[0])),
                         f"<name>{guests[0][:-4]}</name>\n")
        self.assertTrue(os.path.isfile(
            join(root, 'usr/lib/systemd/system/sshd.service')))

    def test_the_console_names_ten_names_kept_as_words_and_counts_more(self):
        parser = SoSHostnameParser(config={})
        held = sorted(f"word{n:02}" for n in range(12))
        context = RunContext(RunOptions(), [parser], None, None, None,
                             mock.Mock(), mock.Mock())
        with mock.patch.object(parser.mapping, 'leave_report_words',
                               return_value=set(held)), \
                mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            context.leave_plugin_words(set(), [])
        self.assertIn(': 12 of them',
                      context.ui_log.warning.call_args.args[0])
        self.assertEqual(out.getvalue(),
                         f"Names kept as words, listed here and in no log: "
                         f"{', '.join(held[:10])} and 2 more\n")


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
        again.mapping.run_pass.freeze()
        for item in (self.SCANNER, 'static'):
            again.mapping.get(item)
            self.assertNotIn('static', again.mapping.dataset)
        self.assertEqual(again.mapping.get(self.SCANNER), value)
        _thaw(again.mapping)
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

    def test_its_short_name_keeps_its_value_from_a_host_so_named(self):
        mapping = SoSHostnameParser(config={}).mapping
        value = mapping.add_item('plague.ellingson.com', 'audit')
        short = value.split('.', maxsplit=1)[0]
        # a real host whose name is that value, in this run or a later one
        mapping.add(short)
        again = SoSHostnameParser(
            config={'hostname_map': mapping.export_section()}).mapping
        for names in (mapping, again):
            with self.subTest(loaded=names is again):
                names.add('plague.corp.ellingson.com')
                self.assertEqual(names.get('plague'), short)
                self.assertEqual(
                    names.get('plague.corp.ellingson.com').split('.')[0],
                    short)
                self.assertNotEqual(names.get(short), short)
                self.assertEqual(names.unallocated, {})
        # and where another run on the mapping file gave the short name its
        # key, which a round takes in
        first = SoSHostnameParser(config={}).mapping
        first.add_item('plague.ellingson.com', 'audit')
        kernel_rabbit = SoSHostnameParser(
            config={'hostname_map': first.export_section()}).mapping
        kernel_rabbit.add('plague.corp.ellingson.com')
        first.add(short)
        _fold_in(first, kernel_rabbit)
        self.assertEqual(first.known('plague'), short)
        self.assertEqual(first.known('plague.corp.ellingson.com'),
                         kernel_rabbit.get('plague.corp.ellingson.com'))
        self.assertEqual(first.unallocated, {})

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
        with mock.patch('sys.stdout', io.StringIO()):
            _, parsers, cleaned = _clean_in_place(self, files, jobs=1)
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

    def test_a_line_is_read_once_however_many_names_are_cut(self):
        # a domain may list tens of thousands of long logins, and ps has a
        # line per thread, some of them a Java command line of 19 KB
        def login(count):
            letters = ''
            for _ in range(7):
                count, rest = divmod(count, 26)
                letters += string.ascii_lowercase[rest]
            return letters + 'adm'

        many, one = SoSUsernameMap(), SoSUsernameMap()
        for count in range(20000):
            many.add(login(count))
        one.add(login(7345))
        short = f"{login(7345)[:7]}+  812  0.0  0.1 sshd: {login(7345)}\n"
        java = f"{login(7345)[:7]}+  812  java {'-Dkey=value ' * 1600}\n"
        for users, line in ((many, short), (one, java)):
            started = time.process_time()
            for _ in range(1000):
                forms = users.cut_forms_on(line, plus_only=True)
            self.assertLess(time.process_time() - started, 0.5)
            self.assertEqual([form for form, _ in forms],
                             [f"{login(7345)[:7]}+"])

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
        self._clean_with(cleaner, root)
        self.assertEqual(_content(join(root, 'etc/security/limits.conf')),
                         '# Security policy for this host\n')
        self.assertEqual(_content(join(root, 'etc/passwd')),
                         'operator:x:11:0:operator:/root:/sbin/nologin\n')
        self.assertRegex(
            _content(join(root, 'sos_commands/process/ps_auxwwwm')),
            r'^obfuscateduser(\d+) 812 0\.0 sshd\n'
            r'obfuscateduser(?!\1)\d+ 9 0\.0 cron\n'
            r'operator 10 0\.0 cron\n$')
        self.assertRegex(_content(join(root, 'var/log/secure')),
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
            content = _content(written.temp)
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
        printed = io.StringIO()
        with self.assertLogs('sos_ui', level='INFO') as logs, \
                self.assertLogs('sos', level='INFO') as soslogs, \
                mock.patch('sys.stdout', printed):
            _, parsers, cleaned = _clean_in_place(
                self, self.FILES, jobs=1, quiet=quiet, **opts)
        self.logged = logs.output + soslogs.output
        self.printed = printed.getvalue()
        return cleaned['var/log/secure'].splitlines(), logs.output, parsers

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
        self.assertIn('left as written, listed here and in no log: db1, joe\n',
                      self.printed)
        logged = [line for line in self.logged if 'three char' in line]
        self.assertEqual(len(logged), 2)
        self.assertNotRegex('\n'.join(logged), r'\b(db1|joe)\b')
        # nor under --quiet
        self._clean(quiet=True)
        self.assertNotIn('db1', self.printed)

    def test_a_later_run_on_the_mapping_file_warns_of_them_again(self):
        # the mapping file holds 'mx1' from the first run, which the next
        # meets in its full name again
        files = {'sos_logs/sos.log': '',
                 'etc/hosts': '10.48.13.25 mx1.halvorsen-mfg.com\n',
                 'var/log/maillog': 'relay=mx1[10.48.13.25]:25\n'}
        shared = join(_workdir(self), 'mapping')
        for _ in range(2):
            printed = io.StringIO()
            with mock.patch('sys.stdout', printed), \
                    self.assertLogs('sos_ui', level='INFO'):
                _, _, cleaned = _clean_in_place(
                    self, files, jobs=1, quiet=False, map_file=shared)
            self.assertTrue(cleaned['var/log/maillog'].startswith(
                'relay=mx1['))
            self.assertIn('left as written, listed here and in no log: '
                          'mx1\n', printed.getvalue())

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
        self.assertIn('left as written, listed here and in no log: db1, q\n',
                      self.printed)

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
                Prepping(context).say_map_notices()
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

    def test_another_runs_short_names_folded_in_are_not_named(self):
        real_open = AllocationRounds._open_round

        def open_round(rounds):
            real_open(rounds)
            # what another run committed, as the round folds it in
            for parser in rounds.parsers:
                if parser.map_file_key == 'username_map':
                    parser.mapping.insert_to_dataset('ab1', 'obfuscateduser9')

        with mock.patch.object(AllocationRounds, '_open_round', open_round):
            _, said, _ = self._clean()
        warned = [line for line in said if 'three characters' in line]
        self.assertIn('WARNING: 2 host or user names', warned[0])
        self.assertIn('left as written, listed here and in no log: db1, joe\n',
                      self.printed)

    def test_no_warning_without_short_names(self):
        files = dict(self.FILES)
        files['sos_commands/host/hostname_-f'] = 'gibson.ellingson.com\n'
        files['sos_commands/login/lastlog_-u_1000-60000'] = 'zerocool x\n'
        files['var/log/secure'] = 'gibson.ellingson.com sshd: amy is in\n'
        # a domain of one label is kept as a domain is, whatever its length
        files['etc/resolv.conf'] = 'search lan\n'
        with mock.patch.object(self, 'FILES', files):
            _, said, _ = self._clean()
        self.assertFalse([line for line in said if 'three char' in line])

    def test_a_short_name_met_only_in_a_log_is_warned_of(self):
        # 'db1.ellingson.com' is in var/log/secure alone, and 'joe' is a
        # prepper's
        files = dict(self.FILES)
        files['sos_commands/host/hostname_-f'] = 'gibson.ellingson.com\n'
        with mock.patch.object(self, 'FILES', files):
            secure, said, _ = self._clean()
        warned = [line for line in said if 'three characters' in line]
        self.assertEqual(len(warned), 1)
        self.assertIn('WARNING: 2 host or user names', warned[0])
        # said once pass one gave its values, before pass two
        self.assertLess(said.index(warned[0]),
                        [said.index(line) for line in said
                         if 'Beginning obfuscation' in line][0])
        self.assertIn('left as written, listed here and in no log: db1, '
                      'joe\n', self.printed)
        self.assertEqual(secure[0], 'db1 sshd: session opened for user joe '
                                    'by (uid=0)')
        self.assertNotRegex('\n'.join(line for line in self.logged
                                      if 'three char' in line),
                            r'\b(db1|joe)\b')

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


class SingleLabelDomainTests(unittest.TestCase):
    """A domain of one label is kept as written, as a top-level domain is,
    and never without a word said: a site may name its own domain so"""

    FILES = {
        'sos_logs/sos.log': '',
        'etc/resolv.conf': 'search ellingson lan corp\n',
        'sos_commands/host/hostname_-f': 'zerocool.ellingson\n',
        'var/log/secure': 'zerocool.ellingson sshd: session opened\n',
    }

    def _clean(self, **opts):
        printed = io.StringIO()
        with self.assertLogs('sos_ui', level='INFO') as logs, \
                self.assertLogs('sos', level='INFO') as soslogs, \
                mock.patch('sys.stdout', printed):
            _, _, cleaned = _clean_in_place(self, self.FILES, jobs=1,
                                            quiet=False, **opts)
        return (cleaned['var/log/secure'], logs.output + soslogs.output,
                printed.getvalue())

    def test_the_domains_of_one_label_kept_are_named(self):
        secure, logged, printed = self._clean()
        self.assertEqual(secure, 'host0.ellingson sshd: session opened\n')
        warned = [line for line in logged if 'one label' in line]
        self.assertEqual(len(warned), 2)
        self.assertIn('--keywords', warned[0])
        self.assertNotIn('ellingson', '\n'.join(logged))
        # on the console alone, and not a generic label as 'corp' or 'lan'
        self.assertIn('Domains kept as written, listed here and in no log: '
                      'ellingson\n',
                      printed)
        # one given as a keyword is obfuscated, and not named
        secure, logged, printed = self._clean(keywords=['ellingson'])
        self.assertNotIn('ellingson', secure)
        self.assertNotIn('kept as written', printed)
        self.assertFalse([line for line in logged if 'one label' in line])

    def test_a_later_run_on_the_mapping_file_names_them_again(self):
        # the mapping file holds 'ellingson' from the first run; a report
        # of another site, on the same file, does not name it
        shared = join(_workdir(self), 'mapping')
        rabbit_virus = {'sos_logs/sos.log': '',
                        'sos_commands/host/hostname_-f':
                            'plague.initech.com\n'}
        for files, named in ((self.FILES, True), (self.FILES, True),
                             (rabbit_virus, False)):
            printed = io.StringIO()
            with mock.patch('sys.stdout', printed), \
                    self.assertLogs('sos_ui', level='INFO'):
                _clean_in_place(self, files, jobs=1, quiet=False,
                                map_file=shared)
            self.assertEqual(
                'listed here and in no log: ellingson\n' in
                printed.getvalue(), named)

    def test_a_domain_of_one_label_given_is_a_keyword_too(self):
        hacktheplanet = {'sos_logs/sos.log': '',
                         'var/log/secure': 'nas01.ellingson to '
                                           'ws17.ELLINGSON\n'
                                           'ellingson\\joey logged in\n'}
        printed = io.StringIO()
        with mock.patch('sys.stdout', printed):
            _, parsers, cleaned = _clean_in_place(
                self, hacktheplanet, jobs=1, quiet=False,
                domains=['.ellingson'])
        secure = cleaned['var/log/secure']
        for word in ('ellingson', 'nas01', 'ws17'):
            self.assertNotIn(word, secure.lower())
        self.assertIn('ellingson', parsers['keyword_map'].mapping.dataset)
        self.assertIn('also obfuscated as keywords wherever they stand: '
                      'ellingson\n', printed.getvalue())
        # nor is a label that names no site, which stays a domain alone
        words = {'sos_logs/sos.log': '',
                 'var/log/secure': 'nas01.lan up; ipmitool lan print\n'
                                   'internal error in /home/dade\n'}
        printed = io.StringIO()
        with mock.patch('sys.stdout', printed):
            _, parsers, cleaned = _clean_in_place(
                self, words, jobs=1, quiet=False,
                domains=['lan', 'home', 'internal', 'novalocal'])
        secure = cleaned['var/log/secure']
        self.assertNotIn('nas01', secure)
        self.assertIn('.lan up; ipmitool lan print\ninternal error in '
                      '/home/dade', secure)
        self.assertNotIn('Domains of one label', printed.getvalue())
        self.assertFalse(parsers['keyword_map'].mapping.dataset)
        # and one a report writes as a word is said to stay as written
        printed = io.StringIO()
        with mock.patch('sys.stdout', printed):
            _, parsers, cleaned = _clean_in_place(
                self, {'sos_logs/sos.log': '',
                       'var/log/secure': 'nas01.office up after office '
                                         'hours\n'},
                jobs=1, quiet=False, domains=['office'])
        self.assertRegex(cleaned['var/log/secure'],
                         r'^host\d+\.office up after office hours$')
        self.assertIn('as words a report also writes, and only the names '
                      'under them obfuscated: office\n', printed.getvalue())
        self.assertFalse(parsers['keyword_map'].mapping.dataset)
        # with no keyword parser, it is said to be kept, as it is
        printed = io.StringIO()
        with mock.patch('sys.stdout', printed):
            _, _, cleaned = _clean_in_place(
                self, hacktheplanet, jobs=1, quiet=False,
                domains=['ellingson'], disable_parsers=['keyword'])
        self.assertIn('ellingson\\joey', cleaned['var/log/secure'])
        self.assertNotIn('also obfuscated as keywords', printed.getvalue())
        self.assertIn('kept as written, listed here and in no log: '
                      'ellingson\n', printed.getvalue())
        # but not a top-level domain, nor a label too short to be a name
        for value in ('com', 'LOCALDOMAIN', 'ab', 'a..b'):
            with self.subTest(value=value), \
                    self.assertRaisesRegex(Exception, 'Invalid value'):
                _clean_in_place(self, hacktheplanet, domains=[value])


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

    def test_a_user_name_holding_a_keyword_is_replaced_whole(self):
        # as the engine cleans a line, the parsers sharing its claims: the
        # keyword parser claims first, and its word gives way to the
        # longer user name
        words, users = (SoSKeywordParser(config={}),
                        SoSUsernameParser(config={}))
        word = words.mapping.get('cereal')
        user = users.mapping.get('cereal_killer')
        parsers = (words, users)
        for parser in parsers:
            parser.generate_item_regexes()
        RunContext.prepare_lookups(self._context(parsers))
        for line, cleaned, count in (
                ('home /home/cereal_killer', f"home /home/{user}", 1),
                ('cereal and CEREAL_KILLER up', f"{word} and {user} up", 2),
                ('cereal_killers', f"{word}_killers", 1)):
            claims = LineClaims(line, LineTokens(line))
            with self.subTest(line=line):
                self.assertEqual(sum(parser.claim_line(claims)
                                     for parser in parsers), count)
                self.assertEqual(claims.text(), cleaned)
        claims = LineClaims('var/spool/mail/cereal_killer')
        for parser in parsers:
            parser.claim_name(claims)
        self.assertEqual(claims.text(), f"var/spool/mail/{user}")

    def test_a_name_after_a_domain_and_a_dot_is_replaced_whole(self):
        hosts, words, users = (SoSHostnameParser(config={}),
                               SoSKeywordParser(config={}),
                               SoSUsernameParser(config={}))
        hosts.mapping.add_domain('ellingson.com')
        for name in ('gibson.ellingson.com', 'da-vinci.ellingson.com'):
            hosts.mapping.get(name)
        users.mapping.get('cereal_killer')
        users.mapping.get('eugene.belford')
        word = words.mapping.get('belford-labs')
        parsers = (hosts, words, users)
        for parser in parsers:
            parser.generate_item_regexes()
        RunContext.prepare_lookups(self._context(parsers))
        domain, gibson, user, vinci = (
            hosts.mapping.get('ellingson.com'),
            hosts.mapping.get('gibson.ellingson.com'),
            users.mapping.get('cereal_killer'), hosts.mapping.get('da-vinci'))
        for line, cleaned in (
                ('ellingson.com.cereal_killer', f"{domain}.{user}"),
                ('gibson.ellingson.com.cereal_killer', f"{gibson}.{user}"),
                ('gibson.ellingson.com.da-vinci', f"{gibson}.{vinci}"),
                ('ellingson.com.da-vinci up', f"{domain}.{vinci} up"),
                # a keyword the user name ends inside of stays whole
                ('login eugene.belford-labs ok', f"login eugene.{word} ok")):
            claims = LineClaims(line, LineTokens(line))
            with self.subTest(line=line):
                for parser in parsers:
                    parser.claim_line(claims)
                self.assertEqual(claims.text(), cleaned)

    def test_a_name_a_keyword_starts_after_a_domain_is_replaced_whole(self):
        # the keyword 'lord' cuts the host name's open tail,
        # '.com.lord.nikon', and the user name takes the keyword's place
        # and the rest of the tail
        hosts, words, users = (SoSHostnameParser(config={}),
                               SoSKeywordParser(config={}),
                               SoSUsernameParser(config={}))
        hosts.mapping.add_domain('vandelay.com')
        hosts.mapping.get('killer.vandelay.com')
        for word in ('cereal', 'lord', 'doe-labs'):
            words.mapping.get(word)
        for name in ('cereal_killer', 'lord.nikon', 'janet.doe'):
            users.mapping.get(name)
        parsers = (hosts, words, users)
        for parser in parsers:
            parser.generate_item_regexes()
        RunContext.prepare_lookups(self._context(parsers))
        domain, killer = (hosts.mapping.get('vandelay.com'),
                          hosts.mapping.get('killer.vandelay.com'))
        word, labs = words.mapping.get('cereal'), words.mapping.get('doe-labs')
        user, nikon = (users.mapping.get('cereal_killer'),
                       users.mapping.get('lord.nikon'))
        for line, cleaned in (
                ('vandelay.com.lord.nikon', f"{domain}.{nikon}"),
                ('vandelay.com.cereal_killer', f"{domain}.{user}"),
                # and the forms around them, as before
                ('vandelay.com.cereal', f"{domain}.{word}"),
                ('cereal_killer', user),
                ('cereal_killer.vandelay.com', f"{word}_{killer}"),
                ('login janet.doe-labs ok', f"login janet.{labs} ok")):
            claims = LineClaims(line, LineTokens(line))
            with self.subTest(line=line):
                for parser in parsers:
                    parser.claim_line(claims)
                self.assertEqual(claims.text(), cleaned)

    def test_only_what_lies_inside_a_longer_word_left_whole_is_left(self):
        line = 'abcd xy abcd'
        holder = mock.Mock()
        holder.get_matched_items.return_value = [
            ('bcd', re.compile('bcd')), ('xy', re.compile('xy'))]
        _map = SoSKeywordMap()
        _map.leave_whole({holder: {'bcd', 'xy'}})
        spans = [(0, 2, 'v'), (1, 3, 'v'), (1, 4, 'v'), (2, 4, 'v'),
                 (5, 6, 'v'), (6, 7, 'v'), (7, 8, 'v'), (10, 11, 'v'),
                 (10, 12, 'v')]
        # a span as long as a word, or one that reaches past it, is still
        # the map's to replace; one inside it, from where it starts, to
        # where it ends, or between, is not
        self.assertEqual(list(_map.outside_whole_words(line, spans)),
                         [(0, 2, 'v'), (1, 4, 'v'), (7, 8, 'v')])
        self.assertEqual(list(_map.outside_whole_words(line, iter(()))),
                         [])
        holder.get_matched_items.assert_called_once()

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

    def _heeding(self, parsers):
        for parser in parsers:
            parser.generate_item_regexes()
        RunContext.prepare_lookups(self._context(parsers))
        for parser in parsers:
            parser.mapping.run_pass.freeze()
        return parsers

    @staticmethod
    def _clean_name(parsers, name):
        for parser in parsers:
            name = parser.parse_string_for_keys(name)
        return name

    def test_a_domain_inside_a_user_name_or_keyword_is_left(self):
        hosts, users, words = (SoSHostnameParser(config={}),
                               SoSUsernameParser(config={}),
                               SoSKeywordParser(config={}))
        hosts.mapping.add_domain('ellingson.com')
        hosts.mapping.get('gibson.ellingson.com')
        # as GCP's OS Login names the user dade@ellingson.com
        login = users.mapping.get('dade_ellingson_com')
        keywords = {word: words.mapping.get(word) for word in (
            'ellingson-phoenix', 'phoenix_ellingson_com',
            'com.ellingson.phoenix', 'ou=phoenix,dc=ellingson,dc=com',
            'wiki.ellingson.com/phoenix', 'plague@ellingson.com',
            'phoenix.ellingson-com')}
        known = dict(hosts.mapping.dataset)
        parsers = self._heeding((hosts, words, users))
        # reading the words gave nothing a value, and noted no miss
        self.assertEqual(hosts.mapping.dataset, known)
        self.assertEqual(hosts.mapping.misses, {})
        for word, value in [('dade_ellingson_com', login),
                            *keywords.items()]:
            for before, after in (('', ''), ('for ', ' on gibson'),
                                  ('[', ']'), ('=', ':'),
                                  ('\\n', '\\n')):
                line = f"{before}{word}{after}"
                with self.subTest(line=line):
                    cleaned = self._clean(parsers, line)
                    self.assertEqual(
                        cleaned, f"{before}{value}{after}".replace(
                            'gibson', hosts.mapping.get('gibson')))
            with self.subTest(upper=word):
                self.assertEqual(self._clean(parsers, f"x {word.upper()} y"),
                                 f"x {value} y")
            if '/' not in word:
                with self.subTest(name=word):
                    self.assertEqual(
                        self._clean_name(parsers, f"home/{word}/x.log"),
                        f"home/{value}/x.log")
        # the domain outside such a word is replaced as ever
        self.assertEqual(self._clean(parsers, 'ellingson.com/phoenix'),
                         f"{hosts.mapping.get('ellingson.com')}/phoenix")

    def test_a_login_with_its_domain_is_replaced_in_two_parts(self):
        hosts, users = (SoSHostnameParser(config={}),
                        SoSUsernameParser(config={}))
        hosts.mapping.add_domain('ellingson.com')
        for name in ('dade', 'dade@ellingson.com', 'ellingson\\dade'):
            users.mapping.get(name)
        self.assertEqual(users.mapping.whole_items(), {'dade'})
        org, user = (hosts.mapping.get('ellingson'),
                     users.mapping.get('dade'))
        domain = hosts.mapping.get('ellingson.com')
        parsers = self._heeding((hosts, users))
        for line, cleaned in (
                ('ELLINGSON\\dade', f"{org}\\{user}"),
                ('dade@ellingson.com', f"{user}@{domain}"),
                ('mail Dade@ELLINGSON.COM now',
                 f"mail {user}@{domain.upper()} now")):
            with self.subTest(line=line):
                self.assertEqual(self._clean(parsers, line), cleaned)

    def test_an_address_looked_up_inside_a_user_name_or_keyword_is_left(
            self):
        addresses, macs, words, users = (
            SoSIPParser(config={}), SoSMacParser(config={}),
            SoSKeywordParser(config={}), SoSUsernameParser(config={}))
        ip, mac = (addresses.mapping.get('10.77.1.5'),
                   macs.mapping.get('52:54:00:12:34:56'))
        held = {word: words.mapping.get(word) for word in (
            'rack-525400123456', 'rack-5254.0012.3456', 'zone-10.77.1.5',
            '0000525400123456')}
        held['svc-525400123456'] = users.mapping.get('svc-525400123456')
        # what a pattern takes is an address of its own
        words.mapping.get('joey 10.77.1.5')
        parsers = self._heeding((addresses, macs, words, users))
        for word, value in held.items():
            with self.subTest(word=word):
                self.assertEqual(self._clean(parsers, f"on {word} now"),
                                 f"on {value} now")
                self.assertEqual(self._clean_name(parsers, f"x/{word}.log"),
                                 f"x/{value}.log")
        for line, cleaned in (
                ('joey 10.77.1.5', f"joey {ip}"),
                ('rack 525400123456', f"rack {mac.replace(':', '')}"),
                ('zone2-10.77.1.5', f"zone2-{ip}")):
            with self.subTest(line=line):
                self.assertEqual(self._clean(parsers, line), cleaned)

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


class GecosNameTests(unittest.TestCase):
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
        workdir = _workdir(self)
        root = join(workdir, 'sosreport-gibson')
        _write_tree(root, self.GECOS)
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

    def test_a_persons_name_is_found_so_from_the_mapping_file(self):
        words = SoSKeywordParser(config={})
        dade = words.mapping.add_item('Dade Murphy', 'person')
        section = words.mapping.export_section()
        # a later run on a report that lacks the account, and a run that
        # read the name from a file without the list, then folds it in
        again = SoSKeywordParser(config={'keyword_map': section})
        folded = SoSKeywordParser(config={'keyword_map': {
            'version': section['version'], 'entries': section['entries']}})
        folded.generate_item_regexes()
        self.assertEqual(folded.parse_line('dade-murphy')[0], dade)
        folded.mapping.load_config(section['entries'], section)
        for parser in (again, folded):
            parser.generate_item_regexes()
            for line, cleaned in (('to dade.murphy@ellingson.com',
                                   f"to {dade}@ellingson.com"),
                                  ('dade-murphy', 'dade-murphy')):
                with self.subTest(line=line):
                    self.assertEqual(parser.parse_line(line)[0], cleaned)
        self.assertEqual(section['people'], ['dade murphy'])

    def test_full_name_is_replaced_and_room_and_phone_stay(self):
        files = dict(self.GECOS)
        files.update({
            'var/log/messages': 'Dade Murphy (room 12, ext 555-0100, wing '
                                'B) at 12:00; kate o\'brien-libby too\n',
            'sos_logs/sos.log': 'quiet\n'})
        _, parsers, cleaned = _clean_in_place(self, files)
        dade, kate = (parsers['keyword_map'].mapping.get(name) for name in
                      ('Dade Murphy', "Kate O'Brien-Libby"))
        self.assertEqual(cleaned['var/log/messages'],
                         f"{dade} (room 12, ext 555-0100, wing B) at "
                         f"12:00; {kate} too\n")
        passwd = cleaned['sos_commands/getent/getent_passwd'].splitlines()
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
        cleaner, parsers, cleaned = _clean_in_place(self, self.FILES, **opts)
        return cleaner, {
            name: content.splitlines() for name, content in cleaned.items()
        }, parsers['username_map'].mapping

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
        # as does one a map gave, as an archive cleaned before has it
        self.assertEqual(
            ledger.written_name(users.get('samantha'), FIRST_USER_ID),
            users.get('samantha'))

    def test_the_login_name_of_a_domain_user_however_it_is_written(self):
        for name, login in (
                ('ELLINGSON\\dade', 'dade'), ('dade@ellingson.com', 'dade'),
                ('ELLINGSON+dade', 'dade'), ('dade', 'dade'),
                # a mail address, what ps cuts short, and no login at all
                ('dade+list@ellingson.com', 'dade+list'),
                ('ELLINGSON\\dade+list', 'dade+list'),
                ('postgre+', 'postgre+'), ('+dade', '+dade'), ('c++', 'c++'),
                ('a+b+c', 'a+b+c')):
            with self.subTest(name=name):
                self.assertEqual(bare_name(name), login)

    def test_a_login_written_with_winbinds_plus(self):
        lslogins = ('   UID USER           PROC LAST-LOGIN GECOS\n'
                    '     0 root           1               root\n'
                    ' 10001 ELLINGSON+dade 1               \n')
        lines = ('sshd[1]: Accepted password for ELLINGSON+dade from x',
                 'uid=10001(ELLINGSON+dade) gid=10000(ELLINGSON+staff)',
                 'drwx------. 4 ELLINGSON+dade users 120 /home/ELLINGSON+dade',
                 'ELLINGSON+dade 4242 0.0 0.1 /usr/bin/bash',
                 'user dade alone, postgre+ 12 0.0 /usr/bin/postgres')
        audit = ('type=USER_LOGIN msg=audit(1700000000.1:1): pid=1 uid=0 '
                 'auid=10001 msg=\'op=login acct="ELLINGSON+dade" '
                 'res=success\'\x1dUID="root" AUID="ELLINGSON+dade"')
        _, parsers, cleaned = _clean_in_place(self, {
            'etc/samba/smb.conf': '[global]\n realm = ELLINGSON.COM\n'
                                  ' winbind separator = +\n',
            'sos_commands/login/lslogins': lslogins,
            'var/log/audit/audit.log': f"{audit}\n",
            'var/log/secure': ''.join(f"{line}\n" for line in lines),
        }, domains=['ellingson.com'])
        org, user = (parsers['hostname_map'].mapping.get('ellingson'),
                     parsers['username_map'].mapping.get('dade'))
        self.assertRegex(user, r'^obfuscateduser\d+$')
        self.assertEqual(cleaned['var/log/secure'].splitlines(), [
            line.replace('ELLINGSON', org).replace('dade', user)
            for line in lines])
        self.assertIn(f" 10001 {org}+{user} 1",
                      cleaned['sos_commands/login/lslogins'])
        self.assertEqual(
            cleaned['var/log/audit/audit.log'],
            f"{audit}\n".replace('ELLINGSON+dade', f"{org}+{user}"))

    def test_an_os_name_given_by_name_is_replaced(self):
        _, cleaned, users = self._clean(usernames=['gibsonos'])
        self.assertNotIn('gibsonos', users.kept_names)
        value = users.get('gibsonos')
        self.assertRegex(value, r'^obfuscateduser\d+$')
        self.assertIn(f"ID={value}", cleaned['etc/os-release'])
        self.assertEqual(cleaned['var/log/secure'][0],
                         f"session opened for user {value}")

    def test_an_os_name_one_node_has_is_kept_in_every_node(self):
        workdir = _workdir(self)
        outer = join(workdir, 'sos-collector-gibson')
        _write_tree(outer, {'sos_logs/sos.log': 'collected\n'})
        # the user is read in the first node, the OS name in the second
        lastlog = 'sos_commands/login/lastlog_-u_1000-60000'
        for node, files in (('acidburn', {lastlog: self.LASTLOG}),
                            ('zerocool', {'etc/os-release': self.OS_RELEASE})):
            root = join(workdir, f"sosreport-{node}")
            _write_tree(root, files)
            _pack(root, join(outer, f"sosreport-{node}.tar.xz"))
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
