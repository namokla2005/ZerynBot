"""Regression tests: log xóa tin nhắn hiển thị ảnh/tệp/embed + không báo 'Không có nội dung' oan."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import discord

ROOT = Path(__file__).resolve().parent.parent


def _s(lang="vi"):
    return {"language": lang}


class _Avatar:
    url = "https://cdn.discordapp.com/avatars/1/a.png"


def _msg(content="", attachments=(), stickers=(), embeds=()):
    return SimpleNamespace(
        id=123456789012345678,
        content=content,
        attachments=list(attachments),
        stickers=list(stickers),
        embeds=list(embeds),
        author=SimpleNamespace(name="tester", id=111, mention="<@111>", display_avatar=_Avatar(), bot=False),
        channel=SimpleNamespace(mention="<#222>"),
        guild=SimpleNamespace(id=999),
    )


def _att(name="photo.png", ctype="image/png", size=2048,
         url="https://cdn.discordapp.com/attachments/1/2/photo.png"):
    return SimpleNamespace(
        filename=name, content_type=ctype, size=size, url=url,
        proxy_url=url.replace("cdn.discordapp.com", "media.discordapp.net"),
    )


def _fields(embed):
    return {f.name: f.value for f in embed.fields}


def test_deleted_text_message_keeps_content():
    from cogs import logger as lg

    embed, files = asyncio.run(lg._build_deleted_log(_msg("xin chào thế giới"), _s()))
    f = _fields(embed)
    assert f["Nội dung"] == "xin chào thế giới"
    assert files == []
    assert embed.footer.text.startswith("Message ID:")


def test_deleted_image_only_message_not_reported_as_no_content(monkeypatch):
    from cogs import logger as lg

    att = _att()

    async def fake_download(atts):
        return [(a, b"PNGDATA") for a in atts]

    monkeypatch.setattr(lg, "_download_images", fake_download)

    embed, files = asyncio.run(lg._build_deleted_log(_msg("", attachments=[att]), _s()))
    f = _fields(embed)
    assert f["Nội dung"] == "*Không có chữ (chỉ có ảnh/tệp/embed)*"
    assert f["Nội dung"] != "*Không có nội dung*"
    assert "photo.png" in f["Tệp đính kèm"] and "https://cdn.discordapp.com/attachments/1/2/photo.png" in f["Tệp đính kèm"]
    assert len(files) == 1 and files[0].filename == "photo.png"
    assert embed.image.url is None  # ảnh đã được gửi kèm file, không cần preview URL


def test_deleted_image_falls_back_to_embed_image_when_download_fails(monkeypatch):
    from cogs import logger as lg

    att = _att()

    async def fail_download(atts):
        return []

    monkeypatch.setattr(lg, "_download_images", fail_download)

    embed, files = asyncio.run(lg._build_deleted_log(_msg("", attachments=[att]), _s()))
    assert files == []
    assert embed.image.url == "https://media.discordapp.net/attachments/1/2/photo.png"


def test_deleted_message_truly_empty_still_says_no_content():
    from cogs import logger as lg

    embed, files = asyncio.run(lg._build_deleted_log(_msg("",), _s()))
    assert _fields(embed)["Nội dung"] == "*Không có nội dung*"


def test_deleted_message_with_embed_and_sticker_shows_details(monkeypatch):
    from cogs import logger as lg

    async def no_download(atts):
        return []

    monkeypatch.setattr(lg, "_download_images", no_download)

    em = SimpleNamespace(title="Tiêu đề embed", description="Mô tả", url="https://example.com", image=SimpleNamespace(url="https://cdn.example.com/x.png"))
    st = SimpleNamespace(name="Wave", id=5, url="https://media.discordapp.net/stickers/5.png")
    embed, files = asyncio.run(lg._build_deleted_log(_msg("", stickers=[st], embeds=[em]), _s()))
    f = _fields(embed)
    assert f["Nhãn dán"] == "Wave"
    assert "Tiêu đề embed" in f["Embed"]
    assert f["Nội dung"] == "*Không có chữ (chỉ có ảnh/tệp/embed)*"


def test_attachment_url_outside_discord_cdn_is_not_downloaded():
    from cogs import logger as lg

    class _Session:
        async def get(self, url):  # pragma: no cover - không được gọi
            raise AssertionError("không được tải URL ngoài CDN Discord")

    att = _att(url="http://127.0.0.1/evil.png")
    assert asyncio.run(lg._download_one(_Session(), att)) is None
    https_evil = _att(url="https://evil.example.com/x.png")
    assert asyncio.run(lg._download_one(_Session(), https_evil)) is None
    assert lg._attachment_preview_url(https_evil) is None


def test_attachment_line_limits_and_more_counter():
    from cogs import logger as lg

    atts = [_att(name=f"f{i}.png") for i in range(12)]
    text = lg._format_attachment_lines(atts, _s())
    assert text.count("f") >= 10
    assert "+2 tệp khác…" in text
    assert len(text) <= 1024


def test_safe_filename_strips_path_and_control_chars():
    from cogs import logger as lg

    assert lg._safe_filename("../../etc/passwd") == "passwd"
    assert lg._safe_filename("a\x00b\nc.png") == "abc.png"
    assert lg._safe_filename("x" * 200 + ".png") .endswith(".png")
    assert len(lg._safe_filename("x" * 200 + ".png")) <= 80


def test_on_message_delete_sends_files_and_falls_back_on_upload_error(monkeypatch):
    from cogs import logger as lg

    att = _att()

    async def fake_download(atts):
        return [(a, b"PNGDATA") for a in atts]

    monkeypatch.setattr(lg, "_download_images", fake_download)

    calls = []

    class Chan:
        async def send(self, **kw):
            calls.append(kw)
            if kw.get("files") and len([c for c in calls if c.get("files")]) == 1:
                raise discord.HTTPException(SimpleNamespace(status=413, reason="Too Large"), "too large")

    cog = object.__new__(lg.Logger)

    async def fake_get_channel(guild, key):
        return Chan()

    cog.get_log_channel = fake_get_channel

    async def fake_settings(gid):
        return _s()

    monkeypatch.setattr(lg, "async_get_guild_settings", fake_settings)

    msg = _msg("", attachments=[att])
    asyncio.run(lg.Logger.on_message_delete(cog, msg))

    assert len(calls) == 2
    assert calls[0].get("files")
    assert "files" not in calls[1] and calls[1]["embed"].fields
    # Gửi lại không kèm file vẫn có preview ảnh đầu tiên
    assert calls[1]["embed"].image.url == "https://media.discordapp.net/attachments/1/2/photo.png"


def test_new_locale_keys_are_translated_in_all_six_languages():
    import json

    keys = ["logger.content_media_only", "logger.attachments", "logger.attachments_more",
            "logger.stickers", "logger.embeds"]
    for lang in ("vi", "en", "es", "fr", "pt", "zh"):
        data = json.loads((ROOT / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
        for k in keys:
            assert data.get(k), f"{lang} thiếu {k}"


def test_media_session_is_shared_and_semaphore_limits_concurrency(monkeypatch):
    from cogs import logger as lg

    created = []

    class FakeSess:
        def __init__(self, **kw):
            self.closed = False
            self.loop = asyncio.get_running_loop()
            created.append(self)

        async def close(self):
            self.closed = True

    monkeypatch.setattr(lg.aiohttp, "ClientSession", FakeSess)
    monkeypatch.setattr(lg, "_MEDIA_SESSION", None)

    async def go():
        s1 = await lg._get_media_session()
        s2 = await lg._get_media_session()
        return s1, s2

    s1, s2 = asyncio.run(go())
    assert s1 is s2 and len(created) == 1
    assert isinstance(lg._MEDIA_SEMAPHORE, asyncio.Semaphore)
    assert lg._MAX_IMAGE_FILES * lg._MAX_IMAGE_BYTES <= 20 * 1024 * 1024


def test_download_rejects_oversize_by_content_length():
    from cogs import logger as lg

    class Content:
        async def read(self, n):
            raise AssertionError("không được đọc body khi Content-Length vượt hạn")

    class Resp:
        status = 200
        headers = {"Content-Length": str(10 * 1024 * 1024)}
        content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class Session:
        def get(self, url):
            return Resp()

    assert asyncio.run(lg._download_one(Session(), _att())) is None
