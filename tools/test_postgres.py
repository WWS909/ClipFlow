"""Run pytest against a disposable PostgreSQL cluster, one schema per fixture.

Usage: python tools/test_postgres.py [pytest options and test paths]
Run as a regular user. This runner never takes a database URL as input.
"""
from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL


def postgres_bin() -> Path:
    initdb = shutil.which("initdb")
    if initdb and Path(initdb).with_name("pg_ctl").is_file():
        return Path(initdb).parent
    try:
        import pgserver
    except ImportError:
        raise SystemExit("Put initdb and pg_ctl on PATH or install pgserver==0.1.4") from None
    return Path(pgserver.__file__).parent / "pginstall" / "bin"


@contextmanager
def temporary_cluster():
    tools = postgres_bin()
    with tempfile.TemporaryDirectory(prefix="clipflow-test-") as directory:
        root = Path(directory)
        data, log, pwfile = root/"data", root/"server.log", root/"password"
        password = secrets.token_hex(24)
        pwfile.write_text(password, encoding="ascii")
        subprocess.run([tools/"initdb", "-D", data, "-U", "cliptest", "--auth=scram-sha-256",
                        "--pwfile", pwfile, "--encoding=UTF8", "--locale=C.UTF-8"],
                       check=True, stdout=subprocess.DEVNULL)
        pwfile.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with (data/"postgresql.conf").open("a", encoding="utf-8") as config:
            config.write(f"\nunix_socket_directories = ''\nlisten_addresses = '127.0.0.1'\nport = {port}\n")
        ctl = [tools/"pg_ctl", "-D", data, "-w"]
        try:
            subprocess.run([*ctl, "-l", log, "start"], check=True)
            yield URL.create("postgresql+psycopg", "cliptest", password, "127.0.0.1", port, "postgres")
        finally:
            if (data/"postmaster.pid").exists():
                subprocess.run([*ctl, "-m", "fast", "stop"], check=True)


def main(args: list[str]) -> int:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise SystemExit("Run this test as a non-root user so PostgreSQL can start.")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ["DATABASE_URL"] = "sqlite://"
    from tests import conftest  # noqa: F401 — establish test settings before importing the app
    from app import db

    with temporary_cluster() as url:
        control = create_engine(url)
        initialize = db.init_engine

        def isolated(_url=None):
            if db.engine is not None:
                db.engine.dispose()
            name = "test_" + uuid4().hex
            with control.begin() as conn:
                conn.execute(text("CREATE SCHEMA " + name))
            scoped = url.update_query_dict({"options": "-csearch_path=" + name})
            initialize(scoped.render_as_string(hide_password=False))

        try:
            with patch.object(db, "init_engine", isolated):
                return int(pytest.main(args))
        finally:
            if db.engine is not None:
                db.engine.dispose()
            control.dispose()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
