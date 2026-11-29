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
its users. The nodes of a sos collect archive are not extracted for it:
what the preppers read is taken from one read of each node's tarball, see
``sos.cleaner.engine.harvest``.
"""

import os
import re

import sos.cleaner.preppers

from sos.cleaner.engine import MANIFEST
from sos.cleaner.exceptions import (CleanerFatalError, error_text,
                                    file_failure)
from sos.cleaner.engine.harvest import NodeHarvest, PrepPaths
from sos.cleaner.engine.rounds import added_keys
from sos.cleaner.engine.scan import ScanResult
from sos.utilities import ImporterHelper, import_module


def dataset_sizes(parsers):
    """``{map key: dataset size}`` of ``parsers``, for ``added_keys()``."""
    return {p.map_file_key: len(p.mapping.dataset) for p in parsers}


def parser_kind(parser):
    """The kind the preppers key what they give ``parser`` by: its
    ``map_file_key`` without '_map', 'hostname' for the hostname map's. A
    parser class serves as one of its instances does.
    """
    key = parser.map_file_key
    return key[:-len('_map')] if key.endswith('_map') else key


def check_kinds(prepper, given, kinds):
    """Raise a TypeError where a key of ``given``, what ``prepper`` gives
    by parser kind, is none of ``kinds``, those of every parser the run
    has, a disabled one's among them: its items would reach no map.
    """
    murphy = sorted(set(given) - set(kinds))
    if murphy:
        raise TypeError(
            f"{type(prepper).__name__} gives items for "
            f"{', '.join(map(repr, murphy))}, the kind of no parser")


# a prepper's method for a parser kind, the kind group 1 or 2, see
# SoSPrepper.get_items_for_map() and get_parser_file_list()
_KIND_METHOD = re.compile(r'^_get_items_for_(\w+)$|^_get_(\w+)_file_list$')


def check_methods(prepper, kinds):
    """Raise a TypeError where a method of ``prepper`` for a parser kind,
    as ``_get_items_for_hostname()`` or ``_get_ip_file_list()``, names
    none of ``kinds``: nothing would call it, and what it gives would
    reach no map.
    """
    named = {match.group(1) or match.group(2)
             for match in map(_KIND_METHOD.match, dir(prepper)) if match}
    phantoms = sorted(named - set(kinds))
    if phantoms:
        raise TypeError(
            f"{type(prepper).__name__} has methods for "
            f"{', '.join(map(repr, phantoms))}, the kind of no parser")


def prep_material(parsers, archive, prepper, kinds=None):
    """Read what ``prepper`` gives each of ``parsers`` for ``archive``,
    ahead of the allocation round that feeds it to the maps, see
    ``check_kinds()`` and ``check_methods()`` for ``kinds``, by default
    those of ``parsers``.

    :returns:   ``{parser kind: (files, items, regex_items, kinds)}``:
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
    if kinds is None:
        kinds = material
    check_methods(prepper, kinds)
    check_kinds(prepper, prepper.regex_items, kinds)
    check_kinds(prepper, prepper.domains, kinds)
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


