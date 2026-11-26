# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import itertools
import re

from sos.cleaner.mappings import (BASIC_SPLIT, ESCAPE_END, WORD_VALUE,
                                  LineTokens, SoSMap)

# second-level labels under a country's domain, as in ellingson.co.uk: the
# organization's own domain then has three labels, not two
COUNTRY_SECOND_LEVELS = frozenset((
    'ac', 'co', 'com', 'edu', 'go', 'gob', 'gouv', 'gov', 'govt', 'gv', 'ltd',
    'me', 'mil', 'ne', 'net', 'nhs', 'nom', 'or', 'org', 'plc', 'police',
    'sch'))

# the public top-level domains whose names are not a country's two letters
PUBLIC_TLDS = frozenset((
    'arpa', 'biz', 'com', 'edu', 'gov', 'info', 'int', 'mil', 'net', 'org'))

# the domains of vendors and public projects, whose hosts a report names as
# any report would: the configuration files read for domains seed none,
# though the host's own name, /etc/hosts and --domains do, see
# HostnamePrepper, and a name under one is never taken for a host's for
# being under a domain of one label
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

# the key of a kernel setting, as sysctl writes it and a file of
# /etc/sysctl.d sets it: 'net.core.somaxconn = 4096'. Its first labels
# under net. or dev. name a part of the kernel, not a domain written from
# its top-level domain, though core.net or raid.dev may be a domain
_SYSCTL_KEY = re.compile(
    r'\s*-?((?:net\.(?:core|ipv4|ipv6|unix|netfilter|bridge|mptcp|sctp|'
    r'vrf|xfrm|mpls|tipc|rds|smc|can|llc|phonet)|dev\.(?:raid|cdrom|tty|'
    r'scsi|hpet|parport))\.[\w.-]+)\s*=')


def _is_domain(item, kind=None):
    """Whether a candidate is taken as a domain: one of two labels, or one
    a wildcard stands under, see ``SoSHostnameParser.match_kind()``"""
    return kind == 'wildcard' or item.count('.') == 1


def _not_domain(item, kind=None):
    return not _is_domain(item, kind)


def _may_write(line, words):
    """Whether ``line`` may write one of ``words``, given in lower case,
    in any case that re.I matches: not where the line is ASCII, so that
    re.I matches no other letter for one of theirs, and none of them is in
    it in lower case. ``words`` is None where one of them is not ASCII."""
    if words is None or not line.isascii():
        return True
    lowered = line.lower()
    return any(word in lowered for word in words)


_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')


