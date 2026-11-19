# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import re

from sos.cleaner.codecs.ipv6 import socket_addresses, socket_form
from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings.mac_map import SoSMacMap


# not inside a longer run of hex groups, such as a time stamp written
# 2021-04-23-10-53-02-00: not right after a hex digit, nor after a whole
# group of one to four hex digits and a separator
RUN_START = (
    r'(?<![0-9a-fA-F])(?<!\b[0-9a-fA-F][:\-_])(?<!\b[0-9a-fA-F]{2}[:\-_])'
    r'(?<!\b[0-9a-fA-F]{3}[:\-_])(?<!\b[0-9a-fA-F]{4}[:\-_])'
)
# aa:bb:cc:fe:ff:dd:ee:ff
IPV6_REG_8HEX = (
    r'((?<![0-9a-fA-F]{2}:)(?<!::)(?:[^:|-])?' + RUN_START +
    r'(?:[0-9a-fA-F]{2}(?::|-)){7}'
    r'[0-9a-fA-F]{2}(?:\'|\")?(?:\/|\,|\-|\.|\s|$))'
)
# aabb:ccee:ddee:ffaa
# - but disallow "substrings"
#   - but allow fe80: or fe80:: prefix for link-local
# - and never four groups out of a longer IPv6 address: not after a hex
#   digit, after '::' or after a colon that follows a whole group of one to
#   four hex digits, and not before a colon that more of an address follows.
#   A colon after a label, as in 'mac:aabb:ccee:ddee:ffaa', is not part of
#   an address, unless the label is nothing but hex digits
IPV6_REG_4HEX = (
    r'((?<![0-9a-fA-F])(?<!::)(?<!\b[0-9a-fA-F]:)(?<!\b[0-9a-fA-F]{2}:)'
    r'(?<!\b[0-9a-fA-F]{3}:)(?<!\b[0-9a-fA-F]{4}:)'
    r'(?<!(?:([.|^|\b]{5}\w|[.|^|\b]fe80:|fe80::)))'
    r'(?:([0-9a-fA-F]{4}:){3}[0-9a-fA-F]{4})(?!\w)(?!:[0-9a-fA-F:]))|'
    r'(?:(?<!\w)(([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{4})(?!\w))'
)
# aa:bb:cc:dd:ee:ff avoiding ipv6 substring matches, and not the start of
# a longer run of hex digits
IPV4_REG = (
    r'((?<![0-9a-fA-F]{2}:)(?<!::)'
    r'(?:([^:\-])?' + RUN_START +
    r'(?:([0-9a-fA-F]{2}([:\-\_])){5,6}(?:[0-9a-fA-F]{2}))'
    r'(?![0-9a-fA-F])))'
)

