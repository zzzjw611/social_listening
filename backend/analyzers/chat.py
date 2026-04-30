"""
Follow-up Q&A grounded in the captured tweets + report.
Uses Claude Sonnet 4.6 with prompt caching on the evidence block
so multi-turn follow-ups reuse the cached prefix (~90% cheaper reads).
"""
from __future__ import annotations
import os
from typing import Optional
from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "../../.env"), override=True)


def _build_evidence(
    keyword: str,
    tweets: list[dict],
    topics: list[dict],
    report_markdown: str,
) -> str:
    """Build the stable evidence block that will be cached across chat turns."""
    sample = tweets[:30]
    evidence = "\n".join(
        f'[推文{i+1}] @{t["author_username"]} '
        f'(情感:{t.get("sentiment","?")}, 类别:{t.get("category","?")}, '
        f'紧急度:{t.get("urgency","?")}, 建议:{t.get("action","?")}): '
        f'{t["text"][:180]}'
        for i, t in enumerate(sample)
    )
    topic_block = "\n".join(
        f'- {t["topic"]} (紧急度:{t.get("urgency","?")}, 建议:{t.get("action","?")}, '
        f'关联推文:{",".join(f"#{i}" for i in t.get("tweet_ids", []))})'
        for t in topics
    )

    # NOTE: this string must be byte-stable across requests to hit the cache.
    # Don't interpolate timestamps, UUIDs, or per-turn data here.
    return f"""你是 WeLike 社交聆听的分析助手。用户监测的关键词是「{keyword}」。

# 已采集的推文证据（共 {len(sample)} 条，按编号引用）
{evidence}

# 已识别的话题
{topic_block}

# 已生成的策略报告（完整）
{report_markdown}

# 回答规则
- 只基于以上证据回答，不要编造
- 中文回复，简洁专业，用 Markdown
- 引用证据时用 [推文1] [推文3] 格式，用户可点击跳转
- 如果证据不足，明确说明"当前数据无法支撑此结论"
- 给出的建议要具体、可执行（谁做、做什么、什么时间）"""


def answer_followup(
    question: str,
    keyword: str,
    tweets: list,
    topics: list,
    report_markdown: str,
    history: Optional[list] = None,
) -> str:
    """Single-turn answer; earlier chat turns passed as history."""
    evidence = _build_evidence(keyword, tweets, topics, report_markdown)

    # System as a list-of-blocks with cache_control on the last block —
    # the evidence is frozen per task, so every follow-up question hits the cache.
    system_blocks = [
        {
            "type": "text",
            "text": evidence,
            "cache_control": {"type": "ephemeral"},
        }
    ]

    messages = []
    for h in (history or [])[-8:]:
        role = h.get("role")
        content = h.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": question})

    client = Anthropic()
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1500,
        system=system_blocks,
        messages=messages,
    )

    # Log cache efficiency — shows up in server logs for debugging
    usage = response.usage
    if getattr(usage, "cache_read_input_tokens", 0):
        print(
            f"[chat] cache hit: read={usage.cache_read_input_tokens} "
            f"uncached_in={usage.input_tokens} out={usage.output_tokens}"
        )
    elif getattr(usage, "cache_creation_input_tokens", 0):
        print(
            f"[chat] cache created: wrote={usage.cache_creation_input_tokens} "
            f"uncached_in={usage.input_tokens} out={usage.output_tokens}"
        )

    for block in response.content:
        if block.type == "text":
            return block.text
    return ""
