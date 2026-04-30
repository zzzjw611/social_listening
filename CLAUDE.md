# WeLike · Social Listening — 项目指南

## 项目简介

面向 AI / 品牌团队的 X 平台社交聆听工具，沿用 WeLike 品牌设计（黑 + 薄荷绿 #06F5B7）。

相比上一版 sentiment-tool，本版本实现了《舆情监控工具情况&对比》需求文档中的所有优化项：

- **时间范围可选**（24h / 7d / 14d）
- **多维度分类**：Key Voices、功能建议、Bug/投诉、竞品对比、一般讨论
- **紧急度标签**：high / medium / low
- **建议动作**：立即回复 / 产品记录 / 监控跟踪 / 扩散转发 / 忽略
- **热点话题 ↔ 原始推文**：topic 可点击跳转至对应推文
- **关键词云图**：自动聚合高频词（中英文）
- **叙事聚类 (Narrative Clustering)**：识别故事线 + 传播阶段 + 介入建议
- **Key Voices 识别**：按粉丝数 × 互动量加权高亮
- **竞品并排对比**：2-4 个关键词同时分析
- **Smart Alerts**：监测自己的项目 handle，可推送到 Telegram
- **Follow-up Q&A**：基于已采集数据的追问聊天（集成 DeepSeek）

## 技术栈

- **后端**：FastAPI + Python 3.9
- **前端**：纯 HTML/CSS/JS（Fraunces 斜体 + JetBrains Mono + Inter）
- **采集**：官方 X API v2（Bearer Token）优先，twitterapi.io 作为备选
- **分析**：Claude API（Anthropic SDK）
  - 分类（情感/类别/紧急度/动作）：**Claude Haiku 4.5** — 快 & 便宜，20 条一次批量
  - 话题 / 叙事聚类 / 报告 / 聊天：**Claude Sonnet 4.6** — 推理更强
  - Pydantic 结构化输出（`messages.parse`）保证 JSON 有效
  - 聊天 evidence 开启 Prompt Caching，多轮对话 cache read ≈ 10% 原价
- **（可选）推送**：Telegram Bot API

## 目录结构

```
WeLike_Social Listening/
├── .env.example            # API Key 模板
├── start.sh                # 一键启动脚本
├── railway.toml            # Railway 部署配置
├── CLAUDE.md               # 本文件
├── backend/
│   ├── main.py             # FastAPI 主入口，所有 API 路由
│   ├── requirements.txt
│   ├── collectors/
│   │   └── twitter.py      # twitterapi.io 推文采集 (支持时间范围)
│   └── analyzers/
│       ├── classify.py     # 情感 + 类别 + 紧急度 + 动作 (单次批量调用)
│       ├── topics.py       # 热点话题 + 叙事聚类 + 关键词云
│       ├── report.py       # 市场策略报告 (Markdown)
│       └── chat.py         # 基于证据的 follow-up Q&A
└── frontend/
    ├── index.html          # 三大视图：分析 / 对比 / Alerts
    ├── style.css           # WeLike 品牌样式
    └── app.js              # 前端逻辑
```

## 快速启动

### 1. 配置 API Keys

```bash
cp .env.example .env
```

编辑 `.env`，采集源二选一（填一个即可）：

- `X_BEARER_TOKEN`：官方 X API v2 Bearer Token（[developer.x.com](https://developer.x.com)）。推荐。⚠️ `search/recent` 需 Basic 及以上套餐。
- `TWITTERAPI_KEY`：第三方代理 [twitterapi.io](https://twitterapi.io)，作为备选。

必填：
- `ANTHROPIC_API_KEY`：[console.anthropic.com](https://console.anthropic.com) — 用于 Haiku 4.5 + Sonnet 4.6

选填：
- `TELEGRAM_BOT_TOKEN`：Smart Alerts 推送到 Telegram

采集优先级：若同时配置，优先使用 `X_BEARER_TOKEN`；若官方 API 返回 403（套餐不够）且 `TWITTERAPI_KEY` 已设置，自动回落到 twitterapi.io。

### 2. 启动

```bash
bash start.sh
```

或手动：

```bash
pip3 install -r backend/requirements.txt
cd backend && python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### 3. 访问

打开 http://localhost:8000

## API 接口

### 社交聆听
| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/analyze` | 提交分析任务 (body: query, time_range, max_tweets) |
| GET  | `/api/status/{task_id}` | 查询进度 |
| GET  | `/api/report/{task_id}` | 获取完整结果 |
| GET  | `/api/export/{task_id}/markdown` | 下载 Markdown 报告 |

### 竞品对比
| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/compare` | 多关键词并排对比 (2-4 个) |

### Follow-up Chat
| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/chat` | 基于 task 结果的追问 (body: task_id, question, history) |

### Smart Alerts
| 方法 | 路径 | 说明 |
|------|------|------|
| POST   | `/api/alerts` | 创建监测 |
| GET    | `/api/alerts` | 列出所有监测 |
| POST   | `/api/alerts/{id}/run` | 立即执行监测 |
| DELETE | `/api/alerts/{id}` | 删除监测 |

## 云端部署 (Railway)

1. 推到 GitHub 仓库
2. [railway.app](https://railway.app) → New Project → Deploy from GitHub Repo
3. Variables 标签页配置 `TWITTERAPI_KEY` / `DEEPSEEK_API_KEY` / `TELEGRAM_BOT_TOKEN`
4. Settings → Domains → Generate Domain

## 设计规范

品牌色：
- 背景：`#000000` / `#0a0a0a` / `#0e0e0e`
- 主色：`#06F5B7`（WeLike mint green）
- 危险：`#FF5C7A`
- 中性：`#8B9AFF`
- 警告：`#FFB74D`

字体：
- 英文标题：`Fraunces` italic（serif）
- 等宽标签：`JetBrains Mono`
- 正文：`Inter`

## 关于数据持久化

当前所有 task / alert 状态都存在内存字典中，服务重启会丢失。
生产环境建议接入 PostgreSQL + Redis（参考 WeLike-Vibe-Coding-Roadmap）。
