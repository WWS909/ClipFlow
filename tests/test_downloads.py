"""Media attachments stay separate from playback and require the right profile."""
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from app import api
from app.models import Member, Profile, now
from tests.conftest import headers
from tests.mobile import CHROME, live_page, mobile_page
from tests.test_planner import post, setup


def make_clip(db, tmp_path):
    channel, account = setup(db)
    channel.targets = [account]
    row = post(db, (channel, account), now(), status="approval", caption="My edit")
    video, thumb = tmp_path / "part2.mp4", tmp_path / "part2.jpg"
    video.write_bytes(b"0123456789")
    thumb.write_bytes(b"thumbnail")
    row.clip.path, row.clip.thumb = str(video), str(thumb)
    row.clip.part, row.clip.parts = 2, 3
    db.commit()
    return row, video, thumb


def test_downloads_are_scoped_signed_and_support_ranges(client, db, tmp_path):
    row, video, thumb = make_clip(db, tmp_path)
    path = f"/api/app/posts/{row.id}"
    other = Profile(name="Outside")
    db.add(other)
    db.flush()
    db.add(Member(tg_id=232, role="viewer", profiles=[other.id]))
    db.commit()
    assert client.get(path, headers=headers(232)).status_code == 404
    details = client.get(path, headers=headers()).json()
    mp4, cover = details["files"]
    assert mp4["name"] == f"ClipFlow-{row.clip_id}-part-2-of-3.mp4" and mp4["size"] == 10
    assert cover["name"].endswith("-cover.jpg")
    assert client.get(cover["url"]).content == thumb.read_bytes()
    assert "content-disposition" not in client.get(details["video"]).headers
    assert client.get(mp4["url"].replace("/export/", "/cover/")).status_code == 403
    assert client.get(api.sign("export", str(row.clip_id), hours=-1)).status_code == 403
    head = client.head(mp4["url"])
    assert head.headers["access-control-allow-origin"] == "https://web.telegram.org"
    assert head.headers["content-disposition"] == f'attachment; filename="{mp4["name"]}"'
    partial = client.get(mp4["url"], headers={"Range": "bytes=5-7"})
    assert partial.status_code == 206 and partial.content == b"567"
    thumb.unlink()
    video.unlink()
    assert client.get(mp4["url"]).status_code == 404
    assert not client.get(path, headers=headers()).json()["files"]


@pytest.mark.skipif(not CHROME, reason="Chromium is not installed")
def test_native_download_and_plain_link(client, db, tmp_path):
    row, _, _ = make_clip(db, tmp_path)
    with mobile_page(client, "ru", 360, "dark") as page:
        page.goto(f"https://relay.test/app?post={row.id}")
        links = page.locator(".sheet a[download]")
        expect(links).to_have_count(2)
        assert page.evaluate("document.querySelector('.sheet').scrollWidth <= innerWidth")
        assert urlsplit(links.last.get_attribute("href")).path.startswith("/media/cover/")
        page.evaluate("""() => {
            window.calls = [];
            Telegram.WebApp.isVersionAtLeast = v => v === "8.0";
            Telegram.WebApp.downloadFile = data => calls.push(data);
        }""")
        links.first.click()
        call, = page.evaluate("calls")
        assert call["url"].startswith("https://relay.test/media/export/")
        assert call["file_name"].endswith("part-2-of-3.mp4")


@pytest.mark.skipif(not CHROME, reason="Chromium is not installed")
def test_browser_download_transfers_actual_file(client, db, tmp_path):
    # Browser downloads do not reliably go through page.route. Serve the signed
    # file on loopback from the actual app with startup jobs disabled.
    row, _, thumb = make_clip(db, tmp_path)
    cover = client.get(f"/api/app/posts/{row.id}", headers=headers()).json()["files"][1]
    with live_page() as (page, base):
        page.goto(f"{base}/app?post={row.id}")
        with page.expect_download() as download:
            page.locator(".sheet a[download]").last.click()
        assert download.value.suggested_filename == cover["name"]
        assert download.value.path().read_bytes() == thumb.read_bytes()
