import json
import os
import shutil
import stat
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from scripts.scan_publish import MASKED, scan_repository, scan_text


REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_TMP_ROOT = REPO_ROOT / ".tmp" / "scan-publish-tests"


def make_fixture_dir() -> Path:
    TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    path = TEST_TMP_ROOT / uuid.uuid4().hex
    path.mkdir()
    return path


def cleanup_fixture_dir(path: Path) -> None:
    def make_writable_and_retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if path.exists() and path.is_relative_to(TEST_TMP_ROOT):
        shutil.rmtree(path, onexc=make_writable_and_retry)


def serialized(findings) -> str:
    return json.dumps([finding.to_dict() for finding in findings], sort_keys=True)


def test_secret_assignment_is_detected_and_masked():
    token = "sk-" + ("A" * 30)
    findings = scan_text('OPENAI_API_KEY = "' + token + '"\n', "settings.py")

    secret_hits = [finding for finding in findings if finding.category == "secret"]
    assert secret_hits
    assert token not in serialized(findings)
    assert MASKED in serialized(findings)


def test_example_com_email_is_allowlisted_but_other_email_is_not():
    allowed_email = "person" + "@" + "example.com"
    unallowed_email = "person" + "@" + "mail.invalid"
    findings = scan_text(
        "contact=" + allowed_email + "\nowner=" + unallowed_email + "\n",
        "doc.md",
    )

    emails = {finding.allowed for finding in findings if finding.category == "email"}
    assert emails == {True, False}
    assert allowed_email not in serialized(findings)
    assert unallowed_email not in serialized(findings)


def test_windows_and_posix_home_paths_are_detected_and_masked():
    user = "fixtureuser"
    slash = chr(92)
    text = (
        "win="
        + "C:"
        + slash
        + "Users"
        + slash
        + user
        + slash
        + "project"
        + slash
        + "x\nposix="
        + "/".join(("", "home", user, "project", "x"))
        + "\n"
    )
    findings = scan_text(text, "paths.txt")

    path_hits = [finding for finding in findings if finding.category == "local_path"]
    assert len(path_hits) == 2
    assert user not in serialized(findings)


def test_password_userinfo_and_private_key_are_detected():
    password = "pw" + ("9x" * 12)
    userinfo = "postgres://app:" + password + "@localhost/db"
    key_material = "MC4CAQAwBQYDK2VwBCIE" + ("I" * 24)
    text = (
        "DATABASE_URL="
        + userinfo
        + "\n"
        + "-----"
        + "BEGIN OPENSSH PRIVATE KEY"
        + "-----"
        + "\n"
        + key_material
        + "\n"
        + "-----"
        + "END OPENSSH PRIVATE KEY"
        + "-----"
        + "\n"
    )
    findings = scan_text(text, "secrets.txt")

    detectors = {finding.detector for finding in findings if finding.category == "secret"}
    assert "url_userinfo_password" in detectors
    assert "private_key_block" in detectors
    assert password not in serialized(findings)
    assert key_material not in serialized(findings)


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=merged_env,
    )


def commit_all(repo: Path, message: str) -> str:
    local = "fixture"
    domain = "example.invalid"
    env = {
        "GIT_AUTHOR_NAME": "Fixture Author",
        "GIT_AUTHOR_EMAIL": local + "@" + domain,
        "GIT_COMMITTER_NAME": "Fixture Committer",
        "GIT_COMMITTER_EMAIL": local + "@" + domain,
    }
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", message, env=env)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def git_repo():
    fixture_dir = make_fixture_dir()
    repo = fixture_dir / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    try:
        yield repo
    finally:
        cleanup_fixture_dir(fixture_dir)


def test_history_scan_finds_secret_removed_from_current_tree(git_repo):
    token = "ghp_" + ("B" * 32)
    (git_repo / "config.txt").write_text("token=" + token + "\n", encoding="utf-8")
    first_commit = commit_all(git_repo, "add fixture config")
    (git_repo / "config.txt").write_text("token=redacted\n", encoding="utf-8")
    second_commit = commit_all(git_repo, "redact fixture config")

    report = scan_repository(git_repo)

    history_hits = [
        finding
        for finding in report.findings
        if finding.scope == "history_content" and finding.detector == "github_token"
    ]
    assert history_hits
    assert first_commit in history_hits[0].commits
    assert second_commit not in history_hits[0].commits
    assert not [
        finding
        for finding in report.findings
        if finding.scope == "tree" and finding.detector == "github_token"
    ]
    assert token not in json.dumps(report.to_dict(), sort_keys=True)


def test_commit_identity_and_message_are_scanned(git_repo):
    note = "contact fixture at " + "person" + "@" + "example.invalid"
    (git_repo / "clean.txt").write_text("clean\n", encoding="utf-8")
    commit = commit_all(git_repo, note)

    report = scan_repository(git_repo)
    by_detector = {finding.detector for finding in report.findings}

    assert "commit_author_email" in by_detector
    assert "commit_committer_email" in by_detector
    assert "commit_author_name" in by_detector
    assert "commit_committer_name" in by_detector
    assert any(
        finding.scope == "commit_message" and finding.category == "email" and commit in finding.commits
        for finding in report.findings
    )


