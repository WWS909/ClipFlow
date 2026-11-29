"""The TikTok Studio upload steps against a small imitation of the page.

The real page changes; this checks our own logic: the file goes in, the
caption and the hashtags are typed, we wait for "Post" to come alive, press
it, accept the confirmation and read the new video's link.
"""

import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import browser
from app.config import settings as env
from app.uploaders import Job, SessionExpired, tiktok_web

CHROME = shutil.which("google-chrome") or shutil.which("chromium")

UPLOAD = """<!doctype html><body>
<input type=file id=f>
<div class="public-DraftEditor-content" contenteditable="true" id=cap style="min-height:40px;border:1px solid"></div>
<div class="button-group"><button data-e2e="post_video_button" id=post disabled>Post</button></div>
<div id=modal style="display:none"><button onclick="location='/tiktokstudio/content'">Post now</button></div>
<script>
document.getElementById('f').onchange = () => setTimeout(() => document.getElementById('post').disabled = false, 1500);
document.getElementById('post').onclick = () => {
  fetch('/caption', {method: 'POST', body: document.getElementById('cap').innerText});
  document.getElementById('modal').style.display = 'block';
};
</script></body>"""
CONTENT = '<!doctype html><body><a href="/@me/video/7412345678901234567">new</a></body>'


class Handler(BaseHTTPRequestHandler):
    captions: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/login"):
            body = "<body>login</body>"
        else:
            body = CONTENT if "content" in self.path else UPLOAD
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        Handler.captions.append(self.rfile.read(n).decode())
        self.send_response(204)
        self.end_headers()


@pytest.fixture()
def fake_site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.mark.skipif(not CHROME, reason="no browser here")
def test_publish_on_imitation(tmp_path, monkeypatch, fake_site):
    pytest.importorskip("playwright")
    from app import montage
    monkeypatch.setattr(env, "browser_path", CHROME)
    monkeypatch.setattr(env, "data_dir", tmp_path)
    monkeypatch.setattr(tiktok_web, "UPLOAD_URL", fake_site + "/tiktokstudio/upload")
    acc = SimpleNamespace(id=1, platform="tiktok", proxy="")
    browser.session_file(1).write_text(json.dumps({"cookies": [], "origins": []}))
    clip = montage.test_video(tmp_path / "c.mp4", 3)
    res = tiktok_web.publish(acc, Job(path=clip, caption="Первая строка\n\n#vpn #кот",
                                      shot=tmp_path / "shot.png"))
    assert res.url.endswith("/video/7412345678901234567") and res.remote_id == "7412345678901234567"
    typed = Handler.captions[-1]
    assert "Первая строка" in typed and "#vpn" in typed and "#кот" in typed


@pytest.mark.skipif(not CHROME, reason="no browser here")
def test_redirect_to_login_means_expired(tmp_path, monkeypatch, fake_site):
    pytest.importorskip("playwright")
    monkeypatch.setattr(env, "browser_path", CHROME)
    monkeypatch.setattr(env, "data_dir", tmp_path)
    monkeypatch.setattr(tiktok_web, "UPLOAD_URL", fake_site + "/login?redirect=upload")
    acc = SimpleNamespace(id=2, platform="tiktok", proxy="")
    browser.session_file(2).write_text(json.dumps({"cookies": [], "origins": []}))
    with pytest.raises(SessionExpired):
        tiktok_web.publish(acc, Job(path=Path(__file__), caption="x", shot=tmp_path / "s.png"))
    assert (tmp_path / "s.png").exists()                        # a picture of what went wrong
