import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import timezone
from html import unescape
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import feedparser
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv

try:
    from openai import OpenAI
except Exception:
    OpenAI = None


load_dotenv()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("crypto_rss_bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5-mini")

CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "5"))
MIN_RULE_SCORE = int(os.getenv("MIN_RULE_SCORE", "5"))
MIN_AI_IMPORTANCE = int(os.getenv("MIN_AI_IMPORTANCE", "9"))
MAX_POSTS_PER_RUN = int(os.getenv("MAX_POSTS_PER_RUN", "2"))

OPENAI_ENABLED = os.getenv("OPENAI_ENABLED", "true").lower() == "true"
DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"
SEND_WITHOUT_AI = os.getenv("SEND_WITHOUT_AI", "false").lower() == "true"
DATABASE_PATH = os.getenv("DATABASE_PATH", "news.db")
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "20"))
MAX_SUMMARY_CHARS = int(os.getenv("MAX_SUMMARY_CHARS", "1200"))

RSS_FEEDS = [
    "https://www.coinbase.com/blog/rss",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://www.theblock.co/rss.xml",
    "https://blog.kraken.com/feed",
    "https://www.binance.com/en/blog/rss/all",
    "https://www.okx.com/learn/feed",
]

HIGH_PRIORITY_PATTERNS = {
    r"\bsec\b": 4,
    r"\bcftc\b": 3,
    r"\blawsuit\b": 4,
    r"\bsettlement\b": 3,
    r"\bapproved?\b": 3,
    r"\bdenied?\b": 3,
    r"\bhack(ed)?\b": 5,
    r"\bexploit\b": 5,
    r"\bbreach\b": 5,
    r"\bstolen\b": 4,
    r"\bfrozen?\b": 4,
    r"\bbankruptcy\b": 5,
    r"\binsolven\w*\b": 5,
    r"\bli(st|sting)\b": 3,
    r"\bdelist\w*\b": 4,
    r"\bmainnet\b": 3,
    r"\bupgrade\b": 2,
    r"\bfork\b": 3,
    r"\bpartnership\b": 2,
    r"\bacquisition\b": 3,
    r"\binvestigation\b": 4,
    r"\bdoj\b": 4,
    r"\btreasury\b": 3,
    r"\bfed\b": 3,
    r"\bblackrock\b": 3,
    r"\bgrayscale\b": 3,
    r"\bbitcoin\b": 1,
    r"\bethereum\b": 1,
    r"\bsolana\b": 1,
    r"\bxrp\b": 1,
    r"\bstablecoin\b": 3,
    r"\bregulat\w*\b": 3,
}

LOW_PRIORITY_PATTERNS = {
    r"\bweekly recap\b": -4,
    r"\broundup\b": -3,
    r"\bguide\b": -4,
    r"\bhow to\b": -4,
    r"\blearn\b": -4,
    r"\bexplainer\b": -3,
    r"\btutorial\b": -4,
    r"\bprice prediction\b": -5,
    r"\bop-ed\b": -3,
    r"\bopinion\b": -3,
    r"\bpodcast\b": -4,
    r"\bnewsletter\b": -3,
    r"\bmarket wrap\b": -3,
    r"\bweek ahead\b": -3,
    r"\bmorning minute\b": -4,
    r"\bunder exposed\b": -4,
    r"\binterview\b": -3,
    r"\bdaily\b": -3,
    r"\brecap\b": -4,
    r"\bpredictions\b": -4,
}

SYSTEM_PROMPT = (
    "Ты редактор крипто-новостного Telegram-канала. "
    "Оценивай только важность новости для широкой крипто-аудитории и ее возможное влияние на рынок. "
    "Игнорируй маркетинговый шум, обучающие материалы, дайджесты, интервью, подборки и второстепенные анонсы. "
    "Отвечай строго JSON-объектом без markdown."
)

USER_PROMPT_TEMPLATE = """
Оцени новость.

Верни JSON с полями:
- publish: true или false
- importance: число от 1 до 10
- category: одно из [regulation, exchange, listing, security, macro, network, product, defi, nft, other]
- reason: кратко, 1-2 предложения
- title_ru: короткий заголовок для Telegram на русском
- text_ru: готовый пост на русском, максимум 600 символов, без воды, с фокусом на сути и рыночном значении

Правила:
- Публиковать только если новость действительно важная или может заметно повлиять на рынок, ликвидность, доступ к активам, безопасность средств, регуляцию, крупные сети или топ-биржи.
- Не публиковать обычные обзоры, гайды, еженедельные дайджесты, маркетинговые анонсы, интервью и подборки без рыночной значимости.
- Если важность ниже {min_ai_importance} из 10 - publish должен быть false.
- Не считать обычное упоминание ETF достаточной причиной для публикации.
- Не публиковать новости формата: рынок вырос, рынок упал, монета выросла на X%, прогнозы цены, интервью, мнения и обзоры дня.
- В конце text_ru добавь строку: Источник: <source_name>
- Не используй эмодзи.
- Не используй длинное тире.

Данные новости:
SOURCE: {source_name}
TITLE: {title}
LINK: {link}
PUBLISHED: {published}
SUMMARY: {summary}
""".strip()


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Crypto RSS bot is running")

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    logger.info("Health server started on port %s", port)
    server.serve_forever()


