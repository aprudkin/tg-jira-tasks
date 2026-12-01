"""Оркестрация /sync и /track, вынесенная в NotificationService (кандидат D).

Раньше это была логика в необтестированных хендлерах; теперь — методы сервиса,
принимающие решение и меняющие состояние (без check_now — тот остаётся за хендлером).
"""
import asyncio

import pytest

import bot.services.notifications as nots


@pytest.fixture
def svc(state_path, fake_jira):
    # Без _bot: subscribe/add_channel не поднимают фоновые задачи (_start_channel_task no-op)
    return nots.NotificationService(jira=fake_jira, state_file=state_path)


# ---- enable_personal ------------------------------------------------------

@pytest.mark.asyncio
async def test_enable_personal_new_subscription(svc):
    outcome = await svc.enable_personal(100, 15)
    assert outcome.status == "enabled"
    assert outcome.interval == 15
    assert svc.is_subscribed(100)


@pytest.mark.asyncio
async def test_enable_personal_default_interval_when_none(svc):
    outcome = await svc.enable_personal(100, None)
    assert outcome.status == "enabled"
    assert outcome.interval == svc.DEFAULT_INTERVAL_MINUTES


@pytest.mark.asyncio
async def test_enable_personal_interval_changed(svc):
    await svc.enable_personal(100, 15)
    outcome = await svc.enable_personal(100, 30)
    assert outcome.status == "interval_changed"
    assert outcome.old_interval == 15
    assert outcome.interval == 30
    assert svc.get_interval() == 30


@pytest.mark.asyncio
async def test_enable_personal_unchanged(svc):
    await svc.enable_personal(100, 15)
    outcome = await svc.enable_personal(100, 15)
    assert outcome.status == "unchanged"
    assert outcome.interval == 15


@pytest.mark.asyncio
async def test_enable_personal_chat_busy(svc):
    await svc.enable_personal(100, 15)  # чат привязан к 100
    outcome = await svc.enable_personal(999, 15)  # другой чат
    assert outcome.status == "chat_busy"


# ---- track_colleague ------------------------------------------------------

@pytest.mark.asyncio
async def test_track_colleague_success(svc, fake_jira):
    fake_jira.has_visible_assigned_tasks.return_value = True
    outcome = await svc.track_colleague(100, "jdoe", "🔵", 20)
    assert outcome.status == "tracked"
    assert outcome.has_visible_assigned_tasks is True
    assert outcome.channel.user == "jdoe"
    assert outcome.channel.emoji == "🔵"
    assert svc.get_channel("jdoe") is not None


@pytest.mark.asyncio
async def test_track_colleague_probe_failure_adds_no_channel(
    svc, fake_jira, jira_http_failure, caplog
):
    fake_jira.has_visible_assigned_tasks.side_effect = jira_http_failure
    outcome = await svc.track_colleague(100, "jdoe")
    assert outcome.status == "probe_failed"
    assert svc.get_channel("jdoe") is None
    assert svc._chat_id is None
    assert "Jira track probe failed error_type=JIRAError http_status=503" in caplog.text
    assert "fixture-private" not in caplog.text


@pytest.mark.asyncio
async def test_track_probe_rebinds_original_chat_after_last_channel_is_removed(
    svc, fake_jira
):
    await svc.enable_personal(100, 15)
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def blocked_probe(user):
        probe_started.set()
        await release_probe.wait()
        return True

    fake_jira.has_visible_assigned_tasks.side_effect = blocked_probe
    track_task = asyncio.create_task(svc.track_colleague(100, "alice"))
    await probe_started.wait()

    assert await svc.unsubscribe(100) is True
    assert svc._chat_id is None
    release_probe.set()

    outcome = await track_task
    assert outcome.status == "tracked"
    assert svc._chat_id == 100
    assert svc.get_channel("alice") is outcome.channel


@pytest.mark.asyncio
async def test_track_probe_cannot_add_original_chat_channel_after_another_chat_binds(
    svc, fake_jira
):
    await svc.enable_personal(100, 15)
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def blocked_probe(user):
        probe_started.set()
        await release_probe.wait()
        return True

    fake_jira.has_visible_assigned_tasks.side_effect = blocked_probe
    track_task = asyncio.create_task(svc.track_colleague(100, "alice"))
    await probe_started.wait()

    assert await svc.unsubscribe(100) is True
    assert await svc.subscribe(200, 20) is True
    release_probe.set()

    outcome = await track_task
    assert outcome.status == "chat_busy"
    assert svc.is_subscribed(200)
    assert svc.get_channel("alice") is None


@pytest.mark.asyncio
async def test_track_colleague_chat_busy(svc):
    await svc.enable_personal(100, 15)  # чат уже привязан к 100
    outcome = await svc.track_colleague(999, "jdoe")
    assert outcome.status == "chat_busy"
    assert svc.get_channel("jdoe") is None
@pytest.mark.asyncio
async def test_track_colleague_respects_channel_limit(svc, fake_jira):
    svc._chat_id = 100
    svc._channels = {
        f"user-{index}": nots.Channel(user=f"user-{index}", interval_minutes=15, emoji="🔵")
        for index in range(svc.MAX_COLLEAGUE_CHANNELS)
    }

    outcome = await svc.track_colleague(100, "new-user")

    assert outcome.status == "limit_reached"
    fake_jira.has_visible_assigned_tasks.assert_not_awaited()
