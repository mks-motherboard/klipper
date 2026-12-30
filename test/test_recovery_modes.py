"""Exercise both checkpoint modes through real SD file dispatch and disk I/O."""
import ast
import configparser
import os
import unittest
from unittest.mock import patch

if __package__:
    from . import test_power_recovery
else:
    import test_power_recovery


class RecoveryModesTest(unittest.TestCase):
    def setUp(self):
        self.job = job = test_power_recovery.PowerRecoveryTest()
        self.addCleanup(job.doCleanups)
        job.setUp()
        # Default fake MCU finishes each motion immediately. Individual
        # tests can hold or reorder timer callbacks independently of SD reads.
        job.status['estimated_print_time'] = 0.
        job.objects['toolhead'].register_lookahead_callback.side_effect = lambda cb: cb(0.)
        job.sd.reactor.register_callback.side_effect = lambda cb: cb(job.sd.reactor.monotonic())
        for heater in job.objects['heaters'].heaters.values():
            heater.min_extrude_temp = 170.
        job._macro('PRINT_START',
                   'SAVE_VARIABLE VARIABLE=was_interrupted VALUE=True')
        job._macro('PRINT_END',
                   'SAVE_VARIABLE VARIABLE=was_interrupted VALUE=False')
        self.records = []
        job.dispatch.register_command('TEST_CAPTURE', self.capture)
        job.dispatch.register_command('TEST_ADVANCE', self.advance)

    def advance(self, cmd):
        self.job.sd.reactor.monotonic.return_value += cmd.get_float('S')

    def read_record(self):
        # Read the persisted file independently of the running printer's cache.
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(self.job.store.filename, encoding='utf-8')
        if not cfg.has_section('Variables'):
            return {}
        return {key: ast.literal_eval(val) for key, val in cfg.items('Variables')}

    def capture(self, cmd):
        self.records.append(self.read_record())

    def print_file(self, *lines, paused=False):
        self.data = ('\n'.join(lines) + '\n').encode('utf-8')
        self.job.file.write_bytes(self.data)
        self.job.run_gcode(self.job.start)
        self.run_worker('paused' if paused else 'complete')

    def run_worker(self, expected):
        sd = self.job.sd
        sd.work_handler(sd.reactor.monotonic())
        self.assertEqual(sd.print_stats.state, expected,
                         sd.print_stats.error_message)

    def assert_checkpoint(self, record, offset, x):
        self.assertIs(record.get('was_interrupted'), True)
        self.assertEqual(record.get('filename'), self.job.file.name)
        self.assertEqual(record['byte'], offset)
        self.assertEqual(record['resume_size'], len(self.data))
        state = record.get('resume_state')
        self.assertIsInstance(state, dict)
        self.assertEqual(state['version'], 2)
        self.assertEqual(state['filename'], self.job.file.name)
        self.assertEqual(state['byte'], offset)
        self.assertEqual(state['movement']['last_position'][0], x)
        self.assertEqual(state['e1_temp'], 220)
        self.assertEqual(record['e1_temp'], state['e1_temp'])
        self.assertEqual(record['bed_temp'], state['bed_temp'])

    def assert_cleared(self, record):
        self.assertFalse(record.get('was_interrupted'))
        self.assertNotIn('resume_state', record)
        self.assertNotIn('byte', record)

    def test_explicit_log_z_without_print_start(self):
        # Split the command itself across the mode scanner's read boundary.
        lines = ['G1 Z4', 'G1 X10 E1', 'TEST_CAPTURE',
                 'TEST_ADVANCE S=31', 'G1 X11 E2', 'TEST_CAPTURE']
        pad = 128 * 1024 - sum(len(line) + 1 for line in lines) - 6
        self.print_file(*lines, ';' + 'x' * pad, '  log_z ; layer 1', 'TEST_CAPTURE',
                        'TEST_ADVANCE S=31', 'G1 X12 E3', 'TEST_CAPTURE',
                        'LOG_Z', 'TEST_CAPTURE')
        first, second, logged, held, updated = self.records
        for record in (first, second):
            self.assertNotIn('resume_state', record)
        self.assert_checkpoint(logged, self.data.index(b'  log_z'), 11)
        self.assertEqual(logged['resume_state']['source'], 'LOG_Z')
        self.assertEqual(held, logged)
        self.assert_checkpoint(updated, self.data.index(b'LOG_Z'), 12)
        self.assert_cleared(self.read_record())

    def test_print_start_and_log_z_do_not_mix_modes(self):
        self.print_file('PRINT_START', 'G1 Z4', 'G1 X10 E1', 'TEST_CAPTURE',
                        'LOG_Z', 'TEST_CAPTURE', 'TEST_ADVANCE S=31',
                        'G1 X11 E2', 'TEST_CAPTURE')
        before, logged, held = self.records
        self.assertNotIn('resume_state', before)
        self.assert_checkpoint(logged, self.data.index(b'LOG_Z'), 10)
        self.assertEqual(held, logged)

    def test_automatic_first_extrusion_and_interval(self):
        self.print_file('; LOG_Z', 'G1 Z4', 'G1 E2', 'G1 X8 E1', 'G1 Y9',
                        'TEST_CAPTURE', 'G1 X10 E3 ; LOG_Z', 'TEST_CAPTURE',
                        'TEST_ADVANCE S=29', 'G1 X11 E4', 'TEST_CAPTURE',
                        'TEST_ADVANCE S=2', 'G1 X12 E5', 'TEST_CAPTURE')
        travel, first, held, updated = self.records
        self.assertNotIn('resume_state', travel)
        offset = self.data.index(b'TEST_CAPTURE', self.data.index(b'G1 X10'))
        self.assert_checkpoint(first, offset, 10)
        self.assertEqual(first['resume_state']['source'], 'auto')
        self.assertEqual(held, first)
        self.assert_checkpoint(updated, self.data.rindex(b'TEST_CAPTURE'), 12)
        self.assert_cleared(self.read_record())

    def test_short_layers_and_hop_restart(self):
        self.print_file(';LAYER_COUNT:10', ';LAYER:0', 'G1 Z0.2', 'G1 X1 E1',
                        'TEST_CAPTURE', 'G1 Z1', 'G1 X5', 'G1 Z0.2',
                        'G1 X6 E2', 'TEST_CAPTURE', ';LAYER:1', 'G1 Z0.4',
                        'G1 X7 E3', 'TEST_CAPTURE', 'M25', paused=True)
        first, hopped, second = self.records
        self.assertEqual(first, hopped)
        self.assert_checkpoint(second, self.data.rindex(b'TEST_CAPTURE'), 7)
        self.assertEqual(second['power_resume_z'], .4)
        job = self.job
        job._close()
        job.sd.print_stats.reset()
        job.store.loadVariables()
        job.pos[:] = [0.] * 4
        job.move.reset_last_position()
        job.expected_z = .4
        job.run_gcode(job.recover)
        self.assertEqual(job.pos[2], .4)
        self.assertEqual(job.sd.print_stats.info_current_layer, 2)
        self.assertEqual(job.sd.print_stats.info_total_layer, 10)
        self.assertEqual(job.sd.file_position, second['byte'])

    def test_explicit_layer_precedes_comments(self):
        self.print_file('SET_PRINT_STATS_INFO CURRENT_LAYER=5',
                        ';LAYER_CHANGE', 'G1 Z1', 'G1 X1 E1', 'TEST_CAPTURE',
                        'SET_PRINT_STATS_INFO CURRENT_LAYER=6',
                        ';LAYER:6', 'G1 Z1.2', 'G1 X2 E2', 'TEST_CAPTURE')
        self.assertEqual([r['resume_state']['current_layer']
                          for r in self.records], [5, 6])

    def test_mcu_lags_file_and_delayed_callback_cannot_rollback(self):
        job = self.job
        callbacks = []
        # Layer reporting and saving subscribe to the same move boundary.
        ends = iter([2., 2., 4., 4.])
        job.objects['toolhead'].register_lookahead_callback.side_effect = lambda cb: cb(next(ends))
        job.sd.reactor.register_callback.side_effect = lambda cb, when=0.: callbacks.append((cb, when))

        def advance(cmd):
            def visible_layer():
                return job.sd.print_stats.get_status(0.)['info']['current_layer']
            self.assertIsNone(visible_layer())
            first = callbacks.pop(0)[0]
            first(0.)
            self.assertNotIn('resume_state', self.read_record())
            self.assertEqual(callbacks[-1][1], 2.)
            job.status['estimated_print_time'] = 2.
            callbacks.pop()[0](2.)
            self.assertEqual(visible_layer(), 1)
            saved = self.read_record()
            self.assert_checkpoint(saved, self.data.index(b';LAYER:1'), 10)
            self.assertEqual(saved['resume_state']['current_layer'], 1)
            self.assertEqual(saved['resume_state']['machine_xyz'], [10., 2., .2])
            job.status['estimated_print_time'] = 4.
            callbacks.pop()[0](4.)
            self.assertEqual(visible_layer(), 2)
            first(4.)
            self.assert_checkpoint(self.read_record(), self.data.index(b'TEST_MCU'), 12)

        job.dispatch.register_command('TEST_MCU', advance)
        self.print_file(';LAYER:0', ';LAYER_CHANGE', 'G1 Z0.2', 'G1 X10 Y2 E1',
                        ';LAYER:1', 'G1 Z0.4', 'G1 X12 E2', 'TEST_MCU', 'M25', paused=True)

    def test_delayed_callback_after_cancel(self):
        callbacks = []
        self.job.sd.reactor.register_callback.side_effect = callbacks.append
        self.print_file('G1 Z4', 'G1 X10 E1', 'M25', 'G1 X12 E2', paused=True)
        self.job.sd.do_cancel()
        callbacks.pop()(1.)
        self.assert_cleared(self.read_record())

    def test_g92_crlf_restart_and_next_extrusion(self):
        job = self.job
        self.data = (';LAYER_COUNT:20\r\n;LAYER:4\r\nG1 Z4\r\nG92 Z1\r\n'
                     'G1 X10 Y11 E3\r\nG1 X12 Y13 E4\r\nM25\r\nG1 X14 E5\r\n').encode()
        job.file.write_bytes(self.data)
        job.run_gcode(job.start)
        self.run_worker('paused')
        saved = self.read_record()
        self.assert_checkpoint(saved, self.data.index(b'G1 X12'), 10)
        self.assertEqual(saved['power_resume_z'], 1.)
        job._close()
        job.sd.print_stats.reset()
        job.store.loadVariables()
        job.pos[:] = [0.] * 4
        job.move.reset_last_position()
        job.run_gcode(job.recover)
        self.assertEqual(job.pos, [10., 11., 4., 0.])
        self.assertEqual(job.move.get_status(0.)['gcode_position'].z, 1.)
        self.assertEqual(job.sd.print_stats.info_current_layer, 5)
        self.run_worker('paused')
        self.assertEqual(job.pos, [12., 13., 4., 1.])

    def mesh_checkpoint(self, legacy=False):
        from extras.bed_mesh import BedMesh, MoveSplitter, ProfileManager
        from unittest.mock import Mock
        job = self.job
        mesh = job.objects['bed_mesh'] = BedMesh.__new__(BedMesh)
        mesh.toolhead = job.objects['toolhead']
        mesh.printer = job.sd.printer
        mesh.gcode = job.dispatch
        mesh.bmc = Mock(points=[])
        mesh.last_position = [0.] * 4
        mesh.fade_start = mesh.fade_end = mesh.FADE_DISABLE
        mesh.base_fade_target = None
        mesh.log_fade_complete = False
        mesh.splitter = MoveSplitter(job.cfg, job.dispatch)
        mesh.splitter.split_delta_z = .025
        mesh.splitter.move_check_distance = 5.
        pm = mesh.pmgr = ProfileManager.__new__(ProfileManager)
        pm.gcode, pm.bedmesh = job.dispatch, mesh
        pm.profiles = {'default': {
            'points': ((.205,) * 3,) * 3,
            'mesh_params': dict(min_x=0., min_y=0., max_x=200., max_y=200.,
                                mesh_x_pps=0, mesh_y_pps=0, x_count=3,
                                y_count=3, algo='direct', tension=.2)}}
        job.move.set_move_transform(mesh)
        pm.load_profile('default')
        config = job.objects['configfile'] = Mock()
        config.get_status.return_value = {'config': {'homing_override': {
            'gcode': 'G28\n    BED_MESH_PROFILE LOAD=default'}}}
        self.print_file(';LAYER:31', 'G1 Z8.05', 'G1 X103.967 Y108.446 E3',
                        'M25', 'G1 X110 E4', paused=True)
        job._close()
        job.store.loadVariables()
        if legacy:
            del job.store.allVariables['resume_state']['bed_mesh']
        job.sd.print_stats.reset()
        mesh.set_mesh(None)
        job.pos[:] = [0.] * 4
        job.moves.clear()
        job.move.reset_last_position()
        job.expected_z = job.store.allVariables['resume_state']['machine_xyz'][2]
        return mesh

    def test_mesh_recovery_matches_printed_xyz(self):
        mesh = self.mesh_checkpoint()
        self.check_mesh_resume(mesh)

    def test_legacy_default_mesh(self):
        mesh = self.mesh_checkpoint(legacy=True)
        self.check_mesh_resume(mesh)

    def check_mesh_resume(self, mesh):
        job = self.job
        job.run_gcode(job.recover)
        self.assertIsNotNone(mesh.z_mesh)
        self.assertEqual(job.sd.print_stats.info_current_layer, 32)
        self.assertEqual(job.pos[:2], [103.967, 108.446])
        self.assertAlmostEqual(job.pos[2], 8.255)
        self.assertAlmostEqual(job.move.get_status(0.)['gcode_position'].z, 8.05)
        self.run_worker('paused')
        job.run_gcode('M24')
        self.run_worker('complete')
        self.assertAlmostEqual(job.pos[2], 8.255)
        self.assertAlmostEqual(job.pos[3], 1.)

    def test_changed_mesh_even_away_from_checkpoint(self):
        mesh = self.mesh_checkpoint()
        mesh.pmgr.profiles['default']['points'] = ((.4, .205, .205),) + ((.205,) * 3,) * 2
        with self.assertRaisesRegex(test_power_recovery.CommandError,
                                    'Recovery bed mesh profile changed'):
            self.job.run_gcode(self.job.recover)
        self.assertTrue(self.job.store.was_interrupted)
        self.assertEqual(self.job.moves, [])

    def test_already_lifted_direct_z_rejected(self):
        self.mesh_checkpoint()
        self.job.status['position'] = (0., 0., 10.255, 0.)
        with self.assertRaisesRegex(test_power_recovery.CommandError, 'Z already moved'):
            self.job.run_gcode(self.job.recover)
        self.assertEqual(self.job.moves, [])
        self.assertTrue(self.job.store.was_interrupted)

    def test_legacy_ambiguous_mesh_rejected(self):
        mesh = self.mesh_checkpoint(legacy=True)
        mesh.pmgr.profiles['other'] = mesh.pmgr.profiles['default']
        with self.assertRaisesRegex(test_power_recovery.CommandError,
                                    'Recovery transform changed'):
            self.job.run_gcode(self.job.recover)
        self.assertEqual(self.job.moves, [])

    def test_changed_transform_stops_before_descent(self):
        job = self.job
        self.print_file('G1 Z4', 'G1 X10 E1', 'M25', 'G1 X11 E2', paused=True)
        job._close()
        job.store.loadVariables()
        job.store.allVariables['resume_state']['machine_xyz'][0] += .2
        job.moves.clear()
        with self.assertRaisesRegex(test_power_recovery.CommandError,
                                    'Recovery transform changed'):
            job.run_gcode(job.recover)
        self.assertTrue(job.store.was_interrupted)
        self.assertFalse(job.sd.is_active())
        self.assertEqual(job.moves, [])

    def test_unmarked_fast_z_change(self):
        self.print_file('G1 Z0.2', 'G1 X1 E1', 'G1 Z0.4', 'G1 X2 E2',
                        'TEST_CAPTURE')
        self.assertEqual(self.records[0]['power_resume_z'], .4)
        self.assertIsNone(self.records[0]['resume_state']['current_layer'])

    def test_no_log_macro_and_cold_start(self):
        job = self.job
        job.dispatch.register_command('LOG_Z', None)
        job.dispatch.register_command('SAVE_LOCATION', None)
        heater = job.objects['heaters'].heaters['extruder']
        heater.get_temp.return_value = (190., 100.)
        def heat(cmd):
            heater.get_temp.return_value = (220., 220.)
        job.dispatch.register_command('TEST_HEAT', heat)
        self.print_file('G1 Z4', 'G1 X8 E1', 'TEST_CAPTURE',
                        'TEST_HEAT', 'TEST_ADVANCE S=2', 'G1 X10 E2',
                        'TEST_CAPTURE')
        self.assertNotIn('resume_state', self.records[0])
        self.assert_checkpoint(self.records[1], self.data.rindex(b'TEST_CAPTURE'), 10)

    def test_indirect_log_z_takes_over_after_commit(self):
        self.job._macro('LAYER_CHANGE', 'LOG_Z')
        self.print_file('G1 Z4', 'G1 X10 E1', 'TEST_CAPTURE',
                        'G1 X11 E2', 'LAYER_CHANGE', 'TEST_CAPTURE',
                        'TEST_ADVANCE S=31', 'G1 X12 E3', 'TEST_CAPTURE')
        first, logged, held = self.records
        self.assertEqual(first['resume_state']['source'], 'auto')
        self.assertEqual(logged['resume_state']['source'], 'LOG_Z')
        self.assert_checkpoint(logged, self.data.index(b'LAYER_CHANGE'), 11)
        self.assertEqual(held, logged)

    def test_failed_timer_log_keeps_automatic_saving(self):
        def tick(cmd):
            with patch.object(os, 'replace', side_effect=OSError('disk error')):
                with self.assertRaises(test_power_recovery.CommandError):
                    self.job.dispatch.run_script_from_command('LOG_Z')
        self.job.dispatch.register_command('TEST_TIMER', tick)
        with self.assertLogs(level='WARNING'):
            self.print_file('G1 Z4', 'G1 X10 E1', 'TEST_CAPTURE',
                            'G1 X11 E2', 'TEST_TIMER', 'TEST_ADVANCE S=31',
                            'G1 X12 E3', 'TEST_CAPTURE')
        self.assert_checkpoint(self.records[0], self.data.index(b'TEST_CAPTURE'), 10)
        self.assert_checkpoint(self.records[1], self.data.rindex(b'TEST_CAPTURE'), 12)
        self.assertEqual(self.records[1]['resume_state']['source'], 'auto')

    def test_print_start_only_and_print_end(self):
        self.print_file('PRINT_START', 'G1 Z4', 'M83', 'G1 X10 E1',
                        'TEST_CAPTURE', 'PRINT_END', 'TEST_ADVANCE S=31',
                        'G1 X11 E1', 'TEST_CAPTURE')
        first, ended = self.records
        self.assert_checkpoint(first, self.data.index(b'TEST_CAPTURE'), 10)
        self.assert_cleared(ended)

    def test_pause_resume_and_cancel(self):
        self.print_file('G1 Z4', 'G1 X10 E1', 'M25', 'TEST_ADVANCE S=31',
                        'G1 X12 E2', 'M25', 'G1 X13 E3', paused=True)
        self.assert_checkpoint(self.read_record(), self.data.index(b'M25'), 10)
        self.job.run_gcode('M24')
        self.run_worker('paused')
        self.assert_checkpoint(self.read_record(), self.data.rindex(b'M25'), 12)
        self.job.sd.do_cancel()
        self.assertEqual(self.job.sd.print_stats.state, 'cancelled')
        self.assert_cleared(self.read_record())

    def test_late_log_z_preserves_paused_checkpoint(self):
        self.print_file('G1 Z4', 'G1 X10 E1', 'LOG_Z', 'G1 X11 E2', 'M25',
                        'G1 X12 E3', 'LOG_Z', 'TEST_CAPTURE', paused=True)
        saved = self.read_record()
        self.assert_checkpoint(saved, self.data.index(b'LOG_Z'), 10)
        self.job.run_gcode('LOG_Z')
        self.assertEqual(self.read_record(), saved)
        self.job.run_gcode('M24')
        self.run_worker('complete')
        self.assert_checkpoint(self.records[0], self.data.rindex(b'LOG_Z'), 12)
        self.assert_cleared(self.read_record())

    def test_failed_write_preserves_record_and_print_retries(self):
        real_replace = os.replace

        def fail_second_write(src, dst):
            if replace.call_count == 2:
                raise OSError('simulated disk write failure')
            real_replace(src, dst)

        with patch.object(os, 'replace', side_effect=fail_second_write) as replace:
            with self.assertLogs(level='WARNING'):
                self.print_file('G1 Z4', 'G1 X10 E1', 'TEST_CAPTURE',
                                'TEST_ADVANCE S=31', 'G1 X11 E2', 'TEST_CAPTURE',
                                'TEST_ADVANCE S=31', 'G1 X12 E3', 'TEST_CAPTURE')
        first, failed, retried = self.records
        self.assert_checkpoint(first, self.data.index(b'TEST_CAPTURE'), 10)
        self.assertEqual(failed, first)
        self.assert_checkpoint(retried, self.data.rindex(b'TEST_CAPTURE'), 12)
        self.assert_cleared(self.read_record())

    def test_automatic_checkpoint_can_resume_after_restart(self):
        self.print_file('G1 Z4', 'G1 X10 E1', 'TEST_ADVANCE S=31',
                        'M25', 'G1 X12 E2', 'TEST_CAPTURE', paused=True)
        job = self.job
        # Stop the worker without normal job cleanup and reload the actual INI.
        job._close()
        job.sd.checkpoint_mode = 'off'
        job.sd.print_stats.reset()
        job.store.loadVariables()
        job.pos[:] = [0.] * 4
        job.move.reset_last_position()
        job.run_gcode(job.recover)
        self.assertEqual(job.sd.checkpoint_mode, 'auto')
        self.assertEqual(job.sd.file_position, self.data.index(b'TEST_ADVANCE'))
        self.assertEqual(job.pos, [10., 0., 4., 0.])
        self.run_worker('paused')
        job.run_gcode('M24')
        self.run_worker('complete')
        self.assertEqual(job.pos, [12., 0., 4., 1.])
        self.assert_checkpoint(self.records[0], self.data.index(b'TEST_CAPTURE'), 12)
        self.assert_cleared(self.read_record())

    def test_old_v2_checkpoint_keeps_log_z_after_restart(self):
        self.print_file('G1 Z4', 'G1 X10 E1', 'LOG_Z', 'M25',
                        'TEST_ADVANCE S=31', 'G1 X12 E2', 'TEST_CAPTURE',
                        'LOG_Z', 'TEST_CAPTURE', paused=True)
        job = self.job
        job._close()
        job.sd.checkpoint_mode = 'off'
        job.sd.print_stats.reset()
        # Deployed V2 records written before mode selection have no source.
        old = self.read_record()['resume_state']
        del old['source']
        job.store._save({'resume_state': old})
        job.store.loadVariables()
        job.pos[:] = [0.] * 4
        job.move.reset_last_position()
        job.run_gcode(job.recover)
        self.assertEqual(job.sd.checkpoint_mode, 'LOG_Z')
        self.run_worker('paused')
        job.run_gcode('M24')
        self.run_worker('complete')
        self.assert_checkpoint(self.records[0], self.data.index(b'LOG_Z'), 10)
        self.assert_checkpoint(self.records[1], self.data.rindex(b'LOG_Z'), 12)
        self.assert_cleared(self.read_record())

    def test_unhomed_or_cold_or_insufficient_clearance(self):
        heater = self.job.objects['heaters'].heaters['extruder']
        for axes, target, z in [('xy', 220, 4), ('xyz', 0, 4), ('xyz', 220, 199)]:
            with self.subTest(axes=axes, target=target, z=z):
                self.job.status['homed_axes'] = axes
                heater.get_temp.return_value = (20., target)
                self.print_file('G92 E0', 'G1 X0 Z%d' % z, 'G1 X10 E1',
                                'TEST_CAPTURE')
                self.assertNotIn('resume_state', self.records[-1])


if __name__ == '__main__':
    unittest.main()
