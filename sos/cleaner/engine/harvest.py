# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""What the cleaner reads of every node of a sos collect archive before it
cleans any of them. A host's short name is replaced only once the map
knows the name in full, and a bare 'gibson' in the first node would stay
as written if 'gibson.example.com' were first seen in a later one. So
each node's tarball is read once, start to end, before prepping: for the
names the pattern of each parser that reads ahead, see
``SoSCleanerParser.reads_ahead``, finds wherever pass one would look, and
for the files the preppers read, which they would otherwise take from the
compressed tarball one seek at a time.
"""

import logging
import os
import shutil
import tarfile

from pathlib import PurePosixPath

from sos.cleaner.archives import text_encoding
from sos.cleaner.exceptions import CleanerFatalError, system_failure
from sos.cleaner.engine.scan import (CERTIFICATE, CLEANED, REMOVE, SKIP,
                                     SYMLINK, UNPARSED, skipped_by_all)
from sos.cleaner.engine.workers import Step
from sos.utilities import CERTIFICATE_SUFFIXES

# a file read ahead is kept in memory up to this size, in case a link the
# preppers read points to it, as /etc/resolv.conf does, and a tarball may
# hold the target first; and up to this much in all
LINKED_SIZE = 16 * 1024
LINKED_TOTAL = 32 * 1024 * 1024
# a file larger than this is classified before it is read, rather than
# only once it is found to hold a match
READ_FIRST_SIZE = 1024 * 1024


class Harvest():
    """What reading one node gave.

    ``prep_files`` holds the content of the files the preppers read, by
    path relative to the node's root, and ``members`` the paths of all its
    files and links. ``names`` and ``in_names`` hold, by map key, what the
    pattern of each parser that reads ahead matched, as written, in the
    content and in the names of the files that pass one would scan, each
    with the path of the file it was first seen in. ``kinds`` holds, by
    map key, the kind of a match that is not a plain one.
    """

    def __init__(self, source=''):
        self.source = source
        self.prep_files = {}
        self.members = []
        self.names = {}
        self.in_names = {}
        self.kinds = {}

    def found(self, key, where, matches, rel_name):
        """Note ``matches`` of map ``key``, ``(match, kind)`` pairs, as
        first seen in ``rel_name``, unless seen before. ``where`` is
        'names' or 'in_names'.
        """
        seen = getattr(self, where).setdefault(key, {})
        for match, kind in matches:
            seen.setdefault(match, rel_name)
            if kind is not None:
                self.kinds.setdefault(key, {})[match] = kind

    def found_in_name(self, matches, rel_name):
        """Note ``matches``, ``{map key: matches}`` in a file's or a
        directory's name, as first seen in ``rel_name``."""
        for key, found in matches.items():
            self.found(key, 'in_names', found, rel_name)


class PrepPaths():
    """An archive with no files, for the preppers to say which they read:
    each path they ask for and each glob pattern they list. A path they
    would ask for only because of what another file holds is not known
    here, and is read from the tarball as before.
    """

    is_sos = True
    is_insights = False

    def __init__(self):
        self.paths = set()
        self.patterns = set()

    def get_file_content(self, fname):
        self.paths.add(fname)
        return ''

    def glob_files(self, pattern):
        self.patterns.add(pattern)
        return []

    def wanted(self, rel_name):
        """Whether the preppers read ``rel_name``, as ``glob_files()`` of
        an archive matches a pattern: a wildcard never matches a '/'.
        """
        if rel_name in self.paths:
            return True
        depth = rel_name.count('/')
        return any(pattern.count('/') == depth and
                   PurePosixPath(rel_name).match(pattern)
                   for pattern in self.patterns)


def _in_name(readers, name):
    """What the pattern of each of ``readers`` matches in ``name``."""
    return {p.map_file_key: p.matches_as_written(name) for p in readers}


def harvest_file(archive, readers, filename, harvest):
    """Add to ``harvest`` what the pattern of each of ``readers``, parsers
    that read ahead, matches in the name and the content of ``filename``, a
    file of ``archive`` on disk, where pass one would scan them: the file is
    classified as pass one classifies it. Nothing is asked of the maps.
    Most files hold no match at all, and the look at its content that
    classifying takes is spent only on one that does, unless the file is
    large or may be a certificate.

    :returns:   Whether pass one would scan the file's name
    :rtype:     ``bool``
    """
    rel_name = os.path.relpath(filename, start=archive.extracted_path)
    if archive.should_skip_file(rel_name):
        return False
    name = os.path.basename(filename)
    action = None
    if name.endswith(CERTIFICATE_SUFFIXES) or \
            os.path.getsize(filename) > READ_FIRST_SIZE:
        action = archive.classify_file(filename)
        if action.action in (SKIP, REMOVE, UNPARSED, SYMLINK):
            return False
        if action.action == CERTIFICATE:
            name = f"{name}.text"
    in_name = _in_name(readers, name)
    scanning = [p for p in readers if action is None or _scans(p, action)]
    if not scanning:
        harvest.found_in_name(in_name, rel_name)
        return True
    if action is not None and action.action == CERTIFICATE:
        found = _matches_in(
            scanning, archive.certificate_text(filename).splitlines())
    else:
        with open(filename, 'r', encoding=text_encoding(filename),
                  errors='replace') as content:
            found = _matches_in(scanning, content)
    if action is None:
        if not any(in_name.values()) and not any(found.values()):
            # whatever pass one makes of it, it gives the parsers nothing
            return True
        action = archive.classify_file(filename)
        if action.action in (SKIP, REMOVE, UNPARSED, SYMLINK):
            return False
    harvest.found_in_name(in_name, rel_name)
    for parser in scanning:
        if _scans(parser, action):
            harvest.found(parser.map_file_key, 'names',
                          found[parser.map_file_key], rel_name)
    return True


