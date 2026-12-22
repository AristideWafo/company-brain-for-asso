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


def test_version_file_and_changelog_release_1_0_0() -> None:
    version_path = REPO_ROOT / "VERSION"
    assert version_path.is_file(), "VERSION file must exist at repository root"
    raw_version = version_path.read_text(encoding="utf-8").strip()
    assert SEMVER_RE.match(raw_version), f"VERSION '{raw_version}' is not valid SemVer"
    assert raw_version == "1.0.0", f"Expected VERSION 1.0.0, got '{raw_version}'"

    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [1.0.0] - 2026-12-22" in changelog
    for token in ("brain-contacts", "brain-digest", "FactSplitter", "brain-whatsapp", "Mailpit"):
        assert token in changelog, f"CHANGELOG.md 1.0.0 notes must document '{token}'"


def test_dockerfile_hardening_and_multistage_contract() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    lines = [
        line.strip()
        for line in dockerfile.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    from_lines = [line for line in lines if line.upper().startswith("FROM ")]
    assert len(from_lines) >= 2, "Dockerfile must use a multi-stage build"
    assert "ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS builder" in from_lines[0]
    assert from_lines[-1].startswith("FROM python:3.13-slim")

    # Builder stage must copy all 9 application packages declared in pyproject.toml
    final_from_idx = dockerfile.rindex("FROM python:3.13-slim")
    builder_stage = dockerfile[:final_from_idx]
    for pkg in (
        "schemas",
        "validator",
        "indexer",
        "gateway",
        "contacts",
        "proposer",
        "digest",
        "staging_ai",
        "whatsapp",
    ):
        assert f"COPY {pkg} ./{pkg}" in builder_stage, f"Builder stage must COPY {pkg}"

    # Runtime stage only checks (after final FROM)
    runtime_stage = dockerfile[final_from_idx:]
    assert "--no-install-recommends" in runtime_stage
    assert "git" in runtime_stage
    assert "ca-certificates" in runtime_stage
    assert "/var/lib/apt/lists/*" in runtime_stage
    assert "10001" in runtime_stage
    assert "-o brain -g brain -m 0750" in runtime_stage

    for data_dir in (
        "/data/db",
        "/data/repos",
        "/data/audit",
        "/data/contacts",
        "/data/staging",
        "/data/whatsapp",
    ):
        assert data_dir in runtime_stage, f"Runtime stage must create {data_dir}"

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
    for required_svc in ("mcp-gateway", "indexer", "whatsapp", "mailpit"):
        assert required_svc in services, f"{compose_filename} missing service '{required_svc}'"

    declared_volumes = data.get("volumes", {})
    assert isinstance(declared_volumes, dict)
    for vol_name in (
        "brain_db",
        "brain_repos",
        "brain_audit",
        "brain_contacts",
        "brain_staging",
        "brain_whatsapp",
    ):
        assert vol_name in declared_volumes, f"{compose_filename} must declare volume '{vol_name}'"

    gateway = services["mcp-gateway"]
    indexer = services["indexer"]
    whatsapp = services["whatsapp"]
    mailpit = services["mailpit"]

    # Default immutable image tag fallback is 1.0.0 across all Brain services
    for svc_name, svc in (("mcp-gateway", gateway), ("indexer", indexer), ("whatsapp", whatsapp)):
        assert "company-brain-for-asso:1.0.0" in str(svc.get("image")), (
            f"{compose_filename}: {svc_name} must default BRAIN_IMAGE to 1.0.0"
        )

    # Kernel-level volume isolation on mcp-gateway: brain_db MUST remain strictly read-only (:ro)
    gw_volumes = gateway.get("volumes", [])
    assert "brain_db:/data/db:ro" in gw_volumes, (
        f"{compose_filename}: mcp-gateway must mount brain_db:/data/db:ro"
    )
    assert not any(vol.startswith("brain_db:") and not vol.endswith(":ro") for vol in gw_volumes)
    assert "brain_audit:/data/audit:rw" in gw_volumes
    assert "brain_contacts:/data/contacts:rw" in gw_volumes
    assert "brain_staging:/data/staging:rw" in gw_volumes
    assert not any("brain_repos" in vol for vol in gw_volumes), (
        f"{compose_filename}: mcp-gateway must not mount raw Git repositories"
    )

    # Indexer mounts brain_db and brain_repos read-write (:rw), brain_staging read-only (:ro)
    idx_volumes = indexer.get("volumes", [])
    assert "brain_db:/data/db:rw" in idx_volumes
    assert "brain_repos:/data/repos:rw" in idx_volumes
    assert "brain_staging:/data/staging:ro" in idx_volumes

    # WhatsApp mounts BOTH brain_db and brain_contacts strictly read-only (:ro)
    wa_volumes = whatsapp.get("volumes", [])
    assert "brain_db:/data/db:ro" in wa_volumes, (
        f"{compose_filename}: whatsapp must mount brain_db:/data/db:ro"
    )
    assert "brain_contacts:/data/contacts:ro" in wa_volumes, (
        f"{compose_filename}: whatsapp must mount brain_contacts:/data/contacts:ro"
    )
    assert "brain_staging:/data/staging:rw" in wa_volumes
    assert "brain_whatsapp:/data/whatsapp:rw" in wa_volumes
    assert "brain_audit:/data/audit:rw" in wa_volumes
    assert not any("brain_repos" in vol for vol in wa_volumes)

    # Environment contracts on mcp-gateway, indexer, and whatsapp
    gw_env = gateway.get("environment", {})
    idx_env = indexer.get("environment", {})
    wa_env = whatsapp.get("environment", {})
    assert gw_env.get("TMPDIR") == "/tmp"
    assert idx_env.get("TMPDIR") == "/tmp"
    assert wa_env.get("TMPDIR") == "/tmp"
    assert "BRAIN_STATIC_TOKENS_JSON" in gw_env

    for gw_key in (
        "BRAIN_CONTACTS_DB",
        "BRAIN_CONTACTS_MASTER_KEY",
        "BRAIN_STAGING_DIR",
        "PROPOSER_BACKEND",
        "GITHUB_WRITE_TOKEN",
        "VALIDATOR_EMAILS_N1",
        "VALIDATOR_EMAILS_N2",
        "VALIDATOR_EMAILS_N3",
        "SMTP_HOST",
        "SMTP_PORT",
        "EMAIL_FROM",
        "BRAIN_EMBEDDING_PROVIDER",
        "BRAIN_LLM_MODEL",
    ):
        assert gw_key in gw_env, f"{compose_filename}: mcp-gateway missing env var '{gw_key}'"

    for idx_key in (
        "BRAIN_EMBEDDING_PROVIDER",
        "BRAIN_EMBEDDING_API_KEY",
        "BRAIN_EMBEDDING_BASE_URL",
        "BRAIN_EMBEDDING_MODEL",
    ):
        assert idx_key in idx_env, f"{compose_filename}: indexer missing env var '{idx_key}'"

    for wa_key in (
        "BRAIN_PORT",
        "BRAIN_DB_DIR",
        "BRAIN_CONTACTS_DB",
        "BRAIN_CONTACTS_MASTER_KEY",
        "BRAIN_STAGING_DIR",
        "PROPOSER_BACKEND",
        "WHATSAPP_VERIFY_TOKEN",
        "WHATSAPP_APP_SECRET",
        "WHATSAPP_PHONE_NUMBER_ID",
        "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_DRY_RUN",
        "WHATSAPP_LEDGER_DB",
        "WHATSAPP_MONTHLY_BUDGET_EUR",
    ):
        assert wa_key in wa_env, f"{compose_filename}: whatsapp missing env var '{wa_key}'"

    allowed_hosts = str(gw_env.get("BRAIN_ALLOWED_HOSTS", ""))
    for wildcard_entry in (
        "127.0.0.1,127.0.0.1:*",
        "localhost,localhost:*",
        "mcp-gateway,mcp-gateway:*",
    ):
        assert wildcard_entry in allowed_hosts, (
            f"{compose_filename}: BRAIN_ALLOWED_HOSTS missing '{wildcard_entry}'"
        )
    assert ":*" in allowed_hosts.split(",")[1], (
        f"{compose_filename}: BRAIN_ALLOWED_HOSTS must include BRAIN_HOSTNAME:* port wildcard"
    )

    # Least-privilege runtime hardening & healthchecks on all 3 Brain services
    for svc_name, svc, expected_port in (
        ("mcp-gateway", gateway, "8000"),
        ("indexer", indexer, "8001"),
        ("whatsapp", whatsapp, "8002"),
    ):
        assert "no-new-privileges:true" in svc.get("security_opt", []), (
            f"{compose_filename}: {svc_name} missing no-new-privileges:true"
        )
        assert "ALL" in svc.get("cap_drop", []), (
            f"{compose_filename}: {svc_name} must drop ALL Linux capabilities"
        )
        assert svc.get("read_only") is True, f"{compose_filename}: {svc_name} must be read_only"
        assert svc.get("restart") == "unless-stopped"
        hc = svc.get("healthcheck")
        assert isinstance(hc, dict), f"{compose_filename}: {svc_name} missing healthcheck"
        hc_cmd = " ".join(str(part) for part in hc.get("test", []))
        assert f"127.0.0.1:{expected_port}/healthz" in hc_cmd

    # Mailpit internal sandbox isolation & hardening
    assert mailpit.get("image") == "axllent/mailpit:v1.22"
    assert "no-new-privileges:true" in mailpit.get("security_opt", [])
    assert "ALL" in mailpit.get("cap_drop", [])
    assert mailpit.get("environment", {}).get("MP_MAX_MESSAGES") == "200"
    assert mailpit.get("networks") == ["brain_internal"], (
        f"{compose_filename}: mailpit must ONLY attach to brain_internal, never traefik_proxy"
    )
    mailpit_labels = "\n".join(mailpit.get("labels", []))
    assert "traefik.enable=true" not in mailpit_labels, (
        f"{compose_filename}: mailpit must never enable Traefik public routing"
    )
    mailpit_ports = mailpit.get("ports", [])
    assert mailpit_ports and all(str(p).startswith("127.0.0.1:") for p in mailpit_ports), (
        f"{compose_filename}: mailpit ports must bind strictly to 127.0.0.1 loopback"
    )


def test_compose_caddy_vs_traefik_routing_contracts() -> None:
    standalone = _load_yaml(REPO_ROOT / "deploy" / "compose.yaml")
    caddy = standalone["services"].get("caddy")
    assert isinstance(caddy, dict), "deploy/compose.yaml must include caddy service"
    assert caddy["image"] == "caddy:2-alpine"
    assert "whatsapp" in caddy.get("depends_on", {})

    caddyfile = (REPO_ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "/webhook/github*" in caddyfile
    assert "indexer:8001" in caddyfile
    assert "/webhook/whatsapp*" in caddyfile
    assert "whatsapp:8002" in caddyfile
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
    wa_labels = "\n".join(traefik["services"]["whatsapp"].get("labels", []))
    for labels in (gw_labels, idx_labels, wa_labels):
        assert "traefik.enable=true" in labels
        assert "BRAIN_HOSTNAME" in labels
        assert "TRAEFIK_ENTRYPOINT:-websecure" in labels
        assert "TRAEFIK_CERT_RESOLVER:-letsencrypt" in labels
        assert "middlewares=brain-sec-headers" in labels
    assert "/webhook/github" in idx_labels
    assert "/webhook/whatsapp" in wa_labels
    assert "priority=110" in wa_labels
    assert "port=8002" in wa_labels


def test_env_example_documents_all_required_variables_and_schema() -> None:
    env_example = (REPO_ROOT / "deploy" / ".env.example").read_text(encoding="utf-8")
    required_vars = (
        "BRAIN_IMAGE=ghcr.io/aristidewafo/company-brain-for-asso:1.0.0",
        "BRAIN_HOSTNAME=",
        "AUTH_MODE=github",
        "BRAIN_JWT_SECRET=",
        "GITHUB_ORG=",
        "GITHUB_CLIENT_ID=",
        "GITHUB_CLIENT_SECRET=",
        "GITHUB_WEBHOOK_SECRET=",
        "BRAIN_STATIC_TOKENS_JSON=",
        "BRAIN_CONTACTS_MASTER_KEY=",
        "PROPOSER_BACKEND=local_git",
        "GITHUB_WRITE_TOKEN=",
        "VALIDATOR_EMAILS_N1=",
        "VALIDATOR_EMAILS_N2=",
        "VALIDATOR_EMAILS_N3=",
        "SMTP_HOST=mailpit",
        "SMTP_PORT=1025",
        "EMAIL_FROM=",
        "MAILPIT_BIND_PORT=18025",
        "BRAIN_EMBEDDING_PROVIDER=local",
        "BRAIN_EMBEDDING_MODEL=",
        "BRAIN_LLM_MODEL=",
        "WHATSAPP_VERIFY_TOKEN=",
        "WHATSAPP_APP_SECRET=",
        "WHATSAPP_PHONE_NUMBER_ID=",
        "WHATSAPP_ACCESS_TOKEN=",
        "WHATSAPP_DRY_RUN=true",
        "WHATSAPP_MONTHLY_BUDGET_EUR=15.0",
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
    for cli_name in (
        "brain-validate",
        "brain-indexer",
        "brain-gateway",
        "brain-contacts",
        "brain-digest",
        "brain-whatsapp",
    ):
        assert f"{cli_name} --help" in ci_raw, f"ci.yml docker-smoke must verify {cli_name} --help"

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


def test_runbook_readme_and_plan_cli_and_secret_hygiene() -> None:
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
        "## 6.",
        "brain-contacts erase",
        "brain-digest",
        "brain-whatsapp budget-status",
    ):
        assert token in runbook, f"docs/runbook.md must document '{token}'"
    assert "${GITHUB_TOKEN}@github.com" not in runbook, (
        "docs/runbook.md must not embed plaintext GITHUB_TOKEN in git clone URLs"
    )

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "docker compose exec indexer brain-indexer rebuild --all" in readme
    assert "v1.0.0" in readme
    for token in (
        "brain-validate",
        "brain-indexer",
        "brain-gateway",
        "brain-contacts",
        "brain-digest",
        "brain-whatsapp",
        "docs/rgpd/",
        "docs/whatsapp-meta-verification.md",
    ):
        assert token in readme, f"README.md must mention '{token}'"

    plan = (REPO_ROOT / "PLAN.md").read_text(encoding="utf-8")
    unchecked = [line.strip() for line in plan.splitlines() if line.strip().startswith("- [ ]")]
    checked = [line.strip() for line in plan.splitlines() if line.strip().startswith("- [x]")]
    assert len(checked) >= 35, "PLAN.md must mark all V0-V3 technical milestones as [x]"
    assert len(unchecked) == 3, (
        f"Only the 3 instance-level governance items should remain [ ], got: {unchecked}"
    )
    assert any("binôme de secours" in item for item in unchecked)
