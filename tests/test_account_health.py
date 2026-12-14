"""Regression tests for publishing safeguards. No real accounts or network."""

from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import bot, browser, jobs, pipeline, safety, scheduler, sources, stats, uploaders
from app.models import Account, ChannelCheck, Clip, Item, Member, Post, Profile, now
from app.uploaders import tiktok_api, youtube_web
from tests.conftest import headers
from tests.test_flow import make_channel

DAY = 86400


def add_post(db, ch, acc, path="/test", **values):
    item = Item(channel_id=ch.id, source_vid="v" + str(db.query(Item).count()), status="done")
    db.add(item)
    db.flush()
    clip = Clip(item_id=item.id, path=str(path), duration=15)
    db.add(clip)
    db.flush()
    post = Post(channel_id=ch.id, clip_id=clip.id, account_id=acc.id, **values)
    db.add(post)
    db.commit()
    return post


def test_limits_include_drafts_and_checks_across_midnight(client, db, monkeypatch):
    ch, (a,) = make_channel(db)
    a.options = {"per_day": 2}
    ts = now()
    add_post(db, ch, a, status="published", published_at=ts, tiktok_sent_at=ts - 22 * 3600)
    db.add(
        ChannelCheck(
            id="a" * 32,
            started_by=111,
            channel_id=ch.id,
            account_id=a.id,
            url="https://youtube.com/shorts/12345678901",
            stage="done",
            sent_at=ts - 500,
        )
    )
    db.commit()
    summary = client.get(f"/api/app/accounts/{a.id}/health", headers=headers()).json()
    assert summary["cap"] == summary["sent"] == 2
    assert summary["available_at"] == ts + 7200
    assert pipeline.posting_limit_until(db, ch, a) >= ts + 7200
    assert scheduler.rolling_block([ts - DAY], ts, 1) == 0
    assert scheduler.rolling_block([ts - DAY + 1], ts, 1) == ts + 1


def test_reserved_slots_and_jitter_do_not_break_rolling_cap():
    ts = 1800000000
    schedule = {"per_day": 0, "windows": ["00:00-24:00"], "gap": 0, "jitter": 20}
    assert scheduler.next_slot(schedule, [ts + 120], ts, ZoneInfo("UTC"), rolling_cap=1) >= ts + 120 + DAY
    assert scheduler.next_slot(schedule, [ts + DAY], ts, ZoneInfo("UTC"), rolling_cap=1) == ts
    assert scheduler.rolling_block([ts - 80000, ts + 80000], ts, 2) == 0


@pytest.mark.parametrize(
    "reason,kind",
    [
        ("TikTok: spam_risk_text", "review"),
        ("spam_risk", "review"),
        ("TikTok: spam_risk_user_banned_from_posting", "review"),
        ("Daily upload limit reached", "quota"),
        ("spam_risk_too_many_pending_share", "quota"),
        ("Your channel settings do not support uploads", "review"),
        ("Подтвердите личность", "review"),
        ("HTTP 429", "rate"),
    ],
)
def test_hold_survives_resume_and_account_edits(client, db, sent, reason, kind):
    a = Account(platform="youtube", profile_id=1)
    db.add(a)
    db.commit()
    assert safety.on_failure(db, a, reason)
    assert a.hold_reason == kind
    assert a.paused == (kind == "review")
    url = f"/api/app/accounts/{a.id}"
    assert client.post(url + "/resume", headers=headers()).status_code == 409
    bot.on_group_resume_acc({"text": f"/resumeacc {a.id}"}, 111, 1, "ru", [1])
    db.refresh(a)
    assert safety.locked(a)
    if a.paused:
        assert (
            client.put(url, headers=headers(), json={"platform": "youtube", "paused": False}).status_code == 409
        )
    a.cooldown_until = now() - 1
    db.commit()
    assert client.post(url + "/resume", headers=headers()).status_code == 200
    db.refresh(a)
    assert not a.paused and not a.hold_reason


