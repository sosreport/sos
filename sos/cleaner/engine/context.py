# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""What the parts of one run of the cleaner work with, in place of the
cleaner itself: its settings, its parsers and their allocation rounds, its
child processes, its logs, and where its parts put what they report back.
``Prepping``, ``NodeHarvest``, ``CollectScan``, ``ArchivePipeline`` and
``ArchiveRun`` take a ``RunContext``; the cleaner reads their results from
its ``RunResults`` once they are done.
"""

import re
from collections import namedtuple

from sos.cleaner.exceptions import CleanerFatalError, error_text
from sos.cleaner.engine.scan import module_words_in, plugins_in
from sos.cleaner.mappings import shared_pass
from sos.cleaner.parsers.claims import LineClaims


# an owner's login with its domain, as SSSD and winbind name one:
# 'DOMAIN\login', 'DOMAIN+login' or 'login@domain'
_QUALIFIED = re.compile(r'[^\\+@]+[\\+]([^\\+@]+)|([^\\+@]+)@[^\\+@]+')


def cleaner_message(msg, caller=None):
    """``msg`` as the cleaner logs it, tagged with ``caller`` if given."""
    return f"[cleaner{f':{caller}' if caller else ''}] {msg}"


def listed(names, shown=10):
    """``names`` sorted and joined, as the console lists them: the first
    ``shown`` of them, and how many more there are.

    :rtype:     ``str``
    """
    names = sorted(names)
    said = ', '.join(names[:shown])
    if len(names) > shown:
        said += f" and {len(names) - shown} more"
    return said


def keywords_given(parsers):
    """The items given as keywords to the maps of ``parsers``, in lower
    case.

    :rtype:     ``set``
    """
    return {item.lower() for parser in parsers
            if parser.mapping.obfuscated_everywhere
            for item in parser.mapping.dataset}


class ArchiveCounts(namedtuple('ArchiveCounts', [
        'files_obfuscated', 'substitutions', 'removed_files', 'missed',
        'unrenamed', 'failed_files', 'missed_files'])):
    """What pass two of one archive counted: the files it changed, the
    substitutions it made, the files it removed, the items it found that
    pass one had not, the directories and symlinks it could not rename,
    the names of the files it could not obfuscate and removed, and the
    files and names those items were left in.
    """

    __slots__ = ()


class RunOptions():
    """The settings of a run that its parts read, taken from the cleaner's
    options when the cleaner is made.

    :param jobs:            How many processes may work at once
    :type jobs:             ``int``

    :param quiet:           Whether the console is spared the progress
                            lines
    :type quiet:            ``bool``

    :param dry_run:         Whether the run scans and allocates only
    :type dry_run:          ``bool``

    :param tmpdir:          Where the run's scratch files go
    :type tmpdir:           ``str``

    :param prep_options:    The options the preppers are given, see
                            ``get_preppers()``
    :type prep_options:     ``SoSOptions``

    :param console_shipped: Whether the console's log ships, as sos report
                            and sos collect ship it as sos_logs/ui.log: its
                            lines then name an archive by its name, as the
                            sos log does, not by its path
    :type console_shipped:  ``bool``
    """

    def __init__(self, jobs=1, quiet=False, dry_run=False, tmpdir=None,
                 prep_options=None, console_shipped=False):
        self.jobs = max(jobs, 1)
        self.quiet = quiet
        self.dry_run = dry_run
        self.tmpdir = tmpdir
        self.prep_options = prep_options
        self.console_shipped = console_shipped


class RunResults():
    """What the parts of a run report back, for the cleaner to sum up the
    run with and to set its exit status by.
    """

    def __init__(self):
        # the archives cleaned, to be written, in order
        self.completed_reports = []
        # how many items pass two found, in any archive, that pass one had
        # not: report and collect read this for their exit status
        self.missed = 0
        # how many directories, in any archive, could not be renamed and
        # keep a name that was to be obfuscated
        self.unrenamed = 0
        # how many files and names, in any archive, those items were left
        # in, which the log names
        self.missed_files = 0
        # the archives a dry run could not scan
        self.unscanned = []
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
        # the host and user names left as written for being too short, and
        # whether they were said, see RunContext.warn_of_short_names()
        self.short_names = set()
        self.short_names_said = False

    def propose(self, key, item, where):
        """Note, for a dry run, that ``item`` of the map ``key`` was first
        seen at ``where``, unless it was seen somewhere already.
        """
        self.proposed.setdefault(key, {}).setdefault(item, where)

    def count(self, counts):
        """Add the ``ArchiveCounts`` of one archive's pass two."""
        self.missed += counts.missed
        self.unrenamed += counts.unrenamed
        self.missed_files += counts.missed_files
        self.failed_files.extend(counts.failed_files)


