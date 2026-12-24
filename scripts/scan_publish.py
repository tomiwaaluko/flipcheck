#!/usr/bin/env python3
"""Read-only pre-publish scanner for tracked files and git history.

The scanner never stores or prints the matched sensitive value. Findings carry only
the detector, location, allowlist state, and the constant MASKED marker.
"""

from __future__ import annotations

import argparse
import bisect
import codecs
import json
import math
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

MASKED = "<masked>"
SCANNER_VERSION = "1.0.0"

CATEGORY_SECRET = "secret"
CATEGORY_EMAIL = "email"
CATEGORY_LOCAL_PATH = "local_path"
CATEGORY_PERSONAL_DATA = "personal_data"

EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])(?P<email>[A-Za-z0-9._%+-]{1,64}@"
    r"[A-Za-z0-9.-]+\.[A-Za-z]{2,63})(?![A-Za-z0-9.-])"
)

PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----"
)
AWS_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")
GITHUB_TOKEN_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,255}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{22,255}\b"
)
GITLAB_TOKEN_RE = re.compile(r"\bglpat-[A-Za-z0-9_-]{20,255}\b")
SLACK_TOKEN_RE = re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,255}\b")
ANTHROPIC_TOKEN_RE = re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,255}\b")
OPENAI_TOKEN_RE = re.compile(r"\bsk-(?!ant-)(?:proj-)?[A-Za-z0-9_-]{20,255}\b")
GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")
STRIPE_KEY_RE = re.compile(r"\b[rs]k_(?:live|test)_[0-9A-Za-z]{16,255}\b")
JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{10,2048}\.[A-Za-z0-9_-]{10,2048}\.[A-Za-z0-9_-]{10,2048}\b"
)
URL_USERINFO_RE = re.compile(
    r"(?i)\b[a-z][a-z0-9+.-]{1,31}://[^\s/@:]+:[^\s/@]+@[A-Za-z0-9][A-Za-z0-9.:-]{0,252}"
)

KNOWN_TOKEN_PATTERNS = (
    PRIVATE_KEY_RE,
    AWS_ACCESS_KEY_RE,
    GITHUB_TOKEN_RE,
    GITLAB_TOKEN_RE,
    SLACK_TOKEN_RE,
    ANTHROPIC_TOKEN_RE,
    OPENAI_TOKEN_RE,
    GOOGLE_API_KEY_RE,
    STRIPE_KEY_RE,
    JWT_RE,
    URL_USERINFO_RE,
)

SECRET_ASSIGNMENT_RE = re.compile(
    r"""
    (?<![A-Za-z0-9_])
    (?:export\s+)?
    (?P<keyquote>["']?)
    (?P<key>[A-Za-z][A-Za-z0-9_.-]*)
    (?P=keyquote)
    [ \t]*(?:=|:)[ \t]*
    (?:
        (?P<valuequote>["'])(?P<quotedvalue>[^\r\n"']+)(?P=valuequote)
        |
        (?P<barevalue>[^\s"'\],}#]+)
    )
    (?=[\s,)\]};#]|$)
    """,
    re.IGNORECASE | re.VERBOSE | re.MULTILINE,
)

WINDOWS_HOME_PATH_RE = re.compile(
    r"(?i)\b[A-Z]:[\\/]+Users[\\/]+[^\\/\s<>\"|?*]+(?:[\\/]+[^\s<>\"'`|?*]*)?"
)
POSIX_HOME_PATH_RE = re.compile(
    r"(?<![\w.-])/(?:home|Users)/[^/\s<>\"|?*]+(?:/[^\s<>\"'`|?*]*)?"
)

PHONE_RE = re.compile(
    r"(?<!\d)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\d)"
)
SSN_RE = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")

# Small, explicit placeholder allowlist. These are not project-specific identities;
# they cover documentation examples and disposable local test database credentials.
ALLOWED_EMAIL_DOMAINS = frozenset({"example.com", "example.org", "example.net"})
ALLOWED_SECRET_EXACT = frozenset(
    {
        "password",
        "postgres",
        "test",
        "testing",
        "changeme",
        "change-me",
        "change_me",
        "dummy",
        "example",
        "placeholder",
        "redacted",
        "secret",
        "token",
    }
)
ALLOWED_SECRET_MARKERS = (
    "${",
    "<",
    ">",
    "example",
    "placeholder",
    "dummy",
    "redacted",
    "changeme",
    "your-",
    "your_",
    "fake",
    "not-a-real",
    "not_a_real",
    "not-real",
    "not_real",
)
ALLOWED_PATH_USERS = frozenset({"user", "username", "example", "your-user", "youruser"})

