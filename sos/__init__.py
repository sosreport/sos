# Copyright 2010 Red Hat, Inc.
# Author: Adam Stokes <astokes@fedoraproject.org>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.


"""
This module houses the i18n setup and message function. The default is to use
gettext to internationalize messages.
"""
__version__ = "4.12.1"

import os
import re
import sys
import gettext

from argparse import ArgumentParser
from sos.options import SosListOption

gettext_dir = "/usr/share/locale"
gettext_app = "sos"
gettext.bindtextdomain(gettext_app, gettext_dir)


def _default(msg):
    return gettext.dgettext(gettext_app, msg)


_sos = _default


def join_since_values(args):
    """Join each ``--since`` and a following value that starts with a dash
    and a digit, such as ``-1days``, into the single ``--since=-1days``.

    On Python 3.12 and older, argparse takes such a value for an option, and
    fails with "expected one argument". Arguments after ``--`` are left as
    they are.

    :param args:    The command line arguments
    :type args:     ``list``

    :returns:       The arguments, with those values joined to ``--since``
    :rtype:         ``list``
    """
    joined = []
    idx = 0
    while idx < len(args):
        if args[idx] == '--':
            joined.extend(args[idx:])
            break
        look_ahead = args[idx + 1] if idx + 1 < len(args) else ''
        if args[idx] == '--since' and re.match(r'-[0-9]', look_ahead):
            joined.append(f"--since={look_ahead}")
            idx += 2
            continue
        joined.append(args[idx])
        idx += 1
    return joined


