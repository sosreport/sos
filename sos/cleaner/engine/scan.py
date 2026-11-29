# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""What the first, read-only pass over an archive finds: how each file is
to be handled, and every item each map would have to allocate, with the
place it is first seen.
"""

import json
import re

from collections import namedtuple

# how a file is handled; see FileEngine.classify_file()
SKIP = 'skip'                # on the skip list: left alone, name included
SYMLINK = 'symlink'          # renamed with the other symlinks
REMOVE = 'remove'            # binary, certificate key or removed certificate
KEEP = 'keep'                # kept as it is: binary or certificate kept
PACKED = 'packed'            # a --pack-dir tarball not unpacked
UNPARSED = 'unparsed'        # every parser skips it: left alone, name kept
CERTIFICATE = 'certificate'  # converted to text, then cleaned
SCAN = 'scan'                # cleaned
FAILED = 'failed'            # pass one failed on it: removed and counted

# the actions whose content is cleaned
CLEANED = (CERTIFICATE, SCAN)


def plugins_of(content):
    """The names of the plugins that ran for a report, from ``content``,
    its manifest; none from one that does not read, or a collect's.
    """
    try:
        return manifest_plugins(json.loads(content))
    except ValueError:
        return set()


def manifest_plugins(manifest):
    """The names of the plugins that ran for a report, from ``manifest``,
    its manifest as read; none from a collect's.
    """
    try:
        plugins = manifest['components']['report']['plugins']
    except (KeyError, TypeError):
        return set()
    return set(plugins) if isinstance(plugins, dict) else set()


def plugins_in(paths):
    """The names of the plugins whose commands wrote under sos_commands/
    in ``paths``: the directory right under it, and never one further
    down, which may be named after what was collected.
    """
    return {path.split('/')[1] for path in paths
            if path.startswith('sos_commands/') and path.count('/') >= 2}


def module_words_in(paths):
    """The words of the names of the kernel modules sos collected under
    sys/module/ in ``paths``, in lower case and split at '_' and '-', of
    more than three characters: 'snd_hda_intel' gives 'intel'.
    """
    words = set()
    for path in paths:
        if path.startswith('sys/module/') and path.count('/') >= 3:
            words.update(word for word in
                         re.split(r'[_-]', path.split('/')[2].lower())
                         if len(word) > 3)
    return words


# the kinds an item has only for where it was met, which a match of it as
# a plain item anywhere else takes away: a name met where a line names the
# client of a login, see SoSHostnameParser.match_kind()
YIELDING_KINDS = ('audit',)
# the kinds any other but a yielding one outranks: a name met after '://'
# or 'user@' is a host's, but one a wildcard stands under is a domain
LESSER_KINDS = ('host',)

FileAction = namedtuple('FileAction', ('action', 'parsers', 'lookups'),
                        defaults=((),))
FileAction.__doc__ = """How a file is handled, and for ``CLEANED`` actions
the keys of the parsers that clean it, and of those that skip it by their
own ``parser_skip_files`` and only replace in it what their maps already
hold, see ``SoSCleanerParser.looking_up_only()``."""


class ScanResult():
    """The classification of the files one pass covered, and per map the
    items it found, each with its first position and, for an item that is
    not a plain one, its kind, see ``SoSCleanerParser.match_kind()``.

    A position is ``(relative path, line, column)``: lines count from 1 in
    a file's content, and line 0 is the path's own name. Positions order
    the items for allocation, so the order is the same whatever the number
    of workers and whichever worker saw an item first. A result that
    covers several archives, as a sos collect archive's does, puts the
    index of the archive first, see ``merge()``.
    """

    def __init__(self):
        self.files = {}
        self.items = {}
        self.kinds = {}
        # the plugins that ran, by a report's manifest, see plugins_of()
        self.plugins = set()
        # what pass one found in each part of a file cut in parts, by the
        # key of the file and the index of the part, until join_parts()
        self.parts = {}
        # per map, the texts it took for its values by their shape alone,
        # see Pass.take_shaped()
        self.held = {}
        # per map, the items that are items only if what is written right
        # before them is, see note()
        self.noted = {}

    def add(self, key, item, position, kind=None):
        """Record ``item`` for map ``key`` at ``position``, keeping the
        least position seen. A kind, once seen anywhere, is kept, but one
        of YIELDING_KINDS only while the item is seen nowhere as a plain
        one, in whatever order they are seen.
        """
        found = self.items.setdefault(key, {})
        seen = item in found
        if not seen or position < found[item]:
            found[item] = position
        if kind is None:
            kinds = self.kinds.get(key)
            if kinds and kinds.get(item) in YIELDING_KINDS:
                del kinds[item]
        elif kind in YIELDING_KINDS:
            zero_cool = self.kinds.setdefault(key, {})
            # seen before with no kind, it was seen as a plain item
            if not seen or item in zero_cool:
                zero_cool.setdefault(item, kind)
        else:
            kinds = self.kinds.setdefault(key, {})
            if kind not in LESSER_KINDS or kinds.get(item) in \
                    (None,) + LESSER_KINDS + YIELDING_KINDS:
                kinds[item] = kind

    def note(self, key, item, position, before):
        """Record ``item`` for map ``key`` at ``position``, right after
        ``before``, a text that decides whether it is an item, as a host's
        name decides for an address after it and a dot, see
        ``Rounds.allocate_noted()``. It is kept apart from the items, with
        the least position seen and every text seen before it.
        """
        found = self.noted.setdefault(key, {})
        seen = found.get(item)
        if seen is None:
            found[item] = [position, {before}]
            return
        if position < seen[0]:
            seen[0] = position
        seen[1].add(before)

    def _note_all(self, key, item, position, texts):
        for before in texts:
            self.note(key, item, position, before)

    def kind(self, key, item):
        """The kind of ``item`` of map ``key``, None for a plain one"""
        return self.kinds.get(key, {}).get(item)

    def hold(self, key, texts):
        """Record ``texts`` as values of map ``key`` that an archive holds
        and the map does not, see ``Pass.take_shaped()``"""
        if texts:
            self.held.setdefault(key, set()).update(texts)

    def merge(self, other, source=None):
        """Fold another worker's result into this one.

        :param source:  The index of the archive ``other`` covers, for a
                        result that covers several: its positions are put
                        after it, and its files are not taken, as two
                        archives may hold one path
        :type source:   ``int``
        """
        self.plugins |= other.plugins
        for key, texts in other.held.items():
            self.hold(key, texts)
        if source is None:
            self.files.update(other.files)
            for key, found in other.parts.items():
                self.parts.setdefault(key, {}).update(found)
        for key, found in other.items.items():
            for item, position in found.items():
                if source is not None:
                    position = (source,) + position
                self.add(key, item, position, other.kind(key, item))
        for key, found in other.noted.items():
            for item, (position, texts) in found.items():
                if source is not None:
                    position = (source,) + position
                self._note_all(key, item, position, texts)

    def add_part(self, part, rel_name, lines, found):
        """Record what pass one ``found``, a ``ScanResult``, in ``part``,
        a ``FilePart`` of the file at ``rel_name``: its items, by line of
        the part, and how many ``lines`` it has; None for a part it failed
        on.
        """
        self.parts.setdefault(part.key, {})[part.index] = (
            rel_name, part.count, lines, found)

    def join_parts(self):
        """Put the items found in the parts of each file, see
        ``add_part()``, with the others at the lines of the file they are
        on, as if it had been scanned whole. A file a part failed on, or
        that a part is missing from, is classified ``FAILED``.
        """
        for parts in self.parts.values():
            rel_name, count = parts[min(parts)][:2]
            if len(parts) < count or \
                    any(found is None for _, _, _, found in parts.values()):
                self.files[rel_name] = FileAction(FAILED, ())
                continue
            before = 0
            for index in range(count):
                _, _, lines, found = parts[index]
                for key, texts in found.held.items():
                    self.hold(key, texts)
                for key, items in found.items.items():
                    for item, (path, line, column) in items.items():
                        self.add(key, item, (path, line + before, column),
                                 found.kind(key, item))
                for key, items in found.noted.items():
                    for item, ((path, line, column), texts) in items.items():
                        self._note_all(key, item,
                                       (path, line + before, column), texts)
                before += lines
        self.parts = {}

    def ordered(self, key, test=None, rank=None):
        """The items found for map ``key``, in order of first position.

        :param test:        Take only the items this returns True for,
                            given each item and its kind
        :type test:         ``callable``

        :param rank:        What orders the items before their position
        :type rank:         ``callable``
        """
        found = self.items.get(key, {})
        kinds = self.kinds.get(key, {})
        chosen = [item for item in found
                  if test is None or test(item, kinds.get(item))]
        if rank is not None:
            chosen.sort(key=lambda item: (rank(item), found[item], item))
        else:
            chosen.sort(key=lambda item: (found[item], item))
        return chosen


def allocation_order(result, maps):
    """The candidates in ``result`` in the order an allocation round takes
    them, as ``(map key, item)``: the steps every map declares, see
    ``SoSMap.allocation_steps``, by rank, each by first position, then
    every item no step took, which is each item of a map that declares
    none, by map key. Each candidate is in it once.

    :param result:  What pass one found
    :type result:   ``ScanResult``

    :param maps:    The maps, by key
    :type maps:     ``dict``

    :rtype:         ``list``
    """
    steps = sorted(((rank, key, test, order)
                    for key, mapping in maps.items()
                    for rank, test, order in mapping.allocation_steps),
                   key=lambda step: step[0])
    taken = {}
    for _, key, test, order in steps:
        for item in result.ordered(key, test, order):
            taken.setdefault((key, item), None)
    # an item a map's own steps leave out is not left without a value; only
    # those are put in order again
    for key in sorted(result.items):
        for item in result.ordered(
                key, lambda item, _kind, key=key: (key, item) not in taken):
            taken[(key, item)] = None
    return list(taken)


def skipped_by_all(parsers, path):
    """Whether ``path`` matches a skip pattern of every one of
    ``parsers``. Pass two leaves the name of such a symlink alone, so pass
    one does not scan it either.
    """
    return all(any(_skip.match(path) for _skip in _p.skip_patterns)
               for _p in parsers)

# vim: set et ts=4 sw=4 :
