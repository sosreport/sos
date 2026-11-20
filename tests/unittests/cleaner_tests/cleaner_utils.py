# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
"""Shared fixtures and helpers of the cleaner test modules: what more than
one of them uses.
"""
import fnmatch
import logging
import os
import shutil
import tempfile
from os.path import join
from unittest import mock

from sos.cleaner import SoSCleaner
from sos.cleaner.mapfile import merge_section
from sos.cleaner.archives import extract_archive
from sos.cleaner.engine import FileEngine
from sos.cleaner.archives.generic import DataDirArchive
from sos.cleaner.engine.pipeline import ArchiveRun
from sos.options import SoSOptions


def _fold_in(_map, other):
    """Have ``_map`` take in the section of ``other``, as a round takes in
    what another run committed to the mapping file"""
    return _map.fold_in(merge_section(_map.export_section(),
                                      other.export_section()))


def _globbed(files, pattern):
    """The paths of ``files`` the glob ``pattern`` matches, as
    ``SoSObfuscationArchive.glob_files()`` gives them: a wildcard never
    matches a '/'."""
    return sorted(path for path in files
                  if path.count('/') == pattern.count('/')
                  and fnmatch.fnmatchcase(path, pattern))


def _deny_creating(error):
    """A stand-in for ``os.open`` that raises ``error`` for an open that
    may create a file, as a backup's does where this user may not write,
    and makes any other open as ``os.open`` does."""
    real = os.open

    def deny(path, flags, *args, **kwargs):
        if flags & os.O_CREAT:
            raise error
        return real(path, flags, *args, **kwargs)
    return deny


def _commit(map_file, sections, merge_entry=None):
    """Merge ``sections`` into ``map_file`` in a round that allocates
    nothing, as a run's last round does."""
    with map_file.round(lambda: sections, merge_entry):
        pass


def _write_tree(root, files):
    """Write ``files``, text by name, under ``root``"""
    for name, content in files.items():
        os.makedirs(os.path.dirname(join(root, name)), exist_ok=True)
        with open(join(root, name), 'w', encoding='utf-8') as f:
            f.write(content)


def _in_place_cleaner(test, workdir, start=True, **opts):
    """A cleaner as report and collect run it, with its mapping file and
    tmp dir under ``workdir``, and its parsers by map key.
    """
    options = SoSOptions(arg_defaults=SoSCleaner.arg_defaults)
    options.map_file = join(workdir, 'cleaner', 'mapping')
    os.makedirs(join(workdir, 'cleaner'))
    os.makedirs(join(workdir, 'tmp'))
    for key, value in opts.items():
        setattr(options, key, value)
    # the cleaner sets a private umask for the whole process
    test.addCleanup(os.umask, os.umask(0o077))
    policy = mock.Mock()
    policy.get_preferred_hash_name.return_value = 'sha256'
    # as collect's, which it writes after the cleaner runs
    manifest = mock.MagicMock()
    manifest.get_json.return_value = '{}'
    cleaner = SoSCleaner(in_place=True, hook_commons={
        'options': options,
        'tmpdir': join(workdir, 'tmp'),
        'sys_tmp': workdir,
        'policy': policy,
        'manifest': manifest,
    })
    cleaner.arc_name = 'sosreport-zerocool'
    if start:
        cleaner.start_allocation()
    return cleaner, {p.map_file_key: p for p in cleaner.parsers}


