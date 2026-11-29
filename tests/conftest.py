import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = tempfile.mkdtemp(prefix="relay-test-")
os.environ.update({"DATA_DIR": _tmp, "BOT_TOKEN": "123456:TEST", "OWNER_IDS": "111",
                   "RELAY_NO_JOBS": "1", "TZ": "Europe/Moscow", "PUBLIC_URL": "https://relay.test"})

import pytest  # noqa: E402

from app import db as dbmod  # noqa: E402
from app.config import settings as env  # noqa: E402


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(env, "data_dir", tmp_path)
    dbmod.init_engine(f"sqlite:///{tmp_path / 'test.db'}")
    dbmod.create_all()
    s = dbmod.SessionLocal()
    yield s
    s.close()


@pytest.fixture()
def sent(monkeypatch):
    """Telegram calls are recorded instead of sent."""
    from app import tg
    calls = []

    def fake(method, payload=None, files=None, timeout=30):
        calls.append((method, payload or {}))
        if method in ("sendMessage", "sendVideo", "sendPhoto"):
            return {"ok": True, "result": {"message_id": 100 + len(calls)}}
        if method == "createForumTopic":
            return {"ok": True, "result": {"message_thread_id": 500 + len(calls)}}
        if method == "getMe":
            return {"ok": True, "result": {"id": 999, "username": "relay_bot"}}
        return {"ok": True, "result": {}}
    monkeypatch.setattr(tg, "call", fake)
    return calls


@pytest.fixture()
def client(db, sent):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


def headers(uid=111, name="Owner"):
    from app.auth import sign_init_data
    return {"X-Init-Data": sign_init_data({"id": uid, "first_name": name}, env.bot_token)}
