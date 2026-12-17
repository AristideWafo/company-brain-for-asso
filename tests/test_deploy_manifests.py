"""Automated validation tests for Docker, Compose, Ansible, CI/CD, and Runbook manifests."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


def _load_yaml(path: Path) -> Any:
    assert path.is_file(), f"Expected YAML file does not exist: {path}"
    content = path.read_text(encoding="utf-8")
    data = yaml.safe_load(content)
    assert data is not None, f"YAML file parsed to None: {path}"
    return data


def test_version_file_is_valid_semver() -> None:
    version_path = REPO_ROOT / "VERSION"
    assert version_path.is_file(), "VERSION file must exist at repository root"
    raw_version = version_path.read_text(encoding="utf-8").strip()
    assert SEMVER_RE.match(raw_version), f"VERSION '{raw_version}' is not valid SemVer"


def test_dockerfile_hardening_and_multistage_contract() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    lines = [
        line.strip()
        for line in dockerfile.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    from_lines = [line for line in lines if line.upper().startswith("FROM ")]
    assert len(from_lines) >= 2, "Dockerfile must use a multi-stage build"
    assert "AS builder" in from_lines[0]
    assert from_lines[-1].startswith("FROM python:3.13-slim")

    # Runtime stage only checks (after final FROM)
    final_from_idx = dockerfile.rindex("FROM python:3.13-slim")
    runtime_stage = dockerfile[final_from_idx:]
    assert "--no-install-recommends" in runtime_stage
    assert "git" in runtime_stage
    assert "ca-certificates" in runtime_stage
    assert "/var/lib/apt/lists/*" in runtime_stage
    assert "10001" in runtime_stage

    user_directives = [
        line for line in runtime_stage.splitlines() if line.strip().startswith("USER ")
    ]
    assert user_directives, "Runtime stage must declare a non-root USER directive"
    final_user = user_directives[-1].strip().split()[1]
    assert final_user == "brain", f"Expected final USER to be 'brain', got '{final_user}'"

    assert "HEALTHCHECK" in runtime_stage
    assert "urllib.request" in runtime_stage
    assert "/healthz" in runtime_stage
    assert 'CMD ["brain-gateway", "serve", "--transport", "http"' in runtime_stage


def test_dockerignore_excludes_sensitive_and_ephemeral_paths() -> None:
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    required_patterns = (
        ".git",
        ".venv",
        "deployments/*.local.*",
        ".env*",
        "*.db",
        "__pycache__",
        ".pytest_cache",
    )
    for pattern in required_patterns:
        assert pattern in dockerignore, f".dockerignore must exclude '{pattern}'"


@pytest.mark.parametrize("compose_filename", ["compose.yaml", "compose.traefik.yaml"])
def test_compose_manifests_enforce_readonly_db_and_container_hardening(
    compose_filename: str,
) -> None:
    compose_path = REPO_ROOT / "deploy" / compose_filename
    data = _load_yaml(compose_path)
    assert isinstance(data, dict)

    services = data.get("services")
    assert isinstance(services, dict)
    assert "mcp-gateway" in services
    assert "indexer" in services

    gateway = services["mcp-gateway"]
    indexer = services["indexer"]

    # Kernel-level volume isolation: mcp-gateway mounts brain_db read-only (:ro)
    gw_volumes = gateway.get("volumes", [])
    assert "brain_db:/data/db:ro" in gw_volumes, (
        f"{compose_filename}: mcp-gateway must mount brain_db:/data/db:ro"
    )
    assert "brain_audit:/data/audit:rw" in gw_volumes
    assert not any("brain_repos" in vol for vol in gw_volumes), (
        f"{compose_filename}: mcp-gateway must not mount raw Git repositories"
    )

    # Indexer mounts brain_db and brain_repos read-write (:rw)
    idx_volumes = indexer.get("volumes", [])
    assert "brain_db:/data/db:rw" in idx_volumes
    assert "brain_repos:/data/repos:rw" in idx_volumes

    # Environment contracts: TMPDIR=/tmp, port-wildcard BRAIN_ALLOWED_HOSTS, static tokens passthrough
    gw_env = gateway.get("environment", {})
    idx_env = indexer.get("environment", {})
    assert gw_env.get("TMPDIR") == "/tmp"
    assert idx_env.get("TMPDIR") == "/tmp"
    assert "BRAIN_STATIC_TOKENS_JSON" in gw_env
    allowed_hosts = str(gw_env.get("BRAIN_ALLOWED_HOSTS", ""))
    for wildcard_entry in ("127.0.0.1,127.0.0.1:*", "localhost,localhost:*", "mcp-gateway,mcp-gateway:*"):
        assert wildcard_entry in allowed_hosts, (
            f"{compose_filename}: BRAIN_ALLOWED_HOSTS missing '{wildcard_entry}'"
        )
    assert ":*" in allowed_hosts.split(",")[1], (
        f"{compose_filename}: BRAIN_ALLOWED_HOSTS must include BRAIN_HOSTNAME:* port wildcard"
    )

    # Least-privilege runtime hardening & healthchecks on both core services
    for svc_name, svc, expected_port in (
        ("mcp-gateway", gateway, "8000"),
        ("indexer", indexer, "8001"),
    ):
        assert "no-new-privileges:true" in svc.get("security_opt", []), (
            f"{compose_filename}: {svc_name} missing no-new-privileges:true"
        )
        assert "ALL" in svc.get("cap_drop", []), (
            f"{compose_filename}: {svc_name} must drop ALL Linux capabilities"
        )
        assert svc.get("restart") == "unless-stopped"
        hc = svc.get("healthcheck")
        assert isinstance(hc, dict), f"{compose_filename}: {svc_name} missing healthcheck"
        hc_cmd = " ".join(str(part) for part in hc.get("test", []))
        assert f"127.0.0.1:{expected_port}/healthz" in hc_cmd


def test_compose_caddy_vs_traefik_routing_contracts() -> None:
    standalone = _load_yaml(REPO_ROOT / "deploy" / "compose.yaml")
    caddy = standalone["services"].get("caddy")
    assert isinstance(caddy, dict), "deploy/compose.yaml must include caddy service"
    assert caddy["image"] == "caddy:2-alpine"

    caddyfile = (REPO_ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "/webhook/github" in caddyfile
    assert "indexer:8001" in caddyfile
    assert "mcp-gateway:8000" in caddyfile

    traefik = _load_yaml(REPO_ROOT / "deploy" / "compose.traefik.yaml")
    assert "caddy" not in traefik["services"], (
        "deploy/compose.traefik.yaml must not start caddy on shared Traefik hosts"
    )
    ext_net = traefik["networks"]["traefik_proxy"]
    assert ext_net.get("external") is True
    assert "${TRAEFIK_NETWORK:-proxy}" in str(ext_net.get("name"))

    gw_labels = "\n".join(traefik["services"]["mcp-gateway"].get("labels", []))
    idx_labels = "\n".join(traefik["services"]["indexer"].get("labels", []))
    for labels in (gw_labels, idx_labels):
        assert "traefik.enable=true" in labels
        assert "BRAIN_HOSTNAME" in labels
        assert "TRAEFIK_ENTRYPOINT:-websecure" in labels
        assert "TRAEFIK_CERT_RESOLVER:-letsencrypt" in labels
    assert "/webhook/github" in idx_labels


def test_env_example_documents_all_required_variables_and_schema() -> None:
    env_example = (REPO_ROOT / "deploy" / ".env.example").read_text(encoding="utf-8")
    required_vars = (
        "BRAIN_IMAGE=",
        "BRAIN_HOSTNAME=",
        "AUTH_MODE=github",
        "BRAIN_JWT_SECRET=",
        "GITHUB_ORG=",
        "GITHUB_CLIENT_ID=",
        "GITHUB_CLIENT_SECRET=",
        "GITHUB_WEBHOOK_SECRET=",
        "BRAIN_STATIC_TOKENS_JSON=",
    )
    for var in required_vars:
        assert var in env_example, f"deploy/.env.example must document {var}"
    assert "hybrid" in env_example and "static" in env_example
    assert '{"user": "audit-user", "level": 1}' in env_example
    assert '"sub":' not in env_example


def test_ansible_manifests_parse_and_use_fqcn() -> None:
    ansible_dir = REPO_ROOT / "deploy" / "ansible"
    yml_files = sorted(ansible_dir.rglob("*.yml"))
    assert len(yml_files) >= 3, "Expected Ansible playbook, defaults, and tasks YAML files"

    for yml_path in yml_files:
        _load_yaml(yml_path)

    tasks_data = _load_yaml(ansible_dir / "roles" / "brain_host" / "tasks" / "main.yml")
    assert isinstance(tasks_data, list) and len(tasks_data) > 0

    non_module_keys = {
        "name",
        "when",
        "loop",
        "register",
        "changed_when",
        "failed_when",
        "no_log",
        "until",
        "retries",
        "delay",
        "become",
        "tags",
        "notify",
        "environment",
        "check_mode",
    }
    for task in tasks_data:
        assert isinstance(task, dict)
        module_keys = [k for k in task if k not in non_module_keys]
        assert len(module_keys) == 1, f"Task must invoke exactly one module: {task}"
        assert module_keys[0].startswith("ansible.builtin."), (
            f"Task '{task.get('name')}' must use FQCN ansible.builtin.*, got '{module_keys[0]}'"
        )

    ansible_bin = shutil.which("ansible-playbook")
    if ansible_bin is not None:
        proc = subprocess.run(
            [
                ansible_bin,
                "--syntax-check",
                "-i",
                "localhost,",
                str(ansible_dir / "playbooks" / "site.yml"),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"ansible-playbook --syntax-check failed:\n{proc.stderr}"


def test_github_workflows_parse_and_enforce_security_controls() -> None:
    workflows_dir = REPO_ROOT / ".github" / "workflows"
    expected_workflows = ("ci.yml", "validate-content.yml", "release-and-deploy.yml")
    for wf_name in expected_workflows:
        wf_data = _load_yaml(workflows_dir / wf_name)
        assert isinstance(wf_data, dict)
        perms = wf_data.get("permissions")
        assert isinstance(perms, dict) and perms.get("contents") == "read", (
            f"{wf_name} must declare minimal top-level permissions: contents: read"
        )

    # Note: PyYAML (YAML 1.1) parses bare `on:` key as boolean True
    ci_raw = (workflows_dir / "ci.yml").read_text(encoding="utf-8")
    assert "ruff check" in ci_raw
    assert "pytest" in ci_raw
    assert "brain-validate --n1 testdata/n1 --n2 testdata/n2 --n3 testdata/n3" in ci_raw
    assert "ansible-playbook --syntax-check" in ci_raw
    assert "docker build" in ci_raw

    # validate-content.yml anti-PR-hijack & cross-level checks
    validate_path = workflows_dir / "validate-content.yml"
    validate_wf = _load_yaml(validate_path)
    validate_raw = validate_path.read_text(encoding="utf-8")
    triggers = validate_wf.get("on") or validate_wf.get(True)
    assert isinstance(triggers, dict) and "workflow_call" in triggers
    wf_call_inputs = triggers["workflow_call"]["inputs"]
    assert "n1_dir" in wf_call_inputs and "n2_dir" in wf_call_inputs
    assert "pyproject.toml" not in validate_raw, (
        "validate-content.yml must never trust pyproject.toml from an untrusted content PR"
    )
    assert "github.repository == 'AristideWafo/company-brain-for-asso'" in validate_raw
    assert "git+https://github.com/AristideWafo/company-brain-for-asso.git@" in validate_raw

    stale_job = validate_wf["jobs"]["close-stale-prs"]
    assert "github.repository != 'AristideWafo/company-brain-for-asso'" in str(stale_job.get("if"))
    stale_with = stale_job["steps"][0]["with"]
    total_days = int(stale_with["days-before-pr-stale"]) + int(stale_with["days-before-pr-close"])
    assert total_days == 7, f"Expected stale PR auto-close after 7 days, got {total_days}"

    # release-and-deploy.yml input regex guards, immutable tag preservation, and sed-free .env write
    release_path = workflows_dir / "release-and-deploy.yml"
    release_wf = _load_yaml(release_path)
    release_raw = release_path.read_text(encoding="utf-8")
    assert "VERSION" in release_raw
    assert "CHANGELOG.md" in release_raw
    assert "ghcr.io/" in release_raw
    assert r"^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$" in release_raw
    assert "^/[A-Za-z0-9._/-]+$" in release_raw
    assert "^[A-Za-z0-9._:/-]+$" in release_raw
    assert "^[0-9]+$" in release_raw
    assert 'SHOULD_BUILD="false"' in release_raw
    assert "steps.meta.outputs.should_build == 'true'" in release_raw
    assert "sed " not in release_raw, "SSH deploy must use python3 sys.argv instead of sed"
    assert "python3 -c" in release_raw
    assert "sys.argv" in release_raw

    deploy_job = release_wf["jobs"]["deploy"]
    assert "ENABLE_SSH_DEPLOY" in str(deploy_job.get("if"))
    assert "/healthz" in release_raw
    assert "rollback" in release_raw


def test_runbook_and_readme_cli_and_secret_hygiene() -> None:
    runbook_path = REPO_ROOT / "docs" / "runbook.md"
    assert runbook_path.is_file()
    runbook = runbook_path.read_text(encoding="utf-8")
    for token in (
        "Redémarrer",
        "BRAIN_JWT_SECRET",
        "brain-indexer rebuild --all",
        "Rollback",
        "sops",
        "age",
        "deploy/ansible/inventory/hosts.ini.example",
    ):
        assert token in runbook, f"docs/runbook.md must document '{token}'"
    assert "${GITHUB_TOKEN}@github.com" not in runbook, (
        "docs/runbook.md must not embed plaintext GITHUB_TOKEN in git clone URLs"
    )

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "docker compose exec indexer brain-indexer rebuild --all" in readme
