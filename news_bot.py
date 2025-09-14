#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, time, json, math, html, logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple, Any, Set

import requests
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
from dotenv import load_dotenv

load_dotenv()

# --- ENV ---
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
CP_TOKEN = os.getenv("CRYPTOPANIC_TOKEN", "").strip()
CP_LANG = os.getenv("CRYPTOPANIC_LANGUAGE", "en").strip()

CHECK_INTERVAL_MIN = int(os.getenv("CHECK_INTERVAL_MIN", "30"))
LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "6"))
COINS_LIMIT = int(os.getenv("COINS_LIMIT", "100"))
CP_BATCH_SIZE = int(os.getenv("CP_BATCH_SIZE", "15"))
POS_THRESHOLD = float(os.getenv("POS_THRESHOLD", "0.30"))
NEG_THRESHOLD = float(os.getenv("NEG_THRESHOLD", "-0.30"))
HEADLINES_PER_COIN = int(os.getenv("HEADLINES_PER_COIN", "2"))

SEEN_PATH = os.getenv("SEEN_PATH", "seen_ids.json")

# --- LOGGING ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

analyzer = SentimentIntensityAnalyzer()

TELEGRAM_API = f"https://api.telegram.org/bot{TG_TOKEN}"
COINGECKO_MARKETS = "https://api.coingecko.com/api/v3/coins/markets"  # публичная, без ключа
CRYPTOPANIC_POSTS = "https://cryptopanic.com/api/v1/posts/"           # нужен токен (желательно)

# --- helpers ---
def load_seen() -> Set[str]:
    if not os.path.exists(SEEN_PATH):
        return set()
    try:
        with open(SEEN_PATH, "r", encoding="utf-8") as f:
            return set(json.load(f))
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
    # CryptoPanic отдаёт ISO8601 с Z или с оффсетом
    try:
        # Python 3.11+: fromisoformat с 'Z' не дружит, нормализуем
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
    # CryptoPanic обычно отдаёт 'url'; иногда можно взять url из 'source'
    url = item.get("url")
    if url:
        return url
    src = item.get("source") or {}
    return src.get("url", "")

def html_link(text: str, url: str) -> str:
    t = html.escape(text)
    if url:
        return f'<a href="{html.escape(url)}">{t}</a>'
    return t

def telegram_send(text: str) -> None:
    if not TG_TOKEN or not TG_CHAT_ID:
        logging.error("Не задан TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID")
        return
    # Telegram лимит 4096 символов — порежем
    MAX = 4096
    parts = []
    while len(text) > MAX:
        cut = text.rfind("\n", 0, MAX)
        if cut == -1:
            cut = MAX
        parts.append(text[:cut])
        text = text[cut:]
    parts.append(text)

    for i, part in enumerate(parts, 1):
        resp = requests.post(
            f"{TELEGRAM_API}/sendMessage",
            data={
                "chat_id": TG_CHAT_ID,
                "text": part,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            },
            timeout=30
        )
        if resp.status_code != 200:
            logging.warning(f"Telegram error {resp.status_code}: {resp.text}")
        time.sleep(0.5)

# --- core ---
def get_top_symbols(limit=100) -> List[Dict[str, str]]:
    """Вернёт список словарей {symbol, id, name} верхушки market cap."""
    params = {
        "vs_currency": "usd",
        "order": "market_cap_desc",
        "per_page": limit,
        "page": 1,
        "price_change_percentage": "24h"
    }
    for attempt in range(5):
        r = requests.get(COINGECKO_MARKETS, params=params, timeout=30)
        if r.status_code == 200:
            data = r.json()
            result = []
            for c in data:
                # symbol у CG в lower, CryptoPanic ожидает upper (BTC, ETH, ...)
                result.append({
                    "symbol": str(c.get("symbol", "")).upper(),
                    "id": c.get("id", ""),
                    "name": c.get("name", "")
                })
            return result
        elif r.status_code == 429:
            wait = 2 ** attempt
            logging.info(f"CoinGecko rate limit, спим {wait}s...")
            time.sleep(wait)
        else:
            logging.warning(f"CoinGecko error {r.status_code}: {r.text}")
            time.sleep(1.0)
    return []

def fetch_posts_for_symbols(symbols: List[str]) -> List[Dict[str, Any]]:
    """Запросы к CryptoPanic пачками по symbols."""
    all_posts: List[Dict[str, Any]] = []
    if CP_TOKEN == "":
        logging.info("CRYPTOPANIC_TOKEN пуст — будем работать в публичном режиме (может меньше данных).")
    batches = chunks(symbols, CP_BATCH_SIZE)
    for idx, batch in enumerate(batches, 1):
        params = {
            "auth_token": CP_TOKEN,
            "currencies": ",".join(batch),
            "kind": "news",               # только новости (без твитов/медиа)
            "regions": CP_LANG,           # новости на указанном языке
            "public": "true"              # публичные
        }
        # 'filter' можно выставлять: rising / hot / bullish / bearish / important / saved ...
        # Мы берём "всё недавнее" по умолчанию (без фильтра), чтобы не терять сигналы.
        try:
            r = requests.get(CRYPTOPANIC_POSTS, params=params, timeout=30)
            if r.status_code == 200:
                payload = r.json()
                posts = payload.get("results", []) or payload.get("data", []) or []
                all_posts.extend(posts)
            elif r.status_code == 429:
                logging.info("CryptoPanic rate limit — пауза 2с")
                time.sleep(2)
                continue
            else:
                logging.warning(f"CryptoPanic error {r.status_code}: {r.text[:200]}")
        except Exception as e:
            logging.warning(f"CryptoPanic exception: {e}")
        time.sleep(0.6)  # щадим API
    return all_posts

