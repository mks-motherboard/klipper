# Virtual SDCard print stat tracking
#
# Copyright (C) 2020  Eric Callahan <arksine.code@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import collections

class PrintStats:
    def __init__(self, config):
        self.printer = printer = config.get_printer()
        self.gcode_move = printer.load_object(config, 'gcode_move')
        self.reactor = printer.get_reactor()
        self.reset()
        # Register commands
        self.gcode = printer.lookup_object('gcode')
        self.gcode.register_command(
            "SET_PRINT_STATS_INFO", self.cmd_SET_PRINT_STATS_INFO,
            desc=self.cmd_SET_PRINT_STATS_INFO_help)
    def _update_filament_usage(self, eventtime):
        gc_status = self.gcode_move.get_status(eventtime)
        cur_epos = gc_status['position'].e
        self.filament_used += (cur_epos - self.last_epos) \
            / gc_status['extrude_factor']
        self.last_epos = cur_epos
    def set_current_file(self, filename):
        self.reset()
        self.filename = filename
    def note_start(self):
        curtime = self.reactor.monotonic()
        if self.print_start_time is None:
            self.print_start_time = curtime
        elif self.last_pause_time is not None:
            # Update pause time duration
            pause_duration = curtime - self.last_pause_time
            self.prev_pause_duration += pause_duration
            self.last_pause_time = None
        # Reset last e-position
        gc_status = self.gcode_move.get_status(curtime)
        self.last_epos = gc_status['position'].e
        self.state = "printing"
        self.error_message = ""
    def note_pause(self):
        if self.last_pause_time is None:
            curtime = self.reactor.monotonic()
            self.last_pause_time = curtime
            # update filament usage
            self._update_filament_usage(curtime)
        if self.state != "error":
            self.state = "paused"
    def note_complete(self):
        self._note_finish("complete")
    def note_error(self, message):
        self._note_finish("error", message)
    def note_cancel(self):
        self._note_finish("cancelled")
    def _note_finish(self, state, error_message = ""):
        if self.print_start_time is None:
            return
        self.state = state
        self.error_message = error_message
        eventtime = self.reactor.monotonic()
        self.total_duration = eventtime - self.print_start_time
        if self.filament_used < 0.0000001:
            # No positive extusion detected during print
            self.init_duration = self.total_duration - \
                self.prev_pause_duration
        self.print_start_time = None
    def stage_layer(self, current=None, explicit=False):
        # A slicer may emit both a change marker and a numbered layer
        # before the same move. Prefer the explicit command for this layer.
        if not explicit and self.pending_explicit:
            return
        if current is None:
            if self.pending_layer is not None:
                return
            current = (self.info_current_layer or 0) + 1
        self.pending_layer = current
        self.pending_explicit = explicit
    def commit_layer(self):
        if self.pending_layer is None:
            return
        current = self.pending_layer
        if self.info_total_layer is not None and current > self.info_total_layer:
            current = self.info_total_layer if self.pending_explicit else None
        if current != self.info_current_layer:
            # Lookahead can read several layers ahead. Snapshots need the
            # queued layer, while the screen needs the last completed one.
            self._reported_layer(self.reactor.monotonic())
            step = [self.info_current_layer, None]
            def scheduled(end_time):
                step[1] = end_time
            self.printer.lookup_object('toolhead').register_lookahead_callback(scheduled)
            self.layer_queue.append(step)
        self.info_current_layer = current
        self.explicit_layer = self.pending_explicit
        self.pending_layer = None
        self.pending_explicit = False
    def _reported_layer(self, eventtime):
        if self.layer_queue:
            toolhead = self.printer.lookup_object('toolhead')
            clock = toolhead.get_status(eventtime)['estimated_print_time']
            while self.layer_queue:
                previous, end_time = self.layer_queue[0]
                if end_time is None or end_time > clock:
                    return previous
                self.layer_queue.popleft()
        return self.info_current_layer
    cmd_SET_PRINT_STATS_INFO_help = "Pass slicer info like layer act and " \
                                    "total to klipper"
    def cmd_SET_PRINT_STATS_INFO(self, gcmd):
        total_layer = gcmd.get_int("TOTAL_LAYER", self.info_total_layer, \
                                   minval=0)
        current_layer = gcmd.get_int("CURRENT_LAYER", self.info_current_layer, \
                                     minval=0)
        if total_layer == 0:
            self._reset_layers()
            return
        if total_layer != self.info_total_layer:
            self.info_total_layer = total_layer
            if self.info_current_layer is None:
                self.info_current_layer = 0

        if gcmd.get('CURRENT_LAYER', None) is not None:
            sd = self.printer.lookup_object('virtual_sdcard', None)
            if (sd is not None and sd.checkpoint_mode == 'auto'
                    and sd.is_cmd_from_sd()):
                self.stage_layer(current_layer, explicit=True)
                return
            self.pending_layer = None
            self.pending_explicit = False
            self.layer_queue.clear()
            self.explicit_layer = True
        if current_layer is not None:
            self.info_current_layer = min(current_layer, total_layer) \
                if total_layer is not None else current_layer
    def reset(self):
        self.filename = self.error_message = ""
        self.state = "standby"
        self.prev_pause_duration = self.last_epos = 0.
        self.filament_used = self.total_duration = 0.
        self.print_start_time = self.last_pause_time = None
        self.init_duration = 0.
        self._reset_layers()
    def _reset_layers(self):
        self.layer_queue = collections.deque()
        self.pending_layer = None
        self.pending_explicit = False
        self.explicit_layer = False
        self.info_total_layer = None
        self.info_current_layer = None
    def get_status(self, eventtime):
        time_paused = self.prev_pause_duration
        if self.print_start_time is not None:
            if self.last_pause_time is not None:
                # Calculate the total time spent paused during the print
                time_paused += eventtime - self.last_pause_time
            else:
                # Accumulate filament if not paused
                self._update_filament_usage(eventtime)
            self.total_duration = eventtime - self.print_start_time
            if self.filament_used < 0.0000001:
                # Track duration prior to extrusion
                self.init_duration = self.total_duration - time_paused
        print_duration = self.total_duration - self.init_duration - time_paused
        return {
            'filename': self.filename,
            'total_duration': self.total_duration,
            'print_duration': print_duration,
            'filament_used': self.filament_used,
            'state': self.state,
            'message': self.error_message,
            'info': {'total_layer': self.info_total_layer,
                     'current_layer': self._reported_layer(eventtime)}
        }

def load_config(config):
    return PrintStats(config)
