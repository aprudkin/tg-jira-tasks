"""Контрактные тесты пагинации Jira Cloud/Data Center без сетевых запросов."""
import asyncio
from datetime import datetime, timedelta
from threading import Event
from unittest.mock import AsyncMock, MagicMock
from weakref import ref

import pytest

import bot.services.notifications as nots
from bot.services.jira import IncompleteJiraDataError, JiraService

SINCE = datetime(2026, 1, 1, 12, 0, 0)
AFTER = "2026-01-02T10:00:00.000+0000"
BEFORE = "2026-01-01T09:00:00.000+0000"


def _dc_page(issues, *, start_at=0, total=None):
    return {
        "issues": issues,
        "startAt": start_at,
        "total": len(issues) if total is None else total,
    }


def _cloud_page(issues, *, next_token=None):
    page = {"issues": issues, "isLast": next_token is None}
    if next_token is not None:
        page["nextPageToken"] = next_token
    return page


def _task_issue(index: int):
    return {
        "id": str(index),
        "key": f"ABC-{index:04d}",
        "fields": {
            "summary": f"Task {index}",
            "status": {"name": "In Progress"},
            "assignee": None,
        },
    }


def _event_issue(*, comments, comment_total, histories, history_total):
    issue = _task_issue(1)
    issue["key"] = "ABC-1"
    issue["fields"].update(
        created=BEFORE,
        creator={"name": "creator", "displayName": "Creator", "accountId": "acct-creator"},
        assignee={"displayName": "Assignee"},
        comment={"comments": comments, "startAt": 0, "total": comment_total},
    )
    issue["changelog"] = {"histories": histories, "startAt": 0, "total": history_total}
    return issue


def _comment(comment_id: str):
    return {
        "id": comment_id,
        "created": AFTER,
        "body": f"Comment {comment_id}",
        "author": {"name": "author", "accountId": "author", "displayName": "Author"},
    }


def _history(history_id: str):
    return {
        "id": history_id,
        "created": AFTER,
        "author": {"name": "author", "accountId": "author", "displayName": "Author"},
        "items": [{"field": "status", "from": "1", "to": "2",
                   "fromString": "To Do", "toString": "In Progress"}],
    }


def _service(client) -> JiraService:
    client._options = {}
    client._session = None
    service = JiraService()
    service._client = client
    return service


def test_data_center_offset_pages_return_several_hundred_tasks():
    all_issues = [_task_issue(index) for index in range(350)]
    client = MagicMock()
    client._is_cloud = False

    def search(jql, *, startAt, maxResults, **kwargs):
        values = all_issues[startAt:startAt + maxResults]
        return _dc_page(values, start_at=startAt, total=len(all_issues))

    client.search_issues.side_effect = search

    tasks = _service(client)._search_issues("assignee = currentUser()")

    assert len(tasks) == 350
    assert [call.kwargs["startAt"] for call in client.search_issues.call_args_list] == [0, 100, 200, 300]
    assert client.search_issues.call_args.args[0].endswith("ORDER BY key ASC")


def test_cloud_token_pages_deduplicate_repeated_boundary_issue():
    first = [_task_issue(index) for index in range(100)]
    second = [_task_issue(99), _task_issue(100)]
    client = MagicMock()
    client._is_cloud = True

    def search(jql, *, nextPageToken, **kwargs):
        if nextPageToken is None:
            return _cloud_page(first, next_token="page-2")
        assert nextPageToken == "page-2"
        return _cloud_page(second)

    client.enhanced_search_issues.side_effect = search

    tasks = _service(client)._search_issues("assignee = currentUser()")

    assert len(tasks) == 101
    assert len({task.key for task in tasks}) == 101


def test_repeated_cloud_page_token_fails_instead_of_looping():
    client = MagicMock()
    client._is_cloud = True
    client.enhanced_search_issues.side_effect = [
        _cloud_page([_task_issue(1)], next_token="same"),
        _cloud_page([_task_issue(2)], next_token="same"),
    ]

    with pytest.raises(IncompleteJiraDataError, match="repeated page token"):
        _service(client)._search_issues("assignee = currentUser()")


