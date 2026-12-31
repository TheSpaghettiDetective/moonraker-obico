import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from moonraker_obico.moonraker_conn import MoonrakerConn
from moonraker_obico.passthru_targets import MoonrakerApi


class FakeMoonraker(BaseHTTPRequestHandler):
    """Answers like Moonraker since its commit a8608440 (2026-12-27): G-code is accepted only as POST."""

    POST_ONLY = ('/printer/gcode/script', '/printer/print/start')

    def answer(self, params):
        path = urlsplit(self.path).path
        self.server.received.append((self.command, path, params))
        if self.command == 'GET' and path in self.POST_ONLY:
            status, body = 405, {'error': {'code': 405, 'message': 'Method Not Allowed'}}
        else:
            status, body = 200, {'result': 'ok'}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.answer(parse_qs(urlsplit(self.path).query, keep_blank_values=True))

    def do_POST(self):
        self.answer(parse_qs(self.rfile.read(int(self.headers.get('Content-Length', 0))).decode()))

    def log_message(self, *args):
        pass


class MoonrakerApiPassthruTests(unittest.TestCase):
    """What the website and the mobile app ask for reaches Moonraker as a request it accepts."""

    def setUp(self):
        self.server = HTTPServer(('127.0.0.1', 0), FakeMoonraker)
        self.server.received = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        conn = MoonrakerConn.__new__(MoonrakerConn)
        conn.app_config = mock.Mock()
        conn.app_config.moonraker.http_address.return_value = 'http://127.0.0.1:{}'.format(self.server.server_port)
        conn.app_config.moonraker.api_key = None
        self.sentry = mock.Mock()
        self.api = MoonrakerApi(mock.Mock(), conn, self.sentry)

    def call(self, func, **kwargs):
        return getattr(self.api, func)(**kwargs)

    def test_gcode_sent_without_a_verb_goes_out_as_post(self):
        script = 'SET_GCODE_OFFSET Z_ADJUST=+0.05'

        self.assertEqual(self.call('printer/gcode/script', script=script), ('ok', None))

        self.assertEqual(self.server.received, [('POST', '/printer/gcode/script', {'script': [script]})])

    def test_every_line_of_a_gcode_script_arrives(self):
        script = 'M83\nT0\nG1 E1 F300'

        self.call('printer/gcode/script', script=script)

        self.assertEqual(self.server.received[0][2], {'script': [script]})

    def test_a_verb_the_caller_gives_is_kept(self):
        ret, error = self.call('printer/print/start', verb='post', filename='a.gcode')

        self.assertEqual((ret, error), ({'result': 'ok'}, None))
        self.assertEqual(self.server.received, [('POST', '/printer/print/start', {'filename': ['a.gcode']})])

    def test_reading_still_uses_get(self):
        for func, kwargs in (
            ('printer/objects/query?gcode_move', {}),
            ('server/files/directory', {'path': 'gcodes/'}),
            ('machine/device_power/devices', {}),
        ):
            self.assertEqual(self.call(func, **kwargs), ('ok', None))

        self.assertEqual([method for method, _, _ in self.server.received], ['GET', 'GET', 'GET'])
        self.sentry.captureException.assert_not_called()


if __name__ == '__main__':
    unittest.main()
