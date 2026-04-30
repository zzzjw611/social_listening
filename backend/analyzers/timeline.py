"""
Engagement timeline + milestone inference.
- buckets: pure Python aggregation by day (UTC)
- milestones: Claude Haiku 4.5 reads the top tweets from spike days and labels each
"""
from __future__ import annotations
import os
from collections import defaultdict
from typing import Optional
from anthropic import Anthropic
from pydantic import BaseModel, Field
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "../../.env"), override=True)


def _parse_day(created_at: str) -> Optional[str]:
    """Slice ISO 8601 timestamp → 'YYYY-MM-DD' (UTC). Return None if unparseable."""
    if not created_at or len(created_at) < 10:
        return None
    return created_at[:10]


def build_buckets(tweets: list[dict]) -> list[dict]:
    """Group tweets into per-day buckets with count + total engagement."""
    by_day: dict[str, dict] = defaultdict(lambda: {"count": 0, "engagement": 0})
    for t in tweets:
        day = _parse_day(t.get("created_at", ""))
        if not day:
            continue
        by_day[day]["count"] += 1
        by_day[day]["engagement"] += int(t.get("engagement", 0))
    return [
        {"date": day, "count": v["count"], "engagement": v["engagement"]}
        for day, v in sorted(by_day.items())
    ]


class Milestone(BaseModel):
    date: str = Field(description="ISO date YYYY-MM-DD")
    title: str = Field(max_length=40, description="项目里程碑短标签，如 '发布 v2'、'融资' 或 '危机回应'")
    summary: str = Field(max_length=120, description="一句话说明这个里程碑事件")


class MilestonesResult(BaseModel):
    milestones: list[Milestone]


def _extract_official_handle(query: str) -> Optional[str]:
    """If the analysis query is a URL/handle, pull out the username so we can
    prefer that account's tweets when picking milestone anchors. Returns None
    for plain keyword queries."""
    if not query:
        return None
    q = query.strip()
    if "twitter.com/" in q or "x.com/" in q:
        return q.rstrip("/").split("/")[-1].lstrip("@").lower()
    if q.startswith("@") and " " not in q:
        return q[1:].lower()
    return None


def infer_milestones(
    tweets: list[dict],
    buckets: list[dict],
    top_k: int = 4,
    query: str = "",
) -> list[dict]:
    """
    Pick the top-K days by engagement and ask Claude to label each as a project
    milestone (launch, announcement, controversy, partnership, etc).
    Falls back to empty list if there's not enough data.
    """
    if not tweets or len(buckets) < 2:
        return []

    # Engagement-weighted spike days
    spikes = sorted(buckets, key=lambda b: b["engagement"], reverse=True)[:top_k]
    spike_dates = sorted({b["date"] for b in spikes if b["engagement"] > 0})
    if not spike_dates:
        return []

    # Group top tweets by spike date (max 5 per day, ranked by engagement)
    by_day: dict[str, list[dict]] = defaultdict(list)
    for t in tweets:
        day = _parse_day(t.get("created_at", ""))
        if day in spike_dates:
            by_day[day].append(t)
    for day in by_day:
        by_day[day].sort(key=lambda t: int(t.get("engagement", 0)), reverse=True)
        by_day[day] = by_day[day][:5]

    # Build the evidence block
    blocks = []
    for day in spike_dates:
        rows = by_day.get(day, [])
        if not rows:
            continue
        sample = "\n".join(
            f'  - @{r.get("author_username","?")} ({r.get("author_followers",0)} 粉, '
            f'互动 {r.get("engagement",0)}): {(r.get("text") or "")[:160]}'
            for r in rows
        )
        blocks.append(f"## 日期 {day}\n{sample}")
    if not blocks:
        return []

    system = (
        "你是项目动态分析师。给定几个'热度峰值日'及当日的代表性推文，"
        "请判断每天发生的最可能的项目里程碑事件（产品发布 / 融资 / 合作 / 危机 / 重大公告 / 用户增长 等）。"
        "如果某一天的推文看起来只是日常讨论而非里程碑，可以省略该日。"
        "标题简短（≤12 字），摘要客观、具体。"
    )
    user = "请为以下峰值日生成里程碑标签：\n\n" + "\n\n".join(blocks)

    client = Anthropic()
    try:
        response = client.messages.parse(
            model="claude-haiku-4-5",
            max_tokens=1500,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_format=MilestonesResult,
        )
    except Exception as e:
        print(f"[timeline] milestone inference failed: {e}")
        return []

    if response.parsed_output is None:
        return []

    # Index tweets by their original position in the analyzed list so the
    # frontend has a stable reference for each milestone's source tweet.
    tweet_idx_by_id = {id(t): i for i, t in enumerate(tweets)}

    # If the analysis query is a URL/handle, prefer the official account's
    # tweet from that day as the milestone source. Falls back to the day's
    # top-engagement tweet when no official-handle tweet is in the pool.
    official = _extract_official_handle(query)

    def pick_anchor(day_rows: list[dict]) -> Optional[dict]:
        if not day_rows:
            return None
        if official:
            for r in day_rows:
                if (r.get("author_username") or "").lower() == official:
                    return r  # first official-account tweet (already sorted by engagement)
        return day_rows[0]

    valid_dates = {b["date"] for b in buckets}
    out = []
    for m in response.parsed_output.milestones:
        if m.date not in valid_dates:
            continue
        anchor = pick_anchor(by_day.get(m.date, []))
        out.append({
            "date": m.date,
            "title": m.title,
            "summary": m.summary,
            "tweet_url": (anchor or {}).get("url", "") if anchor else "",
            "tweet_index": tweet_idx_by_id.get(id(anchor), -1) if anchor else -1,
            "author": (anchor or {}).get("author_username", "") if anchor else "",
        })
    return out
