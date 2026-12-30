"""Offline power recovery against the MKS profiles beside the Klipper tree."""
import configparser
from pathlib import Path
import re
import unittest
from unittest.mock import Mock

if __package__:
    from . import test_recovery_modes
else:
    import test_recovery_modes

from extras.homing_override import HomingOverride


PROFILES = Path(__file__).resolve().parents[2] / 'Klipper 配置文件夹'
RESUME = 'gcode_macro RESUME_INTERRUPTED'


@unittest.skipUnless(PROFILES.is_dir(), 'MKS printer profiles unavailable')
class RecoveryMacrosTest(unittest.TestCase):
    def test_automatic_recovery(self):
        counts = {}
        for path in sorted(PROFILES.rglob('*.cfg')):
            if b'[gcode_macro RESUME_INTERRUPTED]' not in path.read_bytes():
                continue
            model = re.search(r'[KP]\d{3}', path.relative_to(PROFILES).parts[0])[0]
            counts[model] = counts.get(model, 0) + 1
            cfg = configparser.RawConfigParser(strict=False)
            cfg.read(path, encoding='utf-8-sig')
            cases = [('extruder', 'PRIMARY')]
            if model.startswith('K'):
                cases.extend([('extruder1', 'PRIMARY'), ('extruder', 'COPY'),
                              ('extruder', 'MIRROR')])
            for tool, mode in cases:
                with self.subTest(path=path, tool=tool, mode=mode):
                    self.check_profile(path, cfg, model, tool, mode)
        self.assertEqual(counts, {'K400': 3, 'K600': 2, 'P260': 1, 'P300': 1})

    def select_tool(self, job, name):
        job.status['extruder'] = name
        offset = job.move.e1_offset_position[2] if name == 'extruder1' else 0.
        job.move.base_position[2] = job.move.homing_position[2] = offset

    def install_dual_macros(self, job, cfg):
        for name in ('T0', 'T1', 'PARK_extruder', 'PARK_extruder1',
                     'ACTIVATE_PRIMARY_MODE', 'ACTIVATE_COPY_MODE',
                     'ACTIVATE_MIRROR_MODE'):
            job._macro(name, cfg.get('gcode_macro ' + name, 'gcode'))
        status = job.objects['dual_carriage'].get_status.return_value
        status['carriage_1'] = 'INACTIVE'

        def set_carriage(cmd):
            status['carriage_1'] = (cmd.get('MODE', 'PRIMARY')
                                    if cmd.get_int('CARRIAGE') else 'INACTIVE')

        register = job.dispatch.register_command
        register('ACTIVATE_EXTRUDER',
                 lambda cmd: self.select_tool(job, cmd.get('EXTRUDER')))
        register('SET_DUAL_CARRIAGE', set_carriage)
        for command in ('SET_PRIMARY_MODE', 'SET_COPY_MODE', 'SET_MIRROR_MODE',
                        'SYNC_EXTRUDER_MOTION', 'RESPOND'):
            register(command, lambda cmd: None)

    def install_homing(self, job, raw, mesh):
        # Run the actual override, replacing only the MCU endstop operations.
        axes = []
        dispatch = job.dispatch

        def home(cmd):
            axis, = [a for a in 'XYZ' if cmd.get(a, None) is not None]
            self.assertIn(axis, 'XY')
            self.assertEqual(job.sd.recovery_stage, 'home')
            self.assertAlmostEqual(job.pos[2], job.expected_z + 2.)
            axes.append(axis)
            job.status['homed_axes'] = ''.join(sorted(axes)).lower() + 'z'

        dispatch.gcode_handlers['G28'] = home
        dispatch.register_command('BED_MESH_CLEAR', lambda cmd: mesh.set_mesh(None))
        position = job.objects['toolhead'].set_position
        set_z = position.side_effect
        position.side_effect = lambda pos, homing_axes: (
            set_z(pos, homing_axes) if homing_axes else None)
        job.objects['homing'] = Mock()
        job.cfg.get_name.return_value = 'homing_override'
        job.cfg.get.side_effect = raw['homing_override'].get
        job.cfg.getfloat.side_effect = lambda key, default=None: default
        job.objects['homing_override'] = HomingOverride(job.cfg)
        return axes

    def install_heating(self, job, tool, mode, dual):
        heaters = job.objects['heaters'].heaters
        targets = {'extruder': 220., 'extruder1': 215.}
        required = [tool] if mode == 'PRIMARY' else list(targets)
        # The shipped K400 T1 limit of 10 C must never allow a cold lift.
        release = {name: (170. if heaters[name].min_extrude_temp == 10.
                          else heaters[name].min_extrude_temp) for name in required}
        final = [(None, 60.), (0, 220.)] + ([(1, 215.)] if dual else [])
        starters, heat = [], []
        for heater in heaters.values():
            heater.get_temp.return_value = (20., 0.)

        def start(heater, temp, wait=False):
            self.assertEqual(job.sd.recovery_stage, 'nozzle')
            self.assertFalse(job.moves)
            self.assertFalse(wait)
            name, = [key for key, value in heaters.items() if value is heater]
            self.assertIn(name, required)
            self.assertEqual(temp, release[name])
            starters.append(name)
            heater.get_temp.return_value = (20., temp)

        def wait_nozzle(cmd):
            self.assertEqual(job.sd.recovery_stage, 'nozzle')
            self.assertFalse(job.moves)
            self.assertEqual(starters, required)
            job.objects['toolhead'].set_position.assert_not_called()
            name = cmd.get('SENSOR')
            self.assertIn(name, starters)
            heater = heaters[name]
            minimum = cmd.get_float('MINIMUM')
            self.assertEqual(minimum, release[name])
            self.assertIsNone(cmd.get('MAXIMUM', None))
            heater.get_temp.return_value = (max(20., minimum), minimum)

        def check_release():
            self.assertEqual(job.sd.recovery_stage, 'lift')
            self.assertEqual(starters, required)
            self.assertFalse(heat)
            for name in required:
                temp, target = heaters[name].get_temp(0.)
                self.assertGreaterEqual(temp, release[name])
                self.assertEqual(target, release[name])
                self.assertLess(temp, targets[name])

        def heating(cmd):
            self.assertEqual(job.sd.recovery_stage, 'heat')
            self.assertTrue(job.moves)
            self.assertAlmostEqual(job.pos[2], job.expected_z + 2.)
            index, temp = cmd.get_int('T', None), cmd.get_float('S')
            heat.append((index, temp))
            name = {None: 'heater_bed', 0: 'extruder', 1: 'extruder1'}[index]
            heaters[name].get_temp.return_value = (temp, temp)

        def move(pos, speed):
            if not job.moves:
                # On K600 this is the return from the Z MAX probe.
                if 'probe' not in job.objects:
                    check_release()
                    self.assertGreater(pos[2], job.pos[2])
                self.assertEqual(pos[:2], job.pos[:2])
            if abs(pos[2] - job.expected_z) < .001:
                self.assertEqual(job.sd.recovery_stage, 'position')
                self.assertEqual(heat, final)
            job._move(pos, speed)

        job.objects['heaters'].set_temperature.side_effect = start
        job.objects['toolhead'].move.side_effect = move
        job.dispatch.register_command('TEMPERATURE_WAIT', None)
        job.dispatch.register_command('TEMPERATURE_WAIT', wait_nozzle)
        job.dispatch.gcode_handlers['M109'] = heating
        job.dispatch.register_command('M190', heating)
        return check_release

    def check_profile(self, path, cfg, model, tool, mode):
        fixture = test_recovery_modes.RecoveryModesTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        job = fixture.job
        dispatch = job.dispatch
        dispatch.register_command('RESUME_INTERRUPTED', None)
        dispatch.mux_commands['SET_GCODE_VARIABLE'][1].pop('RESUME_INTERRUPTED')
        job._macro('RESUME_INTERRUPTED', cfg.get(RESUME, 'gcode'))
        z_max = cfg.getfloat('stepper_z', 'position_max')
        job.status['axis_maximum'] = (700, 700, z_max)
        printer = next(path.parent.glob('printer*.cfg'))
        probe_cfg = dict(re.findall(
            r'^#\*# (e_x_offset|e_z_offset|z_max_position) = ([-.0-9]+)',
            printer.read_text(encoding='utf-8-sig'), re.M))
        dual = model.startswith('K')
        limits = {name: cfg.getfloat(name, 'min_extrude_temp', fallback=170.)
                  for name in ('extruder', 'extruder1')}
        for name, limit in limits.items():
            job.objects['heaters'].heaters[name].min_extrude_temp = limit
        if dual:
            carriage = job.objects['dual_carriage'] = Mock()
            carriage.get_status.return_value = {'carriage_1': mode}
            job.move.e1_offset_position[2] = float(probe_cfg['e_z_offset'])
        # Save the active nozzle's actual offset, then restart with T0.
        self.select_tool(job, tool)
        mesh = fixture.mesh_checkpoint(
            lines=[';LAYER_COUNT:64', ';LAYER:17', 'G1 Z4.55',
                   'G1 X107.387 Y125.86 E3'],
            points=((-0.15, -0.25, -0.35),) * 3 if dual else None)
        self.select_tool(job, 'extruder')
        raw = {name: dict(cfg[name]) for name in cfg.sections()}
        raw.setdefault('probe', {}).update(probe_cfg)
        job.objects['configfile'].get_status.return_value = {'config': raw}
        if dual:
            self.install_dual_macros(job, cfg)
        fixture.boot_z_timer(cfg.get('delayed_gcode KINEMATIC_POSITION', 'gcode'))
        self.assertEqual(job.status['homed_axes'], '')
        self.assertFalse(job.moves)
        axes = self.install_homing(job, raw, mesh)
        check_release = self.install_heating(job, tool, mode, dual)
        if model == 'K600':
            probe = job.objects['probe'] = Mock(zmax_pin='!PE4', zmax_count=0)
            probe.query_zmax.return_value = False

            def probe_max(cmd):
                check_release()
                self.assertEqual(job.status['homed_axes'], 'z')
                self.assertEqual(job.pos[2], 0.)
                self.assertFalse(job.moves)
                probe.zmax_count += 1

            dispatch.register_command('ZMAX_PROBE_CALIBRATE', probe_max)
        job.run_gcode(job.recover)
        job.objects['toolhead'].move.side_effect = job._move
        for name, limit in limits.items():
            self.assertEqual(job.objects['heaters'].heaters[name].min_extrude_temp,
                             limit)
        self.assertEqual(axes, list('XY' if dual else 'YX'))
        position = job.objects['toolhead'].set_position
        declarations = [args[0][2] for args, kwargs in position.call_args_list
                        if kwargs['homing_axes']]
        if model == 'K600':
            self.assertEqual(probe.zmax_count, 1)
            self.assertEqual(declarations,
                             [0., float(probe_cfg['z_max_position'])])
        else:
            self.assertEqual(declarations, [job.expected_z])
        # Neither tool selection nor the final XY traverse may sum a second
        # offset or lift on top of the existing 2 mm of clearance.
        self.assertGreaterEqual(len(job.moves), 2)
        for move in job.moves[:-1]:
            self.assertAlmostEqual(move[2], job.expected_z + 2.)
        self.assertEqual(job.status['extruder'], tool)
        self.assertEqual(job.sd._print_mode(0.), mode + '_MODE')
        self.assertEqual(job.pos[:2], [107.387, 125.86])
        self.assertAlmostEqual(job.pos[2], job.expected_z)
        self.assertAlmostEqual(job.move.get_status(0.)['gcode_position'].z, 4.55)
        self.assertEqual(job.sd.print_stats.info_current_layer, 18)
        self.assertEqual(job.sd.print_stats.info_total_layer, 64)
        self.assertEqual(job.sd.file_position, fixture.data.index(b'M25'))
        fixture.run_worker('paused')
        job.run_gcode('M24')
        fixture.run_worker('complete')
        # The next extrusion ends at X110. A sloped mesh changes machine Z.
        self.assertEqual(job.pos[:2], [110., 125.86])
        delta = (mesh.z_mesh.calc_z(110., 125.86)
                 - mesh.z_mesh.calc_z(107.387, 125.86))
        self.assertAlmostEqual(job.pos[2], job.expected_z + delta)
        self.assertAlmostEqual(job.move.get_status(0.)['gcode_position'].z, 4.55)
        self.assertAlmostEqual(job.pos[3], 1.)


if __name__ == '__main__':
    unittest.main()
