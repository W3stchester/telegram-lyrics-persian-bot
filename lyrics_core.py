#!/usr/bin/env python3
"""Core engine for Mojtaba's personal lyrics bot.

Flow (v1, song name first):
  query text -> LRCLIB search -> ranked, deduped choices
  chosen record -> plain lyrics -> line-by-line Persian translation
  -> formatted text chunks that fit Telegram's message limit.

No API key is needed for LRCLIB. Translation prefers Gemini (whole
song in one request, natural Persian, exact line count) using the
custom.gemini credential; any failure falls back to Google Translate's
unofficial gtx endpoint, then to "original only". Translations are
nothing is cached on disk.
"""
from __future__ import annotations

import json
import os
import re
import time
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")

USER_AGENT = "MojtabaLyricsBot/0.1 (personal project)"
LRCLIB_SEARCH = "https://lrclib.net/api/search"
TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent"
)
TELEGRAM_LIMIT = 4000


def _get_json(url: str, timeout: int = 20):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def parse_query(text: str) -> dict:
    """Accept 'Song - Artist', 'Artist - Song' is ambiguous, so only
    split on ' - ' treating the left side as the track when the user
    writes 'track - artist'; otherwise free-text search."""
    text = " ".join(text.strip().split())
    if " - " in text:
        track, artist = [part.strip() for part in text.split(" - ", 1)]
        if track and artist:
            return {"track_name": track, "artist_name": artist}
    return {"q": text}


def search_lyrics(text: str, limit: int = 8, duration: float | None = None) -> list[dict]:
    params = parse_query(text)
    url = LRCLIB_SEARCH + "?" + urllib.parse.urlencode(params)
    records = _get_json(url)
    if not isinstance(records, list):
        return []
    # Fall back to free-text if the structured search found nothing.
    if not records and "q" not in params:
        url = LRCLIB_SEARCH + "?" + urllib.parse.urlencode({"q": text})
        records = _get_json(url) or []

    seen: set[tuple[str, str]] = set()
    choices: list[dict] = []
    for record in records:
        lyrics = (record.get("plainLyrics") or "").strip()
        if not lyrics or record.get("instrumental"):
            continue
        key = (
            (record.get("trackName") or "").casefold(),
            (record.get("artistName") or "").casefold(),
        )
        if key in seen:
            continue
        seen.add(key)
        choices.append(
            {
                "id": record.get("id"),
                "track": record.get("trackName") or "?",
                "artist": record.get("artistName") or "?",
                "album": record.get("albumName") or "",
                "duration": record.get("duration"),
                "lyrics": lyrics,
            }
        )
        if len(choices) >= limit * 3:
            break

    want_track = (params.get("track_name") or params.get("q") or "").casefold()
    want_artist = (params.get("artist_name") or "").casefold()

    def score(choice: dict) -> tuple:
        track = choice["track"].casefold()
        artist = choice["artist"].casefold()
        duration_gap = 0
        if duration and choice.get("duration"):
            duration_gap = min(int(abs(choice["duration"] - duration)), 60)
        return (
            track != want_track,                       # exact title first
            bool(want_artist) and artist != want_artist,
            want_track not in track,
            duration_gap,                              # same recording length
            len(track),                                # plain title over variants
        )

    choices.sort(key=score)
    return choices[:limit]



def _translate_google(lines: list[str], target: str = "fa") -> list[str] | None:
    """Fallback: Google Translate gtx endpoint, batched, line-aligned."""

    result = [""] * len(lines)
    batch: list[tuple[int, str]] = []

    def flush(batch: list[tuple[int, str]]) -> bool:
        if not batch:
            return True
        query = urllib.parse.urlencode(
            {
                "client": "gtx",
                "sl": "auto",
                "tl": target,
                "dt": "t",
                "q": "\n".join(line for _, line in batch),
            }
        )
        try:
            data = _get_json(f"{TRANSLATE_URL}?{query}")
            if len(data) > 2 and data[2] == "fa":
                # Already Persian: no translation lines.
                for index, _ in batch:
                    result[index] = ""
                return True
            translated = "".join(seg[0] for seg in data[0] if seg and seg[0])
        except Exception:
            return False
        out_lines = translated.split("\n")
        if len(out_lines) != len(batch):
            # Alignment broke; fall back to one-by-one for this batch.
            for index, line in batch:
                single = _translate_google([line], target)
                if single is None:
                    return False
                result[index] = single[0]
            return True
        for (index, _), out in zip(batch, out_lines):
            result[index] = out.strip()
        return True

    size = 0
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        batch.append((index, line.strip()))
        size += len(line)
        if len(batch) >= 40 or size >= 3000:
            if not flush(batch):
                return None
            batch, size = [], 0
    if not flush(batch):
        return None

    return result


