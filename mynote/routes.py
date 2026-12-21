from __future__ import annotations

import html
import io
import json
import math
import mimetypes
import re
import secrets
import sqlite3
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path, PurePosixPath

import markdown
import pyzipper
from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    render_template,
    request,
    send_file,
    session,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from .content import html_to_text, plain_to_html, safe_filename_part, sanitize_html
from .db import get_db, set_setting, setting
from .security import atomic, current_user_locked, require_password, revoke_sessions, session_matches, verify_factor


pages = Blueprint("pages", __name__)
api = Blueprint("api", __name__, url_prefix="/api")

IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
USERNAME_RE = re.compile(r"^[\w\u3400-\u9fff.-]{3,32}$", re.UNICODE)


def _matches_image_signature(raw: bytes, mime_type: str) -> bool:
    if mime_type == "image/png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if mime_type == "image/jpeg":
        return raw.startswith(b"\xff\xd8\xff")
    if mime_type == "image/gif":
        return raw.startswith((b"GIF87a", b"GIF89a"))
    if mime_type == "image/webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    return False


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _client_ip() -> str:
    # Do not trust X-Forwarded-For unless a known reverse proxy is explicitly
    # configured at the WSGI layer. Client-supplied forwarding headers are easy
    # to spoof and would make the rate limit ineffective.
    return request.remote_addr or "unknown"


def _blocked_seconds(ip_address: str) -> int:
    db = get_db()
    row = db.execute(
        "SELECT failure_count, last_failed_at, blocked_until FROM login_attempts WHERE ip_address = ?",
        (ip_address,),
    ).fetchone()
    if not row:
        return 0

    now = datetime.now(timezone.utc)
    blocked_until = _parse_utc(row["blocked_until"]) if row["blocked_until"] else None
    last_failed_at = _parse_utc(row["last_failed_at"])
    failure_window = timedelta(seconds=current_app.config["LOGIN_FAILURE_WINDOW_SECONDS"])
    if blocked_until and blocked_until > now:
        return max(1, math.ceil((blocked_until - now).total_seconds()))
    if blocked_until or now - last_failed_at > failure_window:
        db.execute("DELETE FROM login_attempts WHERE ip_address = ?", (ip_address,))
        db.commit()
    return 0


