"""
Topic extraction, narrative clustering, and keyword cloud.
- extract_keywords: pure Python, no API call
- extract_topics & cluster_narratives: Claude Sonnet 4.6 with structured output
"""
from __future__ import annotations
import os
import re
from collections import Counter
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


STOPWORDS = set("""
the a an and or but if so of in on at to for with by from as is are was were be been being
this that these those i you he she it we they me him her us them my your his our their
do does did have has had will would should could can may might must shall
not no nor yes also just only very more most some any all each every both either neither
about over under up down out off into onto than then here there when where why how what who
com https http www rt via amp get got make made like want need say said see seen know new
one two three really much many lot lots still even back now today well way good great nice
i'm you're we're they're don't doesn't didn't won't can't i've we've they've
""".split())

CHINESE_STOP = set("""
的 了 是 在 我 有 和 也 就 不 都 而 及 与 或 一 个 这 那 它 他 她 我们 你们 他们 什么 怎么 哪里 那里
非常 真的 已经 还是 但是 因为 所以 如果 虽然 应该 可能 能够 可以 需要 想要 喜欢 觉得 认为 表示
""".split())


def extract_keywords(tweets: list[dict], top_n: int = 30) -> list[dict]:
    counter: Counter = Counter()
    for t in tweets:
        text = (t.get("text") or "").lower()
        text = re.sub(r"https?://\S+", "", text)
        text = re.sub(r"@\w+", "", text)
        for w in re.findall(r"[a-z][a-z0-9]{2,}", text):
            if w not in STOPWORDS:
                counter[w] += 1
        for zh in re.findall(r"[\u4e00-\u9fa5]{2,4}", text):
            if zh not in CHINESE_STOP:
                counter[zh] += 1
    return [{"word": w, "count": c} for w, c in counter.most_common(top_n)]


# ===== Topics =====

Sentiment = Literal["positive", "negative", "mixed", "neutral"]
Urgency = Literal["high", "medium", "low"]


class Topic(BaseModel):
    topic: str = Field(max_length=100, description="话题名称，简短")
    count: int = Field(ge=1, description="涉及推文数量")
    sentiment: Sentiment
    urgency: Urgency
    action: str = Field(max_length=200, description="推荐行动，一句话")
    tweet_ids: list[int] = Field(description="属于该话题的推文编号，1-based")


class TopicsResult(BaseModel):
    topics: list[Topic]


def extract_topics(tweets: list[dict]) -> list[dict]:
    if not tweets:
        return []

    numbered = "\n".join(f"{i+1}. {t['text'][:180]}" for i, t in enumerate(tweets))

    system = "你是社交聆听话题分析师。从推文集合中抽取 top 6-8 个高信号话题，为每个话题标注情感、紧急度、推荐行动，并关联对应推文编号。"
    user = f"推文列表（编号 1-based）：\n\n{numbered}"

    response = get_client().messages.parse(
        model="claude-sonnet-4-6",
        max_tokens=2500,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=TopicsResult,
    )

    if response.parsed_output is None:
        return []

    # Clip tweet_ids to valid range
    max_id = len(tweets)
    result = []
    for t in response.parsed_output.topics:
        ids = [i for i in t.tweet_ids if 1 <= i <= max_id]
        result.append({
            "topic": t.topic,
            "count": t.count,
            "sentiment": t.sentiment,
            "urgency": t.urgency,
            "action": t.action,
            "tweet_ids": ids,
        })
    return result


# ===== Narrative clustering =====

Phase = Literal["emerging", "heating", "peaking", "declining"]
Reach = Literal["high", "medium", "low"]


class Narrative(BaseModel):
    narrative: str = Field(max_length=60, description="故事线概括，简短")
    phase: Phase = Field(description="生命周期阶段")
    reach: Reach = Field(description="传播力评估")
    kols: list[str] = Field(description="参与的 KOL handle，最多3个")
    tweet_ids: list[int] = Field(description="属于该叙事的推文编号")
    recommendation: str = Field(max_length=200, description="品牌应对建议，一句话")


class NarrativesResult(BaseModel):
    narratives: list[Narrative]


def cluster_narratives(tweets: list[dict]) -> list[dict]:
    if not tweets:
        return []

    numbered = "\n".join(
        f'{i+1}. [@{t["author_username"]} f={t.get("author_followers",0)}] {t["text"][:160]}'
        for i, t in enumerate(tweets)
    )

    system = """你是一位资深传播分析师。

"叙事故事线" (narrative)：一群推文围绕同一个隐含主题形成的讨论脉络，比下面定义的"话题"更高层 —— 话题是显式关键词聚类，叙事是隐含的情感/立场主线。

生命周期阶段：
- emerging：刚冒头，讨论量少但集中
- heating：升温中，多 KOL 加入
- peaking：见顶，饱和传播
- declining：衰退，讨论热度下降

请识别 2-4 条叙事故事线。"""

    user = f"推文（编号 1-based，带作者粉丝数）：\n\n{numbered}"

    response = get_client().messages.parse(
        model="claude-sonnet-4-6",
        max_tokens=2500,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=NarrativesResult,
    )

    if response.parsed_output is None:
        return []

    max_id = len(tweets)
    result = []
    for n in response.parsed_output.narratives:
        ids = [i for i in n.tweet_ids if 1 <= i <= max_id]
        result.append({
            "narrative": n.narrative,
            "phase": n.phase,
            "reach": n.reach,
            "kols": n.kols[:3],
            "tweet_ids": ids,
            "recommendation": n.recommendation,
        })
    return result
