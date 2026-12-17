"""/healthz reports the commit the running code was installed from (the COMMIT file)."""

import os
from pathlib import Path

import pytest

from festival_planner import commit
from festival_planner.web import create_app

SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER = "fedcba9876543210fedcba9876543210fedcba98"


@pytest.fixture
def root(tmp_path, monkeypatch):
    """Point the release root at a temporary directory that holds the COMMIT file."""
    monkeypatch.setattr(commit, "PACKAGE_ROOT", tmp_path)
    return tmp_path


def write_commit(root: Path, text: str) -> None:
    (root / "COMMIT").write_text(text, encoding="utf-8")


def test_commit_from_file_and_no_credentials(root, client):
    write_commit(root, f"{SHA}\nexample/festival-planner\n")
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json == {"ok": True, "last_email_poll": None, "commit": SHA}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n",
        f"\n{SHA}\n",
        f"{SHA[:39]}\n",
        f"{SHA.upper()}\n",
        f"{'g' * 40}\n",
        f"{SHA}0\n",
        f" {SHA}\n",
        f"{SHA}\r\n",
        f"{SHA}x\n",
    ],
    ids=[
        "empty",
        "blank-first-line",
        "sha-on-second-line",
        "short",
        "uppercase",
        "non-hex",
        "too-long",
        "leading-space",
        "crlf",
        "trailing-junk",
    ],
)
def test_bad_first_line_is_null(root, client, text):
    write_commit(root, text)
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json == {"ok": True, "last_email_poll": None, "commit": None}


def test_missing_file_is_null(root, client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json == {"ok": True, "last_email_poll": None, "commit": None}


def test_unreadable_file_is_null(root, client):
    # A directory named COMMIT makes open() fail with an OSError, as an unreadable file would.
    (root / "COMMIT").mkdir()
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json == {"ok": True, "last_email_poll": None, "commit": None}


def test_large_file_is_read_bounded(root):
    write_commit(root, f"{SHA}\n" + "x" * 1_000_000)
    assert commit.read_commit() == SHA


def test_file_is_read_on_every_request(root, client):
    write_commit(root, f"{SHA}\n")
    assert client.get("/healthz").json["commit"] == SHA
    write_commit(root, f"{OTHER}\n")
    assert client.get("/healthz").json["commit"] == OTHER
    (root / "COMMIT").unlink()
    assert client.get("/healthz").json["commit"] is None


def test_root_is_resolved_once_through_symlinks(tmp_path):
    # Layout: current -> releases/a, and each release holds a package and its COMMIT file.
    releases = tmp_path / "releases"
    for name, sha in (("a", SHA), ("b", OTHER)):
        (releases / name / "festival_planner").mkdir(parents=True)
        (releases / name / "festival_planner" / "__init__.py").write_text("")
        (releases / name / "COMMIT").write_text(f"{sha}\nexample/festival-planner\n")
    current = tmp_path / "current"
    os.symlink(releases / "a", current)

    root = commit.package_root(current / "festival_planner" / "__init__.py")
    assert root == (releases / "a").resolve()

    # Repoint the link, as a deploy does. The root resolved at load time keeps the old release.
    tmp_link = tmp_path / "current.new"
    os.symlink(releases / "b", tmp_link)
    os.replace(tmp_link, current)
    assert commit.read_commit(root) == SHA
    fresh_root = commit.package_root(current / "festival_planner" / "__init__.py")
    assert commit.read_commit(fresh_root) == OTHER


def test_module_root_is_the_real_checkout_parent():
    package_file = Path(commit.__file__).resolve()
    assert commit.PACKAGE_ROOT == package_file.parent.parent


def test_ok_and_last_poll_unchanged_without_database(root):
    write_commit(root, f"{SHA}\n")
    app = create_app()
    assert app.config["DATABASE"] is None
    assert app.test_client().get("/healthz").json == {
        "ok": True,
        "last_email_poll": None,
        "commit": SHA,
    }
