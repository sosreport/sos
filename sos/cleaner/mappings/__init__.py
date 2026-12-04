# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import bisect
import contextlib
import ipaddress
import itertools
import logging
import math
import os
import re

from sos.cleaner.exceptions import CleanerFatalError
from sos.cleaner.mapfile import newer_version, without_identities


soslog = logging.getLogger('sos')

# the basic token splitter: whatever is not a lower-case letter or a digit
BASIC_SPLIT = re.compile(r'[^a-z0-9]+')
# a table for bytes.translate() that does the same to UTF-8, where a byte
# below 0x80 is always a character of its own: every byte that is not such
# a letter or digit becomes a space
_SPLIT_TABLE = bytes(
    byte if chr(byte) in 'abcdefghijklmnopqrstuvwxyz0123456789' else 0x20
    for byte in range(256))
# a group of complex items of this size or smaller is looked for item by
# item, see SoSMap._complex_in()
SMALL_GROUP = 8
# where a backslash escape ends, as JSON and C write a newline, '\n', a
# tab, '\t', or a character, '\u0027', and systemd a '-' in a unit's name,
# '\x2d', or a terminal's color sequence does, '[1;32m' after the escape
# character however that is written: a word may start there, though a
# letter or digit is right before it. After two backslashes, the first
# escapes the second, and what follows is no escape. The sequence '[m' is
# one only after an escape character, as '[mail]' starts so too
ESCAPE_END = (r'(?<=(?<!\\)\\[ntr])|(?<=(?<!\\)\\u[0-9a-fA-F]{4})|'
              r'(?<=(?<!\\)\\x[0-9a-fA-F]{2})|'
              r'(?<=m)(?:(?<=[\[;][0-9]m)|(?<=[\[;][0-9]{2}m)|'
              r'(?<=[\[;][0-9]{3}m)|(?<=\x1b\[m)|(?<=(?:033|[x0]1b)\[m))')
# the word after each such escape, in a line in lower case
_ESCAPED_WORD = re.compile(
    r'(?<!\\)\\(?:[ntr]|u[0-9a-f]{4}|x[0-9a-f]{2})([a-z0-9]+)')
_COLORED_WORD = re.compile(
    r'[\[;](?:[0-9]{1,3}|(?<=\x1b\[)|(?<=(?:033|[x0]1b)\[))m([a-z0-9]+)')
# a split of the line as read at a color code that lost its escape and
# '[', as in 'gibsonB;0m', as well: in lower case, the code's 'B' is one
# with the word before it. A strict split alone ends a word there
_LOST_COLOR_SPLIT = re.compile(r'(?:B(?:;[0-9]+)+m|[^a-zA-Z0-9])+')
# where an escape that ends in a hex digit ends: rsyslog's '#012' for a
# newline, an octal '\040', a URL's '%20', '\x20' and '\u0027'. An address
# may start there, and a word after the first three with
# --strict-tokenisation alone
ADDRESS_ESCAPE = (r'(?<=[0-9a-fA-F])(?:(?<=(?<!\\)[#\\][0-7]{3})|'
                  r'(?<=%[0-9a-fA-F]{2})|(?<=(?<!\\)\\x[0-9a-fA-F]{2})|'
                  r'(?<=(?<!\\)\\u[0-9a-fA-F]{4}))')
# a value of one of the maps of words, the user names', the keywords' and
# a domain's label's, which a report cleaned before may hold where another
# of them would find an item: a login that is a person's name joined, as
# 'astrid.nymoen', is written with the keyword map's value
WORD_VALUE = re.compile(r'^obfuscated(?:user|word|domain)[0-9]+$')

# Ordinary words that hosts are often named after. The short name of
# a host is replaced wherever it stands alone, as in a log line or a
# shell prompt, so a 'time.example.com' found in a file would have the
# word 'time' replaced in every 'real-time' and 'time_t' of the report.
# For a name on this list only the full name is replaced, unless the
# preppers found it to be a host of the report itself, see
# SoSHostnameMap.mark_known(): where the reporting host is called
# 'mail', that word at the start of its log lines is its name. A word
# missing here is replaced as any other short name is; one of three
# characters or fewer is left alone already. The user name prepper
# takes no cut name for one of these words or of PATH_WORDS.
COMMON_WORDS = frozenset((
    'admin', 'ansible', 'apps', 'auth', 'backup', 'build', 'cache',
    'client', 'cluster', 'console', 'corp', 'data', 'database', 'demo',
    'directory', 'docker', 'files', 'firewall', 'gateway', 'gitlab',
    'grafana', 'home', 'host', 'imap', 'jenkins', 'kerberos', 'kernel',
    'kibana', 'login', 'logs', 'mail', 'master', 'metadata', 'mirror',
    'monitor', 'nagios', 'nexus', 'node', 'office', 'portal', 'print',
    'printer', 'prod', 'proxy', 'puppet', 'registry', 'repo', 'router',
    'satellite', 'server', 'services', 'share', 'smtp', 'stage',
    'staging', 'storage', 'syslog', 'test', 'time', 'user', 'vault',
    'wiki', 'zabbix',
))

# Words sos itself writes in the paths of common reports, as the
# 'system' of usr/lib/systemd/system and the 'audit' of
# var/log/audit/audit.log, that sites also name hosts by. One is kept
# as a common word is: a single host called 'system' would otherwise
# rename every file under usr/lib/systemd/system. A word goes here
# when it is a whole word of the fixed paths sos writes for common
# reports, plausible as a host's short name, longer than three
# characters, and replacing it would rename paths. The words of the
# names of the plugins that ran are kept the same way, see
# SoSHostnameMap.leave_report_words().
PATH_WORDS = frozenset((
    'audit', 'boot', 'cloud', 'compute', 'config', 'controller', 'group',
    'journal', 'linux', 'local', 'network', 'secure', 'security',
    'shell', 'status', 'system', 'worker',
    # of sos_commands/, sos_reports/ and sos_strings/, which a second
    # run and support tools look for by name
    'commands', 'reports', 'strings',
    # systemd's unit types, as of basic.target.wants
    'automount', 'device', 'mount', 'path', 'scope', 'service', 'slice',
    'socket', 'swap', 'target', 'timer',
))
# what a '-' of an item is written as: itself, doubled in a device mapper
# name, as 'fedora_osl--db07-root' for a volume group named after the host
# 'osl-db07', or as systemd escapes one or both
_HYPHEN = r'(?:--?|(?:\\x2d){1,2})'


class LineTokens():
    """The tokens of one line as it was read, split once per splitter and
    shared by every token-lookup map that cleans the line, as every parser
    reads the line as read, see ``LineClaims``.

    :param line:    The line as read
    :type line:     ``str``
    """

    def __init__(self, line):
        self.line = line
        self.lower = line.lower()
        self._sets = {}

    def get(self, splitter):
        """The line's tokens under ``splitter``."""
        try:
            return self._sets[splitter]
        except KeyError:
            tokens = set()
            for piece in _pieces(self.lower):
                if splitter is BASIC_SPLIT:
                    # the same tokens as the regex gives, in less than
                    # half the time
                    tokens.update(
                        piece.encode('utf-8', 'surrogatepass')
                        .translate(_SPLIT_TABLE).decode('ascii').split())
                else:
                    tokens.update(splitter.split(piece))
            tokens.discard('')
            if '\\' in self.lower:
                # the word after an escape, 'gibson' in '\ngibson', as well
                # as the word with the escape's letter, which may be one
                # too, as 'nikon' in 'ELLINGSON\nikon'
                tokens.update(match.group(1) for match
                              in _ESCAPED_WORD.finditer(self.lower))
            if '[' in self.lower:
                tokens.update(match.group(1) for match
                              in _COLORED_WORD.finditer(self.lower))
            if splitter is SoSMap.strict_split and 'B;' in self.line:
                for pump_the_jam in _pieces(self.line):
                    tokens.update(
                        word.lower() for word
                        in _LOST_COLOR_SPLIT.split(pump_the_jam) if word)
            self._sets[splitter] = tokens
            return tokens


# the length of the pieces a long line's tokens are split from, so that
# they are never all in one list; and where one may end: right after a
# character that every splitter splits at, and that no escape a strict
# one takes whole holds
_PIECE = 1 << 16
_PIECE_END = re.compile(r'[ ,"\t]')


