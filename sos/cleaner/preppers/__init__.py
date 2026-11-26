# Copyright 2023 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import logging
import re

from collections import defaultdict

# where a report lists the kernel modules that were loaded: lsmod's output,
# and the file lsmod reads
MODULE_LISTS = ('sos_commands/kernel/lsmod', 'proc/modules')


def kernel_module_words(archive):
    """The words of the names of the kernel modules ``archive`` lists as
    loaded, in lower case and split at '_': 'snd_hda_intel' gives 'snd',
    'hda' and 'intel'. The kernel names these, never a site or its people,
    and they stand in the report's paths, as sys/module/intel_idle.
    """
    words = set()
    for path in MODULE_LISTS:
        for line in archive.get_file_content(path).splitlines():
            fields = line.split()
            if fields and fields[0] != 'Module':
                words.update(fields[0].lower().split('_'))
    return words


def plugin_names(archive):
    """The names of the plugins that ran for ``archive``, as its manifest
    lists them and as the directories right under sos_commands/ are named,
    for those whose commands wrote there, with the words of each name of
    more than three characters, cut at '_' and '-': the words the hostname
    map keeps, see ``SoSHostnameMap.leave_plugin_words()``.
    """
    names = {path.split('/')[1]
             for path in archive.glob_files('sos_commands/*/*')}
    try:
        jam_pumping = archive.latest_manifest()['components']['report'][
            'plugins']
    except (KeyError, TypeError, ValueError):
        jam_pumping = None
    if isinstance(jam_pumping, dict):
        names.update(jam_pumping)
    return names | {word for name in names
                    for word in re.split(r'[_-]', name.lower())
                    if len(word) > 3}


