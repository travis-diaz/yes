import base64
import os
import subprocess
from datetime import datetime
from pathlib import Path


def _run_git(args: list[str], extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )


def ensure_clean_remote(repo_url: str) -> None:
    res = _run_git(["remote", "get-url", "origin"])
    if res.returncode != 0:
        _run_git(["remote", "add", "origin", repo_url])
    elif repo_url not in res.stdout or "@" in res.stdout:
        _run_git(["remote", "set-url", "origin", repo_url])


def push_to_github(commit_message: str | None = None, include_cookies: bool | None = None) -> tuple[bool, str]:
    repo_url = os.getenv("GITHUB_REPO", "https://github.com/travis-diaz/yes.git").strip()
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if include_cookies is None:
        include_cookies = os.getenv("SYNC_COOKIES_TO_GIT", "false").lower() == "true"

    if not Path(".git").exists():
        _run_git(["init"])

    ensure_clean_remote(repo_url)

    files_to_add = [
        f
        for f in [
            ".gitignore",
            ".env.example",
            "requirements.txt",
            "db.py",
            "git_sync.py",
            "netflix_service.py",
            "scraper.py",
            "tg_bot.py",
            "main.py",
            "Dockerfile",
            "Procfile",
            ".github/workflows/daily_cookies.yml",
        ]
        if Path(f).exists()
    ]
    if include_cookies and Path("cookies.txt").exists():
        files_to_add.append("cookies.txt")

    # Stage deletions of legacy JS files if still tracked
    _run_git(["add", "-u"])
    if files_to_add:
        add_res = _run_git(["add", *files_to_add])
        if add_res.returncode != 0:
            return False, f"git add failed: {add_res.stderr.strip()}"

    status = _run_git(["status", "--porcelain"])
    if status.stdout.strip():
        if not _run_git(["config", "user.name"]).stdout.strip():
            _run_git(["config", "user.name", "netflix-cookie-bot"])
        if not _run_git(["config", "user.email"]).stdout.strip():
            _run_git(["config", "user.email", "bot@users.noreply.github.com"])
        msg = commit_message or f"Update bot & cookies ({datetime.now().strftime('%Y-%m-%d %H:%M:%S')})"
        commit_res = _run_git(["commit", "-m", msg])
        if commit_res.returncode != 0:
            return False, f"git commit failed: {commit_res.stderr.strip()}"

    branch_res = _run_git(["branch", "--show-current"])
    branch = branch_res.stdout.strip() or "master"
    auth_cfg = []
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        auth_cfg = ["-c", f"http.extraHeader=Authorization: Basic {basic}"]

    push_args = [*auth_cfg, "push", "origin", f"HEAD:{branch}"]
    push_res = _run_git(push_args)
    if push_res.returncode != 0:
        # Remote moved ahead (e.g. Render vs local); rebase cleanly and retry push
        _run_git([*auth_cfg, "fetch", "origin", branch])
        _run_git(["rebase", f"origin/{branch}"])
        push_res = _run_git(push_args)
        if push_res.returncode != 0:
            err = (push_res.stderr or push_res.stdout).strip()
            return False, f"git push failed: {err}"

    return True, f"Pushed to {repo_url} ({branch})"
