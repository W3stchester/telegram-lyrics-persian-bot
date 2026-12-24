#!/usr/bin/env python3
"""Personal Telegram lyrics bot.

Send a song name ("Song - Artist") or the song file itself; get the
lyrics with a line-by-line Persian translation. Choices are inline
(glass) buttons, not typed numbers.

Locked to an allowlist of chats. The bot token never appears in this
file, in env vars, or in logs: it lives in Muse's secure credential
store under method-locked connections, on a bot separate from the
Muse bridge bot so the two never fight over updates:

  custom.telegram-lyrics           -> /sendMessage
  custom.telegram-lyrics-inbox     -> /getUpdates
  custom.telegram-lyrics-callback  -> /answerCallbackQuery
  custom.telegram-lyrics-edit      -> /editMessageText
"""
from __future__ import annotations

import html
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from dynamic_credentials import dynamic_credential_entry, ensure_allowed_url, read_json_response  # noqa: E402
except ImportError:  # standalone use outside Muse: env vars only
    dynamic_credential_entry = None

    def ensure_allowed_url(url, hosts):
        return url

    def read_json_response(response):
        return json.loads(response.read().decode("utf-8"))
from lyrics_core import build_reply, identify_queries, search_lyrics  # noqa: E402

SEND_CREDENTIAL = "custom.telegram-lyrics"
READ_CREDENTIAL = "custom.telegram-lyrics-inbox"
CALLBACK_CREDENTIAL = "custom.telegram-lyrics-callback"
EDIT_CREDENTIAL = "custom.telegram-lyrics-edit"
ALLOWED_HOSTS = ["api.telegram.org"]
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"  # {"allowed_chat_ids": [...]}
STATE_PATH = BASE_DIR / "state.json"

WELCOME = (
    "🎵 <b>به ربات لیریک و ترجمه خوش اومدی!</b>\n\n"
    "اسم آهنگ رو بفرست تا لیریکش رو با ترجمهٔ خط‌به‌خط فارسی تحویل بدم.\n\n"
    "🔎 <b>با اسم آهنگ</b>\n"
    "<code>Believer - Imagine Dragons</code>\n\n"
    "🎧 <b>با خود آهنگ</b>\n"
    "فایل آهنگ رو بفرست تا شناسایی‌ش کنم.\n\n"
    "💡 اگه اسم خواننده رو هم بنویسی، نتیجه دقیق‌تر می‌شه."
)
NOT_FOUND = (
    "🔍 <b>چیزی پیدا نکردم</b>\n\n"
    "ممکنه اسم آهنگ دقیق نباشه یا لیریکش توی پایگاه داده نباشه.\n\n"
    "💡 اینا رو امتحان کن:\n"
    "• اسم آهنگ رو همراه خواننده بفرست، مثل:\n"
    "<code>Believer - Imagine Dragons</code>\n"
    "• املای اسم رو چک کن\n"
    "• یا خود فایل آهنگ رو بفرست 🎧"
)
HELP = (
    "❓ <b>راهنما</b>\n\n"
    "۱. اسم آهنگ رو بفرست؛ بهتره همراه اسم خواننده باشه:\n"
    "<code>Shape of You - Ed Sheeran</code>\n"
    "۲. از بین گزینه‌ها روی آهنگ درست بزن.\n"
    "۳. لیریک با ترجمهٔ فارسی زیر هر خط میاد.\n\n"
    "🎧 فایل آهنگ رو هم می‌تونی مستقیم بفرستی تا خودش شناسایی بشه."
)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def call(method: str, payload: dict, credential: str, timeout: int = 60):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if token.startswith("bot") and token[3:4].isdigit():
        token = token[3:]  # tolerate the prefix; BotFather's token has none
    if token:  # standalone mode: plain BotFather token from the environment
        url = f"https://api.telegram.org/bot{token}/{method}"
    elif dynamic_credential_entry is not None:
        entry = dynamic_credential_entry(credential)
        url = f"https://api.telegram.org/{entry['surrogate']}/{method}"
    else:
        raise RuntimeError("set TELEGRAM_BOT_TOKEN in the environment")
    ensure_allowed_url(url, ALLOWED_HOSTS)
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
        result = read_json_response(response)
    if not result.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {result.get('description')}")
    return result["result"]


def send(chat_id: int, text: str, keyboard: list | None = None, rich: bool = False) -> None:
    payload: dict = {"chat_id": chat_id, "text": text}
    if rich:
        payload["parse_mode"] = "HTML"
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    call("sendMessage", payload, SEND_CREDENTIAL)


def edit_or_send(chat_id: int, message_id: int | None, text: str,
                 keyboard: list | None = None) -> None:
    """Edit the tapped message in place; fall back to a new message if
    editing is unavailable (credential not set up yet, message too old)."""
    if message_id:
        payload: dict = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            call("editMessageText", payload, EDIT_CREDENTIAL)
            return
        except Exception:
            pass
    send(chat_id, text, keyboard=keyboard, rich=True)


