"""Who may use the server (VF_USERS), the rate limit and the log of what Claude used."""

import asyncio
import json
import logging

import aiohttp
import pytest
from aiogram import Bot, Dispatcher
from aiohttp.test_utils import TestServer

from vf_server.access import Access, Outcome, Player, Reason, Refusal, Source, TokenUsage, Usage
from vf_server.bot import COMMANDS, set_commands, setup_bot
from vf_server.chat import Channel, ChatMessage
from vf_server.config import Settings
from vf_server.hub import AgentHub
from vf_server.i18n import t
from vf_server.router import Decision, RouteResult
from vf_server.service import RateLimit, VoiceService
from vf_server.store import Store
from tests.test_i18n import RecordingSession
from tests.test_voice import FakeTranscriber, frame, wav
from tests.test_widgets import FakeHub

TOKEN = "test-token-0123456789abcdef"
USER = 42  # the player's Telegram ID, as in VF_USERS


class Claude:
    """A router that is Claude: always routes to the guild and reports what it used."""

    allow_transform = True

    def __init__(self):
        self.calls = 0

    async def route(self, transcript, ctx):
        self.calls += 1
        message = ChatMessage(Channel.GUILD, "", transcript.capitalize())
        return RouteResult(Decision.SEND, message, "llm", usage=TokenUsage("claude-haiku-5-5", 900, 40, 800))


def test_access_is_the_user_list():
    access = Access({USER: TOKEN})
    assert access.resolve_agent(TOKEN) == Player(USER)
    assert access.resolve_agent("x" * 26) == Refusal(Reason.UNKNOWN)
    assert access.resolve_telegram(USER) == Player(USER)
    assert access.resolve_telegram(777) == Refusal(Reason.UNKNOWN)


def test_rate_limit_is_a_sliding_minute_per_player():
    rate = RateLimit(2)
    assert rate.allow(1, now=0) and rate.allow(1, now=10)
    assert not rate.allow(1, now=20)
    assert rate.allow(2, now=20)
    assert rate.allow(1, now=60.5)  # the first one left the window
    assert all(RateLimit(0).allow(1, now=0) for _ in range(100))


def test_settings_need_the_user_list():
    settings = Settings.from_env({"VF_USERS": f"{USER}:{TOKEN}"})
    assert settings.users == {USER: TOKEN}
    assert settings.telegram_token == ""  # agents only
    with pytest.raises(ValueError, match="VF_USERS"):
        Settings.from_env({"VF_TELEGRAM_TOKEN": "1:x"})


def test_usage_is_logged_when_claude_was_asked(caplog):
    access = Access({})
    with caplog.at_level(logging.INFO, logger="vf_server.access"):
        access.usage(Usage(USER, Source.AGENT, Outcome.EMPTY))
        access.usage(Usage(USER, Source.AGENT, Outcome.DELIVERED, True, 1.5, TokenUsage("claude-haiku-5-5", 900, 40, 800)))
    [line] = caplog.messages
    assert line == "usage user 42 delivered: claude-haiku-5-5 in 900 out 40 cache 800/0"


# ---------------------------------------------------------------------- agent


async def connect(hub, service, token=TOKEN, uploads=(), until=lambda got: False):
    """A fake agent: sends recordings, acks typing, collects everything until `until`."""
    hub.voice_handler = service.handle_agent_voice
    got = []
    async with TestServer(hub.app()) as server, aiohttp.ClientSession() as s:
        async with asyncio.timeout(5):
            async with s.ws_connect(server.make_url("/ws"), headers={"Authorization": f"Bearer {token}"}) as ws:
                await ws.send_json({"type": "hello", "version": "0.4.0", "mode": "addon"})
                for data in uploads:
                    await ws.send_bytes(data)
                async for msg in ws:
                    data = json.loads(msg.data)
                    got.append(data)
                    if data["type"] == "send":
                        await ws.send_json({"type": "ack", "id": data["id"], "status": "ok"})
                    if until(got):
                        break
                return got, ws.close_code


