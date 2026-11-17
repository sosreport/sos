# Copyright 2023 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import codecs
import os

from sos.cleaner.preppers import SoSPrepper

# UTF-32's little-endian mark starts with UTF-16's, so it comes first
_MARKS = ((codecs.BOM_UTF32_LE, 'utf-32'), (codecs.BOM_UTF32_BE, 'utf-32'),
          (codecs.BOM_UTF16_LE, 'utf-16'), (codecs.BOM_UTF16_BE, 'utf-16'))


def read_keyword_file(path):
    """The keywords in the file at ``path``, one a line, each without the
    space around it. The file is UTF-8, with or without a byte order mark,
    or UTF-16 or UTF-32 with one.

    :raises:    ``OSError`` if it cannot be read, ``UnicodeDecodeError``
                if it is none of those
    """
    with open(path, 'rb') as kwf:
        content = kwf.read()
    encoding = next((enc for mark, enc in _MARKS if content.startswith(mark)),
                    'utf-8-sig')
    text = content.decode(encoding)
    if encoding == 'utf-8-sig' and b'\x00' in content:
        # UTF-16 or UTF-32 with no mark: as UTF-8, every keyword would hold
        # a NUL and none would be found
        nul = content.index(b'\x00')
        raise UnicodeDecodeError('utf-8', content, nul, nul + 1, 'NUL')
    return [kw for kw in map(str.strip, text.splitlines()) if kw]


class KeywordPrepper(SoSPrepper):
    """
    Prepper to handle keywords passed to cleaner via either the `--keywords`
    or `--keyword-file` options.
    """

    name = 'keyword'

    # pylint: disable=unused-argument
    def _get_items_for_keyword(self, archive):
        items = list(self.opts.keywords)
        if self.opts.keyword_file and os.path.exists(self.opts.keyword_file):
            items.extend(read_keyword_file(self.opts.keyword_file))
        self.regex_items['keyword'].update(items)
        return items

# vim: set et ts=4 sw=4 :
