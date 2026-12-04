# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.finders.chrony_hex import ChronyHex
from sos.cleaner.codecs.ip import dotted

# the socket address of an audit record, the bytes of a sockaddr in hex: an
# AF_INET one, and an AF_INET6 one of an IPv4 client, ::ffff: and then the
# address, in network byte order after the family and the port. The family
# is in the host's byte order: 0200 on x86, 0002 on s390x
_SADDR = re.compile(
    r'\bsaddr=(?:(?:0200|0002)[0-9A-F]{4}|'
    r'(?:0A00|000A)[0-9A-F]{12}00000000000000000000FFFF)([0-9A-F]{8})')


class SockaddrIPv4(ChronyHex):
    """The IPv4 address of each socket address an audit record writes in
    hex, see _SADDR: the record states the family, and the bytes are in
    network byte order, so nothing about it is ambiguous. The value is
    written in hex, as ChronyHex writes it.
    """

    priority = 40

    def find(self, line):
        if 'saddr=' not in line:
            return []
        return [(match.start(1), match.end(1), dotted(match.group(1)))
                for match in _SADDR.finditer(line)]

# vim: set et ts=4 sw=4 :
