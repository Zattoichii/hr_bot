import json
import os
from dotenv import load_dotenv
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Set, Tuple, Dict
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeoutError

load_dotenv()

# ======================
# CONFIG
# ======================
BASE = "https://yandex.ru"
INTERN_URL = f"{BASE}/jobs/vacancies?pro_levels=intern"

BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', "").strip()
if not BOT_TOKEN:
    raise RuntimeError("Set TELEGRAM_BOT_TOKEN environment variable")

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

DEFAULT_KEYWORDS = [
    "маркетолог",
    "менеджер продукта",
    "product manager",
    "product owner",
    "менеджер проектов",
    "project manager",
    "стажер",
    "младший",
    "intern",
    "junior",
]

# Как часто обновлять кэш списка вакансий
CACHE_TTL_SECONDS = 30 * 60  # 30 минут

# Файлы состояния
SEEN_BY_USER_FILE = Path("seen_by_user.json")           # per chat_id
KEYWORDS_BY_USER_FILE = Path("keywords_by_user.json")   # per chat_id
USER_STATE_FILE = Path("user_state.json")               # per chat_id (waiting input)
CACHE_FILE = Path("vacancy_cache.json")                 # общий кэш урлов

# ======================
# NORMALIZATION
# ======================
def norm(s: str) -> str:
    s = s.strip().lower()
    s = s.replace("ё", "е")
    s = re.sub(r"[()]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s

def normalize_keywords(words: List[str]) -> List[str]:
    out = []
    seen = set()
    for w in words:
        nw = norm(w)
        if not nw:
            continue
        if nw in seen:
            continue
        seen.add(nw)
        out.append(nw)
    return out

DEFAULT_KEYWORDS_N = normalize_keywords(DEFAULT_KEYWORDS)

# ======================
# JSON helpers
# ======================
def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return default

def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")

# ======================
# per-user seen
# ======================
def load_seen_for_user(chat_id: int) -> Set[str]:
    data = load_json(SEEN_BY_USER_FILE, default={})
    seen_list = data.get(str(chat_id), [])
    if not isinstance(seen_list, list):
        return set()
    return set(seen_list)

def save_seen_for_user(chat_id: int, seen: Set[str]) -> None:
    data = load_json(SEEN_BY_USER_FILE, default={})
    data[str(chat_id)] = sorted(seen)
    save_json(SEEN_BY_USER_FILE, data)

# ======================
# per-user keywords
# ======================
def load_keywords_for_user(chat_id: int) -> List[str]:
    data = load_json(KEYWORDS_BY_USER_FILE, default={})
    kw = data.get(str(chat_id))
    if not isinstance(kw, list) or not kw:
        return DEFAULT_KEYWORDS_N
    kw_n = normalize_keywords([str(x) for x in kw])
    if kw_n != kw:
        data[str(chat_id)] = kw_n
        save_json(KEYWORDS_BY_USER_FILE, data)
    return kw_n

def set_keywords_for_user(chat_id: int, keywords_raw: List[str]) -> List[str]:
    kw_n = normalize_keywords(keywords_raw)
    data = load_json(KEYWORDS_BY_USER_FILE, default={})
    data[str(chat_id)] = kw_n
    save_json(KEYWORDS_BY_USER_FILE, data)
    return kw_n

def clear_keywords_for_user(chat_id: int) -> List[str]:
    data = load_json(KEYWORDS_BY_USER_FILE, default={})
    if str(chat_id) in data:
        del data[str(chat_id)]
        save_json(KEYWORDS_BY_USER_FILE, data)
    return DEFAULT_KEYWORDS_N

# ======================
# user state (waiting keywords input)
# ======================
def set_waiting_keywords(chat_id: int, waiting: bool) -> None:
    data = load_json(USER_STATE_FILE, default={})
    state = data.get(str(chat_id), {})
    if not isinstance(state, dict):
        state = {}
    state["waiting_keywords"] = bool(waiting)
    data[str(chat_id)] = state
    save_json(USER_STATE_FILE, data)

def is_waiting_keywords(chat_id: int) -> bool:
    data = load_json(USER_STATE_FILE, default={})
    state = data.get(str(chat_id), {})
    return bool(isinstance(state, dict) and state.get("waiting_keywords"))

# ======================
# Parse keywords from free text
# ======================
def parse_keywords_free_text(text: str) -> List[str]:
    """
    Пользователь вводит текст без команд.
    Поддержка разделителей: запятая, точка с запятой, перенос строки.
    """
    raw = text.strip()
    if not raw:
        return []
    parts = re.split(r"[,;\n]+", raw)
    return [p.strip() for p in parts if p.strip()]

# ======================
# HTTP (title parsing)
# ======================
def fetch(url: str) -> str:
    r = requests.get(
        url,
        headers={"User-Agent": UA, "Accept-Language": "ru,en;q=0.9"},
        timeout=25,
    )
    r.raise_for_status()
    return r.text

def extract_title(vacancy_html: str) -> str:
    soup = BeautifulSoup(vacancy_html, "html.parser")
    h1 = soup.find("h1")
    if h1 and h1.get_text(strip=True):
        return h1.get_text(strip=True)
    title = soup.title.get_text(strip=True) if soup.title else ""
    return title or "Без названия"

# ======================
# PLAYWRIGHT: scroll + collect all vacancy links
# ======================
VACANCY_LINK_PREFIX = "/jobs/vacancies/"

def collect_all_vacancy_urls_via_playwright() -> List[str]:
    urls: Set[str] = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=UA, locale="ru-RU")
        page = context.new_page()

        page.goto(INTERN_URL, timeout=60_000, wait_until="domcontentloaded")

        prev_height = 0
        stable_rounds = 0

        while True:
            anchors = page.query_selector_all(f'a[href^="{VACANCY_LINK_PREFIX}"]')
            for a in anchors:
                href = a.get_attribute("href")
                if href and href.startswith(VACANCY_LINK_PREFIX):
                    urls.add(urljoin(BASE, href))

            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1.2)

            try:
                height = page.evaluate("document.body.scrollHeight")
            except Exception:
                height = prev_height

            if height == prev_height:
                stable_rounds += 1
            else:
                stable_rounds = 0
                prev_height = height

            if stable_rounds >= 2:
                break

        anchors = page.query_selector_all(f'a[href^="{VACANCY_LINK_PREFIX}"]')
        for a in anchors:
            href = a.get_attribute("href")
            if href and href.startswith(VACANCY_LINK_PREFIX):
                urls.add(urljoin(BASE, href))

        context.close()
        browser.close()

    return sorted(urls)

