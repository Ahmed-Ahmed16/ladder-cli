"""Windows pilot. The CLI and its children own one slot until CLI exit."""
import ctypes as c
from ctypes import wintypes as w
import math
import os
import sys
import threading
import time


class Limits(c.Structure):
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, including unused accounting fields.
    _fields_ = [
        ("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
        ("minimum", c.c_size_t), ("maximum", c.c_size_t), ("active", w.DWORD),
        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
        ("io_counters", c.c_uint64 * 6), ("memory_limits_and_peaks", c.c_size_t * 4),
    ]


def job_timeout():
    seconds = float(os.environ.get("LADDER_JOB_TIMEOUT", "600"))
    # A larger value would make the timer thread fail and remove the limit.
    if not 0 < seconds <= threading.TIMEOUT_MAX:
        raise ValueError(f"LADDER_JOB_TIMEOUT must be > 0 and at most {threading.TIMEOUT_MAX:.0f} seconds")
    return seconds


def acquire():
    """Return False on queue expiry. Fail closed if Windows cannot own the tree."""
    seconds = float(os.environ.get("LADDER_WAIT", "60"))
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("LADDER_WAIT must be finite and nonnegative")
    if os.name != "nt":
        raise OSError("LADDER_HEAVY currently requires Windows")

    kernel = c.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateJobObjectW
    create.argtypes, create.restype = [w.LPVOID, w.LPCWSTR], w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.GetCurrentProcess.restype = w.HANDLE

    name = "Local\\ladder-heavy"  # Windows scopes Local names to the session.
    start = time.monotonic()
    waiting = False
    while True:
        c.set_last_error(0)
        job = create(None, name)
        if not job:
            raise c.WinError(c.get_last_error())
        if c.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            break
        kernel.CloseHandle(job)
        remaining = seconds - (time.monotonic() - start)
        if remaining <= 0:
            return False
        if not waiting:
            print(f"ladder: waiting for heavy slot (up to {seconds:g}s)", file=sys.stderr, flush=True)
            waiting = True
        time.sleep(min(.1, remaining))

    limits = Limits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)) and
            kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        error = c.get_last_error()
        kernel.CloseHandle(job)
        raise c.WinError(error)
    # Keep the non-inheritable handle until OS process teardown. Closing it
    # here would terminate this CLI too. Children inherit membership only.
    if waiting:
        print(f"ladder: acquired after {time.monotonic() - start:.3f}s", file=sys.stderr, flush=True)
    return True


def stop_owned_job(seconds, out, kind="timeout"):
    """A descendant can keep stdout open after its launcher exits."""
    path = getattr(out, "path", None)
    message = f"ladder: FAIL {kind} after {seconds:g}s (exit 124)"
    if path:
        message += f"; full log: {path}"

    def report():
        try:
            if path:
                with path.open("a", encoding="utf-8") as log:
                    print(message, file=log)
        finally:
            print(message, file=sys.stderr, flush=True)

    try:
        # A full stderr pipe can block the report. It must not block the stop.
        reporter = threading.Thread(target=report, daemon=True)
        reporter.start()
        reporter.join(1)
    finally:
        # The timer cannot unblock a pending pipe read. End this dedicated
        # CLI process so Windows closes its job handle and reaps the tree.
        os._exit(124)
