# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ast
import codecs
import contextlib
import errno
import grp
import gzip
import json
import lzma
import os
import pwd
import shlex
import shutil
import stat
import sys
import tarfile
import tempfile
import unittest
from os.path import join
from unittest import mock

import sos.utilities
from sos.cleaner.archives.members import FIRST_USER_ID
from sos.cleaner.exceptions import CleanerFatalError, file_failure
from sos.cleaner.archives import MANIFEST
from sos.cleaner.engine import (PART_SIZE, SPLIT_SIZE, TEMP_PREFIX,
                                FileEngine, FilePart, part_count)
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.mac_map import SoSMacMap
from sos.cleaner.mappings.hostname_map import SoSHostnameMap
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map
from sos.cleaner.mappings.username_map import SoSUsernameMap
from sos.cleaner.engine.scan import (CERTIFICATE, FAILED, KEEP, SCAN, UNPARSED,
                                     FileAction, ScanResult)
from sos.cleaner.engine.pipeline import ArchiveRun, archive_worker
from tests.unittests.cleaner_tests.cleaner_utils import (_ArchiveFixture,
                                                         _big_log, _content,
                                                         _pass_two, _thaw,
                                                         _workdir, _write_tree)


class PassOneScanTests(_ArchiveFixture, unittest.TestCase):
    """Pass one classifies every file and finds every item a map would
    allocate, with where it is first seen, and changes nothing."""

    def test_scan_finds_items_and_changes_nothing(self):
        workdir, root = self._fixture(self.FILES)
        os.symlink('../var/log/remote/acid-burn.example.com',
                   join(root, 'etc/remote-host'))
        before = self._snapshot(root)
        _, result = self._scan(workdir, root)
        self.assertEqual(self._snapshot(root), before)

        hosts = result.items['hostname_map']
        self.assertEqual(hosts['crash-override.example.com'],
                         ('etc/hosts', 1, 9))
        self.assertEqual(hosts['zero-cool.example.com'],
                         ('etc/pki/tls/certs/site.pem', 1, 12))
        self.assertEqual(hosts['db-myhost.example.com'],
                         ('sos_commands/host/db-myhost.example.com', 0, 0))
        # the symlink's target is seen before the file named by it
        self.assertEqual(hosts['acid-burn.example.com'][:2],
                         ('etc/remote-host', 0))
        for false_positive in ('org.apache.catalina.Valve', 'Valve.java',
                               'build.example.org', 'example.com'):
            self.assertNotIn(false_positive, hosts)

        ips = result.items['ip_map']
        self.assertEqual(ips['10.0.0.1'], ('etc/hosts', 1, 0))
        self.assertEqual(ips['192.168.1.0/24'], ('etc/hosts', 2, 0))
        self.assertEqual(ips['10.0.0.5/24'],
                         ('sos_commands/networking/ip_addr', 1, 5))
        self.assertNotIn('1.2.3.4', ips)
        self.assertEqual(set(result.items['mac_map']), {'52:54:00:12:34:56'})

        files = result.files
        self.assertEqual(files['boot/blob.bin'].action, 'remove')
        self.assertEqual(files['etc/pki/tls/certs/site.pem'].action,
                         'certificate')
        self.assertEqual(files['etc/hosts'],
                         ('scan', tuple(p for p in (
                             'hostname_map', 'ip_map', 'ipv6_map', 'mac_map',
                             'keyword_map', 'username_map')), ()))
        self.assertNotIn('ip_map', files['installed-rpms'].parsers)
        self.assertEqual(files['installed-rpms'].lookups, ('ip_map',))
        self.assertNotIn('etc/remote-host', files)

    def _assert_candidate_matches_get(self, new_map, items, in_name=False):
        for item in items:
            with self.subTest(item=item):
                mapping = new_map()
                before = set(mapping.dataset)
                if in_name:
                    found = mapping.candidate_in_name(item)
                    given = mapping.get_in_name(item)
                else:
                    found = mapping.candidate(item)
                    given = mapping.get(item)
                self.assertIsInstance(given, str)
                added = set(mapping.dataset) - before
                if found is None:
                    self.assertEqual(added, set())
                else:
                    self.assertIn(found, added)

    def test_candidate_is_what_get_stores(self):
        def hosts():
            mapping = SoSHostnameMap()
            mapping.add('example.com')
            mapping.add('example.conf')
            mapping.add('cereal-killer.example.com')
            return mapping

        self._assert_candidate_matches_get(hosts, (
            '_lord-nikon.example.com.', 'lord-nikon.example.com.conf',
            'lord-nikon.example.conf', 'lord-nikon.example.conf.conf',
            'cereal-killer.example.com', 'cereal-killer.example.com.conf',
            'lord-nikon.example.org', 'example.com', '._.',
            # what SoSMap.get() ignores, and a name given itself
            'com.lord-nikon.example.com', 'www.com.example.com',
            'WWW.Com.example.com', 'lord-nikon.com.example.com',
            # and a name stored in lower case
            'Lord-Nikon.Example.com'))

        def held():
            mapping = hosts()
            mapping.add_item('static.88.99.1.2.clients.example.net', 'audit')
            return mapping

        self._assert_candidate_matches_get(held, (
            'static.88.99.1.2.clients.example.net', 'static', 'STATIC',
            'STATIC.88.99.1.2.CLIENTS.EXAMPLE.NET', 'dynamic'))
        self._assert_candidate_matches_get(hosts, (
            'messages-lord-nikon.example.com',
            '_messages.cereal-killer.example.com',
            'messages-lord-nikon.example.com.log', 'messages-example.com',
            'oldmessages-lord-nikon.example.com', 'messages-', '._.'),
            in_name=True)
        self._assert_candidate_matches_get(SoSMacMap, (
            '52-54-00-AB-CD-EF.', '52:54:00:ab:cd:ef', 'ff:ff:ff:ff:ff:ff'))

        def ips():
            mapping = SoSIPMap()
            mapping.get('10.9.8.7/24')
            return mapping

        self._assert_candidate_matches_get(ips, (
            '10.9.8.7', '=10.9.8.7/24', '=10.9.8.6', '10.9.8.0/24',
            '172.16.0.1', '0.0.0.0'))

        def ipv6s():
            mapping = SoSIPv6Map()
            mapping.get('fd12:3456:789a::5/64')
            return mapping

        self._assert_candidate_matches_get(ipv6s, (
            'fd12:3456:789a::5/64', 'fd12:3456:789a::5', 'fd12:3456:789a::/64',
            'fd12:3456:789b::1', 'FD12:3456:789A::7', '2001:db8::1', '::1',
            'fe80::1', 'ff02::1:ff12:3456', 'ff3e:30:2001:db8::1', '::',
            'not:an:address'))
        self._assert_candidate_matches_get(SoSUsernameMap, (
            'jsmithers', 'JSmithers', 'root', 'nobody', 'a', 'svc_ledger'))
        self._assert_candidate_matches_get(SoSKeywordMap, (
            'ledger', 'Ledger', 'x', 'acmewidget'))


