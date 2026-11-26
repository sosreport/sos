# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

# pylint: disable=no-member

import bisect
import collections
import contextlib
import math
import re

from sos.cleaner.finders import finders_for
from sos.cleaner.mappings import SoSMap

# the finders a parser runs where it is: those that give values, which pass
# one asks the map for the candidates of what they find and pass two writes
# the values of, and those that only look up what the map holds
Running = collections.namedtuple('Running', 'giving looking_up')


def _moved_spans(written, applied):
    """The spans of the values written in a line, ``written``, once the
    values ``applied``, ``(start, end, value)`` in order, are written in it
    too: each span moved by what the values before it changed the line's
    length by, and joined to a value written over part of it.
    """
    places = []
    shift = 0
    for start, end, value in applied:
        places.append((start, end, start + shift, start + shift + len(value)))
        shift += len(value) - (end - start)
    starts = [place[0] for place in places]

    def moved(pos, low):
        i = bisect.bisect_right(starts, pos) - 1
        if i < 0:
            return pos
        start, end, new_start, new_end = places[i]
        if pos == start:
            return new_start
        if pos < end:
            return new_start if low else new_end
        return pos + new_end - end

    spans = sorted([(moved(start, True), moved(end, False))
                    for start, end in written] +
                   [(new_start, new_end) for _, _, new_start, new_end
                    in places])
    joined = [spans[0]]
    for start, end in spans[1:]:
        if start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        else:
            joined.append((start, end))
    return joined


