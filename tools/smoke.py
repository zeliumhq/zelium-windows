#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Smoke test of a packaged zelium: starts the browser headless and checks that it works.

    smoke.py --browser PATH --helium-version 0.23.3.1 --chromium-version 159.0.8154.58 \
        [--product Zelium] [--version-flag [--version-product NAME]] [--alive 30] \
        [--attempts 2] [--no-sandbox]

Runs on Linux and Windows with nothing but Python's standard library: a copy of zelium-linux's
.github/scripts/smoke.py, keep the two in step. The checks, in order:

1. With --version-flag (Linux): `browser --version` starts with "<product> <Helium version>
   (Chromium <Chromium version>)".
2. The browser starts headless with a fresh profile, and its DevTools endpoint answers.
3. /json/version and Browser.getVersion name the expected Chromium version.
4. chrome://version shows the product's name and the Helium and Chromium versions; on Linux,
   chrome://sandbox says the renderers are sandboxed (unless --no-sandbox).
5. A page from a local HTTP server loads and runs its script (it fetches a token from the server
   and puts it in its title), and the page renders (a screenshot).
6. Until --alive seconds after the start: no target crashed, the browser still runs, the page's
   renderer still answers, and the profile holds no crash dump.
7. Browser.close ends the browser within 30 s with exit status 0.

