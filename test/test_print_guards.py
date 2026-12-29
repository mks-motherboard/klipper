"""Test real G-code dispatch and webhook guards without a printer or a PTY."""
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'klippy'))
from gcode import CommandError, GCodeDispatch, GCodeIO
from webhooks import GCodeHelper, WebRequest


class PrintGuards(unittest.TestCase):
    def setUp(self):
        self.printer = printer = MagicMock(command_error=CommandError)
        self.objects = {
            'extruder': object(),
            'virtual_sdcard': SimpleNamespace(
                recovering=False, recovery_cancelled=False,
                is_cmd_from_sd=lambda: True,
                is_active=lambda: False),
            'print_stats': SimpleNamespace(state='standby'),
        }
        printer.lookup_object.side_effect = self.objects.get
        printer.get_start_args.return_value = {'gcode_fd': 13}
        printer.get_reactor().mutex().test.return_value = False
        self.gcode = self.objects['gcode'] = GCodeDispatch(printer)
        self.called = []
        for name in ('G28', 'SDCARD_PRINT_FILE', 'SDCARD_RECOVER_FILE', 'M24',
                     'TURN_OFF_HEATERS'):
            self.gcode.register_command(
                name, lambda cmd: self.called.append(cmd.get_command()))
        self.gcode._handle_ready()
        self.client = Mock()
        self.client.is_closed.return_value = False

    def test_single_tool_and_macro_precedence(self):
        self.gcode.run_script('T0\nG28')
        self.assertEqual(self.called, ['G28'])
        for name in ('T1', 'T2', 'G380', 'G392'):
            with self.assertRaises(CommandError):
                self.gcode.run_script(name)
        self.objects['extruder1'] = object()
        with self.assertRaises(CommandError):
            self.gcode.run_script('T0')
        macro = Mock()
        self.gcode.register_command('T0', macro)
        self.gcode.run_script('T0')
        macro.assert_called_once()

    def test_guard_on_busy_printer(self):
        for state in ('printing', 'paused', 'recovering'):
            self.objects['print_stats'].state = state
            self.objects['virtual_sdcard'].recovering = state == 'recovering'
            with self.assertRaises(CommandError):
                self.gcode.run_script('MKS_CHECK_CALIBRATION\nG28')
            with self.assertRaises(CommandError):
                self.gcode.set_update_lock(self.client, True)
        self.assertEqual(self.called, [])
        self.assertFalse(self.gcode.is_update_locked())

    def test_update_owner_and_disconnect(self):
        helper = GCodeHelper.__new__(GCodeHelper)
        helper.gcode = self.gcode
        req = WebRequest(self.client, '{"id":1,"method":"gcode/update_guard",'
                         '"params":{"acquire":true}}')
        helper._handle_update_guard(req)
        self.assertEqual(req.finish()['result'], {'locked': True})
        for cmd in ('SDCARD_PRINT_FILE', 'SDCARD_RECOVER_FILE', 'M24',
                    'MKS_CHECK_CALIBRATION\nG28'):
            with self.assertRaises(CommandError):
                self.gcode.run_script(cmd)
        self.gcode.run_script('TURN_OFF_HEATERS')
        self.assertEqual(self.called, ['TURN_OFF_HEATERS'])
        with self.assertRaises(CommandError):
            self.gcode.set_update_lock(Mock(), False)
        self.client.is_closed.return_value = True
        self.gcode.run_script('MKS_CHECK_CALIBRATION\nG28')
        self.assertEqual(self.called[-1], 'G28')

    def test_manual_probe_or_mutex_blocks_upgrade(self):
        self.gcode.get_mutex().test.return_value = True
        with self.assertRaises(CommandError):
            self.gcode.set_update_lock(self.client, True)
        self.gcode.get_mutex().test.return_value = False
        self.objects['manual_probe'] = SimpleNamespace(
            get_status=lambda now: {'is_active': True})
        with self.assertRaises(CommandError):
            self.gcode.set_update_lock(self.client, True)
        with self.assertRaises(CommandError):
            self.gcode.run_script('SDCARD_PRINT_FILE')

    def test_pty_partial_write_retries_in_order(self):
        io = GCodeIO(self.printer)
        output = bytearray()

        def write(fd, data):
            if not output:
                raise BlockingIOError()
            output.extend(data[:2])
            return min(2, len(data))

        with patch('gcode.os.write', side_effect=write):
            io._respond_raw('busy')
            io._respond_raw('ok')
            self.assertEqual(io.pending_output, b'busy\nok\n')
            output.extend(b'>')
            for i in range(4):
                io._flush_output(i)
        self.assertEqual(output, b'>busy\nok\n')
        self.assertFalse(io.pending_output)
        io.reactor.set_fd_wake.assert_called_with(io.fd_handle, True, False)


if __name__ == '__main__':
    unittest.main()
