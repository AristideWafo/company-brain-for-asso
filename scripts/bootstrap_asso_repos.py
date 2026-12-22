#!/usr/bin/env python3
"""Bootstrap private GitHub content repos (`brain-n1..3`), nested teams, CI, and branch rules.

Defaults to safe `--dry-run`. Pass `--apply` to execute commands using the authenticated `gh` CLI.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ENGINE_REPO = "AristideWafo/company-brain-for-asso"
DEFAULT_VALIDATOR_REF = "v1.0.0"
DEFAULT_REPO_PREFIX = "brain"
REQUIRED_VALIDATE_CHECK = "validate / Validate YAML Schema, Links, Level Coherence & RGPD"

_SAFE_ORG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_SAFE_FULL_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")
_SAFE_DOMAINS_RE = re.compile(r"\A[A-Za-z0-9., -]*\Z")

_LEVEL_DESCRIPTIONS: dict[int, str] = {
    1: "Company Brain — Niveau 1 (Membres / alumni : infos publiques, événements, partenaires annoncés)",
    2: "Company Brain — Niveau 2 (Leaders : logistique, organisation opérationnelle, comptes-rendus de pôles)",
    3: "Company Brain — Niveau 3 (Exécutif : décisions stratégiques, budgets, contributions, sujets sensibles)",
}

_TEAM_DESCRIPTIONS: dict[int, str] = {
    1: "Accès niveau 1 (brain-n1) — tous les membres et alumni",
    2: "Accès niveau 2 (hérite de niveau-1 + brain-n2) — responsables de pôles",
    3: "Accès niveau 3 (hérite de niveau-2 + brain-n3) — bureau exécutif restreint",
}


@dataclass(frozen=True)
class BootstrapCommand:
    """Single `gh` command planned for bootstrapping an association GitHub organization."""

    step: str
    args: tuple[str, ...]
    parent_team_level: int | None = None
    captures_team_level: int | None = None

    def render_shell(self) -> str:
        """Render a safely quoted shell representation for dry-run preview."""
        return " ".join(shlex.quote(arg) for arg in self.args)


def generate_caller_workflow(
    level: int,
    *,
    engine_repo: str = DEFAULT_ENGINE_REPO,
    validator_ref: str = DEFAULT_VALIDATOR_REF,
    allowed_email_domains: str = "",
) -> str:
    """Generate `.github/workflows/validate-content.yml` caller YAML for `brain-n{level}`."""
    if level not in (1, 2, 3):
        raise ValueError(f"Invalid level {level!r}; expected 1, 2, or 3.")
    if not _SAFE_FULL_REPO_RE.match(engine_repo):
        raise ValueError(f"Invalid engine_repo {engine_repo!r}.")
    if not _SAFE_REF_RE.match(validator_ref):
        raise ValueError(f"Invalid validator_ref {validator_ref!r}.")
    if not _SAFE_DOMAINS_RE.match(allowed_email_domains):
        raise ValueError(
            "Invalid allowed_email_domains; only letters, digits, dots, commas, spaces, and hyphens are allowed."
        )

    extra_with = ""
    if allowed_email_domains.strip():
        domains = allowed_email_domains.strip()
        extra_with = f'\n      allowed_email_domains: "{domains}"'

    return (
        f"name: Brain Content Validation (Niveau {level})\n"
        "\n"
        "on:\n"
        "  pull_request:\n"
        "  push:\n"
        "    branches: [main]\n"
        "  schedule:\n"
        '    - cron: "0 6 * * *"\n'
        "\n"
        "permissions:\n"
        "  contents: read\n"
        "  pull-requests: write\n"
        "\n"
        "jobs:\n"
        "  validate:\n"
        f"    uses: {engine_repo}/.github/workflows/validate-content.yml@{validator_ref}\n"
        "    with:\n"
        f"      level: {level}\n"
        '      content_dir: "."\n'
        f'      validator_ref: "{validator_ref}"\n'
        f"      enable_stale_close: true{extra_with}\n"
    )


def build_branch_protection_payload() -> dict[str, object]:
    """Return GitHub branch protection JSON requiring 1 human PR review + passing CI check."""
    return {
        "required_status_checks": {
            "strict": True,
            "contexts": [REQUIRED_VALIDATE_CHECK],
        },
        "enforce_admins": True,
        "required_pull_request_reviews": {
            "dismiss_stale_reviews": True,
            "require_code_owner_reviews": False,
            "required_approving_review_count": 1,
        },
        "restrictions": None,
        "allow_force_pushes": False,
        "allow_deletions": False,
    }


def build_bootstrap_plan(
    org: str,
    *,
    repo_prefix: str = DEFAULT_REPO_PREFIX,
    engine_repo: str = DEFAULT_ENGINE_REPO,
    validator_ref: str = DEFAULT_VALIDATOR_REF,
    allowed_email_domains: str = "",
) -> list[BootstrapCommand]:
    """Build the ordered list of `gh` CLI commands to initialize an association org."""
    clean_org = org.strip()
    if not _SAFE_ORG_RE.match(clean_org):
        raise ValueError(f"Invalid GitHub organization slug: {org!r}.")
    clean_prefix = repo_prefix.strip()
    if not _SAFE_REPO_RE.match(clean_prefix):
        raise ValueError(f"Invalid repo_prefix: {repo_prefix!r}.")

    repos = {lvl: f"{clean_prefix}-n{lvl}" for lvl in (1, 2, 3)}
    commands: list[BootstrapCommand] = []

    # 1. Create private repositories brain-n1, brain-n2, brain-n3
    for lvl in (1, 2, 3):
        repo = repos[lvl]
        commands.append(
            BootstrapCommand(
                step=f"create-repo-n{lvl}",
                args=(
                    "gh",
                    "repo",
                    "create",
                    f"{clean_org}/{repo}",
                    "--private",
                    "--description",
                    _LEVEL_DESCRIPTIONS[lvl],
                    "--add-readme",
                ),
            )
        )

    # 2. Create nested teams: niveau-1 (parent) <- niveau-2 <- niveau-3
    # In GitHub Organizations, child teams inherit parent repository permissions.
    for lvl in (1, 2, 3):
        parent_lvl = lvl - 1 if lvl > 1 else None
        team_args: list[str] = [
            "gh",
            "api",
            "--method",
            "POST",
            f"orgs/{clean_org}/teams",
            "-f",
            f"name=niveau-{lvl}",
            "-f",
            f"description={_TEAM_DESCRIPTIONS[lvl]}",
            "-f",
            "privacy=closed",
        ]
        if parent_lvl is not None:
            team_args.extend(["-F", f"parent_team_id=<NIVEAU_{parent_lvl}_TEAM_ID>"])
        commands.append(
            BootstrapCommand(
                step=f"create-team-niveau-{lvl}",
                args=tuple(team_args),
                parent_team_level=parent_lvl,
                captures_team_level=lvl,
            )
        )

    # 3. Assign each team to its corresponding level repo (`push` allows PR branches; main is protected)
    for lvl in (1, 2, 3):
        repo = repos[lvl]
        commands.append(
            BootstrapCommand(
                step=f"grant-team-niveau-{lvl}-repo",
                args=(
                    "gh",
                    "api",
                    "--method",
                    "PUT",
                    f"orgs/{clean_org}/teams/niveau-{lvl}/repos/{clean_org}/{repo}",
                    "-f",
                    "permission=push",
                ),
            )
        )

    # 4. Install caller workflow `.github/workflows/validate-content.yml` in each repo
    for lvl in (1, 2, 3):
        repo = repos[lvl]
        wf_yaml = generate_caller_workflow(
            lvl,
            engine_repo=engine_repo,
            validator_ref=validator_ref,
            allowed_email_domains=allowed_email_domains,
        )
        encoded = base64.b64encode(wf_yaml.encode("utf-8")).decode("ascii")
        commands.append(
            BootstrapCommand(
                step=f"install-workflow-n{lvl}",
                args=(
                    "gh",
                    "api",
                    "--method",
                    "PUT",
                    f"repos/{clean_org}/{repo}/contents/.github/workflows/validate-content.yml",
                    "-f",
                    f"message=ci: install Company Brain validator workflow (niveau {lvl})",
                    "-f",
                    f"content={encoded}",
                    "-f",
                    "branch=main",
                ),
            )
        )

    # 5. Enforce branch protection on `main` (1 human PR review + passing `validate` status check)
    for lvl in (1, 2, 3):
        repo = repos[lvl]
        commands.append(
            BootstrapCommand(
                step=f"protect-main-n{lvl}",
                args=(
                    "gh",
                    "api",
                    "--method",
                    "PUT",
                    f"repos/{clean_org}/{repo}/branches/main/protection",
                    "-H",
                    "Accept: application/vnd.github+json",
                    "--input",
                    "-",
                ),
            )
        )

    return commands


def render_bootstrap_script(
    org: str,
    *,
    repo_prefix: str = DEFAULT_REPO_PREFIX,
    engine_repo: str = DEFAULT_ENGINE_REPO,
    validator_ref: str = DEFAULT_VALIDATOR_REF,
    allowed_email_domains: str = "",
) -> str:
    """Render a human-readable dry-run plan showing every exact `gh` command."""
    commands = build_bootstrap_plan(
        org,
        repo_prefix=repo_prefix,
        engine_repo=engine_repo,
        validator_ref=validator_ref,
        allowed_email_domains=allowed_email_domains,
    )
    protection_json = json.dumps(build_branch_protection_payload(), indent=2)
    lines: list[str] = [
        f"# Company Brain Bootstrap Plan — org={org} (DRY RUN — pass --apply to execute)",
        f"# Engine workflow: {engine_repo}/.github/workflows/validate-content.yml@{validator_ref}",
        "",
    ]
    for cmd in commands:
        lines.append(f"# Step: {cmd.step}")
        if cmd.step.startswith("protect-main-"):
            lines.append(f"{cmd.render_shell()} <<'EOF'\n{protection_json}\nEOF")
        else:
            lines.append(cmd.render_shell())
        lines.append("")
    return "\n".join(lines)


def execute_bootstrap_plan(
    org: str,
    *,
    repo_prefix: str = DEFAULT_REPO_PREFIX,
    engine_repo: str = DEFAULT_ENGINE_REPO,
    validator_ref: str = DEFAULT_VALIDATOR_REF,
    allowed_email_domains: str = "",
) -> None:
    """Execute the bootstrap plan via `gh`, resolving nested GitHub team IDs dynamically."""
    commands = build_bootstrap_plan(
        org,
        repo_prefix=repo_prefix,
        engine_repo=engine_repo,
        validator_ref=validator_ref,
        allowed_email_domains=allowed_email_domains,
    )
    protection_json = json.dumps(build_branch_protection_payload())
    team_ids: dict[int, int] = {}

    for cmd in commands:
        args = list(cmd.args)
        if cmd.parent_team_level is not None:
            parent_id = team_ids.get(cmd.parent_team_level)
            if parent_id is None:
                raise RuntimeError(
                    f"Missing parent team ID for niveau-{cmd.parent_team_level} before {cmd.step}."
                )
            placeholder = f"parent_team_id=<NIVEAU_{cmd.parent_team_level}_TEAM_ID>"
            args = [arg.replace(placeholder, f"parent_team_id={parent_id}") for arg in args]

        stdin_payload = protection_json if cmd.step.startswith("protect-main-") else None
        result = subprocess.run(
            args,
            input=stdin_payload,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Step {cmd.step!r} failed (exit {result.returncode}): "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        if cmd.captures_team_level is not None:
            try:
                created = json.loads(result.stdout)
                team_ids[cmd.captures_team_level] = int(created["id"])
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                raise RuntimeError(
                    f"Could not parse created team ID from response of {cmd.step!r}."
                ) from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bootstrap_asso_repos.py",
        description=(
            "Create private brain-n1/n2/n3 repos, nested niveau-1/2/3 teams, "
            "validator workflows, and main branch protection for an association GitHub org."
        ),
    )
    parser.add_argument("--org", required=True, help="Target GitHub organization slug.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute commands with `gh` (omit for safe --dry-run preview).",
    )
    parser.add_argument(
        "--repo-prefix",
        default=DEFAULT_REPO_PREFIX,
        help="Repository prefix (default: brain -> brain-n1, brain-n2, brain-n3).",
    )
    parser.add_argument(
        "--engine-repo",
        default=DEFAULT_ENGINE_REPO,
        help="Upstream engine GitHub repository hosting validate-content.yml.",
    )
    parser.add_argument(
        "--validator-ref",
        default=DEFAULT_VALIDATOR_REF,
        help="Trusted Git tag/ref for validate-content.yml (default: v1.0.0).",
    )
    parser.add_argument(
        "--allowed-email-domains",
        default="",
        help="Optional comma-separated institutional email domains for RGPD check.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Optional local directory to write generated caller workflow YAML files.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for association GitHub repository bootstrap."""
    args = _build_parser().parse_args(argv)
    try:
        if args.output_dir is not None:
            for lvl in (1, 2, 3):
                wf_path = args.output_dir / f"{args.repo_prefix}-n{lvl}" / ".github" / "workflows" / "validate-content.yml"
                wf_path.parent.mkdir(parents=True, exist_ok=True)
                wf_path.write_text(
                    generate_caller_workflow(
                        lvl,
                        engine_repo=args.engine_repo,
                        validator_ref=args.validator_ref,
                        allowed_email_domains=args.allowed_email_domains,
                    ),
                    encoding="utf-8",
                )

        if args.apply:
            execute_bootstrap_plan(
                args.org,
                repo_prefix=args.repo_prefix,
                engine_repo=args.engine_repo,
                validator_ref=args.validator_ref,
                allowed_email_domains=args.allowed_email_domains,
            )
            print(f"Bootstrapped {args.org} ({args.repo_prefix}-n1..n3) successfully.")
        else:
            print(
                render_bootstrap_script(
                    args.org,
                    repo_prefix=args.repo_prefix,
                    engine_repo=args.engine_repo,
                    validator_ref=args.validator_ref,
                    allowed_email_domains=args.allowed_email_domains,
                )
            )
        return 0
    except (ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