SIMPLE_PATTERNS = (
    (CATEGORY_SECRET, "private_key_block", PRIVATE_KEY_RE),
    (CATEGORY_SECRET, "aws_access_key_id", AWS_ACCESS_KEY_RE),
    (CATEGORY_SECRET, "github_token", GITHUB_TOKEN_RE),
    (CATEGORY_SECRET, "gitlab_token", GITLAB_TOKEN_RE),
    (CATEGORY_SECRET, "slack_token", SLACK_TOKEN_RE),
    (CATEGORY_SECRET, "anthropic_token", ANTHROPIC_TOKEN_RE),
    (CATEGORY_SECRET, "openai_token", OPENAI_TOKEN_RE),
    (CATEGORY_SECRET, "google_api_key", GOOGLE_API_KEY_RE),
    (CATEGORY_SECRET, "stripe_key", STRIPE_KEY_RE),
    (CATEGORY_SECRET, "jwt", JWT_RE),
    (CATEGORY_SECRET, "url_userinfo_password", URL_USERINFO_RE),
    (CATEGORY_EMAIL, "email_address", EMAIL_RE),
    (CATEGORY_LOCAL_PATH, "windows_home_path", WINDOWS_HOME_PATH_RE),
    (CATEGORY_LOCAL_PATH, "posix_home_path", POSIX_HOME_PATH_RE),
    (CATEGORY_PERSONAL_DATA, "us_ssn_shaped_number", SSN_RE),
)


@dataclass
class Finding:
    category: str
    detector: str
    scope: str
    path: str
    line: int | None
    column: int | None = None
    masked: str = MASKED
    allowed: bool = False
    commits: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "category": self.category,
            "detector": self.detector,
            "scope": self.scope,
            "path": self.path,
            "line": self.line,
            "column": self.column,
            "masked": self.masked,
            "allowed": self.allowed,
            "commits": list(self.commits),
        }


@dataclass
class ScanReport:
    findings: list[Finding] = field(default_factory=list)
    scanned_tree_files: int = 0
    scanned_commits: int = 0
    scanned_history_entries: int = 0
    scanned_unique_blobs: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def unallowed_findings(self) -> list[Finding]:
        return [finding for finding in self.findings if not finding.allowed]

    @property
    def allowed_findings(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.allowed]

    @property
    def unallowed_count(self) -> int:
        return len(self.unallowed_findings)

    @property
    def allowed_count(self) -> int:
        return len(self.allowed_findings)

    def _counts(self, findings: Iterable[Finding], attr: str) -> dict[str, int]:
        counts = Counter(getattr(finding, attr) for finding in findings)
        return dict(sorted(counts.items()))

    def to_dict(self) -> dict[str, object]:
        unallowed = self.unallowed_findings
        allowed = self.allowed_findings
        commits_with_unallowed = sorted(
            {commit for finding in unallowed for commit in finding.commits}
        )
        return {
            "scanner_version": SCANNER_VERSION,
            "summary": {
                "unallowed_count": len(unallowed),
                "allowed_count": len(allowed),
                "unallowed_by_category": self._counts(unallowed, "category"),
                "allowed_by_category": self._counts(allowed, "category"),
                "unallowed_by_scope": self._counts(unallowed, "scope"),
                "unallowed_by_detector": self._counts(unallowed, "detector"),
                "scanned_tree_files": self.scanned_tree_files,
                "scanned_commits": self.scanned_commits,
                "scanned_history_entries": self.scanned_history_entries,
                "scanned_unique_blobs": self.scanned_unique_blobs,
                "commits_with_unallowed_findings": len(commits_with_unallowed),
                "errors": len(self.errors),
            },
            "commits_with_unallowed_findings": commits_with_unallowed,
            "findings": [finding.to_dict() for finding in self.findings],
            "errors": list(self.errors),
        }


def shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = Counter(value)
    length = len(value)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def strip_wrapping_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def is_example_domain(value: str) -> bool:
    lower = value.lower()
    domain = lower.rsplit("@", 1)[-1]
    return any(
        domain == allowed or domain.endswith("." + allowed)
        for allowed in ALLOWED_EMAIL_DOMAINS
    )


