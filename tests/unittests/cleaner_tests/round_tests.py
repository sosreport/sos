# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from ipaddress import ip_address, ip_network
from os.path import join

from sos.cleaner.engine.scan import ScanResult, allocation_order
from tests.unittests.cleaner_tests.cleaner_utils import _ArchiveFixture


class AllocationRoundTests(_ArchiveFixture, unittest.TestCase):
    """The allocation round gives values in an order fixed by where items
    are first seen, so they do not depend on the order workers meet them."""

    def _round(self, found, known=()):
        """Allocate ``found``, ``{map key: [item, ...]}`` in order of first
        position, in a fresh cleaner; return the proposal and its maps."""
        result = ScanResult()
        for key, items in found.items():
            for num, item in enumerate(items):
                result.add(key, item, (f"file{num:03}", 1, 0))
        cleaner = self._cleaner(tempfile.mkdtemp(), known=known, start=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(cleaner.tmpdir))
        proposal = cleaner.allocate_round(result)
        return proposal, {p.map_file_key: p.mapping for p in cleaner.parsers}

    def test_order_puts_networks_first_and_names_before_longer_names(self):
        result = ScanResult()
        for num, (key, item) in enumerate((
                ('mac_map', '52:54:00:12:34:56'),
                ('hostname_map', 'db-gibson.example.com'),
                ('ip_map', '10.20.30.5'),
                ('ipv6_map', 'fd12:3456:789a::5'),
                ('hostname_map', 'gibson.example.com'),
                ('hostname_map', 'ellingson.com'),
                ('ipv6_map', 'fd12:3456:789a::/48'),
                ('ip_map', '10.20.30.0/24'))):
            result.add(key, item, ('file', num, 0))
        self.assertEqual([item for _, item in allocation_order(result)], [
            '10.20.30.0/24', 'fd12:3456:789a::/48', '10.20.30.5',
            'fd12:3456:789a::5', 'ellingson.com', 'gibson.example.com',
            'db-gibson.example.com', '52:54:00:12:34:56'])

    def test_address_falls_in_its_network_in_either_order(self):
        for key, network, address in (
                ('ip_map', '10.20.30.0/24', '10.20.30.5'),
                ('ipv6_map', 'fd12:3456:789a::/48', 'fd12:3456:789a::5')):
            for items in ([network, address], [address, network]):
                with self.subTest(items=items):
                    proposal, maps = self._round({key: items})
                    dataset = maps[key].dataset
                    self.assertIn(ip_address(dataset[address]),
                                  ip_network(dataset[network]))
                    self.assertEqual(set(proposal.summary[key]),
                                     {network, address})

    def test_hostnames_give_one_map_in_any_order(self):
        names = ['www.gibson.example.com', 'db-gibson.example.com',
                 'GIBSON.EXAMPLE.COM', 'gibson.example.com']
        sections = []
        for items in (names, names[::-1]):
            proposal, _ = self._round({'hostname_map': items})
            sections.append(proposal.sections['hostname_map'])
        self.assertEqual(sections[0], sections[1])
        entries = sections[0]['entries']
        # the shorter name is allocated first and stays a host, and a
        # longer name that contains it has a value of its own
        self.assertRegex(entries['gibson.example.com'], r'^host\d+\.')
        self.assertRegex(entries['db-gibson.example.com'], r'^host\d+\.')
        self.assertNotEqual(entries['db-gibson.example.com'],
                            entries['gibson.example.com'])
        self.assertNotIn('gibson', entries['www.gibson.example.com'])

    def test_usernames_number_the_same_in_every_process(self):
        workdir, root = self._fixture({'etc/cron.allow': '\n'.join(
            ('dade', 'kate', 'emmanuel', 'ramon', 'paul', 'joey',
             'eugene')) + '\n'})
        script = """
import json, os, sys
from unittest import mock
from sos.cleaner import SoSCleaner
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.preppers.usernames import UsernamePrepper
from sos.options import SoSOptions
workdir = sys.argv[2]
options = SoSOptions(arg_defaults=SoSCleaner.arg_defaults)
options.map_file = os.path.join(workdir, 'mapping')
policy = mock.Mock()
policy.get_preferred_hash_name.return_value = 'sha256'
cleaner = SoSCleaner(in_place=True, hook_commons={
    'options': options, 'tmpdir': workdir, 'sys_tmp': workdir,
    'policy': policy, 'manifest': mock.MagicMock()})
archive = DataDirArchive(sys.argv[1], workdir, False, 'obfuscate')
cleaner._prepare_archive_with_prepper(
    archive, UsernamePrepper(options=cleaner.opts))
mapping = [p.mapping for p in cleaner.parsers
           if p.map_file_key == 'username_map'][0]
print(json.dumps(mapping.dataset, sort_keys=True))
"""
        outputs = set()
        for seed in ('1', '2', '3'):
            run = join(workdir, f"seed{seed}")
            os.makedirs(run)
            env = dict(os.environ, PYTHONHASHSEED=seed,
                       PYTHONPATH=os.pathsep.join(sys.path))
            proc = subprocess.run(
                [sys.executable, '-c', script, root, run], env=env,
                capture_output=True, text=True, check=True)
            outputs.add(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(len(outputs), 1)
        self.assertEqual(len(json.loads(outputs.pop())), 7)