_GEMINI_BLOCKED_UNTIL = 0.0  # in-memory only; nothing kept on disk


def _translate_gemini(lines: list[str]) -> tuple[list[str] | None, str]:
    """Translate the whole song in one Gemini request for context.

    Returns (aligned lines or None, status) where status is one of
    "ok", "persian" (already Persian, no translation), "limited"
    (free quota hit; caller falls back to Google and Gemini is not
    retried for 30 minutes), or "error".
    """
    global _GEMINI_BLOCKED_UNTIL
    numbered = [(i, line.strip()) for i, line in enumerate(lines) if line.strip()]
    if not numbered:
        return [""] * len(lines), "persian"
    if time.time() < _GEMINI_BLOCKED_UNTIL:
        return None, "limited"
    prompt = (
        "You are translating song lyrics into Persian (Farsi). "
        "First detect the language of the lyrics. Be careful: Persian "
        "(Farsi) and Arabic share a script but are different languages. "
        "Persian uses letters like پ چ گ ژ, words like من، تو، که، را، "
        "می‌شود، نمی‌دانم, and Persian grammar; Arabic lyrics are NOT "
        "Persian and must still be translated. Romanized Persian "
        "(Finglish, e.g. 'man to ra dost daram') also counts as Persian. "
        "If the lyrics are already Persian, do not translate them. "
        "Otherwise translate each numbered line into Persian that "
        "matches the mood, energy and register of this specific song: "
        "if the song is casual, slangy, playful, angry or raw, the "
        "Persian should sound that way too, in everyday spoken Persian "
        "(محاوره‌ای) the way people actually talk, not formal or "
        "bookish (رسمی/کتابی): use spoken forms like می‌خوام not "
        "می‌خواهم, اومد not آمد, رو not را, بذار not بگذار, واسه, "
        "دیگه, حسام not احساساتم; if the song is poetic, tender or epic, "
        "let the Persian be poetic. Never flatten the song's feeling "
        "into neutral textbook Persian, and never force slang into a "
        "song that does not have it. Keep the meaning, emotion, idioms "
        "and metaphors, not a word-for-word rendering. Keep pronouns, "
        "tense and tone consistent across the whole song. "
        'Return ONLY a JSON object: {"language": "<ISO code of the '
        'lyrics language, e.g. fa, ar, en>", "translations": [...]} '
        f"where translations is an array of exactly {len(numbered)} "
        "strings in the same order, one per line, no numbering, no "
        "explanations. If the language is Persian (fa), translations "
        "must be an empty array.\n\n"
        + "\n".join(f"{n}. {line}" for n, (_, line) in enumerate(numbered, 1))
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.3,
            "responseMimeType": "application/json",
        },
    }
    try:
        from dynamic_credentials import add_surrogate_to_request, read_json_response

        headers = {"Content-Type": "application/json"}
        api_key = os.environ.get("GEMINI_API_KEY")
        if api_key:  # standalone mode
            headers["x-goog-api-key"] = api_key
        request = urllib.request.Request(
            GEMINI_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        if not api_key:
            add_surrogate_to_request(
                request, "custom.gemini", allowed_hosts=["generativelanguage.googleapis.com"]
            )

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                raise RuntimeError("redirect refused")

        with urllib.request.build_opener(NoRedirect()).open(request, timeout=60) as response:
            data = read_json_response(response)
        text = "".join(
            part.get("text", "")
            for part in data["candidates"][0]["content"]["parts"]
        )
        parsed = json.loads(text)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):  # free-tier quota / rate limit
            _GEMINI_BLOCKED_UNTIL = time.time() + 30 * 60
            return None, "limited"
        return None, "error"
    except Exception:
        return None, "error"
    if isinstance(parsed, dict):
        if str(parsed.get("language", "")).casefold().startswith("fa"):
            # Already Persian: empty strings mean "show original only".
            return [""] * len(lines), "persian"
        translated = parsed.get("translations")
    else:
        translated = parsed
    if (
        not isinstance(translated, list)
        or len(translated) != len(numbered)
        or not all(isinstance(item, str) for item in translated)
    ):
        return None, "error"
    result = [""] * len(lines)
    for (index, _), item in zip(numbered, translated):
        result[index] = item.strip()
    return result, "ok"


