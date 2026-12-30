# A simple timer for executing gcode templates
#
# Copyright (C) 2019  Eric Callahan <arksine.code@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging, re

class DelayedGcode:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.name = config.get_name().split()[1]
        self.gcode = self.printer.lookup_object('gcode')
        gcode_macro = self.printer.load_object(config, 'gcode_macro')
        self.timer_gcode = gcode_macro.load_template(config, 'gcode')
        self.startup_z_zero = False
        if self.name.upper() == 'KINEMATIC_POSITION':
            # Match only the static MKS boot placeholder, never evaluate a
            # template early or suppress a script that also moves an axis.
            script = config.get('gcode')
            commands = [line.split(';', 1)[0].split('#', 1)[0].strip()
                        for line in script.splitlines()]
            self.startup_z_zero = ('{' not in script and re.fullmatch(
                r'SET_KINEMATIC_POSITION[ \t]+Z=[+-]?0+(?:\.0*)?',
                '\n'.join(filter(None, commands)), re.I) is not None)
        self.duration = config.getfloat('initial_duration', 0., minval=0.)
        self.timer_handler = None
        self.inside_timer = self.repeat = False
        self.printer.register_event_handler("klippy:ready", self._handle_ready)
        self.gcode.register_mux_command(
            "UPDATE_DELAYED_GCODE", "ID", self.name,
            self.cmd_UPDATE_DELAYED_GCODE,
            desc=self.cmd_UPDATE_DELAYED_GCODE_help)
    def _handle_ready(self):
        waketime = self.reactor.NEVER
        if self.duration:
            sd = (self.printer.lookup_object('virtual_sdcard', None)
                  if self.startup_z_zero else None)
            if sd is not None and sd.has_auto_z_checkpoint():
                # Keep the timer registered for explicit UPDATE_DELAYED_GCODE.
                # Arming it on boot could also overwrite a fast recovery.
                logging.info("Pending automatic recovery: skip startup Z=0")
            else:
                waketime = self.reactor.monotonic() + self.duration
        self.timer_handler = self.reactor.register_timer(
            self._gcode_timer_event, waketime)
    def _gcode_timer_event(self, eventtime):
        self.inside_timer = True
        try:
            if self.name == 'AUTO_LOG_Z':
                # Recheck is_active after a concurrent PAUSE/CANCEL completes.
                with self.gcode.get_mutex():
                    self.gcode.run_script_from_command(self.timer_gcode.render())
            else:
                self.gcode.run_script(self.timer_gcode.render())
        except Exception:
            logging.exception("Script running error")
        nextwake = self.reactor.NEVER
        if self.repeat:
            nextwake = eventtime + self.duration
        self.inside_timer = self.repeat = False
        return nextwake
    cmd_UPDATE_DELAYED_GCODE_help = "Update the duration of a delayed_gcode"
    def cmd_UPDATE_DELAYED_GCODE(self, gcmd):
        self.duration = gcmd.get_float('DURATION', minval=0.)
        if self.inside_timer:
            self.repeat = (self.duration != 0.)
        else:
            waketime = self.reactor.NEVER
            if self.duration:
                waketime = self.reactor.monotonic() + self.duration
            self.reactor.update_timer(self.timer_handler, waketime)

def load_config_prefix(config):
    return DelayedGcode(config)
