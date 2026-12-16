# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
"""Stage one tests for the --proxy-* upload options.

The logic-level classes use avocado's unittest-style Test with
unittest.mock, so they do not need root or network access. The
command-line classes run the sos binary like the other stage one tests.
"""
import argparse
import importlib.util
import os
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from avocado import Test, skipUnless
from sos_tests import StageOneOutputTest

from sos.policies.auth import DeviceAuthorizationClass
from sos.report import SoSReport
from sos.upload import SoSUpload
from sos.upload.targets import UploadTarget, check_netcat_syntax
from sos.upload.targets.redhat import RHELUploadTarget

PEXPECT_LOADED = importlib.util.find_spec('pexpect') is not None

PROXY_FLAGS = ['--proxy-user', '--proxy-pass', '--proxy-protocol',
               '--proxy-host', '--proxy-port']
PROXY_DESTS = ['proxy_user', 'proxy_password', 'proxy_protocol',
               'proxy_host', 'proxy_port']

PROXY_HOST = 'proxy.example.com'
PROXY_PORT = '3128'
PROXY_URL = f'http://{PROXY_HOST}:{PROXY_PORT}'
PROXIES = {'http': PROXY_URL, 'https': PROXY_URL}

NCAT_VERSION = b'Ncat: Version 7.92 ( https://nmap.org/ncat )\n'
OPENBSD_USAGE = (b'usage: nc [-46CDdFhklNnrStUuvZz] [-I length] '
                 b'[-i interval] [-M ttl]\n'
                 b'\t-X proto\tProxy protocol: "4", "5" (SOCKS) or '
                 b'"connect"\n'
                 b'\t-x addr[:port]\tSpecify proxy address and port\n')

MISSING_ARCHIVE = '/nonexistent/sos-upload-proxy-stageone.tar.xz'


def make_opts(**overrides):
    """Stand-in for parsed `sos upload` options, built from the
    component's arg_defaults so a new option cannot go missing."""
    values = dict(SoSUpload.arg_defaults)
    values.update({'batch': True, 'quiet': False, 'case_id': ''})
    values.update(overrides)
    return SimpleNamespace(**values)


def make_target(cls=UploadTarget, opts=None, **attrs):
    """Build an upload target without running __init__/pre_work."""
    target = cls.__new__(cls)
    target.ui_log = MagicMock()
    target.commons = {'cmdlineopts': opts or make_opts(),
                      'policy': MagicMock()}
    for name in ('upload_url', 'upload_user', 'upload_password',
                 'upload_directory', 'upload_s3_access_key',
                 'upload_s3_bucket', 'upload_s3_endpoint',
                 'upload_s3_object_prefix', 'upload_s3_region',
                 'upload_s3_secret_key'):
        setattr(target, name, None)
    target.upload_archive_name = ''
    for name, value in attrs.items():
        setattr(target, name, value)
    return target


def proxied_target(cls=UploadTarget, proxy_opts=None, **attrs):
    """Build a target with the default test proxy configured."""
    target = make_target(cls, **attrs)
    opts = {'proxy_host': PROXY_HOST, 'proxy_port': PROXY_PORT}
    opts.update(proxy_opts or {})
    target.configure_proxy(make_opts(**opts))
    return target


def fake_netcat(version=b'', usage=b''):
    """Fake subprocess.run answering `nc --version` and `nc -h`."""
    def run(cmd, **_kwargs):
        if cmd[1] == '--version':
            return subprocess.CompletedProcess(cmd, 0, stdout=version,
                                               stderr=b'')
        return subprocess.CompletedProcess(cmd, 1, stdout=b'',
                                           stderr=usage)
    return run


def parse(component, args):
    parser = argparse.ArgumentParser()
    component.add_parser_options(parser)
    return parser.parse_args(args)


# --------------------------------------------------------------------------
# Deliverable 4 - command line options and help output
# --------------------------------------------------------------------------

