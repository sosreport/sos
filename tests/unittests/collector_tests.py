# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import logging
import unittest
from unittest import mock

from sos.cleaner.exceptions import EXIT_FAILED, EXIT_INCOMPLETE
from sos.collector.sosnode import SosNode

OUTPUT = (
    "Your sos report has been generated and saved in:\n"
    "\t/var/tmp/sosreport-cereal-2026-11-15-abcdefg-obfuscated.tar.xz\n"
    "\n"
    " Size\t12.34MiB\n"
    " Owner\troot\n"
    " sha256\t" + "a" * 64 + "\n"
)


class NodeExitStatusTests(unittest.TestCase):

    def _node(self, status):
        node = object.__new__(SosNode)
        node.opts = mock.Mock(node_config_file=None,
                              inherit_config_file=False, timeout=300)
        node.sos_cmd = 'sos report --batch'
        node.sos_env_vars = {}
        node.local = False
        node.incomplete = False
        node.hostname = 'cereal'
        node.address = 'cereal.example.com'
        node.hostlen = 6
        node.soslog = logging.getLogger('sos')
        node.ui_log = logging.getLogger('sos_ui')
        node.manifest = mock.Mock()
        node.run_command = mock.Mock(return_value={'status': status,
                                                   'output': OUTPUT})
        return node

    def test_incomplete_report_is_collected_with_a_warning(self):
        node = self._node(EXIT_INCOMPLETE)
        with self.assertLogs('sos_ui', level='WARNING') as logs:
            path = node.execute_sos_command()
        self.assertTrue(path.endswith('-obfuscated.tar.xz'))
        self.assertTrue(node.incomplete)
        self.assertIn('cereal', logs.output[0])
        self.assertIn('status 3', logs.output[0])
        node.manifest.add_field.assert_any_call('checksum', 'a' * 64)

    def test_complete_report_is_not_incomplete(self):
        node = self._node(0)
        self.assertTrue(node.execute_sos_command())
        self.assertFalse(node.incomplete)

    def test_failed_obfuscation_is_still_a_failure(self):
        node = self._node(EXIT_FAILED)
        node.ui_msg = mock.Mock()
        with self.assertRaises(Exception):
            node.execute_sos_command()
        self.assertFalse(node.incomplete)

# vim: set et ts=4 sw=4 :
