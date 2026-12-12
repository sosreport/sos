# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.finders import Finder
from sos.cleaner.codecs.ip import dotted, u32_matches


class U32Matches(Finder):
    """The address a tc u32 filter matches as an IPv4 packet's source or
    destination, see u32_matches(), under a mask that is a prefix: the
    address alone under /ffffffff, and else with the prefix length, so that
    'match 0a4d0d00/ffffff00 at 16' gives 10.77.13.0/24, as the pattern
    gives the network written so. The value is written in hex, as the
    filter writes the address. A match under another mask is only looked
    up, see ``U32MaskMatches``.
    """

    map_file_key = 'ip_map'
    priority = 45

    def find(self, line):
        found = []
        for start, end, digits, plen in u32_matches(line):
            if plen is None:
                continue
            address = dotted(digits)
            found.append((start, end,
                          address if plen == 32 else f"{address}/{plen}"))
        return found

    def write(self, value, written, how=None):
        """The value, or the address of a network, as 8 hex digits in
        network byte order."""
        return bytes(int(part) for part in
                     value.split('/')[0].split('.')).hex()


class U32MaskMatches(Finder):
    """The IPv4 address a tc u32 filter matches under a mask that is no
    prefix, see ``u32_matches()``, where the map knows it, written as the
    filter writes it. Such a mask matches some of the address's bits alone,
    so the address is never given a value here; under a prefix it is
    ``U32Matches``'s.
    """

    map_file_key = 'ip_map'
    priority = 85
    gives_values = False
    in_names = False

    def prepare(self):
        self.mapping.hex_values()

    def find(self, line):
        if 'match ' not in line:
            return []
        return [(start, end, dotted(digits))
                for start, end, digits, plen in u32_matches(line)
                if plen is None]

    def known(self, item):
        digits = bytes(int(part) for part in item.split('.')).hex().upper()
        return self.mapping.hex_values()[0].get(digits)

    def write(self, value, written, how=None):
        return value.lower()

# vim: set et ts=4 sw=4 :
