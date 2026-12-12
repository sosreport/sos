# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
import re

from sos.cleaner.finders import Finder

# a client identifier or DUID in an ISC lease file, as a quoted string
# with each unprintable byte in octal: 'uid "\001RT\000wr\001";'. An
# escape is three octal digits or one other character, never both
QUOTED_ID = re.compile(
    r'(?<![\w-])(uid|default-duid|server-duid|client-id|ia-(?:na|ta|pd))\s+'
    r'"((?:\\[0-7]{3}|\\[^0-7]|[^"\\])+)"'
)
# one byte of such a string
_BYTE = re.compile(r'\\([0-7]{3})|\\(.)|([^\\])', re.S)
# the layouts that hold a MAC address, by the number of bytes: the hardware
# type of Ethernet then the address; a DUID of type 1 or 3 for Ethernet;
# a client identifier of 'ff', an IAID and such a DUID. Each gives the
# bytes that mark it and where, where the address is, and where the IAID
# is, if it has one
_LAYOUTS = {
    7: (b'\x01', 0, 1, None),
    14: (b'\x00\x01\x00\x01', 0, 8, None),
    10: (b'\x00\x03\x00\x01', 0, 4, None),
    19: (b'\x00\x01\x00\x01', 5, 13, 1),
    15: (b'\x00\x03\x00\x01', 5, 9, 1),
}
# those of an identity association in dhcpd6.leases, 'ia-na': an IAID, then
# the client's DUID
_IA_LAYOUTS = {
    18: (b'\x00\x01\x00\x01', 4, 12, 0),
    14: (b'\x00\x03\x00\x01', 4, 8, 0),
}


def quoted_bytes(text):
    """The bytes of ``text``, a string as an ISC lease file quotes one,
    each with where it is written in ``text``.

    :rtype: ``list`` of ``(int, start, end)``
    """
    found = []
    for razor in _BYTE.finditer(text):
        octal, escaped, plain = razor.groups()
        byte = int(octal, 8) if octal else ord(escaped or plain)
        if byte > 0xff:
            return []
        found.append((byte, razor.start(), razor.end()))
    return found


def quoted(data):
    """``data`` as an ISC lease file quotes it: a printable byte as it is,
    a quote and a backslash after a backslash, any other byte in octal."""
    written = []
    for byte in data:
        if byte in b'"\\':
            written.append('\\' + chr(byte))
        elif 0x20 <= byte < 0x7f:
            written.append(chr(byte))
        else:
            written.append(f'\\{byte:03o}')
    return ''.join(written)


class OctalClientIDs(Finder):
    """A MAC address in a client identifier or DUID that ISC dhcpd and
    dhclient write as a quoted string, see QUOTED_ID, where its bytes have
    a layout that holds one, see _LAYOUTS, and in an identity association
    _IA_LAYOUTS. It gives them values in DHCP lease files, where a server's
    lease of an IPv6 address writes its client's MAC nowhere else, and
    replaces them where else they are known. The value is written in the
    same quoting. An IAID made of the address's last four bytes, as
    dhclient makes one, is written from the value's.
    """

    map_file_key = 'mac_map'
    priority = 70
    files = re.compile(r'(?:.*/)?[^/]+\.leases?$')
    looked_up_elsewhere = True

    def find(self, line):
        # each keyword of QUOTED_ID holds 'uid', 'client-id' or 'ia-'
        if '"' not in line or ('uid' not in line and 'client-id' not in line
                               and 'ia-' not in line):
            return []
        found = []
        for match in QUOTED_ID.finditer(line):
            data = quoted_bytes(match.group(2))
            layouts = _IA_LAYOUTS if match.group(1).startswith('ia-') \
                else _LAYOUTS
            layout = layouts.get(len(data))
            if layout is None:
                continue
            marks, where, first, iaid = layout
            if bytes(byte for byte, _, _ in
                     data[where:where + len(marks)]) != marks:
                continue
            mac = data[first:first + 6]
            item = ':'.join(f"{byte:02x}" for byte, _, _ in mac)
            start = match.start(2)
            if iaid is None or [byte for byte, _, _ in data[iaid:iaid + 4]] \
                    != [byte for byte, _, _ in mac[2:]]:
                found.append((start + mac[0][1], start + mac[-1][2], item))
                continue
            # from the IAID on, and where it and the address start in that
            begin = data[iaid][1]
            found.append((start + begin, start + mac[-1][2], item,
                          (data[iaid + 3][2] - begin, mac[0][1] - begin)))
        return found

    def write(self, value, written, how=None):
        """The value's bytes, quoted as the string is, after the last four
        as the IAID where ``how`` gives where the IAID ends in ``written``
        and the address starts."""
        fake = bytes.fromhex(value.replace(':', ''))
        if how is None:
            return quoted(fake)
        cereal, killer = how
        between = written[cereal:killer]
        return quoted(fake[2:]) + between + quoted(fake)

# vim: set et ts=4 sw=4 :
