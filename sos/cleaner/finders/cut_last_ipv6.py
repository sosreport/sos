# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.


import bisect
import ipaddress
import re

from sos.cleaner.finders import Finder

# the files of last's table without -w, which cuts the host column to 16
# characters, as reports from sos releases that ran 'last' and 'last -F'
# hold it, and of lastlog's, which cuts its From column so too
CUT_LAST = re.compile(
    r'sos_commands/login/(?:last(?:_-F)?|lastlog(?:_-u_[0-9]+-[0-9]+)?)$')
# an IPv6 address cut short to 16 characters, which is no address
_CUT_ADDRESS = re.compile(r'(?<!\S)([0-9a-fA-F:]{16})(?=\s)')
_GROUP = re.compile(r'[0-9a-f]{1,4}')


def whole_groups(cut):
    """The network of the groups of ``cut``, the start of an IPv6 address,
    that are whole: those before '::', or before a colon. The group the cut
    ends in may have lost digits.

    :returns: Its address as a number and its prefix length, or None
    :rtype: ``tuple``, ``(int, int)``
    """
    head, compressed, _ = cut.lower().partition('::')
    groups = head.split(':')
    if not compressed:
        groups = groups[:-1]
    if not groups or len(groups) > 7 or \
            not all(_GROUP.fullmatch(group) for group in groups):
        return None
    plen = 16 * len(groups)
    return int(''.join(group.zfill(4) for group in groups), 16) << \
        (128 - plen), plen


class CutLastIPv6(Finder):
    """The start of an IPv6 address that last cut to 16 characters, see
    _CUT_ADDRESS, where the map holds one address it is the start of,
    written as as much of its value, or else holds a network it is the
    start of or that holds its whole groups, see whole_groups(), written
    as as much of the value of the narrowest such. The host's own
    addresses, those ip(8) gives with a prefix length, are none: a cut
    address in the host's network is a peer's or a client's, and the
    host's value would say it is the host itself.
    """

    map_file_key = 'ipv6_map'
    priority = 80
    files = CUT_LAST
    gives_values = False

    def find(self, line):
        found = []
        for match in _CUT_ADDRESS.finditer(line):
            cut = match.group(1)
            if cut.count(':') > 1:
                found.append((match.start(1), match.end(1), cut))
        return found

    def known(self, item):
        nikon = self.mapping.lookup_table(
            'by_text', lambda: sorted((key.lower(), value) for key, value
                                      in self.mapping.dataset.items()))
        cut = item.lower()
        addresses = set()
        interfaces = set()
        networks = []
        at = bisect.bisect_left(nikon, (cut,))
        while at < len(nikon) and nikon[at][0].startswith(cut):
            key, value = nikon[at]
            if _network(key) is not None:
                networks.append((int(key.split('/')[1]), value))
            elif '/' in key:
                # an interface's address, as ip(8) writes it with the
                # prefix length of its network
                interfaces.add(value.split('/')[0])
            else:
                addresses.add(value)
            at += 1
        # a mapping file gives the host's addresses again without one
        addresses -= interfaces
        if len(addresses) == 1:
            value = addresses.pop()
        else:
            networks.extend(self._holding(cut))
            if not networks:
                return None
            value = max(networks)[1].split('/')[0]
        return value[:len(item)].ljust(len(item))

    def _holding(self, cut):
        """The ``(prefix length, value)`` of each network the map holds
        that holds the whole groups of ``cut``."""
        held = whole_groups(cut)
        if held is None:
            return []
        address, plen = held
        networks = self.mapping.lookup_table('networks', self._networks)
        return [(net_plen, value) for net, net_plen, value in networks
                if 0 < net_plen <= plen
                and address >> (128 - net_plen) == net >> (128 - net_plen)]

    def _networks(self):
        """The address as a number, the prefix length and the value of each
        network the map holds."""
        networks = []
        for key, value in self.mapping.dataset.items():
            belford = _network(key)
            if belford is not None:
                networks.append((int(belford.network_address),
                                 belford.prefixlen, value))
        return networks


def _network(key):
    """The network ``key`` of the map is, or None for a key that is no
    network: an address, or an interface's address with the prefix length
    of its network, whose value is a host's. A /128 is a host's address,
    as DHCPv6 gives one, though it has no host bits."""
    if '/' not in key:
        return None
    try:
        network = ipaddress.IPv6Network(key)
    except ValueError:
        return None
    return network if network.prefixlen < 128 else None

# vim: set et ts=4 sw=4 :