class SoSPrepper():
    """
    A prepper is a way to prepare loaded mappings with selected items within
    an sos report prior to beginning the full obfuscation routine.

    This was previously handled directly within archives, however this is a bit
    cumbersome and doesn't allow for all the flexibility we could use in this
    effort.

    Preppers are separated from parsers but will leverage them in order to feed
    parser-matched strings from files highlighted by a Prepper() to the
    appropriate mapping for initial obfuscation.

    Preppers may specify their own priority in order to influence the order in
    which mappings are prepped. Further, Preppers have two ways to prepare
    the maps - either by generating a list of filenames or via directly pulling
    content out of select files without the assistance of a parser. A lower
    priority value means the prepper should run sooner than those with higher
    values.

    For the former approach, `Prepper._get_$parser_file_list()` should be used
    and should yield filenames that exist in target archives. For the latter,
    the `Prepper._get_items_for_$map()` should be used.

    Finally, a `regex_items` dict is available for storing individual regex
    items for parsers that rely on them. These items will be added after all
    files and other individual items are handled. This dict has keys set to
    parser kinds, and the values are sets of items, made on first use, so
    preppers should add to them like so:

        self.regex_items['hostname'].add('myhostname')

    A parser's kind, the `$parser` and `$map` above, is its `map_file_key`
    without '_map', 'hostname' for the hostname map's, see
    `sos.cleaner.engine.prep.parser_kind()`. A prepper that gives items
    for a kind no parser has, in any of the dicts it gives or by a method's
    name, is a TypeError.

    Of the items a prepper gives a map, those in its set of `domains` are
    domains, which the map loads whole rather than as names in a domain,
    see `item_kinds()`:

        self.domains['hostname'].add('example.com')
    """

    name = 'Undefined'
    priority = 100
    skip_list = []
    audit_logs_re = None
    # the kind, see SoSMap.add_item(), of the items get_audit_items() gives,
    # or None for plain items
    audit_kind = None
    sssd_conf_patterns = [
        'etc/sssd/sssd.conf*',
        'etc/sssd/conf.d/*'
    ]

    def __init__(self, options):
        self.regex_items = defaultdict(set)
        self.domains = defaultdict(set)
        # what the user is to be told of the archives read
        self.warnings = []
        self.opts = options
        self.soslog = logging.getLogger('sos')
        self.ui_log = logging.getLogger('sos_ui')

    def _fmt_log_msg(self, msg):
        return f"[prepper:{self.name}] {msg}"

    def log_debug(self, msg):
        self.soslog.debug(self._fmt_log_msg(msg))

    def log_info(self, msg):
        self.soslog.info(self._fmt_log_msg(msg))

    def log_error(self, msg):
        self.soslog.error(self._fmt_log_msg(msg))

    def get_parser_file_list(self, parser, archive):
        """
        Helper that calls the appropriate Prepper method for the specified
        parser. This allows Preppers to be able to provide items for multiple
        types of parsers without needing to handle repetitious logic to
        determine which parser we're interested within each individual call.

        The convention to use is to define `_get_$parser_file_list()` methods
        within Preppers, e.g. `_get_hostname_file_list()` would be used to
        provide filenames for the hostname parser. If such a method is not
        defined within a Prepper for a given parser, we handle that here so
        that individual Preppers do not need to.

        :param parser: The kind of the parser to get a file list for
        :type parser:  ``str``

        :param archive: The archive we are operating on currently for the
                        specified parser
        :type archive:  ``SoSObfuscationArchive``

        :returns: A list of filenames within the archive to prep with
        :rtype: ``list``
        """
        _check = f"_get_{parser}_file_list"
        if hasattr(self, _check):
            return getattr(self, _check)(archive)
        return []

    @staticmethod
    def glob_archive(archive, patterns):
        """The files of ``archive`` that any of the glob ``patterns`` match,
        relative to its root, whether or not it is extracted: a node of a
        sos collect archive is prepped from its tarball. An archive that
        cannot list its files has none.

        :rtype: ``set`` of ``str``
        """
        lister = getattr(archive, 'glob_files', None)
        if lister is None:
            return set()
        return {path for pattern in patterns for path in lister(pattern)}

    def _get_conf_files(self, archive):
        return self.glob_archive(archive, self.sssd_conf_patterns)

    def _sssd_values(self, archive, keys):
        """The value of each setting in the archive's sssd configuration
        whose key, in any case, is one of ``keys``, in file and line order.
        Settings that are commented out are read too.
        """
        for path in sorted(self._get_conf_files(archive)):
            content = archive.get_file_content(path)
            if not content:
                continue
            for line in content.splitlines():
                line = line.lstrip()
                # a setting commented out, such as
                # "#ad_server = gibson.example.com", can still name hosts
                # and users, so its comment markers are stripped
                while line.startswith(('#', ';')):
                    line = line[1:].lstrip()
                # an inline comment after a setting is unlikely to hold
                # sensitive data and may be unstructured, so it is dropped
                line = line.split('#', 1)[0].split(';', 1)[0].strip()
                if not line or line.startswith('[') or '=' not in line:
                    continue
                key, value = [x.strip() for x in line.split('=', 1)]
                if key.lower() in keys:
                    yield value

    def item_kinds(self, parser):
        """The kind of each item this prepper gives the map of ``parser``
        that is not a plain item, see ``SoSMap.add_item()``: 'domain' for
        those in its set of ``domains``.

        :param parser: The kind of the parser the items are for
        :type parser:  ``str``

        :rtype:     ``{item: kind}``
        """
        return {item: 'domain' for item in self.domains.get(parser, ())}

    def kept_items(self):
        """The items, in lower case, the map of each kind is to give no
        value and keep as written, see ``SoSMap.keep()``. The base prepper
        keeps none.

        :rtype:     ``{parser kind: set}``
        """
        return {}

    def node_items(self, names):  # pylint: disable=unused-argument
        """The items, and the regex items, for the map of each kind, of
        ``names``, those a collect gives its nodes, see
        ``SoSCollectorArchive.node_names()``: a node left out is prepped
        from nothing else. The base prepper gives none.

        :rtype:     ``{parser kind: (list, set)}``
        """
        return {}

    def get_audit_items(self, line):
        """The items one line of the audit log gives this prepper's map:
        every match of ``audit_logs_re`` that ``skip_list`` does not name.
        Preppers that need more of the line than a match override this.

        :param line:    A record of var/log/audit/audit.log
        :type line:     ``str``

        :returns:       The items, in the order found
        :rtype:         ``list``
        """
        return [item for item in re.findall(self.audit_logs_re, line)
                if item not in self.skip_list]

    def sort_items(self, mapping, items):  # pylint: disable=unused-argument
        """
        Order the items a prepper produced for a map before they are seeded.
        Seeding order decides which counter-based fake value each item gets,
        so the default is a plain sort, which does not depend on set
        iteration order. Preppers may override this to pin particular items
        to the front.

        :param mapping: The kind of the parser the items are for
        :type mapping:  ``str``

        :param items:   The items returned by `get_items_for_map()`
        :type items:    ``list`` or ``set``

        :returns: The items in seeding order
        :rtype:   ``list``
        """
        return sorted(items)

    def get_items_for_map(self, mapping, archive):
        """
        Similar to `get_parser_file_list()`, a helper for calling the specific
        method for generating items for the given `map`. This allows Preppers
        to be able to provide items for multiple types of maps, without the
        need to handle repetitious logic to determine which parser we're
        interested in within each individual call.

        :param mapping: The kind of the parser to get items for
        :type mapping:  ``str``

        :param archive: The archive we are operating on currently for the
                        specified parser
        :type archive:  ``SoSObfuscationArchive``

        :returns: A list of distinct items to obfuscate without using a parser
        :rtype:   ``list``
        """
        _check = f"_get_items_for_{mapping}"
        if hasattr(self, _check):
            return getattr(self, _check)(archive)
        return []

# vim: set et ts=4 sw=4 :
