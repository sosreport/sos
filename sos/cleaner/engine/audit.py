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
path, an account, a line typed at a terminal. Such records are in auditd's
log, and in the kernel's and the journal's when auditd does not take them.
"""

import re

AUDIT_LOG = re.compile(r'var/log/audit/audit\.log(\.[0-9]+)?')

# the fields auditd and libvirt write so, as ausearch -i decodes them
_NAMES = ('proctitle', 'cmd', 'acct', 'exe', 'comm', 'ocomm', 'cwd', 'name',
          'path', 'dir', 'file', 'root_dir', 'watch', 'device', 'cgroup',
          'data', 'key', 'grp', 'new_group', 'sw', 'vm', 'old', 'new',
          'old-rng', 'new-rng', 'old-disk', 'new-disk', 'old-net', 'new-net',
          'old-fs', 'new-fs', 'old-chardev', 'new-chardev')
_FIELDS = (rf"(?<![\w-])(?:{'|'.join(_NAMES)}{{}})"
           r"=((?:[0-9A-F]{{2}})+)(?=[\s'\x1d]|\Z)")
_FIELD = re.compile(_FIELDS.format(''))
# an EXECVE record's arguments, which in a SYSCALL record are numbers
_ARGUMENT = re.compile(_FIELDS.format(r'|a[0-9]+(?:\[[0-9]+\])?'))
# a character text auditd writes as hex may hold and would not print, as
# the NULs between a command's arguments or the '\r' a TTY record's typed
# line ends in: the text is split at each, and they stay as they are. So
# is one outside ASCII, as a no-break space pasted with a command, see
# _unprinted_split()
_CONTROL = re.compile(r'([\x00-\x08\x0a-\x1f\x7f])')


def is_audit_log(rel_name):
    """Whether ``rel_name``, a path in an archive, is an audit log"""
    return AUDIT_LOG.fullmatch(rel_name) is not None


def is_audit_record(line):
    """Whether ``line``, in a file that is no audit log, may be an audit
    record: the kernel writes those auditd does not take to its log, as
    'audit: type=1327 audit(1700000000.123:456): proctitle=...' in
    var/log/messages, and the journal holds them as 'audit[812]: ...'.
    """
    return 'audit' in line


def _unprinted_split(text):
    """``text`` split at each character it would not print but a tab, as
    _CONTROL.split() splits ASCII: the texts and those characters by turns.
    """
    if text.replace('\t', ' ').isprintable():
        return [text]
    if text.isascii():
        return _CONTROL.split(text)
    pieces = []
    last = 0
    for at, char in enumerate(text):
        if char != '\t' and not char.isprintable():
            pieces += [text[last:at], char]
            last = at + 1
    return pieces + [text[last:]]


def _hex_texts(line):
    """``(start, end, pieces)`` for each field of the audit record ``line``
    written as hex that stands for text: the span of the hex digits, and
    the text split at the characters it would not print, which are every
    other piece. A byte that is no UTF-8, as a keystroke, a Latin-1
    character or the start of a character the kernel cut a proctitle in,
    is one of those, and is written back as it was.
    """
    if '=' not in line:
        return
    # an EXECVE record as auditd, the kernel and the journal write it
    field = _ARGUMENT if 'EXECVE' in line or 'type=1309' in line \
        else _FIELD
    for match in field.finditer(line):
        da_vinci = bytes.fromhex(match.group(1)).decode(
            'utf-8', 'surrogateescape')
        yield match.start(1), match.end(1), _unprinted_split(da_vinci)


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
        pieces += [line[last:start], ''.join(cleaned).encode(
            'utf-8', 'surrogateescape').hex().upper()]
        last = end
    if not pieces:
        return line, 0
    return ''.join(pieces) + line[last:], count

# vim: set et ts=4 sw=4 :
