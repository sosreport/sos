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
import signal
import tempfile
import threading

from argparse import ArgumentTypeError
from pwd import getpwuid

from sos import __version__
from sos.archive import P_LINK
from sos.component import SoSComponent
from sos.cleaner.mapfile import MapFile
from sos.cleaner.archives.members import MemberLedger
from sos.cleaner.engine.rounds import AllocationRounds
from sos.cleaner.exceptions import (CleanerFatalError, CleanerTerminated,
                                    EXIT_FAILED, EXIT_INCOMPLETE,
                                    EXIT_TERMINATED)
from sos.cleaner.engine.pipeline import NODE_LIMIT, ArchivePipeline, free_path
from sos.cleaner.engine.prep import Prepping, dataset_sizes, get_preppers
from sos.cleaner.engine.workers import Children
from sos.cleaner.parsers.ip_parser import SoSIPParser
from sos.cleaner.parsers.mac_parser import SoSMacParser
from sos.cleaner.preppers.keywords import read_keyword_file
from sos.cleaner.parsers.hostname_parser import SoSHostnameParser
from sos.cleaner.parsers.keyword_parser import SoSKeywordParser
from sos.cleaner.parsers.username_parser import SoSUsernameParser
from sos.cleaner.parsers.ipv6_parser import SoSIPv6Parser
from sos.cleaner.archives.sos import (SoSReportArchive, SoSReportDirectory,
                                      SoSCollectorArchive,
                                      SoSCollectorDirectory)
from sos.cleaner.archives.generic import DataDirArchive, TarballArchive
from sos.cleaner.archives.insights import InsightsArchive
from sos.utilities import get_human_readable, is_executable

# Set multiprocessing start method to 'fork' to ensure proper logging
# inheritance. This is particularly important in Python 3.14+ where the
# default changed to 'forkserver'
try:
    multiprocessing.set_start_method('fork', force=True)
except RuntimeError:
    # Start method already set, which is fine
    pass


