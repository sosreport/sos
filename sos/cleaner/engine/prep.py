# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""What the maps are given before any archive is cleaned: what the
preppers read of each archive, such as its hostname, its /etc/hosts and
its users, and for a sos collect archive the names a read-ahead of every
node finds, so that each node is cleaned knowing them all.
"""

import os

import sos.cleaner.preppers

from sos.cleaner.archives import MANIFEST
from sos.cleaner.exceptions import CleanerFatalError, system_failure
from sos.cleaner.engine.harvest import (Harvest, NodeHarvest, PrepPaths,
                                        harvest_file)
from sos.cleaner.engine.rounds import added_keys
from sos.cleaner.engine.scan import ScanResult
from sos.utilities import ImporterHelper, import_module


def dataset_sizes(parsers):
    """``{map key: dataset size}`` of ``parsers``, for ``added_keys()``."""
    return {p.map_file_key: len(p.mapping.dataset) for p in parsers}


def parser_kind(parser):
    """The first word of ``parser``'s name in lower case, 'hostname' for
    the Hostname Parser, by which the preppers key what they give it.
    """
    return parser.name.lower().split()[0]


def prep_material(parsers, archive, prepper):
    """Read what ``prepper`` gives each of ``parsers`` for ``archive``,
    ahead of the allocation round that feeds it to the maps.

    :returns:   ``{parser name: (files, items, regex_items, kinds)}``:
                the files to parse as ``[(path, content), ...]``, the items
                in seeding order, the regex items, and the kind of each item
                that is not a plain one, see ``SoSPrepper.item_kinds()``
    :rtype:     ``dict``
    """
    material = {}
    for parser in parsers:
        pname = parser_kind(parser)
        files = []
        for _file in prepper.get_parser_file_list(pname, archive):
            content = archive.get_file_content(_file)
            if content:
                files.append((_file, content))
        items = prepper.sort_items(
            pname, prepper.get_items_for_map(pname, archive))
        material[pname] = (files, items, sorted(prepper.regex_items[pname]),
                           prepper.item_kinds(pname))
    return material


def get_preppers(opts):
    """Every prepper available, in the order of their priority, each given
    the run's options ``opts``.

    :rtype:     A generator of ``SoSPrepper`` items
    """
    helper = ImporterHelper(sos.cleaner.preppers)
    preps = []
    for _prep in helper.get_modules():
        preps.extend(import_module(f"sos.cleaner.preppers.{_prep}"))
    for prepper in sorted(preps, key=lambda x: x.priority):
        yield prepper(options=opts)


def _harvested(parser, harvests, result):
    """Add to ``result`` the candidates of ``parser``'s map among what
    ``harvests`` read for it, see ``Prepping.allocate_read_ahead()``."""
    key = parser.map_file_key
    mapping = parser.mapping
    kinds = {}
    for harvest in harvests:
        kinds.update(harvest.kinds.get(key, {}))
    for line, found_in, candidate in (
            (0, 'in_names', mapping.candidate_in_name),
            (1, 'names', mapping.candidate)):
        where = {}
        for harvest in harvests:
            for name, rel_name in getattr(harvest, found_in).get(
                    key, {}).items():
                where.setdefault(name,
                                 os.path.join(harvest.source, rel_name))
        # by where each was first seen, as pass one orders them, and by
        # name within a file
        for rank, name in enumerate(sorted(where)):
            if mapping.value_known(name):
                continue
            item = candidate(name)
            if item is not None:
                result.add(key, item, (where[name], line, rank),
                           kinds.get(name))


class Prepping():
    """The prepping of a run's maps, before any archive is cleaned.

    :param cleaner:     The cleaner whose maps are prepped
    :type cleaner:      ``SoSCleaner``
    """

    def __init__(self, cleaner):
        self.cleaner = cleaner
        self.parsers = cleaner.parsers
        # what read_ahead() read of a nested archive's reports
        self.harvests = []
        # names the preppers know that are too short to be obfuscated
        self.short_names = set()

    def preload(self):
        """Before doing the actual obfuscation, if we have multiple archives
        to obfuscate then we need to preload each of them into the mappings
        to ensure that node1 is obfuscated in node2 as well as node2 being
        obfuscated in node1's archive.
        """
        cleaner = self.cleaner
        cleaner.log_info("Pre-loading all archives into obfuscation maps")
        # read first: fetching a file from a node's compressed tarball is
        # slow, and the mapping file's lock, which keeps other runs
        # waiting, is held only while the maps give out values
        prepped = [
            (prepper, archive,
             prep_material(self.parsers, archive, prepper))
            for prepper in get_preppers(cleaner.opts)
            for archive in cleaner.report_paths
        ]
        self.keep_items(prepper for prepper, _, _ in prepped)
        sizes = dataset_sizes(self.parsers)
        with cleaner.rounds.locked():
            self._reserve(prepped)
            # then pump it into the maps
            for prepper, archive, found in prepped:
                with cleaner.rounds.values_as_found(archive):
                    self.prepare_archive(archive, prepper, found)
        self._load_audit_logs()
        cleaner.main_archive.set_parsers(self.parsers)
        self.warn_of_short_names(sizes)

    def prepare_archive(self, archive, prepper, found=None):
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

        :param found:   What ``prep_material()`` read for the two; read now
                        if not given
        :type found:    ``dict``
        """
        log_debug = self.cleaner.log_debug
        if found is None:
            found = prep_material(self.parsers, archive, prepper)
        for _parser in self.parsers:
            _parser.mapping.initializing = True
            pname = parser_kind(_parser)
            files, map_items, regex_items, kinds = found[pname]
            if _parser.mapping.prep_in_pass_one:
                files = []
            _parser.mapping.mark_known(regex_items)
            for _file, content in files:
                log_debug(f"Prepping {pname} parser with file {_file} "
                          f"from {archive.ui_name}")
                sizes = dataset_sizes([_parser])
                self._allocate_file(_parser, _file, content)
                self.note_first_seen([_parser], sizes, archive, path=_file)
            if map_items:
                log_debug(f"Prepping {pname} mapping with items from "
                          f"{archive.ui_name}")
                sizes = dataset_sizes([_parser])
                for item in map_items:
                    _parser.mapping.add_item(item, kinds.get(item))
                self.note_first_seen([_parser], sizes, archive,
                                     prepper=prepper.name)
                # a domain, as 'lan', is no host's or user's name
                self.short_names.update(
                    item for item in map_items
                    if _parser.mapping.too_short(item) and
                    kinds.get(item) != 'domain')

            for ritem in regex_items:
                _parser.mapping.add_regex_item(ritem)
            _parser.mapping.initializing = False
            _parser.mapping.generate_compiled_regexes()
        archive.set_parsers(self.parsers)

    def _allocate_file(self, parser, path, content):
        """Give the items of ``parser`` in ``content``, the file ``path``,
        their values in one allocation round, as pass one's are given
        theirs: networks first, so that a network a line names before the
        larger one that holds it is still placed inside it.
        """
        result = ScanResult()
        for lineno, line in enumerate(content.splitlines(), start=1):
            try:
                for item, column in parser.scan_line(line):
                    result.add(parser.map_file_key, item,
                               (path, lineno, column),
                               parser.match_kind(line, column))
            except CleanerFatalError:
                raise
            except Exception as err:
                self.cleaner.log_debug(
                    f"Failed to prep {parser_kind(parser)} map from {path}: "
                    f"{err}")
        self.cleaner.rounds.allocate(result)

    def keep_items(self, preppers):
        """Have each map give the items ``preppers`` keep for it no value,
        in any case, and keep them as written, owners included: see
        ``SoSPrepper.kept_items()``. Every archive's are kept before any is
        fed to the maps: one node's user 'fedora' would rewrite the OS name
        in all of them.

        :param preppers:    The preppers, having read every archive
        :type preppers:     ``iterable``
        """
        nikon = {}
        for prepper in preppers:
            for kind, items in prepper.kept_items().items():
                nikon.setdefault(kind, set()).update(items)
        for parser in self.parsers:
            items = nikon.get(parser_kind(parser))
            if items:
                parser.mapping.keep(items)

    def _reserve(self, prepped):
        """Tell each map the real items the preppers are about to feed it,
        from every archive, before any of them is given a value: see
        ``SoSMap.reserve()``.

        :param prepped: ``(prepper, archive, material)`` for each pair,
                        the last as ``prep_material()`` read it
        :type prepped:  ``list``
        """
        for parser in self.parsers:
            pname = parser_kind(parser)
            real = []
            for _, _, found in prepped:
                files, items = found[pname][:2]
                real.extend(items)
                for _, content in files:
                    for line in content.splitlines():
                        real.extend(item for item, _ in parser.scan_line(line))
            if real:
                parser.mapping.reserve(real)

    def _load_audit_logs(self):
        """Feed the maps the names in every archive's audit logs, see
        ``SoSPrepper.get_audit_items()``.
        """
        cleaner = self.cleaner
        cleaner.log_debug("Pre-loading audit logs from all archives")
        parsers_dict = {parser_kind(p): p for p in self.parsers}
        parser_audits_map = []
        for prepper in get_preppers(cleaner.opts):
            if prepper.audit_logs_re and prepper.name in parsers_dict.keys():
                parser_audits_map.append(
                    (prepper, parsers_dict[prepper.name]))
        audit_parsers = [parser for _, parser in parser_audits_map]
        for archive in cleaner.report_paths:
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
                sizes = dataset_sizes(audit_parsers)
                # the log was read without the mapping file's lock; a
                # round opens only if it holds an item that needs a value
                with cleaner.rounds.late():
                    self.audit_content(content, parser_audits_map, _file)
                self.note_first_seen(audit_parsers, sizes, archive,
                                     path=_file)
                n += 1
                _file = f'var/log/audit/audit.log.{n}'

    def audit_content(self, content, parser_audits_map, _file):
        """Feed the maps the names in ``content``, an audit log.

        :param parser_audits_map:   ``(prepper, parser)`` for each prepper
                                    that reads audit logs
        :type parser_audits_map:    ``list``
        """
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
                self.cleaner.log_debug(
                    f"Failed to prep content from {_file}: {err}"
                )

    def note_first_seen(self, parsers, sizes, archive, path=None,
                        prepper=None):
        """In a dry run, record where every key each of ``parsers`` gained
        since ``sizes`` was first seen, unless the key already has a place:
        the file ``path`` in ``archive``, or the list ``prepper`` gave.

        :param sizes:   ``{map key: dataset size}`` from ``dataset_sizes()``
        :type sizes:    ``dict``
        """
        if not self.cleaner.dry_run:
            return
        where = (os.path.join(archive.archive_name, path) if path else
                 f"{archive.archive_name} ({prepper} prepper)")
        for parser in parsers:
            found = self.cleaner.proposed.setdefault(parser.map_file_key, {})
            for item in added_keys(parser.mapping,
                                   sizes[parser.map_file_key]):
                found.setdefault(item, where)

    def read_ahead(self):
        """Read every report of a nested archive once, before any is
        prepped, see ``sos.cleaner.engine.harvest``: the preppers then
        read their files from what was kept, and ``allocate_read_ahead()``
        gives the names every report holds their values before any is
        cleaned. The nested archive's own files are read where they are.
        """
        cleaner = self.cleaner
        cleaner.ui_log.info("Reading each report before obfuscating any...")
        wanted = PrepPaths()
        for prepper in get_preppers(cleaner.opts):
            try:
                prep_material(self.parsers, wanted, prepper)
            except Exception as err:
                cleaner.log_debug(f"Could not list what the {prepper.name} "
                                  f"prepper reads: {err}")
        # for cleaned_before, which prepping reads first: kept here, it is
        # not read from the end of the node's tarball
        wanted.paths.add(MANIFEST)
        for index, harvest in NodeHarvest(cleaner, cleaner.report_paths,
                                          wanted).run().items():
            archive = cleaner.report_paths[index]
            archive.prep_files = harvest.prep_files
            archive.members_read = frozenset(harvest.members)
            self.harvests.append(harvest)
        readers = [parser for parser in self.parsers if parser.reads_ahead]
        outer = cleaner.nested_archive
        # a directory target is where it is, and counts as not extracted
        root = getattr(outer, 'extracted_path', None)
        if not readers or not root or not os.path.isdir(root):
            return
        nodes = {arc.archive_path for arc in cleaner.report_paths}
        nodes.update(cleaner.unreadable_nodes)
        own = Harvest(outer.archive_name)
        outer.set_parsers(self.parsers)
        # a directory it cannot list is dropped before pass one
        for dirname, _, files in outer.walk(root):
            for fname in sorted(files):
                path = os.path.join(dirname, fname)
                if path in nodes:
                    continue
                try:
                    harvest_file(outer, readers, path, own)
                except Exception as err:
                    if system_failure(err):
                        raise CleanerFatalError(
                            f"'{path}' could not be read: {err!r}") from err
                    cleaner.log_debug(f"could not read '{path}' ahead: {err}")
        self.harvests.append(own)

    def allocate_read_ahead(self):
        """Give the names ``read_ahead()`` found the values that pass one
        of the report they are in would give them, once the preppers have
        loaded the domains: a candidate's short name is then known in
        every report. The order is that of the names, so the values are
        the same whatever order the reports were read in. What the reads
        kept for the preppers is let go.
        """
        cleaner = self.cleaner
        for archive in cleaner.report_paths:
            archive.prep_files = archive.members_read = None
        harvests, self.harvests = self.harvests, []
        result = ScanResult()
        for parser in self.parsers:
            if harvests and parser.reads_ahead:
                _harvested(parser, harvests, result)
        if not result.items:
            return
        with cleaner.rounds.locked():
            summary = cleaner.rounds.allocate(result)
        if cleaner.dry_run:
            proposed = cleaner.proposed
            for key, found in summary.items():
                for item, path in found.items():
                    proposed.setdefault(key, {}).setdefault(item, path)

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
                item for item in added_keys(parser.mapping,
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
        self.cleaner.ui_log.warning(f"WARNING: {msg}")
        self.cleaner.log_info(msg)
        if not self.cleaner.opts.quiet:
            print(f"The names, which no log holds: {named}")

# vim: set et ts=4 sw=4 :
