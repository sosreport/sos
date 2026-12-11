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
from datetime import datetime

from sos.collector import SoSCollector
from sos.collector.sosnode import SosNode, RELATIVE_SINCE_VERSION
from sos.options import SoSOptions
from sos.policies.distros import LinuxPolicy
from sos.policies.init_systems import InitSystem


class SinceForNodeTest(unittest.TestCase):
    """A relative --since value goes as given to nodes that resolve it
    themselves, and as the collect host's cutoff to older nodes
    """

    def make_node(self, version, since):
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir)
        opts = SoSOptions(arg_defaults=SoSCollector.arg_defaults, since=since)
        opts.sudo_pw = ''
        commons = {
            'cmdlineopts': opts,
            'need_sudo': False,
            'tmpdir': tmpdir,
            'hostlen': len('localhost'),
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'since_cutoff': datetime(2026, 12, 8),
            'sos_options': {},
            'sos_cmd': 'sosreport --batch',
        }
        node = SosNode('localhost', commons, load_facts=False)
        # set by _load_sos_info() from the node's installed sos package
        node.sos_info['version'] = version
        return node

    def test_newer_node_resolves_relative_value(self):
        for version in (RELATIVE_SINCE_VERSION, '4.14.1'):
            for since in ('yesterday', '-1d12h', '2 hours ago'):
                node = self.make_node(version, since)
                self.assertEqual(node._get_since_value(), since)

    def test_older_node_gets_collect_host_cutoff(self):
        for since in ('yesterday', '-1d12h', '2 hours ago'):
            with self.subTest(since=since):
                joey = self.make_node('4.12.1', since)
                with self.assertLogs('sos_ui') as logs:
                    self.assertEqual(joey._get_since_value(),
                                     '20261208000000')
                self.assertEqual(len(logs.output), 1)
                self.assertIn(f"sos 4.12.1 is older than "
                              f"{RELATIVE_SINCE_VERSION}, sending the collect "
                              "host's cutoff 2026-12-08 00:00:00 instead of "
                              f"--since '{since}'", logs.output[0])

    def test_absolute_value_is_passed_through(self):
        for version in ('3.9', '4.12.1', RELATIVE_SINCE_VERSION):
            node = self.make_node(version, '20261201')
            self.assertEqual(node._get_since_value(), '20261201')


if __name__ == "__main__":
    unittest.main()

# vim: set et ts=4 sw=4 :
