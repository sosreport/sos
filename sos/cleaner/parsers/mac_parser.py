# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.codecs.mac import as_written, colons, held_spans
from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings import ADDRESS_ESCAPE
from sos.cleaner.mappings.mac_map import SoSMacMap


# not right after a hex digit, unless it ends an escape, as rsyslog's '#012'
NO_DIGIT = rf'(?:(?<![0-9a-fA-F])|{ADDRESS_ESCAPE})'
# not inside a longer run of hex groups, such as a time stamp written
# 2021-04-23-10-53-02-00: not right after a hex digit, nor after a whole
# group of one to four hex digits and a separator. A group after a digit
# and '.' ends an IPv4 address or a version, and one after ':' that '-' or
# '_' follows ends an IPv6 address, glued to what follows as in
# '10.0.0.5-52:54:00:...': neither is part of such a run. The lookbehinds
# are tried only where an octet and a separator follow
RUN_START = rf'(?=[0-9a-fA-F]{{2}}[:\-_]){NO_DIGIT}' + ''.join(
    rf'(?<!(?<![0-9]\.)\b[0-9a-fA-F]{{{width}}}:)'
    rf'(?<!(?<![0-9]\.)(?<!:)\b[0-9a-fA-F]{{{width}}}[\-_])'
    for width in range(1, 5)
)
# not after two hex digits and a colon, the end of a longer run, unless
# they end an IPv4 address's octet, as in '203.0.113.250:52:54:00:aa:bb:cc'
NOT_AFTER_PAIR = r'(?<!(?<![0-9]\.)(?<![0-9]\.[0-9])[0-9a-fA-F]{2}:)'
# aa:bb:cc:fe:ff:dd:ee:ff
IPV6_REG_8HEX = (
    rf'({NOT_AFTER_PAIR}(?<!::)(?:[^:|0-9a-fA-F-])?' + RUN_START +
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
    rf'({NOT_AFTER_PAIR}(?<!::)'
    r'(?:([^:\-0-9a-fA-F])?' + RUN_START +
    r'(?:([0-9a-fA-F]{2}([:\-\_])){5,6}(?:[0-9a-fA-F]{2}))'
    r'(?![0-9a-fA-F])))'
)

# nine octets or more: longer than any MAC address. Such a run is a DHCPv6
# DUID, an InfiniBand hardware address, a key fingerprint or a line of a
# certificate's hex dump, and is never cut to the length of a MAC, whatever
# separates its octets
LONG_RUN = re.compile(
    NO_DIGIT + r'(?<![0-9a-fA-F]{2}[:\-_])(?<!::)'
    r'(?:[0-9a-fA-F]{2}[:\-_]){8,}[0-9a-fA-F]{2}(?![0-9a-fA-F])'
)
# a MAC address after the hardware type of Ethernet, as PXE and DHCP write
# it: 01-aa-bb-cc-dd-ee-ff
TYPED_MAC = re.compile(
    r'01[:\-_]((?:[0-9a-fA-F]{2}[:\-_]){5}[0-9a-fA-F]{2})'
)
# how many octets an address the map holds may have, longest first: a
# 64-bit address, a 48-bit one with an octet before it, a 48-bit one
KEY_OCTETS = (8, 7, 6)
# seven octets and their separators, as the pattern may match
SEVEN_OCTETS = 20
# the rest of an IPv4 address whose first octet ends such a run
IPV4_REST = re.compile(r'\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}(?![0-9])')
# a range of addresses, as oVirt's MacPoolRanges writes one, which is no
# long run: 52:54:00:77:bb:00-52:54:00:77:bb:ff; and its end, the hyphen
# and the second address
RANGE = re.compile(
    r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}-(?:[0-9a-fA-F]{2}:){5}'
    r'[0-9a-fA-F]{2}'
)
RANGE_END = re.compile(
    r'-((?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2})(?![0-9a-fA-F]|:[0-9a-fA-F])'
)
# a run of what a key is written with, in a name
NAME_RUN = re.compile(r'(?<![0-9a-zA-Z:])[0-9a-fA-F:]+(?![0-9a-zA-Z:])')
# a 64-bit address as four groups of four digits, as ibv_devinfo writes a
# GUID; it is stored as its eight octets, as IPoIB writes the GUID
QUAD = re.compile(r'([0-9a-fA-F]{4})([:-])([0-9a-fA-F]{4})\2([0-9a-fA-F]{4})'
                  r'\2([0-9a-fA-F]{4})')


# six octets, as a mask is written after a MAC
MASK_OCTETS = re.compile(r'[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}')


def _is_mask(text):
    """Whether ``text`` is six octets that a field is matched with as a
    mask: contiguous ones, or every bit but the group bit, as OpenFlow
    writes 'fe:ff:ff:ff:ff:ff'."""
    if not MASK_OCTETS.fullmatch(text):
        return False
    bits = int(text.replace(':', ''), 16)
    # the bits a mask of contiguous ones clears are its last ones: one more
    # than them is a power of two, which shares no bit with them
    zeros = ~bits & 0xffffffffffff
    return bits == 0xfeffffffffff or zeros & (zeros + 1) == 0


