# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.finders import Finder
from sos.cleaner.codecs.ipv6 import (compact_addresses, compact_form,
                                     socket_addresses, socket_form)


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


class SocketTableIPv6(Finder):
    """The IPv6 addresses /proc/net/tcp6, udp6 and raw6 write as 32 hex
    digits in host-endian 32-bit words, see ``socket_addresses()``, where
    the map knows them. Because a line does not say the host's byte order,
    each slot is tried word-swapped (little endian) first and then as it
    stands, and is never given a value here.
    """

    map_file_key = 'ipv6_map'
    priority = 90
    gives_values = False
    in_names = False

    def resolve(self, line, claimed):
        found = []
        for start, end, forms in socket_addresses(line):
            if claimed(start, end):
                continue
            for address, swapped in forms:
                if self.mapping.taken_as_fake(address.compressed):
                    break
                value = self.mapping.known(address.compressed)
                if value is not None:
                    found.append((start, end, socket_form(value, swapped)))
                    break
        return found

# vim: set et ts=4 sw=4 :