def _record_login_failure(ip_address: str) -> int:
    db = get_db()
    now = datetime.now(timezone.utc)
    failure_window = timedelta(seconds=current_app.config["LOGIN_FAILURE_WINDOW_SECONDS"])
    cleanup_before = (now - timedelta(days=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    db.execute("BEGIN IMMEDIATE")
    db.execute(
        "DELETE FROM login_attempts WHERE last_failed_at < ? AND (blocked_until IS NULL OR blocked_until < ?)",
        (cleanup_before, utcnow()),
    )
    row = db.execute(
        "SELECT failure_count, last_failed_at FROM login_attempts WHERE ip_address = ?",
        (ip_address,),
    ).fetchone()
    if row and now - _parse_utc(row["last_failed_at"]) <= failure_window:
        failure_count = row["failure_count"] + 1
    else:
        failure_count = 1

    blocked_until = None
    if failure_count >= current_app.config["LOGIN_MAX_FAILURES"]:
        blocked_until = now + timedelta(seconds=current_app.config["LOGIN_BLOCK_SECONDS"])
    db.execute(
        "INSERT INTO login_attempts(ip_address, failure_count, last_failed_at, blocked_until) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(ip_address) DO UPDATE SET failure_count = excluded.failure_count, "
        "last_failed_at = excluded.last_failed_at, blocked_until = excluded.blocked_until",
        (
            ip_address,
            failure_count,
            now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            blocked_until.isoformat(timespec="milliseconds").replace("+00:00", "Z") if blocked_until else None,
        ),
    )
    db.commit()
    return math.ceil(current_app.config["LOGIN_BLOCK_SECONDS"]) if blocked_until else 0


def _clear_login_failures(ip_address: str) -> None:
    db = get_db()
    db.execute("DELETE FROM login_attempts WHERE ip_address = ?", (ip_address,))
    db.commit()


def _login_blocked_response(seconds: int):
    minutes = max(1, math.ceil(seconds / 60))
    response = jsonify(
        error=f"登录失败次数过多，此 IP 已暂时限制登录，请约 {minutes} 分钟后再试",
        code="login_rate_limited",
        retry_after=seconds,
    )
    response.status_code = 429
    response.headers["Retry-After"] = str(seconds)
    return response


def _csrf_token() -> str:
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def _start_authenticated_session(user_id: int, auth_version: int | None = None) -> None:
    session.clear()
    session.permanent = True
    session["user_id"] = user_id
    if auth_version is None:
        auth_version = get_db().execute("SELECT auth_version FROM users WHERE id = ?", (user_id,)).fetchone()[0]
    session["auth_version"] = auth_version
    session["csrf_token"] = secrets.token_urlsafe(32)
    # Fixed for the life of this login; server-side state such as private-area
    # grants is keyed by it rather than stored in the cookie (see vault.py).
    session["sid"] = secrets.token_urlsafe(32)


@pages.get("/")
def index():
    return render_template("index.html", csrf_token=_csrf_token())


@api.before_request
def csrf_guard():
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        expected = session.get("csrf_token")
        provided = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
        if not expected or not provided or not secrets.compare_digest(expected, provided):
            return jsonify(error="安全令牌无效，请刷新页面后重试", code="csrf_failed"), 403


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user_id = session.get("user_id")
        if not user_id:
            return jsonify(error="请先登录", code="login_required"), 401
        user = get_db().execute(
            "SELECT id, username, display_name, is_admin, is_active, created_at, auth_version FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if not session_matches(user):
            session.clear()
            return jsonify(error="账号不可用，请重新登录", code="account_inactive"), 401
        request.current_user = user
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not request.current_user["is_admin"]:
            return jsonify(error="需要管理员权限", code="admin_required"), 403
        return view(*args, **kwargs)
    return wrapped


def _user_json(row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "is_admin": bool(row["is_admin"]),
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"],
    }


def _group_json(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "is_private": bool(row['is_private']),
        "sort_order": row["sort_order"],
        "note_count": row["note_count"] if "note_count" in row.keys() else 0,
        "updated_at": row["updated_at"],
    }


def _note_json(row, detail: bool = True) -> dict:
    result = {
        "id": row["id"],
        "group_id": row["group_id"],
        "is_private": bool(row['is_private']),
        "preview": row["plain_text"][:140],
        "is_pinned": bool(row["is_pinned"]),
        "is_deleted": bool(row["is_deleted"]),
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
    }
    if detail:
        result["content_html"] = row["content_html"]
    if 'group_name' in row.keys():
        result['group_name'] = row['group_name']
    return result


@api.get("/session")
def session_status():
    response = {
        "authenticated": False,
        "registration_open": setting("registration_open", "1") == "1",
    }
    user_id = session.get("user_id")
    if user_id:
        user = get_db().execute(
            "SELECT id, username, display_name, is_admin, is_active, created_at, auth_version FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if session_matches(user):
            # Upgrade cookies created by versions that used browser-session
            # cookies. Marking the session permanent causes Flask to resend it
            # with the configured expiry date.
            if not session.permanent:
                session.permanent = True
            response.update(authenticated=True, user=_user_json(user))
        else:
            session.clear()
    response["csrf_token"] = _csrf_token()
    if session.get("mfa_challenge"):
        from .security import digest, now
        challenge = get_db().execute(
            "SELECT 1 FROM mfa_challenges c JOIN users u ON u.id = c.user_id "
            "WHERE c.token_hash = ? AND c.expires_at > ? AND c.auth_version = u.auth_version "
            "AND u.is_active = 1 AND u.totp_secret IS NOT NULL",
            (digest(session["mfa_challenge"]), now()),
        ).fetchone()
        response["mfa_required"] = bool(challenge)
        if not challenge:
            session.pop("mfa_challenge", None)
    return jsonify(response)


@api.post("/register")
def register():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip()
    display_name = str(data.get("display_name", "")).strip() or username
    password = str(data.get("password", ""))
    db = get_db()
    user_count = db.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]
    if user_count and setting("registration_open", "1") != "1":
        return jsonify(error="管理员已关闭新用户注册", code="registration_closed"), 403
    if not USERNAME_RE.fullmatch(username):
        return jsonify(error="用户名需为 3–32 位中文、字母、数字、点、横线或下划线", code="invalid_username"), 400
    if len(display_name) > 40:
        return jsonify(error="昵称不能超过 40 个字符", code="invalid_display_name"), 400
    if len(password) < 8 or len(password) > 128:
        return jsonify(error="密码长度需为 8–128 位", code="invalid_password"), 400
    try:
        cursor = db.execute(
            "INSERT INTO users(username, display_name, password_hash, is_admin) VALUES (?, ?, ?, ?)",
            (username, display_name, generate_password_hash(password), 1 if user_count == 0 else 0),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return jsonify(error="该用户名已被使用", code="username_taken"), 409
    _start_authenticated_session(cursor.lastrowid)
    user = db.execute(
        "SELECT id, username, display_name, is_admin, is_active, created_at, auth_version FROM users WHERE id = ?",
        (cursor.lastrowid,),
    ).fetchone()
    return jsonify(user=_user_json(user), csrf_token=session["csrf_token"]), 201


@api.post("/login")
def login():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    ip_address = _client_ip()
    blocked_seconds = _blocked_seconds(ip_address)
    if blocked_seconds:
        return _login_blocked_response(blocked_seconds)
    user = get_db().execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
    password_hash = user["password_hash"] if user else current_app.config["DUMMY_PASSWORD_HASH"]
    password_matches = check_password_hash(password_hash, password)
    if not user or not password_matches:
        blocked_seconds = _record_login_failure(ip_address)
        if blocked_seconds:
            return _login_blocked_response(blocked_seconds)
        return jsonify(error="用户名或密码错误", code="invalid_credentials"), 401
    if not user["is_active"]:
        return jsonify(error="账号已被停用，请联系管理员", code="account_inactive"), 403
    if user["totp_secret"]:
        from .mfa import start_challenge
        return start_challenge(user)
    _clear_login_failures(ip_address)
    _start_authenticated_session(user["id"], user["auth_version"])
    return jsonify(user=_user_json(user), csrf_token=session["csrf_token"])


@api.post("/logout")
@login_required
def logout():
    from .security import revoke_login
    from .vault import revoke_browser_grant
    revoke_browser_grant()
    revoke_login()
    get_db().commit()
    session.clear()
    return jsonify(ok=True)


@api.patch("/account")
@login_required
def update_account():
    data = request.get_json(silent=True) or {}
    user_id = request.current_user["id"]
    display_name = None
    if "display_name" in data:
        display_name = str(data["display_name"]).strip()
        if not display_name or len(display_name) > 40:
            return jsonify(error="昵称需为 1–40 个字符", code="invalid_display_name"), 400
    new_password = None
    if data.get("new_password"):
        new_password = str(data["new_password"])
        if len(new_password) < 8 or len(new_password) > 128:
            return jsonify(error="新密码长度需为 8–128 位", code="invalid_password"), 400
    with atomic() as db:
        original = current_user_locked()
        if new_password:
            require_password(original, data)
            if original["totp_secret"]:
                verify_factor(original, data)
            db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(new_password), user_id))
            revoke_sessions(user_id)
        if display_name is not None:
            db.execute("UPDATE users SET display_name = ? WHERE id = ?", (display_name, user_id))
        user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if new_password:
        _start_authenticated_session(user_id, user["auth_version"])
    return jsonify(user=_user_json(user), csrf_token=_csrf_token())


@api.get("/admin/users")
@admin_required
def admin_users():
    rows = get_db().execute(
        "SELECT id, username, display_name, is_admin, is_active, created_at, auth_version FROM users ORDER BY id"
    ).fetchall()
    return jsonify(
        users=[_user_json(row) for row in rows],
        registration_open=setting("registration_open", "1") == "1",
    )


@api.patch("/admin/registration")
@admin_required
def admin_registration():
    data = request.get_json(silent=True) or {}
    value = bool(data.get("open"))
    set_setting("registration_open", "1" if value else "0")
    return jsonify(registration_open=value)


@api.patch("/admin/users/<int:user_id>")
@admin_required
def admin_update_user(user_id: int):
    if user_id == request.current_user["id"]:
        return jsonify(error="不能停用当前管理员账号", code="cannot_disable_self"), 400
    data = request.get_json(silent=True) or {}
    if "is_active" not in data:
        return jsonify(error="缺少 is_active", code="invalid_request"), 400
    with atomic() as db:
        current = current_user_locked()
        if not current["is_admin"]:
            return jsonify(error="需要管理员权限", code="admin_required"), 403
        cursor = db.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if data["is_active"] else 0, user_id))
        if not cursor.rowcount:
            return jsonify(error="用户不存在", code="not_found"), 404
        revoke_sessions(user_id)
    return jsonify(ok=True)


