#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, time, json, html, logging, re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple, Any, Set
import requests
import feedparser
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
from dotenv import load_dotenv

load_dotenv()

# === ENV ===
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

CP_TOKEN = os.getenv("CRYPTOPANIC_TOKEN", "").strip()
COINS_LIMIT = int(os.getenv("COINS_LIMIT", "100"))
CHECK_INTERVAL_MIN = int(os.getenv("CHECK_INTERVAL_MIN", "15"))
LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "12"))
CP_BATCH_SIZE = int(os.getenv("CP_BATCH_SIZE", "15"))

POS_THRESHOLD = float(os.getenv("POS_THRESHOLD", "0.20"))
NEG_THRESHOLD = float(os.getenv("NEG_THRESHOLD", "-0.20"))
HEADLINES_PER_COIN = int(os.getenv("HEADLINES_PER_COIN", "3"))

SEEN_PATH = os.getenv("SEEN_PATH", "seen_ids.json")
DISABLE_DEDUP = os.getenv("DISABLE_DEDUP", "0").strip() in ("1", "true", "True")
RUN_ONCE = os.getenv("RUN_ONCE", "0").strip() in ("1", "true", "True")

COINGECKO_API_KEY = os.getenv("COINGECKO_API_KEY", "").strip()

# Внешние RSS (через запятую в .env можно переопределить)
DEFAULT_RSS = [
    "https://cryptopanic.com/rss/?kind=news",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://www.theblock.co/rss",
    "https://bitcoinmagazine.com/.rss",
]
RSS_SOURCES = [u.strip() for u in os.getenv("RSS_SOURCES", ",".join(DEFAULT_RSS)).split(",") if u.strip()]

# === LOGGING ===
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

analyzer = SentimentIntensityAnalyzer()

TELEGRAM_API = f"https://api.telegram.org/bot{TG_TOKEN}"
COINGECKO_MARKETS = "https://api.coingecko.com/api/v3/coins/markets"
CRYPTOPANIC_POSTS = "https://cryptopanic.com/api/v1/posts/"

UA = {"User-Agent": "news-bot/1.0 (+https://example.com)"}

