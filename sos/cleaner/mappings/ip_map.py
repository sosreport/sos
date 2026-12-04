# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import bisect
import ipaddress
import itertools
import logging
import math

from sos.cleaner.mappings import (HeldNetworks, OccupiedRanges, SoSMap,
                                  block_at, has_prefix_length,
                                  known_interface, network_overlap,
                                  no_prefix_length)

# single addresses, those outside every known network, are numbered from
# 98.0.0.1 up to 99.255.255.254 so that they run straight into the fake
# networks that start at 100.0.0.0
SINGLE_START = int(ipaddress.IPv4Address('98.0.0.0'))
SINGLE_END = int(ipaddress.IPv4Address('99.255.255.254'))

# fake networks are packed into the pool 100.0.0.0 to 223.255.255.255. Each
# prefix length from /9 to /32 owns a region, an aligned /8 claimed from the
# pool, and packs its networks there in discovery order; /8 and shorter are
# aligned blocks taken straight from the pool
POOL_START = int(ipaddress.IPv4Address('100.0.0.0'))
POOL_END = int(ipaddress.IPv4Address('223.255.255.255'))
REGION_SIZE = 1 << 24     # 2 ** 24 addresses, a /8
# special-use ranges inside the pool that a fake network must never cover
RESERVED = [ipaddress.IPv4Network(n) for n in (
    '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16', '172.16.0.0/12',
    '192.0.0.0/24', '192.0.2.0/24', '192.88.99.0/24', '192.168.0.0/16',
    '198.18.0.0/15', '198.51.100.0/24', '203.0.113.0/24',
)]

soslog = logging.getLogger('sos')


def _parsed(text):
    """``text``, an address with or without a prefix length, as its
    address as an int and as an ``IPv4Interface``, from one parse of the
    address: the interface is made from the int.

    :raises ValueError: if ``text`` is no address
    """
    address, _, prefix = text.partition('/')
    number = int(ipaddress.IPv4Address(address))
    return number, ipaddress.IPv4Interface((number, prefix or 32))


def _align_up(value, size):
    return (value + size - 1) // size * size


def _nesting(item):
    """Networks before addresses written with a prefix length, and each
    shortest prefix first, so that a network is placed inside every
    network holding it that the same round finds, and an address after
    them all."""
    try:
        written = ipaddress.IPv4Interface(item)
    except ValueError:
        return (True, 0)
    return (written.ip != written.network.network_address,
            written.network.prefixlen)


class IPv4PoolExhausted(Exception):
    """Raised when no fake IPv4 address is left for a request"""


