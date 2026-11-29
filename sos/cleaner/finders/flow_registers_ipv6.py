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

# an Open vSwitch flow's 128-bit register as it holds an address, in hex
# without its leading zeros: matched, as 'xxreg0=0x20010db8...0009', with
# or without a mask, or set or loaded, whole, as 'set_field:0x2001...->
# xxreg1' or 'load:0x2001...->NXM_NX_XXREG0[]', or by its upper or lower
# 64 bits, as 'load:0x20010db800770013->NXM_NX_XXREG0[64..127]' and
# 'load:0x9->NXM_NX_XXREG0[0..63]'
# an Open vSwitch flow's 128-bit register as it holds an address, in hex
# without its leading zeros: matched, as 'xxreg0=0x20010db8...0009', with
# or without a mask, or set or loaded, whole, as 'set_field:0x2001...->
# xxreg1' or 'load:0x2001...->NXM_NX_XXREG0[]', or by its upper or lower
# 64 bits, as 'load:0x20010db800770013->NXM_NX_XXREG0[64..127]' and
# 'load:0x9->NXM_NX_XXREG0[0..63]'
_XXREG_MATCH = re.compile(
    r'\bxxreg[0-3]=0x([0-9a-f]{1,32})(?:/0x([0-9a-f]{1,32}))?'
    r'(?![0-9a-zA-Z])')
_XXREG_LOAD = re.compile(
    r'\b(?:load|set_field):0x([0-9a-f]{1,32})(?:/0x([0-9a-f]{1,32}))?->'
    r'(?:NXM_NX_XXREG|xxreg)([0-3])(?:\[(0\.\.127|64\.\.127|0\.\.63)?\])?'
    r'(?![\w\[])')
_UPPER, _LOWER = '64..127', '0..63'
_HALF = (1 << 64) - 1


class FlowRegistersIPv6(Finder):
    """The IPv6 addresses an Open vSwitch flow writes in a 128-bit register,
    see _XXREG_MATCH and _XXREG_LOAD, where the map knows them, written as
    the flow writes them. A register holds other numbers as well, so none
    is given a value here. The upper 64 bits loaded alone are the /64 they
    start; with the lower 64 bits of the same register loaded on the line
    too, before or after, they are the address both make, and both are
    written from its value.
    """

    map_file_key = 'ipv6_map'
    priority = 95
    gives_values = False
    in_names = False

    def resolve(self, line, claimed):
        if 'xxreg' not in line and 'XXREG' not in line:
            return []
        found = []
        for match in _XXREG_MATCH.finditer(line):
            if not claimed(match.start(1), match.end(1)):
                found.extend(self._known_register(match))
        salami = {}
        for match in _XXREG_LOAD.finditer(line):
            if claimed(match.start(1), match.end(1)):
                continue
            part = match.group(4)
            if part not in (_UPPER, _LOWER):
                found.extend(self._known_register(match))
                continue
            held = salami.setdefault(match.group(3), {})
            if part in held:
                found.extend(self._known_half(held.pop(part)))
            held[part] = match
            if len(held) == 2:
                found.extend(self._known_halves(held.pop(_UPPER),
                                                held.pop(_LOWER)))
        for held in salami.values():
            for match in held.values():
                found.extend(self._known_half(match))
        return found

    def _register_value(self, item):
        """The value of ``item``, an address or a network, as an integer,
        if the map knows it."""
        if self.mapping.taken_as_fake(item):
            return None
        value = self.mapping.known(item)
        if value is None:
            return None
        return int(ipaddress.IPv6Interface(value).ip)

    def _known_register(self, match):
        """The ``(start, end, value)`` of a whole register's address, or of
        the network a prefix mask after it makes, if the map knows it."""
        number = int(match.group(1), 16)
        items = [ipaddress.IPv6Address(number).compressed]
        if match.group(2) is not None:
            mask = int(match.group(2), 16)
            plen = 128 - (~mask & ((1 << 128) - 1)).bit_length()
            if mask >> 128 == 0 and mask == ((1 << plen) - 1) << (128 - plen):
                items.insert(0, ipaddress.IPv6Network(
                    (number, plen), strict=False).compressed)
        for item in items:
            value = self._register_value(item)
            if value is not None:
                return [(match.start(1), match.end(1), f"{value:x}")]
        return []

    def _known_half(self, match):
        """The ``(start, end, value)`` of the upper 64 bits of a register
        loaded alone, as the /64 they start, if the map knows it. The
        lower 64 bits alone cannot be told from any other number."""
        if match.group(4) != _UPPER or len(match.group(1)) > 16:
            return []
        network = ipaddress.IPv6Network((int(match.group(1), 16) << 64, 64))
        value = self._register_value(network.compressed)
        if value is None:
            return []
        return [(match.start(1), match.end(1), f"{value >> 64:x}")]

    def _known_halves(self, upper, lower):
        """The ``(start, end, value)`` of both halves of a register loaded
        on one line, from the value of the address they make, if the map
        knows it, else of the upper half alone, see ``_known_half()``. A
        host whose value is no address of its /64's value keeps its own
        upper bits."""
        if len(upper.group(1)) > 16 or len(lower.group(1)) > 16:
            return []
        whole = int(upper.group(1), 16) << 64 | int(lower.group(1), 16)
        value = self._register_value(ipaddress.IPv6Address(whole).compressed)
        if value is None:
            return self._known_half(upper)
        return [(upper.start(1), upper.end(1), f"{value >> 64:x}"),
                (lower.start(1), lower.end(1), f"{value & _HALF:x}")]

# vim: set et ts=4 sw=4 :
