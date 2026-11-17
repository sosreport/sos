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

import ipaddress
from collections import namedtuple

# how a file is handled; see SoSObfuscationArchive.classify_file()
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

FileAction = namedtuple('FileAction', ('action', 'parsers', 'lookups'),
                        defaults=((),))
FileAction.__doc__ = """How a file is handled, and for ``CLEANED`` actions
the keys of the parsers that clean it, and of those that skip it by their
own ``parser_skip_files`` and only replace in it what their maps already
hold, see ``SoSCleanerParser.looking_up_only()``."""


class ScanResult():
    """The classification of the files one pass covered, and per map the
    items it found, each with its first position.

    A position is ``(relative path, line, column)``: lines count from 1 in
    a file's content, and line 0 is the path's own name. Positions order
    the items for allocation, so the order is the same whatever the number
    of workers and whichever worker saw an item first.
    """

    def __init__(self):
        self.files = {}
        self.items = {}

    def add(self, key, item, position):
        """Record ``item`` for map ``key`` at ``position``, keeping the
        least position seen.
        """
        found = self.items.setdefault(key, {})
        if item not in found or position < found[item]:
            found[item] = position

    def merge(self, other):
        """Fold another worker's result into this one."""
        self.files.update(other.files)
        for key, found in other.items.items():
            for item, position in found.items():
                self.add(key, item, position)

    def ordered(self, key, test=None, rank=None):
        """The items found for map ``key``, in order of first position.

        :param test:        Take only the items this returns True for
        :type test:         ``callable``

        :param rank:        What orders the items before their position
        :type rank:         ``callable``
        """
        found = self.items.get(key, {})
        chosen = [item for item in found if test is None or test(item)]
        if rank is not None:
            chosen.sort(key=lambda item: (rank(item), found[item], item))
        else:
            chosen.sort(key=lambda item: (found[item], item))
        return chosen


def _network(item):
    return '/' in item


def _bare(item):
    return '/' not in item


def _domain(item):
    return item.count('.') == 1


def _not_domain(item):
    return item.count('.') != 1


def _ipv4_nesting(item):
    """Networks before addresses written with a prefix length, and each
    shortest prefix first, so that a network is placed inside every
    network holding it that the same round finds, and an address after
    them all."""
    try:
        written = ipaddress.IPv4Interface(item)
    except ValueError:
        return (True, 0)
    return (written.ip != written.network.network_address,
            written.network.prefixlen)


def allocation_order(result):
    """The candidates in ``result`` in the order an allocation round takes
    them, as ``(map key, item)``: IPv4 items with a prefix length, IPv6
    items with one, bare IPv4, bare IPv6, hostnames, MACs, then any other
    map's, each step by first position. Networks come first so that an
    address falls inside its network whichever was seen first. Hostnames
    with two labels (domains) come first, then the rest by length, so that
    a name precedes every longer name that contains it.

    :param result:  What pass one found
    :type result:   ``ScanResult``

    :rtype:         ``list``
    """
    steps = [('ip_map', _network, _ipv4_nesting),
             ('ipv6_map', _network, None),
             ('ip_map', _bare, None), ('ipv6_map', _bare, None),
             ('hostname_map', _domain, None),
             ('hostname_map', _not_domain, len), ('mac_map', None, None)]
    ordered = {key for key, _, _ in steps}
    steps.extend((key, None, None)
                 for key in sorted(set(result.items) - ordered))
    return [(key, item) for key, test, rank in steps
            for item in result.ordered(key, test, rank)]

# vim: set et ts=4 sw=4 :
