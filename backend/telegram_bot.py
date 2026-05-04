"""Telegram bot: command parsing, message formatting, and push helpers.

All inputs are handled via webhook (see /api/telegram/webhook in main.py).
Only DM (private chats) are accepted — group/channel messages are ignored.
"""
import os
import requests
from datetime import datetime, timezone, timedelta
from typing import Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # py<3.9 fallback (shouldn't hit on this project)
    ZoneInfo = None  # type: ignore

from db import (
    upsert_user, get_user, get_user_alerts, count_user_alerts, create_alert,
    update_alert, delete_alert, alert_to_dict, set_user_tz,
    MAX_ALERTS_PER_USER, consume_web_link,
    normalize_multi_filter, SENTIMENT_ORDER, URGENCY_ORDER,
)


VALID_SENTIMENTS = {"all", "positive", "negative", "neutral"}
VALID_URGENCIES = {"all", "high", "medium", "low"}


def _filter_label(canonical: str, kind: str) -> str:
    """Render a canonical filter value (e.g. 'negative,neutral') as a friendly
    multi-value label for display in /list and command replies.
    """
    if canonical == "all":
        return "All"
    parts = canonical.split(",")
    if kind == "sentiment":
        names = {"positive": "🟢 Positive", "negative": "🔴 Negative", "neutral": "⚪ Neutral"}
    else:  # urgency
        names = {"high": "🚨 High", "medium": "⚠️ Medium", "low": "🔵 Low"}
    return " + ".join(names.get(p, p) for p in parts)


def format_alert_confirmation(alert_dict: dict, source: str = "telegram") -> str:
    """Build the multi-line "alert created" confirmation message.

    Used by both /track (Telegram-side creation) and POST /api/web/alerts
    (web-side creation) so the user sees a consistent summary regardless of
    which surface they used. `source="web"` adds a small "via the website"
    tag so the user knows where it came from.
    """
    handles = alert_dict.get("handles") or []
    keywords = alert_dict.get("keywords") or []
    watching = " ".join([f"@{h}" for h in handles] + list(keywords)) or "(empty)"
    sent_label = _filter_label(alert_dict.get("sentiment_filter") or "all", "sentiment")
    urg_label = _filter_label(alert_dict.get("urgency_filter") or "all", "urgency")
    digest = "on" if alert_dict.get("digest_mode") else "off"
    aid = alert_dict.get("id")
    via = " via the website" if source == "web" else ""

    return (
        f"✅ Alert created{via} (ID #{aid})\n\n"
        f"{_web_cta()}\n\n"
        f"📡 Watching: {watching}\n"
        f"⏱ Interval: 10 minutes\n"
        f"🎯 Sentiment filter: {sent_label}\n"
        f"🚨 Urgency filter: {urg_label}\n"
        f"📚 Digest mode: {digest}\n\n"
        f"Pushes start automatically. Use /list, /sentiment, /urgency, /digest to tweak."
    )


def _web_url() -> str:
    return os.getenv("WEB_URL", "http://localhost:8000").rstrip("/")


def _web_cta() -> str:
    """Prominent CTA block — push users toward the web dashboard as the primary
    surface for managing alerts. Appears near the top of welcome / connected
    messages so it's the first thing the user sees, not a footnote."""
    return (
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🌐 Manage from the web — easiest way\n"
        f"👉 {_web_url()}/  ·  Smart Alerts tab\n"
        "━━━━━━━━━━━━━━━━━━━━"
    )


def _web_hint() -> str:
    """Compact, single-line variant for footers in /track success and /list."""
    return f"🌐 Manage from the web: {_web_url()}/  → Smart Alerts tab"


def _build_connected_msg() -> str:
    """Sent after a successful /start <token> deep-link consume.

    The user just came from the website, so the next obvious move is to bounce
    them back there for setup. Web CTA is the headline; commands are an aside.
    """
    return (
        "✅ Connected to the WeLike website!\n"
        "Your Telegram is now linked. Pushes will land here automatically.\n\n"
        f"{_web_cta()}\n\n"
        "Or use commands here if you prefer:\n"
        "  /list  → see your alert\n"
        "  /pause  /resume  /delete\n"
        "  /help  → all commands\n\n"
        f"📌 Limit: {MAX_ALERTS_PER_USER} alert per user · polled every 10 min."
    )


