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
from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.codecs.ip import (dotted, reverse_items,
                                   reverse_value, short_networks,
                                   u32_matches)
from sos.cleaner.mappings import ADDRESS_ESCAPE
from sos.cleaner.mappings.ip_map import SoSIPMap

# /proc/net/route: the interface, then the destination and the gateway,
# each 8 hex digits in the host's byte order
_ROUTE = re.compile(r'^[^\t]+\t([0-9A-F]{8})\t([0-9A-F]{8})\t[0-9A-F]{4}\t')
# /proc/net/tcp, udp, raw, udplite and their IPv6 counterparts: the slot,
# then the local and the remote address, each with its port. An IPv6 table
# writes 32 digits, a 32-bit word at a time in the host's byte order
_SOCKET = re.compile(
    r'^\s*\d+: ([0-9A-F]{8}|[0-9A-F]{32}):[0-9A-F]{4} '
    r'([0-9A-F]{8}|[0-9A-F]{32}):[0-9A-F]{4} '
)
# how an IPv6 table writes an IPv4 client of an IPv6 socket, ::ffff: and
# then the address, as the first 24 digits on a little and a big endian
# host
_MAPPED = {'0000000000000000FFFF0000': 'little',
           '00000000000000000000FFFF': 'big'}
# /proc/net/ip_vs: a virtual server, then each of its real servers, each
# address in network byte order with its port
_IPVS = re.compile(r'^(?:(?:TCP|UDP|SCTP)  |  -> )([0-9A-F]{8}):[0-9A-F]{4} ')
# /proc/net/ip_vs_conn: the client, the virtual and the real server
_IPVS_CONN = re.compile(
    r'^(?:TCP|UDP|SCTP) +([0-9A-F]{8}) [0-9A-F]{4} ([0-9A-F]{8}) [0-9A-F]{4} '
    r'([0-9A-F]{8}) [0-9A-F]{4} ')
# an Open vSwitch flow's register, matched or loaded, as 'reg1=0xac1e000a'
# and 'load:0xa80020f->NXM_NX_XXREG0[96..127]': a number in hex without its
# leading zeros, which from 1.0.0.0 up is seven or eight digits. A 64 or
# 128-bit register holds one in a 32-bit slice of its own: loaded into it
# whole or by half, as an IPv6 address's lower 64 bits are,
# 'load:0xa4d0d09->NXM_NX_XXREG0[0..63]', it is the IPv6 parser's
_FLOW_HEX = re.compile(
    r'(?:\breg[0-9]+=|\b(?:load|set_field):)0x([0-9a-f]{7,8})(?![0-9a-zA-Z])'
    r'(?!->(?:NXM_NX_XX?REG|xx?reg)[0-9]+'
    r'(?!\[(?:0\.\.31|32\.\.63|64\.\.95|96\.\.127)\]))')
# the end of a name for reverse DNS, this one or SoSIPv6Parser's, after an
# address the pattern took: it is no address there
_REVERSE_END = re.compile(r'(?:\.[0-9a-f])*\.(?:in-addr|ip6)\.arpa(?![\w-])',
                          re.IGNORECASE)
# a run of numbers joined by dots
_RUN = re.compile(r'[0-9]+(?:\.[0-9]+)*')
# what _run_kind() finds an address that starts a longer run to be
ADDRESS, LOOKUP, SKIP = 'address', 'lookup', 'skip'


def _run_kind(line, start):
    """What the address the IPv4 pattern took at ``start`` of ``line`` is,
    where it starts a run of five or more numbers that starts as an OID
    does: 0, 1 or 2, then, after 0 or 1, a number up to 39. An OID such as
    1.3.6.1.4.1.2021 holds no address there, but an address leads such a
    run where tcpdump writes it with its port, 2.3.4.5.51234, and where an
    RPC universal address gives its port in two bytes, 2.3.4.5.8.1.

    :returns:   None for any other run, else ADDRESS for an address and a
                port (a fifth and last number from 256 to 65535), LOOKUP
                for what may be an address and a port, or a universal
                address, and SKIP for what can only be an OID
    :rtype:     ``str`` or ``None``
    """
    # a number of 7 digits or more is above every limit here
    numbers = [int(part) if len(part) < 7 else 1000000
               for part in _RUN.match(line, start).group().split('.')]
    if len(numbers) < 5 or numbers[0] > 2 or \
            (numbers[0] < 2 and numbers[1] > 39):
        return None
    if max(numbers[:4]) > 255:
        return SKIP
    if len(numbers) == 5:
        if numbers[4] <= 255:
            return LOOKUP
        return ADDRESS if numbers[4] <= 65535 else SKIP
    if len(numbers) == 6 and max(numbers[4:]) <= 255:
        return LOOKUP
    return SKIP


