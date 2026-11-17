# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings.mac_map import SoSMacMap


# aa:bb:cc:fe:ff:dd:ee:ff
IPV6_REG_8HEX = (
    r'((?<![0-9a-fA-F]{2}:)(?<!::)(?:[^:|-])?(?:[0-9a-fA-F]{2}(?::|-)){7}'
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
# aa:bb:cc:dd:ee:ff avoiding ipv6 substring matches
IPV4_REG = (
    r'((?<![0-9a-fA-F]{2}:)(?<!::)'
    r'(?:([^:\-])?(?:([0-9a-fA-F]{2}([:\-\_])){5,6}(?:[0-9a-fA-F]{2}))))'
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


class SoSMacParser(SoSCleanerParser):
    """Handles parsing for MAC addresses"""

    name = 'MAC Parser'
    # Cheap pre-filter: any two hex pairs separated by : - or _
    # All MAC formats (6-byte, 8-byte, 4-hex-quad) contain this substring.
    # False positives are fine — the full regex rejects them.
    _quick_check = re.compile(r'[0-9a-fA-F]{2}[:\-_][0-9a-fA-F]{2}')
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
        # every octet is two digits and a separator, three characters
        octets = run.lower().replace('-', ':').replace('_', ':').split(':')
        held = self._held(octets, frame)
        found = [(run[3 * span.start:3 * span.stop - 1],
                  offset + 3 * span.start) for span in held]
        at = 0
        while at + KEY_OCTETS[-1] <= len(octets):
            for size in KEY_OCTETS:
                if at + size > len(octets) or \
                        any(at < span.stop and at + size > span.start
                            for span in held):
                    # past the end, or into an address the layout holds
                    continue
                text = run[3 * at:3 * (at + size) - 1]
                if self.mapping.normalize(text) in self.mapping.dataset:
                    found.append((text, offset + 3 * at))
                    at += size
                    break
            else:
                at += 1
        return sorted(found, key=lambda item: item[1])

    def _mac_items(self, line):
        """The text and position of every MAC address in ``line``, in
        order: what the pattern matches, without the hardware type before
        it if it has one, or, where the match is the start of a long run,
        what that run holds.
        """
        found = []
        run_end = 0
        for match in self.regex_pattern.finditer(line):
            text = self.reduce_mac_match(match.group(1))
            start = line.index(text, match.start(1))
            if start < run_end:
                # more of the long run already dealt with
                continue
            run = LONG_RUN.match(line, start)
            if run:
                found.extend(self._long_run_items(
                    run.group(), start, line.endswith('MAC=', 0, start)))
                run_end = run.end()
                continue
            typed = TYPED_MAC.fullmatch(text)
            if typed:
                start += typed.start(1)
                text = typed.group(1)
            found.append((text, start))
        return found

    def scan_line(self, line):
        if not self._quick_check.search(line):
            return []
        found = []
        for text, start in self._mac_items(line):
            if text.startswith(self.obfuscated_patterns):
                continue
            item = self.mapping.candidate(text)
            if item is not None:
                found.append((item, start))
        return found

    def _parse_line(self, line):
        count = 0
        if not self._quick_check.search(line):
            return line, count
        pieces = []
        done = 0
        for text, start in self._mac_items(line):
            count += 1
            if text.startswith(self.obfuscated_patterns):
                # avoid double scrubbing
                continue
            new_match = self.mapping.get(text)
            if new_match == text:
                continue
            # replaced where it stands, and nowhere else in the line
            pieces.append(line[done:start])
            pieces.append(new_match)
            done = start + len(text)
        if pieces:
            pieces.append(line[done:])
            line = ''.join(pieces)
        return line, count
