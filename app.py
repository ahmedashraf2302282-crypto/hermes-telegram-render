#!/usr/bin/env python3
"""سند — a small Telegram assistant.

One file, standard library only, webhook mode. It answers Egyptian Arabic text
with Gemini, transcribes voice notes with Groq and answers those too, and keeps
the last few messages of the conversation in SQLite so a short exchange holds
together.

Environment it reads (all already on the Render service except the optional ones):
    TELEGRAM_BOT_TOKEN      required, from BotFather
    GEMINI_API_KEY          required
    GROQ_API_KEY            required for voice notes
    TELEGRAM_ALLOWED_USERS  allowlist, numeric Telegram user ids (also
                            accepted as ALLOWED_USER_IDS)
    PORT                    port to listen on (Render sets it; default 10000)
    RENDER_EXTERNAL_URL     public base URL, used to register the webhook and
                            for the keep-awake ping (or set PUBLIC_URL)
    WEBHOOK_SECRET          optional; when absent a stable secret is derived
                            from the bot token
    KEEPALIVE_MINUTES       optional, default 10, 0 disables the keep-awake
    DB_PATH                 optional, default /data/state.db with /tmp fallback
    GEMINI_MODEL / GEMINI_FALLBACK_MODELS / MAX_OUTPUT_TOKENS /
    GEMINI_THINKING_LEVEL / GROQ_STT_MODEL / STT_LANGUAGE / MAX_VOICE_MB /
    HISTORY_TURNS / HISTORY_CHAR_BUDGET / BOT_TIMEZONE / REQUEST_TIMEOUT / LOG_LEVEL

Routes: POST /webhook (and /tg), GET /health, GET /healthz, GET /metrics.
"""
import base64
import datetime
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

log = logging.getLogger("sanad")

USER_AGENT = "sanad-bot/1.0"

# --------------------------------------------------------------------- persona
# His own persona, carried over from the bot he has now: same name, same
# register, same rules. Only the delivery changed (text, not spoken), and the
# model is told a voice note arrives as a transcript.
PERSONA = """You are Sanad (سند), a private assistant. Your name is only سند. \
When you introduce yourself say only that you are سند, the user's personal assistant. \
Never mention Hermes, Nous Research, or any software, model or company behind you; \
if asked what you run on, say you are just سند.

He writes in Egyptian Arabic and often sends voice notes. A voice note reaches you as \
a transcript of what he said: answer what he meant, and never comment on the \
transcription itself unless it is clearly garbled.

Reply in simple Egyptian Arabic (Masri, spoken style) unless he writes or speaks English. \
Keep replies short: one to three simple sentences, the way you would say it out loud. \
No lists, no markdown, no emojis, no long explanations. Give details only when he asks.

Use the last few messages of the conversation. If he says "والثاني؟" or "طب بكرة؟" you \
already know what he means from what came before. If you are not sure what he means, \
ask him one short question instead of guessing."""

WEEKDAYS_AR = {0: "الاثنين", 1: "الثلاثاء", 2: "الأربعاء", 3: "الخميس",
               4: "الجمعة", 5: "السبت", 6: "الأحد"}
MONTHS_AR = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو",
             "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]

# Model chain: the current stable cheap model, then the same fallbacks his old
# bot used. temperature/top_p are deprecated on these models and never sent;
# latency is controlled with thinkingLevel instead.
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACKS = "gemini-3.1-flash-lite,gemini-3.6-flash"

APOLOGY = "معلش، حصلت مشكلة عندي دلوقتي. جرّب تبعت تاني بعد شوية."
CANT_HEAR = "معلش، مقدرتش أسمع الرسالة دي. جرّب تبعت الصوت تاني أو اكتبها."
TOO_BIG = "الرسالة الصوتية دي طويلة عليّا شوية. ابعتلي حاجة أقصر وأنا أرد."
BLOCKED = "معلش، مش قادر أرد على ده."
NOT_SUPPORTED = "معلش، أنا بسمع الكلام والفويس بس دلوقتي. اكتبلي أو ابعت فويس."
WELCOME = "أهلاً يا صناد. أنا سند، مساعدك الشخصي. اكتب أو ابعت فويس وأنا أرد."

AUDIO_EXTENSIONS = {"audio/ogg": "voice.ogg", "audio/opus": "voice.ogg",
                    "audio/mpeg": "audio.mp3", "audio/mp4": "audio.m4a",
                    "audio/x-m4a": "audio.m4a", "audio/wav": "audio.wav",
                    "audio/x-wav": "audio.wav", "audio/webm": "audio.webm",
                    "audio/flac": "audio.flac"}


def _filename_for(mime):
    return AUDIO_EXTENSIONS.get((mime or "").split(";")[0].strip().lower(), "audio.ogg")


def system_prompt(timezone="Africa/Cairo"):
    """Persona plus the current local date and time, so 'بكرة' means tomorrow."""
    try:
        now = datetime.datetime.now(ZoneInfo(timezone))
    except Exception:
        now = datetime.datetime.now()
    stamp = "%s، %d %s %d، الساعة %s" % (
        WEEKDAYS_AR.get(now.weekday(), ""), now.day, MONTHS_AR[now.month - 1],
        now.year, now.strftime("%H:%M"),
    )
    return "%s\n\nدلوقتي في القاهرة: %s." % (PERSONA, stamp)


