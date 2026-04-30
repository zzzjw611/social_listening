"""
Official X API v2 collector.
Endpoint: GET https://api.x.com/2/tweets/search/recent
Docs: https://docs.x.com/x-api/tweets/recent-search
Auth: Bearer token (X_BEARER_TOKEN)
Note: Free tier does NOT grant search access. Requires Basic tier or higher.
"""
import os
import time
import urllib.parse
import requests
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "../../.env"), override=True)

SEARCH_URL = "https://api.x.com/2/tweets/search/recent"

TIME_RANGE_HOURS = {"24h": 24, "7d": 24 * 7, "14d": 24 * 14}


def _build_query(query: str) -> str:
    """X API v2 search operator syntax.

    - Multi-language: no lang: filter, zh/en/ja etc. all included
    - Exclude retweets (but keep Quote RTs, threads, replies, articles)
    - For URL-based queries: exclude the account's own posts AND also
      capture tweets that mention the project by *name* without @-handle
      (e.g. "Gensyn just dropped..." is missed by `@gensynai` alone).
    - Strip common AI/Labs/Network suffixes so tweets using the bare
      project name still match (handle "gensynai" → also matches "gensyn").
    """
    q = query.strip()
    if "twitter.com/" in q or "x.com/" in q:
        parts = q.rstrip("/").split("/")
        # If the URL points to a tweet (has a numeric status ID), extract the
        # username from the path segment before "status" instead of the last segment.
        # e.g. https://x.com/adamguild/status/1922276520900632734 → adamguild
        if len(parts) >= 2 and parts[-2] == "status":
            username = parts[-3].lstrip("@")
        else:
            username = parts[-1].lstrip("@")
        # Build keyword variants — handle, full name, and stripped-suffix base name.
        variants = {f"@{username}", username}
        for suffix in ("ai", "labs", "lab", "network", "io", "xyz", "fi", "hq", "app"):
            if username.lower().endswith(suffix) and len(username) > len(suffix) + 2:
                base = username[: -len(suffix)]
                variants.add(base)
                break
        keyword_block = " OR ".join(sorted(variants, key=len, reverse=True))
        return f"({keyword_block}) -from:{username} -is:retweet"
    return f"{q} -is:retweet"


def _classify_tweet_type(raw: dict) -> str:
    """Derive tweet shape from referenced_tweets: tweet | quote | reply | thread."""
    refs = raw.get("referenced_tweets") or []
    for r in refs:
        if r.get("type") == "quoted":
            return "quote"
        if r.get("type") == "replied_to":
            return "reply"
    # Threads are self-replies; hard to detect without second lookup. Default to tweet.
    return "tweet"


def _parse_tweet(raw: dict, users_by_id: dict) -> dict:
    author_id = raw.get("author_id") or ""
    user = users_by_id.get(author_id, {}) if author_id else {}
    metrics = raw.get("public_metrics") or {}
    author_metrics = user.get("public_metrics") or {}

    username = user.get("username") or "unknown"
    tweet_id = str(raw.get("id") or "")

    likes = int(metrics.get("like_count") or 0)
    retweets = int(metrics.get("retweet_count") or 0)
    replies = int(metrics.get("reply_count") or 0)
    quotes = int(metrics.get("quote_count") or 0)
    bookmarks = int(metrics.get("bookmark_count") or 0)
    impressions = int(metrics.get("impression_count") or 0)

    # Weighted "hot" score:
    #   bookmarks 5× — strongest "valuable, save for later" signal
    #   quotes    3× — engaged commentary (creating new content)
    #   retweets  2× — pure amplification
    #   likes / replies 1× — base interaction
    # Empirical tuning so a 100-bookmark tweet outranks a 100-like one.
    engagement = likes + retweets * 2 + replies + quotes * 3 + bookmarks * 5

    return {
        "id": tweet_id,
        "text": raw.get("text") or "",
        "lang": raw.get("lang") or "",
        "tweet_type": _classify_tweet_type(raw),
        "author_username": username,
        "author_name": user.get("name") or username,
        "author_followers": int(author_metrics.get("followers_count") or 0),
        "author_verified": bool(user.get("verified") or user.get("verified_type") in ("blue", "business", "government")),
        "created_at": raw.get("created_at") or "",
        "likes": likes,
        "retweets": retweets,
        "replies": replies,
        "quotes": quotes,
        "bookmarks": bookmarks,
        "impressions": impressions,
        "engagement": engagement,
        "url": f"https://x.com/{username}/status/{tweet_id}" if tweet_id else "",
    }


