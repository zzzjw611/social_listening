"""One-shot helper: register the Telegram bot webhook against the running ngrok URL.

Usage:
    python3 scripts/setup_telegram_webhook.py            # auto-detect ngrok URL
    python3 scripts/setup_telegram_webhook.py <URL>      # use a specific public URL

It reads TELEGRAM_BOT_TOKEN and TELEGRAM_WEBHOOK_SECRET from .env in the project
root, then calls the Telegram setWebhook API. Prints the result.
"""
import os
import sys
import json
import urllib.request
import urllib.parse


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(ROOT, ".env")


def load_env():
    env = {}
    if not os.path.exists(ENV_PATH):
        return env
    with open(ENV_PATH) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def detect_ngrok_url():
    """Read ngrok's local management API to find the public HTTPS URL."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:4040/api/tunnels", timeout=3) as r:
            data = json.loads(r.read())
        for t in data.get("tunnels", []):
            url = t.get("public_url", "")
            if url.startswith("https://"):
                return url
    except Exception as e:
        print(f"[!] 无法连到 ngrok 本地 API（http://127.0.0.1:4040）: {e}")
        print("    请确认你已经在另一个终端跑了：ngrok http 8000")
        return None
    return None


def set_webhook(token: str, public_url: str, secret: str) -> dict:
    webhook_url = public_url.rstrip("/") + "/api/telegram/webhook"
    payload = urllib.parse.urlencode({
        "url": webhook_url,
        "secret_token": secret,
        "drop_pending_updates": "true",
    }).encode()
    api = f"https://api.telegram.org/bot{token}/setWebhook"
    with urllib.request.urlopen(api, data=payload, timeout=10) as r:
        return json.loads(r.read())


def get_webhook_info(token: str) -> dict:
    api = f"https://api.telegram.org/bot{token}/getWebhookInfo"
    with urllib.request.urlopen(api, timeout=10) as r:
        return json.loads(r.read())


def main():
    env = load_env()
    token = env.get("TELEGRAM_BOT_TOKEN")
    secret = env.get("TELEGRAM_WEBHOOK_SECRET")
    if not token:
        print("❌ .env 里没找到 TELEGRAM_BOT_TOKEN")
        sys.exit(1)
    if not secret:
        print("❌ .env 里没找到 TELEGRAM_WEBHOOK_SECRET")
        sys.exit(1)

    public_url = sys.argv[1] if len(sys.argv) > 1 else detect_ngrok_url()
    if not public_url:
        print("❌ 没有拿到公网 URL。请在另一个终端先跑：ngrok http 8000")
        sys.exit(1)

    print(f"📡 注册 webhook: {public_url}/api/telegram/webhook")
    result = set_webhook(token, public_url, secret)
    if result.get("ok"):
        print(f"✅ {result.get('description', '已注册')}")
    else:
        print(f"❌ 失败: {result}")
        sys.exit(1)

    info = get_webhook_info(token).get("result", {})
    print("\n当前 webhook 状态：")
    print(f"  URL:                  {info.get('url')}")
    print(f"  Pending updates:      {info.get('pending_update_count', 0)}")
    print(f"  Last error:           {info.get('last_error_message') or '(无)'}")
    print("\n搞定。现在去 Telegram 里搜你的 bot，发 /start 试试。")


if __name__ == "__main__":
    main()
