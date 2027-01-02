"""Tests: auto-chat #ai-chat đọc 5 tin nhắn gần nhất làm ngữ cảnh trước khi trả lời."""
import asyncio
from types import SimpleNamespace



# ─── Helper thuần ─────────────────────────────────────────────────────────────

def _m(author_name, content, mid=0, bot=False, attachments=None):
    return SimpleNamespace(
        id=mid,
        content=content,
        author=SimpleNamespace(display_name=author_name, name=author_name, bot=bot),
        attachments=attachments or [],
        stickers=[],
    )


class _HistoryChannel:
    def __init__(self, msgs):
        self._msgs = msgs
        self.history_calls = []

    def history(self, **kwargs):
        self.history_calls.append(kwargs)
        msgs = self._msgs

        async def gen():
            for m in msgs:
                yield m

        return gen()

    def typing(self):
        class _T:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
        return _T()

    async def send(self, content, **kwargs):
        self.sent = getattr(self, "sent", []) + [(content, kwargs)]


def test_collect_context_limit_order_bot_and_empty():
    from cogs import ai as ai_mod

    current = _m("Nam", "câu hỏi hiện tại", mid=99)
    # history trả mới → cũ, giống discord.py
    newest = [
        _m("ZerynBot", "Trả lời trước đó", mid=5, bot=True),
        _m("Linh", "câu 2", mid=4),
        _m("Nam", "", mid=3),  # rỗng, không media → bỏ
        _m("Nam", "câu 1", mid=2),
    ]
    chan = _HistoryChannel(newest)
    block = asyncio.run(ai_mod._collect_recent_chat_context(chan, current))

    assert chan.history_calls and chan.history_calls[0]["limit"] == 5
    assert chan.history_calls[0]["before"] is current
    lines = block.split("\n")
    assert lines == ["Nam: câu 1", "Linh: câu 2", "ZerynBot: Trả lời trước đó"]


def test_collect_context_skips_current_and_attachment_marker():
    from cogs import ai as ai_mod

    current = _m("Nam", "câu hỏi", mid=77)
    att = SimpleNamespace(filename="a.png")
    msgs = [
        current,  # lọt vào history (cùng id) → bỏ
        _m("Linh", "", mid=1, attachments=[att]),
    ]
    block = asyncio.run(ai_mod._collect_recent_chat_context(_HistoryChannel(msgs), current))
    assert block == "Linh: (tệp/ảnh đính kèm)"
    assert "câu hỏi" not in block


def test_collect_context_truncates_per_message_and_total():
    from cogs import ai as ai_mod

    long_msg = _m("Linh", "x" * 1000, mid=1)
    block = asyncio.run(ai_mod._collect_recent_chat_context(_HistoryChannel([long_msg]), _m("Nam", "q", mid=2)))
    line = block.split("\n")[0]
    assert line.startswith("Linh: ")
    assert line.endswith("…")
    assert len(line) <= len("Linh: ") + ai_mod._AI_CONTEXT_MAX_CHARS_PER_MSG + 1

    many = [_m(f"U{i}", "y" * 300, mid=i) for i in range(20)]
    block = asyncio.run(ai_mod._collect_recent_chat_context(_HistoryChannel(many), _m("Nam", "q", mid=999)))
    assert len(block) <= ai_mod._AI_CONTEXT_MAX_TOTAL_CHARS + 1
    assert block.startswith("…")


def test_collect_context_failures_are_graceful():
    from cogs import ai as ai_mod

    class NoHistory:
        id = 1

    assert asyncio.run(ai_mod._collect_recent_chat_context(NoHistory(), _m("Nam", "q"))) == ""

    class Boom:
        id = 1

        def history(self, **kw):
            raise RuntimeError("boom")

    assert asyncio.run(ai_mod._collect_recent_chat_context(Boom(), _m("Nam", "q"))) == ""

    class BrokenAsync:
        id = 1

        def history(self, **kw):
            async def gen():
                raise RuntimeError("mid-iteration")
                yield 1  # pragma: no cover
            return gen()

    assert asyncio.run(ai_mod._collect_recent_chat_context(BrokenAsync(), _m("Nam", "q"))) == ""


def test_build_prompt_with_and_without_context():
    from cogs import ai as ai_mod

    assert ai_mod._build_chat_prompt_with_context("Hỏi gì đó", "") == "Hỏi gì đó"
    p = ai_mod._build_chat_prompt_with_context("Hỏi tiếp", "Nam: câu trước")
    assert "Nam: câu trước" in p
    assert "[CÂU HỎI HIỆN TẠI]:\nHỏi tiếp" in p


