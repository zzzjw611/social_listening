"""APScheduler-driven poller.

Runs every minute. For each active alert whose `interval_min` has elapsed
since the last run, it fetches new tweets, dedupes against PushedTweet,
optionally sentiment-filters, and pushes hits to the user's Telegram DM.
"""
import asyncio
from datetime import datetime
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from db import (
    get_active_alerts, alert_to_dict, filter_new_tweet_ids,
    mark_tweets_pushed, update_alert_last_run, get_user,
)
from collectors.twitter import collect_tweets
from analyzers.classify import classify_tweets
from telegram_bot import send_message, format_alert_message, format_digest_message


_scheduler: Optional[AsyncIOScheduler] = None

MAX_PUSH_PER_RUN = 5
FETCH_PER_RUN = 30
DIGEST_THRESHOLD = 5  # in digest mode, ≥ this many hits/poll → one summary message


def _build_query(handles: list, keywords: list) -> str:
    parts = [f"@{h.lstrip('@')}" for h in handles] + list(keywords)
    if len(parts) == 1:
        return parts[0]
    return "(" + " OR ".join(parts) + ")"


async def run_alert(alert_dict: dict):
    """Poll one alert end-to-end."""
    alert_id = alert_dict["id"]
    chat_id = alert_dict["chat_id"]
    handles = alert_dict["handles"]
    keywords = alert_dict["keywords"]
    sentiment_filter = alert_dict["sentiment_filter"]
    urgency_filter = alert_dict.get("urgency_filter", "all")
    digest_mode = bool(alert_dict.get("digest_mode", False))

    if not handles and not keywords:
        return

    # Look up the user's preferred tz for time rendering. Falls back to
    # Asia/Shanghai inside the formatter if tz is None.
    user = get_user(chat_id)
    user_tz = user.tz if user else None

    query = _build_query(handles, keywords)

    try:
        tweets = await asyncio.to_thread(collect_tweets, query, FETCH_PER_RUN, "24h")
    except Exception as e:
        print(f"[scheduler] alert #{alert_id} fetch failed: {e}")
        update_alert_last_run(alert_id)
        return

    if not tweets:
        update_alert_last_run(alert_id)
        return

    # Dedupe against tweets we've already pushed for this alert
    all_ids = [t["id"] for t in tweets if t.get("id")]
    new_id_set = filter_new_tweet_ids(alert_id, all_ids)
    new_tweets = [t for t in tweets if t.get("id") in new_id_set]

    if not new_tweets:
        update_alert_last_run(alert_id)
        return

    # Always classify (so push messages have sentiment/urgency/action/category +
    # AI summary). Cost is bounded — FETCH_PER_RUN tweets max, batched.
    try:
        new_tweets = await asyncio.to_thread(classify_tweets, new_tweets)
    except Exception as e:
        print(f"[scheduler] alert #{alert_id} classify failed: {e}")
        # If a non-trivial filter is requested and classification failed, skip
        # everything rather than push unfiltered noise.
        if sentiment_filter != "all" or urgency_filter != "all":
            new_tweets = []

    # Apply both filters (no-ops when set to 'all').
    # sentiment_filter may be a single value or a comma-joined subset, e.g.
    # "negative,neutral" — we coerce both shapes into a set.
    if sentiment_filter != "all":
        wanted = {s.strip() for s in sentiment_filter.split(",") if s.strip()}
        new_tweets = [t for t in new_tweets if t.get("sentiment") in wanted]
    if urgency_filter != "all":
        wanted_urg = {u.strip() for u in urgency_filter.split(",") if u.strip()}
        new_tweets = [t for t in new_tweets if t.get("urgency") in wanted_urg]

    if new_tweets:
        if digest_mode and len(new_tweets) >= DIGEST_THRESHOLD:
            # Compress into a single summary message
            try:
                msg = format_digest_message(handles, keywords, new_tweets, tz=user_tz)
                await asyncio.to_thread(send_message, chat_id, msg)
            except Exception as e:
                print(f"[scheduler] alert #{alert_id} digest push failed: {e}")
        else:
            to_push = new_tweets[:MAX_PUSH_PER_RUN]
            extra = len(new_tweets) - len(to_push)
            for t in to_push:
                try:
                    msg = format_alert_message(handles, keywords, t, tz=user_tz)
                    await asyncio.to_thread(send_message, chat_id, msg)
                except Exception as e:
                    print(f"[scheduler] alert #{alert_id} push failed: {e}")
            if extra > 0:
                await asyncio.to_thread(
                    send_message, chat_id,
                    f"📚 {extra} more matching tweets not pushed this round "
                    f"(cap is {MAX_PUSH_PER_RUN} per poll). "
                    f"Use /digest on to batch them into a single summary instead."
                )

    # Mark every new id as seen — including those filtered out — so the next
    # poll doesn't re-classify the same tweets.
    mark_tweets_pushed(alert_id, list(new_id_set))
    update_alert_last_run(alert_id)


async def poll_all_alerts():
    """Tick handler — runs every minute, picks alerts whose interval has elapsed."""
    try:
        active = get_active_alerts()
    except Exception as e:
        print(f"[scheduler] failed to load active alerts: {e}")
        return

    now = datetime.utcnow()
    for a in active:
        if a.last_run_at:
            elapsed_min = (now - a.last_run_at).total_seconds() / 60
            if elapsed_min < a.interval_min:
                continue
        try:
            await run_alert(alert_to_dict(a))
        except Exception as e:
            print(f"[scheduler] alert #{a.id} run failed: {e}")


def start_scheduler():
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    _scheduler = AsyncIOScheduler()
    _scheduler.add_job(
        poll_all_alerts, "interval", minutes=1,
        id="poll_all_alerts", max_instances=1, coalesce=True,
    )
    _scheduler.start()
    print("[scheduler] started — tick every 1min, per-alert min interval 10min")
    return _scheduler


def stop_scheduler():
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