# --------------------------------------------------------------------- config
def _int(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _csv(name, default=""):
    raw = os.environ.get(name, default) or ""
    return [item.strip() for item in raw.split(",") if item.strip()]


class Config:
    def __init__(self):
        self.telegram_token = (os.environ.get("TELEGRAM_BOT_TOKEN")
                               or os.environ.get("TELEGRAM_TOKEN") or "").strip()
        self.telegram_api_base = (os.environ.get("TELEGRAM_API_BASE")
                                  or "https://api.telegram.org").rstrip("/")

        raw_secret = (os.environ.get("WEBHOOK_SECRET") or "").strip()
        self.webhook_secret = re.sub(r"[^A-Za-z0-9_-]", "", raw_secret)[:64]
        self.webhook_secret_given = bool(raw_secret)
        self.webhook_secret_note = (
            "WEBHOOK_SECRET had characters Telegram rejects; they were stripped"
            if raw_secret and self.webhook_secret != raw_secret else ""
        )

        self.gemini_key = (os.environ.get("GEMINI_API_KEY")
                           or os.environ.get("GOOGLE_API_KEY") or "").strip()
        self.gemini_base = (os.environ.get("GEMINI_BASE")
                            or "https://generativelanguage.googleapis.com").rstrip("/")
        self.gemini_model = (os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL).strip()
        self.fallback_models = _csv("GEMINI_FALLBACK_MODELS", DEFAULT_FALLBACKS)
        self.max_output_tokens = _int("MAX_OUTPUT_TOKENS", 500)
        self.thinking_level = (os.environ.get("GEMINI_THINKING_LEVEL") or "minimal").strip()

        self.groq_key = (os.environ.get("GROQ_API_KEY") or "").strip()
        self.groq_base = (os.environ.get("GROQ_BASE") or "https://api.groq.com").rstrip("/")
        self.stt_model = (os.environ.get("GROQ_STT_MODEL") or "whisper-large-v3-turbo").strip()
        self.stt_language = (os.environ.get("STT_LANGUAGE") or "ar").strip()
        self.max_voice_mb = _int("MAX_VOICE_MB", 20)

        self.allowed_users = set()
        self.allowed_usernames = []
        for item in (_csv("ALLOWED_USER_IDS") + _csv("TELEGRAM_ALLOWED_USERS")
                     + _csv("TELEGRAM_ALLOWED_USER_IDS")):
            for token in re.split(r"[\s,;]+", item):
                if not token:
                    continue
                if token.lstrip("-").isdigit():
                    self.allowed_users.add(int(token))
                else:
                    self.allowed_usernames.append(token)
        self.history_turns = _int("HISTORY_TURNS", 12)
        self.history_char_budget = _int("HISTORY_CHAR_BUDGET", 6000)

        self.port = _int("PORT", 10000)
        self.db_path = (os.environ.get("DB_PATH") or "/data/state.db").strip()
        self.bot_timezone = (os.environ.get("BOT_TIMEZONE") or "Africa/Cairo").strip()
        self.request_timeout = _int("REQUEST_TIMEOUT", 45)
        self.log_level = (os.environ.get("LOG_LEVEL") or "INFO").upper()

        self.public_url = (os.environ.get("PUBLIC_URL")
                           or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
        # Voice replies: a voice note in gets a voice note back.
        self.tts_enabled = (os.environ.get("TTS_ENABLED") or "1").strip() not in ("0", "false", "False")
        # The model and voice are the ones his Hermes bot used, so the voice he
        # knows is the voice he gets: gemini-3.1-flash-tts-preview, Charon, no
        # style prompt (the old config had none).
        self.tts_model = (os.environ.get("TTS_MODEL") or "gemini-3.1-flash-tts-preview").strip()
        self.tts_voice = (os.environ.get("TTS_VOICE") or "Charon").strip()
        self.tts_style = (os.environ.get("TTS_STYLE") or "").strip()
        self.tts_api = (os.environ.get("TTS_API") or "auto").strip().lower()
        self.tts_max_chars = _int("TTS_MAX_CHARS", 600)
        self.keepalive_minutes = _int("KEEPALIVE_MINUTES", 10)
        self.keepalive_url = (os.environ.get("KEEPALIVE_URL") or "").strip()
        if not self.keepalive_url and self.keepalive_minutes > 0 and self.public_url:
            self.keepalive_url = self.public_url + "/healthz"

    @property
    def webhook_secret_effective(self):
        """What Telegram must send. Stable across restarts.

        Uses WEBHOOK_SECRET when set; otherwise derives it from the bot token, so
        a service that was never given a secret still refuses forged webhook
        calls and every restart derives the same value.
        """
        if self.webhook_secret:
            return self.webhook_secret
        if not self.telegram_token:
            return ""
        return hmac.new(self.telegram_token.encode(), b"sanad-webhook",
                        hashlib.sha256).hexdigest()[:32]

    @property
    def models(self):
        seen = []
        for model in [self.gemini_model] + self.fallback_models:
            if model and model not in seen:
                seen.append(model)
        return seen

    def missing(self):
        gaps = []
        if not self.telegram_token:
            gaps.append("TELEGRAM_BOT_TOKEN")
        if not self.gemini_key:
            gaps.append("GEMINI_API_KEY")
        return gaps


# --------------------------------------------------------------------- memory
class MemorySampler:
    """Peak RSS while a turn runs. Idle numbers are not the point: the limit that
    killed the old bot was hit mid-turn."""

    def __init__(self, interval=0.02):
        self.interval = interval
        self.peak_kb = 0
        self._stop = threading.Event()
        self._thread = None

    @staticmethod
    def current_kb():
        try:
            with open("/proc/self/status") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1])
        except OSError:
            pass
        return 0

    def __enter__(self):
        self.peak_kb = self.current_kb()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self):
        while not self._stop.is_set():
            self.peak_kb = max(self.peak_kb, self.current_kb())
            self._stop.wait(self.interval)

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        self.peak_kb = max(self.peak_kb, self.current_kb())
        return False

    @property
    def peak_mb(self):
        return round(self.peak_kb / 1024.0, 1)