class ProxyOptionParsingTest(Test):
    """PX-01 - The --proxy-* options parse into the expected options

    :avocado: tags=stageone
    """

    def test_upload_proxy_pass_dest(self):
        opts = parse(SoSUpload, ['--proxy-pass', 's3cret'])
        self.assertEqual(opts.proxy_password, 's3cret')

    def test_report_proxy_pass_dest(self):
        opts = parse(SoSReport, ['--proxy-pass', 's3cret'])
        self.assertEqual(opts.proxy_password, 's3cret')

    def test_all_proxy_values_parsed(self):
        for component in (SoSUpload, SoSReport):
            opts = parse(component, [
                '--proxy-user', 'u', '--proxy-pass', 'p',
                '--proxy-protocol', 'https', '--proxy-host', 'h',
                '--proxy-port', '8080'])
            self.assertEqual(
                [getattr(opts, d) for d in PROXY_DESTS],
                ['u', 'p', 'https', 'h', '8080'])

    def test_invalid_protocol_rejected(self):
        for component in (SoSUpload, SoSReport):
            with patch('sys.stderr'):
                with self.assertRaises(SystemExit):
                    parse(component, ['--proxy-protocol', 'socks5'])


class ProxyArgDefaultsTest(Test):
    """PX-02 - Known risk (a): proxy defaults are consistent between the
    parsers and the SoSReport, SoSUpload and UploadTarget arg_defaults

    :avocado: tags=stageone
    """

    def test_parser_defaults_match_arg_defaults(self):
        for component in (SoSUpload, SoSReport):
            opts = vars(parse(component, []))
            for dest in PROXY_DESTS:
                self.assertEqual(opts[dest], component.arg_defaults[dest],
                                 f"{component.__name__}.{dest}")

    def test_protocol_default_is_http_everywhere(self):
        for defaults in (SoSUpload.arg_defaults, SoSReport.arg_defaults,
                         UploadTarget.arg_defaults):
            self.assertEqual(defaults['proxy_protocol'], 'http')


class UploadProxyHelpTest(StageOneOutputTest):
    """PX-03 - `sos upload --help` documents every proxy flag

    :avocado: tags=stageone
    """

    sos_cmd = 'upload --help'

    def test_proxy_group_shown(self):
        self.assertOutputContains('HTTP/HTTPS Proxy Options:')

    def test_proxy_flags_documented(self):
        for flag in PROXY_FLAGS:
            self.assertOutputContains(flag)
        self.assertOutputContains(r'\{http,https\}')


class ReportProxyHelpTest(StageOneOutputTest):
    """PX-04 - `sos report --help` documents every proxy flag

    :avocado: tags=stageone
    """

    sos_cmd = 'report --help'

    def test_proxy_group_shown(self):
        self.assertOutputContains('HTTP/HTTPS Proxy Options:')

    def test_proxy_flags_documented(self):
        for flag in PROXY_FLAGS:
            self.assertOutputContains(flag)
        self.assertOutputContains(r'\{http,https\}')


class UploadInvalidProxyProtocolTest(StageOneOutputTest):
    """PX-05 - An unsupported --proxy-protocol is rejected by argparse

    :avocado: tags=stageone
    """

    _exception_expected = True
    sos_cmd = f'upload --proxy-protocol socks5 {MISSING_ARCHIVE}'

    def test_invalid_choice_reported(self):
        self.assertOutputContains(
            "argument --proxy-protocol: invalid choice: 'socks5'")


# --------------------------------------------------------------------------
# Deliverable 2 - generate_proxy_list() and the credential prompts
# --------------------------------------------------------------------------