A failure to start, connect or load the page is tried once more (--attempts) with a fresh
profile: a slow or unlucky start of a runner shouldn't stop a release, a browser that fails twice
should. A crash, a crash dump, a hang or a bad exit status is never tried again, so that a browser
that crashes every other time doesn't pass on its second try; nor is a wrong version or name. Exits 0 when everything passed, 1 otherwise; the browser's log is printed on
a failure.
"""

import argparse
import base64
import http.server
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

START_TIMEOUT = 60
PAGE_TIMEOUT = 60
CALL_TIMEOUT = 30
CLOSE_TIMEOUT = 30
LOG_TAIL_LINES = 80


class SmokeError(Exception):
    """A check failed; retry says whether another launch could pass it"""

    def __init__(self, message, retry=True):
        super().__init__(message)
        self.retry = retry


class ProtocolError(SmokeError):
    """The browser answered a call with an error; the connection itself is fine"""


def log(message):
    print(f'[{time.strftime("%H:%M:%S")}] {message}', flush=True)


# --- A WebSocket client (RFC 6455), as much of it as the DevTools protocol needs. ---

class DevTools:
    """One WebSocket connection to the browser's DevTools endpoint, with flat sessions"""

    def __init__(self, url):
        parsed = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((parsed.hostname, parsed.port), timeout=CALL_TIMEOUT)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        request = (f'GET {parsed.path} HTTP/1.1\r\nHost: {parsed.hostname}:{parsed.port}\r\n'
                   'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                   f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n')
        self.sock.sendall(request.encode())
        response = b''
        while b'\r\n\r\n' not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise SmokeError('the DevTools endpoint closed the connection during the handshake')
            response += chunk
        head, self.buffer = response.split(b'\r\n\r\n', 1)
        status = head.split(b'\r\n', 1)[0]
        if b' 101 ' not in status + b' ':
            raise SmokeError(f'the DevTools endpoint refused the WebSocket: {status.decode()}')
        self.next_id = 0
        self.events = []

    def _read(self, count):
        while len(self.buffer) < count:
            chunk = self.sock.recv(1 << 16)
            if not chunk:
                raise SmokeError('the DevTools connection closed')
            self.buffer += chunk
        data, self.buffer = self.buffer[:count], self.buffer[count:]
        return data

    def _send_frame(self, opcode, payload):
        header = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header += bytes([0x80 | length])
        elif length < 1 << 16:
            header += bytes([0x80 | 126]) + struct.pack('>H', length)
        else:
            header += bytes([0x80 | 127]) + struct.pack('>Q', length)
        mask = secrets.token_bytes(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def _message(self):
        """The next text message, answering pings on the way"""
        parts = []
        while True:
            first, second = self._read(2)
            opcode = first & 0x0F
            length = second & 0x7F
            if length == 126:
                length = struct.unpack('>H', self._read(2))[0]
            elif length == 127:
                length = struct.unpack('>Q', self._read(8))[0]
            mask = self._read(4) if second & 0x80 else None
            payload = self._read(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise SmokeError('the browser closed the DevTools connection')
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode in (0x0, 0x1, 0x2):
                parts.append(payload)
                if first & 0x80:
                    return json.loads(b''.join(parts))

    def call(self, method, params=None, session=None, timeout=CALL_TIMEOUT):
        self.next_id += 1
        message = {'id': self.next_id, 'method': method, 'params': params or {}}
        if session:
            message['sessionId'] = session
        self._send_frame(0x1, json.dumps(message).encode())
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SmokeError(f'{method} got no answer within {timeout} s')
            self.sock.settimeout(remaining)
            try:
                reply = self._message()
            except socket.timeout as error:
                raise SmokeError(f'{method} got no answer within {timeout} s') from error
            if reply.get('id') == self.next_id:
                if 'error' in reply:
                    raise ProtocolError(f'{method} failed: {reply["error"]}')
                return reply.get('result', {})
            if 'method' in reply:
                self.events.append(reply)

    def crashes(self):
        return [event for event in self.events
                if event['method'] in ('Target.targetCrashed', 'Inspector.targetCrashed')]

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# --- The local page. ---

def serve_page(token):
    """A server on 127.0.0.1 with /smoke.html, whose script fetches /token into its title"""
    page = ('<!doctype html><meta charset="utf-8"><title>loading</title>'
            '<body style="background:#2a7">zelium smoke test<script>'
            "fetch('/token').then(r => r.text())"
            ".then(t => { document.title = 'smoke:' + t + ':' + (6 * 7); })"
            "</script></body>").encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server's name)
            body, kind = {'/smoke.html': (page, 'text/html'),
                          '/token': (token.encode(), 'text/plain')}.get(self.path, (None, None))
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', f'{kind}; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --- The browser. ---

class Browser:
    """The browser process, started headless on a fresh profile"""

    def __init__(self, path, work, extra_args, env):
        self.profile = os.path.join(work, 'profile')
        self.log_path = os.path.join(work, 'browser.log')
        os.makedirs(self.profile)
        args = [path, '--headless', '--remote-debugging-port=0',
                f'--user-data-dir={self.profile}', '--no-first-run',
                '--no-default-browser-check', '--window-size=1280,800',
                '--enable-logging=stderr', *extra_args, 'about:blank']
        log('starting: ' + ' '.join(args))
        self.log_file = open(self.log_path, 'wb')  # noqa: SIM115 (closed in stop())
        kwargs = {}
        if os.name == 'nt':
            kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs['start_new_session'] = True
        self.started = time.monotonic()
        self.process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=self.log_file,
                                        stderr=subprocess.STDOUT, env=env, **kwargs)

    def endpoint(self):
        """The port the browser chose, from DevToolsActivePort in the profile"""
        active = os.path.join(self.profile, 'DevToolsActivePort')
        deadline = self.started + START_TIMEOUT
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise SmokeError(f'the browser exited with status {self.process.returncode} '
                                 'before its DevTools endpoint was up')
            try:
                with open(active, encoding='utf-8') as file:
                    lines = file.read().splitlines()
                if len(lines) >= 2 and lines[0].isdigit():
                    return int(lines[0])
            except FileNotFoundError:
                pass
            time.sleep(0.25)
        raise SmokeError(f'no DevTools endpoint within {START_TIMEOUT} s')

    def stop(self):
        if self.process.poll() is None:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/T', '/F', '/PID', str(self.process.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            else:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                self.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
        self.log_file.close()

    def log_tail(self):
        """The end of what it wrote to stderr, or of chrome_debug.log (Windows' GUI browser)"""
        lines = []
        for path in (self.log_path, os.path.join(self.profile, 'chrome_debug.log')):
            try:
                with open(path, encoding='utf-8', errors='replace') as file:
                    lines += file.read().splitlines()
            except OSError:
                pass
        return lines[-LOG_TAIL_LINES:]

    def crash_dumps(self):
        dumps = []
        for root, _, files in os.walk(self.profile):
            dumps += [os.path.join(root, name) for name in files if name.endswith('.dmp')]
        return dumps


def http_json(port, path):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}{path}', timeout=CALL_TIMEOUT) as reply:
        return json.load(reply)


def open_page(devtools, url):
    """A new tab at url, attached in flat mode: its session"""
    target = devtools.call('Target.createTarget', {'url': url})['targetId']
    session = devtools.call('Target.attachToTarget',
                            {'targetId': target, 'flatten': True})['sessionId']
    devtools.call('Inspector.enable', session=session)
    devtools.call('Runtime.enable', session=session)
    return session


def evaluate(devtools, session, expression):
    result = devtools.call('Runtime.evaluate', {'expression': expression, 'returnByValue': True},
                           session=session)
    if 'exceptionDetails' in result:
        raise ProtocolError(f'{expression} threw: {result["exceptionDetails"]}')
    return result['result'].get('value')


