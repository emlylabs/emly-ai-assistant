"""When a form's alert email is sent.

At least one message typed by the visitor in the session: EMAIL_SEND_DELAY_SECONDS
(10 s) after the job is saved. None yet: EMAIL_DELAY_IN_MINUTES (5 min), so
the chat that follows makes it into the summary. The bot's replies and the
"I have submitted the form" turns the app records do not count.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from models.emly_messages import FORM_SUBMISSION_MARKER


def _msg(role: str, expanded_query=None):
    return SimpleNamespace(role=role, expanded_query=expanded_query)


def _schedule(monkeypatch, messages):
    """Run send_email_with_attachments; return (seconds until run_date, job kwargs)."""
    from services import widget_email

    jobs = []
    monkeypatch.setattr(widget_email.scheduler, "add_job", lambda fn, **kw: jobs.append(kw))
    monkeypatch.setattr(widget_email, "_alert_email_content", lambda bot_id: "full")
    monkeypatch.setattr(widget_email.EMLYMessages, "get_messages_v2", lambda **kw: messages)
    form = SimpleNamespace(session_id="s", dict=lambda: {"session_id": "s"})
    before = datetime.now(widget_email.TIMEZONE)
    asyncio.run(widget_email.send_email_with_attachments(
        ["team@example.com"], SimpleNamespace(id="user-1"), form, "lead_form", [], "", "", bot_id="bot-1"))
    (kw,) = jobs
    return (kw["run_date"] - before).total_seconds(), kw


@pytest.mark.parametrize("messages", [
    [_msg("user")],
    [_msg("assistant"), _msg("user"), _msg("assistant")],
])
def test_a_visitor_who_chatted_gets_the_alert_ten_seconds_after_save(monkeypatch, messages):
    seconds, kw = _schedule(monkeypatch, messages)
    assert 9 <= seconds <= 11
    assert kw["args"][0] == ["team@example.com"]


@pytest.mark.parametrize("messages", [
    [],
    [_msg("assistant")],  # the bot's greeting is not the visitor talking
    [_msg("user", FORM_SUBMISSION_MARKER), _msg("assistant", FORM_SUBMISSION_MARKER)],  # an earlier form
])
def test_no_visitor_message_waits_five_minutes(monkeypatch, messages):
    seconds, _ = _schedule(monkeypatch, messages)
    assert 299 <= seconds <= 301

