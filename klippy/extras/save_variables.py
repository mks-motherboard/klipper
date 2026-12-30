# Save arbitrary variables so that values can be kept across restarts.
#
# Copyright (C) 2020 Dushyant Ahuja <dusht.ahuja@gmail.com>
# Copyright (C) 2016-2020  Kevin O'Connor <kevin@koconnor.net>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import os, logging, ast, configparser, tempfile
from contextlib import contextmanager

class SaveVariables:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.filename = os.path.expanduser(config.get('filename'))
        self.allVariables = {}
        self.pending = None
        self.was_interrupted = False
        try:
            if not os.path.exists(self.filename):
                open(self.filename, "w").close()
            self.loadVariables()
        except self.printer.command_error as e:
            raise config.error(str(e))
        gcode = self.printer.lookup_object('gcode')
        gcode.register_command('SAVE_VARIABLE', self.cmd_SAVE_VARIABLE,
                               desc=self.cmd_SAVE_VARIABLE_help)
    def loadVariables(self):
        allvars = {}
        varfile = configparser.ConfigParser(interpolation=None)
        try:
            varfile.read(self.filename, encoding='utf-8')
            if varfile.has_section('Variables'):
                for name, val in varfile.items('Variables'):
                    allvars[name] = ast.literal_eval(val)
        except:
            msg = "Unable to parse existing variable file"
            logging.exception(msg)
            raise self.printer.command_error(msg)
        self.allVariables = allvars
        self.was_interrupted = (allvars.get('was_interrupted') is True
                                and 'byte' in allvars)
    @contextmanager
    def transaction(self, discard=False):
        # Nested SAVE_LOCATION belongs to the outer PRINT_START snapshot.
        if self.pending is not None:
            yield
            return
        self.pending = {}
        try:
            yield
            if self.pending and not discard:
                self._save(self.pending)
        finally:
            self.pending = None
    cmd_SAVE_VARIABLE_help = "Save arbitrary variables to disk"
    def cmd_SAVE_VARIABLE(self, gcmd):
        varname = gcmd.get('VARIABLE')
        value = gcmd.get('VALUE')
        try:
            value = ast.literal_eval(value)
        except (SyntaxError, ValueError):
            raise gcmd.error("Unable to parse '%s' as a literal" % (value,))
        if self.pending is not None:
            self.pending[varname] = value
            return
        self._save({varname: value})
    def finish_job(self):
        if self.allVariables.get('was_interrupted') is True:
            try:
                self._save({'was_interrupted': False})
            except self.printer.command_error:
                # A storage error must not interrupt heater/motor shutdown.
                logging.exception("Unable to clear recovery checkpoint")
                self.printer.lookup_object('gcode').respond_info(
                    "Cannot clear recovery data. Do not resume this job.")
    def recovery_z_uncertain(self):
        state = self.allVariables.get('resume_state')
        return (self.was_interrupted and isinstance(state, dict)
                and state.get('recovery_z_uncertain') is True)
    def set_recovery_z_uncertain(self, uncertain):
        # Persist independently of the discarded macro transaction. Losing
        # power or disabling the steppers also loses the in-memory Z reference.
        state = dict(self.allVariables['resume_state'])
        if uncertain:
            state['recovery_z_uncertain'] = True
        else:
            state.pop('recovery_z_uncertain', None)
        self._save({'resume_state': state})
    def save_checkpoint(self, saved):
        # Only the SD worker may supply an already validated motion snapshot.
        self._save(saved, snapshot=saved['resume_state'])
    def _save(self, changes, snapshot=None):
        newvars = dict(self.allVariables)
        sd = None
        # A new job must never inherit an offset from the previous job.
        if ('was_interrupted' in changes
                or changes.get('filename', newvars.get('filename'))
                != newvars.get('filename')):
            newvars.pop('byte', None)
            newvars.pop('resume_size', None)
            newvars.pop('resume_mtime_ns', None)
            newvars.pop('resume_state', None)
        newvars.update(changes)
        if 'byte' in changes:
            # Never attach an old motion snapshot to a new offset. Tool and
            # mode macros also update individual keys between checkpoints.
            newvars.pop('resume_state', None)
            sd = self.printer.lookup_object('virtual_sdcard', None)
            if sd and sd.current_file:
                newvars['resume_size'] = sd.file_size
                newvars['filename'] = os.path.relpath(
                    sd.current_file.name, sd.sdcard_dirname)
                try:
                    newvars['resume_mtime_ns'] = os.fstat(
                        sd.current_file.fileno()).st_mtime_ns
                except OSError:
                    raise self.printer.command_error("Cannot read SD file metadata")
                if (newvars.get('was_interrupted') is True
                        and ((snapshot is None and changes['byte'] == sd.file_position)
                             or (snapshot is not None and sd.checkpoint_mode == 'auto'
                                 and snapshot['byte'] == changes['byte']
                                 and snapshot['filename'] == newvars['filename']))
                        and 0 < changes['byte'] < sd.file_size
                        and sd.is_active() and not sd.must_pause_work):
                    if snapshot is None:
                        snapshot = sd.snapshot_recovery(newvars)
                    newvars['resume_state'] = snapshot
        varfile = configparser.ConfigParser(interpolation=None)
        target = os.path.realpath(self.filename)
        directory = os.path.dirname(target)
        tmp = None
        try:
            varfile.add_section('Variables')
            for name, val in sorted(newvars.items()):
                varfile.set('Variables', name, repr(val))
            with tempfile.NamedTemporaryFile(mode='w', dir=directory, encoding='utf-8',
                                             delete=False) as f:
                tmp = f.name
                varfile.write(f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
            tmp = None
            if os.name == 'posix':
                fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except (OSError, ValueError, configparser.Error):
            logging.exception("Unable to save variable")
            raise self.printer.command_error("Unable to save variable")
        finally:
            if tmp is not None and os.path.exists(tmp):
                os.unlink(tmp)
        self.loadVariables()
        if sd is not None and 'resume_state' in self.allVariables:
            # An indirect LOG_Z (timer or wrapper) takes over only after
            # its first successful commit. A failed write leaves auto enabled.
            sd.checkpoint_mode = snapshot['source']
        if changes.get('was_interrupted') is False:
            sd = self.printer.lookup_object('virtual_sdcard', None)
            if sd is not None and sd.is_active():
                sd.checkpoint_mode = 'off'
    def get_status(self, eventtime):
        if self.pending:
            return {'variables': dict(self.allVariables, **self.pending)}
        return {'variables': self.allVariables}

def load_config(config):
    return SaveVariables(config)