def _masked(line, text, start):
    """Whether ``text``, a MAC at ``start`` of ``line``, is a mask after a
    '/', see _is_mask(), or a value of an OUI alone, as OpenFlow and
    ebtables write 'fa:16:3e:00:00:00/ff:ff:ff:00:00:00', before one:
    neither names a host."""
    if line[start - 1:start] == '/' and _is_mask(text):
        return True
    end = start + len(text)
    return text.endswith(':00:00:00') and line[end:end + 1] == '/' and \
        _is_mask(line[end + 1:end + 18])


def _quads(value, sep):
    """The eight octets of ``value`` as four groups of four digits, joined
    by ``sep``."""
    digits = value.replace(':', '')
    return sep.join(digits[at:at + 4] for at in range(0, 16, 4))


def _iaid_write(line, start, value):
    """Where the MAC address at ``start`` in ``line`` ends a client
    identifier, see codecs.mac.CLIENT_ID, whose IAID is made of its last
    four octets, as dhclient makes one: ``(start, end, text)`` of the
    IAID, written from the last four octets of ``value``, the address's
    value, with the separators as written. Else None.
    """
    for before in (13, 9):
        begin = start - 3 * before
        run = LONG_RUN.match(line, begin) if begin >= 0 else None
        if run is None:
            continue
        octets = run.group().lower().replace('-', ':').replace('_', ':') \
            .split(':')
        if held_spans(octets) != (range(before, before + 6),) or \
                octets[1:5] != octets[-4:]:
            continue
        written = line[begin + 3:begin + 14]
        fake = value.split(':')[2:]
        iaid = ''.join(octet + written[3 * at + 2:3 * at + 3]
                       for at, octet in enumerate(fake))
        return begin + 3, begin + 14, as_written(iaid, written)
    return None


def _mixed(text):
    """Whether the octets of ``text`` are parted by more than one
    separator, as no address writes them.
    """
    return text[2] in ':-_' and len(set(text[2::3])) > 1


class SoSMacParser(SoSCleanerParser):
    """Handles parsing for MAC addresses"""

    name = 'MAC Parser'
    priority = 40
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
        held = held_spans(octets, frame)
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
            if run and not RANGE.fullmatch(run.group()):
                found.extend(self._long_run_items(
                    run.group(), start, line.endswith('MAC=', 0, start)))
                # the rest of the run is dealt with
                at = max(at, run.end())
                continue
            if len(text) == SEVEN_OCTETS + 3 and \
                    line[start - 1:start] == '.' and \
                    line[start - 2:start - 1].isdigit() and \
                    TYPED_MAC.fullmatch(text[3:]):
                # an IPv4 address's last octet, then a client id
                start += 3
                text = text[3:]
            typed = TYPED_MAC.fullmatch(text)
            if typed:
                start += typed.start(1)
                text = typed.group(1)
            elif len(text) == SEVEN_OCTETS and not _mixed(text[3:]) and (
                    line[start - 1:start].isalpha() or
                    line[start - 1:start] == '.' and
                    line[start - 2:start - 1].isdigit()):
                # the end of a word, as 'ed' of 'Wired_', or of an address,
                # as '21' of '10.0.0.21-', is no octet
                start += 3
                text = text[3:]
            elif len(text) == SEVEN_OCTETS and (
                    text[17] != text[14] or text[18:].isdigit() and
                    IPV4_REST.match(line, start + SEVEN_OCTETS)):
                # the first octet of a range's second address, or of an
                # IPv4 address
                text = text[:17]
            if _mixed(text):
                continue
            found.append((text, start))
            end = RANGE_END.match(line, start + len(text))
            if text[2] == ':' and end:
                found.append((end.group(1), end.start(1)))
                at = max(at, end.end())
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

    def _parse_known_name(self, name):
        if ':' not in name:
            return 0
        found = []
        for match in NAME_RUN.finditer(name):
            if self.mapping.taken_as_fake(match.group()):
                continue
            fake = self.mapping.known(match.group())
            if fake is not None:
                found.append((match.start(), match.end(), fake))
        return self._claim_outside(name, found)

    def _may_match(self, line):
        return self._quick_check.search(line) is not None

    def _pattern_texts(self, line):
        """The text and start of each MAC address the pattern finds in
        ``line``, for both passes"""
        first = self._first_start(line)
        if first is None:
            return []
        found = self._mac_items(line, first)
        if '/' in line:
            found = [(text, start) for text, start in found
                     if not _masked(line, text, start)]
        return found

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
            if self._claimed(start, end):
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
            iaid = _iaid_write(line, start, new_match) \
                if start >= 27 and line[start - 1] in ':-_' else None
            if iaid is not None:
                found.append(iaid)
        self._claim(found)
        return count

    def _taken_as_fake(self, text):
        """Whether the MAC ``text`` is taken for a value: in an archive
        sos clean has cleaned before, every address that starts as the
        values do, see ``SoSMap.taken_as_fake()``."""
        return self.mapping.run_pass.values_real is False and \
            text.startswith(self.obfuscated_patterns)
