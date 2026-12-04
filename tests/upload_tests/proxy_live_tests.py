# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
"""Live end-to-end tests for uploads through a forward proxy.

Each test starts, on loopback only:

- an HTTPS upload endpoint using a throwaway self-signed certificate
- a squid forward proxy, optionally requiring basic authentication

and then runs `sos upload --batch` against the endpoint through the proxy.
squid's access log proves the upload was tunneled through the proxy rather
than sent directly. The tests are skipped when squid or openssl are not
installed.
"""
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from avocado import Test
from sos_tests import SOS_REPO_ROOT, SOS_TEST_BIN

SQUID_DIRS = ('/usr/sbin', '/usr/local/sbin', '/sbin')
NCSA_HELPER_DIRS = ('/usr/lib64/squid', '/usr/lib/squid',
                    '/usr/libexec/squid', '/usr/lib/squid3')

PROXY_USER = 'sosproxyuser'
PROXY_PASS = 'Pr0xy-Secret'
ARCHIVE_DATA = b'sos proxy live test archive\n' * 64


def find_binary(name, extra_dirs=()):
    found = shutil.which(name)
    if found:
        return found
    for directory in extra_dirs:
        path = os.path.join(directory, name)
        if os.access(path, os.X_OK):
            return path
    return None


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def wait_for_port(port, proc, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=1):
                return True
        except OSError:
            time.sleep(0.2)
    return False


class UploadHandler(BaseHTTPRequestHandler):
    """Records every PUT/POST it receives on the server object."""

    def _record(self):
        length = int(self.headers.get('Content-Length', 0))
        self.server.received.append({
            'method': self.command,
            'path': self.path,
            'body': self.rfile.read(length),
        })
        self.send_response(201)
        self.send_header('Content-Length', '0')
        self.end_headers()

    do_PUT = _record
    do_POST = _record

    def log_message(self, *_args):  # pylint: disable=arguments-differ
        pass