def wait_for(devtools, session, expression, want, what):
    deadline = time.monotonic() + PAGE_TIMEOUT
    value = error = None
    while time.monotonic() < deadline:
        try:
            value, error = evaluate(devtools, session, expression), None
        except ProtocolError as failure:  # between two documents there is nothing to evaluate in
            error = failure
        else:
            if want(value):
                return value
        if devtools.crashes():
            raise SmokeError(f'a target crashed while waiting for {what}: {devtools.crashes()}',
                             retry=False)
        time.sleep(0.25)
    raise SmokeError(f'{what}: still {value!r} after {PAGE_TIMEOUT} s'
                     + (f' ({error})' if error else ''))


def check_version_flag(path, product, helium, chromium, env):
    """`--version` on Linux: "<product> <helium> (Chromium <chromium>)", maybe with more after it"""
    try:
        out = subprocess.run([path, '--version'], capture_output=True, text=True, env=env,
                             timeout=60, check=False)
    except subprocess.TimeoutExpired as error:
        raise SmokeError('--version did not finish within 60 s', retry=False) from error
    first = (out.stdout.strip().splitlines() or [''])[0]
    log(f'--version: {first}')
    want = f'{product} {helium} (Chromium {chromium})'
    if out.returncode != 0 or not first.startswith(want):
        raise SmokeError(f'--version printed {first!r} (status {out.returncode}), '
                         f'not {want!r}{out.stderr.strip()[-500:]}', retry=False)


