# Copyright 2023 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import re

from sos.cleaner.exceptions import error_text
from sos.cleaner.mappings.hostname_map import (COUNTRY_SECOND_LEVELS,
                                               PUBLIC_TLDS, VENDOR_DOMAINS)
from sos.cleaner.preppers import SoSPrepper


class HostnamePrepper(SoSPrepper):
    """
    Prepper for providing domain and hostname information to the hostname
    mapping.

    The items from hostname sources are handled manually via the _get_items
    method, rather than passing the file directly, as the parser does not know
    what hostnames or domains to match on initially.

    This will also populate the regex_items list with local short names.

    In addition to the system hostname and /etc/hosts, domains are seeded from
    SSSD, LDAP client configuration, Samba, IPA, RHSM, /etc/resolv.conf and
    /etc/krb5.conf so that internal/customer-specific FQDNs are obfuscated
    even when they appear only in configuration files and not in the system
    hostname itself.

    Names under a vendor or public project domain are not seeded from those
    configuration files. Distributions ship krb5 and sssd drop-ins for their
    own realms, and seeding one registers every host label under it, such as
    'download' or 'ldap', as a hostname to be replaced wherever the word
    appears. The system's own hostname, /etc/hosts and --domains are seeded
    regardless of domain.
    """

    name = 'hostname'

    vendor_domains = VENDOR_DOMAINS

    hostname_re = re.compile(
        r'(?=\S*[a-zA-Z])[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)+'
    )
    audit_logs_re = r'\shostname=(' + hostname_re.pattern + r')'
    audit_kind = 'audit'

    # one label, as resolv.conf may name a domain: elsewhere, as in sssd's
    # 'domains = default', such a word names no domain
    label_re = re.compile(r'[a-zA-Z][a-zA-Z0-9-]*')

    # the sssd settings that name domains and realms, and those that name
    # hosts, the servers
    sssd_domain_keys = {
        'domains',
        'krb5_realm',
        'ad_domain',
        'ipa_domain',
        'dns_discovery_domain',
        'default_domain_suffix',
    }
    sssd_config_keys = sssd_domain_keys | {
        'ad_server',
        'ipa_server',
        'krb5_server',
        'krb5_kpasswd',
        'krb5_backup_kpasswd',
        'ldap_uri',
        'ldap_backup_uri',
        'dyndns_server'
    }

    def __init__(self, options):
        super().__init__(options)
        # of each archive in turn, see _get_items_for_hostname()
        self.local_hostnames = []
        self.single_labels = set()

    def _sssd_value_to_name(self, value):
        """Reduce one sssd configuration value to the DNS name it holds.

        Values may be quoted, carry a URI scheme (``ldap://``) or a port, or
        be sssd's own labels such as ``default`` or ``_srv_`` that are not
        DNS names at all and must not be seeded as hostnames.

        :param value:   A single comma-separated element of a config value
        :type value:    ``str``

        :returns:       The DNS name, or an empty string if there is none
        :rtype:         ``str``
        """
        value = value.strip().strip('"').strip("'")
        if '://' in value:
            value = value.split('://', 1)[1]
        value = value.split('/', 1)[0]
        if value.count(':') == 1:
            value = value.rsplit(':', 1)[0]
        if '.' in value and self.hostname_re.fullmatch(value):
            return value
        return ''

    def _get_items_from_sssd_conf(self, archive):
        items = []
        for value in self._sssd_values(archive, self.sssd_config_keys):
            for domain in value.split(','):
                domain = self._sssd_value_to_name(domain)
                if domain and not self.is_vendor_domain(domain):
                    items.append(domain)
                    self.regex_items['hostname'].add(domain)
        for value in self._sssd_values(archive, self.sssd_domain_keys):
            for domain in value.split(','):
                self._domain(self._sssd_value_to_name(domain))
        # the domain an LDAP search base writes as a DN
        for value in self._sssd_values(archive, {'ldap_search_base'}):
            domain = self._dn_domain(value)
            if domain and not self.is_vendor_domain(domain):
                items.append(self._domain(domain))
        return items

    def _domain(self, name):
        """Note ``name`` as a domain, see ``domains``, and return it."""
        if name:
            self.domains['hostname'].add(name)
        return name

    @staticmethod
    def _dn_domain(value):
        """The domain the dc= components of the DN ``value`` write, as
        'ad.initech.com' for 'ou=People,dc=ad,dc=initech,dc=com', else ''.
        """
        return '.'.join(re.findall(r'\bdc=([a-zA-Z0-9_-]+)', value,
                                   flags=re.I))

    def is_vendor_domain(self, name):
        """Is ``name`` a vendor or public project domain, or a host or realm
        under one? Realms are compared case-insensitively.
        """
        name = name.lower().rstrip('.')
        return any(name == _dom or name.endswith(f'.{_dom}')
                   for _dom in self.vendor_domains)

    def get_audit_items(self, line):
        """A name under a vendor's domain, as a client 'access.redhat.com'
        in a login record, is not seeded, as from the configuration.
        """
        return [item for item in super().get_audit_items(line)
                if not self.is_vendor_domain(item)]

    def _get_items_from_resolv_conf(self, archive):
        """Extract search domains and domain directives from /etc/resolv.conf.

        Both 'domain' (single search domain) and 'search' (space-separated
        list of domains) are collected so that short names appearing in config
        files are recognised as part of customer infrastructure.
        """
        items = []
        try:
            content = archive.get_file_content('etc/resolv.conf')
            if not content:
                return items
            for line in content.splitlines():
                line = line.strip()
                if not line or line.startswith('#') or line.startswith(';'):
                    continue
                parts = line.split()
                if len(parts) < 2:
                    continue
                directive = parts[0].lower()
                if directive in ('domain', 'search'):
                    for domain in parts[1:]:
                        domain = domain.strip().rstrip('.')
                        if self.hostname_re.fullmatch(domain):
                            items.append(self._domain(domain))
                        elif self.label_re.fullmatch(domain):
                            # 'search lan': the hosts are named 'x.lan'
                            self.single_labels.add(domain.lower())
                            items.append(self._domain(domain))
        except Exception as pump_up_the_jam:
            self.log_debug(
                f"Failed to parse etc/resolv.conf: "
                f"{error_text(pump_up_the_jam)}"
            )
        return items

    def _get_items_from_krb5_conf(self, archive):
        """Extract realm names and KDC/admin_server hostnames from Kerberos
        configuration files (/etc/krb5.conf and /etc/krb5.conf.d/*).

        Collected values include:
        - default_realm and realm names from [realms] and [domain_realm]
        - kdc, admin_server, kpasswd_server directives (FQDNs, stripping
          any trailing port specification)
        - [domain_realm] suffix mappings (values that begin with a dot are
          domain suffixes; the leading dot is stripped before seeding)
        """
        items = []
        krb5_files = ['etc/krb5.conf']

        # Collect supplementary drop-in files
        krb5_files.extend(sorted(
            self.glob_archive(archive, ['etc/krb5.conf.d/*'])))

        kdc_keys = {'kdc', 'admin_server', 'kpasswd_server'}
        realm_keys = {'default_realm'}
        # a KDC's transport, as Heimdal writes 'kdc = tcp/kdc1.example.com',
        # or the URL of a KDC proxy
        transport = re.compile(r'^(?:[a-z]+://|(?:tcp|udp|http)/)', re.I)

        for path in krb5_files:
            try:
                content = archive.get_file_content(path)
                if not content:
                    continue
                in_domain_realm = False
                for line in content.splitlines():
                    line = line.strip()
                    if not line or line.startswith('#') or \
                            line.startswith(';'):
                        continue
                    # Track which section we are in
                    if line.startswith('['):
                        section = line.strip('[]').lower()
                        in_domain_realm = 'domain_realm' == section
                        continue
                    if '=' not in line:
                        continue
                    key, _, value = line.partition('=')
                    key = key.strip().lower()
                    # no realm or host name holds a space: what follows one
                    # is a comment
                    value = value.strip().strip('"').strip("'")
                    if not value:
                        continue
                    value = value.split()[0]
                    if in_domain_realm:
                        # Values are realm names (customer Kerberos realms)
                        # Keys starting with '.' are domain suffixes – seed
                        # both with and without the leading dot.
                        domain = value.strip()
                        if domain:
                            items.append(self._domain(domain))
                        key_part = key.lstrip('.')
                        if self.hostname_re.fullmatch(key_part):
                            items.append(key_part)
                            if key.startswith('.'):
                                self._domain(key_part)
                    elif key in realm_keys:
                        items.append(self._domain(value))
                    elif key in kdc_keys:
                        # Strip optional port suffix (host:port)
                        host = re.split(r'[:/]', transport.sub('', value))[0]
                        if self.hostname_re.fullmatch(host):
                            items.append(host)
            except Exception as hackers:
                self.log_debug(
                    f"Failed to parse {path}: {error_text(hackers)}"
                )
        return items

    def _get_items_from_ldap_conf(self, archive):
        """Extract LDAP server hostnames and base DNs from common LDAP client
        configuration files.

        Supported files:
        - etc/openldap/ldap.conf
        - etc/ldap/ldap.conf
        - etc/nslcd.conf
        - etc/pam_ldap.conf

        The URI directive is parsed for the host portion.  The BASE directive
        is parsed and DC components are reassembled into a domain name.
        """
        items = []
        ldap_files = [
            'etc/openldap/ldap.conf',
            'etc/ldap/ldap.conf',
            'etc/nslcd.conf',
            'etc/pam_ldap.conf',
        ]
        uri_re = re.compile(
            r'ldaps?://([a-zA-Z0-9._-]+)', re.IGNORECASE
        )

        for path in ldap_files:
            try:
                content = archive.get_file_content(path)
                if not content:
                    continue
                for line in content.splitlines():
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    parts = line.split(None, 1)
                    if len(parts) < 2:
                        continue
                    directive = parts[0].lower()
                    value = parts[1].strip()
                    if directive == 'uri':
                        for match in uri_re.finditer(value):
                            host = match.group(1)
                            if self.hostname_re.fullmatch(host):
                                items.append(host)
                    elif directive == 'base':
                        domain = self._dn_domain(value)
                        if self.hostname_re.fullmatch(domain):
                            items.append(self._domain(domain))
            except Exception as exc:
                self.log_debug(
                    f"Failed to parse {path}: {error_text(exc)}"
                )
        return items

    def _get_items_from_samba_conf(self, archive):
        """Extract realm and password server values from /etc/samba/smb.conf.

        'realm' typically holds the Kerberos realm / AD domain name.
        'password server' may hold the FQDN of a domain controller.
        """
        items = []
        try:
            content = archive.get_file_content('etc/samba/smb.conf')
            if not content:
                return items
            for line in content.splitlines():
                line = line.strip()
                if not line or line.startswith('#') or \
                        line.startswith(';'):
                    continue
                if '=' not in line:
                    continue
                key, _, value = line.partition('=')
                key = key.strip().lower()
                value = value.strip().strip('"').strip("'")
                if key == 'realm' and value:
                    items.append(self._domain(value))
                elif key == 'password server':
                    # a list, as 'dc1.example.com, dc2.example.com:389 *'
                    for host in re.split(r'[\s,]+', value):
                        host = host.split(':')[0]
                        if self.hostname_re.fullmatch(host):
                            items.append(host)
        except Exception as exc:
            self.log_debug(
                f"Failed to parse etc/samba/smb.conf: {error_text(exc)}"
            )
        return items

    def _get_items_from_ipa_conf(self, archive):
        """Extract domain, server and realm values from /etc/ipa/default.conf.

        All three keys map directly to customer-specific infrastructure names
        and must be obfuscated.
        """
        items = []
        ipa_keys = {'domain', 'server', 'realm'}
        ipa_domain_keys = {'domain', 'realm'}
        try:
            content = archive.get_file_content('etc/ipa/default.conf')
            if not content:
                return items
            for line in content.splitlines():
                line = line.strip()
                if not line or line.startswith('#') or \
                        line.startswith(';'):
                    continue
                if '=' not in line:
                    continue
                key, _, value = line.partition('=')
                key = key.strip().lower()
                value = value.strip().strip('"').strip("'")
                if key in ipa_keys and value:
                    items.append(value)
                    if key in ipa_domain_keys:
                        self._domain(value)
        except Exception as exc:
            self.log_debug(
                f"Failed to parse etc/ipa/default.conf: {error_text(exc)}"
            )
        return items

    def _get_items_from_rhsm_conf(self, archive):
        """Extract the RHSM server hostname from /etc/rhsm/rhsm.conf.

        Only the 'hostname' key under the [server] section is collected.
        Red Hat's own subscription endpoint is dropped with the other vendor
        domains by the caller.
        """
        items = []
        try:
            content = archive.get_file_content('etc/rhsm/rhsm.conf')
            if not content:
                return items
            in_server_section = False
            for line in content.splitlines():
                line = line.strip()
                if not line or line.startswith('#') or \
                        line.startswith(';'):
                    continue
                if line.startswith('['):
                    section = line.strip('[]').lower()
                    in_server_section = 'server' == section
                    continue
                if not in_server_section or '=' not in line:
                    continue
                key, _, value = line.partition('=')
                key = key.strip().lower()
                value = value.strip().strip('"').strip("'")
                # Inline comment strip
                value = value.split('#')[0].strip()
                if key == 'hostname' and value:
                    items.append(value)
        except Exception as exc:
            self.log_debug(
                f"Failed to parse etc/rhsm/rhsm.conf: {error_text(exc)}"
            )
        return items

    def sort_items(self, mapping, items):
        """Seed the report's own hostname, FQDN and domain before everything
        else so the reporting host is always host0 and its domain is always
        obfuscateddomain0, then the rest in sorted order.
        """
        # a domain of one label, which takes no value, before them: a name
        # under one, as the host's own 'gibson.lan', is a host's only once
        # the map holds it
        single = list(dict.fromkeys(
            i for i in items if i.lower() in self.single_labels))
        local = [i for i in self.local_hostnames
                 if i in items and i not in single]
        rest = sorted(set(items) - set(local) - set(single))
        return single + local + rest

    # where a report holds its host's own name, most telling first
    own_name_files = (
        'sos_commands/host/hostname_-f',
        'sos_commands/host/hostname',
        'etc/hostname',
    )
    # where it is when the host plugin did not run
    kernel_name_files = (
        'sos_commands/kernel/uname_-a',
        'proc/sys/kernel/hostname',
    )
    # one host name: labels of letters, digits, '-' and '_', with a letter
    # somewhere, which an address or a version number has not
    name_re = re.compile(
        r'(?=.*[a-zA-Z])[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*\.?')
    country_second_levels = COUNTRY_SECOND_LEVELS
    # names every hosts file may give its loopback and multicast lines
    stock_host_names = frozenset((
        'broadcasthost', 'ip6-allhosts', 'ip6-allnodes', 'ip6-allrouters',
        'ip6-localhost', 'ip6-localnet', 'ip6-loopback', 'ip6-mcastprefix',
        # a Google Cloud instance's metadata server
        'metadata', 'metadata.google.internal'))
    # the names a cluster's resolver gives its services, which an
    # OpenShift node's hosts file holds: no host of the site's, and their
    # labels name the cluster's own components
    cluster_suffixes = ('.svc', '.cluster.local')

    def _is_host_name(self, name):
        """Whether ``name`` could be a host's name, and is not the local
        host's stock one.
        """
        return bool(self.name_re.fullmatch(name)) and \
            'localhost' not in name.lower() and \
            name.lower() not in self.stock_host_names

    def _host_names(self, given):
        """Those of ``given`` that could be a host's name, each once."""
        return list(dict.fromkeys(name for name in (
            name.rstrip('.') for name in given) if self._is_host_name(name)))

    def _own_names(self, archive):
        """The reporting host's own names, as its report gives them. The
        output of 'hostname -f' is used when it is a name: sos keeps what a
        command prints on failure too, and "hostname: Name or service not
        known" is no name. The other files then say what the host is
        called.

        Where none of them gives a name, as in a report made without the
        host plugin, the kernel's is taken, then the one in the name of the
        report itself.

        :returns:   The names, the fully qualified one first if there is
                    one
        :rtype:     ``list``
        """
        files = self.own_name_files
        fallback = self.kernel_name_files
        if archive.is_insights:
            files = ('data/insights_commands/hostname_-f',) + files[1:]
            fallback = ('data/insights_commands/uname_-a',) + fallback[1:]
        elif not archive.is_sos:
            files, fallback = ('hostname',), ()
        given = [words[0] for words in (
            archive.get_file_content(_file).split() for _file in files)
            if len(words) == 1]
        names = self._host_names(given)
        if not names:
            for _file in fallback:
                # 'Linux gibson 6.1.0 #1 SMP ...', or the name alone
                words = archive.get_file_content(_file).split()
                if words[:1] == ['Linux']:
                    given.extend(words[1:2])
                elif len(words) == 1:
                    given.extend(words)
            names = self._host_names(given)
        in_name = getattr(archive, 'host_in_name', None)
        if not names and in_name:
            given.extend(name for name in [in_name()] if name)
            names = self._host_names(given)
            if not given and not archive.cleaned_before:
                self.warnings.append(
                    f"{archive.ui_name}: nothing in the report gives its "
                    f"host's own name, which is obfuscated only where "
                    f"something else tells it is a name. Name the host with "
                    f"--keywords, and its domain with --domains.")
        # a name with dots says more than one without
        return sorted(names, key=lambda name: '.' not in name)

    def node_items(self, names):
        """The items for the hostname map, and the short names for its
        regexes, of the names a collect gives its nodes: each host name
        among them as a report's own is taken.
        """
        items = []
        shorts = set()
        for name in names:
            name = name.rstrip('.')
            if not self._is_host_name(name):
                continue
            labels = name.split('.')
            shorts.add(labels[0])
            if len(labels) > 1:
                items.append(labels[0])
            items.append(name)
        return {'hostname': (list(dict.fromkeys(items)), shorts)}

    def _organization_domain(self, labels):
        """The domain a host's organization registered, from the labels of
        its fully qualified name: the last two, or the last three under a
        country's second-level domain, such as ellingson.co.uk. A domain of
        one label, as 'lan' or 'io', is its own.
        """
        size = 2
        if len(labels) > 1 and len(labels[-1]) == 2 and \
                labels[-2].lower() in self.country_second_levels:
            size = 3
        return '.'.join(labels[-size:])

    def _names_from_hosts(self, content):
        """The host names an /etc/hosts file gives real hosts: the fields
        after the address of each line that has one. The loopback lines
        are read too, as a host's own name is often on one, but not the
        lines that send a name to 0.0.0.0 or ::, which are block lists of
        other people's names.
        """
        names = []
        for line in content.splitlines():
            # strip comments before anything else
            fields = line.split('#')[0].split()
            if len(fields) < 2:
                continue
            try:
                address = ipaddress.ip_address(fields[0].split('%')[0])
            except ValueError:
                continue
            if address.is_unspecified:
                continue
            # 'razor.ellingson.com.' is the name 'razor.ellingson.com'
            names.extend(name for name in (
                field.rstrip('.') for field in fields[1:]
                if self._is_host_name(field))
                if not name.lower().endswith(self.cluster_suffixes))
        return names

    def _get_items_for_hostname(self, archive):
        items = []
        self.local_hostnames = []
        self.single_labels = set()
        own_labels = []
        for name in self._own_names(archive):
            labels = name.split('.')
            # the short name, which is the whole of a name without a domain
            self.regex_items['hostname'].add(labels[0])
            if len(labels) > 1:
                items.append(labels[0])
            if len(labels) == 2 and self.label_re.fullmatch(labels[1]):
                # 'gibson.lan': the other hosts are named 'x.lan' too
                self.single_labels.add(labels[1].lower())
                own_labels.append(self._domain(labels[1]))
            org = self._organization_domain(labels)
            if len(labels) > 3 or (len(labels) > org.count('.') + 1 and
                                   not self.is_vendor_domain(org)):
                # make sure we get example.com if the system's hostname
                # is something like foo.example.com, so that its label is
                # replaced where it stands alone, see _add_organization()
                items.append(self._domain(org))
            items.append(name)
        # a short name may come from two of the files
        items = list(dict.fromkeys(items))
        self.local_hostnames = list(items)
        items.extend(own_labels)

        for host in self._names_from_hosts(
                archive.get_file_content('etc/hosts')):
            # with or without a domain, its short name is a host's: the
            # map takes it as any other, so that one that is a common word
            # is not replaced wherever it stands, see common_words
            short = host.split('.')[0]
            # unconditionally append host to items to avoid
            # missing short hostnames like 'my-computer'
            items.append(host)
            tld = host.rsplit('.', 1)[-1].lower()
            if host.count('.') == 1 and len(tld) > 2 and \
                    tld not in PUBLIC_TLDS:
                # the map takes a name of two labels, as 'pbx.lan', for a
                # domain, which gives its first label no value. Under a
                # public top-level domain, as 'github.com' pinned to a
                # proxy, it is an organization's, whose label stays
                items.append(short)

        for domain in self.opts.domains:
            if '.' not in domain:
                # 'ellingson', as a site may name its hosts 'x.ellingson'
                self.single_labels.add(domain.lower())
            items.append(self._domain(domain))

        for _source in (self._get_items_from_sssd_conf,
                        self._get_items_from_resolv_conf,
                        self._get_items_from_krb5_conf,
                        self._get_items_from_ldap_conf,
                        self._get_items_from_samba_conf,
                        self._get_items_from_ipa_conf,
                        self._get_items_from_rhsm_conf):
            items.extend(i for i in _source(archive)
                         if not self.is_vendor_domain(i))

        for name in [name for name in self.domains['hostname']
                     if '.' not in name.rstrip('.') and
                     name.lower() not in self.single_labels]:
            self.domains['hostname'].discard(name)
            items = [item for item in items if item != name]
        # a domain longer than the one its organization registered, such
        # as corp.example.com, names that one too: its other hosts are the
        # organization's as well. It is loaded whole, as its own
        for domain in sorted(self.domains['hostname']):
            labels = domain.rstrip('.').split('.')
            parent = self._organization_domain(labels)
            if len(labels) > parent.count('.') + 1 and \
                    not self.is_vendor_domain(parent):
                items.append(self._domain(parent))
        return [item.rstrip('.') for item in items if item.rstrip('.')]