def _private_scope():
    private = request.args.get('space', 'normal') == 'private'
    if private:
        from .vault import require_vault
        require_vault(request.current_user)
    return int(private)


def _protect_row(row):
    if row and row['is_private']:
        from .vault import require_vault
        require_vault(request.current_user)
    return row


@api.get("/groups")
@login_required
def list_groups():
    private = _private_scope()
    rows = get_db().execute(
        """
        SELECT g.*, COUNT(n.id) AS note_count
        FROM note_groups g
        LEFT JOIN notes n ON n.group_id = g.id AND n.is_deleted = 0
        WHERE g.user_id = ? AND g.is_private = ?
        GROUP BY g.id
        ORDER BY g.sort_order, g.created_at
        """,
        (request.current_user["id"], private),
    ).fetchall()
    result = dict(groups=[_group_json(row) for row in rows])
    return jsonify(result)


@api.post("/groups")
@login_required
def create_group():
    private = _private_scope()
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    if not name or len(name) > 50:
        return jsonify(error="分组名称需为 1–50 个字符", code="invalid_name"), 400
    db = get_db()
    order = db.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 AS next_order FROM note_groups WHERE user_id = ?",
        (request.current_user["id"],),
    ).fetchone()["next_order"]
    try:
        cursor = db.execute(
            "INSERT INTO note_groups(user_id, name, sort_order, is_private) VALUES (?, ?, ?, ?)",
            (request.current_user["id"], name, order, private),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return jsonify(error="已有同名分组", code="duplicate_group"), 409
    row = db.execute("SELECT *, 0 AS note_count FROM note_groups WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return jsonify(group=_group_json(row)), 201


@api.post('/groups/reorder')
@login_required
def reorder_groups():
    from .security import SecurityError
    from .vault import require_vault
    private = _private_scope()
    ids = (request.get_json(silent=True) or {}).get('ids')
    if not isinstance(ids, list) or len(ids) > 2000 or any(type(group_id) is not int or group_id <= 0 for group_id in ids) or len(set(ids)) != len(ids):
        raise SecurityError('分组顺序无效，请刷新后重试', 'invalid_group_order')
    with atomic() as db:
        user = current_user_locked()
        if private:
            require_vault(user)
        owned = {row['id'] for row in db.execute('SELECT id FROM note_groups WHERE user_id = ? AND is_private = ?', (user['id'], private))}
        if set(ids) != owned:
            raise SecurityError('分组列表已变化，请刷新后重新排序', 'group_order_changed', 409)
        timestamp = utcnow()
        db.executemany('UPDATE note_groups SET sort_order = ?, updated_at = ? WHERE id = ? AND user_id = ? AND is_private = ?',
                       [(index, timestamp, group_id, user['id'], private) for index, group_id in enumerate(ids)])
    return jsonify(ok=True)


@api.patch("/groups/<int:group_id>")
@login_required
def update_group(group_id: int):
    _protect_row(get_db().execute('SELECT * FROM note_groups WHERE id = ? AND user_id = ?', (group_id, request.current_user['id'])).fetchone())
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    if not name or len(name) > 50:
        return jsonify(error="分组名称需为 1–50 个字符", code="invalid_name"), 400
    db = get_db()
    try:
        cursor = db.execute(
            "UPDATE note_groups SET name = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (name, utcnow(), group_id, request.current_user["id"]),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return jsonify(error="已有同名分组", code="duplicate_group"), 409
    if not cursor.rowcount:
        return jsonify(error="分组不存在", code="not_found"), 404
    return jsonify(ok=True)


@api.delete("/groups/<int:group_id>")
@login_required
def delete_group(group_id: int):
    _protect_row(get_db().execute('SELECT * FROM note_groups WHERE id = ? AND user_id = ?', (group_id, request.current_user['id'])).fetchone())
    db = get_db()
    cursor = db.execute(
        "DELETE FROM note_groups WHERE id = ? AND user_id = ?",
        (group_id, request.current_user["id"]),
    )
    db.commit()
    if not cursor.rowcount:
        return jsonify(error="分组不存在", code="not_found"), 404
    return jsonify(ok=True)


@api.get("/sync")
@login_required
def sync_revision():
    _private_scope()
    row = get_db().execute(
        "SELECT sync_revision FROM users WHERE id = ?", (request.current_user["id"],)
    ).fetchone()
    response = jsonify(user_id=request.current_user["id"], revision=row["sync_revision"])
    response.headers["Cache-Control"] = "no-store"
    return response


@api.get("/notes")
@login_required
def list_notes():
    private = _private_scope()
    from .vault import grant_expires_at, idle_seconds
    expires_at = grant_expires_at(request.current_user)
    user_id = request.current_user["id"]
    trash = request.args.get("trash", "0") == "1"
    query = (request.args.get("q") or "").strip()[:100]
    group_value = request.args.get("group_id")
    all_private = private and group_value == 'all'
    clauses = ["user_id = ?", "is_deleted = ?"]
    params: list = [user_id, 1 if trash else 0]
    if private or trash or not query or expires_at is None:
        clauses.append('is_private = ?')
        params.append(private)
    # Searching spans all active groups; ordinary browsing stays group-scoped.
    if not trash and not query and not all_private:
        if group_value in {None, "", "home", "ungrouped"}:
            clauses.append("group_id IS NULL")
        else:
            try:
                group_id = int(group_value)
            except ValueError:
                return jsonify(error="分组参数无效", code="invalid_group"), 400
            owned = get_db().execute(
                "SELECT 1 FROM note_groups WHERE id = ? AND user_id = ? AND is_private = ?", (group_id, user_id, private)
            ).fetchone()
            if not owned:
                return jsonify(error="分组不存在", code="not_found"), 404
            clauses.append("group_id = ?")
            params.append(group_id)
    if query:
        clauses.append("plain_text LIKE ? ESCAPE '\\'")
        escaped_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%{escaped_query}%")
    rows = get_db().execute(
        f"SELECT notes.*, (SELECT name FROM note_groups WHERE id = notes.group_id) AS group_name FROM notes WHERE {' AND '.join(clauses)} "
        "ORDER BY is_pinned DESC, updated_at DESC, id DESC LIMIT 1000",
        params,
    ).fetchall()
    result = dict(notes=[_note_json(row, detail=False) for row in rows], vault_expires_at=expires_at,
                  vault_idle_seconds=idle_seconds(user_id) if expires_at else None)
    return jsonify(result)


@api.post("/notes")
@login_required
def create_note():
    private = _private_scope()
    data = request.get_json(silent=True) or {}
    user_id = request.current_user["id"]
    group_id = data.get("group_id")
    if group_id in {"", "ungrouped"}:
        group_id = None
    if group_id is not None:
        group = get_db().execute(
            "SELECT id FROM note_groups WHERE id = ? AND user_id = ? AND is_private = ?", (group_id, user_id, private)
        ).fetchone()
        if not group:
            return jsonify(error="分组不存在", code="not_found"), 404
    content_html = sanitize_html(str(data.get("content_html", "")))
    now = utcnow()
    db = get_db()
    cursor = db.execute(
        """
        INSERT INTO notes(user_id, group_id, title, content_html, plain_text, created_at, updated_at, is_private)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (user_id, group_id, "", content_html, html_to_text(content_html), now, now, private),
    )
    db.commit()
    row = db.execute("SELECT * FROM notes WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return jsonify(note=_note_json(row)), 201


def _owned_note(note_id: int, include_deleted: bool = True):
    sql = "SELECT * FROM notes WHERE id = ? AND user_id = ?"
    params = [note_id, request.current_user["id"]]
    if not include_deleted:
        sql += " AND is_deleted = 0"
    return _protect_row(get_db().execute(sql, params).fetchone())


@api.get("/notes/<int:note_id>")
@login_required
def get_note(note_id: int):
    row = _owned_note(note_id)
    if not row:
        return jsonify(error="便签不存在", code="not_found"), 404
    attachments = get_db().execute(
        "SELECT id, original_name, mime_type, size, created_at FROM attachments WHERE note_id = ? AND user_id = ?",
        (note_id, request.current_user["id"]),
    ).fetchall()
    result = _note_json(row)
    result["attachments"] = [
        {**dict(item), "url": f"/api/attachments/{item['id']}"} for item in attachments
    ]
    return jsonify(note=result)


@api.patch("/notes/<int:note_id>")
@login_required
def update_note(note_id: int):
    existing = _owned_note(note_id, include_deleted=False)
    if not existing:
        return jsonify(error="便签不存在或已在回收站", code="not_found"), 404
    data = request.get_json(silent=True) or {}
    try:
        version = int(data.get("version"))
    except (TypeError, ValueError):
        return jsonify(error="缺少便签版本号", code="version_required"), 400
    if version != existing["version"]:
        return jsonify(
            error="这条便签已在另一台设备上更新",
            code="edit_conflict",
            current=_note_json(existing),
        ), 409

    content_html = existing["content_html"]
    group_id = existing["group_id"]
    is_pinned = existing["is_pinned"]
    if "content_html" in data:
        content_html = sanitize_html(str(data["content_html"]))
    if "is_pinned" in data:
        is_pinned = 1 if data["is_pinned"] else 0
    if "group_id" in data:
        group_id = data["group_id"]
        if group_id in {"", "ungrouped"}:
            group_id = None
        if group_id is not None:
            group = get_db().execute(
                "SELECT 1 FROM note_groups WHERE id = ? AND user_id = ? AND is_private = ?",
                (group_id, request.current_user["id"], existing['is_private']),
            ).fetchone()
            if not group:
                return jsonify(error="分组不存在", code="not_found"), 404

    now = utcnow()
    db = get_db()
    cursor = db.execute(
        """
        UPDATE notes
        SET title = '', content_html = ?, plain_text = ?, group_id = ?, is_pinned = ?,
            version = version + 1, updated_at = ?
        WHERE id = ? AND user_id = ? AND version = ? AND is_deleted = 0
        """,
        (
            content_html, html_to_text(content_html), group_id, is_pinned,
            now, note_id, request.current_user["id"], version,
        ),
    )
    if not cursor.rowcount:
        db.rollback()
        current = _owned_note(note_id)
        return jsonify(error="这条便签已在另一台设备上更新", code="edit_conflict", current=_note_json(current)), 409
    db.commit()
    row = _owned_note(note_id)
    attachment_rows = db.execute(
        "SELECT id, stored_name FROM attachments WHERE note_id = ? AND user_id = ?",
        (note_id, request.current_user["id"]),
    ).fetchall()
    orphaned = [item for item in attachment_rows if f'/api/attachments/{item["id"]}' not in row["content_html"]]
    if orphaned:
        db.executemany("DELETE FROM attachments WHERE id = ?", [(item["id"],) for item in orphaned])
        db.commit()
        _remove_attachment_files(orphaned)
    return jsonify(note=_note_json(row))


@api.delete("/notes/<int:note_id>")
@login_required
def trash_note(note_id: int):
    data = request.get_json(silent=True) or {}
    expected_version = None
    if "version" in data:
        try:
            expected_version = int(data["version"])
        except (TypeError, ValueError):
            return jsonify(error="便签版本号无效", code="version_required"), 400

    existing = _owned_note(note_id, include_deleted=False)
    if not existing:
        return jsonify(error="便签不存在", code="not_found"), 404
    if expected_version is not None and expected_version != existing["version"]:
        return jsonify(
            error="这条便签已在另一台设备上更新",
            code="edit_conflict",
            current=_note_json(existing),
        ), 409

    now = utcnow()
    db = get_db()
    discard_if_blank = bool(data.get("discard_if_blank"))
    has_image = "<img" in (existing["content_html"] or "").lower()
    has_attachment = db.execute(
        "SELECT 1 FROM attachments WHERE note_id = ? AND user_id = ? LIMIT 1",
        (note_id, request.current_user["id"]),
    ).fetchone()
    version_clause = " AND version = ?" if expected_version is not None else ""
    version_params = [expected_version] if expected_version is not None else []

    if discard_if_blank and not existing["plain_text"].strip() and not has_image and not has_attachment:
        cursor = db.execute(
            "DELETE FROM notes WHERE id = ? AND user_id = ? AND is_deleted = 0" + version_clause,
            [note_id, request.current_user["id"], *version_params],
        )
        db.commit()
        if not cursor.rowcount:
            current = _owned_note(note_id, include_deleted=False)
            if current:
                return jsonify(
                    error="这条便签已在另一台设备上更新",
                    code="edit_conflict",
                    current=_note_json(current),
                ), 409
            return jsonify(error="便签不存在", code="not_found"), 404
        return jsonify(ok=True, discarded=True)

    cursor = db.execute(
        f"""
        UPDATE notes SET is_deleted = 1, deleted_at = ?, is_pinned = 0,
            version = version + 1, updated_at = ?
        WHERE id = ? AND user_id = ? AND is_deleted = 0{version_clause}
        """,
        [now, now, note_id, request.current_user["id"], *version_params],
    )
    db.commit()
    if not cursor.rowcount:
        current = _owned_note(note_id, include_deleted=False)
        if current and expected_version is not None:
            return jsonify(
                error="这条便签已在另一台设备上更新",
                code="edit_conflict",
                current=_note_json(current),
            ), 409
        return jsonify(error="便签不存在", code="not_found"), 404
    return jsonify(ok=True, discarded=False)


@api.post("/notes/<int:note_id>/restore")
@login_required
def restore_note(note_id: int):
    if not _owned_note(note_id):
        return jsonify(error='便签不存在', code='not_found'), 404
    now = utcnow()
    db = get_db()
    cursor = db.execute(
        """
        UPDATE notes SET is_deleted = 0, deleted_at = NULL,
            version = version + 1, updated_at = ?
        WHERE id = ? AND user_id = ? AND is_deleted = 1
        """,
        (now, note_id, request.current_user["id"]),
    )
    db.commit()
    if not cursor.rowcount:
        return jsonify(error="回收站中没有这条便签", code="not_found"), 404
    return jsonify(ok=True)


def _remove_attachment_files(rows) -> None:
    base = Path(current_app.config["UPLOAD_FOLDER"]).resolve()
    for row in rows:
        path = (base / row["stored_name"]).resolve()
        if base in path.parents and path.exists():
            path.unlink(missing_ok=True)


@api.delete("/notes/<int:note_id>/permanent")
@login_required
def permanently_delete_note(note_id: int):
    _owned_note(note_id)
    db = get_db()
    note = db.execute(
        "SELECT id FROM notes WHERE id = ? AND user_id = ? AND is_deleted = 1",
        (note_id, request.current_user["id"]),
    ).fetchone()
    if not note:
        return jsonify(error="回收站中没有这条便签", code="not_found"), 404
    files = db.execute(
        "SELECT stored_name FROM attachments WHERE note_id = ? AND user_id = ?",
        (note_id, request.current_user["id"]),
    ).fetchall()
    db.execute("DELETE FROM notes WHERE id = ?", (note_id,))
    db.commit()
    _remove_attachment_files(files)
    return jsonify(ok=True)


@api.delete("/trash")
@login_required
def empty_trash():
    private = _private_scope()
    db = get_db()
    user_id = request.current_user["id"]
    files = db.execute(
        """
        SELECT a.stored_name FROM attachments a
        JOIN notes n ON n.id = a.note_id
        WHERE n.user_id = ? AND n.is_deleted = 1 AND n.is_private = ?
        """,
        (user_id, private),
    ).fetchall()
    cursor = db.execute("DELETE FROM notes WHERE user_id = ? AND is_deleted = 1 AND is_private = ?", (user_id, private))
    db.commit()
    _remove_attachment_files(files)
    return jsonify(ok=True, deleted=cursor.rowcount)


@api.post("/notes/<int:note_id>/attachments")
@login_required
def upload_attachment(note_id: int):
    note = _owned_note(note_id, include_deleted=False)
    if not note:
        return jsonify(error="便签不存在", code="not_found"), 404
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify(error="请选择图片", code="file_required"), 400
    mime_type = (uploaded.mimetype or mimetypes.guess_type(uploaded.filename)[0] or "").lower()
    if mime_type not in IMAGE_TYPES:
        return jsonify(error="仅支持 PNG、JPG、WEBP 和 GIF 图片", code="unsupported_file"), 415
    raw = uploaded.read(current_app.config["MAX_IMAGE_SIZE"] + 1)
    if not raw:
        return jsonify(error="图片内容为空", code="empty_file"), 400
    if len(raw) > current_app.config["MAX_IMAGE_SIZE"]:
        return jsonify(error="单张图片不能超过 10 MB", code="file_too_large"), 413
    if not _matches_image_signature(raw, mime_type):
        return jsonify(error="图片内容与文件类型不匹配", code="invalid_image"), 415
    relative_dir = Path(str(request.current_user["id"]))
    absolute_dir = Path(current_app.config["UPLOAD_FOLDER"]) / relative_dir
    absolute_dir.mkdir(parents=True, exist_ok=True)
    stored_basename = f"{uuid.uuid4().hex}{IMAGE_TYPES[mime_type]}"
    relative_path = relative_dir / stored_basename
    (absolute_dir / stored_basename).write_bytes(raw)
    original_name = secure_filename(uploaded.filename) or f"image{IMAGE_TYPES[mime_type]}"
    db = get_db()
    cursor = db.execute(
        """
        INSERT INTO attachments(user_id, note_id, stored_name, original_name, mime_type, size)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (request.current_user["id"], note_id, relative_path.as_posix(), original_name, mime_type, len(raw)),
    )
    db.commit()
    attachment_id = cursor.lastrowid
    return jsonify(
        attachment={
            "id": attachment_id,
            "original_name": original_name,
            "mime_type": mime_type,
            "size": len(raw),
            "url": f"/api/attachments/{attachment_id}",
        }
    ), 201


@api.get("/attachments/<int:attachment_id>")
@login_required
def download_attachment(attachment_id: int):
    row = get_db().execute(
        "SELECT * FROM attachments WHERE id = ? AND user_id = ?",
        (attachment_id, request.current_user["id"]),
    ).fetchone()
    if not row:
        abort(404)
    _owned_note(row['note_id'])
    base = Path(current_app.config["UPLOAD_FOLDER"]).resolve()
    path = (base / row["stored_name"]).resolve()
    if base not in path.parents or not path.exists():
        abort(404)
    return send_file(path, mimetype=row["mime_type"], download_name=row["original_name"], max_age=3600)


@api.delete("/attachments/<int:attachment_id>")
@login_required
def delete_attachment(attachment_id: int):
    db = get_db()
    row = db.execute(
        "SELECT stored_name, note_id FROM attachments WHERE id = ? AND user_id = ?",
        (attachment_id, request.current_user["id"]),
    ).fetchone()
    if not row:
        return jsonify(error="附件不存在", code="not_found"), 404
    _owned_note(row['note_id'])
    db.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))
    db.commit()
    _remove_attachment_files([row])
    return jsonify(ok=True)


def _export_manifest(user_id: int) -> dict:
    db = get_db()
    groups = db.execute(
        "SELECT id, name, is_private, sort_order, created_at, updated_at FROM note_groups WHERE user_id = ? ORDER BY sort_order, id",
        (user_id,),
    ).fetchall()
    notes = db.execute(
        "SELECT * FROM notes WHERE user_id = ? ORDER BY created_at, id", (user_id,)
    ).fetchall()
    attachments = db.execute(
        "SELECT id, note_id, stored_name, original_name, mime_type, size, created_at FROM attachments WHERE user_id = ?",
        (user_id,),
    ).fetchall()
    return {
        "format": "mynote-backup",
        "version": 2 if any(row["is_private"] for row in [*groups, *notes]) else 1,
        "exported_at": utcnow(),
        "groups": [dict(row) for row in groups],
        "notes": [dict(row) for row in notes],
        "attachments": [dict(row) for row in attachments],
    }


@api.get("/export/json")
@login_required
def export_json():
    from .vault import require_private_export
    require_private_export(request.current_user)
    manifest = _export_manifest(request.current_user["id"])
    payload = json.dumps(manifest, ensure_ascii=False, indent=2)
    return Response(
        payload,
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=mynote-export.json"},
    )


def _export_password():
    from .security import SecurityError
    password = str((request.get_json(silent=True) or {}).get('password', ''))
    if password and not 8 <= len(password) <= 128:
        raise SecurityError('ZIP 密码长度需为 8–128 位', 'invalid_password')
    return password


def _zip_writer(output, password):
    archive = pyzipper.AESZipFile(output, 'w', compression=pyzipper.ZIP_DEFLATED)
    if password:
        archive.setpassword(password.encode('utf-8'))
        archive.setencryption(pyzipper.WZ_AES, nbits=256)
    return archive


@api.get("/export/markdown")
@api.post("/export/markdown")
@login_required
def export_markdown():
    from .vault import require_private_export, has_private_data
    from .security import SecurityError
    require_private_export(request.current_user)
    password = _export_password()
    if has_private_data(request.current_user['id']) and not password:
        raise SecurityError('包含账号密码的 ZIP 请设置解压密码', 'zip_password_required')
    db = get_db()
    rows = db.execute(
        "SELECT plain_text, is_private, updated_at FROM notes WHERE user_id = ? AND is_deleted = 0 ORDER BY updated_at DESC",
        (request.current_user["id"],),
    ).fetchall()
    output = io.BytesIO()
    used_names: set[str] = set()
    with _zip_writer(output, password) as archive:
        for index, row in enumerate(rows, start=1):
            first_line = next((line.strip() for line in row["plain_text"].splitlines() if line.strip()), "")
            base = f"note-{index}" if password else safe_filename_part(first_line, f"note-{index}")
            filename = f"{base}.md"
            suffix = 2
            while filename.lower() in used_names:
                filename = f"{base}-{suffix}.md"
                suffix += 1
            used_names.add(filename.lower())
            content = f"{row['plain_text']}\n"
            archive.writestr(("账号密码/" if row["is_private"] else "") + filename, content.encode("utf-8"))
    output.seek(0)
    return send_file(output, mimetype="application/zip", as_attachment=True, download_name="mynote-markdown.zip")


@api.get("/export/backup")
@api.post("/export/backup")
@login_required
def export_backup():
    from .vault import require_private_export, has_private_data
    from .security import SecurityError
    user_id = request.current_user["id"]
    require_private_export(request.current_user)
    password = _export_password()
    if has_private_data(request.current_user['id']) and not password:
        raise SecurityError('包含账号密码的 ZIP 请设置解压密码', 'zip_password_required')
    output = build_backup(user_id, password)
    return send_file(output, mimetype="application/zip", as_attachment=True, download_name="mynote-full-backup.zip")


def build_backup(user_id, password):
    manifest = _export_manifest(user_id)
    output = io.BytesIO()
    base = Path(current_app.config["UPLOAD_FOLDER"]).resolve()
    with _zip_writer(output, password) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
        # Fixed filenames avoid exposing note titles through the ZIP directory.
        for index, note in enumerate(manifest['notes'], start=1):
            if not note['is_deleted']:
                archive.writestr(f"markdown/{'账号密码/' if note['is_private'] else ''}note-{index}.md", (note['plain_text'] + '\n').encode('utf-8'))
        for item in manifest["attachments"]:
            path = (base / item["stored_name"]).resolve()
            if base in path.parents and path.exists():
                archive.write(str(path), f"attachments/{item['id']}/{safe_filename_part(item['original_name'], 'image')}")
    output.seek(0)
    return output


def _unique_group_name(db, user_id: int, desired: str, private=0) -> str:
    base = desired.strip()[:50] or "导入分组"
    candidate = base
    counter = 2
    while db.execute(
        "SELECT 1 FROM note_groups WHERE user_id = ? AND name = ? COLLATE NOCASE AND is_private = ?", (user_id, candidate, private)
    ).fetchone():
        suffix = f" ({counter})"
        candidate = f"{base[:50-len(suffix)]}{suffix}"
        counter += 1
    return candidate


def _import_manifest(manifest: dict, attachment_files: dict[str, bytes] | None = None) -> tuple[int, int]:
    if manifest.get("format") != "mynote-backup" or manifest.get("version") not in (1, 2):
        raise ValueError("不是受支持的 MyNote 备份格式")
    groups = manifest.get("groups")
    notes = manifest.get("notes")
    if not isinstance(groups, list) or not isinstance(notes, list) or len(notes) > 20_000:
        raise ValueError("备份内容无效或数量过多")
    db = get_db()
    user_id = request.current_user["id"]
    from .vault import clean_entry, require_vault
    vault_items = manifest.get('vault_entries', [])
    if not isinstance(vault_items, list) or len(vault_items) > 20000:
        raise ValueError('账号密码记录无效或数量过多')
    vault_items = [clean_entry(item) for item in vault_items]
    default_name = manifest.get('private_default_group_name', '未分组')
    if not isinstance(default_name, str) or not 1 <= len(default_name.strip()) <= 50:
        raise ValueError('默认分组名称无效')
    default_name = default_name.strip()
    for item in [*groups, *notes]:
        if isinstance(item, dict) and item.get('is_private', 0) not in (False, True, 0, 1):
            raise ValueError('便签区域标记无效')
    if default_name != '未分组' or vault_items or any(isinstance(item, dict) and item.get('is_private') for item in [*groups, *notes]):
        require_vault(request.current_user)
    for item in vault_items:
        text = '\n'.join([item['title'], '账号：' + item['username'], '密码：' + item['password'],
                          '网址：' + item['url'], '备注：' + item['notes']])
        notes = [*notes, {'is_private': 1, 'content_html': plain_to_html(text)}]
    group_map: dict[int, int] = {}
    note_map: dict[int, int] = {}
    group_spaces = {}
    try:
        for item in groups:
            if not isinstance(item, dict):
                continue
            private = int(bool(item.get("is_private")))
            name = _unique_group_name(db, user_id, str(item.get("name", "导入分组")), private)
            cursor = db.execute(
                "INSERT INTO note_groups(user_id, name, sort_order, is_private) VALUES (?, ?, ?, ?)",
                (user_id, name, int(item.get("sort_order", 0)), private),
            )
            if isinstance(item.get("id"), int):
                group_map[item["id"]] = cursor.lastrowid
                group_spaces[item["id"]] = private
        legacy_default_id = None
        if 'private_default_group_name' in manifest and (default_name != '未分组' or any(isinstance(item, dict) and item.get('is_private') and item.get('group_id') is None for item in notes)):
            # Old exports represented this named folder with group_id=NULL.
            # Materialize it without moving any existing destination notes.
            name = _unique_group_name(db, user_id, default_name, 1)
            legacy_default_id = db.execute('INSERT INTO note_groups(user_id, name, is_private, sort_order) VALUES (?, ?, 1, -1)', (user_id, name)).lastrowid
        now = utcnow()
        for item in notes:
            if not isinstance(item, dict):
                continue
            private = int(bool(item.get('is_private')))
            if item.get('group_id') in group_spaces and group_spaces[item['group_id']] != private:
                raise ValueError('便签与分组不在同一区域')
            content = sanitize_html(str(item.get("content_html", "")))
            legacy_title = str(item.get("title", "")).strip()
            if legacy_title:
                content = f"<p><strong>{html.escape(legacy_title)}</strong></p>{content}"
            cursor = db.execute(
                """
                INSERT INTO notes(
                    user_id, group_id, title, content_html, plain_text, is_pinned,
                    is_deleted, deleted_at, created_at, updated_at, is_private
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    legacy_default_id if private and item.get("group_id") is None and legacy_default_id else group_map.get(item.get("group_id")),
                    "",
                    content,
                    html_to_text(content),
                    1 if item.get("is_pinned") else 0,
                    1 if item.get("is_deleted") else 0,
                    item.get("deleted_at") if item.get("is_deleted") else None,
                    item.get("created_at") or now,
                    item.get("updated_at") or now,
                    private,
                ),
            )
            if isinstance(item.get("id"), int):
                note_map[item["id"]] = cursor.lastrowid

        if attachment_files:
            uploaded_root = Path(current_app.config["UPLOAD_FOLDER"])
            user_dir = uploaded_root / str(user_id)
            user_dir.mkdir(parents=True, exist_ok=True)
            for item in manifest.get("attachments", []):
                if not isinstance(item, dict) or item.get("note_id") not in note_map:
                    continue
                old_id = item.get("id")
                matching_key = next((key for key in attachment_files if key.startswith(f"attachments/{old_id}/")), None)
                if not matching_key:
                    continue
                raw = attachment_files[matching_key]
                mime_type = str(item.get("mime_type", ""))
                if mime_type not in IMAGE_TYPES or len(raw) > current_app.config["MAX_IMAGE_SIZE"]:
                    continue
                stored_basename = f"{uuid.uuid4().hex}{IMAGE_TYPES[mime_type]}"
                relative = Path(str(user_id)) / stored_basename
                (user_dir / stored_basename).write_bytes(raw)
                new_attachment = db.execute(
                    """
                    INSERT INTO attachments(user_id, note_id, stored_name, original_name, mime_type, size)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id, note_map[item["note_id"]], relative.as_posix(),
                        safe_filename_part(str(item.get("original_name", "image")), "image"),
                        mime_type, len(raw),
                    ),
                ).lastrowid
                old_url = f"/api/attachments/{old_id}"
                new_url = f"/api/attachments/{new_attachment}"
                db.execute(
                    "UPDATE notes SET content_html = replace(content_html, ?, ?) WHERE id = ?",
                    (old_url, new_url, note_map[item["note_id"]]),
                )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(group_map) + int(legacy_default_id is not None), len(note_map)


