"""Host deadlines include sleep and are comparable only within one boot."""
from __future__ import annotations

import ctypes
from functools import lru_cache
import os
from pathlib import Path
import sys
import time
from uuid import UUID


def boottime() -> float:
    # Darwin CLOCK_MONOTONIC includes sleep, unlike CLOCK_UPTIME_RAW.
    clock = time.CLOCK_MONOTONIC if sys.platform == "darwin" else time.CLOCK_BOOTTIME
    return time.clock_gettime(clock)


@lru_cache(maxsize=1)
def _darwin_boot_id() -> str:
    # Never invent an ID on permission failure: recovery spans processes.
    query = ctypes.CDLL(None, use_errno=True).sysctlbyname
    query.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                      ctypes.c_void_p, ctypes.c_size_t]
    query.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(64)
    length = ctypes.c_size_t(len(buf))
    if query(b"kern.bootsessionuuid", buf, ctypes.byref(length), None, 0):
        error = ctypes.get_errno()
        raise OSError(error, f"kern.bootsessionuuid: {os.strerror(error)}")
    return str(UUID(buf.value.decode("ascii")))


def boot_id() -> str:
    if sys.platform == "darwin":
        return _darwin_boot_id()
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
