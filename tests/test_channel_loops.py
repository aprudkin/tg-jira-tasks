"""Интеграция: реальные фоновые циклы каналов + concurrency-safe сохранение.

Гоняем настоящий _channel_loop через start()/stop() (фейки только у Jira/Telegram) —
то, что юнит-тесты с прямым вызовом _check_channel не покрывали. Проверяем, что при
одновременном тике нескольких каналов состояние на диске остаётся валидным и полным
(регресс: общий tmp-файл + межпоточная итерация dict'ов ломали атомарность).
"""
import asyncio
import threading
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import bot.services.notifications as nots
from bot.services.jira import JiraEvent, JiraService


def _evt(issue_key: str, event_id: str, *, issue_id: str = "101") -> JiraEvent:
    return JiraEvent(
        issue_id=issue_id, issue_key=issue_key, issue_summary="s", issue_url=f"u/{issue_key}",
        event_type="comment", author="bob", author_id="bob", details="d", id=event_id,
    )


@pytest.mark.asyncio
async def test_two_channel_loops_tick_deliver_and_persist(state_path):
    async def fake_events(since, target=None, *, until=None):
        if target is None:
            return [_evt("ME-1", "e_me")]
        return [_evt("JD-1", "e_jd", issue_id="102")]

    # Первая проверка почти сразу; интервал огромный, чтобы тикнуло ровно по разу
    s = nots.NotificationService(
        jira=SimpleNamespace(get_events_since=fake_events),
        state_file=state_path,
        first_check_delay=0.02,
    )
    s._chat_id = 100
    now = datetime(2026, 1, 1, 12, 0, 0)
    s._channels[nots.PERSONAL] = nots.Channel(user=nots.PERSONAL, interval_minutes=999, last_check=now)
    s._channels["jdoe"] = nots.Channel(user="jdoe", interval_minutes=999, emoji="🔵", last_check=now)

    bot = AsyncMock()
    s.start(bot)
    await asyncio.sleep(0.15)  # даём обоим циклам тикнуть одновременно
    await s.stop()

    # Оба канала доставили своё событие
    assert bot.send_message.await_count == 2

    # Состояние на диске валидно и содержит дедуп ОБОИХ каналов (не потеряно гонкой)
    fresh = nots.NotificationService(state_file=state_path)
    assert fresh._chat_id == 100
    assert fresh.get_channel(nots.PERSONAL).processed_events["id:101"] == {"e_me"}
    assert fresh.get_channel("jdoe").processed_events["id:102"] == {"e_jd"}


@pytest.mark.asyncio
async def test_untrack_drains_direct_check_without_late_notification(state_path):
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def blocked_events(since, target=None, *, until=None):
        fetch_started.set()
        await release_fetch.wait()
        return [_evt("JD-1", "late")]

    s = nots.NotificationService(
        jira=SimpleNamespace(get_events_since=blocked_events),
        state_file=state_path,
    )
    s._bot = AsyncMock()
    s._chat_id = 100
    now = datetime(2026, 1, 1, 12, 0, 0)
    s._channels[nots.PERSONAL] = nots.Channel(
        user=nots.PERSONAL,
        interval_minutes=30,
        processed_events={"ME-1": {"seen"}},
        last_check=now,
    )
    s._channels["i.roschina"] = nots.Channel(
        user="i.roschina", interval_minutes=15, emoji="🔵", last_check=now
    )

    check_task = asyncio.create_task(s.check_now("i.roschina"))
    await fetch_started.wait()
    remove_task = asyncio.create_task(s.remove_channel(100, "i.roschina"))
    await asyncio.sleep(0)

    # /untrack уже деактивировал канал, но подтверждение ждёт текущую проверку.
    assert s.get_channel("i.roschina") is None
    assert not remove_task.done()

    release_fetch.set()
    assert await remove_task is True
    await check_task

    # Проверка, начатая до /untrack, не отправляет событие после деактивации.
    s._bot.send_message.assert_not_awaited()

    # Удаление записано на диск, остальные каналы и их дедуп не затронуты.
    fresh = nots.NotificationService(state_file=state_path)
    assert fresh.get_channel("i.roschina") is None
    assert fresh.get_channel(nots.PERSONAL).processed_events["ME-1"] == {"seen"}


