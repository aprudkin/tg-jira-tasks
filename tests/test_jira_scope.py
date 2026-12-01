"""Шов №4: get_events_since(since, target) — область поиска по целевому юзеру.

Мокаем JIRA-клиент (внешняя зависимость), наблюдаем переданный JQL и собранные события.
Проверяем контракт по полям, а не точную строку JQL:
- личный канал (target=None) → assignee + reporter + watcher по currentUser();
- канал коллеги (target="jdoe") → assignee-only, без reporter/watcher;
- назначение сверяется с каноническим идентификатором пользователя Jira.
"""
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from bot.services.jira import IncompleteJiraDataError, jira_service

SINCE = datetime(2026, 1, 1, 12, 0, 0)
# Дата в формате Jira, ПОЗЖЕ since — чтобы changelog-запись прошла фильтр
AFTER = "2026-01-02T10:00:00.000+0000"
# Дата создания РАНЬШЕ since — чтобы не порождать событие "created"
BEFORE = "2026-01-01T09:00:00.000+0000"


def _issue(*, assignee=None, assignee_to=None):
    """Фейковый issue с одной changelog-записью смены assignee (если задано)."""
    histories = []
    if assignee_to is not None:
        histories.append({
            "id": "h1",
            "created": AFTER,
            "author": {"name": "act", "displayName": "Act", "accountId": "act"},
            "items": [{"field": "assignee", "to": assignee_to, "toString": "Disp"}],
        })
    return {
        "id": "1",
        "key": "ABC-1",
        "fields": {
            "summary": "sum",
            "status": {"name": "In Progress"},
            "created": BEFORE,
            "creator": {"name": "me", "displayName": "Creator", "accountId": "acct-me"},
            "reporter": {"name": "rep", "displayName": "Rep", "accountId": "rep"},
            "assignee": assignee,
            "comment": {"comments": [], "startAt": 0, "total": 0},
        },
        "changelog": {"histories": histories, "startAt": 0, "total": len(histories)},
    }


def _mock_client(monkeypatch, issues, *, cloud=False):
    client = MagicMock()
    client._is_cloud = cloud
    client._options = {}
    client._session = None
    captured = {}
    def fake_search(jql, *, startAt=0, fields, **_):
        captured["jql"] = jql
        captured["fields"] = fields
        if cloud:
            return {"issues": issues, "isLast": True}
        return {"issues": issues, "startAt": startAt, "total": len(issues)}
    client.search_issues.side_effect = fake_search
    client.enhanced_search_issues.side_effect = fake_search
    me = {None: "acct-me" if cloud else "me", "accountId": "acct-me", "key": "JIRAUSER10100"}
    client.current_user.side_effect = lambda field=None: me[field]
    monkeypatch.setattr(jira_service, "_client", client)
    return captured


async def test_personal_scope_covers_assignee_reporter_watcher(monkeypatch):
    captured = _mock_client(monkeypatch, [_issue()])
    await jira_service.get_events_since(SINCE)  # target по умолчанию — личный канал
    jql = captured["jql"]
    assert "assignee = currentUser()" in jql
    assert "reporter = currentUser()" in jql
    assert "watcher = currentUser()" in jql


@pytest.mark.parametrize("cloud", [False, True])
async def test_creation_uses_creator_identity_and_survives_issue_key_change(monkeypatch, cloud):
    issue = _issue()
    issue["fields"]["created"] = AFTER
    captured = _mock_client(monkeypatch, [issue], cloud=cloud)
    until = datetime(2026, 1, 3)

    event, = await jira_service.get_events_since(SINCE, until=until)
    assert "reporter = currentUser()" in captured["jql"]
    assert "creator" in captured["fields"] and "reporter" not in captured["fields"]
    assert event.event_type == "created"
    assert event.author == "Creator"
    assert event.author_id == await jira_service.get_current_user()
    assert event.issue_id == "1"
    assert event.id == "created_1"

    issue["key"] = "MOVED-1"
    moved_event, = await jira_service.get_events_since(SINCE, until=until)
    assert (moved_event.issue_id, moved_event.id) == (event.issue_id, event.id)
    assert moved_event.issue_key == "MOVED-1"
    assert moved_event.issue_url.endswith("/browse/MOVED-1")


@pytest.mark.parametrize("cloud", [False, True])
async def test_byme_uses_creator_and_still_requires_another_assignee(monkeypatch, cloud):
    captured = _mock_client(monkeypatch, [], cloud=cloud)

    await jira_service.get_tasks_created_by_me()

    assert "creator = currentUser() AND assignee != currentUser()" in captured["jql"]
    assert "reporter" not in captured["jql"]
    assert "IS EMPTY" not in captured["jql"]


@pytest.mark.parametrize("cloud", [False, True])
async def test_watching_includes_unassigned_issues(monkeypatch, cloud):
    captured = _mock_client(monkeypatch, [_issue()], cloud=cloud)

    task, = await jira_service.get_watching_tasks()

    assert task.assignee is None
    assert "watcher = currentUser() AND (assignee != currentUser() OR assignee IS EMPTY)" in captured["jql"]


@pytest.mark.parametrize(
    "cloud, target, assignee, canonical_id",
    [
        (True, "jdoe@example.test", {"accountId": "acct-jdoe"}, "acct-jdoe"),
        (False, "jdoe", {"name": "jdoe", "key": "JIRAUSER10101"}, "JIRAUSER10101"),
    ],
)
async def test_colleague_scope_and_assigned_event_use_the_correct_identity(
    monkeypatch, cloud, target, assignee, canonical_id
):
    captured = _mock_client(
        monkeypatch, [_issue(assignee=assignee, assignee_to=canonical_id)], cloud=cloud
    )
    events = await jira_service.get_events_since(SINCE, target=target)
    jql = captured["jql"]
    assert f'assignee = "{target}"' in jql
    assert "reporter" not in jql
    assert "watcher" not in jql
    assert [(e.issue_id, e.event_type) for e in events] == [("1", "assigned")]


@pytest.mark.parametrize("destination", ["someone-else", "jdoe", None])
async def test_colleague_assigned_event_only_for_canonical_target(monkeypatch, destination):
    issue = _issue(assignee={"name": "jdoe", "key": "JIRAUSER10101"}, assignee_to="someone-else")
    item = issue["changelog"]["histories"][0]["items"][0]
    if destination is None:
        del item["to"]
    else:
        item["to"] = destination
    _mock_client(monkeypatch, [issue])
    events = await jira_service.get_events_since(SINCE, target="jdoe")
    assert not any(e.event_type == "assigned" for e in events)


@pytest.mark.parametrize(
    "cloud, canonical_id", [(False, "JIRAUSER10100"), (True, "acct-me")]
)
async def test_personal_assignment_matches_current_user_even_if_issue_now_belongs_to_someone_else(
    monkeypatch, cloud, canonical_id
):
    _mock_client(
        monkeypatch,
        [_issue(assignee={"key": "someone-else", "accountId": "acct-other"}, assignee_to=canonical_id)],
        cloud=cloud,
    )
    events = await jira_service.get_events_since(SINCE)
    assert [(event.id, event.event_type) for event in events] == [("assign_h1_assignee", "assigned")]


async def test_colleague_missing_canonical_assignee_id_does_not_confirm_partial_history(monkeypatch):
    _mock_client(monkeypatch, [_issue(assignee={"name": "jdoe"}, assignee_to="JIRAUSER10101")])
    with pytest.raises(IncompleteJiraDataError, match="canonical ID"):
        await jira_service.get_events_since(SINCE, target="jdoe")
