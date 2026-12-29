"""Memory no dump, swap or other process reaches, and the process settings around it."""

from __future__ import annotations

import ctypes
import mmap
import os
import resource
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager

SLOT = 32
_MEMFD_SECRET = 447
_MADV_DONTDUMP = 16
_PR_SET_DUMPABLE = 4

_libc = ctypes.CDLL(None, use_errno=True)
_libc.mmap.restype = ctypes.c_void_p
_libc.mmap.argtypes = [
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_long,
]


def harden() -> None:
    """Close the ordinary ways into this process's memory, or refuse to run.

    No core dump, not even by raising the soft limit again; no reading by another process of the
    same user; no code injected through the interpreter's remote debugging.
    """
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if _libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE)")
    if sys.is_remote_debug_enabled():
        raise RuntimeError("remote debugging is enabled: start with PYTHON_DISABLE_REMOTE_DEBUG=1")


def wipe(data: bytes) -> None:
    """Overwrite a bytes object a library handed back. The caller must hold its only reference."""
    ctypes.memset(id(data) + bytes.__basicsize__ - 1, 0, len(data))


class Secret:
    """A run of slots in the arena. `view` goes to library calls; it never becomes bytes."""

    def __init__(self, arena: Arena, first: int, size: int) -> None:
        """Called by Arena.take."""
        self._arena, self._first, self.size = arena, first, size
        self._address = arena.address + first * SLOT
        self.view = memoryview((ctypes.c_ubyte * size).from_address(self._address)).cast("B")

    def fill_from(self, data: bytes) -> None:
        """Move a library's result here and overwrite the original."""
        if len(data) != self.size:
            wipe(data)
            raise ValueError("unexpected length")
        ctypes.memmove(self._address, data, self.size)
        wipe(data)

    def fill_random(self) -> None:
        """Random bytes straight from the kernel, without a bytes object in between."""
        fd = os.open("/dev/urandom", os.O_RDONLY)
        try:
            if os.readv(fd, [self.view]) != self.size:
                raise OSError("short read from /dev/urandom")
        finally:
            os.close(fd)

    @contextmanager
    def dropping(self) -> Iterator[Secret]:
        """Use it once, then zero it."""
        try:
            yield self
        finally:
            self.drop()

    def drop(self) -> None:
        """Zero the slots and give them back. Dropping twice is harmless."""
        if self.size:
            ctypes.memset(self._address, 0, self.size)
            self._arena.release(self._first, self.size)
            self.view, self.size = memoryview(b""), 0


def _map(length: int) -> tuple[int, str]:
    """Map and touch a region for secrets: its address and its kind."""
    fd = _libc.syscall(_MEMFD_SECRET, 0)
    if fd >= 0:
        os.ftruncate(fd, length)
        flags = mmap.MAP_SHARED
    else:
        flags = mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS
    address = _libc.mmap(None, length, mmap.PROT_READ | mmap.PROT_WRITE, flags, fd, 0)
    if address in (None, ctypes.c_void_p(-1).value):
        raise OSError(ctypes.get_errno(), "mmap of the secret region")
    if fd >= 0:
        os.close(fd)
    else:
        region = ctypes.c_void_p(address)
        if _libc.mlock(region, length) or _libc.madvise(region, length, _MADV_DONTDUMP):
            raise OSError(ctypes.get_errno(), "mlock or madvise of the secret region")
    ctypes.memset(address, 0, length)
    return address, "memfd_secret" if fd >= 0 else "locked pages"


_PROBE = "import sys; from mail_verdict_keeper.memory import _map; _map(int(sys.argv[1]))"


class Arena:
    """One fixed region for every secret of the process; it raises when it is full."""

    def __init__(self, slots: int) -> None:
        """Prefer memfd_secret; where the kernel refuses it, locked pages left out of dumps.

        A memfd_secret page that cannot be locked kills the process with SIGBUS at its first use,
        with nothing to catch, and the kernel counts such pages for all processes of a user
        together. So a child process maps and touches a region of the same size first: a limit
        that is too small stops the start with a message. Then every page is touched here, and
        nothing can take them away later.
        """
        self._length = length = -(-slots * SLOT // mmap.PAGESIZE) * mmap.PAGESIZE
        limit = resource.getrlimit(resource.RLIMIT_MEMLOCK)[0]
        probe = subprocess.run([sys.executable, "-c", _PROBE, str(length)], check=False)
        if (limit != resource.RLIM_INFINITY and limit < length) or probe.returncode:
            raise MemoryError(
                f"the secret region needs {length} bytes of locked memory; the limit is {limit} "
                "bytes for all processes of this user together"
            )
        self.address, self.kind = _map(length)
        self._used = bytearray(slots)

    def __del__(self) -> None:
        """Give the region back; every secret in it holds the arena, so none is left."""
        if hasattr(self, "address"):
            _libc.munmap(ctypes.c_void_p(self.address), self._length)

    def take(self, size: int) -> Secret:
        """Room for a secret that stays until it is dropped."""
        count = -(-size // SLOT)
        first = self._used.find(bytes(count))
        if size < 1 or first < 0:
            raise MemoryError("no room in the secret region")
        self._used[first : first + count] = b"\1" * count
        return Secret(self, first, size)

    def release(self, first: int, size: int) -> None:
        """Called by Secret.drop."""
        count = -(-size // SLOT)
        self._used[first : first + count] = bytes(count)

    @contextmanager
    def scratch(self, size: int) -> Iterator[Secret]:
        """Room for one operation, zeroed whatever happens in it."""
        with self.take(size).dropping() as secret:
            yield secret

    @property
    def slots_used(self) -> int:
        """How many slots hold something."""
        return sum(self._used)
