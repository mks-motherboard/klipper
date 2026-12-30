# Virtual sdcard support (print files directly from a host g-code file)
#
# Copyright (C) 2018  Kevin O'Connor <kevin@koconnor.net>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import os, logging, io, re

VALID_GCODE_EXTS = ['gcode', 'g', 'gco']
RECOVERY_VERSION = 2
CHECKPOINT_INTERVAL = 30.
LOG_Z_CMD = re.compile(br'^[ \t]*(?:N\d+[ \t]*)?LOG_Z(?=[ \t;#*\r\n])',
                       re.I | re.M)
PRINT_MOVE = re.compile(r'^\s*(?:N\d+\s*)?G0*[0123](?![\d.])', re.I)
LAYER_TOTAL = re.compile(
    r'^[ \t]*;[ \t]*(?:LAYER_COUNT|total[ \t]+layers?[ \t]+(?:count|number))'
    r'[ \t]*[:=][ \t]*(\d{1,9})[ \t\r]*$', re.I | re.M)
LAYER_COMMENT = re.compile(
    r'^\s*;\s*(?:LAYER:\s*(-?\d{1,9})|LAYER_CHANGE|CHANGE_LAYER|'
    r'layer\s+num/total_layer_count\s*:\s*(\d{1,9})\s*/\s*(\d{1,9}))\s*$', re.I)
RECOVERY_HEATERS = {'e1_temp': 'extruder', 'e2_temp': 'extruder1',
                    'bed_temp': 'heater_bed'}

