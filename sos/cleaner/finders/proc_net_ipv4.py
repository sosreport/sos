# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.codecs.ip import dotted
from sos.cleaner.finders import Finder

# /proc/net/route: the interface, then the destination and the gateway,
# each 8 hex digits in the host's byte order
# /proc/net/route: the interface, then the destination and the gateway,
# each 8 hex digits in the host's byte order
_ROUTE = re.compile(r'^[^\t]+\t([0-9A-F]{8})\t([0-9A-F]{8})\t[0-9A-F]{4}\t')
# /proc/net/tcp, udp, raw, udplite and their IPv6 counterparts: the slot,
# then the local and the remote address, each with its port. An IPv6 table
# writes 32 digits, a 32-bit word at a time in the host's byte order
# /proc/net/tcp, udp, raw, udplite and their IPv6 counterparts: the slot,
# then the local and the remote address, each with its port. An IPv6 table
# writes 32 digits, a 32-bit word at a time in the host's byte order
_SOCKET = re.compile(
    r'^\s*\d+: ([0-9A-F]{8}|[0-9A-F]{32}):[0-9A-F]{4} '
    r'([0-9A-F]{8}|[0-9A-F]{32}):[0-9A-F]{4} '
)
# how an IPv6 table writes an IPv4 client of an IPv6 socket, ::ffff: and
# then the address, as the first 24 digits on a little and a big endian
# host
# how an IPv6 table writes an IPv4 client of an IPv6 socket, ::ffff: and
# then the address, as the first 24 digits on a little and a big endian
# host
_MAPPED = {'0000000000000000FFFF0000': 'little',
           '00000000000000000000FFFF': 'big'}
# /proc/net/ip_vs: a virtual server, then each of its real servers, each
# address in network byte order with its port
# /proc/net/ip_vs: a virtual server, then each of its real servers, each
# address in network byte order with its port
_IPVS = re.compile(r'^(?:(?:TCP|UDP|SCTP)  |  -> )([0-9A-F]{8}):[0-9A-F]{4} ')
# /proc/net/ip_vs_conn: the client, the virtual and the real server
# /proc/net/ip_vs_conn: the client, the virtual and the real server
_IPVS_CONN = re.compile(
    r'^(?:TCP|UDP|SCTP) +([0-9A-F]{8}) [0-9A-F]{4} ([0-9A-F]{8}) [0-9A-F]{4} '
    r'([0-9A-F]{8}) [0-9A-F]{4} ')


def _hex_items(line):
    """The ``(start, digits, order)`` of each address ``line`` writes as 8
    hex digits, in a table that writes one so: ``order`` is 'big' or
    'little' where the table says, and None where it does not.
    """
    if line.startswith(('TCP', 'UDP', 'SCTP', '  -> ')):
        table = _IPVS.match(line) or _IPVS_CONN.match(line)
        if table is not None:
            return [(table.start(group), table.group(group), 'big')
                    for group in range(1, table.re.groups + 1)]
    if '\t' not in line and ': ' not in line[:12]:
        return []
    acid_burn = _ROUTE.match(line) or _SOCKET.match(line)
    if acid_burn is None:
        return []
    found = []
    for group in (1, 2):
        digits = acid_burn.group(group)
        start = acid_burn.start(group)
        order = None
        if len(digits) == 32:
            order = _MAPPED.get(digits[:24])
            if order is None:
                continue
            start += 24
            digits = digits[24:]
        found.append((start, digits, order))
    return found


class ProcNetIPv4(Finder):
    """The IPv4 addresses the kernel's route, socket and IPVS tables write
    in 8 hex digits, where the map knows them. The byte order of route and
    socket tables is the host's, which a line does not tell, so an address
    is looked up in reverse byte order (little endian) first and then as it
    stands, and is never given a value here.
    """

    map_file_key = 'ip_map'
    priority = 75
    gives_values = False
    in_names = False

    def prepare(self):
        self.mapping.hex_values()

    def resolve(self, line, claimed):
        items = _hex_items(line)
        if not items:
            return []
        big, little = self.mapping.hex_values()
        found = []
        for start, digits, order in items:
            if claimed(start, start + 8):
                continue
            for table in ((little,) if order == 'little' else
                          (big,) if order == 'big' else (little, big)):
                if digits in table:
                    address = dotted(digits)
                    if table is little:
                        address = '.'.join(reversed(address.split('.')))
                    if not self.mapping.taken_as_fake(address):
                        found.append((start, start + 8, table[digits]))
                    break
        return found

# vim: set et ts=4 sw=4 :