class NewsDB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self._setup()

    def _setup(self) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                news_hash TEXT UNIQUE,
                source_name TEXT,
                title TEXT,
                link TEXT,
                published TEXT,
                summary TEXT,
                rule_score INTEGER,
                ai_importance INTEGER,
                ai_publish INTEGER,
                category TEXT,
                posted INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        self.conn.commit()

    def exists(self, news_hash: str) -> bool:
        cur = self.conn.cursor()
        cur.execute("SELECT 1 FROM items WHERE news_hash = ? LIMIT 1", (news_hash,))
        return cur.fetchone() is not None

    def insert_item(self, item: Dict[str, Any]) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT OR IGNORE INTO items (
                news_hash, source_name, title, link, published, summary,
                rule_score, ai_importance, ai_publish, category, posted
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item["news_hash"],
                item["source_name"],
                item["title"],
                item["link"],
                item.get("published", ""),
                item.get("summary", ""),
                item.get("rule_score", 0),
                item.get("ai_importance"),
                1 if item.get("ai_publish") else 0 if item.get("ai_publish") is not None else None,
                item.get("category"),
                1 if item.get("posted") else 0,
            ),
        )
        self.conn.commit()

    def mark_posted(self, news_hash: str) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE items SET posted = 1 WHERE news_hash = ?", (news_hash,))
        self.conn.commit()


def clean_html(text: str) -> str:
    text = unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_SUMMARY_CHARS]


def make_news_hash(title: str, link: str) -> str:
    base = f"{title.strip().lower()}|{link.strip()}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


def source_name_from_url(url: str) -> str:
    netloc = urlparse(url).netloc.lower()
    netloc = netloc.replace("www.", "")
    return netloc


def score_text(title: str, summary: str) -> int:
    text = f"{title} {summary}".lower()
    score = 0

    for pattern, value in HIGH_PRIORITY_PATTERNS.items():
        if re.search(pattern, text, flags=re.I):
            score += value

    for pattern, value in LOW_PRIORITY_PATTERNS.items():
        if re.search(pattern, text, flags=re.I):
            score += value

    return score


def fetch_feed_entries(feed_url: str) -> List[Dict[str, Any]]:
    logger.info("Loading feed: %s", feed_url)
    parsed = feedparser.parse(feed_url)

    if parsed.bozo:
        logger.warning("Feed parsing warning for %s: %s", feed_url, getattr(parsed, "bozo_exception", "unknown"))

    items: List[Dict[str, Any]] = []

    for entry in parsed.entries:
        title = (entry.get("title") or "").strip()
        link = (entry.get("link") or "").strip()
        summary = clean_html(entry.get("summary") or entry.get("description") or "")
        published = entry.get("published") or entry.get("updated") or ""

        if not title or not link:
            continue

        items.append(
            {
                "title": title,
                "link": link,
                "summary": summary,
                "published": published,
                "source_name": source_name_from_url(feed_url),
            }
        )

    return items


