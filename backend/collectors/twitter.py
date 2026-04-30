import os
import time
import requests
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv

from .x_api import collect_tweets_x

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "../../.env"), override=True)

BASE_URL = "https://api.twitterapi.io/twitter/tweet/advanced_search"

TIME_RANGE_HOURS = {
    "24h": 24,
    "7d": 24 * 7,
    "14d": 24 * 14,
}


def build_query(query: str, time_range: str = "7d") -> str:
    hours = TIME_RANGE_HOURS.get(time_range, 24 * 7)
    since_ts = int((datetime.now(timezone.utc) - timedelta(hours=hours)).timestamp())

    if "twitter.com/" in query or "x.com/" in query:
        parts = query.rstrip("/").split("/")
        # If the URL points to a tweet (has a numeric status ID), extract the
        # username from the path segment before "status" instead of the last segment.
        # e.g. https://x.com/adamguild/status/1922276520900632734 → adamguild
        if len(parts) >= 2 and parts[-2] == "status":
            username = parts[-3].lstrip("@")
        else:
            username = parts[-1].lstrip("@")
        return f"@{username} -from:{username} since_time:{since_ts} -is:retweet"

    return f"{query} since_time:{since_ts} -is:retweet"


def parse_tweet(raw: dict) -> dict:
    author = raw.get("author") or raw.get("user") or {}
    metrics = raw.get("public_metrics") or {}

    tweet_id = str(raw.get("id") or raw.get("id_str") or "")
    username = author.get("userName") or author.get("username") or author.get("screen_name") or "unknown"
    name = author.get("name") or username
    followers = author.get("followers") or author.get("followers_count") or author.get("followersCount") or 0
    verified = bool(author.get("isVerified") or author.get("verified") or author.get("isBlueVerified"))

    likes = int(raw.get("likeCount") or metrics.get("like_count") or raw.get("favorite_count") or 0)
    retweets = int(raw.get("retweetCount") or metrics.get("retweet_count") or raw.get("retweet_count") or 0)
    replies = int(raw.get("replyCount") or metrics.get("reply_count") or 0)
    quotes = int(raw.get("quoteCount") or metrics.get("quote_count") or 0)
    bookmarks = int(raw.get("bookmarkCount") or metrics.get("bookmark_count") or 0)
    impressions = int(raw.get("viewCount") or metrics.get("impression_count") or 0)

    ttype = "tweet"
    if raw.get("isQuote") or raw.get("quotedStatusId"):
        ttype = "quote"
    elif raw.get("inReplyToId") or raw.get("in_reply_to_status_id"):
        ttype = "reply"

    engagement = likes + retweets * 2 + replies + quotes * 3 + bookmarks * 5

    return {
        "id": tweet_id,
        "text": raw.get("text") or raw.get("full_text") or "",
        "lang": raw.get("lang") or "",
        "tweet_type": ttype,
        "author_username": username,
        "author_name": name,
        "author_followers": int(followers) if followers else 0,
        "author_verified": verified,
        "created_at": raw.get("createdAt") or raw.get("created_at") or "",
        "likes": likes,
        "retweets": retweets,
        "replies": replies,
        "quotes": quotes,
        "bookmarks": bookmarks,
        "impressions": impressions,
        "engagement": engagement,
        "url": f"https://x.com/{username}/status/{tweet_id}" if tweet_id else "",
    }


def collect_tweets(query: str, max_results: int = 20, time_range: str = "7d") -> list[dict]:
    """
    Smart router: prefer official X API v2 Bearer Token, fall back to twitterapi.io.
    Set X_BEARER_TOKEN for official, TWITTERAPI_KEY for the proxy.
    """
    x_token = os.getenv("X_BEARER_TOKEN")
    if x_token:
        try:
            return collect_tweets_x(query, max_results, time_range)
        except RuntimeError as e:
            # If X API rejects (e.g. free tier 403), fall back to twitterapi.io if available
            if os.getenv("TWITTERAPI_KEY"):
                print(f"[twitter] X API failed ({e}), falling back to twitterapi.io")
            else:
                raise

    api_key = os.getenv("TWITTERAPI_KEY")
    if not api_key:
        raise ValueError("未配置 X_BEARER_TOKEN 或 TWITTERAPI_KEY，无法采集推文")

    headers = {"X-API-Key": api_key}
    params = {
        "query": build_query(query, time_range),
        "queryType": "Latest",
    }

    session = requests.Session()
    session.trust_env = False

    tweets = []
    cursor = None

    while len(tweets) < max_results:
        if cursor:
            params["cursor"] = cursor

        resp = session.get(BASE_URL, headers=headers, params=params, timeout=15)

        if resp.status_code == 401:
            raise RuntimeError("twitterapi.io 认证失败，请检查 TWITTERAPI_KEY 是否正确")
        if resp.status_code == 429:
            time.sleep(2)
            continue
        if not resp.ok:
            raise RuntimeError(f"twitterapi.io 错误 {resp.status_code}: {resp.text[:300]}")

        try:
            data = resp.json()
        except Exception:
            raise RuntimeError(f"twitterapi.io 返回非 JSON 响应: {resp.text[:200]}")

        if isinstance(data, dict) and not data.get("tweets") and not data.get("data") and not data.get("results"):
            err = data.get("message") or data.get("error") or data.get("msg")
            if err:
                raise RuntimeError(f"twitterapi.io 拒绝请求: {err}")

        raw_tweets = data.get("tweets") or data.get("data") or data.get("results") or []

        if not raw_tweets:
            break

        for raw in raw_tweets:
            tweets.append(parse_tweet(raw))
            if len(tweets) >= max_results:
                break

        has_next = data.get("has_next_page") or data.get("hasNextPage") or False
        cursor = data.get("next_cursor") or data.get("nextCursor") or None
        if not has_next or not cursor:
            break

    return tweets[:max_results]
