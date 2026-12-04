# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import contextlib
import errno
import hashlib
import logging
import os
import shutil
import fnmatch
import multiprocessing
import signal
import stat
import sys
import tempfile
import threading

from argparse import ArgumentTypeError
from pwd import getpwuid

from sos import __version__
from sos.archive import P_FILE, P_LINK
from sos.component import SoSComponent
from sos.cleaner.mapfile import MapFile, check_kind, log_text
from sos.cleaner.archives.members import MemberLedger
from sos.cleaner.engine.rounds import AllocationRounds
from sos.cleaner.exceptions import (CleanerFatalError, CleanerMoveError,
                                    CleanerTerminated, EXIT_FAILED,
                                    EXIT_INCOMPLETE, EXIT_TERMINATED,
                                    MappingLockError,
                                    error_text, system_failure)
from sos.cleaner.engine.collect import CollectScan
from sos.cleaner.engine.context import (RunContext, RunOptions, RunResults,
                                        cleaner_message)
from sos.cleaner.engine.pipeline import (NODE_LIMIT, ArchivePipeline,
                                         free_path, unrenamed_text)
from sos.cleaner.engine.prep import Prepping, parser_kind
from sos.cleaner.engine.workers import Children
from sos.cleaner.parsers import parser_classes
from sos.cleaner.preppers.keywords import read_keyword_file
from sos.cleaner.archives.sos import (SoSReportArchive, SoSReportDirectory,
                                      SoSCollectorArchive,
                                      SoSCollectorDirectory,
                                      is_node_checksum)
from sos.cleaner.archives.generic import DataDirArchive, TarballArchive
from sos.cleaner.archives.insights import InsightsArchive
from sos.utilities import get_human_readable, is_executable, reader_gone

# Set multiprocessing start method to 'fork' to ensure proper logging
# inheritance. This is particularly important in Python 3.14+ where the
# default changed to 'forkserver'
try:
    multiprocessing.set_start_method('fork', force=True)
except RuntimeError:
    # Start method already set, which is fine
    pass


# the help of --treat-certificates, which report and collect give as well
TREAT_CERTIFICATES_HELP = (
    'How to treat certificate files [.csr .crt .cert .cer .pem .key]. '
    'Defaults to "obfuscate", which converts a PEM certificate to text '
    'first and removes a certificate request. A file that holds a private '
    'key is always removed.')


def _job_count(value):
    """The argparse type of ``--jobs``: a number of workers, at least one,
    as with none nothing would be cleaned.
    """
    try:
        count = int(value)
    except ValueError:
        raise ArgumentTypeError(f"'{value}' is not a whole number of "
                                f"worker processes") from None
    if count < 1:
        raise ArgumentTypeError('at least one worker process is needed')
    return count


def put_in_place(cleaned, dest_name):
    """Move the file ``cleaned`` to ``dest_name`` in one step: renamed on
    one filesystem, and across filesystems copied under a temporary name
    beside ``dest_name`` first, so that what is at ``dest_name`` is never
    part of a file, and ``cleaned`` stays until it is there.

    :raises OSError: when ``cleaned`` could not be moved; it stays, and
                     nothing was written at ``dest_name``
    """
    try:
        os.replace(cleaned, dest_name)
        return
    except OSError as err:
        if err.errno != errno.EXDEV:
            raise
    acid_burn, part = tempfile.mkstemp(prefix='.sos-clean-', suffix='.part',
                                       dir=os.path.dirname(dest_name))
    os.close(acid_burn)
    done = False
    try:
        shutil.copy2(cleaned, part)
        os.replace(part, dest_name)
        done = True
    finally:
        if not done:
            with contextlib.suppress(OSError):
                os.remove(part)
    with contextlib.suppress(OSError):
        os.remove(cleaned)


def _copy_member(src, dst):
    """Copy one file of a tree for ``move_out()``: a FIFO is made anew,
    which shutil cannot copy, and a socket or device node, which no report
    holds as collected, is left out."""
    mode = os.lstat(src).st_mode
    if stat.S_ISFIFO(mode):
        os.mkfifo(dst)
        shutil.copystat(src, dst)
    elif stat.S_ISREG(mode):
        shutil.copy2(src, dst)
    return dst


def move_out(src, dest):
    """Move ``src``, a cleaned archive or directory, to ``dest``, which is
    free. A directory is renamed on one filesystem, and across filesystems
    copied under a temporary name beside ``dest`` and renamed into place
    once whole, links as links and FIFOs as FIFOs; ``src`` is then removed.
    A file is moved by ``put_in_place()``.

    :raises OSError: when ``src`` could not be moved; it stays, and nothing
                     was left at ``dest``
    :returns: Why a copied directory ``src`` could not be removed, or None
    """
    if not os.path.isdir(src):
        put_in_place(src, dest)
        return None
    try:
        os.rename(src, dest)
        return None
    except OSError as err:
        if err.errno != errno.EXDEV:
            raise
    part = tempfile.mkdtemp(prefix='.sos-clean-', suffix='.part',
                            dir=os.path.dirname(dest))
    try:
        shutil.copytree(src, part, symlinks=True, copy_function=_copy_member,
                        dirs_exist_ok=True)
        os.rename(part, dest)
    except BaseException:
        shutil.rmtree(part, ignore_errors=True)
        raise
    try:
        shutil.rmtree(src)
    except OSError as err:
        return err
    return None


def write_whole(path, data):
    """Write ``data``, text or bytes, to the file ``path``, or nothing:
    what was written of it is removed if the write fails. A file there
    already is left as it was if it cannot be opened.

    :raises OSError: when ``data`` could not be written
    """
    opened = False
    try:
        if isinstance(data, bytes):
            with open(path, 'wb') as out:
                opened = True
                out.write(data)
        else:
            with open(path, 'w', encoding='utf-8') as out:
                opened = True
                out.write(data)
    except BaseException:
        if opened:
            with contextlib.suppress(OSError):
                os.remove(path)
        raise


def quiet_when_unread(handler):
    """Have ``handler``, which logs to the console, send its stream to
    os.devnull once a write fails as the stream's reader is gone, see
    ``reader_gone()``, rather than say why: the run then goes on and ends
    as it would have. Any other failure is said as logging says it.
    """
    if getattr(handler, 'sos_unread', False):
        return
    handle_error = handler.handleError

    def handled(record):
        if isinstance(sys.exc_info()[1], BrokenPipeError) and \
                reader_gone(handler.stream):
            return
        handle_error(record)

    handler.handleError = handled
    handler.sos_unread = True


def tree_size(path):
    """The size of the regular files under the directory ``path``."""
    size = 0
    for top, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                kate_libby = os.lstat(os.path.join(top, name))
                if stat.S_ISREG(kate_libby.st_mode):
                    size += kate_libby.st_size
    return size


def remove_written(paths):
    """Remove what a run wrote of ``paths`` beside the archive it could
    not move there, leaving a path that is None or cannot be removed.
    """
    for path in paths:
        if path is not None:
            with contextlib.suppress(OSError):
                os.remove(path)


