"""PR staging backends: LocalGitPRBackend (autonomous Git repos) and GitHubPRBackend."""

from __future__ import annotations

import base64
import datetime as dt
import fcntl
import json
import os
import posixpath
import re
import subprocess
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import quote

import httpx

VALID_LEVELS: tuple[int, ...] = (1, 2, 3)

ENTITY_DIR_MAP: dict[str, str] = {
    "personne": "personnes",
    "organisation": "organisations",
    "evenement": "evenements",
    "projet": "projets",
    "reunion": "reunions",
    "decision": "decisions",
    "contribution": "contributions",
    "note": "notes",
}

DEFAULT_REPO_NAMES: dict[int, str] = {
    1: "brain-n1",
    2: "brain-n2",
    3: "brain-n3",
}

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_GH_PR_ID_RE = re.compile(r"^n([123])-(\d+)$")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_level(level: int) -> int:
    if isinstance(level, bool) or not isinstance(level, int) or level not in VALID_LEVELS:
        raise ValueError(f"Invalid level {level!r}; expected 1, 2, or 3.")
    return level


def _validate_relative_target_path(target_path: str) -> str:
    if not target_path or "\0" in target_path or "\\" in target_path:
        raise ValueError(f"Invalid target_path {target_path!r}.")
    if target_path.startswith("/"):
        raise ValueError(f"target_path must be relative: {target_path!r}.")
    normalized = posixpath.normpath(target_path)
    if normalized in ("", ".") or normalized.startswith("../") or normalized == "..":
        raise ValueError(f"target_path escapes repository root: {target_path!r}.")
    if any(part == ".." or part == ".git" for part in normalized.split("/")):
        raise ValueError(f"target_path contains forbidden segment: {target_path!r}.")
    return normalized


def _validate_branch_name(branch: str) -> str:
    if (
        not branch
        or branch.startswith("-")
        or ".." in branch
        or branch.endswith(("/", ".lock"))
        or not _SAFE_BRANCH_RE.match(branch)
    ):
        raise ValueError(f"Invalid Git branch name: {branch!r}.")
    return branch


def _validate_pr_id(pr_id: str) -> str:
    if not pr_id or not _SAFE_ID_RE.match(pr_id):
        raise ValueError(f"Invalid PR identifier: {pr_id!r}.")
    return pr_id


@dataclass(frozen=True)
class PullRequestResult:
    """Normalized metadata returned when a proposal pull request is opened."""

    pr_id: str
    level: int
    repo_name: str
    branch: str
    target_path: str
    entity_id: str
    entity_type: str
    url: str
    status: str
    created_at: str
    author: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return asdict(self)


class PRStagingBackend(Protocol):
    """Protocol implemented by local Git and GitHub REST PR staging backends."""

    def create_proposal_pr(
        self,
        level: int,
        branch: str,
        target_path: str,
        content: str,
        entity_id: str,
        entity_type: str,
        title: str,
        body: str,
        author: str,
    ) -> PullRequestResult: ...

    def list_prs(self, level: int | None = None) -> list[dict[str, Any]]: ...

    def decide_pr(
        self,
        pr_id: str,
        decision: Literal["merged", "rejected"],
        reviewer: str,
    ) -> dict[str, Any]: ...


