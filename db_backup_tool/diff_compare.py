"""Beyond Compare integration for database/SQL source comparison."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


BC_DIRNAME = "BeyondCompare3"
BC_EXE = "BCompare.exe"


def app_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def install_bundled_bc():
    """Copy the bundled portable BC3 beside the exe on first launch."""
    if getattr(sys, "frozen", False):
        source = Path(sys._MEIPASS) / BC_DIRNAME
        destination = app_dir() / BC_DIRNAME
        if source.exists() and not destination.exists():
            shutil.copytree(source, destination)


def bc_path():
    candidates = [app_dir() / BC_DIRNAME / BC_EXE]
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / BC_DIRNAME / BC_EXE)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _cleanup_old_compare_files(folder):
    cutoff = time.time() - 24 * 60 * 60
    try:
        for path in folder.glob("db_*.sql"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass
    except OSError:
        pass


def write_database_source(source, object_type, object_name):
    """Write fetched database source to a stable temp file for BC's left side."""
    folder = Path(tempfile.gettempdir()) / "db_backup_tool_compare"
    folder.mkdir(parents=True, exist_ok=True)
    _cleanup_old_compare_files(folder)
    label = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{object_type}_{object_name}").strip("_")[:80]
    fd, filename = tempfile.mkstemp(prefix=f"db_{label}_", suffix=".sql", dir=folder)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
        stream.write(source)
    return Path(filename)


def launch_compare(left_path, right_path):
    executable = bc_path()
    if not executable:
        raise FileNotFoundError("未找到内置 BeyondCompare3\\BCompare.exe")
    subprocess.Popen([str(executable), str(Path(left_path).resolve()), str(Path(right_path).resolve())])
