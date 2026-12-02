"""Self-update of a source checkout: ``git pull --rebase`` in the project root.

The UI only shows the outcome and offers a restart; everything that talks to
git lives here.
"""
from __future__ import annotations

import subprocess
import threading

from .cancellation import CancellationToken
from .config import PROJECT_ROOT
from .logging_setup import get_logger
from .models import Cancelled

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def git_head() -> str:
    """Current HEAD hash, or "" when git metadata is unavailable."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        return (result.stdout or "").strip()
    except Exception:
        return ""


def pull(token: CancellationToken | None = None) -> tuple[bool, bool]:
    """Run ``git pull --rebase``; returns ``(ok, changed)``.

    ``changed`` is False whenever the pull failed. A pull that leaves HEAD
    where it was needs no restart; when HEAD cannot be read, git's own
    "up to date" wording decides. ``token`` can interrupt the git process.
    """
    if token is not None:
        token.raise_if_cancelled()
    try:
        before = git_head()
        if token is not None:
            token.raise_if_cancelled()
        proc = subprocess.Popen(
            ["git", "pull", "--rebase"], cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        # Drain stdout in a thread: a full pipe would block git forever while
        # the main thread is polling for cancellation.
        chunks: list[str] = []

        def drain() -> None:
            if proc.stdout is not None:
                chunks.append(proc.stdout.read())

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        cancelled = False
        while proc.poll() is None:
            if token is not None and token.wait(0.2):
                cancelled = True
                proc.kill()
                break
        proc.wait()
        reader.join(timeout=2)
        output = "".join(chunks).strip()
        get_logger().info("升级软件输出：%s", output[-800:])
        if token is not None:
            token.raise_if_cancelled()
        if cancelled:
            raise Cancelled("升级软件已取消")
        after = git_head()
        ok = proc.returncode == 0
        if ok and before and after:
            changed = before != after
        else:
            changed = ok and "up to date" not in output.lower()
        return ok, changed
    except Cancelled:
        raise
    except Exception as exc:
        get_logger().warning("升级软件失败：%s", exc)
        return False, False
