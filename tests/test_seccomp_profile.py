"""Container seccomp profile: only bubblewrap's namespace calls are added (issue #42)."""

import pytest

from deploy.container.make_seccomp_profile import (
    BWRAP_CLONE_FLAGS,
    CLONE_NEWUSER,
    NAMESPACE_MASK,
    narrow,
)

CLONE3_ENOSYS = {
    "names": ["clone3"],
    "action": "SCMP_ACT_ERRNO",
    "errnoRet": 38,
    "excludes": {"caps": ["CAP_SYS_ADMIN"]},
}


def _base(*rules: dict) -> dict:
    return {"defaultAction": "SCMP_ACT_ERRNO", "syscalls": list(rules)}


def _added(profile: dict) -> list[dict]:
    return narrow(profile)["syscalls"][len(profile["syscalls"]) :]


def test_clone_and_unshare_are_filtered_to_bubblewrap_flags() -> None:
    added = _added(_base(CLONE3_ENOSYS))
    clone = [rule for rule in added if rule["names"] == ["clone"]]
    assert {rule["args"][0]["index"] for rule in clone} == {0, 1}
    for rule in clone:
        assert rule["args"][0]["op"] == "SCMP_CMP_MASKED_EQ"
        assert rule["args"][0]["value"] == NAMESPACE_MASK
        assert rule["args"][0]["valueTwo"] == BWRAP_CLONE_FLAGS
    (unshare,) = [rule for rule in added if rule["names"] == ["unshare"]]
    assert unshare["args"] == [
        {"index": 0, "value": 0xFFFFFFFF, "valueTwo": CLONE_NEWUSER, "op": "SCMP_CMP_MASKED_EQ"}
    ]


def test_no_unconditional_namespace_grant() -> None:
    names = {
        name
        for rule in _added(_base(CLONE3_ENOSYS))
        if "args" not in rule
        for name in rule["names"]
    }
    assert names == {"mount", "umount2", "pivot_root"}


def test_base_profile_is_kept() -> None:
    base = _base(CLONE3_ENOSYS)
    assert narrow(base)["syscalls"][0] == CLONE3_ENOSYS
    assert base["syscalls"] == [CLONE3_ENOSYS]


def test_refuses_base_without_clone3_enosys() -> None:
    with pytest.raises(SystemExit):
        narrow(_base({"names": ["clone3"], "action": "SCMP_ACT_ALLOW"}))
