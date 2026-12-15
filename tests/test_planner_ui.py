"""Drive the mobile mini app against the test API, without a Telegram connection."""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from app import core, planner
from app.models import Account, Channel, Profile
from tests.conftest import headers
from tests.test_planner import ZONE, post, setup

CHROME = shutil.which("google-chrome") or shutil.which("chromium")


@pytest.mark.skipif(not CHROME, reason="Chromium is not installed")
@pytest.mark.parametrize("lang,width,theme", [("ru", 390, "dark"), ("en", 360, "light")])
def test_mobile_calendar(client, db, monkeypatch, lang, width, theme):
    core.put(db, "lang", lang)
    ch, acc = setup(db, "Вертикальные видео")
    acc.handle = "@north_demo"
    profile = db.get(Profile, ch.profile_id)
    profile.name = "Север"
    yt = Account(profile_id=profile.id, platform="youtube", handle="@city_demo", status="ok")
    other = Channel(profile_id=profile.id, name="Путешествия", source_kind="manual")
    db.add_all([other, yt])
    db.flush()
    start = datetime.now(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(planner, "now", lambda: int(start.timestamp()) + 16 * 3600)
    monday = start - timedelta(days=start.weekday())

    def add(pair, when, name, status):
        ts = int(when.timestamp())
        return post(db, pair, ts, name, status=status, published_at=ts if status in ("published", "draft") else 0)

    add((other, yt), start + timedelta(hours=9, minutes=20), "На рассвете у маяка", "published")
    add((ch, acc), start + timedelta(hours=12), "Снег в декабре", "draft")
    moving = add((ch, acc), start + timedelta(hours=18, minutes=30), "Ночной трамвай", "scheduled")
    add((other, yt), start + timedelta(hours=21), "Огни набережной", "scheduled")
    for i, n in enumerate([3, 1, 2, 0, 4, 3, 2]):
        d = monday + timedelta(days=i)
        if d != start:
            for j in range(n):
                add((ch, acc), d + timedelta(hours=9 + j*2), f"Городские истории {j+1}",
                    "published" if d < start else "scheduled")
    moving.clip.duration = 23
    moving.caption = "Последний рейс по старому городу. Какой маршрут снять следующим?"
    db.commit()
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
        r.fulfill(status=res.status_code, content_type=res.headers.get("content-type", ""), body=res.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True,
                                timezone_id="America/New_York", locale="ru-RU" if lang == "ru" else "en-GB")
        page.set_default_timeout(5000)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", route)
        page.add_init_script("window.Telegram={WebApp:{ready(){},expand(){},onEvent(){},"
                             "BackButton:{onClick(){},show(){},hide(){}},colorScheme:" + json.dumps(theme)
                             + ",initData:" + json.dumps(headers()["X-Init-Data"]) + "}}")
        page.goto(f"https://relay.test/app?tab=calendar&profile={profile.id}")
        find = page.locator
        rows = find(".cal-row")
        expect(rows).to_have_count(4)
        expect(find(".cal-date")).to_have_count(7)
        expect(rows.nth(2)).to_contain_text("18:30")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator(".cal-top button").last.click()
        expect(rows).to_have_count(0)
        find("#cal-pick").fill(start.date().isoformat())
        expect(rows).to_have_count(4)
        find(".cal-top button").first.click()
        expect(rows).to_have_count(0)
        find("[data-date='']").click()
        expect(rows).to_have_count(4)
        find("[data-act=calendar-filter]").click()
        find("[name=queue_account]").select_option(str(acc.id))
        find("#queue-search [name=search]").fill("ТРАМВАЙ")
        find("#queue-search [type=submit]").click()
        expect(rows).to_have_count(1)
        rows.click()
        find(".sheet details summary").click()
        expect(find("#slot-label")).to_contain_text(ZONE.key)
        find("[data-v=device]").click()
        expect(find("#slot-label")).to_contain_text("America/New_York")
        find("[data-v=schedule]").click()
        expect(find("#slot-label")).to_contain_text(ZONE.key)
        target = start + timedelta(days=3, hours=16, minutes=30)
        find("#post-slot input[type=datetime-local]").fill(target.strftime("%Y-%m-%dT%H:%M"))
        confirm = find("#post-slot button[type=submit]")
        confirm.click()
        expect(find("#post-slot-result")).to_contain_text("America/New_York")
        expect(find("#post-slot-result")).to_contain_text(ZONE.key)
        db.refresh(moving)
        assert moving.scheduled_at != int(target.timestamp())
        confirm.click()
        expect(find(".cal-date[aria-pressed=true]")).to_have_attribute("data-date", target.date().isoformat())
        db.refresh(moving)
        assert moving.scheduled_at == int(target.timestamp())
        expect(rows).to_have_count(1)
        find("[data-act=calendar-filter]").click()
        find("[data-act=queue-clear]").click()
        expect(find("#queue-search [name=search]")).to_have_value("")
        find("[data-act=calendar-close]").click()
        expect(find("[data-seg=qtab] [data-v=scheduled]")).to_have_attribute("aria-pressed", "true")
        find("[data-act=calendar-open]").click()
        expect(rows).to_have_count(3)
        find("[data-tab=air]").click()
        find("[data-q=calendar]").click()
        expect(rows).to_have_count(3)
        assert not errors
        browser.close()
