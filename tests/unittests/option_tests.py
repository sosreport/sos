# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
import tempfile
import unittest

from sos.options import SoSOptions
from sos.report.plugins import Plugin, PluginOpt
from sos.policies.distros import LinuxPolicy
from sos.policies.init_systems import InitSystem


class MockOptions:
    all_logs = False
    dry_run = False
    log_size = 25
    allow_system_changes = False
    skip_commands = []
    skip_files = []


class MockPlugin(Plugin):

    option_list = [
        PluginOpt('baz', default=False),
        PluginOpt('empty', default=None),
        PluginOpt('test_option', default='foobar')
    ]

    def __init__(self, commons):
        super().__init__(commons=commons)


class GlobalOptionTest(unittest.TestCase):

    def setUp(self):
        self.commons = {
            'sysroot': '/',
            'policy': LinuxPolicy(init=InitSystem()),
            'cmdlineopts': MockOptions(),
            'devices': {}
        }
        self.plugin = MockPlugin(self.commons)

    def test_simple_lookup(self):
        self.assertEqual(self.plugin.get_option('test_option'), 'foobar')

    def test_cascade(self):
        self.assertEqual(self.plugin.get_option(('baz')), False)


class ConfigFileOptionTest(unittest.TestCase):

    def test_since_keeps_spaces(self):
        opts = SoSOptions(arg_defaults={'since': None, 'case_id': ''})
        with tempfile.NamedTemporaryFile('w', suffix='.conf') as conf:
            conf.write('[report]\nsince = 1 day ago\ncase-id = 12 34\n')
            conf.flush()
            opts.update_from_conf(conf.name, 'report')
        self.assertEqual(opts.since, '1 day ago')
        self.assertEqual(opts.case_id, '1234')


if __name__ == "__main__":
    unittest.main()

# vim: set et ts=4 sw=4 :
