"""Mobile editing and publication reports with real local downloads."""
import re
from pathlib import Path

import pytest
from PIL import Image
from playwright.sync_api import expect

from app import core, jobs, montage
from app.models import Account, ClipExport, Post, now
from tests.mobile import CHROME, live_page
from tests.test_edit_jobs import queued_clip
from tests.test_insights import _add, _read
from tests.test_montage_regression import ffmpeg
from tests.test_phone_ui import fit
from tests.test_video_links import setup_route

pytestmark = pytest.mark.skipif(not CHROME, reason="Chromium is not installed")


@ffmpeg
def test_edit_from_queue_then_remove_copy(client, db, tmp_path, monkeypatch):
    video_clip = queued_clip(db, tmp_path)
    core.put(db, "lang", "ru")
    monkeypatch.setattr(montage, "VW", 90)
    monkeypatch.setattr(montage, "VH", 160)
    src = Path(video_clip.path)
    montage.run(["-f", "lavfi", "-i", "nullsrc=s=160x90:r=30:d=2,geq=lum='40+50*mod(N,4)':cb=128:cr=128",
                 "-f", "lavfi", "-i", "anullsrc=d=2", *montage.FINAL, str(src)])
    original = src.read_bytes()
    post = db.query(Post).one()
    when = post.scheduled_at
    with live_page(width=320) as (page, base):
        find = page.locator
        page.goto(f"{base}/app?post={post.id}")
        find("[data-cut]").click()
        expect(find("#cut-focus")).to_be_hidden()
        for key, value in [("start", "0.25"), ("end", "1.75")]:
            field = find(f"#cut-editor [name={key}]")
            field.fill(value)
            field.blur()
        expect(find("#cut-length")).to_contain_text("1.5")
        find("#cut-format [data-v=fill]").click()
        expect(find("#cut-focus")).to_be_visible()
        find("#cut-focus input").press("ArrowRight")
        find("#cut-editor [name=silent]").evaluate("el=>el.click()")
        find("#cut-editor [name=cursor]").evaluate("el=>{el.value=1200;el.dispatchEvent(new Event('input'))}")
        find('[data-step="1"]').click()
        expect(find("#cut-position")).to_contain_text("0:01.233")
        find('[data-step="1"]').click()
        expect(find("#cut-position")).to_contain_text("0:01.267")
        find('[data-step="-1"]').click()
        find("[data-set=cover]").click()
        expect(find("#cut-editor [name=cover]")).to_have_value("1.233")
        video = find("#cut-editor video")
        # Some Chromium builds provide no H.264 decoder. Numeric entry and
        # server-side frame selection must work on those builds as well.
        preview = None
        if video.evaluate("v=>!!v.canPlayType('video/mp4; codecs=\"avc1.42E01E\"')"):
            page.wait_for_function("""() => {
                const v=document.querySelector("#cut-editor video");
                return !v.seeking && v.readyState>=2 && v.currentTime>=1.233;
            }""")
            preview = video.evaluate("""v=>{
                const ctx=document.createElement('canvas').getContext('2d');
                ctx.drawImage(v,0,0);
                return ctx.getImageData(80,45,1,1).data[0];
            }""")
            assert round((preview - 28) / 58) == 37 % 4
        fit(page)
        find("#cut-editor [data-create]").click()
        expect(find("#cut-job [data-hide]")).to_be_visible()
        db.expire_all()
        job = db.query(ClipExport).one()
        assert job.settings["focus"] == 51 and job.settings["mute"] and job.settings["cover_ms"] == 1233
        jobs.job_edits(db)
        links = find("#cut-job a[download]")
        expect(links).to_have_count(2, timeout=10000)
        for index, suffix in enumerate((".mp4", ".jpg")):
            with page.expect_download() as result:
                links.nth(index).click()
            assert result.value.suggested_filename.endswith(suffix)
            assert result.value.path().stat().st_size > 100
            if suffix == ".jpg":
                with Image.open(result.value.path()) as image:
                    pixel = image.convert("L").getpixel((45, 80))
                    assert round((pixel - 28) / 58) == 37 % 4
                    if preview is not None:
                        assert abs(pixel - preview) < 8
        find("#cut-job [data-again]").click()
        expect(find("#cut-job")).to_have_count(0)
        expect(find("#cut-editor")).to_have_count(1)
        expect(find("#cut-editor [name=start]")).to_have_value("0.25")
        page.goto(base + "/app?tab=more")
        find("[data-act=cuts]").click()
        find("#cut-list [data-result-id]").click()
        expect(find("#cut-job a[download]")).to_have_count(2)
        page.once("dialog", lambda dialog: dialog.accept())
        find("#cut-job [data-drop]").click()
        expect(find("#cut-list .empty")).to_be_visible()
        fit(page)
    db.expire_all()
    assert not db.query(ClipExport).count() and src.read_bytes() == original
    assert (post.status, post.scheduled_at, post.caption) == ("scheduled", when, "Старая подпись")


def test_ninety_day_chart_and_filtered_mobile_report(client, db):
    core.put(db, "lang", "en")
    ch = setup_route(db)
    youtube = Account(profile_id=ch.profile_id, name="YouTube channel", platform="youtube")
    published = now() - 1
    visible = _add(db, (ch, ch.targets[0]), views=45, comments=0, title="Studio", stamp=published)
    _add(db, (ch, youtube), views=200, comments=11, title="Travel", stamp=published)
    db.commit()
    with live_page("en", width=340, theme="light") as (page, base):
        find = page.locator
        page.goto(base + "/app?tab=more")
        find("[data-act=stats]").click()
        expect(find("#ins-bars i")).to_have_count(7)
        find('[data-seg=sdays] [data-v="90"]').click()
        expect(find("#ins-bars i")).to_have_count(90)
        find("[data-seg=splatform] [data-v=tiktok]").click()
        expect(find("#insights [data-post]")).to_have_count(1)
        find("[data-metric=comments]").click()
        expect(find("#ins-bars .zero")).to_have_count(1)
        expect(find("#ins-day")).to_have_attribute("aria-valuetext", re.compile(r".+ · 0$"))
        find("#ins-day").press("Home")
        expect(find("#ins-readout b")).to_have_text("—")
        fit(page)
        with page.expect_download() as result:
            find("#insights a[download]").click()
        assert "tiktok-90d" in result.value.suggested_filename
        _, row = _read(result.value.path().read_bytes())
        assert row[0] == str(visible.id) and "Travel" not in row
