"""Регрессии безопасных ответов команд с пользовательскими значениями."""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

from aiogram.filters import CommandObject
import pytest

import bot.handlers.tasks as tasks
import bot.services.jira as jira_module
from bot.services.jira import JiraService
from bot.services.notifications import Channel, NotificationService


def _message(chat_id: int = 100):
    message = MagicMock()
    message.answer = AsyncMock()
    message.chat.id = chat_id
    return message


def _command(name: str, args: str | None = None) -> CommandObject:
    return CommandObject(prefix="/", command=name, mention=None, args=args)


@pytest.mark.asyncio
async def test_track_usage_is_plain_valid_text():
    message = _message()
    await tasks.cmd_track(message, _command("track"))

    call = message.answer.await_args
    assert "<jira-user>" in call.kwargs["text"]
    assert call.kwargs["entities"] == []
    assert call.kwargs["parse_mode"] is None


@pytest.mark.asyncio
async def test_track_parse_error_is_plain_valid_text():
    message = _message()
    await tasks.cmd_track(message, _command("track", "jdoe invalid-marker"))

    call = message.answer.await_args
    assert "Не разобрал аргументы" in call.kwargs["text"]
    assert "<jira-user>" in call.kwargs["text"]
    assert call.kwargs["parse_mode"] is None


@pytest.mark.asyncio
async def test_untrack_usage_is_plain_valid_text():
    message = _message()
    await tasks.cmd_untrack(message, _command("untrack"))

    call = message.answer.await_args
    assert call.kwargs["text"] == "Usage: /untrack <jira-user>"
    assert call.kwargs["parse_mode"] is None


@pytest.mark.asyncio
async def test_silent_without_user_handles_jira_initialization_error(
    monkeypatch, state_path, fake_jira, jira_http_failure, caplog
):
    service = NotificationService(jira=fake_jira, state_file=state_path)
    await service.enable_personal(100)
    monkeypatch.setattr(tasks, "notification_service", service)
    message = _message()

    def failed_constructor(**kwargs):
        raise jira_http_failure

    monkeypatch.setattr(jira_module, "JIRA", failed_constructor)
    monkeypatch.setattr(tasks, "jira_service", JiraService())

    await tasks.cmd_silent(message, _command("silent"))

    message.answer.assert_awaited_once_with("⚠️ Could not determine your Jira username.")
    assert "Failed to fetch current Jira user error_type=JIRAError http_status=503" in caplog.text
    assert "fixture-private" not in caplog.text


@pytest.mark.asyncio
async def test_silent_rejects_identity_that_cannot_be_restored(
    monkeypatch, state_path, fake_jira
):
    service = NotificationService(jira=fake_jira, state_file=state_path)
    await service.enable_personal(100)
    await service.set_user_silent(100, "alice", silent=True)
    original_state = state_path.read_bytes()
    monkeypatch.setattr(tasks, "notification_service", service)
    message = _message()
    invalid_user = "alice\nbob"

    await tasks.cmd_silent(message, _command("silent", invalid_user))

    message.answer.assert_awaited_once_with("⚠️ Укажи корректное имя пользователя Jira.")
    assert invalid_user not in service.get_silent_users()
    assert state_path.read_bytes() == original_state
    restored = NotificationService(jira=fake_jira, state_file=state_path)
    assert restored.state_load_error is None
    assert restored.get_silent_users() == {"alice"}


async def test_other_chat_cannot_list_or_change_notification_settings(
    monkeypatch, state_path, fake_jira
):
    service = NotificationService(jira=fake_jira, state_file=state_path)
    await service.track_colleague(100, "tracked-colleague")
    await service.set_user_silent(100, "alice", silent=True)
    original_state = state_path.read_bytes()
    monkeypatch.setattr(tasks, "notification_service", service)
    jira = AsyncMock()
    monkeypatch.setattr(tasks, "jira_service", jira)
    other_chat = _message(200)
    denial = tasks.SUBSCRIBED_CHAT_ONLY_MESSAGE

    await tasks.cmd_tracks(other_chat)
    await tasks.cmd_silent(other_chat, _command("silent", "bob"))
    await tasks.cmd_unsilent(other_chat, _command("unsilent", "alice"))
    await tasks.cmd_silent(other_chat, _command("silent"))

    assert [call.args for call in other_chat.answer.await_args_list] == [(denial,)] * 4
    assert all(not call.kwargs for call in other_chat.answer.await_args_list)
    jira.get_current_user.assert_not_awaited()
    assert state_path.read_bytes() == original_state
    assert service.get_silent_users() == {"alice"}

    owner_chat = _message()
    await tasks.cmd_tracks(owner_chat)
    assert "tracked-colleague" in owner_chat.answer.await_args.kwargs["text"]
    await tasks.cmd_unsilent(owner_chat, _command("unsilent", "alice"))
    assert "Sound ON" in owner_chat.answer.await_args.kwargs["text"]
    restored = NotificationService(jira=fake_jira, state_file=state_path)
    assert restored.get_silent_users() == set()