class GenerateProxyListTest(Test):
    """PX-06 - Proxy URL construction for requests

    :avocado: tags=stageone
    """

    def _configure(self, **opts):
        target = make_target()
        target.configure_proxy(make_opts(**opts))
        return target

    def test_no_proxy_host_means_no_proxies(self):
        self.assertIsNone(self._configure().get_proxy_list())

    def test_unauthenticated_proxy(self):
        target = self._configure(proxy_host=PROXY_HOST,
                                 proxy_port=PROXY_PORT)
        self.assertEqual(target.get_proxy_list(), PROXIES)

    def test_authenticated_proxy_credentials_are_url_encoded(self):
        target = self._configure(proxy_host=PROXY_HOST,
                                 proxy_port=PROXY_PORT,
                                 proxy_protocol='https',
                                 proxy_user='dom\\user',
                                 proxy_password='p@ss:w/rd')
        self.assertEqual(
            target.get_proxy_list(),
            dict.fromkeys(('http', 'https'),
                          'https://dom%5Cuser:p%40ss%3Aw%2Frd@'
                          f'{PROXY_HOST}:{PROXY_PORT}'))

    def test_missing_port_ignores_proxy(self):
        target = self._configure(proxy_host=PROXY_HOST)
        self.assertIsNone(target.get_proxy_list())
        target.ui_log.error.assert_called_once()

    def test_missing_host_ignores_proxy(self):
        target = self._configure(proxy_port=PROXY_PORT)
        self.assertIsNone(target.get_proxy_list())

    def test_password_without_user_is_ignored(self):
        target = self._configure(proxy_host=PROXY_HOST,
                                 proxy_port=PROXY_PORT, proxy_password='pw')
        self.assertIsNone(target.get_proxy_password())
        self.assertEqual(target.get_proxy_list(), PROXIES)

    def test_existing_list_is_returned_unchanged(self):
        target = self._configure(proxy_host=PROXY_HOST,
                                 proxy_port=PROXY_PORT)
        first = target.get_proxy_list()
        target.proxy_host = 'other.example.com'
        self.assertIs(target.generate_proxy_list(use_prompts=False), first)

    def test_proxy_list_is_per_instance(self):
        first = self._configure(proxy_host='one.example.com',
                                proxy_port='1')
        second = self._configure(proxy_host='two.example.com',
                                 proxy_port='2')
        self.assertIn('one.example.com', first.get_proxy_list()['http'])
        self.assertIn('two.example.com', second.get_proxy_list()['http'])

    def test_component_without_proxy_options(self):
        # sos collect hooks into sos upload but has no --proxy-* options
        target = make_target()
        target.configure_proxy(SimpleNamespace(batch=True, quiet=False))
        self.assertIsNone(target.get_proxy_list())
        self.assertEqual(target.get_proxy_protocol(), 'http')


class NonInteractiveProxyTest(Test):
    """PX-07 - Known risk (c): batch and quiet runs never prompt, and a
    user without a password proceeds without a password

    :avocado: tags=stageone
    """

    def _configure(self, **opts):
        target = make_target()
        with patch('builtins.input') as prompt, \
                patch('sos.upload.targets.getpass') as getpass:
            target.configure_proxy(make_opts(proxy_host=PROXY_HOST,
                                             proxy_port=PROXY_PORT, **opts))
        prompt.assert_not_called()
        getpass.assert_not_called()
        return target

    def test_batch_user_without_password(self):
        target = self._configure(batch=True, proxy_user='user')
        self.assertEqual(target.get_proxy_list()['http'],
                         f'http://user@{PROXY_HOST}:{PROXY_PORT}')
        target.ui_log.warning.assert_called_once()
        self.assertIn('without a password',
                      target.ui_log.warning.call_args.args[0])

    def test_quiet_user_without_password(self):
        target = self._configure(batch=False, quiet=True, proxy_user='user')
        self.assertEqual(target.get_proxy_list()['http'],
                         f'http://user@{PROXY_HOST}:{PROXY_PORT}')

    def test_quiet_with_credentials(self):
        target = self._configure(batch=False, quiet=True, proxy_user='user',
                                 proxy_password='pw')
        self.assertEqual(target.get_proxy_list()['http'],
                         f'http://user:pw@{PROXY_HOST}:{PROXY_PORT}')

    def test_batch_without_credentials(self):
        target = self._configure(batch=True)
        self.assertEqual(target.get_proxy_list(), PROXIES)


