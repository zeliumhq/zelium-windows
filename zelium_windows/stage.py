# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Building in a CI stage: stop siso at the stage's deadline so that the next stage resumes.

helium-windows' gn.autoninja(timeout=...) stops the build with three Ctrl+Break events a second
apart (scripts/toolchain.py). siso takes the first as an interrupt: it cancels its steps and, on
its way out, saves .siso_fs_state, its record of what is built. It takes the second as an order
to exit at once (signals.HandleInterrupt), and a Chromium build is still winding down a second
after the first, so .siso_fs_state is never written. The next stage then resumes only from what
it replays of .siso_fs_state.journal, which siso appends to as it goes. Nothing waits for siso
either: Ctrl+Break ends depot_tools' autoninja.py at once, cmd.exe exits after it,
and build.py returns while siso may still be writing the tree that the stage then packs.

Here the build gets one Ctrl+Break and build.py waits for siso.exe itself to save its state and
exit. Every process of the build runs in a job object: that finds siso once its parent is gone,
and ends whatever is left after it before the tree is packed.
"""

import ctypes
import ntpath
import os
import subprocess
import sys
import time
from ctypes import wintypes

from scripts import OUT_DIR, SOURCE_TREE, toolchain  # helium-windows
from _common import ENCODING  # helium-chromium/utils

# siso saves its state in seconds to a minute; this only bounds a siso that hangs. It comes out
# of the 45 minutes that the stage keeps for packing and uploading the tree.
STOP_SECONDS = 5 * 60

# What siso keeps in OUT_DIR to build incrementally. A clean exit saves .siso_fs_state and
# deletes the journal; one that was cut short leaves the journal for the next start to replay.
_STATE_FILES = ('.siso_fs_state', '.siso_fs_state.journal', '.siso_deps')

_CTRL_BREAK_EVENT = 1
_JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_MORE_DATA = 234


class _BasicLimitInformation(ctypes.Structure):  # pylint: disable=too-few-public-methods
    _fields_ = [('PerProcessUserTimeLimit', ctypes.c_longlong),
                ('PerJobUserTimeLimit', ctypes.c_longlong), ('LimitFlags', wintypes.DWORD),
                ('MinimumWorkingSetSize', ctypes.c_size_t),
                ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD),
                ('SchedulingClass', wintypes.DWORD)]


class _IoCounters(ctypes.Structure):  # pylint: disable=too-few-public-methods
    _fields_ = [(name, ctypes.c_ulonglong)
                for name in ('ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
                             'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]


class _ExtendedLimitInformation(ctypes.Structure):  # pylint: disable=too-few-public-methods
    _fields_ = [('BasicLimitInformation', _BasicLimitInformation), ('IoInfo', _IoCounters),
                ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
                ('PeakProcessMemoryUsed', ctypes.c_size_t),
                ('PeakJobMemoryUsed', ctypes.c_size_t)]


class _ProcessIdList(ctypes.Structure):  # pylint: disable=too-few-public-methods
    # Far more than a build runs at once; a longer list counts as siso still running.
    _fields_ = [('NumberOfAssignedProcesses', wintypes.DWORD),
                ('NumberOfProcessIdsInList', wintypes.DWORD),
                ('ProcessIdList', ctypes.c_size_t * 4096)]


def _kernel32():
    # Its own WinDLL, so these prototypes do not change helium-windows' ctypes.windll.kernel32.
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    handle, dword = wintypes.HANDLE, wintypes.DWORD
    prototypes = {
        'CreateJobObjectW': (handle, ctypes.c_void_p, wintypes.LPCWSTR),
        'SetInformationJobObject': (wintypes.BOOL, handle, ctypes.c_int, ctypes.c_void_p, dword),
        'QueryInformationJobObject':
        (wintypes.BOOL, handle, ctypes.c_int, ctypes.c_void_p, dword, ctypes.c_void_p),
        'AssignProcessToJobObject': (wintypes.BOOL, handle, handle),
        'TerminateJobObject': (wintypes.BOOL, handle, wintypes.UINT),
        'OpenProcess': (handle, dword, wintypes.BOOL, dword),
        'QueryFullProcessImageNameW':
        (wintypes.BOOL, handle, dword, wintypes.LPWSTR, ctypes.POINTER(dword)),
        'GenerateConsoleCtrlEvent': (wintypes.BOOL, dword, dword),
        'CloseHandle': (wintypes.BOOL, handle),
    }
    for name, (restype, *argtypes) in prototypes.items():
        function = getattr(kernel32, name)
        function.restype = restype
        function.argtypes = argtypes
    return kernel32


def _check(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


class _Job:
    """A job object for the processes of the build"""

    def __init__(self):
        self._kernel32 = _kernel32()
        self._handle = _check(self._kernel32.CreateJobObjectW(None, None))
        # When build.py exits, however it does, nothing of the build outlives it.
        info = _ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _check(
            self._kernel32.SetInformationJobObject(self._handle,
                                                   _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                   ctypes.byref(info), ctypes.sizeof(info)))

    def add(self, pid):
        """Puts a process, and so each process it starts from then on, in the job"""
        process = _check(
            self._kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid))
        try:
            _check(self._kernel32.AssignProcessToJobObject(self._handle, process))
        finally:
            self._kernel32.CloseHandle(process)

    def runs(self, image):
        """Whether a process of the job runs the executable named image"""
        ids = _ProcessIdList()
        if not self._kernel32.QueryInformationJobObject(
                self._handle, _JOB_OBJECT_BASIC_PROCESS_ID_LIST, ctypes.byref(ids),
                ctypes.sizeof(ids), None):
            if ctypes.get_last_error() == _ERROR_MORE_DATA:
                return True
            raise ctypes.WinError(ctypes.get_last_error())
        for pid in ids.ProcessIdList[:ids.NumberOfProcessIdsInList]:
            process = self._kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not process:
                continue  # it has exited
            try:
                size = wintypes.DWORD(32768)
                path = ctypes.create_unicode_buffer(size.value)
                if (self._kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size))
                        and ntpath.basename(path.value).lower() == image):
                    return True
            finally:
                self._kernel32.CloseHandle(process)
        return False

    def interrupt(self, group):
        """Sends Ctrl+Break to a process group that runs in the job; whether that worked"""
        return bool(self._kernel32.GenerateConsoleCtrlEvent(_CTRL_BREAK_EVENT, group))

    def terminate(self):
        """Ends every process left in the job"""
        self._kernel32.TerminateJobObject(self._handle, 1)

    def close(self):
        """Closes the job, which ends whatever is still in it"""
        self._kernel32.CloseHandle(self._handle)


def describe_state():
    """The siso state files in OUT_DIR and their sizes, for the log"""
    found = [
        f'{name} {(OUT_DIR / name).stat().st_size / 2**20:.1f} MiB' for name in _STATE_FILES
        if (OUT_DIR / name).is_file()
    ]
    return ', '.join(found) or 'none'


def _wait_for_siso(job):
    """Whether siso exits within STOP_SECONDS"""
    deadline = time.monotonic() + STOP_SECONDS
    while job.runs('siso.exe'):
        if time.monotonic() > deadline:
            return False
        time.sleep(1)
    return True


def _stop(job, group):
    """Interrupts the build once, waits for siso to save its state and exit, then ends the rest"""
    print('Interrupting the build; siso saves its state before it exits', flush=True)
    started = time.monotonic()
    if not job.interrupt(group):
        print(f'::warning::Ctrl+Break failed ({ctypes.WinError(ctypes.get_last_error())}); '
              'ending the build', flush=True)
    elif _wait_for_siso(job):
        print(f'siso exited {time.monotonic() - started:.0f} seconds after the interrupt',
              flush=True)
    else:
        print(f'::warning::siso is still running {STOP_SECONDS} seconds after the interrupt; '
              'ending it', flush=True)
    # A process that outlived the interrupt must not write to the tree while it is packed.
    job.terminate()
    if (OUT_DIR / '.siso_fs_state.journal').is_file():
        print('::warning::siso did not save .siso_fs_state; the next stage replays its journal, '
              'and rebuilds what that misses', flush=True)
    print(f'siso state: {describe_state()}', flush=True)


def autoninja(targets, jobs, timeout, siso_args=()):
    """helium-windows' gn.autoninja(targets, jobs, timeout), but stopping siso cleanly

    At the timeout the build is stopped, and the script exits with 42 like helium-windows' does;
    without one (None) it builds to the end. autoninja passes siso_args on to siso ninja.
    """
    os.environ.setdefault('SISO_PATH', str(SOURCE_TREE / 'third_party/siso/cipd/siso.exe'))
    command = [sys.executable, 'third_party\\depot_tools\\autoninja.py']
    if jobs is not None:
        command += ['-j', jobs]
    command += ['-C', 'out\\Default', *siso_args, *targets]
    # As helium-windows' toolchain.run_build_process runs it, in a process group of its own,
    # which the timeout interrupts without interrupting build.py.
    vcvars = toolchain._get_vcvars_path()  # pylint: disable=protected-access
    cmd_input = [
        f'call "{vcvars}" >nul',
        'set DEPOT_TOOLS_WIN_TOOLCHAIN=0',
        ' '.join(f'"{arg}"' for arg in command),
        'exit\n',
    ]

    job = _Job()
    try:
        with subprocess.Popen(('cmd.exe', '/k'), cwd=SOURCE_TREE, encoding=ENCODING,
                              stdin=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) as proc:
            # cmd.exe starts nothing before it reads its input, so all of the build is in the job.
            job.add(proc.pid)
            proc.stdin.write('\n'.join(cmd_input))
            proc.stdin.close()
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                _stop(job, proc.pid)
                sys.exit(42)
    finally:
        job.close()

    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, command)