def test_account_restriction_seen_by_check(db, sent, monkeypatch):
    _, (a,) = make_channel(db)
    monkeypatch.setattr(uploaders, "check", lambda acc: (False, "Account is locked"))
    jobs.check_account(db, a)
    assert a.paused and safety.locked(a)
    monkeypatch.setattr(uploaders, "check", lambda acc: pytest.fail("checked despite hold"))
    jobs.check_account(db, a)


def test_late_tiktok_denial_stops_account(db, sent, monkeypatch):
    ch, (a,) = make_channel(db)
    a.method = "api"
    post = add_post(
        db,
        ch,
        a,
        status="failed",
        needs_review=True,
        tiktok_publish_id="original",
        tiktok_check_at=now() - 60,
        tiktok_check_until=now() + 3600,
    )
    monkeypatch.setattr(
        tiktok_api,
        "publish_status",
        lambda *_: {"status": "FAILED", "fail_reason": "spam_risk_user_banned_from_posting"},
    )
    pipeline.reconcile_tiktok(db)
    assert a.paused and a.hold_reason == "review"
    assert post.status == "failed" and not post.tiktok_check_at and not post.needs_review


def test_rate_limit_on_status_preserves_original(db, sent, monkeypatch):
    ch, (a,) = make_channel(db)
    a.method = "api"
    post = add_post(
        db,
        ch,
        a,
        status="draft",
        tiktok_publish_id="original",
        tiktok_check_at=now() - 60,
        tiktok_check_until=now() + DAY,
    )

    def limited(*_):
        raise tiktok_api._rate_limit(httpx.Response(429, headers={"Retry-After": str(2 * DAY)}))

    monkeypatch.setattr(tiktok_api, "publish_status", limited)
    assert pipeline.check_tiktok_status(db, post) == "paused"
    assert a.cooldown_until >= now() + 2 * DAY - 2 and post.tiktok_publish_id == "original"
    assert post.status == "draft"
    assert post.tiktok_check_until > a.cooldown_until


@pytest.mark.parametrize("bad", [None, "n/a", -1, False, "error"])
def test_failed_measurements_do_not_create_a_low_reach_pause(db, sent, monkeypatch, bad):
    ch, (a,) = make_channel(db)
    a.options = {"pause_on_low_reach": True}
    posts = [
        add_post(
            db,
            ch,
            a,
            status="published",
            published_at=now() - DAY - 100,
            remote_url=f"https://example.test/{n}",
        )
        for n in range(5)
    ]

    def fetch(url):
        if url.endswith("/4"):
            if bad == "error":
                raise sources.SourceError("temporarily inaccessible")
            return {"view_count": bad}
        return {"view_count": 0}

    monkeypatch.setattr(sources, "video_info", fetch)
    assert stats.refresh(db, pause=0) == 4
    report = safety.reach_report(db, a)
    assert report["views"] == [0, 0, 0, None] and not a.paused
    assert posts[-1].stats_attempt_at and not posts[-1].stats_at
    assert not stats.due(db)
    assert posts[0].day_views == 0
    posts[-1].stats_attempt_at = now() - 8000
    db.commit()
    monkeypatch.setattr(sources, "video_info", lambda _: {"view_count": 0})
    assert stats.refresh(db, pause=0) == 1
    assert a.paused and a.hold_reason == "reach"
    assert safety.resume(db, a)
    assert not safety.check_reach(db) and not a.paused


def test_missing_old_zero_unlisted_and_stale_counts_are_not_evidence(db, sent):
    ch, (a,) = make_channel(db)
    for i in range(4):
        add_post(db, ch, a, status="published", published_at=now() - 4 * DAY, stats_at=now(), views=i)
    assert safety.reach_report(db, a)["measured"] == 3
    last = add_post(
        db, ch, a, status="published", published_at=now() - 3 * DAY, stats_at=now(), views=0, track_reach=False
    )
    assert safety.reach_report(db, a)["latest_id"] != last.id
    last.track_reach = True
    last.stats_at = last.stats_attempt_at = now() - 2 * DAY
    db.commit()
    assert safety.check_reach(db) == []


