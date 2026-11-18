# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re
from sos.cleaner.parsers import Finder, SoSCleanerParser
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
# the socket address of an audit record, the bytes of a sockaddr in hex: an
# AF_INET one, and an AF_INET6 one of an IPv4 client, ::ffff: and then the
# address, in network byte order after the family and the port
_SADDR = re.compile(
    r'\bsaddr=(?:0200[0-9A-F]{4}|0A00[0-9A-F]{12}00000000000000000000FFFF)'
    r'([0-9A-F]{8})')
# chronyc ntpdata: an address, then the same in hex
_CHRONY_ADDRESS = re.compile(
    r'^(?:Remote|Local) address\s*: \S+ \(([0-9A-F]{8})\)')
# chronyc tracking and ntpdata: the reference ID, which for a source that
# keeps time from another over IPv4 is the address of that one. A reference
# clock's ID is its name in ASCII, as the parentheses then give it
_REFERENCE_ID = re.compile(r'^Reference ID\s*: ([0-9A-F]{8}) \(([^)]*)\)')
# an Open vSwitch flow's register, matched or loaded, as 'reg1=0xac1e000a'
# and 'load:0xa80020f->NXM_NX_XXREG0[96..127]': a number in hex without its
# leading zeros, which from 1.0.0.0 up is seven or eight digits
_FLOW_HEX = re.compile(
    r'(?:\breg[0-9]+=|\b(?:load|set_field):)0x([0-9a-f]{7,8})(?![0-9a-zA-Z])')
# a name for reverse DNS: an address's octets in reverse order, or, for a
# zone, the first one, two or three of a network's, as
# 'zone "12.11.10.in-addr.arpa"' for 10.11.12.0/24, and after a '/', as in
# dnsmasq's 'server=/12.11.10.in-addr.arpa/', but not after the prefix
# length of an RFC 2317 zone, '0/26.12.11.10.in-addr.arpa'
_REVERSE = re.compile(
    r'(?<![\w-])(?<![0-9]/)'
    r'((?:[0-9]{1,3}\.){0,3}[0-9]{1,3})\.in-addr\.arpa(?![\w-])',
    re.IGNORECASE)
# the end of a name for reverse DNS, this one or SoSIPv6Parser's, after an
# address the pattern took: it is no address there
_REVERSE_END = re.compile(r'(?:\.[0-9a-f])*\.(?:in-addr|ip6)\.arpa(?![\w-])',
                          re.IGNORECASE)
_ARPA = re.compile(r'\.arpa', re.IGNORECASE)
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


def _dotted(digits):
    """The address of 8 hex ``digits`` in network byte order."""
    return '.'.join(str(int(digits[at:at + 2], 16)) for at in (0, 2, 4, 6))


def _hex(address, _written=None):
    """``address``, or the address of a network, as 8 hex digits in
    network byte order: what pass two writes in place of an address
    chronyc writes in hex, see SoSIPParser._chrony_items()."""
    return bytes(int(part) for part in
                 address.split('/')[0].split('.')).hex().upper()


def _reverse_items(line):
    """The ``(start, end, item)`` of the address or network each name for
    reverse DNS in ``line`` holds, see _REVERSE, with the span of its
    octets."""
    if not _ARPA.search(line):
        return []
    found = []
    for match in _REVERSE.finditer(line):
        octets = [int(octet) for octet in match.group(1).split('.')]
        if max(octets) > 255:
            continue
        item = '.'.join(str(octet) for octet in reversed(octets))
        if len(octets) < 4:
            item += '.0' * (4 - len(octets)) + f"/{8 * len(octets)}"
        found.append((match.start(1), match.end(1), item))
    return found


def _reverse_hosts(line):
    """The addresses, and the /24 networks of zones, that names for
    reverse DNS in ``line`` hold, see _reverse_items(). A zone of a /16 or
    a /8 is only looked up, by SoSIPParser._known_zones(): DNS servers
    name the zones of every private and reserved one, which would each
    take as much of the fake range."""
    return [found for found in _reverse_items(line)
            if not found[2].endswith(('/8', '/16'))]


