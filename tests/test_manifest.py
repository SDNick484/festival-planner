"""deploy/app.toml, the manifest ha-deploy's release mode deploys this repo with.

Offline checks against ha-deploy's contract (docs/contract.md, schema 1). The CI `release` job
runs the real `ha-deploy manifest-check`, adopt, deploy, and rollback (deploy/release/rehearse.sh).
"""

import os
import re
import stat
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "deploy" / "app.toml"

FIELDS = {
    "schema",
    "service_user",
    "services",
    "init_scripts",
    "apk_packages",
    "data_dirs",
    "snapshot_exclude",
    "build",
    "migrate",
    "cron",
    "health_timeout_s",
    "ignore_paths",
}
REQUIRED = {"schema", "service_user", "services", "init_scripts", "data_dirs", "build"}
CRON_FIELDS = {"name", "period", "script"}
CRON_PERIODS = {"15min", "hourly", "daily", "weekly", "monthly"}


def _manifest() -> dict:
    return tomllib.loads(MANIFEST.read_text(encoding="utf-8"))


def _repo_path_ok(path: str) -> bool:
    """Relative, normalised, inside the repo: no leading /, no .., no //, no trailing /."""
    return (
        bool(path)
        and not path.startswith("/")
        and not path.endswith("/")
        and "//" not in path
        and ".." not in path.split("/")
        and "." not in path.split("/")
    )


