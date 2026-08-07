"""Self-update: check the origin repo for a newer Klipe and fast-forward to it.

Klipe installs as a plain git checkout (see install.sh), so an update is just
`git fetch` + `git merge --ff-only`. Everything here is best-effort and never
fatal: no git, no network, a dirty tree or a detached HEAD all simply mean
"no update available" and the app carries on as usual.

Network calls block, so `check()` must run off the UI thread.
"""

from __future__ import annotations

import os
import re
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


# (needles, plain-words replacement). Matched against the whole of git's
# stderr, because the line git marks "fatal:" is usually its vaguest one
# ("Could not read from remote repository") while the actual cause sits in a
# line above it ("Permission denied (publickey)").
_FRIENDLY = (
    (("could not resolve host", "connection timed out", "network is unreachable",
      "connection refused", "temporary failure in name resolution"),
     "sem conexão com o servidor"),
    # Checked before the credentials case: when git does name it, that is the
    # real answer, and the server would otherwise just ask us to log in.
    (("repository not found", "does not appear to be a git repository"),
     "o repositório de origem não existe mais"),
    (("untracked working tree files would be overwritten",
      "local changes to the following files would be overwritten"),
     "há arquivos na pasta de instalação que a atualização precisa substituir"),
    # Anonymously, GitHub cannot tell "private" from "deleted" — it asks for a
    # login either way — so the message has to allow for both.
    (("permission denied", "authentication failed", "terminal prompts disabled",
      "could not read username", "invalid username or token",
      "host key verification failed"),
     "sem acesso ao repositório (falta chave SSH ou login, ou ele não existe)"),
)


def _error_line(proc: subprocess.CompletedProcess, fallback: str) -> str:
    """The useful part of git's stderr, in words that mean something."""
    blob = proc.stderr.lower()
    for needles, message in _FRIENDLY:
        if any(n in blob for n in needles):
            return message
    # Nothing recognised: git's own summary line beats its trailing advice.
    lines = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip()]
    for prefix in ("fatal: ", "error: "):
        for line in lines:
            if line.startswith(prefix):
                return line[len(prefix):]
    return lines[0] if lines else fallback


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


def _https_url(url: str) -> str | None:
    """The anonymous HTTPS equivalent of an SSH remote, or None if it isn't one."""
    m = re.match(r"^(?:ssh://)?git@([^:/]+)[:/](.+?)(?:\.git)?/?$", url.strip())
    return f"https://{m.group(1)}/{m.group(2)}.git" if m else None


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


_last_ref: str | None = None      # ref resolved by the most recent _fetch()


def _fetch(branch: str) -> tuple[bool, str, str]:
    """Fetch `branch` and return (ok, ref-to-compare-against, error).

    Reading a public repo needs no credentials, but a checkout cloned over SSH
    asks for a key anyway — which is why a developer's own copy could fail to
    check for updates while every installed copy was fine. So when the
    configured remote is refused, this retries anonymously over HTTPS.
    """
    global _last_ref
    attempts = [(["origin", branch], lambda: _remote_ref(branch))]
    origin_url = _out("remote", "get-url", "origin") or ""
    alt = _https_url(origin_url)
    if alt:
        attempts.append(([alt, branch], lambda: "FETCH_HEAD"))

    error = "falha ao contatar o servidor"
    for args, resolve in attempts:
        try:
            done = _git("fetch", "--quiet", *args, timeout=FETCH_TIMEOUT)
        except subprocess.TimeoutExpired:
            error = "a busca por atualizações demorou demais"
            continue
        except (OSError, subprocess.SubprocessError) as exc:
            error = str(exc)
            continue
        if done.returncode != 0:
            error = _error_line(done, error)
            continue
        ref = resolve()
        if ref is None:
            error = f"origin/{branch} não existe"
            continue
        _last_ref = ref
        return True, ref, ""
    return False, "", error


def check() -> Status:
    """Fetch from origin and report how far behind we are. Blocks on network."""
    if not enabled():
        return Status(error="o Klipe não está instalado como cópia git")

    branch = _branch()
    if branch is None:
        return Status(error="HEAD desanexado nesta cópia")

    ok, ref, error = _fetch(branch)
    if not ok:
        return Status(error=error)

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
    # Untracked files are otherwise none of our business, but git refuses the
    # merge when an incoming commit adds a file that already sits there loose.
    # Saying so now beats failing after the user clicks Atualizar.
    incoming = set((_out("diff", "--name-only", f"HEAD..{ref}") or "").split("\n"))
    loose = set((_out("ls-files", "--others", "--exclude-standard") or "").split("\n"))
    clash = sorted(f for f in incoming & loose if f)
    if clash:
        return ("a atualização substituiria arquivos soltos na pasta: "
                + ", ".join(clash[:3]) + ("…" if len(clash) > 3 else ""))
    return ""


def apply() -> tuple[bool, str]:
    """Fast-forward the checkout onto the already-fetched remote branch.

    Returns (ok, detail) — the new short revision on success, the reason
    otherwise.
    """
    # Whatever check() just fetched, including the anonymous-HTTPS FETCH_HEAD:
    # re-resolving here would silently compare against a stale origin/<branch>.
    branch = _branch()
    ref = _last_ref or (_remote_ref(branch) if branch else None)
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
