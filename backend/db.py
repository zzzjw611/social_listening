"""SQLite persistence for users, alerts, and pushed-tweet dedupe state."""
import os
import json
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Optional, List

from sqlmodel import SQLModel, Field, Session, create_engine, select

# Default: project-root welike.db (good for local dev).
# On Railway/cloud, set DB_PATH env to a path inside a mounted Volume
# (e.g. /app/data/welike.db) so the SQLite file survives redeploys.
DB_PATH = os.getenv("DB_PATH") or os.path.join(os.path.dirname(__file__), "../welike.db")
# Ensure the parent dir exists — first boot on a fresh Volume needs this.
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
DB_URL = f"sqlite:///{DB_PATH}"

engine = create_engine(DB_URL, connect_args={"check_same_thread": False})

MAX_ALERTS_PER_USER = 1
DEFAULT_INTERVAL_MIN = 10
MIN_INTERVAL_MIN = 10

# Canonical option *orders* for the multi-select filters. The stored value is
# one of:
#   - "all"  → no filtering (sentinel)
#   - a single option, e.g. "positive"
#   - a comma-joined subset in canonical order, e.g. "negative,neutral"
# normalize_multi_filter() is the single source of truth for parsing /
# validating, and uses these tuples for output ordering so the persisted string
# is stable regardless of click order.
SENTIMENT_ORDER = ("negative", "positive", "neutral")
URGENCY_ORDER = ("high", "medium", "low")
SENTIMENT_OPTIONS = set(SENTIMENT_ORDER)
URGENCY_OPTIONS = set(URGENCY_ORDER)


def normalize_multi_filter(raw, canonical_order: tuple):
    """Validate + canonicalize a filter value coming from any client.

    Accepts: "all", single value, or CSV ("positive,neutral").
    Returns the canonical string, or None if the input is invalid. Callers
    decide how to surface the error (HTTPException, Telegram reply, etc.).

    Rules:
      - "all" must appear alone
      - every other token must be in `canonical_order`
      - the full set collapses to "all" (so "positive,negative,neutral" → "all")
      - output is ordered per `canonical_order` for stable equality
    """
    if not raw or not isinstance(raw, str):
        return None
    tokens = [t.strip().lower() for t in raw.split(",") if t.strip()]
    if not tokens:
        return None
    if "all" in tokens:
        return "all" if len(tokens) == 1 else None
    options = set(canonical_order)
    if not all(t in options for t in tokens):
        return None
    seen = set(tokens)
    if seen == options:
        return "all"
    return ",".join(t for t in canonical_order if t in seen)


class User(SQLModel, table=True):
    chat_id: int = Field(primary_key=True)
    username: Optional[str] = None
    first_name: Optional[str] = None
    lang: Optional[str] = None
    tz: Optional[str] = None  # IANA tz name, e.g. "Asia/Shanghai" — used to render push timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)