# === helpers ===
def load_seen() -> Set[str]:
    if not os.path.exists(SEEN_PATH):
        return set()
    try:
        with open(SEEN_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return set(data if isinstance(data, list) else [])
    except Exception:
        return set()

def save_seen(seen: Set[str]) -> None:
    try:
        with open(SEEN_PATH, "w", encoding="utf-8") as f:
            json.dump(sorted(list(seen)), f)
    except Exception as e:
        logging.warning(f"Не смог сохранить seen_ids: {e}")

def chunks(lst: List[str], n: int) -> List[List[str]]:
    return [lst[i:i+n] for i in range(0, len(lst), n)]

def ts_iso_to_dt(s: str) -> datetime:
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except Exception:
        return datetime.now(timezone.utc)

def sentiment_label(title: str) -> Tuple[str, float]:
    scores = analyzer.polarity_scores(title or "")
    comp = scores.get("compound", 0.0)
    if comp >= POS_THRESHOLD:
        return ("POS", comp)
    elif comp <= NEG_THRESHOLD:
        return ("NEG", comp)
    else:
        return ("NEU", comp)

def safe_post_url(item: Dict[str, Any]) -> str:
    url = item.get("url")
    if url:
        return url
    src = item.get("source") or {}
    return src.get("url", "")

def html_link(text: str, url: str) -> str:
    t = html.escape(text or "")
    if url:
        return f'<a href="{html.escape(url)}">{t}</a>'
    return t

def telegram_send(text: str) -> None:
    if not TG_TOKEN or not TG_CHAT_ID:
        logging.error("Не задан TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID")
        return
    MAX = 4096
    parts = []
    while len(text) > MAX:
        cut = text.rfind("\n", 0, MAX)
        if cut == -1:
            cut = MAX
        parts.append(text[:cut]); text = text[cut:]
    parts.append(text)
    for part in parts:
        try:
            resp = requests.post(
                f"{TELEGRAM_API}/sendMessage",
                data={"chat_id": TG_CHAT_ID, "text": part, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=30,
            )
            if resp.status_code != 200:
                logging.warning(f"Telegram error {resp.status_code}: {resp.text[:200]}")
        except Exception as e:
            logging.warning(f"Telegram exception: {e}")
        time.sleep(0.4)

def telegram_selftest():
    try:
        resp = requests.post(
            f"{TELEGRAM_API}/sendMessage",
            data={"chat_id": TG_CHAT_ID, "text": "✅ news_bot запущен и жив", "disable_web_page_preview": True},
            timeout=15,
        )
        logging.info(f"Telegram selftest: {resp.status_code} {resp.text[:120]}")
    except Exception as e:
        logging.error(f"Telegram selftest failed: {e}")

# === data sources ===
def get_top_symbols(limit=100) -> List[Dict[str, str]]:
    params = {"vs_currency": "usd", "order": "market_cap_desc", "per_page": limit, "page": 1, "price_change_percentage": "24h"}
    headers = {}
    if COINGECKO_API_KEY:
        headers["x-cg-pro-api-key"] = COINGECKO_API_KEY
    backoff = 1
    for _ in range(7):
        try:
            r = requests.get(COINGECKO_MARKETS, params=params, headers=headers, timeout=30)
            if r.status_code == 200:
                data = r.json()
                out = [{"symbol": str(c.get("symbol", "")).upper(), "id": c.get("id", ""), "name": c.get("name", "")} for c in data]
                logging.info(f"Получили топ-монеты: {len(out)} (пример: {', '.join([x['symbol'] for x in out[:10]])})")
                return out
            elif r.status_code in (429, 403, 401, 503):
                logging.info(f"CoinGecko {r.status_code} — спим {backoff}s..."); time.sleep(backoff); backoff = min(backoff*2, 30)
            else:
                logging.warning(f"CoinGecko error {r.status_code}: {r.text[:180]}"); time.sleep(1)
        except Exception as e:
            logging.warning(f"CoinGecko exception: {e}"); time.sleep(backoff); backoff = min(backoff*2, 30)
    return []

def fetch_posts_api(symbols: List[str], use_token: bool) -> Tuple[List[Dict[str, Any]], bool]:
    """Возвращает (posts, quota_exceeded)."""
    all_posts: List[Dict[str, Any]] = []
    quota_exceeded = False
    batches = chunks(symbols, CP_BATCH_SIZE)
    for idx, batch in enumerate(batches, 1):
        params = {"currencies": ",".join(batch), "kind": "news", "public": "true"}
        if use_token and CP_TOKEN:
            params["auth_token"] = CP_TOKEN
        try:
            r = requests.get(CRYPTOPANIC_POSTS, params=params, headers=UA, timeout=30)
            if r.status_code == 200:
                payload = r.json() if r.content else {}
                posts = payload.get("results") or payload.get("data") or []
                logging.info(f"CP batch {idx}/{len(batches)} [{'token' if use_token else 'public'}]: {len(posts)}")
                all_posts.extend(posts)
            elif r.status_code == 429:
                msg = ""
                try: msg = r.json().get("info", "")
                except Exception: msg = r.text
                if "quota exceeded" in (msg or "").lower():
                    logging.warning("CryptoPanic: monthly quota exceeded — переключаемся на публичный/ RSS.")
                    quota_exceeded = True; break
                else:
                    logging.info("CryptoPanic rate limit — пауза 2с и повтор"); time.sleep(2)
                    r2 = requests.get(CRYPTOPANIC_POSTS, params=params, headers=UA, timeout=30)
                    if r2.status_code == 200:
                        payload = r2.json() if r2.content else {}
                        posts = payload.get("results") or payload.get("data") or []
                        logging.info(f"CP batch {idx} (retry) [{'token' if use_token else 'public'}]: {len(posts)}")
                        all_posts.extend(posts)
                    else:
                        logging.warning(f"CP retry {r2.status_code}: {r2.text[:180]}")
            else:
                logging.warning(f"CryptoPanic {r.status_code}: {r.text[:180]}")
        except Exception as e:
            logging.warning(f"CryptoPanic exception: {e}")
        time.sleep(0.6)
    return all_posts, quota_exceeded

def parse_rss_url(url: str, max_items: int = 150) -> List[Dict[str, Any]]:
    """Парсит один RSS с нормальным User-Agent. Возвращает список в API-подобном формате."""
    try:
        # руками получаем контент, чтобы гарантировать headers и SSL
        resp = requests.get(url, headers=UA, timeout=30)
        if resp.status_code != 200 or not resp.content:
            logging.warning(f"RSS {url}: HTTP {resp.status_code}")
            return []
        feed = feedparser.parse(resp.content)
        out = []
        for e in feed.entries[:max_items]:
            # универсальные поля
            link = getattr(e, "link", "") or getattr(e, "id", "")
            title = getattr(e, "title", "")
            published = getattr(e, "published", "") or getattr(e, "updated", "") or ""
            out.append({
                "id": getattr(e, "id", link),
                "title": title,
                "url": link,
                "published_at": published,
                "currencies": [],  # определим по заголовку
                "votes": {},
                "source": {"url": link},
            })
        logging.info(f"RSS ок: {url} → {len(out)}")
        return out
    except Exception as e:
        logging.warning(f"RSS error {url}: {e}")
        return []

def fetch_posts_multi_rss() -> List[Dict[str, Any]]:
    """Собираем новости со всех RSS_SOURCES, объединяем и дедупим по ссылке."""
    all_items: List[Dict[str, Any]] = []
    seen_links: Set[str] = set()
    for url in RSS_SOURCES:
        items = parse_rss_url(url)
        for it in items:
            link = it.get("url", "")
            if not link or link in seen_links:
                continue
            seen_links.add(link)
            all_items.append(it)
        # небольшая пауза между источниками
        time.sleep(0.2)
    logging.info(f"RSS суммарно: {len(all_items)} элементов из {len(RSS_SOURCES)} источников")
    return all_items

def fetch_posts_for_symbols(symbols: List[str]) -> List[Dict[str, Any]]:
    """Мастер: API с токеном → публичный API → мульти-RSS."""
    if CP_TOKEN:
        posts, quota = fetch_posts_api(symbols, use_token=True)
        if quota:
            posts_pub, _ = fetch_posts_api(symbols, use_token=False)
            if posts_pub:
                return posts_pub
            return fetch_posts_multi_rss()
        if posts:
            return posts
        posts_pub, _ = fetch_posts_api(symbols, use_token=False)
        if posts_pub:
            return posts_pub
        return fetch_posts_multi_rss()
    else:
        posts_pub, _ = fetch_posts_api(symbols, use_token=False)
        if posts_pub:
            return posts_pub
        return fetch_posts_multi_rss()

# === processing ===
SYM_RE = re.compile(r"\b([A-Z]{2,10})\b")

def filter_and_score_posts(posts: List[Dict[str, Any]]) -> Dict[str, Dict[str, List[Tuple[float, Dict[str, Any]]]]]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
    by_coin: Dict[str, Dict[str, List[Tuple[float, Dict[str, Any]]]]] = {}

    coins = get_top_symbols(limit=COINS_LIMIT)
    top_symbols = {c["symbol"].upper() for c in coins if c.get("symbol")}

    kept = 0
    for p in posts:
        title = p.get("title") or ""
        ts = p.get("published_at") or p.get("created_at") or ""
        published = ts_iso_to_dt(ts) if ts else datetime.now(timezone.utc)
        if published < cutoff:
            continue

        label, score = sentiment_label(title)
        if label == "NEU":
            continue

        votes = (p.get("votes") or {})
        score += 0.02 * ((votes.get("positive") or votes.get("liked") or 0) - (votes.get("negative") or votes.get("disliked") or 0))

        currs = [c.get("code") for c in (p.get("currencies") or []) if c.get("code")]
        if not currs:
            found = {m.group(1) for m in SYM_RE.finditer(title.upper())}
            currs = list(found & top_symbols)
        if not currs:
            continue

        for code in currs:
            code = code.upper()
            by_coin.setdefault(code, {"POS": [], "NEG": []})
            by_coin[code][label].append((score, p))
            kept += 1

    for code, classes in by_coin.items():
        for cl in ("POS", "NEG"):
            classes[cl].sort(key=lambda x: abs(x[0]), reverse=True)
            classes[cl] = classes[cl][:HEADLINES_PER_COIN]

    logging.info(f"После фильтра/сентимента осталось связок: {kept}, монет: {len(by_coin)}")
    return by_coin

def format_digest(by_coin: Dict[str, Dict[str, List[Tuple[float, Dict[str, Any]]]]]) -> List[str]:
    if not by_coin:
        return [f"Нет новых позитивных/негативных заголовков за последние {LOOKBACK_HOURS}ч. 🫡"]

    header = (
        f"<b>📰 CryptoPanic Sentiment Digest</b>\n"
        f"Окно: <b>{LOOKBACK_HOURS}ч</b> | Монет: {len(by_coin)}\n"
        f"Пороги: POS≥{POS_THRESHOLD:.2f} / NEG≤{NEG_THRESHOLD:.2f}\n\n"
    )
    lines: List[str] = [header]

    ranking = sorted(by_coin.items(), key=lambda kv: (len(kv[1]['POS']) + len(kv[1]['NEG'])), reverse=True)
    for coin, classes in ranking:
        pos = classes.get("POS", [])
        neg = classes.get("NEG", [])
        if not pos and not neg:
            continue
        lines.append(f"<b>{coin}</b> — POS:{len(pos)} | NEG:{len(neg)}")
        if pos:
            for sc, p in pos:
                lines.append(f"  ✅ {html_link(p.get('title',''), safe_post_url(p))} (score {sc:+.2f})")
        if neg:
            for sc, p in neg:
                lines.append(f"  ❌ {html_link(p.get('title',''), safe_post_url(p))} (score {sc:+.2f})")
        lines.append("")
    return ["\n".join(lines).strip()]

def run_once() -> bool:
    coins = get_top_symbols(limit=COINS_LIMIT)
    symbols = sorted({c["symbol"] for c in coins if c.get("symbol")})
    if not symbols:
        logging.error("Не удалось получить список топ-монет с CoinGecko.")
        return False

    posts = fetch_posts_for_symbols(symbols)
    if not posts:
        logging.info("Источники новостей вернули пусто.")
        return False

    by_coin = filter_and_score_posts(posts)
    if not by_coin:
        logging.info("Нет монет после фильтрации/сентимента.")
        return False

    seen = load_seen()
    if not DISABLE_DEDUP:
        for code in list(by_coin.keys()):
            filtered = {"POS": [], "NEG": []}
            for cls in ("POS", "NEG"):
                for sc, p in by_coin[code][cls]:
                    pid = str(p.get("id") or p.get("_id") or safe_post_url(p))
                    if pid in seen:
                        continue
                    filtered[cls].append((sc, p))
            if not filtered["POS"] and not filtered["NEG"]:
                by_coin.pop(code, None)
            else:
                by_coin[code] = filtered
        if not by_coin:
            logging.info("Нет новых (неотправленных ранее) заголовков.")
            return False

    to_add: Set[str] = set()
    for cls in ("POS", "NEG"):
        for code, classes in by_coin.items():
            for sc, p in classes[cls]:
                pid = str(p.get("id") or p.get("_id") or safe_post_url(p))
                to_add.add(pid)
    if not DISABLE_DEDUP:
        seen |= to_add; save_seen(seen)

    for m in format_digest(by_coin):
        telegram_send(m)
    return True

def main_loop():
    logging.info("Бот запущен. Проверяю новости периодически. Ctrl+C для выхода.")
    telegram_selftest()
    while True:
        try:
            sent = run_once()
            if sent: logging.info("Дайджест отправлен ✅")
            else:    logging.info("Нечего отправлять сейчас 💤")
        except Exception as e:
            logging.exception(f"Cycle error: {e}")
        if RUN_ONCE: break
        time.sleep(CHECK_INTERVAL_MIN * 60)

if __name__ == "__main__":
    if not TG_TOKEN or not TG_CHAT_ID:
        logging.error("Заполните TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env"); raise SystemExit(1)
    main_loop()
