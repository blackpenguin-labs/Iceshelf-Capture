import os
import shutil
from pathlib import Path

import pytest

from examples.make_sample import make_sample
from tests.escl_sim_types import TlsMaterial, make_tls_material
from tests.prerequisite_helpers import require_tessdata, skip_or_fail


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "tessdata: requires Tesseract language data and the glyphless font"
    )


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Apply the shared #110 precondition before any fixture can call the worker."""
    if item.get_closest_marker("tessdata") is not None:
        require_tessdata()


@pytest.fixture(scope="session", autouse=True)
def isolation_mode():
    from iceshelf_capture import limits

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            limits, "DEFAULT_MODE", os.environ.get("ICESHELF_CAPTURE_TEST_ISOLATION", "limits-only")
        )
        yield


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "source.pdf"
    make_sample(path)
    return path


def _tls_material(factory: pytest.TempPathFactory, name: str) -> TlsMaterial:
    if shutil.which("openssl") is None:
        skip_or_fail("openssl CLI is not installed on PATH")
    return make_tls_material(factory.mktemp(name))


@pytest.fixture(scope="session")
def tls_material(tmp_path_factory: pytest.TempPathFactory) -> TlsMaterial:
    """A session-scoped self-signed certificate and key for 127.0.0.1 (eSCL simulator)."""
    return _tls_material(tmp_path_factory, "escl_tls")


@pytest.fixture(scope="session")
def other_tls_material(tmp_path_factory: pytest.TempPathFactory) -> TlsMaterial:
    """A second, distinct certificate for certificate pinning tests."""
    return _tls_material(tmp_path_factory, "escl_other_tls")
