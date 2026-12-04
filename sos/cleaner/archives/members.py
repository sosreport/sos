# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""The metadata of each member of an archive as it was before the archive
was cleaned, and the renames cleaning made, so that what is written gives
every member, under whatever name it now has, the mode, owner and times it
came with.
"""

import os
import pwd
import grp
import stat
from collections import namedtuple
from pathlib import PurePosixPath

# the pax records a member keeps: the SELinux context sos report writes,
# and its access and change times
KEPT_PAX = ('RHT.security.selinux', 'atime', 'ctime')

# owners and groups with ids below this are the system's own accounts
FIRST_USER_ID = 1000

Meta = namedtuple('Meta', ('mode', 'uid', 'gid', 'uname', 'gname', 'mtime',
                           'pax', 'isdir'))


def member_parts(name):
    """The parts of the path the tarball member ``name`` is extracted to,
    below the directory it is extracted into, as the extraction filter
    reads the name: './top/x', '/top/x' and 'top//x' are all
    ``('top', 'x')``. A part may be '..'.
    """
    return PurePosixPath(name.lstrip('/')).parts


def _as_is(name):
    return name


def _lookup(table, ident, known):
    if ident not in known:
        try:
            known[ident] = table(ident)[0]
        except (KeyError, OverflowError):
            known[ident] = ''
    return known[ident]


class MemberLedger():
    """What each member of an archive came with, by its path relative to
    the archive's top directory before cleaning ('' for the top directory
    itself), and what cleaning renamed. A path in what is written is
    traced back to the member it was made from by ``original()``.
    """

    def __init__(self):
        self.members = {}
        # (original path of the directory, name now): name it had
        self.renamed = {}
        # what the cleaner makes of an owner or group name, set once the
        # maps are complete, see written_name()
        self.obfuscate = _as_is
        # names written as they are whatever their id
        self.kept_names = set()
        self._written = {}
        # path of a member that came as a hard link: path of its target
        self.links = {}

    @classmethod
    def from_tar(cls, members, top):
        """The ledger of the ``tarfile`` ``members`` under the directory
        ``top``, from their headers as they are in the archive. A name is
        read as extracting it does, and as ``top_directory()`` finds
        ``top``, see ``member_parts()``.
        """
        table = cls()
        for member in members:
            parts = member_parts(member.name)
            if not parts or parts[0] != top:
                continue
            target = member_parts(member.linkname) if member.islnk() else ()
            if target[1:] and target[0] == top:
                table.links['/'.join(parts[1:])] = '/'.join(target[1:])
            table.members['/'.join(parts[1:])] = Meta(
                member.mode, member.uid, member.gid, member.uname,
                member.gname, member.mtime,
                {key: value for key, value in member.pax_headers.items()
                 if key in KEPT_PAX},
                member.isdir())
        return table

    @classmethod
    def from_tree(cls, root):
        """The ledger of the directory tree at ``root``, from what each
        path in it has on disk. Names are the ones this machine gives the
        ids.
        """
        table = cls()
        owners, groups = {}, {}
        table._note_path(root, '', owners, groups)
        for dirpath, dirs, files in os.walk(root):
            for name in dirs + files:
                path = os.path.join(dirpath, name)
                table._note_path(path, os.path.relpath(path, root), owners,
                                 groups)
        return table

    def _note_path(self, path, rel, owners, groups):
        try:
            now = os.lstat(path)
        except OSError:
            return
        self.members[rel] = Meta(
            stat.S_IMODE(now.st_mode), now.st_uid, now.st_gid,
            _lookup(pwd.getpwuid, now.st_uid, owners),
            _lookup(grp.getgrgid, now.st_gid, groups), now.st_mtime,
            {'atime': f"{now.st_atime:.9f}"}, stat.S_ISDIR(now.st_mode))

    def note_rename(self, parent, new_name, old_name, current=False):
        """Note that ``old_name`` in the directory ``parent`` is now
        ``new_name``. ``parent`` is the path the directory had before
        cleaning, or, if ``current``, the path it has now, which is traced
        back to that.
        """
        if current:
            parent = self.original(parent)
        if new_name != old_name:
            self.renamed[(parent, new_name)] = old_name

    def original(self, rel):
        """The path relative to the top directory that the member now at
        ``rel`` had before cleaning.
        """
        orig = ''
        for part in rel.split('/') if rel else ():
            was = self.renamed.get((orig, part), part)
            orig = f"{orig}/{was}" if orig else was
        return orig

    def current(self, rel):
        """The path now of the member that had ``rel`` before cleaning, as
        ``original()`` traces it back.
        """
        now = {(parent, old): new
               for (parent, new), old in self.renamed.items()}
        orig = current = ''
        for part in rel.split('/') if rel else ():
            new = now.get((orig, part), part)
            orig = f"{orig}/{part}" if orig else part
            current = f"{current}/{new}" if current else new
        return current

    def take_in(self, ledger, rel):
        """Take the members of ``ledger``, those of a tarball whose top
        directory is unpacked at ``rel``, as members of this archive.
        """
        for inner, meta in ledger.members.items():
            self.members[f"{rel}/{inner}" if inner else rel] = meta
        for inner, target in ledger.links.items():
            self.links[f"{rel}/{inner}"] = f"{rel}/{target}"

    def hard_links(self):
        """The members that came as hard links, each as ``(path, path of
        its target)``, by the paths they have now.
        """
        return [(self.current(link), self.current(target))
                for link, target in self.links.items()]

    def meta(self, rel):
        """What the member now at ``rel`` came with, or None for a path
        that was not in the archive.
        """
        return self.members.get(self.original(rel))

    def written_name(self, name, ident):
        """The owner or group ``name``, whose id is ``ident``, as it is
        written: as the maps obfuscate it, where they know it; as it is,
        for an account of the system or one kept by name; and not at all
        for the account of a person the maps do not know, whose numeric id
        still says who owns the member.
        """
        if not name:
            return ''
        # a name given to a person's id and to a system one, as two hosts
        # may give it, is written for each as its id has it
        person = ident >= FIRST_USER_ID
        if (name, person) not in self._written:
            new = self.obfuscate(name)
            if new == name and person and name not in self.kept_names:
                new = ''
            self._written[(name, person)] = new
        return self._written[(name, person)]

    def prepare_names(self):
        """Work out the written name of every owner and group the members
        have, while the maps that obfuscate them are at hand.
        """
        for meta in self.members.values():
            self.written_name(meta.uname, meta.uid)
            self.written_name(meta.gname, meta.gid)

    def dress(self, tarinfo, rel):
        """Give ``tarinfo``, the member at ``rel`` in what is written, the
        mode, owner, times and SELinux context of the member it was made
        from, with the owner and group names as they are written. A member
        the archive did not have keeps what it has, but for the names.

        :returns:   ``tarinfo``
        """
        meta = self.meta(rel)
        if meta is not None and meta.isdir == tarinfo.isdir():
            tarinfo.mode = meta.mode
            tarinfo.uid = meta.uid
            tarinfo.gid = meta.gid
            tarinfo.uname = meta.uname
            tarinfo.gname = meta.gname
            tarinfo.mtime = meta.mtime
            tarinfo.pax_headers.update(meta.pax)
        return self.name_only(tarinfo)

    def name_only(self, tarinfo):
        """Write the owner and group names of ``tarinfo`` as they are
        written, see ``written_name()``.

        :returns:   ``tarinfo``
        """
        tarinfo.uname = self.written_name(tarinfo.uname, tarinfo.uid)
        tarinfo.gname = self.written_name(tarinfo.gname, tarinfo.gid)
        return tarinfo

    def restore(self, root):
        """Give every path under the directory ``root``, the archive as it
        is written, the mode and times its member came with, and its owner
        where this runs as root. Deepest first, so that a directory's own
        times are set after what is in it.

        :returns:   The number of paths that could not be given them
        :rtype:     ``int``
        """
        as_root = os.geteuid() == 0
        # a directory that cannot be listed counts as one path not given
        # what it came with, as what it holds is not
        unlisted = []
        failed = 0
        for dirpath, dirs, files in os.walk(root, topdown=False,
                                            onerror=unlisted.append):
            for name in files + dirs:
                path = os.path.join(dirpath, name)
                failed += not self._restore_path(
                    path, os.path.relpath(path, root), as_root)
        failed += not self._restore_path(root, '', as_root)
        return failed + len(unlisted)

    def restore_one(self, path, rel):
        """Give ``path`` what the member at ``rel`` came with, as
        ``restore()`` gives every path of the archive.

        :returns:   Whether it was given them, or is not a member
        :rtype:     ``bool``
        """
        return self._restore_path(path, rel, os.geteuid() == 0)

    def _restore_path(self, path, rel, as_root):
        meta = self.meta(rel)
        if meta is None:
            return True
        try:
            now = os.lstat(path)
            if meta.isdir != stat.S_ISDIR(now.st_mode):
                return True
            link = stat.S_ISLNK(now.st_mode)
            chowned = False
            if as_root and (now.st_uid, now.st_gid) != (meta.uid, meta.gid):
                os.lchown(path, meta.uid, meta.gid)
                chowned = True
            # after a change of owner, which clears the set-id bits
            if not link and (chowned or
                             stat.S_IMODE(now.st_mode) != meta.mode):
                os.chmod(path, meta.mode)
            atime = float(meta.pax.get('atime', now.st_atime))
            os.utime(path, (atime, meta.mtime), follow_symlinks=False)
        except (OSError, ValueError):
            return False
        return True

# vim: set et ts=4 sw=4 :
