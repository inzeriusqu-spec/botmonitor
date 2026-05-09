import sqlite3
import json
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).parent / "monitor.db"


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS subscribers (
            user_id      INTEGER PRIMARY KEY,
            username     TEXT,
            first_name   TEXT,
            subscribed   INTEGER NOT NULL DEFAULT 1,
            min_priority TEXT NOT NULL DEFAULT 'низкий',
            preferences  TEXT NOT NULL DEFAULT '{}',
            joined_at    TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_sites (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id          INTEGER NOT NULL,
            name             TEXT NOT NULL,
            url              TEXT NOT NULL,
            selector         TEXT,
            interval_minutes INTEGER NOT NULL DEFAULT 60,
            active           INTEGER NOT NULL DEFAULT 1,
            added_at         TEXT NOT NULL,
            UNIQUE(user_id, url)
        );

        CREATE TABLE IF NOT EXISTS snapshots (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            site_id      INTEGER NOT NULL,
            content_hash TEXT NOT NULL,
            raw_text     TEXT NOT NULL,
            checked_at   TEXT NOT NULL,
            FOREIGN KEY(site_id) REFERENCES user_sites(id)
        );

        CREATE TABLE IF NOT EXISTS notification_history (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL,
            site_id      INTEGER NOT NULL,
            priority     TEXT NOT NULL,
            category     TEXT NOT NULL DEFAULT 'общее',
            headline     TEXT NOT NULL,
            summary      TEXT NOT NULL DEFAULT '',
            tg_message_id INTEGER,
            feedback     TEXT,
            sent_at      TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS pending_notifications (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL,
            site_id         INTEGER NOT NULL,
            site_name       TEXT NOT NULL,
            site_url        TEXT NOT NULL,
            priority        TEXT NOT NULL,
            category        TEXT NOT NULL DEFAULT 'общее',
            headline        TEXT NOT NULL,
            summary         TEXT NOT NULL DEFAULT '',
            recommendations TEXT NOT NULL DEFAULT '',
            created_at      TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS muted_categories (
            user_id  INTEGER NOT NULL,
            category TEXT NOT NULL,
            PRIMARY KEY (user_id, category)
        );
    """)

    _migrate_notification_history(conn)
    conn.commit()
    conn.close()


def _migrate_notification_history(conn: sqlite3.Connection):
    """Добавляет новые колонки в существующую таблицу, если их нет."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(notification_history)")}
    migrations = [
        ("category",      "TEXT NOT NULL DEFAULT 'общее'"),
        ("summary",       "TEXT NOT NULL DEFAULT ''"),
        ("tg_message_id", "INTEGER"),
        ("feedback",      "TEXT"),
    ]
    for col, definition in migrations:
        if col not in cols:
            conn.execute(f"ALTER TABLE notification_history ADD COLUMN {col} {definition}")


def add_subscriber(user_id: int, username: str, first_name: str) -> bool:
    conn = get_conn()
    now = datetime.now().isoformat(sep=" ", timespec="seconds")
    existing = conn.execute(
        "SELECT user_id, subscribed FROM subscribers WHERE user_id = ?", (user_id,)
    ).fetchone()
    if existing:
        if existing["subscribed"]:
            conn.close()
            return False
        conn.execute(
            "UPDATE subscribers SET subscribed=1, username=?, first_name=? WHERE user_id=?",
            (username, first_name, user_id),
        )
    else:
        conn.execute(
            "INSERT INTO subscribers (user_id, username, first_name, subscribed, joined_at) VALUES (?,?,?,1,?)",
            (user_id, username, first_name, now),
        )
    conn.commit()
    conn.close()
    return True


def remove_subscriber(user_id: int) -> bool:
    conn = get_conn()
    row = conn.execute("SELECT subscribed FROM subscribers WHERE user_id=?", (user_id,)).fetchone()
    if not row or not row["subscribed"]:
        conn.close()
        return False
    conn.execute("UPDATE subscribers SET subscribed=0 WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()
    return True


def is_subscribed(user_id: int) -> bool:
    conn = get_conn()
    row = conn.execute("SELECT subscribed FROM subscribers WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return bool(row and row["subscribed"])


def get_all_subscribers() -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT user_id, username, first_name, min_priority, preferences FROM subscribers WHERE subscribed=1"
    ).fetchall()
    conn.close()
    result = []
    for r in rows:
        prefs = json.loads(r["preferences"] or "{}")
        result.append({
            "user_id": r["user_id"],
            "username": r["username"],
            "first_name": r["first_name"],
            "min_priority": r["min_priority"],
            "preferences": prefs,
        })
    return result


def get_user_prefs(user_id: int) -> dict:
    conn = get_conn()
    row = conn.execute(
        "SELECT preferences, min_priority, first_name FROM subscribers WHERE user_id=?", (user_id,)
    ).fetchone()
    conn.close()
    if not row:
        return {}
    prefs = json.loads(row["preferences"] or "{}")
    prefs["min_priority"] = row["min_priority"]
    prefs["first_name"] = row["first_name"] or ""
    return prefs


def update_user_prefs(user_id: int, prefs: dict):
    min_priority = prefs.pop("min_priority", None)
    prefs.pop("first_name", None)
    conn = get_conn()
    if min_priority:
        conn.execute(
            "UPDATE subscribers SET min_priority=?, preferences=? WHERE user_id=?",
            (min_priority, json.dumps(prefs, ensure_ascii=False), user_id),
        )
    else:
        conn.execute(
            "UPDATE subscribers SET preferences=? WHERE user_id=?",
            (json.dumps(prefs, ensure_ascii=False), user_id),
        )
    conn.commit()
    conn.close()


def add_user_site(user_id: int, name: str, url: str, selector: str | None, interval: int = 60) -> int | None:
    conn = get_conn()
    now = datetime.now().isoformat(sep=" ", timespec="seconds")
    try:
        cur = conn.execute(
            """INSERT INTO user_sites (user_id, name, url, selector, interval_minutes, active, added_at)
               VALUES (?,?,?,?,?,1,?)""",
            (user_id, name, url, selector, interval, now),
        )
        site_id = cur.lastrowid
        conn.commit()
        conn.close()
        return site_id
    except sqlite3.IntegrityError:
        conn.close()
        return None


def remove_user_site(user_id: int, site_id: int) -> bool:
    conn = get_conn()
    conn.execute("UPDATE user_sites SET active=0 WHERE id=? AND user_id=?", (site_id, user_id))
    changed = conn.total_changes
    conn.commit()
    conn.close()
    return changed > 0


def get_user_sites(user_id: int) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM user_sites WHERE user_id=? AND active=1 ORDER BY added_at", (user_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_active_sites() -> list[dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM user_sites WHERE active=1").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_snapshot(site_id: int) -> dict | None:
    conn = get_conn()
    row = conn.execute(
        "SELECT content_hash, raw_text, checked_at FROM snapshots WHERE site_id=? ORDER BY id DESC LIMIT 1",
        (site_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def save_snapshot(site_id: int, content_hash: str, raw_text: str):
    now = datetime.now().isoformat(sep=" ", timespec="seconds")
    conn = get_conn()
    conn.execute("DELETE FROM snapshots WHERE site_id=?", (site_id,))
    conn.execute(
        "INSERT INTO snapshots (site_id, content_hash, raw_text, checked_at) VALUES (?,?,?,?)",
        (site_id, content_hash, raw_text, now),
    )
    conn.commit()
    conn.close()


def log_notification(user_id: int, site_id: int, priority: str, category: str,
                     headline: str, summary: str, tg_message_id: int | None = None) -> int:
    now = datetime.now().isoformat(sep=" ", timespec="seconds")
    conn = get_conn()
    cur = conn.execute(
        """INSERT INTO notification_history
           (user_id, site_id, priority, category, headline, summary, tg_message_id, sent_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (user_id, site_id, priority, category, headline, summary, tg_message_id, now),
    )
    notif_id = cur.lastrowid
    conn.commit()
    conn.close()
    return notif_id


def save_feedback(notification_id: int, feedback: str):
    """feedback: 'like' | 'dislike'"""
    conn = get_conn()
    conn.execute(
        "UPDATE notification_history SET feedback=? WHERE id=?", (feedback, notification_id)
    )
    conn.commit()
    conn.close()


def get_notification_by_id(notification_id: int) -> dict | None:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM notification_history WHERE id=?", (notification_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_user_feedback_profile(user_id: int) -> dict:
    """Возвращает профиль предпочтений пользователя на основе лайков/дизлайков."""
    conn = get_conn()

    liked = conn.execute(
        "SELECT category, COUNT(*) as cnt FROM notification_history WHERE user_id=? AND feedback='like' GROUP BY category",
        (user_id,),
    ).fetchall()
    disliked = conn.execute(
        "SELECT category, COUNT(*) as cnt FROM notification_history WHERE user_id=? AND feedback='dislike' GROUP BY category",
        (user_id,),
    ).fetchall()
    total_liked = conn.execute(
        "SELECT COUNT(*) as cnt FROM notification_history WHERE user_id=? AND feedback='like'", (user_id,)
    ).fetchone()["cnt"]
    total_disliked = conn.execute(
        "SELECT COUNT(*) as cnt FROM notification_history WHERE user_id=? AND feedback='dislike'", (user_id,)
    ).fetchone()["cnt"]
    total_feedback = total_liked + total_disliked

    liked_by_priority = conn.execute(
        "SELECT priority, COUNT(*) as cnt FROM notification_history WHERE user_id=? AND feedback='like' GROUP BY priority",
        (user_id,),
    ).fetchall()
    disliked_by_priority = conn.execute(
        "SELECT priority, COUNT(*) as cnt FROM notification_history WHERE user_id=? AND feedback='dislike' GROUP BY priority",
        (user_id,),
    ).fetchall()

    muted = conn.execute(
        "SELECT category FROM muted_categories WHERE user_id=?", (user_id,)
    ).fetchall()

    conn.close()

    return {
        "liked_categories": {r["category"]: r["cnt"] for r in liked},
        "disliked_categories": {r["category"]: r["cnt"] for r in disliked},
        "liked_priorities": {r["priority"]: r["cnt"] for r in liked_by_priority},
        "disliked_priorities": {r["priority"]: r["cnt"] for r in disliked_by_priority},
        "muted_categories": [r["category"] for r in muted],
        "total_liked": total_liked,
        "total_disliked": total_disliked,
        "like_rate": round(total_liked / total_feedback, 2) if total_feedback > 0 else None,
    }


def mute_category(user_id: int, category: str):
    conn = get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO muted_categories (user_id, category) VALUES (?,?)", (user_id, category)
    )
    conn.commit()
    conn.close()


def unmute_category(user_id: int, category: str):
    conn = get_conn()
    conn.execute("DELETE FROM muted_categories WHERE user_id=? AND category=?", (user_id, category))
    conn.commit()
    conn.close()


def add_pending_notification(user_id: int, site_id: int, site_name: str, site_url: str,
                             priority: str, category: str, headline: str,
                             summary: str, recommendations: str):
    now = datetime.now().isoformat(sep=" ", timespec="seconds")
    conn = get_conn()
    conn.execute(
        """INSERT INTO pending_notifications
           (user_id, site_id, site_name, site_url, priority, category, headline, summary, recommendations, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (user_id, site_id, site_name, site_url, priority, category, headline, summary, recommendations, now),
    )
    conn.commit()
    conn.close()


def get_pending_notifications(user_id: int) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM pending_notifications WHERE user_id=? ORDER BY created_at",
        (user_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_pending_user_ids() -> list[int]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT DISTINCT user_id FROM pending_notifications"
    ).fetchall()
    conn.close()
    return [r["user_id"] for r in rows]


def clear_pending_notifications(user_id: int):
    conn = get_conn()
    conn.execute("DELETE FROM pending_notifications WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()


def get_notification_stats(user_id: int) -> dict:
    conn = get_conn()
    total = conn.execute(
        "SELECT COUNT(*) as cnt FROM notification_history WHERE user_id=?", (user_id,)
    ).fetchone()["cnt"]
    by_priority = conn.execute(
        "SELECT priority, COUNT(*) as cnt FROM notification_history WHERE user_id=? GROUP BY priority",
        (user_id,),
    ).fetchall()
    last = conn.execute(
        "SELECT sent_at FROM notification_history WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,)
    ).fetchone()
    liked = conn.execute(
        "SELECT COUNT(*) as cnt FROM notification_history WHERE user_id=? AND feedback='like'", (user_id,)
    ).fetchone()["cnt"]
    disliked = conn.execute(
        "SELECT COUNT(*) as cnt FROM notification_history WHERE user_id=? AND feedback='dislike'", (user_id,)
    ).fetchone()["cnt"]
    conn.close()
    return {
        "total": total,
        "by_priority": {r["priority"]: r["cnt"] for r in by_priority},
        "last_sent_at": last["sent_at"] if last else None,
        "liked": liked,
        "disliked": disliked,
    }


def get_global_status() -> dict:
    conn = get_conn()
    sites_count = conn.execute("SELECT COUNT(*) as cnt FROM user_sites WHERE active=1").fetchone()["cnt"]
    subs_count = conn.execute("SELECT COUNT(*) as cnt FROM subscribers WHERE subscribed=1").fetchone()["cnt"]
    notifs_count = conn.execute("SELECT COUNT(*) as cnt FROM notification_history").fetchone()["cnt"]
    conn.close()
    return {"sites": sites_count, "subscribers": subs_count, "notifications_sent": notifs_count}
