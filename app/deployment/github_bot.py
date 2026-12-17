from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.config import HarnessConfig, load_config


def _slugify(value: str, max_len: int = 50) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9-]+", "-", value.strip().lower()).strip("-")
    return (cleaned or "product")[:max_len].strip("-")


def _redact(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***REDACTED***")
    return text


@dataclass
class IssueRecord:
    issue_number: int
    title: str
    body: str
    stage: str
    run_id: str
    status: str = "open"
    url: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    closed_at: str | None = None
    commit_sha: str | None = None


@dataclass
class RepoInfo:
    product_id: str
    repo_name: str
    local_path: Path
    repo_url: str | None
    git_remote_url: str
    mode: str  # "github" | "sandbox_remote" | "local_only"


class GitBotManager:
    """Manages per-product and per-checks git repos & issues under the harness's bot identity."""

    def __init__(self, config: HarnessConfig | None = None) -> None:
        self.config = config or load_config()
        self._verified_login: str | None = None
        self._known_repos: dict[str, RepoInfo] = {}

    @property
    def bot_name(self) -> str:
        return self.config.github_owner or "verified-delivery-harness-bot"

    @property
    def bot_email(self) -> str:
        if self.config.github_email:
            return self.config.github_email
        return f"{self.bot_name}@users.noreply.github.com"

    def _github_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def verify_bot_identity(self) -> dict[str, Any]:
        """Verify that the configured GitHub token belongs to the harness bot account."""
        if not self.config.github_token:
            raise RuntimeError("HARNESS_GITHUB_TOKEN is not set.")
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get("https://api.github.com/user", headers=self._github_headers())
            resp.raise_for_status()
            data = resp.json()
            login = str(data.get("login") or "")
            if not login:
                raise RuntimeError("GitHub /user response missing login.")
            if self.config.github_owner and login.lower() != self.config.github_owner.lower():
                raise RuntimeError(
                    f"HARNESS_GITHUB_TOKEN belongs to '{login}', expected '{self.config.github_owner}'."
                )
            scopes = resp.headers.get("X-OAuth-Scopes", "")
            self._verified_login = login
            return {
                "login": login,
                "id": data.get("id"),
                "html_url": data.get("html_url"),
                "scopes": scopes,
            }

    def _run_git(self, cwd: Path, args: list[str]) -> str:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            err = _redact((proc.stderr or proc.stdout or "").strip(), self.config.github_token)
            raise RuntimeError(f"git {' '.join(args[:2])} failed ({proc.returncode}): {err}")
        return proc.stdout.strip()

    async def _run_git_async(self, cwd: Path, args: list[str]) -> str:
        return await asyncio.to_thread(self._run_git, cwd, args)

    def _issues_file(self, repo_path: Path) -> Path:
        meta_dir = repo_path / ".harness"
        meta_dir.mkdir(parents=True, exist_ok=True)
        return meta_dir / "issues.json"

    def _load_issues(self, repo_path: Path) -> list[dict[str, Any]]:
        path = self._issues_file(repo_path)
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else [] # type: ignore
        except Exception:
            return []

    def _save_issues(self, repo_path: Path, issues: list[dict[str, Any]]) -> None:
        self._issues_file(repo_path).write_text(json.dumps(issues, indent=2), encoding="utf-8")
        lines = ["# Harness Issues\n"]
        for item in issues:
            lines.append(
                f"- **#{item['issue_number']}** [{item['status']}] ({item['stage']}, run `{item['run_id']}`): {item['title']}"
            )
            if item.get("commit_sha"):
                lines.append(f"  - Commit: `{item['commit_sha']}`")
            if item.get("url"):
                lines.append(f"  - URL: {item['url']}")
        (repo_path / "ISSUES.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    async def ensure_repo(
        self,
        product_id: str,
        client_name: str,
        run_id: str,
        local_dir: Path | None = None,
        suffix: str = "",
        description: str = "",
    ) -> RepoInfo:
        """Create/initialize a local git repo and remote (GitHub bot public repo or SIMHOURS_GIT_REMOTE)."""
        repo_path = local_dir or (self.config.products_dir / product_id)
        repo_path.mkdir(parents=True, exist_ok=True)

        if not (repo_path / ".git").exists():
            await self._run_git_async(repo_path, ["init", "-b", "main"])
        await self._run_git_async(repo_path, ["config", "user.name", self.bot_name])
        await self._run_git_async(repo_path, ["config", "user.email", self.bot_email])

        short_run = _slugify(run_id, 12)
        base_slug = f"{_slugify(client_name, 28)}-{_slugify(product_id, 20)}"
        repo_name = f"{base_slug}-{short_run}{suffix}"[:95].strip("-")

        # Mode 1: Sandbox explicit git remote
        if self.config.git_remote:
            remote_url = self.config.git_remote
            existing_remotes = await self._run_git_async(repo_path, ["remote"])
            if "origin" in existing_remotes.splitlines():
                await self._run_git_async(repo_path, ["remote", "set-url", "origin", remote_url])
            else:
                await self._run_git_async(repo_path, ["remote", "add", "origin", remote_url])

            public_https_url: str | None = None
            if remote_url.startswith("https://") and "@" not in remote_url.split("//", 1)[1]:
                public_https_url = remote_url
            return RepoInfo(
                product_id=product_id,
                repo_name=repo_name,
                local_path=repo_path,
                repo_url=public_https_url,
                git_remote_url=remote_url,
                mode="sandbox_remote",
            )

        # Mode 2: Live GitHub Bot public repository (skip dummy contract-check shops so we never burn GitHub rate limits)
        is_contract_check = "contract check" in client_name.lower() or "check-order" in repo_name
        if self.config.github_token and not is_contract_check:
            if repo_name in self._known_repos and self._known_repos[repo_name].local_path == repo_path:
                return self._known_repos[repo_name]

            try:
                login = self._verified_login
                if not login:
                    info = await self.verify_bot_identity()
                    login = info["login"]

                desc = description or f"Verified Delivery Harness build for {client_name} ({product_id}, run {run_id})"
                async with httpx.AsyncClient(timeout=20.0) as client:
                    get_first = await client.get(
                        f"https://api.github.com/repos/{login}/{repo_name}",
                        headers=self._github_headers(),
                    )
                    if get_first.status_code == 200:
                        repo_data = get_first.json()
                    else:
                        create_resp = await client.post(
                            "https://api.github.com/user/repos",
                            headers=self._github_headers(),
                            json={
                                "name": repo_name,
                                "description": desc[:250],
                                "private": False,
                                "auto_init": False,
                            },
                        )
                        if create_resp.status_code == 422:
                            get_resp = await client.get(
                                f"https://api.github.com/repos/{login}/{repo_name}",
                                headers=self._github_headers(),
                            )
                            if get_resp.status_code == 200:
                                repo_data = get_resp.json()
                            else:
                                create_resp.raise_for_status()
                                repo_data = {}
                        else:
                            create_resp.raise_for_status()
                            repo_data = create_resp.json()

                html_url = str(repo_data.get("html_url") or f"https://github.com/{login}/{repo_name}")
                clean_clone_url = f"https://github.com/{login}/{repo_name}.git"
                existing_remotes = await self._run_git_async(repo_path, ["remote"])
                if "origin" in existing_remotes.splitlines():
                    await self._run_git_async(repo_path, ["remote", "set-url", "origin", clean_clone_url])
                else:
                    await self._run_git_async(repo_path, ["remote", "add", "origin", clean_clone_url])

                info = RepoInfo(
                    product_id=product_id,
                    repo_name=repo_name,
                    local_path=repo_path,
                    repo_url=html_url,
                    git_remote_url=clean_clone_url,
                    mode="github",
                )
                self._known_repos[repo_name] = info
                return info
            except Exception as exc:
                print(f"[github_bot] GitHub repo fallback to local_only for {repo_name}: {exc}")

        # Mode 3: Offline / unit-test local git repo
        return RepoInfo(
            product_id=product_id,
            repo_name=repo_name,
            local_path=repo_path,
            repo_url=None,
            git_remote_url="",
            mode="local_only",
        )

    async def create_issue(
        self,
        repo: RepoInfo,
        title: str,
        body: str,
        stage: str,
        run_id: str,
    ) -> IssueRecord:
        """Create an issue under the harness bot identity (on GitHub if live, plus local trace)."""
        issues = self._load_issues(repo.local_path)
        issue_number = (max((int(i["issue_number"]) for i in issues), default=0)) + 1
        issue_url = ""

        if repo.mode == "github" and self.config.github_token:
            try:
                login = self._verified_login or self.bot_name
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(
                        f"https://api.github.com/repos/{login}/{repo.repo_name}/issues",
                        headers=self._github_headers(),
                        json={
                            "title": f"[{stage}] {title}"[:240],
                            "body": f"Run: `{run_id}`\nProduct: `{repo.product_id}`\nStage: `{stage}`\n\n{body}",
                        },
                    )
                    resp.raise_for_status()
                    gh_issue = resp.json()
                    issue_number = int(gh_issue["number"])
                    issue_url = str(gh_issue.get("html_url") or "")
            except Exception as exc:
                print(f"[github_bot] Issue sync fallback (local only) for {repo.repo_name}: {exc}")

        rec = IssueRecord(
            issue_number=issue_number,
            title=title,
            body=body,
            stage=stage,
            run_id=run_id,
            url=issue_url,
        )
        issues.append(
            {
                "issue_number": rec.issue_number,
                "title": rec.title,
                "body": rec.body,
                "stage": rec.stage,
                "run_id": rec.run_id,
                "status": rec.status,
                "url": rec.url,
                "created_at": rec.created_at,
                "closed_at": rec.closed_at,
                "commit_sha": rec.commit_sha,
            }
        )
        self._save_issues(repo.local_path, issues)
        return rec

    async def commit_and_push(
        self,
        repo: RepoInfo,
        issue_number: int,
        run_id: str,
        message: str,
        close_issue: bool = False,
    ) -> str:
        """Commit all workspace changes citing issue + run_id, push to remote, and return commit SHA."""
        await self._run_git_async(repo.local_path, ["add", "-A"])
        status = await self._run_git_async(repo.local_path, ["status", "--porcelain"])
        commit_msg = f"{message} (fixes #{issue_number}, run:{run_id})\n\nIssue: #{issue_number}\nRun-Id: {run_id}"

        if status.strip():
            await self._run_git_async(repo.local_path, ["commit", "-m", commit_msg])
        else:
            # Ensure a clean traceable commit exists even if files were unchanged
            try:
                sha_existing = await self._run_git_async(repo.local_path, ["rev-parse", "HEAD"])
                commit_sha = sha_existing
            except Exception:
                await self._run_git_async(repo.local_path, ["commit", "--allow-empty", "-m", commit_msg])
                commit_sha = await self._run_git_async(repo.local_path, ["rev-parse", "HEAD"])
            else:
                commit_sha = sha_existing
        commit_sha = await self._run_git_async(repo.local_path, ["rev-parse", "HEAD"])

        # Record commit SHA in local issue ledger (amended cleanly if needed)
        issues = self._load_issues(repo.local_path)
        for item in issues:
            if int(item["issue_number"]) == issue_number:
                item["commit_sha"] = commit_sha
                if close_issue:
                    item["status"] = "closed"
                    item["closed_at"] = datetime.now(timezone.utc).isoformat()
        self._save_issues(repo.local_path, issues)
        await self._run_git_async(repo.local_path, ["add", ".harness/issues.json", "ISSUES.md"])
        status2 = await self._run_git_async(repo.local_path, ["status", "--porcelain"])
        if status2.strip():
            await self._run_git_async(repo.local_path, ["commit", "--amend", "--no-edit"])
            commit_sha = await self._run_git_async(repo.local_path, ["rev-parse", "HEAD"])

        if repo.mode == "github" and self.config.github_token:
            try:
                login = self._verified_login or self.bot_name
                push_url = f"https://x-access-token:{self.config.github_token}@github.com/{login}/{repo.repo_name}.git"
                await self._run_git_async(repo.local_path, ["push", "-u", push_url, "HEAD:refs/heads/main"])

                if close_issue:
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        await client.patch(
                            f"https://api.github.com/repos/{login}/{repo.repo_name}/issues/{issue_number}",
                            headers=self._github_headers(),
                            json={"state": "closed"},
                        )
            except Exception as exc:
                print(f"[github_bot] Push/close warning for {repo.repo_name}: {exc}")
        elif repo.mode == "sandbox_remote" and repo.git_remote_url:
            branch_ref = f"refs/heads/{_slugify(repo.repo_name, 55)}"
            await self._run_git_async(repo.local_path, ["push", "origin", f"HEAD:{branch_ref}"])
            # Also push main if fast-forwardable or empty remote
            try:
                await self._run_git_async(repo.local_path, ["push", "origin", "HEAD:refs/heads/main"])
            except Exception:
                pass

        return commit_sha