class TwoPassObfuscationTests(_ArchiveFixture, unittest.TestCase):
    """Cleaning an archive allocates everything pass one finds before pass
    two, which only substitutes, so the output does not depend on which
    worker cleans which file, and anything pass two would have had to
    allocate is left as written and counted."""

    def test_known_items_alone_are_substituted(self):
        workdir, root = self._fixture({
            'etc/motd': 'Welcome to ELLINGSON\n',
            'etc/cron.allow': 'plague\n',
            'etc/hostname': 'gibson\n',
        })
        cleaner, maps = self._clean_root(workdir, root, known=(
            ('keyword_map', 'Ellingson'), ('username_map', 'plague'),
            ('hostname_map', 'gibson.example.com')))
        # pass one finds nothing to allocate in any of them, and another
        # case of a keyword takes the keyword's value
        word = maps['keyword_map'].dataset['Ellingson']
        self.assertEqual(_content(join(root, 'etc/motd')),
                         f"Welcome to {word}\n")
        self.assertEqual(_content(join(root, 'etc/cron.allow')),
                         f"{maps['username_map'].get('plague')}\n")
        self.assertEqual(_content(join(root, 'etc/hostname')),
                         f"{maps['hostname_map'].get('gibson')}\n")
        self.assertEqual(self._misses(cleaner), [{}])

    def test_a_symlink_in_a_renamed_directory_keeps_its_path(self):
        # as the iscsi plugin collects /var/lib/iscsi
        iqn = 'iqn.2003-01.org.linux-iscsi:sn.0123456789ab'
        node = f"var/lib/iscsi/nodes/{iqn}/10.77.13.21,3260,1"
        sendto = 'var/lib/iscsi/send_targets/10.77.13.21,3260'
        workdir, root = self._fixture({
            f"{node}/default": 'node.conn[0].address = 10.77.13.21\n',
            f"{sendto}/st_config": 'address = 10.77.13.21\n',
            'etc/hosts': '10.77.13.21 plague.example.com\n',
            'var/log/remote/plague.example.com/messages.tailed': 'x\n'})
        link = f"{sendto}/{iqn},10.77.13.21,3260,1,default"
        os.symlink(f"../../nodes/{iqn}/10.77.13.21,3260,1", join(root, link))
        # a symlink to a directory, two that are given one name, and one
        # whose name something has already
        os.symlink('plague.example.com',
                   join(root, 'var/log/remote/plague'))
        os.symlink('plague.example.com',
                   join(root, 'var/log/remote/PLAGUE'))
        os.makedirs(join(root, 'sos_strings'))
        os.symlink('../var/log/remote/plague.example.com',
                   join(root, 'sos_strings/plague.example.com'))
        cleaner, maps = self._clean_root(workdir, root)
        self.assertEqual(self._misses(cleaner), [{}])
        self.assertEqual(cleaner.results.unrenamed, 0)
        fake = maps['ip_map'].get('10.77.13.21')
        host = maps['hostname_map'].get('plague.example.com')
        short = maps['hostname_map'].get('plague')
        new_link = join(root, link.replace('10.77.13.21', fake))
        self.assertEqual(os.readlink(new_link),
                         f"../../nodes/{iqn}/{fake},3260,1")
        self.assertTrue(os.path.isfile(join(new_link, 'default')))
        remote = sorted(os.listdir(join(root, 'var/log/remote')))
        self.assertEqual(remote, sorted([host, short, f"{short}-1"]))
        for name in (short, f"{short}-1"):
            self.assertEqual(os.readlink(join(root, 'var/log/remote', name)),
                             host)
        self.assertEqual(os.readlink(join(root, 'sos_strings', host)),
                         f"../var/log/remote/{host}")

    def test_a_symlink_that_cannot_be_made_keeps_the_old_one(self):
        workdir, root = self._fixture({
            'etc/hosts': '10.77.13.21 plague.example.com\n',
            'var/log/remote/plague.example.com/messages': 'x\n'})
        os.symlink('plague.example.com/messages',
                   join(root, 'var/log/remote/plague.log'))
        with mock.patch('os.symlink', side_effect=OSError(errno.EPERM, 'no')):
            cleaner, _ = self._clean_root(workdir, root)
        self.assertEqual(cleaner.results.unrenamed, 1)
        self.assertEqual(os.readlink(join(root, 'var/log/remote/plague.log')),
                         'plague.example.com/messages')

    def test_cleaning_a_cleaned_report_again_adds_nothing(self):
        workdir, root = self._fixture(
            {**self.FILES, MANIFEST: '{"components": {"report": {}}}'})
        cleaner, maps = self._clean_root(workdir, root)
        found = {key: dict(_map.dataset) for key, _map in maps.items()}
        self.assertTrue(found['hostname_map'] and found['ip_map'])
        # the cleaning is noted, for the run below to see
        with open(join(root, MANIFEST), encoding='utf-8') as manifest:
            self.assertEqual(
                json.load(manifest)['components']['cleaner']['cleaned_by'],
                'sos clean')
        cleaned = self._snapshot(root)
        self._clean_with(cleaner, root)
        self.assertEqual({key: dict(_map.dataset)
                          for key, _map in maps.items()}, found)
        self.assertEqual(self._snapshot(root), cleaned)
        self.assertEqual(self._misses(cleaner), [{}, {}])
        cleaner.finalize()

    def test_a_real_address_equal_to_an_earlier_value_gets_its_own(self):
        workdir, root = self._fixture(self.FILES)
        cleaner, maps = self._clean_root(workdir, root)
        fake = maps['ip_map'].dataset['10.0.0.1']
        mac = maps['mac_map'].dataset['52:54:00:12:34:56']
        # a report sos clean has not cleaned, whose own addresses are the
        # values the first one's were given
        other = join(workdir, 'sosreport-other')
        _write_tree(other, {
            'etc/hosts': f"10.0.0.1 and {fake}\nlink/ether {mac} brd\n"})
        self._clean_with(cleaner, other)
        own = maps['ip_map'].dataset[fake]
        own_mac = maps['mac_map'].dataset[mac]
        self.assertNotIn(own, ('10.0.0.1', fake))
        self.assertNotIn(own_mac, ('52:54:00:12:34:56', mac))
        with open(join(other, 'etc/hosts'), encoding='utf-8') as f:
            self.assertEqual(f.read(), f"{fake} and {own}\n"
                                       f"link/ether {own_mac} brd\n")
        self.assertEqual(self._misses(cleaner), [{}, {}])
        cleaner.finalize()

    def test_names_alone_are_renamed(self):
        cereal = 'cereal.example.com'
        workdir, root = self._fixture({
            'var/log/remote/acid-burn.example.com': 'quiet\n',
            'sos_commands/host/db-myhost.example.com/hostname': 'quiet\n',
            f"boot/{cereal}": 'x\x00\x01',
        })
        _, maps = self._clean_root(workdir, root, keep_binary=True)
        hosts = maps['hostname_map']
        tree = self._tree_of(root)
        self.assertFalse([path for path in tree if 'example.com' in path])
        self.assertEqual(tree[join(
            'var/log/remote', hosts.get('acid-burn.example.com'))][1],
            b'quiet\n')
        self.assertIn(join('sos_commands/host',
                           hosts.get('db-myhost.example.com'), 'hostname'),
                      tree)
        # a kept binary keeps its content and loses the name
        self.assertEqual(tree[join('boot', hosts.get(cereal))][1],
                         b'x\x00\x01')

    def test_a_file_named_as_a_directory_of_its_path_is_renamed(self):
        workdir, root = self._fixture({
            'var/log/remote/razor.example.com/razor.example.com':
                'quiet\n'})
        cleaner, maps = self._clean_root(workdir, root)
        host = maps['hostname_map'].get('razor.example.com')
        tree = self._tree_of(root)
        self.assertEqual(tree[join('var/log/remote', host, host)][1],
                         b'quiet\n')
        self.assertFalse([path for path in tree if 'example.com' in path])
        self.assertEqual(self._misses(cleaner), [{}])

    def test_a_fifos_name_is_cleaned_and_the_fifo_never_opened(self):
        for keep_binary in (False, True):
            with self.subTest(keep_binary=keep_binary):
                workdir, root = self._fixture({
                    'run/razor.example.com.txt': 'quiet\n'})
                for name in ('peer_10.77.1.5.fifo', 'razor.example.com.ref'):
                    os.mkfifo(join(root, 'run', name))
                cleaner, maps = self._clean_root(workdir, root,
                                                 keep_binary=keep_binary)
                names = os.listdir(join(root, 'run'))
                self.assertFalse([name for name in names
                                  if 'example.com' in name
                                  or '10.77.1.5' in name], names)
                host = maps['hostname_map'].get('razor.example.com')
                peer = maps['ip_map'].get('10.77.1.5')
                for name in (f'peer_{peer}.fifo', f'{host}.ref'):
                    self.assertTrue(stat.S_ISFIFO(os.lstat(
                        join(root, 'run', name)).st_mode), names)
                self.assertIn(f'{host}.txt', names)
                self.assertEqual(self._misses(cleaner), [{}])

    def test_certificate_names_are_allocated_before_pass_two(self):
        workdir, root = self._fixture(
            {'etc/pki/tls/certs/site.pem': self.CERT})
        cleaner, maps = self._clean_root(workdir, root)
        value = maps['hostname_map'].dataset['zero-cool.example.com']
        self.assertFalse(os.path.exists(join(root,
                                             'etc/pki/tls/certs/site.pem')))
        # the workers are frozen, so only the round could have given it
        self.assertEqual(
            _content(join(root, 'etc/pki/tls/certs/site.pem.text')),
            f"Subject: CN={value}\n")
        self.assertEqual(self._misses(cleaner), [{}])

    def test_a_miss_is_left_as_written_and_counted(self):
        workdir, root = self._fixture({
            'etc/hosts': '10.0.0.1 crash-override.example.com\n',
            'sos_commands/host/phreak.example.com/nikon': 'quiet\n',
        })
        # pass one finds neither the address nor the directory name
        with mock.patch.object(SoSIPParser, 'scan_items', return_value=[]), \
                mock.patch.object(ArchiveRun, 'scan_names'), \
                self.assertLogs('sos', level='DEBUG') as logs:
            cleaner, maps = self._clean_root(workdir, root, jobs=2)
        self.assertNotIn('10.0.0.1', maps['ip_map'].dataset)
        self.assertNotIn('phreak.example.com', maps['hostname_map'].dataset)
        crash = maps['hostname_map'].get('crash-override.example.com')
        self.assertEqual(_content(join(root, 'etc/hosts')),
                         f"10.0.0.1 {crash}\n")
        self.assertTrue(os.path.isdir(
            join(root, 'sos_commands/host/phreak.example.com')))
        self.assertEqual(self._misses(cleaner),
                         [{'hostname_map': 1, 'ip_map': 1}])
        self.assertEqual(cleaner.results.missed, 2)
        self.assertIn('2 items', cleaner.incomplete_msg())
        self.assertTrue(any("missed ip_map item '10.0.0.1' in 'etc/hosts'"
                            in line for line in logs.output))
        self.assertTrue(any(
            "missed hostname_map item 'phreak.example.com' in "
            "'sos_commands/host/phreak.example.com'" in line
            for line in logs.output))
        # the maps allocate again after pass two
        self.assertNotEqual(maps['ip_map'].get('10.0.0.1'), '10.0.0.1')

    FAILING = {
        'etc/hosts': '10.0.0.1 crash-override.example.com\n',
        'var/log/garbage': 'first line\ncookie monster at 10.0.0.9\n',
        'var/log/messages': 'link up on 10.0.0.1\n',
    }

    def _clean_failing(self, files=None):
        """Clean a fixture in which the IPv4 parser fails on one line of
        var/log/garbage; return the root, the cleaner and the UI log."""
        workdir, root = self._fixture(files or self.FAILING)
        parse = SoSIPParser.claim_line

        def cookie(parser, claims):
            if 'cookie' in claims.line:
                raise RuntimeError('hack the planet')
            return parse(parser, claims)

        with mock.patch.object(SoSIPParser, 'claim_line', cookie), \
                self.assertLogs('sos_ui', level='WARNING') as logs:
            cleaner, _ = self._clean_root(workdir, root, jobs=2)
        return root, cleaner, logs.output

    KERNEL_FILES = {
        # obfuscated: anything under /sys that is not on the skip list
        'sys/fs/pstore/dmesg-efi-1':
            'systemd[1]: Hostname set to <crash-override.example.com>.\n'
            'e1000 eth0: 52:54:00:12:34:56 up, 10.0.0.5\n',
        'sys/module/netconsole/parameters/netconsole':
            '6666@10.0.0.5/eth0,514@10.0.0.9/52:54:00:12:34:56\n',
        'sys/kernel/debug/sunrpc/rpc_xprt/1/info': 'addr: 10.0.0.7\n',
        'sys/kernel/debug/tracing/trace': 'bash-1 connect 10.0.0.8\n',
        'sys/kernel/debug/tracing/instances/joey/trace':
            'bash-2 connect 10.0.0.8\n',
        'sys/firmware/opal/msglog': 'netboot from 10.0.0.9\n',
        # skipped: the bulk of what the kernel generates
        'sys/kernel/debug/tracing/available_filter_functions':
            'ip_rcv 10.0.0.5\n',
        'sys/kernel/debug/tracing/trace_options': 'at 10.0.0.5\n',
        'sys/fs/cgroup/system.slice/memory.stat': 'anon 10.0.0.5\n',
        'proc/kallsyms': 'ffffffff81000000 T crash-override 10.0.0.5\n',
        # kept as they are: the kernel's own data that cannot be read
        'sys/firmware/acpi/tables/DSDT': 'DSDT\x00\x01\x02 10.0.0.5',
        'sys/firmware/efi/garbage.bin': '10.0.0.5\n',
    }

    def test_sys_trees_are_obfuscated_but_for_the_skip_list(self):
        for keep_binary in (False, True):
            with self.subTest(keep_binary=keep_binary):
                workdir, root = self._fixture(dict(self.FILES,
                                                   **self.KERNEL_FILES))
                before = {name: _content(join(root, name))
                          for name in self.KERNEL_FILES}
                self._clean_root(workdir, root, keep_binary=keep_binary)
                for num, name in enumerate(self.KERNEL_FILES):
                    after = _content(join(root, name))
                    if num < 6:
                        self.assertNotEqual(after, before[name], name)
                        for real in ('10.0.0.', 'crash-override',
                                     '52:54:00'):
                            self.assertNotIn(real, after, name)
                    else:
                        self.assertEqual(after, before[name], name)
                # elsewhere such a file is removed unless asked for
                self.assertEqual(os.path.exists(join(root, 'boot/blob.bin')),
                                 keep_binary)

    def test_file_that_cannot_be_cleaned_is_removed_and_reported(self):
        root, cleaner, said = self._clean_failing()
        # not shipped as it was, nor with the line dropped
        self.assertFalse(os.path.exists(join(root, 'var/log/garbage')))
        self.assertNotIn('10.0.0.1',
                         _content(join(root, 'var/log/messages')))
        self.assertEqual(cleaner.results.failed_files, ['var/log/garbage'])
        # warned of below; removing a file does not change the exit status
        self.assertFalse(cleaner.incomplete)
        self.assertEqual(cleaner.incomplete_msg(), '')
        self.assertTrue(any(
            '1 file could not be obfuscated and was removed: '
            'var/log/garbage' in line for line in said), said)
        section = cleaner.cleaner_md.add_section.return_value
        self.assertIn(mock.call('files_not_obfuscated', 1),
                      section.add_field.call_args_list)
        # the archive itself completed
        self.assertEqual(len(cleaner.results.completed_reports), 1)

    def test_the_compressed_files_removed_are_counted_and_named(self):
        line = b'gibson sshd[1]: started\n'
        # compressed as named, as a file is told to be by how it starts
        rotated = {
            'var/log/messages-20210727.gz': gzip.compress(line),
            'var/log/syslog.2.gz': gzip.compress(line),
            'var/log/app.log-20210727.xz': lzma.compress(line),
            'var/log/journal.tar.zst': b'\x28\xb5\x2f\xfd' + line,
        }
        garbage = {'var/lib/garbage.bin': 'x\n'}
        for left, files, said in (
                (garbage, {}, '[removed 1 unprocessable file]'),
                (garbage, rotated,
                 '[removed 5 unprocessable files, 4 of them compressed: '
                 'var/log/app.log-20210727.xz, var/log/journal.tar.zst, '
                 'var/log/messages-20210727.gz and 1 more]'),
                ({}, rotated,
                 '[removed 4 unprocessable files, all compressed: '
                 'var/log/app.log-20210727.xz, var/log/journal.tar.zst, '
                 'var/log/messages-20210727.gz and 1 more]'),
                ({}, {'var/log/syslog.2.gz': rotated['var/log/syslog.2.gz']},
                 '[removed 1 unprocessable file, compressed: '
                 'var/log/syslog.2.gz]')):
            workdir, root = self._fixture({'etc/hostname': 'gibson\n',
                                           'var/log/messages': '', **left})
            for name, data in files.items():
                with open(join(root, name), 'wb') as f:
                    f.write(data)
            with self.subTest(said=said), \
                    self.assertLogs('sos_ui', level='INFO') as logs:
                self._clean_root(workdir, root)
                done = [line for line in logs.output
                        if 'Obfuscation completed' in line]
                self.assertEqual(len(done), 1, logs.output)
                self.assertTrue(done[0].endswith(
                    f"Obfuscation completed {said}"), done[0])
                for name in files:
                    self.assertFalse(os.path.exists(join(root, name)))

    def test_file_that_cannot_be_classified_is_removed(self):
        workdir, root = self._fixture(dict(self.FILES))
        _write_tree(root, {'etc/pki/tls/certs/davinci.pem': 'virus\n'})
        kind = sos.utilities.file_is_certificate

        def unreadable(fname):
            if fname.endswith('davinci.pem'):
                raise PermissionError(13, 'Permission denied')
            return kind(fname)

        # in both passes
        with mock.patch('sos.cleaner.engine.file_is_certificate',
                        unreadable), \
                self.assertLogs('sos_ui', level='WARNING'):
            cleaner, _ = self._clean_root(workdir, root, jobs=2)
        self.assertEqual(cleaner.results.failed_files,
                         ['etc/pki/tls/certs/davinci.pem'])
        self.assertFalse(os.path.exists(
            join(root, 'etc/pki/tls/certs/davinci.pem')))

    PEM = {
        'pkcs8.pem': '-----BEGIN PRIVATE KEY-----\nMIIE\n',
        'encrypted.key': '-----BEGIN ENCRYPTED PRIVATE KEY-----\nMIIE\n',
        'rsa.pem': '-----BEGIN RSA PRIVATE KEY-----\nMIIE\n',
        'openssh.key': '-----BEGIN OPENSSH PRIVATE KEY-----\nb3Bl\n',
        # a certificate with its key after it
        'bundle.pem': (_ArchiveFixture.CERT +
                       '-----BEGIN PRIVATE KEY-----\nMIIE\n'),
        'site.crt': _ArchiveFixture.CERT,
        'trusted.pem': '-----BEGIN TRUSTED CERTIFICATE-----\nMIIB\n',
        'request.csr': '-----BEGIN CERTIFICATE REQUEST-----\nMIIB\n',
        'new.csr': '-----BEGIN NEW CERTIFICATE REQUEST-----\nMIIB\n',
        'notes.pem': 'no blocks here\n',
    }

    def test_private_keys_are_keys_in_every_form(self):
        with tempfile.TemporaryDirectory() as workdir:
            kinds = {}
            for name, content in self.PEM.items():
                with open(join(workdir, name), 'w', encoding='utf-8') as f:
                    f.write(content)
                kinds[name] = sos.utilities.file_is_certificate(
                    join(workdir, name))
            self.assertEqual(kinds, {
                'pkcs8.pem': 'certificatekey',
                'encrypted.key': 'certificatekey',
                'rsa.pem': 'certificatekey',
                'openssh.key': 'certificatekey',
                'bundle.pem': 'certificatekey',
                'site.crt': 'certificate',
                'trusted.pem': 'certificate',
                'request.csr': 'certificaterequest',
                'new.csr': 'certificaterequest',
                'notes.pem': None,
            })
            # named as the AAP plugins collect them, and a DER one, which
            # is a binary file
            for name, content, kind in (
                    ('receptor.cert', _ArchiveFixture.CERT, 'certificate'),
                    ('ca.cer', _ArchiveFixture.CERT, 'certificate'),
                    ('work.cert', self.PEM['pkcs8.pem'], 'certificatekey'),
                    ('der.cer', '0\x82\x01\n0\x81', None)):
                with open(join(workdir, name), 'w', encoding='utf-8') as f:
                    f.write(content)
                with self.subTest(name=name):
                    self.assertEqual(sos.utilities.file_is_certificate(
                        join(workdir, name)), kind)
            # a byte that is not UTF-8 does not hide a key
            with open(join(workdir, 'latin1.pem'), 'wb') as f:
                f.write(b'# cl\xe9\n-----BEGIN PRIVATE KEY-----\nMIIE\n')
            self.assertEqual(sos.utilities.file_is_certificate(
                join(workdir, 'latin1.pem')), 'certificatekey')

    def test_keys_and_requests_never_stay_as_collected(self):
        removed = {'obfuscate', 'keep', 'remove'}
        expected = {
            # a key goes whatever is asked for certificates
            'pkcs8.pem': removed, 'encrypted.key': removed,
            'bundle.pem': removed,
            # a request cannot be converted to text
            'request.csr': {'obfuscate', 'remove'},
        }
        for treat in ('obfuscate', 'keep', 'remove'):
            with tempfile.TemporaryDirectory() as workdir:
                for name, content in self.PEM.items():
                    with open(join(workdir, name), 'w',
                              encoding='utf-8') as f:
                        f.write(content)
                archive = DataDirArchive(workdir, workdir, False, treat)
                archive.engine.parsers = []
                archive.extract()
                for name, treats in expected.items():
                    with self.subTest(treat=treat, name=name):
                        action = archive.engine.classify_file(
                            join(workdir, name)).action
                        self.assertEqual(action == 'remove',
                                         treat in treats, action)

    def test_certificate_conversion_quotes_the_path_and_checks(self):
        with tempfile.TemporaryDirectory() as workdir:
            cert = join(workdir, 'web server.crt')
            with open(cert, 'w', encoding='utf-8') as f:
                f.write(self.CERT)
            archive = DataDirArchive(workdir, workdir, False, 'obfuscate')
            # as extracting it sets
            archive.extracted_path = workdir
            ran = []

            def openssl(command):
                ran.append(shlex.split(command))
                return {'status': 1, 'output': f"unable to load {cert}\n"}

            with mock.patch('sos.cleaner.engine.sos_get_command_output',
                            openssl):
                with self.assertRaises(OSError) as err:
                    archive.engine.certificate_to_text(cert)
            # the file by its path in the archive
            self.assertEqual(str(err.exception), "openssl could not convert "
                             "it to text: unable to load web server.crt")
            # each path is one argument, and the certificate is not
            # removed with nothing in its place
            self.assertIn(cert, ran[0])
            self.assertIn(f'{cert}.text', ran[0])
            self.assertTrue(os.path.exists(cert))

    def test_file_that_can_be_neither_cleaned_nor_removed_is_fatal(self):
        workdir, root = self._fixture(self.FAILING)
        remove = os.remove

        def stuck(path, *args, **kwargs):
            if path.endswith('garbage'):
                raise PermissionError(1, 'Operation not permitted')
            return remove(path, *args, **kwargs)

        with mock.patch.object(SoSIPParser, 'claim_line',
                               side_effect=RuntimeError('gone')), \
                mock.patch('sos.cleaner.archives.os.remove', stuck):
            with self.assertRaises(CleanerFatalError) as err:
                self._clean_root(workdir, root, jobs=2)
        self.assertIn('workers failed', str(err.exception))

    def test_a_worker_that_gives_a_value_stops_the_run(self):
        # as a scan that called get() where it means candidate() would: the
        # worker's values would be found as items and given values in turn
        scan = SoSIPParser.scan_items

        def allocating(parser, line):
            found = list(scan(parser, line))
            for item, _ in found:
                parser.mapping.get(item)
            return found

        for jobs in (1, 2):
            workdir, root = self._fixture(self.FAILING)
            with self.subTest(jobs=jobs), \
                    mock.patch.object(SoSIPParser, 'scan_items', allocating), \
                    self.assertRaises(CleanerFatalError) as err:
                self._clean_root(workdir, root, jobs=jobs)
            self.assertIn('sosipmap was asked to give a value in a worker '
                          'process', str(err.exception))
            # before pass two wrote anything
            self.assertEqual(_content(join(root, 'var/log/messages')),
                             'link up on 10.0.0.1\n')

    def test_a_failing_system_stops_the_run_and_keeps_the_file(self):
        # the file is not at fault: a full disk would otherwise take the
        # collected data with it, one file after another
        for err in (OSError(errno.ENOSPC, 'No space left on device'),
                    OSError(errno.EIO, 'Input/output error'),
                    OSError(errno.EFBIG, 'File too large'),
                    MemoryError()):
            with self.subTest(err=err):
                workdir, root = self._fixture(self.FAILING)
                with open(join(root, 'var/log/garbage'), 'rb') as f:
                    before = f.read()
                with mock.patch.object(SoSIPParser, 'claim_line',
                                       side_effect=err), \
                        self.assertLogs('sos_ui', level='INFO') as logs, \
                        self.assertRaises(CleanerFatalError):
                    self._clean_root(workdir, root, jobs=1)
                self.assertTrue(logs.output[-1].endswith(
                    ' Obfuscation failed'), logs.output)
                with open(join(root, 'var/log/garbage'), 'rb') as f:
                    self.assertEqual(f.read(), before)

    def test_an_error_in_sos_is_logged_without_its_message(self):
        # its message may hold the data of the line it failed on
        parser = SoSIPParser(config={})
        # as the engine has it, with its traceback, which assertRaises drops
        said = None
        with mock.patch.object(SoSIPParser, '_may_match',
                               side_effect=KeyError('10.0.0.9')):
            try:
                parser.scan_line('cookie from 10.0.0.9')
            except KeyError as err:
                said = file_failure(err)
        self.assertRegex(said, r'^KeyError at sos/cleaner/parsers/'
                               r'\w+\.py:\d+, an error in sos$')
        self.assertNotIn('10.0.0.9', said)
        # an error of the file itself is given by its errno and reason,
        # without the full path its text names
        err = OSError(errno.EACCES, 'Permission denied',
                      '/var/tmp/sos.x/var/log/garbage')
        self.assertEqual(file_failure(err), '[Errno 13] Permission denied')
        self.assertEqual(file_failure('the first pass failed on it'),
                         'the first pass failed on it')

    def test_a_file_pass_one_fails_on_is_removed_and_reported(self):
        # pass two would clean it with no values for what pass one did
        # not record
        workdir, root = self._fixture(self.FAILING)
        scan = SoSIPParser.scan_items

        def cookie(parser, line):
            if 'cookie' in line:
                raise RuntimeError('hack the planet')
            return scan(parser, line)

        with mock.patch.object(SoSIPParser, 'scan_items', cookie), \
                self.assertLogs('sos_ui', level='WARNING') as logs:
            cleaner, maps = self._clean_root(workdir, root, jobs=2)
        self.assertFalse(os.path.exists(join(root, 'var/log/garbage')))
        self.assertEqual(cleaner.results.failed_files, ['var/log/garbage'])
        self.assertTrue(any('1 file could not be obfuscated and was '
                            'removed' in line for line in logs.output),
                        logs.output)
        self.assertNotIn('10.0.0.9', maps['ip_map'].dataset)
        self.assertNotIn('10.0.0.1',
                         _content(join(root, 'var/log/messages')))
        # a failing system stops the run, and the file is kept
        workdir, root = self._fixture(self.FAILING)
        with mock.patch.object(SoSIPParser, 'scan_items',
                               side_effect=OSError(errno.ENOSPC, 'full')), \
                self.assertRaises(CleanerFatalError):
            self._clean_root(workdir, root, jobs=1)
        self.assertIn('cookie', _content(join(root, 'var/log/garbage')))

    def test_names_a_parser_fails_on_are_never_kept_quietly(self):
        files = dict(self.FAILING)
        files['var/log/cookie.log'] = 'quiet\n'
        files['opt/cookie/x'] = 'quiet\n'
        workdir, root = self._fixture(files)
        os.makedirs(join(root, 'etc/ssh'))
        os.symlink('../hosts', join(root, 'etc/ssh/cookie'))
        name = SoSIPParser.claim_name

        def cookie(parser, claims):
            if 'cookie' in claims.line:
                raise RuntimeError('hack the planet')
            return name(parser, claims)

        with mock.patch.object(SoSIPParser, 'claim_name',
                               cookie), \
                self.assertLogs('sos_ui', level='WARNING') as logs:
            cleaner, _ = self._clean_root(workdir, root, jobs=2)
        # the file is removed; the directory and symlink keep their names
        # and are counted, which makes the run incomplete
        self.assertEqual(cleaner.results.failed_files,
                         ['var/log/cookie.log'])
        self.assertFalse(os.path.exists(join(root, 'var/log/cookie.log')))
        self.assertTrue(os.path.isdir(join(root, 'opt/cookie')))
        self.assertTrue(os.path.islink(join(root, 'etc/ssh/cookie')))
        self.assertEqual(cleaner.results.unrenamed, 2)
        self.assertTrue(cleaner.incomplete)
        self.assertTrue(any('2 directories or symlinks could not be renamed'
                            in line for line in logs.output), logs.output)
        # what report and collect write their output under is fatal
        with mock.patch.object(SoSIPParser, 'claim_name',
                               cookie), \
                self.assertRaises(CleanerFatalError):
            cleaner.obfuscate_string('sosreport-cookie')

    def test_late_file_that_cannot_be_cleaned_is_removed_and_reported(self):
        workdir, root = self._fixture(self.FILES)
        cleaner, _ = self._clean_root(workdir, root)
        self.assertEqual(cleaner.results.failed_files, [])
        late = join(root, 'sos_logs/sos.log')
        os.makedirs(os.path.dirname(late))
        with open(late, 'w', encoding='utf-8') as f:
            f.write('ran on 10.0.0.1\n')
        with mock.patch.object(SoSIPParser, 'claim_line',
                               side_effect=RuntimeError('gone')), \
                self.assertLogs('sos_ui', level='WARNING') as logs:
            cleaner.obfuscate_file(late)
        self.assertFalse(os.path.exists(late))
        self.assertEqual(cleaner.results.failed_files,
                         ['sos_logs/sos.log'])
        self.assertIn('sos_logs/sos.log', logs.output[0])

    def test_late_files_and_names_take_a_value_as_the_target_does(self):
        noted = json.dumps({'components': {
            'report': {}, 'cleaner': {'cleaned_by': 'sos clean'}}})
        for cleaned_before in (False, True):
            with self.subTest(cleaned_before=cleaned_before):
                files = {'var/log/messages': 'up\n'}
                if cleaned_before:
                    files[MANIFEST] = noted
                workdir, root = self._fixture(files)
                cleaner, maps = self._clean_root(
                    workdir, root, known=(('ip_map', '10.0.0.1'),))
                fake = maps['ip_map'].dataset['10.0.0.1']
                late = join(root, 'sos_logs/sos.log')
                os.makedirs(os.path.dirname(late))
                with open(late, 'w', encoding='utf-8') as f:
                    f.write(f"ran on {fake}\n")
                cleaner.obfuscate_file(late)
                name = cleaner.obfuscate_string(f"run on {fake}")
                # a report sos clean has not cleaned holds real addresses
                own = fake if cleaned_before else maps['ip_map'].dataset[fake]
                self.assertNotIn(own, ('10.0.0.1', None))
                with open(late, encoding='utf-8') as f:
                    self.assertEqual(f.read(), f"ran on {own}\n")
                self.assertEqual(name, f"run on {own}")

    def test_repacked_archive_names_an_unknown_person_by_id_only(self):
        workdir, root = self._fixture(self.FILES)
        archive = DataDirArchive(root, workdir, False, 'keep')
        archive.extract()
        tarball = archive.build_tar_file('gz')
        with tarfile.open(tarball) as tar:
            members = tar.getmembers()
        self.assertGreater(len(members), len(self.FILES))
        # not the login name of whoever cleans the archive, which no map
        # knows; root's would be kept
        names = (pwd.getpwuid(os.getuid())[0]
                 if os.getuid() < FIRST_USER_ID else '',
                 grp.getgrgid(os.getgid())[0]
                 if os.getgid() < FIRST_USER_ID else '')
        self.assertEqual({(m.uname, m.gname) for m in members}, {names})
        self.assertEqual({m.uid for m in members}, {os.getuid()})

    def test_xz_repack_holds_what_one_stream_holds(self):
        workdir, root = self._fixture(self.FILES)
        archive = DataDirArchive(root, workdir, False, 'keep')
        archive.extract()
        tarball = archive.build_tar_file('xz', threads=3)
        self.assertTrue(tarball.endswith('-obfuscated.tar.xz'))
        with open(tarball, 'rb') as packed:
            blocks = lzma.decompress(packed.read())
        with tarfile.open(tarball) as tar:
            members = tar.getnames()
        self.assertGreater(len(members), len(self.FILES))
        # as tarfile packs it by itself, which is how it was done before
        with tarfile.open(tarball, mode='w:xz', preset=3) as tar:
            archive._add_tree(tar)
        with open(tarball, 'rb') as packed:
            self.assertEqual(lzma.decompress(packed.read()), blocks)

    def test_rewrite_keeps_bytes_endings_and_other_names(self):
        workdir, root = self._fixture({'etc/hosts': '10.0.0.1 gibson\n'})
        files = {
            # a Latin-1 line, DOS and old Mac line endings
            'var/log/latin1': b'd\xe9but 10.0.0.1\r\nfin \xe9\rlast 10.0.0.1',
            # nothing to replace: not rewritten at all
            'var/log/quiet': b'caf\xe9\r\nnotes.txt\r\n',
        }
        for name, content in files.items():
            os.makedirs(os.path.dirname(join(root, name)), exist_ok=True)
            with open(join(root, name), 'wb') as f:
                f.write(content)
        os.chmod(join(root, 'var/log/latin1'), 0o640)
        # another name for the same file outside the archive, as a
        # 'cp -al' copy of a tree has
        outside = join(workdir, 'outside')
        os.link(join(root, 'var/log/latin1'), outside)
        quiet = os.stat(join(root, 'var/log/quiet'))
        # a locale that cannot encode every character of the file
        with mock.patch('locale.getpreferredencoding', return_value='ascii'):
            _, maps = self._clean_root(workdir, root, jobs=2)
        fake = maps['ip_map'].get('10.0.0.1').encode()
        with open(join(root, 'var/log/latin1'), 'rb') as f:
            self.assertEqual(f.read(), b'd\xe9but ' + fake + b'\r\nfin \xe9'
                             b'\rlast ' + fake)
        # the permission bits alone
        self.assertEqual(
            os.stat(join(root, 'var/log/latin1')).st_mode & 0o777, 0o640)
        with open(outside, 'rb') as f:
            self.assertEqual(f.read(), files['var/log/latin1'])
        after = os.stat(join(root, 'var/log/quiet'))
        self.assertEqual((after.st_ino, after.st_mtime_ns),
                         (quiet.st_ino, quiet.st_mtime_ns))
        with open(join(root, 'var/log/quiet'), 'rb') as f:
            self.assertEqual(f.read(), files['var/log/quiet'])
        # nothing of the rewrite is left beside the files
        self.assertEqual(sorted(os.listdir(join(root, 'var/log'))),
                         ['latin1', 'quiet'])

    def test_collector_files_use_the_last_node_values(self):
        workdir = _workdir(self)
        roots = []
        for _name, files in (
                ('node1', {'etc/hosts': '10.0.0.1 crash-override.example.com'
                                        '\n'}),
                ('node2', {'etc/hosts': '10.0.0.2 acid-burn.example.com\n'}),
                ('collector', {'sos_logs/sos.log':
                               'collected crash-override.example.com and '
                               'acid-burn.example.com at 10.0.0.2\n'})):
            _, root = self._fixture(files)
            roots.append(root)
        cleaner = self._cleaner(join(workdir, 'run'), jobs=2, start=True)
        cleaner.generate_parser_item_regexes()
        maps = {p.map_file_key: p.mapping for p in cleaner.parsers}
        # in the order obfuscate_report_paths() takes a collect archive
        for root in roots:
            self._clean_with(cleaner, root)
        hosts = maps['hostname_map']
        self.assertEqual(
            _content(join(roots[2], 'sos_logs/sos.log')),
            f"collected {hosts.get('crash-override.example.com')} and "
            f"{hosts.get('acid-burn.example.com')} at "
            f"{maps['ip_map'].get('10.0.0.2')}\n")
        self.assertEqual(self._misses(cleaner), [{}, {}, {}])

    def test_trees_are_the_same_at_any_job_count(self):
        files = dict(self.FILES)
        for num in range(40):
            files[f"var/log/node{num}.log"] = (
                f"10.1.{num}.1 phreak{num}.example.com "
                f"db-phreak{num}.example.com 10.1.{num}.0/24 "
                f"52:54:00:12:34:{num:02x}\n" * (num + 1))
        # both before the first cleaner sets its umask
        fixtures = [self._fixture(files) for _ in range(2)]
        trees = []
        sections = []
        for jobs, (workdir, root) in zip((1, 8), fixtures):
            os.symlink('../var/log/remote/acid-burn.example.com',
                       join(root, 'etc/remote-host'))
            cleaner, _ = self._clean_root(workdir, root, jobs=jobs)
            trees.append(self._tree_of(root))
            sections.append(cleaner.rounds.mapping_dict())
            self.assertEqual(self._misses(cleaner), [{}])
        self.assertEqual(trees[0], trees[1])
        self.assertEqual(sections[0], sections[1])
        self.assertFalse([path for path in trees[0] if 'phreak' in path or
                          'acid-burn' in path])
        self.assertNotIn('acid-burn', trees[0]['etc/remote-host'][1])


