"""
How a vector is stored: one signed byte per dimension, scaled to its largest
one. Only directions are compared, so the scale does not matter, and a quarter
of the size loses less than the ranking can show.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
from numpy.typing import NDArray

# Sign bits are compared eight bytes at a time.
_WORD_BITS = 64


def pack(vector: Sequence[float]) -> bytes:
    """A provider's vector as it is stored."""
    values = np.asarray(vector, np.float32)
    largest = float(np.abs(values).max(initial=0.0))
    if largest > 0:
        values = values * (127.0 / largest)
    return np.round(values).astype(np.int8).tobytes()


def unpack(stored: bytes) -> NDArray[np.float32]:
    """A stored vector to compute with."""
    return np.frombuffer(stored, np.int8).astype(np.float32)


def signs_of(stored: bytes) -> bytes:
    """One bit per dimension: whether it is positive."""
    values = np.frombuffer(stored, np.int8) > 0
    short = -len(values) % _WORD_BITS
    return np.packbits(np.pad(values, (0, short))).tobytes()
