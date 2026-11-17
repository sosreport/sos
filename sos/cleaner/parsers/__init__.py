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
        count = 0
        for item, reg in self.mapping.get_matched_items(line, tokens):
            if self.mapping.use_token_lookup or reg.search(line):
                value = self.mapping.get_known(item)
                if value.lower() == item:
                    # no value: leave every case of it as written
                    continue
                line, _count = reg.subn(value, line)
                count += _count
                # break the cycle if no further search can apply;
                # token-lookup parsers don't maintain compiled_search so
                # we rely on get_matched_items() exhausting its results
                if not self.mapping.use_token_lookup and \
                        not self.mapping.compiled_search.search(line):
                    break
        return line, count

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

    def _replace_matches(self, line, lookup):
        """Replace each match of the parser's pattern in ``line``, longest
        first, with what ``lookup`` gives for it.

        :param line:    The line or name
        :type line:     ``str``

        :param lookup:  The map's ``get()``, or its counterpart for names
        :type lookup:   ``callable``

        :returns: The obfuscated line, and the number of matches
        :rtype: ``tuple``, ``(str, int))``
        """
        count = 0
        matches = [m[0] for m in self.regex_pattern.findall(line)]
        if matches:
            matches.sort(reverse=True, key=len)
            count += len(matches)
            for match in matches:
                match = match.strip()
                if self.mapping.value_known(match):
                    continue
                new_match = lookup(match)
                if new_match != match:
                    line = line.replace(match, new_match)
        return line, count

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
        for match in self.regex_pattern.finditer(line):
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
            for item, reg in self.mapping.get_matched_items(string_data):
                if self.mapping.use_token_lookup or reg.search(string_data):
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
