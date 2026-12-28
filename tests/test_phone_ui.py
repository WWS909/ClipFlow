"""Real multipart requests, interrupted transfers and a mobile ZIP download."""
import json
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException
from playwright.sync_api import expect

from app import core, montage, phone_upload, pipeline
from app.models import Item
from tests.mobile import CHROME, live_page
from tests.test_montage_regression import ffmpeg
from tests.test_video_links import setup_route

pytestmark = pytest.mark.skipif(not CHROME, reason="Chromium is not installed")


def video(tmp_path, name, seconds=1):
    out = tmp_path / name
    montage.run(["-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=24:duration={seconds}", str(out)])
    return out


def fit(page):
    assert page.evaluate("() => [...document.querySelectorAll('.sheet')].every(s=>s.scrollWidth<=innerWidth)")


@ffmpeg
def test_upload_two_edit_render_and_download(client, db, monkeypatch, tmp_path):
    core.put(db, "lang", "ru")
    setup_route(db)
    monkeypatch.setattr(montage, "VW", 90)
    monkeypatch.setattr(montage, "VH", 160)
    first, second = video(tmp_path, "утро.mp4"), video(tmp_path, "налегке-😀.mp4", 2)
    with live_page(width=340) as (page, base):
        find = page.locator
        page.goto(base + "/app?tab=channels")
        find("[data-act=phone]").click()
        expect(find("#phone-route")).to_contain_text("TikTok Studio")
        find("#phone-files").set_input_files([first, second])
        find("#phone-files").set_input_files([first])
        expect(find("#phone-alert")).to_contain_text("Уже выбрано")
        expect(find("#phone-list [data-phone]")).to_have_count(2)
        find("[data-phone='0'] input").fill("Рассвет над лесом")
        fit(page)
        find("#phone-send").click()
        expect(find("#phone-queue")).to_be_visible()
        expect(find("#phone-list [data-show-source]")).to_have_count(2)
        items = db.query(Item).order_by(Item.id).all()
        assert [i.title for i in items] == ["Рассвет над лесом", "налегке-😀"]
        assert Path(items[0].raw_path).read_bytes() == first.read_bytes()
        assert Path(items[1].raw_path).read_bytes() == second.read_bytes()
        clip, = pipeline.process_item(db, items[0])
        find("#phone-list [data-show-source]").first.click()
        expect(find("#source-card")).to_contain_text("Файлы сохраняются")
        watch = find("#source-card [data-watch]")
        expect(find("#source-card video")).to_have_count(0)
        with page.expect_response(lambda r: "/media/clip/" in r.url) as played:
            watch.click()
        assert played.value.status in (200, 206)
        expect(watch).to_have_attribute("aria-expanded", "true")
        watch.click()
        expect(find("#source-card [data-player]")).to_have_count(0)
        find("[data-archive-view]").click()
        expect(find("[data-archive]")).to_contain_text("Видео 1 из 1")
        fit(page)
        with page.expect_download() as result:
            find("[data-archive] a[download]").click()
        assert result.value.suggested_filename == f"ClipFlow-{items[0].id}.zip"
        with zipfile.ZipFile(result.value.path()) as archive:
            assert archive.testzip() is None
            record = json.loads(archive.read("manifest.json"))["clips"][0]
            assert archive.read(record["video"]) == Path(clip.path).read_bytes()
            assert archive.read(record["cover"]) == Path(clip.thumb).read_bytes()
            assert archive.read(record["posts"][0]["caption"]).decode() == "Рассвет над лесом"
        find(".sheet").last.locator("[data-close]").click()
        find("#phone-queue").click()
        expect(find("[data-show-source]").first).to_be_visible()


@ffmpeg
def test_lost_response_looks_up_receipt_before_retransmission(client, db, tmp_path, monkeypatch):
    core.put(db, "lang", "en")
    channel = setup_route(db)
    first = video(tmp_path, "first.mp4")
    with live_page("en", 360, "light") as (page, base):
        find = page.locator
        uploads, checks = [], []

        original = phone_upload.save

        async def lost_reply(*args, **kwargs):
            item, created = await original(*args, **kwargs)
            uploads.append(item.id)
            if created:
                raise HTTPException(503, "response interrupted after commit")
            return item, created

        monkeypatch.setattr(phone_upload, "save", lost_reply)

        def fail_first_receipt(r):
            checks.append(r.request.url)
            if len(checks) == 1:
                r.abort()
            else:
                r.continue_()

        path = f"{base}/api/app/channels/{channel.id}/upload"
        page.route(path + "/*", fail_first_receipt)
        page.goto(base + "/app?tab=channels")
        find("[data-channel]").first.click()
        find(".sheet [data-act=phone]").click()
        find("#phone-files").set_input_files(first)
        find("#phone-send").click()
        expect(find("#phone-alert")).to_contain_text("Connection interrupted")
        fit(page)
        find("#phone-send").click()
        expect(find("#phone-queue")).to_be_visible()
        assert len(uploads) == 1 and len(checks) == 2 and checks[0] == checks[1]
        assert db.query(Item).count() == 1