# ======================
# CACHE for vacancy URLs
# ======================
@dataclass
class VacancyCache:
    urls: List[str]
    updated_at: float

def load_cache() -> VacancyCache:
    data = load_json(CACHE_FILE, default={"urls": [], "updated_at": 0})
    urls = data.get("urls", [])
    updated_at = float(data.get("updated_at", 0) or 0)
    if not isinstance(urls, list):
        urls = []
    return VacancyCache(urls=urls, updated_at=updated_at)

def save_cache(cache: VacancyCache) -> None:
    save_json(CACHE_FILE, {"urls": cache.urls, "updated_at": cache.updated_at})

def get_cached_or_refresh_urls() -> List[str]:
    cache = load_cache()
    now = time.time()
    if cache.urls and (now - cache.updated_at) < CACHE_TTL_SECONDS:
        return cache.urls

    urls = collect_all_vacancy_urls_via_playwright()
    cache = VacancyCache(urls=urls, updated_at=now)
    save_cache(cache)
    return urls

# ======================
# CORE: get N jobs for a user
# ======================
def matches_keywords_for_user(title: str, keywords_n: List[str]) -> bool:
    t = norm(title)
    return any(k in t for k in keywords_n)

def find_jobs_for_user(chat_id: int, limit: int) -> List[Tuple[str, str]]:
    seen = load_seen_for_user(chat_id)
    keywords_n = load_keywords_for_user(chat_id)
    urls = get_cached_or_refresh_urls()

    found: List[Tuple[str, str]] = []
    checked = 0

    for url in urls:
        if url in seen:
            continue

        checked += 1
        if checked > 400:
            break

        try:
            html = fetch(url)
            title = extract_title(html)
        except Exception:
            seen.add(url)
            continue

        seen.add(url)

        if matches_keywords_for_user(title, keywords_n):
            found.append((title, url))
            if len(found) >= limit:
                break

    save_seen_for_user(chat_id, seen)
    return found

def format_jobs(jobs: List[Tuple[str, str]]) -> List[str]:
    header = "Подходящие вакансии:"
    msgs: List[str] = []
    chunk = header

    for title, url in jobs:
        part = f"\n\n• {title}\n{url}"
        if len(chunk) + len(part) > 3800:
            msgs.append(chunk)
            chunk = header + part
        else:
            chunk += part

    msgs.append(chunk)
    return msgs

# ======================
# TELEGRAM
# ======================
def tg(method: str, payload: dict) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    r = requests.post(url, json=payload, timeout=25)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")
    return data

def send(chat_id: int, text: str, reply_markup: Optional[dict] = None) -> None:
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    tg("sendMessage", payload)

def answer_callback(cb_id: str, text: str = "") -> None:
    payload = {"callback_query_id": cb_id}
    if text:
        payload["text"] = text
        payload["show_alert"] = False
    tg("answerCallbackQuery", payload)

