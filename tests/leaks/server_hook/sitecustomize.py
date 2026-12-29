"""
Loaded by Python itself into every process of the server the leak gate starts
(the folder is on its PYTHONPATH). It changes nothing the server does, it only
stops traces from vanishing before the gate looks:

- a file the server deletes stays reachable under `LEAK_GATE_KEEP`
- a file without a name is refused, so Python makes one with a name instead
- every file opened for writing is listed, wherever it is

`LEAK_GATE_HOLES` opens holes on purpose: `tests/leaks/holes.py`.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
import uuid
from types import FrameType
from typing import Any

_KEEP = os.environ["LEAK_GATE_KEEP"]
_WRITTEN = os.open(
    os.path.join(_KEEP, "written.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600,
)
_PYTHON = os.path.dirname(os.__file__)


def _opened_by() -> str:
    """The code that opened a file: the line, and the nearest three past
    Python's own. In a worker thread nothing says who asked for it."""
    opened_at = sys._getframe(2)
    lines = [f"{os.path.basename(opened_at.f_code.co_filename)}:{opened_at.f_lineno}"]
    frame: FrameType | None = opened_at
    while frame is not None and len(lines) < 4:
        name = frame.f_code.co_filename
        if "site-packages" in name or not name.startswith((_PYTHON, "<")):
            short = name.rpartition("/site-packages/")[2].rpartition("/src/")[2]
            lines.append(f"{short}:{frame.f_lineno}")
        frame = frame.f_back
    return " < ".join(dict.fromkeys(lines))


def _watch(event: str, args: tuple[Any, ...]) -> None:
    if event == "os.remove":
        path, folder = args
        # The name says which file it was, as the list of opened ones has it.
        name = os.path.basename(os.fsdecode(path))
        kept = os.path.join(_KEEP, f"{uuid.uuid4().hex}-{name}"[:250])
        try:
            os.link(path, kept, src_dir_fd=folder if folder != -1 else None,
                    follow_symlinks=False)
        except OSError:
            # Another file system, or already gone. A socket needs no copy.
            if folder == -1 and os.path.isfile(path):
                shutil.copyfile(path, kept)
    elif event == "open":
        path, _mode, flags = args
        if not isinstance(path, (str, bytes)) or not flags & (os.O_WRONLY | os.O_RDWR):
            return
        if flags & os.O_TMPFILE == os.O_TMPFILE:
            raise OSError(errno.EOPNOTSUPP, "a file without a name")
        entry = {"path": os.path.abspath(os.fsdecode(path)), "by": _opened_by()}
        os.write(_WRITTEN, json.dumps(entry).encode() + b"\n")


sys.addaudithook(_watch)

if os.environ.get("LEAK_GATE_HOLES"):
    sys.path.append(os.environ["LEAK_GATE_HOLES"])
    import holes  # type: ignore[import-not-found]

    holes.open_all()