def _executable_in_git(path: str) -> bool:
    """The mode git records for `path`. Outside a git checkout (the alpine job copies the tree
    without .git), the file's own mode, which that copy keeps."""
    try:
        out = subprocess.run(  # noqa: S603 (a fixed git command on our own repo paths)
            ["git", "ls-files", "-s", "--", path],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        out = None
    if out is not None and out.returncode == 0 and out.stdout.strip():
        return out.stdout.split()[0] == "100755"
    return bool((ROOT / path).stat().st_mode & stat.S_IXUSR)


def test_manifest_parses_and_has_only_contract_fields():
    assert MANIFEST.stat().st_size <= 64 * 1024
    m = _manifest()
    assert set(m) <= FIELDS, set(m) - FIELDS
    assert REQUIRED <= set(m), REQUIRED - set(m)
    assert m["schema"] == 1 and type(m["schema"]) is int


def test_manifest_values_match_the_contract():
    m = _manifest()
    assert m["service_user"] == "festival"
    assert re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", m["service_user"])
    # In start order: the web service migrates (--preload), then the worker.
    assert m["services"] == ["festival-planner-web", "festival-planner-worker"]
    for service in m["services"]:
        assert re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", service)
    for pkg in m.get("apk_packages", []):
        assert re.fullmatch(r"[a-z0-9][a-z0-9+._-]{0,63}", pkg), pkg
    # The build and the run need these on the host (python3 and uv build the venv, tzdata for
    # the event time zone, sqlite for the backup job).
    assert {"python3", "uv", "tzdata", "sqlite"} <= set(m["apk_packages"])
    assert m["data_dirs"] == ["/var/lib/festival-planner"]
    assert m["build"] == ["sh", "deploy/release/build.sh"]
    # The web service migrates at start: no migrate step.
    assert "migrate" not in m
    timeout = m["health_timeout_s"]
    assert type(timeout) is int and 5 <= timeout <= 600


def test_each_service_has_exactly_one_init_script():
    m = _manifest()
    assert set(m["init_scripts"]) == set(m["services"])
    for service, path in m["init_scripts"].items():
        assert path == f"deploy/alpine/{service}.initd", path
        script = (ROOT / path).read_text(encoding="utf-8")
        assert script.startswith("#!/sbin/openrc-run")
        # The init script runs the release that /opt/festival-planner/current points at.
        assert "/opt/festival-planner/current" in script


def test_cron_is_one_daily_backup_executable_in_git():
    m = _manifest()
    jobs = m["cron"]
    assert len(jobs) == 1
    job = jobs[0]
    assert set(job) == CRON_FIELDS
    assert job["name"] == "backup" and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", job["name"])
    assert job["period"] == "daily" and job["period"] in CRON_PERIODS
    assert job["script"] == "deploy/release/backup.sh"
    assert _executable_in_git(job["script"])
    script = (ROOT / job["script"]).read_text(encoding="utf-8")
    assert "scripts/backup.sh" in script
    assert "/var/lib/festival-planner" in script and "/var/backups/festival-planner" in script


def test_every_repo_path_exists_and_is_normalised():
    m = _manifest()
    paths = [
        *m["init_scripts"].values(),
        *(job["script"] for job in m.get("cron", [])),
        *m.get("ignore_paths", []),
        m["build"][-1],
    ]
    for path in paths:
        assert _repo_path_ok(path), path
        assert (ROOT / path).exists(), path


def test_ignore_paths_leave_out_everything_that_runs():
    ignored = _manifest()["ignore_paths"]
    for needed in (
        "festival_planner",
        "pyproject.toml",
        "uv.lock",
        "config.example.toml",
        "scripts/backup.sh",
        "deploy/app.toml",
        "deploy/release/build.sh",
        "deploy/release/backup.sh",
        "deploy/alpine/check.sh",
        "deploy/alpine/festival-planner-web.initd",
        "deploy/alpine/festival-planner-worker.initd",
    ):
        for path in ignored:
            assert not (needed == path or needed.startswith(path + "/")), (needed, path)
    for path in ("docs", "README.md", "tests"):
        assert path in ignored, path


def test_manifest_holds_no_address_port_or_host_name():
    text = MANIFEST.read_text(encoding="utf-8")
    body = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    for pattern in (
        r"\b\d{1,3}(\.\d{1,3}){3}\b",  # an IPv4 address
        r"\[?[0-9a-f]*::[0-9a-f:]*\]?",  # an IPv6 address
        r"https?://",
        r"localhost",
        r":\d{2,5}\b",  # a port
        r"\b[a-z0-9-]+(\.[a-z0-9-]+)*\.(com|net|org|io|dev|lan|local|home|internal|arpa)\b",
    ):
        assert not re.search(pattern, body, flags=re.I), pattern
    # The comments too: they are public, and the health URL lives in the host's registry.
    for pattern in (r"\b\d{1,3}(\.\d{1,3}){3}\b", r"localhost", r":\d{2,5}\b"):
        assert not re.search(pattern, text, flags=re.I), pattern


def test_build_script_installs_only_the_lock_unprivileged():
    path = ROOT / "deploy" / "release" / "build.sh"
    script = path.read_text(encoding="utf-8")
    assert script.startswith("#!/bin/sh") and "set -eu" in script
    subprocess.run(["sh", "-n", str(path)], check=True)  # noqa: S603, S607
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert 'python3 -m venv --copies --without-pip "$out/venv"' in code
    assert "UV_PYTHON_DOWNLOADS=never" in code
    assert "uv export --frozen --no-dev" in code
    assert 'uv pip sync --require-hashes --python "$out/venv/bin/python"' in code
    # Never root, never a credential, and never the deployer's own files.
    for word in ("sudo", "doas", "su ", "TOKEN", "PASSWORD", "/etc/", "COMMIT", ".ha-deploy"):
        assert word not in code, word
    # The release carries the app and what start_pre and the backup job read, nothing else.
    for needed in (
        "festival_planner",
        "scripts/backup.sh",
        "deploy/alpine/check.sh",
        "config.example.toml",
    ):
        assert needed in code, needed
    for left_out in ("tests", "docs", ".github"):
        assert not re.search(rf"\bcp\b.*\b{re.escape(left_out)}\b", code), left_out


def test_release_scripts_are_executable_in_git():
    for name in ("build.sh", "backup.sh", "rehearse.sh"):
        path = f"deploy/release/{name}"
        assert _executable_in_git(path), path
        assert os.access(ROOT / path, os.R_OK)