def keyboard() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "🔎 1", "callback_data": "get:1"}],
            [
                {"text": "🔎 5", "callback_data": "get:5"},
                {"text": "🔎 10", "callback_data": "get:10"},
            ],
            [{"text": "✍️ Изменить ключевые слова", "callback_data": "edit_keywords"}],
            [{"text": "🗝 Показать мои ключевые слова", "callback_data": "show_keywords"}],
        ]
    }

def get_updates(offset: Optional[int]) -> Tuple[List[dict], Optional[int]]:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates"
    params = {"timeout": 30}
    if offset is not None:
        params["offset"] = offset
    r = requests.get(url, params=params, timeout=40)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")
    updates = data.get("result", [])
    new_offset = offset
    if updates:
        new_offset = updates[-1]["update_id"] + 1
    return updates, new_offset

# ======================
# BOT LOOP
# ======================
def run_bot() -> None:
    print("[INFO] Bot started (public, Playwright scroll, intern page).")
    offset = None

    prompt_text = (
        "✍️ Отправь мне ключевые слова одним сообщением.\n\n"
        "Разделяй запятыми (или с новой строки). Примеры:\n"
        "• продуктовый дизайнер, стажер\n"
        "• аналитик, intern, junior\n\n"
        "Чтобы отменить — отправь слово: отмена"
    )

    while True:
        try:
            updates, offset = get_updates(offset)

            for u in updates:
                # =====================
                # MESSAGES
                # =====================
                if msg := u.get("message"):
                    chat_id = msg["chat"]["id"]
                    text = (msg.get("text") or "").strip()

                    # если пользователь в режиме ввода ключевых слов
                    if is_waiting_keywords(chat_id):
                        # allow cancel
                        if norm(text) in {"отмена", "cancel"}:
                            set_waiting_keywords(chat_id, False)
                            send(chat_id, "Ок, отменил изменение ключевых слов.", keyboard())
                            continue

                        words = parse_keywords_free_text(text)
                        if not words:
                            send(chat_id, "Не вижу ключевых слов. Попробуй ещё раз или напиши: отмена")
                            continue

                        kw_n = set_keywords_for_user(chat_id, words)
                        # чтобы новый набор ключей начал работать сразу
                        save_seen_for_user(chat_id, set())
                        set_waiting_keywords(chat_id, False)

                        send(chat_id, "✅ Сохранил ключевые слова:\n- " + "\n- ".join(kw_n))
                        send(chat_id, "🧹 Я сбросил твою историю показанных вакансий, чтобы поиск был честным.")
                        send(chat_id, "Готово. Жми кнопки поиска:", keyboard())
                        continue

                    # обычное поведение
                    if text == "/start":
                        send(
                            chat_id,
                            "Привет! Я ищу стажёрские вакансии на Yandex Jobs и фильтрую по твоим ключевым словам.\n\n"
                            "Нажми кнопки ниже или измени ключевые слова по кнопке ✍️.",
                            keyboard(),
                        )
                    elif text == "/help":
                        send(chat_id, "Нажми кнопку ✍️, чтобы изменить ключевые слова.", keyboard())
                    else:
                        send(chat_id, "Выбери действие:", keyboard())

                # =====================
                # CALLBACKS (buttons)
                # =====================
                if cb := u.get("callback_query"):
                    cb_id = cb["id"]
                    chat_id = cb["message"]["chat"]["id"]
                    data = cb.get("data", "")

                    if data == "edit_keywords":
                        answer_callback(cb_id)
                        set_waiting_keywords(chat_id, True)
                        send(chat_id, prompt_text)
                        continue

                    if data == "show_keywords":
                        answer_callback(cb_id)
                        kw_n = load_keywords_for_user(chat_id)
                        send(chat_id, "Твои ключевые слова:\n- " + "\n- ".join(kw_n), keyboard())
                        continue

                    if data.startswith("get:"):
                        try:
                            limit = int(data.split(":")[1])
                        except Exception:
                            limit = 5

                        answer_callback(cb_id, "Ищу…")
                        send(chat_id, "⏳ Пролистываю страницу и ищу вакансии… (может занять 5–20 сек)")

                        try:
                            jobs = find_jobs_for_user(chat_id, limit)
                        except PWTimeoutError:
                            send(chat_id, "⚠️ Не удалось загрузить страницу (timeout). Попробуй ещё раз.", keyboard())
                            continue
                        except Exception as e:
                            send(chat_id, f"⚠️ Ошибка при поиске: {e}", keyboard())
                            continue

                        if not jobs:
                            send(chat_id, "Новых подходящих вакансий не нашёл 😔", keyboard())
                        else:
                            for m in format_jobs(jobs):
                                send(chat_id, m)
                            send(chat_id, "Готово. Ищем ещё?", keyboard())

            time.sleep(0.4)

        except Exception as e:
            print(f"[ERROR] {e}")
            time.sleep(2)

if __name__ == "__main__":
    run_bot()