class VirtualSD:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.printer.register_event_handler("klippy:shutdown",
                                            self.handle_shutdown)
        # sdcard state
        sd = config.get('path')
        self.sdcard_dirname = os.path.normpath(os.path.expanduser(sd))
        self.current_file = None
        self.file_position = self.file_size = 0
        # Print Stat Tracking
        self.print_stats = self.printer.load_object(config, 'print_stats')
        # Work timer
        self.reactor = self.printer.get_reactor()
        self.must_pause_work = self.cmd_from_sd = False
        self.next_file_position = 0
        self.work_timer = None
        self.checkpoint_serial = self.committed_serial = 0
        self.recovering = self.recovery_cancelled = False
        self.recovery_stage = None
        self.recovery_boot_timer = None
        self.legacy_recovery = False
        self.checkpoint_mode = 'off'
        self.next_checkpoint = 0.
        self.checkpoint_z = None
        self.checkpoint_layer = None
        self.retry_checkpoint = 0.
        # Error handling
        gcode_macro = self.printer.load_object(config, 'gcode_macro')
        self.gcode = self.printer.lookup_object('gcode')
        self.save_variables = self.printer.lookup_object('save_variables')
        self.on_error_gcode = gcode_macro.load_template(
            config, 'on_error_gcode', '')
        # Register commands
        self.gcode = self.printer.lookup_object('gcode')
        for cmd in ['M20', 'M21', 'M23', 'M24', 'M25', 'M26', 'M27']:
            self.gcode.register_command(cmd, getattr(self, 'cmd_' + cmd))
        for cmd in ['M28', 'M29', 'M30']:
            self.gcode.register_command(cmd, self.cmd_error)
        self.gcode.register_command(
            "SDCARD_RESET_FILE", self.cmd_SDCARD_RESET_FILE,
            desc=self.cmd_SDCARD_RESET_FILE_help)
        self.gcode.register_command(
            "SDCARD_PRINT_FILE", self.cmd_SDCARD_PRINT_FILE,
            desc=self.cmd_SDCARD_PRINT_FILE_help)
        self.gcode.register_command(
            "SDCARD_RECOVER_FILE", self.cmd_SDCARD_RECOVER_FILE,
            desc="Restore the saved job before starting the SD worker")
        self.gcode.register_command("ALLOW_INTERRUPT", self.cmd_ALLOW_INTERRUPT)
    def handle_shutdown(self):
        if self.work_timer is not None:
            self.must_pause_work = True
            try:
                readpos = max(self.file_position - 1024, 0)
                readcount = self.file_position - readpos
                self.current_file.seek(readpos)
                data = self.current_file.read(readcount + 128)
            except:
                logging.exception("virtual_sdcard shutdown read")
                return
            logging.info("Virtual sdcard (%d): %s\nUpcoming (%d): %s",
                         readpos, repr(data[:readcount]),
                         self.file_position, repr(data[readcount:]))
    def stats(self, eventtime):
        if self.work_timer is None:
            return False, ""
        return True, "sd_pos=%d" % (self.file_position,)
    def get_file_list(self, check_subdirs=False):
        if check_subdirs:
            flist = []
            for root, dirs, files in os.walk(
                    self.sdcard_dirname, followlinks=True):
                for name in files:
                    ext = name[name.rfind('.')+1:]
                    if ext not in VALID_GCODE_EXTS:
                        continue
                    full_path = os.path.join(root, name)
                    r_path = full_path[len(self.sdcard_dirname) + 1:]
                    size = os.path.getsize(full_path)
                    flist.append((r_path, size))
            return sorted(flist, key=lambda f: f[0].lower())
        else:
            dname = self.sdcard_dirname
            try:
                filenames = os.listdir(self.sdcard_dirname)
                return [(fname, os.path.getsize(os.path.join(dname, fname)))
                        for fname in sorted(filenames, key=str.lower)
                        if not fname.startswith('.')
                        and os.path.isfile((os.path.join(dname, fname)))]
            except:
                logging.exception("virtual_sdcard get_file_list")
                raise self.gcode.error("Unable to get file list")
    def get_status(self, eventtime):
        return {
            'file_path': self.file_path(),
            'progress': self.progress(),
            'is_active': self.is_active(),
            'recovering': self.recovering,
            'recovery_z_uncertain': (not self.recovering and
                                     self.save_variables.recovery_z_uncertain()),
            'recovery_stage': self.recovery_stage if self.recovering else None,
            'recovery_version': RECOVERY_VERSION,
            'update_locked': self.gcode.is_update_locked(),
            'file_position': self.file_position,
            'file_size': self.file_size,
        }
    def file_path(self):
        if self.current_file:
            return self.current_file.name
        return None
    def progress(self):
        if self.file_size:
            return float(self.file_position) / self.file_size
        else:
            return 0.
    def is_active(self):
        return self.work_timer is not None
    def do_pause(self):
        if self.work_timer is not None:
            self.must_pause_work = True
            while self.work_timer is not None and not self.cmd_from_sd:
                self.reactor.pause(self.reactor.monotonic() + .001)
    def _update_log_timer(self, duration):
        if self.printer.lookup_object('delayed_gcode AUTO_LOG_Z', None):
            self.gcode.run_script_from_command(
                "UPDATE_DELAYED_GCODE ID=AUTO_LOG_Z DURATION=%d" % duration)
    def do_resume(self):
        if self.gcode.is_update_locked():
            raise self.gcode.error("Software update in progress")
        if self.recovering or self.work_timer is not None:
            raise self.gcode.error("SD busy")
        if self.current_file is None:
            raise self.gcode.error("No SD file selected")
        if (self.file_position and self.checkpoint_mode == 'LOG_Z'
                and self.save_variables.was_interrupted):
            self._update_log_timer(CHECKPOINT_INTERVAL)
        if self.must_pause_work and self.checkpoint_mode == 'auto':
            # A pause invalidates any pending callbacks from the old worker.
            self.next_checkpoint = self.retry_checkpoint = 0.
        self.must_pause_work = False
        self.work_timer = self.reactor.register_timer(
            self.work_handler, self.reactor.NOW)
    def do_cancel(self):
        if self.current_file is not None:
            self.do_pause()
            if self.current_file is None:
                return
            self.current_file.close()
            self.current_file = None
            self.print_stats.note_cancel()
            self._finish_job()
        self.file_position = self.next_file_position = self.file_size = 0
    def _finish_job(self):
        self.checkpoint_mode = 'off'
        self.save_variables.finish_job()
        self._update_log_timer(0)
    def _select_checkpoint_mode(self):
        # LOG_Z may be registered on every machine but used by only some
        # slicers. Check actual commands, even if the first one is late.
        if 'LOG_Z' in self.gcode.gcode_handlers:
            f = self.current_file
            f.seek(0)
            prefix = b''
            while not self.must_pause_work:
                block = f.buffer.read(128 * 1024)
                eof = not block
                block = prefix + (block or b'\n')
                if b'LOG_Z' in block.upper() and LOG_Z_CMD.search(block):
                    self.checkpoint_mode = 'LOG_Z'
                    return
                if eof:
                    break
                # Carry a split command, never an unbounded thumbnail/comment.
                tail = block[block.rfind(b'\n') + 1:].lstrip(b' \t')
                prefix = tail if len(tail) <= 64 else b';'
                # Service printer events during the scan of large SD files.
                self.reactor.pause(self.reactor.NOW)
            if self.must_pause_work:
                return
        macro = self.printer.lookup_object('gcode_macro RESUME_INTERRUPTED', None)
        self.checkpoint_mode = 'off'
        if macro is not None and (macro.requires_zmax or macro.direct_z):
            self.checkpoint_mode = 'auto'
            # PrusaSlicer writes the total in the footer. The worker seeks
            # back to the SD byte offset before dispatching any commands.
            start = max(0, self.file_size - 65536)
            f = self.current_file
            f.seek(start)
            tail = f.buffer.read(65536).decode('ascii', 'replace')
            if start:
                tail = tail.partition('\n')[2]
            total = LAYER_TOTAL.search(tail)
            if total:
                self.print_stats.info_total_layer = int(total.group(1)) or None
    def has_auto_z_checkpoint(self):
        # The recovery macro owns the initial Z reference. A delayed boot
        # assignment is not a measurement and may race either recovery path.
        if not self.save_variables.was_interrupted:
            return False
        saved = self.save_variables.allVariables
        state = saved.get('resume_state')
        macro = self.printer.lookup_object('gcode_macro RESUME_INTERRUPTED', None)
        return (macro is not None and (macro.direct_z or macro.requires_zmax)
                and isinstance(state, dict) and state.get('version') == RECOVERY_VERSION
                and state.get('source') == 'auto' and state.get('machine_xyz') is not None
                and state.get('filename') == saved.get('filename')
                and state.get('byte') == saved.get('byte'))
    def can_checkpoint(self):
        return (self.checkpoint_mode != 'off' and self.is_active()
                and self.current_file is not None and not self.must_pause_work
                and not self.recovering and not self.printer.is_shutdown()
                and 0 < self.file_position < self.file_size)
    def _layer_comment(self, line):
        stats = self.print_stats
        if stats.info_total_layer is None:
            total = LAYER_TOTAL.match(line)
            if total:
                stats.info_total_layer = int(total.group(1)) or None
                return
        match = LAYER_COMMENT.match(line)
        if not match:
            return
        index, current, total = match.groups()
        if index is not None:
            # Cura numbers from zero, with negative indices for the raft.
            stats.stage_layer(max(0, int(index) + 1))
        elif current is not None:
            # Orca/Bambu report an already one-based layer and a total.
            if 1 <= int(current) <= int(total):
                if stats.info_total_layer is None:
                    stats.info_total_layer = int(total)
                stats.stage_layer(int(current))
        else:
            stats.stage_layer()

    def _auto_checkpoint(self, before):
        # Only a completed SD line with forward extrusion and XY travel
        # qualifies. G92, heating, homing, retractions and parking do not.
        move = self.print_stats.gcode_move
        pos = move.last_position
        if (pos[3] <= before[3] or (pos[0] == before[0] and pos[1] == before[1])
                or self.checkpoint_mode != 'auto'):
            return
        # Keep live stats and the stored offset on the same extrusion,
        # even when this move is too early (or too late) for a disk write.
        self.print_stats.commit_layer()
        if not self.can_checkpoint() or self.save_variables.pending is not None:
            return
        now = self.reactor.monotonic()
        layer = self.print_stats.info_current_layer
        # Ignore travel hops. Continuous sloped extrusion (vase mode)
        # keeps the timed cadence instead of syncing every segment.
        if now < self.retry_checkpoint or (
                now < self.next_checkpoint and layer == self.checkpoint_layer
                and (before[2] != pos[2] or self.checkpoint_z is None
                     or abs(pos[2] - self.checkpoint_z) < .00001)):
            return
        self.retry_checkpoint = now + 1.
        status = self.printer.lookup_object('toolhead').get_status(now)
        if not set('xyz').issubset(status['homed_axes']):
            return
        saved = {'was_interrupted': True, 'byte': self.file_position,
                 'filepath': self.current_file.name,
                 'filename': os.path.relpath(self.current_file.name,
                                             self.sdcard_dirname)}
        state = saved['resume_state'] = self.snapshot_recovery(saved, 'auto')
        toolhead = self.printer.lookup_object('toolhead')
        state['machine_xyz'] = list(toolhead.get_position()[:3])
        mesh = self.printer.lookup_object('bed_mesh', None)
        state['bed_mesh'] = mesh.recovery_profile() if mesh is not None else None
        macro = self.printer.lookup_object('gcode_macro RESUME_INTERRUPTED')
        try:
            values = self._recovery_variables(self.gcode, saved, status, macro)
        except self.gcode.error as err:
            logging.debug("Skipping SD checkpoint: %s", err)
            return
        heaters = self.printer.lookup_object('heaters').heaters
        for key in ('e1_temp', 'e2_temp'):
            name = RECOVERY_HEATERS[key]
            if name != state['extruder'] and state['print_mode'] == 'PRIMARY_MODE':
                continue
            target = values.get(key, 0.)
            if target <= 0. or target < heaters[name].min_extrude_temp:
                return
        saved['power_resume_z'] = move.get_status(now)['gcode_position'].z
        self.checkpoint_serial += 1
        serial = self.checkpoint_serial
        worker, stream = self.work_timer, self.current_file
        mtime = os.fstat(stream.fileno()).st_mtime_ns
        # Lookahead assigns the end time only when this move is flushed.
        # Never perform disk I/O in the trajectory planner or drain the queue.
        def scheduled(end_time):
            def commit(eventtime):
                if (self.work_timer is not worker or self.current_file is not stream
                        or self.checkpoint_mode != 'auto' or not self.can_checkpoint()
                        or serial <= self.committed_serial):
                    return self.reactor.NEVER
                try:
                    clock = toolhead.get_status(eventtime)['estimated_print_time']
                    if end_time > clock:
                        wake = eventtime + max(.001, end_time - clock)
                        self.reactor.register_callback(commit, wake)
                        return
                    if self.save_variables.pending is not None:
                        self.reactor.register_callback(commit, eventtime + .05)
                        return
                    if os.fstat(stream.fileno()).st_mtime_ns != mtime:
                        return self.reactor.NEVER
                    self.save_variables.save_checkpoint(saved)
                    self.committed_serial = serial
                except Exception:
                    logging.exception("Unable to commit automatic SD checkpoint")
                return self.reactor.NEVER
            self.reactor.register_callback(commit)
        toolhead.register_lookahead_callback(scheduled)
        self.checkpoint_z = pos[2]
        self.checkpoint_layer = layer
        self.retry_checkpoint = 0.
        self.next_checkpoint = now + CHECKPOINT_INTERVAL
    # G-Code commands
    def cmd_error(self, gcmd):
        raise gcmd.error("SD write not supported")
    def _reset_file(self):
        if self.current_file is not None:
            self.do_pause()
            if self.current_file is not None:
                self.current_file.close()
                self.current_file = None
                self._finish_job()
        self.file_position = self.next_file_position = self.file_size = 0
        self.print_stats.reset()
        self.printer.send_event("virtual_sdcard:reset_file")
    def _check_checkpoint(self, gcmd, f, saved):
        pos = saved.get('byte')
        size = os.fstat(f.fileno()).st_size
        if (type(pos) is not int or not 0 < pos < size
                or saved.get('resume_mtime_ns') != os.fstat(f.fileno()).st_mtime_ns
                or saved.get('resume_size') != size):
            raise gcmd.error("Invalid recovery offset or changed file")
        f.buffer.seek(pos - 1)
        if f.buffer.read(1) != b'\n':
            raise gcmd.error("Recovery offset is not a line boundary")
        f.seek(pos)
        if not f.readline():
            raise gcmd.error("Missing recovery G-code")
        f.seek(pos)
        return size
    def _print_mode(self, now):
        carriage = self.printer.lookup_object('dual_carriage', None)
        if carriage is not None:
            mode = carriage.get_status(now)['carriage_1']
            if mode in ('COPY', 'MIRROR'):
                return mode + '_MODE'
        return 'PRIMARY_MODE'
    def snapshot_recovery(self, saved, source='LOG_Z'):
        # Capture the entire state at one command boundary, independent of
        # later SAVE_VARIABLE calls by tool macros.
        now = self.reactor.monotonic()
        toolhead = self.printer.lookup_object('toolhead')
        state = {
            'version': RECOVERY_VERSION,
            'source': source,
            'explicit_layer': self.print_stats.explicit_layer,
            'current_layer': self.print_stats.info_current_layer,
            'total_layer': self.print_stats.info_total_layer,
            'filename': saved['filename'], 'byte': saved['byte'],
            'movement': self.print_stats.gcode_move.snapshot_recovery_state(),
            'extruder': toolhead.get_status(now)['extruder'],
            'print_mode': self._print_mode(now),
        }
        heaters = self.printer.lookup_object('heaters').heaters
        for key, name in RECOVERY_HEATERS.items():
            if name in heaters:
                state[key] = heaters[name].get_temp(now)[1]
                # LOG_Z without PRINT_START must not retain an older job's
                # temperatures in the legacy fields of PowerOffData.cfg.
                saved[key] = state[key]
        return state
    def _recovery_variables(self, gcmd, saved, status, macro):
        state = saved.get('resume_state')
        if (not isinstance(state, dict) or state.get('version') != RECOVERY_VERSION
                or state.get('filename') != saved['filename']
                or state.get('byte') != saved.get('byte')
                or not isinstance(state.get('movement'), dict)):
            raise gcmd.error("Incomplete or incompatible recovery checkpoint")
        movement = state['movement']
        self.print_stats.gcode_move.validate_recovery_state(movement, status)
        xyz = state.get('machine_xyz')
        if state.get('source') == 'auto' or xyz is not None:
            if (not isinstance(xyz, list) or len(xyz) != 3
                    or any(type(v) not in (float, int)
                           or not status['axis_minimum'][i] <= v <=
                           status['axis_maximum'][i] - (2. if i == 2 else 0.)
                           for i, v in enumerate(xyz))):
                raise gcmd.error("Invalid recovery machine coordinates")
        tool = state.get('extruder')
        mode = state.get('print_mode')
        if (tool not in ('extruder', 'extruder1')
                or mode not in ('PRIMARY_MODE', 'COPY_MODE', 'MIRROR_MODE')
                or (tool == 'extruder1' and not macro.dual_temperature)
                or (mode != 'PRIMARY_MODE' and (tool != 'extruder'
                    or self.printer.lookup_object('dual_carriage', None) is None))):
            raise gcmd.error("Invalid recovery tool or carriage mode")
        # Z MAX macros physically return to a height before homing X/Y.
        # Direct-Z macros instead declare the current position; those need
        # a real lift immediately after SET_KINEMATIC_POSITION.
        z = movement['last_position'][2]
        if xyz is not None:
            z = xyz[2]
        variables = {'current_extruder': 1 if tool == 'extruder' else 2,
                     'print_mode': mode,
                     'power_resume_z': z + 2. if macro.requires_zmax else z}
        heaters = self.printer.lookup_object('heaters').heaters
        for key, name in RECOVERY_HEATERS.items():
            if key == 'e2_temp' and not macro.dual_temperature:
                continue
            value = state.get(key)
            heater = heaters.get(name)
            if (heater is None or type(value) not in (int, float)
                    or (value != 0. and not heater.min_temp <= value <= heater.max_temp)):
                raise gcmd.error("Invalid recovery value: " + key)
            variables[key] = value
        return variables
    def preheat_recovery_nozzles(self, gcmd):
        # Heat only the nozzle(s) in contact with the part. Leave the original
        # M109 commands in the macro to wait for printing temperature later.
        state = self.save_variables.allVariables['resume_state']
        heaters = self.printer.lookup_object('heaters')
        required = []
        for key in ('e1_temp', 'e2_temp'):
            name = RECOVERY_HEATERS[key]
            if state['print_mode'] == 'PRIMARY_MODE' and name != state['extruder']:
                continue
            heater = heaters.heaters.get(name)
            if heater is None:
                raise gcmd.error("Invalid recovery nozzle temperature")
            minimum = heater.min_extrude_temp
            # Some K400 T1 profiles permit cold extrusion at 10 C. Apply
            # the normal Klipper default only for release after power loss.
            if 0. <= minimum <= 10.:
                minimum = 170.
            if not 0. < minimum <= heater.max_temp:
                raise gcmd.error("Invalid recovery nozzle temperature")
            target = state.get(key, 0.)
            if not minimum <= target <= heater.max_temp:
                raise gcmd.error("Recovery nozzle temperature below minimum")
            required.append((name, heater, target, minimum))
        self.recovery_stage = 'nozzle'
        for name, heater, target, minimum in required:
            heaters.set_temperature(heater, minimum)
            logging.info("Recovery %s: release at %.1f, print at %.1f",
                         name, minimum, target)
        for name, heater, target, minimum in required:
            self.gcode.run_script_from_command(
                "TEMPERATURE_WAIT SENSOR=%s MINIMUM=%s" % (name, minimum))
            if self.recovery_cancelled or self.printer.is_shutdown():
                raise gcmd.error("Power recovery interrupted")
        # Check all tools again after the last one is ready. An earlier tool
        # could have cooled or been switched off during a dual-nozzle wait.
        now = self.reactor.monotonic()
        for name, heater, target, minimum in required:
            current, requested = heater.get_temp(now)
            if not (current >= minimum and requested >= minimum):
                raise gcmd.error("Recovery nozzle temperature below minimum")
    def _prepare_resume_mesh(self, gcmd, state):
        xyz = state.get('machine_xyz')
        if xyz is None:
            return None
        mesh = self.printer.lookup_object('bed_mesh', None)
        target = state['movement']['last_position'][:3]
        recorded = state.get('bed_mesh')
        if recorded is not None:
            if mesh is None:
                raise gcmd.error("Recovery bed mesh profile missing")
            candidate = mesh.prepare_recovery(recorded)
            self._check_resume_transform(gcmd, state, candidate)
            return recorded
        if 'bed_mesh' in state:
            if mesh is not None and mesh.z_mesh is not None:
                raise gcmd.error("Recovery bed mesh profile changed")
        elif mesh is not None and mesh.z_mesh is not None:
            # Legacy auto checkpoint and a profile already loaded on boot.
            # Verify it before temporarily suspending it for raw travel.
            recorded = mesh.recovery_profile()
            candidate = mesh.prepare_recovery(recorded)
            self._check_resume_transform(gcmd, state, candidate)
            return recorded
        elif mesh is not None and abs(target[2] - xyz[2]) > .001:
            # Older MKS records have no profile ID. Only accept the sole
            # default profile explicitly loaded by the full homing macro.
            config = self.printer.lookup_object('configfile')
            raw = config.get_status(self.reactor.monotonic())['config']
            script = raw.get('homing_override', {}).get('gcode', '')
            if (set(mesh.pmgr.get_profiles()) == {'default'}
                    and re.search(r'(?im)^[ \t]*BED_MESH_PROFILE[ \t]+'
                                  r'LOAD="?default"?[ \t]*(?:[;#].*)?$', script)):
                profile = mesh.pmgr.get_profiles()['default']
                recorded = {'name': 'default', 'params': profile['mesh_params'],
                            'points': [list(row) for row in profile['points']],
                            'offsets': [0., 0.],
                            'fade': [mesh.fade_start, mesh.fade_end,
                                     mesh.base_fade_target]}
                candidate = mesh.prepare_recovery(recorded)
                self._check_resume_transform(gcmd, state, candidate)
                logging.info("Validated legacy recovery against default mesh")
                return recorded
        self._check_resume_transform(gcmd, state)
        return None

    def _check_resume_transform(self, gcmd, state, candidate=None):
        xyz = state.get('machine_xyz')
        if xyz is None:
            return
        target = state['movement']['last_position'][:3]
        mesh = self.printer.lookup_object('bed_mesh', None)
        transform = self.print_stats.gcode_move.move_transform
        if transform is not None and transform is not mesh:
            raise gcmd.error("Unsupported recovery mesh transform")
        if mesh is not None and transform is mesh:
            active = candidate if candidate is not None else mesh.z_mesh
            target[2] = mesh.recovery_z(active, target)
        if any(not abs(target[i] - xyz[i]) <= .001 for i in range(3)):
            logging.error("Recovery transform mismatch: expected=%s calculated=%s",
                          xyz, target)
            raise gcmd.error("Recovery transform changed: check bed mesh and offsets")

    def cmd_ALLOW_INTERRUPT(self, gcmd):
        # Legacy screens issue three independent RPCs without waiting for a
        # reply. Rejecting only the first would start the file at byte zero.
        self.legacy_recovery = True
        raise gcmd.error("Legacy power recovery disabled. Update KlipperScreen")
    def cmd_SDCARD_RECOVER_FILE(self, gcmd):
        if self.gcode.is_update_locked():
            raise gcmd.error("Software update in progress")
        self.legacy_recovery = False
        if (self.recovering or self.is_active() or self.current_file is not None
                or self.save_variables.pending is not None):
            raise gcmd.error("SD busy")
        pause = self.printer.lookup_object('pause_resume', None)
        if pause and (pause.is_paused or pause.pause_command_sent):
            raise gcmd.error("Resume or cancel the paused job first")
        store = self.save_variables
        saved = store.allVariables
        name = saved.get('filename')
        if (not store.was_interrupted or not isinstance(name, str)
                or not name or name.encode('utf8').hex() != gcmd.get('FILEHEX')
                or os.path.isabs(name) or '..' in name.split('/')
                or name.rsplit('.', 1)[-1] not in VALID_GCODE_EXTS):
            raise gcmd.error("Missing or mismatched recovery file")
        if store.recovery_z_uncertain():
            raise gcmd.error("Recovery Z reference uncertain: previous direct lift")
        macro = self.printer.lookup_object('gcode_macro RESUME_INTERRUPTED', None)
        if macro is None or 'RESUME_INTERRUPTED' not in self.gcode.gcode_handlers:
            raise gcmd.error("Missing RESUME_INTERRUPTED")
        toolhead = self.printer.lookup_object('toolhead')
        status = toolhead.get_status(self.reactor.monotonic())
        variables = self._recovery_variables(gcmd, saved, status, macro)
        state = saved['resume_state']
        probe = self.printer.lookup_object('probe', None)
        if macro.requires_zmax:
            if (not probe or not probe.zmax_pin
                    or 'ZMAX_PROBE_CALIBRATE' not in self.gcode.gcode_handlers):
                raise gcmd.error("Missing Z MAX probe")
            config = self.printer.lookup_object('configfile')
            raw = config.get_status(self.reactor.monotonic())['config']
            try:
                zmax = float(raw['probe']['z_max_position'])
            except (KeyError, TypeError, ValueError):
                raise gcmd.error("Missing Z MAX calibration")
            if not variables['power_resume_z'] <= zmax <= status['axis_maximum'][2]:
                raise gcmd.error("Z MAX calibration or recovery clearance out of range")
            if probe.query_zmax():
                raise gcmd.error("Z MAX already triggered: check QUERY_ZMAX_PROBE")
        elif not macro.direct_z:
            raise gcmd.error("Unsupported Z recovery macro")
        elif (state.get('machine_xyz') is not None and 'position' in status
              and ('z' in status['homed_axes'] or status['position'][2] != 0.)
              and not abs(status['position'][2] - variables['power_resume_z']) <= .001):
            # Motor disable can clear homed_axes after a real move. Only
            # an untouched, unhomed boot position can be assumed unknown.
            logging.warning("Recovery Z mismatch: homed=%s position=%s saved=%s",
                            status['homed_axes'], status['position'], state['machine_xyz'])
            raise gcmd.error("Recovery XYZ mismatch: Z already moved "
                             "(current=%.3f saved=%.3f)"
                             % (status['position'][2], variables['power_resume_z']))
        path = os.path.join(self.sdcard_dirname, name)
        self.recovery_cancelled = False
        self.recovery_stage = 'prepare'
        self.recovering = True
        f = None
        restoring = False
        suspended_mesh = None
        try:
            if not os.path.isfile(path):
                raise gcmd.error("Recovery file not found")
            f = io.open(path, 'r', encoding='utf8', newline='')
            size = self._check_checkpoint(gcmd, f, saved)
            profile = self._prepare_resume_mesh(gcmd, state)
            before = probe.zmax_count if macro.requires_zmax else None
            modified = os.fstat(f.fileno()).st_mtime_ns
            restoring = True
            # A profile already active at boot would also transform the
            # initial lift, probing and tool parking. Use machine Z throughout.
            mesh = self.printer.lookup_object('bed_mesh', None)
            if profile is not None and mesh.z_mesh is not None:
                suspended_mesh = mesh.z_mesh
                mesh.set_mesh(None)
            # Tool changes in the macro must not overwrite the checkpoint.
            with store.transaction(discard=True):
                store.pending.update(variables)
                self.gcode.run_script_from_command("G90\nRESUME_INTERRUPTED")
                toolhead.wait_moves()
            now = self.reactor.monotonic()
            status = toolhead.get_status(now)
            if self.recovery_cancelled:
                raise gcmd.error("Power recovery cancelled")
            if (self.printer.is_shutdown()
                    or (macro.requires_zmax and probe.zmax_count == before)
                    or not set('xyz').issubset(status['homed_axes'])):
                raise gcmd.error("Recovery incomplete: check Z MAX and homing")
            if (status['extruder'] != state['extruder']
                    or self._print_mode(now) != state['print_mode']):
                raise gcmd.error("Recovery tool or carriage mode mismatch")
            if profile is not None:
                candidate = mesh.prepare_recovery(profile)
                mesh.set_mesh(candidate)
                suspended_mesh = None
                mesh.pmgr.current_profile = profile['name']
                logging.info("Restored recovery mesh %s", profile['name'])
            self._check_resume_transform(gcmd, state)
            self.recovery_stage = 'position'
            xyz = state.get('machine_xyz')
            self.print_stats.gcode_move.restore_recovery_state(state['movement'], xyz)
            toolhead.wait_moves()
            if self.recovery_cancelled or self.printer.is_shutdown():
                raise gcmd.error("Power recovery interrupted")
            if xyz is not None:
                actual = toolhead.get_position()
                if any(not abs(actual[i] - xyz[i]) <= .001 for i in range(3)):
                    raise gcmd.error("Recovery XYZ mismatch: check bed mesh and offsets")
            if (not os.path.samestat(os.fstat(f.fileno()), os.stat(path))
                    or os.fstat(f.fileno()).st_mtime_ns != modified
                    or self._check_checkpoint(gcmd, f, saved) != size):
                raise gcmd.error("Recovery file changed")
            if store.recovery_z_uncertain():
                store.set_recovery_z_uncertain(False)
            logging.info('Recovery complete: %s at byte %d', name, saved['byte'])
            self.print_stats.set_current_file(name)
            current, total = state.get('current_layer'), state.get('total_layer')
            if type(total) is int and total > 0:
                self.print_stats.info_total_layer = total
            if (type(current) is int and current >= 0
                    and current <= (self.print_stats.info_total_layer or current)):
                self.print_stats.info_current_layer = current
            self.print_stats.explicit_layer = state.get('explicit_layer') is True
            self.checkpoint_layer = self.print_stats.info_current_layer
            self.checkpoint_z = state['movement']['last_position'][2]
            self.retry_checkpoint = 0.
            logging.info("Resume Z=%.4f layer=%s/%s source=%s",
                         self.checkpoint_z, self.checkpoint_layer,
                         self.print_stats.info_total_layer, state.get('source'))
            self.current_file = f
            self.file_size = size
            self.file_position = self.next_file_position = saved['byte']
            self.checkpoint_mode = ('auto' if state.get('source') == 'auto'
                                    else 'LOG_Z')
            self.next_checkpoint = self.reactor.monotonic() + CHECKPOINT_INTERVAL
            self.recovering = False
            self.do_resume()
            f = None
        except (OSError, UnicodeError) as e:
            raise gcmd.error("Recovery file error: %s" % (e,))
        finally:
            self.recovering = False
            if f is not None:
                if restoring:
                    self._stop_error_heaters()
                if self.current_file is f:
                    self.current_file = None
                    self.file_position = self.next_file_position = self.file_size = 0
                    self.print_stats.reset()
                f.close()
            if self.recovery_cancelled:
                self._finish_job()
            if suspended_mesh is not None:
                mesh.set_mesh(suspended_mesh)
    cmd_SDCARD_RESET_FILE_help = "Clears a loaded SD File. Stops the print "\
        "if necessary"
    def cmd_SDCARD_RESET_FILE(self, gcmd):
        if self.recovering or self.cmd_from_sd:
            raise gcmd.error("Cannot reset SD during recovery or from the SD file")
        self.legacy_recovery = False
        self._reset_file()
        self.save_variables.finish_job()
        pause = self.printer.lookup_object('pause_resume', None)
        if pause and pause.sd_paused:
            pause.cmd_CLEAR_PAUSE(gcmd)
    cmd_SDCARD_PRINT_FILE_help = "Loads a SD file and starts the print.  May "\
        "include files in subdirectories."
    def cmd_SDCARD_PRINT_FILE(self, gcmd):
        if self.legacy_recovery:
            self.legacy_recovery = False
            raise gcmd.error("Legacy power recovery disabled. Update KlipperScreen")
        if (self.recovering or self.work_timer is not None
                or self.print_stats.state == 'paused'):
            raise gcmd.error("SD busy")
        self._reset_file()
        filename = gcmd.get("FILENAME")
        if filename[0] == '/':
            filename = filename[1:]
        self._load_file(gcmd, filename, check_subdirs=True)
        self.do_resume()
    def cmd_M20(self, gcmd):
        # List SD card
        files = self.get_file_list()
        gcmd.respond_raw("Begin file list")
        for fname, fsize in files:
            gcmd.respond_raw("%s %d" % (fname, fsize))
        gcmd.respond_raw("End file list")
    def cmd_M21(self, gcmd):
        # Initialize SD card
        gcmd.respond_raw("SD card ok")
    def cmd_M23(self, gcmd):
        # Select SD file
        if (self.recovering or self.work_timer is not None
                or self.print_stats.state == 'paused'):
            raise gcmd.error("SD busy")
        self._reset_file()
        filename = gcmd.get_raw_command_parameters().strip()
        if filename.startswith('/'):
            filename = filename[1:]
        self._load_file(gcmd, filename)
    def _load_file(self, gcmd, filename, check_subdirs=False):
        files = self.get_file_list(check_subdirs)
        flist = [f[0] for f in files]
        files_by_lower = { fname.lower(): fname for fname, fsize in files }
        fname = filename
        try:
            if fname not in flist:
                fname = files_by_lower[fname.lower()]
            fname = os.path.join(self.sdcard_dirname, fname)
            f = io.open(fname, 'r', newline='')
            f.seek(0, os.SEEK_END)
            fsize = f.tell()
            f.seek(0)
        except:
            logging.exception("virtual_sdcard file open")
            raise gcmd.error("Unable to open file")
        gcmd.respond_raw("File opened:%s Size:%d" % (filename, fsize))
        gcmd.respond_raw("File selected")
        self.current_file = f
        self.file_position = 0
        self.file_size = fsize
        self.checkpoint_mode = None
        self.next_checkpoint = 0.
        self.checkpoint_z = None
        self.checkpoint_layer = None
        self.retry_checkpoint = 0.
        self.print_stats.set_current_file(filename)
        try:
            # Starting a new job with the same filename must invalidate the
            # previous offset even if PRINT_START has not run yet.
            with self.save_variables.transaction():
                if self.save_variables.was_interrupted:
                    self.save_variables.pending['was_interrupted'] = False
                if 'SAVE_LOCATION' in self.gcode.gcode_handlers:
                    self.gcode.run_script_from_command("SAVE_LOCATION")
        except self.gcode.error:
            self._reset_file()
            raise
    def cmd_M24(self, gcmd):
        # Start/resume SD print
        self.do_resume()
    def cmd_M25(self, gcmd):
        # Pause SD print
        self.do_pause()
    def cmd_M26(self, gcmd):
        # Set SD position
        if self.recovering or self.work_timer is not None:
            raise gcmd.error("SD busy")
        pos = gcmd.get_int('S', minval=0)
        self.file_position = pos
    def cmd_M27(self, gcmd):
        # Report SD print status
        if self.current_file is None:
            gcmd.respond_raw("Not SD printing.")
            return
        gcmd.respond_raw("SD printing byte %d/%d"
                         % (self.file_position, self.file_size))
    def get_file_position(self):
        return self.next_file_position
    def set_file_position(self, pos):
        self.next_file_position = pos
    def is_cmd_from_sd(self):
        return self.cmd_from_sd
    def _stop_error_heaters(self):
        # A fatal SD error closes the active file; unlike a pause, it is not
        # safe to leave heaters at the failed print's target temperatures.
        heaters = self.printer.lookup_object('heaters', None)
        if heaters is not None:
            try:
                heaters.turn_off_all_heaters()
            except Exception:
                logging.exception("Unable to turn off heaters after SD error")
                self.printer.invoke_shutdown("Unable to turn off heaters after SD error")
    # Background work timer
    def work_handler(self, eventtime):
        logging.info("Starting SD card print (position %d)", self.file_position)
        self.reactor.unregister_timer(self.work_timer)
        try:
            if self.checkpoint_mode is None:
                self._select_checkpoint_mode()
                logging.info("SD recovery checkpoints: %s", self.checkpoint_mode)
            self.current_file.seek(self.file_position)
        except:
            logging.exception("virtual_sdcard seek")
            self._stop_error_heaters()
            self.current_file.close()
            self.current_file = None
            self.print_stats.note_start()
            self.print_stats.note_error("SD seek failed")
            self.work_timer = None
            self._finish_job()
            return self.reactor.NEVER
        self.print_stats.note_start()
        gcode_mutex = self.gcode.get_mutex()
        partial_input = ""
        lines = []
        error_message = None
        while not self.must_pause_work:
            if not lines:
                # Read more data
                try:
                    data = self.current_file.read(8192)
                except:
                    logging.exception("virtual_sdcard read")
                    error_message = "SD read failed"
                    break
                if not data and partial_input:
                    # Execute a final PRINT_END even without a trailing LF.
                    lines = [partial_input]
                    partial_input = ""
                    continue
                if not data:
                    # End of file
                    self.current_file.close()
                    self.current_file = None
                    self._finish_job()
                    logging.info("Finished SD card print")
                    self.gcode.respond_raw("Done printing file")
                    break
                lines = data.split('\n')
                lines[0] = partial_input + lines[0]
                partial_input = lines.pop()
                lines.reverse()
                self.reactor.pause(self.reactor.NOW)
                continue
            # Pause if any other request is pending in the gcode class
            if gcode_mutex.test():
                self.reactor.pause(self.reactor.monotonic() + 0.100)
                continue
            # Dispatch command
            self.cmd_from_sd = True
            line = lines.pop()
            next_file_position = min(
                self.file_size, self.file_position + len(line.encode('utf8')) + 1)
            self.next_file_position = next_file_position
            before = None
            if self.checkpoint_mode == 'auto':
                if line.lstrip().startswith(';'):
                    self._layer_comment(line)
                elif PRINT_MOVE.match(line):
                    before = tuple(self.print_stats.gcode_move.last_position)
            try:
                self.gcode.run_script(line)
            except self.gcode.error as e:
                error_message = str(e)
                try:
                    self.gcode.run_script(self.on_error_gcode.render())
                except:
                    logging.exception("virtual_sdcard on_error")
                break
            except:
                logging.exception("virtual_sdcard dispatch")
                error_message = "SD command failed"
                break
            self.cmd_from_sd = False
            self.file_position = self.next_file_position
            # Do we need to skip around?
            if self.next_file_position != next_file_position:
                try:
                    self.current_file.seek(self.file_position)
                except Exception:
                    logging.exception("virtual_sdcard seek")
                    error_message = "SD seek failed"
                    break
                lines = []
                partial_input = ""
                before = None
            # No yield between successful dispatch, offset update and snapshot.
            # A checkpoint failure must not become a fatal SD print error.
            if before is not None:
                try:
                    self._auto_checkpoint(before)
                except Exception:
                    self.retry_checkpoint = self.reactor.monotonic() + CHECKPOINT_INTERVAL
                    logging.exception("Unable to save automatic SD checkpoint")
        logging.info("Exiting SD card print (position %d)", self.file_position)
        self.work_timer = None
        self.cmd_from_sd = False
        if error_message is not None:
            self._stop_error_heaters()
            if self.current_file is not None:
                self.current_file.close()
                self.current_file = None
            self.print_stats.note_error(error_message)
            self._finish_job()
        elif self.current_file is not None:
            self.print_stats.note_pause()
        else:
            self.print_stats.note_complete()
        return self.reactor.NEVER

def load_config(config):
    return VirtualSD(config)