def _build_welcome() -> str:
    return (
        "👋 Welcome to the WeLike Social Listening bot\n\n"
        "I watch X (Twitter) for mentions of the projects you care about, "
        "and ping you the moment something lands.\n\n"
        f"{_web_cta()}\n\n"
        "Or set things up right here with commands:\n"
        "  /track @your_project_handle  → create an alert\n"
        "  /list  → see your alert\n"
        "  /tools → open the WeLike Toolbox\n"
        "  /help  → all commands\n\n"
        f"📌 Limit: {MAX_ALERTS_PER_USER} alert per user · polled every 10 min."
    )



def _build_help() -> str:
    return (
        "📖 Commands\n\n"
        f"{_web_cta()}\n\n"
        "/track <handle/keyword…>  create an alert\n"
        "    e.g.  /track @StableStock tesla\n"
        "/list  show your current alert\n"
        "/sentiment <all|csv>  filter by sentiment — single or comma-separated\n"
        "    e.g.  /sentiment positive  or  /sentiment negative,neutral\n"
        "/urgency <all|csv>  filter by urgency — single or comma-separated\n"
        "    e.g.  /urgency high  or  /urgency high,medium\n"
        "/digest <on|off>  digest mode (≥5 hits/poll get batched into one summary)\n"
        "/timezone <IANA>  set your timezone (e.g. Asia/Shanghai, America/New_York)\n"
        "/pause  pause pushes\n"
        "/resume  resume pushes\n"
        "/delete  delete the alert\n"
        "/tools  open the WeLike Toolbox\n"
        "/help  show this help\n\n"
        f"Each user can have up to {MAX_ALERTS_PER_USER} alert, polled every 10 minutes."
    )



# ===== Telegram API =====

def _api(method: str, payload: dict) -> dict:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        print("[telegram] TELEGRAM_BOT_TOKEN not set — skipping send")
        return {}
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        r = requests.post(url, json=payload, timeout=10)
        if not r.ok:
            print(f"[telegram] {method} -> {r.status_code}: {r.text[:200]}")
        return r.json() if r.ok else {}
    except Exception as e:
        print(f"[telegram] {method} failed: {e}")
        return {}


def send_message(chat_id: int, text: str, disable_web_page_preview: bool = False):
    return _api("sendMessage", {
        "chat_id": chat_id,
        "text": text[:4000],
        "disable_web_page_preview": disable_web_page_preview,
    })


_BOT_USERNAME: Optional[str] = None


def get_bot_username() -> Optional[str]:
    """Return the bot's @username (cached). Used to build t.me deep links."""
    global _BOT_USERNAME
    if _BOT_USERNAME:
        return _BOT_USERNAME
    result = _api("getMe", {})
    if result.get("ok"):
        _BOT_USERNAME = result["result"].get("username")
    return _BOT_USERNAME


# ===== Message formatting =====

def _format_time_in_tz(iso_str: str, tz_name: Optional[str] = None) -> str:
    """Render a tweet timestamp in the given IANA tz (default Asia/Shanghai).

    Output looks like '2026-04-27 09:53:37 (UTC+08:00)'.
    """
    if not iso_str:
        return ""
    dt = None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except Exception:
        try:
            dt = datetime.strptime(iso_str, "%a %b %d %H:%M:%S %z %Y")
        except Exception:
            return iso_str
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    target_name = tz_name or "Asia/Shanghai"
    target_tz = None
    if ZoneInfo:
        try:
            target_tz = ZoneInfo(target_name)
        except Exception:
            target_tz = ZoneInfo("Asia/Shanghai")
    if target_tz is None:
        target_tz = timezone(timedelta(hours=8))  # fallback

    local = dt.astimezone(target_tz)
    off = local.strftime("%z")  # "+0800"
    off_str = f"UTC{off[:3]}:{off[3:]}" if off else "UTC"
    return f"{local.strftime('%Y-%m-%d %H:%M:%S')} ({off_str})"


