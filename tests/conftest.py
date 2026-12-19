import os
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[4]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_owned_temp_root: tempfile.TemporaryDirectory[str] | None = None
if "ASTRBOT_ROOT" not in os.environ:
    _owned_temp_root = tempfile.TemporaryDirectory(
        prefix="astrbot-context-state-plugin-"
    )
    os.environ["ASTRBOT_ROOT"] = _owned_temp_root.name

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("ASTRBOT_TEST_MODE", "true")


def pytest_unconfigure(config) -> None:
    """Remove the temporary AstrBot root created for plugin-only test runs."""
    if _owned_temp_root is not None:
        _owned_temp_root.cleanup()
