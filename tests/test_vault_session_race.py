"""Locking the private area must hold even when stale session cookies arrive late.

Flask keeps the session in a signed cookie and, with SESSION_REFRESH_EACH_REQUEST,
every response re-sends the whole cookie as it was when that request started. A
browser running several requests at once (sync polling, search, touch, lock)
therefore receives cookie versions out of order: a request sent before an unlock
can answer after it and drop the unlock from the cookie, and a request sent
after the unlock can answer after a later lock and put it back.

These tests replay such orderings with the Flask test client by swapping the
session cookie directly, the same thing a late ``Set-Cookie`` does in a browser.
"""
from __future__ import annotations

from tests.conftest import api_request, register
from tests.test_vault_and_backups import add_entry, setup_vault


def session_cookie(client):
    return client.get_cookie('session').value


def replay(client, value):
    """Act like a late response whose Set-Cookie carries an older session."""
    client.set_cookie('session', value)


def private_search_hits(client):
    return len(client.get('/api/notes?q=邮箱').get_json()['notes'])


def test_lock_holds_when_lock_request_carries_a_cookie_without_the_grant(client):
    register(client)
    setup_vault(client)
    add_entry(client)
    api_request(client, 'POST', '/api/vault/lock')
    before_unlock = session_cookie(client)  # e.g. a sync request sent while locked

    assert api_request(client, 'POST', '/api/vault/unlock', json={'password': 'vault-pass123'}).status_code == 200
    after_unlock = session_cookie(client)  # e.g. a search sent while unlocked
    assert private_search_hits(client) == 1

    # The sync request sent before the unlock answers late and drops the unlock
    # from the cookie; the idle timer's lock request then goes out with that cookie.
    replay(client, before_unlock)
    assert api_request(client, 'POST', '/api/vault/lock').status_code == 200
    assert client.get('/api/vault').get_json()['unlocked'] is False

    # Finally the search sent while unlocked answers and restores its cookie.
    replay(client, after_unlock)
    assert client.get('/api/vault').get_json()['unlocked'] is False
    assert private_search_hits(client) == 0
    assert client.get('/api/notes?space=private').status_code == 423


def test_late_response_from_before_lock_cannot_restore_access(client):
    register(client)
    setup_vault(client)
    add_entry(client)
    unlocked = session_cookie(client)
    assert api_request(client, 'POST', '/api/vault/lock').status_code == 200
    replay(client, unlocked)
    assert client.get('/api/vault').get_json()['unlocked'] is False
    assert private_search_hits(client) == 0
    assert api_request(client, 'POST', '/api/vault/touch').status_code == 423


def test_unlock_survives_a_late_response_from_before_the_unlock(client):
    register(client)
    setup_vault(client)
    add_entry(client)
    api_request(client, 'POST', '/api/vault/lock')
    before_unlock = session_cookie(client)
    assert api_request(client, 'POST', '/api/vault/unlock', json={'password': 'vault-pass123'}).status_code == 200
    replay(client, before_unlock)
    assert client.get('/api/vault').get_json()['unlocked'] is True
    assert private_search_hits(client) == 1


def test_lock_only_affects_the_browser_session_that_locked(app):
    first, second = app.test_client(), app.test_client()
    register(first)
    setup_vault(first)
    add_entry(first)
    login = {'username': 'owner', 'password': 'password123'}
    assert api_request(second, 'POST', '/api/login', json=login).status_code == 200
    assert api_request(second, 'POST', '/api/vault/unlock', json={'password': 'vault-pass123'}).status_code == 200
    assert api_request(first, 'POST', '/api/vault/lock').status_code == 200
    assert first.get('/api/vault').get_json()['unlocked'] is False
    assert second.get('/api/vault').get_json()['unlocked'] is True


def test_logging_in_again_starts_locked(client):
    register(client)
    setup_vault(client)
    assert client.get('/api/vault').get_json()['unlocked'] is True
    api_request(client, 'POST', '/api/logout')
    assert api_request(client, 'POST', '/api/login', json={'username': 'owner', 'password': 'password123'}).status_code == 200
    assert client.get('/api/vault').get_json()['unlocked'] is False


def test_cookies_from_before_session_ids_still_lock_reliably(client):
    register(client)
    setup_vault(client)
    add_entry(client)
    with client.session_transaction() as session:  # a cookie issued before 'sid' existed
        session.pop('sid')
        session['vault_token'] = 'legacy-token'
    assert client.get('/api/vault').get_json()['unlocked'] is False
    assert api_request(client, 'POST', '/api/vault/unlock', json={'password': 'vault-pass123'}).status_code == 200
    with client.session_transaction() as session:
        assert 'vault_token' not in session
    unlocked = session_cookie(client)
    assert private_search_hits(client) == 1
    assert api_request(client, 'POST', '/api/vault/lock').status_code == 200
    replay(client, unlocked)
    assert private_search_hits(client) == 0
