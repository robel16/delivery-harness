import asyncio
import subprocess
from pathlib import Path

from app.config import load_config
from app.deployment.github_bot import GitBotManager


def test_sandbox_git_repo_issue_and_push(tmp_path, monkeypatch):
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True)

    workdir = tmp_path / "work"
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(workdir))
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", str(bare_remote))
    monkeypatch.setenv("HARNESS_GITHUB_OWNER", "robel-delivery-bot")
    monkeypatch.setenv("HARNESS_GITHUB_EMAIL", "bot@example.com")
    monkeypatch.setenv("HARNESS_GITHUB_TOKEN", "")

    cfg = load_config()
    bot = GitBotManager(cfg)

    async def _run():
        repo = await bot.ensure_repo(
            product_id="prod-test1",
            client_name="Test Client",
            run_id="run-abc123",
        )
        assert repo.mode == "sandbox_remote"
        assert repo.repo_url is None  # local bare path is not https://

        issue = await bot.create_issue(
            repo,
            title="Implement deterministic engine",
            body="Cover R1-R5",
            stage="implement",
            run_id="run-abc123",
        )
        assert issue.issue_number == 1

        (repo.local_path / "engine.py").write_text("VALUE = 42\n", encoding="utf-8")
        sha = await bot.commit_and_push(
            repo,
            issue_number=issue.issue_number,
            run_id="run-abc123",
            message="Implement deterministic engine",
            close_issue=True,
        )
        assert len(sha) == 40
        assert (repo.local_path / "ISSUES.md").exists()

        # Verify commit exists in the bare remote
        check = subprocess.run(
            ["git", "--git-dir", str(bare_remote), "cat-file", "-t", sha],
            capture_output=True,
            text=True,
            check=True,
        )
        assert check.stdout.strip() == "commit"

        log = subprocess.run(
            ["git", "--git-dir", str(bare_remote), "log", "-1", "--pretty=%B", sha],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "fixes #1" in log.stdout
        assert "run:run-abc123" in log.stdout

    asyncio.run(_run())


def test_contract_check_stays_local_without_touching_github(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path))
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", "")
    monkeypatch.setenv("HARNESS_GITHUB_TOKEN", "ghp_dummy_should_not_be_called")
    monkeypatch.setenv("HARNESS_GITHUB_OWNER", "robel-delivery-bot")

    cfg = load_config()
    bot = GitBotManager(cfg)

    async def _run():
        repo = await bot.ensure_repo(
            product_id="prod-chk1",
            client_name="Contract check shop",
            run_id="run-chk-1",
        )
        assert repo.mode == "local_only"
        assert repo.repo_url is None

    asyncio.run(_run())