# ----- Tag dictionaries (emoji + zh label) -----

SENTIMENT_TAGS = {
    "positive": ("🟢", "Positive"),
    "negative": ("🔴", "Negative"),
    "neutral":  ("⚪", "Neutral"),
}
URGENCY_TAGS = {
    "high":   ("🚨", "High urgency"),
    "medium": ("⚠️", "Medium urgency"),
    "low":    ("🔵", "Low urgency"),
}
ACTION_TAGS = {
    "reply_now":     ("💬", "Reply now"),
    "log_product":   ("📋", "Log to product"),
    "monitor":       ("👀", "Monitor"),
    "share_amplify": ("📢", "Amplify"),
    "ignore":        ("🔕", "Ignore"),
}
CATEGORY_TAGS = {
    "key_voice":       ("🎙", "Key voice"),
    "feature_request": ("💡", "Feature request"),
    "bug_issue":       ("🐛", "Bug / complaint"),
    "competitor":      ("🥊", "Competitor mention"),
    "general":         ("",   ""),  # don't render a tag for the catch-all
}


def _fmt_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def format_alert_message(handles: list, keywords: list, tweet: dict,
                         tz: Optional[str] = None) -> str:
    """Format one tweet hit into a rich Telegram message.

    Layout:
        🔔 <project> · New mention

        🟢 <sentiment>  🚨 <urgency>  💬 <action>
        🎙 <category>                                   ← optional

        🕐 <time, in user's tz>
        👤 <name> (@<username>) · <followers> followers

        <tweet text, capped at 280 chars>

        📌 <AI 1-sentence summary>                       ← optional

        <url>                                           ← Telegram auto-renders the card
    """
    project_label = " ".join([f"@{h.lstrip('@')}" for h in handles] + list(keywords))

    sent_emoji, sent_label = SENTIMENT_TAGS.get(tweet.get("sentiment", "neutral"), ("", ""))
    urg_emoji, urg_label = URGENCY_TAGS.get(tweet.get("urgency", "low"), ("", ""))
    act_emoji, act_label = ACTION_TAGS.get(tweet.get("action", "monitor"), ("", ""))
    cat_emoji, cat_label = CATEGORY_TAGS.get(tweet.get("category", "general"), ("", ""))

    trio_parts = []
    if sent_label: trio_parts.append(f"{sent_emoji} {sent_label}")
    if urg_label:  trio_parts.append(f"{urg_emoji} {urg_label}")
    if act_label:  trio_parts.append(f"{act_emoji} {act_label}")
    trio_line = "  ".join(trio_parts)

    author_name = (tweet.get("author_name") or "").strip()
    author_username = tweet.get("author_username") or ""
    followers = int(tweet.get("author_followers") or 0)
    author_line = f"👤 {author_name} (@{author_username})"
    if followers > 0:
        author_line += f" · {_fmt_count(followers)} followers"

    text = (tweet.get("text") or "").strip()
    if len(text) > 280:
        text = text[:277] + "..."

    created = _format_time_in_tz(tweet.get("created_at", ""), tz)
    summary = (tweet.get("summary") or "").strip()

    lines = [f"🔔 {project_label} · New mention", ""]
    if trio_line:
        lines.append(trio_line)
    if cat_label:
        lines.append(f"{cat_emoji} {cat_label}")
    lines += ["", f"🕐 {created}", author_line]
    if text:
        lines += ["", text]
    if summary:
        lines += ["", f"📌 {summary}"]
    if tweet.get("url"):
        lines += ["", tweet["url"]]
    return "\n".join(lines)


