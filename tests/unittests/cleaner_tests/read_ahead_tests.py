# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import io
import json
import logging
import os
import signal
import tarfile
import time
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.mapfile import MapFile
from sos.cleaner.archives import MANIFEST
from sos.cleaner.engine import FileEngine
from sos.cleaner.engine.harvest import NodeHarvest, PrepPaths, harvest_node
from sos.cleaner.mappings.ip_map import SoSIPMap
from sos.cleaner.mappings.mac_map import SoSMacMap
from sos.cleaner.preppers.hostname import HostnamePrepper
from sos.cleaner.preppers.usernames import UsernamePrepper
from sos.cleaner.archives.sos import SoSReportArchive
from sos.cleaner.engine.prep import Prepping, prep_material
from sos.cleaner.engine.rounds import AllocationRounds
from sos.cleaner.engine.workers import Children
from sos.options import SoSOptions
from tests.unittests.cleaner_tests.cleaner_utils import (_in_place_cleaner,
                                                         _pack, _workdir,
                                                         _write_tree)


class HarvestNodeTests(unittest.TestCase):
    """The read ahead keeps of a node what the preppers read: of an audit
    log only the records they take items from, and for a link they read
    its target's content, or nothing where extraction would give them
    nothing."""

    LOGIN = ('type=USER_LOGIN msg=audit(1): pid=1 uid=0 auid=1000 '
             'msg=\'op=login acct="cereal" res=success\' '
             'UID="root" AUID="cereal"')
    SSHD = ('type=USER_AUTH msg=audit(2): pid=2 uid=0 auid=4294967295 '
            'msg=\'op=PAM:authentication acct="root" exe="/usr/sbin/sshd" '
            'hostname=plague.example.com addr=10.0.0.9 terminal=ssh '
            'res=failed\'')
    BPF = 'type=BPF msg=audit(3): prog-id=7 op=LOAD'

    def _harvest(self, wanted, files, links=()):
        workdir = _workdir(self)
        root = join(workdir, 'sosreport-gibson')
        _write_tree(root, files)
        for target, path in links:
            os.makedirs(os.path.dirname(join(root, path)), exist_ok=True)
            os.symlink(target, join(root, path))
        tarball = join(workdir, 'sosreport-gibson.tar.xz')
        with tarfile.open(tarball, 'w:xz') as tar:
            tar.add(root, arcname='sosreport-gibson')
        archive = SoSReportArchive(tarball, workdir, False, 'keep')
        return harvest_node(archive, wanted)

    def test_every_prepper_lists_the_files_it_reads(self):
        cleaner, _ = _in_place_cleaner(self, _workdir(self))
        wanted = PrepPaths()
        for prepper in Prepping(cleaner.context).preppers():
            with self.subTest(prepper=prepper.name):
                prep_material(cleaner.parsers, wanted, prepper)
        self.assertIn('sos_commands/samba/wbinfo_--domain_._--domain-users',
                      wanted.paths)

    def test_an_audit_log_keeps_the_records_items_are_taken_from(self):
        logs = {'var/log/audit/audit.log':
                f"{self.BPF}\n{self.LOGIN}\n{self.BPF}\n{self.SSHD}\n",
                'var/log/audit/audit.log.1': f"{self.BPF}\n",
                'var/log/audit/audit.log.old': f"{self.LOGIN}\n"}
        wanted = PrepPaths()
        self.assertEqual(self._harvest(wanted, logs).prep_files, {})
        wanted.audit = [HostnamePrepper(SoSOptions(domains=[])),
                        UsernamePrepper(SoSOptions(usernames=[]))]
        found = self._harvest(wanted, logs).prep_files
        self.assertEqual(found['var/log/audit/audit.log'],
                         f"{self.LOGIN}\n{self.SSHD}\n")
        # a log with none is not taken for an empty one, which would end
        # the logs prepping reads
        self.assertEqual(found['var/log/audit/audit.log.1'], '\n')
        self.assertNotIn('var/log/audit/audit.log.old', found)

    def test_a_link_read_gives_its_target_or_nothing(self):
        wanted = PrepPaths()
        wanted.paths.add('etc/resolv.conf')
        wanted.patterns.add('etc/krb5.conf.d/*')
        found = self._harvest(wanted, {
            'run/systemd/resolve/stub-resolv.conf': 'search example.com\n',
            'etc/krb5.conf.d/plague': '[realms]\n',
        }, links=(
            ('../run/resolv.conf', 'etc/resolv.conf'),
            ('systemd/resolve/stub-resolv.conf', 'run/resolv.conf'),
            ('../../../usr/share/crypto-policies/back-ends/krb5.config',
             'etc/krb5.conf.d/crypto-policies'),
            ('/etc/krb5.conf.d/plague', 'etc/krb5.conf.d/absolute'),
            ('loop', 'etc/krb5.conf.d/loop'),
        )).prep_files
        # through a link to a link
        self.assertEqual(found['etc/resolv.conf'], 'search example.com\n')
        self.assertEqual(found['etc/krb5.conf.d/plague'], '[realms]\n')
        # extraction leaves out a link out of the node, or an absolute
        # one, and a loop leads nowhere: there is nothing to read
        for name in ('crypto-policies', 'absolute', 'loop'):
            self.assertEqual(found[f"etc/krb5.conf.d/{name}"], '', name)

    def test_names_are_read_as_extraction_reads_them(self):
        workdir = _workdir(self)
        tarball = join(workdir, 'sosreport-gibson.tar.xz')
        with tarfile.open(tarball, 'w:xz') as tar:
            for name, content in (
                    ('/sosreport-gibson/etc/hosts', '10.0.0.1 plague\n'),
                    ('sosreport-gibson//etc/motd', 'hi\n'),
                    ('/sosreport-gibson/var/lib/x', 'not read\n'),
                    ('outside/etc/motd', 'elsewhere\n')):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content.encode()))
            for name, target in (
                    ('./sosreport-gibson/etc/resolv.conf', '../var/lib/x'),
                    ('/sosreport-gibson/etc/issue', '../../outside/etc/motd'),
                    ('sosreport-gibson/etc/krb5.conf', 'motd')):
                info = tarfile.TarInfo(name)
                info.type, info.linkname = tarfile.SYMTYPE, target
                tar.addfile(info)
        archive = SoSReportArchive(tarball, workdir, False, 'keep')
        wanted = PrepPaths()
        wanted.paths.update(('etc/hosts', 'etc/motd', 'etc/resolv.conf',
                             'etc/issue', 'etc/krb5.conf'))
        found = harvest_node(archive, wanted)
        self.assertEqual(found.top, 'sosreport-gibson')
        # two top directories: the extraction takes the one the tarball
        # is named for, and leaves out the other
        self.assertEqual(sorted(found.members),
                         ['etc/hosts', 'etc/issue', 'etc/krb5.conf',
                          'etc/motd', 'etc/resolv.conf', 'var/lib/x'])
        self.assertEqual(found.size, len('10.0.0.1 plague\nhi\nnot read\n'))
        # a link out of the node is no file of it, though its target's
        # path below its own top directory is one
        self.assertEqual(found.prep_files, {
            'etc/hosts': '10.0.0.1 plague\n', 'etc/motd': 'hi\n',
            'etc/resolv.conf': 'not read\n', 'etc/issue': '',
            'etc/krb5.conf': 'hi\n'})