def test_empty_data_center_page_before_total_fails_closed():
    client = MagicMock()
    client._is_cloud = False
    client.search_issues.return_value = _dc_page([], total=101)

    with pytest.raises(IncompleteJiraDataError, match="empty page before total"):
        _service(client)._search_issues("assignee = currentUser()")


def test_empty_cloud_page_with_continuation_fails_closed():
    client = MagicMock()
    client._is_cloud = True
    client.enhanced_search_issues.return_value = _cloud_page([], next_token="another-page")

    with pytest.raises(IncompleteJiraDataError, match="empty continuation page"):
        _service(client)._search_issues("assignee = currentUser()")


def test_interactive_limit_fails_without_returning_partial_tasks():
    client = MagicMock()
    client._is_cloud = False
    issues = [_task_issue(index) for index in range(101)]

    def search(jql, *, startAt, maxResults, **kwargs):
        values = issues[startAt:startAt + maxResults]
        return _dc_page(values, start_at=startAt, total=len(issues))

    client.search_issues.side_effect = search
    service = _service(client)
    service.INTERACTIVE_RESULT_LIMIT = 100

    with pytest.raises(IncompleteJiraDataError, match="exceeded 100"):
        service._search_issues("assignee = currentUser()")


def _poll_service(client, state_path):
    service = nots.NotificationService(jira=_service(client), state_file=state_path)
    service._bot = AsyncMock()
    service._chat_id = 1
    channel = nots.Channel(user=nots.PERSONAL, interval_minutes=30, last_check=SINCE)
    service._channels[nots.PERSONAL] = channel
    return service, channel


@pytest.mark.parametrize("cloud", [False, True])
@pytest.mark.parametrize("mute_creator", [False, True])
async def test_created_notification_is_attributed_to_creator(
    state_path, monkeypatch, cloud, mute_creator
):
    monkeypatch.setattr(nots, "utc_now_naive", lambda: SINCE + timedelta(days=2))
    issue = _event_issue(comments=[], comment_total=0, histories=[], history_total=0)
    issue["fields"].update(
        created=AFTER,
        reporter={"name": "reporter", "displayName": "Reporter", "accountId": "acct-reporter"},
    )
    client = MagicMock()
    client._is_cloud = cloud
    client.current_user.return_value = "me"
    client.search_issues.return_value = _dc_page([issue])
    client.enhanced_search_issues.return_value = _cloud_page([issue])
    service, _ = _poll_service(client, state_path)
    user = "creator" if mute_creator else "reporter"
    service._silent_users.add(f"acct-{user}" if cloud else user)

    await service.check_now()

    service._bot.send_message.assert_awaited_once()
    sent = service._bot.send_message.await_args.kwargs
    assert "От: Creator" in sent["text"]
    assert sent["disable_notification"] is mute_creator

@pytest.mark.asyncio
async def test_cloud_comment_mute_uses_account_id(state_path, monkeypatch):
    monkeypatch.setattr(nots, "utc_now_naive", lambda: SINCE + timedelta(days=2))
    issue = _event_issue(
        comments=[_comment("c1")],
        comment_total=1,
        histories=[],
        history_total=0,
    )
    issue["fields"]["comment"]["comments"][0]["author"]["name"] = "legacy-name"
    client = MagicMock()
    client._is_cloud = True
    client.current_user.return_value = "acct-me"
    client.search_issues.return_value = _dc_page([issue])
    client.enhanced_search_issues.return_value = _cloud_page([issue])
    service, _ = _poll_service(client, state_path)
    service._silent_users.add("author")
    await service.check_now()

    assert service._bot.send_message.await_args.kwargs["disable_notification"] is True


def test_missing_event_author_fails_closed():
    issue = _event_issue(
        comments=[_comment("c1")],
        comment_total=1,
        histories=[],
        history_total=0,
    )
    del issue["fields"]["comment"]["comments"][0]["author"]
    client = MagicMock()
    client._is_cloud = True
    client.current_user.return_value = "acct-me"
    client.enhanced_search_issues.return_value = _cloud_page([issue])
    with pytest.raises(IncompleteJiraDataError, match="author"):
        _service(client)._get_events_since_sync(SINCE, until=SINCE + timedelta(days=2))