def format_digest_message(handles: list, keywords: list, tweets: list,
                          tz: Optional[str] = None) -> str:
    """Format multiple hits into a single Telegram digest message.

    Used when an alert is in digest mode AND a poll produced ≥ DIGEST_THRESHOLD
    new tweets. Compresses the list into:
      - count by sentiment + by urgency
      - the 3 most actionable tweets (sorted by urgency desc, then engagement)
    """
    project_label = " ".join([f"@{h.lstrip('@')}" for h in handles] + list(keywords))

    n = len(tweets)
    sent_count = {"positive": 0, "negative": 0, "neutral": 0}
    urg_count = {"high": 0, "medium": 0, "low": 0}
    for t in tweets:
        sent_count[t.get("sentiment", "neutral")] = sent_count.get(t.get("sentiment", "neutral"), 0) + 1
        urg_count[t.get("urgency", "low")] = urg_count.get(t.get("urgency", "low"), 0) + 1

    def _fmt_dist(d: dict, tags: dict) -> str:
        parts = []
        for k, v in d.items():
            if v == 0:
                continue
            emoji, label = tags.get(k, ("", k))
            parts.append(f"{emoji} {label} {v}")
        return "  ".join(parts) or "—"

    sent_line = _fmt_dist(sent_count, SENTIMENT_TAGS)
    urg_line = _fmt_dist(urg_count, URGENCY_TAGS)

    URG_PRIORITY = {"high": 3, "medium": 2, "low": 1}
    ranked = sorted(
        tweets,
        key=lambda t: (URG_PRIORITY.get(t.get("urgency", "low"), 0), int(t.get("engagement") or 0)),
        reverse=True,
    )
    top = ranked[:3]

    lines = [f"🔔 {project_label} · {n} new mentions", ""]
    lines.append(f"📊 Sentiment: {sent_line}")
    lines.append(f"⏱ Urgency:  {urg_line}")
    lines += ["", "🎯 Top 3 to look at:"]
    for t in top:
        s_emoji = SENTIMENT_TAGS.get(t.get("sentiment", "neutral"), ("⚪",))[0]
        u_emoji = URGENCY_TAGS.get(t.get("urgency", "low"), ("",))[0]
        a_emoji = ACTION_TAGS.get(t.get("action", "monitor"), ("",))[0]
        author = t.get("author_username", "")
        followers = int(t.get("author_followers") or 0)
        followers_s = f" · {_fmt_count(followers)}" if followers else ""
        snippet = (t.get("text") or "").strip().replace("\n", " ")
        if len(snippet) > 100:
            snippet = snippet[:97] + "..."
        lines.append("")
        lines.append(f"{s_emoji}{u_emoji}{a_emoji} @{author}{followers_s}")
        lines.append(snippet)
        if t.get("url"):
            lines.append(t["url"])

    lines += ["", "Reply /digest off to switch back to per-tweet pushes."]
    return "\n".join(lines)


# ===== Webhook entry point =====

def handle_update(update: dict):
    """Entry point for an incoming Telegram update. Run inside a thread."""
    msg = update.get("message")
    if not msg:
        return

    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return  # ignore groups/channels

    chat_id = chat.get("id")
    if not chat_id:
        return

    user_info = msg.get("from") or {}
    upsert_user(
        chat_id=chat_id,
        username=user_info.get("username"),
        first_name=user_info.get("first_name"),
        lang=user_info.get("language_code"),
    )

    text = (msg.get("text") or "").strip()
    if not text:
        return

    if not text.startswith("/"):
        send_message(chat_id, "I only handle commands right now. Type /help to see what's available.")
        return

    parts = text.split()
    cmd = parts[0].lstrip("/").split("@")[0].lower()
    args = parts[1:]

    try:
        if cmd == "start":
            if args:
                token = args[0].strip()
                outcome = consume_web_link(token, chat_id)
                if outcome == "ok":
                    send_message(chat_id, _build_connected_msg())
                    return
                elif outcome == "expired":
                    send_message(chat_id, "⚠️ That connect link has expired. Please go back to the website and click \"Connect Telegram\" again.")
                    return
                elif outcome == "already_consumed":
                    send_message(chat_id, "⚠️ That link has already been used. Generate a new one on the website.")
                    return
                # not_found → fall through to default welcome
            send_message(chat_id, _build_welcome())
        elif cmd == "help":
            send_message(chat_id, _build_help())
        elif cmd == "track":
            _cmd_track(chat_id, args)
        elif cmd == "list":
            _cmd_list(chat_id)
        elif cmd == "pause":
            _cmd_toggle(chat_id, active=False)
        elif cmd == "resume":
            _cmd_toggle(chat_id, active=True)
        elif cmd == "delete":
            _cmd_delete(chat_id)
        elif cmd in ("sentiment", "filter"):  # /filter kept as alias
            _cmd_sentiment(chat_id, args)
        elif cmd == "urgency":
            _cmd_urgency(chat_id, args)
        elif cmd == "digest":
            _cmd_digest(chat_id, args)
        elif cmd == "timezone":
            _cmd_timezone(chat_id, args)
        elif cmd == "tools":
            _cmd_tools(chat_id)
        else:

            send_message(chat_id, f"Unknown command: /{cmd}\nType /help to see what's available.")
    except Exception as e:
        print(f"[telegram] handler error for /{cmd}: {e}")
        send_message(chat_id, "Something went wrong. Please try again.")


