# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""The text auditd writes as hex in the fields of a record. A value with a
space, a quote or a byte it would not print is written as upper-case hex,
and one without is written in quotes, so a run of hex digits in one of
these fields is text: a command line with NULs between its arguments, a
path, an account, a line typed at a terminal."""

import re

AUDIT_LOG = re.compile(r'var/log/audit/audit\.log(\.[0-9]+)?')

_FIELDS = (r"(?<![\w-])(?:proctitle|cmd|acct|exe|comm|cwd|name|path|data|"
           r"key|old|new){}=((?:[0-9A-F]{{2}})+)(?=[\s'\x1d]|\Z)")
_FIELD = re.compile(_FIELDS.format(''))
# an EXECVE record's arguments, which in a SYSCALL record are numbers
_ARGUMENT = re.compile(_FIELDS.format(r'|a[0-9]+(?:\[[0-9]+\])?'))
# a character text auditd writes as hex may hold and would not print, as
# the NULs between a command's arguments or the '\r' a TTY record's typed
# line ends in: the text is split at each, and they stay as they are
_CONTROL = re.compile(r'([\x00-\x08\x0a-\x1f\x7f-\x9f])')


def is_audit_log(rel_name):
    """Whether ``rel_name``, a path in an archive, is an audit log"""
    return AUDIT_LOG.fullmatch(rel_name) is not None


def _hex_texts(line):
    """``(start, end, pieces)`` for each field of the audit record ``line``
    written as hex that stands for text: the span of the hex digits, and
    the text split at the characters it would not print, which are every
    other piece. A value that is not text, as keystrokes that are no
    UTF-8, is left out.
    """
    if '=' not in line:
        return
    field = _ARGUMENT if 'type=EXECVE' in line else _FIELD
    for match in field.finditer(line):
        try:
            da_vinci = bytes.fromhex(match.group(1)).decode('utf-8')
        except UnicodeDecodeError:
            continue
        pieces = _CONTROL.split(da_vinci)
        if all(piece.replace('\t', ' ').isprintable()
               for piece in pieces[::2]):
            yield match.start(1), match.end(1), pieces


def hex_fields(line):
    """Each field of the audit record ``line`` written as hex that stands
    for text: ``(start, end, parts)`` with the span of the hex digits and
    the text split at its NULs and the other characters it would not
    print, see ``_hex_texts()``.

    :rtype: generator
    """
    for start, end, pieces in _hex_texts(line):
        yield start, end, pieces[::2]


def rewrite_hex_fields(line, clean):
    """``line`` with the text of each hex field passed through ``clean``,
    a part at a time, and written back as auditd wrote it.

    :param clean:   Takes a part and returns it cleaned and the number of
                    items in it
    :returns:       The line and the number of items
    :rtype:         ``tuple``
    """
    pieces = []
    last = count = 0
    for start, end, texts in _hex_texts(line):
        cleaned = []
        for number, part in enumerate(texts):
            if number % 2 == 0:
                part, found = clean(part)
                count += found
            cleaned.append(part)
        pieces += [line[last:start],
                   ''.join(cleaned).encode('utf-8').hex().upper()]
        last = end
    if not pieces:
        return line, 0
    return ''.join(pieces) + line[last:], count

# vim: set et ts=4 sw=4 :
