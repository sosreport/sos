# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.finders import Finder
from sos.cleaner.codecs.ipv6 import netstat_addresses


class NetstatIPv6(Finder):
    """The address of each socket column of a row of netstat's IPv6
    sockets, or of ss's, see ``netstat_addresses()``: the pattern cannot
    part a port from the address, as '2001:db8::5:22' is an address too.
    The value is written keeping the zone and port as written.
    """

    map_file_key = 'ipv6_map'
    priority = 30

    def find(self, line):
        return netstat_addresses(line)

# vim: set et ts=4 sw=4 :
