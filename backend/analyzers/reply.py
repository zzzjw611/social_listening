"""
Reply drafter for tweets flagged action=reply_now.
Uses Claude Sonnet 4.6 — short output, but tone matters, so we don't downsize to Haiku.
"""
from __future__ import annotations
import os
from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "../../.env"), override=True)


def draft_reply(tweet: dict, brand_keyword: str, lang: str = "zh") -> str:
    """
    Return a Markdown chunk with 2 reply variants + a short rationale.
    `lang` decides the answer language (mirrors UI toggle).
    """
    author = tweet.get("author_username", "user")
    text = (tweet.get("text") or "").strip()
    sentiment = tweet.get("sentiment", "neutral")
    category = tweet.get("category", "general")
    urgency = tweet.get("urgency", "low")
    summary = tweet.get("summary", "")
    followers = tweet.get("author_followers", 0)
    is_zh = lang == "zh"

    if is_zh:
        system = (
            f"你是 {brand_keyword} 团队的官方社媒回复助手。基于一条需要回复的 X/Twitter 推文，"
            "起草 2 条回复草稿（语气有差异：一条更专业克制，一条更温度/共情）。\n"
            "要求：\n"
            "- 用中文（如果原推文是英文，可用英文）\n"
            "- 单条回复不超过 280 字符\n"
            "- 真诚、不卑不亢，不回避问题\n"
            "- 如果是 bug/投诉：先共情，再说明下一步动作\n"
            "- 如果是功能建议：感谢 + 表态会带回团队 + 邀请补充细节\n"
            "- 不要使用模板化的 'Thanks for your feedback' 等空话\n"
            "- 严格输出 Markdown，结构如下：\n"
            "**草稿 A · 简短直接**\n> 回复内容\n\n"
            "**草稿 B · 共情详细**\n> 回复内容\n\n"
            "**为什么这样回**：一句话说明意图"
        )
        user = (
            f"原推文（@{author}，{followers} 粉，情感 {sentiment}，类别 {category}，紧急度 {urgency}）：\n"
            f"\"{text}\"\n\n"
            f"AI 摘要：{summary or '（无）'}"
        )
    else:
        system = (
            f"You are the {brand_keyword} team's social media reply drafter. Given one X/Twitter tweet that "
            "needs a response, draft 2 reply variants (different tone — one concise/professional, one warmer/empathetic).\n"
            "Rules:\n"
            "- Match the original tweet's language\n"
            "- Each reply ≤ 280 chars\n"
            "- Honest, not defensive\n"
            "- For bugs/complaints: empathy first, then concrete next step\n"
            "- For feature requests: thanks + commit to bring it back + invite details\n"
            "- No template phrases like 'Thanks for your feedback'\n"
            "- Output strictly in Markdown:\n"
            "**Draft A · Concise**\n> reply\n\n"
            "**Draft B · Empathetic**\n> reply\n\n"
            "**Why this works**: one-line rationale"
        )
        user = (
            f"Original tweet (@{author}, {followers} followers, sentiment {sentiment}, category {category}, urgency {urgency}):\n"
            f"\"{text}\"\n\n"
            f"AI summary: {summary or '(none)'}"
        )

    client = Anthropic()
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=900,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    for block in response.content:
        if block.type == "text":
            return block.text
    return ""
