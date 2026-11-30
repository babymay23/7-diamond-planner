import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

from authlib.integrations.flask_client import OAuth
from flask import Flask, Response, jsonify, redirect, request, session, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("DATABASE_URL") or os.environ.get("RENDER")),
)
PLANNER_DATABASE = Path(os.environ.get("SEVEN_DIAMOND_DATABASE", Path(__file__).with_name("shared_planner.sqlite3")))
DATABASE_URL = os.environ.get("DATABASE_URL")
BACKUP_PLANNER_DATABASE = Path(os.environ.get("SEVEN_DIAMOND_BACKUP_DATABASE", Path(__file__).with_name("shared_planner.backup.sqlite3")))
BACKUP_DATABASE_URL = os.environ.get("BACKUP_DATABASE_URL")
ADMIN_PASSCODE = os.environ.get("ADMIN_PASSCODE")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET")
GOOGLE_LOGIN_CONFIGURED = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
LEGACY_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
TASKS_DAY = "Tasks"
PLANNER_COLLECTIONS = ("schedule", "tasks")
PROFILE_USERNAME_PATTERN = re.compile(r"[\w.-]{2,24}", re.UNICODE)
SCHEDULE_IMAGE_MAX_LENGTH = 2_000_000
_last_backup_revision = None

oauth = OAuth(app)
google = oauth.register(
    name="google",
    client_id=GOOGLE_CLIENT_ID,
    client_secret=GOOGLE_CLIENT_SECRET,
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)


def connect_planner_database(backup=False):
    database_url = BACKUP_DATABASE_URL if backup else DATABASE_URL
    database_path = BACKUP_PLANNER_DATABASE if backup else PLANNER_DATABASE
    if database_url:
        import psycopg

        return psycopg.connect(database_url, connect_timeout=10)
    return sqlite3.connect(database_path, timeout=10)


def execute_planner_query(connection, query, parameters=()):
    if not isinstance(connection, sqlite3.Connection):
        query = query.replace("?", "%s")
    return connection.execute(query, parameters)