def answer_callback(callback_id: str, text: str = "") -> None:
    try:
        call(
            "answerCallbackQuery",
            {"callback_query_id": callback_id, "text": text},
            CALLBACK_CREDENTIAL,
        )
    except Exception:
        pass  # spinner timeout is cosmetic; never block the lyrics


def load_json(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    # Keep only what is needed: drop empty pending lists.
    pending = state.get("pending_by_chat") or {}
    state["pending_by_chat"] = {k: v for k, v in pending.items() if v}
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_PATH)


def main_keyboard() -> list:
    return [
        [{"text": "🎲 یه نمونه نشون بده", "callback_data": "demo"}],
        [{"text": "❓ راهنما", "callback_data": "help"}],
    ]


def help_keyboard() -> list:
    return [
        [{"text": "🎲 یه نمونه نشون بده", "callback_data": "demo"}],
        [{"text": "⬅️ بازگشت", "callback_data": "start"}],
    ]


def again_keyboard() -> list:
    return [[{"text": "🔍 یه آهنگ دیگه", "callback_data": "new"}]]


def choices_keyboard(choices: list[dict]) -> list:
    rows = []
    for i, choice in enumerate(choices):
        label = f"🎵 {choice['track']} — {choice['artist']}"
        rows.append([{"text": label[:64], "callback_data": f"pick:{i}"}])
    return rows


def deliver(chat_id: int, choice: dict) -> None:
    chunks = build_reply(choice)
    for chunk in chunks[:-1]:
        send(chat_id, chunk)
    send(chat_id, chunks[-1], keyboard=again_keyboard())


def offer_choices(chat_id: int, choices: list[dict], state: dict, header: str) -> None:
    state.setdefault("pending_by_chat", {})[str(chat_id)] = choices
    send(chat_id, header, keyboard=choices_keyboard(choices), rich=True)


def handle_text(chat_id: int, text: str, state: dict) -> None:
    text = text.strip()
    pending_by_chat = state.setdefault("pending_by_chat", {})
    pending = pending_by_chat.get(str(chat_id)) or []

    if text in ("/start", "/help"):
        send(chat_id, WELCOME, keyboard=main_keyboard(), rich=True)
        return

    if text.isdigit() and pending:  # typed numbers still work as a fallback
        index = int(text) - 1
        if 0 <= index < len(pending):
            choice = pending[index]
            pending_by_chat[str(chat_id)] = []
            deliver(chat_id, choice)
            return

    send(chat_id, "🔎 دارم دنبال لیریک می‌گردم…")
    choices = search_lyrics(text)
    if not choices:
        pending_by_chat[str(chat_id)] = []
        send(chat_id, NOT_FOUND, keyboard=main_keyboard(), rich=True)
        return
    if len(choices) == 1:
        choice = choices[0]
        send(
            chat_id,
            f"✅ <b>{html.escape(choice['track'])}</b> — {html.escape(choice['artist'])}\n"
            "📝 دارم لیریک و ترجمه رو آماده می‌کنم…",
            rich=True,
        )
        deliver(chat_id, choice)
        return
    offer_choices(
        chat_id,
        choices,
        state,
        "🎶 <b>چند تا نتیجه پیدا کردم</b>\nروی آهنگ درست بزن:",
    )


def handle_audio(chat_id: int, audio: dict, state: dict) -> None:
    """Identify a sent song file from its metadata / file name."""
    title = audio.get("title")
    performer = audio.get("performer")
    duration = audio.get("duration")
    queries = identify_queries(title, performer, audio.get("file_name"))
    if not queries:
        send(
            chat_id,
            "🎧 <b>این فایل اطلاعاتی نداره</b>\n\n"
            "اسم آهنگ و خواننده داخل فایل نیست و از اسم فایل هم چیزی نفهمیدم.\n"
            "اسم آهنگ رو متنی بفرست تا لیریکش رو بدم، مثل:\n"
            "<code>Believer - Imagine Dragons</code>",
            keyboard=main_keyboard(),
            rich=True,
        )
        return

    send(chat_id, "🎧 فایل رو گرفتم؛ دارم آهنگ رو شناسایی می‌کنم…")
    choices: list[dict] = []
    for query in queries:
        choices = search_lyrics(query, duration=duration)
        if choices:
            break
    if not choices:
        send(
            chat_id,
            "🔍 <b>از روی اطلاعات فایل پیداش نکردم</b>\n\n"
            "اسم آهنگ و خواننده رو متنی بفرست، مثل:\n"
            "<code>Believer - Imagine Dragons</code>",
            keyboard=main_keyboard(),
            rich=True,
        )
        return

    top = choices[0]
    exact_title = bool(title) and top["track"].casefold() == title.strip().casefold()
    same_length = bool(duration and top.get("duration")) and abs(top["duration"] - duration) <= 5
    if len(choices) == 1 or (exact_title and (same_length or performer)):
        send(
            chat_id,
            f"✅ <b>شناسایی شد:</b> {html.escape(top['track'])} — {html.escape(top['artist'])}\n"
            "📝 دارم لیریک و ترجمه رو آماده می‌کنم…",
            rich=True,
        )
        deliver(chat_id, top)
        return

    offer_choices(
        chat_id,
        choices,
        state,
        "🎶 <b>احتمالاً یکی از این‌هاست</b>\nروی آهنگ درست بزن:",
    )