class ReadAheadTests(unittest.TestCase):
    """Every node of a sos collect archive is read once before any is
    prepped, and scanned before any is cleaned: a short name that only a
    later node, or the collect archive's own log, writes in full is known
    when the first node is cleaned, and the preppers read a packed node's
    files from what was read."""

    NODES = {
        'acidburn': {
            'var/lib/hosts': '10.0.0.2 acidburn.example.com\n',
            'var/log/messages': 'ping crash-01 ok\nphreak is up\n',
            'etc/sssd/conf.d/ad.conf': '[domain/ad]\nad_server = '
                                       'dc1.corp.example.com\n',
            'usr/lib/os-release': 'NAME="Gibson OS"\nID=gibsonos\n',
            'sos_commands/networking/ip_-d_address':
                'link/ether 52:54:00:13:37:01 brd ff:ff:ff:ff:ff:ff\n',
        },
        'zerocool': {
            'etc/hosts': '10.0.0.3 zerocool.example.com\n',
            # an address that would be the value of the first node's
            'sos_commands/networking/ip_-d_address':
                'link/ether 53:4f:53:00:00:01 brd ff:ff:ff:ff:ff:ff\n',
            'var/log/messages': 'connected to crash-01.example.com\n',
        },
    }
    # symlinks of a node, (target, path), besides its files
    LINKS = {}
    # what each member of a node's tarball is named as, see TarFile.add()
    PACK = None

    def _collect(self, workdir):
        outer = join(workdir, 'sos-collector-gibson')
        _write_tree(outer, {
            'sos_logs/sos.log': 'collected from phreak.example.com\n'})
        for node, files in self.NODES.items():
            root = join(workdir, f"sosreport-{node}")
            _write_tree(root, files)
            if 'usr/lib/os-release' in files:
                # links the preppers read, one to a file they read too
                os.symlink('../usr/lib/os-release',
                           join(root, 'etc/os-release'))
                os.symlink('../var/lib/hosts', join(root, 'etc/hosts'))
            for target, path in self.LINKS.get(node, ()):
                os.symlink(target, join(root, path))
            _pack(root, join(outer, f"sosreport-{node}.tar.xz"),
                  tar_filter=self.PACK)
        return outer

    def _clean(self, **opts):
        workdir = _workdir(self)
        outer = self._collect(workdir)
        cleaner, parsers = _in_place_cleaner(
            self, join(workdir, 'run'), start=False, quiet=True, jobs=2,
            domains=['example.com'], **opts)
        cleaner.set_target_path(outer)
        return cleaner, parsers['hostname_map'].mapping

    @staticmethod
    def _messages(tarballs):
        found = {}
        for tarball in tarballs:
            with tarfile.open(tarball) as tar:
                for member in tar.getmembers():
                    if member.name.endswith('/var/log/messages'):
                        found[os.path.basename(tarball)] = \
                            tar.extractfile(member).read().decode()
        return found

    def test_what_each_prepper_reads_is_listed_with_a_parser_disabled(self):
        cleaner, _ = self._clean(disable_parsers=['username'])
        with self.assertLogs('sos', level='DEBUG') as logs:
            cleaner.execute()
        cleaner.finalize()
        self.assertFalse([line for line in logs.output
                          if 'Could not list' in line], logs.output)

    def test_a_wildcard_in_one_node_makes_a_domain_of_a_name_in_another(self):
        self.NODES = {
            'acidburn': {'var/log/messages': 'domain: apps.ocp.example.com\n'},
            'zerocool': {'var/log/messages':
                         'san: DNS:*.apps.ocp.example.com\n'
                         'route: grafana.apps.ocp.example.com\n'},
        }
        cleaner, names = self._clean()
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        domain = names.known('apps.ocp.example.com')
        self.assertRegex(domain, r'^obfuscateddomain\d+\.com$')
        grafana = names.known('grafana.apps.ocp.example.com')
        self.assertRegex(grafana, rf'^host\d+\.{domain}$')
        self.assertEqual(sorted(self._messages(tarballs).values()),
                         [f"domain: {domain}\n",
                          f"san: DNS:*.{domain}\nroute: {grafana}\n"])

    def test_a_node_whose_names_do_not_start_with_its_top_is_prepped(self):
        def under_dot(info):
            info.name = f"./{info.name}"
            return info

        def absolute(info):
            info.name = f"/{info.name}"
            return info

        def doubled(info):
            top, _, rest = info.name.partition('/')
            info.name = f"{top}//{rest}" if rest else top
            return info

        self.NODES = {node: dict(files)
                      for node, files in ReadAheadTests.NODES.items()}
        # a user only the usernames prepper finds
        self.NODES['zerocool']['sos_commands/login/lastlog_-u_1000-60000'] = (
            'Username         Port     From             Latest\n'
            'razorblade       pts/0    10.0.0.7         Mon\n')
        self.NODES['zerocool']['var/log/secure'] = 'razorblade logged in\n'
        for name, pack in (('./top/', under_dot), ('/top/', absolute),
                           ('top//x', doubled)):
            with self.subTest(packed=name):
                self.PACK = pack
                cleaner, _ = self._clean()
                _, tarballs = cleaner.execute()
                cleaner.finalize()
                self.assertFalse(cleaner.incomplete)
                secure = []
                for tarball in tarballs:
                    with tarfile.open(tarball) as tar:
                        secure.extend(
                            tar.extractfile(member).read().decode()
                            for member in tar.getmembers()
                            if member.name.endswith('/var/log/secure'))
                self.assertEqual(len(secure), 1)
                self.assertRegex(secure[0],
                                 r'^obfuscateduser\d+ logged in\n$')

    def test_a_short_name_a_later_archive_names_is_replaced_everywhere(self):
        cleaner, names = self._clean()
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        crash, phreak = names.known('crash-01'), names.known('phreak')
        self.assertRegex(crash, r'^host\d+$')
        self.assertRegex(phreak, r'^host\d+$')
        messages = self._messages(tarballs)
        self.assertEqual(len(messages), 2)
        self.assertIn(f"ping {crash} ok\n{phreak} is up\n",
                      messages.values())
        self.assertFalse(cleaner.incomplete)
        # and an address it names is no value
        addresses, = (parser.mapping.dataset for parser in cleaner.parsers
                      if parser.map_file_key == 'mac_map')
        self.assertIn('53:4f:53:00:00:01', addresses)
        self.assertFalse(set(addresses) & set(addresses.values()), addresses)

    def test_names_in_a_later_nodes_directories_and_links_are_read(self):
        self.NODES = {node: dict(files)
                      for node, files in ReadAheadTests.NODES.items()}
        self.NODES['acidburn']['var/log/messages'] += \
            'crash-02 crash-03 crash-04 up\n'
        # the second node names them in full only where pass one reads
        # names: a directory, a link's target and a link's own path
        self.NODES['zerocool']['var/lib/crash-02.example.com/state'] = '1\n'
        self.LINKS = {'zerocool': (
            ('../srv/crash-03.example.com', 'etc/peer'),
            ('../var/log/messages', 'etc/crash-04.example.com.log'))}
        cleaner, names = self._clean()
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertFalse(cleaner.incomplete)
        fakes = [names.known(f"crash-0{number}") for number in (2, 3, 4)]
        for fake in fakes:
            self.assertRegex(fake or '', r'^host\d+$')
        self.assertIn(f"{' '.join(fakes)} up\n",
                      ''.join(self._messages(tarballs).values()))

    def test_a_node_the_read_ahead_cannot_read_is_scanned_first(self):

        def unreadable(*_args):
            raise RuntimeError('garbage')

        for no_overlap in (False, True):
            with self.subTest(no_overlap=no_overlap):
                cleaner, names = self._clean(no_overlap=no_overlap)
                with mock.patch('sos.cleaner.engine.harvest.harvest_node',
                                unreadable):
                    _, tarballs = cleaner.execute()
                cleaner.finalize()
                # prepped from its tarball, as before, and scanned with
                # the others before any is cleaned
                crash = names.known('crash-01')
                self.assertRegex(crash or '', r'^host\d+$')
                self.assertIn(f"ping {crash} ok\n",
                              ''.join(self._messages(tarballs).values()))
                self.assertFalse(cleaner.incomplete)

    def test_a_value_is_taken_for_one_only_in_a_node_cleaned_before(self):
        known, macs = SoSIPMap(), SoSMacMap()
        fake = known.get('10.0.0.1')
        fake_mac = macs.get('52:54:00:12:34:56')
        noted = json.dumps({'components': {
            'report': {}, 'cleaner': {'cleaned_by': 'sos clean'}}})
        for cleaned in ('acidburn', 'zerocool'):
            with self.subTest(cleaned=cleaned):
                # the addresses the other node holds are its own, and are
                # the values an earlier run gave others
                self.NODES = {
                    node: {'var/log/messages': f"at {fake} {fake_mac}\n"}
                    for node in ('acidburn', 'zerocool')}
                self.NODES[cleaned][MANIFEST] = noted
                cleaner, _ = self._clean()
                MapFile(cleaner.opts.map_file).write(
                    {'ip_map': known.export_section(),
                     'mac_map': macs.export_section()})
                _, tarballs = cleaner.execute()
                cleaner.finalize()
                maps = {p.map_file_key: p.mapping for p in cleaner.parsers}
                own = maps['ip_map'].dataset.get(fake)
                own_mac = maps['mac_map'].dataset.get(fake_mac)
                self.assertNotIn(own, (None, fake, '10.0.0.1'))
                self.assertNotIn(own_mac, (None, fake_mac,
                                           '52:54:00:12:34:56'))
                self.assertEqual(sorted(self._messages(tarballs).values()),
                                 sorted([f"at {fake} {fake_mac}\n",
                                         f"at {own} {own_mac}\n"]))
                self.assertFalse(cleaner.incomplete)

    def test_a_name_of_a_values_shape_is_one_only_in_a_node_cleaned_before(
            self):
        # the node cleaned before was cleaned with another mapping file:
        # the run's has none of what it holds
        orange_book = ('scsi host0: ahci\n'
                       'peer host4.obfuscateddomain1.net up\n')
        self.NODES = {
            'acidburn': {
                'etc/hosts': '10.0.0.2 host4.obfuscateddomain1.net host4\n',
                'var/log/messages': orange_book,
                MANIFEST: json.dumps({'components': {
                    'report': {}, 'cleaner': {'cleaned_by': 'sos clean'}}}),
            },
            'zerocool': {
                'etc/hosts': '10.0.0.3 zerocool.example.com host0\n',
                'var/log/messages': 'scsi host0: ahci\nzerocool up\n',
            },
        }
        cleaner, names = self._clean()
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertFalse(cleaner.incomplete)
        messages = self._messages(tarballs)
        self.assertEqual(messages.pop('sosreport-acidburn-obfuscated.tar.xz'),
                         orange_book)
        # the other node's host0 is a host's real name, and is given a
        # value no text of the first holds
        zerocool, alias = names.known('zerocool'), names.known('host0')
        self.assertEqual(len({zerocool, alias, 'host0', 'host4'}), 4)
        self.assertRegex(alias or '', r'^host\d+$')
        self.assertEqual(list(messages.values()),
                         [f"scsi {alias}: ahci\n{zerocool} up\n"])
        for held in ('host4', 'host4.obfuscateddomain1.net',
                     'obfuscateddomain1.net'):
            self.assertIsNone(names.known(held))

    def test_a_run_that_ignores_sighup_finishes_through_one(self):
        self.addCleanup(signal.signal, signal.SIGHUP,
                        signal.signal(signal.SIGHUP, signal.SIG_IGN))
        hup = os.getpid

        def hung_up(method):
            def sent(*args, **kwargs):
                os.kill(hup(), signal.SIGHUP)
                return method(*args, **kwargs)
            return sent

        cleaner, names = self._clean()
        # in the parent, and in each worker of pass two
        with mock.patch.object(
                AllocationRounds, 'allocate',
                hung_up(AllocationRounds.allocate)), \
                mock.patch.object(FileEngine, 'obfuscate_arc_file',
                                  hung_up(FileEngine.obfuscate_arc_file)):
            _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertFalse(cleaner.incomplete)
        crash = names.known('crash-01')
        self.assertRegex(crash or '', r'^host\d+$')
        self.assertIn(f"ping {crash} ok\n",
                      ''.join(self._messages(tarballs).values()))

    def test_a_node_cleaned_before_keeps_one_obfuscated_in_its_name(self):
        self.NODES = {node: {'var/log/messages': 'up\n'}
                      for node in ('acidburn', 'zerocool')}
        self.NODES['acidburn'][MANIFEST] = json.dumps({'components': {
            'report': {}, 'cleaner': {'cleaned_by': 'sos clean'}}})
        cleaner, _ = self._clean()
        # as the tarball sos clean wrote for it is named
        outer = cleaner.opts.target
        os.rename(join(outer, 'sosreport-acidburn.tar.xz'),
                  join(outer, 'sosreport-acidburn-obfuscated.tar.xz'))
        _, tarballs = cleaner.execute()
        cleaner.finalize()
        self.assertEqual(sorted(os.path.basename(t) for t in tarballs),
                         ['sosreport-acidburn-obfuscated.tar.xz',
                          'sosreport-zerocool-obfuscated.tar.xz'])
        with tarfile.open(sorted(tarballs)[0]) as tar:
            self.assertEqual({name.split('/')[0] for name in tar.getnames()},
                             {'sosreport-acidburn'})

    def test_a_packed_node_is_prepped_from_what_was_read(self):
        self.NODES = {node: dict(files)
                      for node, files in ReadAheadTests.NODES.items()}
        self.NODES['zerocool']['var/log/audit/audit.log'] = \
            f"{HarvestNodeTests.BPF}\n{HarvestNodeTests.LOGIN}\n"
        # a drop-in that leads out of the node
        self.LINKS = {'acidburn': (('../../../../usr/share/sssd/ad.conf',
                                    'etc/sssd/conf.d/shared.conf'),)}
        cleaner, names = self._clean()
        preload = Prepping.preload
        tars = []

        def preload_untarred(prep, archives, collect=None):
            for archive in archives:
                self.assertIsNotNone(archive.prep_files)
                archive.tarobj = mock.Mock()
                tars.append(archive.tarobj)
            preload(prep, archives, collect)

        with mock.patch.object(Prepping, 'preload', preload_untarred):
            cleaner.execute()
        cleaner.finalize()
        self.assertEqual(len(tars), 2)
        # nothing read from it, and closed once extracted
        for tar in tars:
            self.assertEqual(tar.mock_calls, [mock.call.close()])
        # a drop-in found by its pattern, and files read through links
        self.assertIsNotNone(names.known('dc1.corp.example.com'))
        users = {p.map_file_key: p.mapping
                 for p in cleaner.parsers}['username_map']
        self.assertIn('gibsonos', users.kept_names)
        self.assertIn('cereal', users.dataset)
        self.assertRegex(names.known('acidburn.example.com'),
                         r'^host\d+\.obfuscateddomain0\.com$')
        for archive in cleaner.report_paths:
            self.assertIsNone(archive.prep_files)
            self.assertIsNone(archive.members_read)