def initialize_planner_database(backup=False):
    connection = connect_planner_database(backup)
    try:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS planner_entries (
                id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                collection TEXT NOT NULL,
                title TEXT NOT NULL,
                time TEXT NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0,
                image_data TEXT NOT NULL DEFAULT ''
            )"""
        )
        if isinstance(connection, sqlite3.Connection):
            entry_columns = {row[1] for row in connection.execute("PRAGMA table_info(planner_entries)")}
        else:
            entry_columns = {
                row[0]
                for row in connection.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'planner_entries' AND column_name = 'image_data'"
                ).fetchall()
            }
        if "image_data" not in entry_columns:
            connection.execute(
                "ALTER TABLE planner_entries ADD COLUMN image_data TEXT NOT NULL DEFAULT ''"
            )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS planner_revision (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                revision INTEGER NOT NULL
            )"""
        )
        today = datetime.now().date()
        migrated_entries = 0
        for weekday_index, weekday in enumerate(LEGACY_WEEKDAYS):
            target_date = (today + timedelta(days=(weekday_index - today.weekday()) % 7)).isoformat()
            migrated_entries += execute_planner_query(
                connection,
                "UPDATE planner_entries SET day = ? WHERE day = ? AND collection = 'schedule'",
                (target_date, weekday),
            ).rowcount
            migrated_entries += execute_planner_query(
                connection,
                "UPDATE planner_entries SET day = ? WHERE day = ? AND collection = 'tasks'",
                (TASKS_DAY, weekday),
            ).rowcount
        if migrated_entries:
            connection.execute(
                "UPDATE planner_revision SET revision = revision + 1 WHERE id = 1"
            )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS planner_profiles (
                profile_id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                avatar_data TEXT NOT NULL DEFAULT '',
                bio TEXT NOT NULL DEFAULT '',
                updated_at DOUBLE PRECISION NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS planner_google_accounts (
                google_sub TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                profile_id TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS planner_chat_messages (
                id TEXT PRIMARY KEY,
                sender_profile_id TEXT NOT NULL,
                sender_name TEXT NOT NULL,
                recipient_profile_id TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS planner_presence (
                profile_id TEXT PRIMARY KEY,
                last_seen DOUBLE PRECISION NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS planner_score_events (
                id TEXT PRIMARY KEY,
                person_key TEXT NOT NULL,
                person_name TEXT NOT NULL,
                points_delta INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS planner_people (
                person_key TEXT PRIMARY KEY,
                name_key TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                access_code_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                access_version INTEGER NOT NULL DEFAULT 1,
                created_at DOUBLE PRECISION NOT NULL
            )"""
        )
        if isinstance(connection, sqlite3.Connection):
            person_columns = {row[1] for row in connection.execute("PRAGMA table_info(planner_people)")}
        else:
            person_columns = {
                row[0]
                for row in connection.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'planner_people' AND column_name = 'access_version'"
                ).fetchall()
            }
        if "access_version" not in person_columns:
            connection.execute(
                "ALTER TABLE planner_people ADD COLUMN access_version INTEGER NOT NULL DEFAULT 1"
            )
        connection.execute(
            "INSERT INTO planner_revision (id, revision) VALUES (1, 0) ON CONFLICT (id) DO NOTHING"
        )
        connection.commit()
    finally:
        connection.close()


def read_google_account(google_sub, email, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        row = execute_planner_query(
            connection,
            """SELECT google_sub, email, profile_id, display_name, created_at
               FROM planner_google_accounts
               WHERE google_sub = ? OR email = ?
               ORDER BY CASE WHEN google_sub = ? THEN 0 ELSE 1 END
               LIMIT 1""",
            (google_sub, email, google_sub),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        return None
    return {
        "googleSub": row[0],
        "email": row[1],
        "profileId": row[2],
        "displayName": row[3],
        "createdAt": row[4],
    }


def save_google_account(account, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        database_url = BACKUP_DATABASE_URL if backup else DATABASE_URL
        connection.execute("BEGIN" if database_url else "BEGIN IMMEDIATE")
        execute_planner_query(
            connection,
            """INSERT INTO planner_google_accounts
               (google_sub, email, profile_id, display_name, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(google_sub) DO UPDATE SET
                   email=excluded.email, display_name=excluded.display_name""",
            (
                account["googleSub"],
                account["email"],
                account["profileId"],
                account["displayName"],
                account["createdAt"],
            ),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def ensure_google_account(google_sub, email, display_name):
    account = None
    for backup in (False, True):
        stored_account = read_google_account(google_sub, email, backup=backup)
        if stored_account is None:
            continue
        if stored_account["googleSub"] != google_sub:
            raise ValueError("This email is already linked to a different Google account.")
        if account is None or not backup:
            account = stored_account

    now = time.time()
    if account is None:
        account = {
            "googleSub": google_sub,
            "email": email,
            "profileId": secrets.token_urlsafe(24),
            "displayName": display_name,
            "createdAt": now,
        }
    else:
        account = {**account, "email": email, "displayName": display_name}

    for backup in (True, False):
        save_google_account(account, backup=backup)

    profile = read_profile_record(account["profileId"])
    if profile is None:
        profile = read_profile_record(account["profileId"], backup=True)
    if profile is None:
        username = re.sub(r"[^A-Za-z0-9_.-]", "", display_name).lower()[:24]
        if len(username) < 2:
            username = re.sub(r"[^A-Za-z0-9_.-]", "", email.split("@", 1)[0]).lower()[:24]
        if len(username) < 2:
            username = f"member{secrets.token_hex(3)}"
        profile = {
            "profileId": account["profileId"],
            "username": username,
            "avatarData": "",
            "bio": "",
            "updatedAt": now,
        }
    for backup in (True, False):
        apply_profile_change(profile, backup=backup)
    return account


def read_profile_records(backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        rows = execute_planner_query(
            connection,
            "SELECT profile_id, username, avatar_data, bio, updated_at FROM planner_profiles",
        ).fetchall()
    finally:
        connection.close()
    return [
        {"profileId": row[0], "username": row[1], "avatarData": row[2], "bio": row[3], "updatedAt": row[4]}
        for row in rows
    ]


def read_score_events(backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        rows = execute_planner_query(
            connection,
            """SELECT id, person_key, person_name, points_delta, reason, created_at
               FROM planner_score_events ORDER BY created_at DESC""",
        ).fetchall()
    finally:
        connection.close()
    return [
        {
            "id": row[0],
            "personKey": row[1],
            "personName": row[2],
            "pointsDelta": row[3],
            "reason": row[4],
            "createdAt": row[5],
        }
        for row in rows
    ]


def hash_access_code(access_code):
    return hmac.new(
        app.secret_key.encode("utf-8"),
        access_code.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def normalize_person_name(name):
    display_name = " ".join(name.split())
    return display_name, display_name.casefold()


def read_people(backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        rows = execute_planner_query(
            connection,
            """SELECT person_key, name_key, display_name, access_code_hash,
                      is_admin, is_active, access_version, created_at
               FROM planner_people ORDER BY LOWER(display_name)""",
        ).fetchall()
    finally:
        connection.close()
    return [
        {
            "personKey": row[0],
            "nameKey": row[1],
            "displayName": row[2],
            "accessCodeHash": row[3],
            "isAdmin": bool(row[4]),
            "isActive": bool(row[5]),
            "accessVersion": row[6],
            "createdAt": row[7],
        }
        for row in rows
    ]


def read_person(person_key, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        row = execute_planner_query(
            connection,
            """SELECT person_key, name_key, display_name, access_code_hash,
                      is_admin, is_active, access_version, created_at
               FROM planner_people WHERE person_key = ?""",
            (person_key,),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        return None
    return {
        "personKey": row[0],
        "nameKey": row[1],
        "displayName": row[2],
        "accessCodeHash": row[3],
        "isAdmin": bool(row[4]),
        "isActive": bool(row[5]),
        "accessVersion": row[6],
        "createdAt": row[7],
    }


def apply_person_change(person, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        database_url = BACKUP_DATABASE_URL if backup else DATABASE_URL
        connection.execute("BEGIN" if database_url else "BEGIN IMMEDIATE")
        execute_planner_query(
            connection,
            """INSERT INTO planner_people
               (person_key, name_key, display_name, access_code_hash, is_admin, is_active, access_version, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(person_key) DO UPDATE SET name_key=excluded.name_key,
                   display_name=excluded.display_name, access_code_hash=excluded.access_code_hash,
                   is_admin=excluded.is_admin, is_active=excluded.is_active,
                   access_version=excluded.access_version""",
            (
                person["personKey"],
                person["nameKey"],
                person["displayName"],
                person["accessCodeHash"],
                int(person["isAdmin"]),
                int(person["isActive"]),
                person["accessVersion"],
                person["createdAt"],
            ),
        )
        execute_planner_query(
            connection,
            "UPDATE planner_revision SET revision = revision + 1 WHERE id = 1",
        )
        revision = execute_planner_query(
            connection,
            "SELECT revision FROM planner_revision WHERE id = 1",
        ).fetchone()[0]
        connection.commit()
        return revision
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def read_scoreboard(backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        scores = execute_planner_query(
            connection,
            """SELECT person_key, MAX(person_name), SUM(points_delta)
               FROM planner_score_events GROUP BY person_key
               ORDER BY SUM(points_delta) DESC, LOWER(MAX(person_name))""",
        ).fetchall()
        events = execute_planner_query(
            connection,
            """SELECT id, person_key, person_name, points_delta, reason, created_at
               FROM planner_score_events ORDER BY created_at DESC LIMIT 100""",
        ).fetchall()
        revision = execute_planner_query(
            connection,
            "SELECT revision FROM planner_revision WHERE id = 1",
        ).fetchone()[0]
    finally:
        connection.close()
    return {
        "scores": [{"personKey": row[0], "personName": row[1], "points": row[2]} for row in scores],
        "events": [
            {
                "id": row[0],
                "personKey": row[1],
                "personName": row[2],
                "pointsDelta": row[3],
                "reason": row[4],
                "createdAt": row[5],
            }
            for row in events
        ],
        "revision": revision,
    }


def read_public_leaderboard(backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        scores = execute_planner_query(
            connection,
            """SELECT p.person_key, p.display_name, COALESCE(SUM(e.points_delta), 0)
               FROM planner_people p
               LEFT JOIN planner_score_events e ON e.person_key = p.person_key
               WHERE p.is_active = 1
               GROUP BY p.person_key, p.display_name
               ORDER BY COALESCE(SUM(e.points_delta), 0) DESC, LOWER(p.display_name)""",
        ).fetchall()
        revision = execute_planner_query(
            connection,
            "SELECT revision FROM planner_revision WHERE id = 1",
        ).fetchone()[0]
    finally:
        connection.close()
    return {
        "scores": [{"personName": row[1], "points": row[2]} for row in scores],
        "revision": revision,
    }


def apply_score_event(event, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        database_url = BACKUP_DATABASE_URL if backup else DATABASE_URL
        connection.execute("BEGIN" if database_url else "BEGIN IMMEDIATE")
        execute_planner_query(
            connection,
            """INSERT INTO planner_score_events
               (id, person_key, person_name, points_delta, reason, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                event["id"],
                event["personKey"],
                event["personName"],
                event["pointsDelta"],
                event["reason"],
                event["createdAt"],
            ),
        )
        execute_planner_query(
            connection,
            "UPDATE planner_revision SET revision = revision + 1 WHERE id = 1",
        )
        revision = execute_planner_query(
            connection,
            "SELECT revision FROM planner_revision WHERE id = 1",
        ).fetchone()[0]
        connection.commit()
        return revision
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def read_profile_record(profile_id, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        row = execute_planner_query(
            connection,
            "SELECT profile_id, username, avatar_data, bio, updated_at FROM planner_profiles WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        return None
    return {"profileId": row[0], "username": row[1], "avatarData": row[2], "bio": row[3], "updatedAt": row[4]}


def apply_profile_change(profile, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        database_url = BACKUP_DATABASE_URL if backup else DATABASE_URL
        connection.execute("BEGIN" if database_url else "BEGIN IMMEDIATE")
        execute_planner_query(
            connection,
            """INSERT INTO planner_profiles (profile_id, username, avatar_data, bio, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(profile_id) DO UPDATE SET username=excluded.username,
                   avatar_data=excluded.avatar_data, bio=excluded.bio, updated_at=excluded.updated_at""",
            (profile["profileId"], profile["username"], profile["avatarData"], profile["bio"], profile["updatedAt"]),
        )
        execute_planner_query(
            connection,
            "UPDATE planner_revision SET revision = revision + 1 WHERE id = 1",
        )
        revision = execute_planner_query(
            connection,
            "SELECT revision FROM planner_revision WHERE id = 1",
        ).fetchone()[0]
        connection.commit()
        return revision
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def read_chat_people(backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        rows = execute_planner_query(
            connection,
            """SELECT profiles.profile_id, profiles.username
               FROM planner_profiles AS profiles
               JOIN planner_google_accounts AS accounts ON accounts.profile_id = profiles.profile_id
               ORDER BY LOWER(profiles.username)""",
        ).fetchall()
    finally:
        connection.close()
    return [{"profileId": row[0], "username": row[1]} for row in rows]


def read_chat_messages(profile_id, recipient_profile_id=None, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        if recipient_profile_id is None:
            rows = execute_planner_query(
                connection,
                """SELECT id, sender_profile_id, sender_name, recipient_profile_id, body, created_at
                   FROM planner_chat_messages
                   WHERE recipient_profile_id = ''
                   ORDER BY created_at DESC LIMIT 100""",
            ).fetchall()
        else:
            rows = execute_planner_query(
                connection,
                """SELECT id, sender_profile_id, sender_name, recipient_profile_id, body, created_at
                   FROM planner_chat_messages
                   WHERE (sender_profile_id = ? AND recipient_profile_id = ?)
                      OR (sender_profile_id = ? AND recipient_profile_id = ?)
                   ORDER BY created_at DESC LIMIT 100""",
                (profile_id, recipient_profile_id, recipient_profile_id, profile_id),
            ).fetchall()
    finally:
        connection.close()
    return [
        {
            "id": row[0],
            "senderProfileId": row[1],
            "senderName": row[2],
            "recipientProfileId": row[3],
            "body": row[4],
            "createdAt": row[5],
        }
        for row in reversed(rows)
    ]


def apply_chat_message(message, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        execute_planner_query(
            connection,
            """INSERT INTO planner_chat_messages
               (id, sender_profile_id, sender_name, recipient_profile_id, body, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                message["id"],
                message["senderProfileId"],
                message["senderName"],
                message["recipientProfileId"],
                message["body"],
                message["createdAt"],
            ),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def read_planner_snapshot(backup=False):
    initialize_planner_database(backup)
    state = {}
    connection = connect_planner_database(backup)
    try:
        rows = execute_planner_query(
            connection,
            "SELECT id, day, collection, title, time, completed, image_data FROM planner_entries"
        ).fetchall()
        revision = execute_planner_query(
            connection,
            "SELECT revision FROM planner_revision WHERE id = 1"
        ).fetchone()[0]
    finally:
        connection.close()

    for entry_id, day, collection, title, time, completed, image_data in rows:
        entry = {"id": entry_id, "title": title, "time": time}
        if image_data:
            entry["imageData"] = image_data
        if collection == "tasks":
            entry["completed"] = bool(completed)
        state.setdefault(day, {name: [] for name in PLANNER_COLLECTIONS})
        state[day][collection].append(entry)

    return state, revision


def restore_primary_snapshot(state, revision):
    profiles = read_profile_records(backup=True)
    score_events = read_score_events(backup=True)
    people = read_people(backup=True)
    initialize_planner_database()
    connection = connect_planner_database()
    try:
        connection.execute("BEGIN" if DATABASE_URL else "BEGIN IMMEDIATE")
        execute_planner_query(connection, "DELETE FROM planner_entries")
        execute_planner_query(connection, "DELETE FROM planner_profiles")
        execute_planner_query(connection, "DELETE FROM planner_presence")
        execute_planner_query(connection, "DELETE FROM planner_score_events")
        execute_planner_query(connection, "DELETE FROM planner_people")
        for day in state:
            for collection in PLANNER_COLLECTIONS:
                for item in state[day][collection]:
                    completed = int(collection == "tasks" and item.get("completed") is True)
                    execute_planner_query(
                        connection,
                        """INSERT INTO planner_entries
                           (id, day, collection, title, time, completed, image_data)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (item["id"], day, collection, item["title"], item["time"], completed, item.get("imageData", "")),
                    )
        for profile in profiles:
            execute_planner_query(
                connection,
                """INSERT INTO planner_profiles (profile_id, username, avatar_data, bio, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (profile["profileId"], profile["username"], profile["avatarData"], profile["bio"], profile["updatedAt"]),
            )
        for event in score_events:
            execute_planner_query(
                connection,
                """INSERT INTO planner_score_events
                   (id, person_key, person_name, points_delta, reason, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (event["id"], event["personKey"], event["personName"], event["pointsDelta"], event["reason"], event["createdAt"]),
            )
        for person in people:
            execute_planner_query(
                connection,
                """INSERT INTO planner_people
                   (person_key, name_key, display_name, access_code_hash, is_admin, is_active, access_version, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    person["personKey"],
                    person["nameKey"],
                    person["displayName"],
                    person["accessCodeHash"],
                    int(person["isAdmin"]),
                    int(person["isActive"]),
                    person["accessVersion"],
                    person["createdAt"],
                ),
            )
        execute_planner_query(
            connection,
            "UPDATE planner_revision SET revision = ? WHERE id = 1",
            (revision,),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.get("/api/planner")
def get_shared_planner():
    global _last_backup_revision
    try:
        state, revision = read_planner_snapshot()
    except Exception:
        app.logger.exception("Primary planner database is unavailable; reading backup")
        try:
            state, revision = read_planner_snapshot(backup=True)
            _last_backup_revision = revision
            try:
                restore_primary_snapshot(state, revision)
            except Exception:
                app.logger.exception("Could not restore the primary planner database")
            return jsonify(state=state, revision=revision, source="backup")
        except Exception:
            app.logger.exception("Primary and backup planner databases are unavailable")
            return jsonify(error="The shared schedule is temporarily unavailable."), 503

    if _last_backup_revision is None:
        try:
            _, _last_backup_revision = read_planner_snapshot(backup=True)
        except Exception:
            app.logger.exception("Could not read the planner backup revision")
            _last_backup_revision = -1

    if revision < _last_backup_revision:
        try:
            state, revision = read_planner_snapshot(backup=True)
            restore_primary_snapshot(state, revision)
            app.logger.warning("Restored the primary planner from its backup")
        except Exception:
            app.logger.exception("Could not restore the primary planner from its backup")
            return jsonify(state=state, revision=revision, source="backup"), 200

    return jsonify(state=state, revision=revision)


def apply_planner_change(change, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        database_url = BACKUP_DATABASE_URL if backup else DATABASE_URL
        connection.execute("BEGIN" if database_url else "BEGIN IMMEDIATE")
        action = change["action"]
        day = change["day"]
        collection = change["collection"]
        if action == "upsert":
            item = change["item"]
            completed = int(collection == "tasks" and item.get("completed") is True)
            execute_planner_query(
                connection,
                """INSERT INTO planner_entries
                   (id, day, collection, title, time, completed, image_data)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET day=excluded.day,
                       collection=excluded.collection, title=excluded.title,
                       time=excluded.time, completed=excluded.completed,
                       image_data=excluded.image_data""",
                (item["id"], day, collection, item["title"], item["time"], completed, item.get("imageData", "")),
            )
            execute_planner_query(
                connection,
                "UPDATE planner_revision SET revision = revision + 1 WHERE id = 1",
            )
        else:
            deleted = execute_planner_query(
                connection,
                "DELETE FROM planner_entries WHERE id = ? AND day = ? AND collection = ?",
                (change["itemId"], day, collection),
            ).rowcount
            if deleted:
                execute_planner_query(
                    connection,
                    "UPDATE planner_revision SET revision = revision + 1 WHERE id = 1",
                )

        revision = execute_planner_query(
            connection,
            "SELECT revision FROM planner_revision WHERE id = 1",
        ).fetchone()[0]
        connection.commit()
        return revision
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.post("/api/planner/change")
def change_shared_planner():
    global _last_backup_revision
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="A JSON change is required."), 400

    action = payload.get("action")
    day = payload.get("day")
    collection = payload.get("collection")
    valid_day = day == TASKS_DAY if collection == "tasks" else False
    if collection == "schedule" and isinstance(day, str):
        try:
            valid_day = datetime.strptime(day, "%Y-%m-%d").date().isoformat() == day
        except ValueError:
            valid_day = False
    if not valid_day or collection not in PLANNER_COLLECTIONS:
        return jsonify(error="Choose a calendar date or the to-do list."), 400
    if action not in ("upsert", "remove"):
        return jsonify(error="Unknown planner change."), 400

    if action == "upsert":
        item = payload.get("item")
        if not isinstance(item, dict):
            return jsonify(error="A planner item is required."), 400
        entry_id = item.get("id")
        title = item.get("title")
        time = item.get("time")
        image_data = item.get("imageData", "")
        if not isinstance(entry_id, str) or not entry_id or len(entry_id) > 100:
            return jsonify(error="Invalid planner item ID."), 400
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 90:
            return jsonify(error="Enter a title up to 90 characters."), 400
        if not isinstance(time, str):
            return jsonify(error="Choose a valid time."), 400
        if collection == "schedule":
            try:
                datetime.strptime(time, "%H:%M")
            except ValueError:
                return jsonify(error="Choose a valid time."), 400
        elif time:
            try:
                datetime.strptime(time, "%H:%M")
            except ValueError:
                return jsonify(error="Choose a valid optional task time."), 400
        if not isinstance(image_data, str) or len(image_data) > SCHEDULE_IMAGE_MAX_LENGTH:
            return jsonify(error="Schedule images must be smaller than 1.5 MB after resizing."), 400
        if image_data and not image_data.startswith(
            ("data:image/jpeg;base64,", "data:image/png;base64,", "data:image/webp;base64,")
        ):
            return jsonify(error="Use a JPEG, PNG, or WebP schedule image."), 400
        change = {**payload, "item": {**item, "title": title.strip(), "imageData": image_data}}
    else:
        entry_id = payload.get("itemId")
        if not isinstance(entry_id, str) or not entry_id:
            return jsonify(error="A planner item ID is required."), 400
        change = payload

    if DATABASE_URL and not BACKUP_DATABASE_URL:
        return jsonify(error="Configure BACKUP_DATABASE_URL before editing the shared schedule."), 503

    try:
        _last_backup_revision = apply_planner_change(change, backup=True)
    except Exception:
        app.logger.exception("Planner backup update failed")
        return jsonify(error="The backup could not be updated; the change was not accepted."), 503

    try:
        revision = apply_planner_change(change)
    except Exception:
        app.logger.exception("Backup updated, but primary failed; it will be restored from backup")
        return jsonify(revision=_last_backup_revision, source="backup"), 200

    return jsonify(revision=revision, backupRevision=_last_backup_revision)


@app.get("/api/leaderboard")
def public_leaderboard():
    try:
        primary = read_public_leaderboard()
        try:
            backup = read_public_leaderboard(backup=True)
        except Exception:
            app.logger.exception("Could not read the backup public leaderboard")
            return jsonify(primary)
        if backup["revision"] > primary["revision"]:
            backup["source"] = "backup"
            return jsonify(backup)
        return jsonify(primary)
    except Exception:
        app.logger.exception("Could not read the primary public leaderboard; trying backup")
        try:
            leaderboard = read_public_leaderboard(backup=True)
            leaderboard["source"] = "backup"
            return jsonify(leaderboard)
        except Exception:
            app.logger.exception("Primary and backup public leaderboards are unavailable")
            return jsonify(error="The public leaderboard is temporarily unavailable."), 503


def admin_required():
    if session.get("is_admin") is not True:
        return False
    if session.get("bootstrap_admin") is True:
        return True
    person_key = session.get("person_key")
    if not isinstance(person_key, str):
        return False
    try:
        person = read_person(person_key)
    except Exception:
        app.logger.exception("Could not verify admin membership")
        return False
    if (
        person is None
        or not person["isActive"]
        or not person["isAdmin"]
        or session.get("access_version") != person["accessVersion"]
    ):
        for key in ("is_admin", "bootstrap_admin", "person_key", "display_name", "access_version"):
            session.pop(key, None)
        return False
    return True


@app.after_request
def prevent_admin_api_caching(response):
    if (
        request.path.startswith("/api/")
        or request.path.startswith("/auth/")
    ):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/admin/session")
def get_admin_session():
    try:
        configured = bool(ADMIN_PASSCODE) or any(
            person["isAdmin"] and person["isActive"] for person in read_people()
        )
    except Exception:
        app.logger.exception("Could not check whether admin access is configured")
        return jsonify(error="Admin access is temporarily unavailable."), 503
    return jsonify(
        configured=configured,
        authenticated=admin_required(),
        personName=session.get("display_name", ""),
    )


@app.post("/api/access/login")
def login_access_code():
    payload = request.get_json(silent=True)
    access_code = payload.get("accessCode") if isinstance(payload, dict) else None
    if not isinstance(access_code, str) or not access_code.strip() or len(access_code) > 256:
        return jsonify(error="Enter a valid access code."), 400
    access_code = access_code.strip()
    if ADMIN_PASSCODE and hmac.compare_digest(access_code, ADMIN_PASSCODE):
        try:
            if any(person["isAdmin"] and person["isActive"] for person in read_people()):
                return jsonify(error="The owner setup code is disabled. Use your named admin access code."), 401
        except Exception:
            app.logger.exception("Could not verify whether owner setup access is still available")
            return jsonify(error="Access-code sign-in is temporarily unavailable."), 503
        for key in ("is_admin", "bootstrap_admin", "person_key", "display_name", "access_version"):
            session.pop(key, None)
        session["is_admin"] = True
        session["bootstrap_admin"] = True
        session["display_name"] = "Site administrator"
        session.permanent = True
        return jsonify(authenticated=True, isAdmin=True, personName="Site administrator")
    try:
        initialize_planner_database()
        connection = connect_planner_database()
        try:
            row = execute_planner_query(
                connection,
                """SELECT person_key, display_name, is_admin, access_version
                   FROM planner_people
                   WHERE access_code_hash = ? AND is_active = 1""",
                (hash_access_code(access_code),),
            ).fetchone()
        finally:
            connection.close()
    except Exception:
        app.logger.exception("Could not verify access code")
        return jsonify(error="Access-code sign-in is temporarily unavailable."), 503
    if row is None:
        return jsonify(error="That access code is not valid or has been disabled."), 401
    for key in ("is_admin", "bootstrap_admin", "person_key", "display_name", "access_version"):
        session.pop(key, None)
    session["person_key"] = row[0]
    session["display_name"] = row[1]
    session["is_admin"] = bool(row[2])
    session["access_version"] = row[3]
    session.permanent = True
    return jsonify(authenticated=True, isAdmin=bool(row[2]), personName=row[1])


@app.post("/api/access/logout")
def logout_access_code():
    for key in ("is_admin", "bootstrap_admin", "person_key", "display_name", "access_version"):
        session.pop(key, None)
    return jsonify(authenticated=False)


@app.get("/health")
def health_check():
    return jsonify(status="ok")


def register_person(person, backup=False):
    initialize_planner_database(backup)
    connection = connect_planner_database(backup)
    try:
        database_url = BACKUP_DATABASE_URL if backup else DATABASE_URL
        connection.execute("BEGIN" if database_url else "BEGIN IMMEDIATE")
        execute_planner_query(
            connection,
            "UPDATE planner_score_events SET person_key = ? WHERE person_key = ?",
            (person["personKey"], person["nameKey"]),
        )
        execute_planner_query(
            connection,
            """INSERT INTO planner_people
               (person_key, name_key, display_name, access_code_hash, is_admin, is_active, access_version, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                person["personKey"],
                person["nameKey"],
                person["displayName"],
                person["accessCodeHash"],
                int(person["isAdmin"]),
                1,
                person["accessVersion"],
                person["createdAt"],
            ),
        )
        execute_planner_query(
            connection,
            "UPDATE planner_revision SET revision = revision + 1 WHERE id = 1",
        )
        revision = execute_planner_query(
            connection,
            "SELECT revision FROM planner_revision WHERE id = 1",
        ).fetchone()[0]
        connection.commit()
        return revision
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.route("/api/admin/people", methods=["GET", "POST"])
def admin_people():
    global _last_backup_revision
    if not admin_required():
        return jsonify(error="Admin access is required."), 401
    if request.method == "GET":
        try:
            people = read_people()
            return jsonify(
                people=[
                    {
                        "personKey": person["personKey"],
                        "displayName": person["displayName"],
                        "isAdmin": person["isAdmin"],
                        "isActive": person["isActive"],
                        "createdAt": person["createdAt"],
                    }
                    for person in people
                ]
            )
        except Exception:
            app.logger.exception("Could not read the access roster")
            return jsonify(error="The access roster is temporarily unavailable."), 503

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="A person is required."), 400
    display_name = payload.get("displayName")
    is_admin = payload.get("isAdmin", False)
    if not isinstance(display_name, str) or not display_name.strip() or len(display_name.strip()) > 60:
        return jsonify(error="Enter a name up to 60 characters."), 400
    if not isinstance(is_admin, bool):
        return jsonify(error="Choose whether this person is an admin."), 400
    display_name, name_key = normalize_person_name(display_name)
    access_code = secrets.token_urlsafe(12) if is_admin else None
    person = {
        "personKey": secrets.token_urlsafe(18),
        "nameKey": name_key,
        "displayName": display_name,
        "accessCodeHash": hash_access_code(access_code or secrets.token_urlsafe(32)),
        "isAdmin": is_admin,
        "isActive": True,
        "accessVersion": 1,
        "createdAt": time.time(),
    }
    if DATABASE_URL and not BACKUP_DATABASE_URL:
        return jsonify(error="Configure BACKUP_DATABASE_URL before changing the access roster."), 503
    try:
        if any(existing["nameKey"] == name_key for existing in read_people()) or any(
            existing["nameKey"] == name_key for existing in read_people(backup=True)
        ):
            return jsonify(error="A person with that name is already on the roster."), 409
    except Exception:
        app.logger.exception("Could not check the access roster before adding a person")
        return jsonify(error="The access roster is temporarily unavailable."), 503
    try:
        backup_revision = register_person(person, backup=True)
    except sqlite3.IntegrityError:
        return jsonify(error="A person with that name is already on the roster."), 409
    except Exception:
        app.logger.exception("Access roster backup update failed")
        return jsonify(error="The backup roster could not be updated; no access code was created."), 503
    try:
        register_person(person)
    except Exception:
        app.logger.exception("Backup roster updated, but primary roster failed")
        _last_backup_revision = backup_revision
        return jsonify(error="The person was added to the backup, but the primary needs restoration."), 503
    _last_backup_revision = None
    response = {
        "person": {
            "personKey": person["personKey"],
            "displayName": display_name,
            "isAdmin": is_admin,
            "isActive": True,
        }
    }
    if access_code:
        response["accessCode"] = access_code
    return jsonify(response), 201


@app.patch("/api/admin/people/<person_key>")
def update_admin_person(person_key):
    global _last_backup_revision
    if not admin_required():
        return jsonify(error="Admin access is required."), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Access changes are required."), 400
    try:
        person = read_person(person_key)
        if person is None:
            return jsonify(error="Person not found."), 404
        if person_key == session.get("person_key") and (
            payload.get("isAdmin") is False or payload.get("isActive") is False
        ):
            return jsonify(error="You cannot remove your own admin access."), 400
        generated_access_code = None
        if "isAdmin" in payload:
            if not isinstance(payload["isAdmin"], bool):
                return jsonify(error="Admin access must be enabled or disabled."), 400
            was_admin = person["isAdmin"]
            person["isAdmin"] = payload["isAdmin"]
            if person["isAdmin"] and not was_admin:
                generated_access_code = secrets.token_urlsafe(12)
                person["accessCodeHash"] = hash_access_code(generated_access_code)
            elif was_admin and not person["isAdmin"]:
                person["accessCodeHash"] = hash_access_code(secrets.token_urlsafe(32))
        if "isActive" in payload:
            if not isinstance(payload["isActive"], bool):
                return jsonify(error="Account access must be enabled or disabled."), 400
            person["isActive"] = payload["isActive"]
        person["accessVersion"] += 1
        if DATABASE_URL and not BACKUP_DATABASE_URL:
            return jsonify(error="Configure BACKUP_DATABASE_URL before changing the roster."), 503
        backup_revision = apply_person_change(person, backup=True)
        try:
            revision = apply_person_change(person)
        except Exception:
            _last_backup_revision = backup_revision
            raise
        _last_backup_revision = revision
        response = {
            "person": {
                "personKey": person["personKey"],
                "displayName": person["displayName"],
                "isAdmin": person["isAdmin"],
                "isActive": person["isActive"],
            }
        }
        if generated_access_code:
            response["accessCode"] = generated_access_code
        return jsonify(response)
    except Exception:
        app.logger.exception("Could not update access roster membership")
        return jsonify(error="The roster change could not be saved to both databases."), 503


@app.post("/api/admin/people/<person_key>/regenerate-code")
def regenerate_person_code(person_key):
    global _last_backup_revision
    if not admin_required():
        return jsonify(error="Admin access is required."), 401
    if DATABASE_URL and not BACKUP_DATABASE_URL:
        return jsonify(error="Configure BACKUP_DATABASE_URL before changing access codes."), 503
    try:
        person = read_person(person_key)
        if person is None:
            return jsonify(error="Person not found."), 404
        if not person["isAdmin"]:
            return jsonify(error="Only admins can have an admin access code."), 409
        access_code = secrets.token_urlsafe(12)
        person["accessCodeHash"] = hash_access_code(access_code)
        person["accessVersion"] += 1
        backup_revision = apply_person_change(person, backup=True)
        try:
            revision = apply_person_change(person)
        except Exception:
            _last_backup_revision = backup_revision
            raise
        _last_backup_revision = revision
        return jsonify(accessCode=access_code)
    except Exception:
        app.logger.exception("Could not regenerate access code")
        return jsonify(error="The access code could not be regenerated."), 503


@app.route("/api/admin/scores", methods=["GET", "POST"])
def admin_scores():
    global _last_backup_revision
    if not admin_required():
        return jsonify(error="Admin access is required."), 401

    if request.method == "GET":
        try:
            primary = read_scoreboard()
            try:
                backup = read_scoreboard(backup=True)
            except Exception:
                app.logger.exception("Could not read the backup scoreboard")
                return jsonify(primary)
            if backup["revision"] > primary["revision"]:
                backup["source"] = "backup"
                return jsonify(backup)
            return jsonify(primary)
        except Exception:
            app.logger.exception("Could not read the primary scoreboard; trying backup")
            try:
                scoreboard = read_scoreboard(backup=True)
                scoreboard["source"] = "backup"
                return jsonify(scoreboard)
            except Exception:
                app.logger.exception("Primary and backup scoreboards are unavailable")
                return jsonify(error="The scoreboard is temporarily unavailable."), 503

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="A score update is required."), 400
    person_key = payload.get("personKey")
    points_delta = payload.get("pointsDelta")
    reason = payload.get("reason", "")
    if not isinstance(person_key, str) or not person_key:
        return jsonify(error="Choose a person on the access roster."), 400
    if type(points_delta) is not int or points_delta == 0 or abs(points_delta) > 100:
        return jsonify(error="Choose a point change from 1 to 100 points."), 400
    if not isinstance(reason, str) or len(reason.strip()) > 200:
        return jsonify(error="The note must be 200 characters or fewer."), 400
    if DATABASE_URL and not BACKUP_DATABASE_URL:
        return jsonify(error="Configure BACKUP_DATABASE_URL before changing scores."), 503

    try:
        person = read_person(person_key)
    except Exception:
        app.logger.exception("Could not validate scoreboard member")
        return jsonify(error="The access roster is temporarily unavailable."), 503
    if person is None or not person["isActive"]:
        return jsonify(error="Choose an active person on the access roster."), 400
    event = {
        "id": secrets.token_urlsafe(18),
        "personKey": person["personKey"],
        "personName": person["displayName"],
        "pointsDelta": points_delta,
        "reason": reason.strip(),
        "createdAt": time.time(),
    }
    try:
        _last_backup_revision = apply_score_event(event, backup=True)
    except Exception:
        app.logger.exception("Scoreboard backup update failed")
        return jsonify(error="The backup could not be updated; the score was not accepted."), 503
    try:
        revision = apply_score_event(event)
    except Exception:
        app.logger.exception("Backup score updated, but primary failed")
        return jsonify(event=event, source="backup", warning="The primary database will be restored."), 201
    _last_backup_revision = revision
    return jsonify(event=event), 201


@app.get("/api/profiles/<profile_id>")
def get_profile(profile_id):
    if profile_id != session.get("profile_id"):
        return jsonify(error="You can only load the profile linked to your Google account."), 403
    if not profile_id or len(profile_id) > 100:
        return jsonify(error="Invalid profile ID."), 400
    try:
        profile = read_profile_record(profile_id)
        if profile is None:
            profile = read_profile_record(profile_id, backup=True)
            if profile is not None:
                try:
                    apply_profile_change(profile)
                except Exception:
                    app.logger.exception("Could not restore profile to the primary database")
    except Exception:
        app.logger.exception("Could not read planner profile")
        return jsonify(error="The profile is temporarily unavailable."), 503
    if profile is None:
        return jsonify(error="Profile not found."), 404
    return jsonify(profile)


@app.post("/api/profiles")
def save_profile():
    global _last_backup_revision
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="A profile is required."), 400
    profile_id = payload.get("profileId")
    if profile_id != session.get("profile_id"):
        return jsonify(error="You can only update the profile linked to your Google account."), 403
    username = payload.get("username")
    avatar_data = payload.get("avatarData", "")
    bio = payload.get("bio", "")
    if not isinstance(profile_id, str) or not profile_id or len(profile_id) > 100:
        return jsonify(error="Invalid profile ID."), 400
    if not isinstance(username, str) or not PROFILE_USERNAME_PATTERN.fullmatch(username):
        return jsonify(error="Use a 2-24 character username with letters, numbers, dots, dashes, or underscores."), 400
    if not isinstance(avatar_data, str) or len(avatar_data) > 500_000:
        return jsonify(error="Profile pictures must be smaller than 500 KB."), 400
    if avatar_data and not avatar_data.startswith(("data:image/jpeg;base64,", "data:image/png;base64,", "data:image/webp;base64,")):
        return jsonify(error="Use a JPEG, PNG, or WebP profile picture."), 400
    if not isinstance(bio, str) or len(bio.strip()) > 160:
        return jsonify(error="About text must be 160 characters or fewer."), 400
    if DATABASE_URL and not BACKUP_DATABASE_URL:
        return jsonify(error="Configure BACKUP_DATABASE_URL before saving profiles."), 503

    profile = {
        "profileId": profile_id,
        "username": username,
        "avatarData": avatar_data,
        "bio": bio.strip(),
        "updatedAt": time.time(),
    }
    try:
        _last_backup_revision = apply_profile_change(profile, backup=True)
    except Exception:
        app.logger.exception("Profile backup update failed")
        return jsonify(error="The profile backup could not be updated."), 503
    try:
        apply_profile_change(profile)
    except Exception:
        app.logger.exception("Backup updated, but primary profile save failed")
        return jsonify(profile=profile, source="backup"), 200
    return jsonify(profile=profile)


@app.get("/api/chat/people")
def chat_people():
    try:
        people = read_chat_people()
        try:
            backup_people = read_chat_people(backup=True)
        except Exception:
            app.logger.exception("Could not read the backup chat directory")
        else:
            by_id = {person["profileId"]: person for person in people}
            by_id.update({person["profileId"]: person for person in backup_people})
            people = sorted(by_id.values(), key=lambda person: person["username"].casefold())
        return jsonify(people=people)
    except Exception:
        app.logger.exception("Could not read chat profiles; trying backup")
        try:
            return jsonify(people=read_chat_people(backup=True), source="backup")
        except Exception:
            app.logger.exception("Primary and backup chat directories are unavailable")
            return jsonify(error="The chat directory is temporarily unavailable."), 503


@app.get("/api/chat/messages")
def chat_messages():
    profile_id = session.get("profile_id", "")
    requested_profile_id = request.args.get("profileId")
    recipient_profile_id = request.args.get("with")
    if not profile_id or len(profile_id) > 100 or (
        requested_profile_id is not None and requested_profile_id != profile_id
    ):
        return jsonify(error="Your Google sign-in is not linked to this chat profile."), 403
    if recipient_profile_id is not None and (
        not recipient_profile_id or len(recipient_profile_id) > 100 or recipient_profile_id == profile_id
    ):
        return jsonify(error="Choose a different profile for a private chat."), 400

    try:
        profile = read_profile_record(profile_id) or read_profile_record(profile_id, backup=True)
        if profile is None:
            return jsonify(error="Your profile is not available in the chat directory."), 404
        if recipient_profile_id is not None:
            recipient = read_profile_record(recipient_profile_id) or read_profile_record(
                recipient_profile_id, backup=True
            )
            if recipient is None:
                return jsonify(error="That profile is not available in the chat directory."), 404
        primary_messages = read_chat_messages(profile_id, recipient_profile_id)
        try:
            backup_messages = read_chat_messages(profile_id, recipient_profile_id, backup=True)
        except Exception:
            app.logger.exception("Could not read backup chat history")
            messages = primary_messages
        else:
            by_id = {message["id"]: message for message in primary_messages}
            by_id.update({message["id"]: message for message in backup_messages})
            messages = sorted(by_id.values(), key=lambda message: message["createdAt"])[-100:]
        return jsonify(messages=messages)
    except Exception:
        app.logger.exception("Could not read chat history; trying backup")
        try:
            return jsonify(messages=read_chat_messages(profile_id, recipient_profile_id, backup=True), source="backup")
        except Exception:
            app.logger.exception("Primary and backup chat history are unavailable")
            return jsonify(error="Chat messages are temporarily unavailable."), 503


@app.post("/api/chat/messages")
def send_chat_message():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="A chat message is required."), 400
    profile_id = session.get("profile_id", "")
    requested_profile_id = payload.get("profileId")
    recipient_profile_id = payload.get("recipientProfileId", "")
    body = payload.get("body")
    if (
        not isinstance(profile_id, str)
        or not profile_id
        or len(profile_id) > 100
        or (requested_profile_id is not None and requested_profile_id != profile_id)
    ):
        return jsonify(error="Your Google sign-in is not linked to this chat profile."), 403
    if not isinstance(recipient_profile_id, str) or len(recipient_profile_id) > 100:
        return jsonify(error="Choose a valid message recipient."), 400
    if recipient_profile_id == profile_id:
        return jsonify(error="You cannot send a private message to your own profile."), 400
    if not isinstance(body, str) or not body.strip() or len(body.strip()) > 1000:
        return jsonify(error="Enter a message up to 1000 characters."), 400

    try:
        sender = read_profile_record(profile_id) or read_profile_record(profile_id, backup=True)
        if sender is None:
            return jsonify(error="Save your profile before sending a chat message."), 404
        if recipient_profile_id:
            recipient = read_profile_record(recipient_profile_id) or read_profile_record(
                recipient_profile_id, backup=True
            )
            if recipient is None:
                return jsonify(error="That profile is not available in the chat directory."), 404
    except Exception:
        app.logger.exception("Could not verify chat profile")
        return jsonify(error="Chat profiles are temporarily unavailable."), 503

    message = {
        "id": secrets.token_urlsafe(18),
        "senderProfileId": profile_id,
        "senderName": sender["username"],
        "recipientProfileId": recipient_profile_id,
        "body": body.strip(),
        "createdAt": time.time(),
    }
    if DATABASE_URL and not BACKUP_DATABASE_URL:
        return jsonify(error="Configure BACKUP_DATABASE_URL before sending chat messages."), 503
    try:
        apply_chat_message(message, backup=True)
    except Exception:
        app.logger.exception("Chat backup write failed")
        return jsonify(error="The backup could not save this message."), 503
    try:
        apply_chat_message(message)
    except Exception:
        app.logger.exception("Backup saved chat message, but primary write failed")
        return jsonify(message=message, source="backup", warning="The primary database will be restored."), 201
    return jsonify(message=message), 201


@app.get("/api/presence")
def get_presence():
    cutoff = time.time() - 45
    try:
        initialize_planner_database()
        connection = connect_planner_database()
        try:
            rows = execute_planner_query(
                connection,
                """SELECT profiles.profile_id, profiles.username, profiles.avatar_data, presence.last_seen
                   FROM planner_presence AS presence
                   JOIN planner_profiles AS profiles ON profiles.profile_id = presence.profile_id
                   WHERE presence.last_seen >= ?
                   ORDER BY profiles.username""",
                (cutoff,),
            ).fetchall()
        finally:
            connection.close()
    except Exception:
        app.logger.exception("Could not read active planner presence")
        return jsonify(error="Active users are temporarily unavailable."), 503
    users = [
        {"profileId": row[0], "username": row[1], "avatarData": row[2], "lastSeen": row[3]}
        for row in rows
    ]
    return jsonify(users=users)


@app.post("/api/presence")
def update_presence():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Presence data is required."), 400
    profile_id = session.get("profile_id", "")
    requested_profile_id = payload.get("profileId")
    active = payload.get("active")
    if (
        not isinstance(profile_id, str)
        or not profile_id
        or len(profile_id) > 100
        or (requested_profile_id is not None and requested_profile_id != profile_id)
        or not isinstance(active, bool)
    ):
        return jsonify(error="Invalid presence data."), 400

    try:
        initialize_planner_database()
        connection = connect_planner_database()
        try:
            if active:
                exists = execute_planner_query(
                    connection,
                    "SELECT profile_id FROM planner_profiles WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()
                if exists is None:
                    return jsonify(error="Save a profile before becoming active."), 404
                execute_planner_query(
                    connection,
                    """INSERT INTO planner_presence (profile_id, last_seen) VALUES (?, ?)
                       ON CONFLICT(profile_id) DO UPDATE SET last_seen=excluded.last_seen""",
                    (profile_id, time.time()),
                )
            else:
                execute_planner_query(
                    connection,
                    "DELETE FROM planner_presence WHERE profile_id = ?",
                    (profile_id,),
                )
            connection.commit()
        finally:
            connection.close()
    except Exception:
        app.logger.exception("Could not update active planner presence")
        return jsonify(error="Presence could not be updated."), 503

    return jsonify(active=active)


@app.get("/manifest.webmanifest")
def get_app_manifest():
    response = jsonify(
        id="/",
        name="7-Diamond Planner",
        short_name="7-Diamond",
        start_url="/",
        scope="/",
        display="standalone",
        orientation="any",
        background_color="#3156d8",
        theme_color="#3156d8",
        categories=["education", "productivity"],
        icons=[
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}
        ],
    )
    response.mimetype = "application/manifest+json"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/icon.svg")
def get_app_icon():
    return Response(
        """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
<rect width="512" height="512" rx="96" fill="#3156d8"/>
<path d="M256 82 430 256 256 430 82 256Z" fill="#f3cb63"/>
<path d="M256 157 355 256 256 355 157 256Z" fill="#fff"/>
</svg>""",
        mimetype="image/svg+xml",
    )


@app.get("/service-worker.js")
def get_service_worker():
    source = """    const cacheName = "seven-diamond-shell-v7";

self.addEventListener("install", event => {
    event.waitUntil(caches.open(cacheName).then(() => self.skipWaiting()));
});

self.addEventListener("activate", event => {
    event.waitUntil(caches.keys().then(keys => Promise.all(
        keys.filter(key => key.startsWith("seven-diamond-shell-") && key !== cacheName)
            .map(key => caches.delete(key))
    )).then(() => self.clients.claim()));
});

self.addEventListener("fetch", event => {
    const requestUrl = new URL(event.request.url);
    if (event.request.method !== "GET" || requestUrl.origin !== self.location.origin || requestUrl.pathname.startsWith("/api/")) return;
    if (event.request.mode !== "navigate") return;

    event.respondWith(fetch(event.request).catch(() => new Response("Connect to the internet and sign in with Google to open the planner.", {
        status: 503,
        headers: { "Content-Type": "text/plain; charset=utf-8" }
    })));
});"""
    return Response(
        source,
        mimetype="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


def google_login_page(error=""):
    message = {
        "setup": "Google sign-in is not configured yet. Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to the Render service.",
        "denied": "Google sign-in was cancelled.",
        "failed": "Google sign-in could not be completed. Please try again.",
    }.get(error, "")
    message_html = f'<p class="message" role="status">{message}</p>' if message else ""
    button_label = "Continue with Google" if GOOGLE_LOGIN_CONFIGURED else "Google sign-in setup required"
    return Response(
        f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="theme-color" content="#142759">
    <title>Sign in | 7-Diamond</title>
    <style>
        * {{ box-sizing: border-box; }}
        body {{ min-height: 100vh; display: grid; place-items: center; margin: 0; padding: 24px; color: #20243a; background: linear-gradient(135deg, #0d1945, #203b82 55%, #102458); font-family: "Avenir Next", "Trebuchet MS", sans-serif; }}
        main {{ width: min(100%, 430px); padding: 38px; border: 1px solid #d8b15f; border-radius: 12px; background: #fffdf7; box-shadow: 0 25px 75px rgb(4 12 38 / 36%); text-align: center; }}
        .mark {{ color: #142759; font-size: 13px; font-weight: 800; letter-spacing: 2px; }}
        h1 {{ margin: 25px 0 8px; color: #142759; font-family: Georgia, "Times New Roman", serif; }}
        p {{ color: #727387; font-size: 14px; line-height: 1.55; }}
        .google-button {{ display: flex; min-height: 48px; align-items: center; justify-content: center; gap: 12px; margin-top: 24px; border: 1px solid #d5c79f; border-radius: 6px; color: #20243a; background: white; font-size: 14px; font-weight: 700; text-decoration: none; }}
        .google-button:hover {{ background: #f5f6fa; }}
        .google-g {{ color: #4285f4; font-size: 19px; font-weight: 800; }}
        .message {{ margin: 16px 0 0; color: #a34646; }}
        .setup {{ font-size: 12px; }}
    </style>
</head>
<body>
    <main>
        <div class="mark">7-DIAMOND PLANNER</div>
        <h1>Sign in to continue</h1>
        <p>Use your Google account to open the shared planner. Each verified Google account has one planner profile.</p>
        <a class="google-button" href="/auth/google/login"><span class="google-g" aria-hidden="true">G</span>{button_label}</a>
        {message_html}
        {('<p class="setup">The site owner needs to finish Google sign-in setup in Render before login can work.</p>' if not GOOGLE_LOGIN_CONFIGURED else '')}
        <p class="setup"><a href="/privacy">Privacy policy</a></p>
    </main>
</body>
</html>""",
        status=503 if error == "setup" else 200,
        mimetype="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.before_request
def require_google_account():
    public_endpoints = {
        "home",
        "google_login",
        "google_callback",
        "google_logout",
        "health_check",
        "get_app_manifest",
        "get_app_icon",
        "get_service_worker",
        "privacy_policy",
    }
    if request.endpoint in public_endpoints:
        return None
    if isinstance(session.get("google_sub"), str) and session.get("profile_id"):
        return None
    if request.path.startswith("/api/"):
        return jsonify(error="Sign in with Google to continue."), 401
    return redirect(url_for("home"))


@app.get("/auth/google/login")
def google_login():
    if not GOOGLE_LOGIN_CONFIGURED:
        return google_login_page("setup")
    redirect_uri = url_for("google_callback", _external=True)
    return google.authorize_redirect(redirect_uri)


@app.get("/auth/google/callback")
def google_callback():
    if not GOOGLE_LOGIN_CONFIGURED:
        return google_login_page("setup")
    try:
        token = google.authorize_access_token()
        userinfo = token.get("userinfo")
        if not isinstance(userinfo, dict):
            userinfo = google.parse_id_token(token)
        if not isinstance(userinfo, dict) or userinfo.get("email_verified") is not True:
            return google_login_page("failed"), 401
        google_sub = userinfo.get("sub")
        email = userinfo.get("email")
        display_name = userinfo.get("name") or email
        if not isinstance(google_sub, str) or not google_sub:
            return google_login_page("failed"), 401
        if not isinstance(email, str) or "@" not in email:
            return google_login_page("failed"), 401
        if not isinstance(display_name, str) or not display_name.strip():
            display_name = email.split("@", 1)[0]
        account = ensure_google_account(google_sub, email.strip().casefold(), display_name.strip())
    except ValueError as error:
        app.logger.info("Rejected Google account sign-in: %s", error)
        return google_login_page("failed"), 409
    except Exception:
        app.logger.exception("Google sign-in failed")
        return google_login_page("failed"), 401

    session.clear()
    session.permanent = True
    session["google_sub"] = account["googleSub"]
    session["google_email"] = account["email"]
    session["google_display_name"] = account["displayName"]
    session["profile_id"] = account["profileId"]
    return redirect(url_for("home"))


@app.get("/auth/google/logout")
def google_logout():
    session.clear()
    return redirect(url_for("home"))


@app.get("/api/auth/session")
def google_session():
    return jsonify(
        authenticated=True,
        email=session.get("google_email", ""),
        displayName=session.get("google_display_name", ""),
        profileId=session.get("profile_id", ""),
    )


@app.get("/privacy")
def privacy_policy():
    return Response(
        """<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="theme-color" content="#142759">
    <title>Privacy Policy | 7-Diamond Planner</title>
    <style>
        body { margin: 0; padding: 32px 18px; color: #20243a; background: #f5f6fa; font-family: Arial, sans-serif; line-height: 1.65; }
        main { max-width: 760px; margin: 0 auto; padding: 28px; border-radius: 12px; background: white; }
        h1, h2 { color: #142759; }
        a { color: #3156d8; }
    </style>
</head>
<body>
    <main>
        <h1>7-Diamond Planner Privacy Policy</h1>
        <p>Last updated: November 30, 2026</p>
        <p>This policy explains how the 7-Diamond Planner handles information when you sign in and use the planner.</p>
        <h2>Information used</h2>
        <p>When you sign in with Google, the planner receives your Google account identifier, verified email address, and basic profile name. The planner uses these details to authenticate you, keep one planner profile for each Google account, and show your profile to other signed-in participants. The planner does not receive or store your Google password.</p>
        <p>Information you or other participants add may include calendar events and images, to-do items, profile details and photos, chat messages, online-presence status, and scoreboard changes.</p>
        <h2>How information is used and shared</h2>
        <p>Information is used to provide sign-in, the shared planner, chat, presence, and scoreboard features. Calendar items, to-do items, and the public chat are shared with signed-in participants. Profile and leaderboard details are visible according to the planner’s features. Direct chat is visible to its participants and is not end-to-end encrypted.</p>
        <p>Planner information is stored in the service’s shared databases and may be kept in a backup database. The browser may also store planner data and pending offline changes on that device. The service does not sell personal information or use it for advertising.</p>
        <h2>Retention and choices</h2>
        <p>Information remains in the planner until it is removed by a planner administrator or service operator. The planner does not currently provide self-service account deletion. Contact the service owner to request account or data removal. Backups and browser-local copies may persist until they are refreshed or cleared.</p>
        <h2>Contact</h2>
        <p>For privacy questions or removal requests, contact <a href="mailto:dlsreb22@gmail.com">dlsreb22@gmail.com</a>.</p>
        <p><a href="/">Return to 7-Diamond Planner</a></p>
    </main>
</body>
</html>""",
        mimetype="text/html",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.route("/")
def home():
    if not session.get("google_sub") or not session.get("profile_id"):
        return google_login_page(request.args.get("error", ""))
    page = """<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="theme-color" content="#3156d8">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-title" content="7-Diamond">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <link rel="manifest" href="/manifest.webmanifest">
    <link rel="icon" href="/icon.svg" type="image/svg+xml">
    <link rel="apple-touch-icon" href="/icon.svg">
    <title>Welcome to 7-Diamond</title>
    <style>
        :root {
            color-scheme: light;
            font-family: "Avenir Next", "Trebuchet MS", sans-serif;
            font-synthesis: none;
            text-rendering: optimizeLegibility;
            -webkit-font-smoothing: antialiased;
            --blue: #3156d8;
            --blue-deep: #142759;
            --ink: #20243a;
            --muted: #727387;
            --line: #e0d5b8;
            --gold: #d8b15f;
            --gold-light: #f6e7bc;
            --ivory: #fffdf7;
        }

        * { box-sizing: border-box; }

        body {
            min-height: 100vh;
            margin: 0;
            color: white;
            background: #091437;
        }

        .page {
            position: relative;
            isolation: isolate;
            display: flex;
            min-height: 100vh;
            flex-direction: column;
            padding: 30px clamp(22px, 6vw, 84px) 24px;
            background-color: #10245b;
            background-image:
                linear-gradient(134deg, transparent 0 23%, rgb(246 231 188 / 10%) 23.1%, transparent 23.35% 70%, rgb(255 255 255 / 6%) 70.1%, transparent 70.35%),
                linear-gradient(35deg, transparent 0 61%, rgb(8 18 54 / 30%) 61.1%, transparent 61.4%),
                linear-gradient(28deg, transparent 0 37%, rgb(246 231 188 / 5%) 37.08%, transparent 37.22%),
                linear-gradient(125deg, #0d1945 0%, #203b82 48%, #102458 100%);
        }

            .page::before {
                position: absolute;
                z-index: 0;
                inset: 12px;
                border: 1px solid rgb(246 231 188 / 36%);
                box-shadow: inset 0 0 0 4px rgb(246 231 188 / 5%), inset 0 0 0 5px rgb(246 231 188 / 14%);
                pointer-events: none;
                content: "";
            }

            .page > * { position: relative; z-index: 1; }

        .topbar {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 16px;
            padding-bottom: 16px;
            border-bottom: 1px solid rgb(216 177 95 / 46%);
        }

        .brand {
            display: inline-flex;
            align-items: center;
            gap: 11px;
            color: white;
            font-size: 13px;
            font-weight: 700;
            letter-spacing: 1.6px;
        }

        .brand-mark {
            display: grid;
            width: 42px;
            height: 42px;
            place-items: center;
            border: 1px solid rgb(246 231 188 / 72%);
            border-radius: 10px;
            color: var(--gold-light);
            background: linear-gradient(145deg, rgb(255 255 255 / 14%), rgb(7 19 55 / 18%));
            box-shadow: inset 0 1px rgb(255 255 255 / 24%), 0 6px 20px rgb(5 12 36 / 22%);
            font-size: 19px;
        }

        .brand-gem { display: block; width: 29px; height: 29px; filter: drop-shadow(0 2px 3px rgb(6 15 43 / 28%)); }

        .eyebrow {
            color: var(--gold-light);
            font-size: 11px;
            font-weight: 700;
            letter-spacing: 1.5px;
        }

        main {
            display: grid;
            flex: 1;
            align-content: center;
            justify-items: center;
            padding: 52px 0;
        }

        .welcome {
            margin: 0 0 30px;
            text-align: center;
            font-family: Georgia, "Times New Roman", serif;
            font-size: 46px;
            font-weight: 600;
            line-height: 1.1;
            color: var(--gold-light);
            text-shadow: 0 4px 24px rgb(5 12 36 / 42%);
        }

        .hero-jewel {
            display: block;
            width: 78px;
            height: 92px;
            margin: 0 auto 16px;
            filter: drop-shadow(0 12px 22px rgb(216 177 95 / 38%));
            animation: jewel-arrive 700ms cubic-bezier(.18,.72,.26,1) both;
        }

        @keyframes jewel-arrive {
            from { opacity: 0; transform: translateY(12px) scale(.92); }
            to { opacity: 1; transform: translateY(0) scale(1); }
        }

        @media (prefers-reduced-motion: reduce) {
            .hero-jewel { animation: none; }
        }

        .form-panel {
            width: min(100%, 900px);
            margin-inline: auto;
            position: relative;
            padding: 38px 40px 40px;
            border: 1px solid rgb(216 177 95 / 82%);
            outline: 1px solid rgb(246 231 188 / 27%);
            outline-offset: 5px;
            border-radius: 12px;
            color: var(--ink);
            background: linear-gradient(145deg, var(--ivory), #f7f0df);
            box-shadow: 0 30px 90px rgb(4 12 38 / 42%), inset 0 1px white;
        }

        .form-panel::before {
            position: absolute;
            top: 0;
            right: 40px;
            left: 40px;
            height: 2px;
            background: linear-gradient(90deg, transparent, var(--gold), transparent);
            content: "";
        }

        .form-panel::after {
            position: absolute;
            top: -9px;
            left: 50%;
            width: 17px;
            height: 17px;
            transform: translateX(-50%);
            background: linear-gradient(145deg, #fffdf4 0 22%, #f2d885 22% 48%, #c39948 48% 72%, #fff0bc 72%);
            clip-path: polygon(50% 0, 100% 40%, 50% 100%, 0 40%);
            filter: drop-shadow(0 2px 5px rgb(80 55 12 / 28%));
            content: "";
        }

        .panel-stud {
            position: absolute;
            z-index: 1;
            width: 13px;
            height: 13px;
            background: linear-gradient(135deg, #fff6d9 0 28%, #d8b15f 28% 65%, #a77c34 65%);
            clip-path: polygon(50% 0, 100% 50%, 50% 100%, 0 50%);
            filter: drop-shadow(0 2px 3px rgb(80 55 12 / 28%));
        }

        .panel-stud--tl { top: 11px; left: 11px; }
        .panel-stud--tr { top: 11px; right: 11px; }
        .panel-stud--bl { bottom: 11px; left: 11px; }
        .panel-stud--br { right: 11px; bottom: 11px; }

        .panel-heading {
            margin: 0 0 8px;
            font-family: Georgia, "Times New Roman", serif;
            font-size: 27px;
            font-weight: 700;
            color: var(--blue-deep);
        }

        .panel-copy {
            margin: 0 0 26px;
            color: #686b7d;
            font-size: 15px;
            line-height: 1.5;
        }

        .regal-divider {
            display: flex;
            align-items: center;
            gap: 13px;
            margin: -8px 0 24px;
        }

        .regal-divider::before,
        .regal-divider::after {
            height: 1px;
            flex: 1;
            background: linear-gradient(90deg, transparent, rgb(190 148 63 / 72%));
            content: "";
        }

        .regal-divider::after { transform: scaleX(-1); }
        .regal-divider span { width: 9px; height: 9px; transform: rotate(45deg); border: 1px solid #b68d43; background: linear-gradient(135deg, #fff6d9, #d8b15f); box-shadow: 0 1px 5px rgb(136 93 22 / 22%); }

        .field { margin-bottom: 19px; }

        .field-hint {
            margin: 7px 0 0;
            color: var(--muted);
            font-size: 12px;
            line-height: 1.45;
        }

        label {
            display: block;
            margin-bottom: 8px;
            color: var(--blue-deep);
            font-size: 13px;
            font-weight: 700;
            letter-spacing: .25px;
        }

        input {
            width: 100%;
            min-height: 48px;
            padding: 0 13px;
            border: 1px solid #d5c79f;
            border-radius: 6px;
            outline: none;
            color: var(--ink);
            background: #fffefa;
            font: inherit;
            font-size: 14px;
            transition: border-color 140ms ease, box-shadow 140ms ease;
        }

        input::placeholder { color: #9aa2b7; }

        input:focus {
            border-color: var(--gold);
            box-shadow: 0 0 0 3px rgb(216 177 95 / 19%);
        }

        select {
            width: 100%;
            min-height: 48px;
            padding: 0 10px;
            border: 1px solid #d5c79f;
            border-radius: 6px;
            color: var(--ink);
            background: #fffefa;
            font: inherit;
        }

        button {
            width: 100%;
            min-height: 49px;
            margin-top: 3px;
            border: 1px solid #b28d48;
            border-radius: 6px;
            color: #17244a;
            background: linear-gradient(135deg, #f6e5b7, #d8b15f);
            font: inherit;
            font-size: 14px;
            font-weight: 700;
            cursor: pointer;
            box-shadow: inset 0 1px rgb(255 255 255 / 74%), 0 5px 14px rgb(35 38 55 / 12%);
            transition: filter 150ms ease, transform 150ms ease, box-shadow 150ms ease;
        }

        button:hover { filter: brightness(1.04); box-shadow: inset 0 1px rgb(255 255 255 / 82%), 0 7px 18px rgb(35 38 55 / 16%); }
        button:active { transform: translateY(1px); }
        button:focus-visible { outline: 3px solid var(--gold); outline-offset: 3px; }

        .status {
            min-height: 20px;
            margin: 14px 0 0;
            color: var(--gold-light);
            font-size: 13px;
            text-align: center;
        }

        .welcome-view { width: 100%; }
        .welcome-view[hidden], .schedule-view[hidden] { display: none; }

        .page.is-planning main {
            display: block;
            flex: 1;
            padding: 30px 0 42px;
        }

        .schedule-view {
            width: min(100%, 1080px);
            margin: 0 auto;
        }

        .planner-title {
            display: flex;
            align-items: end;
            justify-content: space-between;
            gap: 24px;
            margin-bottom: 20px;
        }

        .section-kicker {
            margin: 0 0 7px;
            color: var(--gold-light);
            font-size: 11px;
            font-weight: 700;
            letter-spacing: 1.6px;
        }

        .planner-heading {
            margin: 0;
            font-family: Georgia, "Times New Roman", serif;
            font-size: 38px;
            font-weight: 600;
            line-height: 1.1;
            color: #fff9e8;
            text-shadow: 0 4px 22px rgb(5 12 36 / 38%);
        }

        .planner-greeting {
            margin: 8px 0 0;
            color: rgb(255 249 232 / 78%);
            font-size: 14px;
        }

        .workspace-tabs {
            display: flex;
            align-items: stretch;
            border-bottom: 1px solid rgb(246 231 188 / 46%);
        }

        .planner-actions { display: flex; align-items: center; gap: 12px; }

        .workspace-tab {
            width: auto;
            min-height: 42px;
            margin: 0;
            padding: 0 15px;
            border-bottom: 2px solid transparent;
            border-radius: 0;
            color: rgb(255 249 232 / 78%);
            background: transparent;
            font-size: 13px;
            letter-spacing: .35px;
        }

        .workspace-tab[aria-selected="true"] { border-bottom-color: var(--gold-light); color: var(--gold-light); }
        .workspace-tab:hover { background: rgb(255 255 255 / 8%); color: white; }

        .settings-button {
            width: auto;
            min-height: 40px;
            margin: 0;
            padding: 0 13px;
            border: 1px solid rgb(246 231 188 / 55%);
            border-radius: 5px;
            color: var(--gold-light);
            background: transparent;
            font-size: 13px;
            letter-spacing: .4px;
        }

        .settings-button:hover { background: rgb(246 231 188 / 12%); }

        .presence-strip {
            display: flex;
            min-height: 48px;
            align-items: center;
            gap: 13px;
            margin: 0 0 14px;
            padding: 8px 13px;
            border: 1px solid rgb(216 177 95 / 48%);
            border-radius: 8px;
            color: white;
            background: linear-gradient(110deg, rgb(255 255 255 / 7%), rgb(12 27 73 / 24%));
        }

        .presence-count { display: inline-flex; flex: 0 0 auto; align-items: center; gap: 8px; margin: 0; font-size: 12px; }
        .presence-dot { width: 8px; height: 8px; border-radius: 50%; background: #8ee0a1; box-shadow: 0 0 0 3px rgb(142 224 161 / 18%); }
        .presence-users { display: flex; min-width: 0; flex-wrap: wrap; align-items: center; gap: 7px; margin: 0; padding: 0; list-style: none; }
        .presence-user { display: inline-flex; min-height: 30px; align-items: center; gap: 6px; padding: 3px 9px 3px 4px; border-radius: 20px; background: rgb(255 255 255 / 13%); font-size: 12px; }
        .presence-avatar { display: grid; width: 23px; height: 23px; flex: 0 0 23px; place-items: center; overflow: hidden; clip-path: polygon(50% 0, 83% 13%, 100% 40%, 87% 78%, 50% 100%, 13% 78%, 0 40%, 17% 13%); color: var(--ink); background: var(--gold); font-size: 9px; font-weight: 700; }
        .presence-avatar img { width: 100%; height: 100%; object-fit: cover; }

        .tasks-panel[hidden], .profile-panel[hidden], .leaderboard-panel[hidden] { display: none; }
        .tasks-panel .planner-section { min-height: 330px; }
        .leaderboard-panel { min-height: 330px; padding: 28px 30px 34px; border-top: 1px solid var(--line); color: var(--ink); background: linear-gradient(145deg, var(--ivory), #f8f1e3); }
        .leaderboard-panel h2 { margin: 0; color: var(--blue-deep); font-family: Georgia, "Times New Roman", serif; font-size: 24px; }
        .leaderboard-intro { margin: 6px 0 18px; color: var(--muted); font-size: 13px; }
        .public-score-list { display: grid; gap: 0; margin: 0; padding: 0; list-style: none; }
        .public-score-list li { display: grid; grid-template-columns: 44px minmax(0, 1fr) auto; align-items: center; gap: 12px; min-height: 52px; padding: 9px 4px; border-top: 1px solid var(--line); }
        .public-score-rank { color: var(--gold); font-weight: 800; }
        .public-score-name { overflow-wrap: anywhere; color: var(--blue-deep); font-weight: 700; }
        .public-score-total { color: #287044; font-weight: 700; }
        .leaderboard-status { min-height: 20px; margin: 12px 0 0; color: var(--muted); font-size: 13px; }
        .chat-panel { padding: 28px 30px 34px; border-top: 1px solid var(--line); color: var(--ink); background: linear-gradient(145deg, var(--ivory), #f8f1e3); }
        .chat-panel h2 { margin: 0; color: var(--blue-deep); font-family: Georgia, "Times New Roman", serif; font-size: 24px; }
        .chat-intro, .chat-privacy-note { margin: 6px 0 16px; color: var(--muted); font-size: 13px; line-height: 1.5; }
        .chat-privacy-note { padding: 10px 12px; border-left: 3px solid var(--gold); background: #fff8e6; }
        .chat-controls { display: grid; max-width: 420px; gap: 6px; margin-bottom: 14px; }
        .chat-message-list { display: flex; min-height: 180px; max-height: 420px; flex-direction: column; gap: 10px; overflow: auto; margin: 0; padding: 14px; border: 1px solid var(--line); border-radius: 7px; background: #fffdf8; list-style: none; }
        .chat-message { max-width: min(85%, 620px); padding: 9px 12px; border: 1px solid #e4dac2; border-radius: 9px 9px 9px 2px; background: white; overflow-wrap: anywhere; }
        .chat-message.is-own { align-self: flex-end; border-color: #c9d2fa; border-radius: 9px 9px 2px 9px; background: #edf1ff; }
        .chat-message-heading { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; color: var(--blue-deep); font-size: 12px; }
        .chat-message-heading time { color: var(--muted); font-size: 10px; font-weight: 400; }
        .chat-message p { margin: 5px 0 0; white-space: pre-wrap; font-size: 13px; line-height: 1.45; }
        .chat-form { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: end; gap: 10px; margin-top: 12px; }
        .chat-form textarea { width: 100%; min-height: 76px; resize: vertical; padding: 10px 12px; border: 1px solid var(--line); border-radius: 5px; color: var(--ink); background: white; font: inherit; font-size: 14px; }
        .chat-form .add-button { width: auto; min-width: 100px; }
        .chat-status { min-height: 20px; margin: 10px 0 0; color: var(--muted); font-size: 12px; }
        .profile-panel { padding: 28px 30px 34px; border-top: 1px solid var(--line); color: var(--ink); background: linear-gradient(145deg, var(--ivory), #f8f1e3); }
        .profile-panel h2 { margin: 0; color: var(--blue-deep); font-family: Georgia, "Times New Roman", serif; font-size: 24px; }
        .profile-intro { margin: 6px 0 22px; color: var(--muted); font-size: 13px; }
        .profile-form { display: grid; grid-template-columns: 190px minmax(0, 1fr); gap: 28px; align-items: start; }
        .profile-photo-column { display: grid; justify-items: center; gap: 13px; }
        .profile-photo-avatar { display: grid; width: 138px; aspect-ratio: 1; place-items: center; overflow: hidden; clip-path: polygon(50% 0, 82% 9%, 100% 35%, 92% 73%, 50% 100%, 8% 73%, 0 35%, 18% 9%); color: var(--blue-deep); background: linear-gradient(145deg, #fff8df, #e6d2a0); font-size: 30px; font-weight: 700; filter: drop-shadow(0 8px 13px rgb(67 48 11 / 18%)); }
        .profile-photo-avatar img { width: 100%; height: 100%; object-fit: cover; }
        .profile-photo-column input[type="file"] { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
        .upload-photo { display: inline-flex; min-height: 36px; align-items: center; padding: 0 12px; border: 1px solid #c7a85d; border-radius: 5px; color: var(--blue-deep); background: #fffaf0; font-size: 12px; font-weight: 700; cursor: pointer; }
        .upload-photo:hover { background: #f6e7bc; }
        .profile-fields { display: grid; gap: 15px; }
        .profile-fields .field { margin: 0; }
        .profile-fields textarea { width: 100%; min-height: 96px; resize: vertical; padding: 11px 13px; border: 1px solid var(--line); border-radius: 5px; color: var(--ink); background: white; font: inherit; font-size: 14px; }
        .profile-save-row { display: flex; align-items: center; gap: 14px; }
        .profile-save-row .add-button { min-height: 42px; }
        .profile-status { min-height: 18px; margin: 0; color: var(--muted); font-size: 12px; }

        .settings-dialog { width: min(100% - 28px, 440px); padding: 27px; border: 1px solid #c7a85d; border-top: 3px solid var(--gold); border-radius: 9px; color: var(--ink); background: linear-gradient(145deg, var(--ivory), #f6efdf); box-shadow: 0 30px 90px rgb(4 12 38 / 42%); }
        .settings-dialog::backdrop { background: rgb(8 17 47 / 70%); backdrop-filter: blur(3px); }
        .settings-heading { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 18px; }
        .settings-heading h2 { margin: 0; color: var(--blue-deep); font-family: Georgia, "Times New Roman", serif; font-size: 24px; }
        .setting-row { display: flex; align-items: flex-start; gap: 10px; margin: 0 0 20px; }
        .setting-row input { width: 18px; height: 18px; min-height: 0; flex: 0 0 18px; margin: 1px 0 0; accent-color: var(--blue); }
        .setting-row small { display: block; margin-top: 5px; color: var(--muted); font-size: 12px; line-height: 1.4; }
        .dialog-done { width: 100%; margin: 0; }

        .planner-board {
            position: relative;
            overflow: hidden;
            border: 1px solid rgb(216 177 95 / 76%);
            border-top: 3px solid var(--gold);
            border-radius: 9px;
            outline: 1px solid rgb(246 231 188 / 24%);
            outline-offset: 5px;
            color: var(--ink);
            background: var(--ivory);
            box-shadow: 0 25px 75px rgb(4 12 38 / 36%), inset 0 1px white;
        }

        .calendar-toolbar {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 12px;
            padding: 16px 22px;
            border-bottom: 1px solid #e4dac2;
            background: linear-gradient(110deg, #fffdf7, #f8f1e1);
        }

        .calendar-toolbar h2 {
            margin: 0 auto 0 4px;
            color: var(--blue-deep);
            font-family: Georgia, "Times New Roman", serif;
            font-size: 20px;
        }

        .calendar-nav { width: auto; min-width: 38px; min-height: 38px; margin: 0; padding: 0 10px; }
        .calendar-today { width: auto; min-height: 38px; margin: 0; padding: 0 12px; }
        .calendar-weekdays, .calendar-grid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); }
        .calendar-weekdays { padding: 8px 18px 0; color: var(--muted); text-align: center; }
        .calendar-weekdays span { padding: 6px 0; font-size: 11px; font-weight: 700; }
        .calendar-grid { gap: 5px; padding: 8px 18px 18px; }
        .calendar-date {
            position: relative;
            display: flex;
            width: 100%;
            min-height: 62px;
            flex-direction: column;
            align-items: flex-start;
            justify-content: flex-start;
            gap: 5px;
            margin: 0;
            padding: 8px;
            border: 1px solid #e7dfcf;
            border-radius: 5px;
            color: #45495c;
            background: #fffefa;
            text-align: left;
        }
        .calendar-date:hover { border-color: var(--gold); background: #fff8e6; }
        .calendar-date[aria-pressed="true"] { border-color: #b38c42; color: #19244c; background: linear-gradient(145deg, #f6e7bc, #d8b15f); }
        .calendar-date.is-outside-month { color: #a7a5a0; background: #f7f5ef; }
        .calendar-date[aria-current="date"] .calendar-date-number { font-weight: 800; text-decoration: underline; text-underline-offset: 3px; }
        .calendar-date-number { font-size: 13px; }
        .calendar-event-count { color: var(--blue-deep); font-size: 10px; font-weight: 700; }

        .day-summary {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 16px;
            padding: 20px 26px;
            background: linear-gradient(105deg, #fffef9, #faf4e8);
        }

        .day-summary h2 { margin: 0; color: var(--blue-deep); font-family: Georgia, "Times New Roman", serif; font-size: 22px; }
        .day-summary p { margin: 5px 0 0; color: var(--muted); font-size: 13px; }
        .day-count { white-space: nowrap; }

        .planner-columns { display: grid; grid-template-columns: minmax(0, 1fr); border-top: 1px solid var(--line); }

        .planner-section { min-width: 0; padding: 24px 26px 28px; background: linear-gradient(165deg, #fffefa, #fbf7ee); }
        .planner-section + .planner-section { border-left: 1px solid var(--line); }

        .section-title-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 12px;
            margin-bottom: 18px;
        }

        .section-title-row h3 { margin: 0; color: var(--blue-deep); font-family: Georgia, "Times New Roman", serif; font-size: 19px; }
        .section-title-row p { margin: 5px 0 0; color: var(--muted); font-size: 12px; }
        .section-number { color: var(--muted); font-size: 12px; }

        .add-form {
            display: grid;
            grid-template-columns: minmax(0, 1fr) 116px auto;
            align-items: end;
            gap: 10px;
            margin-bottom: 17px;
        }

        .add-field { min-width: 0; }
        .add-field label { margin-bottom: 6px; font-size: 12px; }
        .add-field input { min-height: 42px; padding: 0 10px; font-size: 13px; }

        .add-button {
            width: auto;
            min-width: 78px;
            min-height: 42px;
            margin: 0;
            padding: 0 13px;
            white-space: nowrap;
        }

        .entry-list { display: grid; gap: 0; margin: 0; padding: 0; list-style: none; }

        .entry-item {
            display: flex;
            min-height: 62px;
            align-items: center;
            gap: 12px;
            padding: 10px 0;
            border-top: 1px solid #edf0f6;
        }

        .entry-time {
            flex: 0 0 74px;
            color: var(--blue-deep);
            font-size: 12px;
            font-weight: 700;
        }

        .entry-copy { min-width: 0; flex: 1; }
        .entry-copy strong { display: block; overflow-wrap: anywhere; font-size: 13px; }
        .entry-copy.is-complete strong { color: #8b93a9; text-decoration: line-through; }

        .entry-actions { display: flex; flex: 0 0 auto; align-items: center; gap: 4px; }

        .quiet-button {
            width: auto;
            min-height: 32px;
            margin: 0;
            padding: 0 8px;
            color: var(--blue-deep);
            background: transparent;
            font-size: 12px;
        }

        .quiet-button:hover { color: var(--ink); background: #edf1ff; }
        .quiet-button.remove { color: #a34646; }
        .quiet-button.remove:hover { background: #fff0f0; }

        .task-check {
            width: 18px;
            height: 18px;
            flex: 0 0 18px;
            min-height: 0;
            margin: 0;
            accent-color: var(--blue);
        }

        .empty-state {
            padding: 16px 0 4px;
            color: var(--muted);
            font-size: 13px;
        }

        .inline-editor {
            display: grid;
            width: 100%;
            grid-template-columns: minmax(0, 1fr) 112px auto auto;
            align-items: end;
            gap: 7px;
        }

        .inline-editor input { min-height: 36px; padding: 0 8px; font-size: 12px; }
        .inline-editor .quiet-button { min-height: 36px; }
        .inline-editor.task-editor { grid-template-columns: minmax(0, 1fr) auto auto; }
        .schedule-add-form { grid-template-columns: minmax(0, 1fr) 116px minmax(150px, auto) auto; }
        .task-add-form { grid-template-columns: minmax(0, 1fr) auto; }
        .schedule-image-field input { min-height: 42px; padding: 8px; font-size: 11px; }
        .schedule-image-preview { max-width: 100%; max-height: 110px; margin-top: 7px; border-radius: 5px; object-fit: contain; }
        .event-image { display: block; max-width: min(100%, 300px); max-height: 190px; margin-top: 8px; border: 1px solid var(--line); border-radius: 6px; object-fit: contain; }
        .admin-dialog { width: min(620px, calc(100% - 28px)); max-height: min(85vh, 760px); overflow: auto; padding: 24px; border: 1px solid var(--gold); border-radius: 10px; color: var(--ink); background: linear-gradient(145deg, var(--ivory), #f8f1e3); box-shadow: 0 25px 75px rgb(4 12 38 / 45%); }
        .admin-dialog::backdrop { background: rgb(5 12 36 / 70%); backdrop-filter: blur(3px); }
        .admin-login-form { display: grid; gap: 12px; }
        .admin-score-form { display: grid; grid-template-columns: minmax(0, 1fr) 110px 110px; align-items: end; gap: 10px; margin: 20px 0; }
        .admin-score-form .field { margin: 0; }
        .admin-score-form .field:last-of-type { grid-column: 1 / -1; }
        .admin-score-list { max-height: 230px; overflow: auto; margin: 0; padding: 0; list-style: none; }
        .admin-score-list li { display: flex; justify-content: space-between; gap: 12px; padding: 9px 0; border-top: 1px solid var(--line); }
        .admin-score-events { max-height: 220px; overflow: auto; margin: 10px 0 0; padding: 0; list-style: none; }
        .admin-score-events li { padding: 8px 0; border-top: 1px solid var(--line); font-size: 12px; }
        .admin-score-events small { display: block; margin-top: 3px; color: var(--muted); }
        .score-positive { color: #287044; font-weight: 700; }
        .score-negative { color: #a34646; font-weight: 700; }
        .admin-status { min-height: 20px; margin: 12px 0 0; color: var(--muted); font-size: 13px; }
        .admin-person-form { display: grid; grid-template-columns: minmax(0, 1fr) 150px auto; align-items: end; gap: 10px; margin: 20px 0 12px; }
        .admin-person-form .field { margin: 0; }
        .admin-roster { display: grid; gap: 8px; margin: 0; padding: 0; list-style: none; }
        .admin-roster li { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 10px 0; border-top: 1px solid var(--line); }
        .admin-roster-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
        .access-code-result { margin: 12px 0; padding: 13px; border: 1px solid var(--gold); border-radius: 6px; background: #fff8e6; overflow-wrap: anywhere; }
        .access-code-result code { font-weight: 700; user-select: all; }
        .install-help { margin: 12px 0; padding-left: 22px; color: var(--muted); line-height: 1.7; }
        .install-help[hidden] { display: none; }
        .dialog-copy { margin: 8px 0 18px; color: var(--muted); font-size: 13px; line-height: 1.5; }

        @media (max-width: 1000px) {
            .page.is-planning { padding-right: 20px; padding-left: 20px; }
            .planner-columns { grid-template-columns: 1fr; }
            .planner-section + .planner-section { border-top: 1px solid var(--line); border-left: 0; }
        }

        @media (max-width: 480px) {
            .page.is-planning { padding: 22px 14px 20px; }
            .page.is-planning main { padding: 26px 0 30px; }
            .planner-title { align-items: start; flex-direction: column; gap: 16px; }
            .planner-heading { font-size: 34px; }
            .workspace-tabs { width: 100%; }
            .calendar-toolbar { gap: 6px; padding: 12px 10px; }
            .calendar-toolbar h2 { font-size: 18px; }
            .calendar-weekdays { padding-right: 8px; padding-left: 8px; }
            .calendar-grid { gap: 3px; padding: 7px 8px 12px; }
            .calendar-date { min-height: 48px; align-items: center; gap: 3px; padding: 6px 2px; }
            .calendar-date-number { font-size: 12px; }
            .calendar-event-count { font-size: 9px; }
            .day-summary { align-items: start; padding: 17px 16px; }
            .day-count { max-width: 115px; text-align: right; white-space: normal; }
            .planner-section { padding: 20px 16px 23px; }
            .add-form { grid-template-columns: minmax(0, 1fr) 98px; }
            .add-button { grid-column: 1 / -1; width: 100%; }
            .entry-time { flex-basis: 66px; }
            .entry-item { gap: 8px; }
            .entry-actions { gap: 0; }
            .quiet-button { padding: 0 6px; }
            .inline-editor { grid-template-columns: minmax(0, 1fr) 94px; }
            .inline-editor .quiet-button { width: 100%; }
            .planner-actions { width: 100%; justify-content: space-between; }
            .presence-strip { align-items: start; flex-direction: column; gap: 8px; }
            .profile-panel, .leaderboard-panel { padding: 20px 16px 23px; }
            .chat-panel { padding: 20px 16px 23px; }
            .chat-form { grid-template-columns: 1fr; }
            .chat-form .add-button { width: 100%; }
            .profile-form { grid-template-columns: 1fr; }
            .profile-photo-column { justify-items: start; }
            .profile-photo-avatar { width: 120px; }
            .admin-dialog { padding: 19px; }
            .admin-score-form { grid-template-columns: minmax(0, 1fr) 90px; }
            .admin-score-form .field:nth-child(2) { grid-column: 1; }
            .admin-score-form .field:nth-child(3) { grid-column: 2; }
            .admin-person-form { grid-template-columns: minmax(0, 1fr) 120px; }
            .admin-person-form button { grid-column: 1 / -1; width: 100%; }
        }

        @media (max-width: 760px) {
            .schedule-add-form { grid-template-columns: minmax(0, 1fr) 116px; }
            .schedule-add-form .schedule-image-field,
            .schedule-add-form .add-button { grid-column: 1 / -1; width: 100%; }
        }

        footer {
            padding-top: 13px;
            border-top: 1px solid rgb(216 177 95 / 30%);
            color: rgb(246 231 188 / 78%);
            font-size: 12px;
            letter-spacing: .35px;
            text-align: center;
        }

        @media (max-width: 480px) {
            .page { padding: 22px 18px 20px; }
            .page::before { inset: 7px; }
            .eyebrow { max-width: 125px; text-align: right; }
            main { padding: 42px 0; }
            .welcome { margin-bottom: 24px; }
            .form-panel { padding: 27px 22px; }
        }

        @media (min-width: 481px) and (max-width: 760px) {
            .profile-form { grid-template-columns: 160px minmax(0, 1fr); gap: 18px; }
        }
    </style>
</head>
<body>
    <div class="page">
        <header class="topbar">
            <div class="brand"><span class="brand-mark" aria-hidden="true"><svg class="brand-gem" viewBox="0 0 48 48"><path d="M9 5h30l7 11-22 28L2 16Z" fill="#f3cb63"/><path d="M9 5 16 16 24 44 2 16Z" fill="#fff0bc"/><path d="M39 5 32 16 24 44 46 16Z" fill="#d8ad42"/><path d="M9 5 16 16h16l7-11Z" fill="#fff"/></svg></span>7-DIAMOND</div>
            <span class="eyebrow">YOUR TEAM STARTS HERE</span>
        </header>
        <main>
            <section class="welcome-view" id="welcome-view">
                <div class="hero-jewel" aria-hidden="true">
                    <svg viewBox="0 0 100 118" width="100%" height="100%" focusable="false">
                        <path d="M22 6h56l18 31-46 75L4 37Z" fill="#d8b15f" stroke="#fff0bc" stroke-width="3" stroke-linejoin="round"/>
                        <path d="M22 6 38 37H4Z" fill="#fff7dc"/>
                        <path d="M22 6 38 37 50 112 4 37Z" fill="#5b88d7"/>
                        <path d="M78 6 62 37 50 112 96 37Z" fill="#244987"/>
                        <path d="M38 37h24l-12 75Z" fill="#18346e"/>
                        <path d="M38 37h24l-12 18Z" fill="#8eace9"/>
                        <path d="M78 6 62 37h34Z" fill="#f9e8b8"/>
                        <path d="M4 37h92" fill="none" stroke="#fff2c8" stroke-opacity=".9" stroke-width="2"/>
                    </svg>
                </div>
                <h1 class="welcome">Welcome to 7-Diamond!</h1>
                <div class="form-panel">
                    <span class="panel-stud panel-stud--tl" aria-hidden="true"></span>
                    <span class="panel-stud panel-stud--tr" aria-hidden="true"></span>
                    <span class="panel-stud panel-stud--bl" aria-hidden="true"></span>
                    <span class="panel-stud panel-stud--br" aria-hidden="true"></span>
                    <h2 class="panel-heading" id="form-title">Your account is ready</h2>
                    <p class="panel-copy" id="signed-in-account"></p>
                    <div class="regal-divider" aria-hidden="true"><span></span></div>
                    <button id="open-planner" type="button">Open planner</button>
                </div>
            </section>

            <section class="schedule-view" id="schedule-view" aria-labelledby="planner-heading" hidden>
                <div class="planner-title">
                    <div>
                        <p class="section-kicker">CALENDAR + TO-DO LIST</p>
                        <h1 class="planner-heading" id="planner-heading" tabindex="-1">Your planner</h1>
                        <p class="planner-greeting" id="planner-greeting"></p>
                    </div>
                    <div class="planner-actions">
                        <nav class="workspace-tabs" role="tablist" aria-label="Planner views">
                            <button class="workspace-tab" id="schedule-tab" type="button" role="tab" aria-selected="true" aria-controls="schedule-panel">Calendar</button>
                            <button class="workspace-tab" id="tasks-tab" type="button" role="tab" aria-selected="false" aria-controls="tasks-panel">To-do list</button>
                            <button class="workspace-tab" id="leaderboard-tab" type="button" role="tab" aria-selected="false" aria-controls="leaderboard-panel">Leaderboard</button>
                            <button class="workspace-tab" id="chat-tab" type="button" role="tab" aria-selected="false" aria-controls="chat-panel">Chat</button>
                            <button class="workspace-tab" id="profile-tab" type="button" role="tab" aria-selected="false" aria-controls="profile-panel">Profile</button>
                        </nav>
                        <button class="settings-button" id="install-button" type="button">Install app</button>
                        <button class="settings-button" id="admin-button" type="button">Admin</button>
                        <button class="settings-button" id="settings-button" type="button">Settings</button>
                        <button class="settings-button" id="account-sign-out" type="button">Sign out</button>
                    </div>
                </div>

                <section class="presence-strip" aria-label="People using the planner">
                    <p class="presence-count"><span class="presence-dot" aria-hidden="true"></span><strong id="online-count">0 online</strong></p>
                    <ul class="presence-users" id="online-users" aria-live="polite"></ul>
                </section>

                <div class="planner-board">
                    <div id="schedule-panel" role="tabpanel" aria-labelledby="schedule-tab">
                    <div class="calendar-toolbar" aria-label="Calendar navigation">
                        <button class="settings-button calendar-nav" id="calendar-previous" type="button" aria-label="Previous month">‹</button>
                        <h2 id="calendar-month-heading"></h2>
                        <button class="settings-button calendar-today" id="calendar-today" type="button">Today</button>
                        <button class="settings-button calendar-nav" id="calendar-next" type="button" aria-label="Next month">›</button>
                    </div>
                    <div class="calendar-weekdays" aria-hidden="true">
                        <span>Sun</span><span>Mon</span><span>Tue</span><span>Wed</span><span>Thu</span><span>Fri</span><span>Sat</span>
                    </div>
                    <div class="calendar-grid" id="calendar-grid" role="grid" aria-label="Choose a date"></div>

                    <div class="day-summary">
                        <div>
                            <h2 id="selected-day-heading"></h2>
                            <p>Add events for the selected date. Your to-do list is separate.</p>
                        </div>
                        <p class="day-count" id="day-count" aria-live="polite"></p>
                    </div>

                    <div class="planner-columns">
                        <section class="planner-section" aria-labelledby="schedule-section-title">
                            <div class="section-title-row">
                                <div><h3 id="schedule-section-title">Schedule</h3><p>Add timed events to this date.</p></div>
                                <span class="section-number" id="schedule-count"></span>
                            </div>
                            <form class="add-form schedule-add-form" id="schedule-form">
                                <div class="add-field">
                                    <label for="schedule-title">Event</label>
                                    <input id="schedule-title" name="title" type="text" maxlength="90" placeholder="Team check-in" required>
                                </div>
                                <div class="add-field">
                                    <label for="schedule-time">Time</label>
                                    <input id="schedule-time" name="time" type="time" required>
                                </div>
                                <div class="add-field schedule-image-field">
                                    <label for="schedule-image">Image (optional)</label>
                                    <input id="schedule-image" name="image" type="file" accept="image/*">
                                    <img class="schedule-image-preview" id="schedule-image-preview" alt="Selected schedule image preview" hidden>
                                </div>
                                <button class="add-button" type="submit">+ Add</button>
                            </form>
                            <ol class="entry-list" id="schedule-list" aria-label="Scheduled events"></ol>
                        </section>
                    </div>
                    </div>
                    <section class="tasks-panel" id="tasks-panel" role="tabpanel" aria-labelledby="tasks-tab" hidden>
                        <section class="planner-section" aria-labelledby="tasks-section-title">
                            <div class="section-title-row">
                                <div><h3 id="tasks-section-title">To-do list</h3><p>Keep track of tasks separately from calendar events.</p></div>
                                <span class="section-number" id="tasks-count"></span>
                            </div>
                            <form class="add-form task-add-form" id="task-form">
                                <div class="add-field">
                                    <label for="task-title">Task</label>
                                    <input id="task-title" name="title" type="text" maxlength="90" placeholder="Send the project notes" required>
                                </div>
                                <button class="add-button" type="submit">+ Add task</button>
                            </form>
                            <ul class="entry-list" id="task-list" aria-label="To-do items"></ul>
                        </section>
                    </section>
                    <section class="profile-panel" id="profile-panel" role="tabpanel" aria-labelledby="profile-tab" hidden>
                        <h2 id="profile-heading">Profile</h2>
                        <p class="profile-intro">Your username and picture are visible to people using this planner link.</p>
                        <form class="profile-form" id="profile-form">
                            <div class="profile-photo-column">
                                <div class="profile-photo-avatar">
                                    <img id="profile-photo-preview" alt="" hidden>
                                    <span id="profile-initials">7D</span>
                                </div>
                                <label class="upload-photo" for="profile-photo-input">Choose photo</label>
                                <input id="profile-photo-input" type="file" accept="image/jpeg,image/png,image/webp">
                            </div>
                            <div class="profile-fields">
                                <div class="field">
                                    <label for="profile-username">Username</label>
                                    <input id="profile-username" name="username" type="text" autocomplete="nickname" minlength="2" maxlength="24" pattern="[A-Za-z0-9_.\\-]{2,24}" required>
                                    <p class="field-hint">2-24 letters, numbers, dots, dashes, or underscores.</p>
                                </div>
                                <div class="field">
                                    <label for="profile-bio">About</label>
                                    <textarea id="profile-bio" name="bio" maxlength="160" placeholder="A short introduction"></textarea>
                                </div>
                                <div class="profile-save-row">
                                    <button class="add-button" type="submit">Save profile</button>
                                    <p class="profile-status" id="profile-status" role="status" aria-live="polite"></p>
                                </div>
                            </div>
                        </form>
                    </section>
                    <section class="leaderboard-panel" id="leaderboard-panel" role="tabpanel" aria-labelledby="leaderboard-tab" hidden>
                        <h2>Kindness leaderboard</h2>
                        <p class="leaderboard-intro">Current totals for active members. This read-only leaderboard is public; point changes and account management remain admin-only.</p>
                        <ol class="public-score-list" id="public-score-list"></ol>
                        <p class="leaderboard-status" id="leaderboard-status" role="status" aria-live="polite"></p>
                    </section>
                    <section class="chat-panel" id="chat-panel" role="tabpanel" aria-labelledby="chat-tab" hidden>
                        <h2>Chat</h2>
                        <p class="chat-intro">Choose Public group chat to message everyone, or select a profile for a private conversation.</p>
                        <p class="chat-privacy-note"><strong>Privacy note:</strong> private conversations are tied to the Google account you sign in with, but messages are not end-to-end encrypted. Do not share highly sensitive information.</p>
                        <div class="chat-controls">
                            <label for="chat-conversation">Conversation</label>
                            <select id="chat-conversation">
                                <option value="">Public group chat</option>
                            </select>
                        </div>
                        <ol class="chat-message-list" id="chat-message-list" aria-label="Chat messages" aria-live="polite"></ol>
                        <form class="chat-form" id="chat-form">
                            <textarea id="chat-message" name="message" maxlength="1000" placeholder="Write a message..." required></textarea>
                            <button class="add-button" id="chat-send" type="submit">Send</button>
                        </form>
                        <p class="chat-status" id="chat-status" role="status" aria-live="polite"></p>
                    </section>
                </div>
                <p class="status" id="planner-status" role="status" aria-live="polite">Connecting to the shared schedule...</p>
            </section>
        </main>
        <dialog class="settings-dialog" id="settings-dialog" aria-labelledby="settings-heading">
            <div class="settings-heading">
                <h2 id="settings-heading">Settings</h2>
                <button class="quiet-button" id="settings-close" type="button">Close</button>
            </div>
            <label class="setting-row" for="show-active">
                <input id="show-active" type="checkbox" checked>
                <span><strong>Show me in the online list</strong><small>Your profile is visible while this browser is active. Inactive sessions disappear after about a minute.</small></span>
            </label>
            <button class="dialog-done" id="settings-done" type="button">Done</button>
        </dialog>
        <dialog class="admin-dialog" id="admin-dialog" aria-labelledby="admin-heading">
            <div class="settings-heading">
                <h2 id="admin-heading">Admin panel</h2>
                <button class="quiet-button" id="admin-close" type="button">Close</button>
            </div>
            <form class="admin-login-form" id="admin-login-form">
                <p class="profile-intro">Enter the admin passcode to manage the private kindness scoreboard.</p>
                <div class="field">
                    <label for="admin-passcode">Passcode</label>
                    <input id="admin-passcode" name="passcode" type="password" autocomplete="current-password" required>
                </div>
                <button class="add-button" type="submit">Unlock admin panel</button>
            </form>
            <section id="admin-scoreboard" hidden>
                <div class="settings-heading">
                    <h3>Kindness scoreboard</h3>
                    <button class="quiet-button" id="admin-logout" type="button">Log out</button>
                </div>
                <form class="admin-score-form" id="admin-score-form">
                    <div class="field">
                        <label for="score-person">Person</label>
                        <select id="score-person" name="personKey" required></select>
                    </div>
                    <div class="field">
                        <label for="score-points">Points</label>
                        <input id="score-points" name="points" type="number" min="1" max="100" value="1" required>
                    </div>
                    <div class="field">
                        <label for="score-direction">Adjust</label>
                        <select id="score-direction" name="direction">
                            <option value="1">Add</option>
                            <option value="-1">Subtract</option>
                        </select>
                    </div>
                    <div class="field">
                        <label for="score-reason">Note (optional)</label>
                        <input id="score-reason" name="reason" maxlength="200" placeholder="What happened?">
                    </div>
                    <button class="add-button" type="submit">Record points</button>
                </form>
                <h3>Scores</h3>
                <ol class="admin-score-list" id="admin-score-list"></ol>
                <h3>Recent point changes</h3>
                <ol class="admin-score-events" id="admin-score-events"></ol>
                <h3>Access roster</h3>
                <p class="dialog-copy">Only admins receive an access code. Members get a code only if they are promoted to admin. Codes are shown once; share them privately.</p>
                <form class="admin-person-form" id="admin-person-form">
                    <div class="field">
                        <label for="new-person-name">Name</label>
                        <input id="new-person-name" name="displayName" maxlength="60" required>
                    </div>
                    <div class="field">
                        <label for="new-person-admin">Access level</label>
                        <select id="new-person-admin" name="isAdmin">
                            <option value="false">Member</option>
                            <option value="true">Admin</option>
                        </select>
                    </div>
                    <button class="add-button" type="submit">Add person</button>
                </form>
                <div class="access-code-result" id="access-code-result" hidden></div>
                <ul class="admin-roster" id="admin-roster"></ul>
            </section>
            <p class="admin-status" id="admin-status" role="status" aria-live="polite"></p>
        </dialog>
        <dialog class="admin-dialog" id="install-dialog" aria-labelledby="install-heading">
            <div class="settings-heading">
                <h2 id="install-heading">Install 7-Diamond</h2>
                <button class="quiet-button" id="install-close" type="button">Close</button>
            </div>
            <p class="dialog-copy">Install this app for quick access. You need an internet connection and Google sign-in to open it. If you go offline while the planner is open, your changes are queued on this device until you reconnect.</p>
            <button class="dialog-done" id="install-confirm" type="button" hidden>Install app</button>
            <ol class="install-help" id="install-help">
                <li><strong>Android / Chrome:</strong> use the browser menu, then choose “Install app” or “Add to Home screen”.</li>
                <li><strong>iPhone / iPad:</strong> in Safari, tap Share, then “Add to Home Screen”.</li>
                <li><strong>Computer:</strong> in Chrome or Edge, use the install icon in the address bar or the browser menu.</li>
            </ol>
        </dialog>
        <footer>Sign in with Google to use the planner; admin tools also require an admin passcode.</footer>
    </div>
    <script>
        const legacyWeekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"];
        const tasksDay = "Tasks";
        const now = new Date();
        const todayKey = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
        const storageKey = "seven-diamond-planner-v1";
        const changeQueueKey = `${storageKey}-pending`;
        const profileStorageKey = "seven-diamond-profile-v1";
        const presencePreferenceKey = "seven-diamond-show-active";
        const page = document.querySelector(".page");
        const welcomeView = document.getElementById("welcome-view");
        const scheduleView = document.getElementById("schedule-view");
        const schedulePanel = document.getElementById("schedule-panel");
        const tasksPanel = document.getElementById("tasks-panel");
        const profilePanel = document.getElementById("profile-panel");
        const leaderboardPanel = document.getElementById("leaderboard-panel");
        const chatPanel = document.getElementById("chat-panel");
        const plannerStatus = document.getElementById("planner-status");
        const profileStatus = document.getElementById("profile-status");
        const settingsDialog = document.getElementById("settings-dialog");
        const adminDialog = document.getElementById("admin-dialog");
        const adminLoginForm = document.getElementById("admin-login-form");
        const adminScoreboard = document.getElementById("admin-scoreboard");
        const installDialog = document.getElementById("install-dialog");
        const showActiveCheckbox = document.getElementById("show-active");
        let selectedDate = todayKey;
        let calendarMonth = new Date(now.getFullYear(), now.getMonth(), 1);
        let editingEntry = null;
        let transitionRunning = false;
        let scheduleImageData = "";
        let adminPeople = [];
        let deferredInstallPrompt = null;
        let chatRefreshRunning = false;
        let chatRefreshPending = false;


        function emptyPlanner() {
            return { [selectedDate]: { schedule: [], tasks: [] }, [tasksDay]: { schedule: [], tasks: [] } };
        }

        function dateKey(date) {
            return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
        }

        function nextOccurrenceOfWeekday(dayName) {
            const weekdayIndex = legacyWeekdays.indexOf(dayName);
            const current = new Date(`${todayKey}T12:00:00`);
            const daysAhead = (weekdayIndex - ((current.getDay() + 6) % 7) + 7) % 7;
            current.setDate(current.getDate() + daysAhead);
            return dateKey(current);
        }

        function normalizePlannerDay(day, collection) {
            if (collection === "tasks") return tasksDay;
            return legacyWeekdays.includes(day) ? nextOccurrenceOfWeekday(day) : day;
        }

        function normalizePlanner(state) {
            const normalized = emptyPlanner();
            if (!state || typeof state !== "object") return normalized;
            for (const [day, sections] of Object.entries(state)) {
                if (!sections || typeof sections !== "object") continue;
                const scheduleDay = normalizePlannerDay(day, "schedule");
                if (/^\\d{4}-\\d{2}-\\d{2}$/.test(scheduleDay) || legacyWeekdays.includes(day)) {
                    if (!normalized[scheduleDay]) normalized[scheduleDay] = { schedule: [], tasks: [] };
                    if (Array.isArray(sections.schedule)) normalized[scheduleDay].schedule.push(...sections.schedule);
                }
                if (Array.isArray(sections.tasks)) normalized[tasksDay].tasks.push(...sections.tasks);
            }
            return normalized;
        }

        function loadLegacyPlanner() {
            try {
                const saved = JSON.parse(localStorage.getItem(storageKey) || "{}");
                return normalizePlanner(saved);
            } catch {
                return emptyPlanner();
            }
        }

        const legacyPlanner = loadLegacyPlanner();
        let planner = loadLegacyPlanner();
        let plannerRevision = -1;
        let latestRefreshRequest = 0;
        let migrationRunning = false;
        let flushingChanges = false;

        function hasPlannerEntries(state) {
            return Object.values(state).some((day) => day.schedule.length || day.tasks.length);
        }

        function loadPendingChanges() {
            try {
                const changes = JSON.parse(localStorage.getItem(changeQueueKey) || "[]");
                return Array.isArray(changes)
                    ? changes.map((change) => ({ ...change, day: normalizePlannerDay(change.day, change.collection) }))
                    : [];
            } catch {
                return [];
            }
        }

        function savePlannerCache() {
            try {
                localStorage.setItem(storageKey, JSON.stringify(planner));
                return true;
            } catch {
                return false;
            }
        }

        function savePendingChanges(changes) {
            try {
                localStorage.setItem(changeQueueKey, JSON.stringify(changes));
                return true;
            } catch {
                return false;
            }
        }

        async function flushPendingChanges() {
            if (flushingChanges) return false;
            const changes = loadPendingChanges();
            if (!changes.length) return true;
            flushingChanges = true;
            try {
                while (changes.length) {
                    const response = await fetch("/api/planner/change", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(changes[0])
                    });
                    if (!response.ok) throw new Error("Queued planner change failed.");
                    changes.shift();
                    if (!savePendingChanges(changes)) throw new Error("Could not update the offline queue.");
                }
                return true;
            } catch {
                return false;
            } finally {
                flushingChanges = false;
            }
        }

        async function refreshSharedPlanner(force = false) {
            if (!navigator.onLine) {
                if (!scheduleView.hidden) plannerStatus.textContent = "Offline. Changes are saved on this device and will sync when reconnected.";
                return false;
            }
            const requestId = ++latestRefreshRequest;
            try {
                const response = await fetch("/api/planner", { cache: "no-store" });
                if (!response.ok) throw new Error("Shared planner request failed.");
                const shared = await response.json();
                if (requestId !== latestRefreshRequest) return false;

                if (shared.revision === 0 && !migrationRunning && hasPlannerEntries(legacyPlanner)) {
                    migrationRunning = true;
                    try {
                        for (const [day, sections] of Object.entries(legacyPlanner)) {
                            for (const collection of ["schedule", "tasks"]) {
                                for (const item of sections[collection]) {
                                    const migration = await fetch("/api/planner/change", {
                                        method: "POST",
                                        headers: { "Content-Type": "application/json" },
                                        body: JSON.stringify({ action: "upsert", day, collection, item })
                                    });
                                    if (!migration.ok) throw new Error("Could not migrate the saved schedule.");
                                }
                            }
                        }
                        localStorage.removeItem(storageKey);
                    } finally {
                        migrationRunning = false;
                    }
                    return await refreshSharedPlanner(true);
                }

                if (loadPendingChanges().length) {
                    if (!await flushPendingChanges()) return false;
                    return await refreshSharedPlanner(true);
                }

                if (force ? shared.revision >= plannerRevision : shared.revision > plannerRevision) {
                    planner = normalizePlanner(shared.state);
                    plannerRevision = shared.revision;
                    savePlannerCache();
                    if (!scheduleView.hidden && !editingEntry) renderDay();
                }
                if (!scheduleView.hidden) plannerStatus.textContent = "Shared schedule is up to date.";
                return true;
            } catch {
                if (!scheduleView.hidden) plannerStatus.textContent = "Server unavailable. Changes stay on this device and will retry.";
                return false;
            }
        }

        async function savePlanner(change) {
            savePlannerCache();
            const changes = loadPendingChanges();
            changes.push(change);
            if (!savePendingChanges(changes)) {
                plannerStatus.textContent = "This change could not be saved for offline sync on this device.";
                return;
            }

            if (!navigator.onLine) {
                plannerStatus.textContent = "Offline. This change is saved here and will sync when reconnected.";
                return;
            }

            plannerStatus.textContent = "Syncing your change...";
            if (!await flushPendingChanges()) {
                plannerStatus.textContent = "Server unavailable. This change is saved here and will retry.";
                return;
            }
            await refreshSharedPlanner(true);
            plannerStatus.textContent = "Change shared with everyone using this link.";
        }

        function makeButton(label, className, ariaLabel, onClick) {
            const button = document.createElement("button");
            button.type = "button";
            button.className = className;
            button.textContent = label;
            button.setAttribute("aria-label", ariaLabel);
            button.addEventListener("click", onClick);
            return button;
        }

        function formatTime(value) {
            const [hour, minute] = value.split(":").map(Number);
            return new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" })
                .format(new Date(2000, 0, 1, hour, minute));
        }

        function makeTimeLabel(value) {
            const time = document.createElement("time");
            time.className = "entry-time";
            time.dateTime = value;
            time.textContent = formatTime(value);
            return time;
        }

        function makeEditor(entry, collection) {
            const form = document.createElement("form");
            form.className = collection === "tasks" ? "inline-editor task-editor" : "inline-editor";
            const title = document.createElement("input");
            title.type = "text";
            title.value = entry.title;
            title.maxLength = 90;
            title.required = true;
            title.setAttribute("aria-label", "Edit title");
            let time = null;
            if (collection === "schedule") {
                time = document.createElement("input");
                time.type = "time";
                time.value = entry.time;
                time.required = true;
                time.setAttribute("aria-label", "Edit time");
            }
            const save = document.createElement("button");
            save.type = "submit";
            save.className = "quiet-button";
            save.textContent = "Save";
            const cancel = makeButton("Cancel", "quiet-button", "Cancel editing", () => {
                editingEntry = null;
                renderDay();
            });
            form.append(title);
            if (time) form.append(time);
            form.append(save, cancel);
            form.addEventListener("submit", (event) => {
                event.preventDefault();
                const day = collection === "tasks" ? tasksDay : selectedDate;
                const items = planner[day][collection];
                const current = items.find((item) => item.id === entry.id);
                if (current) {
                    current.title = title.value.trim();
                    if (time) current.time = time.value;
                    editingEntry = null;
                    renderDay();
                    savePlanner({
                        action: "upsert",
                        day,
                        collection,
                        item: { ...current }
                    });
                }
            });
            return form;
        }

        function makeEntryActions(entry, collection) {
            const actions = document.createElement("div");
            actions.className = "entry-actions";
            actions.append(
                makeButton("Edit", "quiet-button", `Edit ${entry.title}`, () => {
                    editingEntry = { id: entry.id, collection };
                    renderDay();
                }),
                makeButton("Remove", "quiet-button remove", `Remove ${entry.title}`, () => {
                    const day = collection === "tasks" ? tasksDay : selectedDate;
                    planner[day][collection] = planner[day][collection]
                        .filter((item) => item.id !== entry.id);
                    renderDay();
                    savePlanner({ action: "remove", day, collection, itemId: entry.id });
                })
            );
            return actions;
        }

        function makeEmptyMessage(message) {
            const item = document.createElement("li");
            item.className = "empty-state";
            item.textContent = message;
            return item;
        }

        function renderSchedule() {
            const list = document.getElementById("schedule-list");
            const entries = [...ensurePlannerDay(selectedDate).schedule].sort((first, second) => first.time.localeCompare(second.time));
            list.replaceChildren();
            document.getElementById("schedule-count").textContent = `${entries.length} ${entries.length === 1 ? "event" : "events"}`;
            if (!entries.length) list.append(makeEmptyMessage("No events yet. Add one above."));

            for (const entry of entries) {
                const item = document.createElement("li");
                item.className = "entry-item";
                if (editingEntry?.id === entry.id && editingEntry.collection === "schedule") {
                    item.append(makeEditor(entry, "schedule"));
                } else {
                    const copy = document.createElement("div");
                    copy.className = "entry-copy";
                    const title = document.createElement("strong");
                    title.textContent = entry.title;
                    copy.append(title);
                    if (entry.imageData) {
                        const image = document.createElement("img");
                        image.className = "event-image";
                        image.src = entry.imageData;
                        image.alt = `${entry.title} image`;
                        copy.append(image);
                    }
                    item.append(makeTimeLabel(entry.time), copy, makeEntryActions(entry, "schedule"));
                }
                list.append(item);
            }
        }

        function renderTasks() {
            const list = document.getElementById("task-list");
            const entries = [...planner[tasksDay].tasks].sort((first, second) => {
                if (Boolean(first.completed) !== Boolean(second.completed)) return Number(first.completed) - Number(second.completed);
                return first.title.localeCompare(second.title);
            });
            list.replaceChildren();
            document.getElementById("tasks-count").textContent = `${entries.length} ${entries.length === 1 ? "task" : "tasks"}`;
            if (!entries.length) list.append(makeEmptyMessage("No tasks yet. Add one above."));

            for (const entry of entries) {
                const item = document.createElement("li");
                item.className = "entry-item";
                if (editingEntry?.id === entry.id && editingEntry.collection === "tasks") {
                    item.append(makeEditor(entry, "tasks"));
                } else {
                    const check = document.createElement("input");
                    check.className = "task-check";
                    check.type = "checkbox";
                    check.checked = Boolean(entry.completed);
                    check.setAttribute("aria-label", `Mark ${entry.title} complete`);
                    check.addEventListener("change", () => {
                        entry.completed = check.checked;
                        renderDay();
                        savePlanner({
                            action: "upsert",
                            day: tasksDay,
                            collection: "tasks",
                            item: { ...entry }
                        });
                    });
                    const copy = document.createElement("div");
                    copy.className = entry.completed ? "entry-copy is-complete" : "entry-copy";
                    const title = document.createElement("strong");
                    title.textContent = entry.title;
                    copy.append(title);
                    item.append(check, copy, makeEntryActions(entry, "tasks"));
                }
                list.append(item);
            }
        }

        function ensurePlannerDay(day) {
            if (!planner[day]) planner[day] = { schedule: [], tasks: [] };
            return planner[day];
        }

        function renderCalendar() {
            const monthHeading = document.getElementById("calendar-month-heading");
            const grid = document.getElementById("calendar-grid");
            monthHeading.textContent = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric" }).format(calendarMonth);
            grid.replaceChildren();

            const firstOfMonth = new Date(calendarMonth.getFullYear(), calendarMonth.getMonth(), 1);
            const gridStart = new Date(firstOfMonth);
            gridStart.setDate(gridStart.getDate() - firstOfMonth.getDay());
            const todayDate = dateKey(new Date());
            for (let index = 0; index < 42; index += 1) {
                const date = new Date(gridStart);
                date.setDate(gridStart.getDate() + index);
                const key = dateKey(date);
                const events = planner[key]?.schedule || [];
                const button = document.createElement("button");
                button.type = "button";
                button.className = "calendar-date";
                if (date.getMonth() !== calendarMonth.getMonth()) button.classList.add("is-outside-month");
                button.setAttribute("role", "gridcell");
                button.setAttribute("aria-pressed", String(key === selectedDate));
                button.setAttribute("aria-label", `${new Intl.DateTimeFormat(undefined, { dateStyle: "full" }).format(date)}, ${events.length} ${events.length === 1 ? "event" : "events"}`);
                if (key === todayDate) button.setAttribute("aria-current", "date");
                const dayNumber = document.createElement("span");
                dayNumber.className = "calendar-date-number";
                dayNumber.textContent = String(date.getDate());
                button.append(dayNumber);
                if (events.length) {
                    const eventCount = document.createElement("span");
                    eventCount.className = "calendar-event-count";
                    eventCount.textContent = `${events.length} ${events.length === 1 ? "event" : "events"}`;
                    button.append(eventCount);
                }
                button.addEventListener("click", () => {
                    selectedDate = key;
                    calendarMonth = new Date(date.getFullYear(), date.getMonth(), 1);
                    editingEntry = null;
                    renderDay();
                });
                grid.append(button);
            }
        }

        function changeCalendarMonth(amount) {
            const selected = new Date(`${selectedDate}T12:00:00`);
            const targetMonth = new Date(calendarMonth.getFullYear(), calendarMonth.getMonth() + amount, 1);
            const lastDay = new Date(targetMonth.getFullYear(), targetMonth.getMonth() + 1, 0).getDate();
            selected.setFullYear(targetMonth.getFullYear(), targetMonth.getMonth(), Math.min(selected.getDate(), lastDay));
            selectedDate = dateKey(selected);
            calendarMonth = targetMonth;
            editingEntry = null;
            renderDay();
        }

        function renderDay() {
            const selected = new Date(`${selectedDate}T12:00:00`);
            const day = ensurePlannerDay(selectedDate);
            document.getElementById("selected-day-heading").textContent = new Intl.DateTimeFormat(undefined, {
                weekday: "long", month: "long", day: "numeric", year: "numeric"
            }).format(selected);
            document.getElementById("day-count").textContent = `${day.schedule.length} ${day.schedule.length === 1 ? "event" : "events"}`;
            renderCalendar();
            renderSchedule();
            renderTasks();
        }

        function makeId() {
            return globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`;
        }

        const currentProfileId = window.PLANNER_ACCOUNT.profileId;
        let showInOnlineList = true;
        let currentProfile = { profileId: currentProfileId, username: "", avatarData: "", bio: "" };
        let profileNeedsSync = false;

        try {
            const savedProfile = JSON.parse(localStorage.getItem(profileStorageKey) || "null");
            if (savedProfile?.profileId === currentProfileId) {
                currentProfile = savedProfile;
                profileNeedsSync = Boolean(savedProfile.pending);
            }
            showInOnlineList = localStorage.getItem(presencePreferenceKey) !== "false";
        } catch {
            showInOnlineList = true;
        }

        function cacheCurrentProfile() {
            try {
                localStorage.setItem(profileStorageKey, JSON.stringify({ ...currentProfile, pending: profileNeedsSync }));
            } catch {
                profileStatus.textContent = "This profile could not be cached on this device.";
            }
        }

        function renderProfileForm() {
            document.getElementById("profile-username").value = currentProfile.username || "";
            document.getElementById("profile-bio").value = currentProfile.bio || "";
            const photo = document.getElementById("profile-photo-preview");
            const initials = document.getElementById("profile-initials");
            photo.hidden = !currentProfile.avatarData;
            photo.src = currentProfile.avatarData || "";
            initials.hidden = Boolean(currentProfile.avatarData);
            initials.textContent = (currentProfile.username || "7D").slice(0, 2).toUpperCase();
            showActiveCheckbox.checked = showInOnlineList;
        }

        async function saveProfileToServer() {
            if (!navigator.onLine) {
                profileNeedsSync = true;
                cacheCurrentProfile();
                return false;
            }
            const response = await fetch("/api/profiles", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(currentProfile)
            });
            if (!response.ok) throw new Error("Profile could not be saved to the shared database.");
            const result = await response.json();
            currentProfile = result.profile;
            profileNeedsSync = false;
            cacheCurrentProfile();
            renderProfileForm();
            return true;
        }

        async function initializeProfile(firstName) {
            if (!currentProfile.username) {
                currentProfile.username = firstName.toLowerCase().replace(/[^a-z0-9_.-]/g, "").slice(0, 24) || "member";
            }
            cacheCurrentProfile();
            renderProfileForm();
            if (!navigator.onLine) {
                profileStatus.textContent = "Using this device's saved profile while offline.";
                return;
            }

            try {
                const response = await fetch(`/api/profiles/${encodeURIComponent(currentProfileId)}`, { cache: "no-store" });
                if (response.ok) {
                    currentProfile = await response.json();
                    cacheCurrentProfile();
                    renderProfileForm();
                } else if (response.status === 404) {
                    await saveProfileToServer();
                } else {
                    throw new Error("Profile could not be loaded.");
                }
                profileStatus.textContent = "Profile is up to date.";
                await syncPresence();
            } catch {
                profileStatus.textContent = "Profile is saved on this device and will sync when online.";
            }
        }

        async function resizeProfilePhoto(file) {
            if (file.size > 8 * 1024 * 1024) throw new Error("Choose an image smaller than 8 MB.");
            const bitmap = await createImageBitmap(file);
            const side = 256;
            const scale = Math.min(side / bitmap.width, side / bitmap.height);
            const canvas = document.createElement("canvas");
            canvas.width = Math.max(1, Math.round(bitmap.width * scale));
            canvas.height = Math.max(1, Math.round(bitmap.height * scale));
            const context = canvas.getContext("2d");
            if (!context) throw new Error("This image could not be resized.");
            context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
            bitmap.close?.();
            return canvas.toDataURL("image/jpeg", 0.82);
        }

        async function resizeScheduleImage(file) {
            if (!file.type.startsWith("image/")) throw new Error("Choose an image file.");
            if (file.size > 8 * 1024 * 1024) throw new Error("Choose an image smaller than 8 MB.");
            const bitmap = await createImageBitmap(file);
            const side = 1200;
            const scale = Math.min(1, side / Math.max(bitmap.width, bitmap.height));
            const canvas = document.createElement("canvas");
            canvas.width = Math.max(1, Math.round(bitmap.width * scale));
            canvas.height = Math.max(1, Math.round(bitmap.height * scale));
            const context = canvas.getContext("2d");
            if (!context) {
                bitmap.close?.();
                throw new Error("This schedule image could not be resized.");
            }
            context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
            bitmap.close?.();
            for (let quality = 0.84; quality >= 0.45; quality -= 0.08) {
                const imageData = canvas.toDataURL("image/jpeg", quality);
                if (imageData.length <= 2_000_000) return imageData;
            }
            throw new Error("Choose a smaller or simpler image.");
        }

        function renderAdminScores(data) {
            const scores = document.getElementById("admin-score-list");
            const events = document.getElementById("admin-score-events");
            scores.replaceChildren();
            events.replaceChildren();
            if (!data.scores.length) {
                const empty = document.createElement("li");
                empty.textContent = "No points have been recorded yet.";
                scores.append(empty);
            }
            for (const score of data.scores) {
                const row = document.createElement("li");
                const name = document.createElement("span");
                const total = document.createElement("strong");
                name.textContent = score.personName;
                total.textContent = `${score.points} ${score.points === 1 ? "point" : "points"}`;
                total.className = score.points < 0 ? "score-negative" : "score-positive";
                row.append(name, total);
                scores.append(row);
            }
            if (!data.events.length) {
                const empty = document.createElement("li");
                empty.textContent = "No recent point changes.";
                events.append(empty);
            }
            for (const event of data.events) {
                const row = document.createElement("li");
                const amount = document.createElement("strong");
                const detail = document.createElement("span");
                const date = document.createElement("small");
                amount.textContent = `${event.pointsDelta > 0 ? "+" : ""}${event.pointsDelta}`;
                amount.className = event.pointsDelta < 0 ? "score-negative" : "score-positive";
                detail.textContent = ` ${event.personName}${event.reason ? ` — ${event.reason}` : ""}`;
                date.textContent = new Date(event.createdAt * 1000).toLocaleString();
                row.append(amount, detail, date);
                events.append(row);
            }
            document.getElementById("admin-status").textContent = data.source === "backup"
                ? "Showing the most recent scoreboard backup."
                : "";
        }

        async function refreshPublicLeaderboard() {
            const list = document.getElementById("public-score-list");
            const status = document.getElementById("leaderboard-status");
            status.textContent = "Loading leaderboard...";
            try {
                const response = await fetch("/api/leaderboard", { cache: "no-store" });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "The leaderboard could not be loaded.");
                list.replaceChildren();
                if (!result.scores.length) {
                    list.append(makeEmptyMessage("No active members have been added yet."));
                }
                result.scores.forEach((score, index) => {
                    const row = document.createElement("li");
                    const rank = document.createElement("span");
                    const name = document.createElement("span");
                    const total = document.createElement("strong");
                    rank.className = "public-score-rank";
                    rank.textContent = `#${index + 1}`;
                    name.className = "public-score-name";
                    name.textContent = score.personName;
                    total.className = "public-score-total";
                    total.textContent = `${score.points} ${score.points === 1 ? "point" : "points"}`;
                    row.append(rank, name, total);
                    list.append(row);
                });
                status.textContent = result.source === "backup"
                    ? "Showing the latest available backup totals."
                    : "Leaderboard is up to date.";
            } catch (error) {
                status.textContent = error.message || "The leaderboard is temporarily unavailable.";
            }
        }

        function renderChatMessages(messages) {
            const list = document.getElementById("chat-message-list");
            list.replaceChildren();
            if (!messages.length) {
                list.append(makeEmptyMessage("No messages yet. Start the conversation."));
                return;
            }
            for (const message of messages) {
                const row = document.createElement("li");
                const heading = document.createElement("div");
                const sender = document.createElement("strong");
                const sentAt = document.createElement("time");
                const body = document.createElement("p");
                row.className = `chat-message${message.senderProfileId === currentProfileId ? " is-own" : ""}`;
                heading.className = "chat-message-heading";
                sender.textContent = message.senderProfileId === currentProfileId ? "You" : message.senderName;
                sentAt.dateTime = new Date(message.createdAt * 1000).toISOString();
                sentAt.textContent = new Date(message.createdAt * 1000).toLocaleString();
                body.textContent = message.body;
                heading.append(sender, sentAt);
                row.append(heading, body);
                list.append(row);
            }
            list.scrollTop = list.scrollHeight;
        }

        async function refreshChatPanel() {
            if (chatPanel.hidden || !navigator.onLine) return;
            if (chatRefreshRunning) {
                chatRefreshPending = true;
                return;
            }
            chatRefreshRunning = true;
            const status = document.getElementById("chat-status");
            const conversation = document.getElementById("chat-conversation");
            status.textContent = "Refreshing chat...";
            try {
                const peopleResponse = await fetch("/api/chat/people", { cache: "no-store" });
                const peopleResult = await peopleResponse.json();
                if (!peopleResponse.ok) throw new Error(peopleResult.error || "The chat directory could not be loaded.");
                const people = peopleResult.people.filter((person) => person.profileId !== currentProfileId);
                const desiredOptions = [{ value: "", label: "Public group chat" }, ...people.map((person) => ({
                    value: person.profileId,
                    label: person.username
                }))];
                const directoryChanged = conversation.options.length !== desiredOptions.length
                    || desiredOptions.some((option, index) => {
                        const existing = conversation.options[index];
                        return !existing || existing.value !== option.value || existing.textContent !== option.label;
                    });
                if (directoryChanged) {
                    const selectedProfile = conversation.value;
                    conversation.replaceChildren();
                    for (const optionData of desiredOptions) {
                        const option = document.createElement("option");
                        option.value = optionData.value;
                        option.textContent = optionData.label;
                        conversation.append(option);
                    }
                    if ([...conversation.options].some((option) => option.value === selectedProfile)) {
                        conversation.value = selectedProfile;
                    }
                }
                const recipientProfileId = conversation.value;
                const query = new URLSearchParams({ profileId: currentProfileId });
                if (recipientProfileId) query.set("with", recipientProfileId);
                const messagesResponse = await fetch(`/api/chat/messages?${query}`, { cache: "no-store" });
                const messagesResult = await messagesResponse.json();
                if (!messagesResponse.ok) throw new Error(messagesResult.error || "Messages could not be loaded.");
                if (conversation.value !== recipientProfileId) return;
                renderChatMessages(messagesResult.messages);
                status.textContent = messagesResult.source === "backup"
                    ? "Showing messages from the latest available backup."
                    : `${recipientProfileId ? "Private conversation" : "Public group chat"} · latest 100 messages`;
            } catch (error) {
                status.textContent = error.message || "Chat is temporarily unavailable.";
            } finally {
                chatRefreshRunning = false;
                if (chatRefreshPending && !chatPanel.hidden) {
                    chatRefreshPending = false;
                    window.setTimeout(refreshChatPanel, 0);
                }
            }
        }

        function renderAdminPeople(people) {
            adminPeople = people;
            const roster = document.getElementById("admin-roster");
            const scorePerson = document.getElementById("score-person");
            roster.replaceChildren();
            scorePerson.replaceChildren();
            for (const person of people) {
                if (person.isActive) {
                    const option = document.createElement("option");
                    option.value = person.personKey;
                    option.textContent = person.displayName;
                    scorePerson.append(option);
                }
                const row = document.createElement("li");
                const name = document.createElement("span");
                const role = document.createElement("span");
                const actions = document.createElement("div");
                name.textContent = person.displayName;
                role.textContent = `${person.isAdmin ? "Admin" : "Member"} · ${person.isActive ? "Active" : "Disabled"}`;
                actions.className = "admin-roster-actions";
                actions.append(
                    makeButton(
                        person.isAdmin ? "Remove admin" : "Make admin",
                        "quiet-button",
                        `${person.isAdmin ? "Remove admin from" : "Make"} ${person.displayName}`,
                        () => updateRosterPerson(person, { isAdmin: !person.isAdmin })
                    )
                );
                if (person.isAdmin) {
                    actions.append(
                        makeButton(
                            "New code",
                            "quiet-button",
                            `Regenerate admin access code for ${person.displayName}`,
                            () => regeneratePersonCode(person)
                        )
                    );
                }
                actions.append(
                    makeButton(
                        person.isActive ? "Disable" : "Enable",
                        "quiet-button",
                        `${person.isActive ? "Disable" : "Enable"} ${person.displayName}`,
                        () => updateRosterPerson(person, { isActive: !person.isActive })
                    )
                );
                row.append(name, role, actions);
                roster.append(row);
            }
            if (!people.length) {
                const empty = document.createElement("li");
                empty.textContent = "No invited people yet.";
                roster.append(empty);
                const option = document.createElement("option");
                option.value = "";
                option.textContent = "Add a person first";
                scorePerson.append(option);
            }
        }

        function showGeneratedAccessCode(personName, accessCode) {
            const result = document.getElementById("access-code-result");
            result.replaceChildren();
            const label = document.createElement("p");
            label.textContent = `Copy and privately share ${personName}'s new access code. It cannot be viewed again.`;
            const code = document.createElement("code");
            code.textContent = accessCode;
            result.append(label, code);
            result.hidden = false;
        }

        async function updateRosterPerson(person, changes) {
            const status = document.getElementById("admin-status");
            status.textContent = `Updating ${person.displayName}...`;
            if (Object.prototype.hasOwnProperty.call(changes, "isAdmin")) {
                const result = document.getElementById("access-code-result");
                result.replaceChildren();
                result.hidden = true;
            }
            try {
                const response = await fetch(`/api/admin/people/${encodeURIComponent(person.personKey)}`, {
                    method: "PATCH",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(changes)
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "The roster update failed.");
                if (result.accessCode) showGeneratedAccessCode(person.displayName, result.accessCode);
                await refreshAdminPanel();
                status.textContent = result.accessCode
                    ? `${person.displayName} is now an admin. Copy the new access code above.`
                    : `${person.displayName}'s access was updated.`;
            } catch (error) {
                status.textContent = error.message || "The roster update failed.";
            }
        }

        async function regeneratePersonCode(person) {
            const status = document.getElementById("admin-status");
            status.textContent = `Generating a new code for ${person.displayName}...`;
            try {
                const response = await fetch(`/api/admin/people/${encodeURIComponent(person.personKey)}/regenerate-code`, {
                    method: "POST"
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "The access code could not be regenerated.");
                showGeneratedAccessCode(person.displayName, result.accessCode);
                status.textContent = "The previous code is no longer valid.";
            } catch (error) {
                status.textContent = error.message || "The access code could not be regenerated.";
            }
        }

        async function refreshAdminPanel() {
            const [scoresResponse, peopleResponse] = await Promise.all([
                fetch("/api/admin/scores", { cache: "no-store" }),
                fetch("/api/admin/people", { cache: "no-store" })
            ]);
            const scores = await scoresResponse.json();
            const roster = await peopleResponse.json();
            if (scoresResponse.status === 401 || peopleResponse.status === 401) {
                adminScoreboard.hidden = true;
                adminLoginForm.hidden = false;
                throw new Error("Admin session expired. Enter the passcode again.");
            }
            if (!scoresResponse.ok) throw new Error(scores.error || "The scoreboard could not be loaded.");
            if (!peopleResponse.ok) throw new Error(roster.error || "The access roster could not be loaded.");
            renderAdminScores(scores);
            renderAdminPeople(roster.people);
        }

        async function openAdminPanel() {
            adminLoginForm.hidden = true;
            adminScoreboard.hidden = true;
            document.getElementById("admin-status").textContent = "Checking admin access...";
            adminDialog.showModal();
            try {
                const response = await fetch("/api/admin/session", { cache: "no-store" });
                const state = await response.json();
                if (!response.ok) throw new Error(state.error || "Admin access could not be checked.");
                if (state.authenticated) {
                    adminScoreboard.hidden = false;
                    await refreshAdminPanel();
                } else {
                    adminLoginForm.hidden = false;
                    document.getElementById("admin-status").textContent = "";
                    document.getElementById("admin-passcode").focus();
                }
            } catch (error) {
                document.getElementById("admin-status").textContent = error.message || "Admin access is unavailable.";
            }
        }

        adminLoginForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            const passcode = document.getElementById("admin-passcode");
            const status = document.getElementById("admin-status");
            status.textContent = "Checking access code...";
            try {
                const response = await fetch("/api/access/login", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ accessCode: passcode.value })
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "Admin access could not be opened.");
                passcode.value = "";
                if (!result.isAdmin) throw new Error("This code is for member access, not admin access.");
                adminLoginForm.hidden = true;
                adminScoreboard.hidden = false;
                await refreshAdminPanel();
            } catch (error) {
                status.textContent = error.message || "Admin access could not be opened.";
            }
        });

        document.getElementById("admin-logout").addEventListener("click", async () => {
            const status = document.getElementById("admin-status");
            try {
                const response = await fetch("/api/access/logout", { method: "POST" });
                if (!response.ok) throw new Error("Could not close the admin session.");
                adminScoreboard.hidden = true;
                adminLoginForm.hidden = false;
                document.getElementById("admin-passcode").value = "";
                status.textContent = "You are signed out.";
            } catch (error) {
                status.textContent = error.message || "Could not close the admin session.";
            }
        });

        document.getElementById("admin-score-form").addEventListener("submit", async (event) => {
            event.preventDefault();
            const form = event.currentTarget;
            if (!form.reportValidity()) return;
            const values = new FormData(form);
            const points = Number(values.get("points"));
            const pointsDelta = points * Number(values.get("direction"));
            const status = document.getElementById("admin-status");
            status.textContent = "Recording point change...";
            try {
                const response = await fetch("/api/admin/scores", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        personKey: values.get("personKey"),
                        pointsDelta,
                        reason: values.get("reason")
                    })
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "The point change could not be saved.");
                document.getElementById("score-reason").value = "";
                await refreshAdminPanel();
                status.textContent = "Point change saved.";
            } catch (error) {
                status.textContent = error.message || "The point change could not be saved.";
            }
        });

        document.getElementById("admin-person-form").addEventListener("submit", async (event) => {
            event.preventDefault();
            const form = event.currentTarget;
            if (!form.reportValidity()) return;
            const values = new FormData(form);
            const status = document.getElementById("admin-status");
            const codeResult = document.getElementById("access-code-result");
            codeResult.replaceChildren();
            codeResult.hidden = true;
            status.textContent = "Adding person...";
            try {
                const response = await fetch("/api/admin/people", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        displayName: values.get("displayName"),
                        isAdmin: values.get("isAdmin") === "true"
                    })
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "The person could not be added.");
                form.reset();
                if (result.accessCode) {
                    showGeneratedAccessCode(result.person.displayName, result.accessCode);
                }
                await refreshAdminPanel();
                status.textContent = result.accessCode
                    ? "Admin added. Copy the access code now."
                    : "Member added. No access code was issued.";
            } catch (error) {
                status.textContent = error.message || "The person could not be added.";
            }
        });

        function openInstallHelp() {
            const installButton = document.getElementById("install-confirm");
            installButton.hidden = !deferredInstallPrompt;
            installDialog.showModal();
        }

        document.getElementById("install-button").addEventListener("click", openInstallHelp);
        document.getElementById("install-close").addEventListener("click", () => installDialog.close());
        document.getElementById("install-confirm").addEventListener("click", async () => {
            if (!deferredInstallPrompt) return;
            deferredInstallPrompt.prompt();
            await deferredInstallPrompt.userChoice;
            deferredInstallPrompt = null;
            document.getElementById("install-confirm").hidden = true;
        });
        window.addEventListener("beforeinstallprompt", (event) => {
            event.preventDefault();
            deferredInstallPrompt = event;
        });
        window.addEventListener("appinstalled", () => {
            deferredInstallPrompt = null;
            document.getElementById("install-button").textContent = "App installed";
            document.getElementById("install-confirm").hidden = true;
        });

        function renderPresence(users) {
            const list = document.getElementById("online-users");
            list.replaceChildren();
            document.getElementById("online-count").textContent = `${users.length} online`;
            for (const user of users) {
                const item = document.createElement("li");
                item.className = "presence-user";
                const avatar = document.createElement("span");
                avatar.className = "presence-avatar";
                if (user.avatarData) {
                    const image = document.createElement("img");
                    image.src = user.avatarData;
                    image.alt = "";
                    avatar.append(image);
                } else {
                    avatar.textContent = user.username.slice(0, 2).toUpperCase();
                }
                const name = document.createElement("span");
                name.textContent = user.username + (user.profileId === currentProfileId ? " (you)" : "");
                item.append(avatar, name);
                list.append(item);
            }
        }

        async function refreshPresence() {
            if (!navigator.onLine || scheduleView.hidden) return;
            try {
                const response = await fetch("/api/presence", { cache: "no-store" });
                if (response.ok) renderPresence((await response.json()).users);
            } catch {
                document.getElementById("online-count").textContent = "Online status unavailable";
            }
        }

        async function syncPresence() {
            if (!navigator.onLine || !currentProfile.username) return;
            const active = showInOnlineList && document.visibilityState === "visible" && !scheduleView.hidden;
            try {
                const response = await fetch("/api/presence", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ profileId: currentProfileId, active })
                });
                if (response.ok) await refreshPresence();
            } catch {
                return;
            }
        }

        function switchPlannerView(view) {
            const showProfile = view === "profile";
            const showTasks = view === "tasks";
            const showLeaderboard = view === "leaderboard";
            const showChat = view === "chat";
            schedulePanel.hidden = showProfile || showTasks || showLeaderboard || showChat;
            tasksPanel.hidden = showProfile || !showTasks;
            profilePanel.hidden = !showProfile;
            leaderboardPanel.hidden = !showLeaderboard;
            chatPanel.hidden = !showChat;
            document.getElementById("schedule-tab").setAttribute("aria-selected", String(!showProfile && !showTasks && !showLeaderboard && !showChat));
            document.getElementById("tasks-tab").setAttribute("aria-selected", String(showTasks));
            document.getElementById("leaderboard-tab").setAttribute("aria-selected", String(showLeaderboard));
            document.getElementById("chat-tab").setAttribute("aria-selected", String(showChat));
            document.getElementById("profile-tab").setAttribute("aria-selected", String(showProfile));
            if (showProfile) {
                renderProfileForm();
                document.getElementById("profile-username").focus();
            } else if (showTasks) {
                document.getElementById("task-title").focus();
            } else if (showLeaderboard) {
                refreshPublicLeaderboard();
                document.getElementById("leaderboard-tab").focus();
            } else if (showChat) {
                refreshChatPanel();
                document.getElementById("chat-message").focus();
            } else {
                document.getElementById("selected-day-heading").focus();
            }
        }

        function openSchedule(firstName) {
            welcomeView.hidden = true;
            scheduleView.hidden = false;
            page.classList.add("is-planning");
            document.getElementById("planner-greeting").textContent = `Welcome, ${firstName}. Choose a date to add events, or use your separate to-do list.`;
            document.querySelector(".topbar .eyebrow").textContent = "CALENDAR + TO-DO LIST";
            document.title = "Your Planner | 7-Diamond";
            renderDay();
            document.getElementById("planner-heading").focus();
            initializeProfile(firstName);
            if (!navigator.onLine) {
                plannerStatus.textContent = "Offline. Changes are saved on this device and will sync when reconnected.";
            }

            if (window.matchMedia("(prefers-reduced-motion: reduce)").matches || typeof scheduleView.animate !== "function") {
                transitionRunning = false;
                return;
            }

            const entrance = scheduleView.animate(
                [
                    { opacity: 0, transform: "translateY(14px)" },
                    { opacity: 1, transform: "translateY(0)" }
                ],
                { duration: 360, easing: "cubic-bezier(0.2, 0.7, 0.2, 1)" }
            );
            entrance.onfinish = () => { transitionRunning = false; };
        }

        document.getElementById("signed-in-account").textContent = `Signed in as ${window.PLANNER_ACCOUNT.email}`;
        document.getElementById("open-planner").addEventListener("click", () => {
            const displayName = window.PLANNER_ACCOUNT.displayName || window.PLANNER_ACCOUNT.email.split("@")[0];
            openSchedule(displayName.split(/\\s+/)[0]);
        });
        document.getElementById("account-sign-out").addEventListener("click", () => {
            window.location.assign("/auth/google/logout");
        });

        document.getElementById("schedule-tab").addEventListener("click", () => switchPlannerView("schedule"));
        document.getElementById("tasks-tab").addEventListener("click", () => switchPlannerView("tasks"));
        document.getElementById("leaderboard-tab").addEventListener("click", () => switchPlannerView("leaderboard"));
        document.getElementById("chat-tab").addEventListener("click", () => switchPlannerView("chat"));
        document.getElementById("profile-tab").addEventListener("click", () => switchPlannerView("profile"));
        document.getElementById("chat-conversation").addEventListener("change", refreshChatPanel);
        document.getElementById("chat-form").addEventListener("submit", async (event) => {
            event.preventDefault();
            const form = event.currentTarget;
            if (!form.reportValidity()) return;
            if (!navigator.onLine) {
                document.getElementById("chat-status").textContent = "Connect to the internet to send chat messages.";
                return;
            }
            const messageInput = document.getElementById("chat-message");
            const sendButton = document.getElementById("chat-send");
            const recipientProfileId = document.getElementById("chat-conversation").value;
            sendButton.disabled = true;
            document.getElementById("chat-status").textContent = "Sending message...";
            try {
                const response = await fetch("/api/chat/messages", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        profileId: currentProfileId,
                        recipientProfileId,
                        body: messageInput.value
                    })
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "The message could not be sent.");
                messageInput.value = "";
                await refreshChatPanel();
                document.getElementById("chat-status").textContent = result.warning
                    ? result.warning
                    : `Message sent to ${recipientProfileId ? "private chat" : "group chat"}.`;
            } catch (error) {
                document.getElementById("chat-status").textContent = error.message || "The message could not be sent.";
            } finally {
                sendButton.disabled = false;
            }
        });
        document.getElementById("calendar-previous").addEventListener("click", () => changeCalendarMonth(-1));
        document.getElementById("calendar-next").addEventListener("click", () => changeCalendarMonth(1));
        document.getElementById("calendar-today").addEventListener("click", () => {
            selectedDate = todayKey;
            calendarMonth = new Date(now.getFullYear(), now.getMonth(), 1);
            editingEntry = null;
            renderDay();
        });
        document.getElementById("settings-button").addEventListener("click", () => settingsDialog.showModal());
        document.getElementById("settings-close").addEventListener("click", () => settingsDialog.close());
        document.getElementById("settings-done").addEventListener("click", () => settingsDialog.close());
        document.getElementById("admin-button").addEventListener("click", openAdminPanel);
        document.getElementById("admin-close").addEventListener("click", () => adminDialog.close());

        showActiveCheckbox.checked = showInOnlineList;
        showActiveCheckbox.addEventListener("change", () => {
            showInOnlineList = showActiveCheckbox.checked;
            try {
                localStorage.setItem(presencePreferenceKey, String(showInOnlineList));
            } catch {
                plannerStatus.textContent = "The visibility setting could not be saved on this device.";
            }
            syncPresence();
        });

        document.getElementById("profile-photo-input").addEventListener("change", async (event) => {
            const input = event.currentTarget;
            const file = input.files?.[0];
            if (!file) return;
            profileStatus.textContent = "Preparing picture...";
            try {
                currentProfile.avatarData = await resizeProfilePhoto(file);
                profileNeedsSync = true;
                cacheCurrentProfile();
                renderProfileForm();
                if (navigator.onLine) {
                    await saveProfileToServer();
                    profileStatus.textContent = "Picture saved to your profile.";
                    await refreshPresence();
                } else {
                    profileStatus.textContent = "Picture saved here; it will sync when online.";
                }
            } catch (error) {
                profileStatus.textContent = error.message || "The picture could not be saved.";
            }
            input.value = "";
        });

        document.getElementById("profile-form").addEventListener("submit", async (event) => {
            event.preventDefault();
            const usernameInput = document.getElementById("profile-username");
            if (!usernameInput.reportValidity()) return;
            currentProfile.username = usernameInput.value.trim();
            currentProfile.bio = document.getElementById("profile-bio").value.trim();
            profileNeedsSync = true;
            cacheCurrentProfile();
            renderProfileForm();
            if (!navigator.onLine) {
                profileStatus.textContent = "Profile saved here; it will sync when online.";
                return;
            }
            profileStatus.textContent = "Saving profile...";
            try {
                await saveProfileToServer();
                profileStatus.textContent = "Profile saved for everyone using this link.";
                await syncPresence();
                await refreshPresence();
            } catch {
                profileNeedsSync = true;
                cacheCurrentProfile();
                profileStatus.textContent = "Profile is saved on this device and will retry when online.";
            }
        });

        document.getElementById("schedule-image").addEventListener("change", async (event) => {
            const input = event.currentTarget;
            const file = input.files?.[0];
            const preview = document.getElementById("schedule-image-preview");
            if (!file) {
                scheduleImageData = "";
                preview.hidden = true;
                preview.removeAttribute("src");
                return;
            }
            try {
                scheduleImageData = await resizeScheduleImage(file);
                preview.src = scheduleImageData;
                preview.hidden = false;
            } catch (error) {
                scheduleImageData = "";
                preview.hidden = true;
                preview.removeAttribute("src");
                plannerStatus.textContent = error.message || "That schedule image could not be prepared.";
                input.value = "";
            }
        });

        document.getElementById("schedule-form").addEventListener("submit", (event) => {
            event.preventDefault();
            const form = event.currentTarget;
            const values = new FormData(form);
            const day = selectedDate;
            const entry = {
                id: makeId(),
                title: values.get("title").trim(),
                time: values.get("time"),
                ...(scheduleImageData ? { imageData: scheduleImageData } : {})
            };
            ensurePlannerDay(day).schedule.push(entry);
            form.reset();
            scheduleImageData = "";
            document.getElementById("schedule-image-preview").hidden = true;
            document.getElementById("schedule-image-preview").removeAttribute("src");
            renderDay();
            savePlanner({ action: "upsert", day, collection: "schedule", item: entry });
            document.getElementById("schedule-title").focus();
        });

        document.getElementById("task-form").addEventListener("submit", (event) => {
            event.preventDefault();
            const form = event.currentTarget;
            const values = new FormData(form);
            const day = tasksDay;
            const entry = {
                id: makeId(),
                title: values.get("title").trim(),
                time: "",
                completed: false
            };
            planner[day].tasks.push(entry);
            form.reset();
            renderDay();
            savePlanner({ action: "upsert", day, collection: "tasks", item: entry });
            document.getElementById("task-title").focus();
        });

        refreshSharedPlanner();
        window.setInterval(() => {
            if (document.visibilityState === "visible") refreshSharedPlanner();
        }, 2000);
        window.setInterval(() => {
            if (document.visibilityState === "visible") {
                syncPresence();
                refreshPresence();
            }
        }, 15000);
        window.setInterval(() => {
            if (document.visibilityState === "visible") refreshChatPanel();
        }, 5000);
        window.addEventListener("focus", () => {
            refreshSharedPlanner();
            syncPresence();
            refreshPresence();
            refreshChatPanel();
        });
        document.addEventListener("visibilitychange", () => {
            if (document.visibilityState === "visible") {
                syncPresence();
                refreshPresence();
                refreshChatPanel();
            }
        });
        window.addEventListener("online", async () => {
            await refreshSharedPlanner(true);
            if (profileNeedsSync) {
                try {
                    await saveProfileToServer();
                    profileStatus.textContent = "Your offline profile changes are synced.";
                } catch {
                    profileStatus.textContent = "Profile sync failed and will retry while online.";
                }
            }
            await syncPresence();
            await refreshPresence();
            await refreshChatPanel();
        });
        window.addEventListener("offline", () => {
            if (!scheduleView.hidden) plannerStatus.textContent = "Offline. Changes are saved on this device and will sync when reconnected.";
            if (!chatPanel.hidden) document.getElementById("chat-status").textContent = "Chat needs an internet connection.";
        });

        if ("serviceWorker" in navigator && window.isSecureContext) {
            navigator.serviceWorker.register("/service-worker.js").catch(() => {});
        }
    </script>
</body>
</html>"""
    account_json = json.dumps(
        {
            "email": session.get("google_email", ""),
            "displayName": session.get("google_display_name", ""),
            "profileId": session["profile_id"],
        }
    ).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    page = page.replace(
        "    <script>\n        const legacyWeekdays",
        f"    <script>window.PLANNER_ACCOUNT = {account_json};</script>\n"
        "    <script>\n        const legacyWeekdays",
    )
    return Response(page, mimetype="text/html", headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    app.run(debug=True, port=9999)  # We are forcing port 9999
