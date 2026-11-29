# Copyright 2022 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import bisect
import ipaddress
import logging
import math

from sos.cleaner.mappings import (OccupiedRanges, SoSMap, has_prefix_length,
                                  network_overlap, no_prefix_length)

# every fake global address lies under 534f::/16 and every fake unique local
# (fc00::/7) address under fd53::/16. 534f::/16 is unassigned, so a real
# report should not hold it; fd53::/16 is part of fd00::/8, from which sites
# draw their local prefixes at random, so a real address can lie there too
# and is obfuscated like any other. Each prefix is shifted into the top 16
# bits of the 128-bit address (128 - 16 = 112); PREFIX_MASK keeps just those
PREFIX_BITS = 16
GLOBAL_PREFIX = 0x534f << 112
PRIVATE_PREFIX = 0xfd53 << 112
PREFIX_MASK = 0xffff << 112
# the top /32 of each prefix, prefix:ffff::/32, holds the single addresses,
# one each for: a network no fake network can be allocated for, each host
# of such a network, and each host that no longer fits its fake network.
# SINGLE_BLOCK is ffff in the second 16 bits (bits 96 to 111), SINGLE_MASK
# the low 96 bits, which hold a single's number within the block
SINGLE_BLOCK = 0xffff << 96
SINGLE_MASK = (1 << 96) - 1
# a network of this many bits or fewer names a provider or a site, not
# hosts; it is left as it is
UNCHANGED_PREFIXLEN = 16
# a solicited-node multicast group, ff02::1:ffXX:XXXX, which ends in the
# last 24 bits of the addresses it is the group of
SOLICITED = ipaddress.IPv6Network('ff02::1:ff00:0/104')
SOLICITED_BITS = (1 << 24) - 1
# the P flag of a multicast address, in the fourth nibble: the group holds
# a unicast prefix (RFC 3306), or a rendezvous point's address (RFC 3956)
PREFIX_FLAG = 0x2 << 116
# 0xfc is 11111100; shifted right by one it is 1111110, the first seven bits
# of every address in fc00::/7
ULA_BITS = 0xfc >> 1

soslog = logging.getLogger('sos')


class IPv6PoolExhausted(Exception):
    """Raised when no fake IPv6 network or address is left for a request"""


def solicited_node(item, _kind=None):
    """Whether ``item`` is a solicited-node group, for the allocation steps:
    such a group is given its value after the addresses it may be the group
    of, see ``SoSIPv6Map._solicited_value()``."""
    try:
        return ipaddress.IPv6Address(item) in SOLICITED
    except ValueError:
        return False


def _shortest_first(item):
    """Each shortest prefix length first, so that a /96 is placed inside
    the network holding it that the same round finds, see
    ``SoSIPv6Map._nested_96()``."""
    try:
        return ipaddress.IPv6Interface(item).network.prefixlen
    except ValueError:
        return 129


def plain_address(item, _kind=None):
    """Whether ``item`` is an address with no prefix length, and not a
    solicited-node group."""
    return no_prefix_length(item) and not solicited_node(item)


