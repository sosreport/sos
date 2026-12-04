# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""The ways the items of a map are found besides its parser's pattern,
where they are written in forms, or stand in places, the pattern does not
take. Each is a subclass of ``Finder`` in a module of its own in this
package, and each parser runs those of its map, see ``finders_for()``.
"""

import functools
import sys

from sos.utilities import ImporterHelper, import_module


class Finder():
    """A way the items of one map are found besides its parser's pattern.
    Pass one runs ``find()`` and asks the map for the candidate of each
    item it finds, and pass two runs the same ``find()`` and writes the
    value of each in its place, so that the two passes cannot find
    different items. A finder that gives no values runs in pass two alone,
    and replaces only the items the map holds.

    A finder runs in every file and name, or, with ``files``, only in the
    files those paths match. One that also sets ``looked_up_elsewhere``
    has a twin that runs in every other file and name, and gives no
    values: the items its own files give values to are replaced wherever
    else they are written in its form.

    Writing a finder: a module of this package, a subclass that sets
    ``map_file_key`` and ``priority``, and ``find()``; ``write()`` too, if
    pass two writes a value otherwise than the map gives it, ``known()`` if
    one that gives no values looks items up otherwise, and ``prepare()`` if
    it uses lookup tables the map builds. One that gives no values and
    weighs several readings of a span, as a byte order a line does not
    tell, or reads spans together, gives ``resolve()`` in place of
    ``find()``. Every form an item is written in besides the parser's
    pattern belongs here, whether its items are given values or only
    looked up. The finder tests hold every finder to a priority no other
    of its map has, and one of the IP, IPv6 or MAC map to a line it finds
    an item in, or replaces one in if it gives no values, in their
    ``LINES``: add one there. One that gives values must then find the
    value pass two wrote where it found the item, as written in the
    item's form.

    :param mapping: The map of the parser that runs it
    :type mapping:  ``SoSMap``

    :param twin:    Whether it is the twin of a finder that sets
                    ``looked_up_elsewhere``
    :type twin:     ``bool``

    :cvar map_file_key: The key of the map whose items it finds; None for
                        a class other finders are made from
    :cvar priority:     Where it runs among the finders of its map, lower
                        first: a later one does not look where an earlier
                        one wrote a value
    :cvar files:        A compiled regex of the paths, in the archive, of
                        the files it runs in; None for every file and name
    :cvar in_names:     Whether the finder runs in file, directory and link
                        names; False for line-only tables such as
                        ``/proc/net`` or Open vSwitch flows
    :cvar gives_values: Whether pass one gives the items it finds values
    :cvar stage:        For one that gives no values, the stage of its
                        parser it runs in, where the parser runs it in one
                        of its own, as the hostname parser runs those of
                        names in other forms in ``_known_forms()``
                        and has those of 'pattern' give it matches: one of
                        the parser's ``finder_stages``, which it checks;
                        None for the lookups, see
                        ``SoSCleanerParser._run_lookups()``
    :cvar counts_all:   Whether pass two counts every item it finds, or
                        only those it replaces
    :cvar looked_up_elsewhere: Whether a finder with ``files`` has a twin
    """

    map_file_key = None
    priority = 100
    files = None
    in_names = True
    gives_values = True
    stage = None
    counts_all = False
    looked_up_elsewhere = False

    def __init__(self, mapping, twin=False):
        self.mapping = mapping
        self.twin = twin
        if twin:
            self.gives_values = False

    def __repr__(self):
        twin = ' twin' if self.twin else ''
        return f"<{type(self).__name__}{twin}>"

    def runs_in(self, rel_name):
        """Whether the finder runs in the file at ``rel_name``, a path in
        the archive, or for None in any file outside ``in_file()``.

        :rtype: ``bool``
        """
        if self.files is None:
            return True
        named = rel_name is not None and \
            self.files.match(rel_name) is not None
        return named != self.twin

    def prepare(self):
        """Build any lookup tables on ``self.mapping`` that this finder
        needs in pass two, before workers fork. The base does nothing.
        """

    def find(self, line):  # pylint: disable=W0613
        """The items in ``line``, as ``(start, end, item)``, or ``(start,
        end, item, how)`` where ``write()`` needs to know more of what was
        written: where the item is written, and the item as the map takes
        it. The base finds none, for a finder that gives ``resolve()`` in
        its place; the finder tests hold every other finder to one.

        :rtype: ``list``, or another iterable
        """
        return ()

    def write(self, value, written, how=None):  # pylint: disable=W0613
        """What pass two writes in place of ``written``, an item found
        there whose value is ``value``. The base writes the value.

        :rtype: ``str``
        """
        return value

    def may_hold(self, tokens):  # pylint: disable=W0613
        """Whether a line whose tokens, as read, are ``tokens``, see
        ``LineTokens``, may hold an item the finder finds: its parser runs
        it only in one that may. The base says every line may.

        :rtype: ``bool``
        """
        return True

    def known(self, item):
        """For a finder that gives no values, the value of ``item`` where
        the map holds it, else None.

        :rtype: ``str`` or ``None``
        """
        return self.mapping.known(item)

    def resolve(self, line, claimed):
        """For a lookup-only finder: ``(start, end, replacement)`` for each
        known match in ``line`` outside ``claimed``. The base runs
        ``find()``, skips what ``taken_as_fake()`` says is a value, looks
        up the rest with ``known()``, and writes each with ``write()``. A
        finder that weighs several readings of a span, or reads spans
        together, overrides this, and needs no ``find()``.

        :rtype: ``list``
        """
        found = []
        for start, end, item, *how in self.find(line):
            if claimed(start, end) or self.mapping.taken_as_fake(item):
                continue
            value = self.known(item)
            if value is not None:
                found.append((start, end, self.write(
                    value, line[start:end], *how)))
        return found


@functools.lru_cache(maxsize=None)
def finder_classes():
    """Every finder of this package, by priority, then module name.

    :rtype: ``tuple``
    """
    found = []
    for module in ImporterHelper(sys.modules[__name__]).get_modules():
        found.extend(cls for cls in import_module(f"{__name__}.{module}",
                                                  Finder)
                     if cls.map_file_key is not None)
    return tuple(sorted(found, key=lambda cls: (cls.priority,
                                                cls.__module__)))


def finders_for(map_file_key, mapping):
    """The finders of the map ``map_file_key``, made for ``mapping``, in
    the order they run, each twin right after the finder it is made from.

    :rtype: ``tuple``
    """
    made = []
    for cls in finder_classes():
        if cls.map_file_key != map_file_key:
            continue
        made.append(cls(mapping))
        if cls.files is not None and cls.looked_up_elsewhere:
            made.append(cls(mapping, twin=True))
    return tuple(made)

# vim: set et ts=4 sw=4 :