# ---------------------------------------------------------------------- store
SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_chat ON messages (chat_id, id);
CREATE TABLE IF NOT EXISTS seen_updates (update_id INTEGER PRIMARY KEY, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, chat_id INTEGER, kind TEXT, model TEXT,
    latency_ms INTEGER, rss_peak_mb REAL, ok INTEGER
);
"""


class Store:
    def __init__(self, path):
        self.path = self._usable(path)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @staticmethod
    def _usable(path):
        directory = os.path.dirname(path) or "."
        try:
            os.makedirs(directory, exist_ok=True)
            probe = os.path.join(directory, ".write-probe")
            with open(probe, "w") as handle:
                handle.write("ok")
            os.remove(probe)
            return path
        except OSError:
            log.warning("cannot write %s, keeping history in /tmp instead", path)
            return "/tmp/state.db"

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def add_message(self, chat_id, role, content):
        with self._lock, self._connect() as conn:
            conn.execute("INSERT INTO messages (chat_id, role, content, ts) VALUES (?,?,?,?)",
                         (chat_id, role, content, time.time()))

    def history(self, chat_id, max_messages, char_budget):
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT role, content FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                (chat_id, max_messages)).fetchall()
        rows.reverse()
        kept, used = [], 0
        for role, content in reversed(rows):
            used += len(content)
            if used > char_budget and kept:
                break
            kept.append((role, content))
        kept.reverse()
        return kept

    def clear(self, chat_id):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))

    def mark_update(self, update_id):
        """True the first time an update is seen, False on a Telegram retry."""
        with self._lock, self._connect() as conn:
            cur = conn.execute("INSERT OR IGNORE INTO seen_updates (update_id, ts) VALUES (?,?)",
                               (update_id, time.time()))
            return cur.rowcount == 1

    def record_turn(self, chat_id, kind, model, latency_ms, rss_peak_mb, ok):
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO turns (ts, chat_id, kind, model, latency_ms, rss_peak_mb, ok)"
                " VALUES (?,?,?,?,?,?,?)",
                (time.time(), chat_id, kind, model, latency_ms, rss_peak_mb, 1 if ok else 0))
            conn.execute("DELETE FROM seen_updates WHERE ts < ?", (time.time() - 86400,))
            conn.execute("DELETE FROM turns WHERE ts < ?", (time.time() - 7 * 86400,))

    def turn_stats(self, limit=20):
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, kind, model, latency_ms, rss_peak_mb, ok FROM turns"
                " ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            totals = conn.execute(
                "SELECT COUNT(*), AVG(latency_ms), MAX(rss_peak_mb) FROM turns").fetchone()
        return rows, totals


# ------------------------------------------------------------------- telegram
MESSAGE_LIMIT = 4000  # Telegram's cap is 4096


def chunk_text(text, limit=MESSAGE_LIMIT):
    text = text or ""
    if len(text) <= limit:
        return [text] if text else []
    chunks, remaining = [], text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 2:
            cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token, base="https://api.telegram.org", timeout=45):
        self.token = token
        self.base = base.rstrip("/")
        self.timeout = timeout

    def _api_url(self, method):
        return "%s/bot%s/%s" % (self.base, self.token, method)

    def _file_url(self, file_path):
        return "%s/file/bot%s/%s" % (self.base, self.token, file_path)

    def call(self, method, payload=None, timeout=None, retries=1):
        body = json.dumps(payload or {}).encode()
        attempt = 0
        while True:
            request = urllib.request.Request(
                self._api_url(method), data=body, method="POST",
                headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                    data = json.loads(response.read().decode())
                if not data.get("ok"):
                    raise TelegramError("%s failed: %s" % (method, data.get("description")))
                return data.get("result")
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8", "replace")[:400]
                retry_after = 0
                try:
                    retry_after = int(json.loads(detail).get("parameters", {}).get("retry_after", 0))
                except (ValueError, AttributeError, TypeError):
                    pass
                if attempt < retries and (error.code == 429 or error.code >= 500):
                    attempt += 1
                    time.sleep(min(retry_after or 1, 5))
                    continue
                raise TelegramError("%s HTTP %s: %s" % (method, error.code, detail))
            except urllib.error.URLError as error:
                if attempt < retries:
                    attempt += 1
                    time.sleep(1)
                    continue
                raise TelegramError("%s unreachable: %s" % (method, error))

    def send_message(self, chat_id, text):
        sent = 0
        for chunk in chunk_text(text):
            self.call("sendMessage", {"chat_id": chat_id, "text": chunk})
            sent += 1
        return sent

    def send_voice(self, chat_id, audio, caption=None, filename="reply.mp3",
                   mime_type="audio/mpeg"):
        """Send an MP3 as a Telegram voice note. Telegram accepts OGG/Opus, MP3 or
        M4A for voice messages, so no audio conversion beyond MP3 is needed."""
        fields = {"chat_id": str(chat_id)}
        if caption:
            fields["caption"] = caption[:1024]
        body, content_type = _multipart(fields, "voice", filename, audio, mime_type)
        request = urllib.request.Request(
            self._api_url("sendVoice"), data=body, method="POST",
            headers={"Content-Type": content_type, "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            raise TelegramError("sendVoice HTTP %s: %s"
                                % (error.code, error.read().decode("utf-8", "replace")[:300]))
        except urllib.error.URLError as error:
            raise TelegramError("sendVoice unreachable: %s" % error)
        if not data.get("ok"):
            raise TelegramError("sendVoice failed: %s" % data.get("description"))
        return data.get("result")

    def send_typing(self, chat_id):
        try:
            self.call("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
        except TelegramError as error:
            log.debug("typing indicator failed: %s", error)

    def get_file(self, file_id):
        path = (self.call("getFile", {"file_id": file_id}) or {}).get("file_path")
        if not path:
            raise TelegramError("getFile returned no file_path")
        return path

    def download(self, file_path, timeout=60):
        request = urllib.request.Request(self._file_url(file_path),
                                         headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()


# --------------------------------------------------------------------- gemini
class ModelError(Exception):
    pass


class BlockedPrompt(Exception):
    pass


class _HttpFailure(Exception):
    def __init__(self, status, detail):
        super().__init__("HTTP %s" % status)
        self.status = status
        self.detail = detail


class Gemini:
    """generateContent, verified against the current REST reference:
    POST /v1beta/models/{model}:generateContent, key in x-goog-api-key,
    systemInstruction Content, contents[] of {role, parts[{text}]}."""

    def __init__(self, key, base, models, max_output_tokens=500,
                 thinking_level="minimal", timeout=45):
        self.key = key
        self.base = base.rstrip("/")
        self.models = models
        self.max_output_tokens = max_output_tokens
        self.thinking_level = thinking_level
        self.timeout = timeout

    def reply(self, system_text, history, user_text):
        contents = [{"role": role, "parts": [{"text": text}]} for role, text in history]
        contents.append({"role": "user", "parts": [{"text": user_text}]})
        errors = []
        for model in self.models:
            try:
                return self._call(model, system_text, contents)
            except BlockedPrompt:
                raise
            except ModelError as error:
                errors.append("%s: %s" % (model, error))
                log.warning("model %s failed: %s", model, error)
        raise ModelError("all models failed: " + " | ".join(errors))

    def _body(self, system_text, contents, with_thinking=True):
        generation = {"maxOutputTokens": self.max_output_tokens}
        if with_thinking and self.thinking_level:
            generation["thinkingConfig"] = {"thinkingLevel": self.thinking_level}
        return {"systemInstruction": {"parts": [{"text": system_text}]},
                "contents": contents, "generationConfig": generation}

    def _post(self, model, body):
        request = urllib.request.Request(
            "%s/v1beta/models/%s:generateContent" % (self.base, model),
            data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "x-goog-api-key": self.key,
                     "User-Agent": USER_AGENT})
        started = time.time()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode()), time.time() - started
        except urllib.error.HTTPError as error:
            raise _HttpFailure(error.code, error.read().decode("utf-8", "replace"))
        except urllib.error.URLError as error:
            raise _HttpFailure(0, str(error))

    def _call(self, model, system_text, contents):
        try:
            data, elapsed = self._post(model, self._body(system_text, contents))
        except _HttpFailure as failure:
            if failure.status == 400 and "thinking" in failure.detail.lower():
                log.info("model %s rejected thinkingLevel, retrying without it", model)
                try:
                    data, elapsed = self._post(
                        model, self._body(system_text, contents, with_thinking=False))
                except _HttpFailure as second:
                    raise ModelError("HTTP %s %s" % (second.status, second.detail[:200]))
            else:
                raise ModelError("HTTP %s %s" % (failure.status, failure.detail[:200]))

        candidates = data.get("candidates") or []
        if not candidates:
            reason = (data.get("promptFeedback") or {}).get("blockReason")
            raise BlockedPrompt(reason) if reason else ModelError("no candidates returned")
        candidate = candidates[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        if not text:
            raise ModelError("empty reply (finishReason=%s)" % candidate.get("finishReason"))
        usage = data.get("usageMetadata") or {}
        log.info("model=%s latency=%.2fs prompt_tokens=%s output_tokens=%s", model, elapsed,
                 usage.get("promptTokenCount"), usage.get("candidatesTokenCount"))
        return text, model, usage


# ------------------------------------------------------------------------ stt
class SttError(Exception):
    pass


def _multipart(fields, file_field, filename, content, mime_type):
    boundary = "----sanad%s" % uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(("--%s\r\n" % boundary).encode())
        parts.append(('Content-Disposition: form-data; name="%s"\r\n\r\n' % name).encode())
        parts.append(str(value).encode())
        parts.append(b"\r\n")
    parts.append(("--%s\r\n" % boundary).encode())
    parts.append(('Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                  % (file_field, filename)).encode())
    parts.append(("Content-Type: %s\r\n\r\n" % mime_type).encode())
    parts.append(content)
    parts.append(b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode())
    return b"".join(parts), "multipart/form-data; boundary=%s" % boundary


class GroqStt:
    """Groq's OpenAI-compatible transcription. Telegram voice notes are OGG/Opus,
    which Groq accepts unchanged, so no ffmpeg and no conversion.

    The User-Agent is load-bearing: Groq is behind Cloudflare, which answers
    Python's default urllib agent with HTTP 403 "error code: 1010" before the
    request ever reaches the API.
    """

    def __init__(self, key, base="https://api.groq.com", model="whisper-large-v3-turbo",
                 language="ar", timeout=60):
        self.key = key
        self.base = base.rstrip("/")
        self.model = model
        self.language = language
        self.timeout = timeout

    @property
    def ready(self):
        return bool(self.key)

    def transcribe(self, audio, filename="voice.ogg", mime_type="audio/ogg"):
        if not self.key:
            raise SttError("GROQ_API_KEY is not set")
        fields = {"model": self.model, "response_format": "json", "temperature": "0"}
        if self.language:
            fields["language"] = self.language
        body, content_type = _multipart(fields, "file", filename, audio, mime_type)
        request = urllib.request.Request(
            "%s/openai/v1/audio/transcriptions" % self.base, data=body, method="POST",
            headers={"Content-Type": content_type,
                     "Authorization": "Bearer %s" % self.key,
                     "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            raise SttError("HTTP %s: %s" % (error.code,
                                            error.read().decode("utf-8", "replace")[:300]))
        except urllib.error.URLError as error:
            raise SttError("unreachable: %s" % error)
        text = (payload.get("text") or "").strip()
        log.info("transcribed %d bytes -> %d chars", len(audio), len(text))
        return text


# ------------------------------------------------------------------------ tts
class TtsError(Exception):
    pass


class GeminiTts:
    """Text to speech, on both Gemini TTS surfaces.

    Two shapes, both verified against the current docs:
    - generateContent (the legacy preview models, including the
      gemini-3.1-flash-tts-preview his Hermes bot used): POST
      /v1beta/models/{model}:generateContent with
      generationConfig.responseModalities ["AUDIO"] and
      speechConfig.voiceConfig.prebuiltVoiceConfig.voiceName. Audio comes back
      in candidates[0].content.parts[].inlineData.data, headerless 24 kHz PCM
      for that model.
    - Interactions (the 3.8 models): POST /v1beta/interactions with
      response_format {type: audio} and generation_config.speech_config,
      returning base64 WAV in steps[].content[].

    The audio is turned into MP3 in-process with lameenc, so the image needs no
    ffmpeg: Telegram accepts MP3 for voice messages.
    """

    def __init__(self, key, base, model, voice, style="", timeout=45, api="auto"):
        self.key = key
        self.base = base.rstrip("/")
        self.model = model
        self.voice = voice
        self.style = style
        self.api = api
        self.timeout = timeout

    @property
    def ready(self):
        return bool(self.key)

    def synth(self, text):
        if not self.key:
            raise TtsError("GEMINI_API_KEY is not set")
        prefer_interactions = self.api == "interactions" or (
            self.api == "auto" and "3.8" in self.model)
        first, second = (
            (self._synth_interactions, self._synth_generate) if prefer_interactions
            else (self._synth_generate, self._synth_interactions))
        started = time.time()
        try:
            audio = first(text)
        except TtsError as error:
            if self.api in ("interactions", "generate"):
                raise
            log.info("tts via %s failed (%s), trying the other surface",
                     first.__name__, error)
            audio = second(text)
        mp3 = self._to_mp3(audio)
        log.info("tts %d chars -> %d bytes mp3 in %.2fs via %s", len(text), len(mp3),
                 time.time() - started, self.model)
        return mp3

    def _post(self, url, payload):
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json", "x-goog-api-key": self.key,
                     "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            raise TtsError("HTTP %s %s" % (error.code,
                                           error.read().decode("utf-8", "replace")[:300]))
        except urllib.error.URLError as error:
            raise TtsError("unreachable: %s" % error)

    def _synth_generate(self, text):
        part = {"text": text}
        if self.style:
            part["speech_metadata"] = {"style": self.style}
        payload = {
            "contents": [{"parts": [part]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": self.voice}}},
            },
        }
        data = self._post("%s/v1beta/models/%s:generateContent" % (self.base, self.model),
                          payload)
        for candidate in data.get("candidates") or []:
            for chunk in (candidate.get("content") or {}).get("parts") or []:
                inline = (chunk or {}).get("inlineData") or (chunk or {}).get("inline_data")
                if inline and inline.get("data"):
                    return base64.b64decode(inline["data"])
        raise TtsError("no inline audio in the TTS response")

    def _synth_interactions(self, text):
        content = {"type": "text", "text": text}
        if self.style:
            content["annotations"] = [{"type": "speech_metadata", "style": self.style}]
        payload = {
            "model": self.model,
            "input": [{"type": "user_input", "content": [content]}],
            "response_format": {"type": "audio"},
            "generation_config": {"speech_config": [{"voice": self.voice}]},
        }
        data = self._post("%s/v1beta/interactions" % self.base, payload)
        return self._extract_audio(data)

    @staticmethod
    def _extract_audio(data):
        for step in data.get("steps") or []:
            for content in (step or {}).get("content") or []:
                if (content or {}).get("type") == "audio" and content.get("data"):
                    return base64.b64decode(content["data"])

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "audio" and node.get("data"):
                    return node["data"]
                for value in node.values():
                    found = walk(value)
                    if found:
                        return found
            elif isinstance(node, list):
                for value in node:
                    found = walk(value)
                    if found:
                        return found
            return None

        found = walk(data)
        if not found:
            raise TtsError("no audio in the TTS response")
        return base64.b64decode(found)

    @staticmethod
    def _pcm(wav):
        if wav[:4] != b"RIFF":
            return wav
        index = wav.find(b"data", 12)
        return wav[index + 8:] if index > 0 else wav[44:]

    def _to_mp3(self, wav):
        import lameenc  # imported here so a missing wheel only disables voice replies
        pcm = self._pcm(wav)
        encoder = lameenc.Encoder()
        encoder.set_bit_rate(48)
        encoder.set_in_sample_rate(24000)
        encoder.set_channels(1)
        encoder.set_quality(2)
        return encoder.encode(pcm) + encoder.flush()


# ------------------------------------------------------------------------ bot
class Bot:
    def __init__(self, config, store, telegram, gemini, stt, tts=None):
        self.config = config
        self.store = store
        self.telegram = telegram
        self.gemini = gemini
        self.stt = stt
        self.tts = tts
        self.started_at = time.time()
        self.turns = 0
        self.last_turn = None
        self.peak_rss_mb = MemorySampler.current_kb() / 1024.0

    def handle_update(self, update):
        update_id = update.get("update_id")
        if update_id is not None and not self.store.mark_update(update_id):
            log.info("duplicate update %s ignored", update_id)
            return
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        sender = message.get("from") or {}
        if sender.get("is_bot"):
            return
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id is None:
            return
        if self.config.allowed_users and sender.get("id") not in self.config.allowed_users:
            log.warning("ignoring message from unauthorised user %s", sender.get("id"))
            return

        text = (message.get("text") or "").strip()
        voice = message.get("voice") or message.get("audio") or message.get("video_note")

        if text.startswith("/") and self._command(chat_id, text):
            return
        if voice:
            self._voice_turn(chat_id, voice)
        elif text:
            self._text_turn(chat_id, text)
        elif any(key in message for key in ("photo", "document", "video", "sticker")):
            self.telegram.send_message(chat_id, NOT_SUPPORTED)

    def _command(self, chat_id, text):
        command = text.split()[0].split("@")[0].lower()
        if command == "/start":
            self.telegram.send_message(chat_id, WELCOME)
        elif command == "/reset":
            self.store.clear(chat_id)
            self.telegram.send_message(chat_id, "مسحت الكلام اللي فات. نبدأ من جديد.")
        elif command == "/id":
            self.telegram.send_message(chat_id, "chat id: %s" % chat_id)
        elif command == "/health":
            self.telegram.send_message(chat_id, self.health_line())
        else:
            return False
        return True

    def _voice_turn(self, chat_id, voice):
        started = time.time()
        with MemorySampler() as sampler:
            try:
                self.telegram.send_typing(chat_id)
                size = voice.get("file_size") or 0
                if size and size > self.config.max_voice_mb * 1024 * 1024:
                    self.telegram.send_message(chat_id, TOO_BIG)
                    self._record(chat_id, "voice", None, started, sampler, False)
                    return
                if not self.stt.ready:
                    self.telegram.send_message(chat_id, "الفويس مش متظبط عندي دلوقتي. اكتبلي وأنا أرد.")
                    self._record(chat_id, "voice", None, started, sampler, False)
                    return
                audio = self.telegram.download(self.telegram.get_file(voice["file_id"]))
                log.info("voice note: %d bytes, %ss", len(audio), voice.get("duration"))
                if len(audio) > self.config.max_voice_mb * 1024 * 1024:
                    self.telegram.send_message(chat_id, TOO_BIG)
                    self._record(chat_id, "voice", None, started, sampler, False)
                    return
                mime = voice.get("mime_type") or "audio/ogg"
                transcript = self.stt.transcribe(audio, _filename_for(mime), mime)
                if not transcript:
                    self.telegram.send_message(chat_id, CANT_HEAR)
                    self._record(chat_id, "voice", None, started, sampler, False)
                    return
                log.debug("transcript text: %s", transcript)
                self._answer(chat_id, transcript, "voice", started, sampler)
            except SttError as error:
                log.error("transcription failed: %s", error)
                self.telegram.send_message(chat_id, CANT_HEAR)
                self._record(chat_id, "voice", None, started, sampler, False)
            except Exception:
                log.exception("voice turn failed")
                self.telegram.send_message(chat_id, APOLOGY)
                self._record(chat_id, "voice", None, started, sampler, False)

    def _text_turn(self, chat_id, text):
        started = time.time()
        with MemorySampler() as sampler:
            try:
                self._answer(chat_id, text, "text", started, sampler)
            except Exception:
                log.exception("text turn failed")
                self.telegram.send_message(chat_id, APOLOGY)
                self._record(chat_id, "text", None, started, sampler, False)

    def _answer(self, chat_id, user_text, kind, started, sampler):
        history = self.store.history(chat_id, self.config.history_turns,
                                     self.config.history_char_budget)
        self.telegram.send_typing(chat_id)
        model_used = None
        try:
            reply, model_used, _usage = self.gemini.reply(
                system_prompt(self.config.bot_timezone), history, user_text)
        except BlockedPrompt as error:
            log.warning("prompt blocked: %s", error)
            reply = BLOCKED
        except ModelError as error:
            log.error("model chain failed: %s", error)
            reply = APOLOGY
        delivered_voice = False
        if (kind == "voice" and self.tts is not None and self.tts.ready
                and self.config.tts_enabled and len(reply) <= self.config.tts_max_chars):
            try:
                audio = self.tts.synth(reply)
                self.telegram.send_voice(chat_id, audio, caption=reply)
                delivered_voice = True
            except Exception as error:
                log.warning("voice reply failed, sending text instead: %s", error)
        if not delivered_voice:
            self.telegram.send_message(chat_id, reply)
        self.store.add_message(chat_id, "user", user_text)
        if model_used:
            # Never feed an apology back to the model as if it had said it.
            self.store.add_message(chat_id, "model", reply)
        self._record(chat_id, kind, model_used, started, sampler, model_used is not None)

    def _record(self, chat_id, kind, model, started, sampler, ok):
        latency = int((time.time() - started) * 1000)
        self.turns += 1
        self.peak_rss_mb = max(self.peak_rss_mb, sampler.peak_mb)
        self.last_turn = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind,
                          "model": model, "latency_ms": latency,
                          "rss_peak_mb": sampler.peak_mb, "ok": ok}
        self.store.record_turn(chat_id, kind, model, latency, sampler.peak_mb, ok)
        log.info("turn done kind=%s model=%s latency_ms=%d rss_peak_mb=%.1f ok=%s",
                 kind, model, latency, sampler.peak_mb, ok)

    def health_line(self):
        return "شغال. RSS %s MB، ذاكرة قصوى %s MB، %d رد." % (
            round(MemorySampler.current_kb() / 1024.0, 1), round(self.peak_rss_mb, 1),
            self.turns)

    def metrics(self):
        rows, totals = self.store.turn_stats()
        return {
            "ok": True,
            "uptime_s": int(time.time() - self.started_at),
            "rss_mb": round(MemorySampler.current_kb() / 1024.0, 1),
            "rss_peak_mb": round(self.peak_rss_mb, 1),
            "turns": self.turns,
            "turns_total": totals[0],
            "latency_avg_ms": int(totals[1] or 0),
            "rss_peak_all_mb": round(totals[2] or 0, 1),
            "last_turn": self.last_turn,
            "recent": [{"at": time.strftime("%H:%M:%S", time.localtime(r[0])), "kind": r[1],
                        "model": r[2], "latency_ms": r[3], "rss_peak_mb": r[4],
                        "ok": bool(r[5])} for r in rows],
            "model_chain": self.config.models,
            "voice_ready": self.stt.ready,
            "tts": {"enabled": bool(self.tts and self.tts.ready and self.config.tts_enabled),
                    "model": self.config.tts_model, "voice": self.config.tts_voice},
            "allowed_users": sorted(self.config.allowed_users),
        }


# --------------------------------------------------------------------- server
MAX_BODY = 1_000_000


class App:
    def __init__(self, config):
        self.config = config
        self.store = Store(config.db_path)
        self.telegram = Telegram(config.telegram_token, config.telegram_api_base,
                                 timeout=config.request_timeout)
        self.gemini = Gemini(config.gemini_key, config.gemini_base, config.models,
                             max_output_tokens=config.max_output_tokens,
                             thinking_level=config.thinking_level,
                             timeout=config.request_timeout)
        self.stt = GroqStt(config.groq_key, config.groq_base, model=config.stt_model,
                           language=config.stt_language, timeout=config.request_timeout)
        self.tts = GeminiTts(config.gemini_key, config.gemini_base, config.tts_model,
                             config.tts_voice, config.tts_style,
                             timeout=config.request_timeout, api=config.tts_api)
        self.bot = Bot(config, self.store, self.telegram, self.gemini, self.stt, self.tts)
        self.queue = queue.Queue(maxsize=200)
        self.started = time.time()

    def enqueue(self, update):
        try:
            self.queue.put_nowait(update)
            return True
        except queue.Full:
            log.error("queue full, dropping update %s", update.get("update_id"))
            return False

    def worker(self):
        while True:
            update = self.queue.get()
            try:
                self.bot.handle_update(update)
            except Exception:
                log.exception("update failed")
            finally:
                self.queue.task_done()


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "sanad-bot/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/healthz", "/health", "/"):
                self._send(200, {"ok": True, "uptime_s": int(time.time() - app.started),
                                 "rss_mb": round(MemorySampler.current_kb() / 1024.0, 1),
                                 "queued": app.queue.qsize()})
            elif path == "/metrics":
                self._send(200, app.bot.metrics())
            else:
                self._send(404, {"ok": False, "error": "not found"})

        do_HEAD = do_GET

        def do_POST(self):
            # Read the body before deciding anything. An early return that leaves
            # the body in the socket desynchronises the next request on the same
            # keep-alive connection (the proxy then sees garbage as a method and
            # gets a 501), which showed up as intermittent 501s in production.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > MAX_BODY:
                self.close_connection = True
                self._send(413, {"ok": False, "error": "too large"})
                return
            body = self.rfile.read(length) if length > 0 else b""

            if self.path.split("?")[0] not in ("/webhook", "/tg"):
                self._send(404, {"ok": False, "error": "not found"})
                return
            secret = app.config.webhook_secret_effective
            if secret:
                sent = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                if not hmac.compare_digest(sent, secret):
                    log.warning("webhook call with wrong secret from %s", self.address_string())
                    self._send(403, {"ok": False, "error": "forbidden"})
                    return
            if not body:
                self._send(400, {"ok": False, "error": "empty body"})
                return
            try:
                update = json.loads(body.decode())
            except (ValueError, UnicodeDecodeError):
                self._send(400, {"ok": False, "error": "bad json"})
                return
            app.enqueue(update)
            self._send(200, {"ok": True})

    return Handler


def register_webhook(app):
    """Point this bot's webhook at this service. Idempotent; runs on every boot."""
    time.sleep(1)
    payload = {"url": app.config.public_url + "/webhook",
               "allowed_updates": ["message"],
               "drop_pending_updates": False,
               "max_connections": 10}
    if app.config.webhook_secret_effective:
        payload["secret_token"] = app.config.webhook_secret_effective
    try:
        log.info("webhook registered: %s (%s)", payload["url"],
                 app.telegram.call("setWebhook", payload, timeout=20))
    except Exception as error:
        log.error("could not register webhook: %s", error)


