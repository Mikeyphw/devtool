"""Reviewed DotCLI stream behavior using actual Chromium DOM and EventSource.

No application installation, dependency downloads, or network beyond a private
loopback fixture. The reviewed source adapter pins the script, server tests,
page templates, harness and toolchain separately. This does not replace those
server tests or qualify a physical browser/device deployment.
"""
from __future__ import annotations

import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

SCRIPT = Path('dotcli/web/static/app.js')
CASES = ('snapshot', 'line', 'done', 'error', 'reconnect', 'end', 'absent-stream')
CHROMIUM = '/usr/bin/chromium'


def check(value, label):
    if not value:
        raise RuntimeError('DOTCLI_BROWSER_ASSERTION:' + label)


def event(payload=None, kind=None, cursor=None):
    fields = []
    if cursor is not None:
        fields.append('id: ' + str(cursor))
    if kind:
        fields.append('event: ' + kind)
    fields.append('data: ' + json.dumps(payload if payload is not None else {}))
    return '\n'.join(fields) + '\n\n'


def snapshot(**changes):
    return {'status': 'running', 'summary': 'Initial summary',
            'duration_text': '2 seconds', 'finished_at': None, 'lines': ['first'], **changes}


class Fixture(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, script):
        self.script = script
        self.requests = []
        super().__init__(('127.0.0.1', 0), Handler)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, mime, body):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path == '/app.js':
            self.respond('application/javascript; charset=utf-8', self.server.script)
            return
        if parsed.path.startswith('/case/'):
            case = parsed.path.removeprefix('/case/')
            if case not in CASES:
                self.send_error(404)
                return
            # Keep the DOM contract explicit. The actual template and server
            # tests are separately reviewed/preserved by the source adapter.
            stream = ('' if case == 'absent-stream' else
                      '<pre id="stream-log" data-stream-url="/events/' + html.escape(case) + '">old</pre>')
            self.respond('text/html; charset=utf-8', '<!doctype html><meta charset="utf-8">' + stream +
                         '<span id="stream-status"></span><div id="stream-summary"></div>'
                         '<span id="stream-duration"></span><span id="stream-finished-at"></span>'
                         '<form id="stream-cancel-form"><button type="button">Cancel</button></form>'
                         '<div id="stream-live-region"></div><script src="/app.js"></script>')
            return
        if not parsed.path.startswith('/events/'):
            self.send_error(404)
            return
        case = parsed.path.removeprefix('/events/')
        if case not in CASES or case == 'absent-stream':
            self.send_error(404)
            return
        cursor = self.headers.get('Last-Event-ID')
        self.server.requests.append((case, cursor))
        body = 'retry: 100\n' + event(snapshot(), 'snapshot', 1)
        if case == 'snapshot':
            body = 'retry: 100\n' + event(snapshot(lines=['first', '<b>safe text</b>']), 'snapshot', 1)
        elif case == 'line':
            body += event({'type': 'line', 'line': 'second'}) + event({'type': 'line', 'line': None})
        elif case in ('done', 'error'):
            status = 'succeeded' if case == 'done' else 'failed'
            body += event({'type': case, 'line': 'terminal', 'snapshot': snapshot(
                status=status, summary='Finished ' + case, duration_text='5 seconds',
                finished_at='2026-12-11T00:00:00Z', completed_at='2026-12-11T00:00:00Z')})
        elif case == 'reconnect':
            if cursor is None:
                self.respond('text/event-stream; charset=utf-8', body)
                return
            body = event({'type': 'line', 'line': 'resumed'}, cursor=2)
        body += event(kind='end')
        self.respond('text/event-stream; charset=utf-8', body)


def run():
    from playwright.sync_api import sync_playwright, expect

    script = SCRIPT.read_bytes()
    check(bool(script), 'empty-script')
    server = Fixture(script)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as playwright:
            # Playwright controls the real local Chromium binary. Never use the
            # installer/downloader or remote pages. CI/device results separate.
            browser = playwright.chromium.launch(executable_path=CHROMIUM, headless=True,
                                                 args=['--disable-background-networking'])
            try:
                for case in CASES:
                    context = browser.new_context(service_workers='block')
                    try:
                        context.route('**/*', lambda route: route.continue_() if
                                      route.request.url.startswith(origin + '/') else route.abort())
                        page = context.new_page()
                        errors = []
                        page.on('pageerror', lambda exc: errors.append(str(exc)))
                        page.goto(origin + '/case/' + case, wait_until='load', timeout=10000)
                        if case == 'absent-stream':
                            expect(page.locator('#stream-log')).to_have_count(0)
                            check(page.locator('#stream-status').text_content() == '', case)
                            check(not any(c == case for c, _ in server.requests), case + '-request')
                        else:
                            expect(page.locator('#stream-live-region')).to_have_text('Operation stream finished.', timeout=10000)
                            log = page.locator('#stream-log').text_content()
                            badge = page.locator('#stream-status')
                            expected_status = {'done': 'succeeded', 'error': 'failed'}.get(case, 'running')
                            expect(badge).to_have_text(expected_status)
                            expect(badge).to_have_attribute('aria-label', 'Operation status: ' + expected_status)
                            check('old' not in log and 'first\n' in log, case + '-snapshot')
                            if case == 'snapshot':
                                check(log == 'first\n<b>safe text</b>\n', case + '-text')
                                expect(page.locator('#stream-log b')).to_have_count(0)
                                expect(page.locator('#stream-duration')).to_have_text('2 seconds')
                                expect(page.locator('#stream-finished-at')).to_have_text('—')
                                expect(page.locator('#stream-cancel-form button')).to_be_enabled()
                            elif case == 'line':
                                check(log == 'first\nsecond\n\n', case + '-append')
                            elif case in ('done', 'error'):
                                check(log == 'first\nterminal\n', case + '-terminal-line')
                                expect(page.locator('#stream-summary')).to_have_text('Finished ' + case)
                                expect(page.locator('#stream-duration')).to_have_text('5 seconds')
                                expect(page.locator('#stream-finished-at')).to_have_text('2026-12-11T00:00:00Z')
                                expect(page.locator('#stream-cancel-form button')).to_be_disabled()
                            elif case == 'reconnect':
                                check(log == 'first\nresumed\n', case + '-resume-log')
                                check([(c, cursor) for c, cursor in server.requests if c == case] ==
                                      [(case, None), (case, '1')], case + '-cursor')
                            # EventSource should not reconnect after the explicit
                            # end event, even though the retry interval is 100ms.
                            count = len([c for c, _ in server.requests if c == case])
                            page.wait_for_timeout(350)
                            check(len([c for c, _ in server.requests if c == case]) == count,
                                  case + '-stream-not-closed')
                        check(not errors, case + '-script-error')
                        print('QRE21_BROWSER_PASS ' + case, flush=True)
                    finally:
                        context.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


if __name__ == '__main__':
    run()