class Alert(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    chat_id: int = Field(index=True)
    handles_json: str = "[]"
    keywords_json: str = "[]"
    sentiment_filter: str = "all"  # all | positive | negative | neutral
    urgency_filter: str = "all"    # all | high | medium | low
    digest_mode: bool = False      # True → batch ≥5 hits/poll into one summary
    active: bool = True
    interval_min: int = DEFAULT_INTERVAL_MIN
    created_at: datetime = Field(default_factory=datetime.utcnow)
    last_run_at: Optional[datetime] = None


class PushedTweet(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    alert_id: int = Field(index=True)
    tweet_id: str = Field(index=True)
    pushed_at: datetime = Field(default_factory=datetime.utcnow)


class WebLink(SQLModel, table=True):
    """One-time pairing token for binding a web-session to a Telegram chat_id.

    Flow:
      1. Web client calls /api/web/link/start → row created with chat_id=NULL.
      2. User clicks the t.me deep link → bot receives /start <token> →
         consume_web_link sets chat_id and consumed_at.
      3. Web client polls /api/web/link/status → sees chat_id populated → done.
    """
    token: str = Field(primary_key=True)
    chat_id: Optional[int] = None
    tz: Optional[str] = None  # captured from browser on /api/web/link/start, copied to User on consume
    created_at: datetime = Field(default_factory=datetime.utcnow)
    expires_at: datetime = Field(
        default_factory=lambda: datetime.utcnow() + timedelta(minutes=15)
    )
    consumed_at: Optional[datetime] = None


def _migrate():
    """Best-effort additive migration: SQLite supports ADD COLUMN; we wrap each
    statement so columns added later don't crash older DBs. Safe to run
    repeatedly — any 'duplicate column' errors are silently swallowed.
    """
    statements = [
        "ALTER TABLE user ADD COLUMN tz TEXT",
        "ALTER TABLE alert ADD COLUMN urgency_filter TEXT DEFAULT 'all'",
        "ALTER TABLE alert ADD COLUMN digest_mode INTEGER DEFAULT 0",
        "ALTER TABLE weblink ADD COLUMN tz TEXT",
    ]
    with engine.begin() as conn:
        for sql in statements:
            try:
                conn.exec_driver_sql(sql)
            except Exception:
                # Column already exists, or table doesn't exist yet — both fine
                pass


def init_db():
    SQLModel.metadata.create_all(engine)
    _migrate()


@contextmanager
def session_scope():
    session = Session(engine, expire_on_commit=False)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def upsert_user(chat_id: int, username: Optional[str], first_name: Optional[str],
                lang: Optional[str], tz: Optional[str] = None):
    with session_scope() as s:
        u = s.get(User, chat_id)
        if u:
            if username is not None and u.username != username:
                u.username = username
            if first_name is not None and u.first_name != first_name:
                u.first_name = first_name
            if lang is not None and u.lang != lang:
                u.lang = lang
            # Don't clobber an existing tz with None — only update if we have a value
            if tz:
                u.tz = tz
        else:
            s.add(User(chat_id=chat_id, username=username, first_name=first_name, lang=lang, tz=tz))


def set_user_tz(chat_id: int, tz: str) -> bool:
    with session_scope() as s:
        u = s.get(User, chat_id)
        if not u:
            return False
        u.tz = tz
        return True


def count_user_alerts(chat_id: int) -> int:
    with session_scope() as s:
        return len(list(s.exec(select(Alert).where(Alert.chat_id == chat_id)).all()))


def get_user_alerts(chat_id: int) -> List[Alert]:
    with session_scope() as s:
        return list(s.exec(select(Alert).where(Alert.chat_id == chat_id)).all())


def get_active_alerts() -> List[Alert]:
    with session_scope() as s:
        return list(s.exec(select(Alert).where(Alert.active == True)).all())


def create_alert(chat_id: int, handles: list, keywords: list,
                 sentiment_filter: str = "all",
                 interval_min: int = DEFAULT_INTERVAL_MIN) -> Alert:
    with session_scope() as s:
        a = Alert(
            chat_id=chat_id,
            handles_json=json.dumps(handles, ensure_ascii=False),
            keywords_json=json.dumps(keywords, ensure_ascii=False),
            sentiment_filter=sentiment_filter,
            interval_min=max(MIN_INTERVAL_MIN, interval_min),
        )
        s.add(a)
        s.flush()
        s.refresh(a)
        return a


def update_alert(alert_id: int, **fields) -> Optional[Alert]:
    with session_scope() as s:
        a = s.get(Alert, alert_id)
        if not a:
            return None
        for k, v in fields.items():
            if hasattr(a, k):
                setattr(a, k, v)
        s.flush()
        s.refresh(a)
        return a


def delete_alert(alert_id: int) -> bool:
    with session_scope() as s:
        a = s.get(Alert, alert_id)
        if not a:
            return False
        for pt in s.exec(select(PushedTweet).where(PushedTweet.alert_id == alert_id)).all():
            s.delete(pt)
        s.delete(a)
        return True


def filter_new_tweet_ids(alert_id: int, tweet_ids: list) -> set:
    """Return the subset of tweet_ids that have NOT been pushed for this alert."""
    if not tweet_ids:
        return set()
    with session_scope() as s:
        seen = s.exec(
            select(PushedTweet.tweet_id).where(
                PushedTweet.alert_id == alert_id,
                PushedTweet.tweet_id.in_(tweet_ids),
            )
        ).all()
    return set(tweet_ids) - set(seen)


def mark_tweets_pushed(alert_id: int, tweet_ids: list):
    if not tweet_ids:
        return
    with session_scope() as s:
        for tid in tweet_ids:
            s.add(PushedTweet(alert_id=alert_id, tweet_id=str(tid)))


def update_alert_last_run(alert_id: int):
    with session_scope() as s:
        a = s.get(Alert, alert_id)
        if a:
            a.last_run_at = datetime.utcnow()


def alert_to_dict(a: Alert) -> dict:
    return {
        "id": a.id,
        "chat_id": a.chat_id,
        "handles": json.loads(a.handles_json or "[]"),
        "keywords": json.loads(a.keywords_json or "[]"),
        "sentiment_filter": a.sentiment_filter,
        "urgency_filter": getattr(a, "urgency_filter", None) or "all",
        "digest_mode": bool(getattr(a, "digest_mode", False)),
        "active": a.active,
        "interval_min": a.interval_min,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "last_run_at": a.last_run_at.isoformat() if a.last_run_at else None,
    }


# ===== Web ↔ Bot pairing =====

def create_web_link(tz: Optional[str] = None) -> str:
    """Generate a one-time link token. Browser-detected tz (if any) is stored
    on the link row and copied to User on consume."""
    token = secrets.token_urlsafe(16)
    with session_scope() as s:
        s.add(WebLink(token=token, tz=tz))
    return token


def consume_web_link(token: str, chat_id: int) -> str:
    """Bind chat_id to a pending token. Returns one of:
    'ok', 'expired', 'not_found', 'already_consumed'.
    Side-effect: if the link carries a tz, copy it onto the User record.
    """
    captured_tz: Optional[str] = None
    with session_scope() as s:
        link = s.get(WebLink, token)
        if not link:
            return "not_found"
        if link.consumed_at and link.chat_id != chat_id:
            return "already_consumed"
        if datetime.utcnow() > link.expires_at:
            return "expired"
        link.chat_id = chat_id
        link.consumed_at = datetime.utcnow()
        captured_tz = link.tz
    if captured_tz:
        # User row may or may not exist yet — handler has already upserted by now,
        # but be defensive and only set if user is present.
        set_user_tz(chat_id, captured_tz)
    return "ok"


def get_web_link(token: str) -> Optional[WebLink]:
    with session_scope() as s:
        return s.get(WebLink, token)


def get_user(chat_id: int):
    """Return User if exists, else None."""
    with session_scope() as s:
        return s.get(User, chat_id)