def _matches_in(readers, lines):
    """What the pattern of each of ``readers`` matches in ``lines``, each
    match once, by map key"""
    found = {p.map_file_key: set() for p in readers}
    for line in lines:
        if line.strip():
            for parser in readers:
                found[parser.map_file_key].update(
                    parser.matches_as_written(line))
    return found


def _scans(parser, action):
    """Whether pass one scans the content of a file ``action`` is for with
    ``parser``"""
    return action.action in CLEANED and parser.map_file_key in action.parsers


def _member_rel_name(name):
    """The path of a tarball member below the tarball's top directory, or
    None for the top directory itself and for any path that would leave
    the directory it is written to.
    """
    _, _, rel_name = name.partition('/')
    path = PurePosixPath(rel_name)
    if not rel_name or path.is_absolute() or '..' in path.parts:
        return None
    return str(path)


def harvest_node(archive, parsers, wanted, scratch):
    """Read the tarball of ``archive``, a node not yet extracted, once from
    start to end. Each file is written to ``scratch`` under its path, to
    be classified and read as pass one would, and removed again, so that
    no more than one file is on disk at a time. Run in a child process of
    its own: ``archive`` is the child's copy.

    :param parsers:     The cleaner's parsers
    :type parsers:      ``list``

    :param wanted:      The files the preppers read
    :type wanted:       ``PrepPaths``

    :param scratch:     A directory of its own, removed when done
    :type scratch:      ``str``

    :rtype:     ``Harvest``
    """
    harvest = Harvest(archive.archive_name)
    # pass one logs what it makes of each file, once is enough
    logging.getLogger('sos').setLevel(logging.INFO)
    readers = [parser for parser in parsers if parser.reads_ahead]
    archive.set_parsers(parsers)
    archive.extracted_path = scratch
    # links, by path, to their targets: a link the preppers read gets its
    # target's content, and a hard link is renamed as its target is
    links = {}
    named = set()
    also = set()
    # every directory, named in a member's path or a member of its own
    dirs = set()
    # small files, by path, as a link may point to one read before it
    linked = {}
    kept_size = 0
    try:
        with tarfile.open(archive.archive_path, 'r|*') as tar:
            for member in tar:
                rel_name = _member_rel_name(member.name)
                if rel_name is None:
                    continue
                _note_dirs(rel_name, member.isdir(), dirs)
                if member.issym() or member.islnk():
                    harvest.members.append(rel_name)
                    target = _link_target(member)
                    links[rel_name] = (target, member.islnk())
                    if target and wanted.wanted(rel_name):
                        also.add(target)
                    if member.issym() and readers:
                        _harvest_symlink(parsers, readers, member, rel_name,
                                         harvest)
                    continue
                if not member.isfile():
                    continue
                harvest.members.append(rel_name)
                path = os.path.join(scratch, rel_name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with tar.extractfile(member) as source, \
                        open(path, 'wb') as dest:
                    shutil.copyfileobj(source, dest)
                try:
                    _harvest_member(archive, readers, path, rel_name,
                                    wanted.wanted(rel_name) or
                                    rel_name in also, harvest, named)
                    if member.size <= LINKED_SIZE and \
                            kept_size < LINKED_TOTAL and \
                            rel_name not in harvest.prep_files:
                        with open(path, 'r', encoding='utf-8',
                                  errors='replace') as content:
                            linked[rel_name] = content.read()
                        kept_size += member.size
                finally:
                    os.remove(path)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    linked.update(harvest.prep_files)
    if readers:
        # the names pass one scans besides the files': the archive's own
        # and every directory's
        harvest.found_in_name(_in_name(readers, archive.archive_name), '')
        for rel_name in sorted(dirs):
            harvest.found_in_name(
                _in_name(readers, os.path.basename(rel_name)), rel_name)
    for rel_name, (target, hard) in links.items():
        if target in linked and wanted.wanted(rel_name):
            harvest.prep_files[rel_name] = linked[target]
        if hard and readers and target in named:
            harvest.found_in_name(
                _in_name(readers, os.path.basename(rel_name)), rel_name)
    return harvest


def _note_dirs(rel_name, is_dir, dirs):
    """Add to ``dirs`` the directories ``rel_name`` is in, and itself if
    ``is_dir``: a tarball need not hold a member for each directory."""
    path = rel_name if is_dir else os.path.dirname(rel_name)
    while path and path not in dirs:
        dirs.add(path)
        path = os.path.dirname(path)


def _harvest_symlink(parsers, readers, member, rel_name, harvest):
    """Harvest the path of the symlink ``member`` and its target for
    ``readers``, as pass one scans both, unless every parser skips it.
    """
    if skipped_by_all(parsers, rel_name):
        return
    for name in (rel_name, member.linkname):
        harvest.found_in_name(_in_name(readers, name), rel_name)


def _link_target(member):
    """The path below the top directory that a link member points to"""
    if member.islnk():
        return _member_rel_name(member.linkname)
    target = os.path.normpath(os.path.join(os.path.dirname(member.name),
                                           member.linkname))
    return _member_rel_name(target)


def _harvest_member(archive, readers, path, rel_name, kept, harvest,
                    named):
    """Keep the content of the file at ``path`` if ``kept``, and harvest
    it for ``readers``. A file that cannot be read is one pass one would
    remove, unless the system is failing.
    """
    try:
        if kept:
            with open(path, 'r', encoding='utf-8',
                      errors='replace') as content:
                harvest.prep_files[rel_name] = content.read()
        if readers and harvest_file(archive, readers, path, harvest):
            named.add(rel_name)
    except CleanerFatalError:
        raise
    except Exception as err:
        if system_failure(err):
            raise CleanerFatalError(
                f"'{rel_name}' could not be read: {err!r}") from err
        archive.log_info(f"could not read '{rel_name}' ahead: {err}")


class NodeHarvest():
    """Read the packed nodes of a sos collect archive, each in a child
    process of its own and up to ``--jobs`` at a time, see
    ``harvest_node()``. A node that cannot be read is prepped from its
    tarball as before, and if it cannot be cleaned either, it is left out
    then.

    :param cleaner:     The cleaner whose nodes they are
    :type cleaner:      ``SoSCleaner``

    :param archives:    The nodes, in name order
    :type archives:     ``list``

    :param wanted:      The files the preppers read
    :type wanted:       ``PrepPaths``
    """

    def __init__(self, cleaner, archives, wanted):
        self.cleaner = cleaner
        self.jobs = max(cleaner.opts.jobs, 1)
        self.waiting = [(index, archive) for index, archive
                        in enumerate(archives)
                        if not archive.is_extracted and archive.is_tarfile]
        self.wanted = wanted
        self.children = cleaner.children
        self.running = {}
        self.found = {}

    def run(self):
        """Read every node there is to read.

        :returns:   ``{index of the node: Harvest}`` for each node read
        :rtype:     ``dict``

        :raises CleanerFatalError: when the system fails a child. Every
                                   child process is stopped first
        """
        try:
            while self.waiting or self.running:
                self._start()
                heard = self.children.hear()
                if heard is None:
                    self._idle()
                else:
                    self._take(heard[0][1], heard[1])
        except BaseException:
            self.cleaner.stop_workers()
            raise
        return self.found

    def _start(self):
        while self.waiting and len(self.running) < self.jobs:
            index, archive = self.waiting.pop(0)
            scratch = os.path.join(self.cleaner.tmpdir, f"read-ahead-{index}")
            try:
                step = self.children.step(
                    harvest_node,
                    (archive, self.cleaner.parsers, self.wanted, scratch),
                    ('read-ahead', index))
            except OSError as err:
                raise CleanerFatalError(
                    f"could not start a process to read "
                    f"{archive.archive_name}: {err}") from err
            self.running[index] = (step, archive)

    def _take(self, index, sent):
        outcome, value = sent
        if outcome == Step.SAID:
            self.cleaner.soslog.log(*value)
            return
        step, archive = self.running.pop(index)
        step.process.join()
        self.children.heard_from(step.tag)
        if outcome == Step.FATAL:
            raise CleanerFatalError(value)
        if outcome == Step.FAILED:
            self._failed(archive, value)
            return
        self.found[index] = value

    def _idle(self):
        """Nothing came for a tick: settle a child gone without a word,
        see ``Children.settled()``.
        """
        for index, (step, archive) in list(self.running.items()):
            if self.children.settled(step.tag,
                                     step.process.exitcode is not None):
                del self.running[index]
                self._failed(archive, f"the process exited with code "
                                      f"{step.process.exitcode}")

    def _failed(self, archive, why):
        self.cleaner.log_info(f"{archive.archive_name} could not be read "
                              f"ahead, and is prepped from its tarball: "
                              f"{why}")

# vim: set et ts=4 sw=4 :