class LocalGitPRBackend:
    """Autonomous staging backend backed by local Git repos (`brain-n1..3`) and JSON PR files."""

    def __init__(
        self,
        staging_root: Path | str,
        repo_names: Mapping[int, str] | None = None,
    ) -> None:
        self.staging_root = Path(staging_root)
        self.repo_names: dict[int, str] = (
            dict(DEFAULT_REPO_NAMES) if repo_names is None else dict(repo_names)
        )
        for lvl in VALID_LEVELS:
            if lvl not in self.repo_names or not _SAFE_ID_RE.match(self.repo_names[lvl]):
                raise ValueError(f"Invalid or missing repo name for level {lvl}.")
        self.prs_dir = self.staging_root / "prs"
        self._lock = threading.Lock()
        self.staging_root.mkdir(parents=True, exist_ok=True)
        self.prs_dir.mkdir(parents=True, exist_ok=True)
        for lvl in VALID_LEVELS:
            with self._lock, self._repo_lock(lvl):
                self._ensure_repo_unlocked(lvl)

    @contextmanager
    def _file_lock(self, lock_name: str) -> Iterator[None]:
        lock_path = self.staging_root / lock_name
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _repo_lock(self, level: int) -> Any:
        valid_lvl = _validate_level(level)
        return self._file_lock(f".{self.repo_names[valid_lvl]}.lock")

    def _prs_lock(self) -> Any:
        return self._file_lock(".prs.lock")

    def repo_path(self, level: int) -> Path:
        """Return the filesystem path of the local Git repo for `level`."""
        valid_lvl = _validate_level(level)
        return self.staging_root / self.repo_names[valid_lvl]

    def _run_git(self, repo_dir: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            "user.name=Company Brain Proposer",
            "-c",
            "user.email=brain-proposer@asso.local",
            "-c",
            "commit.gpgsign=false",
            *args,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if check and result.returncode != 0:
            stderr = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(f"Git command failed ({' '.join(args)}): {stderr}")
        return result

    def _ensure_repo_unlocked(self, level: int) -> Path:
        repo_dir = self.repo_path(level)
        repo_dir.mkdir(parents=True, exist_ok=True)
        if not (repo_dir / ".git").is_dir():
            self._run_git(repo_dir, ["init", "-b", "main"])
            self._run_git(repo_dir, ["config", "user.name", "Company Brain Proposer"])
            self._run_git(repo_dir, ["config", "user.email", "brain-proposer@asso.local"])
            self._run_git(repo_dir, ["config", "commit.gpgsign", "false"])
            readme = repo_dir / "README.md"
            readme.write_text(
                f"# {self.repo_names[level]}\n\n"
                f"Dépôt de contenu Company Brain — niveau {level}.\n",
                encoding="utf-8",
            )
            self._run_git(repo_dir, ["add", "--", "README.md"])
            self._run_git(repo_dir, ["commit", "-m", f"chore: initialize {self.repo_names[level]}"])
        else:
            # Ensure local commit identity exists even inside minimal container environments.
            name_check = self._run_git(repo_dir, ["config", "--local", "--get", "user.name"], check=False)
            if name_check.returncode != 0 or not name_check.stdout.strip():
                self._run_git(repo_dir, ["config", "user.name", "Company Brain Proposer"])
            email_check = self._run_git(repo_dir, ["config", "--local", "--get", "user.email"], check=False)
            if email_check.returncode != 0 or not email_check.stdout.strip():
                self._run_git(repo_dir, ["config", "user.email", "brain-proposer@asso.local"])
            self._run_git(repo_dir, ["config", "commit.gpgsign", "false"])
        return repo_dir

    def _ensure_repo(self, level: int) -> Path:
        with self._lock, self._repo_lock(level):
            return self._ensure_repo_unlocked(level)

    def _write_pr_metadata_unlocked(self, pr_id: str, record: dict[str, Any]) -> Path:
        self.prs_dir.mkdir(parents=True, exist_ok=True)
        target = self.prs_dir / f"{pr_id}.json"
        tmp_path = self.prs_dir / f".{pr_id}.{uuid.uuid4().hex}.tmp"
        tmp_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, target)
        return target

    def create_proposal_pr(
        self,
        level: int,
        branch: str,
        target_path: str,
        content: str,
        entity_id: str,
        entity_type: str,
        title: str,
        body: str,
        author: str,
    ) -> PullRequestResult:
        """Create a branch from `main`, commit the Markdown file, and switch back to `main`."""
        valid_lvl = _validate_level(level)
        safe_branch = _validate_branch_name(branch)
        safe_rel_path = _validate_relative_target_path(target_path)
        repo_name = self.repo_names[valid_lvl]
        pr_id = f"n{valid_lvl}-{uuid.uuid4().hex[:8]}"
        created_at = _utc_now_iso()
        url = f"local://{repo_name}/pulls/{pr_id}"

        with self._lock, self._repo_lock(valid_lvl):
            repo_dir = self._ensure_repo_unlocked(valid_lvl)
            self._run_git(repo_dir, ["checkout", "main"])

            ref_check = self._run_git(
                repo_dir,
                ["show-ref", "--verify", "--quiet", f"refs/heads/{safe_branch}"],
                check=False,
            )
            if ref_check.returncode == 0:
                raise ValueError(f"Branch already exists in {repo_name}: {safe_branch!r}.")

            resolved_root = repo_dir.resolve()
            dest = (resolved_root / safe_rel_path).resolve()
            if not dest.is_relative_to(resolved_root):
                raise ValueError(f"target_path escapes repository root: {target_path!r}.")

            self._run_git(repo_dir, ["checkout", "-b", safe_branch, "main"])
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
                self._run_git(repo_dir, ["add", "--", safe_rel_path])
                self._run_git(repo_dir, ["commit", "-m", title.strip() or f"propose: {entity_id}"])
            except Exception:
                self._run_git(repo_dir, ["reset", "--hard", "HEAD"], check=False)
                self._run_git(repo_dir, ["checkout", "main"], check=False)
                self._run_git(repo_dir, ["branch", "-D", safe_branch], check=False)
                raise
            finally:
                self._run_git(repo_dir, ["checkout", "main"], check=False)

            record: dict[str, Any] = {
                "pr_id": pr_id,
                "level": valid_lvl,
                "repo_name": repo_name,
                "repo_path": str(repo_dir),
                "branch": safe_branch,
                "target_path": safe_rel_path,
                "entity_id": entity_id,
                "entity_type": entity_type,
                "title": title,
                "body": body,
                "url": url,
                "status": "open",
                "created_at": created_at,
                "author": author,
                "decided_at": None,
                "reviewer": None,
            }
            with self._prs_lock():
                self._write_pr_metadata_unlocked(pr_id, record)

        return PullRequestResult(
            pr_id=pr_id,
            level=valid_lvl,
            repo_name=repo_name,
            branch=safe_branch,
            target_path=safe_rel_path,
            entity_id=entity_id,
            entity_type=entity_type,
            url=url,
            status="open",
            created_at=created_at,
            author=author,
        )

    def list_prs(self, level: int | None = None) -> list[dict[str, Any]]:
        """List stored PR metadata records, optionally filtered by security level."""
        target_level = _validate_level(level) if level is not None else None
        records: list[dict[str, Any]] = []
        with self._prs_lock():
            if not self.prs_dir.is_dir():
                return records
            for pr_file in sorted(self.prs_dir.glob("*.json")):
                try:
                    data = json.loads(pr_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                if target_level is not None and data.get("level") != target_level:
                    continue
                records.append(data)
        records.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("pr_id") or "")))
        return records

    def decide_pr(
        self,
        pr_id: str,
        decision: Literal["merged", "rejected"],
        reviewer: str,
    ) -> dict[str, Any]:
        """Merge a PR branch into `main` (`merged`) or close/delete it (`rejected`)."""
        safe_pr_id = _validate_pr_id(pr_id)
        if decision not in ("merged", "rejected"):
            raise ValueError(f"Invalid decision {decision!r}; expected 'merged' or 'rejected'.")
        clean_reviewer = reviewer.strip()
        if not clean_reviewer:
            raise ValueError("reviewer must be non-empty.")

        pr_file = self.prs_dir / f"{safe_pr_id}.json"
        with self._lock:
            # Read level under `.prs.lock` first, then lock in canonical order: repo -> prs.
            with self._prs_lock():
                if not pr_file.is_file():
                    raise FileNotFoundError(f"PR metadata not found: {safe_pr_id!r}.")
                initial_record: dict[str, Any] = json.loads(pr_file.read_text(encoding="utf-8"))
                if initial_record.get("status") != "open":
                    raise ValueError(f"PR {safe_pr_id!r} is already {initial_record.get('status')!r}.")
                valid_lvl = _validate_level(int(initial_record["level"]))

            with self._repo_lock(valid_lvl), self._prs_lock():
                if not pr_file.is_file():
                    raise FileNotFoundError(f"PR metadata not found: {safe_pr_id!r}.")
                record: dict[str, Any] = json.loads(pr_file.read_text(encoding="utf-8"))
                if record.get("status") != "open":
                    raise ValueError(f"PR {safe_pr_id!r} is already {record.get('status')!r}.")

                safe_branch = _validate_branch_name(str(record["branch"]))
                repo_dir = self._ensure_repo_unlocked(valid_lvl)
                self._run_git(repo_dir, ["checkout", "main"])

                if decision == "merged":
                    merge_msg = (
                        f"merge: {safe_pr_id} ({record.get('entity_id', '')}) "
                        f"approved by {clean_reviewer}"
                    )
                    merge_res = self._run_git(
                        repo_dir,
                        ["merge", "--no-ff", "--no-edit", "-m", merge_msg, safe_branch],
                        check=False,
                    )
                    if merge_res.returncode != 0:
                        self._run_git(repo_dir, ["merge", "--abort"], check=False)
                        detail = merge_res.stderr.strip() or merge_res.stdout.strip()
                        raise RuntimeError(f"Failed to merge PR {safe_pr_id!r}: {detail}")
                else:
                    ref_check = self._run_git(
                        repo_dir,
                        ["show-ref", "--verify", "--quiet", f"refs/heads/{safe_branch}"],
                        check=False,
                    )
                    if ref_check.returncode == 0:
                        self._run_git(repo_dir, ["branch", "-D", safe_branch])

                record["status"] = decision
                record["decided_at"] = _utc_now_iso()
                record["reviewer"] = clean_reviewer
                record["repo_path"] = str(repo_dir)
                self._write_pr_metadata_unlocked(safe_pr_id, record)
                return record


