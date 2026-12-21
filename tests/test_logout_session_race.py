"""Logging out must hold even when a stale session cookie arrives late.

Flask keeps the session in a signed cookie and, with SESSION_REFRESH_EACH_REQUEST,
every response re-sends the cookie as it was when that request started. A request
sent before logging out that answers after it puts the logged-in cookie back, so
logout is recorded on the server and checked on every request.

As in test_vault_session_race.py, a late ``Set-Cookie`` is replayed by swapping
the session cookie of the Flask test client.
"""
from __future__ import annotations

from tests.conftest import api_request, register


def session_cookie(client):
    return client.get_cookie('session').value


def replay(client, value):
    """Act like a late response whose Set-Cookie carries an older session."""
    client.set_cookie('session', value)


def login(client, username='owner', password='password123'):
    return api_request(client, 'POST', '/api/login', json={'username': username, 'password': password})


def signed_in(client):
    return client.get('/api/session').get_json()['authenticated']


def test_late_response_from_before_logout_cannot_log_back_in(client):
    register(client)
    logged_in = session_cookie(client)  # e.g. a sync request sent just before logout
    assert api_request(client, 'POST', '/api/logout').status_code == 200
    assert not signed_in(client)

    replay(client, logged_in)  # the sync request answers after the logout
    assert client.get('/api/notes').status_code == 401
    assert not signed_in(client)
    replay(client, logged_in)
    assert api_request(client, 'POST', '/api/notes', json={'content_html': '<p>x</p>'}).status_code in (401, 403)


def test_logging_in_again_after_logout_works_and_old_cookie_stays_out(client):
    register(client)
    old = session_cookie(client)
    api_request(client, 'POST', '/api/logout')
    assert login(client).status_code == 200
    assert signed_in(client) and client.get('/api/notes').status_code == 200
    replay(client, old)
    assert not signed_in(client), 'the cookie of the earlier login stays logged out'


def test_logout_only_ends_this_browser(app, client):
    register(client)
    other = app.test_client()
    assert login(other).status_code == 200
    api_request(client, 'POST', '/api/logout')
    assert signed_in(other) and other.get('/api/notes').status_code == 200


def test_cookie_from_before_session_ids_is_also_revoked(client):
    register(client)
    with client.session_transaction() as legacy:  # cookies issued before 'sid' existed
        legacy.pop('sid')
    old = session_cookie(client)
    assert signed_in(client)
    assert api_request(client, 'POST', '/api/logout').status_code == 200
    replay(client, old)
    assert not signed_in(client)
    assert login(client).status_code == 200 and signed_in(client)


def test_old_logout_records_are_cleaned_up(app, client, monkeypatch):
    from mynote.db import get_db
    clock = [1_000_000]
    monkeypatch.setattr('mynote.security.now', lambda: clock[0])
    register(client)
    api_request(client, 'POST', '/api/logout')
    clock[0] += 32 * 24 * 3600  # past the longest a login cookie can live
    login(client)
    api_request(client, 'POST', '/api/logout')
    with app.app_context():
        assert get_db().execute('SELECT COUNT(*) FROM revoked_logins').fetchone()[0] == 1