# nine octets or more: longer than any MAC address. Such a run is a DHCPv6
# DUID, an InfiniBand hardware address, a key fingerprint or a line of a
# certificate's hex dump, and is never cut to the length of a MAC, whatever
# separates its octets
LONG_RUN = re.compile(
    r'(?<![0-9a-fA-F])(?<![0-9a-fA-F]{2}[:\-_])(?<!::)'
    r'(?:[0-9a-fA-F]{2}[:\-_]){8,}[0-9a-fA-F]{2}(?![0-9a-fA-F])'
)
# a MAC address after the hardware type of Ethernet, as PXE and DHCP write
# it: 01-aa-bb-cc-dd-ee-ff
TYPED_MAC = re.compile(
    r'01[:\-_]((?:[0-9a-fA-F]{2}[:\-_]){5}[0-9a-fA-F]{2})'
)
# the layouts of a long run that hold an address, by the run's length in
# octets: the octets it must have and where (ANY for one that may be
# anything), then where the address is and how long. A DUID of type 1
# (link-layer address plus time) or 3 (link-layer address) for hardware
# type 1, Ethernet, ends in the MAC address; the last eight octets of an
# IPoIB address, after its link-local prefix, are the port GUID. A DHCP
# client identifier is 'ff', four octets of IAID and a DUID: one of those
# two, or for IPoIB the one that ends in the port GUID
ANY = None
CLIENT_ID = ['ff', ANY, ANY, ANY, ANY]
LONG_RUN_LAYOUTS = {
    14: [(0, ['00', '01', '00', '01'], 8, 6)],
    10: [(0, ['00', '03', '00', '01'], 4, 6)],
    20: [(4, ['fe', '80', '00', '00', '00', '00', '00', '00'], 12, 8),
         (0, CLIENT_ID + ['00', '02', '00', '00', '02', 'c9', '00'], 12, 8)],
    19: [(0, CLIENT_ID + ['00', '01', '00', '01'], 13, 6)],
    15: [(0, CLIENT_ID + ['00', '03', '00', '01'], 9, 6)],
}
# the link-layer header netfilter's LOG target writes after 'MAC=': the
# destination and source addresses, an 802.1Q tag if the frame has one,
# then the ethertype, which is kept
FRAME_LAYOUTS = {
    14: [ANY] * 12,
    18: [ANY] * 12 + ['81', '00'],
}
FRAME_ADDRESSES = (range(0, 6), range(6, 12))
# how many octets an address the map holds may have, longest first: a
# 64-bit address, a 48-bit one with an octet before it, a 48-bit one
KEY_OCTETS = (8, 7, 6)
# an address an Open vSwitch flow loads into a field that holds one, as
# 'load:0x163e112233->NXM_OF_ETH_DST[]': a number in hex without its
# leading zeros. Twelve digits are a bare address, see bare_macs()
FLOW_MAC = re.compile(
    r'\b(?:load|set_field):0x([0-9a-f]{1,11})->'
    r'(?:NXM_OF_ETH_(?:SRC|DST)\[\]|NXM_NX_ARP_[ST]HA\[\]|'
    r'NXM_NX_ND_[ST]LL\[\]|eth_(?:src|dst)|arp_[st]ha|nd_[st]ll)')
# a 48-bit address written as 12 digits with no separators, or as Cisco
# writes it, three groups of four joined by dots. Neither is told from
# other hex by its shape, so either is only looked up. A match runs on to
# the end of the hex digits it ends in, so one longer than either form is
# inside a longer run; what comes before it is checked by bare_macs()
BARE_MAC = re.compile(
    r'[0-9a-fA-F]{4}(?:[0-9a-fA-F]{8}|\.[0-9a-fA-F]{4}\.[0-9a-fA-F]{4})'
    r'[0-9a-fA-F]*'
)
# a 48-bit address after a separator that ends a word of hex digits other
# than one octet, as in 'fdb add:aa:bb:cc:dd:ee:ff' or 'vlan-1-aa-bb-...':
# the pattern takes such a word for the start of a longer run and matches
# nothing there, so only an address the map knows is replaced
AFTER_HEX_WORD = re.compile(
    r'(?<![0-9a-fA-F])(?:[0-9a-fA-F]|[0-9a-fA-F]{3,})[:\-_]'
    r'((?:[0-9a-fA-F]{2}[:\-_]){5}[0-9a-fA-F]{2})'
    r'(?![0-9a-fA-F])(?![:\-_][0-9a-fA-F])'
)
# seven octets and their separators, as the pattern may match
SEVEN_OCTETS = 20
HEX_DIGITS = frozenset('0123456789abcdefABCDEF')
# a run of what a key is written with, in a name
NAME_RUN = re.compile(r'(?<![0-9a-zA-Z:])[0-9a-fA-F:]+(?![0-9a-zA-Z:])')
# a 64-bit address as four groups of four digits, as ibv_devinfo writes a
# GUID; it is stored as its eight octets, as IPoIB writes the GUID
QUAD = re.compile(r'([0-9a-fA-F]{4})([:-])([0-9a-fA-F]{4})\2([0-9a-fA-F]{4})'
                  r'\2([0-9a-fA-F]{4})')
# a GUID as 16 digits, after '0x' as ibstat writes one, or alone
GUID_DIGITS = re.compile(
    r'(?<![0-9a-zA-Z])(?:0x)?([0-9a-fA-F]{16})(?![0-9a-zA-Z])')


def eui64_mac(address):
    """The MAC address the link-local IPv6 ``address`` was formed from
    by modified EUI-64, as the kernel forms one: the interface ID is the
    MAC with ff:fe between its halves and the universal/local bit of its
    first octet flipped. None for any other address.
    """
    try:
        addr = ipaddress.IPv6Address(address)
    except ValueError:
        return None
    iid = addr.packed[8:]
    if not addr.is_link_local or iid[3:5] != b'\xff\xfe':
        return None
    # ^ 0x02 flips the universal/local bit, the second lowest of the first
    # octet, back; the ff:fe between the halves is left out
    octets = bytes([iid[0] ^ 0x02]) + iid[1:3] + iid[5:]
    return ':'.join(f"{octet:02x}" for octet in octets)


