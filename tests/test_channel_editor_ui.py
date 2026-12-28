"""Channel settings round-trip through the mobile editor and the real API."""
from datetime import datetime

import pytest
from playwright.sync_api import expect

from app import core
from app.models import Account
from tests.mobile import CHROME, mobile_page
from tests.test_planner import post
from tests.test_video_links import setup_route


@pytest.mark.skipif(not CHROME, reason="Chromium is not installed")
@pytest.mark.parametrize("lang,width,theme", [("ru", 390, "dark"), ("en", 360, "light")])
def test_edit_channel_on_phone(client, db, lang, width, theme):
    core.put(db, "lang", lang)
    channel = setup_route(db)
    first = channel.targets[0]
    second, extra = [Account(name=name, profile_id=channel.profile_id, platform="youtube")
                     for name in ("Shorts", "Travel")]
    db.add_all([second, extra])
    channel.targets.append(second)
    channel.source_kind, channel.source_ref = "youtube", "@travel"
    # This instant falls on the previous day in the phone's New York time zone.
    since = int(datetime.fromisoformat("2026-12-15T03:27:34+00:00").timestamp())
    channel.since = since
    schedule = {"windows": ["19:20-24:00"], "per_day": 2, "gap": 30, "jitter": 5, "delay": 0}
    channel.schedule = schedule
    db.flush()
    pending = post(db, (channel, second), since, status="approval")
    db.commit()

    with mobile_page(client, lang, width, theme) as page:
        page.goto("https://relay.test/app?tab=channels")
        row = page.locator(f'[data-channel="{channel.id}"]')
        row.click()
        form = page.locator("#chform")
        save = form.locator("button[type=submit]")
        history = form.locator("#history-option")

        def target(acc):
            return form.locator(f'input[name=target][value="{acc.id}"]')

        expect(form.locator("[name=since_date]")).to_have_value("2026-12-14")
        expect(form.locator("[data-b]")).to_have_value("00:00")
        expect(target(first)).to_be_checked()
        expect(target(second)).to_be_checked()
        expect(target(extra)).not_to_be_checked()
        expect(history).to_be_hidden()
        assert page.evaluate("document.querySelector('.sheet').scrollWidth <= innerWidth")

        target(extra).locator("+ .box").click()
        expect(history).to_be_visible()
        backfill = history.locator("[name=backfill]")
        expect(backfill).not_to_be_checked()
        history.locator("label").click()
        expect(backfill).to_be_checked()
        # Adding recent videos is a decision about this set of destinations.
        # It must not be silently reused when the selection changes.
        target(extra).locator("+ .box").click()
        expect(history).to_be_hidden()
        target(extra).locator("+ .box").click()
        expect(history).to_be_visible()
        expect(backfill).not_to_be_checked()
        target(extra).locator("+ .box").click()
        expect(history).to_be_hidden()

        form.locator("input[name=name]").fill("Renamed")
        target(second).locator("+ .box").click()
        expect(history).to_be_hidden()
        dialogs = []

        def cancel(dialog):
            dialogs.append(dialog.type)
            dialog.dismiss()

        page.once("dialog", cancel)
        save.click()
        assert dialogs == ["confirm"]
        expect(form).to_be_visible()
        expect(save).to_be_enabled()
        db.refresh(channel)
        db.refresh(pending)
        assert channel.name != "Renamed" and pending.status == "approval"
        assert {a.id for a in channel.targets} == {first.id, second.id}

        target(second).locator("+ .box").click()
        expect(history).to_be_hidden()
        save.click()
        expect(row).to_contain_text("Renamed")
        db.refresh(channel)
        db.refresh(pending)
        assert channel.since == since and channel.schedule == schedule
        assert {a.id for a in channel.targets} == {first.id, second.id}
        assert pending.status == "approval"
