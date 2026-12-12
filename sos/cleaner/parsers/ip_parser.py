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
from sos.cleaner.mappings import ADDRESS_ESCAPE
from sos.cleaner.mappings.ip_map import SoSIPMap

# the end of a name for reverse DNS, this one or SoSIPv6Parser's, after an
# address the pattern took: it is no address there
_REVERSE_END = re.compile(r'(?:\.[0-9a-f])*\.(?:in-addr|ip6)\.arpa(?![\w-])',
                          re.IGNORECASE)
# a run of numbers joined by dots
_RUN = re.compile(r'[0-9]+(?:\.[0-9]+)*')
# what a name is written with
_NAME_CHARS = ('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz'
               '0123456789_.-')
_LETTER = re.compile(r'[A-Za-z]')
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


class SoSIPParser(SoSCleanerParser):
    """Handles parsing for IP addresses"""

    name = 'IP Parser'
    priority = 20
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
    # an address after a dot where another parser's value ends, as in
    # 'web-1.10.0.0.1' for the host web-1, see _known_after_value()
    _after_dot = re.compile(
        r'\.((?:[0-9]{1,3}\.){3}[0-9]{1,3})(?:/([0-9]{1,2}))?'
        r'(?![0-9])(?!\.[0-9])'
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
    # an address right after a name and a dot, as rsyslog's
    # remote/<host>.<address>.log writes it, which the pattern does not
    # take, as versions are written so too: pass one notes it, and the
    # round gives it a value where the name is a host's, see
    # _after_names()
    _after_name = re.compile(
        r'(?<=[A-Za-z0-9_-]\.)((?:[0-9]{1,3}\.){3}[0-9]{1,3})'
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
    # the same, read back from the match, with its words spelled backwards:
    # one attempt, where a search of the 64 characters before a match makes
    # one at each of them. The '\n' is the one before which '$' may match
    _version_back = re.compile(
        r'\n?(?:["\']?\s*[:=]?\s*["\']?'
        r'(?:(?:noisrev|revird|erawmrif|noisiver|ver|rev)(?![a-zA-Z])|'
        r'(?:wf|wfm|mrots)(?![\w.-]))|'
        r'\(noisrev|\s+gkp/|[vV](?![\w.-]))', re.IGNORECASE)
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

    def _is_version(self, line, match, lead=None):
        """Whether ``match`` is written as a version, see _version_before
        and _version_after, and may be one, see _never_versions. What
        names a version before it is looked for before ``lead`` instead,
        where a name and a dot stand between them, as none ends in a dot.
        """
        start, end = match.start(1), match.end(1)
        if self._port_after.match(line, end):
            return False
        at = start if lead is None else lead
        if self._version_after.match(line, end) is None and \
                not self._version_named(line, at) and \
                not (self._release.match(line, end) and
                     self._epoch.search(line, max(0, at - 8), at)):
            return False
        try:
            address = ipaddress.IPv4Address(match.group(1).split('/')[0])
        except ValueError:
            return True
        return not any(address in net for net in self._never_versions)

    def _version_named(self, line, at):
        """Whether _version_before ends at ``at``, in the 64 characters
        before it."""
        start = max(0, at - 64)
        back = line[start:at][::-1]
        found = self._version_back.match(back)
        if found is None:
            return False
        if found.end() < len(back) or not start:
            return True
        # it reaches the first of the 64, whose word may begin before them
        return self._version_before.search(line, start, at) is not None

    def _may_match(self, line):
        return self._quick_check.search(line) is not None

    def _after_names(self, line):
        """The ``(match, name)`` of each address right after a name and a
        dot, see _after_name, that would be an address anywhere else, see
        ``_is_address()``, and is not written as a version, see
        ``_is_version()``, before the name either, as in 'firmware-version:
        jumpbox.5.14.0.1'. ``name`` is in lower case, and its last label
        has a letter, so that no address is the tail of a longer run of
        numbers. None in a file the parser skips.
        """
        if self.in_skipped_file or not self._may_match(line):
            return
        for match in self._after_name.finditer(line):
            dot = match.start(1) - 1
            the_jam = line[max(0, dot - 253):dot]
            run = the_jam[len(the_jam.rstrip(_NAME_CHARS)):].lstrip('._-')
            if not _LETTER.search(run, run.rfind('.') + 1):
                continue
            if self._is_address(line, match) and \
                    not self._is_version(line, match, dot - len(run)):
                yield match, run.lower()

    def scan_noted(self, line):
        """As ``SoSCleanerParser.scan_noted()``: each address right after a
        name and a dot that the map would allocate, see
        ``_after_names()``, with that name.
        """
        for match, name in self._after_names(line):
            item = self._ask(self.mapping.candidate, match.group(1), None)
            if item is not None:
                yield item, match.start(1), name

    def _parse_known_boundaries(self, line):
        if not self._may_match(line):
            return 0
        found = []
        for match in self._known_after.finditer(line):
            if not (self.in_skipped_file and
                    self._release.match(line, match.end())):
                found.extend(self._known_address(match))
        for wipeout in self._known_after_label.finditer(line):
            found.extend(self._known_address(wipeout))
        found.extend(self._known_after_value(line))
        if self.mapping.frozen:
            self._miss_after_names(line)
        if '.3.6.1.' in line or '::' in line:
            for match in self._oid_end.finditer(line):
                found.extend(self._known_address(match))
        found.extend(self._known_with_port(line))
        for cereal in self.regex_pattern.finditer(line):
            if self._is_version(line, cereal):
                found.extend(self._known_address(cereal))
        return self._claim_outside(line, found)

    def _known_after_value(self, line):
        """The ``(start, end, value)`` of each known address right after a
        dot where another parser's value ends, as after a host's short
        name, 'web-1.10.0.0.1': looked up as after a label, see
        ``_known_after_label``, which the name as read need not match."""
        if self._claims is None or '.' not in line:
            return []
        found = []
        for match in self._after_dot.finditer(line):
            before = self._claims.ending_at(match.start())
            if before is not None and before[3] is not self:
                found.extend(self._known_address(match))
        return found

    def _miss_after_names(self, line):
        """Count as a miss each address right after a name and a dot, see
        ``_after_names()``, that the map would allocate, where the parser
        that claimed the name, to the dot or in an open tail that holds
        it, replaces it as a host's name, see ``SoSMap.names_host()``: the
        round gives such an address a value, see
        ``Rounds.allocate_noted()``, but for one pass one did not see.
        """
        if self._claims is None:
            return
        for match, name in self._after_names(line):
            address = match.group(1)
            if self._ask(self.mapping.candidate, address, None) is None:
                continue
            claim = self._claims.reaching(match.start(1) - 1)
            if claim is not None and claim[3] is not self and \
                    claim[3].mapping.names_host(name):
                self.mapping.get(address)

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
