# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
import unittest
import os
import tempfile
import shutil
import random

from datetime import datetime
from io import StringIO
from string import ascii_lowercase
from unittest.mock import patch
from sos.report.plugins import (Plugin, regex_findall,
                                _mangle_command, PluginOpt,
                                _validate_series)
from sos.archive import TarFileArchive
from sos.policies.distros import LinuxPolicy
from sos.policies.init_systems import InitSystem

PATH = os.path.dirname(__file__)


def j(filename):
    return os.path.join(PATH, filename)


def create_file(size, dirname=None):
    with tempfile.NamedTemporaryFile(delete=False, dir=dirname, mode='w') as f:
        fsize = size * 1024 * 1024
        content = ''.join(random.choice(ascii_lowercase) for x in range(fsize))
        f.write(content)
        f.flush()
        return f.name
    return None


class MockArchive(TarFileArchive):

    # pylint: disable=super-init-not-called
    def __init__(self):
        self.m = {}
        self.strings = {}

    def name(self):
        return "mock.archive"

    def add_file(self, src, dest=None, force=False):
        if not dest:
            dest = src
        self.m[src] = dest

    def add_string(self, content, dest, mode='w'):
        self.m[dest] = content

    def add_link(self, source, link_name):
        pass

    def open_file(self, path):
        return open(self.m.get(path), 'r', encoding='utf-8')

    def close(self):
        pass

    def compress(self, method):
        pass


class MockPlugin(Plugin):

    option_list = [
        PluginOpt("opt", default=None, desc='an option', val_type=str),
        PluginOpt("opt2", default=False, desc='another option')
    ]

    def setup(self):
        pass


class NamedMockPlugin(Plugin):

    short_desc = "This plugin has a description."
    plugin_name = "testing"

    def setup(self):
        pass


class PostprocMockPlugin(Plugin):

    did_postproc = False

    def setup(self):
        pass

    def postproc(self):
        if self.get_option('postproc'):
            self.did_postproc = True


class ForbiddenMockPlugin(Plugin):
    """This plugin has a description."""

    plugin_name = "forbidden"

    def setup(self):
        self.add_copy_spec("tests")
        self.add_forbidden_path("tests")


class EnablerPlugin(Plugin):

    # pylint: disable=unused-argument
    def is_installed(self, package_name):
        return self.is_installed


class MockOptions:
    all_logs = False
    dry_run = False
    since = None
    log_size = 25
    arg_defaults = {'log_size': 25}
    allow_system_changes = False
    no_postproc = False
    skip_files = []
    skip_commands = []
    sysroot = None


class PluginToolTests(unittest.TestCase):

    def test_regex_findall(self):
        test_s = "\n".join(
            ['this is only a test', 'there are only two lines'])
        test_fo = StringIO(test_s)
        matches = regex_findall(r".*lines$", test_fo)
        self.assertEqual(matches, ['there are only two lines'])

    def test_regex_findall_miss(self):
        test_s = "\n".join(
            ['this is only a test', 'there are only two lines'])
        test_fo = StringIO(test_s)
        matches = regex_findall(r".*not_there$", test_fo)
        self.assertEqual(matches, [])

    def test_regex_findall_bad_input(self):
        matches = regex_findall(r".*", None)
        self.assertEqual(matches, [])
        matches = regex_findall(r".*", [])
        self.assertEqual(matches, [])
        matches = regex_findall(r".*", 1)
        self.assertEqual(matches, [])

    def test_mangle_command(self):
        name_max = 255
        self.assertEqual("foo", _mangle_command("/usr/bin/foo", name_max))
        self.assertEqual(
            "foo_-x", _mangle_command("/usr/bin/foo -x", name_max))
        self.assertEqual(
            "foo_--verbose", _mangle_command("/usr/bin/foo --verbose",
                                             name_max))
        self.assertEqual("foo_.path.to.stuff", _mangle_command(
            "/usr/bin/foo /path/to/stuff", name_max))
        longcmd = "foo is " + "a" * 256 + " long_command"
        expected = longcmd[0:name_max].replace(' ', '_')
        self.assertEqual(expected, _mangle_command(longcmd, name_max))