class _ArchiveFixture():
    """A directory archive built from a dict of files, scanned by a cleaner
    set up as report and collect run it."""

    CERT = '-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n'
    # what openssl would make of CERT
    CERT_TEXT = 'Subject: CN=zero-cool.example.com\n'
    FILES = {
        'etc/hosts': '10.0.0.1 crash-override.example.com crash-override\n'
                     '192.168.1.0/24 lab\n',
        'sos_commands/networking/ip_addr':
            'inet 10.0.0.5/24 brd 10.0.0.255\n'
            '\n'
            'link/ether 52:54:00:12:34:56 brd ff:ff:ff:ff:ff:ff\n'
            'inet 10.0.0.1 and crash-override.example.com again\n',
        'installed-rpms': 'foo-1.2.3.4-1.el9.x86_64\n',
        'var/log/app.log': 'at org.apache.catalina.Valve(Valve.java:12)\n'
                           'version 2.4.1-3.el9 from build.example.org\n',
        'var/log/remote/acid-burn.example.com': 'quiet\n',
        'etc/pki/tls/certs/site.pem': CERT,
        'boot/blob.bin': 'x',
        'sos_commands/host/db-myhost.example.com/hostname': 'db-myhost\n',
    }

    def _fixture(self, files):
        workdir = tempfile.mkdtemp()
        # a mixin of the TestCase classes that use it
        # pylint: disable-next=no-member
        self.addCleanup(shutil.rmtree, workdir)
        root = join(workdir, 'sosreport-fixture')
        for name, content in files.items():
            os.makedirs(os.path.dirname(join(root, name)), exist_ok=True)
            with open(join(root, name), 'w', encoding='utf-8') as f:
                f.write(content)
        return workdir, root

    @staticmethod
    def _snapshot(root):
        state = {}
        for dirname, dirs, files in os.walk(root):
            for name in dirs + files:
                path = join(dirname, name)
                if os.path.islink(path):
                    state[path] = ('link', os.readlink(path))
                elif os.path.isfile(path):
                    with open(path, 'rb') as f:
                        state[path] = ('file', f.read(), os.stat(path).st_mode)
                else:
                    state[path] = ('dir', os.stat(path).st_mode)
        return state

    def _scan(self, workdir, root, jobs=1, known=(), start=False):
        cleaner = self._cleaner(join(workdir, f"j{jobs}"), jobs=jobs,
                                known=known, start=start)
        return cleaner, self._scan_with(cleaner, root)

    def _cleaner(self, workdir, jobs=1, known=(), start=False):
        """A cleaner whose hostname map has loaded example.com and whose
        maps hold ``known``, giving out values in rounds if ``start``."""
        cleaner, parsers = _in_place_cleaner(
            self, workdir, start=False, jobs=jobs, quiet=True)
        parsers['hostname_map'].mapping.add('example.com')
        for key, item in known:
            parsers[key].mapping.add(item)
        if start:
            cleaner.start_allocation()
        return cleaner

    @staticmethod
    def _scan_with(cleaner, root):
        """What pass one finds in ``root``, with no allocation round"""
        archive = DataDirArchive(root, cleaner.tmpdir, False, 'obfuscate')
        archive.engine.parsers = cleaner.parsers
        cleaner.results.completed_reports = []
        scanned = []

        def scanned_alone(run):
            scanned.append(run.result)
            return False

        with mock.patch.object(FileEngine, 'certificate_text',
                               return_value=_ArchiveFixture.CERT_TEXT), \
                mock.patch.object(ArchiveRun, 'allocate', scanned_alone):
            cleaner.clean_archives([archive], 1)
        return scanned[0]

    @staticmethod
    def _clean_with(cleaner, root, keep_binary=False):
        archive = DataDirArchive(root, cleaner.tmpdir, keep_binary,
                                 'obfuscate')
        archive.engine.parsers = cleaner.parsers
        cleaner.main_archive = archive
        cleaner.results.completed_reports = []
        with mock.patch.object(FileEngine, 'certificate_text',
                               return_value=_ArchiveFixture.CERT_TEXT), \
                mock.patch.object(FileEngine, 'certificate_to_text',
                                  _certificate_to_text):
            cleaner.clean_archives([archive], 1)
        return archive

    @staticmethod
    def _misses(cleaner):
        """Every ``pass_two_misses`` written to the manifest, in order."""
        section = cleaner.cleaner_md.add_section.return_value
        return [call.args[1] for call in section.add_field.call_args_list
                if call.args[0] == 'pass_two_misses']

    @staticmethod
    def _read(path):
        with open(path, encoding='utf-8') as f:
            return f.read()

    @staticmethod
    def _tree_of(root):
        tree = {}
        for path, state in _ArchiveFixture._snapshot(root).items():
            tree[os.path.relpath(path, root)] = state
        return tree


def _certificate_to_text(_archive, fname):
    """What converting a certificate writes, without openssl."""
    with open(f"{fname}.text", 'w', encoding='utf-8') as text:
        text.write(_ArchiveFixture.CERT_TEXT)
    os.remove(fname)
    return f"{fname}.text"


def _run_cleaner(test, workdir, target, dry, **opts):
    """Run a cleaner on ``target`` as sos clean would, ``dry`` or not;
    return the cleaner and the proposed or private map's path. A stand-in
    for openssl converts certificates, whether this host has it or not.
    """
    patcher = mock.patch.object(SoSCleaner, 'dry_run', return_value=dry,
                                new_callable=mock.PropertyMock)
    patcher.start()
    test.addCleanup(patcher.stop)
    opts.setdefault('domains', ['example.com'])
    cleaner, _ = _in_place_cleaner(test, workdir, start=False,
                                   quiet=True, **opts)
    cleaner.set_target_path(target)
    with mock.patch.object(FileEngine, 'certificate_text',
                           return_value=_ArchiveFixture.CERT_TEXT), \
            mock.patch.object(FileEngine, 'certificate_to_text',
                              _certificate_to_text), \
            mock.patch('sos.cleaner.is_executable', return_value=True):
        path = cleaner.execute()
        if not dry:
            path = path[0]
            cleaner.finalize()
    patcher.stop()
    return cleaner, path


def _warn_then_return(text, *args):
    """Work for a step that logs a warning and then returns ``text``, or
    what ``extract_archive()`` returns for ``args`` if it has any"""
    logging.getLogger('sos').warning(f"{text} the planet")
    return extract_archive(*args) if args else text


def _big_log(lines, odd_line=None):
    """A log of ``lines`` lines that name hosts, addresses and MACs, with
    blank lines, CRLF and lone CR endings, and bytes that are not UTF-8;
    ``odd_line`` says 'davinci'."""
    out = []
    for i in range(lines):
        end = b'\r\n' if i % 7 == 0 else b'\n'
        if i % 50 == 0:
            out.append(end)
            continue
        text = (f"{i} sshd from host{i % 17}.example.com "
                f"10.{i % 7}.{i % 13}.{i % 251 + 1} 2001:db8::{i % 97:x} "
                f"mac 52:54:00:{i % 256:02x}:00:01").encode()
        if i % 31 == 0:
            text += b' \xff\xfe raw'
        if i % 43 == 0:
            text += f"\rcarriage 192.168.7.{i % 200}".encode()
        if i == odd_line:
            text += b' davinci'
        out.append(text + end)
    return b''.join(out)