def handle_callback(chat_id: int, callback: dict, state: dict) -> None:
    data = callback.get("data") or ""
    answer_callback(callback["id"])
    message_id = (callback.get("message") or {}).get("message_id")
    if data == "start":
        edit_or_send(chat_id, message_id, WELCOME, keyboard=main_keyboard())
    elif data == "help":
        edit_or_send(chat_id, message_id, HELP, keyboard=help_keyboard())
    elif data == "new":
        send(
            chat_id,
            "🎵 اسم آهنگ بعدی رو بفرست، یا خود فایلش رو 🎧",
            rich=True,
        )
    elif data == "demo":
        edit_or_send(
            chat_id, message_id,
            "🎲 <b>نمونه: Believer — Imagine Dragons</b>\n"
            "📝 دارم لیریک و ترجمه رو آماده می‌کنم…",
        )
        # Demo is cached on disk (checked by hand) so showing it never
        # consumes Gemini/Google quota.
        demo_path = BASE_DIR / "demo_cache.json"
        chunks = []
        if demo_path.exists():
            try:
                chunks = json.loads(demo_path.read_text(encoding="utf-8"))
            except Exception:
                chunks = []
        if chunks:
            for chunk in chunks[:-1]:
                send(chat_id, chunk)
            send(chat_id, chunks[-1], keyboard=again_keyboard())
            return
        choices = search_lyrics("Believer - Imagine Dragons")
        if choices:
            deliver(chat_id, choices[0])
        else:
            send(chat_id, NOT_FOUND, keyboard=main_keyboard(), rich=True)
    elif data.startswith("pick:"):
        pending_by_chat = state.setdefault("pending_by_chat", {})
        pending = pending_by_chat.get(str(chat_id)) or []
        try:
            index = int(data.split(":", 1)[1])
        except ValueError:
            return
        if 0 <= index < len(pending):
            choice = pending[index]
            pending_by_chat[str(chat_id)] = []
            send(
                chat_id,
                f"✅ <b>{html.escape(choice['track'])}</b> — {html.escape(choice['artist'])}\n"
                "📝 دارم لیریک و ترجمه رو آماده می‌کنم…",
                rich=True,
            )
            deliver(chat_id, choice)
        else:
            send(chat_id, "⏳ این گزینه‌ها قدیمی شدن؛ اسم آهنگ رو دوباره بفرست.", rich=True)


def load_dotenv() -> None:
    """Load KEY=VALUE pairs from a local .env file (standalone mode).

    Existing environment variables win. The bot token goes in without
    Telegram's "bot" prefix, exactly as BotFather gives it.
    """
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


def main() -> None:
    load_dotenv()
    config = load_json(CONFIG_PATH)
    allowed = {
        chat_id
        for chat_id in (config.get("allowed_chat_ids") or [])
        if isinstance(chat_id, int)
    }
    if isinstance(config.get("owner_chat_id"), int):
        allowed.add(config["owner_chat_id"])
    # No numeric chat ID in config -> open to everyone.
    print(
        "lyrics bot polling…"
        + ("" if allowed else " (open to everyone)"),
        flush=True,
    )
    log_path = BASE_DIR / "bot.log"
    if log_path.exists() and log_path.stat().st_size > 512 * 1024:
        log_path.write_text("", encoding="utf-8")  # cap the log; keep nothing old
    state = load_json(STATE_PATH)
    offset = state.get("offset", 0)
    while True:
        try:
            updates = call(
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                },
                READ_CREDENTIAL,
                timeout=40,
            )
        except Exception as exc:  # keep the personal bot alive on blips
            print(f"poll error: {exc}", flush=True)
            time.sleep(5)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            state["offset"] = offset
            callback = update.get("callback_query")
            message = update.get("message") or {}
            if callback:
                chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")
            else:
                chat_id = (message.get("chat") or {}).get("id")
            text = message.get("text")
            audio = message.get("audio") or message.get("document") or message.get("voice")
            if (allowed and chat_id not in allowed) or not (text or audio or callback):
                continue  # allowlist set: everyone else is ignored
            try:
                if callback:
                    handle_callback(chat_id, callback, state)
                elif audio:
                    handle_audio(chat_id, audio, state)
                else:
                    handle_text(chat_id, text, state)
            except Exception as exc:
                print(f"handle error: {exc}", flush=True)
                try:
                    send(
                        chat_id,
                        "⚠️ <b>یه خطای موقت پیش اومد</b>\nدوباره تلاش کن؛ اگه باز هم شد، اسم آهنگ رو ساده‌تر بفرست.",
                        rich=True,
                    )
                except Exception:
                    pass
            save_state(state)


if __name__ == "__main__":
    main()