class SoSCleaner(SoSComponent):
    """
    This function is designed to obfuscate potentially sensitive information
    from an sos report archive in a consistent and reproducible manner.

    It may either be invoked during the creation of a report by using the
    --clean option in the report command, or may be used on an already existing
    archive by way of 'sos clean'.

    The target of obfuscation are items such as IP addresses, MAC addresses,
    hostnames, usernames, and also keywords provided by users via the
    --keywords and/or --keyword-file options.

    Each archive is cleaned in two passes. The first reads every file, and
    every file's name, and collects the items found. The items that have no
    obfuscated value yet are then given one, all at once, and the second pass
    replaces every item with its value from that fixed mapping, so the
    cleaned archive does not depend on the order its files are read in. These
    mappings are saved locally so that future iterations will maintain the
    same consistent obfuscation pairing.

    An item the second pass matches that the first did not collect is left as
    written and counted as a miss. The number of misses per map is printed
    as a warning, logged, and recorded in the archive's entry in the cleaner
    section of the manifest, which is part of the report when cleaning is
    done by 'sos report --clean' or 'sos collect --clean'. The missed items
    are logged at debug level. The archive is still written, and the command
    then exits with status 3.

    A file that cannot be obfuscated is removed from the archive and named
    in a warning, which does not change the exit status. A node's report
    that cannot be obfuscated is left out of an archive from 'sos collect'
    and named in a warning; the rest is still written, and the command then
    exits with status 3.

    In the case of IP addresses, support is for IPv4 and IPv6 - effort is made
    to keep network topology intact so that later analysis is as accurate and
    easily understandable as possible. Obfuscated IPv4 networks are taken from
    100.0.0.0 through 223.255.255.255, keeping their prefix length. If an IPv4
    address is encountered that lies in no known network, a single address
    from 98.0.0.0/7 is used instead.

    For IPv6, an IPv4-mapped address, such as ::ffff:10.11.12.13, or
    ::ffff:a0b:c0d with its last 32 bits in hex, keeps its ::ffff: prefix,
    and the IPv4 address in it is obfuscated as any other.

    For hostnames, domains are obfuscated as whole units, leaving the TLD in
    place.

    For instance, 'example.com' may be obfuscated to 'obfuscateddomain0.com'
    and 'foo.example.com' may end up being 'obfuscateddomain1.com'.

    Users will be notified of a 'mapping' file that records all items and the
    obfuscated counterpart mapped to them for ease of reference later on. This
    file should be kept private.

    Unless --no-update is given, the --map-file is updated in rounds as the
    run gives out values: one for the items read before the first archive is
    scanned, one for each archive between its two passes, or one for all the
    nodes of a 'sos collect' archive, and one for each later step that needs
    a new value, such as an archive's obfuscated name.
    Each round holds a lock on FILE.lock, takes in the pairs other runs have
    written to FILE since, gives values to the items still without one, and
    writes FILE before releasing the lock. Runs sharing one mapping file
    therefore never give one value to two items, and an item both runs find
    gets one value. A run that waits more than ten seconds for the lock says
    so, naming the process holding it, and one that cannot take it within ten
    minutes fails.

    The nodes of an archive from 'sos collect' are all scanned before any is
    cleaned: each node's tarball is read once while --jobs processes scan
    its files, and one round gives the items of every node their values, in
    the order of the nodes' names, so an item one node holds is replaced in
    every node. The nodes are then cleaned two at a time: the next node is
    extracted while the current one is rewritten and packed, the --jobs
    worker processes shared between the two, and no more than two nodes are
    extracted at once. What is written is what cleaning them one after
    another writes, which --no-overlap does where the temporary directory
    has room for one extracted node only.

    With --dry-run, 'sos clean' finds the items and gives them values as a
    real run would, writes that mapping beside where the archive would go as
    <name>-proposed_map, and stops. Nothing in the target is changed, no
    archive is written, and the --map-file is neither locked nor updated. The
    proposed mapping loads through --map-file, and its dry_run entry lists
    the items the run would add to each map and where each was first seen.
    It holds every item found beside its value and should be kept private.

    If obfuscation cannot be completed, because a worker fails or the lock
    on the mapping file cannot be taken, no obfuscated archive is written
    and the command exits with status 4. 'sos report --clean' and 'sos
    collect --clean' do not package the report in that case either, and
    exit the same way. Status 3 means that something was written, with
    items left as collected in it or a node's report left out of it. A run
    canceled during obfuscation stops its workers and exits with status
    130, leaving its temporary directory in place and naming it. A SIGTERM
    at any point of the cleaning does the same, with status 143, as does a
    SIGHUP, which a dropped SSH session sends, unless the run ignores it,
    as one started with nohup does.

    A mapping file written by an earlier release of sos, one without a
    top-level 'format' marker, is not loaded. It is kept beside itself as
    FILE.<timestamp>.format1.bak, together with its cleaner_cache directory,
    a fresh mapping file is started, and a warning is printed. A file
    that cannot be parsed is kept as FILE.<timestamp>.malformed.bak in the
    same way, and an error naming the backup is printed. A run that
    does not write the mapping file, with --no-update or --dry-run, makes
    no backup. A file from a later release of sos is not loaded either,
    and is left as it is: the run goes on without updating it. A section
    a later release wrote in a newer version is left as it is, with a
    warning, and its map starts fresh, while the others are loaded and
    updated.
    """

    desc = "Obfuscate sensitive networking information in a report"

    arg_defaults = {
        'archive_type': 'auto',
        'domains': [],
        'disable_parsers': [],
        'dry_run': False,
        'skip_cleaning_files': [],
        'jobs': 4,
        'keywords': [],
        'keyword_file': None,
        'map_file': '/etc/sos/cleaner/default_mapping',
        'no_overlap': False,
        'no_update': False,
        'keep_binary_files': False,
        'target': '',
        'usernames': [],
        'treat_certificates': 'obfuscate',
        'strict_tokenisation': False
    }

    def __init__(self, parser=None, args=None, cmdline=None, in_place=False,
                 hook_commons=None):
        self.in_place = in_place
        # the root of the archive sos collect packs, in the directory it
        # cleans: left as it is, see rename_archive_root()
        self.own_root = (hook_commons or {}).get('own_root')
        # what collect undoes on the cluster, which a cancel, that ends the
        # process here, would otherwise leave: see exit_canceled()
        self.on_cancel = (hook_commons or {}).get('on_cancel')
        if not in_place:
            # we are running `sos clean` directly
            super().__init__(parser, args, cmdline)
            self.from_cmdline = True
            for logger in (self.soslog, self.ui_log):
                for handler in logger.handlers:
                    if getattr(handler, 'stream', None) in (sys.stdout,
                                                            sys.stderr):
                        quiet_when_unread(handler)
        else:
            # we are being hooked by either SoSReport or SoSCollector, don't
            # re-init everything as that will cause issues, but instead load
            # the needed bits from the calling component
            self.opts = hook_commons['options']
            self.tmpdir = hook_commons['tmpdir']
            self.sys_tmp = hook_commons['sys_tmp']
            self.policy = hook_commons['policy']
            self.manifest = hook_commons['manifest']
            self.from_cmdline = False
            # precede 'report -t' option above 'cleaner --jobs'
            if not hasattr(self.opts, 'jobs'):
                self.opts.jobs = self.opts.threads
            self.opts.archive_type = 'auto'
            self.soslog = logging.getLogger('sos')
            self.ui_log = logging.getLogger('sos_ui')
            # create the tmp subdir here to avoid a potential race condition
            # when obfuscating a SoSCollector run during archive extraction
            os.makedirs(os.path.join(self.tmpdir, 'cleaner'), exist_ok=True)

        try:
            self.review_parser_values()
            # a path that can be no mapping file stops the run here
            check_kind(self.opts.map_file)
        except Exception:
            if not in_place:
                self.cleanup()
            raise
        # the mapping file, its maps and the parsers, read by
        # _init_maps_and_parsers(): for sos clean, once the target is known
        # to be one, so that a run that stops before changes no file and
        # takes no lock
        self.map_file = None
        self.cleaner_mapping = {}
        self.parsers = []
        self.rounds = None
        self.context = None
        self.prep = None
        self.loaded_items = {}
        # the child processes at work on the archives being obfuscated
        self.children = Children()
        # the private map as execute() wrote it, (path, sections)
        self.private_map = None
        # the reports of a nested target that could not be obfuscated and
        # were left out of what was written
        self.left_out = []
        # files named as a nested archive's reports are that cannot be read
        self.unreadable_nodes = []
        # the names of the reports of a nested target left out before any
        # value was given, see incomplete_msg()
        self.unscanned = []
        # the reports of a nested target still there as collected, while
        # _replace_obfuscated_archives() puts their cleaned copies in
        self.unmoved = []
        # where what was cleaned is moved, once that starts: a directory
        # target is there once it is, see say_partly_cleaned()
        self.moved_to = None
        # the target, see set_target_path()
        self.main_archive = None
        # whether certificates are removed for want of openssl
        self.no_openssl = False
        os.umask(0o77)
        self.hash_name = self.policy.get_preferred_hash_name()

        self.cleaner_md = self.manifest.components.add_section('cleaner')
        self.archive_types = [
            SoSReportDirectory,
            SoSReportArchive,
            SoSCollectorDirectory,
            SoSCollectorArchive,
            InsightsArchive,
            # make sure these two are always last as they are fallbacks
            DataDirArchive,
            TarballArchive
        ]
        self.nested_archive = None
        if in_place:
            self._init_maps_and_parsers()

        self.log_info(
            f"Cleaner initialized. From cmdline: {self.from_cmdline}")

    def _init_maps_and_parsers(self):
        """Read the mapping file, taking its lock to do so, and build the
        parsers and their maps from it, the allocation rounds and the run's
        context. A file that cannot be loaded is backed up here, and what
        the maps could not load is said.

        :raises MappingLockError: when another run holds the lock too long
        """
        self.map_file = self.load_map_file()
        self.cleaner_mapping = self.map_file.sections
        parser_args = [
            self.cleaner_mapping,
            self.opts.skip_cleaning_files,
            self.opts.strict_tokenisation,
        ]

        enabled = list(parser_classes())
        for _parser in self.opts.disable_parsers:
            found = False
            for cls in enabled:
                # strip "SoS" and "Parser"
                parser_name = cls.__name__[3:-6].lower()
                if _parser.lower().strip() == parser_name:
                    self.log_info(f"Disabling parser: {parser_name}")
                    self.ui_log.warning(
                        f"Disabling the '{_parser}' parser.\n"
                        "Be aware that this may leave sensitive plain-text "
                        "data in the archive."
                    )
                    enabled.remove(cls)  # pylint: disable=W4701
                    found = True
                    break
            if not found:
                self.ui_log.warning(
                    f"Failing to disable an unknown parser '{_parser}'."
                )

        self.parsers = [cls(*parser_args) for cls in enabled]
        for _parser in self.parsers:
            _parser.take_options(self.opts)
        self.rounds = AllocationRounds(self.map_file, self.parsers,
                                       self.log_info, self.log_error)
        self.context = RunContext(
            RunOptions(jobs=self.opts.jobs,
                       quiet=getattr(self.opts, 'quiet', False),
                       dry_run=self.dry_run, tmpdir=self.tmpdir,
                       prep_options=self.opts,
                       console_shipped=self.in_place),
            self.parsers, self.rounds, self.children, self.cleaner_md,
            self.soslog, self.ui_log)
        self.prep = Prepping(self.context,
                             {parser_kind(cls) for cls in parser_classes()})
        self.prep.keep_items(self.prep.preppers())
        # what of each map the mapping file filled
        self.loaded_items = {parser.map_file_key:
                             set(parser.mapping.exported_items())
                             for parser in self.parsers}
        self.report_discarded_sections()
        self.report_shared_values()

    @property
    def results(self):
        """What the run's parts reported back, see ``RunResults``: none
        before the maps are read, see ``_init_maps_and_parsers()``."""
        if self.context is None:
            return RunResults()
        return self.context.results

    @property
    def dry_run(self):
        """True for ``sos clean --dry-run``: scan, allocate and write the
        proposed mapping, changing nothing else. Only ``sos clean`` reads
        the option; report's own ``--dry-run`` is not the cleaner's.
        """
        return not self.in_place and bool(self.opts.dry_run)

    @property
    def overlap(self):
        """Whether the nodes of a sos collect archive are cleaned two at a
        time, see ``ArchivePipeline``: unless --no-overlap says otherwise,
        which report does not define, and never in a dry run, which
        extracts no node.
        """
        return not self.dry_run and \
            not getattr(self.opts, 'no_overlap', False)

    def _fmt_log_msg(self, msg, caller=None):
        return cleaner_message(msg, caller)

    def log_debug(self, msg, caller=None):
        self.soslog.debug(self._fmt_log_msg(msg, caller))

    def log_info(self, msg, caller=None):
        self.soslog.info(self._fmt_log_msg(msg, caller))

    def log_error(self, msg, caller=None):
        self.soslog.error(self._fmt_log_msg(msg, caller))

    def ui_error(self, msg):
        """Print an error the user must see. ``--quiet`` leaves the UI log
        without a console handler, and the sos log then prints its errors
        to stderr, so under it the message goes there as well.
        """
        self.ui_log.error(msg)
        if self.opts.quiet:
            self.soslog.error(msg)

    @classmethod
    def display_help(cls, section):
        section.set_title("SoS Cleaner Detailed Help")
        section.add_text(cls.__doc__)

    def load_map_file(self):
        """Read the mapping file into a ``MapFile``.

        A missing or empty file starts a fresh mapping. A file written by a
        release before mapping format 2, or one that cannot be parsed, is
        backed up beside itself and not loaded, and the notice names both
        paths; a run that never writes the file leaves it as it is. A path
        that is there and is no regular file, as /dev/null, stops the run,
        ``--no-update`` or not, see ``check_kind()``.
        """
        explicit = self.opts.map_file != '/etc/sos/cleaner/default_mapping'
        check_kind(self.opts.map_file)
        if not os.path.exists(self.opts.map_file):
            if explicit:
                self.log_info(
                    f"Map file {os.path.basename(self.opts.map_file)} does "
                    "not exist, will not\nload any obfuscation mapping.")

        map_file = MapFile(self.opts.map_file, log=self._map_file_log,
                           explicit=explicit,
                           read_only=self.dry_run or self.opts.no_update)
        map_file.read(locked=True)
        return map_file

    def _map_file_log(self, level, msg):
        # the sos log names the file and its own by their base names, and so
        # does the console where its log ships, see log_text()
        logged = log_text(msg, os.path.realpath(self.opts.map_file))
        # a warning or an error reaches the console through the ui log,
        # whole, so that it names where a backup went; the sos log already
        # echoes its own there, so file it as info. Under --quiet the ui
        # log has no console, and the sos log says an error itself
        quiet = getattr(self.opts, 'quiet', False)
        if level == 'warning' or (level == 'error' and not quiet):
            getattr(self.ui_log, level)(logged if self.in_place else msg)
            level = 'info'
        getattr(self.soslog, level)(self._fmt_log_msg(logged))

    def report_discarded_sections(self):
        """Back the mapping file up once and say which sections the maps
        could not load, so the user knows those maps start fresh. This
        run's sections take their place in the file, but those a newer
        release wrote, which it carries as they are, see
        ``SoSMap.newer_section()``.
        """
        newer = [p for p in self.parsers if p.mapping.section_newer]
        if newer:
            detail = '; '.join(f"{p.map_file_key}: {p.mapping.section_error}"
                               for p in newer)
            self._map_file_log(
                'warning',
                f"Mapping file {self.map_file.path} holds sections a newer "
                f"release of sos wrote, which this one cannot read: "
                f"{detail}. Those maps start fresh, and this run's values "
                f"for them are not written to the file, which keeps the "
                f"sections as they are. What they alone hold is not looked "
                f"for, as keywords, domains or user names given in earlier "
                f"runs: give them again, as with --keywords."
            )
        discarded = [p for p in self.parsers if p.mapping.section_discarded]
        if not discarded:
            return
        detail = '; '.join(
            f"{p.map_file_key}: {p.mapping.section_error}" for p in discarded
        )
        if not self.map_file.matches_disk():
            # another run wrote the file since it was read: a backup now
            # would hold that run's file, not the sections that could not
            # be loaded, and the first round takes in what is there
            self._map_file_log(
                self.map_file.notice_level,
                f"These sections of mapping file {self.map_file.path} could "
                f"not be loaded and start fresh in this run; another run "
                f"has written the file since, and what it holds now is "
                f"taken in as the run goes on: {detail}"
            )
            return
        backup = self.map_file.backup('mismatch', move_cache=False)
        if backup is None:
            self._map_file_log(
                self.map_file.notice_level,
                f"These sections of mapping file {self.map_file.path} could "
                f"not be loaded and start fresh in this run, which leaves "
                f"the file as it is: {detail}"
            )
            return
        for parser in discarded:
            key = parser.map_file_key
            self.map_file.replaced[key] = self.map_file.section(key)
        self._map_file_log(
            self.map_file.notice_level,
            f"Mapping file {self.map_file.path} was backed up to {backup} "
            f"because these sections could not be loaded and start fresh, "
            f"and this run's take their place in it, so their obfuscation "
            f"will not correlate with earlier runs: {detail}"
        )

    def report_shared_values(self):
        """Say which sections of the mapping file give one value to more
        than one item, as a file edited by hand may, see
        ``SoSMap.shared_values()``: they are loaded as they are, and those
        items are written alike. The sections and how many such values
        each holds are named, but no item or value, as the log may ship in
        the archive.
        """
        shared = [(p.map_file_key, p.mapping.section_shared)
                  for p in self.parsers if p.mapping.section_shared]
        if not shared:
            return
        detail = '; '.join(f"{key}: {count} "
                           f"{'value' if count == 1 else 'values'}"
                           for key, count in shared)
        self._map_file_log(
            'warning',
            f"Mapping file {self.map_file.path} gives one value to more "
            f"than one item in these sections, which are loaded as they "
            f"are, so that those items are written alike: {detail}"
        )

    def print_disclaimer(self):
        """When we are directly running `sos clean`, rather than hooking into
        SoSCleaner via report or collect, print a disclaimer banner
        """
        msg = self._fmt_msg("""\
This command will attempt to obfuscate information that is generally \
considered to be potentially sensitive. Such information includes IP \
addresses, MAC addresses, domain names, and any user-provided keywords.

Note that this utility provides a best-effort approach to data obfuscation, \
but it does not guarantee that such obfuscation provides complete coverage of \
all such data in the archive, or that any obfuscation is provided to data that\
 does not fit the description above.

Users should review any resulting data and/or archives generated or processed \
by this utility for remaining sensitive content before being passed to a \
third party.
""")
        self.ui_log.info(f"\nsos clean (version {__version__})\n")
        self.ui_log.info(msg)
        if not self.opts.batch:
            try:
                input("\nPress ENTER to continue, or CTRL-C to quit.\n")
            except CleanerTerminated as err:
                # what sigterm_cancels() raises, a KeyboardInterrupt
                self.ui_log.info(f"\nExiting on {err.signal_name}")
                self.exit_before_cleaning(EXIT_TERMINATED)
            except KeyboardInterrupt:
                self.ui_log.info("\nExiting on user cancel")
                self.exit_before_cleaning(130)
            except Exception as e:
                self.exit_before_cleaning(1, e)

    @classmethod
    def add_parser_options(cls, parser):
        parser.usage = 'sos clean|mask TARGET [options]'
        clean_grp = parser.add_argument_group(
            'Cleaner/Masking Options',
            'These options control how data obfuscation is performed'
        )
        clean_grp.add_argument('target', metavar='TARGET',
                               help='The directory or archive to obfuscate')
        clean_grp.add_argument('--archive-type', default='auto',
                               choices=['auto', 'report', 'collect',
                                        'insights', 'data-dir', 'tarball'],
                               help=('Specify what kind of archive the target '
                                     'was generated as'))
        clean_grp.add_argument('--domains', action='extend', default=[],
                               help='List of domain names to obfuscate')
        clean_grp.add_argument('--disable-parsers', action='extend',
                               default=[], dest='disable_parsers',
                               help=('Disable specific parsers, so that those '
                                     'elements are not obfuscated'))
        clean_grp.add_argument('--dry-run', default=False,
                               action='store_true', dest='dry_run',
                               help=('Write the mapping obfuscation would '
                                     'use, without changing the target or '
                                     'updating the --map-file'))
        clean_grp.add_argument('--skip-cleaning-files', '--skip-masking-files',
                               action='extend', default=[],
                               dest='skip_cleaning_files',
                               help=('List of files to skip/ignore during '
                                     'cleaning. Globs are supported.'))
        clean_grp.add_argument('-j', '--jobs', default=4, type=_job_count,
                               help='Number of worker processes cleaning '
                                    'each archive')
        clean_grp.add_argument('--keywords', action='extend', default=[],
                               dest='keywords',
                               help='List of keywords to obfuscate')
        clean_grp.add_argument('--keyword-file', default=None,
                               dest='keyword_file',
                               help='Provide a file a keywords to obfuscate')
        clean_grp.add_argument('--map-file', dest='map_file',
                               default='/etc/sos/cleaner/default_mapping',
                               help=('Provide a previously generated mapping '
                                     'file for obfuscation'))
        clean_grp.add_argument('--no-overlap', dest='no_overlap',
                               default=False, action='store_true',
                               help='Clean the reports of a sos collect '
                                    'archive one at a time, with one '
                                    'extracted at once instead of two')
        clean_grp.add_argument('--no-update', dest='no_update', default=False,
                               action='store_true',
                               help='Do not update the --map-file with new '
                                    'mappings from this run')
        clean_grp.add_argument('--keep-binary-files', default=False,
                               action='store_true',
                               dest='keep_binary_files',
                               help='Keep unprocessable binary files in the '
                                    'archive instead of removing them')
        clean_grp.add_argument('--usernames', dest='usernames', default=[],
                               action='extend',
                               help='List of usernames to obfuscate')
        clean_grp.add_argument('--treat-certificates', default='obfuscate',
                               choices=['obfuscate', 'keep', 'remove'],
                               dest='treat_certificates',
                               help=TREAT_CERTIFICATES_HELP)
        clean_grp.add_argument('--strict-tokenisation', default=False,
                               action='store_true',
                               dest='strict_tokenisation',
                               help=(
                                   'Enforce more strict tokenisation that '
                                   'also respects URI encoding, terminal '
                                   'escape characters, and rsyslog special '
                                   'characters.'))

    def set_target_path(self, path):
        """For use by report and collect to set the TARGET option appropriately
        so that execute() can be called just as if we were running `sos clean`
        directly from the cmdline.
        """
        self.opts.target = path

    def inspect_target_archive(self):
        """The target path is not a directory, so inspect it for being an
        archive or an archive of archives.

        In the event the target path is not an archive, abort.
        """
        _arc = None
        if self.opts.archive_type != 'auto':
            check_type = self.opts.archive_type.replace('-', '_')
            for archive in self.archive_types:
                if archive.type_name == check_type:
                    _arc = archive(self.opts.target, self.tmpdir,
                                   self.opts.keep_binary_files,
                                   self.opts.treat_certificates)
        else:
            for arc in self.archive_types:
                if arc.check_is_type(self.opts.target):
                    _arc = arc(self.opts.target, self.tmpdir,
                               self.opts.keep_binary_files,
                               self.opts.treat_certificates)
                    break
        if not _arc:
            return
        _arc.read_only = self.dry_run
        self.main_archive = _arc
        self.report_paths.append(_arc)
        if _arc.is_nested:
            self.report_paths.extend(_arc.get_nested_archives())
            self.unreadable_nodes = _arc.get_unreadable_nodes()
            # We need to preserve the top level archive until all
            # nested archives are processed
            self.report_paths.remove(_arc)
            self.nested_archive = _arc
        if self.in_place and self.manifest is not None:
            _arc.given_manifest = self.manifest.get_json()
        if self.in_place and self.own_root:
            _arc.kept_dirs = (self.own_root,)
        if self.nested_archive:
            self.nested_archive.ui_name = self.nested_archive.description

    def review_parser_values(self):
        """Check any values passed to the parsers via the commandline:
        - Take --keywords, --usernames and --domains values without the
          space around them, as 'a, b' gives ' b', which would be found
          only after a space.
        - Have each parser's map check and settle the values that are its
          own, as the --domains values are the hostname map's, see
          ``SoSMap.review_options()``.
        - Convert --skip-cleaning-files from globs to regular expressions.
        - A --keyword-file that cannot be read, or read as text, would
          leave its keywords in the archive without a word said, so it is
          an error.
        """
        for opt in ('keywords', 'usernames', 'domains'):
            setattr(self.opts, opt, [value.strip() for value in
                                     getattr(self.opts, opt) if value.strip()])
        quiet = getattr(self.opts, 'quiet', False)
        for parser_cls in parser_classes():
            for line in parser_cls.map_class.review_options(self.opts):
                if not quiet:
                    print(line)
        if self.opts.keyword_file:
            try:
                read_keyword_file(self.opts.keyword_file)
            except OSError as err:
                raise Exception(
                    f"Cannot read --keyword-file {self.opts.keyword_file}: "
                    f"{err.strerror}"
                ) from err
            except UnicodeDecodeError as err:
                raise Exception(
                    f"Cannot read --keyword-file {self.opts.keyword_file}: "
                    f"byte {err.start} is not {err.encoding} text. The file "
                    "must be UTF-8, or UTF-16 or UTF-32 with a byte order "
                    "mark"
                ) from err
        self.opts.skip_cleaning_files = [fnmatch.translate(p) for p in
                                         self.opts.skip_cleaning_files]

    def execute(self):
        """SoSCleaner will begin by inspecting the TARGET option to determine
        if it is a directory, archive, or archive of archives.

        In the case of a directory, the default behavior will be to edit the
        data in place. For an archive will we unpack the archive, iterate
        over the contents, and then repack the archive. In the case of an
        archive of archives, such as one from SoSCollector, each archive will
        be unpacked, cleaned, and repacked, two of them at a time unless
        --no-overlap is given, and the final top-level archive will then be
        cleaned and repacked as well.

        If obfuscation can no longer be trusted, because a worker failed
        or the mapping file's lock could not be taken, nothing more is
        written to the mapping file and the error is raised to report or
        collect, which must not package what they have; `sos clean` exits
        with ``EXIT_FAILED`` without producing an archive.

        Report and collect do not package after any other error either, nor
        when no report could be obfuscated, which is raised to them as the
        same error.

        A SIGTERM or SIGHUP while this runs cancels the run, see
        ``sigterm_cancels()`` and ``exit_canceled()``.
        """
        try:
            with self.sigterm_cancels():
                return self._execute()
        except KeyboardInterrupt as err:
            # a CleanerTerminated for a SIGTERM or SIGHUP, or a Ctrl-C
            self.exit_canceled(err)
        except CleanerFatalError as err:
            with self.signals_held():
                self.stop_rounds()
                self.restore_targets()
                if self.in_place:
                    raise
                if isinstance(err, CleanerMoveError):
                    self.ui_error(f"\nUnable to write {self.opts.target}: "
                                  f"{err}\n{self.private_map_left()}")
                else:
                    self.ui_error(
                        f"\nUnable to obfuscate {self.opts.target}: {err}\n"
                        "The target was not fully obfuscated and no "
                        "obfuscated archive was written.\n"
                        f"{self.private_map_left()}"
                    )
                    self.say_partly_cleaned()
                self.cleanup()
                self._exit(EXIT_FAILED)
        except Exception:
            # whatever else stops the run, as a write to a console whose
            # reader is gone: a directory target gets back what it had
            with self.signals_held():
                self.stop_workers()
                self.stop_rounds()
                self.restore_targets()
                self.say_partly_cleaned()
                raise
        return None

    @contextlib.contextmanager
    def signals_held(self):
        """Hold, within this, the signals that stop a run, so that one sent
        while a failed run restores a directory target, and says so, does
        not stop that part way, as ``exit_canceled()`` ignores them. Report
        and collect, which handle them, take those sent once it ends. A run
        of sos clean itself, which ends as it leaves this, ignores them from
        then on, as ``exit_canceled()`` does. Only this thread holds them,
        the one thread of sos clean: where report runs another, one sent
        may still stop the restore.
        """
        held = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        was = signal.pthread_sigmask(signal.SIG_BLOCK, held)
        try:
            yield
        finally:
            if not self.in_place and \
                    threading.current_thread() is threading.main_thread():
                for signum in held:
                    signal.signal(signum, signal.SIG_IGN)
            signal.pthread_sigmask(signal.SIG_SETMASK, was)

    def restore_targets(self):
        """Give each directory target back the modes, times and owners its
        paths came with, see ``restore_tree()``, when the run stops before
        it would have, with no cleaned copy left in it, see
        ``FileEngine.remove_temps()``.
        """
        targets = [self.main_archive, self.nested_archive]
        # a collect's nodes are tarballs, though one moved into a collect
        # directory is gone from where it was found, and reads as none
        if self.nested_archive is None:
            targets.extend(getattr(self, 'report_paths', None) or [])
        seen = set()
        for archive in targets:
            if archive is None or archive.is_tarfile or id(archive) in seen:
                continue
            seen.add(id(archive))
            try:
                left = archive.engine.remove_temps()
                if left:
                    self.log_debug(
                        f"Removed {left} cleaned "
                        f"{'copy' if left == 1 else 'copies'} left in "
                        f"{archive.archive_name}")
                self.restore_tree(archive)
            except Exception as err:
                self.log_debug(f"Could not restore {archive.archive_name}: "
                               f"{error_text(err)}")

    def say_partly_cleaned(self):
        """Say that a directory target the run stopped on is changed where
        it is and only partly cleaned, and how to finish it: by the path it
        was moved to, once it is there.
        """
        if not self.results.changed_in_place or self.in_place:
            return
        where = self.opts.target
        if self.moved_to is not None and os.path.isdir(self.moved_to):
            where = self.moved_to
        msg = f"{where} was changed in place and is only partly cleaned. "
        if self.opts.no_update:
            msg += ("As --no-update was given, the values it was given are "
                    "in no mapping file: restore it from a copy, if there "
                    "is one, before cleaning it again.")
        else:
            msg += ("Run sos clean on it again with --map-file "
                    f"{self.opts.map_file} to finish cleaning it.")
        self.ui_error(msg)

    def private_map_left(self):
        """A line naming the private map the run wrote before it failed,
        which is left where it is, or '' where it wrote none.
        """
        if self.private_map is None or \
                not os.path.exists(self.private_map[0]):
            return ''
        return (f"A mapping of obfuscated elements was left at "
                f"{self.private_map[0]}; keep it private.\n")

    def get_exit_handler(self):
        """sos clean exits with EXIT_TERMINATED on a SIGTERM, from the
        start of the run, where sos exits with status 0; while it cleans,
        see ``sigterm_cancels()``.
        """
        def exit_handler(signum, frame):  # pylint: disable=unused-argument
            self.exit_process = True
            self._exit(EXIT_TERMINATED)
        return exit_handler

    @contextlib.contextmanager
    def sigterm_cancels(self):
        """Turn a SIGTERM into ``CleanerTerminated`` around the block, so
        the run stops its workers as it does on Ctrl-C, and a SIGHUP, as a
        dropped SSH session sends, unless the run ignores it, as one
        started with nohup does. A signal handler can only be set from the
        main thread; elsewhere this does nothing.
        """
        if threading.current_thread() is not threading.main_thread():
            yield
            return

        def crash_override(signum, frame):  # pylint: disable=W0613
            raise CleanerTerminated(signal.Signals(signum).name)

        signums = [signal.SIGTERM]
        if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
            signums.append(signal.SIGHUP)
        previous = {signum: signal.signal(signum, crash_override)
                    for signum in signums}
        try:
            yield
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def exit_canceled(self, err):
        """Stop every worker, write nothing more, and exit with status 130
        for a cancel, or EXIT_TERMINATED for a SIGTERM, naming the tmp dir,
        which is left in place.
        """
        if threading.current_thread() is threading.main_thread():
            # another signal would stop the restore, and what is said
            # after it, part way
            for tanker in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(tanker, signal.SIG_IGN)
        # a signal sent to this process alone does not reach the workers
        self.stop_workers()
        self.stop_rounds()
        self.restore_targets()
        if self.on_cancel is not None:
            # with the signals ignored, and it may take a minute
            self.ui_log.info("\nRemoving what sos collect made on the "
                             "cluster...")
            try:
                self.on_cancel()
            except Exception as in_a_jam:
                self.ui_log.warning(
                    f"WARNING: what sos collect made on the cluster could "
                    f"not all be removed: {error_text(in_a_jam)}")
        terminated = isinstance(err, CleanerTerminated)
        why = err.signal_name if terminated else 'user cancel'
        if self.rounds is None and not self.in_place:
            # stopped before the maps were read, as while waiting for the
            # mapping file's lock: nothing was cleaned, and what was
            # extracted, as collected, goes with the temporary directory
            self.ui_error(f"\nExiting on {why}")
            self.cleanup()
            os._exit(EXIT_TERMINATED if terminated else 130)
        self.ui_error(
            f"\nExiting on {why}. "
            f"The temporary directory {self.tmpdir} was left in place and "
            f"may hold data that has not been obfuscated."
        )
        if self.unmoved and not self.nested_archive.is_tarfile:
            self.ui_error(
                f"{self.opts.target} holds these as collected; their "
                f"cleaned copies are only in the temporary directory:"
                + ''.join(f"\n\t{os.path.basename(arc.archive_path)}: "
                          f"{arc.final_archive_path}"
                          for arc in self.unmoved))
        self.say_partly_cleaned()
        os._exit(EXIT_TERMINATED if terminated else 130)

    def exit_before_cleaning(self, status, msg=None):
        """Exit a run of sos clean that stops before it cleans anything,
        with its temporary directory, which holds nothing but what was
        extracted, as it was collected. Report and collect, whose directory
        it is, remove it themselves.
        """
        if not self.in_place:
            self.cleanup()
        self._exit(status, msg)

    def read_maps_for_target(self):
        """Read the maps for the target sos clean found, see
        ``_init_maps_and_parsers()``. A lock another run holds too long
        ends the run with ``EXIT_FAILED`` before anything is changed.
        """
        try:
            self._init_maps_and_parsers()
        except MappingLockError as logjam:
            self.ui_error(f"\nUnable to obfuscate {self.opts.target}: "
                          f"{logjam}\nNothing was changed.\n")
            self.exit_before_cleaning(EXIT_FAILED)

    def _execute(self):
        """The body of execute(), which handles fatal errors."""
        self.opts.target = self.opts.target.rstrip('/')
        if os.path.islink(self.opts.target) and \
                os.path.isdir(self.opts.target):
            # the directory a link names is cleaned, named and moved, not
            # the link, which may name it from where the link is
            self.opts.target = os.path.realpath(self.opts.target)
        self.arc_name = self.opts.target.split('/')[-1].split('.tar')[0]
        if self.from_cmdline:
            self.print_disclaimer()
        self.report_paths = []
        if not os.path.exists(self.opts.target):
            self.ui_error("Invalid target: no such file or directory "
                          f"{self.opts.target}")
            self.exit_before_cleaning(1)
        if os.path.isdir(self.opts.target) and \
                not os.access(self.opts.target, os.R_OK | os.X_OK):
            self.ui_error("Invalid target: permission denied reading "
                          f"directory {self.opts.target}")
            self.exit_before_cleaning(1)

        if self.opts.treat_certificates == "obfuscate" and \
                not is_executable("openssl"):
            # before the archives are made, whose engines take it
            self.opts.treat_certificates = "remove"
            self.no_openssl = True
        self.inspect_target_archive()

        if not self.report_paths:
            self.ui_error("No valid archives or directories found\n")
            self.exit_before_cleaning(1)
        if self.map_file is None:
            self.read_maps_for_target()

        # we have at least one valid target to obfuscate
        results = self.results
        results.completed_reports = []

        # Optimize single-archive cleaning: extract once before prepping
        # instead of using tarfile.extractfile() for each file during prep,
        # then extracting the full archive again during obfuscation.
        # Multi-archive (sos-collect) keeps original prep-before-extract
        # behavior for cross-archive obfuscation consistency.
        single_tarball = (len(self.report_paths) == 1
                          and self.report_paths[0].is_tarfile
                          and not self.nested_archive)
        if single_tarball:
            self.log_debug("Single tarball detected, extracting before prep.")
            self.report_paths[0].extract()
        for archive in self.report_paths:
            if not archive.is_tarfile:
                # its files made readable before prep reads them, as a
                # tarball's are as it is extracted
                archive.extract()

        if self.nested_archive:
            self.prep.read_ahead(self.report_paths)
        self.start_allocation()
        self.prep.preload(self.report_paths, self.nested_archive)
        self.main_archive.engine.parsers = self.parsers
        if self.nested_archive:
            self.prep.end_read_ahead(self.report_paths)
        self.generate_parser_item_regexes()
        self.obfuscate_report_paths()
        if self.dry_run:
            return self.end_dry_run()

        if not results.completed_reports:
            if self.in_place:
                # report and collect have nothing they may package
                raise CleanerFatalError(
                    "no report could be obfuscated"
                    + ''.join(f"\n\t{crash}"
                              for crash in results.report_errors))
            self.ui_error("No reports obfuscated, aborting...\n")
            # a directory target given up may have been changed where it is
            self.restore_targets()
            self.say_partly_cleaned()
            # with whatever was extracted, which is not obfuscated
            self.cleanup()
            self._exit(EXIT_FAILED)

        _map = self.rounds.mapping_dict()
        map_path = self.write_map_for_archive(_map)
        self.write_stats_to_manifest()

        if self.in_place:
            self.restore_tree(self.main_archive)
            self.say_obfuscated(results)
            arc_paths = [a.final_archive_path
                         for a in results.completed_reports]
            return map_path, arc_paths

        final_path = None
        chksum_path = None
        if self.nested_archive:
            arc_path = self.rebuild_nested_archive()
            arc_name = self.beside_target(os.path.basename(arc_path))
            # a collect directory stays where it is
            self.restore_tree(self.nested_archive)
        else:
            arc = results.completed_reports[0]
            arc_path = arc.final_archive_path
            # a tarball is packed under its top directory's obfuscated name,
            # and a value obfuscated again may be another item's, as when a
            # real host is named 'host0': a directory keeps its own name
            arc_name = os.path.basename(arc_path)
            if arc_path == arc.archive_path:
                arc_name = self.obfuscate_string(arc_name)
            else:
                arc_name = self.beside_target(arc_name)
            checksum = self.get_new_checksum(arc.final_archive_path)
            if checksum is not None:
                chksum_path = os.path.join(self.sys_tmp,
                                           f"{arc_name}.{self.hash_name}")
                try:
                    write_whole(chksum_path, checksum)
                except OSError as err:
                    raise CleanerMoveError(
                        f"the checksum of the obfuscated archive could not "
                        f"be written to {chksum_path}: {err}") from err
            try:
                self.write_cleaner_log()
            except CleanerMoveError as err:
                if chksum_path is not None:
                    with contextlib.suppress(OSError):
                        os.remove(chksum_path)
                if os.path.isdir(arc_path):
                    raise CleanerMoveError(
                        f"{arc_path} is obfuscated where it is, but {err}"
                    ) from err
                raise

        final_path = os.path.join(self.sys_tmp, arc_name)
        if os.path.isdir(arc_path) or os.path.isdir(final_path):
            # never into a directory there already, as an earlier clean of
            # the same directory leaves one, which would hold this one's
            final_path = free_path(self.sys_tmp,
                                   os.path.basename(final_path))
        # what was written beside the archive goes, should it not be
        written = (chksum_path, self._log_beside())
        # commits what was obfuscated after the maps were written, the
        # archive names included
        try:
            self.finalize(say_not_updated=False)
        except Exception:
            remove_written(written)
            raise
        self.moved_to = final_path
        try:
            left = move_out(arc_path, final_path)
        except OSError as err:
            self.say_map_not_updated()
            remove_written(written)
            if os.path.isdir(arc_path):
                raise CleanerMoveError(
                    f"{arc_path} is obfuscated where it is, but could not "
                    f"be moved to {final_path}: {err}") from err
            raise CleanerMoveError(
                f"the obfuscated archive could not be moved to "
                f"{final_path}: {err}") from err
        if left is not None:
            self.ui_log.warning(
                f"WARNING: {arc_path} was copied to {final_path}, but could "
                f"not be removed: {left}")
        if os.path.isdir(final_path):
            # a directory target, written where it was moved
            self.restore_tree(results.completed_reports[0], final_path)
        arcstat = os.stat(final_path)
        size = tree_size(final_path) if os.path.isdir(final_path) \
            else arcstat.st_size

        # while these messages won't be included in the log file in the archive
        # some facilities, such as our avocado test suite, will sometimes not
        # capture print() output, so leverage the ui_log to print to console
        self.say_obfuscated(results)
        if map_path is not None:
            self.ui_log.info(
                f"A mapping of obfuscated elements is available at\n\t"
                f"{map_path}")
        if os.path.exists(self.log_name):
            self.ui_log.info(
                f"The log of the run is available at\n\t{self.log_name}")
        self.ui_log.info(
            f"\nThe obfuscated archive is available at\n\t{final_path}\n"
        )

        self.ui_log.info(f"\tSize\t{get_human_readable(size)}")
        try:
            owner = getpwuid(arcstat.st_uid).pw_name
        except KeyError:
            owner = f"(unknown UID {arcstat.st_uid})"
        self.ui_log.info(f"\tOwner\t{owner}\n")
        if self.incomplete:
            self.ui_log.info(
                "Review what the log names before you send the obfuscated\n"
                "archive to your support representative, and keep the\n"
                "mapping file, the log and this output private.")
        else:
            self.ui_log.info(
                "Please send the obfuscated archive to your support\n"
                "representative and keep the mapping file, the log and this\n"
                "output private.")
        self.say_map_not_updated()

        if self.incomplete:
            # said before cleanup() closes the logs
            self.ui_error(f"\n{self.incomplete_msg()}")
        self.cleanup()
        if self.incomplete:
            self._exit(EXIT_INCOMPLETE)
        return None

    @property
    def incomplete(self):
        """Whether what was written falls short of the target obfuscated in
        full: pass two left items as written, an item could not be given a
        value, a directory kept a name that was to be obfuscated, or a
        report of a nested target was left out. The command then exits with
        ``EXIT_INCOMPLETE``. A file removed because it could not be
        obfuscated is warned of and does not count: the cleaner removes
        what it cannot obfuscate as a matter of course.
        """
        return bool(self.results.missed or self.results.unrenamed or
                    self.left_out or self.unallocated)

    @property
    def unallocated(self):
        """The items a map could not give a value, which are left as
        written wherever they stand: ``{item: why}``.
        """
        found = {}
        for parser in self.parsers:
            found.update(parser.mapping.unallocated)
        return found

    @property
    def log_name(self):
        """The log that names what an incomplete run left as written: the
        one written beside the obfuscated archive, named after its
        obfuscated name, as its own lines name the archive as it was
        given; or, cleaned in place, the report's own."""
        if self.in_place:
            return os.path.join('sos_logs', 'sos.log')
        return self._log_beside()

    def beside_target(self, name):
        """``name``, the obfuscated archive's, or where that is the name of
        the target in the tmp dir, as a tarball sos clean wrote there and
        is given again has, the first name free there with -1, -2 and so
        on before its '.tar': the archive given is never written over.
        """
        try:
            if not os.path.samefile(os.path.join(self.sys_tmp, name),
                                    self.opts.target):
                return name
        except OSError:
            return name
        stem, dot, ext = name.partition('.tar')
        taken = 1
        while os.path.lexists(os.path.join(self.sys_tmp,
                                           f"{stem}-{taken}{dot}{ext}")):
            taken += 1
        return f"{stem}-{taken}{dot}{ext}"

    def _log_beside(self):
        """Where ``write_cleaner_log()`` writes the log of a run from the
        command line."""
        return os.path.join(
            self.sys_tmp,
            f"{self.obfuscate_string(self.arc_name)}-obfuscation.log")

    def missed_files_msg(self):
        """Where to look for the files pass two left items in."""
        count = self.results.missed_files
        said = ("There is 1 file" if count == 1 else
                f"There are {count} files")
        if self.in_place:
            return (f"{said} with incomplete obfuscations. See {self.log_name}"
                    f" in the archive for details.")
        return (f"{said} with incomplete obfuscations. See {self.log_name} "
                f"for details, and keep it private, as the mapping file: it "
                f"names the archive as it was given.")

    def incomplete_msg(self):
        """What to say on exit about what ``incomplete`` found."""
        said = []
        results = self.results
        if self.left_out:
            unscanned = ''
            if self.unscanned:
                one = len(self.unscanned) == 1
                unscanned = (
                    f" Values were given without what could not be read of "
                    f"{', '.join(self.unscanned)}, so a name or address that "
                    f"only {'it writes' if one else 'they write'} in full "
                    f"may remain in the other reports and in the collect's "
                    f"own files.")
            total = len(self.report_paths) + len(self.unreadable_nodes)
            one = len(self.left_out) == 1
            said.append(
                f"{len(self.left_out)} of {total} "
                f"{'report' if total == 1 else 'reports'} could not be "
                f"obfuscated and {'was' if one else 'were'} left out of what "
                f"was written: {', '.join(self.left_out)}.{unscanned}")
        if results.missed:
            one = results.missed == 1
            it, its = ('it', 'it was') if one else ('them', 'they were')
            a_little_more = ''
            if self.rounds.file_updated:
                a_little_more = (
                    f" A second run with the same mapping file may replace "
                    f"{it}, as that run knows from the start what this one "
                    f"gave values to.")
            said.append(
                f"{results.missed} {'item was' if one else 'items were'} "
                f"found only by the second pass and left as written in what "
                f"was obfuscated. {'It is' if one else 'They are'} counted "
                f"per map in the warnings above, the files {its} left in "
                f"are named in {self.log_name}, and "
                f"{'the item is' if one else 'the items are'} listed there "
                f"at debug level (-v).{a_little_more}")
        if results.unrenamed:
            said.append(f"{unrenamed_text(results.unrenamed)}. "
                        f"{'It is' if results.unrenamed == 1 else 'They are'} "
                        f"listed in the log at debug level (-v).")
        if self.unallocated:
            pump = sorted(self.unallocated)
            named = ', '.join(pump[:10]) + (', ...' if len(pump) > 10
                                            else '')
            one = len(pump) == 1
            said.append(
                f"{len(pump)} {'item' if one else 'items'} could not be "
                f"given an obfuscated value and {'was' if one else 'were'} "
                f"left as written wherever "
                f"{'it stands' if one else 'they stand'}: {named}. Why is "
                f"in the log at debug level (-v).")
        return '\n'.join(said)

    def rebuild_nested_archive(self):
        """Handles repacking the nested tarball, now containing only obfuscated
        copies of the reports, log files, manifest, etc...
        """
        # we have an archive of archives, so repack the obfuscated tarball,
        # under an obfuscated top directory as the tarball's own name is,
        # which a collect cleaned before ends with already
        arc_name = self.obfuscate_string(self.arc_name)
        if not arc_name.endswith('-obfuscated'):
            arc_name += '-obfuscated'
        self.setup_archive(name=arc_name)
        # what another host collected: no file of this one is its source
        self.archive.ledger = self.context.dress_ledger(
            self.nested_archive.ledger)
        self.archive.stat_host = False
        for archive in self.results.completed_reports:
            arc_dest = archive.final_archive_path.split('/')[-1]
            checksum = self.get_new_checksum(archive.final_archive_path)
            if checksum is not None:
                dname = f"checksums/{arc_dest}.{self.hash_name}"
                self.archive.add_string(checksum, dest=dname)
        # the collect's own files, as a directory target, stay where they
        # are; an extraction of ours goes as it is copied
        ours = self.nested_archive.is_tarfile
        for dirn, dirs, files in os.walk(
                self.nested_archive.extracted_path,
                onerror=self.nested_archive.note_unlisted):
            # a link to a directory is listed with the directories
            links = [name for name in dirs
                     if os.path.islink(os.path.join(dirn, name))]
            for filename in files + links:
                fname = os.path.join(dirn, filename)
                dname = os.path.relpath(
                    fname, self.nested_archive.extracted_path)
                if is_node_checksum(dname):
                    # of a node's report as collected, which a directory
                    # target no longer holds either: the report, cleaned,
                    # was given one above
                    with contextlib.suppress(OSError):
                        os.remove(fname)
                    continue
                self._add_to_archive(fname, dname)
                if ours:
                    # remove it now so we don't balloon our fs space needs
                    os.remove(fname)
        # a directory that could not be listed would be left out of it
        self.nested_archive.drop_unlisted()
        self.write_cleaner_log(archive=True)
        self.archive.xz_threads = max(self.opts.jobs, 1)
        try:
            return self.archive.finalize(self.opts.compression_type,
                                         strict=True)
        except Exception as err:
            with contextlib.suppress(OSError):
                os.remove(self.archive.name())
            raise CleanerFatalError(
                f"could not write {os.path.basename(self.archive.name())}: "
                f"{error_text(err)}") from err

    def _add_to_archive(self, path, dest):
        """Copy ``path`` into the archive being built, as ``dest``, and a
        link as a link, to where it points, whether anything is there or
        not. A FIFO is made anew, as ``_copy_member()`` makes one, and a
        socket or device node is left out. A copy that fails ends the run:
        the archive would be written without the file, and with a node's
        report cut short, as complete.
        """
        try:
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                link = self.archive.check_path(dest, P_LINK)
                if link:
                    os.symlink(os.readlink(path), link)
            elif stat.S_ISFIFO(mode):
                fifo = self.archive.check_path(dest, P_FILE)
                if fifo:
                    os.mkfifo(fifo)
                    shutil.copystat(path, fifo)
            elif stat.S_ISREG(mode):
                self.archive.add_file(path, dest=dest, strict=True)
        except OSError as err:
            raise CleanerFatalError(
                f"could not copy {dest} into the obfuscated archive: "
                f"{err.strerror or type(err).__name__}") from err

    def start_allocation(self):
        """From here on this run gives out values, in the parent process
        only, and until ``finalize()``. Where the run is to update the
        mapping file, each is given inside a round on that file, see
        ``AllocationRounds.locked()``; not where reading it found the file
        is one this run must leave as it is, which it said already.
        """
        self.rounds.start(bool(self.opts.map_file and not self.opts.no_update
                               and not self.dry_run
                               and not self.map_file.read_only))

    def stop_rounds(self):
        """Stop the allocation rounds, see ``AllocationRounds.stop()``,
        once there are any: a run of sos clean reads its maps once its
        target is found, see ``_init_maps_and_parsers()``.
        """
        if self.rounds is not None:
            self.rounds.stop()

    def stop_workers(self):
        """Stop every child process still running, see
        ``Children.stop()``.
        """
        self.children.stop()

    def finalize(self, say_not_updated=True):
        """Commit a round still open, and rewrite the private map if
        anything was allocated after execute() wrote it, such as names
        first seen in sos.log, the manifest or an archive name. Report,
        collect and clean call this last; calling it again does nothing,
        and neither does calling it after a fatal error or a cancel.

        :param say_not_updated: Whether to say here, at the end, that the
                                mapping file was not updated, see
                                ``say_map_not_updated()``; sos clean says
                                it after its closing lines
        :type say_not_updated:  ``bool``
        """
        if self.rounds is None or not self.rounds.started:
            return
        try:
            self.rounds.close()
            _map = self.rounds.mapping_dict()
            if self.private_map and self.private_map[1] != _map:
                self.rewrite_private_map(_map)
        finally:
            self.rounds.stop()
        if say_not_updated:
            self.say_map_not_updated()

    def say_map_not_updated(self):
        """Say, last, that the mapping file was not updated, where the
        rounds gave up on a file the user named or on what another run
        wrote: only the log says it when it happens.
        """
        if self.rounds.gave_up is not None and \
                (self.rounds.refused or self.map_file.explicit):
            self.ui_log.warning(self.map_not_updated_msg())

    def say_obfuscated(self, results):
        """Say how many reports were obfuscated, and whether in full, once
        what the run writes after its passes is written: a write that fails
        then ends the run before it says so.
        """
        done = len(results.completed_reports)
        reports = f"{done} {'report' if done == 1 else 'reports'}"
        if self.incomplete:
            self.ui_log.info(f"\nObfuscated {reports}; the obfuscation is "
                             f"INCOMPLETE")
            if results.missed_files:
                self.ui_log.info(self.missed_files_msg())
            self.ui_log.info('')
        else:
            self.ui_log.info(f"\nSuccessfully obfuscated {reports}\n")

    def map_not_updated_msg(self):
        """What a run whose rounds gave up says at its end, see
        ``AllocationRounds._give_up()``: its values are not in the mapping
        file, and runs made with the file may give them to other items. A
        run that refused what another run wrote is cured by a run after
        that one. An error of the system, as a full disk, is named as it
        is, as the file could otherwise be written.
        """
        rounds = self.rounds
        failure = rounds.gave_up
        if rounds.refused:
            why = "it holds entries of another run this run cannot take in"
        elif isinstance(failure, OSError) and system_failure(failure):
            why = (f"updating it failed: "
                   f"{failure.strerror or os.strerror(failure.errno)}")
        else:
            why = f"it could not be locked or written: {failure}"
        msg = (f"WARNING: The mapping file {self.map_file.path} was not "
               f"updated with this run's values, as {why}. Later runs with "
               f"it may give the same values to other items, so this "
               f"archive's values may not match those of archives made "
               f"with it.")
        if rounds.refused:
            plague_cure = ("Clean the original report again once the other "
                           "run has finished.")
            msg = f"{msg} {plague_cure}"
        return msg

    def rewrite_private_map(self, _map):
        """Write the private map again with what was allocated after
        execute() wrote it. The archive is written by now, so a failure is
        logged as write_map_for_archive() logs one, and the archive stands:
        the earlier private map is left as it was.
        """
        try:
            self.write_map_to_file(_map, self.private_map[0])
            self.private_map = (self.private_map[0], _map)
        except CleanerFatalError:
            raise
        except Exception as err:
            self.log_error(f"Could not rewrite private map file "
                           f"{os.path.basename(self.private_map[0])}: "
                           f"{error_text(err)}")

    def write_map_to_file(self, _map, path):
        """Write the mapping to a file on disk that is in the same location as
        the final archive(s).
        """
        return self.map_file.write(_map, path)

    def write_map_for_archive(self, _map):
        try:
            map_path = os.path.join(
                self.sys_tmp,
                self.obfuscate_string(f"{self.arc_name}-private_map")
            )
            path = self.write_map_to_file(_map, map_path)
            self.private_map = (path, _map)
            return path
        except CleanerFatalError:
            raise
        except Exception as err:
            self.log_error(f"Could not write private map file: "
                           f"{error_text(err)}")
            if not self.in_place:
                self.ui_log.warning(
                    f"WARNING: No mapping of obfuscated elements was "
                    f"written: {err}")
            return None

    def write_cleaner_log(self, archive=False):
        """When invoked via the command line, the logging from SoSCleaner will
        not be added to the archive(s) it processes, so we need to write it
        separately to disk, and, if ``archive``, cleaned, into the archive
        as well, and beside it as cleaned.

        :raises CleanerMoveError: when it could not be written beside the
                                  archive; nothing of it is left there
        :raises CleanerFatalError: when the log could not be obfuscated
        """
        log_name = self._log_beside()
        self.sos_log_file.seek(0)
        text = self.sos_log_file.read()
        if archive:
            # cleaned under the name it has in the archive
            cleaned = os.path.join(self.tmpdir, 'cleaner.log')
            with open(cleaned, 'w', encoding='utf-8') as logfile:
                # as the rebuilt archive is named in it
                logfile.write(text.replace(os.path.join(self.tmpdir, ''),
                                           ''))
            self.obfuscate_file(cleaned)
            if not os.path.exists(cleaned):
                raise CleanerFatalError(
                    "the log of the run could not be obfuscated, so it "
                    "cannot be written into the archive or beside it")
            with open(cleaned, 'rb') as logfile:
                text = logfile.read()
            self._add_to_archive(cleaned, "sos_logs/cleaner.log")
        try:
            write_whole(log_name, text)
        except OSError as err:
            raise CleanerMoveError(
                f"the log of the run could not be written to {log_name}: "
                f"{err}") from err

    def get_new_checksum(self, archive_path):
        """Calculate a new checksum for the obfuscated archive, as the previous
        checksum will no longer be valid
        """
        try:
            hash_size = 1024**2  # Hash 1MiB of content at a time.
            with open(archive_path, 'rb') as archive_fp:
                digest = hashlib.new(self.hash_name)
                while True:
                    hashdata = archive_fp.read(hash_size)
                    if not hashdata:
                        break
                    digest.update(hashdata)
                return digest.hexdigest() + '\n'
        except Exception as err:
            self.log_debug(f"Could not generate new checksum: "
                           f"{error_text(err)}")
        return None

    def obfuscate_report_paths(self):
        """Perform the obfuscation for each archive or sos directory discovered
        during setup.

        The files of an archive are handled by self.opts.jobs worker
        processes. Archives are handled one at a time, unless they are
        the nodes of a sos collect archive and ``overlap`` is set: those
        go two at a time, the workers shared between them. The nodes of a
        collect archive and its own files are scanned first and given
        their values in one round, see ``CollectScan``, and the files of
        the collect archive itself are cleaned last.
        """
        try:
            piped = self.overlap and len(self.report_paths) > 1
            within = 'two archives' if piped else 'one archive'
            found = len(self.report_paths)
            # as many as there are workers, one at the least
            jobs = self.context.options.jobs
            msg = (
                f"Found {found} total "
                f"{'report' if found == 1 else 'reports'} to "
                f"{'scan' if self.dry_run else 'obfuscate'}, processing up "
                f"to\n{jobs} {'file' if jobs == 1 else 'files'} "
                f"concurrently within {within}.\n"
            )
            self.ui_log.info(msg)
            if self.opts.keep_binary_files and not self.dry_run:
                self.ui_log.warning(
                    "WARNING: binary files that potentially contain "
                    "sensitive information will NOT be\n"
                    "removed from the final archive.\n"
                )
            if self.no_openssl:
                self.ui_log.warning(
                    "WARNING: No `openssl` command available. Replacing\n"
                    "`--treat-certificates` from `obfuscate` to `remove`."
                )
            if self.dry_run:
                # there is no final archive to warn about
                pass
            elif self.opts.treat_certificates == "obfuscate":
                self.ui_log.warning(
                    "WARNING: certificate files that potentially contain "
                    "sensitive information will\n"
                    "be CONVERTED to text and OBFUSCATED in the final "
                    "archive.\n"
                )
            elif self.opts.treat_certificates == "keep":
                self.ui_log.warning(
                    "WARNING: certificate files that potentially contain "
                    "sensitive information will\n"
                    "be KEPT in the final archive as is.\n"
                )
            elif self.opts.treat_certificates == "remove":
                self.ui_log.warning(
                    "WARNING: certificate files that potentially contain "
                    "sensitive information will\n"
                    "be REMOVED in the final archive.\n"
                )
            at_once = NODE_LIMIT if piped else 1
            scan = None
            if self.nested_archive:
                # --no-overlap holds one node at a time in pass one too
                lauren_murphy = getattr(self.opts, 'no_overlap', False)
                scan = CollectScan(
                    self.context, self.report_paths, self.nested_archive,
                    0 if self.dry_run else at_once,
                    unreadable=self.unreadable_nodes,
                    readers=1 if lauren_murphy else None,
                    one_node=lauren_murphy)
                scan.run()
                self.unscanned = sorted(
                    os.path.basename(path) for path in self.unreadable_nodes
                    + [arc.archive_path for arc in scan.failed])
                # by the name each was collected under, where the manifest
                # names no node
                self.prep.name_left_out(
                    self.nested_archive,
                    sorted(arc.archive_path for arc in scan.failed))
                scan.allocate()
            self.clean_archives(self.report_paths, at_once, scan)
            # finally, obfuscate the nested archive if one exists
            if self.nested_archive:
                if not self.dry_run:
                    if not self.results.completed_reports:
                        # nothing is moved, removed or cleaned: execute()
                        # fails the run with each report where it was
                        return
                    self._drop_failed_archives()
                    self._replace_obfuscated_archives()
                self.clean_archives([self.nested_archive], 1, scan)
        except KeyboardInterrupt as err:
            self.exit_canceled(err)

    def clean_archives(self, archives, at_once, scan=None):
        """Clean ``archives`` in order, or in a dry run scan them, with up
        to ``at_once`` of them extracted at one time, see
        ``ArchivePipeline``. Those ``scan``, a ``CollectScan``, scanned
        are cleaned with what it found.
        """
        ArchivePipeline(self.context, archives, at_once, scan,
                        outer=self.nested_archive).run()

    def _keep_left_out(self, path, kept_dir):
        """Move the report at ``path``, left out, into ``kept_dir`` as it
        was collected, and give where it went."""
        rel = os.path.relpath(path, self.nested_archive.extracted_path)
        moved = shutil.move(path, kept_dir)
        # without the owner bits this run added to read it, which a copy
        # to another file system needs
        ledger = self.nested_archive.ledger
        if ledger is not None:
            ledger.restore_one(moved, rel)
        return os.path.join(kept_dir, os.path.basename(path))

    @staticmethod
    def _not_left_out_msg(name, kept_dir, err):
        """Why the run stops on ``name``, a report it could not take out
        of what is written, naming ``kept_dir`` where it holds reports
        moved there, or removing it where it is empty."""
        msg = (f"{name}, which could not be obfuscated, could not be left "
               f"out of what is written: {error_text(err)}")
        if kept_dir is not None:
            try:
                os.rmdir(kept_dir)
            except OSError:
                msg += (f". The reports left out so far were moved, as "
                        f"collected, to {kept_dir}")
        return msg

    def _drop_failed_archives(self):
        """Take out of a nested archive every report that could not be
        obfuscated, so that it is not repacked as collected beside the
        obfuscated ones, and say which were left out. A report is moved,
        as collected, beside what is written: a directory that sos clean
        was given is the user's own, and the tmp dir of collect is removed
        when it ends, so either may hold its only copy. Only the copy
        extracted from a tarball sos clean was given is removed.
        """
        kept_dir = None
        # else the nested archive would remove one that cannot be read as
        # a file it cannot obfuscate, and say nothing of it
        paths = self.unreadable_nodes + [
            archive.archive_path for archive in self.report_paths
            if archive not in self.results.completed_reports]
        for path in sorted(paths, key=os.path.basename):
            # by the name it was given under, which the user can find
            name = os.path.basename(path)
            self.left_out.append(name)
            msg = logged = (f"{name} could not be obfuscated and is left "
                            f"out of what is written")
            if os.path.exists(path):
                try:
                    if self.nested_archive.is_extracted:
                        os.remove(path)
                        moved_to = None
                    else:
                        if kept_dir is None:
                            kept_dir = tempfile.mkdtemp(
                                prefix='sos-left-out-', dir=self.sys_tmp)
                        moved_to = self._keep_left_out(path, kept_dir)
                except OSError as err:
                    raise CleanerFatalError(
                        self._not_left_out_msg(name, kept_dir, err)
                    ) from err
                if moved_to is not None:
                    msg += f"; it was moved, as collected, to {moved_to}"
                    # the sos log ships, as does the console under
                    # collect: they name it in the tmp dir
                    logged += (f"; it was moved, as collected, to "
                               f"{os.path.relpath(moved_to, self.sys_tmp)} "
                               f"in the temporary directory")
            self.ui_log.warning(
                f"WARNING: {logged if self.in_place else msg}")
            self.log_info(logged)

    def _replace_obfuscated_archives(self):
        """When we have a nested archive, we need to rebuild the original
        archive, which entails replacing the existing archives with their
        obfuscated counterparts. The nested archive is told their names, as
        they are not to be cleaned again with its own files.
        """
        if not self.nested_archive.is_tarfile:
            self.results.changed_in_place = True
        dest = self.nested_archive.extracted_path
        self.unmoved = list(self.results.completed_reports)
        for archive in self.results.completed_reports:
            cleaned = archive.final_archive_path
            tarball = os.path.basename(cleaned)
            # two nodes with one top directory are cleaned to one name; the
            # node's own tarball is replaced
            stem, dot, ext = tarball.partition('.tar')
            taken = 0
            while os.path.lexists(os.path.join(dest, tarball)) and \
                    os.path.join(dest, tarball) != archive.archive_path:
                taken += 1
                tarball = f"{stem}-{taken}{dot}{ext}"
            dest_name = os.path.join(dest, tarball)
            try:
                put_in_place(cleaned, dest_name)
                if dest_name != archive.archive_path:
                    os.remove(archive.archive_path)
            except OSError as err:
                raise CleanerFatalError(
                    self._why_not_moved(archive, dest, err)) from err
            self.unmoved.remove(archive)
            with contextlib.suppress(OSError):
                # the directory the node was extracted into, now empty
                os.rmdir(os.path.dirname(cleaned))
            archive.final_archive_path = dest_name
            self.nested_archive.cleaned_archives.add(tarball)
            # the cleaned node is written as the node's tarball was
            self.nested_archive.note_rename(
                os.path.dirname(os.path.relpath(archive.archive_path, dest)),
                tarball, os.path.basename(archive.archive_path))

    def _why_not_moved(self, archive, dest, err):
        """What to say of a cleaned report that could not be put in its
        nested target: and, for a directory, which reports in it are not
        cleaned, as the run stops and its temporary directory is removed.
        """
        why = (f"could not put the cleaned "
               f"{os.path.basename(archive.archive_path)} in {dest}: {err}")
        if not self.nested_archive.is_tarfile:
            why += ("; it holds these as collected: "
                    + ', '.join(os.path.relpath(arc.archive_path, dest)
                                for arc in self.unmoved))
        return why

    def generate_parser_item_regexes(self):
        """For the parsers that use prebuilt lists of items, generate those
        regexes now since all the parsers should be preloaded by the archive(s)
        as well as being handed cmdline options and mapping file configuration.
        """
        for parser in self.parsers:
            parser.generate_item_regexes()

    def end_dry_run(self):
        """Write the proposed mapping beside where the private map would
        go: every map's section as a real run would leave it, which loads
        through ``--map-file``, and a ``dry_run`` summary, which the loader
        drops. Per map, the summary counts the items the run adds to the
        mapping and gives where each was first seen: a file pass one or the
        prepper stage read, as a path that starts with the archive's name,
        or the archive and the prepper whose own list gave it, such as the
        system hostname, ``etc/hosts`` or ``--domains``.

        :returns:   The proposed mapping's path
        :rtype:     ``str``
        """
        path = os.path.join(
            self.sys_tmp,
            self.obfuscate_string(f"{self.arc_name}-proposed_map")
        )
        sections = self.rounds.mapping_dict()
        summary = {}
        for parser in self.parsers:
            key = parser.map_file_key
            # every allocation of a dry run is made in this process
            new = [item for item in parser.mapping.exported_items()
                   if item not in self.loaded_items[key]]
            if new:
                # by the spelling pass one found each in
                seen = {}
                for spelling, where in \
                        self.results.proposed.get(key, {}).items():
                    for item in parser.mapping.items_of(spelling):
                        seen.setdefault(item, where)
                summary[key] = {
                    'count': len(new),
                    'first_seen': {item: seen.get(item) for item in new},
                }
        try:
            self.map_file.write(sections, path, extra={'dry_run': summary})
        except OSError as err:
            self.finalize()
            self.ui_error(
                f"\nThe proposed mapping could not be written to {path}: "
                f"{error_text(err)}\nNothing in the target was changed and "
                f"the mapping file was not updated.\n")
            self.exit_before_cleaning(1)
        self.finalize()

        self.ui_log.info(
            "\nDry run complete: nothing in the target was changed and the "
            "mapping file was not updated.\n"
        )
        if summary:
            counts = ', '.join(f"{key} {found['count']}"
                               for key, found in summary.items())
            self.ui_log.info(f"Items given new values: {counts}\n")
        else:
            self.ui_log.info("No items needed new values.\n")
        self.ui_log.info(
            f"The proposed mapping is available at\n\t{path}\n\n"
            "It holds every item found beside its obfuscated value: keep "
            "it private."
        )
        unscanned = self.results.unscanned
        if unscanned:
            total = len(self.report_paths)
            self.ui_error(
                f"\n{len(unscanned)} of {total} "
                f"{'archive' if total == 1 else 'archives'} could not be "
                f"scanned, so the proposed mapping leaves out what "
                f"{'it holds' if len(unscanned) == 1 else 'they hold'}: "
                f"{', '.join(unscanned)}"
            )
        # the reports of a collect that are no archive it can read
        unread = sorted(os.path.basename(path)
                        for path in self.unreadable_nodes)
        if unread:
            self.ui_error(
                f"\n{len(unread)} of the reports in "
                f"{os.path.basename(self.opts.target)} could not be read, so "
                f"the proposed mapping leaves out what "
                f"{'it holds' if len(unread) == 1 else 'they hold'}: "
                f"{', '.join(unread)}"
            )
        if not self.in_place:
            self.cleanup()
        if unscanned or unread:
            # nothing was obfuscated, so not one of the cleaner's own
            # statuses: the dry run did not do all of its job
            self._exit(1)
        return path

    def obfuscate_file(self, filename):
        """Clean ``filename``, a log of the run's own, as a file of the
        target is: the logs and the target's name hold the values of an
        archive cleaned before, see ``SoSObfuscationArchive.cleaned_before``.
        Its name is kept, as report and collect, and the archive, look for
        it by that name. A file the clean fails on is removed, see
        ``FileEngine.obfuscate_arc_file()``.
        """
        with self.rounds.late(), \
                self.rounds.values_as_found(self.main_archive):
            self.main_archive.engine.obfuscate_arc_file(filename,
                                                        rename=False)
        self.results.failed_files.extend(
            self.context.report_failed_files(self.main_archive))

    def obfuscate_string(self, string_data):
        """The obfuscated form of a name: an archive's, a map's, or one
        report and collect write their output under, see
        ``RunContext.obfuscate_string()``. Each is made from the target's
        name, and so is cleaned as a name of the target is.
        """
        with self.rounds.values_as_found(self.main_archive):
            return self.context.obfuscate_string(string_data)

    def output_ledger(self):
        """The ledger for sos report or sos collect to write the archive
        they package with: report finds each member's file on the host by
        the path it was collected from, under the name cleaning gave it,
        and both write owner names as the maps do.

        :rtype: ``MemberLedger``
        """
        arc = self.main_archive
        dress = self.context.dress_ledger
        if arc is not None and not arc.is_nested and arc.ledger is not None:
            return dress(arc.ledger)
        return dress(MemberLedger())

    def restore_tree(self, archive, path=None):
        """Give the directory tree written for ``archive``, at ``path`` or
        where it was cleaned, the modes, times and, as root, owners its
        members came with, which the cleaner may have changed to do its
        work, see ``MemberLedger.restore()``.
        """
        # a tarball is written from the ledger, see build_tar_file()
        if archive is None or archive.ledger is None or archive.read_only \
                or archive.is_tarfile:
            return
        path = path or archive.extracted_path
        failed = archive.ledger.restore(path)
        if failed:
            # sos report and collect ship the console's log
            where = archive.archive_name if self.in_place else path
            one = failed == 1
            self.ui_log.warning(
                f"WARNING: {failed} {'path' if one else 'paths'} in {where} "
                f"could not be given back the mode, owner or times "
                f"{'it' if one else 'they'} came with")

    def write_stats_to_manifest(self):
        """Write some cleaner-level, non-report-specific stats to the manifest
        """
        parse_sec = self.cleaner_md.add_section('parsers')
        for parser in self.parsers:
            _sec = parse_sec.add_section(parser.name.replace(' ', '_').lower())
            _sec.add_field('entries', len(parser.mapping.dataset.keys()))

# vim: set et ts=4 sw=4 :
