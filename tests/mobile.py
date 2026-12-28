"""Mobile Chromium fixture with local FastAPI routing and no external requests."""
import json
import shutil
from contextlib import contextmanager
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from tests.conftest import headers

CHROME = shutil.which("google-chrome") or shutil.which("chromium")


@contextmanager
def mobile_page(client, lang, width, theme):
    errors = []

    def route(r):
        url, req = urlsplit(r.request.url), r.request
        if url.hostname != "relay.test":
            return r.abort()
        headers = {k: v for k, v in req.headers.items() if k.startswith("x-") or k == "content-type"}
        res = client.request(req.method, url.path + ("?" + url.query if url.query else ""),
                             headers=headers, content=req.post_data)
        if res.status_code >= 400:
            errors.append((url.path, res.status_code))
        r.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, accept_downloads=True,
                                timezone_id="America/New_York", locale="ru-RU" if lang == "ru" else "en-GB")
        page.set_default_timeout(5000)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", route)
        page.add_init_script("window.Telegram={WebApp:{ready(){},expand(){},onEvent(){},"
                             "BackButton:{onClick(){},show(){},hide(){}},colorScheme:" + json.dumps(theme)
                             + ",initData:" + json.dumps(headers()["X-Init-Data"]) + "}}")
        try:
            yield page
            assert not errors
        finally:
            browser.close()


@contextmanager
def live_page(lang="ru", width=360, theme="dark"):
    """Serve multipart uploads and downloads over loopback, including binary bodies."""
    import socket
    import threading
    import time

    import uvicorn
    from app.main import app

    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", ws="none"))
    errors = []
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(.01)
            assert server.started
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox", "--disable-dev-shm-usage"])
                page = browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, accept_downloads=True,
                                        timezone_id="America/New_York", locale="ru-RU" if lang == "ru" else "en-GB")
                page.set_default_timeout(10000)
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
                page.add_init_script("window.Telegram={WebApp:{ready(){},expand(){},onEvent(){},"
                                     "BackButton:{onClick(){},show(){},hide(){}},colorScheme:" + json.dumps(theme)
                                     + ",initData:" + json.dumps(headers()["X-Init-Data"]) + "}}")
                try:
                    yield page, origin
                    assert not errors
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=5)