class InteractiveProxyTest(Test):
    """PX-08 - Interactive prompting: user, then password, then a y/N
    confirmation when a user is given without a password

    :avocado: tags=stageone
    """

    def _configure(self, inputs, password='', **opts):
        target = make_target()
        with patch('builtins.input', side_effect=inputs) as prompt, \
                patch('sos.upload.targets.getpass',
                      return_value=password) as getpass:
            target.configure_proxy(make_opts(batch=False,
                                             proxy_host=PROXY_HOST,
                                             proxy_port=PROXY_PORT, **opts))
        return target, prompt, getpass

    def test_prompts_for_user_and_password(self):
        target, _, getpass = self._configure(['user'], password='pw')
        getpass.assert_called_once()
        self.assertEqual(target.get_proxy_list()['http'],
                         f'http://user:pw@{PROXY_HOST}:{PROXY_PORT}')

    def test_empty_user_means_no_auth(self):
        target, _, getpass = self._configure([''])
        getpass.assert_not_called()
        self.assertEqual(target.get_proxy_list(), PROXIES)

    def test_cmdline_credentials_skip_prompts(self):
        target, prompt, getpass = self._configure(
            [], proxy_user='user', proxy_password='pw')
        prompt.assert_not_called()
        getpass.assert_not_called()
        self.assertIn('user:pw@', target.get_proxy_list()['http'])

    def test_no_password_confirmed_with_y(self):
        target, prompt, _ = self._configure(['user', 'y'])
        self.assertIn('without an accompanying password',
                      prompt.call_args.args[0])
        self.assertEqual(target.get_proxy_list()['http'],
                         f'http://user@{PROXY_HOST}:{PROXY_PORT}')

    def test_no_password_declined_exits(self):
        for answer in ('n', '', 'no'):
            with self.assertRaises(SystemExit) as exit_info:
                self._configure(['user', answer])
            self.assertEqual(exit_info.exception.code, 1)


# --------------------------------------------------------------------------
# Deliverable 1 - check_netcat_syntax()
# --------------------------------------------------------------------------

class CheckNetcatSyntaxTest(Test):
    """PX-09 - ProxyCommand construction for the local netcat

    :avocado: tags=stageone
    """

    def _check(self, run, *args):
        with patch('sos.upload.targets.subprocess.run', side_effect=run):
            return check_netcat_syntax(PROXY_HOST, PROXY_PORT, *args)

    def test_ncat_unauthenticated(self):
        cmd, ok = self._check(fake_netcat(version=NCAT_VERSION))
        self.assertTrue(ok)
        self.assertEqual(cmd, 'nc --proxy-type http --proxy '
                              f'{PROXY_HOST}:{PROXY_PORT} %h %p')

    def test_ncat_authenticated_is_quoted(self):
        cmd, ok = self._check(fake_netcat(version=NCAT_VERSION),
                              'user', "pa ss'%")
        self.assertTrue(ok)
        self.assertEqual(cmd, 'nc --proxy-type http --proxy '
                              f'{PROXY_HOST}:{PROXY_PORT} '
                              "--proxy-auth 'user:pa ss'\"'\"'%%' %h %p")

    def test_openbsd_unauthenticated(self):
        cmd, ok = self._check(fake_netcat(usage=OPENBSD_USAGE))
        self.assertTrue(ok)
        self.assertEqual(cmd,
                         f'nc -X connect -x {PROXY_HOST}:{PROXY_PORT} %h %p')

    def test_openbsd_user_only(self):
        cmd, ok = self._check(fake_netcat(usage=OPENBSD_USAGE), 'user')
        self.assertTrue(ok)
        self.assertEqual(cmd, f'nc -X connect -x {PROXY_HOST}:{PROXY_PORT} '
                              '-P user %h %p')

    def test_openbsd_cannot_use_password(self):
        msg, ok = self._check(fake_netcat(usage=OPENBSD_USAGE), 'user', 'pw')
        self.assertFalse(ok)
        self.assertIn('install ncat', msg)

    def test_unrecognised_netcat(self):
        msg, ok = self._check(fake_netcat(usage=b'usage: nc host port\n'))
        self.assertFalse(ok)
        self.assertIn('No supported netcat', msg)

    def test_netcat_not_installed(self):
        def run(*_args, **_kwargs):
            raise FileNotFoundError('nc')
        msg, ok = self._check(run)
        self.assertFalse(ok)
        self.assertIn('No supported netcat', msg)

    def test_netcat_probe_timeout(self):
        def run(cmd, **_kwargs):
            raise subprocess.TimeoutExpired(cmd, 5)
        msg, ok = self._check(run)
        self.assertFalse(ok)
        self.assertIn('No supported netcat', msg)

    def test_ncat_password_is_on_the_command_line(self):
        """Known risk (b): the proxy password is part of the ncat
        ProxyCommand, so it is visible in `ps` while sftp runs, even
        when it was entered at the interactive prompt."""
        cmd, ok = self._check(fake_netcat(version=NCAT_VERSION),
                              'user', 'Secr3t')
        self.assertTrue(ok)
        self.assertIn('--proxy-auth user:Secr3t', cmd)