class FileEngineTests(unittest.TestCase):
    """The engine reaches the archive it works in only through what its
    docstring names."""

    def test_both_passes_need_only_the_archive_the_engine_names(self):
        root = _workdir(self)
        os.makedirs(os.path.join(root, 'var', 'log'))
        technotronic = os.path.join(root, 'var', 'log', 'jam.log')
        with open(technotronic, 'w', encoding='utf-8') as log:
            log.write('peer 10.20.30.40 up\n')
        archive = mock.Mock(
            spec_set=('extracted_path', 'should_skip_file',
                      'should_remove_file', 'is_packed_dir_tarball',
                      'remove_file', 'note_rename', 'update_sub_count',
                      'fit_name_max', 'fit_path_name_max', 'log_debug',
                      'log_info'),
            extracted_path=root)
        archive.fit_name_max.side_effect = lambda name: name
        archive.should_skip_file.return_value = False
        archive.should_remove_file.return_value = False
        archive.is_packed_dir_tarball.return_value = False
        engine = FileEngine(archive, False, 'obfuscate')
        parser = SoSIPParser(config={})
        engine.parsers = [parser]
        result = ScanResult()
        engine.scan_arc_file(technotronic, result)
        self.assertEqual(result.files['var/log/jam.log'].action, SCAN)
        self.assertEqual(list(result.items['ip_map']), ['10.20.30.40'])
        value = parser.mapping.get('10.20.30.40')
        engine.file_actions = result.files
        with _pass_two(self, parser):
            engine.obfuscate_arc_file(technotronic)
        self.assertEqual(_content(technotronic), f"peer {value} up\n")
        archive.update_sub_count.assert_called_once_with(1)
        self.assertEqual(engine.failed_files, [])

    def test_a_parser_with_state_of_its_own_per_file_cleans_each_alike(self):
        class QuietParser(SoSIPParser):
            """Leaves the lines of a file named quiet.log alone"""
            quiet = False

            @contextlib.contextmanager
            def cleaning_file(self, rel_name):
                was, self.quiet = self.quiet, rel_name.endswith('quiet.log')
                try:
                    with super().cleaning_file(rel_name):
                        yield
                finally:
                    self.quiet = was

            def claim_line(self, claims):
                if self.quiet:
                    return 0
                return super().claim_line(claims)

        root = _workdir(self)
        os.makedirs(join(root, 'var', 'log'))
        paths = [join(root, 'var', 'log', name)
                 for name in ('quiet.log', 'stompin.log')]
        for path in paths:
            with open(path, 'w', encoding='utf-8') as log:
                log.write('peer 10.20.30.40 up\n')
        archive = mock.Mock(extracted_path=root)
        archive.fit_name_max.side_effect = lambda name: name
        archive.should_skip_file.return_value = False
        archive.should_remove_file.return_value = False
        archive.is_packed_dir_tarball.return_value = False
        engine = FileEngine(archive, False, 'obfuscate')
        parser = QuietParser(config={})
        engine.parsers = [parser]
        result = ScanResult()
        for path in paths:
            engine.scan_arc_file(path, result)
        value = parser.mapping.get('10.20.30.40')
        engine.file_actions = result.files
        # pass two's memo of the line from quiet.log answers it in no
        # other file
        with _pass_two(self, parser):
            for path in paths:
                engine.obfuscate_arc_file(path)
        self.assertEqual([_content(path) for path in paths],
                         ['peer 10.20.30.40 up\n', f"peer {value} up\n"])

    def test_a_parser_has_its_file_only_by_overriding_cleaning_file(self):
        # the memo keys by the file only for a parser that does, whether
        # or not it enters the base's, so one that does not is given no
        # file to act on; either runs the finders of the file
        class OwnFiles(SoSUsernameParser):
            @contextlib.contextmanager
            def cleaning_file(self, rel_name):
                yield

        ps = 'sos_commands/process/ps_auxwwwm'
        for parser, keyed in ((SoSUsernameParser(config={}), None),
                              (OwnFiles(config={}), ps)):
            with self.subTest(parser=type(parser).__name__), \
                    parser.in_file(ps):
                self.assertFalse(hasattr(parser, '_file'))
                running, _, key = parser.cleaning_setup()
                self.assertEqual(key, keyed)
                self.assertEqual([type(finder).__name__
                                  for finder in running.looking_up],
                                 ['CutUserNames'])

    def test_an_engine_given_no_parsers_stops_the_run(self):
        root = _workdir(self)
        os.makedirs(os.path.join(root, 'var', 'log'))
        log_path = os.path.join(root, 'var', 'log', 'jam.log')
        with open(log_path, 'w', encoding='utf-8') as log:
            log.write('peer 10.20.30.40 up\n')
        archive = mock.Mock(extracted_path=root)
        archive.should_skip_file.return_value = False
        archive.should_remove_file.return_value = False
        archive.is_packed_dir_tarball.return_value = False
        engine = FileEngine(archive, False, 'obfuscate')
        # rather than keep every file as written
        for step in (lambda: engine.classify_file(log_path),
                     lambda: engine.scan_arc_file(log_path, ScanResult()),
                     lambda: engine.obfuscate_arc_file(log_path),
                     lambda: engine.obfuscate_string('jam.log')):
            with self.assertRaises(CleanerFatalError):
                step()
        self.assertEqual(_content(log_path), 'peer 10.20.30.40 up\n')
        # no parser at all is a choice a run can make
        engine.parsers = []
        self.assertEqual(engine.classify_file(log_path).action, UNPARSED)

    def test_a_worker_is_told_of_a_file_as_it_reads_it(self):
        # so that the progress line moves while one large file is worked
        root = _workdir(self)
        log_path = join(root, 'peers.log')
        text = ''.join(f"peer 10.20.30.{n} up\n" for n in range(1, 21))
        with open(log_path, 'w', encoding='utf-8') as log:
            log.write(text)
        archive = mock.Mock(extracted_path=root)
        archive.fit_name_max.side_effect = lambda name: name
        archive.should_skip_file.return_value = False
        archive.should_remove_file.return_value = False
        archive.is_packed_dir_tarball.return_value = False
        engine = FileEngine(archive, False, 'obfuscate')
        parser = SoSIPParser(config={})
        engine.parsers = [parser]
        counted = []
        engine.progress = counted.append
        result = ScanResult()
        with mock.patch('sos.cleaner.engine.PROGRESS_STEP', 100):
            engine.scan_arc_file(log_path, result)
            scanned = list(counted)
            for item in result.items['ip_map']:
                parser.mapping.get(item)
            engine.file_actions = result.files
            del counted[:]
            with _pass_two(self, parser):
                engine.obfuscate_arc_file(log_path)
        self.assertNotIn('10.20.30.1 ', _content(log_path))
        for told in (scanned, counted):
            self.assertGreater(len(told), 1)
            self.assertTrue(all(count >= 100 for count in told), told)
            self.assertLessEqual(sum(told), len(text))