class SoSCleanerParser():
    """Parsers are used to build objects that will take a line as input,
    parse it for a particular pattern (E.G. IP addresses) and then make any
    necessary substitutions by referencing the SoSMap() associated with the
    parser.

    A new parser sets the class attributes below, ``map_class`` among them:
    the base ``SoSMap`` has no values to give. Its map gives each new item a
    value in ``sanitize_item()`` and, where it counts its values, carries the
    count on past those a mapping file holds in ``load_config()``. A value
    that is the item itself, a real item or another item's value is refused
    (see ``SoSMap.refusal()``): the item is left as written and the run exits
    with status 3, naming it.

    :param config: The mapping file's sections, by map key
    :type config: ``dict``

    :param skip_cleaning_files: Regexes of file names the parser must skip
    :type skip_cleaning_files: ``list``

    :cvar name:     The parser name, used in logging errors
    :vartype name: ``str``

    :cvar regex_pattern:   A static (compiled) regex pattern to check for every
                           line processed
    :vartype regex_pattern: ``re.Pattern``

    :cvar mapping: Used by the parser to store and obfuscate matches
    :vartype mapping: ``SoSMap()``

    :cvar map_class: The class of ``mapping``, built from the mapping file's
                     ``map_file_key`` section
    :vartype map_class: ``SoSMap`` or a subclass of it


    :cvar map_file_key: The key in the ``map_file`` to read when loading
                        previous obfuscation matches
    :vartype map_file_key: ``str``

    Writing a parser and its map:

    1. Set ``name``, ``map_file_key``, ``map_class`` and ``regex_pattern``,
       whose group 1 is the item, and ``parser_skip_files``. A parser
       that keeps ``compile_regexes`` finds the items its map holds by
       token, so its map sets ``use_token_lookup``; one whose items are
       not words sets ``compile_regexes`` to False, on the parser and the
       map, and finds them as step 4 says.
    2. Write each way items are found besides the pattern as a finder, a
       module of ``sos.cleaner.finders`` (see ``Finder``), never in
       ``scan_line()`` or ``_parse_line()``, so that pass one finds every
       item pass two replaces.
    3. For a costly pattern, give ``_may_match()`` a cheaper test every
       match passes. Pass two runs the pattern on every line that test
       lets through.
    4. Replace forms that are only looked up, never given a value, with
       finders that give no values, or, where finding them takes the
       map's own tables, in ``_parse_known_forms()``, with those tables
       made in ``prepare_lookups()``.
    5. Give the map ``sanitize_item()`` and the hooks of ``SoSMap`` its
       policy needs, and add it to the tests that hold every map's
       ``candidate()`` to its ``get()``, on items picked by hand and on
       items made at random. Set the map's own attributes before it calls
       ``super().__init__()``, as ``SoSMacMap`` does: that loads its
       section of the mapping file, through those hooks.
    6. Add the parser's forms to the tests of text that must stay as
       written.
    7. Add the parser, named ``SoS<Name>Parser``, to ``SoSCleaner``'s
       list of parsers and its imports, and '<name>' to the values of
       --disable-parsers in sos-clean(1). Its place in the list is the
       order the parsers clean a line in, each on what the one before
       wrote: where its items hold another parser's, it comes before that
       parser, or sets ``whole_words``, and that parser leaves such items
       alone, see ``heed_whole_words()``, as the hostname parser leaves the
       'cereal' of the user name 'cereal_killer' to the username parser,
       which runs later. A parser that sets ``whole_words`` leaves alone
       no other's items, so that one that does too, after it, is not
       kept whole of it: the keyword 'cereal' still cuts 'cereal_killer'.
    8. Keep no state that changes what a later line or file yields: a
       file may be cut into parts, see ``FileEngine.cut()``, and the
       workers take files in any order, so what pass one and pass two see
       differs. Pass two also gives a line it read before, in any file,
       what it made of the line then while ``cleaning_setup()`` is the
       same, so state a line sets belongs there. A parser that overrides
       ``cleaning_file()`` has the file's name in it, so that a line is
       answered so only from its own file, whether or not it enters the
       base's; the base keeps the name to itself, so a parser that acts
       on it overrides that method, and a finder is given it in
       ``Finder.runs_in()`` only to say whether it runs there. A test
       cleans the test archive with and without that memo.
       A cache that answers the same either way may stay, as the hostname
       parser's memo of the line it was last asked about does. Pass one
       asks the map with ``candidate()``, never ``get()``: a worker that
       gives a value stops the run. A prepper keys its items by
       ``map_file_key`` without its '_map'.
    """

    name = 'Undefined Parser'
    regex_pattern = re.compile(r'(?!)')  # match nothing
    parser_skip_files = []  # list of skip files relevant to a parser
    skip_cleaning_files = []   # list of global skip files from cmdline args
    map_file_key = 'unset'
    map_class = SoSMap
    compile_regexes = True
    # Whether asking the map about a match costs enough that a worker
    # should remember the answers, see remember()
    remembers = False
    # the most answers remembered, 1 << 16 (65,536); at the limit _ask()
    # forgets them all and starts again
    ANSWER_LIMIT = 1 << 16
    # whether the map replaces the owner and group names of archive
    # members, see SoSCleaner.owner_name()
    cleans_owner_names = False
    # whether the map's items are replaced whole, as a user name or a
    # keyword is, by a parser that runs after another whose items they
    # hold, see heed_whole_words()
    whole_words = False

    def __init__(self, config, skip_cleaning_files=[],
                 strict_tokenisation=False):
        if self.map_class is SoSMap:
            raise TypeError(f"{type(self).__name__} sets no map_class, and "
                            f"the base SoSMap has no values to give")
        self.mapping = self.map_class(self.regex_pattern, strict_tokenisation,
                                      config=config.get(self.map_file_key))
        if self.compile_regexes != self.mapping.compile_regexes:
            # the parser runs the map's compiled regexes, and the map makes
            # them, only where each says so: an item would be left as it is
            raise TypeError(f"{type(self).__name__} and its map "
                            f"{type(self.mapping).__name__} differ on "
                            f"compile_regexes")
        if self.compile_regexes and not self.mapping.use_token_lookup:
            # each item's compiled regex alone would match it inside longer
            # words, and count no miss
            raise TypeError(f"{type(self).__name__} compiles regexes for "
                            f"its items, and its map does not look them up "
                            f"by token")
        # what an overriding cleaning_file() sets is the file's own, see
        # in_file()
        self._own_files = (type(self).cleaning_file
                           is not SoSCleanerParser.cleaning_file)
        self.__file = None
        self.skip_cleaning_files = skip_cleaning_files
        self._answers = None
        # whether the file being cleaned is one of parser_skip_files, see
        # looking_up_only()
        self.in_skipped_file = False
        # where the parser wrote values in the line it is parsing, as
        # sorted (start, end) spans; None outside parse_line() and
        # parse_string_for_keys()
        self._written = None
        self._finders = tuple(self.finders())
        # the finders run in a name, and in a file outside in_file()
        self._running = self._in_names = self._finders_in(None)
        self._generate_skip_regexes()

    def remember(self):
        """From here on, keep what the map answers for the text of a match
        and answer the same text from that. This is for the worker
        processes of either pass only, in which a map never changes: pass
        one only reads it and pass two has it frozen, where the one thing
        asking does is note a miss. An answer that noted one is not kept,
        so that each file it stands in is noted too, see
        ``SoSMap.missed_in``. A process in which a map is still given
        items must not call this.
        """
        if self.remembers:
            self._answers = {}

    def _ask(self, lookup, text, known):
        """What ``lookup`` answers for ``text``, a match of the pattern,
        or ``known`` where the text is one of the map's own values.

        :param lookup:  The map's ``get()`` or ``candidate()``, or its
                        counterpart for names
        :type lookup:   ``callable``
        """
        answers = self._answers
        if answers is None:
            if self.mapping.taken_as_fake(text):
                return known
            return lookup(text)
        try:
            return answers[lookup, text]
        except KeyError:
            if len(answers) >= self.ANSWER_LIMIT:
                answers.clear()
            noted = SoSMap.misses_noted
            answer = (known if self.mapping.taken_as_fake(text)
                      else lookup(text))
            if noted == SoSMap.misses_noted:
                answers[lookup, text] = answer
            return answer

    def _generate_skip_regexes(self):
        """Generate the regexes for the parser's configured parser_skip_files
        or global skip_cleaning_files, so that we don't regenerate them on
        every file being examined for if the parser should skip a given file.
        ``user_skip_patterns`` holds those of skip_cleaning_files alone.
        """
        self.skip_patterns = []
        for p in self.parser_skip_files + self.skip_cleaning_files:
            self.skip_patterns.append(re.compile(p))
        self.user_skip_patterns = [re.compile(p) for p in
                                   self.skip_cleaning_files]

    def take_options(self, opts):
        """Take what the command's options give this parser beyond what
        every parser is made with. The base parser takes nothing.

        :param opts:    The options sos clean runs with
        :type opts:     ``SoSOptions``
        """

    @contextlib.contextmanager
    def in_file(self, rel_name):
        """Scan or clean, within this, the content of the file at
        ``rel_name``, a path in the archive: the parser runs the finders
        that run in that file, see ``Finder.runs_in()``, within its own
        ``cleaning_file()``. Pass one, pass two and the preppers' files all
        enter this, so that each runs the same finders in a file. Outside
        it, and in a name, the parser runs those that run everywhere.
        """
        get_your_booty = self._running, self.__file
        self._running = self._finders_in(rel_name)
        self.__file = rel_name
        try:
            with self.cleaning_file(rel_name):
                yield
        finally:
            self._running, self.__file = get_your_booty

    @contextlib.contextmanager
    def cleaning_file(self, rel_name):  # pylint: disable=unused-argument
        """What the parser does within the file at ``rel_name``, which
        ``in_file()`` enters: a parser that acts per file overrides this,
        and pass two then answers a line from its memo only in the same
        file, see ``cleaning_setup()``. The base does nothing.
        """
        yield

    @contextlib.contextmanager
    def _naming(self):
        """Scan or clean, within this, a name: the parser runs the finders
        that run in a name, whatever file it is in.
        """
        was, self._running = self._running, self._in_names
        try:
            yield
        finally:
            self._running = was

    def _finders_in(self, rel_name):
        """The finders that run in the file at ``rel_name``, or for None in
        a name, as ``Running``.
        """
        here = [finder for finder in self._finders
                if finder.runs_in(rel_name)]
        return Running(
            tuple(finder for finder in here if finder.gives_values),
            tuple(finder for finder in here if not finder.gives_values))

    def cleaning_setup(self):
        """What, besides a line itself, decides what ``parse_line()`` makes
        of the line while the map is frozen: the finders that run in the
        file, see ``in_file()``, and whether the parser only looks up
        in it, see ``looking_up_only()``, and for a parser that overrides
        ``cleaning_file()``, the file. Pass two gives a line it reads
        again under the same setup what it made of the line before, see
        ``FileEngine._clean_lines()``, so a parser that keeps any other
        state from one line to the next must add it here.
        """
        return (self._running, self.in_skipped_file,
                self.__file if self._own_files else None)

    @contextlib.contextmanager
    def looking_up_only(self):
        """Clean, within this, a file the parser skips by its own
        ``parser_skip_files``, in which what its pattern takes is often no
        item at all, as a version number is no address: an item the
        frozen map holds is replaced as anywhere else, and one it does not
        is left as it is and not counted as a miss. The remembered answers
        are put aside meanwhile, so that none given here stands for a miss
        elsewhere.
        """
        answers, self._answers = self._answers, None
        self.mapping.counting_misses = False
        self.in_skipped_file = True
        try:
            yield
        finally:
            self.mapping.counting_misses = True
            self.in_skipped_file = False
            self._answers = answers

    def generate_item_regexes(self):
        """Generate regexes for items the parser will be searching for
        repeatedly without needing to generate them for every file and/or line
        we process

        Not used by all parsers.
        """
        if not self.compile_regexes:
            return
        self.mapping.initializing = True
        for obitem in self.mapping.dataset:
            self.mapping.add_regex_item(obitem)
        self.mapping.initializing = False
        self.mapping.generate_compiled_regexes()

    def parse_line(self, line, tokens=None):
        """This will be called for every line in every file we process, so that
        every parser has a chance to scrub everything.

        This will first try to identify needed obfuscations for items we have
        already encountered (if the parser uses compiled regexes that is) and
        make those substitutions early on. After which, we will then parse the
        line again looking for new matches.

        :param tokens:  The tokens of the line as read, shared by the parsers
                        cleaning it
        :type tokens:   ``LineTokens``
        """
        self._written = []
        line, count = self._parse_stages(line, tokens)
        self._written = None
        return line, count

    def _parse_stages(self, line, tokens):
        """The stages of ``parse_line()``, in their order. A stage does
        not look where an earlier one wrote a value, see ``_put_values()``.
        """
        count = 0
        if self.compile_regexes:
            line, _rcount = self._parse_line_with_compiled_regexes(line,
                                                                   tokens)
            count += _rcount
        line, _kcount = self._look_up(line)
        line, _count = self._parse_line(line)
        count += _kcount + _count
        return line, count

    def _look_up(self, line):
        """The stage that gives no values: the finders that give none,
        then ``_parse_known_forms()``.

        :returns: The line, and the number of items replaced
        :rtype: ``tuple``, ``(str, int)``
        """
        line, count = self._run_lookups(line)
        line, more = self._parse_known_forms(line)
        return line, count + more

    def _run_lookups(self, line):
        """Each finder that gives no values replaces what it finds that
        the map holds, see ``Finder.known()``, on the line as the one
        before left it.

        :returns: The line, and the number of items replaced
        :rtype: ``tuple``, ``(str, int)``
        """
        count = 0
        for finder in self._running.looking_up:
            found = []
            for start, end, item, *how in finder.find(line):
                if self._is_written(start, end) or \
                        self.mapping.taken_as_fake(item):
                    continue
                value = finder.known(item)
                if value is not None:
                    found.append((start, end, finder.write(
                        value, line[start:end], *how)))
            # most find nothing on most lines
            if found:
                line, applied = self._put_outside(line, found)
                count += applied
        return line, count

    def prepare_lookups(self):
        """Make the tables ``_parse_known_forms()`` looks items up in now,
        in the parent, so that the workers of pass two start with them.
        Parsers whose map keeps such tables override this.
        """

    def heed_whole_words(self, whole, keywords=frozenset()):
        """Make the parser's tables, see ``prepare_lookups()``, and have
        its map leave to the maps of ``whole`` what this parser would
        replace inside an item of theirs, so that the parser that replaces
        the item whole, which runs later, does not find it cut.

        :param whole:   The maps whose items are replaced whole, see
                        ``whole_words``, each with those items, in lower
                        case
        :type whole:    ``dict``

        :param keywords: The items given as keywords, in lower case
        :type keywords: ``set``
        """
        pump_up = set().union(*whole.values())
        self.mapping.leave_whole({})
        held = self.mapping.heed_whole_words(pump_up, keywords)
        self.prepare_lookups()
        if self.whole_words:
            return
        self.mapping.freeze()
        try:
            with self.looking_up_only():
                # what lies inside a word of letters alone is no item
                held.update(word for word in pump_up
                            if not word.isalpha() and self._cuts(word))
        finally:
            self.mapping.thaw()
        self.mapping.leave_whole({holder: held & items
                                  for holder, items in whole.items()})

    def _cuts(self, word):
        """Whether the parser replaces anything in ``word``, an item of
        another map, in a line or a name, where that map's parser is to
        replace it whole. The base parser asks this of what it only looks
        up: what a pattern takes there is an item of its own.
        """
        return self._look_up(word)[1] > 0 or \
            self._parse_known_name(word)[1] > 0

    def _parse_known_forms(self, line):
        """Replace, by lookup alone, the items the map knows where they are
        written in other forms, or stand in other places, than the
        parser's pattern takes: no item is given a value here, and none is
        counted as a miss. Parsers whose items have such forms override
        this.

        :param line:    The line as read
        :type line:     ``str``

        :returns: The line, and the number of items replaced
        :rtype: ``tuple``, ``(str, int)``
        """
        return line, 0

    def _parse_known_name(self, name):
        """``_parse_known_forms()`` for a file or directory name, on which
        the parser's pattern has run. Parsers that look further in names
        override this.
        """
        return self._parse_known_forms(name)

    def _is_written(self, start, end):
        """Whether ``start`` to ``end`` of the line being parsed lies in a
        value the parser wrote in it. Such text is no item, whatever it
        equals: a real item can equal a value, and is found where the
        parser has not written.
        """
        written = self._written
        if not written:
            return False
        # the last span that starts at or before start: spans never overlap
        i = bisect.bisect_right(written, (start, math.inf)) - 1
        return i >= 0 and end <= written[i][1]

    def _overlaps_written(self, start, end):
        """Whether any of ``start`` to ``end`` of the line being parsed
        lies in a value the parser wrote in it, see ``_is_written()``.
        """
        written = self._written
        if not written:
            return False
        i = bisect.bisect_left(written, (end, -1)) - 1
        return i >= 0 and written[i][1] > start

    def _put_values(self, line, found):
        """``line`` with the value of each ``(start, end, value)`` of
        ``found`` written in place of what stands there; of two that
        overlap, the one that starts first. One that lies in a value the
        parser wrote in the line before is left out, and the places of
        those written now are noted, see ``_is_written()``.

        :returns: The line, and the number of values written
        :rtype: ``tuple``, ``(str, int)``
        """
        if not found:
            return line, 0
        applied = []
        done = 0
        for start, end, value in sorted(found):
            if start < done or self._is_written(start, end):
                continue
            applied.append((start, end, value))
            done = end
        if not applied:
            return line, 0
        pieces = []
        done = 0
        for start, end, value in applied:
            pieces.append(line[done:start])
            pieces.append(value)
            done = end
        pieces.append(line[done:])
        if self._written is not None:
            self._written = _moved_spans(self._written, applied)
        return ''.join(pieces), len(applied)

    def _put_outside(self, line, found):
        """``_put_values()``, but for what lies inside a longer word the
        map leaves whole, see ``heed_whole_words()``."""
        return self._put_values(
            line, self.mapping.outside_whole_words(line, found))

    def _put_known(self, line, item, reg):
        """``line`` with the value of ``item``, a key of the map, written
        where ``reg`` matches, and the number of places. An item the map
        takes for one of its values is left as written, and so is one with
        no value, in every case.
        """
        if self.mapping.taken_as_fake(item):
            return line, 0
        value = self.mapping.get_known(item)
        if value.lower() == item:
            return line, 0
        return self._put_outside(
            line, [(match.start(), match.end(), value)
                   for match in reg.finditer(line)])

    def _parse_line_with_compiled_regexes(self, line, tokens=None):
        """Check the provided line against known items we have encountered
        before and have pre-generated regex Pattern() objects for.

        :param line:    The line to parse for possible matches for obfuscation
        :type line:     ``str``

        :param tokens:  The tokens of the line as read
        :type tokens:   ``LineTokens``

        :returns:   The obfuscated line and the number of changes made
        :rtype:     ``str``, ``int``
        """
        matched = self.mapping.get_matched_items(line, tokens)
        if not matched:
            return line, 0
        if self.mapping.use_token_lookup:
            return self._replace_known(line, matched)
        count = 0
        for item, reg in matched:
            line, _count = self._put_known(line, item, reg)
            count += _count
            # break the cycle if no further search can apply
            if _count and not self.mapping.compiled_search.search(line):
                break
        return line, count

    def _replace_known(self, line, matched):
        """Replace the known items ``matched`` found in ``line`` with
        their values, each where it stands in the line as read. No item is
        then looked for in a value just written, and two items that
        overlap, as 'zero-cool' and 'cool-zero' do in 'zero-cool-zero',
        are settled the same way on every run rather than by the order
        the items happen to come in.

        :param line:    The line or name
        :type line:     ``str``

        :param matched: ``(item, regex)`` pairs from ``get_matched_items()``
        :type matched:  ``list``

        :returns:   The obfuscated line and the number of changes made
        :rtype:     ``str``, ``int``
        """
        if not matched:
            return line, 0
        if len(matched) == 1:
            return self._put_known(line, *matched[0])
        # the longest item has first claim on the text; items of one
        # length go by name, so the result never depends on their order
        spans = []
        for item, reg in sorted(matched, key=lambda m: (-len(m[0]), m[0])):
            if self.mapping.taken_as_fake(item):
                continue
            value = self.mapping.get_known(item)
            if value.lower() == item:
                # no value: leave every case of it as written
                continue
            for match in reg.finditer(line):
                start, end = match.span()
                if not self._is_written(start, end) and \
                        all(end <= taken[0] or start >= taken[1]
                            for taken in spans):
                    spans.append((start, end, value))
        return self._put_outside(line, spans)

    def _parse_line(self, line):
        """Check the provided line against the parser regex patterns to try
        and discover _new_ items to obfuscate: each finder that gives
        values in turn, then the pattern, on the line as the one before
        left it.

        :param line: The line to parse for possible matches for obfuscation
        :type line: ``str``

        :returns: The obfsucated line, and the number of changes made
        :rtype: ``tuple``, ``(str, int))``
        """
        line, count = self._run_finders(line)
        if self._may_match(line):
            line, more = self._replace_pattern(line)
            count += more
        return line, count

    def finders(self):
        """The finders of the parser's map, see ``sos.cleaner.finders``, in
        the order they run, all before the pattern. Pass one runs the same
        ones that give values as pass two, and asks the map for the
        candidate of each item they find, so that the two passes cannot
        find different items.

        :rtype: ``tuple``
        """
        return finders_for(self.map_file_key, self.mapping)

    def _run_finders(self, line):
        """Pass two's run of the finders that give values: each writes the
        value of what it finds in its place, on the line as the one before
        left it.

        :returns: The line, and the number of items counted
        :rtype: ``tuple``, ``(str, int)``
        """
        count = 0
        for finder in self._running.giving:
            found = []
            seen = 0
            for start, end, item, *how in finder.find(line):
                if self._is_written(start, end):
                    continue
                seen += 1
                value = self._ask(self.mapping.get, item, item)
                if value != item:
                    found.append((start, end, finder.write(
                        value, line[start:end], *how)))
            applied = 0
            if found:
                line, applied = self._put_values(line, found)
            count += seen if finder.counts_all else applied
        return line, count

    def _replace_pattern(self, line):
        """Pass two's run of the parser's pattern, on a line that may hold
        a match of it. Parsers that read their pattern's matches otherwise
        override this and ``_scan_pattern()`` together.

        :returns: The line, and the number of matches
        :rtype: ``tuple``, ``(str, int)``
        """
        return self._replace_matches(line, self.mapping.get)

    def _scan_pattern(self, line):
        """Pass one's run of the parser's pattern: the ``(item, column)``
        of each match the map would allocate.

        :rtype: ``list``
        """
        return self._scan_matches(line, self.mapping.candidate)

    def _may_match(self, line):  # pylint: disable=unused-argument
        """Whether the parser's pattern can match anywhere in ``line``.
        Parsers whose pattern is costly override this with a cheaper test
        that every match of the pattern passes, so that the pattern is
        only run on the lines that pass it.

        :param line:    The line or name
        :type line:     ``str``

        :rtype:         ``bool``
        """
        return True

    def _parse_name(self, name):
        """``_parse_line()`` for a file or directory name. Parsers whose map
        reads a name differently from file content override this.

        :param name:    The name, or path
        :type name:     ``str``

        :returns: The obfuscated name, and the number of changes made
        :rtype: ``tuple``, ``(str, int))``
        """
        return self._parse_line(name)

    def _matches(self, line):
        """The matches of the parser's pattern in ``line``, in order. The
        item is group 1 of each. Parsers whose items can stand where the
        pattern alone does not look override this.
        """
        return self.regex_pattern.finditer(line)

    def _replace_matches(self, line, lookup):
        """Replace each match of the parser's pattern in ``line`` with what
        ``lookup`` gives for it. A match is replaced where it stands: the
        same text elsewhere in the line, inside a longer word or a version
        string, is not one, and is left alone, as 'xgibson.example.com' is
        beside 'gibson.example.com'.

        :param line:    The line or name
        :type line:     ``str``

        :param lookup:  The map's ``get()``, or its counterpart for names
        :type lookup:   ``callable``

        :returns: The obfuscated line, and the number of matches
        :rtype: ``tuple``, ``(str, int))``
        """
        count = 0
        found = []
        for match in self._matches(line):
            item = match.group(1).strip()
            if not item:
                count += 1
                continue
            start = line.index(item, match.start(1))
            end = start + len(item)
            if self._is_written(start, end):
                continue
            count += 1
            new_item = self._ask(lookup, item, item)
            if new_item != item:
                found.append((start, end, new_item))
        return self._put_outside(line, found)[0], count

    def _matches_with_range_ends(self, line, range_end):
        """``_matches()`` for addresses: after each match, also the
        matches of ``range_end`` that start right where it stops, which
        are the further addresses of a range such as 10.0.0.1-10.0.0.9. An
        address pattern does not take anything after a hyphen, as package
        versions look like that.

        :param range_end:   A pattern for a hyphen and an address, the
                            address being group 1
        :type range_end:    ``re.Pattern``
        """
        # a match inside a range given already is given once: the pattern
        # may start again at each address of a long one
        last = -1
        for match in self.regex_pattern.finditer(line):
            if match.start(1) < last:
                continue
            yield match
            end = range_end.match(line, match.end(1))
            while end:
                yield end
                last = end.end(1)
                end = range_end.match(line, last)

    def scan_line(self, line):
        """The items in ``line`` that ``_parse_line()`` would hand to the
        map and the map would allocate, found without allocating or
        changing anything.

        :param line:    The line as read
        :type line:     ``str``

        :returns:   ``(item, column)`` for each, the item as the map would
                    store it, in the order of their columns
        :rtype:     ``list``
        """
        found = self._scan_pattern(line)
        scanning = self._running.giving
        for finder in scanning:
            for start, _, item, *_ in finder.find(line):
                item = self._ask(self.mapping.candidate, item, None)
                if item is not None:
                    found.append((item, start))
        if scanning:
            found.sort(key=lambda item: item[1])
        return found

    def scan_record(self, text):
        """``scan_line()`` for ``text``, a line that may be an audit record,
        or a field of one written as hex. The base parser scans it as any
        line.

        :rtype: ``list``
        """
        return self.scan_line(text)

    def match_kind(self, line, start):  # pylint: disable=unused-argument
        """The kind of the item a match that starts at ``start`` in
        ``line`` is, which the allocation round hands to the map's
        ``add_item()``, or None for a plain one. Parsers whose items are
        of a kind by where they stand override this.

        :rtype:     ``str`` or ``None``
        """
        return None

    def scan_name(self, name):
        """``scan_line()`` for a file or directory name, finding what
        ``parse_string_for_keys()`` would hand to the map.

        :param name:    The name, or path
        :type name:     ``str``

        :returns:   ``(item, column)`` for each
        :rtype:     ``list``
        """
        with self._naming():
            return self.scan_line(name)

    def _scan_matches(self, line, candidate):
        """The ``(item, column)`` of each match ``candidate`` accepts.

        :param candidate:   The map's ``candidate()``, or its counterpart for
                            names
        :type candidate:    ``callable``
        """
        if not self._may_match(line):
            return []
        found = []
        for match in self._matches(line):
            item = self._ask(candidate, match.group(1).strip(), None)
            if item is not None:
                found.append((item, match.start(1)))
        return found

    def parse_string_for_keys(self, string_data):
        """Parse a given string for instances of any obfuscated items, without
        applying the normal regex comparisons first. This is mainly used to
        obfuscate filenames that have, for example, hostnames in them.

        The parser's pattern runs on the name first, as on file content, so
        an item written there in another form than its key, an address
        without the prefix it is known with or a MAC in upper case or with
        dashes, is found, and the finders that give no values look up what
        they find. Then each known key present in it is substituted as a
        whole token, so that a key is never replaced inside a longer key
        that contains it, or, for parsers without compiled regexes,
        known items are looked up where they stand, see
        ``_parse_known_name()``

        :param string_data: The line to be parsed
        :type string_data: ``str``

        :returns: The obfuscated line
        :rtype: ``str``
        """
        with self._naming():
            self._written = []
            # items the static pattern matches in content, such as FQDNs,
            # never get a compiled regex, so give the static pattern its
            # chance first exactly as _parse_line() does for file content
            string_data = self._parse_name(string_data)[0]
            string_data = self._run_lookups(string_data)[0]
            if not self.compile_regexes:
                string_data = self._parse_known_name(string_data)[0]
            elif self.mapping.use_token_lookup:
                string_data = self._replace_known(
                    string_data,
                    self.mapping.get_matched_items(string_data))[0]
            else:
                for item, reg in self.mapping.get_matched_items(string_data):
                    string_data = self._put_known(string_data, item, reg)[0]
            self._written = None
        return string_data

    def get_map_contents(self):
        """Get this parser's section of the mapping file

        :returns: The map's version and every match with its obfuscated
                  counterpart
        :rtype: ``dict``
        """
        return self.mapping.export_section()
