# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""Stateless IPv6 address encoding and decoding helpers for ``/proc/net``,
``netstat``, and ``ss`` representations, shared by ``sos.cleaner.parsers``
and ``sos.cleaner.finders`` (including MAC finders that extract EUI-64
interface IDs from link-local addresses).
"""

import ipaddress
import re

# /proc/net/if_inet6 and /proc/net/ipv6_route write an address as 32 hex
# digits and its prefix length as two: an address with its prefix length,
# index, which takes more than two digits from 0x100, prefix length,
# scope and flags, then the interface
_IF_INET6 = re.compile(
    r'^([0-9a-f]{32}) [0-9a-f]{2,8} ([0-9a-f]{2}) [0-9a-f]{2} [0-9a-f]{2} +'
    r'\S+\s*$'
)
# /proc/net/anycast6: the interface's index and name, then an anycast
# address, and how many use it
_ANYCAST6 = re.compile(r'^\d+ +\S+ +([0-9a-f]{32}) +\d+\s*$')
# destination and its prefix length, source and its prefix length, next
# hop, metric, reference count, use count and flags, then the interface
_IPV6_ROUTE = re.compile(
    r'^([0-9a-f]{32}) ([0-9a-f]{2}) ([0-9a-f]{32}) ([0-9a-f]{2}) '
    r'([0-9a-f]{32})(?: [0-9a-f]{8}){4} +\S+\s*$'
)


# /proc/net/tcp6, udp6 and raw6: the slot, then the local and the remote
# address, each 32 hex digits written a 32-bit word at a time in the host's
# byte order, and each with its port
_SOCKET6 = re.compile(
    r'^\s*\d+: ([0-9A-F]{32}):[0-9A-F]{4} ([0-9A-F]{32}):[0-9A-F]{4} ')


def _word_swapped(digits):
    """32 hex ``digits`` with the bytes of each 32-bit word reversed."""
    return ''.join(bytes.fromhex(digits[at:at + 8])[::-1].hex().upper()
                   for at in range(0, 32, 8))


def socket_addresses(line):
    """The addresses of a line of an IPv6 socket table, as ``(start, end,
    forms)``: where the 32 digits stand, and ``(address, swapped)`` for the
    address they give as a little endian host writes it, with each word
    swapped, then as a big endian one does. Any other line has none.
    """
    if ': ' not in line[:12]:
        return []
    da_vinci = _SOCKET6.match(line)
    if da_vinci is None:
        return []
    found = []
    for group in (1, 2):
        digits = da_vinci.group(group)
        found.append((da_vinci.start(group), da_vinci.end(group), [
            (ipaddress.IPv6Address(int(_word_swapped(digits), 16)), True),
            (ipaddress.IPv6Address(int(digits, 16)), False)]))
    return found


def socket_form(address, swapped):
    """``address``, without its prefix length, as an IPv6 socket table
    writes it, with each word swapped where ``swapped``."""
    digits = f"{int(ipaddress.IPv6Interface(address).ip):032X}"
    return _word_swapped(digits) if swapped else digits


def compact_item(digits, plen=None):
    """The address of the 32 hex ``digits`` as ip(8) writes it, with the
    prefix length of the hex ``plen`` where one is given.
    """
    addr = ipaddress.IPv6Address(int(digits, 16)).compressed
    return addr if plen is None else f"{addr}/{int(plen, 16)}"


def compact_addresses(line):
    """The addresses of a line of /proc/net/if_inet6, anycast6 or
    ipv6_route, as ``(start, end, item)``: where the 32 digits stand, and
    the address as ip(8) writes it, compressed and with its prefix length
    where the line gives one. Any other line has none.
    """
    if len(line) < 40:
        return []
    if line[:1].isdigit() and not line[:32].isalnum():
        entry = _ANYCAST6.match(line)
        if entry is None:
            return []
        return [(entry.start(1), entry.end(1),
                 compact_item(entry.group(1)))]
    if not line[:32].isalnum():
        return []
    entry = _IF_INET6.match(line)
    if entry:
        return [(entry.start(1), entry.end(1),
                 compact_item(entry.group(1), entry.group(2)))]
    entry = _IPV6_ROUTE.match(line)
    if entry:
        return [(entry.start(1), entry.end(1),
                 compact_item(entry.group(1), entry.group(2))),
                (entry.start(3), entry.end(3),
                 compact_item(entry.group(3), entry.group(4))),
                (entry.start(5), entry.end(5),
                 compact_item(entry.group(5)))]
    return []


def full_form(address, written):
    """``address``, an ``IPv6Address``, as ``written`` is: compressed
    where it has '::', else in full, each group padded to four digits
    where every group written is and else without leading zeros.
    """
    if '::' in written:
        return address.compressed
    groups = address.exploded.split(':')
    if all(len(group) == 4 for group in written.split(':')):
        return ':'.join(groups)
    return ':'.join(f"{int(group, 16):x}" for group in groups)


def compact_form(value):
    """An address the map gave, with or without its prefix length, as
    /proc/net writes it."""
    addr = ipaddress.IPv6Interface(value).ip
    return f"{int(addr):032x}"


# a row of netstat's IPv6 sockets: the protocol, the receive and send
# queues, then the local and the foreign address, each with its port
_NETSTAT6 = re.compile(r'^(?:tcp|udp|udpl|raw)6 +\d+ +\d+ +(\S+) +(\S+)')
# a row of ss's sockets: the protocol where it lists more than one, the
# state, the receive and send queues, then the local and the peer address,
# each with its port. Before iproute2 put an IPv6 address in brackets, as
# on RHEL 7, the port followed the address after a colon alone
_SS = re.compile(
    r'^(?:(?:tcp|udp|raw|sctp|dccp|mptcp) +)?'
    r'(?:ESTAB|LISTEN|UNCONN|SYN-SENT|SYN-RECV|FIN-WAIT-[12]|TIME-WAIT|'
    r'CLOSE-WAIT|LAST-ACK|CLOSING|CLOSED|UNKNOWN) +\d+ +\d+ +(\S+) +(\S+)')
_SS_START = ('tcp', 'udp', 'raw', 'sctp', 'dccp', 'mptcp', 'ESTAB', 'LISTEN',
             'UNCONN', 'SYN-', 'FIN-', 'TIME-', 'CLOS', 'LAST-', 'UNKNOWN')


def _socket_columns(nikon):
    """The address of each socket column of ``nikon``, a match of
    _NETSTAT6 or _SS, as ``(start, end, address)``: the column up to the
    colon before its port, and before the zone of a link-local address. A
    column in brackets, or with an IPv4 address, is the pattern's.
    """
    found = []
    for group in (1, 2):
        address, _, port = nikon.group(group).rpartition(':')
        address = address.split('%')[0]
        if ':' in address and '.' not in address and '[' not in address \
                and (port.isdigit() or port == '*'):
            start = nikon.start(group)
            found.append((start, start + len(address), address))
    return found


def netstat_addresses(line):
    """The addresses of a row of netstat's IPv6 sockets, or of ss's, as
    ``(start, end, address)``, see _socket_columns(). The pattern cannot
    part a port from the address, as '2001:db8::5:22' is an address too.
    Any other line has none.
    """
    if line.startswith(('tcp6', 'udp6', 'udpl6', 'raw6')):
        row = _NETSTAT6.match(line)
    elif line.startswith(_SS_START):
        row = _SS.match(line)
    else:
        return []
    return [] if row is None else _socket_columns(row)