def translate_lines(lines: list[str], target: str = "fa") -> tuple[list[str] | None, str]:
    """Gemini first; on quota/error, Google Translate; else original only.

    Returns (aligned lines or None, engine) with engine one of
    "gemini", "google", "persian", "none".
    """
    result, status = _translate_gemini(lines)
    if status == "persian":
        return result, "persian"
    if result is not None:
        return result, "gemini"
    result = _translate_google(lines, target)
    if result is None:
        return None, "none"
    if not any(result):
        return result, "persian"
    return result, "google"



ENGINE_FOOTERS = {
    "gemini": "🤖 ترجمه: Gemini",
    "google": "🌐 ترجمه: Google Translate",
    "persian": "🇮🇷 متن آهنگ فارسیه؛ ترجمه لازم نیست",
    "none": "⚠️ ترجمه در دسترس نبود؛ فقط متن اصلی",
}


def format_lyrics(choice: dict, translated: list[str] | None, engine: str = "none") -> str:
    lines = choice["lyrics"].splitlines()
    header = f"🎵 {choice['track']} — {choice['artist']}"
    if choice.get("album"):
        header += f"\n💿 {choice['album']}"
    parts = [header, ""]
    for i, line in enumerate(lines):
        if not line.strip():
            parts.append("")
            continue
        parts.append(line.strip())
        if translated and translated[i]:
            parts.append(translated[i])
    parts += ["", "— — —", ENGINE_FOOTERS.get(engine, ENGINE_FOOTERS["none"])]
    return "\n".join(parts).strip()


def chunk_text(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split on blank lines first, then lines, never mid-line if avoidable."""
    chunks: list[str] = []
    current = ""
    for block in re.split(r"\n{2,}", text):
        piece = block if not current else current + "\n\n" + block
        if len(piece) <= limit:
            current = piece
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(block) <= limit:
            current = block
            continue
        for line in block.splitlines():
            piece = line if not current else current + "\n" + line
            if len(piece) <= limit:
                current = piece
            else:
                if current:
                    chunks.append(current)
                current = line[:limit]
    if current:
        chunks.append(current)
    return chunks


def build_reply(choice: dict) -> list[str]:
    lines = choice["lyrics"].splitlines()
    translated, engine = translate_lines(lines)
    return chunk_text(format_lyrics(choice, translated, engine))


_AUDIO_EXTENSIONS = (".mp3", ".m4a", ".ogg", ".oga", ".flac", ".wav", ".opus", ".aac", ".wma")
_JUNK = re.compile(
    r"\[[^\]]*\]|\((?:official[^)]*|lyrics?[^)]*|audio[^)]*|video[^)]*|320[^)]*|128[^)]*)\)"
    r"|\b(?:official\s*(?:music\s*)?(?:video|audio)|lyric\s*video|320\s*kbps|128\s*kbps)\b"
    r"|www\.[\w.-]+|@[\w_]+",
    re.IGNORECASE,
)


def clean_filename(file_name: str) -> str:
    """'01. Imagine_Dragons - Believer [Official Video].mp3' -> 'Imagine Dragons - Believer'"""
    name = file_name.strip()
    lower = name.casefold()
    for ext in _AUDIO_EXTENSIONS:
        if lower.endswith(ext):
            name = name[: -len(ext)]
            break
    name = _JUNK.sub(" ", name)
    name = name.replace("_", " ")
    name = re.sub(r"^\s*\d{1,3}[.\-_)\s]+", "", name)  # track number
    return " ".join(name.split()).strip(" -")


def identify_queries(title: str | None, performer: str | None, file_name: str | None) -> list[str]:
    """Ordered search queries from an audio file's metadata / file name."""
    queries: list[str] = []
    title = (title or "").strip()
    performer = (performer or "").strip()
    if title and performer:
        queries.append(f"{title} - {performer}")
    if title:
        queries.append(title)
    cleaned = clean_filename(file_name or "")
    if cleaned:
        if " - " in cleaned:
            artist, track = [part.strip() for part in cleaned.split(" - ", 1)]
            if artist and track:
                queries.append(f"{track} - {artist}")  # file names are Artist - Title
        queries.append(cleaned)
    seen: set[str] = set()
    unique = []
    for query in queries:
        if query.casefold() not in seen:
            seen.add(query.casefold())
            unique.append(query)
    return unique