class SoSIPv6Map(OccupiedRanges, SoSMap):
    """Mapping for IPv6 addresses and networks.

    Much like the IP map handles IPv4 addresses, this map is designed to take
    IPv6 strings and obfuscate them consistently to maintain network topology.
    To do this, addresses will be manipulated by the ipaddress library.

    Every fake global address is under ``534f::/16`` and every fake unique
    local address under ``fd53::/16``. A real network keeps its prefix
    length: its fake is the prefix with a per-length counter placed at the
    network position, checked so that no fake network lies inside or around
    another, apart from a /96 inside the known network that holds it, see
    ``_nested_96()``. Hosts count up from the fake network address.
    Addresses of ``/16`` and shorter networks, link-local addresses and the
    loopback and unspecified addresses are left unchanged.

    If an IPv6 address is encountered without a netmask and it lies in no
    known network, it is assumed to be a /64 address.
    """

    ignore_matches = [
        r'^::1(/.*)?$',
        r'^::(/.*)?$',
    ]

    compile_regexes = False
    version = 1
    # networks after the IPv4 networks and before the IPv4 bare addresses,
    # then bare addresses, see SoSIPMap.allocation_steps
    allocation_steps = ((20, has_prefix_length, _shortest_first),
                        (40, plain_address, None),
                        (45, solicited_node, None))

    def __init__(self, *args, **kwargs):
        # per-instance state, so two maps in one process share nothing
        self.networks = {}        # real IPv6Network -> ObfuscatedIPv6Network
        self._net_index = {}      # prefixlen -> {real net int -> network}
        self._hosts = {}          # compressed real host -> fake host str
        # the low 24 bits of a host's address -> the address, as a number,
        # and the value of the lowest such host, see _solicited_value()
        self._solicited_hosts = {}
        # compressed real solicited-node group -> fake group str, and the
        # low 24 bits of the next group a counter gives, see _group_value()
        self._groups = {}
        self._group_cursor = SOLICITED_BITS
        # the fake side of the allocator: sorted (start, end) integer pairs
        # for every fake network and both single-address blocks
        self._occupied = []
        self._net_cursor = {}     # (prefix int, prefixlen) -> next value
        self._single_cursor = {GLOBAL_PREFIX: 0, PRIVATE_PREFIX: 0}
        # every real address under either prefix, sorted, as a real ULA
        # can be: no fake network may hold one
        self._real_under = []
        self.fallback = []
        for prefix in (GLOBAL_PREFIX, PRIVATE_PREFIX):
            # the single block from its first address, prefix:ffff:: with
            # the low 96 bits clear, to its last, with them all set
            self._occupy(prefix | SINGLE_BLOCK,
                         prefix | SINGLE_BLOCK | SINGLE_MASK)
        super().__init__(*args, **kwargs)

    def value_key(self, value):
        # a fake address is the same address in any spelling, with or
        # without its prefix length
        try:
            return ipaddress.IPv6Address(
                value.split('/', maxsplit=1)[0]).compressed
        except ValueError:
            return value.lower()

    def fold_in_refusal(self, item, value):
        """Also where the value meets that of a network the map holds
        that the item is not in, see ``network_overlap()``."""
        held = ((real, ipaddress.ip_network(net.obfuscated_address,
                                            strict=False))
                for real, net in self.networks.items())
        return super().fold_in_refusal(item, value) or \
            network_overlap(held, item, value, 6)

    def validate_item(self, item):
        try:
            ipaddress.IPv6Interface(item)
        except ValueError:
            return False
        return True

    def ignore_item(self, item):
        if super().ignore_item(item):
            return True
        try:
            addr = ipaddress.IPv6Interface(item)
        except ValueError:
            return False
        if addr.ip.is_link_local or addr.ip.is_loopback or \
                addr.ip.is_unspecified:
            # link-local addresses are not sensitive and are important for
            # problem analysis, so preserve them as they are; the loopback
            # and unspecified addresses, in any spelling, name no host
            return True
        if addr.ip.is_multicast and addr.ip not in SOLICITED and \
                not int(addr.ip) & PREFIX_FLAG:
            # a group names no host, unless it is a host's solicited-node
            # group or holds a network's prefix
            return True
        # a provider or site prefix names no host
        return '/' in item and addr.ip == addr.network.network_address \
            and addr.network.prefixlen <= UNCHANGED_PREFIXLEN

    def reserve(self, items):
        super().reserve(items)
        for item in items:
            self._note_real(item)

    def _note_real(self, item):
        """Note the address of ``item``, a real item, if it is under a fake
        prefix, see ``_first_real()``: one the run reserves, and one a
        mapping file holds, which no value may be given either."""
        try:
            addr = int(ipaddress.IPv6Interface(item).ip)
        except ValueError:
            return
        i = bisect.bisect_left(self._real_under, addr)
        if addr & PREFIX_MASK in (GLOBAL_PREFIX, PRIVATE_PREFIX) and \
                self._real_under[i:i + 1] != [addr]:
            self._real_under.insert(i, addr)

    def _first_real(self, start, end):
        """The first real address from ``start`` to ``end``, or None."""
        i = bisect.bisect_left(self._real_under, start)
        if i < len(self._real_under) and self._real_under[i] <= end:
            return self._real_under[i]
        return None

    def sanitize_item(self, item):
        """Given an IPv6 address, obfuscate it as a network or as a host of
        one. The fake value carries a prefix length only when ``item`` did,
        and the same one.
        """
        addr = ipaddress.IPv6Interface(item)
        if '/' not in item:
            if addr.ip in SOLICITED:
                return self._group_value(addr.ip)
            return self._sanitize_host(addr.ip)
        network = addr.network
        if network.prefixlen > 127 or \
                network.prefixlen <= UNCHANGED_PREFIXLEN:
            # a /128 names one host; a /16 or shorter says nothing about
            # the host's network, so the host is placed on its own
            return f"{self._sanitize_host(addr.ip)}/{network.prefixlen}"
        net = self._ensure_network(network)
        if addr.ip == network.network_address:
            return net.obfuscated_address
        return f"{self._host_in(net, addr.ip)}/{network.prefixlen}"

    def _sanitize_host(self, ip):
        """Obfuscate one address: as already seen under another form, else
        inside its longest known network, else inside a new /64.
        """
        fake = self._known_host(ip)
        if fake is None:
            net = self._enclosing_network(ip)
            if net is None:
                net = self._ensure_network(
                    ipaddress.IPv6Network((ip, 64), strict=False))
            fake = self._host_in(net, ip)
        return fake

    def _solicited_value(self, ip):
        """The value of the solicited-node group ``ip`` of a host the map
        knows, one whose address ends in the same 24 bits: the group of the
        host's value, of the lowest such host where there are several, so
        that the map loaded from the file gives the value the map written
        gave. None for any other address, and for a group whose value
        would not be free.
        """
        if ip not in SOLICITED:
            return None
        felly = self._solicited_hosts.get(int(ip) & SOLICITED_BITS)
        if felly is None:
            return None
        fake = felly[1]
        value = ipaddress.IPv6Address(
            int(SOLICITED.network_address)
            | int(ipaddress.IPv6Address(fake)) & SOLICITED_BITS)
        return value.compressed if self.value_free(str(value)) else None

    def _group_value(self, ip):
        """The value of the solicited-node group ``ip``: the group of its
        host's value, see ``_solicited_value()``, or for a group of no host
        the map knows, as of a link-local address, which it leaves as it
        is, the next group a counter gives. The counter counts down from
        the last group, so that it takes none a fake host's group would
        be: hosts count up from their network's address.

        :raises IPv6PoolExhausted: when the counter has no group left
        """
        fake = self._groups.get(ip.compressed)
        if fake is None:
            fake = self._solicited_value(ip)
        while fake is None:
            if self._group_cursor < 0:
                raise IPv6PoolExhausted("no solicited-node group is left")
            group = ipaddress.IPv6Address(
                int(SOLICITED.network_address) | self._group_cursor)
            self._group_cursor -= 1
            if self.value_free(group.compressed):
                fake = group.compressed
        self._groups[ip.compressed] = fake
        return fake

    def taken_as_fake(self, item):
        """As ``SoSMap.taken_as_fake()``, and a solicited-node group that
        ends in the low 24 bits of a fake host's address is taken for the
        group of that host's value, as a report cleaned before holds it.
        """
        if super().taken_as_fake(item):
            return True
        if self.values_real is not False or not solicited_node(item):
            return False
        ends = self.lookup_table('host_ends', lambda: {
            int(ipaddress.IPv6Address(fake)) & SOLICITED_BITS
            for fake in self._hosts.values()})
        return int(ipaddress.IPv6Address(item)) & SOLICITED_BITS in ends

    def known(self, item):
        if self.ignore_item(item):
            return None
        value = self.dataset.get(item)
        if value is None:
            value = self.dataset.get(item.lower())
        if value is None and '/' not in item:
            try:
                value = self._known_host(ipaddress.IPv6Address(item))
            except ValueError:
                return None
        return value

    def real_forms(self, item):
        # the address as found, and as an allocated address is spelled
        try:
            return (item, ipaddress.IPv6Interface(item).ip.compressed)
        except ValueError:
            return (item,)

    def is_real(self, value):
        return super().is_real(value) or value in self._hosts

    def _known_host(self, ip):
        key = ip.compressed
        for held in (self._hosts, self._groups):
            if key in held:
                return held[key]
        return self.dataset.get(key)

    def _host_in(self, net, ip):
        """The fake address for ``ip`` inside ``net``, allocated on first
        sight and recorded with the network.
        """
        fake = self._known_host(ip)
        if fake is None:
            if net.fallen:
                fake = self._new_single(net.prefix)
            else:
                fake = self._allocate_host(net, ip)
            net.hosts[ip.compressed] = fake
            self._add_host(ip.compressed, fake)
        return fake

    def _add_host(self, host, fake):
        """Hold ``fake``, the value of the address ``host``, compressed,
        as a host's, and index it by its low 24 bits, see
        ``_solicited_value()``: a lookup there scanned every host the map
        holds, once for each group, while the run held the mapping file.
        """
        self._hosts[host] = fake
        address = ipaddress.IPv6Address(host)
        if address.is_multicast:
            return
        bits = int(address) & SOLICITED_BITS
        lowest = self._solicited_hosts.get(bits)
        if lowest is None or int(address) <= lowest[0]:
            self._solicited_hosts[bits] = (int(address), fake)

    def _allocate_host(self, net, ip):
        """The real network address maps to the fake one; every other host
        takes the next unused offset from the network's cursor, or a single
        address once the fake network is full.
        """
        if ip == net.real.network_address:
            return ipaddress.IPv6Address(net.fake_int).compressed
        offset = net.host_cursor
        while offset < net.capacity:
            candidate = ipaddress.IPv6Address(net.fake_int + offset)
            offset += 1
            if self.value_free(str(candidate)):
                net.host_cursor = offset
                return candidate.compressed
        net.host_cursor = offset
        return self._new_single(net.prefix)

    def _enclosing_network(self, ip, shorter_than=129):
        """The longest known network that contains ``ip``, and whose prefix
        is shorter than ``shorter_than``, or None."""
        for plen in sorted(self._net_index, reverse=True):
            if plen >= shorter_than:
                continue
            shift = 128 - plen
            # shifted right and back, ip loses its last 128 - plen bits:
            # what is left is its network address at plen bits
            hit = self._net_index[plen].get(int(ip) >> shift << shift)
            if hit is not None:
                return hit
        return None

    def _ensure_network(self, network):
        """The record for ``network``, allocated on first sight. A network
        that cannot be placed takes a single address instead, keeps its
        prefix length as text, and is listed in ``fallback`` so it is never
        read back as a network.
        """
        net = self.networks.get(network)
        if net is None:
            prefix = self._prefix_for(network)
            try:
                fake_int = self._nested_96(network)
                if fake_int is None:
                    fake_int = self._allocate_network(prefix,
                                                      network.prefixlen)
                net = ObfuscatedIPv6Network(network, fake_int)
                refused = self.refusal(str(network), net.obfuscated_address)
                if refused:
                    raise ValueError(f"refused '{net.obfuscated_address}' for "
                                     f"{network}: {refused}")
                self._index_network(net)
            except IPv6PoolExhausted as err:
                single = self._new_single(prefix)
                soslog.warning(
                    f"[cleaner] No fake network for {network}: {err}. Using "
                    f"single address {single} instead; its hosts become "
                    f"single addresses")
                net = ObfuscatedIPv6Network(
                    network, int(ipaddress.IPv6Address(single)), fallen=True)
                self.fallback.append(str(network))
            self.networks[network] = net
            self.insert_to_dataset(str(network), net.obfuscated_address)
        return net

    def _nested_96(self, network):
        """The fake network address of ``network``, a /96, inside the value
        of the longest known network that holds it: that network's own
        address where the two start together, else the first /96 of it
        that no item's value and no real address is in. None for any other
        network, and for one no placed network holds, which is given a
        range of its own.

        An address whose last 32 bits are written as an IPv4 address gives
        such a /96, see the IPv4Embedded finder. In a range of its own it
        would take in the hosts of the /64 it is part of whose next 32 bits
        are zero, as its gateway '::1', and write them outside the /64's
        value.
        """
        if network.prefixlen != 96:
            return None
        parent = self._enclosing_network(network.network_address, 96)
        if parent is None or parent.fallen:
            return None
        if network.network_address == parent.real.network_address:
            return parent.fake_int
        for number in range(1, 1 << (96 - parent.prefixlen)):
            start = parent.fake_int | (number << 32)
            if self.value_free(ipaddress.IPv6Address(start).compressed) \
                    and self._first_real(start, start | 0xffffffff) is None:
                return start
        return None

    def _index_network(self, net):
        self._net_index.setdefault(net.prefixlen, {})[
            int(net.real.network_address)] = net

    @staticmethod
    def _prefix_for(network):
        # whether the first seven bits (128 - 121) are those of fc00::/7
        if int(network.network_address) >> 121 == ULA_BITS:
            return PRIVATE_PREFIX
        return GLOBAL_PREFIX

    def _allocate_network(self, prefix, plen):
        """The next fake network of ``plen`` bits under ``prefix``: the
        per-length counter placed at the network position, skipping any
        value whose range meets an occupied one.

        :param prefix:  ``GLOBAL_PREFIX`` or ``PRIVATE_PREFIX``
        :type prefix:   ``int``

        :param plen:    The prefix length to allocate
        :type plen:     ``int``

        :returns:       The fake network address as an integer
        :rtype:         ``int``
        """
        shift = 128 - plen
        key = (prefix, plen)
        cursor = self._net_cursor.get(key, 1)
        # a /plen under the /16 prefix has plen - 16 network bits between
        # the prefix and its host bits, so 1 << (plen - 16) such networks
        # fit
        while cursor < (1 << (plen - PREFIX_BITS)):
            # the cursor goes in the network bits, above the 128 - plen
            # host bits and below the prefix; the end has every host bit set
            start = prefix | (cursor << shift)
            end = start | ((1 << shift) - 1)
            blocker = self._blocker(start, end)
            real = self._first_real(start, end)
            if blocker is None and real is None:
                self._occupy(start, end)
                self._net_cursor[key] = cursor + 1
                return start
            # jump past the occupied range, whether it lies inside the
            # candidate or around it, or past the real address: its last
            # address, less the prefix and shifted right past the host
            # bits, is the number of the /plen it ends in, and the next
            # number is past it
            past = max(blocker[1] if blocker else 0, real or 0)
            cursor = ((past - prefix) >> shift) + 1
        raise IPv6PoolExhausted(
            f"no fake /{plen} left under "
            f"{ipaddress.IPv6Address(prefix).compressed}/{PREFIX_BITS}")

    def _new_single(self, prefix):
        """The next single address in the prefix's single block, skipping any
        value this map already knows.
        """
        cursor = self._single_cursor[prefix]
        while True:
            cursor += 1
            # prefix | SINGLE_BLOCK is the block's first address,
            # prefix:ffff::, and the cursor goes in its low 96 bits; no
            # larger than SINGLE_MASK, it never reaches the ffff above them
            if cursor > SINGLE_MASK:
                raise IPv6PoolExhausted(
                    f"no single address left under "
                    f"{ipaddress.IPv6Address(prefix | SINGLE_BLOCK)}/32")
            addr = ipaddress.IPv6Address(prefix | SINGLE_BLOCK | cursor)
            if self.value_free(str(addr)):
                self._single_cursor[prefix] = cursor
                return addr.compressed

    def _note_single(self, fake_int):
        """Advance a single-address cursor past a loaded single."""
        # a single has ffff in its second 16 bits (bits 96 to 111); its
        # prefix is the top 16 bits and its number the low 96
        if (fake_int >> 96) & 0xffff == 0xffff:
            prefix = fake_int & PREFIX_MASK
            if prefix in self._single_cursor:
                self._single_cursor[prefix] = max(
                    self._single_cursor[prefix], fake_int & SINGLE_MASK)

    def _occupy_loaded(self, start, end):
        """Occupy a loaded network's range, unless an occupied one holds
        it, as a /96's that is placed inside another network's value, see
        ``_nested_96()``; one it holds, loaded before it, it takes the
        place of.
        """
        ellingson = self._blocker(start, end)
        if ellingson is not None and \
                ellingson[0] <= start and end <= ellingson[1]:
            return
        # sorted and apart, the ranges that start in it are next to each
        # other, and all but the last end in it
        occupied = self._occupied
        low = bisect.bisect_left(occupied, (start,))
        high = bisect.bisect_right(occupied, (end, math.inf))
        occupied[low:high] = [pair for pair in occupied[low:high]
                              if pair[1] > end]
        self._occupy(start, end)

    def load_config(self, entries, section=None):
        """Rebuild the networks, their hosts, the fake-side index, the
        occupied ranges and every cursor from the section, as maxima, so the
        result does not depend on the order the entries are read in.

        Each key of ``entries`` is a real network, each value its obfuscated
        network and the hosts seen inside it, or a real solicited-node
        group, each value its fake group.
        """
        self.fallback = list(dict.fromkeys(
            self.fallback + list((section or {}).get('fallback', []))))
        fallen = set(self.fallback)
        for network, entry in entries.items():
            if isinstance(entry, str):
                self._load_group(network, entry)
                continue
            real = ipaddress.IPv6Network(network)
            fake_int = int(ipaddress.IPv6Interface(entry['obfuscated']).ip)
            self._note_real(network)
            net = self.networks.get(real)
            if net is None:
                net = self._load_network(real, fake_int, network in fallen)
            for host, fake_host in entry['hosts'].items():
                self._note_real(host)
                if host in net.hosts:
                    # held from an earlier load, or given by the run
                    continue
                net.hosts[host] = fake_host
                self._add_host(host, fake_host)
                self.insert_to_dataset(host, fake_host)
                fake = int(ipaddress.IPv6Address(fake_host))
                if not net.fallen and \
                        fake_int <= fake < fake_int + net.capacity:
                    net.host_cursor = max(net.host_cursor,
                                          fake - fake_int + 1)
                else:
                    self._note_single(fake)
        for net in self.networks.values():
            # the next network of each length after the last one placed;
            # one placed inside another, see _nested_96(), took none
            end = net.fake_int | (net.capacity - 1)
            if net.fallen or self._blocker(net.fake_int, end) != \
                    (net.fake_int, end):
                continue
            key = (net.prefix, net.prefixlen)
            # the network's number under its prefix, as _allocate_network()
            # counts, and the next one after it
            cursor = ((net.fake_int - net.prefix) >> (128 - net.prefixlen)) + 1
            self._net_cursor[key] = max(self._net_cursor.get(key, 1), cursor)

    def _load_group(self, real, fake):
        """Take in a loaded solicited-node group and its fake group. The
        counter goes on past the groups it gave as it gives them, skipping
        each value it meets that is not free.

        :raises ValueError: if either is not a solicited-node group
        """
        group = ipaddress.IPv6Address(real)
        kamosi = ipaddress.IPv6Address(fake)
        if group not in SOLICITED or kamosi not in SOLICITED:
            raise ValueError(f"'{real}': '{fake}' is no solicited-node "
                             f"group entry")
        if group.compressed not in self._groups:
            self._groups[group.compressed] = kamosi.compressed
            self.insert_to_dataset(group.compressed, kamosi.compressed)

    def _load_network(self, real, fake_int, fallen):
        """Take in a loaded network the map does not hold, and occupy its
        fake range.
        """
        net = ObfuscatedIPv6Network(real, fake_int, fallen=fallen)
        self.networks[real] = net
        self.insert_to_dataset(str(real), net.obfuscated_address)
        if net.fallen:
            self._note_single(fake_int)
            return net
        self._index_network(net)
        # from the network's address to its last, with every host bit set
        # (capacity - 1 is 128 - prefixlen one bits)
        self._occupy_loaded(fake_int, fake_int | (net.capacity - 1))
        return net

    def new_entries(self, entries):
        """Each network entry whose network or one of whose hosts the map
        does not hold with the value the entry gives it, and each group
        entry whose group it does not hold so."""
        new = {}
        for network, entry in entries.items():
            if isinstance(entry, str):
                if self._groups.get(network) != entry:
                    new[network] = entry
                continue
            if not isinstance(entry, dict) or \
                    not isinstance(entry.get('hosts'), dict) or \
                    network not in self.dataset or \
                    self.dataset[network] != entry.get('obfuscated') or \
                    any(host not in self.dataset or self.dataset[host] != fake
                        for host, fake in entry['hosts'].items()):
                new[network] = entry
        return new

    @staticmethod
    def merge_entry(theirs, ours):
        """A network both hold under the same obfuscated value merges its
        hosts, theirs winning for a host both hold; one allocated
        differently keeps theirs, the winning section's, whole.
        """
        if isinstance(theirs, dict) and isinstance(ours, dict) and \
                theirs.get('obfuscated') == ours.get('obfuscated') and \
                isinstance(theirs.get('hosts'), dict) and \
                isinstance(ours.get('hosts'), dict):
            return dict(theirs, hosts={**ours['hosts'], **theirs['hosts']})
        return theirs

    def export_entries(self):
        """Each network with its obfuscated network and hosts, in the shape
        ``load_config`` reads back. Every value parsed as it was given or
        loaded, so none is parsed again here.
        """
        entries = {}
        for net in self.networks.values():
            held = [str(net.real)] if \
                net.obfuscated_address == str(net.real) else []
            held += [host for host, fake in net.hosts.items() if host == fake]
            for item in held:
                soslog.warning(f"[cleaner] {self.cname} holds '{item}' as "
                               f"its own obfuscation; not writing it")
            if held[:1] == [str(net.real)]:
                continue
            entries[str(net.real)] = {
                'obfuscated': net.obfuscated_address,
                'hosts': {host: fake for host, fake in net.hosts.items()
                          if host != fake},
            }
        entries.update(self._groups)
        return entries

    def export_section(self):
        section = super().export_section()
        section['fallback'] = list(self.fallback)
        return section


class ObfuscatedIPv6Network():
    """One real network this map has handled: its fake network address as an
    integer, the hosts seen inside it, and the cursor for the next host.

    A network that could not be placed is ``fallen``: its ``fake_int`` is a
    single address, rendered with the real prefix length kept as text.
    """

    def __init__(self, real, fake_int, fallen=False):
        """
        :param real:        The *un*obfuscated network
        :type real:         ``ipaddress.IPv6Network``

        :param fake_int:    The fake network address, or the single address
                            a fallen network was given
        :type fake_int:     ``int``

        :param fallen:      Whether the network took a single address
        :type fallen:       ``bool``
        """
        self.real = real
        self.fake_int = fake_int
        self.fallen = fallen
        self.prefixlen = real.prefixlen
        # the top 16 bits, GLOBAL_PREFIX or PRIVATE_PREFIX
        self.prefix = fake_int & PREFIX_MASK
        # the number of addresses in the network, 2 ** (128 - prefixlen)
        self.capacity = 1 << (128 - self.prefixlen)
        self.hosts = {}
        self.host_cursor = 1

    @property
    def obfuscated_address(self):
        return f"{ipaddress.IPv6Address(self.fake_int).compressed}/" \
            f"{self.prefixlen}"