# --------------------------------------------------------------------------
# Deliverable 3 - proxies= reaches requests
# --------------------------------------------------------------------------

class GenericTransferWiringTest(Test):
    """PX-10 - The generic target passes the proxies to requests

    :avocado: tags=stageone
    """

    def _target(self):
        return proxied_target(upload_url='https://example.com/api',
                              upload_user='uploader',
                              upload_password='sup3rs3cret')

    def test_put_uses_proxies(self):
        with patch('sos.upload.targets.requests') as requests:
            self._target()._upload_https_put(MagicMock())
        self.assertEqual(requests.put.call_args.kwargs['proxies'], PROXIES)

    def test_post_uses_proxies(self):
        archive = MagicMock()
        archive.name = '/tmp/archive.tar.xz'
        with patch('sos.upload.targets.requests') as requests:
            self._target()._upload_https_post(archive)
        self.assertEqual(requests.post.call_args.kwargs['proxies'],
                         PROXIES)

    def test_no_proxy_passes_none(self):
        target = make_target(upload_url='https://example.com/api',
                             upload_user='u', upload_password='p')
        target.configure_proxy(make_opts())
        with patch('sos.upload.targets.requests') as requests:
            target._upload_https_put(MagicMock())
        self.assertIsNone(requests.put.call_args.kwargs['proxies'])


