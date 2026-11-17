# Copyright 2022 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import re
from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map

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
# the socket address of an audit record, the bytes of an AF_INET6 sockaddr
# in hex: the family, the port and the flow label, then the address in
# network byte order
_SADDR6 = re.compile(r'\bsaddr=0A00[0-9A-F]{12}([0-9A-F]{32})')
# a run of what an address in a name is written with, and its prefix length
_NAME_RUN = re.compile(
    r'(?<![0-9a-zA-Z:])([0-9a-fA-F]*:[0-9a-fA-F:]*)(?:/([0-9]{1,3}))?'
    r'(?![0-9a-zA-Z:])'
)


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


def _compact_item(digits, plen=None):
    """The address of the 32 hex ``digits`` as ip(8) writes it, with the
    prefix length of the hex ``plen`` where one is given.
    """
    addr = ipaddress.IPv6Address(int(digits, 16)).compressed
    return addr if plen is None else f"{addr}/{int(plen, 16)}"


# an address whose last 32 bits are written as an IPv4 address: the first
# 96 bits, up to the colon before it, then the IPv4 address
_EMBEDDED = re.compile(
    r'(?<![\w.:-])([0-9a-fA-F:]*:)((?:[0-9]{1,3}\.){3}[0-9]{1,3})'
    r'(?![0-9])(?!\.[0-9])'
)
# first 96 bits that say nothing of a site: an IPv4-compatible, -mapped or
# -translated address, and the well-known NAT64 prefix
_EMBEDDED_KEPT = (0, 0xffff, 0xffff << 16, 0x64ff9b << 64)


def embedded_addresses(line):
    """The first 96 bits of each address in ``line`` whose last 32 are
    written as an IPv4 address, as ``(start, end, network)``: where they
    are written, up to and with the colon before the IPv4 address, and
    the /96 network they give. The IPv4 address is left to the IPv4
    parser. Those that say nothing of a site are left out.
    """
    if '.' not in line or ('::' not in line and line.count(':') < 6):
        return []
    found = []
    for joey in _EMBEDDED.finditer(line):
        try:
            address = ipaddress.IPv6Address(f"{joey.group(1)}0.0.0.0")
        except ValueError:
            continue
        high = int(address) >> 32
        if high in _EMBEDDED_KEPT:
            continue
        found.append((joey.start(1), joey.end(1),
                      str(ipaddress.IPv6Network((high << 32, 96)))))
    return found


def embedded_form(value):
    """The first 96 bits of the network or address ``value`` as they are
    written before an IPv4 address in the last 32: compressed, and ending
    in a colon."""
    high = int(ipaddress.IPv6Interface(value).ip) >> 32 << 32
    text = str(ipaddress.IPv6Address(high))
    # the last 32 bits are zero: written either in the '::' at the end, or
    # as the two groups ':0:0', which the IPv4 address takes the place of
    return text if text.endswith('::') else text[:-3]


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
                 _compact_item(entry.group(1)))]
    if not line[:32].isalnum():
        return []
    entry = _IF_INET6.match(line)
    if entry:
        return [(entry.start(1), entry.end(1),
                 _compact_item(entry.group(1), entry.group(2)))]
    entry = _IPV6_ROUTE.match(line)
    if entry:
        return [(entry.start(1), entry.end(1),
                 _compact_item(entry.group(1), entry.group(2))),
                (entry.start(3), entry.end(3),
                 _compact_item(entry.group(3), entry.group(4))),
                (entry.start(5), entry.end(5),
                 _compact_item(entry.group(5)))]
    return []


def compact_form(value):
    """An address the map gave, with or without its prefix length, as
    /proc/net writes it."""
    addr = ipaddress.IPv6Interface(value).ip
    return f"{int(addr):032x}"


# a row of netstat's IPv6 sockets: the protocol, the receive and send
# queues, then the local and the foreign address, each with its port
_NETSTAT6 = re.compile(r'^(?:tcp|udp|udpl|raw)6 +\d+ +\d+ +(\S+) +(\S+)')


def netstat_addresses(line):
    """The addresses of a row of netstat's IPv6 sockets, as ``(start, end,
    address)``: each column up to the colon before its port, and before
    the zone of a link-local address. The pattern cannot part a port from
    the address, as '2001:db8::5:22' is an address too. Any other line
    has none.
    """
    if not line.startswith(('tcp6', 'udp6', 'udpl6', 'raw6')):
        return []
    nikon = _NETSTAT6.match(line)
    if nikon is None:
        return []
    found = []
    for group in (1, 2):
        address, _, port = nikon.group(group).rpartition(':')
        address = address.split('%')[0]
        if ':' in address and '.' not in address and \
                (port.isdigit() or port == '*'):
            start = nikon.start(group)
            found.append((start, start + len(address), address))
    return found


