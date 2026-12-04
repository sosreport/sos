# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""What the cleaner reads of every node of a sos collect archive before it
prepares its maps: the files the preppers read, which they would otherwise
take from the compressed tarball one seek at a time, the paths of its
members, and the directory they are in. Each node's tarball is read once,
start to end, without a look at what the other files hold: the nodes are
scanned once the maps are prepared, see ``sos.cleaner.engine.collect``.
"""

import io
import os
import tarfile

from pathlib import PurePosixPath

from sos.cleaner.archives import top_directory
from sos.cleaner.engine.audit import is_audit_log
from sos.cleaner.exceptions import (CleanerFatalError, error_text,
                                    system_failure)
from sos.cleaner.archives.members import member_parts
from sos.cleaner.engine.workers import Step

# a file read is kept in memory up to this size, in case a link the
# preppers read points to it, as /etc/resolv.conf does, and a tarball may
# hold the target first; and up to this much in all
LINKED_SIZE = 16 * 1024
LINKED_TOTAL = 32 * 1024 * 1024
# how many links in a row the read ahead follows to a file
MAX_HOPS = 40


class Harvest():
    """What reading one node gave.

    ``prep_files`` holds the content of the files the preppers read, by
    path relative to the node's root, ``members`` the paths of all its
    files and links, ``top`` the directory every member is in, as its
    extraction takes it, see ``top_directory()``, and ``size`` the bytes
    of its files.
    """

    def __init__(self, source=''):
        self.source = source
        self.prep_files = {}
        self.members = []
        self.top = None
        self.size = 0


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
        # the preppers that take items from the audit logs: what one takes
        # from a record depends on the record alone
        self.audit = []

    def get_file_content(self, fname):
        self.paths.add(fname)
        return ''

    def glob_files(self, pattern):
        self.patterns.add(pattern)
        return []

    def latest_manifest(self):
        return {}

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


def _member_path(name):
    """The path a tarball member ``name`` is extracted to, below the
    directory it is extracted into, see ``member_parts()``, or None for
    one that would leave it.
    """
    parts = member_parts(name)
    if not parts or '..' in parts:
        return None
    return '/'.join(parts)


def audit_records(preppers, content):
    """Of ``content``, an audit log, the records from which one of
    ``preppers`` takes an item, or that it fails on: the others give the
    maps nothing, see ``Prepping.audit_content()``. A log that holds no
    such record is not taken for one that is empty, which ends the logs
    prepping reads.
    """
    if not content:
        return content
    kept = []
    for line in content.split('\n'):
        try:
            if any(prepper.get_audit_items(line) for prepper in preppers):
                kept.append(line)
        except Exception:
            kept.append(line)
    return '\n'.join(kept) + '\n'


def harvest_node(archive, wanted):
    """Read the tarball of ``archive``, a node not yet extracted, once from
    start to end, for the files the preppers read. Run in a child process
    of its own.

    :param wanted:      The files the preppers read
    :type wanted:       ``PrepPaths``

    :rtype:     ``Harvest``
    """
    harvest = Harvest(archive.archive_name)
    names = []
    # every table is by the member's whole path, top directory and all,
    # until the stream gives the top directory
    members = []
    # links, by path, to their targets: a link the preppers read gets its
    # target's content
    links = {}
    also = set()
    # the size of each file, by path
    regular = {}
    prep_files = {}
    # small files, by path, as a link may point to one read before it
    linked = {}
    kept_size = 0
    with tarfile.open(archive.archive_path, 'r|*') as tar:
        for member in tar:
            names.append(member.name)
            path = _member_path(member.name)
            if path is None or '/' not in path:
                continue
            rel_name = path.split('/', 1)[1]
            if member.issym() or member.islnk():
                members.append(path)
                target = _link_target(member)
                links[path] = target
                if target and wanted.wanted(rel_name):
                    also.add(target)
                continue
            if not member.isfile():
                continue
            members.append(path)
            regular[path] = member.size
            audit = wanted.audit and is_audit_log(rel_name)
            kept = audit or wanted.wanted(rel_name) or path in also
            small = member.size <= LINKED_SIZE and kept_size < LINKED_TOTAL
            if not kept and not small:
                continue
            try:
                with tar.extractfile(member) as source:
                    data = source.read()
                # as a file of an extraction is read, newlines and all: a
                # streamed member cannot be wrapped itself
                content = io.TextIOWrapper(io.BytesIO(data), encoding='utf-8',
                                           errors='replace').read()
            except Exception as err:
                if system_failure(err):
                    raise CleanerFatalError(
                        f"'{rel_name}' could not be read: "
                        f"{error_text(err)}") from err
                archive.log_info(f"could not read '{rel_name}' ahead: "
                                 f"{error_text(err)}")
                continue
            if audit:
                prep_files[path] = audit_records(wanted.audit, content)
            elif kept:
                prep_files[path] = content
            elif small:
                linked[path] = content
                kept_size += member.size
    harvest.top = top_directory(
        names, archive.archive_name.split('.tar')[0])
    # what the extraction leaves out, the preppers do not read either
    prefix = f"{harvest.top}/"
    cut = len(prefix)
    harvest.members = [path[cut:] for path in members
                       if path.startswith(prefix)]
    harvest.size = sum(size for path, size in regular.items()
                       if path.startswith(prefix))
    harvest.prep_files = {path[cut:]: content
                          for path, content in prep_files.items()
                          if path.startswith(prefix)}
    linked.update(prep_files)
    for path, target in links.items():
        if not path.startswith(prefix) or not wanted.wanted(path[cut:]):
            continue
        hops = 0
        while target in links and hops < MAX_HOPS:
            target = links[target]
            hops += 1
        inside = target is not None and target.startswith(prefix)
        if inside and target in linked:
            harvest.prep_files[path[cut:]] = linked[target]
        elif not inside or target not in regular:
            # it leads to no file of the archive, as one outside it does:
            # an extraction gives nothing for it either
            harvest.prep_files[path[cut:]] = ''
    return harvest


def _link_target(member):
    """The path, top directory and all, that a link member points to, or
    None for a symlink extraction leaves out: an absolute one, or one out
    of the directory the tarball is extracted into"""
    if member.islnk():
        return _member_path(member.linkname)
    if os.path.isabs(member.linkname):
        return None
    target = os.path.normpath(os.path.join(os.path.dirname(member.name),
                                           member.linkname))
    return _member_path(target)


class NodeHarvest():
    """Read the packed nodes of a sos collect archive, each in a child
    process of its own and up to ``--jobs`` at a time, see
    ``harvest_node()``. A node that cannot be read is prepped from its
    tarball as before, and if it cannot be cleaned either, it is left out
    then.

    :param context:     What the run works with
    :type context:      ``RunContext``

    :param archives:    The nodes, in name order
    :type archives:     ``list``

    :param wanted:      The files the preppers read
    :type wanted:       ``PrepPaths``
    """

    def __init__(self, context, archives, wanted):
        self.context = context
        self.jobs = context.options.jobs
        self.waiting = [(index, archive) for index, archive
                        in enumerate(archives)
                        if not archive.is_extracted and archive.is_tarfile]
        self.wanted = wanted
        self.children = context.children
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
                if heard is not None:
                    self._take(heard[0][1], heard[1])
                if self.children.idle_due(heard):
                    self._idle()
        except BaseException:
            self.children.stop()
            raise
        return self.found

    def _start(self):
        while self.waiting and len(self.running) < self.jobs:
            index, archive = self.waiting.pop(0)
            try:
                step = self.children.step(harvest_node,
                                          (archive, self.wanted),
                                          ('read-ahead', index))
            except OSError as err:
                raise CleanerFatalError(
                    f"could not start a process to read "
                    f"{archive.archive_name}: {err}") from err
            self.running[index] = (step, archive)

    def _take(self, index, sent):
        outcome, value = sent
        if outcome == Step.SAID:
            self.context.soslog.log(*value)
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
        """Settle a child gone without a word, see
        ``Children.settled()``.
        """
        for index, (step, archive) in list(self.running.items()):
            if self.children.settled(step.tag,
                                     step.process.exitcode is not None):
                del self.running[index]
                self._failed(archive, f"the process exited with code "
                                      f"{step.process.exitcode}")

    def _failed(self, archive, why):
        self.context.log_info(f"{archive.archive_name} could not be read "
                              f"ahead, and is prepped from its tarball: "
                              f"{why}")

# vim: set et ts=4 sw=4 :
