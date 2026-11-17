# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

# pylint: disable=no-member

import re

from sos.cleaner.mappings import SoSMap


def _as_written(text):
    """A lookup that answers every match with the match itself"""
    return text


class SoSCleanerParser():
    """Parsers are used to build objects that will take a line as input,
    parse it for a particular pattern (E.G. IP addresses) and then make any
    necessary substitutions by referencing the SoSMap() associated with the
    parser.

    Ideally a new parser subclass will only need to set the class level attrs
    in order to be fully functional.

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
    """

    name = 'Undefined Parser'
    regex_pattern = re.compile(r'(?!)')  # match nothing
    parser_skip_files = []  # list of skip files relevant to a parser
    skip_cleaning_files = []   # list of global skip files from cmdline args
    map_file_key = 'unset'
    map_class = SoSMap
    compile_regexes = True

    def __init__(self, config, skip_cleaning_files=[],
                 strict_tokenisation=False):
        self.mapping = self.map_class(self.regex_pattern, strict_tokenisation,
                                      config=config.get(self.map_file_key))
        self.skip_cleaning_files = skip_cleaning_files
        self._generate_skip_regexes()

    def _generate_skip_regexes(self):
        """Generate the regexes for the parser's configured parser_skip_files
        or global skip_cleaning_files, so that we don't regenerate them on
        every file being examined for if the parser should skip a given file.
        """
        self.skip_patterns = []
        for p in self.parser_skip_files + self.skip_cleaning_files:
            self.skip_patterns.append(re.compile(p))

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
        count = 0
        if self.compile_regexes:
            line, _rcount = self._parse_line_with_compiled_regexes(line,
                                                                   tokens)
            count += _rcount
        line, _count = self._parse_line(line)
        count += _count
        return line, count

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
            if reg.search(line):
                value = self.mapping.get_known(item)
                if value.lower() == item:
                    # no value: leave every case of it as written
                    continue
                line, _count = reg.subn(value, line)
                count += _count
                # break the cycle if no further search can apply
                if not self.mapping.compiled_search.search(line):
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
            item, reg = matched[0]
            value = self.mapping.get_known(item)
            if value.lower() == item:
                # no value: leave every case of it as written
                return line, 0
            return reg.subn(lambda _: value, line)
        # the longest item has first claim on the text; items of one
        # length go by name, so the result never depends on their order
        spans = []
        for item, reg in sorted(matched, key=lambda m: (-len(m[0]), m[0])):
            value = self.mapping.get_known(item)
            if value.lower() == item:
                continue
            for match in reg.finditer(line):
                start, end = match.span()
                if all(end <= taken[0] or start >= taken[1]
                       for taken in spans):
                    spans.append((start, end, value))
        if not spans:
            return line, 0
        pieces = []
        done = 0
        for start, end, value in sorted(spans):
            pieces.append(line[done:start])
            pieces.append(value)
            done = end
        pieces.append(line[done:])
        return ''.join(pieces), len(spans)

    def _parse_line(self, line):
        """Check the provided line against the parser regex patterns to try
        and discover _new_ items to obfuscate

        :param line: The line to parse for possible matches for obfuscation
        :type line: ``str``

        :returns: The obfsucated line, and the number of changes made
        :rtype: ``tuple``, ``(str, int))``
        """
        return self._replace_matches(line, self.mapping.get)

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
        pieces = []
        done = 0
        for match in self._matches(line):
            count += 1
            item = match.group(1).strip()
            if not item or self.mapping.value_known(item):
                continue
            new_item = lookup(item)
            if new_item == item:
                continue
            start = line.index(item, match.start(1))
            pieces.append(line[done:start])
            pieces.append(new_item)
            done = start + len(item)
        if not pieces:
            return line, count
        pieces.append(line[done:])
        return ''.join(pieces), count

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
        for match in self.regex_pattern.finditer(line):
            yield match
            end = range_end.match(line, match.end(1))
            while end:
                yield end
                end = range_end.match(line, end.end(1))

    def scan_line(self, line):
        """The items in ``line`` that ``_parse_line()`` would hand to the
        map and the map would allocate, found without allocating or
        changing anything.

        :param line:    The line as read
        :type line:     ``str``

        :returns:   ``(item, column)`` for each, the item as the map would
                    store it
        :rtype:     ``list``
        """
        return self._scan_matches(line, self.mapping.candidate)

    def matches_as_written(self, line):
        """Every match of the pattern in ``line``, as written, that is not
        one of the map's own values: what ``scan_line()`` would ask the
        map about, for a reader that cannot ask it yet.

        :rtype:     ``list`` of ``str``
        """
        return [item for item, _ in self._scan_matches(line, _as_written)]

    def scan_name(self, name):
        """``scan_line()`` for a file or directory name, finding what
        ``parse_string_for_keys()`` would hand to the map.

        :param name:    The name, or path
        :type name:     ``str``

        :returns:   ``(item, column)`` for each
        :rtype:     ``list``
        """
        return self.scan_line(name)

    def _scan_matches(self, line, candidate):
        """The ``(item, column)`` of each match ``candidate`` accepts.

        :param candidate:   The map's ``candidate()``, or its counterpart for
                            names
        :type candidate:    ``callable``
        """
        quick = getattr(self, '_quick_check', None)
        if quick is not None and not quick.search(line):
            return []
        found = []
        for match in self._matches(line):
            text = match.group(1).strip()
            if self.mapping.value_known(text):
                continue
            item = candidate(text)
            if item is not None:
                found.append((item, match.start(1)))
        return found

    def parse_string_for_keys(self, string_data):
        """Parse a given string for instances of any obfuscated items, without
        applying the normal regex comparisons first. This is mainly used to
        obfuscate filenames that have, for example, hostnames in them.

        Rather than try to regex match the string_data, just use the builtin
        checks for substrings matching known obfuscated keys, and then
        substitute each present key as a whole token so that a key is never
        replaced inside a longer key that contains it

        :param string_data: The line to be parsed
        :type string_data: ``str``

        :returns: The obfuscated line
        :rtype: ``str``
        """
        if self.compile_regexes:
            # items the static pattern matches in content, such as FQDNs,
            # never get a compiled regex, so give the static pattern its
            # chance first exactly as _parse_line() does for file content
            string_data = self._parse_name(string_data)[0]
            matched = self.mapping.get_matched_items(string_data)
            if self.mapping.use_token_lookup:
                return self._replace_known(string_data, matched)[0]
            for item, reg in matched:
                if reg.search(string_data):
                    value = self.mapping.get_known(item)
                    if value.lower() != item:
                        string_data = reg.sub(value, string_data)
        else:
            for k, ob in sorted(self.mapping.dataset.items(), reverse=True,
                                key=lambda x: len(x[0])):
                if k in self.mapping.skip_keys or k not in string_data:
                    continue
                string_data = self.mapping.get_string_key_regex(k).sub(
                    ob, string_data)
        return string_data

    def get_map_contents(self):
        """Get this parser's section of the mapping file

        :returns: The map's version and every match with its obfuscated
                  counterpart
        :rtype: ``dict``
        """
        return self.mapping.export_section()