def bare_macs(line):
    """The ``(start, end, digits)`` of each 48-bit address in ``line``
    written as 12 hex digits, with no separators or as Cisco writes it,
    with the 12 ``digits`` as they are written. Neither form may be part
    of a longer run of hex digits, nor the dotted form of a dotted run.
    """
    found = []
    for match in BARE_MAC.finditer(line):
        start, end = match.span()
        if start and line[start - 1] in HEX_DIGITS:
            continue
        if end - start == 12:
            found.append((start, end, match.group()))
        elif end - start == 14 and line[start + 4] == '.':
            if (start and line[start - 1] == '.') or \
                    (line[end:end + 1] == '.' and
                     line[end + 1:end + 2] in HEX_DIGITS):
                continue
            found.append((start, end, match.group().replace('.', '')))
    return found


def colons(digits):
    """12 or 16 hex ``digits`` as the map stores an address: in lower
    case, in pairs joined by colons."""
    digits = digits.lower()
    return ':'.join(digits[at:at + 2] for at in range(0, len(digits), 2))


def _quads(value, sep):
    """The eight octets of ``value`` as four groups of four digits, joined
    by ``sep``."""
    digits = value.replace(':', '')
    return sep.join(digits[at:at + 4] for at in range(0, 16, 4))


def as_written(value, written):
    """``value``, in upper case where ``written`` is."""
    return value.upper() if written.isupper() else value


def with_eui64(address, mac, flip=True):
    """``address`` with its interface ID formed from ``mac`` instead,
    written compressed if ``address`` was: from a 48-bit address by
    modified EUI-64, and from a 64-bit one as it is, with its universal/
    local bit flipped if ``flip``.
    """
    addr = ipaddress.IPv6Address(address)
    octets = bytes.fromhex(mac.replace(':', ''))
    # as eui64_mac() reads it: ^ 0x02 flips the universal/local bit of the
    # first octet, and ff:fe goes between the halves
    iid = bytes([octets[0] ^ (0x02 if flip else 0)]) + octets[1:3]
    iid += octets[3:] if len(octets) == 8 else b'\xff\xfe' + octets[3:]
    formed = ipaddress.IPv6Address(addr.packed[:8] + iid)
    return formed.compressed if '::' in address else formed.exploded


