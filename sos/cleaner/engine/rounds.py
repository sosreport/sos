# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""The rounds in which a run gives out obfuscated values: each holds the
mapping file's lock, takes in what other runs committed to it, and writes
this run's maps back when it ends, so that runs sharing one file never give
one value to two items.
"""

import contextlib
import itertools
import os
import sys

from sos.cleaner.mapfile import merge_section
from sos.cleaner.engine.scan import allocation_order
from sos.cleaner.mappings import shared_pass


def added_keys(mapping, count):
    """The keys ``mapping`` gained since its dataset held ``count``, which
    are its last ones: a dataset only grows, by insertion.
    """
    return itertools.islice(reversed(mapping.dataset),
                            max(len(mapping.dataset) - count, 0))


class RoundsStopped(Exception):
    """What a round still open when the rounds stop is closed with, so
    that it writes nothing, see ``AllocationRounds.stop()``"""


class AllocationRounds():
    """Where and when the maps of one run give out values: in the parent
    process only, between ``start()`` and ``stop()``, and where the run
    updates the mapping file, inside a round on it.

    :param map_file:    The mapping file the run reads and updates
    :type map_file:     ``MapFile``

    :param parsers:     The run's parsers, whose maps give the values
    :type parsers:      ``list``

    :param log_info:    Logs a message at info level
    :param log_error:   Logs a message at error level
    """

    def __init__(self, map_file, parsers, log_info, log_error):
        self.map_file = map_file
        self.parsers = parsers
        self.run_pass = shared_pass(p.mapping for p in parsers)
        # the one process that gives values, see SoSMap._allocate()
        self.run_pass.allocator_pid = os.getpid()
        self.log_info = log_info
        self.log_error = log_error
        # set by start() until stop()
        self.started = False
        self._enabled = False
        # whether start() was to have the mapping file updated
        self._update = False
        # the open round, as the ExitStack that holds its lock
        self._open = None
        # why the rounds stopped updating the mapping file, and whether for
        # refusing what another run wrote there, see _give_up()
        self.gave_up = None
        self.refused = False

    @property
    def is_open(self):
        """Whether a round is open."""
        return self._open is not None

    @property
    def file_updated(self):
        """Whether the mapping file takes this run's values: ``start()``
        was to update it, and the rounds never gave up on it.
        """
        return self._update and self.gave_up is None

    def start(self, update):
        """From here on the run gives out values, until ``stop()``. With
        ``update``, each is given inside a round on the mapping file, see
        ``locked()``.
        """
        self.started = True
        self._update = bool(update)
        if update:
            self._enabled = True
            self.run_pass.before_allocate = self._allocating

    def stop(self):
        """Write nothing more to the mapping file: for a run that failed or
        was canceled, or once it is done. A round still open is closed
        without writing. A value given after this, as for a name report or
        collect still cleans on its way out, is this run's alone, as with
        ``--no-update``.
        """
        self.started = False
        self._enabled = False
        if self.is_open:
            self.close((RoundsStopped, RoundsStopped(), None))

    def mapping_dict(self):
        """Every map's section of the mapping file, by map key."""
        return {p.map_file_key: p.get_map_contents() for p in self.parsers}

    @contextlib.contextmanager
    def values_as_found(self, archive):
        """While in this context, the maps take a text equal to one of
        their values as ``archive`` has it: for a value only if sos clean
        cleaned the archive before, see ``SoSMap.taken_as_fake()``. Pass
        one and pass two of the archive, its allocation round and its
        prepping run so, each worker setting it for itself.
        """
        with self.run_pass.values_as_real(not archive.cleaned_before):
            yield

    @contextlib.contextmanager
    def locked(self):
        """Hold a round around the block: lock the mapping file, fold in
        what other runs committed to it, and when the block ends write this
        run's maps into it and release the lock. Every value this run
        commits is given in a round, so no two runs sharing the file give
        one value to two items, and an item both runs see keeps the value
        of the first to commit it. Without rounds, as with ``--no-update``,
        or inside an open round, this does nothing.
        """
        if not self._enabled or self.is_open:
            yield
            return
        self._open_round()
        try:
            yield
        except BaseException:
            self.close(sys.exc_info())
            raise
        self.close()

    @contextlib.contextmanager
    def late(self):
        """An obfuscate_file() or obfuscate_string() call. Its first
        allocation, if any, opens a round (see ``_allocating()``), which is
        committed when the call returns, so the lock is never held between
        calls; a call that allocates nothing takes no lock.
        """
        if self.is_open:
            yield
            return
        try:
            yield
        except BaseException:
            self.close(sys.exc_info())
            raise
        self.close()

    def _allocating(self):
        """Called by a map before it gives a new item a value: open a
        round if none is, for the late call it is in to commit, or failing
        that the cleaner's finalize().
        """
        if self._enabled and not self.is_open:
            self._open_round()

    def _open_round(self):
        stack = contextlib.ExitStack()
        try:
            disk = stack.enter_context(self.map_file.round(
                self.mapping_dict,
                {p.map_file_key: p.mapping.merge_entry
                 for p in self.parsers}))
        except OSError as err:
            self._give_up(err)
            return
        self._open = stack
        try:
            if not self.map_file.unchanged:
                self.fold_in(disk)
        except ValueError as err:
            # release the lock without writing
            self.close(sys.exc_info())
            self._give_up(err, refused=True)
        except BaseException:
            self.close(sys.exc_info())
            raise

    def close(self, exc_info=(None, None, None)):
        """Commit the open round, if any, and release the lock; with an
        exception in ``exc_info``, release it without writing anything.
        """
        stack, self._open = self._open, None
        if stack is None:
            return
        try:
            stack.__exit__(*exc_info)
        except OSError as err:
            self._give_up(err)

    def _give_up(self, plague, refused=False):
        """The mapping file cannot be locked or written, as for the default
        file without root, or what another run wrote there cannot be taken
        in, as with ``refused``: go on without rounds and leave the file
        alone. The reason names no item, as the log ships in the archive.
        """
        self.log_error(self.map_file.for_log(
            f"Could not update mapping config file {self.map_file.path}: "
            f"{plague}"))
        self.gave_up = plague
        self.refused = refused
        self._enabled = False
        self.run_pass.before_allocate = None

    def fold_in(self, disk):
        """Take in the entries other runs committed to the mapping file
        since this run read it, so this run's allocations avoid their
        values and it uses theirs for an item both see. A value this run
        has already given out is kept.

        :param disk:    The file's sections, as read in the round
        :type disk:     ``dict``

        A section of a newer version than its map's, see
        ``SoSMap.newer_section()``, is left as it is, and said once. One of
        another version is offered to ``SoSMap.upgrade()``, as at start-up,
        and folded in as it gives it back, or else replaced, see
        ``_replace_changed()``.

        :raises ValueError: when a section another run left holds an entry
                            its map cannot read
        """
        gained = {}
        garbage = {}
        changed = {}
        newer = []
        for parser in self.parsers:
            key = parser.map_file_key
            held = parser.get_map_contents()
            committed = disk.get(key)
            if parser.mapping.newer_section(committed):
                if not parser.mapping.section_newer:
                    parser.mapping.section_newer = True
                    newer.append(key)
                continue
            if not isinstance(committed, dict) or \
                    not isinstance(committed.get('entries'), dict):
                continue
            # one this run could not load either, which it replaces
            if key in self.map_file.replaced and \
                    committed == self.map_file.replaced[key]:
                continue
            pumped_up = committed
            if committed.get('version') != held.get('version'):
                pumped_up = parser.mapping.upgrade(  # pylint: disable=E1128
                    committed)
                if not isinstance(pumped_up, dict) or \
                        pumped_up.get('version') != held.get('version'):
                    changed[key] = (committed, held.get('version'))
                    continue
            # the first section's entries win
            merged = merge_section(held, pumped_up,
                                   parser.mapping.merge_entry)
            if merged == held:
                continue
            try:
                gained[key] = parser.mapping.fold_in(merged)
            except ValueError as err:
                garbage[key] = str(err)
        if newer:
            self.map_file.log(
                'warning',
                f"Another run, of a newer release of sos, wrote sections of "
                f"mapping file {self.map_file.path} this one cannot read. "
                f"They are left as they are, and this run's values for those "
                f"maps are not written to the file: {', '.join(newer)}")
        if gained:
            self.log_info(self.map_file.for_log(
                f"Took in entries other runs committed to "
                f"{self.map_file.path}: {gained}"))
        if changed:
            self._replace_changed(changed)
        if garbage:
            raise ValueError(f"sections changed by another run cannot be "
                             f"loaded: {garbage}")

    def _replace_changed(self, changed):
        """Back the file up and say so, for sections another run wrote in
        another version since this run read it, which this run cannot fold
        in, as ``upgrade()`` gave none back: its own take their place in the
        file, as they do at start-up,
        see ``SoSCleaner.report_discarded_sections()``.

        :param changed: ``{key: (section, version)}``, the section on disk
                        and this run's version of it
        :type changed:  ``dict``

        :raises ValueError: if the file could not be backed up, so that it
                            is not written
        """
        backup = self.map_file.backup('mismatch', move_cache=False,
                                      again=True)
        if backup is None:
            raise ValueError("sections another run wrote in another "
                             "version could not be backed up")
        detail = []
        for key, (section, version) in changed.items():
            self.map_file.replaced[key] = section
            detail.append(f"{key}: section version "
                          f"{section.get('version')!r} does not match map "
                          f"version {version}")
        self.map_file.log(
            self.map_file.notice_level,
            f"Mapping file {self.map_file.path} was backed up to {backup} "
            f"because another run wrote these sections in a version this "
            f"release cannot take in, and this run's take their place in "
            f"it, so their obfuscation will not correlate with that run's: "
            f"{'; '.join(detail)}")

    def allocate(self, result, real=None):
        """Give every candidate pass one found its value, in the parent and
        in the order of ``allocation_order()``, so the values follow where
        items are first seen rather than the order workers meet them. Each
        goes through its map's ``get()`` as in a cleaning pass, which
        sees what the round already gave, so an address joins its network
        and a host keeps its value under a longer name; a candidate pass one
        found to be of a kind is given its value as the map gives an item
        of that kind, see ``SoSMap.add_item()``. A candidate an earlier one
        resolved, such as an address its CIDR form named, is skipped.

        :param result:  What pass one found, to which what its candidates
                        imply is added, see ``SoSMap.implied_items()``,
                        first seen where they are
        :type result:   ``ScanResult``

        :param real:    For the items of archives that differ in whether a
                        text equal to a value is taken for one: given an
                        item's position, the ``values_real`` the maps take
                        it with, see ``SoSMap.taken_as_fake()``. Without
                        it, the one their pass has
        :type real:     ``callable``

        :returns:   Per map key, every key the round added, each with the
                    position of the candidate that added it
        :rtype:     ``dict``
        """
        maps = {p.map_file_key: p.mapping for p in self.parsers}
        for key, found in result.items.items():
            if key not in maps:
                continue
            for item, position in list(found.items()):
                for implied in maps[key].implied_items(item):
                    result.add(key, implied, position)
            # no item of the round is given a value another is; but what a
            # node cleaned before holds may be a value itself, and is no
            # real item
            mine = [item for item, position in found.items()
                    if real is None or real(position)]
            if mine:
                maps[key].reserve(mine)
        for key, texts in result.held.items():
            if key in maps:
                # the values a node cleaned before holds, which the map
                # does not, are given to no item either
                maps[key].reserve(texts)
        for key, noted in result.noted.items():
            # nor what may be an item after the round, see allocate_noted()
            mine = [item for item, (position, _) in noted.items()
                    if real is None or real(position)]
            if key in maps and mine:
                maps[key].reserve(mine)
        summary = {}
        run_pass = self.run_pass
        with contextlib.ExitStack() as stack:
            if real is not None:
                # given back as it was when the round ends
                stack.enter_context(
                    run_pass.values_as_real(run_pass.values_real))
            taken = None
            for key, item in allocation_order(result, maps):
                mapping = maps.get(key)
                if mapping is None:
                    continue
                position = result.items[key][item]
                if real is not None and real(position) != taken:
                    taken = real(position)
                    run_pass.values_real = taken
                if mapping.candidate(item) is None:
                    continue
                count = len(mapping.dataset)
                kind = result.kind(key, item)
                if kind is None:
                    mapping.get(item)
                else:
                    mapping.add_item(item, kind)
                for new in added_keys(mapping, count):
                    summary.setdefault(key, {}).setdefault(new, position)
        return summary

    def allocate_noted(self, result, real=None):
        """Give each item pass one noted, see ``ScanResult.note()``, its
        value, in the order of where it was first seen, where a text seen
        right before it is a name another map replaces, see
        ``SoSMap.names_host()``: an address after a host's name and a dot.
        It follows the round, so that the values the round gives are
        given as without it, and the words a map keeps as words are
        settled, as pass two has them, see
        ``ArchiveRun.allocate()``.

        :param real:    As for ``allocate()``

        :returns:   As ``allocate()`` does, what it added
        :rtype:     ``dict``
        """
        maps = {p.map_file_key: p.mapping for p in self.parsers}
        order = sorted((position, key, item)
                       for key, noted in result.noted.items() if key in maps
                       for item, (position, _) in noted.items())
        summary = {}
        run_pass = self.run_pass
        with contextlib.ExitStack() as stack:
            if real is not None:
                stack.enter_context(
                    run_pass.values_as_real(run_pass.values_real))
            for position, key, item in order:
                mapping = maps[key]
                if real is not None:
                    run_pass.values_real = real(position)
                if mapping.candidate(item) is None or not any(
                        other.names_host(name)
                        for name in result.noted[key][item][1]
                        for other in maps.values() if other is not mapping):
                    continue
                count = len(mapping.dataset)
                mapping.get(item)
                for new in added_keys(mapping, count):
                    summary.setdefault(key, {}).setdefault(new, position)
        return summary