class GitHubPRBackend:
    """GitHub REST API staging backend for `brain-n1`, `brain-n2`, and `brain-n3`."""

    def __init__(
        self,
        token: str,
        org_or_owner: str,
        repo_names: Mapping[int, str] | None = None,
        *,
        base_branch: str = "main",
        api_base_url: str = "https://api.github.com",
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        if not token.strip():
            raise ValueError("GitHub token must be non-empty.")
        clean_owner = org_or_owner.strip()
        if not clean_owner or not _SAFE_ID_RE.match(clean_owner):
            raise ValueError(f"Invalid GitHub org_or_owner: {org_or_owner!r}.")
        self._token = token
        self.org_or_owner = clean_owner
        self.repo_names: dict[int, str] = (
            dict(DEFAULT_REPO_NAMES) if repo_names is None else dict(repo_names)
        )
        for lvl in VALID_LEVELS:
            if lvl not in self.repo_names or not _SAFE_ID_RE.match(self.repo_names[lvl]):
                raise ValueError(f"Invalid or missing repo name for level {lvl}.")
        self.base_branch = _validate_branch_name(base_branch)
        self.api_base_url = api_base_url.rstrip("/")
        self._transport = transport
        self.timeout_seconds = timeout_seconds

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.api_base_url,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "company-brain-for-asso",
            },
            timeout=self.timeout_seconds,
            transport=self._transport,
        )

    def _raise_for_github_error(self, response: httpx.Response, *, action: str) -> None:
        if response.is_success:
            return
        detail = ""
        try:
            payload = response.json()
            if isinstance(payload, dict) and isinstance(payload.get("message"), str):
                detail = f": {payload['message'][:200]}"
        except ValueError:
            pass
        raise RuntimeError(f"GitHub API error during {action} (HTTP {response.status_code}){detail}")

    def create_proposal_pr(
        self,
        level: int,
        branch: str,
        target_path: str,
        content: str,
        entity_id: str,
        entity_type: str,
        title: str,
        body: str,
        author: str,
    ) -> PullRequestResult:
        """Open a GitHub pull request by branching from `base_branch` and committing the file."""
        valid_lvl = _validate_level(level)
        safe_branch = _validate_branch_name(branch)
        safe_rel_path = _validate_relative_target_path(target_path)
        repo = self.repo_names[valid_lvl]
        owner = self.org_or_owner
        quoted_path = quote(safe_rel_path, safe="/")
        encoded_content = base64.b64encode(content.encode("utf-8")).decode("ascii")

        with self._client() as client:
            ref_resp = client.get(f"/repos/{owner}/{repo}/git/ref/heads/{self.base_branch}")
            self._raise_for_github_error(ref_resp, action="get base ref")
            base_sha = ref_resp.json()["object"]["sha"]

            create_ref_resp = client.post(
                f"/repos/{owner}/{repo}/git/refs",
                json={"ref": f"refs/heads/{safe_branch}", "sha": base_sha},
            )
            self._raise_for_github_error(create_ref_resp, action="create branch ref")

            commit_payload: dict[str, Any] = {
                "message": title.strip() or f"propose: {entity_id}",
                "content": encoded_content,
                "branch": safe_branch,
            }
            put_resp = client.put(
                f"/repos/{owner}/{repo}/contents/{quoted_path}",
                json=commit_payload,
            )
            # If updating an existing facet on GitHub, fetch its blob SHA once and retry.
            if put_resp.status_code == 422 and "sha" in put_resp.text.lower():
                existing_resp = client.get(
                    f"/repos/{owner}/{repo}/contents/{quoted_path}",
                    params={"ref": safe_branch},
                )
                if existing_resp.is_success:
                    existing_sha = existing_resp.json().get("sha")
                    if isinstance(existing_sha, str) and existing_sha:
                        commit_payload["sha"] = existing_sha
                        put_resp = client.put(
                            f"/repos/{owner}/{repo}/contents/{quoted_path}",
                            json=commit_payload,
                        )
            self._raise_for_github_error(put_resp, action="commit proposal file")

            pr_resp = client.post(
                f"/repos/{owner}/{repo}/pulls",
                json={
                    "title": title.strip() or f"propose: {entity_id}",
                    "head": safe_branch,
                    "base": self.base_branch,
                    "body": body,
                },
            )
            self._raise_for_github_error(pr_resp, action="open pull request")
            pr_data = pr_resp.json()

        pr_number = pr_data["number"]
        pr_id = f"n{valid_lvl}-{pr_number}"
        url = str(pr_data.get("html_url") or "")
        created_at = str(pr_data.get("created_at") or _utc_now_iso())

        return PullRequestResult(
            pr_id=pr_id,
            level=valid_lvl,
            repo_name=repo,
            branch=safe_branch,
            target_path=safe_rel_path,
            entity_id=entity_id,
            entity_type=entity_type,
            url=url,
            status="open",
            created_at=created_at,
            author=author,
        )

    def list_prs(self, level: int | None = None) -> list[dict[str, Any]]:
        """List pull requests from GitHub REST API for one or all configured level repos."""
        levels = (_validate_level(level),) if level is not None else VALID_LEVELS
        owner = self.org_or_owner
        records: list[dict[str, Any]] = []

        with self._client() as client:
            for lvl in levels:
                repo = self.repo_names[lvl]
                resp = client.get(
                    f"/repos/{owner}/{repo}/pulls",
                    params={"state": "all", "per_page": 100},
                )
                self._raise_for_github_error(resp, action=f"list pulls for {repo}")
                for item in resp.json():
                    merged_at = item.get("merged_at")
                    closed_at = item.get("closed_at")
                    if merged_at:
                        status = "merged"
                    elif item.get("state") == "open":
                        status = "open"
                    else:
                        status = "rejected"
                    user = item.get("user") if isinstance(item.get("user"), dict) else {}
                    head = item.get("head") if isinstance(item.get("head"), dict) else {}
                    records.append(
                        {
                            "pr_id": f"n{lvl}-{item['number']}",
                            "level": lvl,
                            "repo_name": repo,
                            "branch": head.get("ref", ""),
                            "url": item.get("html_url", ""),
                            "title": item.get("title", ""),
                            "status": status,
                            "created_at": item.get("created_at"),
                            "decided_at": merged_at or closed_at,
                            "author": user.get("login", ""),
                        }
                    )

        records.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("pr_id") or "")))
        return records

    def decide_pr(
        self,
        pr_id: str,
        decision: Literal["merged", "rejected"],
        reviewer: str,
    ) -> dict[str, Any]:
        """Merge or close a GitHub pull request identified as `n{level}-{number}`."""
        match = _GH_PR_ID_RE.match(pr_id)
        if not match:
            raise ValueError(f"Invalid GitHub pr_id {pr_id!r}; expected format 'n<1|2|3>-<number>'.")
        if decision not in ("merged", "rejected"):
            raise ValueError(f"Invalid decision {decision!r}; expected 'merged' or 'rejected'.")
        clean_reviewer = reviewer.strip()
        if not clean_reviewer:
            raise ValueError("reviewer must be non-empty.")

        lvl = int(match.group(1))
        number = int(match.group(2))
        repo = self.repo_names[lvl]
        owner = self.org_or_owner

        with self._client() as client:
            if decision == "merged":
                resp = client.put(
                    f"/repos/{owner}/{repo}/pulls/{number}/merge",
                    json={
                        "merge_method": "merge",
                        "commit_message": f"Approved by {clean_reviewer}",
                    },
                )
                self._raise_for_github_error(resp, action=f"merge PR #{number} in {repo}")
            else:
                resp = client.patch(
                    f"/repos/{owner}/{repo}/pulls/{number}",
                    json={"state": "closed"},
                )
                self._raise_for_github_error(resp, action=f"close PR #{number} in {repo}")

        return {
            "pr_id": pr_id,
            "level": lvl,
            "repo_name": repo,
            "status": decision,
            "reviewer": clean_reviewer,
            "decided_at": _utc_now_iso(),
        }