class PluginTests(unittest.TestCase):

    sysroot = os.getcwd()

    def setUp(self):
        self.mp = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.mp.archive = MockArchive()

    def test_plugin_default_name(self):
        p = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.assertEqual(p.name(), "mockplugin")

    def test_plugin_set_name(self):
        p = NamedMockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.assertEqual(p.name(), "testing")

    def test_plugin_no_descrip(self):
        p = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.assertEqual(p.get_description(), "<no description available>")

    def test_plugin_has_descrip(self):
        p = NamedMockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.assertEqual(p.get_description(),
                         "This plugin has a description.")

    def test_set_plugin_option(self):
        p = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        p.set_option("opt", "testing")
        self.assertEqual(p.get_option("opt"), "testing")

    def test_set_nonexistant_plugin_option(self):
        p = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.assertFalse(p.set_option("badopt", "testing"))

    def test_get_nonexistant_plugin_option(self):
        p = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.assertEqual(p.get_option("badopt"), 0)

    def test_get_unset_plugin_option(self):
        p = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.assertEqual(p.get_option("opt"), None)

    def test_get_unset_plugin_option_with_default(self):
        # this shows that even when we pass in a default to get,
        # we'll get the option's default as set in the plugin
        # this might not be what we really want
        p = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.assertEqual(p.get_option("opt", True), True)

    def test_get_unset_plugin_option_with_default_not_none(self):
        # this shows that even when we pass in a default to get,
        # if the plugin default is not None
        # we'll get the option's default as set in the plugin
        # this might not be what we really want
        p = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        self.assertEqual(p.get_option("opt2", True), False)

    def test_copy_dir(self):
        self.mp._do_copy_path("tests")
        self.assertEqual(
            self.mp.archive.m["tests/unittests/plugin_tests.py"],
            'tests/unittests/plugin_tests.py')

    def test_copy_dir_bad_path(self):
        self.mp._do_copy_path("not_here_tests")
        self.assertEqual(self.mp.archive.m, {})

    def test_copy_relative_symlink_from_symlinked_parent(self):
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir)

        sysdir = os.path.join(tmpdir, "sys")
        real_parent = os.path.join(
            sysdir, "bus", "cpu", "drivers", "processor"
        )
        os.makedirs(real_parent)

        target = os.path.join(sysdir, "devices", "system", "cpu", "cpu0")
        os.makedirs(os.path.dirname(target))
        with open(target, "w", encoding="utf-8") as target_file:
            target_file.write("cpu0\n")

        visible_cpu = os.path.join(
            sysdir, "devices", "system", "cpu", "cpu3"
        )
        os.makedirs(visible_cpu)
        os.symlink("../../../../bus/cpu",
                   os.path.join(visible_cpu, "subsystem"))
        os.symlink("../../../../devices/system/cpu/cpu0",
                   os.path.join(real_parent, "cpu0"))

        visible_link = os.path.join(
            visible_cpu, "subsystem", "drivers", "processor", "cpu0"
        )
        bad_target = os.path.normpath(os.path.join(
            os.path.dirname(visible_link),
            "../../../../devices/system/cpu/cpu0"
        ))

        self.mp.sysroot = "/"
        self.mp._do_copy_path(visible_link)

        self.assertIn(target, self.mp.archive.m)
        self.assertNotIn(bad_target, self.mp.archive.m)

    def test_copy_dir_forbidden_path(self):
        p = ForbiddenMockPlugin({
            'cmdlineopts': MockOptions(),
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'devices': {}
        })
        p.archive = MockArchive()
        p.setup()
        p.collect_plugin()
        self.assertEqual(p.archive.m, {})

    def test_postproc_default_on(self):
        p = PostprocMockPlugin({
            'cmdlineopts': MockOptions(),
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem()),
            'devices': {}
        })
        p.postproc()
        self.assertTrue(p.did_postproc)

    def test_set_default_cmd_env(self):
        p = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })
        e = {'TORVALDS': 'Linus'}
        p.set_default_cmd_environment(e)
        self.assertEqual(p.default_environment, e)
        add_e = {'GREATESTSPORT': 'hockey'}
        p.add_default_cmd_environment(add_e)
        self.assertEqual(p.default_environment['GREATESTSPORT'], 'hockey')
        self.assertEqual(p.default_environment['TORVALDS'], 'Linus')