def filter_and_score_posts(posts: List[Dict[str, Any]]) -> Dict[str, Dict[str, List[Tuple[float, Dict[str, Any]]]]]:
    """
    Группирует по тикеру: { 'BTC': { 'POS': [(score, post), ...], 'NEG': [...]} }
    Нейтральные отбрасываем.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
    by_coin: Dict[str, Dict[str, List[Tuple[float, Dict[str, Any]]]]] = {}
    for p in posts:
        title = p.get("title") or p.get("domain") or ""
        published = ts_iso_to_dt(p.get("published_at", datetime.now(timezone.utc).isoformat()))
        if published < cutoff:
            continue
        url = safe_post_url(p)
        label, score = sentiment_label(title)

        # Если у CryptoPanic есть пользовательские голоса, можно слегка сдвинуть скор:
        votes = p.get("votes") or {}
        pos_votes = votes.get("positive", 0) or votes.get("liked", 0) or 0
        neg_votes = votes.get("negative", 0) or votes.get("disliked", 0) or 0
        score += 0.02 * (pos_votes - neg_votes)  # маленький байас

        if label == "NEU":
            continue

        # Пробуем привязать к монетам из 'currencies'
        currs = [c.get("code") for c in (p.get("currencies") or []) if c.get("code")]
        if not currs:
            # fallback: иногда упоминают тикер прямо в заголовке
            currs = []

        for code in currs:
            code = str(code).upper()
            by_coin.setdefault(code, {"POS": [], "NEG": []})
            by_coin[code][label].append((score, p))
    # Обрежем листы по HEADLINES_PER_COIN и отсортируем по убыванию |score|
    for code, classes in by_coin.items():
        for cl in ("POS", "NEG"):
            classes[cl].sort(key=lambda x: abs(x[0]), reverse=True)
            classes[cl] = classes[cl][:HEADLINES_PER_COIN]
    return by_coin

def format_digest(by_coin: Dict[str, Dict[str, List[Tuple[float, Dict[str, Any]]]]]) -> List[str]:
    """Собирает один или несколько Telegram-сообщений (каждое <=4096)."""
    if not by_coin:
        return [("Нет новых позитивных/негативных заголовков за последние "
                 f"{LOOKBACK_HOURS}ч. Я не унываю, просто рынок молчит. 🫡")]

    header = f"<b>📰 CryptoPanic Sentiment Digest</b>\n" \
             f"Окно: <b>{LOOKBACK_HOURS}ч</b> | Монет: {len(by_coin)}\n" \
             f"Пороги: POS≥{POS_THRESHOLD:.2f} / NEG≤{NEG_THRESHOLD:.2f}\n\n"
    lines: List[str] = [header]

    # Отсортируем монеты по сумме сигналов (сначала более насыщенные)
    ranking = sorted(
        by_coin.items(),
        key=lambda kv: (len(kv[1]['POS']) + len(kv[1]['NEG'])),
        reverse=True
    )

    for coin, classes in ranking:
        pos = classes.get("POS", [])
        neg = classes.get("NEG", [])
        if not pos and not neg:
            continue
        lines.append(f"<b>{coin}</b> — POS:{len(pos)} | NEG:{len(neg)}")
        if pos:
            for sc, p in pos:
                lines.append(f"  ✅ {html_link(p.get('title',''), safe_post_url(p))} "
                             f"(score {sc:+.2f})")
        if neg:
            for sc, p in neg:
                lines.append(f"  ❌ {html_link(p.get('title',''), safe_post_url(p))} "
                             f"(score {sc:+.2f})")
        lines.append("")  # пустая строка-разделитель

    text = "\n".join(lines).strip()

    # Вернём как список (можно было бы резать тут, но send уже режет)
    return [text]

def run_once() -> bool:
    """Делает один цикл: топ-100 -> новости -> сентимент -> телега. Возвращает True если что-то отправил."""
    # 1) топ-монеты
    coins = get_top_symbols(limit=COINS_LIMIT)
    symbols = sorted({c["symbol"] for c in coins if c.get("symbol")})
    if not symbols:
        logging.error("Не удалось получить список топ-монет с CoinGecko.")
        return False
    logging.info(f"Топ монет: {len(symbols)} (пример: {', '.join(symbols[:10])}...)")

    # 2) новости
    posts = fetch_posts_for_symbols(symbols)
    if not posts:
        logging.info("CryptoPanic вернул пусто (или всё уже видели).")
        return False

    # 3) фильтрация по времени + сентимент
    by_coin = filter_and_score_posts(posts)

    # 4) дедупликация отправки по ID
    seen = load_seen()
    # пройдёмся и выкинем уже отправленные посты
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

    # добавим в seen всё, что отправляем
    to_add: Set[str] = set()
    for cls in ("POS", "NEG"):
        for code, classes in by_coin.items():
            for sc, p in classes[cls]:
                pid = str(p.get("id") or p.get("_id") or safe_post_url(p))
                to_add.add(pid)
    seen |= to_add
    save_seen(seen)

    # 5) отправка
    messages = format_digest(by_coin)
    for m in messages:
        telegram_send(m)
    return True

def main_loop():
    logging.info("Бот запущен. Проверяю новости периодически. Ctrl+C для выхода.")
    while True:
        try:
            sent = run_once()
            if sent:
                logging.info("Дайджест отправлен ✅")
            else:
                logging.info("Нечего отправлять сейчас 💤")
        except Exception as e:
            logging.exception(f"Cycle error: {e}")
        time.sleep(CHECK_INTERVAL_MIN * 60)

if __name__ == "__main__":
    if not TG_TOKEN or not TG_CHAT_ID:
        logging.error("Заполните TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env")
        raise SystemExit(1)
    main_loop()