class RedHatTransferWiringTest(Test):
    """PX-11 - Every Red Hat upload API request uses the proxies

    :avocado: tags=stageone
    """

    def setUp(self):
        self.patchers = [
            patch('sos.upload.targets.redhat.REQUESTS_LOADED', True),
        ]
        for patcher in self.patchers:
            patcher.start()
        fd, self.archive_path = tempfile.mkstemp(suffix='.tar.xz')
        os.write(fd, b'sos archive contents')
        os.close(fd)

    def tearDown(self):
        for patcher in self.patchers:
            patcher.stop()
        os.unlink(self.archive_path)

    def _target(self):
        target = proxied_target(RHELUploadTarget,
                                upload_url=RHELUploadTarget.RH_API_HOST)
        target._device_token = 'devtoken'
        target._upload_session_details = {'attachmentId': 'a1',
                                          'uploadId': 'u1'}
        return target

    @staticmethod
    def _response(status=200, payload=None, headers=None):
        response = MagicMock(status_code=status, text='{}',
                             headers=headers or {})
        response.json.return_value = payload or {}
        return response

    def test_session_and_simple_put_use_proxies(self):
        target = self._target()
        with patch('sos.upload.targets.redhat.requests') as requests, \
                open(self.archive_path, 'rb') as archive:
            requests.post.return_value = self._response(
                payload={'presignedUrl': 'https://s3.example.com/obj'})
            requests.put.return_value = self._response()
            self.assertIsNotNone(target.simple_http_upload(archive))
        self.assertEqual(requests.post.call_args.kwargs['proxies'],
                         PROXIES)
        self.assertEqual(requests.put.call_args.kwargs['proxies'], PROXIES)

    def test_chunk_put_uses_proxies(self):
        target = self._target()
        size = os.path.getsize(self.archive_path)
        with patch('sos.upload.targets.redhat.requests') as requests:
            requests.put.return_value = self._response(
                headers={'ETag': '"etag1"'})
            result = target._upload_chunk(
                self.archive_path,
                {'part_number': 1, 'size': size, 'offset': 0},
                'https://s3.example.com/part1')
        self.assertTrue(result['success'])
        self.assertEqual(requests.put.call_args.kwargs['proxies'], PROXIES)

    def test_complete_uses_proxies(self):
        target = self._target()
        with patch('sos.upload.targets.redhat.requests') as requests:
            requests.post.return_value = self._response()
            target._complete_upload({'parts': []})
        self.assertEqual(requests.post.call_args.kwargs['proxies'],
                         PROXIES)

    def test_abort_uses_proxies(self):
        target = self._target()
        with patch('sos.upload.targets.redhat.requests') as requests:
            requests.delete.return_value = self._response()
            target._abort_upload()
        self.assertEqual(requests.delete.call_args.kwargs['proxies'],
                         PROXIES)

    def test_sftp_token_requests_use_proxies(self):
        payload = '{"username": "rhuser", "token": "rhtoken"}'
        for device_token in ('devtoken', None):
            target = self._target()
            target._device_token = device_token
            target.upload_url = RHELUploadTarget.RH_SFTP_HOST
            with patch('sos.upload.targets.redhat.requests') as requests, \
                    patch('sos.upload.targets.redhat.'
                          'DeviceAuthorizationClass',
                          side_effect=Exception('end user denied')), \
                    patch.object(UploadTarget, 'upload_sftp',
                                 return_value=True):
                requests.post.return_value = MagicMock(status_code=200,
                                                       text=payload)
                self.assertTrue(target.upload_sftp())
            self.assertEqual(requests.post.call_args.kwargs['proxies'],
                             PROXIES)

    def test_device_auth_receives_proxies(self):
        target = self._target()
        target._upload_multipart = False
        auth = MagicMock()
        auth.get_access_token.return_value = 'freshtoken'
        with patch('sos.upload.targets.redhat.DeviceAuthorizationClass',
                   return_value=auth) as device_auth, \
                patch.object(RHELUploadTarget, 'simple_http_upload',
                             return_value=MagicMock()), \
                open(self.archive_path, 'rb') as archive:
            target._upload_https_post(archive)
        self.assertEqual(device_auth.call_args.kwargs['proxies'], PROXIES)

    def test_preauthorize_receives_proxies(self):
        target = self._target()
        auth = MagicMock()
        auth.get_access_token.return_value = 'freshtoken'
        with patch('sos.upload.targets.redhat.DeviceAuthorizationClass',
                   return_value=auth) as device_auth:
            target.preauthorize()
        self.assertEqual(device_auth.call_args.kwargs['proxies'], PROXIES)


class DeviceAuthWiringTest(Test):
    """PX-12 - The SSO device authorization requests use the proxies

    :avocado: tags=stageone
    """

    def _auth(self):
        with patch.object(DeviceAuthorizationClass,
                          '_use_device_code_grant'):
            return DeviceAuthorizationClass('https://sso.example.com/device',
                                            'https://sso.example.com/token',
                                            '/tmp', proxies=PROXIES)

    def test_device_code_request(self):
        auth = self._auth()
        response = MagicMock(status_code=200)
        response.json.return_value = {'user_code': 'ABCD'}
        with patch('sos.policies.auth.requests') as requests:
            requests.post.return_value = response
            auth._request_device_code()
        self.assertEqual(requests.post.call_args.kwargs['proxies'],
                         PROXIES)

    def test_poll_and_refresh_requests(self):
        auth = self._auth()
        auth._interval = 0
        token = {'access_token': 'a', 'expires_in': 300,
                 'refresh_token': 'r', 'refresh_expires_in': 600}
        response = MagicMock(status_code=200)
        response.json.return_value = token
        with patch('sos.policies.auth.requests') as requests, \
                patch.object(DeviceAuthorizationClass,
                             'persist_refresh_token', return_value=True):
            requests.post.return_value = response
            auth.poll_for_auth_completion()
            auth._use_refresh_token_grant('r')
        self.assertEqual(requests.post.call_count, 2)
        for call in requests.post.call_args_list:
            self.assertEqual(call.kwargs['proxies'], PROXIES)


