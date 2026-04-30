import os
import uuid
import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "../.env"), override=True)

from collectors.twitter import collect_tweets
from analyzers.classify import classify_tweets
from analyzers.topics import extract_topics
from analyzers.report import generate_report
from analyzers.chat import answer_followup
from analyzers.timeline import build_buckets, infer_milestones
from analyzers.reply import draft_reply
from db import (
    init_db, create_web_link, get_web_link, get_user, get_user_alerts,
    count_user_alerts, create_alert as db_create_alert, update_alert as db_update_alert,
    delete_alert as db_delete_alert, alert_to_dict, MAX_ALERTS_PER_USER,
    normalize_multi_filter, SENTIMENT_ORDER, URGENCY_ORDER,
)
from telegram_bot import (
    handle_update as telegram_handle_update, get_bot_username,
    send_message as telegram_send, format_alert_confirmation,
)
from scheduler import start_scheduler, stop_scheduler, run_alert as scheduler_run_alert

# ===== Telegram long polling (fallback when no webhook) =====
import threading as _threading

_TELEGRAM_POLLING_OFFSET: int = 0
_TELEGRAM_POLLING_LOCK = _threading.Lock()

def _telegram_polling_worker():
    """Background thread: poll Telegram getUpdates every 3s when no webhook is set."""
    import time as _t
    import requests as _req
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        return
    global _TELEGRAM_POLLING_OFFSET
    while True:
        try:
            with _TELEGRAM_POLLING_LOCK:
                offset = _TELEGRAM_POLLING_OFFSET
            url = f"https://api.telegram.org/bot{token}/getUpdates"
            params = {"timeout": 10, "offset": offset, "allowed_updates": ["message"]}
            r = _req.get(url, params=params, timeout=15)
            if r.ok:
                data = r.json()
                if data.get("ok") and data.get("result"):
                    for update in data["result"]:
                        telegram_handle_update(update)
                    new_offset = data["result"][-1]["update_id"] + 1
                    with _TELEGRAM_POLLING_LOCK:
                        _TELEGRAM_POLLING_OFFSET = new_offset
        except Exception as e:
            print(f"[telegram-polling] error: {e}")
        _t.sleep(3)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    start_scheduler()
    # Start Telegram long polling in background thread
    _poll_thread = _threading.Thread(target=_telegram_polling_worker, daemon=True)
    _poll_thread.start()
    yield
    stop_scheduler()