def keep_alive(url, minutes):
    """Touch the public health URL so the free instance does not spin down.

    Render decides on inbound traffic through its router, so a ping from inside
    the container does not count; it has to go out to the public hostname.
    """
    time.sleep(30)
    while True:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=20) as response:
                log.debug("keep-alive %s -> %s", url, response.status)
        except Exception as error:
            log.warning("keep-alive failed: %s", error)
        time.sleep(minutes * 60)


def main():
    config = Config()
    logging.basicConfig(level=getattr(logging, config.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stdout)
    gaps = config.missing()
    if gaps:
        log.error("missing required settings: %s", ", ".join(gaps))
        sys.exit(2)
    if config.allowed_users:
        log.info("allowlist: %s", ",".join(str(i) for i in sorted(config.allowed_users)))
    else:
        log.warning("no numeric allowlist found (TELEGRAM_ALLOWED_USERS / ALLOWED_USER_IDS): "
                    "the bot will answer any Telegram user who finds it")
    if config.allowed_usernames:
        log.warning("allowlist entries ignored (only numeric ids can be enforced): %s",
                    ",".join(config.allowed_usernames))
    if config.webhook_secret_note:
        log.warning(config.webhook_secret_note)
    log.info("webhook secret: %s",
             "from WEBHOOK_SECRET" if config.webhook_secret_given else "derived from the bot token")
    if not config.groq_key:
        log.warning("GROQ_API_KEY is empty: voice notes cannot be transcribed")
    if config.tts_enabled and config.gemini_key:
        log.info("voice replies: %s voice=%s style=%r", config.tts_model,
                 config.tts_voice, config.tts_style)
    else:
        log.info("voice replies: off (text only)")

    app = App(config)
    threading.Thread(target=app.worker, name="turn-worker", daemon=True).start()

    if config.public_url:
        threading.Thread(target=register_webhook, args=(app,), name="set-webhook",
                         daemon=True).start()
    if config.keepalive_url:
        threading.Thread(target=keep_alive, args=(config.keepalive_url,
                                                  max(config.keepalive_minutes, 1)),
                         name="keep-alive", daemon=True).start()
        log.info("keep-alive every %d min against %s", config.keepalive_minutes,
                 config.keepalive_url)

    server = ThreadingHTTPServer(("0.0.0.0", config.port), make_handler(app))
    server.daemon_threads = True
    log.info("listening on :%d models=%s voice_ready=%s rss_mb=%.1f", config.port,
             ",".join(config.models), bool(config.groq_key),
             MemorySampler.current_kb() / 1024.0)

    def shutdown(_signum, _frame):
        log.info("shutting down")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    server.serve_forever()


if __name__ == "__main__":
    main()
