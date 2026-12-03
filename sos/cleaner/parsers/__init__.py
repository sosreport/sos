# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

# pylint: disable=no-member

import collections
import contextlib
import functools
import heapq
import itertools
import operator
import re
import sys

from sos.cleaner.finders import finders_for
from sos.cleaner.mappings import SoSMap
from sos.cleaner.parsers.claims import LineClaims
from sos.utilities import ImporterHelper, import_module

# the column of an ``(item, column)`` that pass one finds
_COLUMN = operator.itemgetter(1)

# the finders a parser runs where it is: those that give values, which pass
# one asks the map for the candidates of what they find and pass two writes
# the values of, and those that only look up what the map holds
Running = collections.namedtuple('Running', 'giving looking_up')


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
    4. Replace non-canonical forms that are only looked up, never given a
       value, with finders in ``sos.cleaner.finders`` that set
       ``gives_values = False`` (warming any lookup tables they need in
       ``Finder.prepare()``). Reserve ``_parse_known_boundaries()`` on the
       parser strictly for canonical-pattern boundary fallbacks that need
       ``LineClaims``, ``in_skipped_file``, or ``self.regex_pattern``; it
       claims what it replaces with ``_claim_outside()``, see step 8.
    5. Give the map ``sanitize_item()`` and the hooks of ``SoSMap`` its
       policy needs, and add it to the tests that hold every map's
       ``candidate()`` to its ``get()``, on items picked by hand and on
       items made at random. The map's ``__init__()`` sets its state
       only: its section of the mapping file is loaded, through those
       hooks, once the map is whole, see ``SoSMap.made_whole()``.
    6. Add the parser's forms to the tests of text that must stay as
       written.
    7. Name the parser ``SoS<Name>Parser``, in a module of this package,
       which is how the cleaner finds it, see ``parser_classes()``, and
       add '<name>' to the values of --disable-parsers in sos-clean(1).
       Its ``priority`` places it in the order the parsers claim a line
       in, see step 8: where its items hold another parser's, it comes
       before that parser, or sets ``whole_words``, and that parser
       leaves such items alone, see ``heed_whole_words()``, as the
       hostname parser leaves the 'cereal' of the user name
       'cereal_killer' to the username parser, which runs later. A parser
       that sets ``whole_words`` leaves alone no other's items; where a
       later one that sets it too finds a longer item that holds one
       whole, its claim takes the place of the earlier one's, see
       ``_gives_way()``: the user name 'cereal_killer' is replaced whole
       though 'cereal' is a keyword.
    8. Write nothing in the line. Each stage, a method named in
       ``line_stages`` or ``name_stages``, reads the line as read, claims
       the span of each item it gives a value, see ``_claim()``, and
       returns its count; no stage of any parser claims a span that an
       earlier one claimed any of, see ``LineClaims``, and the line is
       written once, from the claims. A parser that orders its stages
       otherwise declares its own tuple, as the hostname parser does. A
       rule that needs to know what stands next to an item asks the
       claims, as the IP parser asks what value ends at the dot before an
       address in ``_known_after_value()``, never the text another
       parser would write. A value that ends in the text as written, but
       for case, may claim that as an open tail, inside which a later
       parser claims what it finds, as a host name's value does with its
       top-level domain. That, and a longer item of a parser that sets
       ``whole_words`` over a word of another's, see step 7, are the
       exceptions to the first claim standing.
    9. Keep no state that changes what a later line or file yields: a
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
    # where the parser cleans a line among the others, the lowest first,
    # see parser_classes(); each parser's is its own
    priority = None
    # the stages of its own the parser runs finders that give no values
    # in, see Finder.stage
    finder_stages = frozenset()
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
    # the stages of parse_line(), in the order of their precedence, see
    # _run_stages(): the items the map holds, what is only looked up, and
    # what the finders and the pattern find
    line_stages = ('_known_items', '_look_up', '_parse_line')
    # those of parse_string_for_keys()
    name_stages = ('_parse_name', '_run_lookups', '_known_in_name')

    def __init__(self, config, skip_cleaning_files=None,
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
            # a map finds the items' compiled regexes by token alone, so
            # this one would find none of them
            raise TypeError(f"{type(self).__name__} compiles regexes for "
                            f"its items, and its map does not look them up "
                            f"by token")
        # what an overriding cleaning_file() sets is the file's own, see
        # in_file()
        self._own_files = (type(self).cleaning_file
                           is not SoSCleanerParser.cleaning_file)
        self.__file = None
        self.skip_cleaning_files = list(skip_cleaning_files or ())
        self._answers = None
        # whether the file being cleaned is one of parser_skip_files, see
        # looking_up_only()
        self.in_skipped_file = False
        # the claims on the line or name being cleaned, see _run_stages();
        # None outside it
        self._claims = None
        self._finders = tuple(self.finders())
        self._check_stages()
        # the finders run in a file outside in_file(), and those run in a name
        self._running = self._finders_in(None)
        self._in_names = self._finders_in(None, in_name=True)
        self._generate_skip_regexes()

    def _check_stages(self):
        """Raise where a stage the parser runs is not one of its methods,
        or a finder's is not one it runs, which would leave the finder
        unrun."""
        name = type(self).__name__
        for stage in self.line_stages + self.name_stages:
            if not callable(getattr(self, stage, None)):
                raise TypeError(f"{name} has no stage method '{stage}'")
        for finder in self._finders:
            stage = finder.stage
            where = f"{type(finder).__name__} of {name}"
            if stage is not None and stage not in self.finder_stages:
                raise TypeError(f"{where}: no stage '{stage}' runs it")
            if stage == 'pattern' and \
                    not callable(getattr(finder, 'pattern', None)):
                raise TypeError(f"{where}: a finder of stage 'pattern' "
                                "needs pattern()")

    def remember(self):
        """From here on, keep what the map answers for the text of a match
        and answer the same text from that. This is for the worker
        processes of either pass only, in which a map never changes: pass
        one only reads it and pass two has it frozen, where the one thing
        asking does is note a miss. An answer that noted one is not kept,
        so that each file it stands in is noted too, see
        ``Pass.missed_in``. A process in which a map is still given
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
            run_pass = self.mapping.run_pass
            noted = run_pass.misses_noted
            answer = (known if self.mapping.taken_as_fake(text)
                      else lookup(text))
            if noted == run_pass.misses_noted:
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

    def _finders_in(self, rel_name, in_name=False):
        """The finders that run in the file at ``rel_name``, or for None
        outside ``in_file()`` (and when ``in_name`` is True, only those
        with ``Finder.in_names``), as ``Running``.
        """
        here = [finder for finder in self._finders
                if finder.runs_in(rel_name) and
                (not in_name or finder.in_names)]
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

        Each of ``line_stages`` reads the line as read, see
        ``_run_stages()``: in the base's order, the items the map holds
        first, for a parser that compiles regexes for them, then what is
        only looked up, then what the finders and the pattern find. The
        line is then written once, with every value in its place.

        :param tokens:  The tokens of the line as read, shared by the parsers
                        cleaning it
        :type tokens:   ``LineTokens``

        :returns: The obfuscated line, and the number of items counted
        :rtype: ``tuple``, ``(str, int)``
        """
        claims = LineClaims(line, tokens)
        count = self.claim_line(claims)
        return claims.text(), count

    def claim_line(self, claims):
        """``parse_line()`` on the line of ``claims``, which the parsers
        cleaning the line share, each in its turn: what an earlier parser
        claimed, no stage of this one claims any of, see
        ``_run_stages()``.

        :returns: The number of items counted
        :rtype: ``int``
        """
        return self._run_stages(claims, self.line_stages)

    def _run_stages(self, claims, stages):
        """Run ``stages``, the names of stage methods, in turn on the line
        of ``claims``. Each takes the line as read and returns the number
        of items it counted, and claims the span of each item it gives a
        value, see ``_claim()``, where no stage before it claimed any of
        the span: of two that would overlap, the earlier stage's stands.

        :returns: The number of items the stages counted
        :rtype: ``int``
        """
        was, self._claims = self._claims, claims
        line = claims.line
        count = 0
        try:
            for stage in stages:
                count += getattr(self, stage)(line)
            return count
        finally:
            self._claims = was

    def _look_up(self, line):
        """The stage that gives no values: the finders that give none,
        then ``_parse_known_boundaries()``.

        :returns: The number of items replaced
        :rtype: ``int``
        """
        return self._run_lookups(line) + self._parse_known_boundaries(line)

    def _run_lookups(self, line, stage=None):
        """Each finder that gives no values, of those that run in
        ``stage``, see ``Finder.stage``, resolves what it finds that the
        map holds, see ``Finder.resolve()``, in a line its tokens say it
        may find an item in, see ``Finder.may_hold()``. A finder of the
        lookups claims what it replaces before the next one runs, so of
        two that overlap the one of the lower ``priority`` stands, and the
        parser's boundary lookups, see ``_parse_known_boundaries()``, look
        only where none of them did. The finders of a stage of a parser's
        own claim at once, as the map's method they were made from found
        them, so that of two that overlap the one that starts first
        stands, see ``LineClaims.claim()``.

        :returns: The number of items replaced
        :rtype: ``int``
        """
        count = 0
        tokens = self._claims.tokens if self._claims else None
        found = []
        for finder in self._running.looking_up:
            if finder.stage != stage or \
                    tokens is not None and not finder.may_hold(tokens):
                continue
            found.extend(finder.resolve(line, self._claimed))
            # most find nothing on most lines
            if found and stage is None:
                count += self._claim_outside(line, found)
                found = []
        if found:
            count += self._claim_outside(line, found)
        return count

    def prepare_lookups(self):
        """Make the tables the parser's finders and boundary lookups use
        now, in the parent, so that the workers of pass two start with
        them. Each finder warms the tables it needs via ``Finder.prepare()``.
        """
        for finder in self._finders:
            finder.prepare()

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
        with self.mapping.run_pass.looking_up(), self.looking_up_only():
            # what lies inside a word of letters alone is no item
            held.update(word for word in pump_up
                        if not word.isalpha() and self._cuts(word))
        self.mapping.leave_whole({holder: held & items
                                  for holder, items in whole.items()})

    def _cuts(self, word):
        """Whether the parser replaces anything in ``word``, an item of
        another map, in a line or a name, where that map's parser is to
        replace it whole. The base parser asks this of what it only looks
        up: what a pattern takes there is an item of its own.
        """
        return self._run_stages(LineClaims(word),
                                ('_look_up', '_parse_known_name')) > 0

    def _parse_known_boundaries(self, line):  # pylint: disable=unused-argument
        """Replace, by lookup alone, canonical-pattern items the map knows
        where boundary rules require parser state (such as ``LineClaims``,
        ``in_skipped_file``, or ``self.regex_pattern``): no item is given a
        value here, and none is counted as a miss. Standalone non-canonical
        or tool-specific formats belong in ``sos.cleaner.finders``, not
        here.

        :param line:    The line as read
        :type line:     ``str``

        :returns: The number of items replaced
        :rtype: ``int``
        """
        return 0

    def _parse_known_name(self, name):
        """``_parse_known_boundaries()`` for a file or directory name, on
        which the parser's pattern has run. Parsers that look further in
        names override this.
        """
        return self._parse_known_boundaries(name)

    def _claimed(self, start, end):
        """Whether a claim on the line being cleaned holds any of
        ``start`` to ``end``, see ``_run_stages()``. Such text is no item
        of a later stage, whatever it equals: an earlier one found what
        stands there, and its value takes the place of the text. Outside
        ``_run_stages()``, as in pass one, nothing is claimed.
        """
        claims = self._claims
        if claims is None:
            return False
        if self.whole_words:
            return not claims.free_over(start, end, self._gives_way)
        return not claims.free(start, end)

    def _gives_way(self, other):
        """Whether a claim of ``other``, a parser that claimed before this
        one, gives way to a longer one of this parser's that holds it
        whole, see ``LineClaims.claim_over()``: for a parser that sets
        ``whole_words``, another's that does too, as the keyword 'cereal'
        gives way to the user name 'cereal_killer'.
        """
        return other is not self and other.whole_words

    def _claim(self, found, ordered=False):
        """Claim on the line being cleaned the value of each ``(start, end,
        value)`` of ``found``, where no claim holds any of its span; of two
        that overlap, the one that starts first, see ``LineClaims.claim()``.
        A stage whose items come in the order of where they start, as a
        pattern's matches do, gives them as they come, with ``ordered``,
        so that a long line's are never all held at once.

        :returns: The number of values claimed
        :rtype: ``int``
        """
        found = iter(found)
        first = next(found, None)
        if first is None:
            return 0
        found = itertools.chain((first,), found)
        if self.whole_words:
            return self._claims.claim_over(found, self, self._gives_way)
        return self._claims.claim(found, self, ordered)

    def _claim_outside(self, line, found, ordered=False):
        """``_claim()``, but for what lies inside a longer word the map
        leaves whole, see ``heed_whole_words()``."""
        claims = self._claims
        tokens = claims.tokens if claims and claims.line is line else None
        return self._claim(
            self.mapping.outside_whole_words(line, found, tokens), ordered)

    def _claim_known(self, line, item, reg):
        """Claim the value of ``item``, a key of the map, where ``reg``
        matches in ``line``, and return the number of places. An item the
        map takes for one of its values is left as written, and so is one
        with no value, in every case.
        """
        if self.mapping.taken_as_fake(item):
            return 0
        value = self.mapping.get_known(item)
        if value.lower() == item:
            return 0
        return self._claim_outside(
            line, ((match.start(), match.end(), value)
                   for match in reg.finditer(line)), ordered=True)

    def _known_items(self, line):
        """The stage that replaces the items the map holds where their
        compiled regexes find them, for a parser that compiles them, see
        ``_replace_known()``.

        :param line:    The line as read
        :type line:     ``str``

        :returns:   The number of items replaced
        :rtype:     ``int``
        """
        if not self.compile_regexes:
            return 0
        return self._replace_known(
            line, self.mapping.get_matched_items(line, self._claims.tokens))

    def _replace_known(self, line, matched):
        """Replace the known items ``matched`` found in ``line`` with
        their values, each where it stands. Two items that overlap, as
        'zero-cool' and 'cool-zero' do in 'zero-cool-zero', are settled
        the same way on every run rather than by the order the items
        happen to come in.

        :param line:    The line or name
        :type line:     ``str``

        :param matched: ``(item, regex)`` pairs from ``get_matched_items()``
        :type matched:  ``list``

        :returns:   The number of items replaced
        :rtype:     ``int``
        """
        if not matched:
            return 0
        if len(matched) == 1:
            return self._claim_known(line, *matched[0])
        # the longest item has first claim on the text; items of one
        # length go by name, so the result never depends on their order.
        # They are settled among themselves as claims are, see
        # LineClaims.claim(), before any is claimed on the line
        settled = LineClaims(line)
        for item, reg in sorted(matched, key=lambda m: (-len(m[0]), m[0])):
            if self.mapping.taken_as_fake(item):
                continue
            value = self.mapping.get_known(item)
            if value.lower() == item:
                # no value: leave every case of it as written
                continue
            settled.claim(((match.start(), match.end(), value)
                           for match in reg.finditer(line)
                           if not self._claimed(*match.span())),
                          None, ordered=True)
        return self._claim_outside(line, settled.spans(), ordered=True)

    def _parse_line(self, line):
        """The stage that finds _new_ items to obfuscate: each finder that
        gives values in turn, then the pattern, each where no finder before
        it found an item.

        :param line: The line as read
        :type line: ``str``

        :returns: The number of items counted
        :rtype: ``int``
        """
        count = self._run_finders(line)
        if self._may_match(line):
            count += self._replace_pattern(line)
        return count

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
        """Pass two's run of the finders that give values: each gives what
        it finds its value, where no finder before it found an item.

        :returns: The number of items counted
        :rtype: ``int``
        """
        count = 0
        for finder in self._running.giving:
            found = []
            seen = 0
            for start, end, item, *how in finder.find(line):
                if self._claimed(start, end):
                    continue
                seen += 1
                value = self._ask(self.mapping.get, item, item)
                if value != item:
                    found.append((start, end, finder.write(
                        value, line[start:end], *how)))
            applied = self._claim(found)
            count += seen if finder.counts_all else applied
        return count

    def _replace_pattern(self, line):
        """Pass two's run of the parser's pattern, on a line that may hold
        a match of it. Parsers that read their pattern's matches otherwise
        override this and ``_scan_pattern()`` together.

        :returns: The number of matches
        :rtype: ``int``
        """
        return self._replace_matches(line, self.mapping.get)

    def _scan_pattern(self, line):
        """Pass one's run of the parser's pattern: the ``(item, column)``
        of each match the map would allocate, in the order of the columns.

        :rtype: iterable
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

        :returns: The number of items counted
        :rtype: ``int``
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

        :returns: The number of matches
        :rtype: ``int``
        """
        count = 0

        def found():
            nonlocal count
            for match in self._matches(line):
                item = match.group(1).strip()
                if not item:
                    count += 1
                    continue
                start = line.index(item, match.start(1))
                end = start + len(item)
                if self._claimed(start, end):
                    continue
                count += 1
                new_item = self._ask(lookup, item, item)
                if new_item != item:
                    yield start, end, new_item

        self._claim_outside(line, found(), ordered=True)
        return count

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
        return list(self.scan_items(line))

    def scan_items(self, line):
        """The items of ``scan_line()`` one after another, as pass one
        reads them, so that a long line's are never all held at once: the
        pattern's, and each finder's, in the order of their columns, the
        pattern's first of those in one column, then each finder's in
        turn.

        :rtype: iterable
        """
        found = self._scan_pattern(line)
        scanning = self._running.giving
        if not scanning:
            return found
        more = []
        candidate = self.mapping.candidate
        for finder in scanning:
            for start, _, item, *_ in finder.find(line):
                item = self._ask(candidate, item, None)
                if item is not None:
                    more.append((item, start))
        if not more:
            return found
        # stable: of those in one column, each finder's in turn
        more.sort(key=_COLUMN)
        return heapq.merge(found, more, key=_COLUMN)

    def scan_noted(self, line):  # pylint: disable=unused-argument
        """The ``(item, column, before)`` of each item in ``line``, a line
        or a name, that is an item only if ``before``, the text written
        right before it, is a name another map replaces, as an address is
        after a host's name and a dot, for ``ScanResult.note()``: the
        round decides, see ``Rounds.allocate_noted()``. Parsers whose
        items may be so override this.

        :rtype: iterable
        """
        return ()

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
            return
        for match in self._matches(line):
            item = self._ask(candidate, match.group(1).strip(), None)
            if item is not None:
                yield item, match.start(1)

    def parse_string_for_keys(self, string_data):
        """Parse a given string for instances of any obfuscated items, without
        applying the normal regex comparisons first. This is mainly used to
        obfuscate filenames that have, for example, hostnames in them.

        Each of ``name_stages`` reads the name, see ``_run_stages()``. The
        parser's pattern runs on it first, as on file content, so an item
        written there in another form than its key, an address without
        the prefix it is known with or a MAC in upper case or with dashes,
        is found, and the finders that give no values look up what they
        find. Then each known key present in it is replaced, see
        ``_known_in_name()``.

        :param string_data: The line to be parsed
        :type string_data: ``str``

        :returns: The obfuscated line
        :rtype: ``str``
        """
        claims = LineClaims(string_data)
        self.claim_name(claims)
        return claims.text()

    def claim_name(self, claims):
        """``parse_string_for_keys()`` on the name of ``claims``, which the
        parsers cleaning the name share, see ``claim_line()``."""
        with self._naming():
            # items the static pattern matches in content, such as FQDNs,
            # never get a compiled regex, so give the static pattern its
            # chance first exactly as _parse_line() does for file content
            self._run_stages(claims, self.name_stages)

    def _known_in_name(self, name):
        """The stage of a name that replaces each known key it holds as a
        whole token, so that a key is never replaced inside a longer key
        that contains it, or, for a parser without compiled regexes, the
        known items where they stand, see ``_parse_known_name()``.

        :returns: The number of items replaced
        :rtype: ``int``
        """
        if not self.compile_regexes:
            return self._parse_known_name(name)
        return self._replace_known(name, self.mapping.get_matched_items(name))

    def get_map_contents(self):
        """Get this parser's section of the mapping file

        :returns: The map's version and every match with its obfuscated
                  counterpart
        :rtype: ``dict``
        """
        return self.mapping.export_section()


@functools.lru_cache(maxsize=None)
def parser_classes():
    """Every parser of this package, in the order they clean a line in, by
    ``priority``.

    :rtype: ``tuple``
    """
    found = []
    for module in ImporterHelper(sys.modules[__name__]).get_modules():
        found.extend(import_module(f"{__name__}.{module}", SoSCleanerParser))
    for cls in found:
        # --disable-parsers names a parser by what is between 'SoS' and
        # 'Parser'
        if not isinstance(cls.priority, int) or \
                not re.fullmatch(r'SoS\w+Parser', cls.__name__):
            raise TypeError(f"{cls.__name__}: a parser needs a priority "
                            "and a name of the form SoS<Name>Parser")
    return tuple(sorted(found, key=lambda cls: cls.priority))