class NameFormTests(_ArchiveFixture, unittest.TestCase):
    """An address or MAC in a file or directory name is found as in file
    content, whatever form it is written in there"""

    def test_names_get_the_values_of_the_content(self):
        workdir, root = self._fixture({
            'sos_commands/networking/ip_-o_addr':
                '2: eth0 inet 10.250.7.5/24 brd 10.250.7.255\n'
                '2: eth0 link/ether 52:54:00:ab:cd:ef\n',
            'sos_commands/networking/ping_-c_3_10.250.7.5': 'ok\n',
            'sos_commands/networking/ethtool_-P_52-54-00-AB-CD-EF': 'ok\n',
            'sos_commands/networking/arp_10.250.7.9': 'ok\n',
            'var/lib/gibson/10.250.7.5/garbage': 'ok\n',
        })
        cleaner, maps = self._clean_root(workdir, root)
        names = '\n'.join(self._tree_of(root))
        for real in ('10.250.7', '52:54:00', '52-54-00'):
            self.assertNotIn(real, names)
        address = maps['ip_map'].get('10.250.7.5')
        self.assertIn(f'ping_-c_3_{address}', names)
        self.assertIn(f'gibson/{address}/garbage', names)
        self.assertIn(f"ethtool_-P_{maps['mac_map'].get('52:54:00:ab:cd:ef')}",
                      names)
        # found only in a name, and given its value in pass one
        self.assertIn('10.250.7.9', maps['ip_map'].dataset)
        self.assertEqual(self._misses(cleaner), [{}])
        cleaner.finalize()

    def test_names_the_device_mapper_and_systemd_write(self):
        unit = 'dev-mapper-rhel_crash\\x2d\\x2doverride\\x2droot.device'
        workdir, root = self._fixture({
            'etc/hosts': '10.0.0.5 crash-override.example.com\n',
            'sys/rhel_crash--override-root/dm/name':
                'rhel_crash--override-root\n',
            f'sos_commands/systemd/{unit}': f'{unit}\n',
        })
        os.symlink('../dm-0', join(root, 'sys/rhel_crash--override-home'))
        cleaner, maps = self._clean_root(workdir, root)
        self.addCleanup(cleaner.finalize)
        host = maps['hostname_map'].get('crash-override')
        self.assertRegex(host, r'^host\d+$')
        names = '\n'.join(self._tree_of(root))
        self.assertNotIn('override', names)
        self.assertTrue(os.path.islink(join(root, f'sys/rhel_{host}-home')))
        for name, content in (
                (f'sys/rhel_{host}-root/dm/name', f'rhel_{host}-root\n'),
                (f'sos_commands/systemd/dev-mapper-rhel_{host}'
                 '\\x2droot.device',
                 f'dev-mapper-rhel_{host}\\x2droot.device\n')):
            with self.subTest(name=name):
                self.assertEqual(_content(join(root, name)), content)


