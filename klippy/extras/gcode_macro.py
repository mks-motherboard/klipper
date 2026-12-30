# Add ability to define custom g-code macros
#
# Copyright (C) 2018-2021  Kevin O'Connor <kevin@koconnor.net>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import traceback, logging, ast, copy, json, re
import jinja2


######################################################################
# Template handling
######################################################################

# Wrapper for access to printer object get_status() methods
class GetStatusWrapper:
    def __init__(self, printer, eventtime=None):
        self.printer = printer
        self.eventtime = eventtime
        self.cache = {}
    def __getitem__(self, val):
        sval = str(val).strip()
        if sval in self.cache:
            return self.cache[sval]
        po = self.printer.lookup_object(sval, None)
        if po is None or not hasattr(po, 'get_status'):
            raise KeyError(val)
        if self.eventtime is None:
            self.eventtime = self.printer.get_reactor().monotonic()
        self.cache[sval] = res = copy.deepcopy(po.get_status(self.eventtime))
        return res
    def __contains__(self, val):
        try:
            self.__getitem__(val)
        except KeyError as e:
            return False
        return True
    def __iter__(self):
        for name, obj in self.printer.lookup_objects():
            if self.__contains__(name):
                yield name

# Wrapper around a Jinja2 template
class TemplateWrapper:
    def __init__(self, printer, env, name, script):
        self.printer = printer
        self.name = name
        self.gcode = self.printer.lookup_object('gcode')
        gcode_macro = self.printer.lookup_object('gcode_macro')
        self.create_template_context = gcode_macro.create_template_context
        try:
            self.template = env.from_string(script)
        except Exception as e:
            msg = "Error loading template '%s': %s" % (
                 name, traceback.format_exception_only(type(e), e)[-1])
            logging.exception(msg)
            raise printer.config_error(msg)
    def render(self, context=None):
        if context is None:
            context = self.create_template_context()
        try:
            return str(self.template.render(context))
        except Exception as e:
            msg = "Error evaluating '%s': %s" % (
                self.name, traceback.format_exception_only(type(e), e)[-1])
            logging.exception(msg)
            raise self.gcode.error(msg)
    def run_gcode_from_command(self, context=None):
        self.gcode.run_script_from_command(self.render(context))

# Main gcode macro template tracking
class PrinterGCodeMacro:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.env = jinja2.Environment('{%', '%}', '{', '}')
    def load_template(self, config, option, default=None):
        name = "%s:%s" % (config.get_name(), option)
        if default is None:
            script = config.get(option)
        else:
            script = config.get(option, default)
        return TemplateWrapper(self.printer, self.env, name, script)
    def _action_emergency_stop(self, msg="action_emergency_stop"):
        self.printer.invoke_shutdown("Shutdown due to %s" % (msg,))
        return ""
    def _action_respond_info(self, msg):
        self.printer.lookup_object('gcode').respond_info(msg)
        return ""
    def _action_raise_error(self, msg):
        raise self.printer.command_error(msg)
    def _action_call_remote_method(self, method, **kwargs):
        webhooks = self.printer.lookup_object('webhooks')
        try:
            webhooks.call_remote_method(method, **kwargs)
        except self.printer.command_error:
            logging.exception("Remote Call Error")
        return ""
    def create_template_context(self, eventtime=None):
        return {
            'printer': GetStatusWrapper(self.printer, eventtime),
            'action_emergency_stop': self._action_emergency_stop,
            'action_respond_info': self._action_respond_info,
            'action_raise_error': self._action_raise_error,
            'action_call_remote_method': self._action_call_remote_method,
        }

def load_config(config):
    return PrinterGCodeMacro(config)


######################################################################
# GCode macro
######################################################################

