"""Контрактные тесты ограниченного подсчёта и пробы Jira Cloud/Data Center."""

from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from jira import JIRA
from requests import Response

from bot.services.jira import IncompleteJiraDataError, JiraService, JiraStats


def _service(client) -> JiraService:
    service = JiraService()
    service._client = client
    return service


def _raw_issue(index: int) -> dict[str, str]:
    return {"id": str(index), "key": f"ABC-{index:05d}"}


@pytest.mark.parametrize(
    ("total", "issues"),
    [
        (0, []),
        (1, [_raw_issue(1)]),
        (1001, [_raw_issue(1)]),
    ],
)
def test_data_center_count_uses_single_minimal_request(total, issues):
    client = MagicMock()
    client._is_cloud = False
    client._get_json.return_value = {"issues": issues, "total": total}

    assert _service(client)._count_issues("project = ABC") == total

    client._get_json.assert_called_once_with(
        "search",
        params={
            "jql": "project = ABC", "startAt": 0, "maxResults": 1,
            "fields": "key", "validateQuery": True,
        },
    )


@pytest.mark.parametrize("probe", [False, True])
def test_data_center_sample_sends_minimal_fields_in_one_prepared_request(monkeypatch, probe):
    requests = []

    def send(request, **_):
        requests.append(request)
        response = Response()
        response.status_code = 200
        response._content = b'{"issues":[],"startAt":0,"total":0}'
        return response

    client = JIRA(
        server="https://jira.example.test", options={"check_update": False}, get_server_info=False
    )
    try:
        monkeypatch.setattr(client._session, "send", send)
        service = _service(client)
        if probe:
            assert service._has_visible_assigned_tasks_sync("jdoe") is False
            jql = 'assignee = "jdoe"'
        else:
            assert service._count_issues("project = ABC") == 0
            jql = "project = ABC"
    finally:
        client.close()

    request, = requests
    assert request.method == "GET"
    url = urlsplit(request.url)
    assert url.path == "/rest/api/2/search"
    assert parse_qs(url.query) == {
        "jql": [jql], "startAt": ["0"], "maxResults": ["1"],
        "fields": ["key"], "validateQuery": ["True"],
    }