class ByteOrderMarkTests(_ArchiveFixture, unittest.TestCase):
    """A file with a UTF-16 or UTF-32 byte order mark is read and cleaned
    in that encoding and written back in it"""

    TEXT = '\ufeffpeer 10.0.0.5 is crash-override.example.com\r\n'
    ENCODINGS = ('utf-16-le', 'utf-16-be', 'utf-32-le', 'utf-32-be')

    def _clean(self, files):
        workdir, root = self._fixture({
            'etc/hosts': '10.0.0.5 crash-override.example.com\n'})
        for name, data in files.items():
            os.makedirs(os.path.dirname(join(root, name)), exist_ok=True)
            with open(join(root, name), 'wb') as f:
                f.write(data)
        cleaner, maps = self._clean_root(workdir, root)
        self.addCleanup(cleaner.finalize)
        return root, cleaner, maps

    def test_files_are_cleaned_in_their_own_encoding(self):
        root, cleaner, maps = self._clean({
            f'var/log/{encoding}.log': self.TEXT.encode(encoding)
            for encoding in self.ENCODINGS})
        fake = maps['ip_map'].dataset['10.0.0.5']
        for encoding in self.ENCODINGS:
            with self.subTest(encoding=encoding):
                with open(join(root, f'var/log/{encoding}.log'),
                          'rb') as f:
                    text = f.read().decode(encoding)
                self.assertTrue(text.startswith('\ufeffpeer '))
                self.assertTrue(text.endswith('\r\n'))
                self.assertIn(fake, text)
                for real in ('10.0.0.5', 'crash-override'):
                    self.assertNotIn(real, text)
        self.assertEqual(cleaner.results.failed_files, [])

    def test_a_file_not_valid_in_its_encoding_is_removed(self):
        broken = 'peer 10.0.0.5\n'.encode('utf-16-le')
        root, cleaner, _ = self._clean({
            'var/log/broken.log': codecs.BOM_UTF16_LE + broken + b'\x00\xd8'})
        self.assertFalse(os.path.exists(join(root, 'var/log/broken.log')))
        self.assertEqual(cleaner.results.failed_files,
                         ['var/log/broken.log'])

    def test_marked_text_is_text_without_the_magic_module(self):
        workdir, root = self._fixture({})
        path = join(root, 'var/log/app.log')
        os.makedirs(os.path.dirname(path))
        with open(path, 'wb') as f:
            f.write(self.TEXT.encode('utf-16-le'))
        cleaner = self._cleaner(workdir)
        self.addCleanup(cleaner.finalize)
        for keep_binary in (False, True):
            archive = DataDirArchive(root, workdir, keep_binary, 'obfuscate')
            archive.extracted_path = root
            archive.engine.parsers = cleaner.parsers
            with mock.patch('sos.utilities.magic_mod', False), \
                    self.subTest(keep_binary=keep_binary):
                self.assertEqual(archive.engine.classify_file(path).action,
                                 SCAN)