# ===== Command handlers =====

def _parse_track_args(args: list) -> tuple:
    handles, keywords = [], []
    for a in args:
        a = a.strip()
        if not a:
            continue
        if a.startswith("@"):
            handles.append(a.lstrip("@"))
        else:
            keywords.append(a)
    return handles, keywords


def _cmd_track(chat_id: int, args: list):
    if not args:
        send_message(chat_id, "Usage: /track @handle [more handles or keywords]\nExample: /track @StableStock tesla")
        return
    if count_user_alerts(chat_id) >= MAX_ALERTS_PER_USER:
        send_message(chat_id, f"❌ You're at the limit ({MAX_ALERTS_PER_USER} alert per user). /delete the old one first.")
        return
    handles, keywords = _parse_track_args(args)
    if not handles and not keywords:
        send_message(chat_id, "Please provide at least one handle or keyword. Example: /track @StableStock")
        return
    a = create_alert(chat_id, handles, keywords)
    send_message(chat_id, format_alert_confirmation(alert_to_dict(a), source="telegram"))


def _cmd_list(chat_id: int):
    alerts = get_user_alerts(chat_id)
    if not alerts:
        send_message(chat_id, "You don't have an alert yet.\nRun /track @handle to create one.")
        return
    user = get_user(chat_id)
    tz_str = (user and user.tz) or "Asia/Shanghai (default)"
    lines = ["📋 Your alert:"]
    for a in alerts:
        d = alert_to_dict(a)
        label = " ".join([f"@{h}" for h in d["handles"]] + d["keywords"])
        status = "🟢 active" if d["active"] else "⏸ paused"
        last = (d["last_run_at"] or "")[:19] if d["last_run_at"] else "not yet"
        digest = "on" if d["digest_mode"] else "off"
        lines.append(
            f"\n#{d['id']}  {status}\n"
            f"  📡 {label}\n"
            f"  🎯 Sentiment: {_filter_label(d['sentiment_filter'], 'sentiment')}\n"
            f"  🚨 Urgency: {_filter_label(d['urgency_filter'], 'urgency')}\n"
            f"  📚 Digest: {digest}\n"
            f"  ⏱ Last run: {last}"
        )
    lines.append(f"\n🌐 Timezone: {tz_str}")
    lines.append(_web_hint())
    send_message(chat_id, "\n".join(lines))


def _cmd_toggle(chat_id: int, active: bool):
    alerts = get_user_alerts(chat_id)
    if not alerts:
        send_message(chat_id, "No alert to update. Run /track to create one first.")
        return
    update_alert(alerts[0].id, active=active)
    send_message(chat_id, "▶️ Pushes resumed." if active else "⏸ Pushes paused.")


def _cmd_delete(chat_id: int):
    alerts = get_user_alerts(chat_id)
    if not alerts:
        send_message(chat_id, "Nothing to delete.")
        return
    aid = alerts[0].id
    delete_alert(aid)
    send_message(chat_id, f"🗑 Deleted alert #{aid}. You can /track again to create a new one.")