class SoS():
    """Main entrypoint for sos from the command line

    Upon initialization, this class loads the basic option parser which will
    include the options shared by support components/subcommands. This is also
    where all subcommands present in the local installation are discovered,
    loaded, and if a matching one is found, initialized.
    """

    def __init__(self, args):
        self.cmdline = args
        self._load_components()
        self._build_parser()
        if self.cmdline and self.cmdline[0] == '_complete':
            from sos.completion import SoSCompleter
            self._component = SoSCompleter(self, self.cmdline[1:])
            return
        self.cmdline = join_since_values(self.cmdline)
        self.args = self.parser.parse_args(self.cmdline)
        self._init_component()

    def _load_components(self):
        """Discover the subcommands available on the local installation"""
        # define the local subcommands that exist on the system
        # first import the necessary module, then add an entry to the dict that
        # follows the tuple format (class, [aliases]), where aliases is a list
        # of shorthand names to accept in place of the full subcommand
        # if no aliases are desired, pass an empty list
        import sos.report
        import sos.cleaner
        import sos.help
        import sos.upload
        self._components = {
            'report': (sos.report.SoSReport, ['rep']),
            'clean': (sos.cleaner.SoSCleaner, ['cleaner', 'mask']),
            'help': (sos.help.SoSHelper, []),
            'upload': (sos.upload.SoSUpload, [])
        }
        # some distros do not want pexpect as a default dep, so try to load
        # collector here, and if it fails add an entry that implies it is at
        # least present on this installation
        try:
            import sos.collector
            self._components['collect'] = (sos.collector.SoSCollector,
                                           ['collector'])
        except ModuleNotFoundError as err:
            import sos.missing
            if 'sos.collector' in str(err.msg):
                # is not locally installed - packaged separately
                self._components['collect'] = (sos.missing.MissingCollect, [])
            elif 'pexpect' in str(err.msg):
                # cannot be imported due to missing the pexpect dep
                self._components['collect'] = (sos.missing.MissingPexpect, [])
            else:
                # we failed elsewhere, re-raise the exception
                raise

    def _build_parser(self):
        """Build the top-level parser, and the parsers for each component"""
        _com_string = ''
        for com, value in self._components.items():
            aliases = value[1]
            aliases.insert(0, com)
            _com = ', '.join(aliases)
            desc = value[0].desc
            _com_string += (f"\t{_com:<30}{desc}\n")
        usage_string = ("%(prog)s <component> [options]\n\n"
                        "Available components:\n")
        usage_string = usage_string + _com_string
        epilog = "See `sos <component> --help` for more information"
        self.parser = ArgumentParser(usage=usage_string, epilog=epilog)
        self.parser.register('action', 'extend', SosListOption)
        self.parser.add_argument(
            '--version', action='version',
            version=f"sos version {__version__}"
        )
        # set the component subparsers
        self.subparsers = self.parser.add_subparsers(
            dest='component',
            metavar='component',
            help='sos component to run'
        )
        self.subparsers.required = True
        # now build the parser for each component.
        # this needs to be done here, as otherwise --help will be unavailable
        # for the component subparsers
        for comp, value in self._components.items():
            _com_subparser = self.subparsers.add_parser(
                comp,
                aliases=value[1],
                prog=f"sos {comp}"
            )
            _com_subparser.usage = f"sos {comp} [options]"
            _com_subparser.register('action', 'extend', SosListOption)
            self._add_common_options(_com_subparser)
            value[0].add_parser_options(parser=_com_subparser)
            _com_subparser.set_defaults(component=comp)

    def _add_common_options(self, parser):
        """Adds the options shared across components to the parser
        """
        global_grp = parser.add_argument_group('Global Options')
        global_grp.add_argument("--batch", default=False, action="store_true",
                                help="Do not prompt interactively")
        global_grp.add_argument("--config-file", type=str, action="store",
                                dest="config_file",
                                default="/etc/sos/sos.conf",
                                help="specify alternate configuration file")
        global_grp.add_argument("--debug", action="store_true", dest="debug",
                                help="enable interactive debugging using the "
                                     "python debugger")
        global_grp.add_argument("-q", "--quiet", action="store_true",
                                dest="quiet", default=False,
                                help="only print fatal errors")
        global_grp.add_argument("-s", "--sysroot", action="store",
                                dest="sysroot", default=None,
                                help="system rootdir path (default='/')")
        global_grp.add_argument("--tmp-dir", action="store", dest="tmp_dir",
                                default=None,
                                help="specify alternate temporary directory")
        global_grp.add_argument("-t", "--threads", action="store",
                                dest="threads", default=4, type=int,
                                help="Number of threads to use")
        global_grp.add_argument("-v", "--verbose", action="count",
                                dest="verbosity", default=0,
                                help="increase verbosity")

        global_grp.add_argument('-z', '--compression-type',
                                dest="compression_type",
                                choices=['auto', 'gzip', 'xz',
                                         'none'],
                                help="compression technology to use")

        # Group to make tarball encryption (via GPG/password) exclusive
        encrypt_grp = global_grp.add_mutually_exclusive_group()
        encrypt_grp.add_argument("--encrypt", default=False,
                                 action="store_true",
                                 help=("Encrypt the archive, either prompting "
                                       "for a password/key or referencing "
                                       "an environment variable"))
        encrypt_grp.add_argument("--encrypt-key",
                                 help="Encrypt the archive using a GPG "
                                      "key-pair")
        encrypt_grp.add_argument("--encrypt-pass",
                                 help="Encrypt the archive using a password")

    def _init_component(self):
        """Determine which component has been requested by the user, and then
        initialize that component.
        """
        _com = self.args.component
        if _com not in self._components:
            print(f"Unknown subcommand '{_com}' specified")
        try:
            _to_load = self._components[_com][0]
            if _to_load.root_required and not os.getuid() == 0:
                raise Exception("Component must be run with root privileges")
            self._component = _to_load(self.parser, self.args, self.cmdline)

        except Exception as err:
            print(f"Could not initialize '{_com}': {err}")
            if self.args.debug:
                raise err
            sys.exit(1)

    def execute(self):
        self._component.execute()

# vim: set et ts=4 sw=4 :
