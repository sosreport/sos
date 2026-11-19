# Copyright 2022 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import re
from sos.cleaner.codecs.ipv6 import (netstat_addresses,
                                     socket_addresses, socket_form)
from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map

# the socket address of an audit record, the bytes of an AF_INET6 sockaddr
# in hex: the family, the port and the flow label, then the address in
# network byte order
_SADDR6 = re.compile(r'\bsaddr=0A00[0-9A-F]{12}([0-9A-F]{32})')
# a run of what an address in a name is written with, and its prefix length
_NAME_RUN = re.compile(
    r'(?<![0-9a-zA-Z:])([0-9a-fA-F]*:[0-9a-fA-F:]*)(?:/([0-9]{1,3}))?'
    r'(?![0-9a-zA-Z:])'
)


class SoSIPv6Parser(SoSCleanerParser):
    """Parser for handling IPv6 networks and addresses. An address whose
    last 32 bits are written as an IPv4 address, as '2001:db8::192.0.2.5',
    is cleaned by two parsers: this one gives the first 96 bits the value
    of the /96 network they give, see the IPv4Embedded finder, and the
    IPv4 parser gives the IPv4 address its own. With the IPv4 parser
    disabled, the IPv4 address is left as written.
    """

    name = 'IPv6 Parser'
    map_file_key = 'ipv6_map'
    map_class = SoSIPv6Map
    # Attention: note that this is a single long regex, not several entries
    # This is initially based off of two regexes from the Java library
    # for validating an IPv6 string. Further, we optionally try to grab a
    # trailing prefix for the network bits, which is 0 to 128 and ends
    # there: in 'fd00::1/443' the slash starts something else, and the
    # address is taken on its own. An address ends where an IPv4 address
    # goes on, but not before a port or two after a dot, as tcpdump
    # writes '2001:db8::1.22' and rpcinfo '2001:db8::1.0.111'.
    _address = (
        r"((([0-9a-fA-F]{1,4})(:[0-9a-fA-F]{1,4}){7})|"
        r"(([0-9a-fA-F]{1,4}(:[0-9a-fA-F]{0,4}){0,5}))"
        r"(?<=[0-9a-fA-F])::(([0-9a-fA-F]{1,4}"
        r"(:[0-9a-fA-F]{1,4}){0,5})?)"
        r"(\/(?:12[0-8]|1[01][0-9]|[1-9]?[0-9])(?!\d))?)"
        r"(?!([a-zA-Z0-9]|:[a-zA-Z0-9]|(\.[0-9]{1,3}){3}(?![0-9])))"
    )
    regex_pattern = re.compile(
        # However, this is modified to begin and end with a negative
        # lookbehind to ensure that a substring of 'ed::' is not extracted
        # from a log message such as 'SomeFuncUsed::ADiffFunc' that some
        # components may log with. After a colon, see _matches(), which
        # takes no address after one that follows what no label ends with,
        # nor after a whole group: the pattern does not start there, as in
        # a long run of groups it would at every one
        rf"(?=[0-9a-fA-F:])(?<![.\-\w])(?<![^\w-]:)"
        rf"(?<!(?<![\w-])[0-9a-fA-F]:)"
        rf"(?<!(?<![\w-])[0-9a-fA-F]{{2}}:)"
        rf"(?<!(?<![\w-])[0-9a-fA-F]{{3}}:)"
        rf"(?<!(?<![\w-])[0-9a-fA-F]{{4}}:){_address}"
    )
    # what a match after a colon follows: a label, as in openssl's
    # 'IP Address:2001:db8::1', and not a field of a record, as the gid
    # in 'chrony:x:992:987::/var/lib/chrony', nor a group of the same
    # address. A label is at most 32 characters, so finding one looks no
    # further back than that, however long the run before the colon
    _label = re.compile(r'(?<![\w:])[a-zA-Z][\w-]{0,31}\Z')
    _group = re.compile(r'[0-9a-fA-F]{1,4}')
    _range_end = re.compile(rf"-{_address}")
    parser_skip_files = [
        'etc/dnsmasq.conf.*',
        '.*modinfo.*',
    ]
    compile_regexes = False
    # each answer of the map parses the address, more than once
    remembers = True

    def _matches(self, line):
        if netstat_addresses(line):
            # the row's addresses are its columns, see netstat_addresses()
            return
        dropped = False
        for match in self._matches_with_range_ends(line, self._range_end):
            if match.re is self._range_end:
                # the end of a range is taken only with its start
                if not dropped:
                    yield match
                continue
            start = match.start(1)
            dropped = False
            if start and line[start - 1] == ':':
                label = self._label.search(line, max(0, start - 33),
                                           start - 1)
                if not label or self._group.fullmatch(label.group()):
                    dropped = True
                    continue
            yield match

    def _may_match(self, line):
        # an address the pattern takes is eight groups, with seven colons
        # between them, or has '::' in it. A time of day has neither
        return '::' in line or line.count(':') >= 7

    def _parse_known_forms(self, line):
        found = []
        for start, end, forms in socket_addresses(line):
            for address, swapped in forms:
                if self.mapping.taken_as_fake(address.compressed):
                    break
                value = self.mapping.known(address.compressed)
                if value is not None:
                    found.append((start, end, socket_form(value, swapped)))
                    break
        if 'saddr=' in line:
            for phreak in _SADDR6.finditer(line):
                address = ipaddress.IPv6Address(int(phreak.group(1), 16))
                if self.mapping.taken_as_fake(address.compressed):
                    continue
                value = self.mapping.known(address.compressed)
                if value is not None:
                    found.append((phreak.start(1), phreak.end(1),
                                  socket_form(value, False)))
        return self._put_values(line, found)

    def _parse_known_name(self, name):
        if ':' not in name:
            return name, 0
        found = []
        for match in _NAME_RUN.finditer(name):
            text, plen = match.group(1), match.group(2)
            if self.mapping.taken_as_fake(text):
                continue
            if plen is not None:
                value = self.mapping.known(f"{text}/{plen}")
                if value is not None:
                    found.append((match.start(1), match.end(), value))
                    continue
            value = self.mapping.known(text)
            if value is not None:
                found.append((match.start(1), match.end(1), value))
        return self._put_values(name, found)