class PreauthConfiguresProxyTest(Test):
    """PX-13 - `sos upload --preauth` sets up the proxy before the
    device authorization flow runs

    :avocado: tags=stageone
    """

    def test_proxy_configured_before_preauthorize(self):
        upload = SoSUpload.__new__(SoSUpload)
        upload.opts = make_opts(preauth=True, upload_target='redhat',
                                proxy_host=PROXY_HOST,
                                proxy_port=PROXY_PORT)
        upload.from_cmdline = True
        upload.ui_log = MagicMock()
        upload.policy = MagicMock()
        target = make_target(RHELUploadTarget)
        seen = {}

        def preauthorize():
            seen['proxies'] = target.get_proxy_list()

        target.preauthorize = preauthorize
        upload.upload_targets = {'redhat': target}
        upload.upload_target = None
        upload._upload_file = None
        with patch.object(SoSUpload, 'pre_work'), \
                self.assertRaises(SystemExit) as exit_info:
            upload.execute()
        self.assertEqual(exit_info.exception.code, 0)
        self.assertEqual(seen['proxies'], PROXIES)


# --------------------------------------------------------------------------
# Deliverable 6 - the sftp ProxyCommand path
# --------------------------------------------------------------------------

@skipUnless(PEXPECT_LOADED, 'pexpect is not installed')
class SftpProxyCommandTest(Test):
    """PX-14 - upload_sftp() tunnels through the proxy with ProxyCommand

    :avocado: tags=stageone
    """

    def _target(self, **proxy_opts):
        return proxied_target(proxy_opts=proxy_opts,
                              upload_url='sftp://sftp.example.com',
                              upload_archive_name='/tmp/archive.tar.xz',
                              upload_user='sftpuser',
                              upload_password='sftppass')

    def test_proxy_command_added(self):
        child = MagicMock()
        child.expect.side_effect = [0, 0]
        child.before = ''
        with patch('sos.upload.targets.is_executable', return_value=True), \
                patch('sos.upload.targets.subprocess.run',
                      side_effect=fake_netcat(version=NCAT_VERSION)), \
                patch('pexpect.spawn', return_value=child) as spawn:
            self.assertTrue(self._target().upload_sftp())
        self.assertEqual(spawn.call_args.args, ('sftp',))
        args = spawn.call_args.kwargs['args']
        self.assertEqual(args[0], '-oProxyCommand=nc --proxy-type http '
                                  f'--proxy {PROXY_HOST}:{PROXY_PORT} %h %p')
        self.assertEqual(args[-1], 'sftpuser@sftp.example.com')

    def test_no_proxy_command_without_proxy(self):
        target = make_target(upload_url='sftp://sftp.example.com',
                             upload_archive_name='/tmp/archive.tar.xz',
                             upload_user='sftpuser',
                             upload_password='sftppass')
        target.configure_proxy(make_opts())
        child = MagicMock()
        child.expect.side_effect = [0, 0]
        child.before = ''
        with patch('sos.upload.targets.is_executable', return_value=True), \
                patch('pexpect.spawn', return_value=child) as spawn:
            self.assertTrue(target.upload_sftp())
        self.assertFalse(any('ProxyCommand' in arg
                             for arg in spawn.call_args.kwargs['args']))

    def test_no_supported_netcat_fails(self):
        def run(*_args, **_kwargs):
            raise FileNotFoundError('nc')
        with patch('sos.upload.targets.is_executable', return_value=True), \
                patch('sos.upload.targets.subprocess.run', side_effect=run), \
                patch('pexpect.spawn') as spawn:
            with self.assertRaisesRegex(Exception, 'No supported netcat'):
                self._target().upload_sftp()
        spawn.assert_not_called()

    def test_https_proxy_rejected_for_sftp(self):
        with patch('sos.upload.targets.is_executable', return_value=True):
            with self.assertRaisesRegex(Exception, 'HTTP CONNECT'):
                self._target(proxy_protocol='https').upload_sftp()

# vim: set et ts=4 sw=4 :
