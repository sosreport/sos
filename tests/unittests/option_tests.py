# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
import unittest

from argparse import SUPPRESS

from sos import SoS
from sos.component import SoSComponent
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


class ParserDefaultsTest(unittest.TestCase):
    """A default that the parser holds for an option is applied on every run
    as if it were given on the command line, and so over the value from a
    config file, unless it is empty. An option must therefore get its default
    from the ``arg_defaults`` of its component, and the parser may only
    repeat that default.
    """

    def test_parser_defaults_match_component_defaults(self):
        # pylint: disable=protected-access,no-member
        sos = SoS(['help'])
        parsers = {}
        for action in sos.parser._actions:
            if action.dest == 'component':
                parsers = action.choices
        self.assertTrue(parsers)
        for name, (component, _) in sos._components.items():
            defaults = dict(SoSComponent._arg_defaults)
            defaults.update(component.arg_defaults)
            for action in parsers[name]._actions:
                if action.default in (None, [], '', SUPPRESS):
                    continue
                self.assertEqual(
                    action.default, defaults.get(action.dest),
                    f"{action.option_strings} of sos {name}"
                )


if __name__ == "__main__":
    unittest.main()

# vim: set et ts=4 sw=4 :
