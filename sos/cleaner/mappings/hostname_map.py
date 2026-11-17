# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.mappings import SoSMap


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
        'localhost',
        '.*localdomain.*',
        r'^com\..*'
    ]

    skip_keys = [
        'www',
        'api'
    ]

    strip_exts = ('.yaml', '.yml', '.crt', '.key', '.pem', '.log', '.repo',
                  '.rules', '.conf', '.cfg')

    ignore_short_items = True
    match_full_words_only = True
    # short names are found by token lookup rather than by running one
    # compiled regex per known host over every line; the per-item loop
    # made the parser linear in the number of hosts and dominated the
    # wall-clock on archives with thousands of them
    use_token_lookup = True
    strict_token_lookup = True

    def __init__(self, *args, **kwargs):
        # per-instance state; as class attributes these were shared by
        # every map in the process and leaked domains between instances
        self.host_count = 0
        self.domain_count = 0
        self._domains = {}
        # top-level domains each loaded domain has been seen with
        self._domain_tlds = {}
        self.hosts = {}
        super().__init__(*args, **kwargs)

    def get_regex_result(self, item):
        """Override the base get_regex_result() to provide a regex that, if
        this is an FQDN or a straight domain, will include an underscore
        formatted regex as well.
        """
        item = self._apply_word_boundaries(self.get_regex_escape(item))
        return re.compile(item, re.I)

    def get_regex_fullword(self, item):
        """Override to use negative lookahead instead of positive lookahead,
        while respecting strict_tokenisation for the lookbehind."""
        item = rf'(?:{item})'

        if self.strict_tokenisation:
            # Enhanced word boundary: also split on escape sequences
            # Reuse strict lookbehind from base class _apply_word_boundaries
            lookbehind = (r'(?:(?<=%[0-9a-fA-F]{2})|(?<=#[0-9]{3})|'
                          r'(?<=[\[0-9;][0-9]m)|(?<![a-z0-9]))')
            # Use negative lookahead (hostname-specific) to ensure we don't
            # match partial hostnames, stricter than base class
            lookahead = r'(?![a-z0-9])'
            return rf'{lookbehind}{item}{lookahead}'
        # Original hostname behavior: negative lookahead on both sides
        return rf'(?<![a-z0-9]){item}(?![a-z0-9])'

    def get_regex_escape(self, item):
        """Override the base get_regex_escape() to provide a regex that, if
        this is an FQDN or a straight domain, will include an underscore
        formatted regex as well.
        """
        # Build core allowing '.' or '_' at dot positions
        if "." in item:
            parts = [re.escape(p) for p in item.split('.')]
            item = r'(?:\.|_)'.join(parts)
        else:
            item = re.escape(item)
        return item

    _host_re = re.compile(r'^host(\d+)$')
    _domain_re = re.compile(r'^obfuscateddomain(\d+)')
    # a domain entry's value: obfuscateddomainN.tld
    _domain_value_re = re.compile(r'^(obfuscateddomain\d+)\.([^.]+)$')
    # an FQDN entry's value: hostN (or 'unknown') then the domain's value
    _fqdn_value_re = re.compile(
        r'^(host\d+|unknown)\.(obfuscateddomain\d+)\.([^.]+)$')

    def load_config(self, entries, section=None):
        """Rebuild the hosts, domains, top-level domains and counters from the
        mapping file section, so that names under a loaded domain are found
        and the counters continue where the file left them.
        """
        for item, value in entries.items():
            self.insert_to_dataset(item, value)
            self._learn_entry(item.lower(), value.lower())
        self.set_initial_counts()

    def _learn_entry(self, item, value):
        labels = item.split('.')
        if len(labels) == 1:
            if self._host_re.match(value):
                self.hosts[item] = value
            return
        match = self._domain_value_re.match(value)
        if match:
            self._learn_domain('.'.join(labels[:-1]), labels[-1],
                               match.group(1))
            return
        match = self._fqdn_value_re.match(value)
        if match:
            if match.group(1) != 'unknown':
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
            self.host_count = host_max + 1

        dom_max = max((int(m.group(1)) for m in
                       (self._domain_re.match(v)
                        for v in self._domains.values())
                       if m), default=None)
        if dom_max is not None:
            self.domain_count = dom_max + 1

    def domain_name_in_loaded_domains(self, domain):
        """Check if a potential domain is in one of the domains we've loaded
        and should be obfuscated
        """
        if domain in self._domains:
            return True
        host = domain.split('.')
        no_tld = '.'.join(host[0:-1])
        tld = host[-1]
        if len(host) == 1:
            # don't block on host's shortname
            return host[0] in self.hosts
        # peel one dot-segment at a time from the right until a known domain
        # matches on a label boundary or no segments remain, so that a name
        # such as 'us-acentos.map.gz' does not match a loaded 'centos.org'.
        # The candidate must also carry a top-level domain the loaded domain
        # was seen with: 'chrony.conf.centos.tmpl' is a file name, not a host
        # in 'centos.org', and 'org.fedoraproject.Anaconda.Boss' is a D-Bus
        # name, not a host in 'fedoraproject.org'
        while no_tld:
            if any((no_tld == _d or no_tld.endswith(f'.{_d}'))
                   and tld in self._domain_tlds.get(_d, ())
                   for _d in self._domains):
                return True
            dot = no_tld.rfind('.')
            if dot < 0:
                break
            no_tld = no_tld[:dot]

        return False

    def get(self, item):
        # pylint: disable=too-many-branches
        prefix = ''
        suffix = ''
        final = None
        # The regex pattern match may include a leading and/or trailing '_'
        # character due to the need to use word boundary matching, so we need
        # to strip these from the string during processing, but still keep them
        # in the returned string to not mangle the string replacement in the
        # context of the file or filename
        while item.startswith(('.', '_')):
            prefix += item[0]
            item = item[1:]
        while item.endswith(('.', '_')):
            suffix += item[-1]
            item = item[0:-1]
        if item in self.dataset:
            return self.dataset[item]
        if not self.domain_name_in_loaded_domains(item.lower()):
            # no match => return the original string with optional
            # leading/trailing '.' or '_' characters
            return ''.join([prefix, item, suffix])
        if item.endswith(self.strip_exts):
            ext = '.' + item.split('.')[-1]
            item = item.replace(ext, '')
            suffix += ext
        if item not in self.dataset:
            # try to account for use of '-' in names that include hostnames
            # and don't create new mappings for each of these
            for _existing in sorted(self.dataset.keys(), reverse=True,
                                    key=len):
                _host_substr = False
                _test = item.split(_existing)
                _h = _existing.split('.')
                # avoid considering a full FQDN match as a new match off of
                # the hostname of an existing match
                if _h[0] and _h[0] in self.hosts:
                    _host_substr = True
                if len(_test) == 1 or not _test[0]:
                    # does not match existing obfuscation
                    continue
                if not _host_substr and (_test[0].endswith('.') or
                                         item.endswith(_existing)):
                    # new hostname in known domain
                    final = super().get(item)
                    break
                if item.split(_test[0]):
                    # string that includes existing FQDN obfuscation substring
                    # so, only obfuscate the FQDN part
                    try:
                        itm = item.split(_test[0])[1]
                        final = _test[0] + super().get(itm)
                        break
                    except Exception:
                        # fallback to still obfuscating the entire item
                        pass

        if not final:
            final = super().get(item)
        return prefix + final + suffix

    def sanitize_item(self, item):
        host = item.split('.')
        if len(host) == 1:
            # we have a shortname for a host
            return self.sanitize_short_name(host[0].lower())
        if len(host) == 2:
            # we have just a domain name, e.g. example.com
            dname = self.sanitize_domain(host)
            if all(h.isupper() for h in host):
                dname = dname.upper()
            return dname
        if len(host) > 2:
            # we have an FQDN, e.g. foo.example.com
            hostname = host[0]
            domain = host[1:]
            # obfuscate the short name
            if len(hostname) > 2:
                ob_hostname = self.sanitize_short_name(hostname.lower())
            else:
                # by best practice it appears the host part of the fqdn was cut
                # off due to some form of truncating, as such don't obfuscate
                # short strings that are likely to throw off obfuscation of
                # unrelated bits and paths
                ob_hostname = 'unknown'
            ob_domain = self.sanitize_domain(domain)
            self.insert_to_dataset(item, ob_domain)
            _fqdn = '.'.join([ob_hostname, ob_domain])
            if all(h.isupper() for h in host):
                _fqdn = _fqdn.upper()
            return _fqdn
        return None

    def sanitize_short_name(self, hostname):
        """Obfuscate the short name of the host with an incremented counter
        based on the total number of obfuscated host names
        """
        if not hostname or hostname in self.skip_keys:
            return hostname
        if hostname not in self.dataset:
            ob_host = f"host{self.host_count}"
            self.hosts[hostname] = ob_host
            self.host_count += 1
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
        self.insert_to_dataset('.'.join(domain), ob_domain)
        return ob_domain

    def _new_obfuscated_domain(self, dname):
        """Generate an obfuscated domain for each subdomain name given
        """
        if dname not in self._domains:
            self._domains[dname] = f"obfuscateddomain{self.domain_count}"
            self.domain_count += 1
        return self._domains[dname]
