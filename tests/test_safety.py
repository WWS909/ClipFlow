"""Account safety: warm-up, cool-down, reach watch, one address, the delay after the original."""

from datetime import datetime

import pytest

from app import core, pipeline, safety, scheduler, uploaders
from app.models import Account, Channel, ChannelTarget, Clip, Item, Post, now

DAY = 86400


def channel_with(db, accounts, **sched):
    ch = Channel(name="c", source_kind="manual", approval=False,
                 schedule={"windows": ["00:00-24:00"], "per_day": 0, "gap": 0, "jitter": 0, **sched})
    db.add(ch)
    db.commit()
    for a in accounts:
        db.add(ChannelTarget(channel_id=ch.id, account_id=a.id))
    db.commit()
    db.refresh(ch)
    return ch


def clips_for(db, ch, n, published_at=0):
    out = []
    for i in range(n):
        item = Item(channel_id=ch.id, source_vid=f"m{1000000000000 + i + 100 * ch.id}", title=f"t{i}",
                    status="done", published_at=published_at)
        db.add(item)
        db.commit()
        c = Clip(item_id=item.id, path="/x")
        db.add(c)
        db.commit()
        out.append((item, c))
    return out


def test_warmup_steps():
    a = Account(platform="tiktok", options={"warmup": True, "warmup_start": now() - 2 * DAY})
    assert safety.warmup_cap(a) == 1 and safety.warmup_day(a) == (3, 14)
    a.options["warmup_start"] = now() - 9 * DAY
    assert safety.warmup_cap(a) == 2
    a.options["warmup_start"] = now() - 20 * DAY
    assert safety.warmup_cap(a) == 0 and safety.warmup_day(a) is None
    assert safety.warmup_cap(Account(platform="tiktok", options={})) == 0


def test_warmup_spreads_posts_one_a_day(db, sent):
    acc = Account(platform="tiktok", name="new", options={"warmup": True, "warmup_start": now()})
    db.add(acc)
    db.commit()
    ch = channel_with(db, [acc], per_day=5)
    for item, clip in clips_for(db, ch, 3):
        pipeline.make_posts(db, ch, item, [clip])
    days = {datetime.fromtimestamp(p.scheduled_at, core.tz(db)).date() for p in db.query(Post).all()}
    assert len(days) == 3                                     # three posts, three days


def test_cooldown_after_failures_and_site_warning(db, sent, monkeypatch):
    acc = Account(platform="tiktok", name="a")
    db.add(acc)
    db.commit()
    assert not safety.on_failure(db, acc, "selector changed")
    assert not safety.on_failure(db, acc, "selector changed")
    assert safety.on_failure(db, acc, "selector changed")     # third in a row
    assert safety.cooling(acc) and acc.fails == 0
    acc.cooldown_until = 0
    assert safety.on_failure(db, acc, "TikTok refused the file: try again later")   # at once
    assert any("пауз" in str(p.get("text", "")) for _m, p in sent)


def test_cooling_account_does_not_publish(db, sent, tmp_path):
    a1 = Account(platform="tiktok", name="cool", cooldown_until=now() + 3600)
    a2 = Account(platform="tiktok", name="fine")
    db.add_all([a1, a2])
    db.commit()
    ch = channel_with(db, [a1, a2])
    (item, clip), = clips_for(db, ch, 1)
    for a in (a1, a2):
        db.add(Post(clip_id=clip.id, channel_id=ch.id, account_id=a.id, status="scheduled",
                    scheduled_at=now() - 10))
    db.commit()
    assert [p.account_id for p in pipeline.due_posts(db)] == [a2.id]


def test_failure_that_cools_keeps_the_post(db, sent, monkeypatch, tmp_path):
    clipfile = tmp_path / "c.mp4"
    clipfile.write_bytes(b"x")
    acc = Account(platform="tiktok", name="a")
    db.add(acc)
    db.commit()
    ch = channel_with(db, [acc])
    (item, clip), = clips_for(db, ch, 1)
    clip.path = str(clipfile)
    post = Post(clip_id=clip.id, channel_id=ch.id, account_id=acc.id, status="scheduled", scheduled_at=now())
    db.add(post)
    db.commit()

    def busy(a, job):
        raise uploaders.UploadError("Too many attempts, try again later")
    monkeypatch.setattr(uploaders, "publish", busy)
    pipeline.publish_post(db, post)
    assert post.status == "scheduled" and post.scheduled_at > acc.cooldown_until > now()
    assert post.attempts == 0                                 # the pause is not counted against it


def test_reach_watch_marks_and_pauses(db, sent):
    acc = Account(platform="tiktok", name="quiet", options={"pause_on_low_reach": True})
    db.add(acc)
    db.commit()
    ch = channel_with(db, [acc])
    for item, clip in clips_for(db, ch, 4):
        db.add(Post(clip_id=clip.id, channel_id=ch.id, account_id=acc.id, status="published",
                    published_at=now() - 2 * DAY, stats_at=now(), views=7))
    db.commit()
    assert safety.check_reach(db) == [acc.id]
    db.refresh(acc)
    assert acc.options["low_reach"] and acc.paused
    assert safety.check_reach(db) == []                       # told once


def test_accounts_on_one_address_never_post_together(db, sent):
    a1 = Account(platform="tiktok", name="a1")
    a2 = Account(platform="tiktok", name="a2")                # both without a proxy
    db.add_all([a1, a2])
    db.commit()
    ch = channel_with(db, [a1, a2])
    (item, clip), = clips_for(db, ch, 1)
    posts = pipeline.make_posts(db, ch, item, [clip])
    t1, t2 = sorted(p.scheduled_at for p in posts)
    assert t2 - t1 >= safety.SAME_ADDRESS_GAP
    assert safety.shared_addresses([a1, a2]) == ["2 × TikTok"]
    a2.proxy = "http://1.2.3.4:8080"
    assert safety.shared_addresses([a1, a2]) == []


def test_delay_after_the_original(db, sent):
    acc = Account(platform="tiktok", name="a")
    db.add(acc)
    db.commit()
    ch = channel_with(db, [acc], delay=120)
    (item, clip), = clips_for(db, ch, 1, published_at=now())
    post = pipeline.make_posts(db, ch, item, [clip])[0]
    assert post.scheduled_at >= item.published_at + 120 * 60


def test_scheduler_others_gap():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("UTC")
    t0 = 1_800_000_000 - 1_800_000_000 % 60
    slot = scheduler.next_slot({"windows": ["00:00-24:00"], "per_day": 0, "gap": 0, "jitter": 0},
                               [], t0, tz, others=[t0 + 60], others_gap=1200)
    assert slot == t0 + 60 + 1200


def test_hashtag_count():
    assert safety.hashtag_count("текст #a #б #c_d") == 3


@pytest.mark.parametrize("words", ["try again later", "Too frequent", "spam_risk_too_many_posts"])
def test_cool_words(words):
    assert safety.COOL_WORDS.search(words)