class LiveProxyUploadTest(Test):
    """PX-15 - Live upload through a loopback squid forward proxy

    :avocado: tags=stageone
    """

    squid = None
    server = None

    def setUp(self):
        self.squid_bin = find_binary('squid', SQUID_DIRS)
        openssl = find_binary('openssl')
        if not self.squid_bin:
            self.cancel('squid is not installed')
        if not openssl:
            self.cancel('openssl is not installed')

        self.tmp = os.path.join(self.workdir, 'proxy-live')
        os.makedirs(self.tmp, exist_ok=True)
        self.archive = os.path.join(self.tmp, 'sosreport-proxytest.tar.xz')
        with open(self.archive, 'wb') as archive:
            archive.write(ARCHIVE_DATA)

        self._start_upload_server(openssl)

    def tearDown(self):
        if self.squid:
            self.squid.terminate()
            try:
                self.squid.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.squid.kill()
                self.squid.wait()
        if self.server:
            self.server.shutdown()
            self.server.server_close()

    # ------------------------------------------------------------------
    # fixtures
    # ------------------------------------------------------------------

    def _start_upload_server(self, openssl):
        cert = os.path.join(self.tmp, 'cert.pem')
        key = os.path.join(self.tmp, 'key.pem')
        subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048',
                        '-nodes', '-keyout', key, '-out', cert, '-days', '1',
                        '-subj', '/CN=127.0.0.1'],
                       check=True, capture_output=True, timeout=60)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), UploadHandler)
        self.server.received = []
        self.server.socket = context.wrap_socket(self.server.socket,
                                                 server_side=True)
        self.upload_port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    def _start_squid(self, auth=False):
        self.proxy_port = free_port()
        self.access_log = os.path.join(self.tmp, 'access.log')
        cache_log = os.path.join(self.tmp, 'cache.log')
        config = [
            f'http_port 127.0.0.1:{self.proxy_port}',
            f'pid_filename {self.tmp}/squid.pid',
            f'cache_log {cache_log}',
            f'access_log stdio:{self.access_log}',
            f'coredump_dir {self.tmp}',
            'cache deny all',
            'shutdown_lifetime 0 seconds',
        ]
        if auth:
            helper = None
            for directory in NCSA_HELPER_DIRS:
                path = os.path.join(directory, 'basic_ncsa_auth')
                if os.access(path, os.X_OK):
                    helper = path
                    break
            if not helper:
                self.cancel('squid basic_ncsa_auth helper is not installed')
            passwd = os.path.join(self.tmp, 'htpasswd')
            hashed = subprocess.run(
                [find_binary('openssl'), 'passwd', '-apr1', PROXY_PASS],
                check=True, capture_output=True, text=True,
                timeout=30).stdout.strip()
            with open(passwd, 'w', encoding='utf-8') as pfile:
                pfile.write(f'{PROXY_USER}:{hashed}\n')
            config += [
                f'auth_param basic program {helper} {passwd}',
                'auth_param basic realm sos-proxy-test',
                'acl authenticated proxy_auth REQUIRED',
                'http_access deny !authenticated',
            ]
        config += ['http_access allow localhost', 'http_access deny all']

        conf = os.path.join(self.tmp, 'squid.conf')
        with open(conf, 'w', encoding='utf-8') as cfile:
            cfile.write('\n'.join(config) + '\n')

        # pylint: disable=consider-using-with
        self.squid = subprocess.Popen([self.squid_bin, '-N', '-f', conf],
                                      stdout=subprocess.DEVNULL,
                                      stderr=subprocess.STDOUT)
        if not wait_for_port(self.proxy_port, self.squid):
            log = ''
            if os.path.exists(cache_log):
                with open(cache_log, encoding='utf-8') as lfile:
                    log = lfile.read()[-2000:]
            self.fail(f'squid did not start on port {self.proxy_port}:\n'
                      f'{log}')

    def _sos_bin(self):
        # Mirror BaseSoSTest.sos_bin so that installed-package runs test the
        # installed sos and local runs test the checkout
        if self.params.get('TESTLOCAL') == 'true':
            return shutil.which('sos') or SOS_TEST_BIN
        return SOS_TEST_BIN

    def _upload(self, *proxy_args):
        env = {k: v for k, v in os.environ.items()
               if not k.lower().endswith('_proxy')}
        cmd = [self._sos_bin(), 'upload', '--batch',
               '--upload-target', 'generic',
               '--upload-url', f'https://127.0.0.1:{self.upload_port}/up',
               '--upload-method', 'put', '--upload-no-ssl-verify',
               '--upload-user', 'uploader', '--upload-pass', 'uploadpw',
               '--proxy-host', '127.0.0.1',
               '--proxy-port', str(self.proxy_port),
               *proxy_args, self.archive]
        return subprocess.run(cmd, capture_output=True, text=True, env=env,
                              cwd=SOS_REPO_ROOT, timeout=120, check=False)

    def _access_log(self):
        # squid writes the access log asynchronously
        for _ in range(25):
            if os.path.exists(self.access_log):
                with open(self.access_log, encoding='utf-8') as lfile:
                    content = lfile.read()
                if content:
                    return content
            time.sleep(0.2)
        return ''

    def _assert_uploaded_through_proxy(self, result, user=None):
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn('uploaded successfully', output)
        self.assertEqual(len(self.server.received), 1, output)
        self.assertEqual(self.server.received[0]['method'], 'PUT')
        self.assertEqual(self.server.received[0]['body'], ARCHIVE_DATA)
        log = self._access_log()
        self.assertIn(f'CONNECT 127.0.0.1:{self.upload_port}', log)
        if user:
            self.assertIn(user, log)
        self.assertNotIn(PROXY_PASS, output)

    # ------------------------------------------------------------------
    # tests
    # ------------------------------------------------------------------

    def test_upload_through_unauthenticated_proxy(self):
        self._start_squid(auth=False)
        result = self._upload()
        self._assert_uploaded_through_proxy(result)

    def test_upload_through_authenticated_proxy(self):
        self._start_squid(auth=True)
        result = self._upload('--proxy-user', PROXY_USER,
                              '--proxy-pass', PROXY_PASS)
        self._assert_uploaded_through_proxy(result, user=PROXY_USER)

    def test_wrong_proxy_password_fails(self):
        self._start_squid(auth=True)
        result = self._upload('--proxy-user', PROXY_USER,
                              '--proxy-pass', 'wrong-password')
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn('Upload attempt failed', output)
        self.assertEqual(self.server.received, [])
        self.assertIn('407', self._access_log())

    def test_missing_proxy_credentials_fails(self):
        self._start_squid(auth=True)
        result = self._upload()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertEqual(self.server.received, [])

# vim: set et ts=4 sw=4 :