class AddCopySpecTests(unittest.TestCase):

    expect_paths = set(['tests/unittests/tail_test.txt'])

    def setUp(self):
        self.mp = MockPlugin({
            'cmdlineopts': MockOptions(),
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'sysroot': os.getcwd(),
            'devices': {}
        })
        self.mp.archive = MockArchive()

    def assert_expect_paths(self):
        def pathmunge(path):
            if path[0] == '/':
                path = path[1:]
            return os.path.join(self.mp.sysroot, path)
        expected_paths = set(map(pathmunge, self.expect_paths))
        self.assertEqual(self.mp.copy_paths, expected_paths)

    def test_single_file_no_limit(self):
        self.mp.add_copy_spec("tests/unittests/tail_test.txt")
        self.assert_expect_paths()

    def test_single_file_under_limit(self):
        self.mp.add_copy_spec("tests/unittests/tail_test.txt", 1)
        self.assert_expect_paths()

    def test_single_file_over_limit(self):
        self.mp.sysroot = '/'
        fn = create_file(2)  # create 2MB file, consider a context manager
        self.mp.add_copy_spec(fn, 1)
        fname, _size = self.mp._tail_files_list[0]
        self.assertTrue(fname == fn)
        self.assertTrue("tmp" in fname)
        self.assertEqual(1024 * 1024, _size)
        os.unlink(fn)

    def test_bad_filename(self):
        self.mp.sysroot = '/'
        self.assertFalse(self.mp.add_copy_spec('', 1))
        self.assertFalse(self.mp.add_copy_spec(None, 1))

    def test_glob_file(self):
        self.mp.add_copy_spec('tests/unittests/tail_test.*')
        self.assert_expect_paths()

    def test_glob_file_limit_no_limit(self):
        self.mp.sysroot = '/'
        tmpdir = tempfile.mkdtemp()
        create_file(2, dirname=tmpdir)
        create_file(2, dirname=tmpdir)
        self.mp.add_copy_spec(tmpdir + "/*")
        self.assertEqual(len(self.mp.copy_paths), 2)
        shutil.rmtree(tmpdir)

    def test_glob_file_over_limit(self):
        self.mp.sysroot = '/'
        tmpdir = tempfile.mkdtemp()
        create_file(2, dirname=tmpdir)
        create_file(2, dirname=tmpdir)
        self.mp.add_copy_spec(tmpdir + "/*", 1)
        self.assertEqual(len(self.mp._tail_files_list), 1)
        _, _size = self.mp._tail_files_list[0]
        self.assertEqual(1024 * 1024, _size)
        shutil.rmtree(tmpdir)

    def test_multiple_files_no_limit(self):
        self.mp.add_copy_spec([
            'tests/unittests/tail_test.txt',
            'tests/unittests/test.txt',
        ])
        self.assertEqual(len(self.mp.copy_paths), 2)

    def test_multiple_files_under_limit(self):
        self.mp.add_copy_spec([
            'tests/unittests/tail_test.txt',
            'tests/unittests/test.txt',
        ], 1)
        self.assertEqual(len(self.mp.copy_paths), 2)

    def _collect_with_since(self, default, log_size, sizelimit=None):
        self.mp.commons['since'] = datetime(2000, 1, 1)
        opts = self.mp.commons['cmdlineopts']
        opts.arg_defaults = {'log_size': default}
        opts.log_size = log_size
        self.mp.sysroot = '/'
        fn = create_file(2)
        self.addCleanup(os.unlink, fn)
        self.mp.add_copy_spec(fn, sizelimit)
        return fn

    def test_since_lifts_default_log_size(self):
        fn = self._collect_with_since(default=1, log_size=1)
        self.assertEqual(self.mp.copy_paths, {fn})
        self.assertEqual(self.mp._tail_files_list, [])

    def test_since_keeps_changed_log_size(self):
        fn = self._collect_with_since(default=25, log_size=1)
        self.assertEqual(self.mp._tail_files_list[0][0], fn)

    def test_since_keeps_plugin_sizelimit(self):
        fn = self._collect_with_since(default=25, log_size=25, sizelimit=1)
        self.assertEqual(self.mp._tail_files_list[0][0], fn)

    def _make_sibling_dirs(self, tmpdir):
        files = set()
        for name in ('a', 'b', 'c', 'd'):
            os.mkdir(os.path.join(tmpdir, name))
            fname = os.path.join(tmpdir, name, 'file')
            with open(fname, 'w', encoding='utf-8') as f:
                f.write(name)
            files.add(fname)
        return files

    def test_dir_with_sibling_subdirs_expanded(self):
        self.mp.sysroot = '/'
        tmpdir = tempfile.mkdtemp()
        files = self._make_sibling_dirs(tmpdir)
        self.mp.add_copy_spec(tmpdir)
        self.assertEqual(self.mp.copy_paths, files)
        shutil.rmtree(tmpdir)

    def test_dir_with_sibling_subdirs_skip_files(self):
        self.mp.sysroot = '/'
        tmpdir = tempfile.mkdtemp()
        self._make_sibling_dirs(tmpdir)
        self.mp.skip_files = [os.path.join(tmpdir, '*', 'file')]
        self.mp.add_copy_spec(tmpdir)
        self.assertEqual(self.mp.copy_paths, set())
        shutil.rmtree(tmpdir)


