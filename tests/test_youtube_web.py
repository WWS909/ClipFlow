"""The YouTube Studio upload steps against a small imitation of the page."""

import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from app import browser, montage
from app.config import settings as env
from app.uploaders import Job, SessionExpired, youtube_web

CHROME = shutil.which("google-chrome") or shutil.which("chromium")

PAGE = """<!doctype html><body>
<input type=file id=f>
<div id="title-textarea" style="display:none"><div id="textbox" contenteditable="true"></div></div>
<div id="description-textarea"><div id="textbox" contenteditable="true"></div></div>
<tp-yt-paper-radio-button name="VIDEO_MADE_FOR_KIDS_NOT_MFK" onclick="kids='no'">not for kids</tp-yt-paper-radio-button>
<button id="next-button" onclick="step++; if (step >= 3) document.getElementById('vis').style.display='block'">Next</button>
<div id="vis" style="display:none">
  <tp-yt-paper-radio-button name="PUBLIC" onclick="vis='PUBLIC'">Public</tp-yt-paper-radio-button>
  <tp-yt-paper-radio-button name="UNLISTED" onclick="vis='UNLISTED'">Unlisted</tp-yt-paper-radio-button>
</div>
<span class="progress-label" id="prog">Uploading 10%</span>
<a id="link" href="https://youtu.be/AbCdEfGhIjK">link</a>
<button id="done-button" onclick="done()">Publish</button>
<script>
let step = 0, kids = '', vis = '';
document.getElementById('f').onchange = () => {
  document.getElementById('title-textarea').style.display = 'block';
  setTimeout(() => document.getElementById('prog').innerText = 'Checks complete. No issues found.', 2500);
};
function done() {
  fetch('/result', {method: 'POST', body: JSON.stringify({
    title: document.querySelector('#title-textarea #textbox').innerText,
    description: document.querySelector('#description-textarea #textbox').innerText, kids, vis})});
  document.body.insertAdjacentHTML('beforeend', '<ytcp-button id="close-button">Close</ytcp-button>');
}
</script></body>"""


class Handler(BaseHTTPRequestHandler):
    results: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = "<body>sign in</body>" if "signin" in self.path else PAGE
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        Handler.results.append(json.loads(self.rfile.read(n)))
        self.send_response(204)
        self.end_headers()


@pytest.fixture()
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture()
def account(tmp_path, monkeypatch):
    pytest.importorskip("playwright")
    monkeypatch.setattr(env, "browser_path", CHROME)
    monkeypatch.setattr(env, "data_dir", tmp_path)
    acc = SimpleNamespace(id=1, platform="youtube", proxy="")
    browser.session_file(1).write_text(json.dumps({"cookies": [], "origins": []}))
    return acc


@pytest.mark.skipif(not CHROME, reason="no browser here")
def test_youtube_publish_on_imitation(tmp_path, monkeypatch, site, account):
    monkeypatch.setattr(youtube_web, "UPLOAD_URL", site + "/upload")
    clip = montage.test_video(tmp_path / "c.mp4", 3)
    res = youtube_web.publish(account, Job(path=clip, title="Заголовок ролика", caption="Описание\n#vpn",
                                           options={"visibility": "unlisted"}, shot=tmp_path / "s.png"))
    assert res.url == "https://www.youtube.com/shorts/AbCdEfGhIjK" and res.remote_id == "AbCdEfGhIjK"
    got = Handler.results[-1]
    assert got["title"] == "Заголовок ролика" and "#vpn" in got["description"]
    assert got["kids"] == "no" and got["vis"] == "UNLISTED"


@pytest.mark.skipif(not CHROME, reason="no browser here")
def test_youtube_sign_in_page_means_expired(tmp_path, monkeypatch, site, account):
    monkeypatch.setattr(youtube_web, "UPLOAD_URL", site + "/signin?continue=upload")
    with pytest.raises(SessionExpired):
        youtube_web.publish(account, Job(path=tmp_path, caption="x", shot=tmp_path / "s.png"))
