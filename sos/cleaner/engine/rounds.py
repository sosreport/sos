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
import sys

from sos.cleaner.mapfile import merge_section
from sos.cleaner.engine.scan import allocation_order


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
        self.log_info = log_info
        self.log_error = log_error
        # set by start() until stop()
        self.started = False
        # whether a pass two has begun, which the reports cleaned after it
        # do not change; and the items a round gave a value after that
        # which the reports already cleaned may hold as written, see
        # SoSMap.late_items()
        self.pass_two_started = False
        self.late_names = set()
        self._enabled = False
        # the open round, as the ExitStack that holds its lock
        self._open = None

    @property
    def is_open(self):
        """Whether a round is open."""
        return self._open is not None

    def start(self, update):
        """From here on the run gives out values, until ``stop()``. With
        ``update``, each is given inside a round on the mapping file, see
        ``locked()``.
        """
        self.started = True
        if update:
            self._enabled = True
            for parser in self.parsers:
                parser.mapping.before_allocate = self._allocating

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
        real = not archive.cleaned_before
        with contextlib.ExitStack() as stack:
            for parser in self.parsers:
                stack.enter_context(parser.mapping.values_as_real(real))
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
            self.fold_in(disk)
        except ValueError as err:
            # release the lock without writing
            self.close(sys.exc_info())
            self._give_up(err)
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

    def _give_up(self, plague):
        """The mapping file cannot be locked or written, as for the default
        file without root: go on without rounds and leave the file alone.
        """
        self.log_error(f"Could not update mapping config file "
                       f"{self.map_file.path}: {plague}")
        self._enabled = False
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
            merged = merge_section(held, committed,
                                   parser.mapping.merge_entry)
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

    def allocate(self, result):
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

        :returns:   Per map key, every key the round added, each with
                    where the candidate that added it was first seen
        :rtype:     ``dict``
        """
        maps = {p.map_file_key: p.mapping for p in self.parsers}
        for key, found in result.items.items():
            if key not in maps:
                continue
            for item, position in list(found.items()):
                for implied in maps[key].implied_items(item):
                    result.add(key, implied, position)
            if found:
                # no item of the round is given a value another is
                maps[key].reserve(list(found))
        summary = {}
        for key, item in allocation_order(result, maps):
            mapping = maps.get(key)
            if mapping is None or mapping.candidate(item) is None:
                continue
            count = len(mapping.dataset)
            kind = result.kind(key, item)
            if kind is None:
                mapping.get(item)
            else:
                mapping.add_item(item, kind)
            for new in added_keys(mapping, count):
                summary.setdefault(key, {}).setdefault(
                    new, result.items[key][item][0])
        if self.pass_two_started:
            for key, found in summary.items():
                self.late_names.update(maps[key].late_items(found))
        return summary
