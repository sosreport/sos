# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""The values the stages of a parser give the items of a line, each claimed
for the span of the line as read that it takes the place of, so that every
stage reads the line as read and the line is written once.
"""

import array
import bisect

# the most pieces text() joins at once, so that a long line's pieces are
# never all in one list
_BATCH = 4096
# the most claims put in their places one by one, rather than merged with
# a copy of the run
_FEW = 16


class _Run():
    """Claims in the order of where they start, none overlapping: where
    each starts and ends and where its open tail starts, or its end, in
    arrays of integers, its value, and its owner, by index."""

    __slots__ = ('starts', 'ends', 'opens', 'values', 'owners')

    def __init__(self, code):
        self.starts = array.array(code)
        self.ends = array.array(code)
        self.opens = array.array(code)
        self.values = []
        self.owners = array.array('H')

    def __len__(self):
        return len(self.starts)

    def append(self, start, end, opening, value, owner):
        self.starts.append(start)
        self.ends.append(end)
        self.opens.append(opening)
        self.values.append(value)
        self.owners.append(owner)

    def insert(self, i, start, end, opening, value, owner):
        self.starts.insert(i, start)
        self.ends.insert(i, end)
        self.opens.insert(i, opening)
        self.values.insert(i, value)
        self.owners.insert(i, owner)

    def extend(self, other, first=0, last=None):
        """Add the claims of ``other`` from ``first`` to ``last``."""
        self.starts.extend(other.starts[first:last])
        self.ends.extend(other.ends[first:last])
        self.opens.extend(other.opens[first:last])
        self.values.extend(other.values[first:last])
        self.owners.extend(other.owners[first:last])

    def without(self, removed):
        """A run of these claims but those at the sorted indexes
        ``removed``."""
        kept = _Run(self.starts.typecode)
        done = 0
        for i in removed:
            kept.extend(self, done, i)
            done = i + 1
        kept.extend(self, done)
        return kept

    def merged(self, other):
        """A run of these claims and those of ``other``, which overlap
        none of them."""
        if not other.starts:
            return self
        if not self.starts or other.starts[0] >= self.ends[-1]:
            self.extend(other)
            return self
        made = _Run(self.starts.typecode)
        done = 0
        for k, begin in enumerate(other.starts):
            i = bisect.bisect_left(self.starts, begin, done)
            made.extend(self, done, i)
            made.extend(other, k, k + 1)
            done = i
        made.extend(self, done)
        return made


class LineClaims():
    """The claims on one line: for each, the span of the line as read that
    its value takes the place of, and the parser that claimed it. Claims
    never overlap. A stage claims what it finds at once, see ``claim()``,
    and stages claim in the order of their precedence, so of two that
    would overlap, the earlier one's stands, but where a later one holds
    it whole and its owner gives way, see ``claim_over()``. A claim may
    end in an open tail, where its value is the text as written but for
    case, as a host name's value ends in the domain the map keeps: a later
    stage may claim inside that, as it would in the text, and from there
    past its end, as the user name 'cereal_killer' in the host name
    'example.com.cereal' does. The claims are
    kept compactly, their places in arrays of integers, as a line of tens
    of megabytes may hold millions.

    :param line:    The line as read
    :type line:     ``str``

    :param tokens:  The tokens of the line, shared by the parsers cleaning
                    it, or None for each map to split the line itself
    :type tokens:   ``LineTokens``
    """

    __slots__ = ('line', 'tokens', '_run', '_owners')

    def __init__(self, line, tokens=None):
        self.line = line
        self.tokens = tokens
        # made with the first claim: most lines have none
        self._run = None
        self._owners = []

    def _holder(self, start, end):
        """The index of the claim that holds any of ``start`` to ``end``,
        or -1: the last claim that starts before end alone may reach past
        start, as the claims before it end where it starts or sooner."""
        run = self._run
        if run is None:
            return -1
        i = bisect.bisect_left(run.starts, end) - 1
        return i if i >= 0 and run.ends[i] > start else -1

    def free(self, start, end):
        """Whether no claim holds any of ``start`` to ``end``, but in an
        open tail that holds its start: the claim before it then ends in
        it or past it, as the claims before that end where it starts or
        sooner."""
        run = self._run
        if run is None:
            return True
        # as _holder(), which a stage asks of every item it finds
        i = bisect.bisect_left(run.starts, end) - 1
        return i < 0 or run.ends[i] <= start or run.opens[i] <= start

    def _claim(self, i):
        """The claim at index ``i``, ``(start, end, value, owner,
        opening)``."""
        run = self._run
        return (run.starts[i], run.ends[i], run.values[i],
                self._owners[run.owners[i]], run.opens[i])

    def _owner(self, owner):
        """The index of ``owner`` among the owners of claims."""
        try:
            return self._owners.index(owner)
        except ValueError:
            self._owners.append(owner)
            return len(self._owners) - 1

    def _new_run(self):
        return _Run('i' if len(self.line) < 2 ** 31 else 'q')

    def _replaced(self, start, end, over):
        """The indexes of the claims that a claim of ``start`` to ``end``
        would take the place of, see ``claim_over()``, or None where it may
        not take the place of every claim it overlaps. A piece of a claim
        that is all open tail, the text as written, as the '.nikon' that a
        keyword 'lord' leaves of the tail of 'example.com.lord.nikon', is
        taken whoever claimed it."""
        held = []
        run = self._run
        if run is None:
            return held
        i = bisect.bisect_left(run.starts, end) - 1
        while i >= 0 and run.ends[i] > start:
            begin, stop = run.starts[i], run.ends[i]
            if run.opens[i] <= start:
                # an open tail that holds the start, which claim() cuts
                break
            if run.opens[i] <= begin:
                if stop > end:
                    return None
            elif begin < start or stop > end or run.opens[i] < stop or \
                    stop - begin >= end - start or \
                    not over(self._owners[run.owners[i]]):
                return None
            held.append(i)
            i -= 1
        return held

    def free_over(self, start, end, over):
        """Whether ``claim_over()`` would claim ``start`` to ``end``: where
        it is free, see ``free()``, or holds whole each claim it overlaps
        but one whose open tail holds its start, each shorter, with no open
        tail, of an owner that ``over()`` gives way, or all open tail."""
        return self.free(start, end) or \
            self._replaced(start, end, over) is not None

    def claim_over(self, found, owner, over):
        """``claim()``, but each of ``found`` that holds whole the claims
        it overlaps, see ``free_over()``, takes their place, as the user
        name 'cereal_killer' does that of an earlier parser's keyword
        'cereal', see ``SoSCleanerParser.whole_words``.

        :returns: The number claimed, less the number of claims replaced,
                  so that the counts of a line add up to its claims: a
                  piece that is all open tail, left of a claim cut in its
                  tail, is no claim of its own
        :rtype: ``int``
        """
        taken = []
        replaced = set()
        done = 0
        for entry in sorted(found):
            if entry[0] < done:
                continue
            if not self.free(entry[0], entry[1]):
                held = self._replaced(entry[0], entry[1], over)
                if held is None:
                    continue
                replaced.update(held)
            taken.append(entry)
            done = entry[1]
        counted = 0
        if replaced:
            run = self._run
            counted = sum(1 for i in replaced if run.opens[i] > run.starts[i])
            self._run = run.without(sorted(replaced))
        return self.claim(taken, owner) - counted

    def claim(self, found, owner, ordered=False):
        """Claim, for ``owner``, each ``(start, end, value)`` of ``found``
        that no claim holds any of, see ``free()``, each with where its
        open tail starts after the value, if it has one. One that starts
        in an open tail cuts the claim there, see ``_opened()``. Of two in
        ``found`` that overlap, the one that starts first is claimed, and
        of two that start in one place, the shorter.

        :param ordered: Whether ``found`` comes in the order of where each
                        starts, no two in one place, as a pattern's matches
                        do: it is then read as it comes, never held whole.
                        One out of that order is claimed after the rest
        :type ordered:  ``bool``

        :returns: The number claimed
        :rtype: ``int``
        """
        if not ordered:
            found = sorted(found)
        late = []
        taken = []
        inside = {}
        done = last = 0
        run = self._run
        for start, end, value, *opening in found:
            if start < last:
                late.append((start, end, value, *opening))
                continue
            last = start
            if start < done:
                continue
            holder = self._holder(start, end)
            opening = opening[0] if opening else end
            if holder < 0:
                taken.append((start, end, opening, value))
            elif run.opens[holder] <= start:
                inside.setdefault(holder, []).append(
                    (start, end, value, owner, opening))
            else:
                continue
            done = end
        count = len(taken) + sum(len(held) for held in inside.values())
        if inside:
            cut = self._new_run()
            for i in sorted(inside):
                for piece in _opened(self._claim(i), inside[i]):
                    cut.append(piece[0], piece[1], piece[4], piece[2],
                               self._owner(piece[3]))
            self._run = run.without(sorted(inside)).merged(cut)
        if taken:
            self._take(taken, self._owner(owner))
        if late:
            count += self.claim(late, owner)
        return count

    def _take(self, taken, owner):
        """Add the claims ``taken``, ``(start, end, opening, value)`` in
        the order of where they start, which hold none of the line's, for
        the owner of index ``owner``."""
        run = self._run
        if run is None:
            run = self._run = self._new_run()
        if not run.starts or taken[0][0] >= run.ends[-1]:
            for start, end, opening, value in taken:
                run.append(start, end, opening, value, owner)
        elif len(taken) <= _FEW:
            i = 0
            for start, end, opening, value in taken:
                i = bisect.bisect_left(run.starts, start, i)
                run.insert(i, start, end, opening, value, owner)
                i += 1
        else:
            the_crowd = self._new_run()
            for start, end, opening, value in taken:
                the_crowd.append(start, end, opening, value, owner)
            self._run = run.merged(the_crowd)

    def ending_at(self, pos):
        """The claim that ends at ``pos``, ``(start, end, value, owner,
        opening)``, or None."""
        run = self._run
        if run is None:
            return None
        i = bisect.bisect_left(run.starts, pos) - 1
        if i >= 0 and run.ends[i] == pos:
            return self._claim(i)
        return None

    def reaching(self, pos):
        """The claim that ends at ``pos``, or that holds the character at
        ``pos`` in its open tail, as a host's name holds the dot after its
        domain, ``(start, end, value, owner, opening)``, or None."""
        found = self.ending_at(pos)
        if found is None:
            i = self._holder(pos, pos + 1)
            if i >= 0 and self._run.opens[i] <= pos:
                found = self._claim(i)
        return found

    def spans(self):
        """The ``(start, end, value)`` of each claim, in the order of where
        they start."""
        run = self._run
        if run is None:
            return iter(())
        return zip(run.starts, run.ends, run.values)

    def text(self):
        """The line with the value of each claim written in its span."""
        run = self._run
        if run is None or not run.starts:
            return self.line
        line = self.line
        written = []
        pieces = []
        done = 0
        for start, end, value in zip(run.starts, run.ends, run.values):
            pieces.append(line[done:start])
            pieces.append(value)
            done = end
            if len(pieces) >= _BATCH:
                written.append(''.join(pieces))
                pieces = []
        pieces.append(line[done:])
        if not written:
            return ''.join(pieces)
        written.append(''.join(pieces))
        return ''.join(written)


def _opened(held, inside):
    """``held``, a claim, cut around ``inside``, the claims made in its
    open tail, in order, the last of which may end past it, each piece of
    it with the part of its value that stands there: in the tail, the
    value and the text are of one length.
    """
    start, end, value, owner, opening = held
    pieces = []
    for begin, stop, *_ in inside:
        # the value before begin, as the text before it in the tail
        cut = len(value) - (end - begin)
        if begin > start:
            pieces.append((start, begin, value[:cut], owner,
                           min(opening, begin)))
        pieces.append(None)
        value = value[len(value) - (end - stop):]
        start = opening = stop
    if start < end:
        pieces.append((start, end, value, owner, opening))
    made = iter(inside)
    return [piece if piece is not None else next(made) for piece in pieces]

# vim: set et ts=4 sw=4 :
