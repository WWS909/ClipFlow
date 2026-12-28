"""Offline installer, SQLite snapshot and in-app release checks."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from app import updates
from app.config import settings as env

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def sandbox(tmp_path):
    """No real network, Git, Docker, package manager, systemd or root access."""
    home = tmp_path / "installation with spaces"
    for folder in ("data", ".git", "bin", "units"):
        (home / folder).mkdir(parents=True)
    for name in (".env.example", "docker-compose.yml"):
        (home / name).write_bytes((ROOT / name).read_bytes())
    script = (ROOT / "install.sh").read_text()
    body, entry = script.rsplit('\nmain "$@"', 1)
    assert not entry.strip()
    body += r'''
need_root() { :; }
LOG="$DIR/update.log"
BIN_LINK="$DIR/bin/shortsrelay"
SYSTEMD_DIR="$DIR/units"
IN=/dev/null
main "$@"
'''
    (home / "install.sh").write_text(body)
    (home / "VERSION").write_text("0.4.1\n")
    (home / ".env").write_text("LOCAL_PORT='8010'\nGITHUB_BRANCH=\"stable/build\"\n")
    for name, content in {
        "git": r'''
case "$3" in
  rev-parse) echo previous ;;
  fetch) [ "$FAIL" != fetch ] ;;
  reset)
    if [ "${!#}" = previous ]; then
      echo 0.4.1 > "$RELAY_DIR/VERSION"
    else
      [ "$FAIL" != reset ] || exit 1
      [ "${!#}" = FETCH_HEAD ] || exit 1
      echo 0.5.0 > "$RELAY_DIR/VERSION"
    fi ;;
  *) exit 1 ;;
esac
''',
        "curl": r'''
case "${!#}" in
  */getMe) echo '{"ok":true,"username":"local_test_bot"}' ;;
  */health)
    version=$(cat "$RELAY_DIR/VERSION")
    case "$FAIL" in
      stale) version=0.4.1 ;;
      unhealthy) echo '{"ok":false,"version":"0.5.0"}'; exit 0 ;;
    esac
    printf '{"version": "%s", "ok": true}\n' "$version" ;;
  *) exit 1 ;;
esac
''',
        "docker": r'''
case "${1:-}:${2:-}" in
  --version:*) echo 'Docker version mock' ;;
  compose:version|compose:up) exit 0 ;;
  compose:logs) echo https://local-test.trycloudflare.com ;;
  compose:build) [ "$FAIL" != build ] || [ "$(cat "$RELAY_DIR/VERSION")" = 0.4.1 ] ;;
  compose:run)
    [[ $5 == -T && $6 == --entrypoint && $7 == python && $8 == -v && ${10} == app && ${11} == - ]] || exit 1
    exec "$PYTHON_FOR_CONTAINER" - "$RELAY_DIR/${12#/app/}" "${9%:/backup}/${13#/backup/}" ;;
  *) exit 1 ;;
esac
''',
        "systemctl": '[ "$FAIL" != systemd ]',
        "sleep": "exit 0",
        "seq": "echo 1",
        "apt-get": "exit 1",
    }.items():
        fake = home / "bin" / name
        fake.write_text('#!/usr/bin/env bash\nprintf "%s %s\\n" "${0##*/}" "$*" >> "$RELAY_DIR/calls"\n' + content)
        fake.chmod(0o755)
    return home


def run(home, *args, fail="", **extra):
    return subprocess.run(["bash", "install.sh", *args], cwd=home, capture_output=True, text=True,
                          timeout=20, stdin=subprocess.DEVNULL, env={
                              "PATH": str(home / "bin") + os.pathsep + os.environ["PATH"],
                              "RELAY_DIR": str(home), "FAIL": fail, "LANG": "C.UTF-8", **extra})


def test_build_context_and_installer_defaults(sandbox):
    assert (ROOT / "deploy/entrypoint.sh").is_file()
    assert (ROOT / "deploy/Caddyfile").is_file()
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        if line.startswith("COPY "):
            assert all((ROOT / src).exists() for src in line.split()[1:-1])
    assert "env_file: .env" in (sandbox / "docker-compose.yml").read_text()
    assert {"data/", ".env", ".git", "backups/"} <= set((ROOT / ".dockerignore").read_text().splitlines())
    default = (sandbox / ".env.example").read_text()
    assert "GITHUB_REPO=WWS909/ClipFlow" in default and "GITHUB_BRANCH=main" in default
    assert not any(line.startswith("DATABASE_URL=") for line in default.splitlines())


@pytest.mark.parametrize("flag,mode", [("--tunnel", "tunnel"), ("--domain", "caddy"), ("--proxy-domain", "")])
def test_unattended_install_writes_branch_updater_and_proxy(sandbox, flag, mode):
    (sandbox / ".env").unlink()
    address = [flag] if flag == "--tunnel" else [flag, "relay.test"]
    process = run(sandbox, "install", "--token", "demo", "--owner", "12345", "--yes", *address,
                  RELAY_BRANCH="release/next", RELAY_GITHUB_REPO="Test/Local")
    assert process.returncode == 0, process.stdout + process.stderr
    settings = dict(line.split("=", 1) for line in (sandbox / ".env").read_text().splitlines()
                    if line and not line.startswith("#"))
    assert settings["COMPOSE_PROFILES"] == mode
    assert bool(settings["TUNNEL_METRICS_URL"]) == (mode == "tunnel")
    assert settings["PUBLIC_URL"] == ("" if mode == "tunnel" else "https://relay.test")
    assert settings["TZ"] == "Europe/Moscow" and settings["INSTALL_WHISPER"] == "0"
    assert settings["GITHUB_REPO"] == "Test/Local" and settings["GITHUB_BRANCH"] == "release/next"
    assert (sandbox / "data/updater.json").exists()
    assert (sandbox / "bin/shortsrelay").is_symlink()
    unit = (sandbox / "units/shortsrelay-update.service").read_text()
    assert f'ExecStart="{sandbox}/install.sh" update --from-app' in unit


def test_unavailable_watcher_does_not_advertise_an_updater(sandbox):
    (sandbox / "data/updater.json").touch()
    result = run(sandbox, "install", "--token", "demo", "--owner", "12345", "--tunnel", "--yes", fail="systemd")
    assert result.returncode == 0 and not (sandbox / "data/updater.json").exists()
    assert (sandbox / "bin/shortsrelay").is_symlink()


def test_backup_includes_wal_and_handles_spaces(sandbox):
    raw = sandbox / "data/other.db"
    (sandbox / ".env").write_text('DATABASE_URL="sqlite:////app/data/other.db"\n')
    connection = sqlite3.connect(raw)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE demo (row_id INTEGER)")
        connection.execute("INSERT INTO demo VALUES (12)")
        connection.commit()
        assert raw.with_suffix(".db-wal").stat().st_size > 0
        result = run(sandbox, "backup")
        assert result.returncode == 0, result.stderr
        archive, = (sandbox / "backups").glob("*.tar.gz")
        assert not archive.stat().st_mode & 0o077
        restored = sandbox / "read.db"
        with tarfile.open(archive) as backup:
            restored.write_bytes(backup.extractfile("data/other.db").read())
        with sqlite3.connect(restored) as check:
            assert check.execute("SELECT * FROM demo").fetchall() == [(12,)]
        assert not list((sandbox / "backups").glob(".snapshot.*"))
    finally:
        connection.close()


def test_external_database_is_explicit_and_never_copies_an_old_sqlite_file(sandbox):
    (sandbox / ".env").write_text("DATABASE_URL=postgresql+psycopg://localhost/test\n")
    (sandbox / "data/relay.db").write_text("obsolete")
    result = run(sandbox, "backup", "--en")
    assert result.returncode == 0 and "External database excluded" in result.stderr
    archive, = (sandbox / "backups").glob("*-config.tar.gz")
    with tarfile.open(archive) as backup:
        assert backup.getnames() == [".env"]


def test_backup_without_host_python_uses_the_app_runtime(sandbox):
    python = sandbox / "bin/python3"
    python.write_text("#!/bin/sh\nexit 127\n")
    python.chmod(0o755)
    with sqlite3.connect(sandbox / "data/relay.db") as c:
        c.execute("CREATE TABLE demo(id INTEGER)")
    result = run(sandbox, "backup", PYTHON_FOR_CONTAINER=sys.executable)
    assert result.returncode == 0, result.stderr
    assert "compose run --rm --no-deps -T" in (sandbox / "calls").read_text()
    archive, = (sandbox / "backups").glob("*.tar.gz")
    with tarfile.open(archive) as backup:
        assert backup.extractfile("data/relay.db").read(15) == b"SQLite format 3"


@pytest.mark.parametrize("case,state,reason", [
    ("", "ok", ""), ("fetch", "failed", "git"), ("reset", "failed", "git"),
    ("stale", "failed", "previous version restored"), ("build", "failed", "previous version restored"),
    ("unhealthy", "failed", "rollback not verified"), ("corrupt", "failed", "backup")])
def test_update_checks_actual_version_and_restores_prior_code(sandbox, case, state, reason):
    path = sandbox / "data/relay.db"
    if case == "corrupt":
        path.write_bytes(b"invalid database")
    else:
        with sqlite3.connect(path) as c:
            c.execute("CREATE TABLE demo(id INTEGER)")
    (sandbox / "data/update.request").write_text("{}")
    env_before = (sandbox / ".env").read_bytes()
    result = run(sandbox, "update", fail=case)
    assert (result.returncode == 0) == (state == "ok"), result.stdout + result.stderr
    status = json.loads((sandbox / "data/update.status").read_text())
    assert (status["state"], status["reason"], status["from"]) == (state, reason, "0.4.1")
    assert not (sandbox / "data/update.request").exists()
    assert (sandbox / "VERSION").read_text().strip() == ("0.5.0" if state == "ok" else "0.4.1")
    assert env_before == (sandbox / ".env").read_bytes()
    if case == "corrupt":
        assert not (sandbox / "calls").exists()
        assert not list((sandbox / "backups").iterdir())
        return
    calls = (sandbox / "calls").read_text()
    assert "fetch -q origin stable/build" in calls
    if case in ("fetch", "reset"):
        assert "compose build" not in calls
    else:
        assert "127.0.0.1:8010/health" in calls


def test_updater_uses_branch_and_clears_notes_from_a_previous_release(db, monkeypatch):
    monkeypatch.setattr(env, "github_repo", "Demo/Project")
    monkeypatch.setattr(env, "github_branch", "dev/one+two")
    monkeypatch.setattr(updates, "version", lambda: "0.4.1")
    latest = "0.5.0"

    def mock_get(url, *, params, **kwargs):
        assert url.startswith("https://api.github.com/repos/Demo/Project/contents/")
        assert params == {"ref": "dev/one+two"}
        if url.endswith("/VERSION"):
            return updates.httpx.Response(200, text=latest)
        if latest == "0.5.0":
            return updates.httpx.Response(200, text="## 0.5.0\n- first")
        return updates.httpx.Response(404)

    monkeypatch.setattr(updates.httpx, "get", mock_get)
    first = updates.check(db, tell=False)
    assert first["available"] and first["notes"] == ["first"]
    latest = "0.5.1"
    second = updates.check(db, tell=False)
    assert second["latest"] == latest and not second["notes"]
    monkeypatch.setattr(env, "github_branch", "main")
    assert updates.view(db)["latest"] == ""


def test_duplicate_update_request_keeps_first_receipt(db, sent):
    (env.data_dir / updates.READY).touch()
    assert updates.request(db, "owner")["requested"]
    with pytest.raises(ValueError, match="already queued"):
        updates.request(db, "second")
    assert json.loads((env.data_dir / updates.REQUEST).read_text())["by"] == "owner"
    assert not list(env.data_dir.glob(".update-*"))