@pytest.mark.parametrize("failure", ["network", "overlap", "changed-total", "cloud-missing-token"])
async def test_incomplete_search_does_not_deliver_or_advance_cursor(state_path, monkeypatch, failure):
    monkeypatch.setattr(nots, "utc_now_naive", lambda: SINCE + timedelta(days=2))
    issue = _event_issue(comments=[_comment("c1")], comment_total=1, histories=[], history_total=0)
    second = _task_issue(2)
    client = MagicMock()
    client.current_user.return_value = "me"
    client._is_cloud = failure == "cloud-missing-token"
    if client._is_cloud:
        client.enhanced_search_issues.side_effect = [
            _cloud_page([issue], next_token="next"),
            {"issues": [second], "isLast": False},
        ]
    else:
        client.search_issues.side_effect = [
            _dc_page([issue], total=3),
            {
                "network": RuntimeError("second page failed"),
                "overlap": _dc_page([issue, second], start_at=1, total=3),
                "changed-total": _dc_page([second], start_at=1, total=2),
            }[failure],
        ]
    service, channel = _poll_service(client, state_path)
    await service._save_state()
    original = state_path.read_bytes()

    await service.check_now()

    search = client.enhanced_search_issues if client._is_cloud else client.search_issues
    assert search.call_count == 2
    assert channel.last_check == SINCE
    assert state_path.read_bytes() == original
    service._bot.send_message.assert_not_awaited()


@pytest.mark.parametrize(
    "last_page",
    [
        {"isLast": False},
        {"isLast": True, "nextPageToken": "unexpected"},
        {"nextPageToken": "unknown"},
    ],
)
def test_cloud_task_list_rejects_unproven_end(last_page):
    client = MagicMock()
    client._is_cloud = True
    client.enhanced_search_issues.return_value = {"issues": [_task_issue(1)], **last_page}

    with pytest.raises(IncompleteJiraDataError):
        _service(client)._search_issues("assignee = currentUser()")


def test_cloud_truncated_comments_and_changelog_continue_from_page_zero():
    issue = _event_issue(
        comments=[_comment("embedded")],
        comment_total=2,
        histories=[_history("embedded")],
        history_total=2,
    )
    issue["fields"]["comment"]["startAt"] = 1
    issue["changelog"]["startAt"] = 1
    client = MagicMock()
    client._is_cloud = True
    client.current_user.return_value = "me"
    client.enhanced_search_issues.return_value = _cloud_page([issue])

    comment_rows = [_comment("c1"), _comment("c2")]
    history_rows = [_history("h1"), _history("h2")]

    def history_page(path, params):
        start_at = params["startAt"]
        key = "comments" if path.endswith("comment") else "values"
        rows = comment_rows if key == "comments" else history_rows
        return {
            "startAt": start_at,
            "maxResults": 1,
            "total": 2,
            key: rows[start_at:start_at + 1],
        }

    client._get_json.side_effect = history_page
    service = _service(client)
    service.PAGE_SIZE = 1

    events = service._get_events_since_sync(SINCE)

    assert {(event.issue_id, event.id) for event in events} == {
        ("1", "comment_c1"), ("1", "comment_c2"), ("1", "status_h1_status"), ("1", "status_h2_status"),
    }
    assert [(call.args[0], call.kwargs["params"]["startAt"]) for call in client._get_json.call_args_list] == [
        ("issue/ABC-1/comment", 0),
        ("issue/ABC-1/comment", 1),
        ("issue/ABC-1/changelog", 0),
        ("issue/ABC-1/changelog", 1),
    ]