def is_allowlisted(category: str, detector: str, value: str) -> bool:
    stripped = strip_wrapping_quotes(value.strip())
    lower = stripped.lower()
    if category == CATEGORY_EMAIL:
        return is_example_domain(lower)
    if category == CATEGORY_SECRET:
        if lower in ALLOWED_SECRET_EXACT:
            return True
        if any(marker in lower for marker in ALLOWED_SECRET_MARKERS):
            return True
        if detector == "url_userinfo_password" and "example.com" in lower:
            return True
        if detector == "url_userinfo_password":
            userinfo = lower.split("://", 1)[-1].split("@", 1)[0]
            user = userinfo.split(":", 1)[0]
            password = userinfo.split(":", 1)[-1]
            host = lower.split("@", 1)[-1].split(":", 1)[0].split("/", 1)[0]
            if user in {"postgres", "test", "user"} and host in {
                "localhost",
                "127.0.0.1",
                "::1",
                "0.0.0.0",
            }:
                return True
            if password in ALLOWED_SECRET_EXACT or any(
                marker in password for marker in ALLOWED_SECRET_MARKERS
            ):
                return True
    if category == CATEGORY_LOCAL_PATH:
        parts = [part for part in re.split(r"[/\\]+", stripped) if part]
        for index, part in enumerate(parts[:-1]):
            if part.lower() == "users" or part.lower() == "home":
                if index + 1 < len(parts) and parts[index + 1].lower() in ALLOWED_PATH_USERS:
                    return True
    return False


class LineIndex:
    def __init__(self, text: str):
        self.starts = [0]
        self.starts.extend(match.end() for match in re.finditer("\n", text))

    def line_for(self, offset: int) -> int:
        return bisect.bisect_right(self.starts, offset)

    def column_for(self, offset: int) -> int:
        line = self.line_for(offset)
        return offset - self.starts[line - 1] + 1


def make_finding(
    category: str,
    detector: str,
    value: str,
    path: str,
    line: int | None,
    scope: str,
    commit: str | None = None,
    column: int | None = None,
) -> Finding:
    return Finding(
        category=category,
        detector=detector,
        scope=scope,
        path=path,
        line=line,
        column=column,
        allowed=is_allowlisted(category, detector, value),
        commits=[commit] if commit else [],
    )


def contains_known_token(value: str) -> bool:
    return any(pattern.search(value) for pattern in KNOWN_TOKEN_PATTERNS)


def normalized_key_parts(key: str) -> list[str]:
    separated = key.replace(".", "_").replace("-", "_")
    separated = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", separated)
    separated = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", separated)
    return [part for part in separated.lower().split("_") if part]


def is_secret_key_name(key: str) -> bool:
    parts = normalized_key_parts(key)
    if not parts:
        return False
    if parts[-1] in {"apikey", "secret", "token", "password", "passwd", "pwd"}:
        return True
    if len(parts) >= 2 and tuple(parts[-2:]) in {
        ("api", "key"),
        ("access", "key"),
        ("private", "key"),
        ("secret", "key"),
    }:
        return True
    return len(parts) == 1 and parts[0].endswith("apikey")


def is_probably_numeric_literal(value: str) -> bool:
    return bool(re.fullmatch(r"[+-]?(?:\d[\d,]*)(?:\.\d+)?(?:[eE][+-]?\d+)?", value))


def is_dotted_reference(value: str) -> bool:
    return bool(
        re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+",
            value,
        )
    )


PHONE_CONTEXT_WORD_RE = re.compile(
    r"(?i)\b(?:phone(?:_number)?|mobile|telephone|tel|fax|contact)\b"
)


def assignment_detector(value: str) -> str:
    if len(value) >= 20 and shannon_entropy(value) >= 4.0:
        return "high_entropy_secret_assignment"
    return "secret_assignment"


def scan_text(
    text: str,
    path: str,
    scope: str = "tree",
    commit: str | None = None,
) -> list[Finding]:
    findings: list[Finding] = []
    lines = LineIndex(text)

    for category, detector, pattern in SIMPLE_PATTERNS:
        for match in pattern.finditer(text):
            value = match.group(0)
            findings.append(
                make_finding(
                    category,
                    detector,
                    value,
                    path,
                    lines.line_for(match.start()),
                    scope,
                    commit,
                    column=lines.column_for(match.start()),
                )
            )

    for match in PHONE_RE.finditer(text):
        value = match.group(0)
        context = text[max(0, match.start() - 120) : match.start()]
        if not value.startswith(("+", "(")) and not PHONE_CONTEXT_WORD_RE.search(context):
            continue
        findings.append(
            make_finding(
                CATEGORY_PERSONAL_DATA,
                "phone_number",
                value,
                path,
                lines.line_for(match.start()),
                scope,
                commit,
                column=lines.column_for(match.start()),
            )
        )

    for match in SECRET_ASSIGNMENT_RE.finditer(text):
        key = match.group("key")
        value_group = "quotedvalue" if match.group("quotedvalue") is not None else "barevalue"
        value = match.group(value_group) or ""
        if not is_secret_key_name(key) or len(value) < 8:
            continue
        lowered = value.lower()
        if "(" in value or ")" in value:
            continue
        if lowered.startswith(("os.environ", "process.env", "system.getenv", "$")):
            continue
        if is_probably_numeric_literal(value) or is_dotted_reference(value):
            continue
        if contains_known_token(value):
            continue
        findings.append(
            make_finding(
                CATEGORY_SECRET,
                assignment_detector(value),
                value,
                path,
                lines.line_for(match.start(value_group)),
                scope,
                commit,
                column=lines.column_for(match.start(value_group)),
            )
        )

    return findings


