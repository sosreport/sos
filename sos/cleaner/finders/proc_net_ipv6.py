# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.finders import Finder
from sos.cleaner.codecs.ipv6 import compact_addresses, compact_form


class ProcNetIPv6(Finder):
    """The addresses /proc/net/if_inet6, anycast6 and ipv6_route write as
    32 hex digits, each given the value of the address as ip(8) writes it,
    see ``compact_addresses()``. Every one found is counted.
    """

    map_file_key = 'ipv6_map'
    priority = 10
    counts_all = True

    def find(self, line):
        return compact_addresses(line)

    def write(self, value, written, how=None):
        """The value of the same address as ip(8) writes it, in the form
        /proc/net writes it."""
        return compact_form(value)

# vim: set et ts=4 sw=4 :
