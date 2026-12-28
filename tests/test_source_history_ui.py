"""Source history in the Mini App, including a deep link from an import."""
import pytest
from playwright.sync_api import expect

from app import core
from app.models import Clip, Item, Post
from tests.mobile import CHROME, mobile_page
from tests.test_source_history import source
from tests.test_video_links import TT, WATCH

pytestmark = pytest.mark.skipif(not CHROME, reason="Chromium is not installed")


@pytest.mark.parametrize("lang,width,theme", [("ru", 360, "dark"), ("en", 390, "light")])
def test_restore_from_duplicate_keeps_pending_import(client, db, lang, width, theme):
    core.put(db, "lang", lang)
    channel, item, _ = source(db)
    with mobile_page(client, lang, width, theme) as page:
        find = page.locator
        page.goto("https://relay.test/app?tab=channels")
        find("[data-act=add-url]").click()
        find("#links-form textarea").fill(WATCH + "\n" + TT)
        submit = find("#links-form button[type=submit]")
        submit.click()
        duplicate = find("button[data-result=exists]")
        expect(duplicate).to_have_attribute("data-show-source", str(item.id))
        duplicate.click()
        restore = find("#source-card [data-restore]")
        expect(restore).to_be_visible()
        expect(find("#source-card")).to_contain_text("TikTok Studio")
        assert page.evaluate("document.querySelector('#source-card').scrollWidth <= innerWidth")
        page.once("dialog", lambda d: d.dismiss())
        restore.click()
        db.refresh(item)
        assert item.status == "skipped"
        page.once("dialog", lambda d: d.accept())
        restore.click()
        expect(restore).to_have_count(0)
        db.refresh(item)
        assert item.status == "new" and item.error == ""
        assert db.query(Item).count() == 1
        find(".sheet").last.locator("[data-close]").click()
        expect(find("[data-result=ready] input")).to_be_checked()
        expect(submit).to_contain_text("1")
        submit.click()
        expect(find("#links-queue")).to_be_visible()
        assert db.query(Item).count() == 2


def test_history_search_parts_and_post(client, db, tmp_path):
    core.put(db, "lang", "ru")
    channel, item, _ = source(db, "done")
    item.title = "Москва " * 60
    for idx in range(26):
        db.add(Item(channel_id=channel.id, source_vid=f"other-{idx}", title=f"Other {idx}", status="skipped"))
    file = tmp_path / "last.jpg"
    file.write_bytes(b"cover")
    for part in range(1, 12):
        clip = Clip(item_id=item.id, part=part, parts=11, path="missing", thumb=str(file) if part == 11 else "")
        db.add(clip)
    db.flush()
    post = Post(clip_id=clip.id, account_id=channel.targets[0].id, channel_id=channel.id, status="published")
    db.add(post)
    db.commit()
    with mobile_page(client, "ru", 360, "dark") as page:
        find = page.locator
        page.goto("https://relay.test/app?tab=queue")
        find("[data-act=source-history]").click()
        rows = find("#history-list [data-show-source]")
        expect(rows).to_have_count(25)
        find("#history-list [data-offset='25']").click()
        expect(rows).to_have_count(2)
        find("#history-form [name=status]").select_option("skipped")
        expect(rows).to_have_count(25)
        find("#history-form [name=status]").select_option("")
        find("#history-form [name=search]").fill(WATCH)
        find("#history-form button[type=submit]").click()
        expect(rows).to_have_count(1)
        rows.click()
        expect(find("#source-card [data-part]")).to_have_count(10)
        find("#source-card [data-offset='10']").click()
        expect(find("#source-card [data-part='11']")).to_be_visible()
        expect(find("#source-card a[download]")).to_have_count(1)
        expect(find("#source-card [data-restore]")).to_have_count(0)
        assert page.evaluate("document.querySelector('#source-card').scrollWidth <= innerWidth")
        find(f"#source-card [data-post='{post.id}']").click()
        expect(find("#pcap")).to_be_visible()
        find(".sheet").last.locator("[data-close]").click()
        expect(find("#source-card [data-part='11']")).to_be_visible()
        find("#source-card [data-offset='0']").click()
        expect(find("#source-card [data-part='1']")).to_be_visible()