def _cmd_sentiment(chat_id: int, args: list):
    if not args:
        send_message(
            chat_id,
            "Usage: /sentiment <all|positive|negative|neutral>\n"
            "Multi-select with commas (no spaces): /sentiment positive,neutral",
        )
        return
    raw = args[0]
    canonical = normalize_multi_filter(raw, SENTIMENT_ORDER)
    if canonical is None:
        send_message(
            chat_id,
            f"⚠️ Invalid value: {raw}\n"
            "Use 'all' or a comma-separated subset of positive,negative,neutral.\n"
            "Example: /sentiment negative,neutral",
        )
        return
    alerts = get_user_alerts(chat_id)
    if not alerts:
        send_message(chat_id, "No alert to update. Run /track to create one first.")
        return
    update_alert(alerts[0].id, sentiment_filter=canonical)
    send_message(chat_id, f"✅ Sentiment filter set to: {_filter_label(canonical, 'sentiment')}")


def _cmd_urgency(chat_id: int, args: list):
    if not args:
        send_message(
            chat_id,
            "Usage: /urgency <all|high|medium|low>\n"
            "Multi-select with commas (no spaces): /urgency high,medium",
        )
        return
    raw = args[0]
    canonical = normalize_multi_filter(raw, URGENCY_ORDER)
    if canonical is None:
        send_message(
            chat_id,
            f"⚠️ Invalid value: {raw}\n"
            "Use 'all' or a comma-separated subset of high,medium,low.\n"
            "Example: /urgency high,medium",
        )
        return
    alerts = get_user_alerts(chat_id)
    if not alerts:
        send_message(chat_id, "No alert to update. Run /track to create one first.")
        return
    update_alert(alerts[0].id, urgency_filter=canonical)
    send_message(chat_id, f"✅ Urgency filter set to: {_filter_label(canonical, 'urgency')}")


def _cmd_digest(chat_id: int, args: list):
    if not args or args[0].lower() not in {"on", "off"}:
        send_message(chat_id, "Usage: /digest <on|off>\nWhen on, ≥5 hits in a single poll get batched into one summary.")
        return
    alerts = get_user_alerts(chat_id)
    if not alerts:
        send_message(chat_id, "No alert to update. Run /track to create one first.")
        return
    on = args[0].lower() == "on"
    update_alert(alerts[0].id, digest_mode=on)
    send_message(chat_id, f"✅ Digest mode is now {'on' if on else 'off'}.")


def _cmd_timezone(chat_id: int, args: list):
    if not args:
        user = get_user(chat_id)
        cur = (user and user.tz) or "Asia/Shanghai (default)"
        send_message(
            chat_id,
            f"Current timezone: {cur}\n\n"
            "Usage: /timezone <IANA name>\n"
            "Common values:\n"
            "  Asia/Shanghai\n"
            "  Asia/Tokyo\n"
            "  America/New_York\n"
            "  America/Los_Angeles\n"
            "  Europe/London"
        )
        return
    tz_arg = args[0].strip()
    if ZoneInfo:
        try:
            ZoneInfo(tz_arg)  # validate
        except Exception:
            send_message(chat_id, f"⚠️ Not a valid timezone: {tz_arg}\nUse an IANA name like Asia/Shanghai.")
            return
    if not set_user_tz(chat_id, tz_arg):
        send_message(chat_id, "Please /start first to initialize your account.")
        return
    send_message(chat_id, f"✅ Timezone set to: {tz_arg}\nFuture pushes will use this timezone.")


def _cmd_tools(chat_id: int):
    """Show the WeLike Toolbox with inline keyboard buttons."""
    base_url = _web_url()

    text = (
        "🧰 <b>WeLike Toolbox</b>\n\n"
        "Tap a button to launch the tool:"
    )

    # Build inline keyboard using Telegram API directly
    keyboard = {
        "inline_keyboard": [
            [{"text": "📡 Social Listening", "url": f"{base_url}/tools/social-listening"}],
            [{"text": "💰 KOL Pricer",      "url": f"{base_url}/tools/kol-pricer"}],
            [{"text": "🤖 AI News",         "url": f"{base_url}/tools/news"}],
        ]
    }

    _api("sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": keyboard,
    })

