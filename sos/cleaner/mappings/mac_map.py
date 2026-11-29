# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import collections
import itertools
import re

from sos.cleaner.mappings import SoSMap

# a 48-bit address as the map stores it
_SIX_OCTETS = re.compile(r'[0-9a-f]{2}(?:[:_][0-9a-f]{2}){5}')
# the group of an IPv6 solicited-node address: 33:33:ff, then the last
# three octets of the address, as of the MAC address it was formed from
SOLICITED_GROUP = '33:33:ff:'
# a 64-bit address as the map stores it
_EIGHT_OCTETS = re.compile(r'[0-9a-f]{2}(?::[0-9a-f]{2}){7}')


def solicited_group(item, _kind=None):
    """Whether ``item`` is the group of a solicited-node address, for the
    allocation steps: such a group is given its value after the addresses
    it may be the group of, see ``SoSMacMap._solicited_value()``."""
    return item.startswith(SOLICITED_GROUP)


def no_solicited_group(item, _kind=None):
    """Whether ``item`` is any address but a solicited-node group."""
    return not solicited_group(item)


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
        '00:00:00:00:00:00',
        # the groups of IPv4 and IPv6 multicast addresses, which name no
        # host, apart from IPv6 solicited-node groups, and the groups IEEE
        # reserves, as LLDP's and STP's
        r'01:00:5e:',
        r'33:33:(?!ff:)',
        r'01:80:c2:',
        # the group bit alone, as OpenFlow matches every group with it, and
        # VRRP's virtual routers, for IPv4 and IPv6, which name no host
        r'01:00:00:00:00:00',
        r'00:00:5e:00:0[12]:',
        # the link-local subnet prefix of an InfiniBand port, as rdma link
        # show gives it, which IPoIB addresses hold
        r'fe:80:00:00:00:00:00:00$',
    ]

    mac_template = '53:4f:53:%s:%s:%s'
    mac6_template = '53:4f:53:ff:fe:%s:%s:%s'
    mac6_quad_template = '534f:53ff:fe%s:%s%s'
    # as the parser takes them, see SoSMacParser.obfuscated_patterns: the
    # first octet, 0x53, has the group bit set, so no real host's starts so
    _value_re = re.compile(r'^(?:53:4f:53|534f:53)')
    compile_regexes = False
    # after the address and host maps, by where each was first seen
    allocation_steps = ((70, no_solicited_group, None),
                        (75, solicited_group, None))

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

    def ignore_item(self, item):
        """An address written with underscores is ignored as the one with
        colons is, as a group is; it is stored as it is written."""
        return super().ignore_item(item) or \
            ('_' in item and super().ignore_item(item.replace('_', ':')))

    @staticmethod
    def normalize(item):
        """The form a match is stored and looked up in."""
        return item.replace('-', ':').lower().strip('=.,').strip()

    def form_key(self, text):
        """As ``SoSMap.form_key()``, with any separator a ':', as an
        address written with underscores is stored as it is written."""
        return self.normalize(text).replace('_', ':')

    def add(self, item):
        return super().add(self.normalize(item))

    def get(self, item):
        return super().get(self.normalize(item))

    def candidate(self, item):
        return super().candidate(self.normalize(item))

    def known(self, item):
        return self.dataset.get(self.normalize(item))

    def bare_values(self):
        """The 48-bit addresses the map knows, real to fake, as 12 hex
        digits in lower case with no separators; the value of the form
        with colons where two forms of one address have values.

        :rtype: ``dict``
        """
        return self.lookup_table('bare', self._bare_table)

    def _bare_table(self):
        table = {}
        for real, fake in sorted(self.dataset.items(),
                                 key=lambda item: ':' not in item[0]):
            if _SIX_OCTETS.fullmatch(real) and _SIX_OCTETS.fullmatch(fake):
                table.setdefault(re.sub('[:_]', '', real),
                                 re.sub('[:_]', '', fake))
        return table

    def iaid_values(self):
        """The last four octets of each 48-bit address the map knows, real
        to fake, as 8 hex digits in lower case: dhclient makes the IAID of
        an interface's DHCPv6 lease of them. Four that two addresses end
        with are those of the first address's value, in order.

        :rtype: ``dict``
        """
        return self.lookup_table('iaid', self._iaid_table)

    def _iaid_table(self):
        table = {}
        for real, fake in sorted(self.bare_values().items()):
            table.setdefault(real[4:], fake[4:])
        return table

    def shared_iaids(self):
        """The last four octets, as in ``iaid_values()``, that more than
        one 48-bit address the map knows ends with.

        :rtype: ``frozenset``
        """
        return self.lookup_table('shared_iaids', self._shared_iaids)

    def _shared_iaids(self):
        ends = collections.Counter(real[4:] for real in self.bare_values())
        return frozenset(end for end, count in ends.items() if count > 1)

    def guid_values(self):
        """The 64-bit addresses the map knows, real to fake, as 16 hex
        digits in lower case with no separators: GUIDs, as they are written
        apart from IPoIB's hardware address.

        :rtype: ``dict``
        """
        return self.lookup_table('guid', self._guid_table)

    def _guid_table(self):
        return {real.replace(':', ''): fake.replace(':', '')
                for real, fake in self.dataset.items()
                if _EIGHT_OCTETS.fullmatch(real)
                and _EIGHT_OCTETS.fullmatch(fake)}

    def _solicited_value(self, item):
        """The value of ``item``, if it is the group of the solicited-node
        address of an address formed from a MAC address the map knows, one
        that ends in the same three octets: the group formed from that
        address's value. None for any other item, and for a group whose
        value would not be free.
        """
        if not item.startswith(SOLICITED_GROUP) or \
                not _SIX_OCTETS.fullmatch(item):
            return None
        for real, fake in self.dataset.items():
            if real.replace('_', ':')[-8:] == item[-8:] and \
                    _SIX_OCTETS.fullmatch(real) and \
                    not real.startswith(SOLICITED_GROUP):
                value = SOLICITED_GROUP + fake[-8:]
                return value if self.value_free(value) else None
        return None

    def sanitize_item(self, item):
        """Obfuscate the device hextets, and append those to our 'vendor'
        hextet: the next count no value has, and past ff:ff:ff the first
        free one from the start, as a loaded value may have moved the
        counter there.
        """
        group = self._solicited_value(item)
        if group is not None:
            return group
        # match 64-bit IPv6 MAC addresses matching MM:MM:MM:FF:FE:SS:SS:SS
        if self._mac6_re.match(item):
            template = self.mac6_template
        # match 64-bit IPv6 MAC addresses matching MMMM:MMFF:FESS:SSSS
        elif self._mac6_quad_re.match(item):
            template = self.mac6_quad_template
        # match 48-bit IPv4 MAC addresses
        elif self._mac_re.match(item):
            template = self.mac_template
        else:
            return None
        for count in itertools.chain(range(self.ob_hextets_cnt + 1, 1 << 24),
                                     range(1, self.ob_hextets_cnt + 1)):
            # the counter as a triple of double hex-digits
            value = template % (f"{count >> 16:02x}",
                                f"{(count >> 8) % 256:02x}",
                                f"{count % 256:02x}")
            if self.value_free(value):
                self.ob_hextets_cnt = count
                return value
        raise ValueError('no device hextets left for an obfuscated MAC')