def _pieces(text):
    """``text`` in pieces of about ``_PIECE`` characters or more, each
    ending where ``_PIECE_END`` matches, or at the end: no token spans two.
    """
    start = 0
    while len(text) - start > _PIECE:
        seek_us = _PIECE_END.search(text, start + _PIECE)
        if seek_us is None:
            break
        end = seek_us.end()
        yield text[start:end]
        start = end
    yield text[start:] if start else text


def item_pattern(item):
    """The pattern of ``item`` as it is written, but for its '-', see
    _HYPHEN."""
    return re.escape(item).replace(r'\-', _HYPHEN)


def words_pattern(item, joiners='._-'):
    """The pattern of ``item``, as ``item_pattern()`` gives it, but for a
    run of spaces between two of its words, as in a full name: there any
    run of spaces or of ``joiners`` stands, as 'dade.murphy@' and
    'Dade_Murphy' write 'Dade Murphy'."""
    payphone = rf'[\s{re.escape(joiners)}]'
    if '-' in joiners:
        payphone = rf'(?:{payphone}|\\x2d)'
    joint = f'{payphone}+'
    return joint.join(item_pattern(word) for word in item.split())


def has_prefix_length(item, _kind=None):
    """Whether ``item`` is written with a prefix length, as a network is,
    for the allocation steps of the address maps."""
    return '/' in item


def no_prefix_length(item, _kind=None):
    """Whether ``item`` is written without a prefix length."""
    return '/' not in item


# what stands right before and right after an item found as a whole word,
# see SoSMap._apply_word_boundaries(): no letter or digit touches it, or an
# escape ends right before it. A word boundary would do for the right side
# only if every item ended in a letter or digit: 'c++' and 'corp.' do not
WORD_BEFORE = rf'(?:(?<![a-z0-9])|{ESCAPE_END})'
WORD_AFTER = r'(?![a-z0-9])'
# with strict tokenisation, also an escape sequence: %XX (e.g., %1B), #NNN
# (e.g., #033), or an ANSI ending ([\[0-9;][0-9]m). The 3-char ANSI
# lookbehind avoids false hits on non-ANSI suffixes like "v2m" (v not in
# [\[0-9;]): lookbehinds are fixed-width, so the full ANSI pattern is
# unusable here; [\[0-9;] matches '[' (real ANSI) or ';'/digit (corrupted
# ANSI). After it, not a letter or digit, which lets the %XX and #NNN
# sequences through, or a real or corrupted ANSI sequence, which starts
# with a letter
STRICT_BEFORE = (r'(?:(?<=%[0-9a-fA-F]{2})|(?<=#[0-9]{3})|'
                 rf'(?<=[\[0-9;][0-9]m)|{ESCAPE_END}|(?<![a-z0-9]))')
STRICT_AFTER = r'(?:(?![a-z0-9])|(?=B(?:;[0-9]+)+m))'
_EDGES = {strict: (re.compile(before, re.I), re.compile(after, re.I))
          for strict, before, after in ((False, WORD_BEFORE, WORD_AFTER),
                                        (True, STRICT_BEFORE, STRICT_AFTER))}


class WholeWord():
    """The regex ``SoSMap.get_regex_result()`` gives an item written as it
    is found: the item is looked for alone, and only where it is found is
    what stands around it looked at, with the patterns all items share.
    It finds what the item's whole regex finds, which takes some ten
    times as long to compile, and an archive may list tens of thousands
    of logins, see the usernames prepper.

    :param pattern: The item, escaped
    :type pattern:  ``str``

    :param strict:  Whether escape sequences end words too
    :type strict:   ``bool``
    """

    def __init__(self, pattern, strict):
        self._item = re.compile(pattern, re.I)
        self._before, self._after = _EDGES[strict]

    def finditer(self, line):
        at = 0
        while True:
            match = self._item.search(line, at)
            if match is None:
                return
            if self._before.match(line, match.start()) and \
                    self._after.match(line, match.end()):
                yield match
                at = match.end()
            else:
                at = match.start() + 1

    def search(self, line):
        return next(self.finditer(line), None)


class _ItemRegexes(dict):
    """A token-lookup map's regex of each item, compiled the first time a
    line holds the item rather than for every item a map loads.

    :param items:   The items the map has regexes for
    :type items:    ``set``

    :param make:    Compiles the regex of an item
    :type make:     callable
    """

    def __init__(self, items, make):
        super().__init__()
        self._items = items
        self._make = make

    def __missing__(self, item):
        if item not in self._items:
            raise KeyError(item)
        regex = self[item] = self._make(item)
        return regex


def block_at(blocks, value):
    """The ``(start, end)`` of sorted, disjoint ``blocks`` that holds
    ``value``, or None."""
    i = bisect.bisect_right(blocks, (value, math.inf)) - 1
    if i >= 0 and blocks[i][1] >= value:
        return blocks[i]
    return None


class OccupiedRanges():
    """For the address maps: the integer ranges of fake addresses taken,
    kept in ``self._occupied`` as sorted ``(start, end)`` pairs that never
    overlap each other.
    """

    # the map's own list, which it sets before it occupies anything
    _occupied: list

    def _occupy(self, start, end):
        bisect.insort(self._occupied, (start, end))

    def _blocker(self, start, end):
        """The occupied interval overlapping ``start`` to ``end``, or None.
        Intervals never overlap each other, so only the one with the largest
        start not past ``end`` can overlap the range.
        """
        # math.inf is past every address, so (end, math.inf) sorts after
        # every interval that starts at or before end
        i = bisect.bisect_right(self._occupied, (end, math.inf)) - 1
        if i >= 0 and self._occupied[i][1] >= start:
            return self._occupied[i]
        return None


class HeldNetworks():
    """The fake networks a map holds, ``(real, fake)`` pairs of
    ``ipaddress`` networks of one version, looked up as
    ``network_overlap()`` needs them: by prefix length those that hold a
    block, and by bisection those inside it. A block that meets another
    holds it or is inside it.
    """

    def __init__(self, pairs):
        self.by_length = {}
        rainbow = []
        for real, fake in pairs:
            start = int(fake.network_address)
            self.by_length.setdefault(fake.prefixlen, {})[start] = (real, fake)
            rainbow.append((start, fake.prefixlen, real, fake))
        rainbow.sort(key=lambda block: block[:2])
        self.starts = [block[0] for block in rainbow]
        self.pairs = [block[2:] for block in rainbow]
        self.lengths = sorted(self.by_length)

    def around(self, fake):
        """The held pairs whose fake network holds ``fake`` or is it"""
        start = int(fake.network_address)
        bits = fake.max_prefixlen
        for length in self.lengths:
            if length > fake.prefixlen:
                return
            mask = ((1 << length) - 1) << (bits - length)
            held = self.by_length[length].get(start & mask)
            if held is not None:
                yield held

    def inside(self, fake):
        """The held pairs whose fake network is inside ``fake``, smaller"""
        index = bisect.bisect_left(self.starts, int(fake.network_address))
        end = int(fake.broadcast_address)
        while index < len(self.starts) and self.starts[index] <= end:
            if self.pairs[index][1].prefixlen > fake.prefixlen:
                yield self.pairs[index]
            index += 1


def known_interface(mapping, iface, network):
    """The value the IP map ``mapping`` knows for the address with a
    prefix length ``iface``, written in another form than the map holds
    it, or None: the value of the network, by its canonical ``network``,
    where it is one, else that of its host with the prefix length.
    """
    if iface.ip == iface.network.network_address and \
            iface.network.prefixlen < iface.max_prefixlen:
        value = mapping.dataset.get(network)
        if value is not None:
            return value
    host = mapping.known(str(iface.ip))
    if host is None:
        return None
    return f"{host.split('/')[0]}/{iface.network.prefixlen}"