@pytest.mark.parametrize("user", [nots.PERSONAL, "jdoe"])
async def test_shorter_interval_reschedules_waiting_loop(state_path, monkeypatch, user):
    monkeypatch.setattr(nots, "SECONDS_PER_MINUTE", 0.1)
    first_poll = asyncio.Event()
    next_poll = asyncio.Event()
    poll_tasks = []

    async def fetch(since, target=None, *, until=None):
        poll_tasks.append(asyncio.current_task())
        (first_poll if len(poll_tasks) == 1 else next_poll).set()
        return []

    service = nots.NotificationService(
        jira=SimpleNamespace(get_events_since=fetch),
        state_file=state_path,
        first_check_delay=0,
    )
    await service.subscribe(100, 30)
    if user != nots.PERSONAL:
        # Keep only the colleague's background poll active.
        await service.add_channel(user, interval=30)
        await service.unsubscribe(100)
    channel = service.get_channel(user)
    assert channel is not None
    service.start(AsyncMock())
    try:
        await asyncio.wait_for(first_poll.wait(), 1)
        async with channel.check_lock:
            cursor = channel.last_check
        if user == nots.PERSONAL:
            assert await service.update_interval(100, 1)
        else:
            await service.add_channel(user, interval=1)
        assert channel.last_check == cursor
        assert poll_tasks[0] is service._tasks[user]
        await asyncio.wait_for(next_poll.wait(), 1)
        assert poll_tasks == [poll_tasks[0], poll_tasks[0]]
    finally:
        await service.stop()


async def test_untrack_waits_for_inflight_jira_worker_before_returning(state_path):
    loop = asyncio.get_running_loop()
    fetch_started = asyncio.Event()
    release_fetch = threading.Event()
    fetch_finished = threading.Event()

    def search(*args, **kwargs):
        loop.call_soon_threadsafe(fetch_started.set)
        if not release_fetch.wait(2):
            raise TimeoutError("test did not release Jira request")
        fetch_finished.set()
        return {"issues": [], "startAt": 0, "total": 0}

    jira = JiraService()
    jira._client = MagicMock(_is_cloud=False)
    jira._client.search_issues.side_effect = search
    service = nots.NotificationService(jira=jira, state_file=state_path, first_check_delay=0)
    await service.subscribe(100)
    channel = await service.add_channel("jdoe")
    await service.unsubscribe(100)
    bot = AsyncMock()
    service.start(bot)
    removal = None
    try:
        await asyncio.wait_for(fetch_started.wait(), 1)
        removal = asyncio.create_task(service.remove_channel(100, "jdoe"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert service.get_channel("jdoe") is None
        assert channel.check_lock.locked()
        assert not removal.done()
    finally:
        release_fetch.set()
        if removal is not None:
            assert await asyncio.wait_for(removal, 1)
        await service.stop()

    assert fetch_finished.is_set()
    bot.send_message.assert_not_awaited()
    assert not nots.NotificationService(state_file=state_path).is_subscribed_chat(100)


@pytest.mark.asyncio
async def test_concurrent_saves_produce_valid_state(state_path):
    s = nots.NotificationService(state_file=state_path)
    s._chat_id = 100
    s._channels[nots.PERSONAL] = nots.Channel(
        user=nots.PERSONAL, interval_minutes=30, processed_events={"A-1": {"x"}}
    )
    s._channels["jdoe"] = nots.Channel(
        user="jdoe", interval_minutes=15, emoji="🔵", processed_events={"B-1": {"y"}}
    )

    # 8 конкурентных сохранений не должны побить файл
    await asyncio.gather(*[s._save_state() for _ in range(8)])

    fresh = nots.NotificationService(state_file=state_path)
    assert fresh._chat_id == 100
    assert fresh.get_channel(nots.PERSONAL).processed_events["A-1"] == {"x"}
    assert fresh.get_channel("jdoe").processed_events["B-1"] == {"y"}
