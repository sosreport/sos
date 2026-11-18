# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import io
import os
import shutil
import tarfile
import tempfile
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.archives.members import FIRST_USER_ID, MemberLedger
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.mappings.keyword_map import SoSKeywordMap
from sos.cleaner.mappings.username_map import SoSUsernameMap
from sos.cleaner.preppers.hostname import HostnamePrepper
from sos.cleaner.preppers.usernames import UsernamePrepper
from sos.cleaner.archives.sos import SoSReportArchive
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
        self.assertEqual(
            parser.parse_line('time on gibson, time.ellingson.com')[0],
            'time on host1, host0.obfuscateddomain0.com')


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

    def test_short_name_from_the_mapping_file_is_replaced_when_given(self):
        # the pair is loaded before the cleaner tells the map what the
        # user named; the name still gets its regex
        section = {'version': 1, 'entries': {'joe': 'obfuscateduser4'}}
        parser = SoSUsernameParser(config={'username_map': section})
        parser.mapping.given_items = frozenset(['joe'])
        parser.generate_item_regexes()
        self.assertEqual(parser.parse_line('user joe')[0],
                         'user obfuscateduser4')
        again = SoSUsernameParser(config={'username_map': section})
        again.generate_item_regexes()
        self.assertEqual(again.parse_line('user joe')[0], 'user joe')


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
