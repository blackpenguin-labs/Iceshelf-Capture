"""Irreversible worker syscall filter via libseccomp (ADR 0002)."""

import ctypes
import errno
import platform

from .errors import IsolationError

_ALLOW = 0x7FFF0000
_DENIED = (
    "socket socketpair connect bind listen accept accept4 fork vfork clone clone3 "
    "execve execveat ptrace process_vm_readv process_vm_writev unshare setns mount "
    "umount2 pivot_root chroot init_module finit_module delete_module kexec_load "
    "kexec_file_load bpf keyctl add_key request_key perf_event_open userfaultfd "
    "io_uring_setup io_uring_enter io_uring_register open_tree open_tree_attr move_mount fsopen "
    "fsconfig fsmount fspick mount_setattr open_by_handle_at name_to_handle_at "
    "pidfd_getfd pidfd_open pidfd_send_signal process_madvise personality"
).split()
# A libseccomp released before a syscall cannot resolve its name, although the running kernel
# may already offer it. The rule then uses the number, which both supported architectures
# (x86_64 and aarch64) share. A name that is missing here and unresolvable still fails closed.
_NUMBERS = {"open_tree_attr": 467}


def _library() -> ctypes.CDLL:
    """Load and type the small libseccomp ABI shared by probe and installation."""
    # The stable Linux ABI soname avoids find_library's compiler/tempfile
    # fallback when the minimal sandbox has no /etc/ld.so.cache or /tmp.
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.restype = None
    lib.seccomp_attr_set.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32]
    lib.seccomp_attr_set.restype = ctypes.c_int
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_syscall_resolve_name.restype = ctypes.c_int
    # rule_add is variadic; no comparison arguments are supplied (arg_cnt=0).
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_rule_add.restype = ctypes.c_int
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_load.restype = ctypes.c_int
    return lib


def install_filter() -> None:
    """Load the worker filter before importing native libraries; irreversible.

    Keep libseccomp's default no_new_privs setting. Only x86_64 and aarch64 are
    supported. All availability/setup failures have one sanitized error code.
    """
    try:
        if platform.machine() not in {"x86_64", "aarch64"}:
            raise IsolationError("ISOLATION_UNAVAILABLE")
        lib = _library()
        ctx = lib.seccomp_init(_ALLOW)
        if not ctx:
            raise IsolationError("ISOLATION_UNAVAILABLE")
        try:
            # SCMP_FLTATR_ACT_BADARCH = 2 (1 is the immutable ACT_DEFAULT).
            # Kill the entire process on ABI mismatch.
            if lib.seccomp_attr_set(ctx, 2, 0x80000000):
                raise IsolationError("ISOLATION_UNAVAILABLE")
            for name in _DENIED:
                number = lib.seccomp_syscall_resolve_name(name.encode("ascii"))
                if number == -1:  # __NR_SCMP_ERROR, not an architecture pseudo-syscall
                    number = _NUMBERS.get(name, -1)
                if number == -1:
                    raise IsolationError("ISOLATION_UNAVAILABLE")
                # Other negative values are libseccomp pseudo-syscalls (e.g. fork
                # on aarch64); libseccomp handles them when adding the rule.
                if lib.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, number, 0):
                    raise IsolationError("ISOLATION_UNAVAILABLE")
            if lib.seccomp_load(ctx):
                raise IsolationError("ISOLATION_UNAVAILABLE")
        finally:
            lib.seccomp_release(ctx)
    except Exception:
        raise IsolationError("ISOLATION_UNAVAILABLE") from None