@ffmpeg
def test_changed_settings_pause_until_review_and_reject_broken_video(client, db, tmp_path):
    channel = setup_route(db)
    core.put(db, "lang", "ru")
    bad = tmp_path / "broken.mp4"
    bad.write_bytes(b"not a video")
    good = video(tmp_path, "длинное-название-" * 4 + ".mp4")
    with live_page() as (page, base):
        find = page.locator
        page.goto(base + "/app?tab=channels")
        find("[data-act=phone]").click()
        expect(find("#phone-route")).to_contain_text("TikTok Studio")
        find("#phone-files").set_input_files([bad, good])
        channel.targets[0].name = "Изменено"
        db.commit()
        find("#phone-send").click()
        expect(find("#phone-alert")).to_contain_text("Канал изменился")
        expect(find("#phone-route")).to_contain_text("Изменено")
        assert db.query(Item).count() == 0
        find("#phone-send").click()
        expect(find("#phone-queue")).to_be_visible()
        expect(find("#phone-list .danger")).to_contain_text("Не удалось прочитать")
        assert db.query(Item).count() == 1
        fit(page)
        find("#phone-list [data-remove]").click()
        expect(find("#phone-list [data-phone]")).to_have_count(0)


@ffmpeg
def test_pause_between_files_and_continue_only_remaining(client, db, tmp_path):
    channel = setup_route(db)
    core.put(db, "lang", "ru")
    first, second = video(tmp_path, "one.mp4"), video(tmp_path, "two.mp4", 2)
    with live_page() as (page, base):
        find = page.locator
        page.goto(base + "/app?tab=channels")
        find("[data-act=phone]").click()
        expect(find("#phone-route")).to_contain_text("TikTok Studio")
        find("#phone-files").set_input_files([first, second])
        # Fire both actions in one browser turn, while the first upload is pending.
        page.evaluate("""() => {
          const button = document.querySelector("#phone-send");
          button.click();
          button.click();
        }""")
        expect(find("#phone-queue")).to_be_visible()
        expect(find("#phone-list [data-show-source]")).to_have_count(1)
        expect(find("#phone-send")).to_contain_text("Продолжить · 1")
        assert db.query(Item).one().title == "one"
        find("#phone-list input").fill("После паузы")
        find("#phone-send").click()
        expect(find("#phone-list [data-show-source]")).to_have_count(2)
        assert [r.title for r in db.query(Item).filter_by(channel_id=channel.id).order_by(Item.id)] == [
            "one", "После паузы"]


def test_file_selection_limits_and_no_targets(client, db):
    channel = setup_route(db)
    empty = setup_route(db)
    empty.name = "No destination"
    empty.targets = []
    db.commit()
    core.put(db, "lang", "en")
    with live_page("en", 320, "light") as (page, base):
        find = page.locator
        page.goto(base + "/app?tab=channels")
        find("[data-act=phone]").click()
        find("#phone select").select_option(str(empty.id))
        expect(find("#phone-pick")).to_be_disabled()
        find("#phone select").select_option(str(channel.id))
        expect(find("#phone-pick")).to_be_enabled()
        files = [{"name": f"test-{i}.mp4", "mimeType": "video/mp4",
                  "buffer": b"test" if i else b""} for i in range(12)]
        find("#phone-files").set_input_files(files)
        expect(find("#phone-list [data-phone]")).to_have_count(10)
        expect(find("#phone-send")).to_contain_text("Upload · 9")
        expect(find("#phone-list .danger")).to_contain_text("Cannot read")
        expect(find("#phone-alert")).to_contain_text("Over limit · 2")
        expect(find("#phone-pick")).to_be_hidden()
        fit(page)
        find("#phone-list [data-remove]").first.click()
        expect(find("#phone-pick")).to_be_visible()
        assert not db.query(Item).count()
