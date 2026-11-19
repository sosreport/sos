# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.mappings import ESCAPE_END, SoSMap

# the domains of vendors and public projects, whose hosts a report names as
# any report would: the preppers seed none, and a name under one is never
# taken for a host's for being under a domain of one label
VENDOR_DOMAINS = (
    'almalinux.org',
    'canonical.com',
    'centos.org',
    'debian.org',
    'fedoraproject.org',
    # Google Cloud's own services, as its metadata server
    'google.internal',
    'opensuse.org',
    'oracle.com',
    'redhat.com',
    'redhat.io',
    'rockylinux.org',
    'suse.com',
    'ubuntu.com',
)


def _is_domain(item, kind=None):
    """Whether a candidate is taken as a domain: one of two labels, or one
    a wildcard stands under, see ``SoSHostnameParser.match_kind()``"""
    return kind == 'wildcard' or item.count('.') == 1


def _not_domain(item, kind=None):
    return not _is_domain(item, kind)


class SoSHostnameMap(SoSMap):
    """Mapping store for hostnames and domain names

    Hostnames are obfuscated using an incrementing counter based on the total
    number of hosts matched regardless of domain name.

    Domain names are obfuscated based on the host's hostname, plus any user
    defined domains passed in by the `--domains` options.

    Domains are obfuscated as whole units, meaning the domains 'example.com'
    and 'host.foo.example.com' will be separately obfuscated with no relation
    for example as 'obfuscatedomdain1.com' and 'obfuscatedomain2.com'.

    Top-level domains are left untouched.
    """

    ignore_matches = [
        'localhost$',
        '.*localdomain.*',
        r'^com\..*'
    ]

    # Service prefixes. As a short name, or as the first label of a name
    # such as 'ldap.example.com', one of these names a service rather than
    # a host, so it is kept as written and only the rest of the name is
    # obfuscated: as the value the rest already has, so that
    # 'www.myhost.example.com' reads as the web name of 'myhost', or else
    # with the rest as a domain. Obfuscating the word itself would also
    # replace it wherever it appears. A host whose own short name is one of
    # these keeps that short name. 'localhost', which names no host of its
    # own, is kept the same way.
    skip_keys = [
        'www',
        'api',
        'ldap',
        'ldaps',
        'localhost',
    ]

    # Words a file is named by before the host it holds, as in the
    # 'messages-myhost.example.com' of a remote syslog. In a file or
    # directory name, one of these at the start of a name, as a whole word
    # followed by '-', '_' or '.', is kept as written and the rest is
    # obfuscated as a name of its own. File content is not affected.
    filename_prefixes = [
        'messages',
    ]

    # Ordinary words that hosts are often named after. The short name of
    # a host is replaced wherever it stands alone, as in a log line or a
    # shell prompt, so a 'time.example.com' found in a file would have the
    # word 'time' replaced in every 'real-time' and 'time_t' of the report.
    # For a name on this list only the full name is replaced, unless the
    # preppers found it to be a host of the report itself, see
    # mark_known(): where the reporting host is called 'mail', that word
    # at the start of its log lines is its name. A word missing here is
    # replaced as any other short name is; one of three characters or
    # fewer is left alone already.
    common_words = frozenset((
        'admin', 'ansible', 'apps', 'auth', 'backup', 'build', 'cache',
        'client', 'cluster', 'console', 'data', 'database', 'demo',
        'directory', 'docker', 'files', 'firewall', 'gateway', 'gitlab',
        'grafana', 'home', 'host', 'imap', 'jenkins', 'kerberos', 'kernel',
        'kibana', 'login', 'logs', 'mail', 'master', 'metadata', 'mirror',
        'monitor', 'nagios', 'nexus', 'node', 'office', 'portal', 'print',
        'printer', 'prod', 'proxy', 'puppet', 'registry', 'repo', 'router',
        'satellite', 'server', 'services', 'share', 'smtp', 'stage',
        'staging', 'storage', 'syslog', 'test', 'time', 'user', 'vault',
        'wiki', 'zabbix',
    ))

    # Words sos itself writes in the paths of common reports, as the
    # 'system' of usr/lib/systemd/system and the 'audit' of
    # var/log/audit/audit.log, that sites also name hosts by. One is kept
    # as a common word is: a single host called 'system' would otherwise
    # rename every file under usr/lib/systemd/system. A word goes here
    # when it is a whole word of the fixed paths sos writes for common
    # reports, plausible as a host's short name, longer than three
    # characters, and replacing it would rename paths. The words of the
    # names of the plugins that ran are kept the same way, see
    # leave_plugin_words().
    path_words = frozenset((
        'audit', 'boot', 'compute', 'config', 'controller', 'journal',
        'network', 'secure', 'security', 'status', 'system', 'worker',
    ))

    # single labels no site's own domain is: public and reserved top-level
    # domains, of which every country's has two letters, see add_domain()
    public_labels = frozenset((
        'arpa', 'biz', 'com', 'edu', 'gov', 'info', 'int', 'local',
        'localdomain', 'localhost', 'mil', 'net', 'org'))
    _label_re = re.compile(r'[a-z][a-z0-9-]*[a-z0-9]')

    ignore_short_items = True
    match_full_words_only = True
    # short names are found by token lookup rather than by running one
    # compiled regex per known host over every line; the per-item loop
    # made the parser linear in the number of hosts and dominated the
    # wall-clock on archives with thousands of them
    use_token_lookup = True
    # after the addresses: domains first, then the rest by length, so that
    # a name precedes every longer name holding it
    allocation_steps = ((50, _is_domain, None), (60, _not_domain, len))

    def __init__(self, *args, **kwargs):
        # per-instance state; as class attributes these were shared by
        # every map in the process and leaked domains between instances
        self.host_count = 0
        self.domain_count = 0
        self._domains = {}
        # top-level domains each loaded domain has been seen with
        self._domain_tlds = {}
        self.hosts = {}
        # short names the preppers found to be hosts of the report itself
        self._known_names = set()
        # the words of the names of the plugins that ran for the report,
        # see leave_plugin_words()
        self._plugin_words = frozenset()
        # the short names left as written where they stand alone for being
        # such a word, a common word or a word of sos's paths
        self._word_held = set()
        # set by add_domain() while it gives a domain its value
        self._loading_domain = False
        # domains of one label, as 'lan' in resolv.conf's 'search lan'
        self._single_labels = set()
        # each key in lower case, to the key: names are looked up in any
        # case, and those a mapping file has in another are found too
        self._lowered = {}
        # short names with a value but no key, as only audit records gave
        # them, see add_item(); and whether add_item() takes such a name
        self._held = set()
        self._from_audit = False
        super().__init__(*args, **kwargs)

    def insert_to_dataset(self, item, value):
        super().insert_to_dataset(item, value)
        self._lowered.setdefault(item.lower(), item)

    def add(self, item):
        """Give ``item`` a value, stored under its lower case form, so that
        one value serves it in every case and the case it is first seen in
        does not decide what is stored, see ``known()``. A domain written
        as a DN is stored in its dotted form only.
        """
        value = self.known(item)
        if value is not None:
            if self._held:
                self._seen(item)
            return value
        labels = self._dn_labels(item)
        if labels is not None:
            self.add_domain('.'.join(labels))
            value = self.known(item)
            return item if value is None else value
        lowered = item.lower()
        value = super().add(lowered)
        if value == lowered:
            return item
        return self._in_case_of(item, value)

    @staticmethod
    def _in_case_of(item, value):
        """``value`` written in upper case where ``item``, a name with a
        domain, is, and in lower case otherwise. A short name has its
        value in every case.
        """
        if '.' in item and item.isupper():
            return value.upper()
        return value.lower()

    def add_item(self, item, kind=None):
        """A domain is loaded whole, see ``add_domain()``, and a name a
        wildcard stands under is a domain too, see ``add_wildcard()``.

        A name from an audit record, as a login's 'hostname=', is given its
        value, but its short name is given no key, so it is not replaced
        where it stands alone: the reverse DNS of an internet scanner, as
        'static.<address>.clients.example.net', made 'static' a host's word.
        The short name keeps its value, and is given its key where a name
        that holds it is met anywhere else, see ``_seen()``.
        """
        if kind == 'domain':
            return self.add_domain(item)
        if kind == 'wildcard':
            return self.add_wildcard(item)
        if kind == 'audit':
            self._from_audit = True
            try:
                return self.add(item)
            finally:
                self._from_audit = False
        return super().add_item(item, kind)

    def held_back(self, item):
        """The short name of ``item``, a name or a short name, where it has
        a value but no key, see ``add_item()``, and would be given one;
        otherwise None.
        """
        short = item.lower().split('.')[0]
        if short in self._held and not self.ignore_item(short):
            return short
        return None

    def _seen(self, item):
        """Give the short name of ``item``, a name met elsewhere than in an
        audit record, its key, if an audit record held it back.
        """
        if self._from_audit or self._frozen:
            return
        joey = self.held_back(item)
        if joey is not None:
            self._held.discard(joey)
            self.add(joey)

    def add_wildcard(self, name):
        """Give ``name``, which a wildcard stands under, as
        'apps.example.com' in '*.apps.example.com', its value as a domain,
        so that the wildcard and the hosts under the name are written under
        it. A name of a host is still one: its first label is made a host's
        short name, as for any name in a domain, so that 'razorblade'
        alone in a log is replaced where 'razorblade.example.com' has a
        wildcard under it.

        :returns:   Its value
        :rtype:     ``str``
        """
        labels = name.lower().split('.')
        new = self.known(name) is None and \
            '.'.join(labels[:-1]) not in self._domains
        value = self.add_domain(name)
        if new and len(labels) > 2 and len(labels[0]) > 2:
            self.sanitize_short_name(labels[0])
        return value

    def add_domain(self, domain):
        """Give ``domain``, a domain the report's configuration names, its
        value as a domain: loaded whole, under one counter, so that no
        label of it is taken for a host's name and nothing above it is
        loaded. Under 'cloud.example.com' loaded so, 'cloud' is no host
        word, and under 'ellingson.co.uk', 'co.uk' is no domain.

        :param domain:  The domain, in any case
        :type domain:   ``str``

        A domain of one label, as 'lan', has no value: it is kept, as a
        top-level domain is, and a name of two labels under it, as
        'razorblade.lan', is a host's, 'host3.lan', whose short name is
        replaced as any other host's. The word alone is not replaced, nor
        a name under it that a setting is, as Java's 'java.home=', or that
        a file name holds, as 'razorblade.lan.bak', nor one under a vendor
        domain, as 'metadata.google.internal'. It is saved in the mapping
        file, see ``export_section()``.

        :returns:       Its value, or ``domain`` when it has no two labels
        :rtype:         ``str``
        """
        domain = domain.rstrip('.')
        if '.' not in domain:
            label = domain.lower()
            if len(label) > 2 and self._label_re.fullmatch(label) and \
                    label not in self.public_labels:
                self._single_labels.add(label)
            return domain
        if '' in domain.split('.'):
            return domain
        self._loading_domain = True
        try:
            return self.add(domain.lower())
        finally:
            self._loading_domain = False

    def known(self, item):
        """The value of ``item`` in any case, see ``_in_case_of()``:
        'CORP.INITECH.COM' gets the value of 'corp.initech.com'. A domain
        written as an LDAP DN gets the value of its dotted form, written as
        a DN.
        """
        labels = self._dn_labels(item)
        if labels is not None:
            value = self.known('.'.join(labels))
            return None if value is None else self._as_dn(item, value)
        value = self.dataset.get(item)
        if value is None:
            key = self._lowered.get(item.lower())
            if key is None:
                return None
            value = self._in_case_of(item, self.dataset[key])
        return value

    # one component of a domain written as an LDAP DN, as 'dc=initech'
    _dn_part_re = re.compile(r'dc=([a-z0-9-]+)', re.I)
    _dn_sep_re = re.compile(r'\s*,\s*')

    def _dn_labels(self, item):
        """The labels of the domain ``item`` writes as the components of
        an LDAP DN, as 'dc=ad,dc=initech,dc=com' does, else None.
        """
        if ',' not in item:
            return None
        parts = self._dn_sep_re.split(item)
        matches = [self._dn_part_re.fullmatch(part) for part in parts]
        if not all(matches):
            return None
        return [match.group(1) for match in matches]

    def _as_dn(self, item, value):
        """``value``, a domain or a name in one, written as ``item`` writes
        its domain as a DN: label by label, with its attribute and its
        separator.
        """
        sep = self._dn_sep_re.search(item).group()
        return sep.join(f"{item[:3]}{label}" for label in value.split('.'))

    def _loaded_dn(self, item):
        """Whether ``item`` writes, as a DN, a loaded domain or one under
        it, which a DN found in a file is given a value for.
        """
        labels = self._dn_labels(item)
        return labels is not None and \
            self.domain_name_in_loaded_domains('.'.join(labels).lower())

    def mark_known(self, items):
        for item in items:
            self._known_names.add(item.lower())

    def add_regex_item(self, item):
        """A common word, a word of sos's own paths or one of the name of
        a plugin that ran is not replaced wherever it stands for having
        been the first label of a name, see ``common_words``,
        ``path_words`` and ``leave_plugin_words()``, but where the line
        holds its full name too, see ``held_with_full_name()``.
        """
        zerocool = item.lower()
        if (zerocool in self.common_words or
                zerocool in self.path_words or
                zerocool in self._plugin_words) and \
                zerocool not in self._known_names:
            self._word_held.add(zerocool)
            return
        super().add_regex_item(item)

    def leave_plugin_words(self, plugins):
        """Keep as words, see ``add_regex_item()``, the words of
        ``plugins``, the names of the plugins that ran for the report, or
        for any report of a collect: their files and commands put those
        words in the report's paths, as samba's do 'samba'. A name is cut
        at '_' and '-', as 'openstack_nova' gives 'nova'.

        :returns:   Every short name kept as a word so far
        :rtype:     ``set``
        """
        words = {word for plugin in plugins
                 for word in re.split(r'[_-]', plugin.lower())
                 if len(word) > 3}
        self._plugin_words = frozenset(words)
        left = {item for item in self._regexes_made
                if item in words and item not in self._known_names}
        if left:
            self._regexes_made -= left
            self.generate_compiled_regexes()
            self._word_held |= left
        return set(self._word_held)

    def held_with_full_name(self, line):
        """The short names kept as words, see ``add_regex_item()``, of
        which ``line`` holds the full name too, as an /etc/hosts or a
        known_hosts line does: there the word is the host's name.
        """
        if not self._word_held:
            return []
        lowered = line.lower()
        return sorted(
            word for word in self._word_held
            if f"{word}." in lowered and any(
                name in self._lowered
                for name in re.findall(
                    rf'(?<![\w.-]){re.escape(word)}\.[a-z0-9.-]*[a-z0-9]',
                    lowered)))

    def get_regex_fullword(self, item):
        """Override to use negative lookahead instead of positive lookahead,
        while respecting strict_tokenisation for the lookbehind."""
        item = rf'(?:{item})'

        if self.strict_tokenisation:
            # Enhanced word boundary: also split on escape sequences
            # Reuse strict lookbehind from base class _apply_word_boundaries
            lookbehind = (r'(?:(?<=%[0-9a-fA-F]{2})|(?<=#[0-9]{3})|'
                          rf'(?<=[\[0-9;][0-9]m)|{ESCAPE_END}|'
                          r'(?<![a-z0-9]))')
            # Use negative lookahead (hostname-specific) to ensure we don't
            # match partial hostnames, stricter than base class
            lookahead = r'(?![a-z0-9])'
            return rf'{lookbehind}{item}{lookahead}'
        # Original hostname behavior: negative lookahead on both sides, or
        # an escape's end before it, see ESCAPE_END
        return rf'(?:(?<![a-z0-9])|{ESCAPE_END}){item}(?![a-z0-9])'

    # what a name is written with in place of its dots: as a file or
    # resource name, 'gibson_example_com' or 'gibson-example-com', and
    # escaped in a pattern, 'gibson\.example\.com'
    joined_separators = ('_', '-', '\\.')

    def make_lookup_tables(self):
        """Make the tables ``known_forms()`` and ``underscore_names()``
        look names up in now, see ``SoSCleanerParser.prepare_lookups()``.
        """
        for sep in self.joined_separators:
            self._joined_values(sep)
        self._reversed_domains()
        self.underscore_names()

    def known_forms(self, line):
        """The ``(start, end, value)`` of each name and domain the map
        knows that ``line`` writes in another form, by lookup alone: with
        '_' or '-' in place of each '.', as in 'gibson_acme_com', or
        escaped, as in 'gibson\\.acme\\.com', the longest one that a run
        of labels joined so ends in; and a domain written from its
        top-level domain, as 'com.acme' in a Java package's name.
        """
        found = []
        for sep in self.joined_separators:
            if sep not in line:
                continue
            pattern, table, gate = self._joined_values(sep)
            if pattern is None or not gate.search(line):
                continue
            for blade in pattern.finditer(line):
                labels = blade.group().split(sep)
                start = blade.start()
                for first in range(len(labels) - 1):
                    value = table.get(sep.join(labels[first:]).lower())
                    if value is not None:
                        found.append((start, blade.end(), value))
                        break
                    start += len(labels[first]) + len(sep)
        if '.' in line:
            pattern, table = self._reversed_domains()
            if pattern is not None:
                found.extend((match.start(), match.end(),
                              table[match.group().lower()])
                             for match in pattern.finditer(line))
        return found

    def _joined_values(self, sep):
        """The names and domains the map knows as they are written with
        ``sep`` in place of each '.', in lower case, real to fake; a
        pattern for a run of labels joined so that ends in one of their
        top-level domains; and one for a separator before such a domain,
        which a line must hold for the first to be run on it. The patterns
        are None where the map knows no name.

        :rtype: ``tuple``, ``(re.Pattern, dict, re.Pattern)``
        """
        return self.lookup_table(f'joined{sep}',
                                 lambda: self._joined_table(sep))

    def _joined_table(self, sep):
        table = {}
        tlds = set()
        for real, fake in self.dataset.items():
            if '.' in real:
                table.setdefault(real.lower().replace('.', sep),
                                 fake.replace('.', sep))
                tlds.add(re.escape(real.rsplit('.', 1)[1].lower()))
        if not table:
            return None, table, None
        # a label of a name joined with '-' holds none
        label = '[0-9a-z]' if sep == '-' else '[0-9a-z-]'
        tlds = '|'.join(sorted(tlds))
        sep = re.escape(sep)
        return (re.compile(rf'(?<!{label})(?:{label}+{sep})+(?:{tlds})'
                           rf'(?!{label})', re.I),
                table,
                re.compile(rf'{sep}(?:{tlds})(?!{label})', re.I))

    def _reversed_domains(self):
        """The domains the map knows written label by label from the
        top-level domain, as a Java package or an iSCSI name writes them:
        'com.ellingson' for 'ellingson.com', real to fake in lower case,
        and a pattern for them; None for the pattern where there are none.

        :rtype: ``tuple``, ``(re.Pattern, dict)``
        """
        return self.lookup_table('reversed', self._reversed_table)

    def _reversed_table(self):
        table = {}
        for dname, tlds in self._domain_tlds.items():
            for tld in tlds:
                fake = self.dataset.get(f"{dname}.{tld}")
                if fake is not None:
                    table['.'.join(reversed(f"{dname}.{tld}".split('.')))] = \
                        '.'.join(reversed(fake.split('.')))
        if not table:
            return None, table
        names = '|'.join(map(re.escape, sorted(table, key=len, reverse=True)))
        return re.compile(rf'(?<![0-9a-z-])(?:{names})(?![0-9a-z-])',
                          re.I), table

    def underscore_names(self):
        """A pattern for the names the map knows that hold a '_', as
        'gibson_01.example.com', in any case, the name being group 1: the
        parser's own pattern takes a '_' for a separator, and would find
        '01.example.com' in it. None where there are none.

        :rtype: ``re.Pattern``
        """
        return self.lookup_table('underscore', self._underscore_pattern)

    def _underscore_pattern(self):
        names = sorted({key.lower() for key in self.dataset if '_' in key},
                       key=len, reverse=True)
        if not names:
            return None
        # after a word and a '_' too, as the parser's pattern takes one
        names = '|'.join(map(re.escape, names))
        return re.compile(rf'(?:(?<![\w.-])|(?<=[0-9a-z]_))({names})(?![\w-])',
                          re.I)

    _host_re = re.compile(r'^host(\d+)$')
    # the value of a host's name, as against a domain's
    _host_value_re = re.compile(r'(?:host\d+|unknown)\.')
    _domain_re = re.compile(r'^obfuscateddomain(\d+)')
    # a domain entry's value: obfuscateddomainN.tld
    _domain_value_re = re.compile(r'^(obfuscateddomain\d+)\.([^.]+)$')
    # an FQDN entry's value: hostN, 'unknown' or a short name kept as
    # written, then the domain's value
    _fqdn_value_re = re.compile(
        rf'^(host\d+|unknown|{"|".join(map(re.escape, skip_keys))})'
        r'\.(obfuscateddomain\d+)\.([^.]+)$')
    _filename_prefix_re = re.compile(
        rf'^(?:{"|".join(map(re.escape, filename_prefixes))})[-_.]'
        r'(?=[a-z0-9])', re.I)

    def load_config(self, entries, section=None):
        """Rebuild the hosts, domains, top-level domains and counters from the
        mapping file section, so that names under a loaded domain are found
        and the counters continue where the file left them.
        """
        for label in (section or {}).get('single_labels', []):
            self.add_domain(label)
        for item, value in entries.items():
            self.insert_to_dataset(item, value)
            self._learn_entry(item.lower(), value.lower())
        # a host that only names give, as when audit records held its short
        # name back, see add_item()
        self._held = {short for short in self.hosts
                      if short not in self._lowered}
        self.set_initial_counts()

    def export_section(self):
        """The section, with the domains of one label the map holds, which
        no entry gives: those of the names under them are their hosts'.
        """
        section = super().export_section()
        if self._single_labels:
            section['single_labels'] = sorted(self._single_labels)
        return section

    def _learn_entry(self, item, value):
        labels = item.split('.')
        if len(labels) == 1:
            if self._host_re.match(value):
                self.hosts[item] = value
            return
        if len(labels) == 2 and value.endswith(f".{labels[1]}") and \
                self._host_value_re.match(value):
            # a host under a domain of one label
            self._single_labels.add(labels[1])
            if self._host_re.match(value.split('.')[0]):
                self.hosts[labels[0]] = value.split('.')[0]
            return
        match = self._domain_value_re.match(value)
        if match:
            self._learn_domain('.'.join(labels[:-1]), labels[-1],
                               match.group(1))
            return
        match = self._fqdn_value_re.match(value)
        if match:
            if self._host_re.match(match.group(1)):
                self.hosts[labels[0]] = match.group(1)
            self._learn_domain('.'.join(labels[1:-1]), labels[-1],
                               match.group(2))

    def _learn_domain(self, dname, tld, ob_domain):
        self._domains[dname] = ob_domain
        self._domain_tlds.setdefault(dname, set()).add(tld)

    def set_initial_counts(self):
        """Set the initial counter for host and domain obfuscation numbers
        based on what is already present in the mapping.
        """
        host_max = max((int(m.group(1)) for m in
                        (self._host_re.match(v) for v in self.hosts.values())
                        if m), default=None)
        if host_max is not None:
            self.host_count = max(self.host_count, host_max + 1)

        dom_max = max((int(m.group(1)) for m in
                       (self._domain_re.match(v)
                        for v in self._domains.values())
                       if m), default=None)
        if dom_max is not None:
            self.domain_count = max(self.domain_count, dom_max + 1)

    def domain_name_in_loaded_domains(self, domain):
        """Check if a potential domain is in one of the domains we've loaded
        and should be obfuscated
        """
        if domain in self._domains:
            return True
        if '.' not in domain:
            # don't block on host's shortname
            return domain in self.hosts
        return self._under_loaded_domain(domain)

    def _under_single_label(self, labels, tld):
        """Whether the name of ``labels`` then ``tld``, in lower case, is
        under a loaded domain of one label, see ``add_domain()``, and not
        under a vendor's. 'www.lan' names no host.
        """
        if tld not in self._single_labels or not labels or \
                not all(labels):
            return False
        if len(labels) == 1 and labels[0] in self.skip_keys:
            return False
        return not any(
            '.'.join(labels[start:] + [tld]) in VENDOR_DOMAINS
            for start in range(len(labels)))

    def single_label_name(self, item):
        """Whether ``item``, a match, is no name the map knows and is
        taken for one only for being under a domain of one label, see
        ``add_domain()``.
        """
        _, item, _ = self._strip_edges(item)
        lowered = item.lower()
        if self.known(lowered) is not None or \
                self._under_loaded_domain(lowered, single=False):
            return False
        labels = lowered.split('.')
        return self._under_single_label(labels[:-1], labels[-1])

    def _under_loaded_domain(self, name, single=True):
        """Check if ``name``, in lower case, is a loaded domain or a name
        under one, or, if ``single``, a name under a domain of one label.

        The labels before the last must end, on a label boundary, with a
        loaded domain, so that 'us-acentos.map.gz' does not match a loaded
        'centos.org'. The last label must be a top-level domain that
        domain was seen with: 'chrony.conf.centos.tmpl' is a file name, not
        a host in 'centos.org', and 'org.fedoraproject.Anaconda.Boss' is a
        D-Bus name, not a host in 'fedoraproject.org'.
        """
        labels = name.split('.')
        tld = labels.pop()
        if single and self._under_single_label(labels, tld):
            return True
        return any(tld in self._domain_tlds.get('.'.join(labels[start:]), ())
                   for start in range(len(labels)))

    @staticmethod
    def _strip_edges(item):
        """Split the '.' and '_' a pattern match may carry at either end,
        from word boundary matching, off ``item``.

        :returns:   ``(prefix, item, suffix)``
        :rtype:     ``tuple``
        """
        start = len(item) - len(item.lstrip('._'))
        end = len(item.rstrip('._'))
        if end <= start:
            return item, '', ''
        return item[:start], item[start:end], item[end:]

    def _split_name(self, item):
        """Split ``item`` into the name in a loaded domain it starts with,
        and whatever follows that name, which ``get()`` keeps as written.

        What follows starts with a '.' or a '-'. It is a file extension, as
        in 'gibson.example.com.crt' and 'gibson.example.com.log.gz', or the
        rest of a file or package name, as in 'gibson.example.com-key.pem'
        and 'katello-ca-consumer-gibson.example.com-1.0-3.noarch'. None of
        these ends with a top-level domain, so the loaded domain check
        fails for them as a whole. The longest name that passes it is the
        one taken; a name under a domain of one label is not, as
        'razorblade.lan.bak' would be any file's 'file.lan.bak'.

        :returns:   ``(name, rest)``, or None when ``item`` does not start
                    with a name in a loaded domain
        :rtype:     ``tuple``
        """
        lowered = item.lower()
        if self.domain_name_in_loaded_domains(lowered):
            return item, ''
        # a name under a domain has a dot in it, so it ends after the first
        first_dot = lowered.find('.')
        cut = len(lowered)
        while True:
            cut = max(lowered.rfind('.', 0, cut), lowered.rfind('-', 0, cut))
            if cut <= first_dot:
                return None
            if self._under_loaded_domain(lowered[:cut], single=False):
                return item[:cut], item[cut:]

    def candidate(self, item):
        _, item, _ = self._strip_edges(item)
        if self.known(item) is not None or item.lower() in self._held:
            # what get() gives a key: a short name held back, see add_item()
            return self.held_back(item) if self._held else None
        if self._dn_labels(item) is not None:
            return item.lower() if self._loaded_dn(item) else None
        split = self._split_name(item)
        if split is None or self.known(split[0]) is not None:
            return None
        return split[0].lower()

    def _split_name_prefix(self, item):
        """Split a word of ``filename_prefixes`` and its separator off the
        start of ``item``, a match in a file or directory name.

        :returns:   ``(word and separator, rest)``, the first '' when
                    ``item`` does not start with such a word
        :rtype:     ``tuple``
        """
        match = self._filename_prefix_re.match(item)
        if match is None:
            return '', item
        return item[:match.end()], item[match.end():]

    def get_in_name(self, item):
        """``get()`` for a match in a file or directory name: a word of
        ``filename_prefixes`` before the name is kept as written.
        """
        prefix, item, suffix = self._strip_edges(item)
        word, item = self._split_name_prefix(item)
        return prefix + word + self.get(item) + suffix

    def candidate_in_name(self, item):
        """``candidate()`` for a match in a file or directory name."""
        _, item, _ = self._strip_edges(item)
        return self.candidate(self._split_name_prefix(item)[1])

    def get(self, item):
        # The regex pattern match may include a leading and/or trailing '_'
        # character due to the need to use word boundary matching, so we need
        # to strip these from the string during processing, but still keep them
        # in the returned string to not mangle the string replacement in the
        # context of the file or filename
        prefix, item, suffix = self._strip_edges(item)
        value = self.known(item)
        if value is not None:
            if self._held and not self._frozen:
                self._seen(item)
            return prefix + value + suffix
        if item.lower() in self._held:
            self._seen(item)
            value = self.known(item)
            if value is not None:
                return prefix + value + suffix
        if self._dn_labels(item) is not None:
            if self._loaded_dn(item):
                item = super().get(item)
            return prefix + item + suffix
        split = self._split_name(item)
        if split is None:
            # no match => return the original string with optional
            # leading/trailing '.' or '_' characters
            return ''.join([prefix, item, suffix])
        item, rest = split
        # a name that contains a known name, such as 'db-myhost.example.com'
        # or 'www.myhost.example.com', is a name of its own: deriving it from
        # 'myhost.example.com' would leave the rest of it as written
        return prefix + super().get(item) + rest + suffix

    def real_forms(self, item):
        # the name, and the short name it makes a key of
        item = item.lower()
        return (item, item.split('.')[0])

    def sanitize_item(self, item):
        host = item.split('.')
        if len(host) == 1:
            # we have a shortname for a host
            return self.sanitize_short_name(host[0].lower())
        if len(host) == 2 and not self._loading_domain and \
                host[1].lower() in self._single_labels and \
                host[0].lower() not in self._domains:
            # a host under a domain of one label, as 'razorblade.lan'
            if len(host[0]) > 2:
                ob_item = self.sanitize_short_name(host[0].lower())
            else:
                ob_item = 'unknown'
            ob_item = f"{ob_item}.{host[1].lower()}"
        elif len(host) == 2 or self._loading_domain or \
                '.'.join(host[:-1]).lower() in self._domains:
            # a domain, e.g. example.com, or one the configuration names,
            # loaded whole, in this case or another
            ob_item = self.sanitize_domain(host)
        else:
            # we have an FQDN, e.g. foo.example.com
            hostname = host[0]
            domain = host[1:]
            rest = '.'.join(domain)
            known = self.dataset.get(rest) or self.dataset.get(rest.lower())
            if hostname.lower() in self.skip_keys and known:
                # 'www.myhost.example.com' with 'myhost.example.com' known
                # keeps the value of 'myhost.example.com'
                ob_item = f'{hostname.lower()}.{known}'
            elif known and self._host_value_re.match(known.lower()):
                # a name under a host's, as 'smtp.myhost.example.com', is
                # written under that host's value, a common word as it is
                label = hostname.lower()
                if label not in self.common_words:
                    label = self.sanitize_short_name(label)
                ob_item = f'{label}.{known.lower()}'
            else:
                # obfuscate the short name
                if len(hostname) > 2:
                    ob_hostname = self.sanitize_short_name(hostname.lower())
                else:
                    # by best practice it appears the host part of the fqdn
                    # was cut off due to some form of truncating, as such
                    # don't obfuscate short strings that are likely to throw
                    # off obfuscation of unrelated bits and paths
                    ob_hostname = 'unknown'
                ob_domain = self.sanitize_domain(domain)
                ob_item = '.'.join([ob_hostname, ob_domain])
        if all(h.isupper() for h in host):
            ob_item = ob_item.upper()
        return ob_item

    def shared_value(self, value):
        """'unknown' under a domain's value, which every name in the domain
        whose first label is cut short is given, see ``sanitize_item()``.
        """
        return value.lower().startswith('unknown.')

    def sanitize_short_name(self, hostname):
        """Obfuscate the short name of the host with an incremented counter
        based on the total number of obfuscated host names
        """
        if not hostname or hostname in self.skip_keys:
            return hostname
        if hostname in self.dataset:
            return self.dataset[hostname]
        # a host an audit record or a mapping file's name gave its value
        ob_host = self.hosts.get(hostname)
        if ob_host is None:
            while not self.value_free(f"host{self.host_count}"):
                # a real host has this very name
                self.host_count += 1
            ob_host = f"host{self.host_count}"
            self.hosts[hostname] = ob_host
            self.host_count += 1
        if self._from_audit:
            self._held.add(hostname)
            return ob_host
        self._held.discard(hostname)
        self.insert_to_dataset(hostname, ob_host)
        self.add_regex_item(hostname)
        return self.dataset[hostname]

    def sanitize_domain(self, domain):
        """Obfuscate the domainname, broken out into subdomains. Top-level
        domains are ignored.
        """
        for _skip in self.ignore_matches:
            # don't obfuscate vendor domains
            if re.match(_skip, '.'.join(domain)):
                return '.'.join(domain)
        top_domain = domain[-1].lower()
        dname = '.'.join(domain[0:-1]).lower()
        ob_domain = self._new_obfuscated_domain(dname)
        self._domain_tlds.setdefault(dname, set()).add(top_domain)
        ob_domain = '.'.join([ob_domain, top_domain])
        if '.'.join(domain) not in self.dataset:
            # 'myhost.example.com' allocated as a host before
            # 'www.myhost.example.com' keeps its value
            self.insert_to_dataset('.'.join(domain), ob_domain)
        return ob_domain

    def _new_obfuscated_domain(self, dname):
        """Generate an obfuscated domain for each subdomain name given
        """
        if dname not in self._domains:
            self._domains[dname] = f"obfuscateddomain{self.domain_count}"
            self.domain_count += 1
        return self._domains[dname]
