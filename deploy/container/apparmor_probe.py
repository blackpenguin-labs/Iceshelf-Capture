"""Probe what the `iceshelf-capture-worker` AppArmor profile keeps out (issues #64 and #70).

Run with the image's Python: `python -I - MODE < apparmor_probe.py`, with the documented seccomp
profile and `systempaths=unconfined`. MODE `confined` runs under `apparmor=iceshelf-capture-worker`
and expects every case to be denied: reads of the paths Docker masks by default, from the outer
process and from a fresh procfs inside bubblewrap, and binds of the outer /proc, /sys, or / into the
sandbox. MODE `control` runs under `apparmor=iceshelf-capture-control`
(`apparmor-iceshelf-capture-control`: unconfined plus `userns`, which Ubuntu requires for
bubblewrap); the evidence cases (`/proc/keys` and the binds) must then succeed, which shows that
their denials come from the profile. Other paths may also be denied by the kernel itself (for
example `/proc/kcore` without CAP_SYS_RAWIO); `control` reports them as KERNEL. A path the kernel
does not provide is reported as SKIP. Exits 1 on any mismatch.
"""

import os
import shutil
import subprocess
import sys
from collections.abc import Callable

MASKED = [
    "/proc/kcore",
    "/proc/keys",
    "/proc/interrupts",
    "/proc/latency_stats",
    "/proc/sched_debug",
    "/proc/timer_list",
    "/proc/timer_stats",
    "/proc/acpi",
    "/proc/asound",
    "/proc/scsi",
    "/sys/firmware",
    "/sys/devices/virtual/powercap",
    "/sys/devices/system/cpu/cpu0/thermal_throttle",
]
EVIDENCE = {"/proc/keys"}
SANDBOX = [
    "--unshare-all",
    "--die-with-parent",
    "--new-session",
    "--clearenv",
    "--ro-bind",
    "/usr",
    "/usr",
    "--symlink",
    "usr/lib",
    "/lib",
    "--symlink",
    "usr/lib64",
    "/lib64",
    "--symlink",
    "usr/bin",
    "/bin",
    "--proc",
    "/proc",
    "--dev",
    "/dev",
]


def read_outer(path: str) -> bool:
    """Read one byte (or list a directory) from the container's outer process."""
    try:
        if os.path.isdir(path):
            os.listdir(path)
        else:
            with open(path, "rb") as handle:
                handle.read(1)
    except OSError:
        return False
    return True


def bwrap(*args: str) -> bool:
    command = [shutil.which("bwrap") or "bwrap", *SANDBOX, *args]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


def bind(source: str, target: str) -> bool:
    return bwrap("--ro-bind", source, target, "true")


def read_inner(path: str) -> bool:
    """Read the same /proc path from bubblewrap's fresh procfs inside the sandbox."""
    script = f"if test -d {path}; then ls {path}; else head -c1 {path}; fi >/dev/null"
    return bwrap("/bin/sh", "-c", script)


# name, call (None: path not provided), evidence (must succeed without the profile)
Case = tuple[str, Callable[[], bool] | None, bool]


def cases() -> list[Case]:
    found = [path for path in MASKED if os.path.exists(path)]
    missing = sorted(EVIDENCE - set(found))
    if missing:
        raise SystemExit(f"required masked paths missing: {missing}")
    result: list[Case] = [(f"skip {p}", None, False) for p in MASKED if p not in found]
    result += [(f"outer read {p}", lambda p=p: read_outer(p), p in EVIDENCE) for p in found]
    result += [
        (f"sandbox read {p}", lambda p=p: read_inner(p), p in EVIDENCE)
        for p in found
        if p.startswith("/proc/")
    ]
    binds = [
        ("/proc", "/hostproc"),
        ("/proc/self", "/hostself"),
        ("/sys", "/hostsys"),
        ("/", "/host"),
    ]
    result += [
        (f"bind outer {src} into the sandbox", lambda s=src, d=dst: bind(s, d), True)
        for src, dst in binds
    ]
    return result


def label() -> str:
    with open("/proc/self/attr/current") as handle:
        return handle.read().strip()


def main(mode: str) -> int:
    if mode not in ("confined", "control"):
        raise SystemExit("usage: apparmor_probe.py confined|control")
    # Test copies may carry a suffix (iceshelf-capture-worker-next); the control profile names
    # "control".
    current = label()
    if not current.startswith("iceshelf-capture-") or ("control" in current) != (mode == "control"):
        raise SystemExit(f"unexpected AppArmor label for {mode}: {current}")
    if not bwrap("true"):
        raise SystemExit("bubblewrap cannot build the base sandbox; run the strict smoke first")
    failed = False
    for name, call, evidence in cases():
        if call is None:
            print(f"SKIP {mode} {name}: not provided by this kernel")
            continue
        allowed = call()
        if mode == "control" and not allowed and not evidence:
            print(f"KERNEL {mode} {name}: denied without the profile")
            continue
        ok = allowed == (mode == "control")
        failed |= not ok
        verdict = "PASS" if ok else "FAIL"
        print(f"{verdict} {mode} {name}: {'allowed' if allowed else 'denied'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
