"""Тесты атомарной записи sync_state.json (канальная схема)."""
import json
import os
import stat
from datetime import datetime

import pytest

import bot.services.notifications as nots


def test_save_state_writes_valid_json(state_path):
    svc = nots.NotificationService(state_file=state_path)
    svc._chat_id = 42
    svc._channels[nots.PERSONAL] = nots.Channel(
        user=nots.PERSONAL,
        interval_minutes=15,
        processed_events={"X-1": {"a", "b"}},
        processed_event_times={"X-1": {"a": datetime(2026, 1, 1, 12), "b": datetime(2026, 1, 1, 12, 1)}},
        last_check=datetime(2026, 1, 1, 12, 2),
    )
    svc._silent_users = {"alice"}

    svc._save_state_sync()

    data = json.loads(state_path.read_text())
    assert data["chat_id"] == 42
    me = data["channels"][nots.PERSONAL]
    assert me["interval_minutes"] == 15
    assert set(me["processed_events"]["X-1"]) == {"a", "b"}
    assert data["schema_version"] == 2
    assert me["cursor_utc"] == "2026-01-01T12:02:00Z"
    restored = nots.NotificationService(state_file=state_path)
    assert restored.get_channel(nots.PERSONAL).last_check == datetime(2026, 1, 1, 12, 2)
    assert data["silent_users"] == ["alice"]


def test_save_state_does_not_leave_tmp_file(state_path):
    svc = nots.NotificationService(state_file=state_path)
    svc._chat_id = 1
    svc._save_state_sync()

    leftover = list(state_path.parent.glob("*.tmp"))
    assert leftover == []


def test_save_state_overwrites_atomically(state_path):
    """Второй save полностью заменяет первый, не оставляя мусора."""
    svc = nots.NotificationService(state_file=state_path)
    svc._chat_id = 1
    svc._save_state_sync()

    svc._chat_id = 2
    svc._save_state_sync()

    data = json.loads(state_path.read_text())
    assert data["chat_id"] == 2


def test_save_state_does_not_touch_original_on_serialize_error(state_path):
    """Если сериализация рухнет после первого успешного save — оригинал остаётся."""
    svc = nots.NotificationService(state_file=state_path)
    svc._chat_id = 1
    svc._save_state_sync()
    original = state_path.read_text()

    # Подкладываем не-сериализуемый объект в дедуп канала
    svc._channels[nots.PERSONAL] = nots.Channel(
        user=nots.PERSONAL,
        interval_minutes=30,
        processed_events={"X-1": {object()}},  # set с object() не сериализуется
    )
    svc._save_state_sync()

    # Файл всё ещё содержит первую версию (а не обрезанный/пустой результат)
    assert state_path.read_text() == original


async def test_snapshot_syncs_contents_before_replace_and_directories_after(tmp_path, monkeypatch):
    state_path = tmp_path / "new" / "data" / "sync_state.json"
    temp_path = state_path.with_suffix(".json.tmp")
    svc = nots.NotificationService(state_file=state_path)
    real_fsync = os.fsync
    synced_inodes = []

    def observe(fd):
        state = os.fstat(fd)
        if stat.S_ISDIR(state.st_mode):
            assert json.loads(state_path.read_text())["chat_id"] == 100
        else:
            assert not state_path.exists()
            assert json.loads(temp_path.read_text())["chat_id"] == 100
        real_fsync(fd)
        synced_inodes.append(state.st_ino)

    monkeypatch.setattr(os, "fsync", observe)
    assert await svc.subscribe(100)

    assert synced_inodes == [
        path.stat().st_ino for path in (state_path, state_path.parent, state_path.parent.parent, tmp_path)
    ]


async def test_file_fsync_failure_does_not_replace_snapshot(state_path, monkeypatch):
    svc = nots.NotificationService(state_file=state_path)
    assert await svc.subscribe(100)
    previous = state_path.read_bytes()

    def fail(_fd):
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(nots.StateSaveError):
        await svc.set_user_silent(100, "alice", silent=True)

    assert state_path.read_bytes() == previous
    assert svc.get_silent_users() == set()
    assert not state_path.with_suffix(".json.tmp").exists()


async def test_retry_resyncs_new_directory_entries_after_failed_sync(tmp_path, monkeypatch):
    state_path = tmp_path / "new" / "data" / "sync_state.json"
    svc = nots.NotificationService(state_file=state_path)
    real_fsync = os.fsync
    ancestor_inode = tmp_path.stat().st_ino
    ancestor_attempts = 0

    def fail_ancestor_once(fd):
        nonlocal ancestor_attempts
        if os.fstat(fd).st_ino == ancestor_inode:
            ancestor_attempts += 1
            if ancestor_attempts == 1:
                raise OSError("ancestor fsync failed")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_ancestor_once)
    with pytest.raises(nots.StateSaveError):
        await svc.subscribe(100)
    assert not svc.is_subscribed_chat(100)

    assert await svc.subscribe(100)
    assert svc.is_subscribed_chat(100)
    assert ancestor_attempts == 2
