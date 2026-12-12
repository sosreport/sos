# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import re

from sos.cleaner.finders import Finder

# an address whose last 32 bits are written as an IPv4 address: the first
# 96 bits, up to the colon before it, then the IPv4 address
_EMBEDDED = re.compile(
    r'(?<![\w.:-])([0-9a-fA-F:]*:)((?:[0-9]{1,3}\.){3}[0-9]{1,3})'
    r'(?![0-9])(?!\.[0-9])'
)
# first 96 bits that say nothing of a site: an IPv4-compatible, -mapped or
# -translated address, and the well-known NAT64 prefix
_EMBEDDED_KEPT = (0, 0xffff, 0xffff << 16, 0x64ff9b << 64)


class IPv4Embedded(Finder):
    """The first 96 bits of each address whose last 32 are written as an
    IPv4 address, as '2001:db8::192.0.2.5', given the value of the /96
    network they give. The IPv4 address is left to the IPv4 parser, which
    gives it its own. Those that say nothing of a site are left out.
    """

    map_file_key = 'ipv6_map'
    priority = 20

    def find(self, line):
        """``(start, end, network)``: where the first 96 bits are written,
        up to and with the colon before the IPv4 address, and the /96."""
        if '.' not in line or ('::' not in line and line.count(':') < 6):
            return []
        found = []
        for joey in _EMBEDDED.finditer(line):
            try:
                address = ipaddress.IPv6Address(f"{joey.group(1)}0.0.0.0")
            except ValueError:
                continue
            high = int(address) >> 32
            if high in _EMBEDDED_KEPT:
                continue
            found.append((joey.start(1), joey.end(1),
                          str(ipaddress.IPv6Network((high << 32, 96)))))
        return found

    def write(self, value, written, how=None):
        """The first 96 bits of the value of the /96 network, as they are
        written before an IPv4 address in the last 32: compressed, and
        ending in a colon, so the result is the same whichever of the IPv4
        and IPv6 parsers runs first."""
        high = int(ipaddress.IPv6Interface(value).ip) >> 32 << 32
        text = str(ipaddress.IPv6Address(high))
        # the last 32 bits are zero: written either in the '::' at the end,
        # or as the two groups ':0:0', which the IPv4 address takes the
        # place of
        return text if text.endswith('::') else text[:-3]

# vim: set et ts=4 sw=4 :
