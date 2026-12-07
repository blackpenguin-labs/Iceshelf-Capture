"""The source distribution is an allowlist, independent of local Git excludes."""

import shutil
import subprocess
import tarfile
from pathlib import Path


def test_sdist_excludes_local_state(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    project = Path(__file__).resolve().parents[1]
    shutil.copyfile(project / "pyproject.toml", root / "pyproject.toml")
    (root / "README.md").write_text("Synthetic packaging fixture\n")
    required = [
        "src/iceshelf_capture/__init__.py",
        "tests/test_example.py",
        "corpus/generate.py",
        "corpus/profiles/example.json",
        "corpus/synthetic/cases.json",
        "docs/example.md",
        "examples/example.py",
        "scripts/example.sh",
    ]
    forbidden = [
        ".codegraph/index.db",
        "corpus-private/secret.txt",
        ".venv/local.txt",
        "dist/old.tar.gz",
        ".spcap/state",
        "src/iceshelf_capture/__pycache__/cache.pyc",
        "tests/.codegraph/index.db",
        "docs/.spcap/state",
        "corpus/synthetic/generated/output.txt",
        "corpus/external/local.txt",
        "unreviewed-local.txt",
    ]
    for name in required + forbidden:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    out = tmp_path / "artifacts"
    completed = subprocess.run(
        ["uv", "build", "--sdist", "--out-dir", str(out)],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    with tarfile.open(next(out.glob("*.tar.gz"))) as archive:
        names = {str(Path(n).relative_to(Path(n).parts[0])) for n in archive.getnames()}
    assert set(required) <= names
    assert not set(forbidden) & names