def escape_html(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def build_telegram_message(title_ru: str, text_ru: str, link: str) -> str:
    safe_text = text_ru.strip()
    safe_title = title_ru.strip()
    return f"<b>{escape_html(safe_title)}</b>\n\n{escape_html(safe_text)}\n\n<a href=\"{link}\">Читать подробнее</a>"


def send_to_telegram(message_html: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHANNEL_ID:
        raise RuntimeError("TELEGRAM_BOT_TOKEN или TELEGRAM_CHANNEL_ID не заполнены")

    if DRY_RUN:
        logger.info("DRY_RUN enabled. Message not sent:\n%s", message_html)
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHANNEL_ID,
        "text": message_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }

    response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")


def get_openai_client() -> Optional[Any]:
    if not OPENAI_ENABLED:
        return None

    if not OPENAI_API_KEY:
        logger.warning("OPENAI_ENABLED=true, but OPENAI_API_KEY is empty")
        return None

    if OpenAI is None:
        logger.warning("Package openai is not installed")
        return None

    return OpenAI(api_key=OPENAI_API_KEY)


def ai_filter_and_rewrite(client: Any, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    prompt = USER_PROMPT_TEMPLATE.format(
        source_name=item["source_name"],
        title=item["title"],
        link=item["link"],
        published=item.get("published", ""),
        summary=item.get("summary", ""),
        min_ai_importance=MIN_AI_IMPORTANCE,
    )

    response = client.responses.create(
        model=OPENAI_MODEL,
        input=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        text={"format": {"type": "json_object"}},
    )

    data = json.loads(response.output_text)
    return data


def process_item(db: NewsDB, client: Optional[Any], item: Dict[str, Any]) -> Tuple[bool, str]:
    news_hash = make_news_hash(item["title"], item["link"])
    item["news_hash"] = news_hash

    if db.exists(news_hash):
        return False, "duplicate"

    item["rule_score"] = score_text(item["title"], item.get("summary", ""))

    if item["rule_score"] < MIN_RULE_SCORE:
        item.update(
            {
                "ai_importance": None,
                "ai_publish": False,
                "category": None,
                "posted": False,
            }
        )
        db.insert_item(item)
        return False, f"low_rule_score={item['rule_score']}"

    ai_data = None

    if client is not None:
        try:
            ai_data = ai_filter_and_rewrite(client, item)
        except Exception as exc:
            logger.exception("AI filtering failed for %s: %s", item["link"], exc)

    if ai_data:
        item["ai_importance"] = int(ai_data.get("importance", 0) or 0)
        item["ai_publish"] = bool(ai_data.get("publish", False))
        item["category"] = (ai_data.get("category") or "other")[:50]
        item["posted"] = False

        db.insert_item(item)

        if item["ai_importance"] < MIN_AI_IMPORTANCE:
            return False, f"ai_low_importance={item['ai_importance']} min_required={MIN_AI_IMPORTANCE}"

        if not item["ai_publish"]:
            return False, f"ai_rejected importance={item['ai_importance']}"

        title_ru = (ai_data.get("title_ru") or item["title"])[:200]
        text_ru = (ai_data.get("text_ru") or item.get("summary") or item["title"])[:900]

        message = build_telegram_message(title_ru, text_ru, item["link"])

        send_to_telegram(message)
        db.mark_posted(news_hash)

        return True, f"posted_ai importance={item['ai_importance']} category={item['category']}"

    if SEND_WITHOUT_AI:
        fallback_title = item["title"]
        fallback_text = (
            f"Важная новость из источника {item['source_name']}.\n\n"
            f"{item.get('summary', '')[:450]}\n\n"
            f"Источник: {item['source_name']}"
        )

        item.update(
            {
                "ai_importance": None,
                "ai_publish": True,
                "category": "other",
                "posted": False,
            }
        )

        db.insert_item(item)

        message = build_telegram_message(fallback_title, fallback_text, item["link"])

        send_to_telegram(message)
        db.mark_posted(news_hash)

        return True, "posted_without_ai"

    item.update(
        {
            "ai_importance": None,
            "ai_publish": False,
            "category": None,
            "posted": False,
        }
    )

    db.insert_item(item)

    return False, "ai_unavailable"


def run_once() -> None:
    logger.info("Starting scan")

    db = NewsDB(DATABASE_PATH)
    client = get_openai_client()

    total_new = 0
    total_posted = 0

    for feed_url in RSS_FEEDS:
        try:
            items = fetch_feed_entries(feed_url)
        except Exception as exc:
            logger.exception("Failed to fetch feed %s: %s", feed_url, exc)
            continue

        for item in items:
            try:
                posted, reason = process_item(db, client, item)

                total_new += 1

                logger.info("%s | %s | %s", item["source_name"], item["title"][:120], reason)

                if posted:
                    total_posted += 1

                    if total_posted >= MAX_POSTS_PER_RUN:
                        logger.info("Max posts per run reached: %s", MAX_POSTS_PER_RUN)
                        logger.info("Scan stopped early. processed=%s posted=%s", total_new, total_posted)
                        return

                time.sleep(1)

            except Exception as exc:
                logger.exception("Failed to process item %s: %s", item.get("link"), exc)

    logger.info("Scan finished. processed=%s posted=%s", total_new, total_posted)


def validate_env() -> None:
    missing = []

    if not TELEGRAM_BOT_TOKEN:
        missing.append("TELEGRAM_BOT_TOKEN")

    if not TELEGRAM_CHANNEL_ID:
        missing.append("TELEGRAM_CHANNEL_ID")

    if missing and not DRY_RUN:
        raise RuntimeError(f"Заполните переменные окружения: {', '.join(missing)}")


def main() -> None:
    validate_env()

    health_thread = threading.Thread(target=start_health_server, daemon=True)
    health_thread.start()

    scheduler = BackgroundScheduler(timezone=timezone.utc)
    scheduler.add_job(run_once, "interval", minutes=CHECK_INTERVAL_MINUTES, max_instances=1)

    logger.info("Bot started. Interval: %s minutes", CHECK_INTERVAL_MINUTES)
    logger.info(
        "Filters: MIN_RULE_SCORE=%s | MIN_AI_IMPORTANCE=%s | MAX_POSTS_PER_RUN=%s",
        MIN_RULE_SCORE,
        MIN_AI_IMPORTANCE,
        MAX_POSTS_PER_RUN,
    )

    run_once()
    scheduler.start()

    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
