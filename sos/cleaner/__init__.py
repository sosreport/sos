# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import contextlib
import hashlib
import itertools
import logging
import os
import shutil
import fnmatch
import multiprocessing
import queue
import signal
import sys
import tempfile
import threading
import time

from argparse import ArgumentTypeError
from datetime import datetime
from pwd import getpwuid

import sos.cleaner.preppers

from sos import __version__
from sos.component import SoSComponent
from sos.cleaner.mapfile import MapFile, merge_section
from sos.cleaner.archives.members import MemberLedger
from sos.cleaner.engine.scan import ScanResult, allocation_order
from sos.cleaner.exceptions import (CleanerFatalError, CleanerTerminated,
                                    EXIT_FAILED, EXIT_INCOMPLETE,
                                    EXIT_TERMINATED, system_failure)
from sos.cleaner.engine.pipeline import NodePipeline
from sos.cleaner.engine.harvest import (Harvest, NodeHarvest, PrepPaths,
                                        harvest_file)
from sos.cleaner.engine.workers import WorkerPool
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.mac_parser import SoSMacParser
from sos.cleaner.preppers.keywords import read_keyword_file
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.preppers.usernames import UsernamePrepper
from sos.cleaner.archives.sos import (SoSReportArchive, SoSReportDirectory,
                                      SoSCollectorArchive,
                                      SoSCollectorDirectory)
from sos.cleaner.archives import MANIFEST
from sos.cleaner.archives.generic import DataDirArchive, TarballArchive
from sos.cleaner.archives.insights import InsightsArchive
from sos.utilities import (get_human_readable, import_module,
                           ImporterHelper, is_executable, ProgressBar)

# Set multiprocessing start method to 'fork' to ensure proper logging
# inheritance. This is particularly important in Python 3.14+ where the
# default changed to 'forkserver'
try:
    multiprocessing.set_start_method('fork', force=True)
except RuntimeError:
    # Start method already set, which is fine
    pass

# seconds a worker gets to exit on SIGTERM before it is killed
WORKER_STOP_TIMEOUT = 5


def _add_misses(misses, found):
    """Fold ``found`` into ``misses``, both ``{map key: {item: path}}``,
    keeping the least path for an item, so the result does not depend on
    which worker saw it.
    """
    for key, items in found.items():
        known = misses.setdefault(key, {})
        for item, path in items.items():
            if item not in known or path < known[item]:
                known[item] = path


def _link_name(archive, symlink):
    """The path of ``symlink`` in ``archive``, from the archive's root."""
    return symlink.split(archive.extracted_path)[1].lstrip('/')


def _skipped_by_all(parsers, path):
    """Whether ``path`` matches a skip pattern of every one of
    ``parsers``. Pass two leaves the name of such a symlink alone, so pass
    one does not scan it either.
    """
    return all(any(_skip.match(path) for _skip in _p.skip_patterns)
               for _p in parsers)


def _free_path(dirpath, name):
    """``name`` in ``dirpath``, or where something has that name already,
    the first of ``name``-1, ``name``-2 and so on that nothing has.
    """
    path = os.path.join(dirpath, name)
    taken = 0
    while os.path.lexists(path):
        taken += 1
        path = os.path.join(dirpath, f"{name}-{taken}")
    return path


def _added_keys(mapping, count):
    """The keys ``mapping`` gained since its dataset held ``count``, which
    are its last ones: a dataset only grows, by insertion.
    """
    return itertools.islice(reversed(mapping.dataset),
                            max(len(mapping.dataset) - count, 0))


def _dataset_sizes(parsers):
    """``{map key: dataset size}`` of ``parsers``, for ``_added_keys()``."""
    return {p.map_file_key: len(p.mapping.dataset) for p in parsers}


def _job_count(value):
    """The argparse type of ``--jobs``: a number of workers, at least one,
    as with none nothing would be cleaned.
    """
    count = int(value)
    if count < 1:
        raise ArgumentTypeError('at least one worker process is needed')
    return count


def _parser_kind(parser):
    """The first word of ``parser``'s name in lower case, 'hostname' for
    the Hostname Parser, by which the preppers key what they give it.
    """
    return parser.name.lower().split()[0]


def _prep_material(parsers, archive, prepper):
    """Read what ``prepper`` gives each of ``parsers`` for ``archive``,
    ahead of the allocation round that feeds it to the maps.

    :returns:   ``{parser name: (files, items, regex_items, domains)}``:
                the files to parse as ``[(path, content), ...]``, the items
                in seeding order, the regex items, and those of the items
                that are domains
    :rtype:     ``dict``
    """
    material = {}
    for parser in parsers:
        pname = _parser_kind(parser)
        files = []
        for _file in prepper.get_parser_file_list(pname, archive):
            content = archive.get_file_content(_file)
            if content:
                files.append((_file, content))
        items = prepper.sort_items(
            pname, prepper.get_items_for_map(pname, archive))
        material[pname] = (files, items, sorted(prepper.regex_items[pname]),
                           frozenset(prepper.domains.get(pname, ())))
    return material


