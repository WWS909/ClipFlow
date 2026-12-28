"""Long Telegram identifiers must survive both save and restart."""
from sqlalchemy import BigInteger, text

from app import db as dbmod
from app.models import Member, Post, Profile, now
from tests.test_planner import post, setup


def test_telegram_column_widths():
    for col in [Profile.group_id, Member.tg_id, Post.tg_chat]:
        assert isinstance(col.type, BigInteger)


def test_restart_preserves_telegram_data(db):
    pair = setup(db)
    member = Member(tg_id=42, role="editor", name="Editor")
    db.add(member)
    profile = db.get(Profile, pair[0].profile_id)
    profile.group_id = -150
    row = post(db, pair, now(), status="approval", tg_chat=-150)
    db.commit()
    if db.get_bind().dialect.name == "postgresql":
        # Emulate an installation from before the 64-bit migration.
        for table, col in [("profiles", "group_id"), ("members", "tg_id"), ("posts", "tg_chat")]:
            db.execute(text(f'ALTER TABLE "{table}" ALTER COLUMN "{col}" TYPE INTEGER'))
        db.commit()
    dbmod.create_all()
    db.refresh(profile)
    db.refresh(row)
    db.refresh(member)
    assert profile.group_id == row.tg_chat == -150
    assert member.name == "Editor"
    profile.group_id = row.tg_chat = -1001234567890
    db.add(Member(tg_id=5234567890, role="viewer", name="Reviewer"))
    db.commit()
    dbmod.create_all()
    db.expire_all()
    assert db.get(Member, 5234567890).name == "Reviewer"
    assert profile.group_id == row.tg_chat == -1001234567890
