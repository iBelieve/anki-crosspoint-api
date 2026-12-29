"""Sets the wall clock of this process, through native/clockshim.c."""

import ctypes
import time
from collections.abc import Iterator
from contextlib import contextmanager


class Clock:
    def __init__(self) -> None:
        try:
            self._set_offset = ctypes.CDLL(None).clockshim_set_offset
        except AttributeError:
            raise RuntimeError("clockshim is not preloaded; see README.md") from None
        self._set_offset.argtypes = [ctypes.c_int64]
        self._set_offset.restype = None

    @contextmanager
    def at(self, moment: float) -> Iterator[None]:
        """Makes the clock say `moment` (Unix seconds) and run on from there."""
        self._set_offset(0)
        self._set_offset(round((moment - time.time()) * 1e9))
        try:
            yield
        finally:
            self._set_offset(0)