def _arc_worker(pool):
    """Body of one worker process of ``pool``, a ``WorkerPool``: take the
    pool's files one after another until none is left, and do its task to
    each. 'scan' runs pass one over the file and sends back one
    ``ScanResult``. 'obfuscate' is pass two: it cleans the file with the
    maps frozen, as the allocation round left them, and sends back the
    archive's counts, the misses, ``{map key: {item: path}}``, the
    names of the files it removed because they could not be cleaned, and
    the renames it made, see ``note_rename()``.
    """
    arc = pool.archive
    result = ScanResult() if pool.task == 'scan' else None
    if pool.task == 'obfuscate':
        arc.renames = []
        for parser in arc.parsers:
            parser.mapping.freeze()
    # no map changes in this process from here on
    for parser in arc.parsers:
        parser.mapping.values_real = not arc.cleaned_before
        parser.remember()
    try:
        while True:
            item = pool.next_file()
            if item is None:
                if result is None:
                    result = (arc.files_obfuscated_count,
                              arc.total_sub_count, arc.removed_file_count,
                              {p.map_file_key: p.mapping.misses
                               for p in arc.parsers if p.mapping.misses},
                              arc.failed_files, arc.renames)
                try:
                    pool.send(result)
                except OSError as e:
                    print(
                        f"Child process exception when writing to output "
                        f"queue: '{e}'"
                    )
                break
            file, size = item
            if pool.task == 'scan':
                arc.scan_arc_file(file, result)
            else:
                arc.obfuscate_arc_file(file)
            pool.file_done(size)
    except KeyboardInterrupt:
        # catch user's interruption cleanly in the child process
        pass
    except CleanerFatalError as err:
        # the parent sees the exit code and fails the archive
        arc.log_error(f"Worker {os.getpid()} stopping: {err}")
        sys.exit(1)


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

    For IPv6, note that IPv4-mapped addresses, e.g. ::ffff:10.11.12.13, are
    NOT supported currently, and will remain unobfuscated.

    For hostnames, domains are obfuscated as whole units, leaving the TLD in
    place.

    For instance, 'example.com' may be obfuscated to 'obfuscateddomain0.com'
    and 'foo.example.com' may end up being 'obfuscateddomain1.com'.

    Users will be notified of a 'mapping' file that records all items and the
    obfuscated counterpart mapped to them for ease of reference later on. This
    file should be kept private.

    Unless --no-update is given, the --map-file is updated in rounds as the
    run gives out values: one for the items read before the first archive is
    scanned, one for each archive between its two passes, and one for each
    later step that needs a new value, such as an archive's obfuscated name.
    Each round holds a lock on FILE.lock, takes in the pairs other runs have
    written to FILE since, gives values to the items still without one, and
    writes FILE before releasing the lock. Runs sharing one mapping file
    therefore never give one value to two items, and an item both runs find
    gets one value. A run that cannot take the lock within five minutes fails
    and names the process holding it.

    The nodes of an archive from 'sos collect' are cleaned two at a time:
    the next node is extracted and read while the current one is rewritten
    and packed, the --jobs worker processes shared between the two, and no
    more than two nodes are extracted at once. Each node still gets its
    values in its own round, in the order of the nodes' names, so what is
    written is what cleaning them one after another writes, which
    --no-overlap does where the temporary directory has room for one
    extracted node only.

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
    at any point of the cleaning does the same, with status 143.

    A mapping file written by an earlier release of sos, one without a
    top-level 'format' marker, is not loaded. It is kept beside itself as
    FILE.<timestamp>.format1.bak, together with its cleaner_cache directory,
    a fresh mapping file is started, and a notice is logged, or printed
    when the file was named with --map-file. A file that cannot be parsed
    is kept as FILE.<timestamp>.malformed.bak in the same way. A run that
    does not write the mapping file, with --no-update or --dry-run, makes
    no backup. A file from a later release of sos is not loaded either,
    and is left as it is: the run goes on without updating it.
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
        if not in_place:
            # we are running `sos clean` directly
            super().__init__(parser, args, cmdline)
            self.from_cmdline = True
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

        self.review_parser_values()

        self.map_file = self.load_map_file()
        self.cleaner_mapping = self.map_file.sections
        # set by start_allocation() until finalize() or a fatal error
        self._started = False
        # allocations are made in rounds that hold the mapping file's lock
        # (see locked_round()); _round is the open one
        self._rounds = False
        self._round = None
        # the child processes at work on the archives being obfuscated
        self._workers = []
        # the private map as execute() wrote it, (path, sections)
        self.private_map = None
        # how many items pass two found, in any archive, that pass one had
        # not: report and collect read this for their exit status
        self.missed = 0
        # how many directories, in any archive, could not be renamed and
        # keep a name that was to be obfuscated
        self.unrenamed = 0
        # the archives a dry run could not scan
        self.unscanned = []
        # the reports of a nested target that could not be obfuscated and
        # were left out of what was written
        self.left_out = []
        # files named as a nested archive's reports are that cannot be read
        self.unreadable_nodes = []
        # what harvest_nodes() read of a nested archive's reports
        self.harvests = []
        # whether a pass two has begun, which the reports cleaned after it
        # do not change; and the short names an allocation round gave a
        # value after that, which the reports already cleaned may hold as
        # written
        self.pass_two_started = False
        self.late_names = set()
        # the target, see set_target_path()
        self.main_archive = None
        # why each report that could not be obfuscated could not be
        self.report_errors = []
        # names the preppers know that are too short to be obfuscated
        self.short_names = set()
        # the files, of any archive, that could not be obfuscated and were
        # removed
        self.failed_files = []
        # where a dry run first saw the items it gave values, by the prepper
        # stage or pass one, {key: {item: path}}
        self.proposed = {}
        os.umask(0o77)
        self.hash_name = self.policy.get_preferred_hash_name()

        self.cleaner_md = self.manifest.components.add_section('cleaner')

        parser_args = [
            self.cleaner_mapping,
            self.opts.skip_cleaning_files,
            self.opts.strict_tokenisation,
        ]

        parser_classes = [
            SoSHostnameParser,
            SoSIPParser,
            SoSIPv6Parser,
            SoSMacParser,
            SoSKeywordParser,
            SoSUsernameParser,
        ]
        parser_names = [
            cls.__name__ for cls in parser_classes
        ]

        for _parser in self.opts.disable_parsers:
            found = False
            for pname in parser_names:
                parser_name = pname[3:-6].lower()  # strip "SoS" and "Parser"
                if _parser.lower().strip() == parser_name:
                    self.log_info(f"Disabling parser: {parser_name}")
                    self.ui_log.warning(
                        f"Disabling the '{_parser}' parser.\n"
                        "Be aware that this may leave sensitive plain-text "
                        "data in the archive."
                    )
                    parser_names.remove(pname)  # pylint: disable=W4701
                    found = True
                    break
            if not found:
                self.ui_log.warning(
                    f"Failing to disable an unknown parser '{_parser}'."
                )

        self.parsers = [
            globals()[cls_name](*parser_args)
            for cls_name in parser_names
        ]
        given = set(self.opts.usernames)
        given.update(UsernamePrepper.bare_name(name)
                     for name in self.opts.usernames)
        for _parser in self.parsers:
            if _parser.map_file_key == 'username_map':
                # one character is no name to replace wherever it stands
                _parser.mapping.given_items = frozenset(
                    name for name in given if len(name) > 1)
        self.kept_usernames = set()
        self.keep_usernames(UsernamePrepper.skip_list)
        # how much of each map the mapping file filled
        self.loaded_sizes = _dataset_sizes(self.parsers)
        self.report_discarded_sections()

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

        self.log_info(
            f"Cleaner initialized. From cmdline: {self.from_cmdline}")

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
        time, see ``NodePipeline``: unless --no-overlap says otherwise,
        which report does not define, and never in a dry run, which keeps
        to one node extracted at a time.
        """
        return not self.dry_run and \
            not getattr(self.opts, 'no_overlap', False)

    def _fmt_log_msg(self, msg, caller=None):
        return f"[cleaner{f':{caller}' if caller else ''}] {msg}"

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
        paths; a run that never writes the file leaves it as it is.
        """
        explicit = self.opts.map_file != '/etc/sos/cleaner/default_mapping'
        if os.path.isdir(self.opts.map_file):
            raise Exception(f"Requested map file {self.opts.map_file} is a "
                            "directory")
        if not os.path.exists(self.opts.map_file):
            if explicit:
                self.log_info(
                    f"Default map file {self.opts.map_file} does not exist, "
                    "will not\nload any obfuscation mapping.")

        map_file = MapFile(self.opts.map_file, log=self._map_file_log,
                           explicit=explicit,
                           read_only=self.dry_run or self.opts.no_update)
        map_file.read(locked=True)
        return map_file

    def _map_file_log(self, level, msg):
        # a warning reaches the console through the ui log; the sos log
        # already echoes its own warnings there, so file it as info
        if level == 'warning':
            self.ui_log.warning(msg)
            level = 'info'
        getattr(self.soslog, level)(self._fmt_log_msg(msg))

    def report_discarded_sections(self):
        """Back the mapping file up once and say which sections the maps
        could not load, so the user knows those maps start fresh. This
        run's sections take their place in the file.
        """
        discarded = [p for p in self.parsers if p.mapping.section_discarded]
        if not discarded:
            return
        backup = self.map_file.backup('mismatch', move_cache=False)
        detail = '; '.join(
            f"{p.map_file_key}: {p.mapping.section_error}" for p in discarded
        )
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
            except CleanerTerminated:
                # what sigterm_cancels() raises, a KeyboardInterrupt
                self.ui_log.info("\nExiting on SIGTERM")
                self._exit(EXIT_TERMINATED)
            except KeyboardInterrupt:
                self.ui_log.info("\nExiting on user cancel")
                self._exit(130)
            except Exception as e:
                self._exit(1, e)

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
                               help=(
                                   'How to treat certificate files '
                                   '[.csr .crt .pem .key]. Defaults to '
                                   '"obfuscate", which converts a '
                                   'certificate to text first and removes '
                                   'a certificate request. A file that '
                                   'holds a private key is always removed.'))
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
        if self.nested_archive:
            self.nested_archive.ui_name = self.nested_archive.description

    def review_parser_values(self):
        """Check any values passed to the parsers via the commandline:
        - Take --keywords, --usernames and --domains values without the
          space around them, as 'a, b' gives ' b', which would be found
          only after a space.
        - For the --domains option, ensure that they are valid for the parser
          in question: '.example.com', as krb5 writes a domain, is
          'example.com', and a value with an empty label is refused.
        - Convert --skip-cleaning-files from globs to regular expressions.
        - A --keyword-file that cannot be read, or read as text, would
          leave its keywords in the archive without a word said, so it is
          an error.
        """
        for opt in ('keywords', 'usernames', 'domains'):
            setattr(self.opts, opt, [value.strip() for value in
                                     getattr(self.opts, opt) if value.strip()])
        self.opts.domains = [_dom.strip('.') for _dom in self.opts.domains]
        for _dom in self.opts.domains:
            if '.' not in _dom or '' in _dom.split('.'):
                raise Exception(
                    f"Invalid value '{_dom}' given: --domains values must be "
                    "actual domains"
                )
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

        A SIGTERM while this runs cancels the run, see ``exit_canceled()``.
        """
        try:
            with self.sigterm_cancels():
                return self._execute()
        except CleanerTerminated as err:
            self.exit_canceled(err)
        except CleanerFatalError as err:
            self.stop_allocation()
            if self.in_place:
                raise
            self.ui_error(
                f"\nUnable to obfuscate {self.opts.target}: {err}\n"
                "The target was not fully obfuscated and no obfuscated "
                "archive was written.\n"
            )
            self.cleanup()
            self._exit(EXIT_FAILED)
        return None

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
        the run stops its workers as it does on Ctrl-C. A signal handler can
        only be set from the main thread; elsewhere this does nothing.
        """
        if threading.current_thread() is not threading.main_thread():
            yield
            return

        def crash_override(signum, frame):  # pylint: disable=W0613
            raise CleanerTerminated()

        previous = signal.signal(signal.SIGTERM, crash_override)
        try:
            yield
        finally:
            signal.signal(signal.SIGTERM, previous)

    def exit_canceled(self, err):
        """Stop every worker, write nothing more, and exit with status 130
        for a cancel, or EXIT_TERMINATED for a SIGTERM, naming the tmp dir,
        which is left in place.
        """
        # a signal sent to this process alone does not reach the workers
        self.stop_workers()
        self.stop_allocation()
        terminated = isinstance(err, CleanerTerminated)
        self.ui_error(
            f"\nExiting on {'SIGTERM' if terminated else 'user cancel'}. "
            f"The temporary directory {self.tmpdir} was left in place and "
            f"may hold data that has not been obfuscated."
        )
        os._exit(EXIT_TERMINATED if terminated else 130)

    def _execute(self):
        """The body of execute(), which handles fatal errors."""
        self.opts.target = self.opts.target.rstrip('/')
        self.arc_name = self.opts.target.split('/')[-1].split('.tar')[0]
        if self.from_cmdline:
            self.print_disclaimer()
        self.report_paths = []
        if not os.path.exists(self.opts.target):
            self.ui_error("Invalid target: no such file or directory "
                          f"{self.opts.target}")
            self._exit(1)

        self.inspect_target_archive()

        if not self.report_paths:
            self.ui_error("No valid archives or directories found\n")
            self._exit(1)

        # we have at least one valid target to obfuscate
        self.completed_reports = []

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

        if self.nested_archive:
            self.harvest_nodes()
        self.start_allocation()
        self.preload_all_archives_into_maps()
        self.allocate_harvest()
        self.generate_parser_item_regexes()
        self.obfuscate_report_paths()
        if self.dry_run:
            return self.end_dry_run()

        if not self.completed_reports:
            if self.in_place:
                # report and collect have nothing they may package
                raise CleanerFatalError(
                    "no report could be obfuscated"
                    + ''.join(f"\n\t{crash}" for crash in self.report_errors))
            self.ui_error("No reports obfuscated, aborting...\n")
            # with whatever was extracted, which is not obfuscated
            self.cleanup()
            self._exit(EXIT_FAILED)

        self.ui_log.info("\nSuccessfully obfuscated "
                         f"{len(self.completed_reports)} report(s)\n")

        _map = self.compile_mapping_dict()
        map_path = self.write_map_for_archive(_map)
        self.write_stats_to_manifest()

        if self.in_place:
            self.restore_tree(self.main_archive)
            arc_paths = [a.final_archive_path for a in self.completed_reports]
            return map_path, arc_paths

        final_path = None
        if self.nested_archive:
            arc_path = self.rebuild_nested_archive()
        else:
            arc = self.completed_reports[0]
            arc_path = arc.final_archive_path
            checksum = self.get_new_checksum(arc.final_archive_path)
            if checksum is not None:
                chksum_name = self.obfuscate_string(
                    f"{arc_path.split('/')[-1]}.{self.hash_name}"
                )
                with open(os.path.join(self.sys_tmp, chksum_name), 'w',
                          encoding='utf-8') as cf:
                    cf.write(checksum)
            self.write_cleaner_log()

        final_path = os.path.join(
            self.sys_tmp,
            self.obfuscate_string(arc_path.split('/')[-1])
        )
        if os.path.isdir(arc_path) or os.path.isdir(final_path):
            # never into a directory there already, as an earlier clean of
            # the same directory leaves one, which would hold this one's
            final_path = _free_path(self.sys_tmp,
                                    os.path.basename(final_path))
        # commits what was obfuscated after the maps were written, the
        # archive names included
        self.finalize()
        shutil.move(arc_path, final_path)
        if os.path.isdir(final_path):
            # a directory target, written where it was moved
            self.restore_tree(self.completed_reports[0], final_path)
        arcstat = os.stat(final_path)

        # while these messages won't be included in the log file in the archive
        # some facilities, such as our avocado test suite, will sometimes not
        # capture print() output, so leverage the ui_log to print to console
        self.ui_log.info(
            f"A mapping of obfuscated elements is available at\n\t{map_path}"
        )
        self.ui_log.info(
            f"\nThe obfuscated archive is available at\n\t{final_path}\n"
        )

        self.ui_log.info(f"\tSize\t{get_human_readable(arcstat.st_size)}")
        try:
            owner = getpwuid(arcstat.st_uid).pw_name
        except KeyError:
            owner = f"(unknown UID {arcstat.st_uid})"
        self.ui_log.info(f"\tOwner\t{owner}\n")
        self.ui_log.info(
            "Please send the obfuscated archive to your support\n"
            "representative and keep the mapping file private."
        )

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
        return bool(self.missed or self.unrenamed or self.left_out or
                    self.late_names or self.unallocated)

    @property
    def unallocated(self):
        """The items a map could not give a value, which are left as
        written wherever they stand: ``{item: why}``.
        """
        found = {}
        for parser in self.parsers:
            found.update(parser.mapping.unallocated)
        return found

    def incomplete_msg(self):
        """What to say on exit about what ``incomplete`` found."""
        said = []
        if self.left_out:
            said.append(
                f"{len(self.left_out)} of "
                f"{len(self.report_paths) + len(self.unreadable_nodes)} "
                f"reports "
                f"could not be obfuscated and were left out of what was "
                f"written: {', '.join(self.left_out)}.")
        if self.missed:
            said.append(
                f"{self.missed} items were found only by the second pass "
                f"and left as written in what was obfuscated. They are "
                f"counted per map in the warnings above and listed in the "
                f"log at debug level (-v).")
        if self.unrenamed:
            said.append(
                f"{self.unrenamed} directories or symlinks could not be "
                f"renamed and keep names that were to be obfuscated. They "
                f"are listed "
                f"in the log at debug level (-v).")
        if self.unallocated:
            pump = sorted(self.unallocated)
            named = ', '.join(pump[:10]) + (', ...' if len(pump) > 10
                                            else '')
            said.append(
                f"{len(pump)} items could not be given an obfuscated value "
                f"and were left as written wherever they stand: {named}. "
                f"Why is in the log at debug level (-v).")
        if self.late_names:
            late = sorted(self.late_names)
            named = ', '.join(late[:10]) + (', ...' if len(late) > 10 else '')
            said.append(
                f"{len(late)} short host names were first found after a "
                f"report was obfuscated, which may hold them as written: "
                f"{named}. Cleaning the original archive again with this "
                f"run's mapping file obfuscates them there.")
        return '\n'.join(said)

    def rebuild_nested_archive(self):
        """Handles repacking the nested tarball, now containing only obfuscated
        copies of the reports, log files, manifest, etc...
        """
        # we have an archive of archives, so repack the obfuscated tarball
        arc_name = self.arc_name + '-obfuscated'
        self.setup_archive(name=arc_name)
        # what another host collected: no file of this one is its source
        self.archive.ledger = self.dress_ledger(self.nested_archive.ledger)
        self.archive.stat_host = False
        for archive in self.completed_reports:
            arc_dest = archive.final_archive_path.split('/')[-1]
            checksum = self.get_new_checksum(archive.final_archive_path)
            if checksum is not None:
                dname = f"checksums/{arc_dest}.{self.hash_name}"
                self.archive.add_string(checksum, dest=dname)
        # the collect's own files, as a directory target, stay where they
        # are; an extraction of ours goes as it is copied
        ours = self.nested_archive.is_tarfile
        for dirn, _, files in os.walk(self.nested_archive.extracted_path):
            for filename in files:
                fname = os.path.join(dirn, filename)
                dname = fname.split(self.nested_archive.extracted_path)[-1]
                dname = dname.lstrip('/')
                try:
                    self.archive.add_file(fname, dest=dname, strict=True)
                except OSError as err:
                    # the archive would be written without it, as complete
                    raise CleanerFatalError(
                        f"could not copy {dname} into the obfuscated "
                        f"archive: {err.strerror or type(err).__name__}"
                    ) from err
                if ours:
                    # remove it now so we don't balloon our fs space needs
                    os.remove(fname)
        self.write_cleaner_log(archive=True)
        self.archive.xz_threads = max(self.opts.jobs, 1)
        try:
            return self.archive.finalize(self.opts.compression_type,
                                         strict=True)
        except Exception as err:
            if os.path.exists(self.archive.name()):
                os.remove(self.archive.name())
            raise CleanerFatalError(
                f"could not write {os.path.basename(self.archive.name())}: "
                f"{err}") from err

    def compile_mapping_dict(self):
        """Build a dict that contains each parser's map as a key, with the
        contents as that key's value. This will then be written to disk in the
        same directory as the obfuscated report so that sysadmins have a way
        to 'decode' the obfuscation locally
        """
        return {p.map_file_key: p.get_map_contents() for p in self.parsers}

    def start_allocation(self):
        """From here on this run gives out values, in the parent process
        only, and until ``finalize()``. Where the run is to update the
        mapping file, each is given inside a round on that file, see
        ``locked_round()``.
        """
        self._started = True
        if self.opts.map_file and not self.opts.no_update and \
                not self.dry_run:
            self._rounds = True
            for parser in self.parsers:
                parser.mapping.before_allocate = self._allocating

    def stop_allocation(self):
        """Write nothing more to the mapping file or the private map: for
        a run that failed or was canceled. ``finalize()`` then does
        nothing.
        """
        self._started = False

    @staticmethod
    def _pump(output_queue):
        """Pump out what is left on a queue whose writers have exited."""
        left = []
        while True:
            try:
                left.append(output_queue.get(timeout=0.5))
            except queue.Empty:
                return left

    def stop_workers(self):
        """Stop any worker still running: SIGTERM first, then SIGKILL for
        one that has not exited within WORKER_STOP_TIMEOUT seconds.
        """
        for proc in self._workers:
            if proc.is_alive():
                proc.terminate()
        deadline = time.monotonic() + WORKER_STOP_TIMEOUT
        for proc in self._workers:
            proc.join(max(0, deadline - time.monotonic()))
            if proc.is_alive():
                proc.kill()
                proc.join()
        self._workers = []

    def finalize(self):
        """Commit a round still open, and rewrite the private map if
        anything was allocated after execute() wrote it, such as names
        first seen in sos.log, the manifest or an archive name. Report,
        collect and clean call this last; calling it again does nothing,
        and neither does calling it after a fatal error or a cancel.
        """
        if not self._started:
            return
        try:
            self._close_round()
            _map = self.compile_mapping_dict()
            if self.private_map and self.private_map[1] != _map:
                self.rewrite_private_map(_map)
        finally:
            self.stop_allocation()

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
                           f"{self.private_map[0]}: {err}")

    @contextlib.contextmanager
    def values_as_found(self, archive):
        """While in this context, the maps take a text equal to one of
        their values as ``archive`` has it: for a value only if sos clean
        cleaned the archive before, see ``SoSMap.taken_as_fake()``. Pass
        one and pass two of the archive, its allocation round and its
        prepping run so, each worker setting it for itself.
        """
        real = not archive.cleaned_before
        with contextlib.ExitStack() as stack:
            for parser in self.parsers:
                stack.enter_context(parser.mapping.values_as_real(real))
            yield

    @contextlib.contextmanager
    def locked_round(self):
        """Hold an allocation round around the block: lock the mapping
        file, fold in what other runs committed to it, and when the block
        ends write this run's maps into it and release the lock. Every value
        this run commits is allocated in a round, so no two runs sharing
        the file give one value to two items, and an item both runs see
        keeps the value of the first to commit it. Without rounds, as with
        ``--no-update``, or inside an open round, this does nothing.
        """
        if not self._rounds or self._round is not None:
            yield
            return
        self._open_round()
        try:
            yield
        except BaseException:
            self._close_round(sys.exc_info())
            raise
        self._close_round()

    @contextlib.contextmanager
    def late_round(self):
        """An obfuscate_file() or obfuscate_string() call. Its first
        allocation, if any, opens a round (see ``_allocating()``), which is
        committed when the call returns, so the lock is never held between
        calls; a call that allocates nothing takes no lock.
        """
        if self._round is not None:
            yield
            return
        try:
            yield
        except BaseException:
            self._close_round(sys.exc_info())
            raise
        self._close_round()

    def _allocating(self):
        """Called by a map before it gives a new item a value: open a
        round if none is, for the late call it is in to commit, or failing
        that finalize().
        """
        if self._rounds and self._round is None:
            self._open_round()

    def _open_round(self):
        stack = contextlib.ExitStack()
        try:
            disk = stack.enter_context(
                self.map_file.round(self.compile_mapping_dict))
        except OSError as err:
            self._stop_rounds(err)
            return
        self._round = stack
        try:
            self.fold_in(disk)
        except ValueError as err:
            # release the lock without writing
            self._close_round(sys.exc_info())
            self._stop_rounds(err)
        except BaseException:
            self._close_round(sys.exc_info())
            raise

    def _close_round(self, exc_info=(None, None, None)):
        """Commit the open round, if any, and release the lock; with an
        exception in ``exc_info``, release it without writing anything.
        """
        stack, self._round = self._round, None
        if stack is None:
            return
        try:
            stack.__exit__(*exc_info)
        except OSError as err:
            self._stop_rounds(err)

    def _stop_rounds(self, err):
        """The mapping file cannot be locked or written, as for the default
        file without root: go on without rounds and leave the file alone.
        """
        self.log_error(f"Could not update mapping config file "
                       f"{self.map_file.path}: {err}")
        self._rounds = False
        for parser in self.parsers:
            parser.mapping.before_allocate = None

    def fold_in(self, disk):
        """Take in the entries other runs committed to the mapping file
        since this run read it, so this run's allocations avoid their
        values and it uses theirs for an item both see. A value this run
        has already given out is kept.

        :param disk:    The file's sections, as read in the round
        :type disk:     ``dict``

        :raises ValueError: when a section another run left holds an entry
                            its map cannot read
        """
        gained = {}
        garbage = {}
        for parser in self.parsers:
            key = parser.map_file_key
            held = parser.get_map_contents()
            committed = disk.get(key)
            if not isinstance(committed, dict) or \
                    not isinstance(committed.get('entries'), dict) or \
                    committed.get('version') != held.get('version'):
                continue
            # one this run could not load either, which it replaces
            if key in self.map_file.replaced and \
                    committed == self.map_file.replaced[key]:
                continue
            # the first section's entries win
            merged = merge_section(held, committed)
            if merged == held:
                continue
            try:
                gained[key] = parser.mapping.fold_in(merged)
            except ValueError as err:
                garbage[key] = str(err)
        if gained:
            self.log_info(f"Took in entries other runs committed to "
                          f"{self.map_file.path}: {gained}")
        if garbage:
            raise ValueError(f"sections changed by another run cannot be "
                             f"loaded: {garbage}")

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
            self.log_error(f"Could not write private map file: {err}")
            return None

    def write_cleaner_log(self, archive=False):
        """When invoked via the command line, the logging from SoSCleaner will
        not be added to the archive(s) it processes, so we need to write it
        separately to disk
        """
        log_name = os.path.join(
            self.sys_tmp, f"{self.arc_name}-obfuscation.log"
        )
        with open(log_name, 'w', encoding='utf-8') as logfile:
            self.sos_log_file.seek(0)
            for line in self.sos_log_file.readlines():
                logfile.write(line)

        if archive:
            self.obfuscate_file(log_name)
            self.archive.add_file(log_name, dest="sos_logs/cleaner.log")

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
            self.log_debug(f"Could not generate new checksum: {err}")
        return None

    def obfuscate_report_paths(self):
        """Perform the obfuscation for each archive or sos directory discovered
        during setup.

        The files of an archive are handled by self.opts.jobs worker
        processes. Archives are handled one at a time, unless they are
        the nodes of a sos collect archive and ``overlap`` is set: those
        go two at a time through a ``NodePipeline``, the workers shared
        between them.
        """
        try:
            piped = self.overlap and len(self.report_paths) > 1
            within = 'two\narchives' if piped else 'one\narchive'
            msg = (
                f"Found {len(self.report_paths)} total reports to obfuscate, "
                f"processing up to {self.opts.jobs} concurrently within "
                f"{within}.\n"
            )
            self.ui_log.info(msg)
            if self.opts.keep_binary_files and not self.dry_run:
                self.ui_log.warning(
                    "WARNING: binary files that potentially contain "
                    "sensitive information will NOT be\n"
                    "removed from the final archive.\n"
                )
            if (self.opts.treat_certificates == "obfuscate"
                    and not is_executable("openssl")):
                self.opts.treat_certificates = "remove"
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
            clean = self.obfuscate_report
            verb = 'Obfuscating'
            if self.dry_run:
                clean = self.propose_report
                verb = 'Scanning'
            if piped:
                NodePipeline(self, self.report_paths, _arc_worker).run()
            else:
                for report_path in self.report_paths:
                    self.ui_log.info(f"{verb} {report_path.archive_path}")
                    clean(report_path)
            # finally, obfuscate the nested archive if one exists
            if self.nested_archive:
                if not self.dry_run:
                    if not self.completed_reports:
                        # nothing is moved, removed or cleaned: execute()
                        # fails the run with each report where it was
                        return
                    self._drop_failed_archives()
                    self._replace_obfuscated_archives()
                clean(self.nested_archive)
        except KeyboardInterrupt as err:
            self.exit_canceled(err)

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
            if archive not in self.completed_reports]
        for path in sorted(paths, key=os.path.basename):
            # by the name it was given under, which the user can find
            name = os.path.basename(path)
            self.left_out.append(name)
            msg = (f"{name} could not be obfuscated and is left out of "
                   f"what is written")
            if os.path.exists(path):
                if self.nested_archive.is_extracted:
                    os.remove(path)
                else:
                    if kept_dir is None:
                        kept_dir = tempfile.mkdtemp(prefix='sos-left-out-',
                                                    dir=self.sys_tmp)
                    shutil.move(path, kept_dir)
                    msg += (f"; it was moved, as collected, to "
                            f"{os.path.join(kept_dir, name)}")
            self.ui_log.warning(f"WARNING: {msg}")
            self.log_info(msg)

    def _replace_obfuscated_archives(self):
        """When we have a nested archive, we need to rebuild the original
        archive, which entails replacing the existing archives with their
        obfuscated counterparts. The nested archive is told their names, as
        they are not to be cleaned again with its own files.
        """
        for archive in self.completed_reports:
            os.remove(archive.archive_path)
            dest = self.nested_archive.extracted_path
            tarball = archive.final_archive_path.split('/')[-1]
            dest_name = os.path.join(dest, tarball)
            shutil.move(archive.final_archive_path, dest)
            archive.final_archive_path = dest_name
            self.nested_archive.cleaned_archives.add(tarball)
            # the cleaned node is written as the node's tarball was
            self.nested_archive.note_rename(
                os.path.dirname(os.path.relpath(archive.archive_path, dest)),
                tarball, os.path.basename(archive.archive_path))

    def generate_parser_item_regexes(self):
        """For the parsers that use prebuilt lists of items, generate those
        regexes now since all the parsers should be preloaded by the archive(s)
        as well as being handed cmdline options and mapping file configuration.
        """
        for parser in self.parsers:
            parser.generate_item_regexes()

    def _prepare_archive_with_prepper(self, archive, prepper, found=None):
        """
        Feed the maps what one prepper gives each parser for one archive:
        files to parse, and items for direct regex replacement. Preppers
        define these per parser, so a single prepper may read the same file
        for different parsers/mappings. This is preferable to the
        alternative of building up monolithic lists of file paths, as we'd
        still need to manipulate these on a per-archive basis.

        :param archive: The archive we are currently using to prepare our
                        mappings with
        :type archive:  ``SoSObfuscationArchive`` subclass

        :param prepper: The individual prepper we're using to source items
        :type prepper:  ``SoSPrepper`` subclass

        :param found:   What ``_prep_material()`` read for the two; read
                        now if not given
        :type found:    ``dict``
        """
        if found is None:
            found = _prep_material(self.parsers, archive, prepper)
        for _parser in self.parsers:
            _parser.mapping.initializing = True
            pname = _parser_kind(_parser)
            files, map_items, regex_items, domains = found[pname]
            _parser.mapping.mark_known(regex_items)
            for _file, content in files:
                self.log_debug(f"Prepping {pname} parser with file {_file} "
                               f"from {archive.ui_name}")
                sizes = _dataset_sizes([_parser])
                for line in content.splitlines():
                    try:
                        _parser.parse_line(line)
                    except CleanerFatalError:
                        raise
                    except Exception as err:
                        self.log_debug(
                            f"Failed to prep {pname} map from {_file}: {err}"
                        )
                self.note_first_seen([_parser], sizes, archive, path=_file)
            if map_items:
                self.log_debug(f"Prepping {pname} mapping with items from "
                               f"{archive.ui_name}")
                sizes = _dataset_sizes([_parser])
                for item in map_items:
                    if item in domains:
                        _parser.mapping.add_domain(item)
                    else:
                        _parser.mapping.add(item)
                self.note_first_seen([_parser], sizes, archive,
                                     prepper=prepper.name)
                self.short_names.update(
                    item for item in map_items
                    if _parser.mapping.too_short(item))

            for ritem in regex_items:
                _parser.mapping.add_regex_item(ritem)
            _parser.mapping.initializing = False
            _parser.mapping.generate_compiled_regexes()
        archive.set_parsers(self.parsers)

    def get_preppers(self):
        """
        Discover all locally available preppers so that we can prepare the
        mappings with obfuscation matches in a controlled manner

        :returns: All preppers that can be leveraged locally
        :rtype:   A generator of `SoSPrepper` items
        """
        helper = ImporterHelper(sos.cleaner.preppers)
        preps = []
        for _prep in helper.get_modules():
            preps.extend(import_module(f"sos.cleaner.preppers.{_prep}"))
        for prepper in sorted(preps, key=lambda x: x.priority):
            yield prepper(options=self.opts)

    def _prep_load_auditlogs(self):
        """
        # Pre-load all audit logs from archives to all applicable preppers.
        """
        self.log_debug("Pre-loading audit logs from all archives")
        parsers_dict = {p.map_file_key.split('_')[0]: p for p in self.parsers}
        parser_audits_map = []
        for prepper in self.get_preppers():
            if prepper.audit_logs_re and prepper.name in parsers_dict.keys():
                parser_audits_map.append(
                    (prepper, parsers_dict[prepper.name]))
        audit_parsers = [parser for _, parser in parser_audits_map]
        for archive in self.report_paths:
            # archives are not yet extracted so we can't easily iterate over
            # globbed files. So let assume logrotated files follow just the
            # most typical scenario: audit.log -> audit.log.1 -> audit.log.2
            # -> .. . And check just those files till they exist.
            _file = 'var/log/audit/audit.log'
            n = 0
            while True:
                content = archive.get_file_content(_file)
                if not content:
                    break
                sizes = _dataset_sizes(audit_parsers)
                # the log was read without the mapping file's lock; a
                # round opens only if it holds an item that needs a value
                with self.late_round():
                    self._prep_audit_content(content, parser_audits_map,
                                             _file)
                self.note_first_seen(audit_parsers, sizes, archive,
                                     path=_file)
                n += 1
                _file = f'var/log/audit/audit.log.{n}'

    def _prep_audit_content(self, content, parser_audits_map, _file):
        # an enriched record puts a group separator, which splitlines()
        # also splits at, between the numeric ids and their names
        for line in content.split('\n'):
            try:
                for prepper, parser in parser_audits_map:
                    for item in prepper.get_audit_items(line):
                        parser.mapping.add(item)
                        if parser.mapping.too_short(item):
                            self.short_names.add(item)
            except CleanerFatalError:
                raise
            except Exception as err:
                self.log_debug(
                    f"Failed to prep content from {_file}: {err}"
                )

    def note_first_seen(self, parsers, sizes, archive, path=None,
                        prepper=None):
        """In a dry run, record where every key each of ``parsers`` gained
        since ``sizes`` was first seen, unless the key already has a place:
        the file ``path`` in ``archive``, or the list ``prepper`` gave.

        :param sizes:   ``{map key: dataset size}`` from ``_dataset_sizes()``
        :type sizes:    ``dict``
        """
        if not self.dry_run:
            return
        where = (os.path.join(archive.archive_name, path) if path else
                 f"{archive.archive_name} ({prepper} prepper)")
        for parser in parsers:
            found = self.proposed.setdefault(parser.map_file_key, {})
            for item in _added_keys(parser.mapping,
                                    sizes[parser.map_file_key]):
                found.setdefault(item, where)

    def harvest_nodes(self):
        """Read every report of a nested archive once, before any is
        prepped, see ``sos.cleaner.engine.harvest``: the preppers then
        read their files from what was kept, and ``allocate_harvest()``
        gives the names every report holds their values before any is
        cleaned. The nested archive's own files are read where they are.
        """
        self.ui_log.info("Reading each report before obfuscating any...")
        wanted = PrepPaths()
        for prepper in self.get_preppers():
            try:
                _prep_material(self.parsers, wanted, prepper)
            except Exception as err:
                self.log_debug(f"Could not list what the {prepper.name} "
                               f"prepper reads: {err}")
        # for cleaned_before, which prepping reads first: kept here, it is
        # not read from the end of the node's tarball
        wanted.paths.add(MANIFEST)
        for index, harvest in NodeHarvest(self, self.report_paths,
                                          wanted).run().items():
            archive = self.report_paths[index]
            archive.prep_files = harvest.prep_files
            archive.members_read = frozenset(harvest.members)
            self.harvests.append(harvest)
        hostname = [parser for parser in self.parsers
                    if parser.map_file_key == 'hostname_map']
        outer = self.nested_archive
        # a directory target is where it is, and counts as not extracted
        root = getattr(outer, 'extracted_path', None)
        if not hostname or not root or not os.path.isdir(root):
            return
        nodes = {arc.archive_path for arc in self.report_paths}
        nodes.update(self.unreadable_nodes)
        own = Harvest(outer.archive_name)
        outer.set_parsers(self.parsers)
        for dirname, _, files in os.walk(root):
            for fname in sorted(files):
                path = os.path.join(dirname, fname)
                if path in nodes:
                    continue
                try:
                    harvest_file(outer, hostname[0], path, own)
                except Exception as err:
                    if system_failure(err):
                        raise CleanerFatalError(
                            f"'{path}' could not be read: {err!r}") from err
                    self.log_debug(f"could not read '{path}' ahead: {err}")
        self.harvests.append(own)

    def allocate_harvest(self):
        """Give the names ``harvest_nodes()`` found the values that pass one
        of the report they are in would give them, once the preppers have
        loaded the domains: a candidate's short name is then known in
        every report. The order is that of the names, so the values are
        the same whatever order the reports were read in. What the reads
        kept for the preppers is let go.
        """
        for archive in self.report_paths:
            archive.prep_files = archive.members_read = None
        harvests, self.harvests = self.harvests, []
        hostname = [parser for parser in self.parsers
                    if parser.map_file_key == 'hostname_map']
        if not harvests or not hostname:
            return
        mapping = hostname[0].mapping
        result = ScanResult()
        for line, kind, candidate in (
                (0, 'in_names', mapping.candidate_in_name),
                (1, 'names', mapping.candidate)):
            where = {}
            for harvest in harvests:
                for name, rel_name in getattr(harvest, kind).items():
                    where.setdefault(name,
                                     os.path.join(harvest.source, rel_name))
            # by where each was first seen, as pass one orders them, and
            # by name within a file
            for rank, name in enumerate(sorted(where)):
                if mapping.value_known(name):
                    continue
                item = candidate(name)
                if item is not None:
                    result.add('hostname_map', item, (where[name], line, rank))
        if not result.items:
            return
        with self.locked_round():
            summary = self.allocate_round(result)
        if self.dry_run:
            for item, path in summary.get('hostname_map', {}).items():
                self.proposed.setdefault('hostname_map', {}).setdefault(
                    item, path)

    def preload_all_archives_into_maps(self):
        """Before doing the actual obfuscation, if we have multiple archives
        to obfuscate then we need to preload each of them into the mappings
        to ensure that node1 is obfuscated in node2 as well as node2 being
        obfuscated in node1's archive.
        """
        self.log_info("Pre-loading all archives into obfuscation maps")
        # read first: fetching a file from a node's compressed tarball is
        # slow, and the mapping file's lock, which keeps other runs
        # waiting, is held only while the maps give out values
        prepped = [
            (prepper, archive,
             _prep_material(self.parsers, archive, prepper))
            for prepper in self.get_preppers()
            for archive in self.report_paths
        ]
        for prepper, _, _ in prepped:
            if isinstance(prepper, UsernamePrepper):
                self.keep_usernames(prepper.os_names)
        sizes = _dataset_sizes(self.parsers)
        with self.locked_round():
            self._reserve_prep_items(prepped)
            # then pump it into the maps
            for prepper, archive, found in prepped:
                with self.values_as_found(archive):
                    self._prepare_archive_with_prepper(archive, prepper,
                                                       found)
        self._prep_load_auditlogs()
        self.main_archive.set_parsers(self.parsers)
        self.warn_of_short_names(sizes)

    def keep_usernames(self, names):
        """Have the username map give ``names`` no value, in any case,
        unless the user named one with --usernames, and keep them as they
        are as owners. Every archive's names are kept before any is fed
        to the map: one node's user 'fedora' would rewrite the OS name in
        all of them.

        :param names:   The names, in lower case
        :type names:    ``iterable``
        """
        given = {name.lower() for name in self.opts.usernames}
        self.kept_usernames.update(set(names) - given)
        for parser in self.parsers:
            if parser.map_file_key == 'username_map':
                parser.mapping.kept_names = frozenset(self.kept_usernames)

    def _reserve_prep_items(self, prepped):
        """Tell each map the real items the preppers are about to feed it,
        from every archive, before any of them is given a value: see
        ``SoSMap.reserve()``.

        :param prepped: ``(prepper, archive, material)`` for each pair,
                        the last as ``_prep_material()`` read it
        :type prepped:  ``list``
        """
        for parser in self.parsers:
            pname = _parser_kind(parser)
            real = []
            for _, _, found in prepped:
                files, items = found[pname][:2]
                real.extend(items)
                for _, content in files:
                    for line in content.splitlines():
                        real.extend(item for item, _ in parser.scan_line(line))
            if real:
                parser.mapping.reserve(real)

    def warn_of_short_names(self, sizes):
        """Say which names the preppers know to be real are left as
        written for being too short, see ``SoSMap.too_short()``: those the
        preppers gave, and those the maps made of them, such as the 'db1'
        of 'db1.example.com'. Nothing else tells the user that such a name
        stays in the archive. The names are given on the console alone: the
        logs ship in the archive, where they would stay as written too.

        :param sizes:   ``{map key: dataset size}`` before the preppers
        :type sizes:    ``dict``
        """
        for parser in self.parsers:
            self.short_names.update(
                item for item in _added_keys(parser.mapping,
                                             sizes[parser.map_file_key])
                if parser.mapping.too_short(item))
        if not self.short_names:
            return
        phreaks = sorted(self.short_names)
        named = ', '.join(phreaks[:10])
        if len(phreaks) > 10:
            named += f" and {len(phreaks) - 10} more"
        msg = (f"{len(phreaks)} host or user names of three characters or "
               f"fewer are left as written wherever they stand alone. Name "
               f"a user with --usernames, or any of them with --keywords, "
               f"to have it obfuscated.")
        self.ui_log.warning(f"WARNING: {msg}")
        self.log_info(msg)
        if not self.opts.quiet:
            print(f"The names, which no log holds: {named}")

    def obfuscate_report(self, archive):
        """Clean one archive or directory in two passes. Pass one reads
        every file and name and finds every item that needs a value; an
        allocation round gives them their values in the order they are
        first seen; pass two then rewrites the files, and renames the files,
        directories and symlinks, with the maps frozen, so it only
        substitutes. An item pass two finds that pass one did not is left
        as written and counted as a miss.

        Positional arguments:

            :param archive str:      Filepath to the directory or archive
        """

        try:
            arc_md = self.cleaner_md.add_section(archive.archive_name)
            start_time = datetime.now()
            arc_md.add_field('start_time', start_time)
            result = self.scan_report(archive)
            with self.locked_round(), self.values_as_found(archive):
                self.allocate_round(result)
            archive.report_msg("Beginning obfuscation...")
            self.pass_two_started = True

            archive.file_actions = result.files
            try:
                parts = self._run_pool(archive, 'obfuscate')
            finally:
                archive.file_actions = None
            counts, top_name = self._end_pass_two(archive, arc_md, parts)

            # if the archive was already a tarball, repack it
            if not archive.is_nested:
                method = archive.get_compression()
                if method:
                    archive.report_msg("Re-compressing...")
                    try:
                        archive.rename_top_dir(top_name)
                        archive.compress(method, self.opts.jobs)
                    except CleanerFatalError:
                        raise
                    except Exception as err:
                        self._repack_failed(archive, err)
                        return
                self.completed_reports.append(archive)

            self._end_report(archive, arc_md, start_time, counts)

        except CleanerFatalError:
            archive.report_msg("Obfuscation failed")
            raise
        except Exception as err:
            if archive is self.nested_archive:
                # its own files, the collector's logs and the names of its
                # nodes among them, would be written as they are beside
                # the cleaned nodes
                archive.report_msg("Obfuscation failed")
                raise CleanerFatalError(
                    f"{archive.archive_name}: {err.__class__.__name__}: "
                    f"{err}") from err
            self.ui_log.info("Exception while processing "
                             f"{archive.archive_name}: {err}")
            self.report_errors.append(
                f"{archive.archive_name}: {err.__class__.__name__}: {err}")

    def _end_pass_two(self, archive, arc_md, parts):
        """What follows the workers of pass two: add up what they sent,
        do the parent's renames, and report the misses, the directories
        that could not be renamed and the files removed.

        :param parts:   What each worker sent, see ``_arc_worker()``
        :type parts:    ``list``

        :returns:   The numbers of files obfuscated, substitutions and
                    files removed, and the archive's obfuscated name
        :rtype:     ``tuple``
        """
        files_obfuscated_count = total_sub_count = removed_file_count = 0
        misses = {}
        failed = []
        for foc, tsc, rfc, found, dropped, renamed in parts:
            files_obfuscated_count += foc
            total_sub_count += tsc
            removed_file_count += rfc
            _add_misses(misses, found)
            failed.extend(dropped)
            # before the parent's own renames, which these parents predate
            for parent, new_name, old_name, current in renamed:
                archive.ledger.note_rename(parent, new_name, old_name,
                                           current=current)
        unrenamed = []
        with self.values_as_found(archive):
            top_name = self.rename_nodes(archive, misses, unrenamed)
            self.dress_ledger(archive.ledger)
        archive.note_cleaned()
        # under the names the renames gave them, and with the owner names
        # the maps write
        archive.repack_dirs()
        self.report_misses(archive, arc_md, misses)
        self.report_unrenamed(archive, arc_md, unrenamed)
        self.report_failed_files(archive, arc_md, failed)
        return ((files_obfuscated_count, total_sub_count,
                 removed_file_count), top_name)

    def _repack_failed(self, archive, err):
        """Say that ``archive`` was cleaned but could not be repacked,
        which leaves it out of what is written. An error of the system,
        as a full disk, fails the run instead, as no other node would fare
        better.
        """
        if system_failure(err):
            raise CleanerFatalError(
                f"{archive.archive_name}: failed to re-compress: {err}"
            ) from err
        self.log_debug(f"Archive {archive.archive_name} failed"
                       f" to compress: {err}")
        archive.report_msg(f"Failed to re-compress archive: {err}")
        self.report_errors.append(
            f"{archive.archive_name}: failed to re-compress: {err}")

    def _end_report(self, archive, arc_md, start_time, counts):
        """Close the manifest section of an archive that was cleaned, and
        say so.

        :param counts:  As ``_end_pass_two()`` returns them
        :type counts:   ``tuple``
        """
        files_obfuscated_count, total_sub_count, removed_file_count = counts
        end_time = datetime.now()
        arc_md.add_field('end_time', end_time)
        arc_md.add_field('run_time', end_time - start_time)
        arc_md.add_field('files_obfuscated', files_obfuscated_count)
        arc_md.add_field('total_substitutions', total_sub_count)
        rmsg = ''
        if removed_file_count:
            rmsg = f" [removed {removed_file_count} unprocessable files]"
        archive.report_msg(f"Obfuscation completed{rmsg}")

    def propose_report(self, archive):
        """A dry run's pass over one archive: pass one and the allocation
        round, which commits nothing, then the removal of the archive's
        extraction if it made one, so a collect archive has one node
        extracted at a time. What the round gave new values is added to
        ``self.proposed`` with where it was first seen, as a path that
        starts with the archive's name.

        :param archive:     The archive or directory to scan
        :type archive:      ``SoSObfuscationArchive``
        """
        try:
            result = self.scan_report(archive)
            with self.values_as_found(archive):
                summary = self.allocate_round(result)
            for key, found in summary.items():
                for item, path in found.items():
                    self.proposed.setdefault(key, {}).setdefault(
                        item, os.path.join(archive.archive_name, path))
            archive.report_msg("Scan completed")
        except CleanerFatalError:
            archive.report_msg("Scan failed")
            raise
        except Exception as err:
            self.ui_log.info("Exception while processing "
                             f"{archive.archive_name}: {err}")
            self.report_errors.append(
                f"{archive.archive_name}: {err.__class__.__name__}: {err}")
            self.unscanned.append(archive.archive_name)
        finally:
            # only an extraction into the tmp dir, never a directory target
            if archive.is_extracted and \
                    archive.extracted_path != archive.archive_path:
                archive.remove_extracted_path()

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
        sections = self.compile_mapping_dict()
        summary = {}
        for parser in self.parsers:
            key = parser.map_file_key
            # every allocation of a dry run is made in this process
            new = list(itertools.islice(parser.mapping.dataset,
                                        self.loaded_sizes[key], None))
            if new:
                found = self.proposed.get(key, {})
                summary[key] = {
                    'count': len(new),
                    'first_seen': {item: found.get(item) for item in new},
                }
        self.map_file.write(sections, path, extra={'dry_run': summary})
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
        if self.unscanned:
            self.ui_error(
                f"\n{len(self.unscanned)} of {len(self.report_paths)} "
                f"archives could not be scanned, so the proposed mapping "
                f"leaves out what they hold: {', '.join(self.unscanned)}"
            )
        if not self.in_place:
            self.cleanup()
        if self.unscanned:
            # nothing was obfuscated, so not one of the cleaner's own
            # statuses: the dry run did not do all of its job
            self._exit(1)
        return path

    def rename_nodes(self, archive, misses, unrenamed):
        """The renames pass two leaves to the parent: directory names and
        symlinks, and the name the archive is repacked under. They run with
        the maps frozen, as the workers' renames did, so a name pass one
        did not see is added to ``misses`` rather than given a value.

        :param archive:     The archive cleaned
        :type archive:      ``SoSObfuscationArchive``

        :param misses:      The workers' misses, ``{key: {item: path}}``
        :type misses:       ``dict``

        :param unrenamed:   Where the directories and symlinks that could
                            not be renamed go, by their paths in the archive
        :type unrenamed:    ``list``

        :returns:   The archive's obfuscated name
        :rtype:     ``str``

        :raises CleanerFatalError: if the archive's name cannot be cleaned
        """
        for parser in self.parsers:
            parser.mapping.freeze()
        try:
            unrenamed.extend(self.obfuscate_directory_names(archive))
            unrenamed.extend(self.obfuscate_symlinks(archive))
            archive.set_miss_context('')
            return self.obfuscate_string(archive.archive_name)
        finally:
            _add_misses(misses, {p.map_file_key: p.mapping.thaw()
                                 for p in self.parsers})

    def report_misses(self, archive, arc_md, misses):
        """Report the items pass two found that pass one did not, which
        were left as written: their number as a warning on the console and
        in the log, the items at debug, and their number per map in the
        archive's manifest section. They are added to ``missed``.
        """
        counts = {key: len(found) for key, found in sorted(misses.items())
                  if found}
        arc_md.add_field('pass_two_misses', counts)
        if not counts:
            return
        total = sum(counts.values())
        self.missed += total
        msg = (f"{total} items found only by the second pass "
               f"were left as written: {counts}")
        # the sos log's own warnings are echoed to the console
        self.ui_log.warning(f"WARNING: {archive.ui_name}: {msg}")
        self.log_info(msg, caller=archive.archive_name)
        for key, found in sorted(misses.items()):
            for item, path in sorted(found.items()):
                self.log_debug(f"missed {key} item '{item}' in '{path}'",
                               caller=archive.archive_name)

    def report_unrenamed(self, archive, arc_md, unrenamed):
        """Report the directories and symlinks of ``archive`` that could
        not be renamed and keep names that were to be obfuscated: their
        number as a warning on the console, in the log and in the archive's
        manifest section. ``obfuscate_directory_names()`` and
        ``obfuscate_symlinks()`` log each at debug. They are added to
        ``unrenamed``.
        """
        arc_md.add_field('paths_not_renamed', len(unrenamed))
        if not unrenamed:
            return
        self.unrenamed += len(unrenamed)
        msg = (f"{len(unrenamed)} directories or symlinks could not be "
               f"renamed and keep names that were to be obfuscated")
        self.ui_log.warning(f"WARNING: {archive.ui_name}: {msg}")
        self.log_info(msg, caller=archive.archive_name)

    def report_failed_files(self, archive, arc_md=None, failed=None):
        """Report the files that could not be obfuscated and were removed
        from ``archive``: their number as a warning on the console, in the
        log and in the archive's manifest section. They are added to
        ``failed_files``.

        :param failed:  Their names as the workers sent them; those the
                        archive holds itself, from this process's own
                        calls, are taken with them
        :type failed:   ``list``
        """
        failed = sorted((failed or []) + archive.failed_files)
        archive.failed_files = []
        if arc_md is not None:
            arc_md.add_field('files_not_obfuscated', len(failed))
        if not failed:
            return
        self.failed_files.extend(failed)
        msg = (f"{len(failed)} files could not be obfuscated and were "
               f"removed: {', '.join(failed)}")
        self.ui_log.warning(f"WARNING: {archive.ui_name}: {msg}")
        self.log_info(msg, caller=archive.archive_name)

    def _run_pool(self, archive, task):
        """Do ``task`` to every file of ``archive`` in ``--jobs`` worker
        processes, largest files first, showing progress.

        :param task:    'obfuscate' or 'scan', see ``_arc_worker()``
        :type task:     ``str``

        :returns:   What each worker sent back when it finished
        :rtype:     ``list``

        :raises CleanerFatalError: if a worker failed
        """
        if task == 'obfuscate':
            self.prepare_lookups()
        # get_files() gives paths as the workers open them: absolute, or
        # relative to the working directory, as the target was given
        pool = WorkerPool(archive, task, self._files_by_size(archive),
                          _arc_worker)
        self._workers = pool.processes
        try:
            # a count below one can still come from a configuration file
            for _ in range(max(self.opts.jobs, 1)):
                pool.start_worker()
        except OSError as err:
            self.stop_workers()
            raise CleanerFatalError(
                f"could not start a worker for {archive.archive_name}: "
                f"{err}"
            ) from err

        progress = None
        if not self.opts.quiet and pool.total_bytes > 0:
            progress = ProgressBar(f"{archive.ui_name + ' :':<50} ",
                                   pool.total_bytes,
                                   format_fn=get_human_readable)
        # read the results before joining: a worker cannot exit while what
        # it sent is still waiting to be read
        while pool.silent:
            try:
                pool.results.append(pool.outbox.get(timeout=0.5)[1])
            except queue.Empty:
                if pool.failed:
                    break
                if not pool.alive:
                    # a worker that exited had sent all it was going to
                    pool.results.extend(
                        sent for _, sent in self._pump(pool.outbox))
                    break
            if progress is not None:
                progress.update(pool.bytes_done.value)
        if progress is not None:
            progress.finish(pool.bytes_done.value)
        return self._pool_results(pool)

    @staticmethod
    def _files_by_size(archive):
        """``(path, size)`` of every file of ``archive``, largest first,
        the order the workers take them in.
        """
        return sorted(
            ((f, os.path.getsize(f)) for f in archive.get_files()),
            key=lambda x: x[1], reverse=True
        )

    def _pool_results(self, pool):
        """What the workers of a pool that is over sent back.

        :raises CleanerFatalError: if a worker failed, or exited without
                                   sending a result
        """
        if not pool.silent:
            for proc in pool.processes:
                proc.join()
        if pool.failed or pool.silent:
            reason = pool.why_broken()
            # the workers left may be blocked sending a result nobody
            # reads, and the files left will never be done; do not wait
            # for either
            self.stop_workers()
            raise CleanerFatalError(
                f"{reason}; some files were not obfuscated")
        self._workers = []
        return pool.results

    def scan_report(self, archive):
        """Pass one over an archive: classify every file and find every
        item the maps would allocate, in its content or in a name the
        cleaner renames, with the place it is first seen. Reads only.

        :param archive:     The archive or directory to scan
        :type archive:      ``SoSObfuscationArchive``

        :returns:   Every file's classification and every item found
        :rtype:     ``ScanResult``
        """
        if not archive.is_extracted:
            archive.extract()
        archive.report_msg("Scanning...")
        return self._end_pass_one(archive, self._run_pool(archive, 'scan'))

    def _end_pass_one(self, archive, parts):
        """What follows the workers of pass one: add up what they found and
        scan the names the parent renames.

        :param parts:   What each worker sent
        :type parts:    iterable of ``ScanResult``

        :returns:   Every file's classification and every item found
        :rtype:     ``ScanResult``
        """
        result = ScanResult()
        for part in parts:
            result.merge(part)
        with self.values_as_found(archive):
            self.scan_names(archive, result)
        return result

    def scan_names(self, archive, result):
        """Pass one over the names the parent renames after the workers:
        the archive's own name, every directory name, and each symlink's
        path and target, as ``obfuscate_directory_names()`` and
        ``obfuscate_symlinks()`` hand them to ``obfuscate_string()``.

        :param archive:     The archive scanned
        :type archive:      ``SoSObfuscationArchive``

        :param result:      Where the items go
        :type result:       ``ScanResult``
        """
        archive.scan_name(archive.archive_name, '', result)
        for dirpath in archive.get_directory_list():
            for _name in os.listdir(dirpath):
                _dirname = os.path.join(dirpath, _name)
                if os.path.isdir(_dirname):
                    archive.scan_name(
                        _name,
                        os.path.relpath(_dirname, archive.extracted_path),
                        result
                    )
        for symlink in archive.get_symlinks():
            _sym = _link_name(archive, symlink)
            if _skipped_by_all(self.parsers, _sym):
                continue
            archive.scan_name(_sym, _sym, result)
            archive.scan_name(os.readlink(symlink), _sym, result,
                              column=len(_sym) + 1)

    def allocate_round(self, result):
        """Give every candidate pass one found its value, in the parent and
        in the order of ``allocation_order()``, so the values follow where
        items are first seen rather than the order workers meet them. Each
        goes through its map's ``get()`` as in a cleaning pass, which
        sees what the round already gave, so an address joins its network
        and a host keeps its value under a longer name. A candidate an
        earlier one resolved, such as an address its CIDR form named, is
        skipped.

        :param result:  What pass one found
        :type result:   ``ScanResult``

        :returns:   Per map key, every key the round added, each with
                    where the candidate that added it was first seen
        :rtype:     ``dict``
        """
        maps = {p.map_file_key: p.mapping for p in self.parsers}
        for key, found in result.items.items():
            if key in maps and found:
                # no item of the round is given a value another is
                maps[key].reserve(list(found))
        summary = {}
        for key, item in allocation_order(result):
            mapping = maps.get(key)
            if mapping is None or mapping.candidate(item) is None:
                continue
            count = len(mapping.dataset)
            mapping.get(item)
            for new in _added_keys(mapping, count):
                summary.setdefault(key, {}).setdefault(
                    new, result.items[key][item][0])
        if self.pass_two_started:
            # a short name is replaced where the map knows it, and pass two
            # of an earlier report did not
            self.late_names.update(
                item for item in summary.get('hostname_map', {})
                if '.' not in item)
        return summary

    def obfuscate_file(self, filename):
        with self.late_round():
            self.main_archive.obfuscate_arc_file(filename)
        self.report_failed_files(self.main_archive)

    def obfuscate_symlinks(self, archive):
        """Iterate over symlinks in the archive and obfuscate their names.
        The content of the link target will have already been cleaned, and this
        second pass over just the names of the links is to ensure we avoid a
        possible race condition dependent on the order in which the link or the
        target get obfuscated.

        :param archive:     The archive being obfuscated
        :type archive:      ``SoSObfuscationArchive``

        :returns:   The symlinks that could not be renamed, by their paths
                    in the archive
        :rtype:     ``list``
        """
        self.log_info("Obfuscating symlink names", caller=archive.archive_name)
        unrenamed = []
        for symlink in archive.get_symlinks():
            # relative name of the symlink in the archive
            _sym = _link_name(archive, symlink)
            try:
                # don't obfuscate symlinks for files that we skipped the first
                # obfuscation of, as that would create broken links
                if _skipped_by_all(self.parsers, _sym):
                    self.log_debug(
                        f"Skipping obfuscation of symlink {_sym} due to skip "
                        f"pattern match"
                    )
                    continue
                self.log_debug(f"Obfuscating symlink {_sym}",
                               caller=archive.archive_name)
                # current target of symlink, again relative to the archive
                _target = os.readlink(symlink)
                archive.set_miss_context(_sym)
                # get the potentially renamed symlink name, this time the full
                # path as it exists on disk
                _ob_sym_name = os.path.join(
                    archive.extracted_path,
                    archive.fit_path_name_max(self._obfuscate_name(_sym),
                                              _sym)
                )
                # get the potentially renamed relative target filename
                _ob_target = archive.fit_path_name_max(
                    self._obfuscate_name(_target), _target
                )

                # if either the symlink name or the target name has changed,
                # recreate the symlink
                if (_ob_sym_name != symlink) or (_ob_target != _target):
                    os.remove(symlink)
                    os.symlink(_ob_target, _ob_sym_name)
                    # where the directory renames have left it
                    archive.note_rename(os.path.dirname(_sym),
                                        os.path.basename(_ob_sym_name),
                                        os.path.basename(_sym), current=True)
            except CleanerFatalError:
                raise
            except Exception as err:
                unrenamed.append(_sym)
                self.log_debug(f"could not rename symlink '{_sym}': {err}",
                               caller=archive.archive_name)
        return unrenamed

    def obfuscate_directory_names(self, archive):
        """For all directories that exist within the archive, obfuscate the
        directory name if it contains sensitive strings found during
        execution. A directory whose obfuscated name something beside it
        has already, as when two names obfuscate to one, is given the first
        free one of that name with -1, -2 and so on appended. A directory
        that still cannot be renamed keeps its name, and the others are
        still renamed.

        :returns:   The directories that could not be renamed, by their
                    paths in the archive
        :rtype:     ``list``
        """
        self.log_info("Obfuscating directory names in archive "
                      f"{archive.archive_name}")
        unrenamed = []
        for dirpath in sorted(archive.get_directory_list(), reverse=True):
            # in name order, so that of two names that obfuscate to one
            # the same one is given it on every run
            for _name in sorted(os.listdir(dirpath)):
                _dirname = os.path.join(dirpath, _name)
                if os.path.isdir(_dirname):
                    rel_dir = os.path.relpath(_dirname,
                                              archive.extracted_path)
                    archive.set_miss_context(rel_dir)
                    try:
                        _ob_dirname = archive.fit_name_max(
                            self._obfuscate_name(_name)
                        )
                    except CleanerFatalError:
                        raise
                    except Exception as err:
                        unrenamed.append(rel_dir)
                        self.log_debug(f"could not obfuscate the name of "
                                       f"directory '{rel_dir}': {err}",
                                       caller=archive.archive_name)
                        continue
                    if _ob_dirname != _name:
                        _ob_path = _free_path(dirpath, _ob_dirname)
                        try:
                            os.rename(_dirname, _ob_path)
                            archive.note_rename(os.path.dirname(rel_dir),
                                                os.path.basename(_ob_path),
                                                _name)
                        except OSError as err:
                            unrenamed.append(rel_dir)
                            self.log_debug(f"could not rename directory "
                                           f"'{rel_dir}': {err}",
                                           caller=archive.archive_name)
        return unrenamed

    # TODO: this is a duplicate method from SoSObfuscationArchive but we can't
    # easily remove either of them..?
    def obfuscate_string(self, string_data):
        """The obfuscated form of a name: an archive's, a map's, or one
        report and collect write their output under.

        :raises CleanerFatalError: if a parser fails on it, as it would
                                   otherwise be written as it is
        """
        try:
            return self._obfuscate_name(string_data)
        except CleanerFatalError:
            raise
        except Exception as err:
            raise CleanerFatalError(
                f"a name could not be obfuscated: {err!r}") from err

    def _obfuscate_name(self, name):
        with self.late_round():
            for parser in self.parsers:
                name = parser.parse_string_for_keys(name)
        return name

    def prepare_lookups(self):
        """Make the tables the parsers look known items up in, once, before
        the workers of pass two are started, see
        ``SoSCleanerParser.prepare_lookups()``.
        """
        for parser in self.parsers:
            parser.prepare_lookups()

    def owner_name(self, name):
        """An owner or group name of an archive member as the maps write it
        where it stands in a file: a user name or keyword is replaced, and
        nothing gets a value it did not have.
        """
        parsers = [p for p in self.parsers
                   if p.map_file_key in ('username_map', 'keyword_map')]
        for parser in parsers:
            parser.mapping.freeze()
        try:
            for parser in parsers:
                name = parser.parse_line(name)[0]
        finally:
            # after pass two, whose misses are already counted
            for parser in parsers:
                parser.mapping.thaw()
        return name

    def dress_ledger(self, ledger):
        """Have ``ledger`` write owner and group names as the maps do, see
        ``MemberLedger.written_name()``, and work them out now, while the
        maps are complete.

        :returns:   ``ledger``
        """
        ledger.obfuscate = self.owner_name
        ledger.kept_names = set(self.kept_usernames)
        ledger.prepare_names()
        return ledger

    def output_ledger(self):
        """The ledger for sos report or sos collect to write the archive
        they package with: report finds each member's file on the host by
        the path it was collected from, under the name cleaning gave it,
        and both write owner names as the maps do.

        :rtype: ``MemberLedger``
        """
        arc = self.main_archive
        if arc is not None and not arc.is_nested and arc.ledger is not None:
            return self.dress_ledger(arc.ledger)
        return self.dress_ledger(MemberLedger())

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
            self.ui_log.warning(
                f"WARNING: {failed} paths in {path} could not be given back "
                f"the mode, owner or times they came with")

    def write_stats_to_manifest(self):
        """Write some cleaner-level, non-report-specific stats to the manifest
        """
        parse_sec = self.cleaner_md.add_section('parsers')
        for parser in self.parsers:
            _sec = parse_sec.add_section(parser.name.replace(' ', '_').lower())
            _sec.add_field('entries', len(parser.mapping.dataset.keys()))

# vim: set et ts=4 sw=4 :
