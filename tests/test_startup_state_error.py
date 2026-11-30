"""Invalid persisted state fails startup before Telegram is contacted."""
import logging
from io import StringIO
from unittest.mock import MagicMock

import pytest
from jira.resilientsession import ResilientSession
from requests import Response, Session

import bot.main as entrypoint
from bot.services.notifications import StateLoadError


async def test_invalid_state_fails_before_bot_creation(monkeypatch):
    error = StateLoadError("Notification state could not be loaded")
    monkeypatch.setattr(entrypoint, "notification_service", MagicMock(state_load_error=error))
    bot = MagicMock()
    monkeypatch.setattr(entrypoint, "Bot", bot)
    with pytest.raises(StateLoadError) as caught:
        await entrypoint.main()
    assert caught.value is error
    bot.assert_not_called()


def test_jira_sdk_retry_does_not_emit_http_payload(monkeypatch, caplog, jira_http_failure):
    failure = jira_http_failure.response
    failure.headers["Retry-After"] = "1"
    success = Response()
    success.status_code = 200
    success._content = b"{}"
    responses = iter((failure, success))
    monkeypatch.setattr(Session, "request", lambda *_args, **_kwargs: next(responses))
    monkeypatch.setattr("jira.resilientsession.time.sleep", lambda _delay: None)
    caplog.set_level(logging.DEBUG, logger="jira.resilientsession")

    # pytest captures non-propagating loggers directly; production uses the root handler.
    output = StringIO()
    handler = logging.StreamHandler(output)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with ResilientSession(max_retries=1) as session:
            assert session.get(jira_http_failure.url).status_code == 200
    finally:
        root.removeHandler(handler)

    assert "fixture-private" not in output.getvalue()
