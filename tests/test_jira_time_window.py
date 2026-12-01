"""Регрессии временного окна событий Jira (#5)."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

import bot.services.jira as jira_module
from bot.services.jira import IncompleteJiraDataError, JiraService


def _issue(comments, *, key="ABC-1", issue_id="1"):
    return {
        "id": issue_id,
        "key": key,
        "fields": {
            "summary": "Summary",
            "status": {"name": "In Progress"},
            "created": "2026-01-01T11:00:00.000+0000",
            "creator": {"name": "creator", "displayName": "Creator", "accountId": "acct-creator"},
            "assignee": {"displayName": "Assignee"},
            "comment": {"comments": comments, "total": len(comments), "startAt": 0},
        },
        "changelog": {"histories": [], "total": 0, "startAt": 0},
    }


def _service(*, cloud):
    client = MagicMock()
    client._is_cloud = cloud
    client.current_user.return_value = "me"
    client._options = {}
    client._session = None
    service = JiraService()
    service._client = client
    return service, client


def _comment(comment_id: str, created: str):
    return {
        "id": comment_id,
        "created": created,
        "body": comment_id,
        "author": {"name": "author", "displayName": "Author", "accountId": "author"},
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-01-01T12:00:00.800+0000", datetime(2026, 1, 1, 12, 0, 0, 800000)),
        ("2026-01-01T15:00:00.800+0300", datetime(2026, 1, 1, 12, 0, 0, 800000)),
        ("2026-01-01T07:00:00.800-0500", datetime(2026, 1, 1, 12, 0, 0, 800000)),
        ("2026-03-08T01:59:59.800-0500", datetime(2026, 3, 8, 6, 59, 59, 800000)),
        ("2026-03-08T03:00:00.800-0400", datetime(2026, 3, 8, 7, 0, 0, 800000)),
    ],
)
def test_parse_jira_datetime_preserves_instant_and_fraction(value, expected):
    assert JiraService._parse_jira_datetime(value) == expected


def test_parse_jira_datetime_rejects_timestamp_without_timezone():
    with pytest.raises(IncompleteJiraDataError, match="invalid timestamp"):
        JiraService._parse_jira_datetime("2026-01-01T12:00:00.800")


def test_relative_jql_window_rounds_up_and_adds_clock_skew_overlap():
    since = datetime(2026, 1, 1, 12, 0, 0, 500000)
    query_now = datetime(2026, 1, 1, 12, 1, 1)

    assert JiraService._relative_jql_lookback(since, query_now) == "-4m"


def test_event_window_uses_relative_jql_and_exact_utc_boundaries(monkeypatch):
    since = datetime(2026, 1, 1, 12, 0, 0, 500000)
    until = datetime(2026, 1, 1, 12, 1, 0, 500000)
    comments = [
        _comment("at-cursor", "2026-01-01T12:00:00.500+0000"),
        _comment("after-cursor", "2026-01-01T15:00:00.800+0300"),
        _comment("at-end", "2026-01-01T07:01:00.500-0500"),
        _comment("after-end", "2026-01-01T12:01:00.501+0000"),
    ]
    service, client = _service(cloud=True)
    client.enhanced_search_issues.return_value = {"issues": [_issue(comments)], "isLast": True}
    monkeypatch.setattr(
        jira_module,
        "utc_now_naive",
        lambda: datetime(2026, 1, 1, 12, 1, 1),
    )

    events = service._get_events_since_sync(since, until=until)

    assert [event.id for event in events] == ["comment_after-cursor", "comment_at-end"]
    jql = client.enhanced_search_issues.call_args.args[0]
    assert 'updated >= "-4m"' in jql
    assert "2026-01-01" not in jql


def test_data_center_search_keeps_the_same_absolute_cutoff_on_later_pages(monkeypatch):
    since = datetime(2026, 1, 1, 12, 0, 0, 500001)
    until = datetime(2026, 1, 1, 12, 1)
    service, client = _service(cloud=False)
    first = _issue([_comment("newer", "2026-01-01T12:00:59+0000")])
    oldest = _issue(
        [_comment("just-inside", "2026-01-01T12:00:00.500002+0000")],
        key="ABC-2", issue_id="2",
    )
    jira_now = until
    monkeypatch.setattr(jira_module, "utc_now_naive", lambda: jira_now)
    expected_cutoff = 1767268800500

    def search(jql, *, startAt, **_):
        nonlocal jira_now
        # A relative cutoff is evaluated by Jira at request time, not at poll start.
        operand = jql.split("updated >= ", 1)[1].split()[0]
        if operand.startswith('"'):
            cutoff = jira_now - timedelta(minutes=int(operand.strip('"')[1:-1]))
        else:
            cutoff = datetime(1970, 1, 1) + timedelta(milliseconds=int(operand))
        matches = [first, oldest] if cutoff <= since else [first]
        jira_now += timedelta(minutes=4)
        return {"issues": matches[startAt:startAt + 1], "total": len(matches), "startAt": startAt}

    client.search_issues.side_effect = search
    events = service._get_events_since_sync(since, until=until)

    assert [event.id for event in events] == ["comment_just-inside", "comment_newer"]
    queries = [call.args[0] for call in client.search_issues.call_args_list]
    assert len(queries) == 2 and queries[0] == queries[1]
    assert f"updated >= {expected_cutoff} " in queries[0]