@api.post("/import")
@login_required
def import_notes():
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify(error="请选择导入文件", code="file_required"), 400
    suffix = Path(uploaded.filename).suffix.lower()
    raw = uploaded.read(32 * 1024 * 1024 + 1)
    if len(raw) > 32 * 1024 * 1024:
        return jsonify(error="导入文件不能超过 32 MB", code="file_too_large"), 413
    vault_count = 0
    try:
        if suffix == ".json":
            manifest = json.loads(raw.decode("utf-8-sig"))
            group_count, note_count = _import_manifest(manifest)
            vault_count = len(manifest.get('vault_entries', [])) + sum(bool(item.get('is_private')) for item in manifest['notes'] if isinstance(item, dict))
        elif suffix == ".zip":
            with pyzipper.AESZipFile(io.BytesIO(raw)) as archive:
                password = request.form.get('password', '')
                if len(password) > 128:
                    raise ValueError('ZIP 密码过长')
                if password:
                    archive.setpassword(password.encode('utf-8'))
                members = archive.infolist()
                if len(members) > 10_000 or sum(item.file_size for item in members) > 200 * 1024 * 1024:
                    raise ValueError("备份压缩包内容过多")
                safe_members = {}
                for item in members:
                    path = PurePosixPath(item.filename)
                    if path.is_absolute() or ".." in path.parts:
                        raise ValueError("备份压缩包包含不安全路径")
                    if not item.is_dir():
                        safe_members[item.filename] = archive.read(item)
                if "manifest.json" not in safe_members:
                    raise ValueError("备份中缺少 manifest.json")
                manifest = json.loads(safe_members["manifest.json"].decode("utf-8-sig"))
                group_count, note_count = _import_manifest(manifest, safe_members)
                vault_count = len(manifest.get('vault_entries', [])) + sum(bool(item.get('is_private')) for item in manifest['notes'] if isinstance(item, dict))
        elif suffix in {".txt", ".md", ".markdown"}:
            text = raw.decode("utf-8-sig")
            if suffix in {".md", ".markdown"}:
                content = sanitize_html(markdown.markdown(text, extensions=["extra", "sane_lists"]))
            else:
                content = plain_to_html(text)
            now = utcnow()
            db = get_db()
            db.execute(
                """
                INSERT INTO notes(user_id, title, content_html, plain_text, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (request.current_user["id"], "", content, html_to_text(content), now, now),
            )
            db.commit()
            group_count, note_count = 0, 1
        else:
            return jsonify(error="仅支持 TXT、Markdown、JSON 或 MyNote ZIP 备份", code="unsupported_file"), 415
    except RuntimeError:
        return jsonify(error='请输入正确的 ZIP 解压密码', code='zip_password_required'), 400
    except (UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile, pyzipper.BadZipFile, ValueError, NotImplementedError) as exc:
        return jsonify(error=f"导入失败：{exc}", code="invalid_import"), 400
    return jsonify(ok=True, groups=group_count, notes=note_count, vault_entries=vault_count)
