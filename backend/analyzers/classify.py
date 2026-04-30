"""
Batch tweet classification via Claude Haiku 4.5.
Uses structured Pydantic output to guarantee valid JSON.
"""
from __future__ import annotations
import os
from typing import Literal, Optional
from anthropic import Anthropic
from pydantic import BaseModel, Field
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "../../.env"), override=True)

_client: Optional[Anthropic] = None


def get_client() -> Anthropic:
    global _client
    if _client is None:
        if not os.getenv("ANTHROPIC_API_KEY"):
            raise ValueError("ANTHROPIC_API_KEY not set in .env")
        _client = Anthropic()
    return _client


Sentiment = Literal["positive", "negative", "neutral"]
Category = Literal["key_voice", "feature_request", "bug_issue", "competitor", "general"]
Urgency = Literal["high", "medium", "low"]
Action = Literal["reply_now", "log_product", "monitor", "share_amplify", "ignore"]


class TweetClassification(BaseModel):
    id: int = Field(description="推文编号，1-based")
    sentiment: Sentiment
    sentiment_score: float = Field(ge=0.0, le=1.0, description="情感强度 0-1")
    category: Category
    urgency: Urgency
    action: Action
    summary: str = Field(max_length=150, description="中文一句话概括")


class ClassificationBatch(BaseModel):
    results: list[TweetClassification]


def classify_tweets(tweets: list[dict]) -> list[dict]:
    """
    Batch classify with one API call. Enriches each tweet with:
      sentiment / sentiment_score / category / urgency / action / summary
    """
    if not tweets:
        return []

    lines = []
    for i, t in enumerate(tweets):
        lines.append(
            f'{i+1}. [@{t["author_username"]} followers={t.get("author_followers",0)} '
            f'engagement={t.get("engagement",0)}] {t["text"][:240]}'
        )
    tweet_block = "\n".join(lines)

    system = """你是一位资深的社交聆听分析师。请对每一条推文做多维度分析。

分类规则：
- key_voice：高粉丝（>10000）或高互动（>100）账号的重要声音
- feature_request：含 "should have" / "would love" / "希望" / "建议" / "feature"
- bug_issue：含 bug / broken / not working / 崩溃 / 不工作
- competitor：提到其他产品做对比
- general：一般讨论

紧急度规则：
- high：消极情绪 + 高粉丝账号，或明确的 bug/投诉（需 24h 内处理）
- medium：普通功能建议或中等影响 (1 周内)
- low：一般讨论

推荐动作：
- reply_now：立即回复（消极+高影响，或明确投诉）
- log_product：记录到产品后台（功能建议、bug）
- monitor：监控跟踪（一般讨论）
- share_amplify：扩散转发（积极高影响力内容）
- ignore：忽略（低价值内容）
"""

    user = f"请分析以下 {len(tweets)} 条推文：\n\n{tweet_block}"

    client = get_client()
    # 30 tweets × ~120 output tokens each ≈ 3600; pad to 5000 for safety.
    response = client.messages.parse(
        model="claude-haiku-4-5",
        max_tokens=5000,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=ClassificationBatch,
    )

    parsed = response.parsed_output
    if parsed is None:
        # Fallback: mark all neutral/general
        for t in tweets:
            t.setdefault("sentiment", "neutral")
            t.setdefault("sentiment_score", 0.5)
            t.setdefault("category", "general")
            t.setdefault("urgency", "low")
            t.setdefault("action", "monitor")
            t.setdefault("summary", "")
        return tweets

    by_id = {r.id: r for r in parsed.results}
    for i, tweet in enumerate(tweets):
        info = by_id.get(i + 1)
        if info:
            tweet["sentiment"] = info.sentiment
            tweet["sentiment_score"] = info.sentiment_score
            tweet["category"] = info.category
            tweet["urgency"] = info.urgency
            tweet["action"] = info.action
            tweet["summary"] = info.summary
        else:
            tweet.setdefault("sentiment", "neutral")
            tweet.setdefault("sentiment_score", 0.5)
            tweet.setdefault("category", "general")
            tweet.setdefault("urgency", "low")
            tweet.setdefault("action", "monitor")
            tweet.setdefault("summary", "")

        # Follower-count heuristic override
        if tweet.get("author_followers", 0) > 10000 and tweet["category"] == "general":
            tweet["category"] = "key_voice"

    return tweets
