import unittest
from unittest import mock

from moonraker_obico.moonraker_conn import MoonrakerConn
from moonraker_obico.passthru_targets import Printer


class JogTests(unittest.TestCase):
    """Jog leaves the printer's coordinate mode as it found it, using Klipper's own saved state."""

    def test_jog_works_while_the_plugin_has_no_printer_status(self):
        # The plugin's status copy is empty while Klipper is disconnected (MOONRAKER-OBICO-VY).
        model = mock.Mock()
        model.printer_state.status = {}
        model.config.server.feedrate_xy = 100
        moonrakerconn = mock.Mock()

        ret, error = Printer(model, moonrakerconn, mock.Mock()).jog({'x': 1})

        self.assertIsNone(error)
        moonrakerconn.request_jog.assert_called_once_with(axes_dict={'x': 1}, feedrate=100)

    def test_the_restore_is_sent_after_the_move_answers_even_when_it_failed(self):
        conn = MoonrakerConn.__new__(MoonrakerConn)
        conn.jsonrpc_request = mock.Mock()

        conn.request_jog(axes_dict={'x': 1, 'y': -2}, feedrate=100)

        (method,), kwargs = conn.jsonrpc_request.call_args
        self.assertEqual(method, 'printer.gcode.script')
        self.assertEqual(kwargs['params']['script'], 'SAVE_GCODE_STATE NAME=OBICO_JOG\nG91\nG0 X1 Y-2 F6000')

        conn.jsonrpc_request.reset_mock()
        kwargs['callback']({'error': {'message': 'Must home axis first'}})

        conn.jsonrpc_request.assert_called_once_with(
            'printer.gcode.script', params={'script': 'RESTORE_GCODE_STATE NAME=OBICO_JOG'})


if __name__ == '__main__':
    unittest.main()
