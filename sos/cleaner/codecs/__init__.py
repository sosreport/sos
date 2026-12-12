# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""Stateless encoding and decoding helpers for network addresses and related
identifiers shared across ``sos.cleaner.parsers`` and ``sos.cleaner.finders``.

Why this package is separate
----------------------------
``sos.cleaner`` splits text scrubbing across three layers:

1. ``sos.cleaner.codecs`` (this package) -- Pure, stateless conversion and
   low-level extraction helpers that translate between a canonical map key
   (such as ``10.44.17.24``, ``2001:db8::1``, or ``52:54:00:12:34:56``) and
   the wire, kernel, or tool-specific representations found in collected
   files (hex octets, byte-swapped ``/proc/net`` socket words, reverse DNS
   labels, EUI-64 interface IDs, unpadded DUIDs, ``tc u32`` matches, etc.).
   Modules here do not own obfuscation maps, do not decide whether an item
   should be allocated or skipped, and do not claim spans on a line.

2. ``sos.cleaner.finders`` -- Pluggable format detectors (``Finder``
   subclasses) that attach to a single map, scope themselves to specific
   files or lookup-only passes, and delegate the actual encoding/decoding
   math to helpers in this package.

3. ``sos.cleaner.parsers`` -- Top-level domain orchestrators (one per map
   and ``--disable-parsers`` target) that own a ``SoSMap``, discover and run
   their map's finders, and coordinate ``LineClaims`` precedence.

Because ``parsers`` imports ``finders`` (via ``finders_for()``), placing
shared encoding helpers inside ``parsers`` creates a package-level import
cycle whenever a finder imports them (Python must execute
``sos/cleaner/parsers/__init__.py`` before loading any submodule under
``parsers``). Keeping these helpers in ``codecs`` enforces a strict one-way
dependency graph (``codecs`` <- ``finders`` <- ``parsers``) and keeps the
helpers reusable across maps (for example, the MAC parser and EUI-64 finder
both reuse IPv6 ``/proc/net`` and ``netstat`` helpers from ``codecs.ipv6``).

Contributor rules
-----------------
- Leaf package: Modules in ``sos.cleaner.codecs`` may only import from the
  Python standard library and other modules in ``sos.cleaner.codecs``. They
  must never import from ``parsers``, ``finders``, ``mappings``,
  ``preppers``, ``archives``, or ``engine``.
- Where new code goes: Add pure format conversion or layout-parsing
  functions shared by multiple parsers/finders here; add new file- or
  format-specific detection rules as ``Finder`` subclasses in
  ``sos.cleaner.finders``.
"""

# vim: set et ts=4 sw=4 :
