# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.mappings import SoSMap


class SoSMacMap(SoSMap):
    """Mapping store for MAC addresses

    MAC addresses added to this map will be broken into two halves, vendor and
    device like how MAC addresses are normally crafted. For the vendor hextets,
    obfuscation will take the form of 53:4f:53, or 'SOS' in hex. The following
    device hextets will be obfuscated by a series of suffixes starting from
    zeroes. For example a MAC address of '60:55:cb:4b:c9:27' may be obfuscated
    into '53:4f:53:00:00:1a' or similar.

    This map supports both 48-bit and 64-bit MAC addresses.

    48-bit address may take the form of either:

            MM:MM:MM:SS:SS:SS
            MM-MM-MM-SS-SS-SS

    For 64-bit addresses, the identifier injected by IPv6 standards is
    used in obfuscated returns. These addresses may take either of these forms:

        MM:MM:MM:FF:FE:SS:SS:SS
        MMMM:MMFF:FESS:SSSS

    All mapped mac addresses are converted to lower case.
    Dash delimited styles will be converted to colon-delimited style.
    """

    ignore_matches = [
        'ff:ff:ff:ff:ff:ff',
        '00:00:00:00:00:00'
    ]

    mac_template = '53:4f:53:%s:%s:%s'
    mac6_template = '53:4f:53:ff:fe:%s:%s:%s'
    mac6_quad_template = '534f:53ff:fe%s:%s%s'
    compile_regexes = False

    # the forms sanitize_item() handles, in the order it tries them: 64-bit
    # MM:MM:MM:FF:FE:SS:SS:SS, 64-bit MMMM:MMFF:FESS:SSSS, then 48-bit
    _mac6_re = re.compile('(([0-9a-fA-F]{2}:){7}[0-9a-fA-F]{2})')
    _mac6_quad_re = re.compile('(([0-9a-fA-F]{4}:){3}([0-9a-fA-F]){4})')
    _mac_re = re.compile('([0-9a-fA-F][:_]?){12}')

    def __init__(self, *args, **kwargs):
        self.ob_hextets_cnt = 0
        super().__init__(*args, **kwargs)

    def load_config(self, entries, section=None):
        """Continue the device hextet counter past the highest loaded value;
        every template ends in the three device hextets.
        """
        super().load_config(entries, section)
        for value in entries.values():
            digits = value.replace(':', '')
            try:
                self.ob_hextets_cnt = max(self.ob_hextets_cnt,
                                          int(digits[-6:], 16))
            except ValueError:
                continue

    def validate_item(self, item):
        return any(r.match(item) for r in
                   (self._mac6_re, self._mac6_quad_re, self._mac_re))

    @staticmethod
    def normalize(item):
        """The form a match is stored and looked up in."""
        return item.replace('-', ':').lower().strip('=.,').strip()

    def add(self, item):
        return super().add(self.normalize(item))

    def get(self, item):
        return super().get(self.normalize(item))

    def candidate(self, item):
        return super().candidate(self.normalize(item))

    def sanitize_item(self, item):
        """Obfuscate the device hextets, and append those to our 'vendor'
        hextet
        """
        hexdigits = "0123456789abcdef"
        self.ob_hextets_cnt += 1
        # we need to convert the counter to a triple of double hex-digits
        hextets = [
            self.ob_hextets_cnt >> 16,
            (self.ob_hextets_cnt >> 8) % 256,
            self.ob_hextets_cnt % 256
        ]
        hextets = tuple(f'{hexdigits[i//16]}{hexdigits[i % 16]}'
                        for i in hextets)

        # match 64-bit IPv6 MAC addresses matching MM:MM:MM:FF:FE:SS:SS:SS
        if self._mac6_re.match(item):
            return self.mac6_template % hextets
        # match 64-bit IPv6 MAC addresses matching MMMM:MMFF:FESS:SSSS
        if self._mac6_quad_re.match(item):
            return self.mac6_quad_template % hextets
        # match 48-bit IPv4 MAC addresses
        if self._mac_re.match(item):
            return self.mac_template % hextets
        return None