class SoSIPv6Parser(SoSCleanerParser):
    """Parser for handling IPv6 networks and addresses"""

    name = 'IPv6 Parser'
    map_file_key = 'ipv6_map'
    map_class = SoSIPv6Map
    # Attention: note that this is a single long regex, not several entries
    # This is initially based off of two regexes from the Java library
    # for validating an IPv6 string. Further, we optionally try to grab a
    # trailing prefix for the network bits, which is 0 to 128 and ends
    # there: in 'fd00::1/443' the slash starts something else, and the
    # address is taken on its own. An address ends where an IPv4 address
    # goes on, but not before a port or two after a dot, as tcpdump
    # writes '2001:db8::1.22' and rpcinfo '2001:db8::1.0.111'.
    _address = (
        r"((([0-9a-fA-F]{1,4})(:[0-9a-fA-F]{1,4}){7})|"
        r"(([0-9a-fA-F]{1,4}(:[0-9a-fA-F]{0,4}){0,5}))"
        r"(?<=[0-9a-fA-F])::(([0-9a-fA-F]{1,4}"
        r"(:[0-9a-fA-F]{1,4}){0,5})?)"
        r"(\/(?:12[0-8]|1[01][0-9]|[1-9]?[0-9])(?!\d))?)"
        r"(?!([a-zA-Z0-9]|:[a-zA-Z0-9]|(\.[0-9]{1,3}){3}(?![0-9])))"
    )
    regex_pattern = re.compile(
        # However, this is modified to begin and end with a negative
        # lookbehind to ensure that a substring of 'ed::' is not extracted
        # from a log message such as 'SomeFuncUsed::ADiffFunc' that some
        # components may log with. After a colon, see _matches().
        rf"(?<![.\-\w]){_address}"
    )
    # what a match after a colon follows: a label, as in openssl's
    # 'IP Address:2001:db8::1', and not a field of a record, as the gid
    # in 'chrony:x:992:987::/var/lib/chrony', nor a group of the same
    # address. A label is at most 32 characters, so finding one looks no
    # further back than that, however long the run before the colon
    _label = re.compile(r'(?<![\w:])[a-zA-Z][\w-]{0,31}\Z')
    _group = re.compile(r'[0-9a-fA-F]{1,4}')
    _range_end = re.compile(rf"-{_address}")
    parser_skip_files = [
        'etc/dnsmasq.conf.*',
        '.*modinfo.*',
    ]
    compile_regexes = False
    # each answer of the map parses the address, more than once
    remembers = True

    def _matches(self, line):
        if netstat_addresses(line):
            # the row's addresses are its columns, see _parse_netstat()
            return
        for match in self._matches_with_range_ends(line, self._range_end):
            start = match.start(1)
            if start and line[start - 1] == ':':
                label = self._label.search(line, max(0, start - 33),
                                           start - 1)
                if not label or self._group.fullmatch(label.group()):
                    continue
            yield match

    def _may_match(self, line):
        # an address the pattern takes is eight groups, with seven colons
        # between them, or has '::' in it. A time of day has neither
        return '::' in line or line.count(':') >= 7

    def _parse_line(self, line):
        line, count = self._parse_compact(line)
        line, more = self._parse_embedded(line)
        count += more
        line, more = self._parse_netstat(line)
        count += more
        if not self._may_match(line):
            return line, count
        line, more = self._replace_matches(line, self.mapping.get)
        return line, count + more

    def _parse_embedded(self, line):
        """Replace the first 96 bits of each address whose last 32 are an
        IPv4 address with those of the value of the /96 network they give.
        The IPv4 address is the IPv4 parser's, so the result is the same
        whichever of the two runs first.
        """
        found = []
        for start, end, item in embedded_addresses(line):
            if self._is_written(start, end):
                continue
            value = self._ask(self.mapping.get, item, item)
            if value != item:
                found.append((start, end, embedded_form(value)))
        return self._put_values(line, found)

    def _parse_netstat(self, line):
        """Replace the address of each socket column of a netstat row,
        and keep its zone and port as written."""
        found = []
        for start, end, item in netstat_addresses(line):
            if self._is_written(start, end):
                continue
            value = self._ask(self.mapping.get, item, item)
            if value != item:
                found.append((start, end, value))
        return self._put_values(line, found)

    def _parse_compact(self, line):
        """Replace the addresses /proc/net writes in its own form, with
        the values the same addresses get as ip(8) writes them."""
        found = []
        count = 0
        for start, end, item in compact_addresses(line):
            if self._is_written(start, end):
                continue
            count += 1
            value = self._ask(self.mapping.get, item, item)
            if value != item:
                found.append((start, end, compact_form(value)))
        return self._put_values(line, found)[0], count

    def _parse_known_forms(self, line):
        found = []
        for start, end, forms in socket_addresses(line):
            for address, swapped in forms:
                if self.mapping.taken_as_fake(address.compressed):
                    break
                value = self.mapping.known(address.compressed)
                if value is not None:
                    found.append((start, end, socket_form(value, swapped)))
                    break
        if 'saddr=' in line:
            for phreak in _SADDR6.finditer(line):
                address = ipaddress.IPv6Address(int(phreak.group(1), 16))
                if self.mapping.taken_as_fake(address.compressed):
                    continue
                value = self.mapping.known(address.compressed)
                if value is not None:
                    found.append((phreak.start(1), phreak.end(1),
                                  socket_form(value, False)))
        return self._put_values(line, found)

    def _parse_known_name(self, name):
        if ':' not in name:
            return name, 0
        found = []
        for match in _NAME_RUN.finditer(name):
            text, plen = match.group(1), match.group(2)
            if self.mapping.taken_as_fake(text):
                continue
            if plen is not None:
                value = self.mapping.known(f"{text}/{plen}")
                if value is not None:
                    found.append((match.start(1), match.end(), value))
                    continue
            value = self.mapping.known(text)
            if value is not None:
                found.append((match.start(1), match.end(1), value))
        return self._put_values(name, found)

    def scan_line(self, line):
        found = super().scan_line(line)
        for start, _, item in compact_addresses(line) + \
                embedded_addresses(line) + netstat_addresses(line):
            item = self._ask(self.mapping.candidate, item, None)
            if item is not None:
                found.append((item, start))
        return sorted(found, key=lambda item: item[1])