def make_service(transcriber=None, router=None, rate_per_min=20):
    hub = AgentHub({USER: TOKEN}, ack_timeout_s=2)
    stt = transcriber or FakeTranscriber("всем привет")
    return hub, VoiceService(Store(":memory:"), hub, stt, router=router, rate_per_min=rate_per_min), stt


def results(got):
    return [m for m in got if m["type"] == "voice_result"]


async def test_unknown_agent_token_gets_401():
    hub, _, _ = make_service()
    async with TestServer(hub.app()) as server, aiohttp.ClientSession() as s:
        async with s.get(server.make_url("/ws"), headers={"Authorization": "Bearer wrong-token-0123456789"}) as r:
            assert r.status == 401
            assert await r.json() == {"error": "unknown"}


async def test_claude_usage_of_a_recording_is_logged(caplog):
    hub, service, _ = make_service(router=Claude())
    with caplog.at_level(logging.INFO, logger="vf_server.access"):
        got, _ = await connect(hub, service, uploads=[frame("v1", wav(1.5))], until=results)
    [result] = results(got)
    assert result["status"] == "ok" and result["ai"] is True and result["channel"] == "guild"
    assert all(m["type"] != "account" for m in got)
    assert "usage user 42 delivered: claude-haiku-5-5 in 900 out 40 cache 800/0" in caplog.messages


async def test_too_many_recordings_in_a_minute_are_refused():
    hub, service, stt = make_service(rate_per_min=1)
    got, _ = await connect(hub, service, uploads=[frame("v1", wav(1)), frame("v2", wav(1))],
                           until=lambda got: len(results(got)) == 2)
    assert sorted(r["status"] for r in results(got)) == ["denied", "ok"]
    assert [r["reason"] for r in results(got) if r["status"] == "denied"] == ["rate"]
    assert len(stt.files) == 1


# ---------------------------------------------------------------------- bot


@pytest.fixture
def bot_with_player():
    hub = FakeHub(Access({USER: TOKEN}))
    service = VoiceService(Store(":memory:"), hub, FakeTranscriber("всем привет"), router=None, rate_per_min=1)
    dp = Dispatcher()
    setup_bot(dp, service)
    session = RecordingSession()
    bot = Bot("123456:" + "A" * 35, session=session)
    updates = iter(range(1, 1000))

    async def message(uid=USER, text=None):
        payload = {
            "message_id": 1, "date": 0, "chat": {"id": uid, "type": "private"},
            "from": {"id": uid, "is_bot": False, "first_name": "K", "language_code": "en"},
        }
        if text is not None:
            payload["text"] = text
            if text.startswith("/"):
                payload["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        before = len(session.requests)
        await dp.feed_raw_update(bot, {"update_id": next(updates), "message": payload})
        return session.requests[before:]

    return hub, service, message


def only(requests, method):
    [found] = [data for name, data in requests if name == method]
    return found


async def test_strangers_get_their_telegram_id(bot_with_player):
    _, _, message = bot_with_player
    for text in ("/start", "guild hi"):
        reply = only(await message(uid=5, text=text), "sendMessage")
        assert reply["text"] == t("en", "bot.not_allowed", id=5)
        assert "reply_markup" not in reply


async def test_telegram_message_is_typed_and_rate_limited(bot_with_player):
    hub, service, message = bot_with_player
    service.store.update_ui(USER, widgets=False)
    hub.online = False  # no agent: nothing is counted or sent
    assert only(await message(text="привет"), "sendMessage")["text"] == t("en", "ack.offline")

    hub.online = True
    await message(text="в гильдию всем привет")
    assert hub.sent == [ChatMessage(Channel.GUILD, "", "Всем привет")]
    assert only(await message(text="привет"), "sendMessage")["text"] == t("en", "access.rate")
    assert len(hub.sent) == 1


async def test_the_bot_sells_nothing(bot_with_player):
    _, _, message = bot_with_player
    for command in ("/buy", "/terms", "/paysupport"):
        assert await message(text=command) == []

    session = RecordingSession()
    await set_commands(Bot("123456:" + "A" * 35, session=session))
    menus = [data["commands"] for name, data in session.requests if name == "setMyCommands"]
    assert all([c["command"] for c in menu] == list(COMMANDS) for menu in menus)