class CheckEnabledTests(unittest.TestCase):

    def setUp(self):
        self.mp = EnablerPlugin({
            'policy': LinuxPolicy(probe_runtime=False),
            'sysroot': os.getcwd(),
            'cmdlineopts': MockOptions(),
            'devices': {}
        })

    def test_checks_for_file(self):
        f = j("tail_test.txt")
        self.mp.files = (f,)
        self.assertTrue(self.mp.check_enabled())

    def test_checks_for_package(self):
        self.mp.packages = ('foo',)
        self.assertTrue(self.mp.check_enabled())

    def test_allows_bad_tuple(self):
        f = j("tail_test.txt")
        self.mp.files = f
        self.mp.packages = 'foo'
        self.assertTrue(self.mp.check_enabled())

    def test_enabled_by_default(self):
        self.assertTrue(self.mp.check_enabled())


class DevicesByFstypeTests(unittest.TestCase):
    """Verify filtering of the devices found by fstype discovery, using a
    sysroot that mimics /dev and /sys/class/block
    """

    # the root filesystem is mounted as /dev/root, and vg-jam as dm-1
    mountinfo = (
        "22 1 8:1 / / rw,relatime shared:1 - xfs /dev/root rw\n"
        "23 22 253:1 / /jam rw,relatime shared:2 - xfs /dev/dm-1 rw\n"
        "24 22 0:21 / /proc rw,nosuid shared:3 - proc proc rw\n"
    )

    def setUp(self):
        self.sysroot = tempfile.mkdtemp()
        devnums = {'sda1': '8:1', 'sdb1': '8:17', 'sdc': '8:32',
                   'sdd': '8:48', 'dm-1': '253:1', 'dm-2': '253:2'}
        for name, devnum in devnums.items():
            sysblock = os.path.join(self.sysroot, 'sys/class/block', name)
            os.makedirs(os.path.join(sysblock, 'holders'))
            with open(os.path.join(sysblock, 'dev'), 'w',
                      encoding='utf-8') as dfile:
                dfile.write(f"{devnum}\n")
        # sdc and sdd are both paths of the multipath device dm-2
        for path in ('sdc', 'sdd'):
            os.mknod(os.path.join(self.sysroot, 'sys/class/block', path,
                                  'holders', 'dm-2'))
        os.makedirs(os.path.join(self.sysroot, 'dev/mapper'))
        os.symlink('../dm-1',
                   os.path.join(self.sysroot, 'dev/mapper/vg-jam'))
        os.symlink('../dm-2', os.path.join(self.sysroot, 'dev/mapper/mpatha'))
        self.mp = MockPlugin({
            'sysroot': self.sysroot,
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'cmdlineopts': MockOptions(),
            'devices': {'fstype': {'xfs': [
                '/dev/sda1', '/dev/sdb1', '/dev/sdb1',
                '/dev/mapper/vg-jam', '/dev/sdc', '/dev/sdd',
                '/dev/mapper/mpatha'
            ]}}
        })

    def tearDown(self):
        shutil.rmtree(self.sysroot)

    def _get_devices(self, fstype='xfs', mounted=None):
        real_open = open

        def _open(path, *args, **kwargs):
            if path == '/proc/self/mountinfo':
                return StringIO(self.mountinfo)
            return real_open(path, *args, **kwargs)

        with patch('builtins.open', _open):
            return self.mp.get_devices_by_fstype(fstype, mounted=mounted)

    def test_held_devices_and_duplicates_excluded(self):
        self.assertEqual(
            self._get_devices(),
            ['/dev/sda1', '/dev/sdb1', '/dev/mapper/vg-jam',
             '/dev/mapper/mpatha']
        )

    def test_unmounted_devices(self):
        self.assertEqual(self._get_devices(mounted=False),
                         ['/dev/sdb1', '/dev/mapper/mpatha'])

    def test_mounted_devices(self):
        # both are mounted under other names, and must still be matched
        self.assertEqual(self._get_devices(mounted=True),
                         ['/dev/sda1', '/dev/mapper/vg-jam'])

    def test_unreadable_device_number_excluded(self):
        os.remove(os.path.join(self.sysroot, 'sys/class/block/sdb1/dev'))
        self.assertEqual(self._get_devices(mounted=False),
                         ['/dev/mapper/mpatha'])
        self.assertIn('/dev/sdb1', self._get_devices())

    def test_unknown_fstype(self):
        self.assertEqual(self._get_devices(fstype='btrfs'), [])

    def test_no_fstype_discovery(self):
        self.mp.devices = {}
        self.assertEqual(self._get_devices(), [])


