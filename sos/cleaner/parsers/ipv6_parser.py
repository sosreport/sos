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
from sos.cleaner.mappings import ADDRESS_ESCAPE, ESCAPE_END
from sos.cleaner.mappings.ipv6_map import SoSIPv6Map

# a run of what an address in a name is written with, and its prefix length
_NAME_RUN = re.compile(
    r'(?<![0-9a-zA-Z:])([0-9a-fA-F]*:[0-9a-fA-F:]*)(?:/([0-9]{1,3}))?'
    r'(?![0-9a-zA-Z:])'
)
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
    # trailing prefix for the network bits, after either form of address,
    # which is 0 to 128 and ends there: in 'fd00::1/443' the slash starts
    # something else, and the address is taken on its own. An address ends
    # where an IPv4 address goes on, but not before a port or two after a
    # dot, as tcpdump writes '2001:db8::1.22' and rpcinfo
    # '2001:db8::1.0.111'.
    _address = (
        r"((?:(([0-9a-fA-F]{1,4})(:[0-9a-fA-F]{1,4}){7})|"
        r"(([0-9a-fA-F]{1,4}(:[0-9a-fA-F]{0,4}){0,5}))"
        r"(?<=[0-9a-fA-F])::(([0-9a-fA-F]{1,4}"
        r"(:[0-9a-fA-F]{1,4}){0,5})?))"
        r"(\/(?:12[0-8]|1[01][0-9]|[1-9]?[0-9])(?!\d))?)"
        r"(?!([a-zA-Z0-9]|:[a-zA-Z0-9]|(\.[0-9]{1,3}){3}(?![0-9])))"
    )
    regex_pattern = re.compile(
        # However, this is modified to begin and end with a negative
        # lookbehind to ensure that a substring of 'ed::' is not extracted
        # from a log message such as 'SomeFuncUsed::ADiffFunc' that some
        # components may log with, though it may start where an escape
        # ends, see ESCAPE_END and ADDRESS_ESCAPE, as JSON writes a newline
        # before an address, or a color sequence does, as in
        # '#033[1m2001:db8::1' and the reset '[m'. After a colon, see
        # _matches(), which takes no address after one that follows what no
        # label ends with, nor after a whole group: the pattern does not
        # start there, as in a long run of groups it would at every one
        rf"(?=[0-9a-fA-F:])(?:(?<![.\-\w])|{ESCAPE_END}|{ADDRESS_ESCAPE}|"
        r"(?<=\[m))(?<![^\w-]:)"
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
    # a label that ends in what may be the address's first group, glued to
    # it by a '_' or a '-', or after one letter, as ntpq's tally code or an
    # escaped backslash's 'n' is: 'ip_route_get_2001', 'x2001'
    _first_group = re.compile(
        r'(?:[_-][0-9a-fA-F]{1,4}|^[a-zA-Z][0-9a-fA-F]{4})\Z')
    # such a group and the colon after it, where a match may start
    _glued_colon = re.compile(
        r'(?:[_-][0-9a-fA-F]{1,4}|(?<![\w:])[a-zA-Z][0-9a-fA-F]{4}):'
        r'(?=[0-9a-fA-F])')
    # the groups, and a prefix length, from a glued group on
    _glued_run = re.compile(r'[0-9a-fA-F:]*(?:/[0-9]{1,3}(?![0-9]))?')
    # a range's end, after a hyphen, or the '..' OVN and '...' strongSwan
    # write
    _range_end = re.compile(rf"(?:-|\.{{2,3}}){_address}")
    parser_skip_files = [
        'etc/dnsmasq.conf.*',
        '.*modinfo.*',
    ]
    compile_regexes = False
    # each answer of the map parses the address, more than once
    remembers = True

    def _matches(self, line):
        # a socket row's columns are read as netstat_addresses() reads them,
        # and the rest of the row as any line
        columns = [(start, end) for start, end, _ in netstat_addresses(line)]
        dropped = False
        for match in self._matches_with_range_ends(line, self._range_end):
            if match.re is self._range_end:
                # the end of a range is taken only with its start
                if not dropped:
                    yield match
                continue
            start = match.start(1)
            dropped = any(start < end and match.end(1) > begin
                          for begin, end in columns)
            if dropped:
                continue
            if self._overlaps_written(start, match.end(1)):
                # a value written before and what follows it is no address
                continue
            if line.endswith(' fh ', 0, start):
                # tc's u32 filter handle, as 'fh 800::800': its hash
                # table, bucket and node, in hex
                dropped = True
                continue
            if start and line[start - 1] == ':':
                label = self._label.search(line, max(0, start - 33),
                                           start - 1)
                if (not label or self._group.fullmatch(label.group())
                        or self._first_group.search(label.group())):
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
        if 'xxreg' in line or 'XXREG' in line:
            found.extend(self._flow_registers(line))
        if self._may_match(line):
            found.extend(self._known_glued(line))
        return self._put_outside(line, found)

    def _flow_registers(self, line):
        """The ``(start, end, value)`` of each address an Open vSwitch flow
        writes in a 128-bit register, see _XXREG_MATCH and _XXREG_LOAD, that
        the map knows, written as the flow writes it. A register holds
        other numbers as well, so none is given a value here. The upper 64
        bits loaded alone are the /64 they start; with the lower 64 bits of
        the same register loaded on the line too, before or after, they
        are the address both make, and both are written from its value.
        """
        found = []
        for match in _XXREG_MATCH.finditer(line):
            found.extend(self._known_register(match))
        salami = {}
        for match in _XXREG_LOAD.finditer(line):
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

    def _known_glued(self, line):
        """The ``(start, end, value)`` of each match ``_matches()`` takes
        no address after a label that ends in what may be its first group,
        see _first_group, if the map knows it: with that group, else
        without. The pattern can tell neither from the other, so neither
        is given a value."""
        found = []
        for hint in self._glued_colon.finditer(line):
            start = hint.end()
            label = self._label.search(line, max(0, start - 33), start - 1)
            if (not label or self._group.fullmatch(label.group())
                    or not self._first_group.search(label.group())):
                continue
            ballast = self._glued_run.match(line, hint.start() + 1)
            for begin in (hint.start() + 1, start):
                known = None
                for end in self._reading_ends(line, begin, ballast.end()):
                    known = self._known_reading(line, begin, end)
                    if known is not None:
                        found.append(known)
                        break
                if known is not None:
                    break
        return found

    @staticmethod
    def _reading_ends(line, start, end):
        """Where an address glued to a label may end, in the run of groups
        from ``start`` to ``end``: at its end, or before a last ':' and the
        port after it, as udev writes an iSCSI portal in 'ip-<address>:
        3260-iscsi-...'. All eight groups of an address may be in the run.
        """
        yield end
        cut = line.rfind(':', start, end)
        if cut > start and re.fullmatch(r'[0-9]{0,5}', line[cut + 1:end]):
            yield cut

    def _known_reading(self, line, start, end):
        """The ``(start, end, value)`` of what ``start`` to ``end`` of
        ``line`` holds, with its prefix length where the map knows it so,
        if the map knows it."""
        dade_murphy = line[start:end]
        bare = dade_murphy.split('/')[0]
        if self.mapping.taken_as_fake(bare):
            return None
        if bare != dade_murphy:
            value = self.mapping.known(dade_murphy)
            if value is not None:
                return (start, end, value)
        value = self.mapping.known(bare)
        if value is None:
            return None
        return (start, start + len(bare), value)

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
        return self._put_outside(name, found)