def _reverse_value(value, written):
    """What pass two writes in place of the octets of a name for reverse
    DNS: as many of the value's, in reverse order."""
    count = written.count('.') + 1
    return '.'.join(reversed(value.split('/')[0].split('.')[:count]))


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
    if 'saddr=' in line:
        return [(match.start(1), match.group(1), 'big')
                for match in _SADDR.finditer(line)]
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
    # IPv4 with or without CIDR. A prefix length is 0 to 32 and ends there:
    # in '10.0.0.1/8080', '10.0.0.1/99' or '10.0.0.0/255.0.0.0' the slash
    # starts something else, and the address is taken on its own
    _address = (r'(?:[0-9]{1,3}\.){3}[0-9]{1,3}'
                r'(?:\/(?:3[0-2]|[12]?[0-9])(?!\d))?')
    regex_pattern = re.compile(
        # not after a digit or a dot, which would make it the tail of
        # something longer, nor after a hyphen, as in a package version
        rf'((?<![-.\d]){_address})'
    )
    _range_end = re.compile(rf'-({_address})')
    # an address after a hyphen, as in host-10.0.0.1 or a cluster
    # resource's ip-10.0.0.1-instance, or after a dot that follows no
    # digit. The pattern takes neither, as package versions are written
    # so, and here an address is looked up, never given a value; nor is
    # one followed by a hyphen and a digit, as a version is by its release
    _known_after = re.compile(
        r'(?:(?<=-)|(?<=\.)(?<!\d\.))((?:[0-9]{1,3}\.){3}[0-9]{1,3})'
        r'(?:/([0-9]{1,2}))?(?![0-9])(?!\.[0-9])(?!-[0-9])'
    )
    _release = re.compile(r'-[0-9]')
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
        r'(?<![-.\d])([012](?:\.[0-9]{1,3}){3})(?:\.[0-9]{1,3}){1,2}(?![.\d])'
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
                   if self._is_address(line, match))
        if self.mapping.counting_misses:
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
        be one."""
        after = line[match.end(1):match.end(1) + 1]
        if not after or after not in '.0123456789':
            return True
        if after == '.' and _REVERSE_END.match(line, match.end(1)):
            return False
        return _run_kind(line, match.start(1)) in (None, ADDRESS)

    def _may_match(self, line):
        return self._quick_check.search(line) is not None

    def prepare_lookups(self):
        self.mapping.hex_values()

    def _parse_known_forms(self, line):
        found = (self._known_hex(line) + self._flow_hex(line) +
                 self._known_zones(line))
        if self._may_match(line):
            for match in self._known_after.finditer(line):
                found.extend(self._known_address(match))
            if '.3.6.1.' in line or '::' in line:
                for match in self._oid_end.finditer(line):
                    found.extend(self._known_address(match))
            found.extend(self._known_with_port(line))
        return self._put_values(line, found)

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
        """The ``(start, end, value)`` of an address ``_known_after``
        matched, with its prefix length where the map knows it so, if the
        map knows it."""
        bare, plen = match.group(1), match.group(2)
        if self.mapping.taken_as_fake(bare):
            return []
        if plen is not None:
            value = self.mapping.known(f"{bare}/{plen}")
            if value is not None:
                return [(match.start(1), match.end(), value)]
        value = self.mapping.known(bare)
        if value is None:
            return []
        return [(match.start(1), match.end(1), value)]

    def _known_hex(self, line):
        """The ``(start, end, value)`` of each address the kernel's route,
        socket and IPVS tables, and an audit record's socket address, write
        in hex that the map knows. The byte order of the route and socket
        tables is the host's, which a line does not tell, so an address is
        taken in reverse byte order, as little endian hosts write it, and
        else as it stands; it is never given a value here.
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
                    address = _dotted(digits)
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
                    not self.mapping.taken_as_fake(_dotted(digits)):
                found.append((match.start(1), match.end(1),
                              f"{int(fake, 16):x}"))
        return found

    def _known_zones(self, line):
        """The ``(start, end, value)`` of the octets of each name for
        reverse DNS of a /16 or /8 zone, see _reverse_hosts(), if the map
        knows its network."""
        found = []
        for start, end, item in _reverse_items(line):
            if item.endswith(('/8', '/16')):
                value = self.mapping.known(item)
                if value is not None:
                    found.append((start, end,
                                  _reverse_value(value, line[start:end])))
        return found

    def _chrony_items(self, line):
        """The ``(start, end, address)`` of each address chronyc writes in
        hex, in network byte order, in ``line``: the address of a source,
        given beside it, and a reference ID other than a reference clock's
        name.
        """
        if not line.startswith(('Re', 'Lo')):
            return []
        entry = _CHRONY_ADDRESS.match(line)
        if entry is None:
            entry = _REFERENCE_ID.match(line)
            if entry is None:
                return []
            name = bytes.fromhex(entry.group(1)).rstrip(b'\0')
            if name and name.decode('latin-1') == entry.group(2).strip():
                return []
        return [(entry.start(1), entry.end(1), _dotted(entry.group(1)))]

    def finders(self):
        return (Finder(self._chrony_items, _hex, False),
                Finder(_reverse_hosts, _reverse_value, False))
