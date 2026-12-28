"""Use the mobile workflow against the local FastAPI app, without scheduling real posts."""
from datetime import datetime

import pytest
from playwright.sync_api import expect

from app import core
from app.models import Account
from tests.mobile import CHROME, mobile_page
from tests.test_planner import ZONE, post
from tests.test_series import create_rows

pytestmark = pytest.mark.skipif(not CHROME, reason="Chromium is not installed")


@pytest.mark.parametrize("lang,width,theme,state", [("ru", 360, "dark", "approval"), ("en", 390, "light", "scheduled")])
def test_series_flow(client, db, tmp_path, lang, width, theme, state):
    core.put(db, "lang", lang)
    ch, acc, rows, params, ts = create_rows(db, tmp_path, status=state)
    original = [p.scheduled_at for p in rows]
    ch.name, acc.name = "Архив", "Север"
    direct = Account(platform="tiktok", profile_id=ch.profile_id, name="Direct", method="api", api={"mode":"direct"})
    ch.targets.append(direct)
    db.flush()
    excluded = post(db, (ch, direct), 0, status=state)
    excluded.clip.path = rows[0].clip.path
    db.commit()
    with mobile_page(client, lang, width, theme) as page:
        page.goto("https://relay.test/app?tab=queue")
        find = page.locator
        if state == "scheduled":
            find("[data-seg=qtab] [data-v=scheduled]").click()
        find("#plan-series").click()
        submit = find("#series button[type=submit]")
        expect(submit).to_be_disabled()
        expect(find("#series [name=post]")).to_have_count(3)
        find("#series [data-v=device]").click()
        expect(find("#series-zone")).to_contain_text("America/New_York")
        find("#series [data-v=schedule]").click()
        expect(find("#series-zone")).to_contain_text(ZONE.key)
        find("#series [name=first]").fill(params["local_time"])
        find("#series [name=interval]").fill("120")
        find("#series-all").click()
        expect(submit).to_contain_text("3")
        find("#series .check").nth(1).click()
        expect(submit).to_contain_text("2")
        assert page.evaluate("document.querySelector('#series').scrollWidth <= innerWidth")
        submit.click()
        planned = find("[data-planned]")
        expect(planned).to_have_count(2)
        expect(planned.first).to_contain_text("10:00")
        expect(planned.last).to_contain_text("12:00")
        planned.first.locator("summary").click()
        expect(planned.first.locator(".copy")).to_have_text(rows[0].caption)
        db.expire_all()
        assert [p.scheduled_at for p in rows] == original
        find("#series-edit").click()
        expect(find("#series [name=post]:checked")).to_have_count(2)
        find("#series [name=interval]").fill("90")
        submit.click()
        expect(planned.last).to_contain_text("11:30")
        assert page.evaluate("document.querySelector('#series').scrollWidth <= innerWidth")
        submit.click()
        expect(find("#series-calendar")).to_be_visible()
        db.expire_all()
        assert [p.scheduled_at for p in rows] == [ts, original[1], ts+5400]
        assert rows[1].status == state and excluded.status == state
        find("#series-calendar").click()
        expect(find(".cal-date[aria-pressed=true]")).to_have_attribute(
            "data-date", datetime.fromtimestamp(ts, ZONE).date().isoformat())
        expect(find(f".cal-row[data-post='{rows[0].id}']")).to_be_visible()
