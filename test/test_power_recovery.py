"""Offline tests with real command dispatch, templates, motion state and INI."""
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'klippy'))
from gcode import CommandError, GCodeDispatch
from extras.gcode_macro import GCodeMacro, PrinterGCodeMacro
from extras.gcode_move import GCodeMove
from extras.print_stats import PrintStats
from extras.save_variables import SaveVariables
from extras.virtual_sdcard import VirtualSD


class PowerRecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = pathlib.Path(tmp.name)
        self.file = path / 'part 50%.gcode'
        self.file.write_bytes(b';start\nG1 X12 E100.2\n')
        self.objects = objs = {}
        printer = MagicMock(command_error=CommandError)
        printer.lookup_object.side_effect = objs.get
        printer.load_object.side_effect = lambda cfg, key: objs[key]
        printer.get_start_args.return_value = {}
        printer.is_shutdown.return_value = False
        printer.get_reactor().mutex().test.return_value = False
        printer.get_reactor().monotonic.return_value = 0.
        self.cfg = cfg = Mock()
        cfg.get_printer.return_value = printer
        cfg.get.side_effect = {'path': str(path),
                               'filename': str(path / 'vars.ini')}.get
        cfg.get_prefix_options.return_value = []
        self.status = {'axis_minimum': (0, 0, 0), 'axis_maximum': (200, 200, 200),
                       'homed_axes': 'xyz', 'extruder': 'extruder'}
        self.pos = [0., 0., 0., 0.]
        self.moves = []
        objs['toolhead'] = Mock()
        objs['toolhead'].get_status.return_value = self.status
        objs['toolhead'].get_position.side_effect = lambda: self.pos[:]
        objs['toolhead'].move.side_effect = self._move
        heaters = objs['heaters'] = Mock()
        heaters.heaters = {}
        for name, target in [('extruder', 220), ('extruder1', 215), ('heater_bed', 60)]:
            heater = heaters.heaters[name] = Mock(min_temp=0., max_temp=300.)
            heater.min_extrude_temp = 170.
            heater.get_temp.return_value = (20., target)
        heaters.set_temperature.side_effect = self._set_temperature
        self.dispatch = objs['gcode'] = GCodeDispatch(printer)
        self.run_gcode = self.dispatch.run_script
        objs['gcode_macro'] = PrinterGCodeMacro(cfg)
        self.move = objs['gcode_move'] = GCodeMove(cfg)
        objs['print_stats'] = PrintStats(cfg)
        self.store = objs['save_variables'] = SaveVariables(cfg)
        self.sd = objs['virtual_sdcard'] = VirtualSD(cfg)
        self.expected_z = 4.
        self.addCleanup(self._close)
        self._macro('RESUME_INTERRUPTED', """
            {% set z_height = printer.save_variables.variables.power_resume_z|float %}
            SET_KINEMATIC_POSITION Z={z_height}
            G28 X Y
            M83
            M109 T0 S{printer.save_variables.variables.e1_temp}
        """)
        self._macro('LOG_Z', """
            SAVE_VARIABLE VARIABLE=byte VALUE={printer.virtual_sdcard.file_position}
            SAVE_VARIABLE VARIABLE=power_resume_z VALUE={printer.gcode_move.gcode_position.z}
        """)
        self.dispatch.register_command('SET_KINEMATIC_POSITION', self._set_z)
        self.dispatch.register_command('G28', self._home_xy)
        self.dispatch.register_command('M109', self._wait_for_print_temp)
        self.dispatch.register_command('TEMPERATURE_WAIT', self._temperature_wait)
        self.dispatch.register_command('SAVE_LOCATION', lambda cmd: None)
        self.dispatch._handle_ready()
        self.move._handle_ready()
        self.start = 'SDCARD_PRINT_FILE FILENAME="%s"' % self.file.name
        self.recover = 'SDCARD_RECOVER_FILE FILEHEX=' + self.file.name.encode().hex()

    def _set_temperature(self, heater, target, wait=False):
        current, _ = heater.get_temp(0.)
        heater.get_temp.return_value = (current, target)

    def _wait_for_print_temp(self, cmd):
        name = 'extruder1' if cmd.get_int('T', 0) else 'extruder'
        target = cmd.get_float('S')
        self.objects['heaters'].heaters[name].get_temp.return_value = (target, target)

    def _temperature_wait(self, cmd):
        heater = self.objects['heaters'].heaters[cmd.get('SENSOR')]
        current, target = heater.get_temp(0.)
        heater.get_temp.return_value = (max(current, cmd.get_float('MINIMUM')), target)

    def _macro(self, name, script):
        cfg = self.cfg
        cfg.get_name.return_value = 'gcode_macro ' + name
        cfg.get.side_effect = {'gcode': script}.get
        self.objects[cfg.get_name()] = GCodeMacro(cfg)

    def _move(self, pos, speed):
        self.pos[:] = pos
        self.moves.append(pos[:])

    def _set_z(self, cmd):
        self.pos[2] = cmd.get_float('Z')
        self.move.reset_last_position()

    def _home_xy(self, cmd):
        self.assertTrue(self.sd.get_status(0.)['recovering'])
        self.assertEqual(self.sd.get_status(0.)['recovery_stage'], 'home')
        self.assertEqual(self.pos[2], self.expected_z + 2.)
        self.pos[:2] = [0., 0.]
        self.move.reset_last_position()

    def _close(self):
        if self.sd.current_file:
            self.sd.current_file.close()
        self.sd.current_file = self.sd.work_timer = None

    def checkpoint(self):
        self.run_gcode(self.start)
        self.run_gcode('SAVE_VARIABLE VARIABLE=was_interrupted VALUE=True')
        self.run_gcode('G90\nM82\nG1 X10 Y20 Z4 E100 F1200')
        self.sd.file_position = 7
        self.run_gcode('LOG_Z')
        self.run_gcode('SAVE_VARIABLE VARIABLE=current_extruder VALUE=2')
        self.run_gcode('SAVE_VARIABLE VARIABLE=print_mode VALUE=\'"MIRROR_MODE"\'')
        self._close()
        self.store.loadVariables()
        self.pos[:] = [0.] * 4
        self.moves.clear()
        self.move.reset_last_position()
        self.run_gcode('M83\nG91')

    def test_atomic_checkpoint_and_resume(self):
        self.checkpoint()
        saved = self.store.allVariables['resume_state']
        self.assertEqual(saved['extruder'], 'extruder')
        self.assertEqual(saved['print_mode'], 'PRIMARY_MODE')
        self.assertEqual(saved['filename'], self.file.name)
        self.run_gcode(self.recover)
        self.assertEqual(self.sd.file_position, 7)
        self.assertEqual(self.pos, [10., 20., 4., 0.])
        self.assertTrue(all(m[3] == 0. for m in self.moves))
        self.assertTrue(self.move.absolute_coord and self.move.absolute_extrude)
        self.assertEqual(self.move.speed, 20.)
        self.sd.work_handler(0.)
        self.assertAlmostEqual(self.pos[3], .2)
        self.assertFalse(self.store.was_interrupted)
        self.assertNotIn('resume_state', self.store.allVariables)

    def test_legacy_screen_cannot_start_at_zero(self):
        self.checkpoint()
        for request in ('ALLOW_INTERRUPT', self.start, 'RESUME_INTERRUPTED'):
            with self.assertRaises(CommandError):
                self.run_gcode(request)
        self.assertTrue(self.store.was_interrupted)
        self.assertIsNone(self.sd.current_file)
        self.assertFalse(self.moves)
        self.run_gcode(self.start)
        self.assertTrue(self.sd.is_active())
        self.assertFalse(self.store.was_interrupted)

    def test_zmax_and_dual_tool_selection(self):
        # Exercise the Z MAX profile with T1 selected at the saved offset
        # and a later T0 change persisted in the non-checkpoint variables.
        self.status['extruder'] = 'extruder1'
        self.checkpoint()
        self.status['extruder'] = 'extruder'
        self.run_gcode('SAVE_VARIABLE VARIABLE=current_extruder VALUE=1')
        probe = self.objects['probe'] = Mock(zmax_pin='!PE4', zmax_count=0)
        probe.query_zmax.return_value = False
        self.dispatch.register_command('ZMAX_PROBE_CALIBRATE',
                                       lambda cmd: setattr(probe, 'zmax_count', 1))
        script = """
            SET_KINEMATIC_POSITION Z=50
            G1 Z0 F2000
            ZMAX_PROBE_CALIBRATE
            SET_KINEMATIC_POSITION Z={printer.configfile.config.probe.z_max_position}
            G1 F2000 Z{printer.save_variables.variables.power_resume_z}
            M83
            M109 T1 S{printer.save_variables.variables.e2_temp}
            G28 X Y
            {% if printer.save_variables.variables.current_extruder == 2 %}
              T1
            {% endif %}
        """
        self.cfg.get.side_effect = {'gcode': script}.get
        macro = self.objects['gcode_macro RESUME_INTERRUPTED']
        macro.template = self.objects['gcode_macro'].load_template(self.cfg, 'gcode')
        macro.requires_zmax = macro.dual_temperature = True
        self.dispatch.register_command('T1', lambda cmd: None)
        config = self.objects['configfile'] = Mock()
        config.get_status.return_value = {'config': {'probe': {}}}
        with self.assertRaisesRegex(CommandError, 'Missing Z MAX calibration'):
            self.run_gcode(self.recover)
        config.get_status.return_value['config']['probe']['z_max_position'] = '200'
        probe.query_zmax.return_value = True
        with self.assertRaisesRegex(CommandError, 'already triggered'):
            self.run_gcode(self.recover)
        self.assertFalse(self.moves)
        probe.query_zmax.return_value = False
        with self.assertRaisesRegex(CommandError, 'tool or carriage mode mismatch'):
            self.run_gcode(self.recover)
        self.assertEqual(self.moves[0][2], 6.)
        self.assertTrue(self.store.was_interrupted)
        self.assertFalse(self.sd.is_active())
        probe.zmax_count = 0
        self.dispatch.gcode_handlers['T1'] = lambda cmd: self.status.update(
            extruder='extruder1')
        self.run_gcode(self.recover)
        self.assertEqual(self.status['extruder'], 'extruder1')
        self.assertEqual(self.sd.file_position, 7)

    def test_update_interlock(self):
        self.checkpoint()
        self.dispatch.update_owner = Mock()
        self.dispatch.update_owner.is_closed.return_value = False
        self.assertTrue(self.sd.get_status(0.)['update_locked'])
        for request in (self.start, self.recover):
            with self.assertRaisesRegex(CommandError, 'update in progress'):
                self.run_gcode(request)
        self.assertTrue(self.store.was_interrupted)
        self.assertFalse(self.moves)

    def test_reject_invalid_checkpoint_before_motion(self):
        self.checkpoint()
        state = self.store.allVariables['resume_state']
        for change in ({'version': 1}, {'movement': {}}, {'byte': 12},
                       {'extruder': 'extruder1'}, {'e1_temp': 999}):
            self.store.allVariables['resume_state'] = dict(state, **change)
            with self.assertRaises(CommandError):
                self.run_gcode(self.recover)
        self.store.allVariables['resume_state'] = state
        self.file.write_bytes(b';changed\n')
        with self.assertRaises(CommandError):
            self.run_gcode(self.recover)
        self.assertFalse(self.moves)
        self.assertIsNone(self.sd.current_file)

    def test_error_deactivates_heaters_and_checkpoint(self):
        self.file.write_bytes(b';start\nG380\n')
        self.checkpoint()
        self.run_gcode(self.recover)
        self.sd.work_handler(0.)
        self.objects['heaters'].turn_off_all_heaters.assert_called_once()
        self.assertFalse(self.store.was_interrupted)
        self.assertIsNone(self.sd.current_file)

    def test_cancel_while_recovering(self):
        self.checkpoint()
        self.dispatch.gcode_handlers['M109'] = lambda cmd: setattr(
            self.sd, 'recovery_cancelled', True)
        with self.assertRaises(CommandError):
            self.run_gcode(self.recover)
        self.objects['heaters'].turn_off_all_heaters.assert_called_once()
        self.assertFalse(self.store.was_interrupted)
        self.assertFalse(self.sd.recovering)
        self.assertIsNone(self.sd.current_file)

    def test_reset_discards_checkpoint(self):
        self.checkpoint()
        self.run_gcode('SDCARD_RESET_FILE')
        self.assertFalse(self.store.was_interrupted)


if __name__ == '__main__':
    unittest.main()
