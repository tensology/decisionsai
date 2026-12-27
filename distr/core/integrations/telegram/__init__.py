"""Telegram WebSocket integration — split into mixins for maintainability.

Public API:
    from distr.core.integrations.telegram import TelegramWebSocketManager, hash_channel_id
"""

from distr.core.integrations.telegram.utils import hash_channel_id

__all__ = ["TelegramWebSocketManager", "hash_channel_id"]


def __getattr__(name: str):
    if name == "TelegramWebSocketManager":
        from distr.core.integrations.telegram.manager import TelegramWebSocketManager
        return TelegramWebSocketManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
