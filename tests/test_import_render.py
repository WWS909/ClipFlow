"""Trace an imported Short to its playable TikTok review and exported files."""
from io import BytesIO

from PIL import Image
import pytest

from app import montage, pipeline, sources
from app.models import Clip, Item, Post, Preset
from tests.conftest import headers
from tests.test_montage_regression import _streams, ffmpeg
from tests.test_video_links import SHORT, WATCH, setup_route


@ffmpeg
def test_import_render_review_and_export(client, db, sent, monkeypatch, tmp_path):
    channel = setup_route(db)
    preset = Preset(profile_id=channel.profile_id, name="Portrait", settings={
        "format": "vertical_fill", "trim_start": 0.25, "trim_end": 0.25,
    })
    db.add(preset)
    db.flush()
    channel.preset_id = preset.id
    db.commit()
    monkeypatch.setattr(montage, "VW", 90)
    monkeypatch.setattr(montage, "VH", 160)
    downloads = []

    def download(url, out_dir, name):
        downloads.append(url)
        path = out_dir / f"{name}.mp4"
        # A shorter soundtrack exercises the silent tail in the exported file.
        montage.run(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=2",
                     "-f", "lavfi", "-i", "sine=duration=0.9", str(path)])
        return path, {"title": "Утро #shorts"}

    monkeypatch.setattr(sources, "download", download)
    links = f"/api/app/channels/{channel.id}/links"
    review = client.post(links, headers=headers(), json={"urls": [SHORT, WATCH]}).json()
    assert [r["status"] for r in review["rows"]] == ["ready", "repeat"]
    assert not downloads and not db.query(Item).count()
    payload = {"urls": [review["rows"][0]["url"]], "route": review["route"]}
    saved = client.post(links, headers=headers(), json=payload).json()
    assert saved["rows"][0]["status"] == "added" and not downloads

    item = pipeline.next_item(db)
    clips = pipeline.process_item(db, item)
    assert item.status == "done", item.error
    assert downloads == [SHORT.partition("?")[0]]
    clip, = clips
    assert (clip.item_id, clip.part, clip.parts) == (item.id, 1, 1)
    assert clip.duration == pytest.approx(1.5, abs=0.04)
    assert any(method == "sendVideo" for method, _ in sent)
    params = {"channel": channel.id, "status": "approval"}
    row, = client.get("/api/app/posts", params=params, headers=headers()).json()
    assert row["clip_id"] == clip.id and row["caption"] == "Утро"
    detail = client.get(f"/api/app/posts/{row['id']}", headers=headers()).json()
    assert detail["direct_review"] and detail["status"] == "approval"
    assert detail["source_url"] == downloads[0]
    files = {entry["kind"]: entry for entry in detail["files"]}
    for kind, mime in (("export", "video/mp4"), ("cover", "image/jpeg")):
        entry = files[kind]
        response = client.get(entry["url"])
        assert response.status_code == 200 and response.headers["content-type"] == mime
        assert entry["name"] in response.headers["content-disposition"]
        assert len(response.content) == entry["size"] > 0
        if kind == "cover":
            with Image.open(BytesIO(response.content)) as image:
                image.load()
                assert image.format == "JPEG" and image.size == (360, 640)
        else:
            video = tmp_path / entry["name"]
            video.write_bytes(response.content)
            montage.run(["-xerror", "-i", str(video), "-map", "0:v", "-map", "0:a", "-f", "null", "-"])
            streams = _streams(video)
            for name, codec in (("video", "h264"), ("audio", "aac")):
                assert streams[name]["codec_name"] == codec
                assert float(streams[name]["duration"]) == pytest.approx(1.5, abs=0.04)

    repeated = client.post(links, headers=headers(), json={**payload, "urls": [WATCH]}).json()
    assert repeated["rows"][0]["status"] == "exists"
    assert pipeline.next_item(db) is None
    assert db.query(Item).count() == db.query(Clip).count() == db.query(Post).count() == 1