def _hex_items(line):
    """The ``(start, digits, order)`` of each address ``line`` writes as 8
    hex digits, in a table or record that writes one so: ``order`` is
    'big' or 'little' where the table says, and None where it does not.
    """
    if line.startswith(('TCP', 'UDP', 'SCTP', '  -> ')):
        table = _IPVS.match(line) or _IPVS_CONN.match(line)
        if table is not None:
            return [(table.start(group), table.group(group), 'big')
                    for group in range(1, table.re.groups + 1)]
    if '\t' not in line and ': ' not in line[:12]:
        return []
    acid_burn = _ROUTE.match(line) or _SOCKET.match(line)
    if acid_burn is None:
        return []
    found = []
    for group in (1, 2):
        digits = acid_burn.group(group)
        start = acid_burn.start(group)
        order = None
        if len(digits) == 32:
            order = _MAPPED.get(digits[:24])
            if order is None:
                continue
            start += 24
            digits = digits[24:]
        found.append((start, digits, order))
    return found


class SoSIPParser(SoSCleanerParser):
    """Handles parsing for IP addresses"""

    name = 'IP Parser'
    # IPv4 with or without CIDR. The last octet ends where the digits do,
    # and a prefix length is 0 to 32 and ends there too: in '10.0.0.1/8080',
    # '10.0.0.1/99', '10.0.0.0/255.0.0.0' or '10.0.0.1/10.0.0.2' the slash
    # starts something else, and the address is taken on its own
    _address = (r'(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?!\d)'
                r'(?:\/(3[0-2]|[12]?[0-9])(?!\d|\.\d))?')
    # not after a digit or a dot, which would make it the tail of something
    # longer, nor after a hyphen, as in a package version, but where an
    # escape ends that ends in a digit, as rsyslog's '#012' does, and after
    # the '...' strongSwan writes between two ends, '10.0.0.1[CN=a]...'
    _start = rf'(?=[0-9])(?:(?<![-.\d])|(?<=\]\.\.\.)|{ADDRESS_ESCAPE})'
    regex_pattern = re.compile(rf'({_start}{_address})')
    # a range's end, after a hyphen, or the '..' OVN and '...' strongSwan
    # write
    _range_end = re.compile(rf'(?:-|\.{{2,3}})({_address})')
    # an address after a hyphen, as in host-10.0.0.1 or a cluster
    # resource's ip-10.0.0.1-instance, or after a dot that follows no
    # digit, as in a log rotated by date, log.10.0.0.1-20261125. The
    # pattern takes neither, as package versions are written so, and here
    # an address is looked up, never given a value; in a list of packages
    # not where a hyphen and a digit follow, as a release follows a version
    _known_after = re.compile(
        r'(?:(?<=-)|(?<=\.)(?<!\d\.))((?:[0-9]{1,3}\.){3}[0-9]{1,3})'
        r'(?:/([0-9]{1,2}))?(?![0-9])(?!\.[0-9])'
    )
    # an address after a label whose last part starts with a letter and
    # ends in a digit, and a dot, as in gluster's '<volume>.<host>.<brick>':
    # 'gv0.10.0.0.1.data-brick1-gv0'; not after 'pkg-1.' or 'neigh_1.',
    # where the number may start a longer run. Looked up alone too, as a
    # version may be written so
    _known_after_label = re.compile(
        r'(?<![\w.-])(?:[\w-]*[_-])?[A-Za-z][A-Za-z0-9]*[0-9]\.'
        r'((?:[0-9]{1,3}\.){3}[0-9]{1,3})(?:/([0-9]{1,2}))?'
        r'(?![0-9])(?!\.[0-9])'
    )
    _release = re.compile(r'-[0-9]')
    # a match written as a version: after a word that names one, as in
    # ethtool's 'version: 1.7.0.0-k-NAPI', 'firmware-version: 1.2.3.4' or
    # fwupd's '"Version" : "1.0.0.12"', or one a driver writes, as qede's
    # 'Storm FW 8.37.7.0' and 'mfw 8.37.7.0', bnxt_en's 'FW ver
    # 218.0.219.13' and '/pkg 21.85.21.92', mpt3sas's 'FWVersion(16.17.1.0)'
    # or dmidecode's 'Firmware Revision: 3.4.0.0', after a 'v', or before a
    # suffix a driver's version has. There an address is looked up, never
    # given a value, unless it is in a private network, see _never_versions.
    # 'fw', 'mfw' and 'storm' name one only as words of their own: 'edge-fw'
    # and 'upstream_fw' name hosts, while ibv_devinfo's 'fw_ver' names one
    _version_before = re.compile(
        r'(?:(?:(?<![a-zA-Z])(?:version|driver|firmware|revision|rev|ver)|'
        r'(?<![\w.-])(?:fw|mfw|storm))["\']?\s*[:=]?\s*["\']?|'
        r'[a-zA-Z]*version\(|/pkg\s+|(?<![\w.-])[vV])$', re.IGNORECASE)
    # a port after a match, or a slash and a number that is no prefix
    # length, as no version has
    _port_after = re.compile(r'[:/][0-9]')
    _version_after = re.compile(r'-(?:k|rc[0-9]*|NAPI)(?!\w)')
    # an RPM epoch after a package's name, before a match a release
    # follows, as a log writes 'iwl1000-firmware-1:39.31.5.1-119.fc34'
    _epoch = re.compile(r'(?<=[\w+])-[0-9]+:$')
    # the networks of hosts, which no vendor numbers a version in
    _never_versions = tuple(ipaddress.IPv4Network(net) for net in (
        '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10',
        '169.254.0.0/16'))
    # the networks of a /8 or /16 zone for reverse DNS that stays as it is
    # written, however the map knows the network, see _known_zones():
    # private and special-use ranges, whose zones resolvers name on every
    # host, as systemd-resolved's negative trust anchors '10.in-addr.arpa'
    # and '168.192.in-addr.arpa' do
    _kept_zones = tuple(ipaddress.IPv4Network(net) for net in (
        '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8',
        '169.254.0.0/16', '172.16.0.0/12', '192.168.0.0/16',
        '198.18.0.0/15'))
    # the address that ends an SNMP OID under internet, 1.3.6.1, as one
    # that indexes a table by address does: iso.3.6.1.2.1.4.20.1.1.10.0.0.1,
    # or with the name a MIB gives it, as snmpwalk writes it with the MIBs
    # loaded: IP-MIB::ipNetToMediaPhysAddress.2.10.0.0.1. It is looked up,
    # never given a value, as other OIDs end in four numbers too
    _oid_end = re.compile(
        r'(?:(?<![\w.])\.?(?:iso|1)\.3\.6\.1|::[a-zA-Z][\w-]*)'
        r'(?:\.[0-9]+)*\.'
        r'((?:[0-9]{1,3}\.){3}[0-9]{1,3})(?:/([0-9]{1,2}))?(?![.\d])'
    )
    # from its first dot on, an address has two groups of digits that
    # each end in a dot
    _quick_check = re.compile(r'\.[0-9]{1,3}\.[0-9]{1,3}\.')
    # an address that starts a run of five or six numbers, which
    # _run_kind() may find to be an address and its port
    _with_port = re.compile(
        rf'{_start}([012](?:\.[0-9]{{1,3}}){{3}})(?:\.[0-9]{{1,3}}){{1,2}}'
        r'(?![.\d])'
    )

    parser_skip_files = [
        # skip these as version numbers will frequently look like IP addresses
        # when using regex matching
        'installed-debs',
        'installed-rpms',
        'sos_commands/dpkg',
        'sos_commands/python/pip_list',
        'sos_commands/rpm',
        # their package lists; a repolist gives the repositories' addresses
        'sos_commands/yum/(?!.*repolist).*list.*',
        'sos_commands/dnf/(?!.*repolist).*list.*',
        'sos_commands/snappy/snap_list_--all',
        'sos_commands/vulkan/vulkaninfo',
        'etc/rhsm/facts/satellite.facts',
        # most dnf logs except for dnf.librepo.log that has no false positives
        r'var/log/dnf\.log.*',
        r'var/log/dnf\.rpm\.log.*',
        'var/log/.*packag.*',  # get 'packages' and 'packaging' logs
        '.*(version|release)(\\.txt)?$',  # obvious version files
    ]

    map_file_key = 'ip_map'
    map_class = SoSIPMap
    compile_regexes = False
    # each answer of the map parses the address, more than once
    remembers = True

    def _matches(self, line):
        matches = (match for match in
                   self._matches_with_range_ends(line, self._range_end)
                   if self._is_address(line, match)
                   and not self._is_version(line, match))
        if not self.in_skipped_file:
            return matches
        # the files skipped list packages: there, what a hyphen and a digit
        # follow is a version, followed by its release, even where a file
        # elsewhere took the same text for an address
        return (match for match in matches
                if not self._release.match(line, match.end(1)))

    @staticmethod
    def _is_address(line, match):
        """Whether ``match`` is an address to give a value to: not the
        start of a run of numbers that _run_kind() finds is an OID, or may
        be one, nor of a run of five numbers or more that starts with the
        last digit of a label."""
        after = line[match.end(1):match.end(1) + 1]
        if not after or after not in '.0123456789':
            return True
        if after == '.' and _REVERSE_END.match(line, match.end(1)):
            return False
        start = match.start(1)
        if start and line[start - 1].isalpha() and \
                _RUN.match(line, start).group().count('.') >= 4:
            # the digit ends a label, as the '3' of 'vol3.172.16.5.4.data'
            return False
        return _run_kind(line, start) in (None, ADDRESS)

    def _is_version(self, line, match):
        """Whether ``match`` is written as a version, see _version_before
        and _version_after, and may be one, see _never_versions."""
        start, end = match.start(1), match.end(1)
        if self._port_after.match(line, end):
            return False
        if self._version_after.match(line, end) is None and \
                self._version_before.search(
                    line, max(0, start - 64), start) is None and \
                not (self._release.match(line, end) and
                     self._epoch.search(line, max(0, start - 8), start)):
            return False
        try:
            address = ipaddress.IPv4Address(match.group(1).split('/')[0])
        except ValueError:
            return True
        return not any(address in net for net in self._never_versions)

    def _may_match(self, line):
        return self._quick_check.search(line) is not None

    def prepare_lookups(self):
        self.mapping.hex_values()

    def _parse_known_forms(self, line):
        found = (self._known_hex(line) + self._flow_hex(line) +
                 self._u32_hex(line) + self._known_zones(line) +
                 self._known_short(line))
        if self._may_match(line):
            for match in self._known_after.finditer(line):
                if not (self.in_skipped_file and
                        self._release.match(line, match.end())):
                    found.extend(self._known_address(match))
            for wipeout in self._known_after_label.finditer(line):
                found.extend(self._known_address(wipeout))
            if '.3.6.1.' in line or '::' in line:
                for match in self._oid_end.finditer(line):
                    found.extend(self._known_address(match))
            found.extend(self._known_with_port(line))
            for cereal in self.regex_pattern.finditer(line):
                if self._is_version(line, cereal):
                    found.extend(self._known_address(cereal))
        return self._put_outside(line, found)

    def _known_with_port(self, line):
        """The ``(start, end, value)`` of each address that starts a run
        _run_kind() finds may be an address and its port, if the map knows
        it: such a run may as well be an OID, so it is never given a value.
        """
        found = []
        for plague in self._with_port.finditer(line):
            address = plague.group(1)
            if (_run_kind(line, plague.start(1)) != LOOKUP
                    or self.mapping.taken_as_fake(address)):
                continue
            value = self.mapping.known(address)
            if value is not None:
                found.append((plague.start(1), plague.end(1), value))
        return found

    def _known_address(self, match):
        """The ``(start, end, value)`` of an address ``_known_after``, the
        OID's or the pattern matched, with its prefix length where the map
        knows it so, if the map knows it."""
        bare, plen = match.group(1).split('/')[0], match.group(2)
        if self.mapping.taken_as_fake(bare):
            return []
        if plen is not None:
            value = self.mapping.known(f"{bare}/{plen}")
            if value is not None:
                return [(match.start(1), match.end(), value)]
        value = self.mapping.known(bare)
        if value is None:
            return []
        return [(match.start(1), match.start(1) + len(bare), value)]

    def _known_hex(self, line):
        """The ``(start, end, value)`` of each address the kernel's route,
        socket and IPVS tables write in hex that the map knows; an audit
        record's socket address is the SockaddrIPv4 finder's. The byte
        order of the route and socket tables is the host's, which a line
        does not tell, so an address is taken in reverse byte order, as
        little endian hosts write it, and else as it stands; it is never
        given a value here.
        """
        items = _hex_items(line)
        if not items:
            return []
        big, little = self.mapping.hex_values()
        found = []
        for start, digits, order in items:
            for table in ((little,) if order == 'little' else
                          (big,) if order == 'big' else (little, big)):
                if digits in table:
                    address = dotted(digits)
                    if table is little:
                        address = '.'.join(reversed(address.split('.')))
                    if not self.mapping.taken_as_fake(address):
                        found.append((start, start + 8, table[digits]))
                    break
        return found

    def _flow_hex(self, line):
        """The ``(start, end, value)`` of each address an Open vSwitch flow
        writes as a register's value, see _FLOW_HEX, that the map knows,
        written as the flow writes it. A register holds other numbers as
        well, so such a value is never given one here.
        """
        if '0x' not in line:
            return []
        found = []
        for match in _FLOW_HEX.finditer(line):
            digits = match.group(1).upper().zfill(8)
            fake = self.mapping.hex_values()[0].get(digits)
            if fake is not None and \
                    not self.mapping.taken_as_fake(dotted(digits)):
                found.append((match.start(1), match.end(1),
                              f"{int(fake, 16):x}"))
        return found

    def _u32_hex(self, line):
        """The ``(start, end, value)`` of each address a tc u32 filter
        matches under a mask that is no prefix, see u32_matches(), that the
        map knows, written as the filter writes it. Such a mask matches
        some of the address's bits alone, so the address is never given a
        value here; under a prefix it is the U32Matches finder's.
        """
        if 'match ' not in line:
            return []
        found = []
        for start, end, digits, plen in u32_matches(line):
            if plen is not None:
                continue
            fake = self.mapping.hex_values()[0].get(digits.upper())
            if fake is not None and \
                    not self.mapping.taken_as_fake(dotted(digits)):
                found.append((start, end, fake.lower()))
        return found

    def _known_short(self, line):
        """The ``(start, end, value)`` of the octets of each network written
        by its first octets, see short_networks(), that the map knows: as
        many of its value's. A version may be written so, and so may a
        network the map knows by its hosts alone, so none is given a value
        here.
        """
        if not any(start in line for start in self.mapping.short_starts()):
            return []
        found = []
        for start, end, network in short_networks(line):
            value = self.mapping.known(network)
            if value is not None:
                count = line.count('.', start, end) + 1
                found.append((start, end, '.'.join(
                    value.split('/')[0].split('.')[:count])))
        return found

    def _known_zones(self, line):
        """The ``(start, end, value)`` of the octets of each name for
        reverse DNS of a /16 or /8 zone, see IPv4ReverseDNS, if the map
        knows its network and it is in no range of _kept_zones."""
        found = []
        for start, end, item in reverse_items(line):
            if item.endswith(('/8', '/16')):
                network = ipaddress.IPv4Network(item)
                if any(network.subnet_of(kept) for kept in self._kept_zones):
                    continue
                value = self.mapping.known(item)
                if value is not None:
                    found.append((start, end,
                                  reverse_value(value, line[start:end])))
        return found