class GCodeMacro:
    def __init__(self, config):
        if len(config.get_name().split()) > 2:
            raise config.error(
                    "Name of section '%s' contains illegal whitespace"
                    % (config.get_name()))
        name = config.get_name().split()[1]
        self.alias = name.upper()
        self.printer = printer = config.get_printer()
        gcode_macro = printer.load_object(config, 'gcode_macro')
        self.template = gcode_macro.load_template(config, 'gcode')
        if self.alias == 'RESUME_INTERRUPTED':
            lines = [
                ' '.join(line.split('#')[0].split(';')[0].upper().split())
                for line in config.get('gcode').splitlines()]
            self.requires_zmax = 'ZMAX_PROBE_CALIBRATE' in lines
            self.direct_z = ('SET_KINEMATIC_POSITION Z={Z_HEIGHT}' in lines
                             and 'G28 X Y' in lines)
            self.dual_temperature = any('E2_TEMP' in line for line in lines)
        self.gcode = printer.lookup_object('gcode')
        self.rename_existing = config.get("rename_existing", None)
        self.cmd_desc = config.get("description", "G-Code macro")
        if self.rename_existing is not None:
            if (self.gcode.is_traditional_gcode(self.alias)
                != self.gcode.is_traditional_gcode(self.rename_existing)):
                raise config.error(
                    "G-Code macro rename of different types ('%s' vs '%s')"
                    % (self.alias, self.rename_existing))
            printer.register_event_handler("klippy:connect",
                                           self.handle_connect)
        else:
            self.gcode.register_command(self.alias, self.cmd,
                                        desc=self.cmd_desc)
        self.gcode.register_mux_command("SET_GCODE_VARIABLE", "MACRO",
                                        name, self.cmd_SET_GCODE_VARIABLE,
                                        desc=self.cmd_SET_GCODE_VARIABLE_help)
        self.in_script = False
        self.variables = {}
        prefix = 'variable_'
        for option in config.get_prefix_options(prefix):
            try:
                literal = ast.literal_eval(config.get(option))
                json.dumps(literal, separators=(',', ':'))
                self.variables[option[len(prefix):]] = literal
            except (SyntaxError, TypeError, ValueError) as e:
                raise config.error(
                    "Option '%s' in section '%s' is not a valid literal: %s" % (
                        option, config.get_name(), e))
    def handle_connect(self):
        prev_cmd = self.gcode.register_command(self.alias, None)
        if prev_cmd is None:
            raise self.printer.config_error(
                "Existing command '%s' not found in gcode_macro rename"
                % (self.alias,))
        pdesc = "Renamed builtin of '%s'" % (self.alias,)
        self.gcode.register_command(self.rename_existing, prev_cmd, desc=pdesc)
        self.gcode.register_command(self.alias, self.cmd, desc=self.cmd_desc)
    def get_status(self, eventtime):
        return self.variables
    cmd_SET_GCODE_VARIABLE_help = "Set the value of a G-Code macro variable"
    def cmd_SET_GCODE_VARIABLE(self, gcmd):
        variable = gcmd.get('VARIABLE')
        value = gcmd.get('VALUE')
        if variable not in self.variables:
            raise gcmd.error("Unknown gcode_macro variable '%s'" % (variable,))
        try:
            literal = ast.literal_eval(value)
            json.dumps(literal, separators=(',', ':'))
        except (SyntaxError, TypeError, ValueError) as e:
            raise gcmd.error("Unable to parse '%s' as a literal: %s" %
                             (value, e))
        v = dict(self.variables)
        v[variable] = literal
        self.variables = v
    def _prepare_auto_recovery(self, gcmd, lines, commands, variables):
        home = commands.index('G28 X Y')
        # The P260/P300 X branch moves to X0 Y0 before the Y branch
        # homes Y. Run the same override in the safe order.
        config = self.printer.lookup_object('configfile', None)
        if config is not None:
            raw = config.get_status(self.printer.get_reactor().monotonic())['config']
            override = raw.get('homing_override', {}).get('gcode', '')
            if re.search(r'(?im)^\s*G0\s+X0\s+Y0\b', override):
                lines[home:home+1] = ['G28 Y', 'G28 X']
        # Older K600 macros end at homing. Older K400 macros only
        # select copy/mirror when print_stats is already printing.
        if self.dual_temperature:
            tool = 'T%d' % (variables['current_extruder'] - 1)
            mode = variables['print_mode']
            if tool == 'T1' and tool not in commands[home+1:]:
                lines.extend(['RECORD_GCODE_STATE', tool])
            if mode in ('COPY_MODE', 'MIRROR_MODE'):
                activate = 'ACTIVATE_' + mode
                if activate not in commands[home+1:]:
                    lines.append(activate)
            for cmd in lines:
                if (cmd in ('T0', 'T1', 'ACTIVATE_COPY_MODE',
                            'ACTIVATE_MIRROR_MODE')
                        and cmd not in self.gcode.gcode_handlers):
                    raise gcmd.error("Recovery tool or carriage mode mismatch")
    def _run_recovery(self, gcmd, context):
        # Check the rendered macro before executing any moves. K400 profiles
        # may heat between the declared Z and XY homing.
        script = self.template.render(context)
        lines = [line.split(';')[0].strip() for line in script.splitlines()]
        lines = [line for line in lines if line]
        commands = [' '.join(line.upper().split()) for line in lines]
        if 'G28 X Y' not in commands[1:]:
            raise gcmd.error("Missing XY homing in recovery sequence")
        store = self.printer.lookup_object('save_variables')
        sd = self.printer.lookup_object('virtual_sdcard')
        auto = store.allVariables['resume_state'].get('source') == 'auto'
        toolhead = self.printer.lookup_object('toolhead')
        if auto:
            self._prepare_auto_recovery(gcmd, lines, commands, store.pending)
        z = float(store.pending['power_resume_z'])
        if self.requires_zmax:
            # The early K600 macro assigned a fictitious 50 mm and blindly
            # travelled to zero before probing. Start the probe in place.
            if commands[:3] == ['SET_KINEMATIC_POSITION Z=50', 'G1 Z0 F2000',
                                'ZMAX_PROBE_CALIBRATE']:
                del lines[:2]
            elif commands[0] != 'ZMAX_PROBE_CALIBRATE':
                raise gcmd.error("Unsupported Z MAX recovery sequence")
            probe = self.printer.lookup_object('probe')
            before = probe.zmax_count
            status = toolhead.get_status(self.printer.get_reactor().monotonic())
            if 'z' not in status['homed_axes']:
                # Do not depend on the startup timer running before the probe.
                lines.insert(0, 'SET_KINEMATIC_POSITION Z=0')
        else:
            # Declare physical Z, then lift before traversing the print.
            if commands[0] != ('SET_KINEMATIC_POSITION Z=%s' % z).upper():
                raise gcmd.error("Unsupported direct Z recovery sequence")
            if auto and any(re.match(r'(?:G0*[01](?![\d.])|SET_KINEMATIC_POSITION\b).*Z',
                                     cmd) for cmd in commands[1:]):
                raise gcmd.error("Unsupported direct Z recovery sequence")
            lines[1:1] = ["G91", "G1 Z2 F300", "G90"]
        # Validate the entire sequence before enabling heat. Neither setting
        # machine coordinates nor probing/lifting is allowed during preheat.
        sd.preheat_recovery_nozzles(gcmd)
        for index, line in enumerate(lines):
            if sd.recovery_cancelled or self.printer.is_shutdown():
                raise gcmd.error("Power recovery interrupted")
            if auto and not self.requires_zmax and index == 1:
                # Fail closed before issuing the first physical Z move.
                store.set_recovery_z_uncertain(True)
            cmd = line.split()[0].upper()
            if auto and cmd == 'G28':
                clearance = z if self.requires_zmax else z + 2.
                if not abs(toolhead.get_position()[2] - clearance) <= .001:
                    raise gcmd.error("Recovery XYZ mismatch: unexpected Z clearance")
            z_move = cmd in ('G0', 'G1') and 'Z' in line.upper()
            if cmd in ('M109', 'M190', 'TEMPERATURE_WAIT'):
                sd.recovery_stage = 'heat'
            elif cmd == 'G28':
                sd.recovery_stage = 'home'
            elif cmd == 'ZMAX_PROBE_CALIBRATE' or z_move:
                # K600 probes upward, then moves down to XY clearance.
                sd.recovery_stage = 'position' if self.requires_zmax and z_move else 'lift'
            else:
                sd.recovery_stage = 'prepare'
            self.gcode.run_script_from_command(line)
            if z_move or cmd == 'ZMAX_PROBE_CALIBRATE':
                toolhead.wait_moves()
            if self.requires_zmax and cmd == 'ZMAX_PROBE_CALIBRATE':
                if probe.zmax_count == before:
                    raise gcmd.error("Recovery incomplete: check Z MAX and homing")
            if auto and self.requires_zmax and cmd == 'SET_KINEMATIC_POSITION':
                # The Z MAX return command uses an absolute machine height,
                # independent of any G92 or previous tool's origin.
                self.gcode.run_script_from_command(
                    "G92 Z%s" % toolhead.get_position()[2])
    def cmd(self, gcmd):
        if self.in_script:
            raise gcmd.error("Macro %s called recursively" % (self.alias,))
        sd = None
        if self.alias in ('LOG_Z', 'PRINT_END', 'RESUME_INTERRUPTED'):
            sd = self.printer.lookup_object('virtual_sdcard', None)
        if self.alias == 'RESUME_INTERRUPTED' and (sd is None or not sd.recovering):
            raise gcmd.error("Use SDCARD_RECOVER_FILE for power recovery")
        if self.alias == 'PRINT_END' and sd is not None:
            sd.checkpoint_mode = 'off'
        if self.alias == 'LOG_Z' and sd is not None and not sd.can_checkpoint():
            # A late timer must not overwrite a paused or finished job.
            return
        kwparams = dict(self.variables)
        kwparams.update(self.template.create_template_context())
        kwparams['params'] = gcmd.get_command_parameters()
        kwparams['rawparams'] = gcmd.get_raw_command_parameters()
        self.in_script = True
        try:
            store = None
            if self.alias in ('LOG_Z', 'PRINT_START', 'SAVE_LOCATION'):
                store = self.printer.lookup_object('save_variables', None)
            if self.alias == 'RESUME_INTERRUPTED':
                self._run_recovery(gcmd, kwparams)
            elif store is None:
                self.template.run_gcode_from_command(kwparams)
            else:
                with store.transaction():
                    self.template.run_gcode_from_command(kwparams)
                    if (self.alias == 'LOG_Z' and sd is not None
                            and store.pending.get('byte') == sd.file_position
                            and sd.can_checkpoint()):
                        # Some slicers emit LOG_Z without PRINT_START. Arm the
                        # same transaction, never run a user's start macro here.
                        store.pending['was_interrupted'] = True
        finally:
            self.in_script = False

def load_config_prefix(config):
    return GCodeMacro(config)
