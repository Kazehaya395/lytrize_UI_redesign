"""desktop/launcher.py — CLI entry point called by /usr/local/bin/lytrize"""


import subprocess
import sys
from pathlib import Path


_DEFAULT_LINUX_BASE = Path("/opt/lytrize")
INSTALL_BASE = (
    _DEFAULT_LINUX_BASE
    if _DEFAULT_LINUX_BASE.exists()
    else Path(__file__).resolve().parents[1]
)
VENV_PY = (
    INSTALL_BASE / "venv" / "Scripts" / "python.exe"
    if sys.platform == "win32"
    else INSTALL_BASE / "venv" / "bin" / "python"
)
APP = INSTALL_BASE / "desktop" / "app.py"


def _resolve_python() -> str:
    """Return the path to the Python interpreter to use."""
    if VENV_PY.exists():
        return str(VENV_PY)
    return sys.executable or "python3"


if __name__ == "__main__":
    python = _resolve_python()
    result = subprocess.run([python, str(APP)] + sys.argv[1:])
    sys.exit(result.returncode)