class SoSMacParser(SoSCleanerParser):
    """Handles parsing for MAC addresses"""

    name = 'MAC Parser'
    # Cheap pre-filter. From its first separator on, every match of the
    # pattern has four pairs that each end in a separator, or two quads
    # that do, and it starts no more than LEAD characters before that
    # separator: a quad, or a pair and the one character the pattern may
    # take before it. A time of day has too few pairs, so the pattern,
    # whose alternatives are tried at every character, is not run on it.
    _quick_check = re.compile(
        r'[:\-_](?:(?:[0-9a-fA-F]{2}[:\-_]){4}|(?:[0-9a-fA-F]{4}[:-]){2})'
    )
    LEAD = 4
    regex_pattern = re.compile(
        rf'(({IPV6_REG_8HEX})|({IPV6_REG_4HEX})|({IPV4_REG}))'
    )
    obfuscated_patterns = (
        '53:4f:53',
        '534f:53'
    )
    parser_skip_files = [
        'sos_commands/.*/modinfo.*'
    ]
    map_file_key = 'mac_map'
    map_class = SoSMacMap
    compile_regexes = False

    def reduce_mac_match(self, match):
        """Strips away leading and trailing non-alphanum characters from any
        matched string to leave us with just the bare MAC addr
        """
        while not match[0] in '0123456789abcdefABCDEF':
            match = match[1:]
        while not match[-1] in '0123456789abcdefABCDEF':
            match = match[0:-1]
        # just to be safe, call strip() to remove any padding
        return match.strip()

    @staticmethod
    def _held(octets, frame):
        """The octets of each address a long run's layout says it holds:
        a frame header's two, or the one of a DUID or client identifier.
        """
        marks = FRAME_LAYOUTS.get(len(octets)) if frame else None
        if marks and all(mark in (ANY, octet)
                         for mark, octet in zip(marks, octets)):
            return FRAME_ADDRESSES
        for where, marks, first, size in LONG_RUN_LAYOUTS.get(len(octets),
                                                              ()):
            if all(mark in (ANY, octet)
                   for mark, octet in zip(marks, octets[where:])):
                return (range(first, first + size),)
        return ()

    def _long_run_items(self, run, offset, frame=False):
        """The addresses inside ``run``, a match of ``LONG_RUN``: those
        its layout says it holds, if it has a known layout, and any address
        the map already has a value for, where it stands on octet
        boundaries. Nothing else in a long run is an address.

        :param run:     The run as written
        :type run:      ``str``

        :param offset:  Where the run starts in its line
        :type offset:   ``int``

        :param frame:   Whether the run is a frame's header, as it is after
                        netfilter's 'MAC='
        :type frame:    ``bool``

        :returns:   ``(text, start)`` of each, in order
        :rtype:     ``list``
        """
        # every octet is two digits and a separator, three characters. Each
        # stretch of the run in this form is as the map stores an address
        normal = run.lower().replace('-', ':')
        octets = normal.replace('_', ':').split(':')
        held = self._held(octets, frame)
        found = [(run[3 * span.start:3 * span.stop - 1],
                  offset + 3 * span.start) for span in held]
        count = len(octets)
        keys = self.mapping.dataset
        at = 0
        while at + KEY_OCTETS[-1] <= count:
            for size in KEY_OCTETS:
                if at + size > count or \
                        held and any(at < span.stop and at + size > span.start
                                     for span in held):
                    # past the end, or into an address the layout holds
                    continue
                if normal[3 * at:3 * (at + size) - 1] in keys:
                    found.append((run[3 * at:3 * (at + size) - 1],
                                  offset + 3 * at))
                    at += size
                    break
            else:
                at += 1
        return sorted(found, key=lambda item: item[1])

    def _first_start(self, line):
        """Where the first match of the pattern in ``line`` can start, at
        the earliest, or None for a line that cannot hold a match.
        """
        hit = self._quick_check.search(line)
        if hit is None:
            return None
        return max(hit.start() - self.LEAD, 0)

    def _mac_items(self, line, first):
        """The text and position of every MAC address in ``line``, in
        order: what the pattern matches, without the hardware type before
        it if it has one, or, where the match is the start of a long run,
        what that run holds.

        :param first:   Where to start looking, from ``_first_start()``
        :type first:    ``int``
        """
        found = []
        at = first
        while True:
            match = self.regex_pattern.search(line, at)
            if match is None:
                break
            at = match.end()
            text = self.reduce_mac_match(match.group(1))
            start = line.index(text, match.start(1))
            run = LONG_RUN.match(line, start)
            if run:
                found.extend(self._long_run_items(
                    run.group(), start, line.endswith('MAC=', 0, start)))
                # the rest of the run is dealt with
                at = max(at, run.end())
                continue
            typed = TYPED_MAC.fullmatch(text)
            if typed:
                start += typed.start(1)
                text = typed.group(1)
            elif len(text) == SEVEN_OCTETS and line[start - 1:start].isalpha():
                # the end of a word, as 'ed' of 'Wired_', is no octet
                start += 3
                text = text[3:]
            found.append((text, start))
        return found

    def _key(self, text):
        """The key the map stores ``text``, a match of the pattern, as, and
        the separator its value is written back with if it is not stored as
        written: a 64-bit address in four groups of four digits is stored
        as its octets, unless the map holds it as written, as a mapping
        file of an earlier version may.
        """
        quad = QUAD.fullmatch(text)
        if quad is None or self.mapping.known(text) is not None:
            return text, None
        return colons(''.join(quad.group(1, 3, 4, 5))), quad.group(2)

    def prepare_lookups(self):
        self.mapping.bare_values()
        self.mapping.guid_values()

    def _parse_known_forms(self, line):
        found = []
        written = bare_macs(line)
        if written:
            bare = self.mapping.bare_values()
            for start, end, digits in written:
                fake = bare.get(digits.lower())
                if fake is None or self.mapping.taken_as_fake(colons(digits)):
                    continue
                if end - start == 14:
                    fake = f"{fake[:4]}.{fake[4:8]}.{fake[8:]}"
                found.append((start, end, as_written(fake, digits)))
        guids = self.mapping.guid_values()
        for match in GUID_DIGITS.finditer(line) if guids else ():
            digits = match.group(1)
            fake = guids.get(digits.lower())
            if fake is None or self.mapping.taken_as_fake(colons(digits)):
                continue
            found.append((match.start(1), match.end(1),
                          as_written(fake, digits)))
        for start, end, forms in socket_addresses(line):
            for address, swapped in forms:
                mac = eui64_mac(address.compressed)
                fake = (None if mac is None or self.mapping.taken_as_fake(mac)
                        else self.mapping.known(mac))
                if fake is not None:
                    found.append((start, end, socket_form(
                        with_eui64(address.compressed, fake), swapped)))
                    break
        found.extend(self._flow_macs(line))
        found.extend(self._after_hex_words(line))
        return self._put_values(line, found)

    def _flow_macs(self, line):
        """The ``(start, end, value)`` of each address the map knows that
        an Open vSwitch flow loads, see FLOW_MAC, written as the flow
        writes it."""
        if '0x' not in line:
            return []
        found = []
        for match in FLOW_MAC.finditer(line):
            digits = match.group(1).zfill(12)
            fake = self.mapping.bare_values().get(digits)
            if fake is not None and \
                    not self.mapping.taken_as_fake(colons(digits)):
                found.append((match.start(1), match.end(1),
                              fake.lstrip('0') or '0'))
        return found

    def _after_hex_words(self, line):
        """The ``(start, end, value)`` of each address the map knows that
        stands after a word of hex digits, see AFTER_HEX_WORD, written with
        the separators and case it has."""
        if not self._may_match(line):
            return []
        found = []
        for match in AFTER_HEX_WORD.finditer(line):
            written = match.group(1)
            digits = ''.join(written[at:at + 2]
                             for at in range(0, len(written), 3))
            fake = self.mapping.bare_values().get(digits.lower())
            if fake is None or self.mapping.taken_as_fake(colons(digits)):
                continue
            value = ''.join(fake[2 * octet:2 * octet + 2] +
                            written[3 * octet + 2:3 * octet + 3]
                            for octet in range(6))
            found.append((match.start(1), match.end(1),
                          as_written(value, written)))
        return found

    def _parse_known_name(self, name):
        name, count = self._parse_known_forms(name)
        if ':' not in name:
            return name, count
        found = []
        for match in NAME_RUN.finditer(name):
            if self.mapping.taken_as_fake(match.group()):
                continue
            fake = self.mapping.known(match.group())
            if fake is not None:
                found.append((match.start(), match.end(), fake))
        name, more = self._put_values(name, found)
        return name, count + more

    def _may_match(self, line):
        return self._quick_check.search(line) is not None

    def _pattern_texts(self, line):
        """The text and start of each MAC address the pattern finds in
        ``line``, for both passes"""
        first = self._first_start(line)
        return [] if first is None else self._mac_items(line, first)

    def _scan_pattern(self, line):
        found = []
        for text, start in self._pattern_texts(line):
            if self._taken_as_fake(text):
                continue
            item = self.mapping.candidate(self._key(text)[0])
            if item is not None:
                found.append((item, start))
        return found

    def _replace_pattern(self, line):
        count = 0
        found = []
        for text, start in self._pattern_texts(line):
            end = start + len(text)
            if self._is_written(start, end):
                continue
            count += 1
            if self._taken_as_fake(text):
                continue
            key, sep = self._key(text)
            new_match = self.mapping.get(key)
            # an item the map has no value for comes back as the map
            # stores it, in lower case
            if new_match in (key, self.mapping.normalize(key)):
                continue
            if sep:
                new_match = _quads(new_match, sep)
            # replaced where it stands, and nowhere else in the line
            found.append((start, end, new_match))
        return self._put_values(line, found)[0], count

    def _taken_as_fake(self, text):
        """Whether the MAC ``text`` is taken for a value: in an archive
        sos clean has cleaned before, every address that starts as the
        values do, see ``SoSMap.taken_as_fake()``."""
        return self.mapping.values_real is False and \
            text.startswith(self.obfuscated_patterns)
