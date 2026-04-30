"""
Market strategy report generation via Claude Sonnet 4.6.
Uses streaming because max_tokens can approach 4000.
"""
import os
from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "../../.env"), override=True)


def generate_report(
    keyword: str,
    tweets: list,
    topics: list,
    sentiment_counts: dict,
) -> str:
    pos = [t for t in tweets if t.get("sentiment") == "positive"][:3]
    neg = [t for t in tweets if t.get("sentiment") == "negative"][:3]
    bugs = [t for t in tweets if t.get("category") == "bug_issue"][:3]
    requests_ = [t for t in tweets if t.get("category") == "feature_request"][:3]

    def fmt(ts):
        return "\n".join(
            f'- @{t["author_username"]} ({t.get("author_followers",0)} 粉, 互动 {t.get("engagement",0)}): '
            f'"{t["text"][:140]}"'
            for t in ts
        ) or "暂无"

    topic_list = "\n".join(
        f'- {t["topic"]} (推文 {t["count"]}, 情感 {t["sentiment"]}, 紧急度 {t["urgency"]}, 建议: {t["action"]})'
        for t in topics
    ) or "暂无"

    total = sum(sentiment_counts.values()) or 1
    pos_pct = round(sentiment_counts.get("positive", 0) / total * 100)
    neg_pct = round(sentiment_counts.get("negative", 0) / total * 100)
    neu_pct = max(0, 100 - pos_pct - neg_pct)

    system = """你是一位专业的数字营销社交聆听顾问。请基于给定的 X 平台社交聆听数据，生成一份中文 Markdown 格式的市场应对策略报告。

报告必须：
- 语言专业、具体、可执行，避免空话
- 结构严格按照用户要求
- 每条建议都要落到具体行动（谁做、做什么、什么时间）
- 使用 Markdown 格式化（## 二级标题、- 列表、**加粗** 关键词）"""

    user = f"""## 数据摘要
- 监测关键词：{keyword}
- 分析推文数：{len(tweets)} 条（按互动量排序后的高热度样本）
- 情感分布：积极 {pos_pct}% / 消极 {neg_pct}% / 中性 {neu_pct}%

## 积极讨论示例
{fmt(pos)}

## 消极讨论示例
{fmt(neg)}

## Bug / 问题投诉
{fmt(bugs)}

## 功能建议
{fmt(requests_)}

## 热点话题
{topic_list}

---

请严格按以下结构输出完整报告：

# 📊 WeLike 社交聆听与市场策略报告
## 监测对象：{keyword}

## 一、社交聆听概览
(整体情绪倾向、讨论热度、核心话题)

## 二、积极讨论与品牌优势
(用户认可点、可放大扩散的声音)

## 三、风险与负面信号
(消极话题、Bug 报告、潜在危机)

## 四、热点话题深度分析
(逐一分析 top 话题的成因、影响、建议行动)

## 五、市场应对策略建议（按优先级）
(5-8 条具体、可执行的营销、公关、产品建议)

## 六、行动计划时间表
(近 1 周 / 近 1 月)"""

    client = Anthropic()
    with client.messages.stream(
        model="claude-sonnet-4-6",
        max_tokens=4000,
        system=system,
        messages=[{"role": "user", "content": user}],
    ) as stream:
        final = stream.get_final_message()

    for block in final.content:
        if block.type == "text":
            return block.text
    return ""
