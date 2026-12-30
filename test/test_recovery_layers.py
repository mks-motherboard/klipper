"""Exercise layer reporting through the virtual SD and recovery dispatchers."""
import unittest

if __package__:
    from . import test_recovery_modes
else:
    import test_recovery_modes


class RecoveryLayersTest(unittest.TestCase):
    def setUp(self):
        self.case = case = test_recovery_modes.RecoveryModesTest()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.job = case.job
        self.live = []
        self.job.dispatch.register_command('TEST_LAYER', self.capture)

    def capture(self, cmd):
        stats = self.job.sd.print_stats
        info = stats.get_status(stats.reactor.monotonic())['info']
        self.live.append((info['current_layer'], info['total_layer']))

    def test_switch_only_on_xy_extrusion(self):
        self.case.print_file(
            ';LAYER_COUNT:25', ';LAYER:16', 'G1 Z4.3', 'G1 X1 E1',
            'TEST_LAYER', 'TEST_CAPTURE', ';LAYER:17', ';LAYER_CHANGE',
            'G1 Z6.3', 'G1 E0', 'G1 X3', 'G1 E1', 'TEST_LAYER', 'TEST_CAPTURE',
            'G1 Z4.55', 'G1 X4 E2', 'TEST_LAYER', 'TEST_CAPTURE')
        self.assertEqual(self.live, [(17, 25), (17, 25), (18, 25)])
        first, travel, next_layer = self.case.records
        self.assertEqual(first, travel)
        self.assertEqual(next_layer['resume_state']['current_layer'], 18)
        self.assertEqual(next_layer['power_resume_z'], 4.55)
        self.assertEqual(next_layer['byte'], self.case.data.rindex(b'TEST_LAYER'))

    def test_explicit_then_comment_after_restart(self):
        self.case.print_file(
            'SET_PRINT_STATS_INFO TOTAL_LAYER=32 CURRENT_LAYER=17',
            ';LAYER_CHANGE', 'G1 Z4', 'G1 X1 E1', 'M25',
            'TEST_LAYER', ';LAYER_CHANGE', 'G1 Z6', 'TEST_LAYER',
            'G1 Z4.25', 'G1 X2 E2', 'TEST_LAYER', 'TEST_CAPTURE', paused=True)
        job = self.job
        job._close()
        job.sd.print_stats.reset()
        job.store.loadVariables()
        job.pos[:] = [0.] * 4
        job.move.reset_last_position()
        job.run_gcode(job.recover)
        self.case.run_worker('paused')
        job.run_gcode('M24')
        self.case.run_worker('complete')
        self.assertEqual(self.live, [(17, 32), (17, 32), (18, 32)])
        state = self.case.records[0]['resume_state']
        self.assertEqual(state['current_layer'], 18)
        self.assertFalse(state['explicit_layer'])

    def test_numbered_change_and_explicit_precedence(self):
        self.case.print_file(
            '; total layer number: 100', '; CHANGE_LAYER', 'G1 Z.3',
            'G1 X1 E1', 'TEST_LAYER', '; CHANGE_LAYER',
            '; layer num/total_layer_count: 18/100', 'G1 Z4.55',
            'G1 X2 E2', 'TEST_LAYER', '; CHANGE_LAYER',
            'SET_PRINT_STATS_INFO CURRENT_LAYER=19', ';LAYER:19',
            'G1 Z6.55', 'TEST_LAYER', 'G1 Z4.8', 'G1 X3 E3', 'TEST_LAYER')
        self.assertEqual(self.live, [(1, 100), (18, 100), (18, 100), (19, 100)])

    def test_footer_known_at_first_checkpoint(self):
        self.case.print_file(
            ';LAYER_CHANGE', 'G1 Z.3', 'G1 X1 E1', 'TEST_CAPTURE',
            ';' + 'x' * 65536, '; total layers count = 121')
        state = self.case.records[0]['resume_state']
        self.assertEqual(state['current_layer'], 1)
        self.assertEqual(state['total_layer'], 121)

    def test_pending_command_and_final_extrusion(self):
        self.case.print_file(
            ';LAYER:16', 'G1 Z4.3', 'G1 X1 E1',
            'SET_PRINT_STATS_INFO CURRENT_LAYER=18 TOTAL_LAYER=32',
            '; layer num/total_layer_count: 12/12', 'G1 Z4.55', 'TEST_LAYER',
            'G1 X2 E2')
        self.assertEqual(self.live, [(17, 32)])
        self.assertEqual(self.job.sd.print_stats.info_current_layer, 18)

    def test_no_inference_from_z_or_invalid_markers(self):
        self.case.print_file(
            ';LAYER:0.5', '; layer num/total_layer_count: 99/7',
            'G1 Z4.55', 'G1 X1 E1', 'TEST_LAYER',
            'G1 Z8.05', 'G1 X2 E2', 'TEST_LAYER')
        self.assertEqual(self.live, [(None, None), (None, None)])

    def test_explicit_log_z_keeps_immediate_layer(self):
        self.case.print_file('SET_PRINT_STATS_INFO CURRENT_LAYER=5',
                             'TEST_LAYER', ';LAYER_CHANGE',
                             'G1 Z4', 'G1 X1 E1', 'LOG_Z', 'TEST_CAPTURE')
        self.assertEqual(self.live, [(5, None)])
        self.assertEqual(self.case.records[0]['resume_state']['current_layer'], 5)