def network_overlap(held, item, value, version):
    """Why ``value``, the value of ``item``, an address or network of IP
    ``version``, cannot stand beside ``held``, the ``HeldNetworks`` of a
    map, or None: its block meets the value of one, and the two do not
    nest as their real networks do, so that an address would look to be
    in a network it is not in. An address, with a prefix length or none,
    is the network of all its bits. A network given a single address, as
    the fallback is, holds no block.
    """
    try:
        real = ipaddress.ip_interface(item)
        fake = ipaddress.ip_interface(value)
    except ValueError:
        return None
    if real.version != version or fake.version != version:
        return None
    if '/' in item and real.ip == real.network.network_address:
        if fake.network.prefixlen != real.network.prefixlen or \
                fake.ip != fake.network.network_address:
            # a single address with the network's prefix length
            return None
        real, fake = real.network, fake.network
    else:
        real = ipaddress.ip_network(real.ip)
        fake = ipaddress.ip_network(fake.ip)
    for held_real, held_fake in held.around(fake):
        if not real.subnet_of(held_real) and \
                not (held_fake == fake and held_real.subnet_of(real)):
            return "its value meets that of a network it is not in"
    for held_real, _ in held.inside(fake):
        if not held_real.subnet_of(real):
            return "its value meets that of a network it is not in"
    return None


class Pass():
    """The step of a run that the run's maps are in, which the engine sets
    once for all of them and each map reads: pass one, an allocation
    round, pass two and the renames after it. The maps of a run share
    one, see ``shared_pass()``, which reaches the workers with them; a
    map made alone has one of its own.
    """

    def __init__(self):
        # the one process that gives the run's values, see
        # SoSMap._check_allocator(); None outside a run
        self.allocator_pid = None
        # called before a map gives a new item a value, so the run can
        # open an allocation round first
        self.before_allocate = None
        # whether a text that is one of a map's values is a real item, as
        # in an archive sos clean has not cleaned, see
        # SoSMap.taken_as_fake(). Each pass says, from its archive; until
        # one does, None, it is
        self.values_real = None
        # set by freeze(): a map's add() records what it would allocate
        # as a miss, under miss_context, the path being cleaned, instead
        self.frozen = False
        self.miss_context = ''
        # what the engine returns of the step: the misses, {map: {item:
        # miss_context}}; every miss_context one was recorded under since
        # freeze(); how many were recorded, which a cache of answers or of
        # lines asks about, keeping none that noted a miss; and per map,
        # the texts taken for values by their shape alone since
        # take_shaped()
        self.misses = {}
        self.missed_in = set()
        self.misses_noted = 0
        self.shaped = {}

    def freeze(self):
        """Stop allocating, for pass two and the renames after it, which
        only substitute what the allocation round gave out. A map's
        ``add()`` then records an item it would allocate as a miss, with
        ``miss_context``, and returns the item unchanged.

        :raises CleanerFatalError: if the maps are frozen already: the
                                   inner ``thaw()`` would end the outer
                                   freeze, and drop its misses
        """
        if self.frozen:
            raise CleanerFatalError("the maps are frozen already")
        self.frozen = True
        self.missed_in = set()

    def thaw(self):
        """Allocate again.

        :returns:   The misses recorded while frozen, ``{map: {item:
                    context}}``
        :rtype:     ``dict``
        """
        self.frozen = False
        misses, self.misses = self.misses, {}
        return misses

    @contextlib.contextmanager
    def looking_up(self):
        """Have the maps, within this, only replace what they hold: they
        are frozen, and what they would allocate is not kept."""
        self.freeze()
        try:
            yield
        finally:
            self.thaw()

    def note_miss(self, mapping, item):
        """Record ``item``, which the frozen ``mapping`` does not hold."""
        self.misses.setdefault(mapping, {}).setdefault(item,
                                                       self.miss_context)
        self.missed_in.add(self.miss_context)
        self.misses_noted += 1

    def take_shaped(self):
        """The texts each map took for its values by their shape alone,
        see ``SoSMap.taken_as_fake()``, since this last gave them: values
        that an archive cleaned before holds and the map does not, none of
        which a new item may be given, see ``SoSMap.reserve()``.

        :returns:   ``{map: set}``
        :rtype:     ``dict``
        """
        shaped, self.shaped = self.shaped, {}
        return shaped

    @contextlib.contextmanager
    def values_as_real(self, real=True):
        """Set ``values_real`` to ``real`` while in this context."""
        was, self.values_real = self.values_real, real
        try:
            yield
        finally:
            self.values_real = was


def shared_pass(maps):
    """Give ``maps``, the maps of one run, one ``Pass``, the first one's,
    for the engine to set: as the maps of a run are gathered, for its
    allocation rounds, its context and the engine of each archive.

    :returns:   That ``Pass``
    :rtype:     ``Pass``
    """
    maps = list(maps)
    if not maps:
        return Pass()
    run_pass = maps[0].run_pass
    for mapping in maps[1:]:
        mapping.run_pass = run_pass
    return run_pass


class _MadeWhole(type):
    """The type of every map. It makes the map with ``__init__()``, in
    which each of the map's classes sets state only, and then has the map
    load its section of the mapping file through its hooks, see
    ``SoSMap.made_whole()``: no class sets its state before another
    loads, and none has to.
    """

    def __call__(cls, *args, **kwargs):
        mapping = super().__call__(*args, **kwargs)
        mapping.made_whole()
        return mapping