def run_once(args, work, env):
    browser = Browser(args.browser, work, args.extra_arg + (['--no-sandbox'] if args.no_sandbox
                                                            else []), env)
    token = secrets.token_hex(8)
    server = serve_page(token)
    devtools = None
    passed = False
    try:
        port = browser.endpoint()
        log(f'DevTools endpoint on port {port} after {time.monotonic() - browser.started:.1f} s')

        info = http_json(port, '/json/version')
        log(f'/json/version: Browser={info.get("Browser")!r}')
        browser_version = info.get('Browser', '').split('/', 1)[-1]
        if browser_version != args.chromium_version:
            raise SmokeError(f'/json/version names {info.get("Browser")!r}, not Chromium '
                             f'{args.chromium_version}', retry=False)

        devtools = DevTools(info['webSocketDebuggerUrl'])
        devtools.call('Target.setDiscoverTargets', {'discover': True})
        product = devtools.call('Browser.getVersion')['product']
        if product.split('/', 1)[-1] != args.chromium_version:
            raise SmokeError(f'Browser.getVersion names {product!r}', retry=False)

        # chrome://version: the name from the strings, Helium's version, Chromium's.
        version_page = open_page(devtools, 'chrome://version')
        text = wait_for(devtools, version_page,
                        "document.readyState == 'complete' ? document.body.innerText : ''",
                        lambda value: bool(value and value.strip()), 'chrome://version')
        summary = ' | '.join([line.strip() for line in text.splitlines() if '\t' in line][:3])
        log(f'chrome://version: {summary}')
        for want in (args.product, args.helium_version, args.chromium_version):
            if want not in text:
                raise SmokeError(f'chrome://version does not say {want!r}:\n{text[:2000]}',
                                 retry=False)

        # On Linux the renderers run in the sandbox (Windows' page says it another way).
        if sys.platform.startswith('linux') and not args.no_sandbox:
            sandbox_page = open_page(devtools, 'chrome://sandbox')
            text = wait_for(devtools, sandbox_page,
                            "document.readyState == 'complete' ? document.body.innerText : ''",
                            lambda value: 'sandboxed' in (value or ''), 'chrome://sandbox')
            if 'You are adequately sandboxed.' not in text:
                raise SmokeError(f'chrome://sandbox:\n{text[:2000]}', retry=False)
            log('chrome://sandbox: adequately sandboxed')

        # A web page that runs a script and talks to the server.
        url = f'http://127.0.0.1:{server.server_address[1]}/smoke.html'
        page = open_page(devtools, url)
        want_title = f'smoke:{token}:42'
        wait_for(devtools, page, 'document.title', lambda value: value == want_title,
                 f'the title of {url}')
        log(f'{url} loaded and ran its script')
        shot = devtools.call('Page.captureScreenshot', {'format': 'png'}, session=page,
                             timeout=PAGE_TIMEOUT)
        png = base64.b64decode(shot.get('data', ''))
        if not png.startswith(b'\x89PNG\r\n\x1a\n') or len(png) < 100:
            raise SmokeError('the screenshot of the page is not a PNG')
        width, height = struct.unpack('>II', png[16:24])
        log(f'screenshot: {width}x{height}, {len(png)} bytes')

        # Still alive after a while.
        while time.monotonic() < browser.started + args.alive:
            if browser.process.poll() is not None:
                raise SmokeError(f'the browser exited with status {browser.process.returncode} '
                                 f'{time.monotonic() - browser.started:.0f} s after its start',
                                 retry=False)
            if devtools.crashes():
                raise SmokeError(f'a target crashed: {devtools.crashes()}', retry=False)
            evaluate(devtools, page, '1 + 1')
            time.sleep(1)
        if evaluate(devtools, page, 'document.title') != want_title:
            raise SmokeError('the page lost its title', retry=False)
        http_json(port, '/json/version')
        if devtools.crashes():
            raise SmokeError(f'a target crashed: {devtools.crashes()}', retry=False)
        dumps = browser.crash_dumps()
        if dumps:
            raise SmokeError(f'crash dumps in the profile: {dumps}', retry=False)
        log(f'still running {time.monotonic() - browser.started:.0f} s after the start')

        # A clean exit.
        try:
            devtools.call('Browser.close', timeout=10)
        except SmokeError:
            pass  # the connection may close before the answer
        try:
            status = browser.process.wait(timeout=CLOSE_TIMEOUT)
        except subprocess.TimeoutExpired as error:
            raise SmokeError(f'the browser did not exit within {CLOSE_TIMEOUT} s of '
                             'Browser.close', retry=False) from error
        if status != 0:
            raise SmokeError(f'the browser exited with status {status} after Browser.close',
                             retry=False)
        dumps = browser.crash_dumps()
        if dumps:
            raise SmokeError(f'crash dumps in the profile: {dumps}', retry=False)
        log('closed with status 0')
        passed = True
    except (OSError, ValueError, KeyError) as error:
        raise SmokeError(f'{type(error).__name__}: {error}') from error
    finally:
        if devtools:
            devtools.close()
        server.shutdown()
        server.server_close()
        browser.stop()
        if not passed:
            print(f'--- the last {LOG_TAIL_LINES} lines of the browser\'s log ---')
            print('\n'.join(browser.log_tail()))
            print('---')


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    parser.add_argument('--browser', required=True, help='the executable to start')
    parser.add_argument('--helium-version', required=True)
    parser.add_argument('--chromium-version', required=True)
    parser.add_argument('--product', default='Zelium',
                        help='the name chrome://version must show (from the strings)')
    parser.add_argument('--version-product',
                        help='the name --version must start with (BRANDING; default --product)')
    parser.add_argument('--version-flag', action='store_true',
                        help='check `--version` (Linux; Windows prints nothing)')
    parser.add_argument('--alive', type=float, default=30,
                        help='seconds after the start the browser must still be running')
    parser.add_argument('--attempts', type=int, default=2)
    parser.add_argument('--no-sandbox', action='store_true')
    parser.add_argument('--extra-arg', action='append', default=[],
                        help='one more command line argument for the browser')
    parser.add_argument('--work-dir', help='where the profiles go (default: a temporary dir)')
    args = parser.parse_args()

    browser = shutil.which(args.browser) or args.browser
    if not os.path.isfile(browser):
        print(f'error: no browser at {args.browser}', file=sys.stderr)
        return 1
    args.browser = os.path.abspath(browser)
    env = dict(os.environ)
    # Its own temporary directory: the browser's sockets and AppImage's extraction go there and
    # out with it.
    work_root = tempfile.mkdtemp(prefix='zelium-smoke-', dir=args.work_dir)
    env['TMPDIR'] = env['TMP'] = env['TEMP'] = work_root

    try:
        if args.version_flag:
            check_version_flag(args.browser, args.version_product or args.product,
                               args.helium_version,
                               args.chromium_version, env)
        for attempt in range(1, args.attempts + 1):
            work = tempfile.mkdtemp(prefix=f'attempt-{attempt}-', dir=work_root)
            started = time.monotonic()
            try:
                run_once(args, work, env)
            except SmokeError as error:
                print(f'::error::smoke test, attempt {attempt} of {args.attempts}: {error}',
                      flush=True)
                if not error.retry or attempt == args.attempts:
                    return 1
                log('starting again with a fresh profile')
                continue
            log(f'passed in {time.monotonic() - started:.0f} s (attempt {attempt})')
            return 0
    except SmokeError as error:
        print(f'::error::smoke test: {error}', flush=True)
        return 1
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
    return 1


if __name__ == '__main__':
    sys.exit(main())
