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
from sos.cleaner.codecs.ipv6 import socket_form

# the socket address of an audit record, the bytes of an AF_INET6 sockaddr
# in hex: the family, in the host's byte order, the port and the flow
# label, then the address in network byte order
_SADDR6 = re.compile(r'\bsaddr=(?:0A00|000A)[0-9A-F]{12}([0-9A-F]{32})')


class SockaddrIPv6(Finder):
    """The IPv6 address of each socket address an audit record writes in
    hex, see _SADDR6, other than an IPv4 client's, ::ffff: and an IPv4
    address, which the IPv4 map takes. The value is written in hex.
    """

    map_file_key = 'ipv6_map'
    priority = 70

    def find(self, line):
        if 'saddr=' not in line:
            return []
        found = []
        for match in _SADDR6.finditer(line):
            address = ipaddress.IPv6Address(int(match.group(1), 16))
            if address.ipv4_mapped is None:
                found.append((match.start(1), match.end(1),
                              address.compressed))
        return found

    def write(self, value, written, how=None):
        """The value as 32 hex digits, in network byte order."""
        return socket_form(value, False)

# vim: set et ts=4 sw=4 :
