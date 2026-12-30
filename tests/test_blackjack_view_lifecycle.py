"""BlackjackView lifecycle: không được che View.is_finished() của discord.py.

Bug: BlackjackView gán `self.is_finished = False`, che phương thức
`discord.ui.View.is_finished()`. Sau đó mọi lệnh edit/send kèm `view=self`
gọi lại `view.is_finished()` và nổ TypeError: 'bool' object is not callable,
thường sau khi đã hoàn cược/trả thưởng (đường instant-21 của /blackjack).

Fake response/message dưới đây lặp lại đúng guard `not view.is_finished()`
của discord.py 2.7.1 để test bắt lỗi này ở cả đường interaction và offline.
View được tạo bên trong event loop để `__stopped` của SDK có thật, đúng như
khi bot chạy.
"""

import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (ROOT, os.path.join(ROOT, "bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
_COGS = os.path.join(ROOT, "bot", "cogs")
sys.path.insert(0, _COGS)
try:
    import economy as eco
finally:
    sys.path.remove(_COGS)


class FakeMessage:
    def __init__(self):
        self.edits = []
        self.stored_view = None

    async def edit(self, *, content=None, embed=None, view=None, **kwargs):
        # Cùng guard như discord.py 2.7.1 Message.edit trước khi lưu view.
        if view is not None and not view.is_finished():
            self.stored_view = view
        self.edits.append({"content": content, "embed": embed, "view": view})
        return self


class FakeResponse:
    def __init__(self):
        self.edits = []
        self.sent = []
        self.stored_views = []

    async def edit_message(self, *, content=None, embed=None, view=None, **kwargs):
        # Cùng guard như discord.py 2.7.1 InteractionResponse.edit_message.
        if view is not None and not view.is_finished():
            self.stored_views.append(view)
        self.edits.append({"content": content, "embed": embed, "view": view})
        return FakeMessage()

    async def send_message(self, *, content=None, embed=None, view=None, **kwargs):
        # Cùng guard như discord.py 2.7.1 InteractionResponse.send_message.
        if view is not None and not view.is_finished():
            self.stored_views.append(view)
        msg = FakeMessage()
        self.sent.append(
            {"content": content, "embed": embed, "view": view, "message": msg}
        )
        return msg


def _interaction(user_id="u1"):
    return types.SimpleNamespace(
        user=types.SimpleNamespace(id=user_id),
        response=FakeResponse(),
    )


def _context(guild_id="g1", user_id="u1", name="Tester"):
    ctx = types.SimpleNamespace(
        guild=types.SimpleNamespace(id=guild_id),
        author=types.SimpleNamespace(id=user_id, display_name=name),
        sent=[],
        stored_views=[],
    )

    async def send(content=None, *, embed=None, view=None, ephemeral=False, **kwargs):
        if view is not None and not view.is_finished():
            ctx.stored_views.append(view)
        msg = FakeMessage()
        ctx.sent.append(
            {"content": content, "embed": embed, "view": view, "message": msg}
        )
        return msg

    ctx.send = send
    return ctx


def _view(bet=100, player_hand=None, dealer_hand=None, deck=None):
    ctx = _context()
    view = eco.BlackjackView(
        None, ctx, bet, {"language": "vi"}, eco_s={"currency_symbol": "💎"}
    )
    if player_hand is not None:
        view.player_hand = list(player_hand)
    if dealer_hand is not None:
        view.dealer_hand = list(dealer_hand)
    if deck is not None:
        view.deck = list(deck)
    return view, ctx


async def _start_game(
    bet=100,
    wallet=1000,
    player_hand=("A♠", "K♥"),
    dealer_hand=("9♣", "7♦"),
    deck=("5♠", "6♥"),
):
    import database as db

    db.update_user_balance("g1", "u1", wallet, 0)
    game_id = await db.async_start_blackjack_game(
        "g1", "u1", bet, list(player_hand), list(dealer_hand), list(deck)
    )
    assert game_id is not None
    return game_id


async def _wallet():
    import database as db

    return (await db.async_get_economy_user("g1", "u1"))["wallet"]


async def test_is_finished_stays_the_sdk_method():
    view, _ = _view()
    assert "is_finished" not in view.__dict__, (
        "Không được gán bool is_finished vào instance"
    )
    assert callable(view.is_finished), (
        "BlackjackView không được gán bool che View.is_finished"
    )
    assert view.is_finished() is False
    view.stop()
    assert view.is_finished() is True


async def test_finish_game_with_interaction_pays_and_edits_without_typeerror(temp_db):
    game_id = await _start_game(bet=100, wallet=1000)
    view, _ = _view(
        bet=100,
        player_hand=["10♥", "7♦"],
        dealer_hand=["9♣", "7♦"],
        deck=["6♣"],
    )
    view.game_id = game_id
    interaction = _interaction("u1")

    await view.finish_game("win", interaction)

    assert len(interaction.response.edits) == 1
    embed = interaction.response.edits[0]["embed"]
    assert embed is not None and "100" in (embed.footer.text or "")
    assert view.is_finished() is True
    assert all(child.disabled for child in view.children)
    # 1000 - 100 cược + 200 win
    assert await _wallet() == 1100


async def test_finish_game_offline_edits_stored_message_and_pays(temp_db):
    game_id = await _start_game(bet=100, wallet=1000)
    view, _ = _view(
        bet=100,
        player_hand=["10♥", "7♦"],
        dealer_hand=["9♣", "7♦"],
        deck=["6♣"],
    )
    view.game_id = game_id
    view.message = FakeMessage()

    await view.finish_game("tie")

    assert len(view.message.edits) == 1
    assert view.is_finished() is True
    # 1000 - 100 cược + 100 hoàn cược
    assert await _wallet() == 1000


@pytest.mark.parametrize(
    "dealer_hand, expected_wallet",
    [
        (["9♣", "7♦"], 1100),  # dealer vươn 22 -> player thắng
        (["9♣", "10♦"], 900),  # dealer 19 -> player thua
        (["9♣", "9♦"], 1000),  # hòa -> hoàn cược
    ],
)
async def test_on_timeout_settles_offline(temp_db, dealer_hand, expected_wallet):
    game_id = await _start_game(bet=100, wallet=1000)
    view, _ = _view(
        bet=100,
        player_hand=["10♥", "8♦"],
        dealer_hand=dealer_hand,
        deck=["6♣"],
    )
    view.game_id = game_id
    view.message = FakeMessage()
    # discord.py _dispatch_timeout: stop() TRƯỚC, on_timeout() sau.
    view.stop()
    assert view.is_finished() is True

    await view.on_timeout()

    assert view.is_finished() is True
    assert len(view.message.edits) == 1
    assert all(child.disabled for child in view.children)
    assert await _wallet() == expected_wallet


async def test_finish_game_twice_settles_once(temp_db):
    game_id = await _start_game(bet=100, wallet=1000)
    view, _ = _view(
        bet=100,
        player_hand=["10♥", "7♦"],
        dealer_hand=["9♣", "7♦"],
        deck=["6♣"],
    )
    view.game_id = game_id
    interaction = _interaction("u1")

    await view.finish_game("win", interaction)
    await view.finish_game("win", interaction)

    assert len(interaction.response.edits) == 1
    assert await _wallet() == 1100


async def test_hit_edits_live_view_without_typeerror(temp_db):
    game_id = await _start_game(bet=100, wallet=1000)
    view, _ = _view(
        bet=100,
        player_hand=["7♦", "5♣"],
        dealer_hand=["9♣", "7♦"],
        deck=["6♣"],
    )
    view.game_id = game_id
    interaction = _interaction("u1")

    await view.children[0].callback(interaction)

    assert view.player_hand == ["7♦", "5♣", "6♣"]
    assert view.is_finished() is False
    assert len(interaction.response.edits) == 1
    assert interaction.response.stored_views == [view]
    # Chưa settle: chỉ đã trừ cược 100.
    assert await _wallet() == 900


async def test_blackjack_command_send_failure_refunds_bet(temp_db, monkeypatch):
    monkeypatch.setattr(
        eco,
        "create_deck",
        # Không instant 21: player 17, dealer 13.
        lambda: ["2♣", "3♣", "4♣", "5♣", "6♣", "7♣", "8♣", "9♣"],
    )
    import database as db

    db.update_user_balance("g1", "u1", 1000, 0)
    ctx = _context()

    async def fail_send(content=None, **kwargs):
        raise RuntimeError("discord offline")

    ctx.send = fail_send

    with pytest.raises(RuntimeError, match="discord offline"):
        await eco.Economy.blackjack.callback(None, ctx, 100)

    # 1000 - 100 cược + 100 hoàn cược khi gửi message thất bại.
    assert await _wallet() == 1000


async def test_blackjack_command_instant_21_sends_with_finished_view(
    temp_db, monkeypatch
):
    monkeypatch.setattr(
        eco,
        "create_deck",
        # BlackjackView.pop() lấy từ cuối deck, nên lá cần thiết nằm ở cuối.
        lambda: ["2♣", "3♣", "4♣", "5♣", "9♣", "7♦", "A♠", "K♥"],
    )
    import database as db

    db.update_user_balance("g1", "u1", 1000, 0)
    ctx = _context()

    await eco.Economy.blackjack.callback(None, ctx, 100)

    assert len(ctx.sent) == 1
    sent = ctx.sent[0]
    assert sent["view"] is not None
    assert sent["view"].is_finished() is True
    # SDK không lưu view đã finished; command không edit lại message instant.
    assert ctx.stored_views == []
    assert sent["message"].edits == []
    # 1000 - 100 cược + 250 blackjack (x2.5)
    assert await _wallet() == 1150
