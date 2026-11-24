# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""Stateless IPv4 address encoding and decoding helpers shared by
``sos.cleaner.parsers`` and ``sos.cleaner.finders``.
"""

import re

# a name for reverse DNS: an address's octets in reverse order, or, for a
# zone, the first one, two or three of a network's, as
# 'zone "12.11.10.in-addr.arpa"' for 10.11.12.0/24, and after a '/', as in
# dnsmasq's 'server=/12.11.10.in-addr.arpa/', but not after the prefix
# length of an RFC 2317 zone, '0/26.12.11.10.in-addr.arpa'
_REVERSE = re.compile(
    r'(?<![\w-])(?<![0-9]/)'
    r'((?:[0-9]{1,3}\.){0,3}[0-9]{1,3})\.in-addr\.arpa(?![\w-])',
    re.IGNORECASE)
_ARPA = re.compile(r'\.arpa', re.IGNORECASE)


def dotted(digits):
    """The address of 8 hex ``digits`` in network byte order."""
    return '.'.join(str(int(digits[at:at + 2], 16)) for at in (0, 2, 4, 6))


def reverse_items(line):
    """The ``(start, end, item)`` of the address or network each name for
    reverse DNS in ``line`` holds, see _REVERSE, with the span of its
    octets."""
    if not _ARPA.search(line):
        return []
    found = []
    for margo in _REVERSE.finditer(line):
        octets = [int(octet) for octet in margo.group(1).split('.')]
        if max(octets) > 255:
            continue
        item = '.'.join(str(octet) for octet in reversed(octets))
        if len(octets) < 4:
            item += '.0' * (4 - len(octets)) + f"/{8 * len(octets)}"
        found.append((margo.start(1), margo.end(1), item))
    return found


def reverse_value(value, written):
    """What pass two writes in place of the octets of a name for reverse
    DNS: as many of the value's, in reverse order."""
    count = written.count('.') + 1
    return '.'.join(reversed(value.split('/')[0].split('.')[:count]))

# vim: set et ts=4 sw=4 :