def test_scan_has_zero_unallowed_hits_for_allowlisted_tree_only_fixture(git_repo):
    (git_repo / ".env.example").write_text(
        "POSTGRES_PASSWORD=postgres\nCONTACT=user@example.com\n",
        encoding="utf-8",
    )
    commit_all(git_repo, "fixture placeholders")

    report = scan_repository(git_repo, include_history=False)

    assert report.unallowed_count == 0
    assert report.allowed_count > 0


def test_cli_exit_codes_and_json_output_are_masked(git_repo):
    token = "sk-ant-" + ("C" * 30)
    (git_repo / "config.txt").write_text("ANTHROPIC_API_KEY=" + token + "\n", encoding="utf-8")
    commit_all(git_repo, "add fixture token")
    output = git_repo / ".tmp" / "scan.json"
    script = REPO_ROOT / "scripts" / "scan_publish.py"

    result = subprocess.run(
        [sys.executable, str(script), "--repo", str(git_repo), "--output", str(output)],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    combined_output = result.stdout + result.stderr + output.read_text(encoding="utf-8")
    assert token not in combined_output
    assert git_repo.as_posix() not in result.stdout.replace("\\", "/") + result.stderr.replace("\\", "/")
    assert MASKED in output.read_text(encoding="utf-8")


def test_usage_token_metrics_and_dotted_references_are_not_secret_assignments():
    text = (
        "PromptTokens = 1234567890\n"
        "max_tokens = 4096\n"
        '"x-api-key": self.api_key,\n'
        + "auth.BearerToken"
        + " = "
        + "config.BearerToken"
        + "\n"
    )
    findings = scan_text(text, "metrics.py")

    assert not [finding for finding in findings if finding.category == "secret"]


def test_credential_shaped_token_assignment_is_still_detected():
    token_value = "tok" + ("Z" * 24)
    findings = scan_text("access_token=" + token_value + "\n", "config.env")

    assert any(
        finding.category == "secret" and finding.detector.endswith("secret_assignment")
        for finding in findings
    )


def test_statute_citation_shape_is_not_a_phone_but_labeled_phone_is():
    statute = "WAC " + "388" + "-" + "478" + "-" + "0005"
    phone = "555" + "-" + "010" + "-" + "0199"
    findings = scan_text(
        "citation=" + statute + "\nphone: " + phone + "\n",
        "fixture.txt",
    )

    phone_hits = [finding for finding in findings if finding.detector == "phone_number"]
    assert len(phone_hits) == 1


def test_local_postgres_test_userinfo_is_allowlisted():
    value = "postgresql://postgres:localtest@127.0.0.1:5432/postgres"
    findings = scan_text("TEST_DATABASE_URL=" + value + "\n", "test.env")

    url_hits = [finding for finding in findings if finding.detector == "url_userinfo_password"]
    assert url_hits
    assert all(finding.allowed for finding in url_hits)


def test_empty_env_assignment_does_not_capture_the_next_line():
    findings = scan_text(
        "OPENAI_API_KEY"
        + "="
        + "\n"
        + "GEMINI_API_KEY"
        + "="
        + "\n",
        ".env.example",
    )

    assert not [finding for finding in findings if finding.category == "secret"]


def test_other_reserved_example_domains_are_allowlisted():
    email = "person" + "@" + "example.org"
    findings = scan_text("contact=" + email + "\n", "fixture.txt")

    email_hits = [finding for finding in findings if finding.category == "email"]
    assert email_hits
    assert all(finding.allowed for finding in email_hits)


def test_quoted_secret_assignment_may_contain_spaces():
    password = "correct" + " " + "horse" + " " + "battery" + " " + "staple"
    findings = scan_text('db_password = "' + password + '"\n', "config.py")

    assert any(
        finding.category == "secret" and finding.detector == "secret_assignment"
        for finding in findings
    )


def test_history_preserves_multiple_matches_on_one_line(git_repo):
    slash = chr(92)
    user = "fixtureuser"
    first = "C:" + slash + "Users" + slash + user + slash + "one"
    second = "C:" + slash + "Users" + slash + user + slash + "two"
    (git_repo / "paths.txt").write_text(first + " " + second + "\n", encoding="utf-8")
    commit_all(git_repo, "add two paths")

    report = scan_repository(git_repo, include_tree=False)
    history_hits = [
        finding
        for finding in report.findings
        if finding.scope == "history_content" and finding.detector == "windows_home_path"
    ]

    assert len(history_hits) == 2


def test_embedded_assignment_construction_is_not_flagged():
    prefix = 'write_text("token='
    suffix = '" + token + "' + chr(92) + 'n")'
    findings = scan_text(prefix + suffix, "test_example.py")

    assert not [finding for finding in findings if finding.category == "secret"]