def test_data_center_refetches_missing_comments_page_by_page():
    issue = _event_issue(comments=[_comment("c1")], comment_total=2, histories=[], history_total=0)
    client = MagicMock()
    client._is_cloud = False
    del issue["fields"]["comment"]
    client.current_user.return_value = "me"
    client.search_issues.return_value = _dc_page([issue])
    rows = [_comment("c1"), _comment("c2")]

    def comments_page(path, params):
        start_at = params["startAt"]
        return {
            "startAt": start_at,
            "maxResults": 1,
            "total": 2,
            "comments": rows[start_at:start_at + 1],
        }

    client._get_json.side_effect = comments_page
    service = _service(client)
    service.PAGE_SIZE = 1

    events = service._get_events_since_sync(SINCE)

    assert {event.id for event in events} == {"comment_c1", "comment_c2"}
    assert [call.kwargs["params"]["startAt"] for call in client._get_json.call_args_list] == [0, 1]


def test_empty_history_page_before_total_fails_closed():
    client = MagicMock()
    client._is_cloud = True
    client._options = {}
    client._session = None
    client._get_json.return_value = {
        "startAt": 0,
        "maxResults": 100,
        "total": 1,
        "comments": [],
    }

    with pytest.raises(IncompleteJiraDataError, match="empty page before total"):
        list(_service(client)._iter_offset_history("ABC-1", "comment", "comments", limit=1))


def test_complete_embedded_history_still_obeys_per_issue_limit():
    issue = _event_issue(comments=[], comment_total=0, histories=[_history("h1"), _history("h2")], history_total=2)
    client = MagicMock()
    client.current_user.return_value = "me"
    client.search_issues.return_value = _dc_page([issue])
    client._is_cloud = False
    service = _service(client)
    service.HISTORY_LIMIT_PER_ISSUE = 1

    with pytest.raises(IncompleteJiraDataError, match="Changelog for ABC-1 exceeded 1"):
        service._get_events_since_sync(SINCE)


def test_data_center_truncated_changelog_fails_closed():
    issue = _event_issue(comments=[], comment_total=0, histories=[_history("h1")], history_total=2)
    client = MagicMock()
    client._is_cloud = False
    client.current_user.return_value = "me"
    client.search_issues.return_value = _dc_page([issue])

    with pytest.raises(IncompleteJiraDataError, match="no supported continuation"):
        _service(client)._get_events_since_sync(SINCE)


@pytest.mark.parametrize("failure", ["duplicate", "missing-id", "malformed-date", "missing-changelog"])
async def test_incomplete_history_does_not_deliver_or_advance_cursor(
    state_path, monkeypatch, failure
):
    monkeypatch.setattr(nots, "utc_now_naive", lambda: SINCE + timedelta(days=2))
    issue = _event_issue(comments=[_comment("c1")], comment_total=1, histories=[], history_total=0)
    client = MagicMock()
    client._is_cloud = False
    client.current_user.return_value = "me"
    client.search_issues.return_value = _dc_page([issue])
    if failure == "malformed-date":
        issue["fields"]["comment"]["comments"][0]["created"] = "2026-01-02T10:00:00"
    elif failure == "missing-changelog":
        del issue["changelog"]
    else:
        issue["fields"]["comment"]["total"] = 2
        last = _comment("c1")
        if failure == "missing-id":
            del last["id"]
        client._get_json.side_effect = [
            {"startAt": 0, "total": 2, "comments": [_comment("c1")]},
            {"startAt": 1, "total": 2, "comments": [last]},
        ]
    service, channel = _poll_service(client, state_path)
    await service._save_state()
    original = state_path.read_bytes()

    await service.check_now()

    assert channel.last_check == SINCE
    assert state_path.read_bytes() == original
    service._bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("cloud", [False, True])
