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
# a network written by its first two or three octets: as BIND writes it,
# with the zeros after them left out and its prefix length, at most that
# of the octets written, 'allow-query { 10.77.13/24; }'; as an sshd
# pattern, 'Match Address 10.77.13.*'; or with a trailing dot, as
# pam_access and hosts.allow take it, '+:root:10.77.13.'. Not after a
# word, a dot or a hyphen, where the octets end a longer run or a name,
# nor before a word after the dot, as the octets of a name for reverse
# DNS stand, see _REVERSE. Each pattern starts with what it takes first,
# which a search finds fast, and looks behind that
_SHORT = re.compile(
    r'([0-9](?<![\w.-][0-9])[0-9]{0,2}(?:\.[0-9]{1,3}){1,2})'
    r'(?:/([0-9]{1,2})(?![0-9]|\.[0-9])|\.(?![\w.-]))')
# the name of a zone file named after its network, as BIND's 'db.10.77.13',
# and as named.conf names it, 'file "db.10.77.13";'
_ZONE_FILE = re.compile(
    r'db\.(?<![\w.-]db\.)((?:[0-9]{1,3}\.){1,2}[0-9]{1,3})(?![\w.-])')
# a tc u32 filter's match on the source or destination of an IPv4 packet,
# the 32 bits at offset 12 or 16 of its header, as 'match 0a4d2830/ffffffff
# at 12': in hex, in network byte order, with the mask after it
_U32_MATCH = re.compile(r'\bmatch ([0-9a-f]{8})/([0-9a-f]{8}) at 1[26]\b')


def dotted(digits):
    """The address of 8 hex ``digits`` in network byte order."""
    return '.'.join(str(int(digits[at:at + 2], 16)) for at in (0, 2, 4, 6))


def u32_matches(line):
    """The ``(start, end, digits, plen)`` of each address a tc u32 filter
    in ``line`` matches, see _U32_MATCH, with the span of its digits and
    the prefix length its mask gives, or None for a mask that is no
    prefix."""
    if 'match ' not in line:
        return []
    found = []
    for belford in _U32_MATCH.finditer(line):
        # the bits a prefix clears are its last ones: one more than them is
        # a power of two, which shares no bit with them
        zeros = ~int(belford.group(2), 16) & 0xffffffff
        plen = None if zeros & (zeros + 1) else 32 - zeros.bit_length()
        found.append((belford.start(1), belford.end(1), belford.group(1),
                      plen))
    return found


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


def short_networks(line):
    """The ``(start, end, network)`` of each network ``line`` writes by its
    first octets, see _SHORT and _ZONE_FILE, with the span of the octets.
    """
    if '.' not in line:
        return []
    found = []
    for form in (_SHORT, _ZONE_FILE):
        for match in form.finditer(line):
            octets = [int(octet) for octet in match.group(1).split('.')]
            plen = 8 * len(octets)
            if form is _SHORT and match.group(2) is not None:
                written = int(match.group(2))
                if not 0 < written <= plen:
                    continue
                plen = written
            if max(octets) > 255:
                continue
            network = '.'.join(str(octet) for octet in
                               octets + [0] * (4 - len(octets)))
            found.append((match.start(1), match.end(1), f"{network}/{plen}"))
    return found


def reverse_value(value, written):
    """What pass two writes in place of the octets of a name for reverse
    DNS: as many of the value's, in reverse order."""
    count = written.count('.') + 1
    return '.'.join(reversed(value.split('/')[0].split('.')[:count]))

# vim: set et ts=4 sw=4 :
