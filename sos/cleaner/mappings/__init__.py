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

from datetime import datetime
import os
import tempfile
from pathlib import Path


soslog = logging.getLogger('sos')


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

    def __init__(self, workdir, _static_regex=re.compile(r'(?!)'),
                 strict_tokenisation=False, no_update=False, config=None):
        # Set strict_tokenisation as instance attribute BEFORE any logic that
        # uses it (e.g., token splitter selection below)
        self.strict_tokenisation = strict_tokenisation
        self.initializing = True
        self.dataset = {}
        # normalised obfuscated values, see value_key()
        self.values = set()
        # items the parser matched that sanitize_item() refused, kept so a
        # repeat is ignored without storing an identity entry
        self._bad_items = set()
        self._regexes_made = set()
        self.compiled_regexes = []
        self.compiled_search = re.compile('(?!)')  # no match
        self._simple_tokens = set()
        self._complex_items = []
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
        self.cname = self.__class__.__name__.lower()
        # workdir's default value '/tmp' is used just by avocado tests,
        # otherwise we override it to /etc/sos/cleaner (or map_file dir)
        self.workdir = workdir
        self.cache_dir = os.path.join(self.workdir, 'cleaner_cache',
                                      self.cname)

        self.cache_counter = 0  # number of persistent items in cache_dir
        # When no_update is True (i.e. cleaner called with --no-update),
        # new items are written as PID-prefixed ephemeral cache files
        # (e.g. "12345_1"), leaving plain-numbered persistent files untouched.
        # This ensures the ephemeral files are never carried over into
        # default_mapping by a subsequent non-no-update run.
        self.no_update = no_update
        self.pid = os.getpid() if no_update else None
        # Tracks the highest PID-prefixed ephemeral file suffix seen so far
        # (no_update only). Kept separate from cache_counter, which always
        # tracks only plain-numbered (persistent) files in both modes.
        self.pid_counter = 0

        # set when the mapping file section for this map could not be used
        self.section_discarded = False
        self.section_error = None
        self.cache_backup_path = None
        if config is not None:
            self.load_section(config)
        # the cache replays after the file, so it only adds what the file
        # does not already hold
        self.load_entries()
        self.initializing = False
        self.generate_compiled_regexes()

    def load_section(self, section):
        """Load this map's section of the mapping file. A section whose
        ``version`` differs from this map's is offered to ``upgrade()``; if
        that returns None the section is discarded, as is a malformed one,
        and ``section_discarded`` and ``section_error`` tell the cleaner to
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
        self.load_config(section['entries'], section)

    def _discard_section(self, reason):
        self.section_discarded = True
        self.section_error = reason
        # the cache beside the file holds the discarded values and would
        # replay them, so it goes aside with the file's backup
        if os.path.isdir(self.cache_dir):
            stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
            self.cache_backup_path = f"{self.cache_dir}.{stamp}.mismatch.bak"
            os.rename(self.cache_dir, self.cache_backup_path)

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

    def load_entries(self):
        """ Load cached entries from the disk. This method must be called when
        we initialize a Map instance and whenever we want to retrieve
        self.dataset (e.g. to store default_mapping file). The later is
        essential since a concurrent Map can add more objects to the cache,
        so we need to update self.dataset up to date.

        Keep in mind that size of self.dataset is usually bigger than number
        of files in the corresponding cleaner's directory: directory contains
        just whole items (e.g. IP addresses) while dataset contains more
        derived objects (e.g. subnets).
        """

        Path(self.cache_dir).mkdir(parents=True, exist_ok=True)
        if self.no_update:
            # Pre-load items from plain-numbered persistent cache files so
            # that this run benefits from prior non-no-update mappings.
            # cache_counter is kept at 0 here: it tracks only our own
            # PID-prefixed ephemeral files, which don't exist yet.
            self._load_persistent_entries()
        self.load_new_entries_from_dir()

    def _load_persistent_entries(self):
        """Load all plain-numbered cache files written by previous
        non-no-update runs into the dataset. These files are not written
        during the current --no-update run and are left untouched.
        """
        with os.scandir(self.cache_dir) as it:
            plain_files = sorted(
                [e.name for e in it if e.name.isdigit()],
                key=int
            )
        for fname in plain_files:
            with open(os.path.join(self.cache_dir, fname),
                      'r', encoding='utf-8') as f:
                item = f.read()
            if not self.dataset.get(item, False):
                self.add_sanitised_item_to_dataset(item)
        if plain_files:
            self.cache_counter = int(plain_files[-1])

    def ignore_item(self, item):
        """Some items need to be completely ignored, for example link-local or
        loopback addresses should not be obfuscated
        """
        if not item or item in self.skip_keys or item in self._bad_items:
            return True
        if self.value_known(item) \
                or (self.ignore_short_items and len(item) <= 3):
            return True
        for skip in self.ignore_matches:
            if re.match(skip, item, re.I):
                return True
        return False

    def insert_to_dataset(self, item, value):
        self.dataset[item] = value
        self.values.add(self.value_key(value))

    def value_key(self, value):
        """Normalised form of an obfuscated value for membership checks. Maps
        whose values appear in files in more than one spelling override this.

        :param value:   An obfuscated value, or a string to test as one
        :type value:    ``str``

        :returns:       The form stored in the value set
        :rtype:         ``str``
        """
        return value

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
            return
        if self.compile_regexes:
            self.add_regex_item(item)

    def load_new_entries_from_dir(self):
        # Load all new items from the cache_dir. "New" = any numbered file not
        # lower than self.cache_counter.
        # The ">=" is essential for calls from self.add(item) / FileExistsError
        # Update self.cache_counter at the end. Exception: in no_update mode,
        # plain_numbers uses ">" because cache_counter is set post-read and
        # no_update never writes plain-numbered files, so no pre-increment /
        # FileExistsError occurs.
        #
        # In no_update mode, items are stored as PID-prefixed files
        # (e.g. "12345_3") so that a subsequent non-no-update run ignores
        # them entirely and they never reach default_mapping.
        pid_prefix = f"{self.pid}_" if self.no_update else ""
        pid_numbers = []
        plain_numbers = []
        with os.scandir(self.cache_dir) as it:
            for f in it:
                if pid_prefix and f.name.startswith(pid_prefix):
                    suffix = f.name[len(pid_prefix):]
                    if suffix.isdigit() and int(suffix) >= self.pid_counter:
                        pid_numbers.append(suffix)
                elif f.name.isdigit():
                    n = int(f.name)
                    if (n > self.cache_counter if self.no_update
                            else n >= self.cache_counter):
                        plain_numbers.append(f.name)
        pid_numbers.sort(key=int)
        for file_num in pid_numbers:
            fname = os.path.join(self.cache_dir, f"{self.pid}_{file_num}")
            with open(fname, 'r', encoding='utf-8') as f:
                item = f.read()
            if not self.dataset.get(item, False):
                self.add_sanitised_item_to_dataset(item)
        if pid_numbers:
            self.pid_counter = int(pid_numbers[-1])
        plain_numbers.sort(key=int)
        for file_num in plain_numbers:
            with open(os.path.join(self.cache_dir, file_num),
                      'r', encoding='utf-8') as f:
                item = f.read()
            if not self.dataset.get(item, False):
                self.add_sanitised_item_to_dataset(item)
        if plain_numbers:
            self.cache_counter = int(plain_numbers[-1])

    def add(self, item):
        """Add a particular item to the map, generating an obfuscated pair
        for it.

        Positional arguments:

            :param item:        The plaintext object to obfuscate
        """
        if self.ignore_item(item):
            return item

        tmpfile = None
        # an item sanitize_item() refuses lands in _bad_items instead of the
        # dataset, which ends the loop as well
        while item not in self.dataset and item not in self._bad_items:
            if not tmpfile:
                # pylint: disable=consider-using-with
                tmpfile = tempfile.NamedTemporaryFile(dir=self.cache_dir)
                with open(tmpfile.name, 'w', encoding='utf-8') as f:
                    f.write(item)
            try:
                if self.no_update:
                    self.pid_counter += 1
                    link_name = f"{self.pid}_{self.pid_counter}"
                else:
                    self.cache_counter += 1
                    link_name = f"{self.cache_counter}"
                os.link(tmpfile.name,
                        os.path.join(self.cache_dir, link_name))
                self.add_sanitised_item_to_dataset(item)
            except FileExistsError:
                self.load_new_entries_from_dir()

        return self.dataset.get(item, item)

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
                if item.isalnum():
                    self._simple_tokens.add(item)
                else:
                    self._complex_items.append(item)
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
                item for item in self._regexes_made if item.isalnum()
            }
            self._complex_items = [
                item for item in self._regexes_made if not item.isalnum()
            ]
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

    def get_matched_items(self, line):
        """Return (item, regex) pairs for items that match in the line.

        For token-lookup maps, returns only the specific items found via
        set intersection / substring matching, rather than the full
        compiled_regexes list.

        For regex-based maps, falls back to returning all compiled_regexes
        when compiled_search matches (original behavior).
        """
        if self.use_token_lookup:
            line_lower = line.lower()
            tokens = set(self._token_splitter.split(line_lower))
            tokens.discard('')

            result = []
            for item in tokens & self._simple_tokens:
                result.append((item, self._regex_dict[item]))
            for item in self._complex_items:
                if item in line_lower:
                    result.append((item, self._regex_dict[item]))

            if len(result) > 1:
                result.sort(key=lambda x: len(x[0]), reverse=True)
            return result
        if self.compiled_search.search(line):
            return self.compiled_regexes
        return []

    def get_regex_escape(self, item):
        return rf'{re.escape(item)}'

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
            # Lookahead: followed by word boundary, _, -, or escape sequences
            # ANSI lookahead: matches both real and corrupted ANSI sequences
            lookahead = (r'(?=\b|_|-|%[0-9a-fA-F]{2}|#[0-9]{3}|'
                         r'B(?:;[0-9]+)+m)')
            return rf'{lookbehind}{item}{lookahead}'
        return rf'(?<![a-z0-9]){item}(?=\b|_|-)'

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
        item = self._apply_word_boundaries(re.escape(item))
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

    def cleanup_no_update_cache(self):
        """Remove the PID-prefixed ephemeral cache files written during a
        --no-update run so they are never visible to a subsequent run and
        never reach default_mapping. Must only be called when no_update=True
        and only after all cleaning is done.

        Safe to run while other sos clean --no-update processes are active:
        each such process owns a unique PID prefix and only deletes its own
        files, so concurrent invocations never interfere with one another.
        """
        pid_prefix = f"{self.pid}_"
        try:
            with os.scandir(self.cache_dir) as it:
                for f in it:
                    if f.name.startswith(pid_prefix):
                        os.unlink(f.path)
        except OSError:
            pass  # best-effort; stale files are harmless to subsequent runs
