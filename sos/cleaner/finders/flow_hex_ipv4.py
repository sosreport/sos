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

# an Open vSwitch flow's register, matched or loaded, as 'reg1=0xac1e000a'
# and 'load:0xa80020f->NXM_NX_XXREG0[96..127]': a number in hex without its
# leading zeros, which from 1.0.0.0 up is seven or eight digits. A 64 or
# 128-bit register holds one in a 32-bit slice of its own: loaded into it
# whole or by half, as an IPv6 address's lower 64 bits are,
# 'load:0xa4d0d09->NXM_NX_XXREG0[0..63]', it is the IPv6 finder's
# an Open vSwitch flow's register, matched or loaded, as 'reg1=0xac1e000a'
# and 'load:0xa80020f->NXM_NX_XXREG0[96..127]': a number in hex without its
# leading zeros, which from 1.0.0.0 up is seven or eight digits. A 64 or
# 128-bit register holds one in a 32-bit slice of its own: loaded into it
# whole or by half, as an IPv6 address's lower 64 bits are,
# 'load:0xa4d0d09->NXM_NX_XXREG0[0..63]', it is FlowRegistersIPv6's
_FLOW_HEX = re.compile(
    r'(?:\breg[0-9]+=|\b(?:load|set_field):)0x([0-9a-f]{7,8})(?![0-9a-zA-Z])'
    r'(?!->(?:NXM_NX_XX?REG|xx?reg)[0-9]+'
    r'(?!\[(?:0\.\.31|32\.\.63|64\.\.95|96\.\.127)\]))')


class FlowHexIPv4(Finder):
    """The IPv4 addresses an Open vSwitch flow writes as a register value,
    see _FLOW_HEX, where the map knows them, written as the flow writes
    them. A register holds other numbers as well, so such a value is never
    given one here.
    """

    map_file_key = 'ip_map'
    priority = 80
    gives_values = False
    in_names = False

    def prepare(self):
        self.mapping.hex_values()

    def find(self, line):
        if '0x' not in line:
            return []
        return [(match.start(1), match.end(1),
                 dotted(match.group(1).upper().zfill(8)))
                for match in _FLOW_HEX.finditer(line)]

    def known(self, item):
        digits = bytes(int(part) for part in item.split('.')).hex().upper()
        return self.mapping.hex_values()[0].get(digits)

    def write(self, value, written, how=None):
        return f"{int(value, 16):x}"

# vim: set et ts=4 sw=4 :
