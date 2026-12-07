"""Probe namespace calls from the container's outer process, outside bubblewrap (issue #42).

Run with the image's Python: `python -I - MODE < seccomp_probe.py`. MODE `narrow` expects the
`seccomp-bwrap.json` profile to deny every call bubblewrap does not make. MODE `kernel` runs
with `seccomp=unconfined` and the same AppArmor profile and expects the kernel's own answers,
which shows that the denials in `narrow` come from seccomp. Each call runs in a forked child,
so no namespace change reaches the probe. Exits 1 on any mismatch.
"""

import ctypes
import errno
import os
import sys

CLONE_NEWNS = 0x00020000
CLONE_NEWUSER = 0x10000000
SIGCHLD = 17
SYSCALLS = {
    "x86_64": {"clone": 56, "unshare": 272, "setns": 308, "clone3": 435},
    "aarch64": {"clone": 220, "unshare": 97, "setns": 268, "clone3": 435},
}

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
numbers = SYSCALLS[os.uname().machine]


def syscall(name: str, *args: int) -> int:
    """Return 0 on success or the call's errno."""
    result = libc.syscall(ctypes.c_long(numbers[name]), *(ctypes.c_long(a) for a in args))
    return ctypes.get_errno() if result == -1 else 0


def clone(flags: int) -> int:
    zero = ctypes.c_long(0)
    pid = libc.syscall(ctypes.c_long(numbers["clone"]), ctypes.c_long(flags), *[zero] * 4)
    if pid == 0:
        os._exit(0)
    if pid == -1:
        return ctypes.get_errno()
    os.waitpid(pid, 0)
    return 0


CRASHED = 255  # no errno; an exception must never pass as EPERM (exit status 1)


def in_child(call) -> int:
    pid = os.fork()
    if pid == 0:
        try:
            code = call()
        except BaseException:
            code = CRASHED
        os._exit(code)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


NEWUSER_NEWNS = CLONE_NEWUSER | CLONE_NEWNS
# name, call, errno under the narrowed profile, errno from the kernel alone
CASES = [
    ("unshare(CLONE_NEWUSER)", lambda: syscall("unshare", CLONE_NEWUSER), 0, 0),
    ("unshare(NEWUSER|NEWNS)", lambda: syscall("unshare", NEWUSER_NEWNS), errno.EPERM, 0),
    ("clone(NEWUSER)", lambda: clone(CLONE_NEWUSER | SIGCHLD), errno.EPERM, 0),
    ("setns(-1, 0)", lambda: syscall("setns", -1, 0), errno.EPERM, errno.EBADF),
    ("clone3(NULL, 0)", lambda: syscall("clone3", 0, 0), errno.ENOSYS, errno.EINVAL),
]


def label(code: int) -> str:
    return errno.errorcode.get(code, str(code)) if code else "OK"


def main(mode: str) -> int:
    if mode not in ("narrow", "kernel"):
        raise SystemExit("usage: seccomp_probe.py narrow|kernel")
    failed = False
    for name, call, narrow, kernel in CASES:
        expected = narrow if mode == "narrow" else kernel
        got = in_child(call)
        ok = got == expected
        failed |= not ok
        verdict = "PASS" if ok else "FAIL"
        print(f"{verdict} {mode} {name}: {label(got)} (expected {label(expected)})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