def _ipv6_group(line, start, end):
    """Whether ``line[start:end]``, a name, is a group of an IPv6 address
    ``line`` writes, as 'dc01' in '2a02:c7f:77:20::dc01': a host named in
    hex digits, as an address's interface ID often is. The IPv6 parser
    replaces the address whole, and would not find it with a host's value
    in it. 'dc01:8080' is no address, and its name is replaced.
    """
    if not _HEX_DIGITS.issuperset(line[start:end]):
        return False
    phantom = _HEX_DIGITS | {':', '.'}
    while start and line[start - 1] in phantom:
        start -= 1
    while end < len(line) and line[end] in phantom:
        end += 1
    written = line[start:end].rstrip('.')
    if written.startswith(':') and not written.startswith('::'):
        written = written[1:]
    if written.endswith(':') and not written.endswith('::'):
        written = written[:-1]
    if ':' not in written:
        return False
    try:
        ipaddress.IPv6Address(written)
    except ValueError:
        return False
    return True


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
        'client', 'cluster', 'console', 'corp', 'data', 'database', 'demo',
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
        'audit', 'boot', 'cloud', 'compute', 'config', 'controller', 'group',
        'journal', 'linux', 'local', 'network', 'secure', 'security',
        'shell', 'status', 'system', 'worker',
        # of sos_commands/, sos_reports/ and sos_strings/, which a second
        # run and support tools look for by name
        'commands', 'reports', 'strings',
        # systemd's unit types, as of basic.target.wants
        'automount', 'device', 'mount', 'path', 'scope', 'service', 'slice',
        'socket', 'swap', 'target', 'timer',
    ))

    # labels a site's domain is often named by that are no organization's
    # name, as 'example' of 'example.com' or 'corp' of 'corp.ellingson.com',
    # the names RFC 6762 lists for private use, as 'lan', and OpenStack's
    # defaults, as 'novalocal': kept as common words are, see
    # _add_organization()
    generic_labels = frozenset((
        'cloud', 'company', 'corp', 'corporate', 'devel', 'domain',
        'example', 'global', 'group', 'home', 'internal', 'intra',
        'intranet', 'labs', 'lan', 'local', 'localdomain', 'novalocal',
        'online', 'openstacklocal', 'private', 'site', 'world'))
    # the labels of vendors' and public projects' domains, which a report
    # names as the vendor or project, as dmidecode's 'Microsoft Corporation'
    # or 'snd_hda_intel', and some sites' domains are under, as Azure's
    # 'internal.cloudapp.net': kept as generic labels are. Unlike
    # VENDOR_DOMAINS, names under them are still a site's
    vendor_labels = frozenset((
        'amazon', 'amazonaws', 'apache', 'apple', 'azure', 'broadcom',
        'cisco', 'cloudapp', 'dell', 'github', 'google', 'googleapis',
        'intel', 'lenovo', 'mellanox', 'microsoft', 'mozilla', 'netapp',
        'nvidia', 'python', 'vmware', 'windows'))

    # single labels no site's own domain is: public and reserved top-level
    # domains, of which every country's has two letters, see add_domain()
    public_labels = PUBLIC_TLDS | frozenset(('local', 'localdomain',
                                             'localhost'))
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
        # see leave_plugin_words(), and of its kernel modules, see
        # leave_module_words()
        self._plugin_words = frozenset()
        self._module_words = frozenset()
        # the short names left as written where they stand alone for being
        # such a word, a common word or a word of sos's paths
        self._word_held = set()
        # set by add_domain() while it gives a domain its value
        self._loading_domain = False
        # domains of one label, as 'lan' in resolv.conf's 'search lan'
        self._single_labels = set()
        # the (domain, top-level domain) pairs and domains of one label
        # that another run committed while this one went on, see fold_in()
        self._folded = set()
        # each key in lower case, to the key: names are looked up in any
        # case, and those a mapping file has in another are found too
        self._lowered = {}
        # short names with a value but no key, as only audit records gave
        # them, see add_item(); and whether add_item() takes such a name
        self._held = set()
        self._from_audit = False
        # short names kept as words for having been met only under a
        # domain of one label so far, see sanitize_item(); and whether
        # sanitize_short_name() gives a short name for such a name
        self._label_held = set()
        self._under_label = False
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
            if '.' not in item:
                # a short name given on its own, as /etc/hosts gives one
                self._named_elsewhere(item.lower())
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
        if kind == 'host':
            value = self.add(item)
            self._named_elsewhere(item.lower().split('.')[0])
            return value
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
        value = self.add_domain(name, child=False)
        if new and len(labels) > 2 and len(labels[0]) > 2:
            self.sanitize_short_name(labels[0])
        return value

    def add_domain(self, domain, child=True):
        """Give ``domain``, a domain the report's configuration names, its
        value as a domain: loaded whole, under one counter, so that no
        label of it is taken for a host's name and nothing above it is
        loaded. Under 'cloud.example.com' loaded so, 'cloud' is no host
        word, and under 'ellingson.co.uk', 'co.uk' is no domain.

        :param domain:  The domain, in any case
        :type domain:   ``str``
        :param child:   Whether its first label, under an organization's
                        domain, is a child domain's, see
                        ``_add_child_label()``: a wildcard's is a host's
        :type child:    ``bool``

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
            if self.takes_label(domain):
                self._single_labels.add(domain.lower())
            return domain
        if '' in domain.split('.'):
            return domain
        self._loading_domain = True
        try:
            value = self.add(domain.lower())
        finally:
            self._loading_domain = False
        self._add_organization(domain.lower(), value, child)
        return value

    def _add_organization(self, domain, value, child=True):
        """Give the label of the organization that registered ``domain``,
        a domain loaded whole with ``value``, as 'quintarra' of
        'lab.quintarra.net' or of 'quintarra.co.uk', the first label of
        that organization's domain's value, or of ``value``, or where a
        child domain's label holds that, see ``_add_child_label()``, a
        domain's value of its own, as the domain will be given: it is then
        replaced alone where it names the domain, see ``label_contexts()``,
        and never in a file's name, as a short name would be: the label
        may be a word, as 'core' of 'core.net' or 'free' of 'free.fr'. A
        label ``add_regex_item()`` keeps as a word, as one of
        ``generic_labels`` or ``vendor_labels`` or a word of the name of a
        kernel module, see ``leave_module_words()``, is replaced only next
        to its domain. The first domain to give the label its value keeps
        it, and a vendor's, as given with --domains, gives none: 'redhat'
        would rename etc/redhat-release.
        """
        if value.lower() == domain:
            return
        owner = self._organization_domain(domain)
        if owner is None or owner in VENDOR_DOMAINS:
            return
        first = value.split('.')[0].lower()
        if child and domain != owner:
            self._add_child_label(domain.partition('.')[0], first)
        label = owner.partition('.')[0]
        if label in self.dataset or self.too_short(label):
            return
        dname, tld = owner.rsplit('.', 1)
        kate = self._domains.get(dname)
        if kate is None:
            # that of the organization's domain, where a child's label
            # holds the child's
            kate = first if self.value_free(first) else \
                self._new_obfuscated_domain(dname, tld)
        self.insert_to_dataset(label, kate)
        self.add_regex_item(label)

    def _domain_labels(self, domain):
        """The labels ``domain`` gives an organization's and a child
        domain's value under, see ``_add_organization()``."""
        owner = self._organization_domain(domain)
        if owner is None:
            return ()
        if owner == domain:
            return (owner.partition('.')[0],)
        return (owner.partition('.')[0], domain.partition('.')[0])

    def _add_child_label(self, label, value):
        """Give ``label``, the first of a domain loaded whole under an
        organization's, as 'newyork' of 'newyork.ellingson.com', ``value``,
        the first label of the domain's value: Active Directory names a
        child domain so, as in 'NEWYORK\\dade'. It is replaced only where
        a Windows or Kerberos domain is named, see ``label_contexts()``,
        as a child's label is often a word, as 'prod' or 'emea'. One kept
        as a word, see ``add_regex_item()``, is given none.
        """
        if label in self.dataset or self.too_short(label) or \
                self._kept_as_word(label) or not self.value_free(value):
            return
        self.insert_to_dataset(label, value)
        self.add_regex_item(label)

    def _child_labels(self):
        """The labels ``_add_child_label()`` gave a value, from a run or
        from the mapping file: those of a loaded domain under an
        organization's whose value is the first label of the domain's.
        """
        found = set()
        for item, value in self.dataset.items():
            match = self._domain_value_re.match(value)
            if match is None or '.' not in item:
                continue
            label = item.partition('.')[0]
            if self.dataset.get(label) == match.group(1).lower() and \
                    self._organization_domain(item) not in (None, item):
                found.add(label)
        return found

    @staticmethod
    def _organization_domain(domain):
        """The domain of the organization that registered ``domain``, as
        'quintarra.net' of 'lab.quintarra.net' or 'quintarra.co.uk' of
        itself, or None for a domain of too few labels.
        """
        labels = domain.split('.')
        size = 2
        if len(labels) > 1 and len(labels[-1]) == 2 and \
                labels[-2] in COUNTRY_SECOND_LEVELS:
            size = 3
        return '.'.join(labels[-size:]) if len(labels) >= size else None

    def _folded_label(self, label):
        """Whether ``label``, an organization's or a child domain's, is the
        label only of domains another run committed that the frozen map
        takes no name under, see ``_folded_out()``: pass two replaces it no
        more than pass one did.
        """
        if not self._frozen or not self._folded:
            return False
        rollerblades = [
            (dname, tld) for dname, tlds in self._domain_tlds.items()
            for tld in tlds
            if label in self._domain_labels(f"{dname}.{tld}")]
        folded = bool(rollerblades) and \
            all(map(self._folded_out, rollerblades))
        return folded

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

    # one component of a domain written as an LDAP DN, as 'dc=initech', or
    # as OpenSSL before 3.2 prints a subject, 'DC = initech'
    _dn_part_re = re.compile(r'(dc\s*=\s*)([a-z0-9-]+)', re.I)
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
        return [match.group(2) for match in matches]

    def _as_dn(self, item, value):
        """``value``, a domain or a name in one, written as ``item`` writes
        its domain as a DN: label by label, with its attribute and its
        separator.
        """
        sep = self._dn_sep_re.search(item).group()
        attribute = self._dn_part_re.match(item).group(1)
        return sep.join(f"{attribute}{label}" for label in value.split('.'))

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
            self._named_elsewhere(item.lower())

    def _named_elsewhere(self, short):
        """Replace ``short``, a short name kept as a word for having been
        met only under a domain of one label, wherever it stands, now that
        more than such a name gives it: a host's own name, /etc/hosts, a
        name under another domain, or one after '://' or 'user@', see
        ``SoSHostnameParser.match_kind()``. A common word stays kept.

        An organization's label given so, as /etc/hosts' '10.77.1.5
        quintarra' gives one, is a host's short name as well: it is then
        replaced wherever it stands, not only where it names its domain,
        see ``label_contexts()``. One that is a word stays kept as one.
        """
        if self._frozen or self._from_audit:
            return
        if self._is_organization(short) and not self._kept_as_word(short):
            self._known_names.add(short)
            self.add_regex_item(short)
            return
        if short not in self._label_held:
            return
        self._label_held.discard(short)
        self._word_held.discard(short)
        self.add_regex_item(short)

    def add_regex_item(self, item):
        """A common word, a word of sos's own paths or one of the name of
        a plugin that ran is not replaced wherever it stands for having
        been the first label of a name, see ``common_words``,
        ``path_words`` and ``leave_plugin_words()``, but where the line
        holds its full name too, see ``held_with_full_name()``; nor is an
        organization's label that is a generic or a vendor's, or a word of
        the name of a kernel module, see ``_add_organization()``, and any
        other organization's label is replaced in its contexts only, see
        ``label_contexts()``. Nor is a short name met only under a domain
        of one label so far, see ``_named_elsewhere()``.
        """
        zerocool = item.lower()
        if self._kept_as_word(zerocool) and \
                zerocool not in self._known_names:
            self._word_held.add(zerocool)
            return
        if self._is_organization(zerocool) and \
                zerocool not in self._known_names:
            return
        if (self._under_label or zerocool in self._label_held) and \
                zerocool not in self._known_names:
            # 'path' of a YAML 'path.home:' under 'search home'
            self._label_held.add(zerocool)
            self._word_held.add(zerocool)
            return
        super().add_regex_item(item)

    def _kept_as_word(self, item):
        """Whether ``item``, in lower case, is a word ``add_regex_item()``
        keeps as one."""
        if item in self.common_words or item in self.path_words or \
                item in self._plugin_words:
            return True
        return self._is_label(item) and (
            item in self.generic_labels or item in self.vendor_labels or
            item in self._module_words)

    def _is_label(self, item):
        """Whether ``item``, in lower case, is a label the map holds that
        is no host's short name, as an organization's is, see
        ``_add_organization()``."""
        return '.' not in item and item not in self.hosts

    def _is_organization(self, item):
        """Whether ``item``, in lower case, is the label of an organization
        the map holds, see ``_add_organization()``, from a run or from the
        mapping file: its value is a domain's first label."""
        value = self.dataset.get(item)
        return value is not None and self._is_label(item) and \
            '.' not in value and self._domain_re.match(value) is not None

    def label_contexts(self, line, tokens=None):
        """The ``(start, end, value)`` of each organization's label, see
        ``_add_organization()``, that ``line`` writes alone where it names
        the organization's domain:

        - as a Windows domain names a user, 'QUINTARRA\\dade', and as
          winbind does with its separator, 'QUINTARRA+dade'; before a C or
          JSON escape, as 'free\\n', only in capitals;
        - in a repository's file and section, 'quintarra.repo' and
          '[quintarra-base]', and in sssd's '[domain/QUINTARRA]';
        - in capitals or with a capital after 'workgroup', 'domain',
          'domains' or 'idmap config', as Samba, realm and sssd write the
          NetBIOS domain, and in capitals first on a line, as wbinfo does;
        - in a DN, 'dc=quintarra', and as a label of a name the map does
          not know: before a top-level domain, 'quintarra.org', or inside
          the name, 'mx1.quintarra.lan' and 'org.quintarra.app', though
          not in one of sysctl's keys, as 'net.core.somaxconn'.

        A label kept as a word, see ``add_regex_item()``, is not looked
        for: smb.conf's '[global]' is no domain's. Nor, in pass two, is one
        only another run's domains brought, see ``_folded_label()``.

        Every context needs a label's first word whole, so a line none of
        whose basic tokens is one is not searched: earlier parsers only
        replace keys, and ``tokens``, those of the line as read, hold
        every word the line still has. Nor is one that no longer writes a
        label, as once this parser has replaced the names it stood in.

        :param tokens:  The tokens of the line as read, shared with the
                        other maps; split from ``line`` when not given
        :type tokens:   ``LineTokens``
        """
        made = self.lookup_table('labels', self._label_contexts)
        if made is None:
            return []
        if tokens is None:
            tokens = LineTokens(line)
        heads, labels, pattern = made
        if heads.isdisjoint(tokens.get(BASIC_SPLIT)) or \
                not _may_write(line, labels):
            return []
        found = []
        for match in pattern.finditer(line):
            # in any case: a mapping file may hold 'Quintarra'. A form the
            # pattern matches outside ASCII, as 'ELL\u0130NGSON', lowers
            # to none the map holds, and is left as written
            label = match.group(match.lastindex).lower()
            value = None if self._folded_label(label) else self.known(label)
            if value is not None:
                found.append((match.start(match.lastindex),
                              match.end(match.lastindex), value))
        return found

    # what follows an organization's label as its domain's top level: a
    # public or a private one, or a country's, with its second level as in
    # 'co.uk'; not a file's suffix of two letters, as '.py' or '.so'
    _top_level = (
        r'(?:com|net|org|edu|gov|mil|int|info|biz|arpa|io|dev|app|cloud'
        r'|local|localdomain|lan|corp|internal|intra|home'
        r'|(?:(?:ac|co|com|edu|gov|ne|net|or|org)\.)?'
        r'(?!py|so|sh|js|md|pl|rb|gz|xz|ko|mo|ts|db|el|go|rs|in|am)[a-z]{2})')

    def _label_contexts(self):
        labels = sorted((key for key in self.dataset
                         if self._is_organization(key)
                         and key not in self._word_held),
                        key=len, reverse=True)
        if not labels:
            return None
        children = self._child_labels()
        # an organization's label in every context, a child domain's only
        # where a Windows or Kerberos domain is named
        own = '|'.join(re.escape(label) for label in labels
                       if label not in children) or '(?!)'
        either = '|'.join(map(re.escape, labels))
        capitals = '|'.join(re.escape(label.upper()) for label in labels)
        titled = '|'.join(re.escape(label[:1].upper() + label[1:])
                          for label in labels)
        heads = frozenset(BASIC_SPLIT.split(label.lower(), maxsplit=1)[0]
                          for label in labels)
        written = tuple(label.lower() for label in labels)
        top = self._top_level
        # the end of a word, which a sentence's '.' may follow
        end = r'(?![\w-])(?!\.\w)'
        pattern = re.compile(
            rf'(?i:(?<![\w.-])({either})'
            rf'(?=\\{{2,}}[\w$]|\\(?![ntrfbux0])[\w$]))'
            rf'|(?<![\w.-])({capitals})(?=[\\+][\w$])'
            rf'|(?i:(?<![\w.-])({own})(?=\.repo(?![\w.-])))'
            rf'|(?i:(?<=\[)({own})(?=[\]-]))'
            rf'|(?i:(?<=\[domain/)({own})(?=\]))'
            rf'|(?<!\w)(?i:workgroup|domains?|idmap\s+config)'
            rf'[\s:=\'"]+(?:[\w.-]+\s*,\s*)*({capitals}|{titled}){end}'
            # wbinfo's --online-status, --trusted-domains and -m
            rf'|^({capitals})(?=\s+:\s|\s+\S+\.\S|\s*$)'
            rf'|(?i:(?<![\w.-])dc\s*[=:]\s*({either})(?![\w-]))'
            # a service principal of Kerberos, krbtgt/NEWYORK@
            rf'|(?<=krbtgt/)({capitals})(?=@)'
            rf'|(?i:(?<![\w.-])({own})(?=\.{top}{end}))'
            rf'|(?i:(?<=[a-z0-9-]\.)(?<!(?<![\w.-])net\.)'
            rf'(?<!(?<![\w.-])vm\.)(?<!(?<![\w.-])fs\.)'
            rf'(?<!(?<![\w.-])kernel\.)({own})'
            rf'(?=(?:\.[a-z0-9-]+)+\.?(?![\w.-])))')
        return (heads, written if all(map(str.isascii, written)) else None,
                pattern)

    def leave_module_words(self, words):
        """Keep as words, see ``add_regex_item()``, the labels of
        organizations that are one of ``words``, those of the names of the
        kernel modules of the report, as 'intel' of 'snd_hda_intel':
        'sys/module/intel_idle' is the kernel's name, never a site's.
        """
        self._module_words = frozenset(words)
        agent_gill = {item for item in self._regexes_made
                      if item in self._module_words and self._is_label(item)
                      and item not in self._known_names}
        stomping = {item for item in self._module_words
                    if self._is_organization(item)
                    and item not in self._known_names}
        if stomping:
            # see label_contexts()
            self._word_held |= stomping
            self.__dict__.get('_lookup_tables', {}).pop('labels', None)
        if agent_gill:
            self._regexes_made -= agent_gill
            self.generate_compiled_regexes()
            self._word_held |= agent_gill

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

    def heed_whole_words(self, words, keywords=frozenset()):
        """A short name inside a longer user name or keyword is left to
        the map that holds that, as 'cereal' in 'cereal_killer' or
        'lord.nikon', or 'libby' in 'Kate Libby': the parsers of those maps
        run after this one's, and would find their items cut. It is left
        only in the forms that map finds the longer one in: 'libby' of
        'kate-libby' is replaced, as a person's name is not found joined by
        '-', see ``SoSKeywordMap.add_item()``. A short name kept as a
        word, see ``add_regex_item()``, that is one of ``keywords``, given
        with --keywords, is replaced wherever it stands, so that it has one
        value. One that is a user name stays kept, and the user name map
        gives it the user's value.

        :returns:   Those of ``words`` that hold a short name or the label
                    of an organization
        :rtype:     ``set``
        """
        released = keywords & (self._word_held | {
            word for word in keywords if self._is_organization(word)})
        if released:
            self._word_held -= released
            self._label_held -= released
            for word in released:
                super().add_regex_item(word)
            self.generate_compiled_regexes()
        shorts = {key.lower() for key in self.dataset if '.' not in key}
        kept = set()
        for word in words:
            bounds = [(m.start(), m.end())
                      for m in re.finditer(r'[a-z0-9]+', word)]
            if len(bounds) > 1 and any(
                    word[first[0]:last[1]] in shorts
                    for at, first in enumerate(bounds)
                    for last in bounds[at:]):
                kept.add(word)
        return kept

    def outside_whole_words(self, line, spans):
        """Also without a name of hex digits that is a group of an IPv6
        address, see ``_ipv6_group()``."""
        spans = super().outside_whole_words(line, spans)
        if spans and ':' in line:
            spans = [span for span in spans
                     if not _ipv6_group(line, span[0], span[1])]
        return spans

    # a name where a word starts, its first label group 1
    _held_name = re.compile(r'(?<![\w.-])([\w-]+)\.[a-z0-9.-]*[a-z0-9]')
    # the most held words looked for one by one, see held_with_full_name()
    _held_one_by_one = 32

    def held_with_full_name(self, line):
        """The short names kept as words, see ``add_regex_item()``, of
        which ``line`` holds the full name too, as an /etc/hosts or a
        known_hosts line does: there the word is the host's name. A few
        held words are looked for one by one. Beyond that, as where a
        domain of one label holds thousands of hosts, see
        ``_named_elsewhere()``, the names of the line are looked up.
        """
        if not self._word_held or '.' not in line:
            return []
        lowered = line.lower()
        if len(self._word_held) > self._held_one_by_one:
            names = self._held_name.finditer(lowered)
            return sorted({name.group(1) for name in names
                           if name.group(1) in self._word_held
                           and name.group(0) in self._lowered})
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
        self.lookup_table('labels', self._label_contexts)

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
            gate, table, run, ends = self._reversed_domains()
            if gate is not None and _may_write(line, ends):
                found.extend(self._reversed_in(line, gate, table, run))
        return [form for form in found
                if not self._in_a_name(line, form[0], form[1])]

    def _in_a_name(self, line, start, end):
        """Whether ``line[start:end]`` lies in a name under a loaded
        domain, a run of letters, digits, '.' and '-', as the
        'com.ellingson' of 'mirror.ellingson.com.ellingson.com' does, which
        a resolver's search list makes of 'mirror.ellingson.com': the name
        is replaced whole.
        """
        while start and (line[start - 1].isalnum() or line[start - 1] in '.-'):
            start -= 1
        while end < len(line) and (line[end].isalnum() or line[end] in '.-'):
            end += 1
        name = line[start:end].strip('.-').lower()
        return '.' in name and self._under_loaded_domain(name, single=False)

    @staticmethod
    def _reversed_in(line, gate, table, run):
        """The ``(start, end, value)`` of each domain of ``table`` that
        ``line`` writes from its top-level domain: from each place
        ``gate`` finds one of their top-level domains to start a run of
        labels, ``run``, the longest of the run's first labels that is
        one, or none there; then on after it. The key of a kernel
        setting is none, see _SYSCTL_KEY.
        """
        place = 0
        davinci = _SYSCTL_KEY.match(line)
        while True:
            worm = gate.search(line, place)
            if worm is None:
                return
            start = worm.start()
            place = start + 1
            if davinci is not None and start == davinci.start(1):
                place = davinci.end(1)
                continue
            labels = run.match(line, start)
            if labels is None:
                continue
            labels = labels.group().split('.')
            for count in range(len(labels), 1, -1):
                written = '.'.join(labels[:count])
                value = table.get(written.lower())
                if value is not None:
                    place = start + len(written)
                    yield start, place, value
                    break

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
        # a label of a name joined with '-' holds none. A '-' may follow
        # the top-level domain, as in 'gibson_ellingson_com-key.pem'
        label = '[0-9a-z]' if sep == '-' else '[0-9a-z-]'
        tlds = '|'.join(sorted(tlds))
        sep = re.escape(sep)
        return (re.compile(rf'(?<!{label})(?:{label}+{sep})+(?:{tlds})'
                           rf'(?![0-9a-z])', re.I),
                table,
                re.compile(rf'{sep}(?:{tlds})(?![0-9a-z])', re.I))

    def _reversed_domains(self):
        """The domains the map knows written label by label from the
        top-level domain, as a Java package or an iSCSI name writes them:
        'com.ellingson' for 'ellingson.com', real to fake in lower case,
        and a pattern for one of their top-level domains where a label
        starts, before another; None for the pattern where there are none.
        The domains are looked up, not matched, as a pattern of them all
        would take longer on each line with each domain the map knows.
        And a pattern for a run of labels from where such a domain starts,
        no longer than the longest of them, as a run of thousands would
        otherwise be read again from each label of it. Last, their
        top-level domains, each with the '.' after it, in lower case, one
        of which a line must write for the first pattern to match, see
        ``_may_write()``.

        :rtype: ``tuple``, ``(re.Pattern, dict, re.Pattern, tuple)``
        """
        return self.lookup_table('reversed', self._reversed_table)

    def _reversed_table(self):
        table = {}
        for dname, tlds in self._domain_tlds.items():
            for tld in filter(None, tlds):
                fake = self.dataset.get(f"{dname}.{tld}")
                if fake is not None:
                    table['.'.join(reversed(f"{dname}.{tld}".split('.')))] = \
                        '.'.join(reversed(fake.split('.')))
        if not table:
            return None, table, None, None
        tlds = '|'.join(sorted({re.escape(name.split('.', 1)[0])
                                for name in table}))
        most = max(name.count('.') for name in table)
        ends = tuple(sorted({f"{name.split('.', 1)[0].lower()}."
                             for name in table}))
        return (re.compile(rf'(?<![0-9a-z-])(?:{tlds})\.[0-9a-z-]', re.I),
                table,
                re.compile(rf'[0-9a-z-]{{1,63}}(?:\.[0-9a-z-]{{1,63}})'
                           rf'{{0,{most}}}', re.I),
                ends if all(map(str.isascii, ends)) else None)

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
    # the value of a name under a host's name, as 'zeuss.gibson.ellingson.com'
    # gives, or 'zeuss.gibson.lan' under a domain of one label, which its
    # value writes as it is
    _nested_value_re = re.compile(
        r'^(host\d+)\.(?:host\d+\.)+(obfuscateddomain\d+\.)?[^.]+$')
    # a host's value under a domain of one label, which its value writes
    # as it is
    _labelled_value_re = re.compile(r'^host\d+\.[^.]+$')
    _filename_prefix_re = re.compile(
        rf'^(?:{"|".join(map(re.escape, filename_prefixes))})[-_.]'
        r'(?=[a-z0-9])', re.I)

    def load_config(self, entries, section=None):
        """Rebuild the hosts, domains, top-level domains and counters from the
        mapping file section, so that names under a loaded domain are found
        and the counters continue where the file left them. A short name
        the map already replaces wherever it stands, see
        ``_named_elsewhere()``, stays so when another run's section is
        folded in, see ``fold_in()``.
        """
        released = self._under_labels_only() - self._label_held
        for label in (section or {}).get('single_labels', []):
            self.add_domain(label)
        for item, value in entries.items():
            self.insert_to_dataset(item, value)
            self._learn_entry(item.lower(), value.lower())
        # a host that only names give, as when audit records held its short
        # name back, see add_item()
        self._held = {short for short in self.hosts
                      if short not in self._lowered}
        self._label_held = self._under_labels_only() - released - set(
            (section or {}).get('named_under_label', []))
        self.set_initial_counts()

    def export_section(self):
        """The section, with the domains of one label the map holds, which
        no entry gives: those of the names under them are their hosts'.
        And with the short names of such names that more than those gave,
        see ``_named_elsewhere()``: two runs' sections are merged by
        joining these, so that one named so in either is in both.
        """
        section = super().export_section()
        if self._single_labels:
            section['single_labels'] = sorted(self._single_labels)
        ramon = self._under_labels_only() - self._label_held
        if ramon:
            section['named_under_label'] = sorted(ramon)
        return section

    def _under_labels_only(self):
        """The short names the map holds whose names it holds are all
        under a domain of one label, as 'razorblade' of 'razorblade.lan'.
        """
        under = {}
        for key in self._lowered:
            labels = key.split('.')
            if len(labels) > 1:
                under[labels[0]] = under.get(labels[0], True) and \
                    len(labels) == 2 and labels[1] in self._single_labels
        return {short for short, only in under.items()
                if only and short in self._lowered}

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
            return
        match = self._nested_value_re.match(value)
        if match and (match.group(2) or value.endswith(f".{labels[-1]}")):
            # its host's short name, which may have no key of its own, as
            # one an audit record names is held back, see add_item(): the
            # next host would take its value again
            self.hosts[labels[0]] = match.group(1)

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

        # and those of organizations' and child domains' labels, which
        # may be no domain's
        dom_max = max((int(m.group(1)) for m in
                       (self._domain_re.match(v) for v in
                        itertools.chain(self._domains.values(), (
                            value for item, value in self.dataset.items()
                            if '.' not in item)))
                       if m), default=None)
        if dom_max is not None:
            self.domain_count = max(self.domain_count, dom_max + 1)

    def fold_in(self, section):
        """As ``SoSMap.fold_in()``. While the map is frozen, as in pass
        two, no name is taken for a host's for being under a domain another
        run committed since the last pass one started, see
        ``scan_starts()``, though the names it gives are looked up: pass
        two takes no more than the pass one before it took. Allocation
        takes them, as a later pass one does.
        """
        bogaert = self._domain_pairs()
        gained = super().fold_in(section)
        self._folded.update(self._domain_pairs() - bogaert)
        return gained

    def scan_starts(self):
        """Take names under the domains folded in so far as under any
        other: the pass one starting now runs with them, see ``fold_in()``.
        With several archives in flight, one's pass one may take another's
        domains so early; that one's pass two then counts the names its
        pass one did not find as misses, and is never silent.
        """
        self._folded.clear()

    def _domain_pairs(self):
        """Each loaded domain with each top-level domain it was seen with,
        and each domain of one label."""
        return {(dname, tld) for dname, tlds in self._domain_tlds.items()
                for tld in tlds} | self._single_labels

    def _loaded(self, dname, tld):
        """Whether names under ``dname`` with ``tld`` are a host's."""
        return tld in self._domain_tlds.get(dname, ()) and \
            not self._folded_out((dname, tld))

    def _folded_out(self, domain):
        """Whether ``domain``, as ``_domain_pairs()`` holds it, is one
        another run committed that the frozen map takes no name under,
        see ``fold_in()``."""
        return self._frozen and domain in self._folded

    def domain_name_in_loaded_domains(self, domain):
        """Check if a potential domain is in one of the domains we've loaded
        and should be obfuscated
        """
        if domain in self._domains and \
                any(self._loaded(domain, tld)
                    for tld in self._domain_tlds.get(domain, ())):
            return True
        if '.' not in domain:
            # don't block on host's shortname
            return domain in self.hosts
        labels = domain.split('.')
        if any(self._bare_domain('.'.join(labels[start:]))
               for start in range(1, len(labels) - 1)):
            return True
        return self._under_loaded_domain(domain)

    def _bare_domain(self, name):
        """Whether ``name``, in lower case, is a loaded domain of more than
        one label written without its top-level domain, as 'lab.example'
        of a loaded 'lab.example.com'."""
        return '.' in name and name in self._domains and any(
            self._loaded(name, tld) for tld in self._domain_tlds.get(name, ()))

    @classmethod
    def word_label(cls, label):
        """Whether ``label``, a domain of one label, is a word the map
        keeps as one wherever it stands, as 'lan' or 'home' is, rather
        than a site's own name.

        :rtype: ``bool``
        """
        label = label.lower()
        return any(label in words for words in (
            cls.common_words, cls.path_words, cls.generic_labels,
            cls.vendor_labels))

    @classmethod
    def takes_label(cls, label):
        """Whether ``add_domain()`` holds ``label`` as a domain of one
        label: one of three characters or more that no public or reserved
        top-level domain is.

        :rtype: ``bool``
        """
        label = label.lower()
        return len(label) > 2 and bool(cls._label_re.fullmatch(label)) and \
            label not in cls.public_labels

    def single_labels(self):
        """The domains of one label the map holds, see ``add_domain()``,
        in lower case.

        :rtype: ``frozenset``
        """
        return frozenset(self._single_labels)

    def _under_single_label(self, labels, tld):
        """Whether the name of ``labels`` then ``tld``, in lower case, is
        under a loaded domain of one label, see ``add_domain()``, and not
        under a vendor's. 'www.lan' names no host.
        """
        if tld not in self._single_labels or self._folded_out(tld) or \
                not labels or not all(labels):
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

    def domains_after(self, cut):
        """The loaded domains, in lower case, that ``cut`` is the start of
        and that are longer than it, as a field cut short gives a domain's
        start, '.ellingson' of 'ellingson.com'.

        :rtype: ``list``
        """
        cut = cut.lower()
        return [f"{dname}.{tld}" for dname, tlds in self._domain_tlds.items()
                for tld in tlds if f"{dname}.{tld}".startswith(cut) and
                len(dname) + len(tld) + 1 > len(cut) and
                self._loaded(dname, tld)]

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
        return any(self._loaded('.'.join(labels[start:]), tld)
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
            return item.lower() if self._loaded_dn(item) and \
                not self.ignore_item(item) else None
        split = self._split_name(item)
        # get() hands the name to SoSMap.get(), which ignores 'com.lan' as
        # a Java package's name
        if split is None or self.known(split[0]) is not None or \
                self.ignore_item(split[0]) or self._kept_whole(split[0]):
            return None
        return split[0].lower()

    def _kept_whole(self, name):
        """Whether ``sanitize_item()`` gives ``name``, of three labels or
        more, itself, which no key is stored for: a service's name, as
        'www.com.lan', under a domain sanitize_domain() leaves as written
        and that holds no name the map knows. The name is given its value
        in lower case."""
        name = name.lower()
        first, _, rest = name.partition('.')
        if first not in self.skip_keys or '.' not in rest or \
                self.known(rest) is not None or \
                name.rpartition('.')[0] in self._domains:
            return False
        return self.ignored_match(rest)

    def ignored_match(self, item):
        """As ``SoSMap.ignored_match()``, but not a name under a loaded
        domain of two labels or more: 'com.ellingson.org' is no Java
        package, but what a resolver's search list makes of a 'github.com'.
        """
        return super().ignored_match(item) and \
            not self._under_loaded_domain(item.lower(), single=False)

    def refusal(self, item, value):
        """As ``SoSMap.refusal()``. Nor does a value hold a real domain of
        two labels or more, as one that keeps part of its name would.
        """
        refused = super().refusal(item, value)
        if refused:
            return refused
        # each run of labels with a top-level domain after it
        labels = value.lower().split('.')
        oil_spill = any(
            labels[end] in self._domain_tlds.get('.'.join(labels[start:end]),
                                                 ())
            for end in range(1, len(labels)) for start in range(end))
        return "it holds a real domain" if oil_spill else None

    def short_keys(self, item):
        """As ``SoSMap.short_keys()``, and the short name of ``item``, a
        name, where the map holds it as a key already, as an earlier run
        on the mapping file gave it: the run that met it is the only other
        to say it is left as written.
        """
        found = super().short_keys(item)
        short = item.lower().split('.')[0]
        if short != item.lower() and short in self.dataset and \
                self.too_short(short):
            found.add(short)
        return found

    def written_already(self, item, value):
        """As ``SoSMap.written_already()``: a short name an audit record
        held back, see ``add_item()``, is written with its value in the
        values of its names, which a real host of that text, given a value
        of its own, does not take from it.
        """
        return self.hosts.get(item) == value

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

    def value_shaped(self, item):
        """A host's value, a domain's, or a name's made of them, as
        'host3', 'obfuscateddomain1.net' and 'host3.obfuscateddomain1.net',
        or one of a map of words, see WORD_VALUE, as an organization's
        label's 'obfuscateddomain1' in /etc/hosts
        """
        item = item.lower()
        return any(shape.match(item) for shape in (
            self._host_re, self._domain_value_re, self._fqdn_value_re,
            self._nested_value_re, self._labelled_value_re, WORD_VALUE))

    def real_forms(self, item):
        # the name, the short name it makes a key of, and the domain that
        # a name under one makes a key of, see sanitize_item()
        item = item.lower()
        short, _, rest = item.partition('.')
        return (item, short, rest) if '.' in rest else (item, short)

    def sanitize_item(self, item):
        host = item.split('.')
        if len(host) == 1:
            # we have a shortname for a host
            return self.sanitize_short_name(host[0].lower())
        if not self._loading_domain and self._bare_domain(item.lower()):
            ob_item = self._domains[item.lower()]
        elif len(host) == 2 and not self._loading_domain and \
                host[1].lower() in self._single_labels and \
                host[0].lower() not in self._domains:
            # a host under a domain of one label, as 'razorblade.lan',
            # whose short name is kept as a word until more than such
            # names give it, see _named_elsewhere()
            if len(host[0]) > 2:
                self._under_label = True
                try:
                    ob_item = self.sanitize_short_name(host[0].lower())
                finally:
                    self._under_label = False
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
                if self._bare_domain(rest.lower()):
                    ob_domain = self._domains[rest.lower()]
                else:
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
            if not self._under_label:
                self._named_elsewhere(hostname)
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
        if self.ignored_match('.'.join(domain)):
            # don't obfuscate vendor domains
            return '.'.join(domain)
        top_domain = domain[-1].lower()
        dname = '.'.join(domain[0:-1]).lower()
        ob_domain = self._new_obfuscated_domain(dname, top_domain)
        self._domain_tlds.setdefault(dname, set()).add(top_domain)
        ob_domain = '.'.join([ob_domain, top_domain])
        if '.'.join(domain) not in self.dataset:
            # 'myhost.example.com' allocated as a host before
            # 'www.myhost.example.com' keeps its value
            self.insert_to_dataset('.'.join(domain), ob_domain)
        return ob_domain

    def _new_obfuscated_domain(self, dname, top_domain):
        """Generate an obfuscated domain for each subdomain name given: for
        one new to the map, the next that is free under ``top_domain``, see
        ``value_free()``
        """
        if dname not in self._domains:
            while not self.value_free(
                    f"obfuscateddomain{self.domain_count}.{top_domain}"):
                # a real domain has this very name, as in a report an
                # older release cleaned
                self.domain_count += 1
            self._domains[dname] = f"obfuscateddomain{self.domain_count}"
            self.domain_count += 1
        return self._domains[dname]
