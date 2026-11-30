"""Shared Telegram access policy for commands and background delivery."""

from dataclasses import dataclass

from bot.config import settings


@dataclass(frozen=True)
class AccessPolicy:
    """Authorize Telegram senders, command chats, and persisted destinations."""

    allowed_user_ids: frozenset[int]
    allowed_chat_ids: frozenset[int]
    allow_open_access: bool = False

    def allows_message(
        self, user_id: int | None, chat_id: int, chat_type: object
    ) -> bool:
        """Authorize a command using both its sender and destination chat."""
        if user_id is None:
            return False

        normalized_type = getattr(chat_type, "value", chat_type)
        if normalized_type == "private":
            return chat_id > 0 and chat_id == user_id and self.allows_delivery(chat_id)
        if normalized_type in {"group", "supergroup"}:
            return user_id in self.allowed_user_ids and chat_id in self.allowed_chat_ids
        return False

    def allows_delivery(self, chat_id: int) -> bool:
        """Authorize a persisted subscribed chat without an incoming sender."""
        if chat_id > 0:
            return self.allow_open_access or chat_id in self.allowed_user_ids
        if chat_id < 0:
            return chat_id in self.allowed_chat_ids
        return False


access_policy = AccessPolicy(
    allowed_user_ids=frozenset(settings.allowed_user_ids),
    allowed_chat_ids=frozenset(settings.allowed_group_chat_ids),
    allow_open_access=settings.allow_open_access,
)