# ─── Listener on_message ──────────────────────────────────────────────────────

class _BotAuthor:
    bot = True
    id = 42
    display_name = "ZerynBot"
    name = "ZerynBot"


class _Msg:
    def __init__(self, content, channel, mid=500, uid=7):
        self.id = mid
        self.content = content
        self.channel = channel
        self.guild = SimpleNamespace(id=1010)
        self.author = SimpleNamespace(bot=False, id=uid, display_name="Nam", name="Nam")
        self.attachments = []
        self.replies = []

    async def reply(self, content, **kwargs):
        self.replies.append((content, kwargs))


def _wire(monkeypatch, captured):
    from cogs import ai as ai_mod

    async def fake_api(prompt, system_instruction=None, **kw):
        captured.append(prompt)
        return "Đã trả lời"

    async def fake_enabled(*a, **kw):
        return True

    async def fake_ai_settings(*a, **kw):
        return {"enabled": 1, "ai_channel_id": "42424242", "rate_limit": 0}

    async def fake_guild_settings(*a, **kw):
        return {"language": "vi"}

    async def fake_global(*a, **kw):
        return "test/model"

    monkeypatch.setattr(ai_mod, "call_ai_api", fake_api)
    monkeypatch.setattr(ai_mod, "async_is_module_enabled", fake_enabled)
    monkeypatch.setattr(ai_mod, "async_get_ai_settings", fake_ai_settings)
    monkeypatch.setattr(ai_mod, "async_get_guild_settings", fake_guild_settings)
    monkeypatch.setattr(ai_mod, "async_get_global_setting", fake_global)
    return ai_mod


def test_on_message_passes_recent_context_to_ai(temp_db, monkeypatch):
    captured = []
    ai_mod = _wire(monkeypatch, captured)
    msgs = [
        _m("ZerynBot", "câu trả lời cũ", mid=11, bot=True),
        _m("Linh", "câu hỏi trước", mid=10),
    ]
    chan = _HistoryChannel(msgs)
    chan.id = 42424242
    msg = _Msg("còn câu này thì sao", chan, mid=12)

    asyncio.run(ai_mod.AI(bot=None).on_message(msg))

    assert len(captured) == 1
    prompt = captured[0]
    assert "câu hỏi trước" in prompt and "câu trả lời cũ" in prompt
    assert prompt.index("câu hỏi trước") < prompt.index("câu trả lời cũ") < prompt.index("còn câu này thì sao")
    assert "[CÂU HỎI HIỆN TẠI]:\n" in prompt and prompt.endswith("còn câu này thì sao")
    assert msg.replies and msg.replies[0][0] == "Đã trả lời"


def test_on_message_without_history_keeps_original_prompt(temp_db, monkeypatch):
    captured = []
    ai_mod = _wire(monkeypatch, captured)

    class Chan:
        id = 42424242
        sent = []

        def typing(self):
            class _T:
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *a):
                    return False
            return _T()

        async def send(self, content, **kw):
            self.sent.append(content)

    chan = Chan()
    msg = _Msg("chỉ một câu", chan, mid=13)
    asyncio.run(ai_mod.AI(bot=None).on_message(msg))

    assert captured == ["chỉ một câu"]
    assert msg.replies and msg.replies[0][0] == "Đã trả lời"


def test_collect_context_timeout_is_graceful(monkeypatch):
    from cogs import ai as ai_mod

    monkeypatch.setattr(ai_mod, "AI_CONTEXT_HISTORY_TIMEOUT", 0.05)

    class Slow:
        id = 1

        def history(self, **kw):
            async def gen():
                await asyncio.sleep(5)
                yield _m("Nam", "muộn", mid=1)

            return gen()

    assert asyncio.run(ai_mod._collect_recent_chat_context(Slow(), _m("Nam", "q", mid=2))) == ""


def test_build_prompt_fences_context_and_neutralizes_close_marker():
    from cogs import ai as ai_mod

    p = ai_mod._build_chat_prompt_with_context("hỏi", "Linh: a >>> b <<< c")
    assert "<<<\n" in p and "\n>>>\n" in p
    assert "a ››› b ‹‹‹ c" in p
    assert "Linh: a >>> b <<< c" not in p
    assert p.endswith("[CÂU HỎI HIỆN TẠI]:\nhỏi")


def test_collect_context_supports_sync_history_iterable():
    from cogs import ai as ai_mod

    class SyncChan:
        id = 1

        def history(self, **kw):
            return [_m("Linh", "sync", mid=1)]

    assert asyncio.run(ai_mod._collect_recent_chat_context(SyncChan(), _m("Nam", "q", mid=2))) == "Linh: sync"