class Prepping():
    """The prepping of a run's maps, before any archive is cleaned.

    :param context:     What the run whose maps are prepped works with
    :type context:      ``RunContext``

    :param kinds:       The kinds of every parser the run has, a disabled
                        one's among them, see ``check_kinds()``; by default
                        those of the context's parsers
    :type kinds:        ``set``
    """

    def __init__(self, context, kinds=None):
        self.context = context
        self.parsers = context.parsers
        self.kinds = frozenset(
            kinds if kinds is not None else map(parser_kind, self.parsers))
        # names the preppers know that are too short to be obfuscated
        self.short_names = set()
        # the domains of one label the preppers gave, see
        # warn_of_single_labels()
        self.labels_given = set()

    def preppers(self):
        """Every prepper, see ``get_preppers()``"""
        return get_preppers(self.context.options.prep_options)

    def preload(self, archives, collect=None):
        """Before doing the actual obfuscation, if we have multiple archives
        to obfuscate then we need to preload each of them into the mappings
        to ensure that node1 is obfuscated in node2 as well as node2 being
        obfuscated in node1's archive.

        :param archives:    Every archive of the run
        :type archives:     ``list``

        :param collect:     The nested archive that holds them, if any,
                            whose nodes' names are fed the maps too, see
                            ``_node_names()``
        :type collect:      ``SoSObfuscationArchive``
        """
        context = self.context
        context.log_info("Pre-loading all archives into obfuscation maps")
        # read first: fetching a file from a node's compressed tarball is
        # slow, and the mapping file's lock, which keeps other runs
        # waiting, is held only while the maps give out values
        prepped = [
            (prepper, archive,
             prep_material(self.parsers, archive, prepper, self.kinds))
            for prepper in self.preppers()
            for archive in archives
        ]
        for msg in dict.fromkeys(msg for prepper, _, _ in prepped
                                 for msg in prepper.warnings):
            context.ui_log.warning(f"WARNING: {msg}")
            context.log_info(msg)
        if collect is not None:
            prepped.extend(self._node_names(collect))
        self.keep_items(prepper for prepper, _, _ in prepped)
        sizes, labels = self._feed(prepped)
        self._load_audit_logs(archives)
        self.warn_of_short_names(sizes)
        self.warn_of_single_labels(labels)
        self.say_named_before()

    def _feed(self, prepped):
        """Pump what the preppers read, ``(prepper, archive, material)``,
        into the maps, in one round.

        :returns:   ``{map key: dataset size}`` and the domains of one
                    label the maps held as the round opened, with what
                    other runs committed folded in, see
                    ``warn_of_short_names()`` and ``warn_of_single_labels()``
        :rtype:     ``tuple``, ``(dict, frozenset)``
        """
        rounds = self.context.rounds
        with rounds.locked():
            sizes = dataset_sizes(self.parsers)
            labels = self._single_labels()
            self._reserve(prepped)
            for prepper, archive, found in prepped:
                with rounds.values_as_found(archive):
                    self.prepare_archive(archive, prepper, found)
        return sizes, labels

    def _single_labels(self):
        return frozenset().union(*(
            parser.mapping.single_labels() for parser in self.parsers
            if parser.map_file_key == 'hostname_map'))

    def name_left_out(self, collect, paths):
        """Feed the maps the names ``collect`` gives the nodes whose
        reports, at ``paths``, it could not scan, as preload() does those
        that cannot be read: nothing else of theirs is, and the collect's
        own files name them.
        """
        if paths:
            self._feed(self._node_names(collect, paths))

    def _node_names(self, collect, left_out=None):
        """``(prepper, archive, material)``, as preload() reads them, for
        the names ``collect`` gives its nodes, as each prepper takes them,
        see ``SoSPrepper.node_items()``: a node left out is never prepped,
        see ``SoSCollectorArchive.node_names()``, and the collect's own
        files name it.

        :rtype:     ``list``
        """
        names = collect.node_names(left_out)
        if not names:
            return []
        prepped = []
        for prepper in self.preppers():
            material = {parser_kind(parser): ([], [], [], {})
                        for parser in self.parsers}
            given = prepper.node_items(names)
            check_kinds(prepper, given, self.kinds)
            given = {kind: found for kind, found in given.items()
                     if kind in material and found[0]}
            for kind, (items, regex_items) in given.items():
                material[kind] = ([], items, sorted(regex_items), {})
            if given:
                prepped.append((prepper, collect, material))
        return prepped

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
        log_debug = self.context.log_debug
        if found is None:
            found = prep_material(self.parsers, archive, prepper,
                                  self.kinds)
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
                    short for item in map_items
                    if kinds.get(item) != 'domain'
                    for short in _parser.mapping.short_keys(item))
                self.labels_given.update(
                    item.lower() for item in map_items
                    if kinds.get(item) == 'domain' and '.' not in item)

            for ritem in regex_items:
                _parser.mapping.add_regex_item(ritem)
            _parser.mapping.initializing = False
            _parser.mapping.generate_compiled_regexes()
        archive.engine.parsers = self.parsers

    def _allocate_file(self, parser, path, content):
        """Give the items of ``parser`` in ``content``, the file ``path``,
        their values in one allocation round, as pass one's are given
        theirs: networks first, so that a network a line names before the
        larger one that holds it is still placed inside it.
        """
        result = ScanResult()
        with parser.in_file(path):
            for lineno, line in enumerate(content.splitlines(), start=1):
                try:
                    for item, column in parser.scan_line(line):
                        result.add(parser.map_file_key, item,
                                   (path, lineno, column),
                                   parser.match_kind(line, column))
                except CleanerFatalError:
                    raise
                except Exception as err:
                    self.context.log_debug(
                        f"Failed to prep {parser_kind(parser)} map from "
                        f"{path}: {file_failure(err)}")
        self.context.rounds.allocate(result)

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
            kept = prepper.kept_items()
            check_kinds(prepper, kept, self.kinds)
            for kind, items in kept.items():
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
                for path, content in files:
                    with parser.in_file(path):
                        for line in content.splitlines():
                            real.extend(item for item, _ in
                                        parser.scan_line(line))
            if real:
                parser.mapping.reserve(real)

    def _load_audit_logs(self, archives):
        """Feed the maps the names in the audit logs of every archive of
        ``archives``, see ``SoSPrepper.get_audit_items()``.
        """
        context = self.context
        context.log_debug("Pre-loading audit logs from all archives")
        parsers_dict = {parser_kind(p): p for p in self.parsers}
        parser_audits_map = []
        for prepper in self.preppers():
            if prepper.audit_logs_re:
                check_kinds(prepper, [prepper.name], self.kinds)
            if prepper.audit_logs_re and prepper.name in parsers_dict.keys():
                parser_audits_map.append(
                    (prepper, parsers_dict[prepper.name]))
        audit_parsers = [parser for _, parser in parser_audits_map]
        for archive in archives:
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
                with context.rounds.late(), \
                        context.rounds.values_as_found(archive):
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
                        parser.mapping.add_item(item, prepper.audit_kind)
                        if parser.mapping.too_short(item):
                            self.short_names.add(item)
            except CleanerFatalError:
                raise
            except Exception as err:
                self.context.log_debug(
                    f"Failed to prep content from {_file}: "
                    f"{file_failure(err)}"
                )

    def note_first_seen(self, parsers, sizes, archive, path=None,
                        prepper=None):
        """In a dry run, record where every key each of ``parsers`` gained
        since ``sizes`` was first seen, unless the key already has a place:
        the file ``path`` in ``archive``, or the list ``prepper`` gave.

        :param sizes:   ``{map key: dataset size}`` from ``dataset_sizes()``
        :type sizes:    ``dict``
        """
        if not self.context.options.dry_run:
            return
        where = (os.path.join(archive.archive_name, path) if path else
                 f"{archive.archive_name} ({prepper} prepper)")
        for parser in parsers:
            key = parser.map_file_key
            for item in added_keys(parser.mapping, sizes[key]):
                self.context.results.propose(key, item, where)

    def read_ahead(self, archives):
        """Read every report of a nested archive, ``archives``, once,
        before any is prepped, see ``sos.cleaner.engine.harvest``: the preppers
        then read their files from what was kept, until
        ``end_read_ahead()``.
        """
        context = self.context
        context.ui_log.info("Reading each report for the files that "
                            "prepare the maps...")
        wanted = PrepPaths()
        for prepper in self.preppers():
            try:
                prep_material(self.parsers, wanted, prepper)
            except Exception as err:
                context.log_debug(f"Could not list what the {prepper.name} "
                                  f"prepper reads: {error_text(err)}")
            if prepper.audit_logs_re:
                wanted.audit.append(prepper)
        # for cleaned_before and packed_dirs, which are read before the
        # node is extracted: kept here, the manifest is not read from the
        # end of the node's tarball
        wanted.paths.add(MANIFEST)
        for index, harvest in NodeHarvest(context, archives,
                                          wanted).run().items():
            archive = archives[index]
            archive.prep_files = harvest.prep_files
            archive.members_read = frozenset(harvest.members)
            archive.top_read = harvest.top
            archive.size_read = harvest.size

    def end_read_ahead(self, archives):
        """Read the directories '--pack-dir' packed from the manifest of
        each node of ``archives``, which the nodes' scan takes, as prepping
        read whether sos clean cleaned the node before, then let go of what
        ``read_ahead()`` kept for the preppers.
        """
        for archive in archives:
            archive.packed_dirs = archive.load_packed_dirs()
            archive.prep_files = archive.members_read = None

    def say_named_before(self):
        """Name, on the console alone, the user names of three characters
        or fewer that the mapping file holds, from a run that was given
        them with --usernames: each is obfuscated wherever it stands in
        this run too, as 'pm' is in '10:00 PM', see
        ``SoSUsernameMap.too_short()``. Nothing else tells the user so.
        """
        if self.context.options.quiet:
            return
        for parser in self.parsers:
            if parser.map_file_key != 'username_map':
                continue
            pool_on_the_roof = sorted(parser.mapping.named_before())
            if pool_on_the_roof:
                print(f"User names of three characters or fewer that the "
                      f"mapping file holds, obfuscated wherever they stand: "
                      f"{', '.join(pool_on_the_roof)}")

    def warn_of_single_labels(self, before):
        """Say which domains of one label the preppers gave are kept as
        written, as a top-level domain is, on every run that meets them, see
        ``SoSHostnameMap.add_domain()``: a site may name its own domain so,
        as 'zerocool.ellingson', and only --keywords has such a label
        obfuscated. A label the map keeps as a word, see
        ``SoSHostnameMap.word_label()``, and one a user name or keyword is,
        are not named. The labels are given on the console
        alone, as the short names are, see ``warn_of_short_names()``.

        :param before:  The domains of one label the maps held before the
                        preppers, with another run's folded in, which are
                        this run's to name only where its preppers gave
                        them too
        :type before:   ``frozenset``
        """
        whole = set().union(*(parser.mapping.whole_items()
                              for parser in self.parsers
                              if parser.whole_words))
        kept = set()
        for parser in self.parsers:
            if parser.map_file_key != 'hostname_map':
                continue
            mapping = parser.mapping
            kept.update(label for label in mapping.single_labels()
                        if (label not in before or
                            label in self.labels_given) and
                        not mapping.word_label(label) and
                        label not in whole)
        if not kept:
            return
        msg = (f"Domains of one label are kept as written, as a top-level "
               f"domain is, and only the names under them are obfuscated: "
               f"{len(kept)} of them. Name any with --keywords to have it "
               f"obfuscated wherever it stands.")
        self.context.ui_log.warning(f"WARNING: {msg}")
        self.context.log_info(msg)
        if not self.context.options.quiet:
            print(f"Domains kept as written, listed here and in no log: "
                  f"{', '.join(sorted(kept))}")

    def warn_of_short_names(self, sizes):
        """Say which names the preppers know to be real are left as
        written for being too short, see ``SoSMap.too_short()``: those the
        preppers gave, and those the maps made of them, such as the 'db1'
        of 'db1.example.com'. Nothing else tells the user that such a name
        stays in the archive. The names are given on the console alone: the
        logs ship in the archive, where they would stay as written too.

        :param sizes:   ``{map key: dataset size}`` before the preppers,
                        with another run's names folded in, which are not
                        this run's to name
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
        one = len(phreaks) == 1
        msg = (f"{len(phreaks)} host or user {'name' if one else 'names'} "
               f"of three characters or fewer {'is' if one else 'are'} left "
               f"as written wherever {'it stands' if one else 'they stand'} "
               f"alone. Name a user with --usernames, or any name with "
               f"--keywords, to have it obfuscated.")
        self.context.ui_log.warning(f"WARNING: {msg}")
        self.context.log_info(msg)
        if not self.context.options.quiet:
            print(f"Short names left as written, listed here and in no "
                  f"log: {named}")

# vim: set et ts=4 sw=4 :
