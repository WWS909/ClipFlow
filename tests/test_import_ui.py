import pytest
from playwright.sync_api import expect

from app import core
from app.models import Item
from tests.mobile import CHROME, mobile_page
from tests.test_video_links import SHORT, TT, WATCH, setup_route


@pytest.mark.skipif(not CHROME, reason="Chromium is not installed")
@pytest.mark.parametrize("lang,width,theme", [("ru", 390, "dark"), ("en", 360, "light")])
def test_review_and_import(client, db, lang, width, theme):
    core.put(db, "lang", lang)
    channel = setup_route(db)
    db.add(Item(channel_id=channel.id, source_vid="0LqL_B4PcJU", url="https://youtu.be/0LqL_B4PcJU"))
    db.commit()
    with mobile_page(client, lang, width, theme) as page:
        page.goto("https://relay.test/app?tab=channels")
        find = page.locator
        find('[data-act="add-url"]').click()
        editor = find("#links-form textarea")
        button = find("#links-form button[type=submit]")
        expect(button).to_be_disabled()
        editor.fill("\n".join([SHORT] * 31))
        expect(button).to_be_disabled()
        links = "\n".join([SHORT, TT, WATCH, "https://youtu.be/0LqL_B4PcJU", "https://youtube.com/@travel"])
        editor.fill(links)
        button.click()
        expect(find("[data-result=ready]")).to_have_count(2)
        for status in ["repeat", "exists", "invalid"]:
            expect(find(f"[data-result={status}]")).to_have_count(1)
        assert page.evaluate("document.querySelector('.sheet').scrollWidth <= innerWidth")
        assert db.query(Item).count() == 1
        find("#links-edit").click()
        editor.fill(links + "\n")
        expect(find("[data-result]")).to_have_count(0)
        button.click()
        find("[data-result=ready]").last.click()
        expect(button).to_contain_text("1")
        button.click()
        expect(find("#links-queue")).to_be_visible()
        assert db.query(Item).count() == 2
        find("#links-form [data-show-source]").click()
        expect(find("#source-card")).to_contain_text("6QSeE3C9soQ")
        find(".sheet").last.locator("[data-close]").click()
        find("#links-queue").click()
        expect(find("#qlist")).to_contain_text("6QSeE3C9soQ")
        expect(find("#qlist")).not_to_contain_text("7499999999999999999")

        row = db.query(Item).filter(Item.source_vid == "6QSeE3C9soQ").one()
        page.once("dialog", lambda d: d.accept())
        find("[data-source] [data-item-action=skip]").first.click()
        expect(find("#qlist")).not_to_contain_text("6QSeE3C9soQ")
        db.refresh(row)
        assert row.status == "skipped"
