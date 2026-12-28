"""Edit a queued TikTok caption through the real mobile UI and local API."""

import pytest
from playwright.sync_api import expect

from app import core
from app.models import now
from tests.mobile import CHROME, mobile_page
from tests.test_planner import post, setup


@pytest.mark.skipif(not CHROME, reason="Chromium is not installed")
@pytest.mark.parametrize("lang,width,theme", [("ru", 390, "dark"), ("en", 360, "light")])
def test_caption_before_approval(client, db, lang, width, theme):
    core.put(db, "lang", lang)
    channel, account = setup(db)
    channel.targets = [account]
    original = "Первый кадр 🎬"
    row = post(db, (channel, account), 0, status="approval", caption=original)
    db.commit()
    with mobile_page(client, lang, width, theme) as page:
        path = f"/api/app/posts/{row.id}"
        actions = []

        def record(request):
            if request.method == "POST" and request.url.endswith(path):
                actions.append(request.post_data_json["action"])

        page.on("request", record)
        page.goto("https://relay.test/app?tab=queue")
        find = page.locator
        card = find(f"#qlist [data-post='{row.id}']")
        card.click()
        editor = find("#pcap")
        count = find("#caption-count")
        save = find("[data-pa=caption]")
        approve = find("[data-pa=approve]")
        expect(editor).to_have_value(original)
        expect(count).to_have_text(f"{len(original)} / 2200")
        editor.fill("   ")
        expect(save).to_be_disabled()

        # A non-BMP emoji counts as one code point on both client and server.
        draft = "я" * 2199 + "🎬"
        editor.fill(draft + "!")
        expect(count).to_have_text("2201 / 2200")
        expect(save).to_be_disabled()
        editor.fill("  " + draft + "\n")
        expect(count).to_have_text("2200 / 2200")
        expect(save).to_be_enabled()
        for button in (find("[data-pa=now]"), approve):
            button.click()
            expect(find("#toast.bad.show")).to_contain_text("сохрани" if lang == "ru" else "Save")
        assert not actions
        db.refresh(row)
        assert row.status == "approval" and row.caption == original

        save.click()
        expect(editor).to_have_value(draft)
        db.refresh(row)
        assert row.status == "approval" and row.caption == draft
        before = now()
        approve.click()
        expect(editor).to_have_count(0)
        expect(card).to_have_count(0)
        assert actions == ["caption", "approve"]
        db.refresh(row)
        assert row.status == "scheduled" and row.scheduled_at > before and row.caption == draft
        find("[data-seg=qtab] [data-v=scheduled]").click()
        card.click()
        expect(editor).to_have_value(draft)
