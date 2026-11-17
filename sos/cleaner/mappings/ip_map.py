# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import logging
import re

from sos.cleaner.mappings import OccupiedRanges, SoSMap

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


def _align_up(value, size):
    return (value + size - 1) // size * size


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

    ignore_matches = [
        r'127.*',
        r'::1',
        r'0\.(.*)?',
        r'1\.(.*)?',
        r'8.8.8.8',
        r'8.8.4.4',
        r'169.254.*',
        r'2(2[4-9]|3[0-9])\.',   # 224.x.x.x – 239.x.x.x (RFC 5771 multicast)
        r'255.*',
    ]

    compile_regexes = False

    def __init__(self, *args, **kwargs):
        # per-instance state, so two maps in one process never share
        # networks or counters
        self._networks = {}        # real IPv4Network -> fake IPv4Network
        self._net_index = {}       # prefixlen -> {real net int -> fake net}
        self._bare_to_cidr = {}    # real bare str -> fake bare str
        self._host_cursor = {}     # fake IPv4Network -> next host offset
        # the fake side of the allocator: sorted (start, end) integer pairs
        # for every reserved range and allocated or loaded fake network
        self._occupied = []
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

    def _string_key_pattern(self, key):
        # a digit, or a dot and a digit, on either side means the string
        # holds a longer address that merely contains this one
        return rf'(?<!\d)(?<!\d\.){re.escape(key)}(?!\d)(?!\.\d)'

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
    def _longest_match(index, addr):
        """The entry of ``index``, ``{prefixlen: {network int: value}}``,
        for the longest prefix that holds ``addr``.

        :returns:   The network as an integer, its prefix length and the
                    value, or None
        :rtype:     ``tuple``
        """
        for plen in sorted(index, reverse=True):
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
                fake_host = str(self._allocate_host(fake_net, addr.ip,
                                                    network))
        self._bare_to_cidr[str(addr.ip)] = fake_host
        return f"{fake_host}/{network.prefixlen}"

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
        while offset < last:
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
        octets 0 and 255 and any value this map already knows.
        """
        cursor = self._single_cursor
        while True:
            cursor += 1
            if cursor > SINGLE_END:
                raise IPv4PoolExhausted(
                    'no single IPv4 address left between 98.0.0.1 and '
                    '99.255.255.254')
            if cursor % 256 in (0, 255):
                continue
            _addr = str(ipaddress.IPv4Address(cursor))
            if self.value_free(_addr):
                self._single_cursor = cursor
                return _addr

    def _new_obfuscated_network(self, network):
        """Allocate and record the fake network for ``network``, keeping its
        prefix length. Raises ``IPv4PoolExhausted`` when nothing fits.
        """
        fake = self._allocate_network(network.prefixlen)
        self._index_network(network, fake)
        self.insert_to_dataset(str(network), str(fake))
        return fake

    def _region_blocker(self, start, end):
        """The end of a claimed region overlapping the range, or None."""
        for base in self._claimed_regions:
            if base <= end and base + REGION_SIZE - 1 >= start:
                return base + REGION_SIZE - 1
        return None

    def _next_free_region(self):
        """The lowest in-pool /8 that no prefix length has claimed and no
        single occupied block covers entirely.
        """
        for base in range(POOL_START, POOL_END + 1, REGION_SIZE):
            if base in self._claimed_regions:
                continue
            end = base + REGION_SIZE - 1
            blocker = self._blocker(base, end)
            if blocker and blocker[0] <= base and blocker[1] >= end:
                continue
            return base
        raise IPv4PoolExhausted('no free /8 region left between 100.0.0.0 '
                                'and 223.255.255.255')

    def _allocate_network(self, plen):
        """The next free fake network of ``plen`` bits: an aligned block from
        the pool for /8 and shorter, otherwise the next slot in the prefix
        length's region, claiming a new region when the current one is full.

        :param plen:    The prefix length to allocate
        :type plen:     ``int``

        :returns:       The fake network
        :rtype:         ``ipaddress.IPv4Network``
        """
        if plen < 3:
            raise IPv4PoolExhausted(f"a /{plen} does not fit the fake pool")
        # the number of addresses in a /plen, 2 ** (32 - plen)
        size = 1 << (32 - plen)
        if plen <= 8:
            start = POOL_START
            while start + size - 1 <= POOL_END:
                end = start + size - 1
                blocker = self._blocker(start, end)
                region_end = self._region_blocker(start, end)
                if blocker is None and region_end is None:
                    self._occupy(start, end)
                    return ipaddress.IPv4Network((start, plen))
                past = max(blocker[1] if blocker else 0, region_end or 0)
                start = _align_up(past + 1, size)
            raise IPv4PoolExhausted(f"no room left in the fake pool for a "
                                    f"/{plen}")
        while True:
            if plen not in self._regions:
                base = self._next_free_region()
                self._regions[plen] = base
                self._region_cursor[plen] = base
                self._claimed_regions.add(base)
            region_end = self._regions[plen] + REGION_SIZE - 1
            start = _align_up(self._region_cursor[plen], size)
            while start + size - 1 <= region_end:
                end = start + size - 1
                blocker = self._blocker(start, end)
                if blocker is None:
                    self._occupy(start, end)
                    self._region_cursor[plen] = end + 1
                    return ipaddress.IPv4Network((start, plen))
                start = _align_up(blocker[1] + 1, size)
            # the region is full; the next pass claims another
            del self._regions[plen]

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
        super().load_config(entries, section)
        self.fallback = [net for net in (section or {}).get('fallback', [])
                         if net.split('/', maxsplit=1)[0] != '0.0.0.0']
        fallen = set(self.fallback)
        highest_host = {}     # fake IPv4Network -> highest fake host int
        highest_net = {}      # prefixlen -> highest fake network end int
        bare_fakes = []
        for item, value in entries.items():
            # an entry that is not a pair of addresses raises, and the
            # section is discarded
            real = ipaddress.IPv4Interface(item)
            fake = ipaddress.IPv4Interface(value)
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
                start = int(fake.network.network_address)
                end = int(fake.network.broadcast_address)
                self._occupy(start, end)
                plen = fake.network.prefixlen
                if plen > 8:
                    self._claimed_regions.add(start - start % REGION_SIZE)
                    highest_net[plen] = max(highest_net.get(plen, 0), end)
            else:
                self._bare_to_cidr[str(real.ip)] = str(fake.ip)
                if not self._is_edge(fake.ip, fake.network):
                    highest_host[fake.network] = max(
                        highest_host.get(fake.network, 0), int(fake.ip))
        # a bare fake inside a loaded fake network advances that network's
        # cursor; any other inside the single range advances that cursor
        fake_index = {}
        for fake_net in self._networks.values():
            fake_index.setdefault(fake_net.prefixlen, {})[
                int(fake_net.network_address)] = fake_net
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
            self._host_cursor[fake_net] = \
                highest - int(fake_net.network_address) + 1
        # a length's region is the /8 holding its highest loaded fake and
        # its cursor sits just past that fake
        for plen, end in highest_net.items():
            self._regions[plen] = end - end % REGION_SIZE
            self._region_cursor[plen] = end + 1