def _reading(archive, wanted):  # pylint: disable=unused-argument
    """In place of ``harvest_node()`` for ReadAheadChildrenTests: a node
    read as its name says"""
    log = logging.getLogger('sos')
    if archive.archive_name == 'plague':
        os._exit(0)
    if archive.archive_name == 'phreak':
        end = time.monotonic() + 4
        while time.monotonic() < end:
            log.warning('still reading')
            time.sleep(0.2)
    else:
        for _ in range(200):
            log.warning('a member skipped')
    return archive.archive_name


class ReadAheadChildrenTests(unittest.TestCase):
    """A node whose reader is gone without a word is given up while
    others still talk, and one that said a lot before it ended is not."""

    def _harvest(self, names, slow=0):
        gave_up = {}
        context = mock.Mock()
        context.options.jobs = len(names)
        context.children = Children()
        self.addCleanup(context.children.stop)
        if slow:
            context.soslog.log.side_effect = lambda *_: time.sleep(slow)
        context.log_info.side_effect = \
            lambda msg: gave_up.setdefault(msg.split()[0], time.monotonic())
        archives = [mock.Mock(is_extracted=False, is_tarfile=True,
                              archive_name=name) for name in names]
        with mock.patch('sos.cleaner.engine.harvest.harvest_node',
                        _reading):
            start = time.monotonic()
            found = NodeHarvest(context, archives, None).run()
        return found, {name: when - start for name, when in gave_up.items()}

    def test_a_reader_gone_without_a_word_is_given_up_while_one_talks(self):
        found, gave_up = self._harvest(['phreak', 'plague'])
        self.assertEqual(found, {0: 'phreak'})
        self.assertEqual(list(gave_up), ['plague'])
        # two looks a tick apart, not once phreak stops talking
        self.assertLess(gave_up['plague'], 2.5)

    def test_a_reader_that_said_a_lot_before_it_ended_is_heard_out(self):
        found, gave_up = self._harvest(['cereal', 'phreak'], slow=0.01)
        self.assertEqual(found, {0: 'cereal', 1: 'phreak'})
        self.assertEqual(gave_up, {})
