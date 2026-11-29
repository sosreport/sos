# Copyright 2021 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import os
import re
import tarfile

from sos.cleaner.archives import SoSObfuscationArchive


def node_tarballs(path):
    """The report tarballs directly under the directory ``path``, as
    ``sos collect`` gathers them from its nodes, such as
    sosreport-zerocool-2026-11-12-abcdefg.tar.xz, in name order.

    :returns:   Their paths
    :rtype:     ``list``
    """
    found = []
    for fname in sorted(os.listdir(path)):
        arc_name = os.path.join(path, fname)
        try:
            if 'sosreport-' in fname and tarfile.is_tarfile(arc_name):
                found.append(arc_name)
        except OSError:
            continue
    return found


# named as a node's report tarball is, encrypted or not, its checksum
# files excluded
_NODE_TARBALL = re.compile(r'sosreport-.*\.tar(\.[a-z0-9]+)?(\.gpg)?$')
# a checksum of such a tarball in a sos collect archive, beside it or under
# checksums/, which no longer holds once the report is cleaned
_NODE_CHECKSUM = re.compile(
    r'(?:checksums/)?sosreport-[^/]*\.tar(?:\.[a-z0-9]+)?(?:\.gpg)?'
    r'\.(?:md5|sha[0-9]+)')
# what such a name, or that of a report's directory, starts with, before
# the time it was made: the node's short name, and any label and case id
# after it, as the options of its command line name them
_NODE_NAME = re.compile(
    r'^sosreport-([^.]+?)(?:-[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z]{7}|'
    r'\.[^-]*-[0-9]{14}|-[0-9]{14})(?:\.tar|$)')
_NAMED_AFTER = (re.compile(r'--case[a-z-]*[= ](.+?)(?= -|$)'),
                re.compile(r'--(?:label|name)[= ](.+?)(?= -|$)'))


def is_node_checksum(rel_name):
    """Whether the file at ``rel_name`` in a sos collect archive is the
    checksum of a node's report tarball, see _NODE_CHECKSUM: the cleaned
    report is given one anew where the collect is written again, so it
    is neither cleaned nor written.
    """
    return bool(_NODE_CHECKSUM.fullmatch(rel_name))


def unreadable_node_tarballs(path):
    """The files directly under the directory ``path`` named as a node's
    report tarball is that ``node_tarballs()`` does not take, as they
    cannot be read as tarballs, in name order: a truncated one, say.

    :returns:   Their paths
    :rtype:     ``list``
    """
    taken = set(node_tarballs(path))
    return [arc_name for arc_name in (os.path.join(path, name)
                                      for name in sorted(os.listdir(path))
                                      if _NODE_TARBALL.search(name))
            if arc_name not in taken and os.path.isfile(arc_name)]


class SoSReportArchive(SoSObfuscationArchive):
    """This is the class representing an sos report, or in other words the
    type the archive the SoS project natively generates
    """

    type_name = 'report'
    description = 'sos report archive'

    @classmethod
    def check_is_type(cls, arc_path):
        try:
            # by the file's own name: a directory above it may be named
            # anything
            return (tarfile.is_tarfile(arc_path) and
                    'sosreport-' in os.path.basename(arc_path))
        except Exception:
            return False

    def host_in_name(self):
        """The host's short name in the name of the report's directory, or
        of its tarball, see _NODE_NAME, or '' where neither gives one. The
        case id and label ``sos report`` was given are not part of it.
        """
        top = self.top_read or os.path.basename(
            self.extracted_path if self.is_extracted else '')
        grand_central = (_NODE_NAME.match(top) or
                         _NODE_NAME.match(self.archive_name))
        if not grand_central:
            return ''
        name = grand_central.group(1)
        cmdline = str(self.latest_manifest().get('cmdline', ''))
        for option in _NAMED_AFTER:
            for value in option.findall(cmdline):
                # as the policy's get_archive_name() writes it
                name = name.removesuffix(
                    '-' + re.sub('[^-a-z,A-Z.0-9]', '', value))
        return name


class SoSReportDirectory(SoSReportArchive):
    """This is the archive class representing a build directory, or in other
    words what `sos report --clean` will end up using for in-line obfuscation
    """

    type_name = 'report_dir'
    description = 'sos report directory'

    @classmethod
    def check_is_type(cls, arc_path):
        if os.path.isdir(arc_path):
            # an extracted sos collect tarball has sos_logs too, beside
            # the reports of its nodes
            return ('sos_logs' in os.listdir(arc_path) and
                    not node_tarballs(arc_path))
        return False


class SoSCollectorArchive(SoSObfuscationArchive):
    """Archive class representing the tarball created by ``sos collect``. It
    will not provide prep files on its own, however it will provide a list
    of SoSReportArchive's which will then be used to prep the parsers
    """

    type_name = 'collect'
    description = 'sos collect tarball'
    is_nested = True

    @classmethod
    def check_is_type(cls, arc_path):
        try:
            return (tarfile.is_tarfile(arc_path) and
                    'sos-collect' in os.path.basename(arc_path))
        except Exception:
            return False

    def get_nested_archives(self):
        self.extract(quiet=True)
        return [SoSReportArchive(arc_name, self.tmpdir,
                                 self.engine.keep_binary_files,
                                 self.engine.treat_certificates)
                for arc_name in node_tarballs(self.extracted_path)]

    def get_unreadable_nodes(self):
        return unreadable_node_tarballs(self.extracted_path)

    def should_skip_file(self, filename):
        if is_node_checksum(filename):
            self.log_debug(f"{filename} is the checksum of a node's report, "
                           f"which is written anew")
            return True
        return super().should_skip_file(filename)

    def node_names(self, left_out=None):
        """The names the collect gives its nodes: the addresses and host
        names its manifest names them by, or, where it names none, what
        the name of each node report in ``left_out`` starts with, see
        _NODE_NAME. A node left out is prepped from nothing else, and the
        collect's own logs and manifest name it.

        :param left_out:    The paths of the reports left out, by default
                            those that cannot be read
        :type left_out:     ``list``

        :rtype:     ``list``
        """
        collect = self.latest_manifest().get('components', {})
        collect = collect.get('collect') if isinstance(collect, dict) else {}
        names = []
        if isinstance(collect, dict):
            nodes = collect.get('nodes')
            if isinstance(nodes, dict):
                for address, node in nodes.items():
                    names.append(address)
                    if isinstance(node, dict):
                        names.append(node.get('hostname'))
            if isinstance(collect.get('node_list'), list):
                names.extend(collect['node_list'])
            names.append(collect.get('primary'))
        names = [name for name in names if isinstance(name, str) and name]
        if not names:
            if left_out is None:
                left_out = self.get_unreadable_nodes()
            for path in left_out:
                razor = _NODE_NAME.match(os.path.basename(path))
                if razor:
                    names.append(razor.group(1))
        return list(dict.fromkeys(names))


class SoSCollectorDirectory(SoSCollectorArchive):
    """The archive class representing the temp directory used by ``sos
    collect`` when ``--clean`` is used during runtime.
    """

    type_name = 'collect_dir'
    description = 'sos collect directory'

    @classmethod
    def check_is_type(cls, arc_path):
        if os.path.isdir(arc_path):
            for fname in os.listdir(arc_path):
                if 'sos-collector-' in fname:
                    return True
            # an extracted sos collect tarball
            return bool(node_tarballs(arc_path))
        return False

# vim: set et ts=4 sw=4 :