def _fetch_one_pass(
    query: str,
    sort_order: str,
    start_time: str,
    headers: dict,
    session: requests.Session,
    pages: int = 1,
) -> list[dict]:
    """Fetch up to `pages * 100` tweets with the given sort_order via next_token pagination."""
    base_params = {
        "query": query,
        "max_results": 100,
        "start_time": start_time,
        "sort_order": sort_order,
        "tweet.fields": "created_at,public_metrics,author_id,lang,referenced_tweets,conversation_id",
        "expansions": "author_id",
        "user.fields": "username,name,public_metrics,verified,verified_type",
    }

    all_tweets: list[dict] = []
    next_token = None

    for _page in range(pages):
        params = dict(base_params)
        if next_token:
            params["next_token"] = next_token

        resp = None
        for _attempt in range(3):
            resp = session.get(SEARCH_URL, headers=headers, params=params, timeout=20)
            if resp.status_code == 401:
                raise RuntimeError("X API 认证失败：Bearer Token 无效或已过期")
            if resp.status_code == 403:
                raise RuntimeError(
                    "X API 拒绝请求 (403)：当前套餐无搜索权限。\n"
                    "search/recent 需要 Basic 及以上套餐（$200/月）。"
                )
            if resp.status_code == 429:
                time.sleep(3)
                continue
            if not resp.ok:
                raise RuntimeError(f"X API 错误 {resp.status_code}: {resp.text[:300]}")
            break
        else:
            # All 3 attempts hit 429 — return what we have so far rather than fail.
            break

        try:
            data = resp.json()
        except Exception:
            raise RuntimeError(f"X API 返回非 JSON 响应: {resp.text[:200]}")

        includes = data.get("includes") or {}
        users_by_id = {u["id"]: u for u in (includes.get("users") or [])}
        for raw in (data.get("data") or []):
            all_tweets.append(_parse_tweet(raw, users_by_id))

        next_token = (data.get("meta") or {}).get("next_token")
        if not next_token:
            break

    return all_tweets


def collect_tweets_x(query: str, max_results: int = 20, time_range: str = "7d") -> list[dict]:
    """
    Fetch a large candidate pool from the X API by combining TWO sort orders:
      - relevancy: surfaces semantically relevant high-signal tweets
      - recency:   catches tweets that relevancy may have missed (e.g. fresh
                   high-engagement tweets that haven't been ranked yet)
    Dedupe by tweet ID, return up to `max_results` (caller does final ranking).
    """
    token = os.getenv("X_BEARER_TOKEN")
    if not token:
        raise ValueError("X_BEARER_TOKEN not set in .env")

    token_clean = urllib.parse.unquote(token)

    hours = TIME_RANGE_HOURS.get(time_range, 24 * 7)
    # Recent search endpoint is limited to last 7 days on most tiers.
    hours = min(hours, 24 * 7)
    start_time = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    headers = {
        "Authorization": f"Bearer {token_clean}",
        "User-Agent": "WeLike-Social-Listening/1.0",
    }
    session = requests.Session()
    session.trust_env = False

    full_query = _build_query(query)

    # Adaptive cost/quality strategy keyed off the time window. ALL windows
    # use dual-pass — relevancy is X's own engagement-weighted ranking, which
    # is essential for surfacing genuinely hot tweets (recency-only fills the
    # candidate pool with fresh-but-zero-interaction tweets, which kills the
    # local re-rank quality). Pages scale with the window to keep coverage
    # proportional to the volume of tweets in each range.
    # - 24h: dual-pass × 1 page  → ~200 candidates, 2 API calls
    # - 7d:  dual-pass × 2 pages → ~400 candidates, 4 API calls
    # - 14d: dual-pass × 3 pages → ~600 candidates, 6 API calls
    sort_orders = ("relevancy", "recency")
    if time_range == "24h":
        pages = 1
    elif time_range == "7d":
        pages = 2
    else:  # 14d (and any unknown)
        pages = 3

    seen: dict[str, dict] = {}
    for sort_order in sort_orders:
        try:
            batch = _fetch_one_pass(full_query, sort_order, start_time, headers, session, pages=pages)
        except RuntimeError:
            # If one sort fails (e.g. rate limit), keep what we already have
            if seen:
                break
            raise
        for t in batch:
            tid = t.get("id")
            if tid and tid not in seen:
                seen[tid] = t

    # Return the full deduped pool — caller (main.py) does the final
    # engagement-weighted ranking and trims to max_tweets.
    return list(seen.values())