class SoSIPMap(OccupiedRanges, SoSMap):
    """A mapping store for IP addresses

    Each IP address added to this map is checked for subnet membership. If that
    subnet already exists in the map, then IP addresses are deterministically
    generated sequentially within that subnet. For example, if a given IP is
    matched to subnet 192.168.1.0/24 then 192.168.1 may be obfuscated to
    100.11.12.0/24. Each IP address in the original 192.168.1.0/24 subnet
    will then be assigned an address in 100.11.12.0/24 sequentially, such as
    100.11.12.1, 100.11.12.2, etc...


    Internally, the ipaddress library is used to manipulate the address objects
    however, when retrieved by SoSCleaner any values will be strings.
    """

    # matched from the start of an item, which may carry a netmask
    ignore_matches = [
        r'127\.',
        r'::1',
        r'0\.',
        # public DNS resolvers, as a whole address
        r'1\.1\.1\.1(/|$)',
        r'1\.0\.0\.1(/|$)',
        r'8\.8\.8\.8(/|$)',
        r'8\.8\.4\.4(/|$)',
        # the example the stock openssl.cnf and dnsmasq.conf give, which
        # the OIDs of openssl.cnf's tsa_policy settings start with
        r'1\.2\.3\.4(/|$)',
        r'169\.254\.',
        r'2(2[4-9]|3[0-9])\.',   # 224.x.x.x – 239.x.x.x (RFC 5771 multicast)
        r'255\.',
    ]

    compile_regexes = False
    # networks first, so that an address falls inside its network
    # whichever was seen first, and the IPv6 networks before the bare
    # addresses of either map
    allocation_steps = ((10, has_prefix_length, _nesting),
                        (30, no_prefix_length, None))
    # a network nests in those of its round only: the networks 'ip -o
    # addr' gives are placed with those of every other file
    prep_in_pass_one = True

    def __init__(self, *args, **kwargs):
        # per-instance state, so two maps in one process never share
        # networks or counters
        self._networks = {}        # real IPv4Network -> fake IPv4Network
        self._net_index = {}       # prefixlen -> {real net int -> fake net}
        self._bare_to_cidr = {}    # real bare str -> fake bare str
        self._host_cursor = {}     # fake IPv4Network -> next host offset
        # the fake side of the allocator: sorted (start, end) integer pairs
        # for every reserved range and allocated or loaded fake network
        # that is not inside another
        self._occupied = []
        # fake IPv4Network -> sorted (start, end) of the fake networks
        # placed inside it, as their real networks are inside its real one
        self._children = {}
        # every value given, as an integer; and every key's address with
        # its value's, as integers: where a network can go inside another
        # is read from these, see _block_free(). They are sorted only when
        # read, see _sort_given(): an insert in order for each value would
        # take time in the square of their number
        self._given = []
        self._given_real = []
        self._given_sorted = True
        # while load_config() runs, which adds to _given and _given_real
        # what insert_to_dataset() would, from what it parsed already
        self._loading = False
        # (fake IPv4Network, block size) -> the next place to try for a
        # network of that size inside it, see _nested_network()
        self._nest_cursor = {}
        # the real addresses in the fake pool, sorted, as integers: no
        # fake network is placed where it would hold one, see
        # _allocate_network(); and the same as a set
        self._real_in_pool = []
        self._real_set = set()
        self._regions = {}         # prefixlen -> base of its current region
        self._region_cursor = {}   # prefixlen -> next candidate int
        self._claimed_regions = set()  # every region base ever claimed
        for net in RESERVED:
            self._occupy(int(net.network_address), int(net.broadcast_address))
        # real networks that could not be placed and took a single address
        self._fallback_nets = set()
        self.fallback = []
        # the last single address handed out, as an integer
        self._single_cursor = SINGLE_START
        super().__init__(*args, **kwargs)

    def value_key(self, value):
        # a fake address is the same address with or without its netmask
        return value.split('/', maxsplit=1)[0]

    def fold_in_refusal(self, item, value):
        """Also where the value meets that of a network the map holds
        that the item is not in, see ``network_overlap()``."""
        held = self.lookup_table('held_networks', lambda: HeldNetworks(
            self._networks.items()))
        return super().fold_in_refusal(item, value) or \
            network_overlap(held, item, value, 4)

    def insert_to_dataset(self, item, value):
        super().insert_to_dataset(item, value)
        if self._loading:
            return
        try:
            real = int(ipaddress.IPv4Address(self.value_key(item)))
            fake = int(ipaddress.IPv4Address(self.value_key(value)))
        except ValueError:
            # load_config() refuses the entry
            return
        self._given.append(fake)
        self._given_real.append((real, fake))
        self._given_sorted = False

    def _sort_given(self):
        """Sort what insert_to_dataset() added to ``_given`` and
        ``_given_real`` since they were last read. Both are in order up to
        it, which the sort runs through once."""
        if not self._given_sorted:
            self._given.sort()
            self._given_real.sort()
            self._given_sorted = True

    def validate_item(self, item):
        try:
            ipaddress.IPv4Interface(item)
        except ValueError:
            return False
        return True

    def ip_in_dataset(self, ipaddr):
        """There are multiple ways in which an ip address could be handed to us
        in a way where we're matching against a previously obfuscated address.

        Here, match the ip address to any of the obfuscated addresses we've
        already created
        """
        return self.value_known(str(ipaddr))

    _filt_chars = '/=])'

    def get(self, item):
        """Ensure that when requesting an obfuscated address, we return a str
        object instead of an IPv(4|6)Address object
        """
        item = item.lstrip(self._filt_chars)

        if item in self.dataset:
            return self.dataset[item]

        if self.ignore_item(item):
            return item

        # a host stored with its netmask answers for its bare address too
        if '/' not in item and item in self._bare_to_cidr:
            return self._bare_to_cidr[item]

        # fallback to the default map behavior of adding it fresh
        return self.add(item)

    def known(self, item):
        value = self.dataset.get(item)
        if value is None and '/' not in item:
            value = self._bare_to_cidr.get(item)
        if value is not None or '/' not in item:
            return value
        try:
            iface = ipaddress.IPv4Interface(item)
        except ValueError:
            return None
        return known_interface(self, iface, str(iface.network))

    def short_starts(self):
        """The first octet, and the dot after it, of each network the map
        knows of a prefix length up to 24, as a line may write one by its
        first octets alone, see ``short_networks()``: a line that holds
        none writes none so.

        :rtype: ``tuple``
        """
        return self.lookup_table('short', self._short_starts)

    def _short_starts(self):
        starts = set()
        for real in self.dataset:
            address, _, plen = real.partition('/')
            if plen.isdigit() and int(plen) <= 24:
                starts.add(f"{address.split('.')[0]}.")
        return tuple(sorted(starts))

    def hex_values(self):
        """The addresses and network addresses the map knows, as 8 hex
        digits in upper case, as the kernel and chrony write them: real to
        fake in network byte order, and the same in reverse byte order.

        :rtype: ``tuple``, ``(dict, dict)``
        """
        return self.lookup_table('hex', self._hex_tables)

    def _hex_tables(self):
        big, little = {}, {}
        for real, fake in self.dataset.items():
            try:
                real_bytes = bytes(int(part) for part in
                                   real.split('/')[0].split('.'))
                fake_bytes = bytes(int(part) for part in
                                   fake.split('/')[0].split('.'))
            except ValueError:
                continue
            big.setdefault(real_bytes.hex().upper(), fake_bytes.hex().upper())
            little.setdefault(real_bytes[::-1].hex().upper(),
                              fake_bytes[::-1].hex().upper())
        return big, little

    def ignore_item(self, item):
        """Also a netmask, as OpenVPN's 'route 0.0.0.0 128.0.0.0' writes
        one, and a network of fewer than 8 bits, as '128.0.0.0/1': neither
        names a host or a site. A mask that starts with 255 is one of
        ``ignore_matches``.
        """
        if super().ignore_item(item):
            return True
        try:
            address = ipaddress.IPv4Interface(item)
        except ValueError:
            return False
        if '/' in item:
            return address.ip == address.network.network_address and \
                address.network.prefixlen < 8
        # the bits a mask clears are its last ones: one more than them is a
        # power of two, which shares no bit with them
        zeros = ~int(address.ip) & 0xffffffff
        return zeros & (zeros + 1) == 0

    def reserve(self, items):
        super().reserve(items)
        found = []
        for kate in items:
            try:
                found.append(_parsed(kate.lstrip(self._filt_chars))[0])
            except ValueError:
                continue
        self._note_real(found)

    def _note_real(self, addresses):
        """Note those of ``addresses``, the addresses of real items as
        ints, that are in the fake pool, see ``_first_real()``: those not
        noted yet, all at once, as an insert in order for each would take
        time in the square of their number."""
        crowd = {addr for addr in addresses
                 if POOL_START <= addr <= POOL_END} - self._real_set
        if crowd:
            self._real_set |= crowd
            # two runs in order, which sort() merges in one pass
            self._real_in_pool.extend(sorted(crowd))
            self._real_in_pool.sort()

    def _first_real(self, start, end):
        """The first real address between ``start`` and ``end``, or None: a
        fake network there would give out a real network, or an address
        some real host has, as a fake."""
        i = bisect.bisect_left(self._real_in_pool, start)
        if i < len(self._real_in_pool) and self._real_in_pool[i] <= end:
            return self._real_in_pool[i]
        return None

    def _real_edge(self, start, end):
        """``start`` or ``end`` where it is a real address, else None."""
        for edge in (start, end):
            if edge in self._real_set:
                return edge
        return None

    def candidate(self, item):
        item = item.lstrip(self._filt_chars)
        if item in self.dataset:
            return None
        if '/' not in item and item in self._bare_to_cidr:
            return None
        return super().candidate(item)

    def _enclosing_network(self, addr):
        """Find the smallest known real network that contains ``addr``, with
        one masked lookup per distinct prefix length, longest first.

        :param addr:    The address to place
        :type addr:     ``ipaddress.IPv4Address``

        :returns:       The real and fake networks, or ``(None, None)``
        :rtype:         ``tuple``
        """
        found = self._longest_match(self._net_index, addr)
        if found is None:
            return None, None
        net_int, plen, hit = found
        return ipaddress.IPv4Network((net_int, plen)), hit

    @staticmethod
    def _longest_match(index, addr, below=33):
        """The entry of ``index``, ``{prefixlen: {network int: value}}``,
        for the longest prefix shorter than ``below`` that holds ``addr``.

        :returns:   The network as an integer, its prefix length and the
                    value, or None
        :rtype:     ``tuple``
        """
        for plen in sorted(index, reverse=True):
            if plen >= below:
                continue
            # addr with its last 32 - plen bits cleared, its network address
            # at plen bits. addr has 32 bits, so the one bits the shift
            # pushes past bit 31 drop out at the first &, and the last &
            # changes nothing
            net_int = int(addr) & (0xFFFFFFFF << (32 - plen)) & 0xFFFFFFFF
            hit = index[plen].get(net_int)
            if hit is not None:
                return net_int, plen, hit
        return None

    def sanitize_item(self, item):
        """Given an IP address, sanitize it to an obfuscated network or host
        address as appropriate. The fake value carries a prefix length only
        when ``item`` did, and the same one.
        """

        addr = ipaddress.ip_interface(item)
        # no item is ever given itself
        self.reserve([item])
        if '/' not in item:
            return self._sanitize_host(addr.ip)
        network = addr.network
        if network.prefixlen == 32 or self._starts_at_zero(network):
            # a /32 names one host, never a network of its own
            return self._sanitize_host(addr.ip, prefix=network.prefixlen)
        fake_net = self._ensure_network(network)
        if addr.ip == network.network_address:
            # the fake network, or the fallback single with the prefix kept
            return self.dataset[str(network)]
        fake_host = self._known_bare(addr.ip)
        if fake_host is None:
            if fake_net is None:
                # hosts of a network that fell back are singles too
                fake_host = self._new_obfuscated_single_address()
            else:
                # in a network known inside this one, if its fake is
                # inside this one's fake as well
                inner, inner_fake = self._enclosing_network(addr.ip)
                if inner_fake is None or not inner_fake.subnet_of(fake_net):
                    inner, inner_fake = network, fake_net
                fake_host = str(self._allocate_host(inner_fake, addr.ip,
                                                    inner))
        self._bare_to_cidr[str(addr.ip)] = fake_host
        return f"{fake_host}/{network.prefixlen}"

    def implied_items(self, item):
        # an address written with its prefix length is given its network
        # with it: as a candidate, the network is placed with the others,
        # by its prefix length, before any address of the round
        try:
            addr = ipaddress.IPv4Interface(item.lstrip(self._filt_chars))
        except ValueError:
            return ()
        network = addr.network
        if addr.ip == network.network_address or \
                network.prefixlen == 32 or self._starts_at_zero(network):
            return ()
        return (str(network),)

    @staticmethod
    def _starts_at_zero(network):
        """Whether ``network`` starts at 0.0.0.0, which is never
        obfuscated with or without a prefix length: the default route is
        written 0.0.0.0/0. Such a network is given no fake, and an address
        written with its prefix length is placed as a host on its own.
        """
        return int(network.network_address) == 0

    def real_forms(self, item):
        # the address as found, and without its prefix length
        return (item, item.partition('/')[0])

    def is_real(self, value):
        return super().is_real(value) or value in self._bare_to_cidr

    def _known_bare(self, ip):
        """The bare fake already given to ``ip`` under another form, so one
        real address never has two fakes.
        """
        key = str(ip)
        if key in self._bare_to_cidr:
            return self._bare_to_cidr[key]
        return self.dataset.get(key)

    def _sanitize_host(self, ip, prefix=None):
        """Obfuscate one address: as already seen under another form, else
        inside its smallest known network if there is one, else as a single
        address.
        """
        fake = self._known_bare(ip)
        if fake is None:
            real_net, fake_net = self._enclosing_network(ip)
            if fake_net is not None:
                fake = str(self._allocate_host(fake_net, ip, real_net))
            else:
                fake = self._new_obfuscated_single_address()
        if prefix is None:
            return fake
        self._bare_to_cidr[str(ip)] = fake
        return f"{fake}/{prefix}"

    def _ensure_network(self, network):
        """The fake network for ``network``, allocated on first sight, or
        None for a network that could not be placed and took a single.
        """
        if network in self._fallback_nets:
            return None
        if network not in self._networks:
            try:
                self._new_obfuscated_network(network)
            except IPv4PoolExhausted as err:
                self._fall_back(network, err)
                return None
        return self._networks[network]

    def _fall_back(self, network, err):
        """Give ``network`` a single address with its real prefix length kept
        as text, record it in ``fallback`` so it is never read back as a
        network, and say so.
        """
        single = self._new_obfuscated_single_address()
        soslog.warning(
            f"[cleaner] No fake network for {network}: {err}. Using single "
            f"address {single} instead; its hosts become single addresses")
        self._fallback_nets.add(network)
        self.fallback.append(str(network))
        self.insert_to_dataset(str(network), f"{single}/{network.prefixlen}")

    def _index_network(self, network, fake_network):
        self._networks[network] = fake_network
        self._net_index.setdefault(network.prefixlen, {})[
            int(network.network_address)] = fake_network

    def _allocate_host(self, fake_net, real_ip, real_net):
        """The fake address for ``real_ip`` inside ``fake_net``. The real
        network and broadcast addresses map to the fake ones, which also
        covers both addresses of a /31; every other host takes the next
        unused offset from this network's cursor.
        """
        if real_ip == real_net.network_address:
            return fake_net.network_address
        if real_ip == real_net.broadcast_address:
            return fake_net.broadcast_address
        offset = self._host_cursor.get(fake_net, 1)
        last = fake_net.num_addresses - 1
        base = int(fake_net.network_address)
        children = self._children.get(fake_net, ())
        while offset < last:
            # the networks inside this one give their own hosts
            child = block_at(children, base + offset)
            if child is not None:
                offset = child[1] - base + 1
                continue
            candidate = fake_net.network_address + offset
            offset += 1
            if self.value_free(str(candidate)):
                self._host_cursor[fake_net] = offset
                return candidate
        self._host_cursor[fake_net] = offset
        # the fake network is full, which only happens when its addresses
        # were taken by values the file already held
        return ipaddress.IPv4Address(self._new_obfuscated_single_address())

    @staticmethod
    def _is_edge(fake_ip, fake_net):
        """Whether ``fake_ip`` is the network or broadcast address of
        ``fake_net``. A real network's own two edge addresses map to these
        without taking a host offset, so they say nothing about the
        network's host cursor.
        """
        return fake_ip in (fake_net.network_address,
                           fake_net.broadcast_address)

    def _new_obfuscated_single_address(self):
        """The next single address: sequential from the cursor, skipping last
        octets 0 and 255 and any value this map already knows. Past the end
        of the range, the first free one from its start, as a loaded value
        near the end may have moved the cursor there.
        """
        for cursor in itertools.chain(
                range(self._single_cursor + 1, SINGLE_END + 1),
                range(SINGLE_START + 1, self._single_cursor + 1)):
            if cursor % 256 in (0, 255):
                continue
            _addr = str(ipaddress.IPv4Address(cursor))
            if self.value_free(_addr):
                self._single_cursor = cursor
                return _addr
        raise IPv4PoolExhausted('no single IPv4 address left between '
                                '98.0.0.1 and 99.255.255.254')

    def _new_obfuscated_network(self, network):
        """Allocate and record the fake network for ``network``, keeping its
        prefix length: inside the fake of the smallest known network that
        holds it, where there is room, else on its own. Raises
        ``IPv4PoolExhausted`` when nothing fits.
        """
        fake = self._nested_network(network)
        if fake is None:
            fake = self._allocate_network(network.prefixlen)
        # never stored where it is refused, so never written or kept
        refused = self.refusal(str(network), str(fake))
        if refused:
            raise ValueError(f"refused '{fake}' for '{network}': {refused}")
        self._index_network(network, fake)
        self.insert_to_dataset(str(network), str(fake))
        return fake

    def _nested_network(self, network):
        """A fake for ``network`` inside the fake of the smallest known
        network that holds it, so that its hosts are in that network as
        the real ones are, or None where no known network holds it or its
        fake has no room. The block is aligned and free for it, see
        ``_block_free()``, and is the fake's first or last only where
        ``network`` starts or ends where its parent does. Tried first are
        the blocks that hold values its own addresses were given, as
        where its parent gave its hosts their values before it was known;
        then its parent's first or last block where it may take one; then
        the others in order, from where the last network of its size was
        placed in that fake.

        :param network: The real network
        :type network:  ``ipaddress.IPv4Network``

        :rtype:     ``ipaddress.IPv4Network`` or None
        """
        found = self._longest_match(self._net_index, network.network_address,
                                    below=network.prefixlen)
        if found is None:
            return None
        self._sort_given()
        net_int, plen, fake_parent = found
        parent = ipaddress.IPv4Network((net_int, plen))
        size = network.num_addresses
        base = int(fake_parent.network_address)
        count = fake_parent.num_addresses // size
        lowest = 0 if network.network_address == parent.network_address \
            else 1
        highest = count - 1 \
            if network.broadcast_address == parent.broadcast_address \
            else count - 2
        children = self._children.setdefault(fake_parent, [])

        def placed(slot, real_in):
            start = base + slot * size
            if not self._block_free(network, start, start + size - 1,
                                    children, real_in):
                return None
            bisect.insort(children, (start, start + size - 1))
            return ipaddress.IPv4Network((start, network.prefixlen))

        lo = bisect.bisect_left(self._given_real,
                                (int(network.network_address), -1))
        hi = bisect.bisect_right(self._given_real,
                                 (int(network.broadcast_address), math.inf))
        preferred = [(fake - base) // size
                     for _, fake in self._given_real[lo:hi]
                     if 0 <= fake - base < fake_parent.num_addresses]
        preferred += [slot for slot in (0, count - 1)
                      if slot in (lowest, highest)]
        key = (fake_parent, size)
        cursor = self._nest_cursor.get(key, 1)
        # as in _allocate_network(), a block that holds no real address,
        # or else one whose own two are not
        for real_in in (self._first_real, self._real_edge):
            tried = set()
            for slot in preferred:
                if slot in tried or not lowest <= slot <= highest:
                    continue
                tried.add(slot)
                fake = placed(slot, real_in)
                if fake is not None:
                    return fake
            for slot in range(cursor, count - 1):
                if slot in tried:
                    continue
                fake = placed(slot, real_in)
                if fake is not None:
                    self._nest_cursor[key] = slot + 1
                    return fake
        self._nest_cursor[key] = max(cursor, count - 1)
        return None

    def _block_free(self, network, start, end, children, real_in):
        """Whether the aligned block from ``start`` to ``end`` can be the
        fake of ``network``: ``real_in()`` finds no real address of the run
        in it, see ``_allocate_network()``, no other fake network is in it
        or holds it, and every value in it is that of an address in
        ``network``, its network and broadcast addresses only at the
        block's first and last, so that no value moves to a network its
        address is not in.
        """
        if real_in(start, end) is not None:
            return False
        # aligned blocks either nest or are apart: one in the way holds
        # the start or is inside this block
        i = bisect.bisect_left(children, (start, -1))
        if block_at(children, start) is not None or \
                (i < len(children) and children[i][0] <= end):
            return False
        first = int(network.network_address)
        last = int(network.broadcast_address)
        for at in range(bisect.bisect_left(self._given, start),
                        bisect.bisect_right(self._given, end)):
            fake = self._given[at]
            real = self.values.get(str(ipaddress.IPv4Address(fake)))
            try:
                real = int(ipaddress.IPv4Address(real))
            except ValueError:
                return False
            if not first <= real <= last or \
                    (fake == start) != (real == first) or \
                    (fake == end) != (real == last):
                return False
        return True

    def _region_blocker(self, start, end):
        """The end of a claimed region overlapping the range, or None."""
        for base in self._claimed_regions:
            if base <= end and base + REGION_SIZE - 1 >= start:
                return base + REGION_SIZE - 1
        return None

    def _free_regions(self):
        """Each in-pool /8 that no prefix length has claimed and no single
        occupied block covers entirely, lowest first.
        """
        for base in range(POOL_START, POOL_END + 1, REGION_SIZE):
            if base in self._claimed_regions:
                continue
            end = base + REGION_SIZE - 1
            blocker = self._blocker(base, end)
            if blocker and blocker[0] <= base and blocker[1] >= end:
                continue
            yield base

    def _place_in_region(self, plen, base, cursor, real_in):
        """The first free aligned /``plen`` from ``cursor`` to the end of
        the region at ``base``, for which ``real_in()`` finds no real
        address, occupied and with the prefix length's cursor moved past
        it, or None where there is no room.
        """
        size = 1 << (32 - plen)
        region_end = base + REGION_SIZE - 1
        start = _align_up(cursor, size)
        while start + size - 1 <= region_end:
            end = start + size - 1
            blocker = self._blocker(start, end)
            real = real_in(start, end)
            if blocker is None and real is None:
                self._occupy(start, end)
                self._region_cursor[plen] = end + 1
                return ipaddress.IPv4Network((start, plen))
            past = max(blocker[1] if blocker else 0, real or 0)
            start = _align_up(past + 1, size)
        return None

    def _place_large(self, plen, size, real_in):
        """The first aligned /``plen`` of the pool, ``size`` addresses,
        that no fake network or region is in the way of and for which
        ``real_in()`` finds no real address, occupied, or None.
        """
        start = POOL_START
        while start + size - 1 <= POOL_END:
            end = start + size - 1
            blocker = self._blocker(start, end)
            region_end = self._region_blocker(start, end)
            real = real_in(start, end)
            if blocker is None and region_end is None and real is None:
                self._occupy(start, end)
                return ipaddress.IPv4Network((start, plen))
            past = max(blocker[1] if blocker else 0, region_end or 0,
                       real or 0)
            start = _align_up(past + 1, size)
        return None

    def _allocate_network(self, plen):
        """The next free fake network of ``plen`` bits: an aligned block from
        the pool for /8 and shorter, otherwise the next slot in the prefix
        length's region, claiming a new region when the current one is full.
        The block holds no real address, or else, as where a report's few
        thousand public addresses leave none of a /8 or a /10, its own two
        are not: the hosts and the networks given values inside it are each
        kept off real addresses, see ``value_free()`` and ``_block_free()``.

        :param plen:    The prefix length to allocate
        :type plen:     ``int``

        :returns:       The fake network
        :rtype:         ``ipaddress.IPv4Network``
        """
        if plen < 3:
            raise IPv4PoolExhausted(f"a /{plen} does not fit the fake pool")
        # the number of addresses in a /plen, 2 ** (32 - plen)
        size = 1 << (32 - plen)
        for real_in in (self._first_real, self._real_edge):
            if plen <= 8:
                placed = self._place_large(plen, size, real_in)
            else:
                placed = self._place_regional(plen, real_in)
            if placed is not None:
                return placed
        raise IPv4PoolExhausted(f"no room left in the fake pool for a "
                                f"/{plen}")

    def _place_regional(self, plen, real_in):
        """The next slot for a /``plen`` in the prefix length's region, or
        in a region claimed for it, see ``_place_in_region()``, or None.
        """
        if plen in self._regions:
            placed = self._place_in_region(plen, self._regions[plen],
                                           self._region_cursor[plen], real_in)
            if placed is not None:
                return placed
        # a region is claimed only for a network placed in it, so one that
        # fits nowhere leaves every region to the other prefix lengths
        for base in self._free_regions():
            placed = self._place_in_region(plen, base, base, real_in)
            if placed is not None:
                self._regions[plen] = base
                self._claimed_regions.add(base)
                return placed
        return None

    def export_section(self):
        section = super().export_section()
        section['fallback'] = list(self.fallback)
        return section

    def load_config(self, entries, section=None):
        """Rebuild the network index, the bare-to-CIDR table, the host
        cursors and the allocator positions from the section. Each entry
        shape has one rule, so the result does not depend on the order the
        entries are read in.
        """
        # 0.0.0.0 is never obfuscated, whatever a file holds for it
        entries = {item: value for item, value in entries.items()
                   if item.split('/', maxsplit=1)[0] != '0.0.0.0'}
        # the fake networks placed before this load, as by an earlier one
        # or by the run, see fold_in()
        held = set(self._networks.values())
        self._loading = True
        try:
            super().load_config(entries, section)
        finally:
            self._loading = False
        self.fallback = list(dict.fromkeys(self.fallback + [
            net for net in (section or {}).get('fallback', [])
            if net.split('/', maxsplit=1)[0] != '0.0.0.0']))
        fallen = set(self.fallback)
        highest_host = {}     # fake IPv4Network -> highest fake host int
        bare_fakes = []
        loaded_nets = []
        real_ints = []
        for item, value in entries.items():
            # an entry that is not a pair of addresses raises, and the
            # section is discarded
            real_int, real = _parsed(item)
            fake_int, fake = _parsed(value)
            real_ints.append(real_int)
            # no value given from here on is a real address of the file,
            # as no value of this run is one of the run's
            self._reserved.update(self.real_forms(item))
            self._given.append(fake_int)
            self._given_real.append((real_int, fake_int))
            if '/' not in item:
                bare_fakes.append(fake.ip)
                continue
            if str(real.network) in fallen:
                # a network that took a single, or a host under it: never a
                # network, never a block, its single advances that cursor
                self._fallback_nets.add(real.network)
                bare_fakes.append(fake.ip)
                if real.ip != real.network.network_address:
                    self._bare_to_cidr[str(real.ip)] = str(fake.ip)
            elif real.network.prefixlen == 32 or \
                    self._starts_at_zero(real.network):
                self._bare_to_cidr[str(real.ip)] = str(fake.ip)
                bare_fakes.append(fake.ip)
            elif real.ip == real.network.network_address:
                self._index_network(real.network, fake.network)
                loaded_nets.append(fake.network)
            else:
                self._bare_to_cidr[str(real.ip)] = str(fake.ip)
                bare_fakes.append(fake.ip)
        self._given_sorted = False
        self._note_real(real_ints)
        fake_index = self._place_loaded(loaded_nets, held)
        # a host's fake inside a loaded fake network advances the cursor of
        # the smallest that holds it; any other inside the single range
        # advances that cursor
        for fake_ip in bare_fakes:
            found = self._longest_match(fake_index, fake_ip)
            if found is not None:
                fake_net = found[2]
                if not self._is_edge(fake_ip, fake_net):
                    highest_host[fake_net] = max(
                        highest_host.get(fake_net, 0), int(fake_ip))
            elif SINGLE_START < int(fake_ip) <= SINGLE_END:
                self._single_cursor = max(self._single_cursor, int(fake_ip))
        for fake_net, highest in highest_host.items():
            self._host_cursor[fake_net] = max(
                self._host_cursor.get(fake_net, 1),
                highest - int(fake_net.network_address) + 1)

    def _place_loaded(self, fakes, held=frozenset()):
        """Occupy the loaded fake networks ``fakes``: each inside the
        smallest other that holds it, as a network placed there is, and
        the rest on their own. A length's region is the /8 of the pool
        holding its highest fake on its own, and its cursor sits just past
        that fake. The fake networks in ``held`` were placed before, and
        are only looked at.

        :returns:   Every fake network, ``{prefixlen: {int: network}}``
        :rtype:     ``dict``
        """
        fake_index = {}
        highest_net = {}      # prefixlen -> highest fake network end int
        for fake in sorted(set(fakes) | held,
                           key=lambda net: (net.prefixlen,
                                            net.network_address)):
            start = int(fake.network_address)
            end = int(fake.broadcast_address)
            found = self._longest_match(fake_index, fake.network_address,
                                        below=fake.prefixlen)
            if found is not None:
                if fake not in held:
                    bisect.insort(self._children.setdefault(found[2], []),
                                  (start, end))
            else:
                if fake not in held:
                    self._occupy(start, end)
                if fake.prefixlen > 8 and POOL_START <= start <= POOL_END:
                    self._claimed_regions.add(start - start % REGION_SIZE)
                    highest_net[fake.prefixlen] = max(
                        highest_net.get(fake.prefixlen, 0), end)
            fake_index.setdefault(fake.prefixlen, {})[start] = fake
        for plen, end in highest_net.items():
            self._regions[plen] = end - end % REGION_SIZE
            self._region_cursor[plen] = end + 1
        return fake_index
