"""Build a container seccomp profile for strict isolation: Docker's default plus bubblewrap.

Downloads the pinned moby default profile (Apache-2.0), verifies its SHA-256, and allows only
the calls bubblewrap makes to build its sandbox, as recorded with strace for the strict worker
(bubblewrap 0.9 in the container image, 0.13 on the host; issue #42):

- `clone` only with exactly bubblewrap's namespace set (`--unshare-all` as an unprivileged
  user creates all seven namespaces in one call);
- `unshare` only with `CLONE_NEWUSER` (bubblewrap's nested user namespace and the
  `--assert-userns-disabled` check);
- `mount`, `umount2`, and `pivot_root`, whose pointer arguments seccomp cannot filter; the
  `iceshelf-capture-worker` AppArmor profile restricts the mounts on AppArmor hosts.

`clone3` keeps the default ENOSYS, so glibc falls back to the filtered `clone`, and `setns`
stays denied. It does not grant capabilities. Usage: python3 make_seccomp_profile.py OUT
"""

import hashlib
import json
import sys
import urllib.request
from pathlib import Path

COMMIT = "4b8214fc4971e06172938a1f1554ccff6647ee80"
URL = f"https://raw.githubusercontent.com/moby/profiles/{COMMIT}/seccomp/default.json"
SHA256 = "6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6"

CLONE_NEWNS = 0x00020000
CLONE_NEWCGROUP = 0x02000000
CLONE_NEWUTS = 0x04000000
CLONE_NEWIPC = 0x08000000
CLONE_NEWUSER = 0x10000000
CLONE_NEWPID = 0x20000000
CLONE_NEWNET = 0x40000000
# Every namespace flag clone accepts; Docker's default allows clone only when all are clear.
NAMESPACE_MASK = (
    CLONE_NEWNS
    | CLONE_NEWCGROUP
    | CLONE_NEWUTS
    | CLONE_NEWIPC
    | CLONE_NEWUSER
    | CLONE_NEWPID
    | CLONE_NEWNET
)
BWRAP_CLONE_FLAGS = NAMESPACE_MASK
S390 = ["s390", "s390x"]
ENOSYS = 38


def bubblewrap_rules() -> list[dict]:
    clone_flags = {
        "value": NAMESPACE_MASK,
        "valueTwo": BWRAP_CLONE_FLAGS,
        "op": "SCMP_CMP_MASKED_EQ",
    }
    # unshare's flags fit in 32 bits and the kernel rejects higher bits with EINVAL, so compare
    # the low 32 bits only; the upper register half is not guaranteed to be zero.
    unshare_flags = {"value": 0xFFFFFFFF, "valueTwo": CLONE_NEWUSER, "op": "SCMP_CMP_MASKED_EQ"}
    return [
        {
            "names": ["clone"],
            "action": "SCMP_ACT_ALLOW",
            "args": [{"index": 0, **clone_flags}],
            "excludes": {"arches": S390},
        },
        {
            "names": ["clone"],
            "action": "SCMP_ACT_ALLOW",
            "args": [{"index": 1, **clone_flags}],
            "comment": "s390 parameter ordering for clone is different",
            "includes": {"arches": S390},
        },
        {
            "names": ["unshare"],
            "action": "SCMP_ACT_ALLOW",
            "args": [{"index": 0, **unshare_flags}],
        },
        {"names": ["mount", "umount2", "pivot_root"], "action": "SCMP_ACT_ALLOW"},
    ]


def narrow(profile: dict) -> dict:
    """Return the default profile with only bubblewrap's calls added.

    Fails if the base no longer returns ENOSYS for clone3 without CAP_SYS_ADMIN, since the
    narrowed clone would otherwise be bypassable through clone3.
    """
    if not any(
        rule["names"] == ["clone3"]
        and rule.get("action") == "SCMP_ACT_ERRNO"
        and rule.get("errnoRet") == ENOSYS
        and "CAP_SYS_ADMIN" in rule.get("excludes", {}).get("caps", [])
        for rule in profile["syscalls"]
    ):
        raise SystemExit("Base profile does not return ENOSYS for clone3; refusing to build.")
    return {**profile, "syscalls": [*profile["syscalls"], *bubblewrap_rules()]}


def main(output: Path) -> None:
    with urllib.request.urlopen(URL, timeout=30) as response:
        data = response.read(4 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise SystemExit("Upstream profile hash mismatch; refusing to build.")
    with output.open("x", encoding="utf-8") as stream:
        json.dump(narrow(json.loads(data)), stream, indent=1)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
