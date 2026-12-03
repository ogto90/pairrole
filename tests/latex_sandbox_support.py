"""Helpers for integration tests that need Linux namespaces."""

import shutil
import subprocess
from pathlib import Path


def _system_mounts() -> list[str]:
    """Mount /bin, /lib and /lib64 the way the real sandbox does.

    On merged-/usr hosts these are symlinks; without them the dynamic loader
    is missing and the probe fails although the real sandbox works.
    """
    mounts: list[str] = []
    for directory in ("/bin", "/lib", "/lib64"):
        path = Path(directory)
        if path.is_symlink():
            mounts.extend(["--symlink", str(path.readlink()), directory])
        elif path.exists():
            mounts.extend(["--ro-bind", directory, directory])
    return mounts


def bubblewrap_namespace_unavailable_reason() -> str | None:
    """Return why the host cannot run the real sandbox, or None when it can."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return "bubblewrap is not installed"

    try:
        result = subprocess.run(
            [
                bwrap,
                "--unshare-all",
                "--die-with-parent",
                "--ro-bind", "/usr", "/usr",
                *_system_mounts(),
                "--proc", "/proc",
                "--dev", "/dev",
                "--", "/usr/bin/true",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"bubblewrap namespace probe failed: {exc}"

    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        return f"bubblewrap namespaces unavailable: {detail or f'exit {result.returncode}'}"
    return None
