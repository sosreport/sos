# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import bisect
import logging
import math
import re


soslog = logging.getLogger('sos')


class LineTokens():
    """The tokens of one line as it was read, split once per splitter and
    shared by every token-lookup map that cleans the line. Earlier parsers
    only ever replace keys in the line, so these tokens hold every token
    the line still has when a later map looks, apart from tokens of the
    fake values just written, which no map should find.

    :param line:    The line as read
    :type line:     ``str``
    """

    def __init__(self, line):
        self.lower = line.lower()
        self._sets = {}

    def get(self, splitter):
        """The line's tokens under ``splitter``."""
        try:
            return self._sets[splitter]
        except KeyError:
            tokens = set(splitter.split(self.lower))
            tokens.discard('')
            self._sets[splitter] = tokens
            return tokens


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


class SoSMap():
    """Standardized way to store items with their obfuscated counterparts.

    Each type of sanitization that SoSCleaner supports should have a
    corresponding SoSMap() object, to allow for easy retrieval of obfuscated
    items.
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
    match_full_words_only = False
    # When True, also treat special escape sequences as word boundaries:
    # %XX (percent+2hexdigits), #[0-9]{3} (hash+3decimal), B(;\d+)+m (ANSI seq)
    strict_tokenisation = False
    # When True, use set-based token lookup instead of compiled_search regex
    # for the pre-filter in _parse_line_with_compiled_regexes.
    # Suitable for parsers with simple word items (username, keyword).
    use_token_lookup = False
    # When True together with use_token_lookup, honour strict_tokenisation
    # in the token splitter as well, so the pre-filter finds the same items
    # the strict word-boundary regexes would match, e.g. a hostname that
    # directly follows a %XX escape sequence.
    strict_token_lookup = False

    _token_split_re = re.compile(r'[^a-z0-9]+')
    # Strict version treats complete escape sequences as delimiters
    # Matches: non-alphanumeric OR escape sequences (URI, octal, ANSI)
    # ANSI: real \x1B[params m OR corrupted b;N;Nm (lowercase; input is
    # .lower()'d before split)
    _token_split_re_strict = re.compile(
        r'%[0-9a-fA-F]{2}|#[0-9]{3}'
        r'|\x1B\[(?:\d+;)*\d+m'
        r'|(?<![a-z0-9])b(?:;[0-9]+)+m|[^a-z0-9]+'
    )

    # version of this map's section in the mapping file
    version = 1
    # what fold_in() keeps of the map it rebuilds: what the cleaner set on
    # it, what it noted while cleaning, and the regexes made of its items,
    # which the items it gains are then added to
    kept_in_fold = (
        'before_allocate', 'miss_context', 'misses', '_frozen',
        '_bad_items', '_regexes_made', '_regex_source', 'compiled_regexes',
        'compiled_search', '_simple_tokens', '_complex_items',
        '_complex_index', '_complex_always', '_regex_dict',
        '_string_key_regexes',
    )

    def __init__(self, _static_regex=re.compile(r'(?!)'),
                 strict_tokenisation=False, config=None):
        # Set strict_tokenisation as instance attribute BEFORE any logic that
        # uses it (e.g., token splitter selection below)
        self.strict_tokenisation = strict_tokenisation
        # called before this map gives a new item a value, so the cleaner
        # can open an allocation round first
        self.before_allocate = None
        # the keys inserted by the add() in progress, see _allocate()
        self._added = None
        self.initializing = True
        self.dataset = {}
        # normalised obfuscated values, see value_key()
        self.values = set()
        # items the parser matched that sanitize_item() refused, kept so a
        # repeat is ignored without storing an identity entry
        self._bad_items = set()
        # real items about to be given values, see reserve()
        self._reserved = set()
        # set by freeze(): add() records what it would allocate in misses,
        # under miss_context, the path being cleaned, instead
        self._frozen = False
        self.misses = {}
        self.miss_context = ''
        self._regexes_made = set()
        # the item each compiled regex, keyed in lower case, was made from
        self._regex_source = {}
        self.compiled_regexes = []
        self.compiled_search = re.compile('(?!)')  # no match
        self._simple_tokens = set()
        self._complex_items = []
        # complex items by their first token, and those that start with a
        # delimiter; see _index_complex_item()
        self._complex_index = {}
        self._complex_always = []
        self._regex_dict = {}
        self._string_key_regexes = {}
        self._static_regex = _static_regex
        # Select token splitter based on strict_tokenisation setting.
        # NOTE: Token lookup parsers always use basic splitting, regardless of
        # strict_tokenisation setting. This avoids false positives from escape
        # sequences that may appear mid-word (e.g., "admin%1Bistrator" which
        # could be "administrator" corrupted, not "admin" as a separate word).
        # Strict word boundaries are still enforced via regex matching for
        # correctly delimited words like "%1Badmin%20" or "#033admin".
        if self.use_token_lookup and not self.strict_token_lookup:
            # Token lookup: always use basic splitting (conservative)
            self._token_splitter = self._token_split_re
        else:
            # Regex-only parsers: apply strict splitting if enabled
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
        self.section_error = None
        if config is not None:
            self.load_section(config)
        self.initializing = False
        self.generate_compiled_regexes()

    def load_section(self, section):
        """Load this map's section of the mapping file. A section whose
        ``version`` differs from this map's is offered to ``upgrade()``; if
        that returns None the section is discarded, as is a malformed one
        or one with an entry ``load_config()`` cannot read, and
        ``section_discarded`` and ``section_error`` tell the cleaner to
        back the file up and say so.

        :param section:     ``{'version': N, 'entries': {...}}`` plus any
                            container-level keys the map defines
        :type section:      ``dict``
        """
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
            self.load_config(section['entries'], section)
        except Exception as err:  # pylint: disable=broad-except
            # an entry this map cannot read, as in a file edited by hand.
            # Start again empty: what was loaded before it may be half of
            # something, such as a network without its hosts
            type(self).__init__(self, self._static_regex,
                                strict_tokenisation=self.strict_tokenisation)
            self._discard_section(
                f"unreadable entry: {type(err).__name__}: {err}")

    def _discard_section(self, reason):
        self.section_discarded = True
        self.section_error = reason

    def upgrade(self, section):  # pylint: disable=unused-argument
        """Return ``section`` rewritten to this map's ``version``, or None to
        discard it. The base map cannot migrate anything.
        """
        return None

    def load_config(self, entries, section=None):
        # pylint: disable=unused-argument
        """Rebuild every derived structure of this map from the mapping file
        section. The base map only knows the dataset; maps with indexes or
        counters override this and read what they need from ``section``.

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

    def export_section(self):
        """This map's section of the mapping file."""
        return {'version': self.version, 'entries': self.export_entries()}

    def ignore_item(self, item):
        """Some items need to be completely ignored, for example link-local or
        loopback addresses should not be obfuscated
        """
        if not item or item in self.skip_keys or item in self._bad_items:
            return True
        if self.value_known(item) or self.too_short(item):
            return True
        for skip in self.ignore_matches:
            if re.match(skip, item, re.I):
                return True
        return False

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

    def insert_to_dataset(self, item, value):
        self.dataset[item] = value
        self.values.add(self.value_key(value))
        if self._added is not None:
            self._added.append(item)

    def freeze(self):
        """Stop allocating, for the second pass and the renames after it,
        which only substitute what the allocation round gave out. ``add()``
        then records an item it would allocate as a miss, with
        ``miss_context``, and returns the item unchanged.
        """
        self._frozen = True

    def thaw(self):
        """Allocate again.

        :returns:   The misses recorded while frozen, ``{item: context}``
        :rtype:     ``dict``
        """
        self._frozen = False
        misses, self.misses = self.misses, {}
        return misses

    def _miss(self, item):
        """``add()`` on a frozen map: an item pass one did not find. One
        the map could not obfuscate anyway is ignored as a live run ignores
        it, not counted.
        """
        if self.validate_item(item):
            self.misses.setdefault(item, self.miss_context)
        else:
            self._bad_items.add(item)
        return item

    def rebuilt(self, section):
        """A new map of this kind loaded from ``section``, for
        ``fold_in()`` to make this map of when another run's entries are
        taken in, so the allocators avoid every value in it. Keys this map
        holds that the section does not spell out keep their values.

        :param section:     This map's section, merged with another run's
        :type section:      ``dict``

        :returns:   The new map
        :rtype:     ``SoSMap``

        :raises ValueError: when ``section`` cannot be loaded
        """
        fresh = type(self)(self._static_regex,
                           strict_tokenisation=self.strict_tokenisation,
                           config=section)
        if fresh.section_discarded:
            raise ValueError(fresh.section_error)
        fresh.given_items = self.given_items
        fresh._reserved = set(self._reserved)
        for item, value in self.dataset.items():
            if item not in fresh.dataset:
                fresh.insert_to_dataset(item, value)
        return fresh

    def fold_in(self, section):
        """Take in ``section``: this map's own section merged with what
        another run committed to the mapping file since this run read it.
        The map becomes the one ``rebuilt()`` loads from it, so that it
        never gives out a value the other run gave out, and goes on
        answering as before for everything it held. A section that cannot
        be loaded leaves the map as it is.

        :param section:     This map's section, merged with another run's
        :type section:      ``dict``

        :returns:   How many keys the map gained
        :rtype:     ``int``

        :raises ValueError: when ``section`` cannot be loaded
        """
        fresh = self.rebuilt(section)
        gained = [item for item in fresh.dataset if item not in self.dataset]
        kept = {name: getattr(self, name) for name in self.kept_in_fold}
        self.__dict__.update(fresh.__dict__)
        self.__dict__.update(kept)
        if self.compile_regexes:
            for item in gained:
                self.add_regex_item(item)
        return len(gained)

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

    def value_known(self, item):
        """Whether ``item`` is an obfuscated value this map has produced or
        loaded, so that it must not be obfuscated again.

        :param item:    The string to test
        :type item:     ``str``

        :returns:       True if ``item`` is a known obfuscated value
        :rtype:         ``bool``
        """
        return self.value_key(item) in self.values

    def add_sanitised_item_to_dataset(self, item):
        # an item is never given itself, as a real 98.0.0.1 would be
        self._reserved.update(self.real_forms(item))
        try:
            self.insert_to_dataset(item, self.sanitize_item(item))
        except Exception as err:  # pylint: disable=broad-except
            # the parser matched something sanitize_item() cannot handle,
            # such as an OID the IPv4 pattern took for an address. Remember
            # it so the next lookup is ignored outright; it is never stored,
            # so no identity entry reaches the mapping file
            self._bad_items.add(item)
            soslog.debug(f"[cleaner] {self.cname} could not obfuscate "
                         f"'{item}': {err}")

    def add(self, item):
        """Add a particular item to the map, generating an obfuscated pair
        for it. ``before_allocate``, if set, is called first.

        Positional arguments:

            :param item:        The plaintext object to obfuscate
        """
        if self.ignore_item(item):
            return item
        if item in self.dataset:
            return self.dataset[item]
        if self._frozen:
            return self._miss(item)
        if not self.validate_item(item):
            self._bad_items.add(item)
            soslog.debug(f"[cleaner] {self.cname} could not obfuscate "
                         f"'{item}': not a valid item")
            return item
        if self.before_allocate is not None:
            self.before_allocate()
            # the round it opened may have taken in another run's
            # entries: the item, or a value that is this very string
            if self.ignore_item(item):
                return item
        if item not in self.dataset:
            self._allocate(item)
        return self.dataset.get(item, item)

    def _allocate(self, item):
        """Give ``item`` a value, and make a regex of every key that
        takes: of a host name, also its short name and its domain. An item
        ``sanitize_item()`` refuses lands in ``_bad_items`` instead.
        """
        self._added = []
        try:
            self.add_sanitised_item_to_dataset(item)
        finally:
            added, self._added = self._added, None
        if self.compile_regexes:
            for key in dict.fromkeys(added):
                self.add_regex_item(key)

    def add_regex_item(self, item):
        """Add an item to the regexes dict and then re-sort the list that the
        parsers will use during parse_line()

        :param item:    The unobfuscated item to generate a regex for
        :type item:     ``str``
        """
        if self.ignore_item(item):
            return
        # skip items already in the _regexes_made set and items detected by
        # parser._parse_line via the static regex_pattern
        if (item not in self._regexes_made and
                not self._static_regex.fullmatch(item)):
            # we do re.I everywhere, so unify the item
            self._regex_source.setdefault(item.lower(), item)
            item = item.lower()
            # save the item in a set to avoid clobbering existing regexes,
            # as searching this set is significantly faster than searching
            # through the actual compiled_regexes list, especially for very
            # large collections of entries
            self._regexes_made.add(item)
            # don't iteratively build compiled_regexes and compiled_search
            # during initialisation, that is redundant;
            # generate_compiled_regexes is called at the end of init
            if self.initializing:
                return
            # add the item, Pattern tuple directly to the compiled_regexes list
            # and then sort the existing list, rather than rebuild the list
            # from scratch every time we add something like we would do if we
            # tracked/saved the item and the Pattern() object in a dict or in
            # the set above
            _reg = self.get_regex_result(item)
            if self.use_token_lookup:
                self._regex_dict[item] = _reg
                if self._is_simple_token(item):
                    self._simple_tokens.add(item)
                else:
                    self._complex_items.append(item)
                    self._index_complex_item(item)
            else:
                self.compiled_regexes.append((item, _reg))
                self.compiled_regexes.sort(
                    key=lambda x: len(x[0]), reverse=True)
                self.generate_compiled_regexes(only_search=True)

    def generate_compiled_regexes(self, only_search=False):
        keys = sorted(self._regexes_made, key=len, reverse=True)
        if self.use_token_lookup:
            if not only_search:
                self._regex_dict = {
                    item: self.get_regex_result(item) for item in keys
                }
            self._simple_tokens = {
                item for item in self._regexes_made
                if self._is_simple_token(item)
            }
            self._complex_items = [
                item for item in self._regexes_made
                if not self._is_simple_token(item)
            ]
            self._complex_index = {}
            self._complex_always = []
            for item in self._complex_items:
                self._index_complex_item(item)
        else:
            if not only_search:
                self.compiled_regexes = [
                    (item, self.get_regex_result(item)) for item in keys
                ]
            pattern = "|".join([f'{self.get_regex_escape(k)}' for k in keys])
            self.compiled_search = re.compile(
                self.get_regex_fullword(pattern),
                flags=re.I
            )

    def _is_simple_token(self, item):
        """Whether ``item`` is one token of a line, found by looking it up
        among the line's tokens. Anything the splitter would cut, a space,
        the hyphen of 'crash-override' or a letter outside a-z such as the
        'u' with an umlaut in a name, makes it a complex item instead,
        found through its first token.
        """
        return self._token_splitter.search(item) is None

    def _index_complex_item(self, item):
        """File a complex item under its first token, so a line is only
        searched for it when the line holds that token.
        """
        first = self._token_splitter.split(item, maxsplit=1)[0]
        if first:
            self._complex_index.setdefault(first, []).append(item)
        else:
            self._complex_always.append(item)

    def get_matched_items(self, line, tokens=None):
        """Return (item, regex) pairs for items that match in the line.

        For token-lookup maps, returns only the specific items found via
        set intersection / substring matching, rather than the full
        compiled_regexes list.

        For regex-based maps, falls back to returning all compiled_regexes
        when compiled_search matches (original behavior).

        :param tokens:  The tokens of the line as read, shared with the
                        other maps; split from ``line`` when not given
        :type tokens:   ``LineTokens``
        """
        if self.use_token_lookup:
            line_lower = line.lower()
            if tokens is None:
                tokens = LineTokens(line)
            found = tokens.get(self._token_splitter)

            result = []
            for item in found & self._simple_tokens:
                result.append((item, self._regex_dict[item]))
            if self._index_complex:
                complex_items = [
                    item for token in found.intersection(self._complex_index)
                    for item in self._complex_index[token]
                ]
                complex_items.extend(self._complex_always)
            else:
                complex_items = self._complex_items
            for item in complex_items:
                if item in line_lower:
                    result.append((item, self._regex_dict[item]))

            if len(result) > 1:
                result.sort(key=lambda x: len(x[0]), reverse=True)
            return result
        if self.compiled_search.search(line):
            return self.compiled_regexes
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
        return re.escape(item)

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

        if self.strict_tokenisation:
            # Enhanced word boundary: also split on escape sequences
            # %XX (e.g., %1B), #NNN (e.g., #033), ANSI endings ([\[0-9;][0-9]m)
            # Lookbehind: preceded by escape seq endings OR not by alphanumeric
            # Using character classes for fixed-width lookbehinds
            #
            # ANSI lookbehind: 3-char (?<=[\[0-9;][0-9]m) avoids false hits on
            # non-ANSI suffixes like "v2m" (v not in [\[0-9;]).  Python regex
            # lookbehinds are fixed-width; the full ANSI pattern is
            # unusable here;
            # [\[0-9;] matches '[' (real ANSI) or ';'/digit (corrupted ANSI).
            lookbehind = (r'(?:(?<=%[0-9a-fA-F]{2})|(?<=#[0-9]{3})|'
                          r'(?<=[\[0-9;][0-9]m)|(?<![a-z0-9]))')
            # Lookahead: not followed by a letter or digit, which lets the
            # %XX and #NNN sequences through, or followed by a real or
            # corrupted ANSI sequence, which starts with a letter
            lookahead = r'(?:(?![a-z0-9])|(?=B(?:;[0-9]+)+m))'
            return rf'{lookbehind}{item}{lookahead}'
        # the item is a whole word when no letter or digit touches it. A
        # word boundary would do for the right side only if every item
        # ended in a letter or digit: 'c++' and 'corp.' do not
        return rf'(?<![a-z0-9]){item}(?![a-z0-9])'

    def get_regex_fullword(self, item):
        item = rf'(?:{item})'
        return self._apply_word_boundaries(item)

    def get_regex_result(self, item):
        """Generate the object/value that is used by the parser when iterating
        over pre-generated regexes during parse_line(). For most parsers this
        will simply be a ``re.Pattern()`` object, but for more complex parsers
        this can be overridden to provide a different object, e.g. a tuple,
        for that parser's specific iteration needs.

        :param item:    The unobfuscated string to generate the regex for
        :type item:     ``str``

        :returns:       A compiled regex pattern for the item
        :rtype:         ``re.Pattern``
        """
        item = self._apply_word_boundaries(self.get_regex_escape(item))
        return re.compile(item, re.I)

    def _string_key_pattern(self, key):
        """Pattern for ``key`` as a whole token inside a bare string. Maps
        whose keys can be a prefix of a longer key of the same kind, such as
        IPv4 addresses, override this to tighten the boundaries.
        """
        return rf'(?<![0-9a-zA-Z:]){re.escape(key)}(?![0-9a-zA-Z:])'

    def get_string_key_regex(self, key):
        """Regex used when substituting ``key`` inside a filename or other
        bare string, so that a key is only replaced as a whole token and
        never inside a longer key that happens to contain it.

        :param key:     The unobfuscated item to build the regex for
        :type key:      ``str``

        :returns:       A compiled regex matching ``key`` as a whole token
        :rtype:         ``re.Pattern``
        """
        try:
            return self._string_key_regexes[key]
        except KeyError:
            reg = re.compile(self._string_key_pattern(key), re.I)
            self._string_key_regexes[key] = reg
            return reg

    def sanitize_item(self, item):
        """Perform the obfuscation relevant to the item being added to the map.

        This should be overridden by each type of map that subclasses SoSMap

        Positional arguments:

            :param item:        The plaintext object to obfuscate
        """
        return item

    def get(self, item):
        """Retrieve an item's obfuscated counterpart from the map. If the item
        does not yet exist in the map, add it by generating one on the fly
        """
        if self.ignore_item(item):
            return item
        if item not in self.dataset:
            return self.add(item)
        return self.dataset[item]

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