def test_poll_releases_expanded_issue_before_fetching_next_search_page(cloud):
    class ExpandedIssue(dict):
        pass

    client = MagicMock()
    client._is_cloud = cloud
    client.current_user.return_value = "me"
    first_issue_ref = None

    def search(_jql, *, startAt=0, nextPageToken=None, **_):
        nonlocal first_issue_ref
        if startAt or nextPageToken is not None:
            assert first_issue_ref is not None and first_issue_ref() is None
            issue = _event_issue(
                comments=[_comment("c2")], comment_total=1, histories=[], history_total=0
            )
            issue.update(id="2", key="ABC-2")
            return _cloud_page([issue]) if cloud else _dc_page([issue], start_at=startAt, total=2)
        issue = ExpandedIssue(_event_issue(
            comments=[_comment("c1")], comment_total=1, histories=[], history_total=0
        ))
        first_issue_ref = ref(issue)
        return _cloud_page([issue], next_token="next") if cloud else _dc_page([issue], total=2)

    client.enhanced_search_issues.side_effect = search
    client.search_issues.side_effect = search
    result = _service(client)._get_events_since_sync(SINCE, until=SINCE + timedelta(days=2))

    assert [event.id for event in result] == ["comment_c1", "comment_c2"]


@pytest.mark.parametrize("embedded", [True, False])
async def test_poll_history_budget_stops_search_and_history_pagination(
    state_path, monkeypatch, embedded
):
    monkeypatch.setattr(JiraService, "HISTORY_LIMIT_PER_POLL", 2)
    monkeypatch.setattr(nots, "utc_now_naive", lambda: SINCE + timedelta(days=2))
    client = MagicMock()
    client._is_cloud = True
    client.current_user.return_value = "me"
    first = _event_issue(
        comments=[_comment("c1")], comment_total=1,
        histories=[_history("h1"), _history("h2")] if embedded else [],
        history_total=2 if embedded else None,
    )
    client.enhanced_search_issues.return_value = _cloud_page([first], next_token="unused")
    client._get_json.return_value = {
        "startAt": 0, "total": 2, "isLast": False, "values": [_history("h1")],
    }
    service, channel = _poll_service(client, state_path)
    await service._save_state()
    original = state_path.read_bytes()

    await service.check_now()

    assert client.enhanced_search_issues.call_count == 1
    if embedded:
        client._get_json.assert_not_called()
    else:
        client._get_json.assert_called_once_with(
            "issue/ABC-1/changelog", params={"startAt": 0, "maxResults": 1}
        )
    assert channel.last_check == SINCE
    assert state_path.read_bytes() == original
    service._bot.send_message.assert_not_awaited()


@pytest.mark.parametrize(
    ("cloud", "pending_request"),
    [(False, "search"), (True, "search"), (False, "comment"), (True, "changelog"), (True, "error")],
)
async def test_cancelled_poll_waits_for_request_and_skips_continuations(cloud, pending_request):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()
    client = MagicMock()
    client._is_cloud = cloud
    client.current_user.return_value = "me"
    issue = _event_issue(
        comments=[], comment_total=2 if pending_request == "comment" else 0,
        histories=[], history_total=2 if pending_request == "changelog" else 0,
    )

    def block():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5), "test did not release the Jira request"
    is_search = pending_request in {"search", "error"}

    def search(*_, **__):
        if is_search:
            block()
            if pending_request == "error":
                raise RuntimeError("Jira request failed after poll cancellation")
        return _cloud_page([issue], next_token="next") if cloud else _dc_page([issue], total=2)

    def history(path, params):
        block()
        assert path == f"issue/ABC-1/{pending_request}" and params["startAt"] == 0
        rows = {"comments": [_comment("c1")]} if pending_request == "comment" else {
            "values": [_history("h1")]
        }
        return {"startAt": 0, "total": 2, **rows}

    search_method = client.enhanced_search_issues if cloud else client.search_issues
    search_method.side_effect = search
    client._get_json.side_effect = history
    poll = asyncio.create_task(
        _service(client).get_events_since(SINCE, until=SINCE + timedelta(days=2))
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        for _ in range(2):
            poll.cancel()
            await asyncio.sleep(0)
            assert not poll.done()
    finally:
        release.set()
        result, = await asyncio.wait_for(asyncio.gather(poll, return_exceptions=True), timeout=2)

    assert isinstance(result, asyncio.CancelledError)
    assert search_method.call_count == 1
    assert client._get_json.call_count == (0 if is_search else 1)