app = FastAPI(title="WeLike Social Listening", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

tasks: dict[str, dict] = {}

# Dedupe identical analyses within ANALYSIS_DEDUPE_TTL: same query + same
# time_range → return the existing task_id instead of re-running the pipeline.
# Saves 300 X API tweet pulls + 4 LLM calls per duplicate request.
import time as _t_mod
ANALYSIS_DEDUPE_TTL = 60 * 60  # 1 hour
_analysis_dedupe: dict[tuple[str, str], tuple[str, float]] = {}  # (query_norm, time_range) -> (task_id, created_at)


def _dedupe_lookup(query: str, time_range: str) -> Optional[str]:
    key = (query.strip().lower(), time_range)
    hit = _analysis_dedupe.get(key)
    if not hit:
        return None
    task_id, created_at = hit
    if _t_mod.time() - created_at > ANALYSIS_DEDUPE_TTL:
        _analysis_dedupe.pop(key, None)
        return None
    # Reuse if the task is alive AND not in error state. In-flight tasks
    # (pending/running) are also reused — frontend will just poll the same
    # task_id and get the result when it finishes. Error tasks fall through
    # so the user can retry.
    task = tasks.get(task_id)
    if not task or task.get("status") == "error":
        return None
    return task_id


def _dedupe_remember(query: str, time_range: str, task_id: str) -> None:
    _analysis_dedupe[(query.strip().lower(), time_range)] = (task_id, _t_mod.time())
# Note: alerts now live in SQLite (see db.py). Created/managed via web (POST /api/web/*)
# or Telegram bot commands. Same data, two interfaces.

frontend_dir = os.path.join(os.path.dirname(__file__), "../frontend")
if os.path.exists(frontend_dir):
    app.mount("/static", StaticFiles(directory=frontend_dir), name="static")


@app.get("/")
async def root():
    index = os.path.join(frontend_dir, "index.html")
    if os.path.exists(index):
        return FileResponse(index)
    return {"message": "WeLike Social Listening API running"}


# ===== Analyze =====

class AnalyzeRequest(BaseModel):
    query: str
    time_range: str = "7d"  # "24h" | "7d" | "14d"
    max_tweets: int = 30


@app.post("/api/analyze")
async def start_analysis(req: AnalyzeRequest):
    # 1h dedupe: identical query + time_range returns the previous task_id.
    cached_id = _dedupe_lookup(req.query, req.time_range)
    if cached_id:
        return {"task_id": cached_id, "cached": True}

    task_id = str(uuid.uuid4())[:8]
    tasks[task_id] = {
        "status": "pending",
        "progress": 0,
        "message": "任务已创建",
        "query": req.query,
        "time_range": req.time_range,
        "result": None,
    }
    _dedupe_remember(req.query, req.time_range, task_id)
    asyncio.create_task(run_analysis(task_id, req.query, req.time_range, req.max_tweets))
    return {"task_id": task_id, "cached": False}


async def run_analysis(task_id: str, query: str, time_range: str, max_tweets: int):
    task = tasks[task_id]
    try:
        # Collector does multi-page fetches across BOTH relevancy and recency
        # sort orders, then dedupes — typically returns ~400-1000 candidates
        # for hot keywords. We rank locally by weighted engagement to surface
        # the genuinely hot content.
        fetch_n = max_tweets  # informs page count; actual returned pool is much larger
        task.update({"status": "running", "progress": 8, "message": "正在从 X 平台采集候选推文 (多页 relevancy + recency 双路)..."})
        candidates = await asyncio.to_thread(collect_tweets, query, fetch_n, time_range)

        if not candidates:
            task.update({
                "status": "done",
                "progress": 100,
                "message": "未找到相关推文",
                "result": build_empty_result(query, time_range),
            })
            return

        # Drop tweets with zero engagement — they're noise / not "热度高"
        meaningful = [t for t in candidates if t.get("engagement", 0) > 0]
        # Fall back to candidates if everything is zero (e.g. very new tweets)
        pool = meaningful if meaningful else candidates

        # Rank by weighted engagement, keep top max_tweets
        pool.sort(key=lambda t: t.get("engagement", 0), reverse=True)
        tweets = pool[:max_tweets]

        top_eng = tweets[0].get("engagement", 0) if tweets else 0
        task.update({
            "progress": 25,
            "message": f"已从 {len(candidates)} 条候选中筛出 {len(tweets)} 条最热推文 (top engagement={top_eng})...",
        })

        task.update({"progress": 40, "message": "正在判定情感、紧急度与建议动作..."})
        tweets = await asyncio.to_thread(classify_tweets, tweets)

        task.update({"progress": 60, "message": "正在识别叙事与热点话题..."})
        topics = await asyncio.to_thread(extract_topics, tweets)

        sentiment_counts = dict(Counter(t["sentiment"] for t in tweets))
        category_counts = dict(Counter(t["category"] for t in tweets))
        urgency_counts = dict(Counter(t["urgency"] for t in tweets))

        # Strategy Report is now on-demand — see POST /api/report/{task_id}/generate.
        # Skipping it here cuts the most expensive single LLM call from every
        # analysis (~$0.06 → $0 unless the user explicitly requests the report).
        result = {
            "query": query,
            "time_range": time_range,
            "tweet_count": len(tweets),
            "sentiment_counts": sentiment_counts,
            "category_counts": category_counts,
            "urgency_counts": urgency_counts,
            "topics": topics,
            "tweets": tweets,
            "report_markdown": "",          # generated on demand
            "report_status": "idle",        # idle | generating | done
        }

        task.update({
            "status": "done",
            "progress": 100,
            "message": "分析完成",
            "result": result,
        })

    except Exception as e:
        import traceback
        print(f"\n[ERROR] task={task_id} query={query}")
        traceback.print_exc()
        task.update({"status": "error", "progress": 0, "message": f"错误：{str(e)}"})


def build_empty_result(query: str, time_range: str) -> dict:
    return {
        "query": query,
        "time_range": time_range,
        "tweet_count": 0,
        "sentiment_counts": {"positive": 0, "negative": 0, "neutral": 0},
        "category_counts": {},
        "urgency_counts": {},
        "topics": [],
        "tweets": [],
        "report_markdown": f"# 未找到数据\n\n关键词 **{query}**（范围 {time_range}）内未找到相关推文。\n\n建议：\n- 使用英文关键词\n- 延长时间范围\n- 使用项目官方 X 账号链接",
        "report_status": "done",  # the empty-result message itself counts as the "report"
    }


@app.get("/api/status/{task_id}")
async def get_status(task_id: str):
    task = tasks.get(task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    return {
        "task_id": task_id,
        "status": task["status"],
        "progress": task["progress"],
        "message": task["message"],
    }


@app.get("/api/report/{task_id}")
async def get_report(task_id: str):
    task = tasks.get(task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    if task["status"] != "done":
        raise HTTPException(400, "Report not ready yet")
    return task["result"]


@app.post("/api/report/{task_id}/generate")
async def generate_report_on_demand(task_id: str):
    """User explicitly requested a strategy report — fire the Sonnet 4.6 call now."""
    task = tasks.get(task_id)
    if not task or task["status"] != "done":
        raise HTTPException(400, "请先完成一次分析")
    result = task["result"]
    status = result.get("report_status", "idle")
    if status == "generating":
        return {"status": "generating", "report_markdown": ""}
    if status == "done" and result.get("report_markdown"):
        return {"status": "done", "report_markdown": result["report_markdown"]}

    result["report_status"] = "generating"
    try:
        report_md = await asyncio.to_thread(
            generate_report,
            result["query"],
            result["tweets"],
            result["topics"],
            result["sentiment_counts"],
        )
    except Exception as e:
        result["report_status"] = "idle"
        raise HTTPException(500, f"生成报告失败：{e}")

    result["report_markdown"] = report_md
    result["report_status"] = "done"
    return {"status": "done", "report_markdown": report_md}


@app.get("/api/export/{task_id}/markdown")
async def export_markdown(task_id: str):
    task = tasks.get(task_id)
    if not task or task["status"] != "done":
        raise HTTPException(404, "Report not ready")
    md = task["result"].get("report_markdown") or ""
    if not md:
        raise HTTPException(400, "请先在页面上点击「确认生成」生成报告")
    q = task["result"]["query"][:20].replace(" ", "_")
    filename = f"welike_report_{q}.md"
    return StreamingResponse(
        iter([md.encode("utf-8")]),
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ===== Follow-up Chat =====

class ChatRequest(BaseModel):
    task_id: str
    question: str
    history: Optional[list[dict]] = None


@app.post("/api/chat")
async def chat(req: ChatRequest):
    task = tasks.get(req.task_id)
    if not task or task.get("status") != "done":
        raise HTTPException(400, "请先完成一次分析")
    result = task["result"]
    answer = await asyncio.to_thread(
        answer_followup,
        req.question,
        result["query"],
        result["tweets"],
        result["topics"],
        result["report_markdown"],
        req.history,
    )
    return {"answer": answer}


# ===== Engagement timeline + milestones =====
# Computed once per task (cached) — frontend draws a Chart.js line + annotations.

_timeline_cache: dict[str, dict] = {}


@app.get("/api/timeline/{task_id}")
async def get_timeline(task_id: str):
    task = tasks.get(task_id)
    if not task or task.get("status") != "done":
        raise HTTPException(400, "请先完成一次分析")
    if task_id in _timeline_cache:
        return _timeline_cache[task_id]

    tweets = task["result"]["tweets"]
    query = task["result"].get("query") or task.get("query") or ""
    buckets = build_buckets(tweets)
    milestones = await asyncio.to_thread(infer_milestones, tweets, buckets, 4, query)
    payload = {"buckets": buckets, "milestones": milestones}
    _timeline_cache[task_id] = payload
    return payload


# ===== Reply generator =====

class ReplyRequest(BaseModel):
    task_id: str
    tweet_index: int  # 0-based index into task.result.tweets
    lang: str = "zh"


@app.post("/api/generate_reply")
async def generate_reply(req: ReplyRequest):
    task = tasks.get(req.task_id)
    if not task or task.get("status") != "done":
        raise HTTPException(400, "请先完成一次分析")
    tweets = task["result"]["tweets"]
    if req.tweet_index < 0 or req.tweet_index >= len(tweets):
        raise HTTPException(400, "tweet_index 越界")
    tweet = tweets[req.tweet_index]
    brand = task["result"].get("query", "")
    draft = await asyncio.to_thread(draft_reply, tweet, brand, req.lang)
    return {"draft": draft, "tweet": tweet}


# ===== Smart Alerts (DB-backed, shared with Telegram bot) =====
#
# Web ↔ Bot pairing flow:
#   1. Web user clicks "Connect Telegram" → POST /api/web/link/start
#      → backend returns {token, deep_link}
#   2. Web opens deep_link (https://t.me/<bot>?start=<token>) in new tab
#   3. User clicks Start in Telegram → bot consumes token, binds chat_id
#   4. Web polls /api/web/link/status until chat_id appears, then stores it locally
#   5. All subsequent /api/web/alerts/* calls include chat_id and act on the
#      same Alert rows the bot's commands manage.


class LinkStartReq(BaseModel):
    tz: Optional[str] = None  # IANA timezone from browser; copied to user on consume


class LinkStartResp(BaseModel):
    token: str
    deep_link: Optional[str] = None
    bot_username: Optional[str] = None


@app.post("/api/web/link/start", response_model=LinkStartResp)
async def web_link_start(req: Optional[LinkStartReq] = None):
    """Generate a one-time pairing token + deep link for Telegram binding."""
    if not os.getenv("TELEGRAM_BOT_TOKEN"):
        raise HTTPException(503, "Telegram bot 未配置")
    tz = (req.tz if req else None) or None
    token = create_web_link(tz=tz)
    bot_username = await asyncio.to_thread(get_bot_username)
    deep_link = f"https://t.me/{bot_username}?start={token}" if bot_username else None
    return LinkStartResp(token=token, deep_link=deep_link, bot_username=bot_username)


@app.get("/api/web/link/status")
async def web_link_status(token: str):
    """Poll: has the user clicked Start in Telegram yet?"""
    link = get_web_link(token)
    if not link:
        raise HTTPException(404, "Token 无效或已过期")
    return {
        "linked": link.chat_id is not None,
        "chat_id": link.chat_id,
        "expired": __import__("datetime").datetime.utcnow() > link.expires_at,
    }


@app.get("/api/web/me")
async def web_me(chat_id: int):
    """Validate stored chat_id and return current user state + alerts."""
    user = get_user(chat_id)
    if not user:
        raise HTTPException(404, "Chat ID 未绑定")
    alerts = [alert_to_dict(a) for a in get_user_alerts(chat_id)]
    return {
        "chat_id": chat_id,
        "username": user.username,
        "first_name": user.first_name,
        "alerts": alerts,
        "max_alerts": MAX_ALERTS_PER_USER,
    }


def _validate_filter(raw: str, canonical_order: tuple, label: str) -> str:
    """Wrap normalize_multi_filter with HTTPException on invalid input."""
    from db import normalize_multi_filter as _norm
    canonical = _norm(raw, canonical_order)
    if canonical is None:
        raise HTTPException(
            400,
            f"Invalid {label}: use 'all', a single option, or a comma-separated "
            f"subset of {','.join(canonical_order)}",
        )
    return canonical


class WebAlertCreate(BaseModel):
    chat_id: int
    handles: list[str] = []
    keywords: list[str] = []
    sentiment_filter: str = "all"
    urgency_filter: str = "all"
    digest_mode: bool = False


@app.post("/api/web/alerts")
async def web_create_alert(req: WebAlertCreate):
    if not get_user(req.chat_id):
        raise HTTPException(403, "Chat ID 未绑定，请先在 Telegram 完成连接")
    if count_user_alerts(req.chat_id) >= MAX_ALERTS_PER_USER:
        raise HTTPException(409, f"已达上限（{MAX_ALERTS_PER_USER} 个 alert）。请先删除旧的再创建。")
    handles = [h.strip().lstrip("@") for h in req.handles if h.strip()]
    keywords = [k.strip() for k in req.keywords if k.strip()]
    if not handles and not keywords:
        raise HTTPException(400, "至少要提供一个 handle 或关键词")
    sentiment_filter = _validate_filter(req.sentiment_filter, SENTIMENT_ORDER, "sentiment_filter")
    urgency_filter = _validate_filter(req.urgency_filter, URGENCY_ORDER, "urgency_filter")
    alert = db_create_alert(
        req.chat_id, handles, keywords, sentiment_filter=sentiment_filter,
    )
    # create_alert helper doesn't accept the new fields directly; patch them on
    if urgency_filter != "all" or req.digest_mode:
        alert = db_update_alert(
            alert.id,
            urgency_filter=urgency_filter,
            digest_mode=req.digest_mode,
        )
    out = alert_to_dict(alert)

    # Mirror the alert summary into the user's Telegram DM so they get the same
    # "what just got created" confirmation regardless of which surface they used.
    # Done as a fire-and-forget thread so a Telegram outage doesn't fail the API.
    try:
        await asyncio.to_thread(
            telegram_send, req.chat_id, format_alert_confirmation(out, source="web")
        )
    except Exception as e:
        print(f"[main] failed to send tg confirmation for chat={req.chat_id}: {e}")

    return out


class WebAlertUpdate(BaseModel):
    chat_id: int
    sentiment_filter: Optional[str] = None
    urgency_filter: Optional[str] = None
    digest_mode: Optional[bool] = None
    active: Optional[bool] = None


def _own_or_404(alert_id: int, chat_id: int):
    alerts = get_user_alerts(chat_id)
    a = next((x for x in alerts if x.id == alert_id), None)
    if not a:
        raise HTTPException(404, "Alert 不存在或不属于你")
    return a


@app.patch("/api/web/alerts/{alert_id}")
async def web_update_alert(alert_id: int, req: WebAlertUpdate):
    _own_or_404(alert_id, req.chat_id)
    fields = {}
    if req.sentiment_filter is not None:
        fields["sentiment_filter"] = _validate_filter(
            req.sentiment_filter, SENTIMENT_ORDER, "sentiment_filter"
        )
    if req.urgency_filter is not None:
        fields["urgency_filter"] = _validate_filter(
            req.urgency_filter, URGENCY_ORDER, "urgency_filter"
        )
    if req.digest_mode is not None:
        fields["digest_mode"] = bool(req.digest_mode)
    if req.active is not None:
        fields["active"] = req.active
    if not fields:
        raise HTTPException(400, "没有要更新的字段")
    a = db_update_alert(alert_id, **fields)
    return alert_to_dict(a)


@app.post("/api/web/alerts/{alert_id}/run")
async def web_run_alert_now(alert_id: int, chat_id: int):
    """Trigger an immediate poll for this alert (skips the 10-min waiting period)."""
    a = _own_or_404(alert_id, chat_id)
    await scheduler_run_alert(alert_to_dict(a))
    # Reload to get updated last_run_at
    refreshed = _own_or_404(alert_id, chat_id)
    return {"ok": True, "alert": alert_to_dict(refreshed)}


@app.delete("/api/web/alerts/{alert_id}")
async def web_delete_alert(alert_id: int, chat_id: int):
    _own_or_404(alert_id, chat_id)
    db_delete_alert(alert_id)
    return {"ok": True}


# ===== Telegram Webhook =====

@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request):
    """Telegram pushes Update payloads here. Configure with:

    curl -X POST "https://api.telegram.org/bot<TOKEN>/setWebhook" \\
         -d "url=<PUBLIC_URL>/api/telegram/webhook" \\
         -d "secret_token=<TELEGRAM_WEBHOOK_SECRET>"
    """
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET")
    if secret:
        provided = request.headers.get("x-telegram-bot-api-secret-token")
        if provided != secret:
            raise HTTPException(403, "Invalid webhook secret")

    try:
        update = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON payload")

    # Run handler off the event loop so the webhook returns 200 fast
    asyncio.create_task(asyncio.to_thread(telegram_handle_update, update))
    return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
