"""NFR1.3 (BR6.4): while admission is maintainer-only, the email cancellation page that
U8's host mounts (`GET /api/v2/topics/email-unsubscribe/{token}`) shows the maintenance
notice with its 관리자 로그인 link, like every page of the workspace shell; once admission
opens it shows none. The page is read against the entry's admission at each request,
the form is unchanged, and no token is echoed."""

from __future__ import annotations

import secrets
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.modules.topics.unsubscribe import (
    HEADERS,
    MAINTENANCE_TEXT,
    PREFIX,
    confirmation_page,
    unsubscribe_router,
)
from backend.u8_outward import maintainer_only

# A cancellation token's shape, generated per run (no fixed secret in tests).
TOKEN = secrets.token_urlsafe(32)
PLAIN = (
    '<!doctype html><html lang="ko"><meta charset="utf-8"><title>구독 해지</title>'
    "<h1>이메일 구독 해지</h1><p>이 메일의 주제 구독을 해지하려면 확인해 주세요.</p>"
    '<form method="post"><input type="hidden" name="List-Unsubscribe" value="One-Click">'
    '<button type="submit">구독 해지 확인</button></form></html>'
)


def client(entry) -> TestClient:
    app = FastAPI()
    app.include_router(unsubscribe_router(object(), maintainer_only=lambda: maintainer_only(
        entry)))
    return TestClient(app)


def test_the_cancellation_page_shows_the_notice_only_while_maintainer_only():
    entry = SimpleNamespace(admission=SimpleNamespace(state="maintainer-only"))
    page = client(entry)
    held = page.get(PREFIX + TOKEN)
    assert held.status_code == 200
    assert held.text.count(MAINTENANCE_TEXT) == 1
    assert 'data-testid="maintenance-admin-sign-in">관리자 로그인</a>' in held.text
    assert '<form method="post">' in held.text and TOKEN not in held.text
    for name, value in HEADERS.items():
        assert held.headers[name] == value
    # Admission opens: the same router, asked again, shows no notice.
    entry.admission.state = "open"
    opened = page.get(PREFIX + TOKEN)
    assert opened.text == PLAIN and MAINTENANCE_TEXT not in opened.text


def test_no_admission_or_no_question_keeps_u5s_page_byte_for_byte():
    assert confirmation_page() == PLAIN
    for entry in (None, SimpleNamespace(), SimpleNamespace(admission=None)):
        assert maintainer_only(entry) is False
        assert client(entry).get(PREFIX + TOKEN).text == PLAIN
    app = FastAPI()
    app.include_router(unsubscribe_router(object()))
    assert TestClient(app).get(PREFIX + TOKEN).text == PLAIN