def test_relative_decline_is_alert_only(db, sent):
    ch, (a,) = make_channel(db)
    a.options = {"pause_on_low_reach": True}
    for i in range(8):
        add_post(
            db,
            ch,
            a,
            status="published",
            published_at=now() - (2 + i) * DAY,
            views=1200,
            stats_at=now(),
            day_views=100 if i < 4 else 1000,
        )
    assert safety.check_reach(db) == [a.id]
    assert not a.paused and safety.reach_report(db, a)["change"] == -90
    assert safety.check_reach(db) == []
    assert any("-90%" in data.get("text", "") for _, data in sent)


def test_credentials_stay_server_side_and_profile_scope_is_enforced(client, db):
    private = Profile(name="other")
    db.add(private)
    db.flush()
    db.add(Member(tg_id=222, role="viewer", profiles=[1]))
    a = Account(
        platform="youtube",
        profile_id=1,
        proxy="http://user:password@old.test:80",
        options={"proxies": ["http://user:password@new.test:81"]},
    )
    hidden = Account(platform="youtube", profile_id=private.id)
    db.add_all([a, hidden])
    db.commit()
    url = "/api/app/accounts"
    for uid in (111, 222):
        r = client.get(url, headers=headers(uid))
        assert "password" not in r.text and "proxies" not in r.text
        assert r.json()[0]["proxy"] == ("http://new.test:81" if uid == 111 else "")
    assert client.get(f"{url}/{hidden.id}/health", headers=headers(222)).status_code == 404
    assert client.put(
        f"{url}/{a.id}", headers=headers(), json={"platform": "youtube", "name": "Edited"}
    ).is_success
    db.refresh(a)
    assert "password@new" in safety.active_proxy(a)
    assert client.put(f"{url}/{a.id}", headers=headers(), json={"platform": "youtube", "proxy": ""}).is_success
    db.refresh(a)
    assert not safety.active_proxy(a)


@pytest.mark.parametrize("proxy", ["http://[xyz", "foo:99999", "ftp://host:90", "bad address", "http://host:0"])
def test_invalid_proxy_rejected_without_fallback(client, db, proxy):
    _, (a,) = make_channel(db)
    with pytest.raises(browser.BrowserError):
        browser.checked_proxy(proxy)
    r = client.post(
        "/api/app/accounts/distribute_proxies",
        headers=headers(),
        json={"account_ids": [a.id], "text": "proxy.test:8080\n" + proxy},
    )
    assert r.status_code == 400
    db.refresh(a)
    assert not a.proxy


def test_file_hash_duplicate_respects_parts_and_uncertain_uploads(db, sent, tmp_path, monkeypatch):
    ch, (a,) = make_channel(db, approval=False)
    first = add_post(db, ch, a, status="failed", needs_review=True)
    first.clip.item.source_sha256 = "f" * 64
    second = add_post(db, ch, a, path=tmp_path / "clip.mp4")
    (tmp_path / "clip.mp4").write_bytes(b"sample")
    second.clip.item.source_sha256 = "f" * 64
    db.commit()
    assert not pipeline.already_on(db, a.id, "m1234567890123", 2, second.clip.item_id, "f" * 64)
    monkeypatch.setattr(uploaders, "publish", lambda *_: pytest.fail("duplicate sent"))
    assert not pipeline.publish_post(db, second)
    assert second.status == "skipped" and not second.attempts


def test_youtube_quota_notice_is_a_stop():
    page = SimpleNamespace(
        locator=lambda x: SimpleNamespace(all_inner_texts=lambda: ["Daily upload limit reached"])
    )
    with pytest.raises(uploaders.UploadError, match="Daily upload limit"):
        youtube_web._check_notice(page)
