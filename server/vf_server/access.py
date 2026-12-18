"""Who may use the server: the players listed in VF_USERS, each with an agent token.

The player id is the number before the token. With the Telegram bot it is the player's
Telegram ID, so the bot and the agent meet under one id.
"""

import hmac
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

log = logging.getLogger(__name__)


class Source(StrEnum):
    AGENT = "agent"
    TELEGRAM = "telegram"


class Outcome(StrEnum):
    """What became of a message, for the usage log."""

    DELIVERED = "delivered"  # typed into the game
    ROUTED = "routed"  # shown to the player as a card or with buttons; sent on their tap
    FAILED = "failed"  # the agent did not type it (offline, WoW not focused, timeout)
    SKIPPED = "skipped"  # not a chat message
    EMPTY = "empty"  # no words heard
    STT_ERROR = "stt_error"  # speech recognition failed


class Reason(StrEnum):
    """Why something was refused. The texts for players are in the locales (access.<reason>)."""

    UNKNOWN = "unknown"  # no player with this token or Telegram ID
    RATE = "rate"  # too many messages in a minute


@dataclass(frozen=True, slots=True)
class Refusal:
    reason: str


@dataclass(frozen=True, slots=True)
class Player:
    user_id: int


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """What one Claude request used, from response.usage."""

    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True, slots=True)
class Usage:
    """What one processed message became and what it used, for the log."""

    user_id: int
    source: Source
    outcome: Outcome
    ai: bool = False  # Claude decided the channel and the text
    audio_s: float = 0.0
    tokens: TokenUsage | None = None


class Access:
    """VF_USERS: a fixed list of player ids and agent tokens."""

    def __init__(self, users: Mapping[int, str]) -> None:
        self._tokens = tuple(users.items())  # (user id, token)
        self.users = frozenset(users)

    def resolve_agent(self, token: str) -> Player | Refusal:
        # Compare against every token so timing does not reveal which one matched.
        found = None
        for user_id, expected in self._tokens:
            if hmac.compare_digest(token.encode(), expected.encode()):
                found = user_id
        return Player(found) if found is not None else Refusal(Reason.UNKNOWN)

    def resolve_telegram(self, telegram_id: int) -> Player | Refusal:
        return Player(telegram_id) if telegram_id in self.users else Refusal(Reason.UNKNOWN)

    def usage(self, report: Usage) -> None:
        """Log what a Claude request used, to keep an eye on the bill."""
        if report.tokens is not None:
            t = report.tokens
            log.info(
                "usage user %s %s: %s in %d out %d cache %d/%d",
                report.user_id, report.outcome, t.model, t.input_tokens, t.output_tokens,
                t.cache_read_tokens, t.cache_write_tokens,
            )