def decode_bytes(data: bytes) -> str:
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="ignore")
    return data.decode("utf-8", errors="ignore")


def scan_bytes(
    data: bytes,
    path: str,
    scope: str,
    commit: str | None = None,
) -> list[Finding]:
    return scan_text(decode_bytes(data), path, scope=scope, commit=commit)


class ScanError(RuntimeError):
    pass


def git_bytes(repo: Path, args: Sequence[str]) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        raise ScanError(f"git {' '.join(args)} failed with exit {result.returncode}")
    return result.stdout


def decode_git_output(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def tracked_files(repo: Path) -> list[str]:
    raw = git_bytes(repo, ["ls-files", "-z"])
    return [
        item.decode("utf-8", errors="surrogateescape")
        for item in raw.split(b"\0")
        if item
    ]


def scan_worktree(repo: Path, report: ScanReport) -> None:
    for relpath in tracked_files(repo):
        file_path = repo / relpath
        try:
            data = file_path.read_bytes()
        except OSError as exc:
            report.errors.append(f"tree:{relpath}:unreadable:{type(exc).__name__}")
            continue
        report.scanned_tree_files += 1
        report.findings.extend(scan_bytes(data, relpath, scope="tree"))


def list_commits(repo: Path) -> list[str]:
    raw = decode_git_output(git_bytes(repo, ["rev-list", "--reverse", "--all"]))
    return [line.strip() for line in raw.splitlines() if line.strip()]


def add_identity_finding(
    report: ScanReport,
    commit: str,
    field_name: str,
    value: str,
) -> None:
    stripped = value.strip()
    if not stripped:
        return
    if field_name.endswith("email"):
        full_match = EMAIL_RE.fullmatch(stripped)
        category = CATEGORY_EMAIL if full_match else CATEGORY_PERSONAL_DATA
        detector = field_name if full_match else field_name + "_malformed"
        report.findings.append(
            make_finding(
                category,
                detector,
                stripped,
                "<commit-metadata>",
                None,
                "commit_metadata",
                commit,
            )
        )
    else:
        report.findings.append(
            make_finding(
                CATEGORY_PERSONAL_DATA,
                field_name,
                stripped,
                "<commit-metadata>",
                None,
                "commit_metadata",
                commit,
            )
        )


def scan_commit_metadata(repo: Path, commit: str, report: ScanReport) -> None:
    raw = decode_git_output(
        git_bytes(repo, ["show", "-s", "--format=%an%x1f%ae%x1f%cn%x1f%ce%x1f%B", commit])
    )
    parts = raw.split("\x1f", 4)
    if len(parts) != 5:
        report.errors.append(f"history:{commit}:metadata-parse-error")
        return
    author_name, author_email, committer_name, committer_email, message = parts
    add_identity_finding(report, commit, "commit_author_name", author_name)
    add_identity_finding(report, commit, "commit_author_email", author_email)
    add_identity_finding(report, commit, "commit_committer_name", committer_name)
    add_identity_finding(report, commit, "commit_committer_email", committer_email)
    report.findings.extend(
        scan_text(
            message,
            "<commit-message>",
            scope="commit_message",
            commit=commit,
        )
    )


class CatFileBatch:
    def __init__(self, repo: Path):
        self.process = subprocess.Popen(
            ["git", "-C", str(repo), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def read_blob(self, object_id: str) -> bytes:
        if self.process.stdin is None or self.process.stdout is None:
            raise ScanError("git cat-file batch process is not available")
        self.process.stdin.write(object_id.encode("ascii") + b"\n")
        self.process.stdin.flush()
        header = self.process.stdout.readline()
        parts = header.split()
        if len(parts) < 3 or parts[1] != b"blob":
            raise ScanError(f"git cat-file could not read blob {object_id}")
        size = int(parts[2])
        data = self.process.stdout.read(size)
        if len(data) != size:
            raise ScanError(f"git cat-file truncated blob {object_id}")
        self.process.stdout.read(1)
        return data

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        self.process.wait(timeout=10)

    def __enter__(self) -> "CatFileBatch":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


def parse_ls_tree(raw: bytes) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        try:
            meta, path_bytes = item.split(b"\t", 1)
            meta_parts = meta.split()
            if len(meta_parts) < 3 or meta_parts[1] != b"blob":
                continue
            object_id = meta_parts[2].decode("ascii")
            path = path_bytes.decode("utf-8", errors="surrogateescape")
        except (ValueError, UnicodeDecodeError):
            continue
        entries.append((object_id, path))
    return entries


def scan_history_content(repo: Path, commits: Sequence[str], report: ScanReport) -> None:
    blob_cache: dict[str, list[Finding]] = {}
    aggregated: dict[tuple[str, str, str, str, int | None, int | None], Finding] = {}
    order: list[tuple[str, str, str, str, int | None, int | None]] = []

    with CatFileBatch(repo) as cat_file:
        for commit in commits:
            entries = parse_ls_tree(git_bytes(repo, ["ls-tree", "-r", "-z", commit]))
            report.scanned_history_entries += len(entries)
            for object_id, path in entries:
                if object_id not in blob_cache:
                    data = cat_file.read_blob(object_id)
                    blob_cache[object_id] = scan_bytes(
                        data,
                        "<history-blob>",
                        scope="history_content",
                    )
                for template in blob_cache[object_id]:
                    key = (
                        object_id,
                        path,
                        template.category,
                        template.detector,
                        template.line,
                        template.column,
                    )
                    if key not in aggregated:
                        aggregated[key] = Finding(
                            category=template.category,
                            detector=template.detector,
                            scope="history_content",
                            path=path,
                            line=template.line,
                            column=template.column,
                            allowed=template.allowed,
                            commits=[],
                        )
                        order.append(key)
                    if commit not in aggregated[key].commits:
                        aggregated[key].commits.append(commit)

    report.scanned_unique_blobs = len(blob_cache)
    report.findings.extend(aggregated[key] for key in order)


def scan_repository(
    repo: str | Path,
    include_tree: bool = True,
    include_history: bool = True,
) -> ScanReport:
    repo_path = Path(repo)
    report = ScanReport()
    if include_tree:
        scan_worktree(repo_path, report)
    if include_history:
        commits = list_commits(repo_path)
        report.scanned_commits = len(commits)
        for commit in commits:
            scan_commit_metadata(repo_path, commit, report)
        scan_history_content(repo_path, commits, report)
    return report


def write_json_report(report: ScanReport, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def display_output_path(output: Path) -> str:
    try:
        return output.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except (OSError, ValueError):
        return output.name or "<output>"


def print_summary(report: ScanReport, output: Path | None) -> None:
    summary = report.to_dict()["summary"]
    print(
        "scan complete: "
        f"{summary['unallowed_count']} unallowed finding(s), "
        f"{summary['allowed_count']} allowlisted finding(s)"
    )
    print("unallowed by category:")
    for category, count in summary["unallowed_by_category"].items():
        print(f"  {category}: {count}")
    print("unallowed by scope:")
    for scope, count in summary["unallowed_by_scope"].items():
        print(f"  {scope}: {count}")
    if output is not None:
        print(f"json report written: {display_output_path(output)}")
    if report.errors:
        print(f"scan errors: {len(report.errors)}", file=sys.stderr)


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only scanner for secrets, emails, local paths, and personal data."
    )
    parser.add_argument("--repo", default=".", help="repository path (default: current directory)")
    parser.add_argument("--output", help="write a masked JSON report to this path")
    parser.add_argument("--no-tree", action="store_true", help="skip tracked files in the working tree")
    parser.add_argument("--no-history", action="store_true", help="skip git history")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        report = scan_repository(
            Path(args.repo),
            include_tree=not args.no_tree,
            include_history=not args.no_history,
        )
    except (ScanError, OSError) as exc:
        print(f"scan failed: {type(exc).__name__}", file=sys.stderr)
        return 2

    output = Path(args.output) if args.output else None
    if output is not None:
        try:
            write_json_report(report, output)
        except OSError:
            print("scan failed: could not write output report", file=sys.stderr)
            return 2
    print_summary(report, output)
    if report.errors:
        return 2
    return 1 if report.unallowed_count else 0


if __name__ == "__main__":
    raise SystemExit(main())