class EnginePackageTests(unittest.TestCase):
    """Of the cleaner, a module of a plug-in package imports only the
    plug-in packages, ``exceptions`` and ``mapfile``: not the engine, the
    archives or ``SoSCleaner``. That alone does not keep what is found
    and replaced from depending on how a run is carried out: the tests
    that a worker that gives a value stops the run, and that every parser
    cleans a report alike with and without pass two's memo of lines, hold
    the parsers to that."""

    ALLOWED = ('codecs', 'mappings', 'parsers', 'finders', 'preppers',
               'exceptions', 'mapfile')

    def _outside(self, source):
        """What ``source`` imports of the cleaner that it may not; sos
        imports nothing relatively, so any such import is named"""
        allowed = tuple(f"sos.cleaner.{name}" for name in self.ALLOWED)
        found = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom) and node.level:
                found.append(f"{'.' * node.level}{node.module or ''}")
                continue
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported = [f"{node.module}.{alias.name}"
                            for alias in node.names]
            else:
                continue
            found.extend(
                what for what in imported
                if (what == 'sos.cleaner' or
                    what.startswith('sos.cleaner.')) and
                not any(what == name or what.startswith(f"{name}.")
                        for name in allowed))
        return found

    def test_no_plugin_package_imports_the_rest_of_the_cleaner(self):
        risc_architecture = ('from sos.cleaner import SoSCleaner\n'
                             'import sos.cleaner.archives.sos\n'
                             'from sos.cleaner.engine.scan import ScanResult\n'
                             'from sos.cleaner.mappings import SoSMap\n'
                             'from sos.cleaner.mapfile import FORMAT\n'
                             'from sos.utilities import file_is_binary\n'
                             'from ..engine.scan import ScanResult\n'
                             'from .. import SoSCleaner\n')
        self.assertEqual(
            self._outside(risc_architecture),
            ['sos.cleaner.SoSCleaner', 'sos.cleaner.archives.sos',
             'sos.cleaner.engine.scan.ScanResult', '..engine.scan', '..'])
        cleaner_dir = os.path.dirname(sys.modules['sos.cleaner'].__file__)
        found = []
        for package in ('codecs', 'mappings', 'parsers', 'finders',
                        'preppers'):
            directory = join(cleaner_dir, package)
            for name in sorted(os.listdir(directory)):
                if name.endswith('.py'):
                    found.extend(
                        (f"{package}/{name}", what) for what in
                        self._outside(_content(join(directory, name))))
        self.assertEqual(found, [])


