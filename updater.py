"""Self-update: check the origin repo for a newer Klipe and fast-forward to it.

Klipe installs as a plain git checkout (see install.sh), so an update is just
`git fetch` + `git merge --ff-only`. Everything here is best-effort and never
fatal: no git, no network, a dirty tree or a detached HEAD all simply mean
"no update available" and the app carries on as usual.

Network calls block, so `check()` must run off the UI thread.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parent

FETCH_TIMEOUT = 25

# Never let git pop a credential/askpass prompt behind the GUI: an unattended
# fetch that would ask for input must fail fast instead of hanging forever.
_GIT_ENV = {
    **os.environ,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "",
    "SSH_ASKPASS": "",
    "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh -o BatchMode=yes"),
}


@dataclass
class Status:
    behind: int = 0                              # commits behind the remote branch
    subjects: List[str] = field(default_factory=list)  # newest subjects first
    blocked: str = ""                            # update exists but can't be applied
    error: str = ""                              # the check itself couldn't run

    @property
    def available(self) -> bool:
        return self.behind > 0


# --- git plumbing ------------------------------------------------------------

def _git(*args: str, timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args],
                          capture_output=True, text=True,
                          env=_GIT_ENV, timeout=timeout)


def _out(*args: str, timeout: int = 15) -> str | None:
    """Stdout of a git command, or None if it failed. Note the empty-string case:
    a command that succeeds with no output returns "", not None."""
    try:
        r = _git(*args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _error_line(proc: subprocess.CompletedProcess, fallback: str) -> str:
    """The useful line out of git's stderr. Git wraps the real cause in advice
    ("Please make sure you have the correct access rights…"), so prefer the
    line it marked as the failure over the first or last one."""
    lines = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip()]
    for prefix in ("fatal: ", "error: "):
        for line in lines:
            if line.startswith(prefix):
                return _friendly(line[len(prefix):])
    return _friendly(lines[0] if lines else fallback)


def _friendly(msg: str) -> str:
    """Translate the two git failures a user actually hits into plain words."""
    low = msg.lower()
    if ("terminal prompts disabled" in low or "authentication failed" in low
            or "permission denied" in low):
        return "sem acesso ao repositório (é privado ou pede login)"
    if ("could not resolve host" in low or "connection timed out" in low
            or "network is unreachable" in low or "connection refused" in low):
        return "sem conexão com o servidor"
    return msg


def _branch() -> str | None:
    """Current branch name, or None when HEAD is detached."""
    b = _out("rev-parse", "--abbrev-ref", "HEAD")
    return None if b in (None, "HEAD") else b


def _remote_ref(branch: str) -> str | None:
    """The configured upstream, falling back to origin/<branch> if it exists."""
    upstream = _out("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream:
        return upstream
    if _out("rev-parse", "--verify", "--quiet", f"origin/{branch}"):
        return f"origin/{branch}"
    return None


# --- public API --------------------------------------------------------------

def enabled() -> bool:
    """False when Klipe wasn't installed as a git checkout, or the user opted out."""
    if os.environ.get("KLIPE_NO_UPDATE_CHECK"):
        return False
    if shutil.which("git") is None:
        return False
    # Must be the toplevel itself — a copy dropped inside someone else's repo
    # is not something we get to fast-forward.
    return _out("rev-parse", "--show-toplevel") == str(ROOT)


def current_revision() -> str:
    return _out("rev-parse", "--short", "HEAD") or "desconhecida"


def check() -> Status:
    """Fetch from origin and report how far behind we are. Blocks on network."""
    if not enabled():
        return Status(error="o Klipe não está instalado como cópia git")

    branch = _branch()
    if branch is None:
        return Status(error="HEAD desanexado nesta cópia")

    try:
        fetched = _git("fetch", "--quiet", "origin", branch, timeout=FETCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return Status(error="a busca por atualizações demorou demais")
    except (OSError, subprocess.SubprocessError) as exc:
        return Status(error=str(exc))
    if fetched.returncode != 0:
        return Status(error=_error_line(fetched, "falha ao contatar o servidor"))

    ref = _remote_ref(branch)
    if ref is None:
        return Status(error=f"origin/{branch} não existe")

    count = _out("rev-list", "--count", f"HEAD..{ref}")
    behind = int(count) if count and count.isdigit() else 0
    if behind == 0:
        return Status()

    log = _out("log", "--format=%s", "-3", f"HEAD..{ref}") or ""
    return Status(behind=behind,
                  subjects=[s for s in log.splitlines() if s],
                  blocked=_blocked_reason(ref))


def _blocked_reason(ref: str) -> str:
    """Non-empty when an update exists but can't be fast-forwarded safely."""
    if _out("status", "--porcelain", "--untracked-files=no"):
        return "há mudanças locais não salvas nesta cópia"
    # --is-ancestor reports through the exit code and prints nothing, so a
    # successful run gives "" and a diverged history gives None.
    if _out("merge-base", "--is-ancestor", "HEAD", ref) is None:
        return "esta cópia tem commits que não estão no servidor"
    return ""


def apply() -> tuple[bool, str]:
    """Fast-forward the checkout onto the already-fetched remote branch.

    Returns (ok, detail) — the new short revision on success, the reason
    otherwise.
    """
    branch = _branch()
    ref = _remote_ref(branch) if branch else None
    if ref is None:
        return False, "não foi possível identificar a versão remota"

    reason = _blocked_reason(ref)
    if reason:
        return False, reason

    try:
        merged = _git("merge", "--ff-only", ref, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if merged.returncode != 0:
        return False, _error_line(merged, "falha ao aplicar a atualização")
    return True, current_revision()


def restart() -> None:
    """Replace this process with a fresh one running the updated code."""
    os.execv(sys.executable, [sys.executable, str(ROOT / "main.py")])


if __name__ == "__main__":
    # `python updater.py` — quick status report, same spirit as deps.py.
    print(f"Instalação: {ROOT}")
    print(f"Versão atual: {current_revision()}")
    st = check()
    if st.error:
        print(f"Sem checagem: {st.error}")
        raise SystemExit(1)
    if not st.available:
        print("Você já está na versão mais nova.")
        raise SystemExit(0)
    print(f"Atualização disponível: {st.behind} commit(s)")
    for s in st.subjects:
        print(f"  • {s}")
    if st.blocked:
        print(f"Bloqueada: {st.blocked}")
        raise SystemExit(1)
