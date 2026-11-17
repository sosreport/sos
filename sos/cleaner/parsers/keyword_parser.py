# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.


from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings.keyword_map import SoSKeywordMap


class SoSKeywordParser(SoSCleanerParser):
    """Handles parsing for user provided keywords
    """

    name = 'Keyword Parser'
    map_file_key = 'keyword_map'

    def __init__(self, config, workdir, skip_cleaning_files=[],
                 strict_tokenisation=False, no_update=False):
        self.mapping = SoSKeywordMap(
            workdir, strict_tokenisation=strict_tokenisation,
            no_update=no_update, config=config.get(self.map_file_key))
        super().__init__(skip_cleaning_files, strict_tokenisation)

    def _parse_line(self, line):
        return line, 0