def _audit_log(lines):
    """An audit log whose records hold host names in their hex fields"""
    return ''.join(
        f"type=USER_CMD msg=audit(1700000000.{i:03d}:{i}): "
        f"cmd={f'ping host{i % 5}.example.com'.encode().hex().upper()} "
        f"addr=10.1.{i % 9}.{i % 199 + 1}\n" for i in range(lines)).encode()


class SplitFileTests(_ArchiveFixture, unittest.TestCase):
    """A large text file is cut in parts at the ends of its lines, which
    the workers of either pass take side by side: what is written, the
    maps and the counts are what cleaning it whole gives."""

    LINES = 600

    def _tree(self, odd_line=None):
        workdir, root = self._fixture({
            'etc/hosts': '10.9.9.9 crash-override.example.com\n',
            'etc/motd': 'welcome\n'})
        for name, content in (
                ('var/log/messages', _big_log(self.LINES, odd_line)),
                ('var/log/remote/zero-cool.example.com', _big_log(300)),
                ('var/log/audit/audit.log', _audit_log(400))):
            os.makedirs(os.path.dirname(join(root, name)), exist_ok=True)
            with open(join(root, name), 'wb') as f:
                f.write(content)
        return workdir, root

    def _clean(self, workdir, root, limit=None):
        """Clean a copy of ``root`` with four jobs, its files larger than
        ``limit`` cut in parts, or none; return the cleaner, the copy, and
        each pass's work."""
        label = f"cut-{limit}"
        copy = join(workdir, label, os.path.basename(root))
        shutil.copytree(root, copy, symlinks=True)
        cleaner = self._cleaner(join(workdir, f"run-{label}"), jobs=4,
                                start=True)
        cleaner.generate_parser_item_regexes()
        plans = []
        plan_work = FileEngine.plan_work

        def planned(engine, *args):
            plans.append(plan_work(engine, *args))
            return plans[-1]

        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(FileEngine, 'plan_work', planned))
            if limit is not None:
                stack.enter_context(mock.patch(
                    'sos.cleaner.engine.SPLIT_SIZE', limit))
            archive = DataDirArchive(copy, cleaner.tmpdir, False,
                                     'obfuscate')
            archive.engine.parsers = cleaner.parsers
            cleaner.results.completed_reports = []
            cleaner.clean_archives([archive], 1)
        return cleaner, copy, plans

    @staticmethod
    def _written(cleaner, copy):
        files = {}
        for dirname, _, names in os.walk(copy):
            for name in names:
                with open(join(dirname, name), 'rb') as f:
                    files[os.path.relpath(join(dirname, name), copy)] = \
                        f.read()
        section = cleaner.cleaner_md.add_section.return_value
        counts = [call.args for call in section.add_field.call_args_list
                  if call.args[0] in ('files_obfuscated',
                                      'total_substitutions',
                                      'pass_two_misses')]
        return (files, cleaner.rounds.mapping_dict(), counts,
                cleaner.results.missed, cleaner.results.failed_files)

    @staticmethod
    def _cut(plans):
        """Whether each pass took var/log/messages in parts"""
        return [any(isinstance(work[0], FilePart) and
                    work[0].path.endswith('var/log/messages')
                    for work in plan) for plan in plans]

    def test_a_file_cleaned_in_parts_is_written_as_it_is_whole(self):
        workdir, root = self._tree()
        whole, whole_copy, plans = self._clean(workdir, root)
        self.assertEqual(self._cut(plans), [False, False])
        cut, cut_copy, plans = self._clean(workdir, root, limit=2048)
        self.assertEqual(self._cut(plans), [True, True])
        written = self._written(cut, cut_copy)
        self.assertEqual(written, self._written(whole, whole_copy))
        files = written[0]
        self.assertTrue(any(isinstance(work[0], FilePart) and
                            work[0].path.endswith('zero-cool.example.com')
                            for work in plans[1]))
        self.assertEqual(
            len([name for name in files if 'var/log/remote/' in name]), 1)
        self.assertFalse([name for name in files if 'example.com' in name])
        self.assertNotIn(b'example.com', files['var/log/messages'])
        self.assertNotIn(b'52:54:00', files['var/log/messages'])
        self.assertIn(b'\xff\xfe raw', files['var/log/messages'])
        # example.com, in the hex of the records
        self.assertNotIn(b'6578616D706C652E636F6D',
                         files['var/log/audit/audit.log'])
        self.assertFalse([name for name in files
                          if '.sos-clean-' in name])

    def test_a_file_a_part_fails_on_is_removed_as_a_whole_one_is(self):
        workdir, root = self._tree(odd_line=self.LINES // 2 + 1)
        obfuscate_line = FileEngine.obfuscate_line

        def failing(engine, line, parsers=None):
            if 'davinci' in line:
                # as an error's message may hold the line
                raise RuntimeError(f"garbage in {line!r}")
            return obfuscate_line(engine, line, parsers)

        runs = []
        with mock.patch.object(FileEngine, 'obfuscate_line', failing), \
                self.assertLogs('sos', level='INFO') as logs:
            for limit in (None, 2048):
                cleaner, copy, plans = self._clean(workdir, root, limit)
                runs.append(self._written(cleaner, copy))
        self.assertEqual(self._cut(plans), [True, True])
        # the log names the error, not the line its message holds
        removed = [line for line in logs.output
                   if "Removing 'var/log/messages'" in line]
        self.assertTrue(removed, logs.output)
        for line in removed:
            self.assertIn('RuntimeError at sos/', line)
        self.assertFalse([line for line in logs.output if 'davinci' in line])
        self.assertEqual(runs[1], runs[0])
        files, _, _, _, failed = runs[1]
        self.assertEqual(failed, ['var/log/messages'])
        self.assertNotIn('var/log/messages', files)
        self.assertIn('var/log/audit/audit.log', files)
        self.assertFalse([name for name in files
                          if '.sos-clean-' in name])

    def test_a_file_pass_one_fails_on_in_a_part_is_removed(self):
        workdir, root = self._tree(odd_line=self.LINES // 2 + 1)
        scan_lines = FileEngine._scan_lines

        def failing(engine, lines, parsers, rel_name, result):
            lines = list(lines)
            if any('davinci' in line for line in lines):
                raise RuntimeError('garbage')
            return scan_lines(engine, lines, parsers, rel_name, result)

        runs = []
        with mock.patch.object(FileEngine, '_scan_lines', failing):
            for limit in (None, 2048):
                cleaner, copy, plans = self._clean(workdir, root, limit)
                runs.append(self._written(cleaner, copy))
        self.assertEqual(self._cut(plans), [True, False])
        self.assertEqual(runs[1], runs[0])
        self.assertEqual(runs[1][4], ['var/log/messages'])
        self.assertNotIn('var/log/messages', runs[1][0])

    def _parts(self, workdir, root):
        engine = DataDirArchive(root, workdir, False, 'obfuscate').engine
        engine.archive.extract()
        cleaner = self._cleaner(join(workdir, 'run'), jobs=2, start=True)
        engine.parsers = cleaner.parsers
        return engine, engine.cut(join(root, 'var/log/messages'), 2)

    @staticmethod
    def _copies(root):
        return [name for _, _, names in os.walk(root) for name in names
                if name.startswith(TEMP_PREFIX)]

    def test_a_part_stopped_part_way_leaves_no_copy(self):
        workdir, root = self._tree()
        engine, parts = self._parts(workdir, root)
        with mock.patch.object(FileEngine, '_clean_lines',
                               side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.obfuscate_part(parts[0])
        self.assertEqual(self._copies(root), [])

    def test_a_worker_that_stops_removes_the_parts_it_wrote(self):
        for stop, stops in ((KeyboardInterrupt(), None),
                            (CleanerFatalError('disk full'), SystemExit)):
            with self.subTest(stop=type(stop).__name__):
                workdir, root = self._tree()
                engine, parts = self._parts(workdir, root)
                self.addCleanup(
                    lambda parsers=engine.parsers: [
                        _thaw(p.mapping) for p in parsers])
                pool = mock.Mock(archive=engine.archive, task='obfuscate',
                                 root=None)
                # the first part is written, then the worker is stopped
                pool.next_file.side_effect = [(parts[0], 1), stop]
                with contextlib.ExitStack() as stack:
                    if stops:
                        stack.enter_context(self.assertRaises(stops))
                    archive_worker(pool)
                pool.send.assert_not_called()
                self.assertEqual(self._copies(root), [])

    def test_a_log_of_tens_of_mib_is_cut_and_no_part_is_too_small(self):
        mib = 1024 * 1024
        self.assertLess(SPLIT_SIZE, 20 * mib)
        self.assertEqual(part_count(20 * mib, 4, SPLIT_SIZE), 2)
        small = []
        for jobs in range(1, 17):
            for size in range(SPLIT_SIZE + 1, 300 * mib, mib // 4):
                if size // part_count(size, jobs, SPLIT_SIZE) < PART_SIZE:
                    small.append((size, jobs))
        self.assertEqual(small, [])

    def test_a_log_of_tens_of_mib_is_cut_however_large_the_report(self):
        # a log naming hosts on each line costs a worker more than as many
        # bytes of the rest, so its size alone decides
        workdir, root = self._tree()
        engine = DataDirArchive(root, workdir, False, 'obfuscate').engine
        engine.archive.extract()
        mib = 1024 * 1024
        log = join(root, 'var/log/messages')
        for jobs, cuts in ((1, []), (4, [mock.call(log, 3, None)])):
            with self.subTest(jobs=jobs), \
                    mock.patch.object(engine, 'cut', return_value=None) as cut:
                like_the_rest = [(f"sys/{num}", 10 * mib)
                                 for num in range(40)]
                engine.plan_work([(log, 25 * mib)] + like_the_rest, jobs)
                self.assertEqual(cut.call_args_list, cuts)

    def test_a_manifest_is_never_cut(self):
        # pass one reads from it the plugins that ran, whose words are kept
        workdir, root = self._tree()
        engine = DataDirArchive(root, workdir, False, 'obfuscate').engine
        engine.archive.extract()
        mib = 1024 * 1024
        log = join(root, 'var/log/messages')
        manifest = join(root, 'sos_reports/manifest.json')
        with mock.patch.object(engine, 'cut', return_value=None) as cut:
            engine.plan_work([(log, 25 * mib), (manifest, 25 * mib)], 4)
        self.assertEqual(cut.call_args_list, [mock.call(log, 3, None)])

    def test_a_file_is_cut_at_the_ends_of_its_lines(self):
        workdir, root = self._tree()
        engine = DataDirArchive(root, workdir, False, 'obfuscate').engine
        engine.archive.extract()
        engine.parsers = self._cleaner(join(workdir, 'run')).parsers
        path = join(root, 'var/log/messages')
        with open(path, 'rb') as f:
            data = f.read()
        parts = engine.cut(path, 3)
        self.assertEqual([part.index for part in parts], [0, 1, 2])
        self.assertEqual((parts[0].start, parts[-1].end), (0, len(data)))
        for before, after in zip(parts, parts[1:]):
            self.assertEqual(before.end, after.start)
            self.assertEqual(data[after.start - 1:after.start], b'\n')
        self.assertEqual({part.count for part in parts}, {3})
        # as many as it has ends of lines
        for name, content in (('few', b'a\nb'), ('none', b'abc' * 100),
                              ('utf16', codecs.BOM_UTF16_LE +
                               'a\nb\nc\n'.encode('utf-16-le'))):
            with open(join(root, name), 'wb') as f:
                f.write(content)
        self.assertEqual(len(engine.cut(join(root, 'few'), 5)), 2)
        self.assertIsNone(engine.cut(join(root, 'none'), 2))
        self.assertIsNone(engine.cut(join(root, 'utf16'), 2))
        # only a file every parser that cleans it cleans in full
        for action in (FileAction(SCAN, ('ip_map',), ('hostname_map',)),
                       FileAction(CERTIFICATE, ('ip_map',)),
                       FileAction(KEEP, ())):
            with self.subTest(action=action):
                self.assertIsNone(engine.cut(path, 3, action))

    def test_the_items_of_parts_are_put_at_the_lines_of_their_file(self):
        parts = [FilePart('f', 'f', index, 2, 0, 0,
                          FileAction(SCAN, ('ip_map',)))
                 for index in range(2)]
        first = ScanResult()
        first.add('ip_map', '10.0.0.1', ('f', 3, 0))
        second = ScanResult()
        second.add('ip_map', '10.0.0.2', ('f', 1, 5))
        second.add('ip_map', '10.0.0.1', ('f', 2, 0))
        workers = [ScanResult(), ScanResult()]
        workers[0].add_part(parts[1], 'f', 4, second)
        workers[1].add_part(parts[0], 'f', 10, first)
        result = ScanResult()
        for worker in workers:
            result.merge(worker)
        result.join_parts()
        self.assertEqual(result.items['ip_map'],
                         {'10.0.0.1': ('f', 3, 0), '10.0.0.2': ('f', 11, 5)})
        self.assertEqual(result.parts, {})
        # a part pass one failed on, or one missing, fails the file
        failed = ScanResult()
        failed.add_part(parts[0], 'f', 10, first)
        failed.add_part(parts[1], 'f', None, None)
        missing = ScanResult()
        missing.add_part(parts[1], 'f', 4, second)
        for result in (failed, missing):
            result.join_parts()
            self.assertEqual(result.files['f'].action, FAILED)
            self.assertNotIn('ip_map', result.items)

    def test_noted_items_keep_their_least_position_and_every_name(self):
        first, second = ScanResult(), ScanResult()
        first.note('ip_map', '81.169.9.12', ('f', 3, 0), 'jumpbox')
        second.note('ip_map', '81.169.9.12', ('e', 1, 4), 'libfoo.so')
        second.note('ip_map', '81.169.9.12', ('g', 1, 0), 'jumpbox')
        for workers in ((first, second), (second, first)):
            with self.subTest(first=workers[0] is first):
                result = ScanResult()
                for worker in workers:
                    result.merge(worker)
                self.assertEqual(result.noted, {'ip_map': {'81.169.9.12': [
                    ('e', 1, 4), {'jumpbox', 'libfoo.so'}]}})
                # apart from the items, which the round's steps take
                self.assertEqual(result.items, {})
        node = ScanResult()
        node.merge(first, source=2)
        self.assertEqual(node.noted['ip_map']['81.169.9.12'][0],
                         (2, 'f', 3, 0))
        # in a file cut in parts, at the line of the file
        parts = [FilePart('f', 'f', index, 2, 0, 0,
                          FileAction(SCAN, ('ip_map',)))
                 for index in range(2)]
        cut = ScanResult()
        cut.add_part(parts[1], 'f', 4, second)
        cut.add_part(parts[0], 'f', 10, ScanResult())
        cut.join_parts()
        self.assertEqual(cut.noted['ip_map']['81.169.9.12'][0],
                         ('e', 11, 4))
