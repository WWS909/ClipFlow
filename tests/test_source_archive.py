"""Complete downloads from a source, including permissions and in-flight edits."""
import io
import json
import os
import zipfile
from pathlib import Path

import pytest

from app import api, source_archive
from app.models import Account, Clip, Member, Post, Profile
from tests.conftest import headers
from tests.test_source_history import source


def fixture(db, tmp_path, parts=1):
    channel, item, path = source(db, "done")
    channel.targets[0].api = {"mode": "direct", "secret": "account-private"}
    item.raw_path = "raw-private"
    item.title = '«Видео» / 😎'
    for part in range(parts, 0, -1):
        path_v = tmp_path / f"{part}.mp4"
        path_v.write_bytes(f"media-{part}".encode())
        cover = tmp_path / f"{part}.jpg"
        if part == 1:
            cover.write_bytes(b"cover")
        clip = Clip(item_id=item.id, part=part, parts=parts, duration=3.5,
                    path=str(path_v), thumb=str(cover))
        db.add(clip)
    db.flush()
    p = Post(clip_id=clip.id, channel_id=channel.id, account_id=channel.targets[0].id,
             caption="Текст\n#тикток", error="message-private", tiktok_publish_id="api-private")
    db.add(p)
    db.commit()
    return path + "/archive", channel, clip, p


def test_all_pages_one_archive_signed_and_sized(client, db, tmp_path):
    path, channel, clip, post = fixture(db, tmp_path, 12)
    other = Account(platform="youtube", name="Archive", profile_id=channel.profile_id)
    db.add(other)
    db.flush()
    db.add(Post(clip_id=clip.id, channel_id=channel.id, account_id=other.id,
                youtube_heading="Заголовок", caption="Описание"))
    db.commit()
    assert client.get(path).status_code == 401
    view = client.get(path, headers=headers()).json()
    assert (view["parts"], view["videos"], view["covers"], view["captions"]) == (12, 12, 1, 2)
    link, size = view["file"]["url"], view["file"]["size"]
    assert client.get(link.replace("archive/", "export/")).status_code == 403
    assert client.get(api.sign("archive", link.split("/")[-1].split("?")[0], -1)).status_code == 403
    head = client.head(link)
    assert head.status_code == 200 and int(head.headers["content-length"]) == size and not head.content
    res = client.get(link)
    assert res.status_code == 200 and len(res.content) == size
    assert view["file"]["name"] in res.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(res.content)) as z:
        assert z.testzip() is None
        data = json.loads(z.read("manifest.json"))
        assert data["title"] == '«Видео» / 😎'
        assert [c["part"] for c in data["clips"]] == list(range(1, 13))
        first, last = data["clips"][0], data["clips"][-1]
        assert z.read(first["cover"]) == b"cover" and last["cover"] is None
        assert z.read(last["video"]) == b"media-12" and not last["posts"]
        tt, yt = first["posts"]
        assert tt["platform"] == "tiktok" and z.read(tt["caption"]).decode() == post.caption
        assert z.read(yt["title"]).decode() == "Заголовок"
        assert z.read(yt["caption"]).decode() == "Описание"
        assert len(z.namelist()) == 17
        assert b"-private" not in res.content and str(tmp_path).encode() not in res.content


def test_team_profiles_removed_after_link_and_cross_profile_captions(client, db, tmp_path):
    path, channel, clip, _ = fixture(db, tmp_path)
    other = Profile(name="Other")
    db.add(other)
    db.flush()
    account = Account(platform="youtube", name="Not shared", profile_id=other.id)
    member = Member(tg_id=798211122233, role="viewer", profiles=[channel.profile_id])
    db.add_all([account, member, Member(tg_id=444, role="editor", profiles=[other.id])])
    db.flush()
    db.add(Post(clip_id=clip.id, channel_id=channel.id, account_id=account.id, caption="unrelated"))
    db.commit()
    assert client.get(path, headers=headers(444)).status_code == 404
    assert client.get(path, headers={**headers(), "X-Profile": str(other.id)}).status_code == 404
    result = client.get(path, headers=headers(member.tg_id)).json()
    link = result["file"]["url"]
    assert str(member.tg_id) not in link and result["captions"] == 1
    assert b"unrelated" not in client.get(link).content
    assert client.get(path, headers=headers()).json()["captions"] == 2
    member.profiles = [other.id]
    db.commit()
    assert client.head(link).status_code == 404
    db.delete(member)
    db.commit()
    assert client.get(link).status_code == 403


@pytest.mark.parametrize("change", ["file", "caption", "remove", "cover"])
def test_link_cannot_return_changed_revision(client, db, tmp_path, change):
    path, _, clip, post = fixture(db, tmp_path, 2)
    link = client.get(path, headers=headers()).json()["file"]["url"]
    if change == "caption":
        post.caption = "an edit"
        db.commit()
    elif change == "remove":
        Path(clip.path).unlink()
    elif change == "cover":
        Path(clip.thumb).unlink()
    else:
        Path(clip.path).write_bytes(b"replacement")
    assert client.get(link).status_code == 409
    fresh = client.get(path, headers=headers()).json()
    assert client.get(fresh["file"]["url"]).status_code == 200
    if change == "remove":
        assert (fresh["parts"], fresh["videos"], fresh["captions"], fresh["covers"]) == (2, 1, 0, 0)


def test_without_videos_and_limits(client, db, tmp_path, monkeypatch):
    path, _, clip, _ = fixture(db, tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(source_archive, "MAX_TEXT", 2)
        assert client.get(path, headers=headers()).status_code == 413
    Path(clip.path).write_bytes(b"")
    result = client.get(path, headers=headers()).json()
    assert result["file"] is None and result["videos"] == 0 and result["parts"] == 1


@pytest.mark.parametrize(("step", "change"), [
    ("preview", "resize"), ("HEAD", "remove"), ("GET", "replace"), ("GET", "edit")
])
def test_change_after_collect_before_archive_headers(client, db, tmp_path, monkeypatch, step, change):
    path, _, clip, _ = fixture(db, tmp_path)
    link = client.get(path, headers=headers()).json()["file"]["url"]
    video = Path(clip.path)
    collect = source_archive.collect

    def change_after_snapshot(*args, **kwargs):
        archive = collect(*args, **kwargs)
        previous = video.stat()
        if change == "remove":
            video.unlink()
        elif change == "resize":
            video.write_bytes(b"a different length")
            os.utime(video, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        elif change == "replace":
            # Same size and timestamp. The identity of the file still matters.
            replacement = tmp_path / "new.mp4"
            replacement.write_bytes(b"x" * previous.st_size)
            os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            replacement.replace(video)
        else:
            video.write_bytes(b"x" * previous.st_size)
            os.utime(video, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
        return archive

    monkeypatch.setattr(source_archive, "collect", change_after_snapshot)
    result = client.get(path, headers=headers()) if step == "preview" else client.request(step, link)
    assert result.status_code == 409
    assert "content-disposition" not in result.headers