class RunContext():
    """What the parts of one run of the cleaner work with, see the
    module's docstring.

    :param options:     The run's settings
    :type options:      ``RunOptions``

    :param parsers:     The run's parsers, each with a map of its own,
                        which its ``map_file_key`` names everywhere
    :type parsers:      ``list``

    :param rounds:      Where and when their maps give out values
    :type rounds:       ``AllocationRounds``

    :param children:    The child processes at work for the run
    :type children:     ``Children``

    :param manifest:    The cleaner's section of the manifest, which each
                        archive cleaned adds a section to
    :type manifest:     ``SoSMetadata``

    :param soslog:      The sos log
    :param ui_log:      The console's log
    """

    def __init__(self, options, parsers, rounds, children, manifest,
                 soslog, ui_log):
        keys = [parser.map_file_key for parser in parsers]
        shared = sorted({key for key in keys if keys.count(key) > 1})
        if shared:
            raise TypeError(
                f"parsers share the map key {', '.join(map(repr, shared))}: "
                f"items are found, given values and written by that key, "
                f"so each parser's map needs one of its own")
        self.options = options
        self.parsers = parsers
        # the step of the run the maps are in, see Pass
        self.run_pass = shared_pass(p.mapping for p in parsers)
        self.rounds = rounds
        self.children = children
        self.manifest = manifest
        self.soslog = soslog
        self.ui_log = ui_log
        self.results = RunResults()

    def log_debug(self, msg, caller=None):
        self.soslog.debug(cleaner_message(msg, caller))

    def log_info(self, msg, caller=None):
        self.soslog.info(cleaner_message(msg, caller))

    def scan_starts(self):
        """Tell each map that a pass one starts, see
        ``SoSMap.scan_starts()``."""
        for parser in self.parsers:
            parser.mapping.scan_starts()

    def leave_plugin_words(self, plugins, paths):
        """Have each map keep as words the words of the names of the plugins
        that ran for the archive, or for any report of a collect: ``plugins``
        as pass one read them from a report's manifest, and the directories
        right under sos_commands/ of ``paths``, and the words of its kernel
        modules' names, see ``SoSMap.leave_report_words()``. The console and
        the log say how many names are kept as words, and the console alone
        which, as the short names are given, see
        ``warn_of_short_names()``: the logs ship in the archive,
        sos_logs/ui.log too, and a name that is one of a report's host names,
        though met only under a domain of one label, would stay there as
        written.
        """
        paths = list(paths)
        plugins = set(plugins) | plugins_in(paths)
        modules = module_words_in(paths)
        cereal = set()
        for parser in self.parsers:
            cereal.update(parser.mapping.leave_report_words(plugins, modules))
        # a user name or keyword is replaced wherever it stands, see
        # prepare_lookups()
        cereal.difference_update(*self._whole_words().values())
        if not cereal:
            return
        msg = (f"Host names that are common words, words sos itself "
               f"writes in a report's paths, or names met only under a "
               f"domain of one label, are obfuscated only where they "
               f"stand with more than the word, as in a full host name: "
               f"{len(cereal)} of them. Name any with --keywords to have it "
               f"obfuscated wherever it stands.")
        self.ui_log.warning(f"WARNING: {msg}")
        self.log_info(msg)
        if not self.options.quiet:
            print(f"Names kept as words, listed here and in no log: "
                  f"{listed(cereal)}")

    def add_short_names(self, added):
        """Note which keys a round of pass one added are left as written
        for being too short, see ``SoSMap.too_short()``, as the 'db1' of
        a 'db1.example.com' that only a log names, for
        ``warn_of_short_names()``.

        :param added:   The keys the round added, ``{map key: {item:
                        position}}``, see ``AllocationRounds.allocate()``
        :type added:    ``dict``
        """
        for parser in self.parsers:
            self.results.short_names.update(
                item for item in added.get(parser.map_file_key, ())
                if parser.mapping.too_short(item))

    def warn_of_short_names(self):
        """Say which names the run met are left as written for being too
        short, once every pass one has given its items their values: those
        the preppers gave, and those the maps made of them, see
        ``Prepping.note_short_names()``, and those pass one added, see
        ``add_short_names()``. Nothing else tells the user that such a name
        stays in the archive. It is said once in a run, and the names are
        given on the console alone: the logs ship in the archive, where
        they would stay as written too.
        """
        results = self.results
        if results.short_names_said or not results.short_names:
            return
        results.short_names_said = True
        count = len(results.short_names)
        one = count == 1
        msg = (f"{count} host or user {'name' if one else 'names'} "
               f"of three characters or fewer {'is' if one else 'are'} left "
               f"as written wherever {'it stands' if one else 'they stand'} "
               f"alone. Name a user with --usernames, or any name with "
               f"--keywords, to have it obfuscated.")
        self.ui_log.warning(f"WARNING: {msg}")
        self.log_info(msg)
        if not self.options.quiet:
            print(f"Short names left as written, listed here and in no "
                  f"log: {listed(results.short_names)}")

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
                f"a name could not be obfuscated: "
                f"{error_text(err)}") from err

    def obfuscate_name(self, name):
        """The obfuscated form of ``name``, a file's, a directory's or a
        symlink's, as ``obfuscate_string()`` gives it, but with a parser's
        failure raised as it is, for the caller to keep the name.
        """
        claims = LineClaims(name)
        with self.rounds.late():
            for parser in self.parsers:
                parser.claim_name(claims)
        return claims.text()

    def prepare_lookups(self):
        """Make the tables the parsers look known items up in, once, before
        the workers of pass two are started, see
        ``SoSCleanerParser.prepare_lookups()``.
        """
        whole = self._whole_words()
        keywords = keywords_given(self.parsers)
        for parser in self.parsers:
            parser.heed_whole_words(whole, keywords)

    def heed_keywords(self):
        """Hand each map the items given as keywords, see
        ``SoSMap.heed_keywords()``, once the words of the archive's
        plugins are left, see ``leave_plugin_words()``, for the round's
        last step, see ``Rounds.allocate_noted()``."""
        keywords = keywords_given(self.parsers)
        for parser in self.parsers:
            parser.mapping.heed_keywords(keywords)

    def _whole_words(self):
        """The maps whose items are replaced whole, each with those items,
        see ``SoSMap.whole_items()``.

        :rtype:     ``dict``
        """
        return {parser.mapping: parser.mapping.whole_items()
                for parser in self.parsers if parser.whole_words}

    def owner_name(self, name):
        """An owner or group name of an archive member as the maps write it
        where it stands in a file: the maps of the parsers that clean owner
        names, see ``cleans_owner_names``, replace what they know of it, and
        nothing gets a value it did not have. A login with a domain the maps
        do not know whole is written as its login alone.
        """
        ellingson = [p for p in self.parsers if p.cleans_owner_names]

        def written(text):
            # after pass two, whose misses are already counted
            claims = LineClaims(text)
            with self.run_pass.looking_up():
                for parser in ellingson:
                    parser.claim_line(claims)
            return claims.text()

        qualified = _QUALIFIED.fullmatch(name)
        if qualified and not any(
                p.mapping.known(form) is not None
                for p in ellingson for form in (name, name.lower())):
            # by its login alone: the maps would leave the domain as it is
            login = qualified.group(1) or qualified.group(2)
            new = written(login)
            # as is, which written_name() then leaves out for a person
            return name if new == login else new
        return written(name)

    def dress_ledger(self, ledger):
        """Have ``ledger`` write owner and group names as the maps do, see
        ``MemberLedger.written_name()``, and work them out now, while the
        maps are complete.

        :returns:   ``ledger``
        """
        ledger.obfuscate = self.owner_name
        cleaning = [p for p in self.parsers if p.cleans_owner_names]
        # and the values the maps gave, which owners have where the archive
        # was cleaned before: each is written as it stands
        ledger.kept_names = {name for p in cleaning
                             for name in p.mapping.kept_names}
        ledger.kept_names.update(value for p in cleaning
                                 for value in p.mapping.dataset.values())
        ledger.prepare_names()
        return ledger

    def report_failed_files(self, archive, arc_md=None, failed=None):
        """Report the files that could not be obfuscated and were removed
        from ``archive``: their number as a warning on the console, in the
        log and in the archive's manifest section.

        :param failed:  Their names as the workers sent them; those the
                        archive holds itself, from this process's own
                        calls, are taken with them
        :type failed:   ``list``

        :returns:   Their names, for the caller to count
        :rtype:     ``list``
        """
        failed = sorted((failed or []) + archive.engine.failed_files)
        archive.engine.failed_files = []
        if arc_md is not None:
            arc_md.add_field('files_not_obfuscated', len(failed))
        if failed:
            one = len(failed) == 1
            msg = (f"{len(failed)} {'file' if one else 'files'} could not "
                   f"be obfuscated and {'was' if one else 'were'} removed: "
                   f"{', '.join(failed)}")
            self.ui_log.warning(f"WARNING: {archive.ui_name}: {msg}")
            self.log_info(msg, caller=archive.archive_name)
        return failed

# vim: set et ts=4 sw=4 :