@pytest.mark.parametrize("total", [0, 1, 1001])
def test_cloud_count_reads_every_minimal_token_page_without_total(total):
    all_issues = [{"id": str(index)} for index in range(total)]
    client = MagicMock()
    client._is_cloud = True

    def search(_jql, *, nextPageToken, maxResults, **_):
        start = int(nextPageToken) if nextPageToken is not None else 0
        issues = all_issues[start:start + maxResults]
        next_start = start + len(issues)
        response = {"issues": issues, "isLast": next_start >= total}
        if next_start < total:
            response["nextPageToken"] = str(next_start)
        return response

    client.enhanced_search_issues.side_effect = search

    assert _service(client)._count_issues("project = ABC") == total
    assert client.enhanced_search_issues.call_count == max(1, (total + 99) // 100)
    for call in client.enhanced_search_issues.call_args_list:
        assert call.args[0].endswith("ORDER BY key ASC")
        assert call.kwargs["maxResults"] == 100
        assert call.kwargs["fields"] == []
        assert call.kwargs["json_result"] is True


def test_cloud_count_rejects_full_page_without_terminal_metadata():
    client = MagicMock()
    client._is_cloud = True
    client.enhanced_search_issues.return_value = {
        "issues": [_raw_issue(index) for index in range(100)],
    }

    with pytest.raises(IncompleteJiraDataError, match="last-page marker"):
        _service(client)._count_issues("project = ABC")


def test_cloud_count_rejects_duplicate_issue_instead_of_returning_wrong_total():
    client = MagicMock()
    client._is_cloud = True
    client.enhanced_search_issues.side_effect = [
        {"issues": [{"id": "1"}], "nextPageToken": "page-2", "isLast": False},
        {"issues": [{"id": "1"}], "isLast": True},
    ]

    with pytest.raises(IncompleteJiraDataError, match="duplicate issue"):
        _service(client)._count_issues("project = ABC")


def test_cloud_count_fails_when_page_limit_would_truncate_result():
    client = MagicMock()
    client._is_cloud = True
    client.enhanced_search_issues.side_effect = [
        {"issues": [_raw_issue(1)], "nextPageToken": "page-2", "isLast": False},
        {"issues": [_raw_issue(2)], "nextPageToken": "page-3", "isLast": False},
    ]
    service = _service(client)
    service.COUNT_PAGE_LIMIT = 2

    with pytest.raises(IncompleteJiraDataError, match="page request limit"):
        service._count_issues("project = ABC")


def test_data_center_count_rejects_missing_or_invalid_total():
    client = MagicMock()
    client._is_cloud = False
    service = _service(client)

    for total in (None, True, -1):
        client._get_json.return_value = {"issues": [], "total": total}
        with pytest.raises(IncompleteJiraDataError, match="invalid total"):
            service._count_issues("project = ABC")


def test_cloud_visibility_probe_uses_one_minimal_request():
    client = MagicMock()
    client._is_cloud = True
    client.enhanced_search_issues.return_value = {
        "issues": [_raw_issue(1)], "isLast": False, "nextPageToken": "unused",
    }

    assert _service(client)._has_visible_assigned_tasks_sync("jdoe") is True

    client.enhanced_search_issues.assert_called_once_with(
        'assignee = "jdoe"',
        maxResults=1,
        fields=[],
        json_result=True,
    )


@pytest.mark.parametrize(
    ("is_cloud", "metadata", "proved_empty"),
    [
        (False, {"startAt": 0, "total": 0}, True),
        (False, {"startAt": False, "total": 0}, False),
        (False, {"startAt": 0, "total": False}, False),
        (False, {"startAt": 0, "total": 1}, False),
        (False, {"startAt": 1, "total": 0}, False),
        (False, {"startAt": 0, "total": 0, "isLast": False}, False),
        (False, {"startAt": 0}, False),
        (True, {"isLast": True}, True),
        (True, {"isLast": True, "nextPageToken": "contradiction"}, False),
        (True, {"isLast": False, "nextPageToken": "continuation"}, False),
        (True, {"isLast": False}, False),
        (True, {}, False),
    ],
)
def test_visibility_probe_requires_proof_for_an_empty_result(is_cloud, metadata, proved_empty):
    client = MagicMock()
    client._is_cloud = is_cloud
    method = client.enhanced_search_issues if is_cloud else client._get_json
    method.return_value = {"issues": [], **metadata}
    service = _service(client)

    if proved_empty:
        assert service._has_visible_assigned_tasks_sync("jdoe") is False
    else:
        with pytest.raises(IncompleteJiraDataError, match="did not confirm an empty result"):
            service._has_visible_assigned_tasks_sync("jdoe")
    assert method.call_count == 1


@pytest.mark.parametrize(("is_cloud", "method_name"), [(False, "_get_json"), (True, "enhanced_search_issues")])
def test_count_and_probe_propagate_rate_limit_without_partial_result(is_cloud, method_name):
    client = MagicMock()
    client._is_cloud = is_cloud
    method = getattr(client, method_name)
    method.side_effect = RuntimeError("429 rate limit")
    service = _service(client)

    with pytest.raises(RuntimeError, match="429"):
        service._count_issues("project = ABC")
    assert method.call_count == 1

    method.reset_mock(side_effect=True)
    method.side_effect = RuntimeError("429 rate limit")
    with pytest.raises(RuntimeError, match="429"):
        service._has_visible_assigned_tasks_sync("jdoe")
    assert method.call_count == 1


@pytest.mark.asyncio
async def test_get_stats_preserves_each_exact_counter(monkeypatch):
    service = JiraService()
    counts = iter((1, 1001, 0, 42))
    monkeypatch.setattr(service, "_count_issues", lambda jql: next(counts))

    assert await service.get_stats() == JiraStats(1, 1001, 0, 42)
