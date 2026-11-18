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


# named as a node's report tarball is, its checksum files excluded
_NODE_TARBALL = re.compile(r'sosreport-.*\.tar(\.[a-z0-9]+)?$')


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