async def test_silent_rechecks_chat_binding_after_jira_lookup(monkeypatch, state_path, fake_jira):
    service = NotificationService(jira=fake_jira, state_file=state_path)
    await service.enable_personal(100)
    monkeypatch.setattr(tasks, "notification_service", service)
    lookup_started = asyncio.Event()
    release_lookup = asyncio.Event()

    async def current_user():
        lookup_started.set()
        await release_lookup.wait()
        return "alice"

    monkeypatch.setattr(tasks.jira_service, "get_current_user", current_user)
    old_chat = _message()
    pending = asyncio.create_task(tasks.cmd_silent(old_chat, _command("silent")))
    try:
        await asyncio.wait_for(lookup_started.wait(), 1)
        assert await service.unsubscribe(100)
        await service.enable_personal(200)
        rebound_state = state_path.read_bytes()
    finally:
        release_lookup.set()
        await pending

    old_chat.answer.assert_awaited_once_with(tasks.SUBSCRIBED_CHAT_ONLY_MESSAGE)
    assert state_path.read_bytes() == rebound_state
    assert service.get_silent_users() == set()


async def test_tracks_lists_personal_channel_when_no_colleague_is_tracked(
    monkeypatch, state_path, fake_jira
):
    service = NotificationService(jira=fake_jira, state_file=state_path)
    await service.enable_personal(100, 15)
    monkeypatch.setattr(tasks, "notification_service", service)
    message = _message()

    await tasks.cmd_tracks(message)

    text = message.answer.await_args.kwargs["text"]
    assert "(личный) — интервал 15 мин" in text
    assert "Нет отслеживаемых коллег" in text


@pytest.mark.parametrize("cloud, response", [
    (False, {"issues": [], "startAt": 0, "total": 1}),
    (True, {"issues": [], "isLast": False, "nextPageToken": "next"}),
])
async def test_track_does_not_bind_chat_on_an_unproven_zero(
    monkeypatch, state_path, cloud, response
):
    jira = JiraService()
    jira._client = MagicMock(_is_cloud=cloud)
    search = jira._client.enhanced_search_issues if cloud else jira._client._get_json
    search.return_value = response
    service = NotificationService(jira=jira, state_file=state_path)
    monkeypatch.setattr(tasks, "notification_service", service)
    message = _message()

    await tasks.cmd_track(message, _command("track", "jdoe"))

    search.assert_called_once()
    assert "Не могу прочитать задачи" in message.answer.await_args.kwargs["text"]
    assert not service.is_subscribed_chat(100)
    assert not state_path.exists()


@pytest.mark.asyncio
async def test_tracks_escapes_nothing_and_chunks_many_channels(monkeypatch, state_path, fake_jira):
    message = _message()
    channels = [
        Channel(
            user=f'<user-{index} & "quoted">' + "x" * 80,
            interval_minutes=15,
            emoji="<🔵>",
            last_check=datetime(2026, 1, 1, 12, 0),
        )
        for index in range(100)
    ]
    service = NotificationService(jira=fake_jira, state_file=state_path)
    await service.enable_personal(100)
    monkeypatch.setattr(service, "list_channels", lambda: channels)
    monkeypatch.setattr(tasks, "notification_service", service)

    await tasks.cmd_tracks(message)

    assert message.answer.await_count > 1
    text = "".join(call.kwargs["text"] for call in message.answer.await_args_list)
    assert '<user-0 & "quoted">' in text
    assert "<🔵>" in text
    for call in message.answer.await_args_list:
        assert call.kwargs["parse_mode"] is None
        assert len(call.kwargs["text"].encode("utf-16-le")) // 2 <= 4096