def _job_count(value):
    """The argparse type of ``--jobs``: a number of workers, at least one,
    as with none nothing would be cleaned.
    """
    count = int(value)
    if count < 1:
        raise ArgumentTypeError('at least one worker process is needed')
    return count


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
        # the child processes at work on the archives being obfuscated
        self.children = Children()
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
        # the target, see set_target_path()
        self.main_archive = None
        # why each report that could not be obfuscated could not be
        self.report_errors = []
        # the files, of any archive, that could not be obfuscated and were
        # removed
        self.failed_files = []
        # whether a directory target has been changed where it is, which
        # a run that stops part way leaves partly cleaned
        self.changed_in_place = False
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
        for _parser in self.parsers:
            _parser.take_options(self.opts)
        self.prep = Prepping(self)
        self.prep.keep_items(get_preppers(self.opts))
        # how much of each map the mapping file filled
        self.loaded_sizes = dataset_sizes(self.parsers)
        self.rounds = AllocationRounds(self.map_file, self.parsers,
                                       self.log_info, self.log_error)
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
        time, see ``ArchivePipeline``: unless --no-overlap says otherwise,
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
        except KeyboardInterrupt as err:
            # a CleanerTerminated for a SIGTERM, or a Ctrl-C
            self.exit_canceled(err)
        except CleanerFatalError as err:
            self.rounds.stop()
            self.restore_targets()
            if self.in_place:
                raise
            self.ui_error(
                f"\nUnable to obfuscate {self.opts.target}: {err}\n"
                "The target was not fully obfuscated and no obfuscated "
                "archive was written.\n"
            )
            self.say_partly_cleaned()
            self.cleanup()
            self._exit(EXIT_FAILED)
        return None

    def restore_targets(self):
        """Give each directory target back the modes, times and owners its
        paths came with, see ``restore_tree()``, when the run stops before
        it would have.
        """
        targets = [self.main_archive, self.nested_archive] + \
            list(getattr(self, 'report_paths', None) or [])
        seen = set()
        for archive in targets:
            if archive is None or archive.is_tarfile or id(archive) in seen:
                continue
            seen.add(id(archive))
            try:
                self.restore_tree(archive)
            except Exception as err:
                self.log_debug(f"Could not restore {archive.archive_name}: "
                               f"{err}")

    def say_partly_cleaned(self):
        """Say that a directory target the run stopped on is changed where
        it is and only partly cleaned, and how to finish it.
        """
        if not self.changed_in_place or self.in_place:
            return
        msg = (f"{self.opts.target} was changed in place and is only partly "
               "cleaned. ")
        if self.opts.no_update:
            msg += ("As --no-update was given, the values it was given are "
                    "in no mapping file: restore it from a copy, if there "
                    "is one, before cleaning it again.")
        else:
            msg += ("Run sos clean on it again with --map-file "
                    f"{self.opts.map_file} to finish cleaning it.")
        self.ui_error(msg)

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
        self.rounds.stop()
        self.restore_targets()
        terminated = isinstance(err, CleanerTerminated)
        self.ui_error(
            f"\nExiting on {'SIGTERM' if terminated else 'user cancel'}. "
            f"The temporary directory {self.tmpdir} was left in place and "
            f"may hold data that has not been obfuscated."
        )
        self.say_partly_cleaned()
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
            self.prep.read_ahead()
        self.start_allocation()
        self.prep.preload()
        self.prep.allocate_read_ahead()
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

        _map = self.rounds.mapping_dict()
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
            final_path = free_path(self.sys_tmp,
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
                    self.rounds.late_names or self.unallocated)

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
        if self.rounds.late_names:
            late = sorted(self.rounds.late_names)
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
        # we have an archive of archives, so repack the obfuscated tarball,
        # under an obfuscated top directory as the tarball's own name is
        arc_name = self.obfuscate_string(self.arc_name) + '-obfuscated'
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
        for dirn, dirs, files in os.walk(
                self.nested_archive.extracted_path,
                onerror=self.nested_archive.note_unlisted):
            # a link to a directory is listed with the directories
            links = [name for name in dirs
                     if os.path.islink(os.path.join(dirn, name))]
            for filename in files + links:
                fname = os.path.join(dirn, filename)
                dname = fname.split(self.nested_archive.extracted_path)[-1]
                dname = dname.lstrip('/')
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
            if os.path.exists(self.archive.name()):
                os.remove(self.archive.name())
            raise CleanerFatalError(
                f"could not write {os.path.basename(self.archive.name())}: "
                f"{err}") from err

    def _add_to_archive(self, path, dest):
        """Copy ``path`` into the archive being built, as ``dest``, and a
        link as a link, to where it points, whether anything is there or
        not. A copy that fails ends the run: the archive would be written
        without the file, and with a node's report cut short, as complete.
        """
        try:
            if os.path.islink(path):
                link = self.archive.check_path(dest, P_LINK)
                if link:
                    os.symlink(os.readlink(path), link)
            else:
                self.archive.add_file(path, dest=dest, strict=True)
        except OSError as err:
            raise CleanerFatalError(
                f"could not copy {dest} into the obfuscated archive: "
                f"{err.strerror or type(err).__name__}") from err

    def start_allocation(self):
        """From here on this run gives out values, in the parent process
        only, and until ``finalize()``. Where the run is to update the
        mapping file, each is given inside a round on that file, see
        ``AllocationRounds.locked()``.
        """
        self.rounds.start(bool(self.opts.map_file and not self.opts.no_update
                               and not self.dry_run))

    def stop_workers(self):
        """Stop every child process still running, see
        ``Children.stop()``.
        """
        self.children.stop()

    def finalize(self):
        """Commit a round still open, and rewrite the private map if
        anything was allocated after execute() wrote it, such as names
        first seen in sos.log, the manifest or an archive name. Report,
        collect and clean call this last; calling it again does nothing,
        and neither does calling it after a fatal error or a cancel.
        """
        if not self.rounds.started:
            return
        try:
            self.rounds.close()
            _map = self.rounds.mapping_dict()
            if self.private_map and self.private_map[1] != _map:
                self.rewrite_private_map(_map)
        finally:
            self.rounds.stop()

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
            # cleaned under the name it has in the archive: cleaning it
            # under its own, the collect's, would rename it
            cleaned = os.path.join(self.tmpdir, 'cleaner.log')
            shutil.copyfile(log_name, cleaned)
            self.obfuscate_file(cleaned)
            shutil.copyfile(cleaned, log_name)
            self._add_to_archive(cleaned, "sos_logs/cleaner.log")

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
        go two at a time, the workers shared between them. The files of
        the collect archive itself are cleaned last.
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
            self.clean_archives(self.report_paths,
                                NODE_LIMIT if piped else 1)
            # finally, obfuscate the nested archive if one exists
            if self.nested_archive:
                if not self.dry_run:
                    if not self.completed_reports:
                        # nothing is moved, removed or cleaned: execute()
                        # fails the run with each report where it was
                        return
                    self._drop_failed_archives()
                    self._replace_obfuscated_archives()
                self.clean_archives([self.nested_archive], 1)
        except KeyboardInterrupt as err:
            self.exit_canceled(err)

    def clean_archives(self, archives, at_once):
        """Clean ``archives`` in order, or in a dry run scan them, with up
        to ``at_once`` of them extracted at one time, see
        ``ArchivePipeline``.
        """
        ArchivePipeline(self, archives, at_once).run()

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
        if not self.nested_archive.is_tarfile:
            self.changed_in_place = True
        for archive in self.completed_reports:
            os.remove(archive.archive_path)
            dest = self.nested_archive.extracted_path
            cleaned = archive.final_archive_path
            tarball = os.path.basename(cleaned)
            # two nodes with one top directory are cleaned to one name
            stem, dot, ext = tarball.partition('.tar')
            taken = 0
            while os.path.lexists(os.path.join(dest, tarball)):
                taken += 1
                tarball = f"{stem}-{taken}{dot}{ext}"
            dest_name = os.path.join(dest, tarball)
            shutil.move(cleaned, dest_name)
            # the directory the node was extracted into, now empty
            with contextlib.suppress(OSError):
                os.rmdir(os.path.dirname(cleaned))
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

    def obfuscate_file(self, filename):
        with self.rounds.late():
            self.main_archive.obfuscate_arc_file(filename)
        self.report_failed_files(self.main_archive)

    # TODO: this is a duplicate method from SoSObfuscationArchive but we can't
    # easily remove either of them..?
    def obfuscate_string(self, string_data):
        """The obfuscated form of a name: an archive's, a map's, or one
        report and collect write their output under.

        :raises CleanerFatalError: if a parser fails on it, as it would
                                   otherwise be written as it is
        """
        try:
            return self.obfuscate_name(string_data)
        except CleanerFatalError:
            raise
        except Exception as err:
            raise CleanerFatalError(
                f"a name could not be obfuscated: {err!r}") from err

    def obfuscate_name(self, name):
        """The obfuscated form of ``name``, a file's, a directory's or a
        symlink's, as ``obfuscate_string()`` gives it, but with a parser's
        failure raised as it is, for the caller to keep the name.
        """
        with self.rounds.late():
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
        where it stands in a file: the maps of the parsers that clean owner
        names, see ``cleans_owner_names``, replace what they know of it, and
        nothing gets a value it did not have.
        """
        parsers = [p for p in self.parsers if p.cleans_owner_names]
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
        ledger.kept_names = {name for p in self.parsers if p.cleans_owner_names
                             for name in p.mapping.kept_names}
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
