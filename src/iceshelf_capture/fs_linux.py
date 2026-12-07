"""renameat2(RENAME_NOREPLACE) over ctypes: an atomic rename that never replaces a target."""

import ctypes
import errno
import functools
import os

RENAME_NOREPLACE = 1
_UNSUPPORTED = {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}


class RenameNoReplaceUnavailable(Exception):
    """The libc symbol or the filesystem does not support RENAME_NOREPLACE."""


@functools.cache
def _renameat2():
    try:
        function = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError):
        return None
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    return function


def rename_noreplace(src: str, dst: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
    """Rename relative to directory fds. Raises FileExistsError (or another OSError) normally,
    RenameNoReplaceUnavailable when callers must use their fallback."""
    function = _renameat2()
    if function is None:
        raise RenameNoReplaceUnavailable
    if function(src_dir_fd, os.fsencode(src), dst_dir_fd, os.fsencode(dst), RENAME_NOREPLACE) == 0:
        return
    code = ctypes.get_errno()
    if code in _UNSUPPORTED:
        raise RenameNoReplaceUnavailable
    raise OSError(code, os.strerror(code))