class RegexSubTests(unittest.TestCase):

    def setUp(self):
        self.mp = MockPlugin({
            'cmdlineopts': MockOptions(),
            'policy': LinuxPolicy(init=InitSystem(), probe_runtime=False),
            'sysroot': os.getcwd(),
            'devices': {}
        })
        self.mp.archive = MockArchive()

    def test_file_never_copied(self):
        self.assertEqual(0, self.mp.do_file_sub(
            "never_copied", r"^(.*)$", "foobar"))

    def test_no_replacements(self):
        self.mp.sysroot = '/'
        self.mp.add_copy_spec(j("tail_test.txt"))
        self.mp.collect_plugin()
        replacements = self.mp.do_file_sub(
            j("tail_test.txt"), r"wont_match", "foobar")
        self.assertEqual(0, replacements)

    def test_replacements(self):
        # test uses absolute paths
        self.mp.sysroot = '/'
        self.mp.add_copy_spec(j("tail_test.txt"))
        self.mp.collect_plugin()
        replacements = self.mp.do_file_sub(
            j("tail_test.txt"), r"(tail)", "foobar")
        self.assertEqual(1, replacements)
        self.assertTrue("foobar" in self.mp.archive.m.get(j('tail_test.txt')))

    def test_path_regex_sub_with_sysroot(self):
        # path expressions match the path within the sysroot, which is the
        # path of the file within the archive
        sysroot = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, sysroot)
        os.makedirs(os.path.join(sysroot, 'etc', 'test'))
        collected = {
            'app.conf': 'password=hackers\n',
            'key.pem': '-----BEGIN PRIVATE KEY-----\nhackers\n'
                       '-----END PRIVATE KEY-----\n',
        }
        for name, content in collected.items():
            with open(os.path.join(sysroot, 'etc', 'test', name), 'w',
                      encoding='utf-8') as tfile:
                tfile.write(content)
        # MockArchive cannot read back a file collected from a sysroot
        archive_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, archive_dir)
        self.mp.archive = TarFileArchive('test', archive_dir, self.mp.policy,
                                         1, {'encrypt': False}, sysroot)
        self.mp.sysroot = sysroot
        self.mp.add_copy_spec('/etc/test/')
        self.mp.collect_plugin()
        self.mp.do_path_regex_sub(r'/etc/test/.*\.conf', r'(password=)\S+',
                                  r'\1******')
        self.mp.do_file_private_sub(r'/etc/test/.*\.pem')
        scrubbed = {
            'app.conf': 'password=******\n',
            'key.pem': '-----SCRUBBED PRIVATE KEY-----\n',
        }
        for name, content in scrubbed.items():
            path = os.path.join(self.mp.archive.get_archive_path(), 'etc',
                                'test', name)
            with open(path, encoding='utf-8') as afile:
                self.assertEqual(afile.read(), content)


class ValidateSeriesTests(unittest.TestCase):
    """Unit tests for the series specification validator."""

    def test_valid_full_spec(self):
        self.assertEqual(_validate_series({'count': 3, 'interval': 1}),
                         ({'count': 3, 'interval': 1}, None))

    def test_valid_empty_spec_gets_defaults(self):
        self.assertEqual(_validate_series({}),
                         ({'count': 1, 'interval': 0}, None))

    def test_valid_missing_interval(self):
        self.assertEqual(_validate_series({'count': 5}),
                         ({'count': 5, 'interval': 0}, None))

    def test_valid_missing_count(self):
        self.assertEqual(_validate_series({'interval': 2}),
                         ({'count': 1, 'interval': 2}, None))

    def test_invalid_specs_are_rejected(self):
        invalid = [
            'count: 3',             # not a dict
            {'counts': 3},          # unknown key
            {'count': 0},           # below the minimum of 1
            {'count': -1},          # negative
            {'interval': -1},       # negative
            {'count': '3'},         # string, not an int
            {'count': 2.5},         # float, not an int
            {'count': True},        # bool
        ]
        for spec in invalid:
            with self.subTest(spec=spec):
                series, err = _validate_series(spec)
                self.assertIsNone(series)
                self.assertIsNotNone(err)


if __name__ == "__main__":
    unittest.main()

# vim: set et ts=4 sw=4 :
