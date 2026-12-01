import asyncio
import logging
import math
import threading
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from jira import JIRA
from jira.exceptions import JIRAError
from jira.resources import Issue, dict2resource

from bot import status
from bot.config import settings

logger = logging.getLogger(__name__)

# Запас покрывает округление JQL до минут и ограниченное расхождение часов Jira и бота.
JQL_CLOCK_SKEW_OVERLAP_MINUTES = 2


class IncompleteJiraDataError(RuntimeError):
    """Jira не позволила получить полный результат в безопасных пределах."""


def log_jira_failure(
    log: logging.Logger, error: Exception, message: str, *args: object
) -> None:
    """Jira exceptions may embed HTTP URLs, headers and bodies."""
    status_code = error.status_code if isinstance(error, JIRAError) else None
    log.error(
        message + " error_type=%s http_status=%s",
        *args,
        type(error).__name__,
        status_code if type(status_code) is int else None,
    )


def utc_now_naive() -> datetime:
    """Текущее время в UTC без tzinfo — формат для сравнений с разобранными датами Jira."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _jql_in(field: str, statuses: tuple[str, ...], negate: bool = False) -> str:
    """Собирает JQL-условие вида `field in ("a", "b")` из кортежа статусов (status.*)."""
    values = ", ".join(f'"{s}"' for s in statuses)
    op = "not in" if negate else "in"
    return f"{field} {op} ({values})"


def _jql_identity_literal(identity: str) -> str:
    """Безопасно представляет Jira username/accountId как строковый JQL-литерал."""
    if any(unicodedata.category(character) == "Cc" for character in identity):
        raise ValueError("JQL identity must not contain control characters")
    escaped = identity.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _page_rows(response: object, key: str, context: str) -> list:
    if not isinstance(response, dict) or not isinstance(response.get(key), list):
        raise IncompleteJiraDataError(f"Malformed {context} page")
    return response[key]


def _abort_if_stopped(stop: threading.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise asyncio.CancelledError


def _offset_pages(
    fetch: Callable[[int], dict],
    *,
    key: str,
    context: str,
    page_limit: int,
    result_limit: int,
    stop: threading.Event | None = None,
) -> Iterator[list]:
    """Require one consistent total and a contiguous sequence of offsets."""
    start_at = 0
    expected_total = None
    for _ in range(page_limit):
        _abort_if_stopped(stop)
        response = fetch(start_at)
        rows = _page_rows(response, key, context)
        offset = response.get("startAt")
        if type(offset) is not int or offset != start_at:
            raise IncompleteJiraDataError(f"{context} returned an invalid offset")
        total = response.get("total")
        if type(total) is not int or total < 0:
            raise IncompleteJiraDataError(f"{context} returned an invalid total")
        if expected_total is not None and total != expected_total:
            raise IncompleteJiraDataError(f"{context} total changed between pages")
        if total > result_limit:
            raise IncompleteJiraDataError(f"{context} exceeded {result_limit} records")
        expected_total = total

        end = start_at + len(rows)
        if end > total:
            raise IncompleteJiraDataError(f"{context} returned more records than total")
        complete = end == total
        is_last = response.get("isLast", complete)
        if type(is_last) is not bool or is_last != complete:
            raise IncompleteJiraDataError(f"{context} returned a contradictory last-page marker")
        if not rows and not complete:
            raise IncompleteJiraDataError(f"{context} returned an empty page before total")
        yield rows
        del rows, response
        if complete:
            return
        start_at = end
    raise IncompleteJiraDataError(f"{context} exceeded the page request limit")


def _remember_history_id(value: object, seen: set[str], context: str) -> None:
    if type(value) is int and value > 0:
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise IncompleteJiraDataError(f"{context} returned a record without a valid ID")
    if value in seen:
        raise IncompleteJiraDataError(f"{context} returned a duplicate record")
    seen.add(value)


@dataclass
class JiraTask:
    """Представление задачи Jira."""

    key: str
    summary: str
    url: str
    status: str
    assignee: str | None = None


@dataclass
class JiraEvent:
    """Событие изменения в Jira."""

    issue_id: str
    issue_key: str
    issue_summary: str
    issue_url: str
    event_type: str  # "created", "comment", "status_change", "assigned"
    author: str
    author_id: str
    details: str
    id: str  # Unique ID for deduplication
    timestamp: datetime = field(default_factory=utc_now_naive)
    # Только для event_type="status_change": имя нового статуса (item.toString)
    to_status: str | None = None


@dataclass
class JiraStats:
    """Статистика по задачам."""

    in_progress: int
    in_backlog: int
    resolved_this_week: int
    total_assigned: int


class JiraService:
    """Сервис для работы с Jira API."""

    # Размер страницы ограничивает один запрос, лимиты — память и число продолжений.
    PAGE_SIZE = 100
    INTERACTIVE_RESULT_LIMIT = 500
    EVENT_ISSUE_LIMIT = 2_000
    HISTORY_LIMIT_PER_ISSUE = 5_000
    HISTORY_LIMIT_PER_POLL = 20_000
    COUNT_ISSUE_LIMIT = 10_000
    COUNT_PAGE_LIMIT = 100
    SEARCH_PAGE_LIMIT = 100
    HISTORY_PAGE_LIMIT = 100

    def __init__(self) -> None:
        self._client: JIRA | None = None
        # Lock защищает ленивую инициализацию от гонки между потоками gather()
        self._client_lock = threading.Lock()
        # Проверяем наличие конфигурации при инициализации, но не подключаемся
        if not (settings.jira_pat or (settings.jira_email and settings.jira_api_token)):
            raise ValueError("Jira configuration missing: enable JIRA_PAT or JIRA_EMAIL/JIRA_API_TOKEN")

    @property
    def client(self) -> JIRA:
        """Ленивая инициализация клиента Jira (потокобезопасная)."""
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is None:
                auth = (
                    {"token_auth": settings.jira_pat}
                    if settings.jira_pat
                    else {"basic_auth": (settings.jira_email, settings.jira_api_token)}
                )
                self._client = JIRA(server=settings.jira_url, timeout=30, **auth)
            return self._client

    async def get_my_tasks_in_progress(self) -> list[JiraTask]:
        """Получает задачи текущего пользователя в статусе 'In Progress'."""
        return await asyncio.to_thread(self._get_my_tasks_in_progress_sync)

    def _get_my_tasks_in_progress_sync(self) -> list[JiraTask]:
        jql = f'assignee = currentUser() AND status = "{status.IN_PROGRESS}"'
        return self._search_issues(jql)

    async def get_my_tasks_in_sprint(self) -> list[JiraTask]:
        """Получает задачи текущего пользователя в активных спринтах."""
        return await asyncio.to_thread(self._get_my_tasks_in_sprint_sync)

    def _get_my_tasks_in_sprint_sync(self) -> list[JiraTask]:
        jql = 'assignee = currentUser() AND sprint in openSprints() ORDER BY status ASC'
        return self._search_issues(jql)

    async def get_tasks_created_by_me(self) -> list[JiraTask]:
        """Получает незавершённые задачи, созданные мной, где исполнитель не я."""
        return await asyncio.to_thread(self._get_tasks_created_by_me_sync)

    def _get_tasks_created_by_me_sync(self) -> list[JiraTask]:
        jql = (
            'creator = currentUser() AND assignee != currentUser() '
            'AND resolution = Unresolved ORDER BY updated DESC'
        )
        return self._search_issues(jql, include_assignee=True)

    async def get_recent_tasks(self, hours: int = 24) -> list[JiraTask]:
        """Получает задачи, обновлённые за последние N часов."""
        return await asyncio.to_thread(self._get_recent_tasks_sync, hours)

    def _get_recent_tasks_sync(self, hours: int) -> list[JiraTask]:
        jql = (
            f'assignee = currentUser() AND updated >= -{hours}h '
            'ORDER BY updated DESC'
        )
        return self._search_issues(jql)

    async def get_todo_tasks(self) -> list[JiraTask]:
        """Получает задачи в статусах To Do / Backlog."""
        return await asyncio.to_thread(self._get_todo_tasks_sync)

    def _get_todo_tasks_sync(self) -> list[JiraTask]:
        jql = (
            f'assignee = currentUser() AND {_jql_in("status", status.BACKLOG_GROUP)} '
            'AND resolution = Unresolved ORDER BY priority DESC, created ASC'
        )
        return self._search_issues(jql)

    async def get_waiting_tasks(self) -> list[JiraTask]:
        """Получает задачи в статусах Discussion / Hold."""
        return await asyncio.to_thread(self._get_waiting_tasks_sync)

    def _get_waiting_tasks_sync(self) -> list[JiraTask]:
        jql = (
            f'assignee = currentUser() AND {_jql_in("status", status.WAITING_GROUP)} '
            'AND resolution = Unresolved ORDER BY updated DESC'
        )
        return self._search_issues(jql)

    async def get_watching_tasks(self) -> list[JiraTask]:
        """Получает незакрытые задачи, которые я отслеживаю (watcher), где исполнитель не я."""
        return await asyncio.to_thread(self._get_watching_tasks_sync)

    def _get_watching_tasks_sync(self) -> list[JiraTask]:
        jql = (
            'watcher = currentUser() AND (assignee != currentUser() OR assignee IS EMPTY) '
            'AND resolution = Unresolved '
            f'AND {_jql_in("status", status.CLOSED_GROUP, negate=True)} '
            'ORDER BY updated DESC'
        )
        return self._search_issues(jql, include_assignee=True)

    async def get_stats(self) -> JiraStats:
        """Получает точную статистику в одном рабочем потоке."""
        return await asyncio.to_thread(self._get_stats_sync)

    def _get_stats_sync(self) -> JiraStats:
        """Последовательно считает показатели, не перегружая общую Jira-сессию."""
        jqls = (
            f'assignee = currentUser() AND status = "{status.IN_PROGRESS}"',
            f'assignee = currentUser() AND {_jql_in("status", status.BACKLOG_GROUP)} '
            'AND resolution = Unresolved',
            'assignee = currentUser() AND resolved >= startOfWeek()',
            'assignee = currentUser() AND resolution = Unresolved',
        )
        counts = tuple(self._count_issues(jql) for jql in jqls)
        return JiraStats(*counts)

    def _count_issues(self, jql: str) -> int:
        """Возвращает точное ограниченное количество задач для Cloud или Data Center."""
        if getattr(self.client, "_is_cloud", False) is True:
            return self._count_cloud_issues(jql)

        response = self._data_center_search_sample(jql)
        if not isinstance(response, dict) or not isinstance(response.get("issues"), list):
            raise IncompleteJiraDataError("Jira count returned a malformed response")
        total = response.get("total")
        if type(total) is not int or total < 0 or total < len(response["issues"]):
            raise IncompleteJiraDataError("Jira count returned an invalid total")
        return total

    def _data_center_search_sample(self, jql: str) -> dict:
        # An empty fields list is omitted from a GET, and search_issues may load /field.
        return self.client._get_json(
            "search",
            params={
                "jql": jql,
                "startAt": 0,
                "maxResults": 1,
                "fields": "key",
                "validateQuery": True,
            },
        )

    def _cloud_issue_pages(
        self,
        jql: str,
        *,
        fields: list[str],
        page_limit: int,
        expand: str | None = None,
        stop: threading.Event | None = None,
    ) -> Iterator[list]:
        """Read raw Cloud pages: the SDK's ResultList drops isLast."""
        token: str | None = None
        seen_tokens: set[str] = set()
        for _ in range(page_limit):
            _abort_if_stopped(stop)
            response = self.client.enhanced_search_issues(
                jql,
                nextPageToken=token,
                maxResults=self.PAGE_SIZE,
                fields=fields,
                expand=expand,
                json_result=True,
            )
            issues = _page_rows(response, "issues", "Jira Cloud search")
            is_last = response.get("isLast")
            next_token = response.get("nextPageToken")
            if type(is_last) is not bool:
                raise IncompleteJiraDataError("Jira Cloud search returned an invalid last-page marker")
            if next_token is not None and (
                not isinstance(next_token, str) or not next_token.strip()
            ):
                raise IncompleteJiraDataError("Jira Cloud search returned an invalid page token")
            if is_last and next_token is not None:
                raise IncompleteJiraDataError("Jira Cloud search returned contradictory pagination metadata")
            if not is_last and next_token is None:
                raise IncompleteJiraDataError("Jira Cloud search ended before the last page")
            if next_token is not None:
                if not issues:
                    raise IncompleteJiraDataError("Jira Cloud search returned an empty continuation page")
                if next_token == token or next_token in seen_tokens:
                    raise IncompleteJiraDataError("Jira Cloud search returned a repeated page token")
                seen_tokens.add(next_token)
            yield issues
            del issues, response
            if next_token is None:
                return
            token = next_token
        raise IncompleteJiraDataError("Jira Cloud search exceeded the page request limit")

    def _count_cloud_issues(self, jql: str) -> int:
        """Считает Cloud-результат по token-pages без тяжёлых полей и partial-ответов."""
        seen_ids: set[str] = set()
        for issues in self._cloud_issue_pages(
            self._stable_jql(jql), fields=[], page_limit=self.COUNT_PAGE_LIMIT
        ):
            for issue in issues:
                if not isinstance(issue, dict):
                    raise IncompleteJiraDataError("Jira count returned a malformed issue")
                issue_id = issue.get("id")
                if not isinstance(issue_id, str) or not issue_id.strip():
                    raise IncompleteJiraDataError("Jira count returned an issue without an ID")
                if issue_id in seen_ids:
                    raise IncompleteJiraDataError("Jira count returned a duplicate issue")
                seen_ids.add(issue_id)
                if len(seen_ids) > self.COUNT_ISSUE_LIMIT:
                    raise IncompleteJiraDataError(
                        f"Jira count exceeded {self.COUNT_ISSUE_LIMIT} issues"
                    )
        return len(seen_ids)

    async def has_visible_assigned_tasks(self, user: str) -> bool:
        """Проверяет одним запросом, видна ли хотя бы одна задача пользователя."""
        return await asyncio.to_thread(self._has_visible_assigned_tasks_sync, user)

    def _has_visible_assigned_tasks_sync(self, user: str) -> bool:
        """Выполняет ограниченную пробу Jira для /track."""
        jql = f"assignee = {_jql_identity_literal(user)}"
        is_cloud = getattr(self.client, "_is_cloud", False) is True
        if is_cloud:
            response = self.client.enhanced_search_issues(
                jql,
                maxResults=1,
                fields=[],
                json_result=True,
            )
        else:
            response = self._data_center_search_sample(jql)
        if _page_rows(response, "issues", "Jira visibility probe"):
            return True

        if is_cloud:
            proved_empty = response.get("isLast") is True and response.get("nextPageToken") is None
        else:
            start_at, total = response.get("startAt"), response.get("total")
            proved_empty = (
                type(start_at) is int and start_at == 0
                and type(total) is int and total == 0
                and response.get("isLast", True) is True
            )
        if not proved_empty:
            raise IncompleteJiraDataError("Jira visibility probe did not confirm an empty result")
        return False

    @staticmethod
    def _stable_jql(jql: str) -> str:
        """Добавляет неизменяемый tie-breaker к сортировке между страницами."""
        if "ORDER BY" in jql.upper():
            return f"{jql}, key ASC"
        return f"{jql} ORDER BY key ASC"

    def _iter_issues(
        self,
        jql: str,
        *,
        fields: list[str],
        limit: int,
        expand: str | None = None,
        stop: threading.Event | None = None,
    ) -> Iterator[Issue]:
        """Validate each search page and yield its issues before fetching the next."""
        jql = self._stable_jql(jql)
        client = self.client
        is_cloud = getattr(client, "_is_cloud", False) is True
        if is_cloud:
            pages = self._cloud_issue_pages(
                jql, fields=fields, expand=expand, page_limit=self.SEARCH_PAGE_LIMIT, stop=stop
            )
        else:
            pages = _offset_pages(
                lambda start_at: client.search_issues(
                    jql, startAt=start_at, fields=fields, maxResults=self.PAGE_SIZE,
                    expand=expand, json_result=True,
                ),
                key="issues",
                context="Jira search",
                page_limit=self.SEARCH_PAGE_LIMIT,
                result_limit=limit,
                stop=stop,
            )

        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        raw_count = 0
        for page in pages:
            raw_count += len(page)
            if raw_count > limit:
                raise IncompleteJiraDataError(f"Jira search exceeded {limit} issues")
            added = False
            for raw in page:
                if not isinstance(raw, dict):
                    raise IncompleteJiraDataError("Jira search returned a malformed issue")
                issue_id, key = raw.get("id"), raw.get("key")
                if (
                    not isinstance(issue_id, str) or not issue_id.strip()
                    or not isinstance(key, str) or not key.strip()
                    or not isinstance(raw.get("fields"), dict)
                ):
                    raise IncompleteJiraDataError("Jira search returned an issue without ID, key or fields")
                if issue_id in seen_ids or key in seen_keys:
                    if not is_cloud:
                        raise IncompleteJiraDataError("Jira search returned a duplicate issue")
                    del raw
                    continue
                seen_ids.add(issue_id)
                seen_keys.add(key)
                added = True
                yield Issue(client._options, client._session, raw)
                del raw
            if page and not added:
                raise IncompleteJiraDataError("Jira search page did not add any issues")
            del page

    def _search_issues(self, jql: str, include_assignee: bool = False) -> list[JiraTask]:
        """Выполняет полный ограниченный поиск задач и возвращает JiraTask."""
        fields = ["key", "summary", "status"]
        if include_assignee:
            fields.append("assignee")

        issues = self._iter_issues(
            jql,
            fields=fields,
            limit=self.INTERACTIVE_RESULT_LIMIT,
        )

        return [
            JiraTask(
                key=issue.key,
                summary=issue.fields.summary,
                url=f"{settings.jira_url}/browse/{issue.key}",
                status=issue.fields.status.name,
                assignee=getattr(issue.fields.assignee, "displayName", None) if include_assignee else None,
            )
            for issue in issues
        ]

    async def get_current_user(self) -> str:
        """Возвращает имя текущего пользователя Jira."""
        return await asyncio.to_thread(self._get_current_user_sync)

    def _get_current_user_sync(self) -> str:
        """Создаёт клиент при необходимости и получает пользователя в рабочем потоке."""
        return self.client.current_user()

    async def get_events_since(
        self,
        since: datetime,
        target: str | None = None,
        *,
        until: datetime | None = None,
    ) -> list[JiraEvent]:
        """Получает события целевого пользователя из UTC-интервала `(since, until]`."""
        stop = threading.Event()
        worker = asyncio.create_task(
            asyncio.to_thread(self._get_events_since_sync, since, target, until=until, stop=stop)
        )
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            stop.set()
            # Keep the poll alive until its in-flight SDK call returns, even if cancelled again.
            while not worker.done():
                try:
                    await asyncio.wait((worker,))
                except asyncio.CancelledError:
                    continue
            if not worker.cancelled():
                worker.exception()
            raise

    @staticmethod
    def _relative_jql_lookback(since: datetime, query_now: datetime) -> str:
        """Строит относительное JQL-окно, не зависящее от часового пояса Jira."""
        if since.tzinfo is not None or query_now.tzinfo is not None:
            raise ValueError("Event cursors must be naive UTC datetimes")
        age_seconds = max(0.0, (query_now - since).total_seconds())
        minutes = math.ceil(age_seconds / 60) + JQL_CLOCK_SKEW_OVERLAP_MINUTES
        return f"-{minutes}m"

    @staticmethod
    def _event_author(author: object, *, cloud: bool) -> tuple[str, str]:
        """Return a canonical author ID and display name, or fail closed."""
        if author is None:
            raise IncompleteJiraDataError("Jira event is missing its author")

        fields = ("accountId", "name", "key") if cloud else ("name", "key", "accountId")
        author_id: str | None = None
        for field_name in fields:
            value = getattr(author, field_name, None)
            if isinstance(value, str) and value.strip():
                author_id = value
                break
        if author_id is None:
            raise IncompleteJiraDataError("Jira event author is missing its identity")

        display = getattr(author, "displayName", None)
        if not isinstance(display, str) or not display.strip():
            display = author_id
        return author_id, display

    def _get_events_since_sync(
        self,
        since: datetime,
        target: str | None = None,
        *,
        until: datetime | None = None,
        stop: threading.Event | None = None,
    ) -> list[JiraEvent]:
        """Получает события целевого пользователя из UTC-интервала `(since, until]`.

        JQL выбирает более широкий набор кандидатов; точное окно применяется к событиям.

        target=None → личный канал: задачи где я assignee, reporter или watcher.
        target="X"  → канал коллеги: только задачи, назначенные на X (ADR-0001).
        """
        until = until or utc_now_naive()
        if since.tzinfo is not None or until.tzinfo is not None:
            raise ValueError("Event cursors must be naive UTC datetimes")
        if until < since:
            raise ValueError("Event window end must not precede its cursor")

        events: list[JiraEvent] = []
        if target is None:
            scope = "(assignee = currentUser() OR reporter = currentUser() OR watcher = currentUser())"
        else:
            # Канал коллеги: только задачи, назначенные на него (ADR-0001).
            scope = f"assignee = {_jql_identity_literal(target)}"

        _abort_if_stopped(stop)
        client = self.client
        is_cloud = getattr(client, "_is_cloud", False) is True
        assignee_field = "accountId" if is_cloud else "key"
        personal_assignee_id = None

        if target is None:
            _abort_if_stopped(stop)
            try:
                personal_assignee_id = client.current_user(assignee_field)
            except KeyError:
                raise IncompleteJiraDataError("Jira current user is missing its canonical ID") from None
            if not isinstance(personal_assignee_id, str) or not personal_assignee_id.strip():
                raise IncompleteJiraDataError("Jira current user is missing its canonical ID")

        if is_cloud:
            cutoff = f'"{self._relative_jql_lookback(since, utc_now_naive())}"'
        else:
            # Unquoted JQL dates are epoch milliseconds. Unlike "-Nm", this
            # lower bound stays fixed across independent DC offset requests.
            cutoff = (since - datetime(1970, 1, 1)) // timedelta(milliseconds=1)
        jql = f"{scope} AND updated >= {cutoff} ORDER BY updated DESC"

        issues = self._iter_issues(
            jql,
            fields=["key", "summary", "status", "comment", "assignee", "created", "creator"],
            limit=self.EVENT_ISSUE_LIMIT,
            expand="changelog",
            stop=stop,
        )
        history_remaining = self.HISTORY_LIMIT_PER_POLL

        for issue in issues:
            _abort_if_stopped(stop)
            issue_url = f"{settings.jira_url}/browse/{issue.key}"
            assignee_id = personal_assignee_id
            if target is not None:
                # The assignee-only search resolved the JQL alias for this issue.
                assignee_id = getattr(getattr(issue.fields, "assignee", None), assignee_field, None)
                if not isinstance(assignee_id, str) or not assignee_id.strip():
                    raise IncompleteJiraDataError("Jira assignee is missing its canonical ID")

            # Проверяем, была ли задача создана после since (новая задача)
            created_dt = self._parse_jira_datetime(getattr(issue.fields, "created", None))
            if since < created_dt <= until:
                creator = getattr(issue.fields, "creator", None)
                creator_id, creator_display = self._event_author(
                    creator, cloud=is_cloud
                )

                # Получаем assignee
                assignee_display = getattr(issue.fields.assignee, "displayName", None) if issue.fields.assignee else None
                details = f"Назначено: {assignee_display}" if assignee_display else "Без исполнителя"

                events.append(JiraEvent(
                    id=f"created_{issue.id}",
                    issue_id=issue.id,
                    issue_key=issue.key,
                    issue_summary=issue.fields.summary,
                    issue_url=issue_url,
                    event_type="created",
                    author=creator_display,
                    author_id=creator_id,
                    details=details,
                    timestamp=created_dt,
                ))

            # Проверяем комментарии (только для открытых задач)
            is_closed = issue.fields.status.name in status.CLOSED_GROUP
            if not is_closed:
                limit = min(history_remaining, self.HISTORY_LIMIT_PER_ISSUE)
                for comment in self._iter_comments(issue, limit, stop):
                    _abort_if_stopped(stop)
                    history_remaining -= 1
                    comment_created = self._parse_jira_datetime(getattr(comment, "created", None))
                    if not since < comment_created <= until:
                        del comment
                        continue

                    author_id, author_display = self._event_author(
                        getattr(comment, "author", None), cloud=is_cloud
                    )

                    # Обрезаем длинные комментарии
                    body = comment.body[:200] + "..." if len(comment.body) > 200 else comment.body

                    events.append(JiraEvent(
                        id=f"comment_{comment.id}",
                        issue_id=issue.id,
                        issue_key=issue.key,
                        issue_summary=issue.fields.summary,
                        issue_url=issue_url,
                        event_type="comment",
                        author=author_display,
                        author_id=author_id,
                        details=body,
                        timestamp=comment_created,
                    ))
                    del comment

            # Проверяем changelog на изменения статуса и назначения
            limit = min(history_remaining, self.HISTORY_LIMIT_PER_ISSUE)
            for history in self._iter_changelog(issue, limit, stop):
                _abort_if_stopped(stop)
                history_remaining -= 1
                history_created = self._parse_jira_datetime(getattr(history, "created", None))
                if not since < history_created <= until:
                    del history
                    continue

                author_id, author_display = self._event_author(
                    getattr(history, "author", None), cloud=is_cloud
                )

                for item in history.items:
                    if item.field == "status":
                        events.append(JiraEvent(
                            id=f"status_{history.id}_{item.field}",
                            issue_id=issue.id,
                            issue_key=issue.key,
                            issue_summary=issue.fields.summary,
                            issue_url=issue_url,
                            event_type="status_change",
                            author=author_display,
                            author_id=author_id,
                            details=f"{item.fromString} → {item.toString}",
                            timestamp=history_created,
                            to_status=item.toString,
                        ))
                    elif item.field == "assignee" and getattr(item, "to", None) == assignee_id:
                        # Changelog uses the account ID in Cloud and the user key in DC.
                        assigned_details = (
                            "Назначено на вас" if target is None
                            else f"Назначено на {item.toString}"
                        )
                        events.append(JiraEvent(
                            id=f"assign_{history.id}_{item.field}",
                            issue_id=issue.id,
                            issue_key=issue.key,
                            issue_summary=issue.fields.summary,
                            issue_url=issue_url,
                            event_type="assigned",
                            author=author_display,
                            author_id=author_id,
                            details=assigned_details,
                            timestamp=history_created,
                        ))
                    del item
                del history
            # The next fetch must not keep the last expanded issue alive.
            del issue
        # Несколько changelog items одной записи могут дать тот же event ID.
        unique_events = {(event.issue_id, event.id): event for event in events}
        return sorted(unique_events.values(), key=lambda event: (event.timestamp, event.issue_key, event.id))

    @staticmethod
    def _embedded_history(container, key: str, context: str, limit: int) -> list | None:
        """Return a full embedded collection, or require a separate read."""
        items = getattr(container, key, None)
        total = getattr(container, "total", None)
        start_at = getattr(container, "startAt", None)
        if total is not None and (type(total) is not int or total < 0):
            raise IncompleteJiraDataError(f"{context} returned an invalid total")
        if start_at is not None and (type(start_at) is not int or start_at < 0):
            raise IncompleteJiraDataError(f"{context} returned an invalid offset")
        if (total is not None and total > limit) or (
            isinstance(items, list) and len(items) > limit
        ):
            raise IncompleteJiraDataError(f"{context} exceeded {limit} records")
        if not isinstance(items, list) or total is None or start_at is None:
            return None
        if start_at + len(items) > total:
            raise IncompleteJiraDataError(f"{context} returned more records than total")
        if start_at != 0 or len(items) != total:
            return None
        seen_ids: set[str] = set()
        for item in items:
            _remember_history_id(getattr(item, "id", None), seen_ids, context)
        return items

    def _iter_comments(self, issue: Issue, limit: int, stop: threading.Event | None) -> Iterator:
        embedded = self._embedded_history(
            getattr(issue.fields, "comment", None), "comments", f"Comments for {issue.key}", limit
        )
        if embedded is not None:
            return iter(embedded)
        return self._iter_offset_history(issue.key, "comment", "comments", limit=limit, stop=stop)

    def _iter_changelog(self, issue: Issue, limit: int, stop: threading.Event | None) -> Iterator:
        embedded = self._embedded_history(
            getattr(issue, "changelog", None), "histories", f"Changelog for {issue.key}", limit
        )
        if embedded is not None:
            return iter(embedded)
        if getattr(self.client, "_is_cloud", False) is True:
            return self._iter_offset_history(issue.key, "changelog", "values", limit=limit, stop=stop)
        raise IncompleteJiraDataError(
            f"Changelog for {issue.key} is missing or incomplete "
            "and Jira Data Center has no supported continuation"
        )

    def _iter_offset_history(
        self,
        issue_key: str,
        resource: str,
        items_key: str,
        *,
        limit: int,
        stop: threading.Event | None = None,
    ) -> Iterator:
        """Stream history with the remaining poll budget as a hard cap."""
        client = self.client
        context = f"{resource} for {issue_key}"
        seen_ids: set[str] = set()
        for page in _offset_pages(
            lambda start_at: client._get_json(
                f"issue/{issue_key}/{resource}",
                params={
                    "startAt": start_at,
                    # Request one row to confirm an empty collection when the budget is zero.
                    "maxResults": min(self.PAGE_SIZE, max(1, limit - start_at)),
                },
            ),
            key=items_key,
            context=context,
            page_limit=self.HISTORY_PAGE_LIMIT,
            result_limit=limit,
            stop=stop,
        ):
            for raw in page:
                if not isinstance(raw, dict):
                    raise IncompleteJiraDataError(f"{context} returned a malformed record")
                _remember_history_id(raw.get("id"), seen_ids, context)
                yield dict2resource(raw, options=client._options, session=client._session)
                del raw
            del page

    @staticmethod
    def _parse_jira_datetime(value: object) -> datetime:
        """Разбирает обязательную дату Jira и сохраняет дробную часть в UTC."""
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
                if parsed.tzinfo is not None:
                    return parsed.astimezone(timezone.utc).replace(tzinfo=None)
            except (ValueError, OverflowError):
                pass
        raise IncompleteJiraDataError("Jira event has an invalid timestamp")


jira_service = JiraService()