class SoSMap(metaclass=_MadeWhole):
    """Standardized way to store items with their obfuscated counterparts.

    Each type of sanitization that SoSCleaner supports should have a
    corresponding SoSMap() object, to allow for easy retrieval of obfuscated
    items.

    The hooks a map overrides to set its policy, by what they decide; the
    rest of the class is machinery a map should not need to change:

    - The value an item gets: ``sanitize_item()``, which every map must
      define, ``validate_item()``, ``ignore_item()`` and ``ignore_matches``,
      ``ignore_short_items``, ``shared_value()``, and what counts as a value
      or a real item, ``value_key()``, ``is_real()`` and ``real_forms()``.
    - What is answered without a value given: ``get()``, ``known()``,
      ``candidate()`` and ``candidate_in_name()``. A map that changes
      ``get()`` changes ``candidate()`` to match; the tests hold every
      map's ``candidate()`` to what its ``get()`` allocates.
    - The order values are given in: ``allocation_steps``, ``reserve()``,
      ``keep()`` and ``mark_known()``.
    - The mapping file, its section given as ``config`` when the map is
      made and loaded once the map is whole: ``load_config()``, which
      carries a count of values on past those the file holds,
      ``export_entries()``, ``export_section()``, ``merge_entry()``,
      ``new_entries()``, and ``version`` with ``upgrade()``.
    - Lookups of the items' compiled regexes by token: ``compile_regexes``,
      ``match_full_words_only``, ``use_token_lookup``, ``skip_keys`` and
      ``add_regex_item()``.
    """
    # used for regex skips in parser.parse_line()
    ignore_matches = []
    # used for filename obfuscations in parser.parse_string_for_keys()
    skip_keys = []
    compile_regexes = True
    ignore_short_items = False
    # items the user named, which are obfuscated however short they are;
    # see too_short()
    given_items = frozenset()
    # items, in lower case, given no value and kept as written, see keep()
    kept_names = frozenset()
    # whether every item of the map is a word obfuscated wherever it
    # stands, as a keyword is: a map that keeps such a word as written
    # replaces it everywhere too, see heed_whole_words()
    obfuscated_everywhere = False
    # the steps in which an allocation round takes the map's candidates,
    # as (rank, test, order), see scan.allocation_order(): every map's are
    # taken by rank, each candidate passing the test, which is given the
    # candidate and its kind, by the order and then where it was first
    # seen. What no step takes, as every candidate of a map that declares
    # none, is taken after all steps, by map key, by where each was first
    # seen
    allocation_steps = ()
    match_full_words_only = False
    # When True, also treat special escape sequences as word boundaries:
    # %XX (percent+2hexdigits), #[0-9]{3} (hash+3decimal), B(;\d+)+m (ANSI seq)
    strict_tokenisation = False
    # whether the files a prepper reads for this map are left to pass one,
    # which scans them with the rest, rather than given their values in a
    # round of their own: for a map whose parser finds the same items
    # whatever the map holds, and whose values hold only as one round
    # places them, see Prepping.prepare_archive()
    prep_in_pass_one = False
    # whether the compiled regexes of the items a line holds are found by
    # the line's tokens, see get_matched_items(): a map that compiles them
    # without it finds none, and a parser refuses it
    use_token_lookup = False
    _token_split_re = BASIC_SPLIT
    # Strict version treats complete escape sequences as delimiters
    # Matches: non-alphanumeric OR escape sequences (URI, octal, ANSI)
    # ANSI: real \x1B[params m OR corrupted b;N;Nm (lowercase; input is
    # .lower()'d before split)
    # Each unit is tried before a single other character, so an escape
    # right after one, as in '/%2fgibson', is a delimiter too
    _token_split_re_strict = strict_split = re.compile(
        r'(?:%[0-9a-fA-F]{2}|#[0-9]{3}'
        r'|\x1B\[(?:\d+;)*\d+m'
        r'|(?<![a-z0-9])b(?:;[0-9]+)+m|[^a-z0-9])+'
    )

    # the shape of the map's values where no real item of its kind has
    # it, see value_shaped(); an address has none
    _value_re = None
    # whether the map takes the value of any map of words, see WORD_VALUE,
    # for one of its own
    takes_word_values = False

    # version of this map's section in the mapping file, raised with any
    # change to what its entries mean, with upgrade() taking the older one.
    # A release whose map reads an older version starts that map fresh and
    # carries the newer section as it is, while it writes the others, see
    # newer_section(). So in every release a section is a JSON object with
    # an integer 'version'; a change that ties two sections together raises
    # the version of each; and mapfile.FORMAT is raised only for a change
    # to the file around the sections
    version = 1

    def __init__(self, _static_regex=re.compile(r'(?!)'),
                 strict_tokenisation=False, config=None):
        # Set strict_tokenisation as instance attribute BEFORE any logic that
        # uses it (e.g., token splitter selection below)
        self.strict_tokenisation = strict_tokenisation
        # the step of the run the map is in, see Pass
        self.run_pass = Pass()
        # the keys inserted by the add() in progress, see _allocate()
        self._added = None
        self.initializing = True
        self.dataset = {}
        # normalised obfuscated values, see value_key(), each to the item
        # that holds it, normalised the same way
        self.values = {}
        # items the parser matched that sanitize_item() refused, kept so a
        # repeat is ignored without storing an identity entry
        self._bad_items = set()
        # those of them that were valid items, which are left as written
        # for want of a value: {item: why}, for the cleaner to count
        self.unallocated = {}
        # real items about to be given values, see reserve()
        self._reserved = set()
        # cleared where an item a frozen map does not hold is no miss, see
        # SoSCleanerParser.looking_up_only()
        self.counting_misses = True
        # the words of other maps this one leaves whole, see leave_whole()
        self._left_whole = {}
        self._regexes_made = set()
        # the item each compiled regex, keyed in lower case, was made from
        self._regex_source = {}
        self._simple_tokens = set()
        self._complex_items = []
        # whether one of them holds a '-', see _HYPHEN
        self._hyphenated = False
        # complex items by their first token, the same by first token and
        # length, and those that start with a delimiter; see
        # _index_complex_item()
        self._complex_index = {}
        self._complex_sizes = {}
        self._complex_always = []
        self._regex_dict = {}
        self._static_regex = _static_regex
        # The token lookup finds the items whose regexes are run on a line,
        # so with strict_tokenisation it splits where the strict word
        # boundaries do: an item it did not find there would never be
        # matched, as 'gibson' in '%2Fgibson' would not
        self._token_splitter = (
            self._token_split_re_strict
            if self.strict_tokenisation
            else self._token_split_re
        )
        # every match of a whole-word item regex starts right after a
        # non-alphanumeric, where the basic splitter starts a token, so
        # the token there is the item's first token. Strict boundaries
        # also allow a match after %XX or an ANSI ending, inside a basic
        # or strict token, so strict maps keep scanning every line
        self._index_complex = (self.use_token_lookup
                               and self.match_full_words_only
                               and not self.strict_tokenisation)
        self.cname = self.__class__.__name__.lower()

        # set when the mapping file section for this map could not be used
        self.section_discarded = False
        self.section_newer = False
        self.section_error = None
        # how many values the section loaded gives two items or more, see
        # shared_values()
        self.section_shared = 0
        # this map's section of the mapping file, loaded by made_whole()
        self._config = config

    def made_whole(self):
        """Load the section of the mapping file the map was given as
        ``config``, if any, see ``load_section()``, and make the map ready
        for lines. The map's type calls it once ``__init__()`` has set the
        state of every class of the map.
        """
        config, self._config = self._config, None
        if config is not None:
            self.load_section(config)
        self.initializing = False
        self.generate_compiled_regexes()

    def load_section(self, section):
        """Load this map's section of the mapping file. A section of an
        older ``version`` than this map's is offered to ``upgrade()``; if
        that returns None the section is discarded, as is a malformed one
        or one with an entry ``load_config()`` cannot read, and
        ``section_discarded`` and ``section_error`` tell the cleaner to
        back the file up and say so. One of a newer version, see
        ``newer_section()``, is neither loaded nor discarded:
        ``section_newer`` tells the cleaner to say so. A loaded section
        that gives one value to more than one item is loaded as it is, and
        ``section_shared`` counts those values for the cleaner to say so.

        :param section:     ``{'version': N, 'entries': {...}}`` plus any
                            container-level keys the map defines
        :type section:      ``dict``
        """
        if self.newer_section(section):
            # not loaded, and not discarded: the file keeps it as it is,
            # see SoSCleaner.report_discarded_sections()
            self.section_newer = True
            self.section_error = (f"section version {section['version']} "
                                  f"is newer than map version "
                                  f"{self.version}")
            return
        if not isinstance(section, dict) or \
                not isinstance(section.get('entries'), dict):
            self._discard_section('malformed section')
            return
        if section.get('version') != self.version:
            upgraded = self.upgrade(section)  # pylint: disable=E1128
            if upgraded is None:
                self._discard_section(
                    f"section version {section.get('version')!r} does not "
                    f"match map version {self.version}")
                return
            section = upgraded
        try:
            self.load_config(self._own_entries(section['entries']), section)
        except Exception as err:  # pylint: disable=broad-except
            # an entry this map cannot read, as in a file edited by hand.
            # Start again empty: what was loaded before it may be half of
            # something, such as a network without its hosts
            type(self).__init__(self, self._static_regex,
                                strict_tokenisation=self.strict_tokenisation)
            # by the error's type alone: its text may quote the entry, a
            # real item, and the logs may ship in the archive
            self._discard_section(
                f"unreadable entry ({type(err).__name__})")
            return
        self.section_shared = self.shared_values()

    def _own_entries(self, entries):
        """``entries`` without those that give an item itself, which are
        dropped with a warning that counts them, as the log may ship in
        the archive, so that each such item is given a value."""
        kept, dropped = without_identities(entries)
        if len(dropped) == 1:
            soslog.warning(f"[cleaner] the mapping file gives 1 {self.cname} "
                           f"item as its own obfuscation; not using it")
        elif dropped:
            soslog.warning(f"[cleaner] the mapping file gives "
                           f"{len(dropped)} {self.cname} items as their own "
                           f"obfuscation; not using them")
        return kept

    def newer_section(self, section):
        """Whether ``section`` is of a later version than this map's, as
        a newer release of sos writes it, in whatever shape. The map does
        not load it, and the run does not write its own in its place, see
        ``MapFile.round()``.
        """
        return newer_version(section, self.version)

    def _discard_section(self, reason):
        self.section_discarded = True
        self.section_error = reason

    def upgrade(self, section):  # pylint: disable=unused-argument
        """Return ``section`` rewritten to this map's ``version``, or None to
        discard it. The base map cannot migrate anything. It is also asked
        during a run, of a section another run wrote meanwhile, see
        ``AllocationRounds.fold_in()``: it must neither use nor change what
        the map holds, nor change ``section``, which the round writes again.
        """
        return None

    def load_config(self, entries, section=None):
        # pylint: disable=unused-argument
        """Load the entries of a mapping file section, and build every
        structure derived from them. The base map only knows the dataset;
        maps with indexes or counters override this and read what they need
        from ``section``. A map may already hold some of the entries, as
        when ``fold_in()`` loads another run's onto it: every structure is
        then built as a union or a maximum of what the map held and what
        the entries give, so that a second load keeps what the first load
        and the run built, and an entry the map holds changes nothing.

        :param entries:     ``{real: fake}`` as written by ``export_entries``
        :type entries:      ``dict``

        :param section:     The whole section, for container-level keys
        :type section:      ``dict``
        """
        for item, value in entries.items():
            self.insert_to_dataset(item, value)

    def export_entries(self):
        """The entries to write for this map, in the shape ``load_config``
        reads back. An entry whose value is its own key would mark the item
        as safe for every later run, so none is ever written.
        """
        entries = {}
        for item, value in self.dataset.items():
            if item == value:
                soslog.warning(f"[cleaner] {self.cname} holds '{item}' as "
                               f"its own obfuscation; not writing it")
                continue
            entries[item] = value
        return entries

    def exported_items(self):
        """The items the map's section holds, in order, as a dry run
        counts those it adds, see ``SoSCleaner.end_dry_run()``.
        """
        return [item for item, value in self.dataset.items() if item != value]

    def items_of(self, spelling):
        """The items of ``exported_items()`` that ``spelling``, as pass one
        found it, stands for."""
        return [spelling]

    def export_section(self):
        """This map's section of the mapping file."""
        return {'version': self.version, 'entries': self.export_entries()}

    def ignore_item(self, item):
        """Some items need to be completely ignored, for example link-local or
        loopback addresses should not be obfuscated
        """
        if not item or item in self.skip_keys or item in self._bad_items:
            return True
        if self.taken_as_fake(item) or self.too_short(item):
            return True
        return self.ignored_match(item)

    def ignored_match(self, item):
        """Whether ``item`` is one ``ignore_matches`` has the map ignore"""
        return any(re.match(skip, item, re.I)
                   for skip in self.ignore_matches)

    def add_item(self, item, kind=None):
        """Give ``item`` its value as an item of ``kind``, which a prepper
        said it is, or as a plain item. The base map has no kinds of item,
        and refuses one.

        :raises ValueError: for a kind the map has none of
        """
        if kind is not None:
            raise ValueError(f"{self.cname} has no items of kind '{kind}'")
        return self.add(item)

    @staticmethod
    def merge_entry(theirs, ours):  # pylint: disable=unused-argument
        """The entry to keep for a key both ``theirs``, the section that
        wins, and ``ours`` hold, see ``merge_section()``: theirs. Writing
        the mapping file, what is on disk wins; folding another run's
        entries in, what this run holds does. A map whose entries hold
        entries of their own merges them.
        """
        return theirs

    def keep(self, items):
        """Give ``items``, in lower case, no value in any case, and keep
        them as written where they stand. The base map keeps nothing so,
        and refuses any.

        :raises ValueError: when ``items`` holds any
        """
        if items:
            raise ValueError(f"{self.cname} keeps no items as written")

    def scan_starts(self):
        """Called as a pass one starts, for an archive or for the reports
        of a collect: what the map holds then is what that pass one may
        find. The base map keeps nothing for it.
        """

    # pylint: disable-next=unused-argument
    def leave_report_words(self, plugins, modules):
        """Of the items replaced as a word wherever they stand, stop
        replacing so those that are words a report writes for itself: of
        the names of ``plugins``, the plugins that ran for the report, whose
        files and commands put those words in its paths, and of
        ``modules``, the words of the names of its kernel modules, split at
        '_' and '-', where the map holds them as no name's. Such an item is
        then only replaced in the forms that hold more than the word. The
        base map leaves none.

        :param plugins: The names of the plugins that ran for the archive,
                        or for every report of a collect
        :type plugins:  iterable

        :param modules: The words of its kernel modules' names
        :type modules:  ``set``

        :returns:   Every item the map leaves so, of a name, to name to the
                    user
        :rtype:     ``set``
        """
        return set()

    def names_host(self, name):  # pylint: disable=unused-argument
        """Whether ``name``, a name written right before a dot and what
        follows it, as rsyslog's remote/<host>.<address>.log writes one,
        ends in a host's name or domain that the map replaces: what
        follows it is then the host's, see
        ``Rounds.allocate_noted()``. Maps of hosts' names override this.

        :param name:    The name as written, in lower case
        :type name:     ``str``

        :rtype: ``bool``
        """
        return False

    def prep_opens(self):
        """Called as the preppers' round opens, with what other runs
        committed to the mapping file folded in, for ``prep_notices()``.
        The base map notes nothing.
        """

    # pylint: disable-next=unused-argument
    def prep_notices(self, given, whole):
        """What the map has to tell the user of what it holds once the
        preppers fed it.

        :param given:   What the preppers gave the map, ``(item, kind)``
        :type given:    ``set``

        :param whole:   The items, in lower case, that maps of whole words
                        replace, see ``whole_items()``
        :type whole:    ``set``

        :returns:   ``(warning, listing)`` for each notice: a warning for
                    the console and the sos log, and a line for the console
                    alone, which a quiet run leaves out, either None
        :rtype:     ``list``
        """
        return []

    @classmethod
    def review_options(cls, opts):  # pylint: disable=unused-argument
        """Check and settle the values of the run's options that are this
        map's, before any map is made.

        :param opts:    The run's options, which this may change
        :type opts:     ``SoSOptions``

        :returns:   Lines for the console, which a quiet run leaves out
        :rtype:     ``list``

        :raises Exception: for a value the map cannot take
        """
        return []

    def implied_items(self, item):  # pylint: disable=unused-argument
        """The items that giving ``item`` its value gives a value as well,
        which an allocation round takes as candidates of their own, placed
        by its steps, see ``AllocationRounds.allocate()``. The base map
        has none.

        :rtype:     ``tuple``
        """
        return ()

    def mark_known(self, items):
        """Take ``items`` as names the preppers found to be real in the
        report itself, rather than names a parser may come across in a
        file. The base map makes nothing of the difference.

        :param items:   The items a prepper gave for direct replacement
        :type items:    ``list``
        """

    def too_short(self, item):
        """Whether ``item`` is left as written for its length alone. A map
        of whole words that ignores short items does so for the words that
        three characters or fewer usually are, such as 'map' or 'dev', which
        would be replaced wherever they stand. An item the user named is
        not one of those.

        :param item:    The item to test
        :type item:     ``str``

        :returns:       True if the map ignores ``item`` as too short
        :rtype:         ``bool``
        """
        return (self.ignore_short_items and len(item) <= 3
                and item not in self.given_items)

    def short_keys(self, item):
        """The items left as written for being too short, see
        ``too_short()``, that ``item`` is or holds: ``item`` itself, where
        it is one.

        :rtype: ``set``
        """
        return {item} if self.too_short(item) else set()

    def insert_to_dataset(self, item, value):
        """Store ``value`` for ``item``. While an item is given a value, a
        key that ``sanitize_item()`` stores itself, beside the item, as a
        host name's domain, is held to ``refusal()`` as the item is.

        :raises ValueError: if the key's value is refused
        """
        if self._added is not None and item not in self.dataset:
            refused = self.refusal(item, value)
            if refused:
                raise ValueError(f"refused '{value}' for '{item}': {refused}")
        self.dataset[item] = value
        self.values.setdefault(self.value_key(value), self.value_key(item))
        if self._added is not None:
            self._added.append(item)

    @property
    def frozen(self):
        """Whether the map is frozen, see ``Pass.freeze()``: it then gives
        the same answer for an item every time it is asked."""
        return self.run_pass.frozen

    @property
    def misses(self):
        """What the map recorded while frozen, ``{item: context}``, see
        ``Pass.note_miss()``."""
        return self.run_pass.misses.get(self, {})

    def _miss(self, item):
        """``add()`` on a frozen map: an item pass one did not find. One
        the map could not obfuscate anyway is ignored as a live run ignores
        it, not counted. Where misses are not counted, the item is answered
        as ``known()`` answers it.
        """
        if not self.counting_misses:
            value = self.known(item)
            return item if value is None else value
        if self.validate_item(item):
            self.run_pass.note_miss(self, item)
        else:
            self._bad_items.add(item)
        return item

    def fold_in(self, section):
        """Take in ``section``: this map's own section merged with what
        another run committed to the mapping file since this run read it.
        It is loaded onto the map as it stands, see ``load_config()``, so
        that the map never gives out a value the other run gave out and
        goes on answering as before for everything it held. Nothing else
        of the map changes: a call may be under way, as an ``add()`` that
        opened the round this is part of, and what it set stays set. A
        section that cannot be loaded leaves the map as it is, and so does
        one that gives a new item a value the map holds for another, see
        ``fold_in_refusal()``, as where the other run gave its values out
        from the start again, the mapping file removed while this run
        held them: the two items would look the same.

        :param section:     This map's section, merged with another run's
        :type section:      ``dict``

        :returns:   How many keys the map gained
        :rtype:     ``int``

        :raises ValueError: when ``section`` cannot be loaded
        """
        if section.get('version') != self.version:
            raise ValueError(f"section version {section.get('version')!r} "
                             f"does not match map version {self.version}")
        if not isinstance(section.get('entries'), dict):
            raise ValueError('malformed section')
        # only what this run does not hold: the rest it loaded or gave
        entries = self.new_entries(
            without_identities(section['entries'])[0])
        if not entries:
            # what the section holds beside its entries, as the names
            # another run found named under a label, is taken in still
            self.load_config({}, section)
            self.__dict__.pop('_lookup_tables', None)
            return 0
        section = dict(section, entries=entries)
        # a load that would fail on a new map would fail half way on this
        pumped = type(self)(self._static_regex,
                            strict_tokenisation=self.strict_tokenisation,
                            config=section)
        if pumped.section_discarded:
            raise ValueError(pumped.section_error)
        jammed = {}
        for item, value in pumped.dataset.items():
            if item not in self.dataset:
                why = self.fold_in_refusal(item, value)
                if why:
                    jammed[why] = jammed.get(why, 0) + 1
        if jammed:
            # the items stay out of what is said, which reaches the console
            raise ValueError(
                'entries another run gave values this run cannot take: '
                + ', '.join(f"{count} where {why}"
                            for why, count in sorted(jammed.items())))
        count = len(self.dataset)
        self.load_config(entries, section)
        self.__dict__.pop('_lookup_tables', None)
        gained = list(itertools.islice(self.dataset, count, None))
        if self.compile_regexes:
            for item in gained:
                self.add_regex_item(item)
        return len(gained)

    def fold_in_refusal(self, item, value):
        """Why ``fold_in()`` must not take in ``value``, which another run
        gave ``item``, an item this map does not hold, or None: as
        ``refusal()`` says. Maps whose values hold others, as a network's
        hold its hosts', override this.

        :rtype:     ``str`` or None
        """
        return self.refusal(item, value)

    def new_entries(self, entries):
        """Of ``entries``, a section's, those this map does not hold as
        they are. Maps whose entries are not their dataset's items
        override this.

        :rtype:     ``dict``
        """
        return {item: value for item, value in entries.items()
                if item not in self.dataset or self.dataset[item] != value}

    def validate_item(self, item):  # pylint: disable=unused-argument
        """Whether ``item`` parses as this map's kind of item, by the same
        test ``sanitize_item`` applies, so that no allocation round is
        opened for an item it would refuse. Maps that parse their items
        override this.
        """
        return True

    def value_key(self, value):
        """Normalised form of an obfuscated value for membership checks. Maps
        whose values appear in files in more than one spelling override this.

        :param value:   An obfuscated value, or a string to test as one
        :type value:    ``str``

        :returns:       The form stored in the value set
        :rtype:         ``str``
        """
        return value

    def form_key(self, text):
        """The form that every spelling of ``text``, an item or a value,
        has, see ``shared_values()``: as ``value_key()`` gives it, in lower
        case. Maps whose items are written in more ways override this.

        :rtype:         ``str``
        """
        return self.value_key(text).lower()

    def shared_values(self):
        """How many of the values the map holds are each held by two items
        or more, as a mapping file edited by hand may give them: those
        items are written alike. Two spellings of one item, see
        ``form_key()``, hold a value as one item, and the items of a value
        the map gives out shared, see ``shared_value()``, hold it so by
        design.

        :rtype:         ``int``
        """
        # the first item of each value: no other is read twice
        holders = {}
        shared = set()
        for item, value in self.dataset.items():
            if not isinstance(value, str) or self.shared_value(value):
                continue
            held = self.form_key(value)
            first = holders.setdefault(held, item)
            if first is not item and held not in shared and \
                    self.form_key(first) != self.form_key(item):
                shared.add(held)
        return len(shared)

    def reserve(self, items):
        """Note real items that are about to be given values, so that no
        value given from here on is one of them. Where a real host is
        called 'host1', giving 'host1' to another host would leave the two
        looking the same in what is written, and the real one unreplaced.

        :param items:   Items as a parser found them
        :type items:    ``list``
        """
        for item in items:
            self._reserved.update(self.real_forms(item))

    def real_forms(self, item):
        """The real strings that giving ``item`` a value would make keys
        of this map. Maps that store more than the item override this.

        :returns:   The strings no value may equal
        :rtype:     ``tuple``
        """
        return (item,)

    def is_real(self, value):
        """Whether ``value`` is a real item this map holds or was told
        of, and so cannot be given out as an obfuscated value.
        """
        return value in self.dataset or value in self._reserved

    def value_free(self, value):
        """Whether ``value`` can be given to a new item: no item has it
        already, and it is not a real item itself.
        """
        return not self.value_known(value) and not self.is_real(value)

    def whole_items(self):
        """The items, in lower case, that are replaced whole wherever they
        stand, see ``SoSCleanerParser.whole_words``.

        :rtype: ``set``
        """
        return {item.lower() for item in self.dataset}

    def heed_keywords(self, keywords):
        """Take ``keywords``, the items given as keywords, in lower case,
        into account where they decide which of the map's items it keeps
        as words, before the round's last step, see
        ``Rounds.allocate_noted()``, as ``heed_whole_words()`` does again
        before pass two. Maps that keep items as words override this.
        """

    def heed_whole_words(self, words, keywords=frozenset()):
        """Take ``words``, the items of the maps that replace them whole,
        see ``SoSCleanerParser.heed_whole_words()``, into account before
        pass two. Maps whose items stand inside such words only where a
        line gives them a context override this.

        :param words:   The items of those maps, in lower case
        :type words:    ``set``
        :param keywords: Those of them given as keywords, in lower case
        :type keywords: ``set``

        :returns:   Those of ``words`` an item of the map stands inside
        :rtype:     ``set``
        """
        # pylint: disable=unused-argument
        return set()

    def leave_whole(self, words):
        """Leave what the map would replace inside ``words`` to the maps
        that replace them whole, from here on.

        :param words:   Each of those maps with its words, in lower case
        :type words:    ``dict``
        """
        self._left_whole = {holder: held for holder, held in words.items()
                            if held}

    def outside_whole_words(self, line, spans, tokens=None):
        """``spans``, ``(start, end, value)`` of what the map is to replace
        in ``line``, without those inside a longer word of
        ``leave_whole()``, where the map that holds the word finds it: in
        the other forms it may be written in, and places it may stand in,
        nothing else would replace them. The words are looked for only
        where there is a span.

        :param tokens:  The tokens of ``line``, see ``get_matched_items()``
        :type tokens:   ``LineTokens``

        :rtype: iterable
        """
        if not self._left_whole:
            return spans
        spans = iter(spans)
        first = next(spans, None)
        if first is None:
            return ()
        spans = itertools.chain((first,), spans)
        kept = sorted(match.span()
                      for holder, words in self._left_whole.items()
                      for item, reg in holder.get_matched_items(line, tokens)
                      if item in words
                      for match in reg.finditer(line))
        if not kept:
            return spans
        starts = [start for start, _ in kept]
        # the furthest any of the words that start before each reaches
        spandex = list(itertools.accumulate((end for _, end in kept), max))

        def outside(span):
            start, end = span[0], span[1]
            i = bisect.bisect_left(starts, start)
            if i and spandex[i - 1] >= end:
                return False
            # of those that start where it does, the last ends furthest
            last = bisect.bisect_right(starts, start, i) - 1
            return last < i or kept[last][1] <= end

        return (span for span in spans if outside(span))

    def taken_as_fake(self, item):
        """Whether ``item``, found in an archive, is taken for one of the
        map's values, and so left as written. It is only where sos clean
        has cleaned the archive before: elsewhere whatever wrote the
        archive wrote it, as a real address can equal the value an
        earlier archive's address was given, and it is a real item.
        There a text of a shape only the map's values have is taken for
        one even where the map does not hold it, see ``value_shaped()``,
        as when the archive was cleaned with another mapping file. A
        parser never takes the values it writes itself for items, as it
        does not look again where it wrote one. A map no pass has told
        which, see ``Pass.values_real``, takes nothing for a value.
        """
        if self.run_pass.values_real is not False:
            return False
        if self.value_known(item):
            return True
        if not self.value_shaped(item):
            return False
        self.run_pass.shaped.setdefault(self, set()).add(item)
        return True

    def value_shaped(self, item):
        """Whether ``item`` has a shape that only the map's values have,
        as 'obfuscateduser3', so that it is no real item of the map's
        kind, or, for a map that takes them, one of a map of words, see
        WORD_VALUE.
        """
        lowered = item.lower()
        if self.takes_word_values and WORD_VALUE.match(lowered):
            return True
        return self._value_re is not None and \
            self._value_re.match(lowered) is not None

    def value_known(self, item):
        """Whether ``item`` is an obfuscated value this map has produced or
        loaded, so that it must not be obfuscated again.

        :param item:    The string to test
        :type item:     ``str``

        :returns:       True if ``item`` is a known obfuscated value
        :rtype:         ``bool``
        """
        return self.value_key(item) in self.values

    def known(self, item):
        """The value of ``item`` where the map knows it, else None, found
        without giving it a value or counting a miss. This is how other
        written forms of known items are replaced: by lookup alone. Maps
        that answer an item in more forms than their keys override this.

        :param item:    The text found
        :type item:     ``str``

        :rtype:         ``str`` or ``None``
        """
        return self.dataset.get(item)

    def lookup_table(self, name, build):
        """The table ``build()`` makes from the dataset, made again only
        once the dataset has grown, as it does when an item is given a
        value. ``fold_in()`` drops every table, since what it loads may
        change a value without growing the dataset.

        :param name:    What the table is kept under
        :type name:     ``str``

        :param build:   Makes the table from the dataset
        :type build:    ``callable``
        """
        size = len(self.dataset)
        tables = self.__dict__.setdefault('_lookup_tables', {})
        made = tables.get(name)
        if made is None or made[0] != size:
            made = tables[name] = (size, build())
        return made[1]

    def add_sanitised_item_to_dataset(self, item):
        # an item is never given itself, as a real 98.0.0.1 would be
        self.reserve([item])
        try:
            value = self.sanitize_item(item)
            refused = self.refusal(item, value)
            if refused:
                raise ValueError(f"refused '{value}': {refused}")
            self.insert_to_dataset(item, value)
        except Exception as err:  # pylint: disable=broad-except
            # a valid item that could not be given a value, as when the
            # map's values have run out, is left as written. Remember it
            # so the next lookup is ignored outright, and is never stored,
            # so no identity entry reaches the mapping file; and count it,
            # as the run cannot say it obfuscated everything it found
            self._bad_items.add(item)
            self.unallocated[item] = f"{err.__class__.__name__}: {err}"
            soslog.debug(f"[cleaner] {self.cname} could not obfuscate "
                         f"'{item}': {err}")

    def refusal(self, item, value):
        """Why ``value``, which ``sanitize_item()`` gave ``item``, must not
        be stored, or None. Whatever a map's allocator does, no value is
        the item itself, a real item, or the value of another item, so
        that no two items look the same in what is written and no real
        item is written as a value. Two spellings of one item, which
        ``value_key()`` makes one, may share a value, as an address with
        and without its prefix length do, and so may the items of a value
        the map gives out shared, see ``shared_value()``. A spelling of an
        item keeps the value another spelling holds even where a real item
        of that text has turned up since: it is written already, and so
        does an item whose value is written already where the map stored
        none for it, see ``written_already()``. A real
        item is one known when the value is given: a value the prepper
        round gave may be the text of a real item pass one finds later,
        as 'host0' is where a real host is named so, and that item gets a
        value of its own.

        :rtype:     ``str`` or None
        """
        if value == item:
            return "it is the item itself"
        mine = self.value_key(item)
        phantom = self.values.get(self.value_key(value))
        if phantom == mine:
            return None
        if phantom is not None and not self.shared_value(value):
            return "another item holds it already"
        if self.is_real(value) and not self.written_already(item, value):
            return "it is a real item"
        return None

    def written_already(self, item, value):  # pylint: disable=unused-argument
        """Whether ``value`` is written already for ``item``, though the
        map stores no value for the item itself. The base map has none.
        """
        return False

    def shared_value(self, value):  # pylint: disable=unused-argument
        """Whether ``value`` is one the map gives to more than one item by
        design, which no item holds alone. The base map has none.
        """
        return False

    def add(self, item):
        """Add a particular item to the map, generating an obfuscated pair
        for it. The pass's ``before_allocate``, if set, is called first.

        Positional arguments:

            :param item:        The plaintext object to obfuscate
        """
        if self.ignore_item(item):
            return item
        if item in self.dataset:
            return self.dataset[item]
        if self.run_pass.frozen:
            return self._miss(item)
        if not self.validate_item(item):
            self._bad_items.add(item)
            soslog.debug(f"[cleaner] {self.cname} could not obfuscate "
                         f"'{item}': not a valid item")
            return item
        # before the round, which would take the mapping file's lock
        self._check_allocator()
        if self.run_pass.before_allocate is not None:
            self.run_pass.before_allocate()
            # the round it opened may have taken in another run's
            # entries: the item, or a value that is this very string
            if self.ignore_item(item):
                return item
        if item not in self.dataset:
            self._allocate(item)
        return self.dataset.get(item, item)

    def _check_allocator(self):
        """Raise ``CleanerFatalError`` in a process other than the one
        that gives the run's values, as a worker of pass one, which only
        finds items."""
        if self.run_pass.allocator_pid not in (None, os.getpid()):
            raise CleanerFatalError(
                f"{self.cname} was asked to give a value in a worker "
                f"process, where items are only found")

    def _allocate(self, item):
        """Give ``item`` a value, and make a regex of every key that
        takes: of a host name, also its short name and its domain. An item
        ``sanitize_item()`` refuses lands in ``_bad_items`` instead.

        :raises CleanerFatalError: in a process other than the one that
                                   gives the run's values, see
                                   ``_check_allocator()``
        """
        self._check_allocator()
        self._added = []
        try:
            self.add_sanitised_item_to_dataset(item)
        finally:
            added, self._added = self._added, None
        if self.compile_regexes:
            for key in dict.fromkeys(added):
                self.add_regex_item(key)

    def add_regex_item(self, item):
        """Add an item to those the map has regexes for, and file it for
        the token lookup the parsers find them by, see
        ``get_matched_items()``.

        :param item:    The unobfuscated item to generate a regex for
        :type item:     ``str``
        """
        # a key equal to a value is looked for in every archive: where the
        # archive takes it for the value, see taken_as_fake(), the parser
        # leaves it as written
        with self.run_pass.values_as_real():
            if self.ignore_item(item):
                return
        # skip items already in the _regexes_made set and items detected by
        # parser._parse_line via the static regex_pattern
        if (item not in self._regexes_made and
                not self._static_regex.fullmatch(item)):
            # we do re.I everywhere, so unify the item
            self._regex_source.setdefault(item.lower(), item)
            item = item.lower()
            self._regexes_made.add(item)
            # during initialisation, generate_compiled_regexes() files them
            # all at the end
            if self.initializing:
                return
            if self.use_token_lookup:
                # its regex is compiled when a line first holds it
                self._file_token_item(item)

    def generate_compiled_regexes(self):
        """File every item the map has a regex for, for the token lookup,
        each regex compiled when a line first holds its item. A map that
        does not look items up by token files none."""
        if not self.use_token_lookup:
            return
        self._regex_dict = _ItemRegexes(self._regexes_made,
                                        self.get_regex_result)
        self._simple_tokens = set()
        self._complex_items = []
        self._hyphenated = False
        self._complex_index = {}
        self._complex_sizes = {}
        self._complex_always = []
        for item in self._regexes_made:
            self._file_token_item(item)

    def _is_simple_token(self, item):
        """Whether ``item`` is one token of a line, found by looking it up
        among the line's tokens. Anything the splitter would cut, a space,
        the hyphen of 'crash-override' or a letter outside a-z such as the
        'u' with an umlaut in a name, makes it a complex item instead,
        found through its first token.
        """
        return self._token_splitter.search(item) is None

    def _file_token_item(self, item):
        """File ``item`` as a simple token, or as a complex item under
        its first token.
        """
        if self._is_simple_token(item):
            self._simple_tokens.add(item)
        else:
            self._hyphenated = self._hyphenated or '-' in item
            self._complex_items.append(item)
            self._index_complex_item(item)

    def _index_complex_item(self, item):
        """File a complex item under its first token, so a line is only
        searched for it when the line holds that token.
        """
        first = self._token_splitter.split(item, maxsplit=1)[0]
        if first:
            self._complex_index.setdefault(first, []).append(item)
            self._complex_sizes.setdefault(first, {}).setdefault(
                len(item), set()).add(item)
        else:
            self._complex_always.append(item)

    def _complex_in(self, first, line_lower,
                    tokens=None):  # pylint: disable=unused-argument
        """The complex items filed under ``first`` that ``line_lower``
        holds anywhere, as a substring. A few items are looked for one by
        one. Where hosts are named 'node-001' to 'node-500' that would be
        five hundred searches of every line with the word 'node' in it:
        instead, the text at each place the line has the first token is
        looked up among the items, once for each length they come in. An
        item starts with its first token, so it is found either way.

        :param first:       A first token, lower case, that items share
        :type first:        ``str``

        :param line_lower:  The line in lower case
        :type line_lower:   ``str``

        :param tokens:      The line's tokens, which a map that looks for
                            more than the items' text may use
        :type tokens:       ``set``

        :returns:   The items found
        :rtype:     ``list`` or ``set``
        """
        items = self._complex_index[first]
        sizes = self._complex_sizes[first]
        if len(items) <= SMALL_GROUP or \
                line_lower.count(first) * len(sizes) >= len(items):
            return [item for item in items if item in line_lower]
        found = set()
        at = line_lower.find(first)
        while at >= 0:
            for size, group in sizes.items():
                piece = line_lower[at:at + size]
                if piece in group:
                    found.add(piece)
            at = line_lower.find(first, at + 1)
        return found

    def _complex_unindexed(self, line_lower):
        """The complex items that ``line_lower`` holds anywhere, as a
        substring, for a map that does not file them by first token, see
        _index_complex.
        """
        return [item for item in self._complex_items if item in line_lower]

    def get_matched_items(self, line, tokens=None):
        """The ``(item, regex)`` pairs of the items the line holds, the
        longest first: those of one token found among the line's tokens,
        and the others as a substring, through their first token. A map
        that does not look items up by token finds none.

        :param tokens:  The tokens of ``line`` as read, shared with the
                        other maps; split from it when not given
        :type tokens:   ``LineTokens``
        """
        if self.use_token_lookup:
            line_lower = line.lower() if tokens is None else tokens.lower
            if self._hyphenated and \
                    ('--' in line_lower or '\\x2d' in line_lower):
                # looked at as written too, see _HYPHEN
                line_lower += ' ' + line_lower.replace(
                    '\\x2d', '-').replace('--', '-')
            if tokens is None:
                tokens = LineTokens(line)
            found = tokens.get(self._token_splitter)
            if self.strict_tokenisation:
                # the strict split takes '%da' of a sudoers group's
                # '%dade' for an escape, which the strict boundaries do
                # not need to precede an item
                found = found | tokens.get(BASIC_SPLIT)

            result = []
            for item in found & self._simple_tokens:
                result.append((item, self._regex_dict[item]))
            if self._index_complex:
                index = self._complex_index
                # set.intersection() walks all of a dict it is given, so
                # give it the index only while that is the shorter walk
                if len(index) < len(found):
                    firsts = found.intersection(index)
                else:
                    firsts = [token for token in found if token in index]
                complex_items = [
                    item for first in firsts
                    for item in self._complex_in(first, line_lower, found)
                ]
                complex_items.extend(
                    item for item in self._complex_always
                    if item in line_lower)
            else:
                complex_items = self._complex_unindexed(line_lower)
            for item in complex_items:
                result.append((item, self._regex_dict[item]))

            if len(result) > 1:
                result.sort(key=lambda x: len(x[0]), reverse=True)
            return result
        return []

    def get_known(self, key):
        """The value of a known item found by its compiled regex, whose
        ``key`` is the item in lower case: the value of the key itself when
        it is an item, as in a mapping file that has both, else of the item
        the regex was made from. Every case of an item then gets the value
        it is stored with, and none gets a second value of its own.

        :param key:     The key of a compiled regex that matched
        :type key:      ``str``

        :returns:       The obfuscated value, or the item it was made from
                        when that has none
        :rtype:         ``str``
        """
        if key not in self.dataset:
            key = self._regex_source.get(key, key)
        return self.get(key)

    def get_regex_escape(self, item):
        return item_pattern(item)

    def _apply_word_boundaries(self, item):
        """Apply word boundary patterns based on match_full_words_only and
        strict_tokenisation settings.

        :param item:    The regex pattern to wrap with word boundaries
        :type item:     ``str``

        :returns:       The pattern with appropriate word boundaries applied
        :rtype:         ``str``
        """
        if not self.match_full_words_only:
            return item

        # the item is looked for first, as what is before it takes longer
        # to look at, at each character of a line
        if self.strict_tokenisation:
            return rf'(?={item}){STRICT_BEFORE}{item}{STRICT_AFTER}'
        return rf'(?={item}){WORD_BEFORE}{item}{WORD_AFTER}'

    def get_regex_result(self, item):
        """Generate the object/value that is used by the parser when iterating
        over pre-generated regexes during parse_line(). For most parsers this
        will simply be a ``re.Pattern()`` object, but for more complex parsers
        this can be overridden to provide a different object, e.g. a tuple,
        for that parser's specific iteration needs.

        :param item:    The unobfuscated string to generate the regex for
        :type item:     ``str``

        :returns:       A compiled regex pattern for the item, or for an
                        item written as it is found, a ``WholeWord``, which
                        has the edges ``_apply_word_boundaries()`` gives
                        here, and not a subclass's own
        :rtype:         ``re.Pattern`` or ``WholeWord``
        """
        pattern = self.get_regex_escape(item)
        make_my_day = type(self)._apply_word_boundaries is \
            SoSMap._apply_word_boundaries
        if make_my_day and self.match_full_words_only and \
                pattern == re.escape(item):
            return WholeWord(pattern, self.strict_tokenisation)
        return re.compile(self._apply_word_boundaries(pattern), re.I)

    def sanitize_item(self, item):
        """Perform the obfuscation relevant to the item being added to the map.

        Each type of map that subclasses SoSMap overrides this: the base map
        has no values to give, and an item it is asked for is left as
        written and counted, see ``add_sanitised_item_to_dataset()``.

        Positional arguments:

            :param item:        The plaintext object to obfuscate
        """
        raise NotImplementedError(f"{self.cname} has no values to give")

    def get(self, item):
        """Retrieve an item's obfuscated counterpart from the map. If the item
        does not yet exist in the map, add it by generating one on the fly
        """
        if self.ignore_item(item):
            return item
        if item not in self.dataset:
            return self.add(item)
        return self.dataset[item]

    def candidate_in_name(self, item):
        """``candidate()`` for a match in a file or directory name."""
        return self.candidate(item)

    def candidate(self, item):
        """The item ``get(item)`` would allocate a value for, in the form
        it would be stored, or None if ``get(item)`` would not allocate.
        Maps whose ``get()`` normalizes or answers more than the dataset
        override this with the same checks, so a pass that only collects
        candidates finds every item a cleaning pass could allocate.

        :param item:    A match of the parser's pattern
        :type item:     ``str``

        :returns:       The item to allocate, or None
        :rtype:         ``str``
        """
        if self.ignore_item(item) or item in self.dataset:
            return None
        if not self.validate_item(item):
            return None
        return item
