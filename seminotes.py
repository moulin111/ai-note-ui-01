import time
import os
import shutil
import subprocess
import tempfile
import traceback
import secrets
import urllib.error
import urllib.request
from pathlib import Path
from datetime import datetime
import json
import re

from flask import Flask, has_request_context, jsonify, redirect, request, send_from_directory, session
from google import genai
from openai import OpenAI
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

try:
    from google.cloud import storage
except Exception:
    storage = None



BASE_DIR = Path(__file__).resolve().parent

def load_env_file(path: Path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_env_file(BASE_DIR / ".env")


def first_env(*names: str) -> str:
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return ""


def request_api_key(provider: str) -> str:
    header_names = {
        "openai": ("X-Seminotes-OpenAI-Key",),
        "gemini": ("X-Seminotes-Gemini-Key", "X-Seminotes-Google-Key"),
        "claude": ("X-Seminotes-Claude-Key", "X-Seminotes-Anthropic-Key"),
    }.get(provider, ())
    if has_request_context():
        for name in header_names:
            value = request.headers.get(name, "").strip()
            if value:
                return value
    if provider == "openai":
        return first_env("OPENAI_API_KEY")
    if provider == "gemini":
        return first_env("GOOGLE_API_KEY", "GEMINI_API_KEY")
    if provider == "claude":
        return first_env("ANTHROPIC_API_KEY")
    return ""

STATIC_DIR = BASE_DIR / "static"
UPLOAD_DIR = Path(tempfile.gettempdir()) / "seminotes_uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
PENDING_DIR = Path(os.getenv("SEMINOTES_PENDING_DIR", str(Path(tempfile.gettempdir()) / "seminotes_pending_chunks")))
PENDING_DIR.mkdir(exist_ok=True)
DEFAULT_LOG_DIR = Path(tempfile.gettempdir()) / "seminotes_logs" if os.getenv("K_SERVICE") else BASE_DIR / "logs"
LOG_DIR = Path(os.getenv("SEMINOTES_LOG_DIR", str(DEFAULT_LOG_DIR)))
LOG_DIR.mkdir(exist_ok=True)
ARCHIVE_DIR = Path(os.getenv("SEMINOTES_ARCHIVE_DIR", str(LOG_DIR / "archives")))
ARCHIVE_DIR.mkdir(exist_ok=True)
DICTIONARY_PATH = Path(os.getenv("SEMINOTES_DICTIONARY_PATH", str(LOG_DIR / "seminotes_dictionary.json")))
REFERENCE_CONTEXT_PATH = Path(os.getenv("SEMINOTES_REFERENCE_CONTEXT_PATH", str(LOG_DIR / "seminotes_reference_context.json")))
APP_VERSION = "seminotes-realtime-resume-clean-20260524"
APP_PASSWORD = os.getenv("SEMINOTES_PASSWORD", "")
LOG_BUCKET = os.getenv("SEMINOTES_LOG_BUCKET", "")
TRANSCRIBE_PROVIDER = os.getenv("TRANSCRIBE_PROVIDER", "openai").lower()
SUMMARY_PROVIDER = os.getenv("SUMMARY_PROVIDER", "openai").lower()
OPENAI_TRANSCRIBE_MODEL = os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-transcribe")
OPENAI_SUMMARY_MODEL = os.getenv("OPENAI_SUMMARY_MODEL", "gpt-5.4")
OPENAI_REFERENCE_EXTRACT_MODEL = os.getenv("OPENAI_REFERENCE_EXTRACT_MODEL", "gpt-5.4")
OPENAI_REALTIME_TRANSCRIBE_MODEL = os.getenv("OPENAI_REALTIME_TRANSCRIBE_MODEL", "gpt-realtime-whisper")
GEMINI_SUMMARY_MODEL = os.getenv("GEMINI_SUMMARY_MODEL", "gemini-3.5-flash")
ANTHROPIC_SUMMARY_MODEL = os.getenv("ANTHROPIC_SUMMARY_MODEL", "claude-sonnet-4-6")
ALLOW_GEMINI_FALLBACK = os.getenv("ALLOW_GEMINI_FALLBACK", "0").lower() in {"1", "true", "yes", "on"}

# Optional override for a Gemini model tuned for audio/transcribe tasks.
GEMINI_TRANSCRIBE_MODEL = os.getenv("GEMINI_TRANSCRIBE_MODEL", GEMINI_SUMMARY_MODEL)
KNOWN_FFMPEG = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages" / "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe" / "ffmpeg-8.1-full_build" / "bin" / "ffmpeg.exe"

MODEL_PRICING = [
    {"purpose": "B文字", "provider": "OpenAI", "model": "gpt-realtime-whisper", "input": "$0.0171 / 分", "output": "$0.000281 / 秒", "hourly": "約 $1.03 / 時間 + 出力少量", "note": "B Realtime用。OpenAI公式のRealtime transcription時間課金。"},
    {"purpose": "A文字", "provider": "OpenAI", "model": "gpt-4o-transcribe", "input": "$2.50 / 1M tok", "output": "$10.00 / 1M tok", "hourly": "約 $0.36 / 時間", "note": "音声トークン課金。1時間目安は従来の分課金相当で概算。"},
    {"purpose": "A文字", "provider": "OpenAI", "model": "whisper-1", "input": "-", "output": "-", "hourly": "約 $0.36 / 時間", "note": "従来Whisper。$0.006/分換算。"},
    {"purpose": "要約/翻訳", "provider": "OpenAI", "model": "gpt-5.5-pro", "input": "$30.00 / 1M tok", "output": "$180.00 / 1M tok", "hourly": "文章量次第", "note": "高精度。長文は $60/$270。"},
    {"purpose": "要約/翻訳", "provider": "OpenAI", "model": "gpt-5.5", "input": "$5.00 / 1M tok", "output": "$30.00 / 1M tok", "hourly": "文章量次第", "note": "長文は $10/$45。"},
    {"purpose": "要約/翻訳", "provider": "OpenAI", "model": "gpt-5.4-pro", "input": "$30.00 / 1M tok", "output": "$180.00 / 1M tok", "hourly": "文章量次第", "note": "高精度。長文は $60/$270。"},
    {"purpose": "要約/翻訳", "provider": "OpenAI", "model": "gpt-5.4", "input": "$2.50 / 1M tok", "output": "$15.00 / 1M tok", "hourly": "文章量次第", "note": "長文は $5/$22.50。"},
    {"purpose": "文字/要約/翻訳", "provider": "Gemini", "model": "gemini-3.5-flash", "input": "$1.50 / 1M tok", "output": "$9.00 / 1M tok", "hourly": "音声入力 約 $0.17 / 時間 + 出力", "note": "Gemini 3.5 Flash 標準料金。1時間目安は32 audio tok/秒換算の概算。"},
    {"purpose": "文字/要約/翻訳", "provider": "Gemini", "model": "gemini-3.1-pro-preview", "input": "$2.00 / 1M tok (<=200k tok)、$4.00 / 1M tok (>200k tok)", "output": "$12.00 / 1M tok (<=200k tok)、$18.00 / 1M tok (>200k tok)", "hourly": "音声入力 約 $0.23 / 時間 + 出力", "note": "Gemini 3.1 Pro。API ID は preview。1時間目安は32 audio tok/秒換算の概算。"},
    {"purpose": "文字/要約/翻訳", "provider": "Gemini", "model": "gemini-3-flash-preview", "input": "$0.50 / 1M tok（テキスト等） $1.00 / 1M tok（音声）", "output": "$3.00 / 1M tok", "hourly": "音声入力 約 $0.12 / 時間 + 出力", "note": "Gemini 3 Flash Preview。"},
    {"purpose": "文字/要約/翻訳", "provider": "Gemini", "model": "gemini-2.5-flash", "input": "$0.30 / 1M tok（テキスト等） $1.00 / 1M tok（音声）", "output": "$2.50 / 1M tok", "hourly": "音声入力 約 $0.12 / 時間 + 出力", "note": "Gemini 2.5 Flash。"},
    {"purpose": "文字/要約/翻訳", "provider": "Gemini", "model": "gemini-2.5-pro", "input": "$1.25 / 1M tok", "output": "$10.00 / 1M tok", "hourly": "音声入力 約 $0.14 / 時間 + 出力", "note": "20万tok以下。1時間目安は32 audio tok/秒換算の概算。"},
    {"purpose": "要約/翻訳", "provider": "Claude", "model": "claude-fable-5", "input": "$10 / 1M tok", "output": "$50 / 1M tok", "hourly": "文章量次第", "note": "最上位。アカウントで未開放なら失敗します。"},
    {"purpose": "要約/翻訳", "provider": "Claude", "model": "claude-opus-4-8", "input": "$5 / 1M tok", "output": "$25 / 1M tok", "hourly": "文章量次第", "note": "現行Opus。"},
    {"purpose": "要約/翻訳", "provider": "Claude", "model": "claude-sonnet-4-6", "input": "$3 / 1M tok", "output": "$15 / 1M tok", "hourly": "文章量次第", "note": "現行Sonnet。"},
]
PRICING_SOURCES = [
    "https://openai.com/api/pricing/",
    "https://ai.google.dev/gemini-api/docs/pricing",
    "https://platform.claude.com/docs/en/about-claude/pricing",
]

DEFAULT_DICTIONARY = [
    {"canonical": "動機付け", "variants": ["同期付け"], "note": "motivational context"},
    {"canonical": "動機付け面接", "variants": ["同月面接"], "note": "motivational interviewing"},
    {"canonical": "ロジャーズ", "variants": ["コジャーズ"], "note": "Carl Rogers"},
    {"canonical": "クライアント中心療法の提唱者", "variants": ["クライアント 中心 で よく の 提唱 者"], "note": "Rogers context"},
    {"canonical": "知覚の世界", "variants": ["知的な 近くの世界"], "note": "Rogers empathy definition"},
    {"canonical": "変化の十分条件", "variants": ["「不明」の十分条件"], "note": "therapy relationship context"},
    {"canonical": "ありません", "variants": ["ありまません"], "note": "typo"},
    {"canonical": "模擬事例", "variants": ["お気事例"], "note": "case video context"},
]

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="")
app.secret_key = os.getenv("SEMINOTES_SECRET_KEY", secrets.token_hex(32))
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024


LOGIN_HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Semi-notes login</title>
  <link rel="icon" href="/favicon.ico?v=20260512-1" sizes="any" />
  <link rel="shortcut icon" href="/favicon.ico?v=20260512-1" />
  <link rel="icon" type="image/png" sizes="64x64" href="/seminotes_favicon_64.png?v=20260512-1" />
  <link rel="apple-touch-icon" sizes="180x180" href="/seminotes_apple_180.png?v=20260512-1" />
  <style>
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #0f172a; color: #e5e7eb; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
    form { width: min(360px, calc(100vw - 32px)); display: grid; gap: 14px; }
    h1 { margin: 0; font-size: 1.4rem; }
    input, button { height: 44px; border-radius: 10px; border: 1px solid #334155; padding: 0 12px; font-size: 1rem; box-sizing: border-box; }
    input { background: #111827; color: #e5e7eb; }
    button { background: #2563eb; color: white; font-weight: 700; }
    p { margin: 0; color: #fca5a5; min-height: 1.4em; }
  </style>
</head>
<body>
  <form method="post" action="/login">
    <h1>Semi-notes</h1>
    <input name="password" type="password" autocomplete="current-password" placeholder="パスワード" autofocus />
    <button type="submit">開く</button>
    <p>__ERROR__</p>
  </form>
</body>
</html>"""


@app.before_request
def require_login():
    if not APP_PASSWORD:
        return None
    if request.path in {"/health", "/login", "/favicon.ico", "/seminotes_favicon_64.png", "/seminotes_apple_180.png", "/seminotes_icon_01.png"}:
        return None
    if session.get("authenticated"):
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "ログインが必要です。"}), 401
    return redirect("/login")


@app.after_request
def add_local_dev_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Seminotes-OpenAI-Key, X-Seminotes-Gemini-Key, X-Seminotes-Google-Key, X-Seminotes-Claude-Key, X-Seminotes-Anthropic-Key"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    if request.path == "/" or request.path.startswith("/static/") or request.path in {"/favicon.ico", "/seminotes_favicon_64.png", "/seminotes_apple_180.png", "/seminotes_icon_01.png"}:
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.errorhandler(HTTPException)
def handle_http_exception(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": error.description or error.name}), error.code
    return error


@app.errorhandler(Exception)
def handle_exception(error):
    if request.path.startswith("/api/"):
        return jsonify(api_error_payload(error, 500)), 500
    raise error


def get_client() -> genai.Client:
    api_key = request_api_key("gemini")
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY または GEMINI_API_KEY が未設定です。")
    return genai.Client(api_key=api_key)


def get_openai_client() -> OpenAI:
    api_key = request_api_key("openai")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY が未設定です。")
    return OpenAI(api_key=api_key)


def is_transient_gemini_error(error: Exception) -> bool:
    message = str(error)
    return any(token in message for token in ("429", "503", "UNAVAILABLE", "temporar", "temporary", "high demand", "rate limit", "rate_limit", "overloaded", "timeout"))


def classify_api_error(error: Exception | str, status: int | None = None) -> dict:
    message = str(error or "")
    lower = message.lower()
    provider = "API"
    if "openai" in lower or "responses" in lower or "realtime" in lower:
        provider = "OpenAI API"
    elif "gemini" in lower or "google" in lower or "resource_exhausted" in lower:
        provider = "Gemini API"
    elif "anthropic" in lower or "claude" in lower or "x-api-key" in lower:
        provider = "Claude API"

    billing_tokens = (
        "insufficient_quota",
        "quota_exceeded",
        "exceeded your current quota",
        "billing",
        "payment",
        "credit",
        "credits",
        "credit_balance",
        "credit balance",
        "hard limit",
        "usage limit",
        "resource_exhausted",
        "quota",
    )
    auth_tokens = (
        "invalid_api_key",
        "incorrect api key",
        "authentication_error",
        "unauthorized",
        "permission_denied",
        "permission denied",
        "api key",
        "api_key",
    )
    rate_tokens = (
        "rate limit",
        "rate_limit",
        "too many requests",
        "429",
    )

    if any(token in lower for token in billing_tokens) or status == 402:
        return {
            "error_type": "billing_or_quota",
            "message": f"{provider}の課金切れ、残高不足、または利用上限超過で停止しました。APIの請求設定・残高・利用上限を確認してください。",
            "retryable": False,
        }
    if any(token in lower for token in auth_tokens) or status in {401, 403}:
        api_key_subject = "APIキー" if provider == "API" else f"{provider}のAPIキー"
        return {
            "error_type": "api_key",
            "message": f"{api_key_subject}が無効、未設定、または権限不足です。設定のAPIキーを確認してください。",
            "retryable": False,
        }
    if any(token in lower for token in rate_tokens) or status == 429:
        return {
            "error_type": "rate_limit",
            "message": f"{provider}のレート制限で一時停止しました。少し待ってから再試行してください。",
            "retryable": True,
        }
    if any(token in lower for token in ("503", "unavailable", "overloaded", "high demand", "timeout", "temporar")):
        return {
            "error_type": "temporary",
            "message": f"{provider}が一時的に混雑または利用不能です。少し待ってから再試行してください。",
            "retryable": True,
        }
    return {"error_type": "unknown", "message": message, "retryable": False}


def api_error_payload(error: Exception | str, status: int | None = None, retryable: bool | None = None) -> dict:
    classified = classify_api_error(error, status)
    payload = {
        "error": classified["message"],
        "error_type": classified["error_type"],
        "retryable": classified["retryable"] if retryable is None else bool(retryable),
    }
    detail = str(error or "").strip()
    if detail and detail != payload["error"]:
        payload["detail"] = detail[:1000]
    return payload


def api_error_status(error: Exception | str, default: int = 500) -> int:
    error_type = classify_api_error(error).get("error_type")
    if error_type == "billing_or_quota":
        return 402
    if error_type == "api_key":
        return 401
    if error_type in {"rate_limit", "temporary"}:
        return 503
    if is_transient_gemini_error(Exception(str(error))):
        return 503
    return default


def generate_content_with_retry(client: genai.Client, **kwargs):
    delays = [2, 5, 10]
    last_error = None
    for attempt in range(len(delays) + 1):
        try:
            return client.models.generate_content(**kwargs)
        except Exception as e:
            last_error = e
            if attempt >= len(delays) or not is_transient_gemini_error(e):
                raise
            time.sleep(delays[attempt])
    raise last_error


def generate_openai_text(prompt: str, model: str | None = None) -> str:
    client = get_openai_client()
    response = client.responses.create(
        model=model or OPENAI_SUMMARY_MODEL,
        input=prompt,
    )
    return (response.output_text or "").strip()


def generate_claude_text(prompt: str, model: str | None = None) -> str:
    api_key = request_api_key("claude")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY が未設定です。")

    payload = {
        "model": model or ANTHROPIC_SUMMARY_MODEL,
        "max_tokens": 4000,
        "messages": [{"role": "user", "content": prompt}],
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        payload = api_error_payload(raw or str(e), e.code)
        raise RuntimeError(payload["error"]) from e

    parts = []
    for item in data.get("content") or []:
        if item.get("type") == "text":
            parts.append(item.get("text") or "")
    return "\n".join(parts).strip()


def clean_model_text(value: str) -> str:
    text = (value or "").strip()
    text = re.sub(r"^```(?:json|text)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"__(.*?)__", r"\1", text)
    cleaned_lines = []
    for line in text.splitlines():
        current = re.sub(r"^\s{0,3}#{1,6}\s*", "", line).rstrip()
        current = re.sub(r"^\s*>\s*", "", current)
        current = re.sub(r"^\s*[-*]\s+", "・", current)
        current = re.sub(r"^\s*\d+[.)]\s+", "・", current)
        cleaned_lines.append(current)
    text = "\n".join(cleaned_lines).strip()
    if "THOUGHT" in text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        comma_lines = [line for line in lines if "、" in line and not line.upper().startswith("THOUGHT")]
        bullet_lines = [line for line in lines if line.startswith("・")]
        if comma_lines:
            return comma_lines[-1].strip()
        if bullet_lines:
            return "\n".join(bullet_lines).strip()
    return text.strip()


def unescape_model_string(value: str) -> str:
    return (value or "").replace(r"\n", "\n").replace(r"\"", "\"").strip()


def parse_lenient_summary_fields(text: str) -> dict:
    fields = {}
    patterns = {
        "summary": r'"summary"\s*:\s*"(.*?)"\s*,\s*"keypoints"\s*:',
        "keypoints": r'"keypoints"\s*:\s*"(.*?)"\s*,\s*"keywords"\s*:',
        "keywords": r'"keywords"\s*:\s*"(.*?)"\s*\}',
    }
    for name, pattern in patterns.items():
        match = re.search(pattern, text, flags=re.DOTALL)
        if match:
            fields[name] = unescape_model_string(match.group(1))
    return fields


def parse_json_object(raw: str) -> dict:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json|text)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if match:
            block = match.group(0)
            try:
                return json.loads(block)
            except json.JSONDecodeError:
                fields = parse_lenient_summary_fields(block)
                if fields:
                    return fields
    fields = parse_lenient_summary_fields(text)
    return fields if fields else {}


def normalize_audio_language(value: str | None) -> str:
    return "en" if (value or "").lower().startswith("en") else "ja"


def dictionary_blob_name() -> str:
    return "seminotes-dictionary.json"


def reference_context_blob_name() -> str:
    return "seminotes-reference-context.json"


def normalize_dictionary_entries(entries) -> list[dict]:
    normalized = []
    if not isinstance(entries, list):
        return normalized
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        canonical = str(entry.get("canonical") or "").strip()
        if not canonical:
            continue
        variants = []
        for variant in entry.get("variants") or []:
            clean_variant = str(variant or "").strip()
            if clean_variant and clean_variant != canonical and clean_variant not in variants:
                variants.append(clean_variant)
        normalized.append(
            {
                "canonical": canonical,
                "variants": variants,
                "note": str(entry.get("note") or "").strip(),
            }
        )
    return normalized


def load_dictionary_entries() -> list[dict]:
    if DICTIONARY_PATH.exists():
        try:
            entries = json.loads(DICTIONARY_PATH.read_text(encoding="utf-8"))
            normalized = normalize_dictionary_entries(entries)
            if normalized:
                return normalized
        except Exception:
            pass

    if LOG_BUCKET and storage is not None:
        try:
            blob = storage.Client().bucket(LOG_BUCKET).blob(dictionary_blob_name())
            if blob.exists():
                text = blob.download_as_text(encoding="utf-8")
                DICTIONARY_PATH.parent.mkdir(exist_ok=True)
                DICTIONARY_PATH.write_text(text, encoding="utf-8")
                normalized = normalize_dictionary_entries(json.loads(text))
                if normalized:
                    return normalized
        except Exception:
            pass

    entries = normalize_dictionary_entries(DEFAULT_DICTIONARY)
    save_dictionary_entries(entries, upload=False)
    return entries


def save_dictionary_entries(entries: list[dict], upload: bool = True) -> list[dict]:
    normalized = normalize_dictionary_entries(entries)
    DICTIONARY_PATH.parent.mkdir(exist_ok=True)
    text = json.dumps(normalized, ensure_ascii=False, indent=2)
    DICTIONARY_PATH.write_text(text, encoding="utf-8")
    if upload and LOG_BUCKET and storage is not None:
        storage.Client().bucket(LOG_BUCKET).blob(dictionary_blob_name()).upload_from_string(
            text,
            content_type="application/json; charset=utf-8",
        )
    return normalized


def dictionary_rules(entries: list[dict]) -> list[dict]:
    rules = []
    for entry in entries:
        canonical = str(entry.get("canonical") or "").strip()
        note = str(entry.get("note") or "").strip()
        for variant in entry.get("variants") or []:
            clean_variant = str(variant or "").strip()
            if clean_variant and clean_variant != canonical:
                rules.append({"from": clean_variant, "to": canonical, "note": note})
    return sorted(rules, key=lambda item: len(item["from"]), reverse=True)


def normalize_reference_context(data) -> dict:
    if not isinstance(data, dict):
        data = {}
    profile_id = str(data.get("id") or "").strip()
    title = str(data.get("title") or "").strip()
    description = str(data.get("description") or "").strip()
    source_text = str(data.get("source_text") or "").strip()
    enabled = data.get("enabled")
    terms = []
    for term in data.get("terms") or []:
        clean_term = str(term or "").strip()
        if clean_term and clean_term not in terms:
            terms.append(clean_term)
    dictionary_candidates = normalize_dictionary_entries(data.get("dictionary_candidates") or [])
    if not profile_id:
        seed = title or datetime.now().strftime("%Y%m%d%H%M%S")
        profile_id = safe_log_name(seed)[:80] or datetime.now().strftime("%Y%m%d%H%M%S")
    return {
        "id": profile_id,
        "enabled": True if enabled is None else bool(enabled),
        "title": title,
        "description": description,
        "terms": terms[:1000],
        "dictionary_candidates": dictionary_candidates[:600],
        "source_text": source_text[:120000],
        "updated_at": str(data.get("updated_at") or "").strip(),
    }


def normalize_reference_store(data) -> dict:
    if not isinstance(data, dict):
        data = {}
    raw_profiles = data.get("profiles")
    if isinstance(raw_profiles, list):
        profiles = [normalize_reference_context(item) for item in raw_profiles if isinstance(item, dict)]
        profiles = [item for item in profiles if item.get("title") or item.get("description") or item.get("terms") or item.get("source_text")]
        active_id = str(data.get("active_id") or "").strip()
    else:
        profile = normalize_reference_context(data)
        profiles = [profile] if (profile.get("title") or profile.get("description") or profile.get("terms") or profile.get("source_text")) else []
        active_id = profile.get("id", "")
    seen = set()
    unique_profiles = []
    for profile in profiles:
        profile_id = profile.get("id") or safe_log_name(profile.get("title") or datetime.now().isoformat())
        base_id = profile_id
        index = 2
        while profile_id in seen:
            profile_id = f"{base_id}-{index}"
            index += 1
        profile["id"] = profile_id
        seen.add(profile_id)
        unique_profiles.append(profile)
    if not active_id and unique_profiles:
        active_id = unique_profiles[0]["id"]
    if active_id not in seen and unique_profiles:
        active_id = unique_profiles[0]["id"]
    return {
        "active_id": active_id,
        "profiles": unique_profiles[:100],
        "updated_at": str(data.get("updated_at") or "").strip(),
    }


def active_reference_context(store: dict | None = None) -> dict:
    normalized = normalize_reference_store(store or load_reference_context_store())
    active_id = normalized.get("active_id")
    for profile in normalized.get("profiles") or []:
        if profile.get("id") == active_id:
            return profile
    return normalize_reference_context({"enabled": False})


def load_reference_context_store() -> dict:
    if REFERENCE_CONTEXT_PATH.exists():
        try:
            return normalize_reference_store(json.loads(REFERENCE_CONTEXT_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass

    if LOG_BUCKET and storage is not None:
        try:
            blob = storage.Client().bucket(LOG_BUCKET).blob(reference_context_blob_name())
            if blob.exists():
                text = blob.download_as_text(encoding="utf-8")
                REFERENCE_CONTEXT_PATH.parent.mkdir(exist_ok=True)
                REFERENCE_CONTEXT_PATH.write_text(text, encoding="utf-8")
                return normalize_reference_store(json.loads(text))
        except Exception:
            pass

    return normalize_reference_store({"profiles": [], "active_id": ""})


def save_reference_context_store(data: dict, upload: bool = True) -> dict:
    normalized = normalize_reference_store(data)
    normalized["updated_at"] = datetime.now().isoformat(timespec="seconds")
    REFERENCE_CONTEXT_PATH.parent.mkdir(exist_ok=True)
    text = json.dumps(normalized, ensure_ascii=False, indent=2)
    REFERENCE_CONTEXT_PATH.write_text(text, encoding="utf-8")
    if upload and LOG_BUCKET and storage is not None:
        storage.Client().bucket(LOG_BUCKET).blob(reference_context_blob_name()).upload_from_string(
            text,
            content_type="application/json; charset=utf-8",
        )
    return normalized


def load_reference_context() -> dict:
    return active_reference_context()


def save_reference_context(data: dict, upload: bool = True) -> dict:
    store = load_reference_context_store()
    profile = normalize_reference_context(data)
    profiles = []
    replaced = False
    for existing in store.get("profiles") or []:
        if existing.get("id") == profile.get("id"):
            profiles.append(profile)
            replaced = True
        else:
            profiles.append(existing)
    if not replaced:
        profiles.append(profile)
    saved = save_reference_context_store({"active_id": profile["id"], "profiles": profiles}, upload=upload)
    return active_reference_context(saved)


def reference_context_prompt(max_terms: int = 400, max_candidates: int = 220, max_description_chars: int = 3000) -> str:
    ctx = load_reference_context()
    if not ctx.get("enabled"):
        return ""
    parts = []
    title = ctx.get("title")
    description = ctx.get("description")
    terms = ctx.get("terms") or []
    candidates = ctx.get("dictionary_candidates") or []
    if title:
        parts.append(f"参照資料名: {title}")
    if description:
        parts.append(f"文脈: {description[:max_description_chars]}")
    if terms:
        parts.append("専門語候補: " + "、".join(terms[:max_terms]))
    candidate_lines = []
    for item in candidates[:max_candidates]:
        canonical = item.get("canonical", "")
        variants = " / ".join(item.get("variants") or [])
        if canonical and variants:
            candidate_lines.append(f"{variants} => {canonical}")
    if candidate_lines:
        parts.append("誤認識候補: " + "、".join(candidate_lines))
    if not parts:
        return ""
    return "\n".join(parts)


def build_transcription_context_instructions() -> str:
    context = reference_context_prompt()
    if not context:
        return ""
    return f"""

参照資料:
{context}

参照資料の使い方:
・この音声の話題、専門語、表記ゆれの判断にだけ使う
・音声にない内容は追加しない
・専門語が聞こえる場合は、参照資料の表記を優先する
・確信が低い箇所は無理に補完せず（不明）とする
""".strip()


def merge_dictionary_entries(existing: list[dict], additions: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for item in normalize_dictionary_entries(existing) + normalize_dictionary_entries(additions):
        canonical = item["canonical"]
        current = merged.setdefault(canonical, {"canonical": canonical, "variants": [], "note": item.get("note", "")})
        if item.get("note") and not current.get("note"):
            current["note"] = item.get("note", "")
        for variant in item.get("variants") or []:
            if variant != canonical and variant not in current["variants"]:
                current["variants"].append(variant)
    return list(merged.values())


def apply_dictionary_corrections(text: str, entries: list[dict] | None = None) -> tuple[str, list[dict]]:
    updated = text or ""
    changes = []
    for rule in dictionary_rules(entries or load_dictionary_entries()):
        before = rule["from"]
        after = rule["to"]
        count = updated.count(before)
        if count <= 0:
            continue
        updated = updated.replace(before, after)
        changes.append({"from": before, "to": after, "count": count, "note": rule.get("note", "")})
    return updated, changes


def transcribe_with_openai(audio_path: Path, speaker_separation: bool = False, model: str | None = None, audio_language: str = "ja") -> str:
    client = get_openai_client()
    language = normalize_audio_language(audio_language)
    language_name = "英語" if language == "en" else "日本語"
    prompt = (
        f"{language_name}のニュース、講義、会話をできるだけ正確に文字起こししてください。"
        "勝手な要約や補完はせず、聞き取れない箇所は（不明）としてください。"
        "固有名詞や数字は、確信が低い場合に無理に別語へ置き換えないでください。"
    )
    context_instructions = build_transcription_context_instructions()
    if context_instructions:
        prompt += "\n" + context_instructions
    if speaker_separation:
        prompt += "可能な範囲で話者の交代を推定し、「話者1:」「話者2:」のように行頭へ付けてください。"

    with audio_path.open("rb") as audio_file:
        result = client.audio.transcriptions.create(
            model=model or OPENAI_TRANSCRIBE_MODEL,
            file=audio_file,
            language=language,
            prompt=prompt,
        )
    return (getattr(result, "text", "") or "").strip()


def transcribe_with_gemini(audio_path: Path, speaker_separation: bool = False, model: str | None = None, audio_language: str = "ja") -> str:
    client = get_client()
    language = normalize_audio_language(audio_language)
    language_name = "英語" if language == "en" else "日本語"
    uploaded_file = client.files.upload(file=str(audio_path))

    for _ in range(20):
        current = client.files.get(name=uploaded_file.name)
        state_name = getattr(current.state, "name", str(current.state))
        if state_name == "ACTIVE":
            uploaded_file = current
            break
        if state_name == "FAILED":
            raise RuntimeError("アップロード音声の処理に失敗しました。")
        time.sleep(1)
    else:
        raise RuntimeError("音声ファイルの準備が完了しませんでした。しばらくして再試行してください。")

    speaker_rule = (
        "・可能な範囲で話者の交代を推定し、「話者1:」「話者2:」のように行頭へ付ける\n"
        "・同一人物だと判断できる発話は同じ話者番号を使う\n"
        "・判断できない場合は無理に分けず、「話者不明:」を使う"
        if speaker_separation
        else "・話者ラベルは付けない"
    )

    prompt = f"""
以下の音声を{language_name}でできるだけ自然に文字起こししてください。

条件:
{speaker_rule}
・勝手な要約はしない
・聞き取れない箇所は（不明）とする
・プレーンテキストのみ返す
{build_transcription_context_instructions()}
""".strip()

    response = generate_content_with_retry(
        client,
        model=model or GEMINI_TRANSCRIBE_MODEL,
        contents=[prompt, uploaded_file],
    )
    return (response.text or "").strip()


def build_context_block(context: str | None) -> str:
    clean = (context or "").strip()
    reference = reference_context_prompt(max_terms=500, max_candidates=300, max_description_chars=4000)
    if reference:
        clean = (clean + "\n\n" + reference).strip()
    if not clean:
        return ""
    return f"""
状況説明:
{clean}

使い方:
・状況説明は話題や固有名詞の解釈補助として使う
・ただし本文にない具体的事実は追加しない
・誤認識らしい語は、状況説明を参考に自然な候補が明らかな場合だけ慎重に補正する
""".strip()


def extract_reference_terms(source_text: str, provider: str | None = None, model: str | None = None) -> dict:
    text = (source_text or "").strip()
    if not text:
        raise ValueError("参照資料が空です。")
    sample = text[:45000]
    prompt = f"""
以下は専門セミナーの文字起こしまたは資料です。
次回以降の音声認識精度を上げるために、専門語リストと誤認識辞書候補を抽出してください。

条件:
・本文に出てくる、または本文から強く推定できる専門語だけを選ぶ
・一般語は避ける
・誤認識候補は、本文中で明らかに崩れていそうな語から、正しい専門語がかなり明確な場合だけ作る
・確信が低い候補は含めない
・JSONのみ返す

JSON形式:
{{
  "description": "この資料の文脈を1-3文で説明",
  "terms": ["専門語1", "専門語2"],
  "dictionary_candidates": [
    {{"canonical": "正しい語", "variants": ["誤認識1", "誤認識2"], "note": "短い根拠"}}
  ]
}}

資料:
{sample}
""".strip()
    selected_provider = (provider or "openai").lower()
    if selected_provider == "gemini":
        client = get_client()
        response = generate_content_with_retry(client, model=model or GEMINI_SUMMARY_MODEL, contents=prompt)
        raw = response.text or ""
    elif selected_provider == "claude":
        raw = generate_claude_text(prompt, model)
    else:
        raw = generate_openai_text(prompt, model or OPENAI_REFERENCE_EXTRACT_MODEL)
    parsed = parse_json_response(raw)
    return {
        "description": str(parsed.get("description") or "").strip(),
        "terms": [
            str(term or "").strip()
            for term in (parsed.get("terms") or [])
            if str(term or "").strip()
        ][:1000],
        "dictionary_candidates": normalize_dictionary_entries(parsed.get("dictionary_candidates") or []),
    }


def summarize_with_openai(text: str, model: str | None = None, context: str | None = None) -> dict:
    context_block = build_context_block(context)
    prompt = f"""
以下の日本語テキストから、後で確認するための要約・重要ポイント・キーワードを作成してください。
入力は音声文字起こしです。日本語または英語の可能性があります。誤認識、聞き取り不明、固有名詞の崩れ、字幕や雑音の混入があり得ます。

条件:
・summary、keypoints、keywords は日本語で作成する
・入力に書かれている内容だけを根拠にする
・意味が不自然な語句、固有名詞、人物名、作品名は断定せず「聞き取り不明」「誤認識の可能性」として扱う
・明確でない因果関係や意図を推測で補わない
・短い雑談、音声の切れ端、ニュース、アニメやテレビ音声などは、無理にセミナー風に膨らませない
・短い入力や断片的な入力は短くまとめ、内容量が多い場合だけ詳しくまとめる
・文数や長さに上限は設けないが、入力より大幅に長くなる推測説明は禁止
・summary は全体像、結論、話題の流れを短く把握するためのものにする
・summary は細かい論点列挙やキーワード羅列を避け、重要ノートと同じ内容にならないようにする
・summary は文章でも「・」の箇条書きでもよいが、重複を避けて短めにする
・keypoints は後で編集できるノート素材にする
・keypoints は、単なる抜き出しではなく、話題のまとまりごとに短いキャプション見出しを付ける
・keypoints の本文は各行「・」で始め、具体例、手順、注意点、論点、補足を本文根拠の範囲で残す
・Markdown記法は禁止。「#」「##」「###」「**」「- 」は使わない。箇条書きは「・」を使う
・キーワードは日本語中心で「、」区切りの1行にする。固有名詞や専門用語は原語を残してよい
・出力は必ずJSONのみ。前置き、Markdown、コードフェンスは付けない
{context_block}

JSON形式:
{{
  "summary": "要約本文。誤認識が疑われる箇所はその旨を書く。",
  "keypoints": "見出し\n・重要ポイント1\n・重要ポイント2",
  "keywords": "キーワード1、キーワード2"
}}

テキスト:
{text}
""".strip()
    raw = generate_openai_text(prompt, model)
    data = parse_json_object(raw)

    return {
        "summary": clean_model_text(str(data.get("summary") or raw)),
        "keypoints": clean_model_text(str(data.get("keypoints") or "")),
        "keywords": clean_model_text(str(data.get("keywords") or "")),
    }


def summarize_with_gemini(text: str, model: str | None = None, context: str | None = None) -> dict:
    client = get_client()
    context_block = build_context_block(context)

    summary_prompt = f"""
以下の文字起こしテキストを、後で全体像を短く確認するために日本語で要約してください。
テキストは日本語または英語の可能性があります。

条件:
・出力は日本語にする
・入力に書かれている内容だけを根拠にする
・誤認識が疑われる語句は断定せず、その旨を書く
・全体像、結論、話題の流れを優先する
・細かい論点列挙やキーワード羅列は避ける
・重要ノートと同じ内容にならないように、重複を避けて短めにする
・入力より大幅に長くなる推測説明は禁止
・プレーンテキストのみで書く
・要約は文章でも「・」の箇条書きでもよい
・Markdown記法は禁止。「#」「##」「###」「**」「- 」は使わない。箇条書きは「・」を使う
・見出しを付ける場合も、記号なしの普通の行にする
{context_block}

{text}
""".strip()

    keypoints_prompt = f"""
以下の文字起こしテキストから、後で読み返せる日本語の重要ノートを作成してください。
テキストは日本語または英語の可能性があります。

条件:
・出力は日本語にする
・要約ではなく、後で編集できるノート素材として作る
・話題のまとまりごとに短いキャプション見出しを付ける
・見出し以外の本文行は「・」で始める
・具体例、手順、注意点、論点、補足を本文根拠の範囲で残す
・全体の流れの説明だけで終わらせず、後で使える具体事項を残す
・Markdown記法は禁止。「#」「##」「###」「**」「- 」は使わない
・項目数や長さに上限は設けない
・内容の重複は禁止
・重要度の高い順に並べる
・不要な一般論は省く
{context_block}

{text}
""".strip()

    keywords_prompt = f"""
以下の文字起こしテキストから、重要なキーワードを日本語中心で抽出してください。
テキストは日本語または英語の可能性があります。

条件:
・出力は日本語中心にする。固有名詞や専門用語は原語を残してよい
・名詞中心
・個数に上限は設けない
・重複禁止
・重要度順
・説明文は禁止
{context_block}

出力形式:
キーワードを「、」区切りで1行で出力

{text}
""".strip()

    summary_res = generate_content_with_retry(
        client,
        model=model or GEMINI_SUMMARY_MODEL,
        contents=summary_prompt,
    )
    keypoints_res = generate_content_with_retry(
        client,
        model=model or GEMINI_SUMMARY_MODEL,
        contents=keypoints_prompt,
    )
    keywords_res = generate_content_with_retry(
        client,
        model=model or GEMINI_SUMMARY_MODEL,
        contents=keywords_prompt,
    )

    return {
        "summary": clean_model_text(summary_res.text or ""),
        "keypoints": clean_model_text(keypoints_res.text or ""),
        "keywords": clean_model_text(keywords_res.text or ""),
    }


def summarize_with_claude(text: str, model: str | None = None, context: str | None = None) -> dict:
    context_block = build_context_block(context)
    prompt = f"""以下の文字起こし済みテキストを、内容を補完せずに日本語で整理してください。
テキストは日本語または英語の可能性があります。

条件:
・summary、keypoints、keywords は日本語で作成する
・入力に書かれている内容だけを根拠にする
・誤認識が疑われる語句は断定せず、その旨を書く
・summary は全体像、結論、話題の流れを短く把握するためのものにする
・summary は細かい論点列挙やキーワード羅列を避け、keypoints と同じ内容にならないようにする
・summary は文章でも「・」の箇条書きでもよいが、重複を避けて短めにする
・keypoints は、後で編集できるノート素材として、見出し行と「・」の箇条書きを組み合わせる
・keypoints の見出しは話題のまとまりごとの短いキャプションにする
・keypoints の本文行は必ず「・」で始め、具体例、手順、注意点、論点、補足を残す
・keywords は重要語を読点区切り1行にする
・Markdown記法は禁止。「#」「##」「###」「**」「- 」は使わない。箇条書きは「・」を使う
・出力は必ずJSONのみ。前置き、Markdown、コードフェンスは付けない
{context_block}

JSON形式:
{{
  "summary": "要約本文。誤認識が疑われる箇所はその旨を書く。",
  "keypoints": "見出し\n・重要ポイント1\n・重要ポイント2",
  "keywords": "キーワード1、キーワード2"
}}

本文:
{text}
"""
    raw = generate_claude_text(prompt, model)
    data = parse_json_object(raw)
    return {
        "summary": clean_model_text(str(data.get("summary") or raw)),
        "keypoints": clean_model_text(str(data.get("keypoints") or "")),
        "keywords": clean_model_text(str(data.get("keywords") or "")),
    }


def get_ffmpeg_path() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    if KNOWN_FFMPEG.exists():
        return str(KNOWN_FFMPEG)
    return None


def convert_audio_for_gemini(input_path: Path) -> Path:
    suffix = input_path.suffix.lower()
    if suffix in {".m4a", ".mp3", ".mp4"}:
        return input_path

    ffmpeg_path = get_ffmpeg_path()
    if not ffmpeg_path:
        return input_path

    output_path = input_path.with_suffix(".m4a")
    command = [
        ffmpeg_path,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(input_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        str(output_path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "ffmpeg変換に失敗しました。").strip()
        raise RuntimeError(f"音声のm4a変換に失敗しました: {message}")
    return output_path


def safe_log_name(value: str) -> str:
    clean = re.sub(r"[^0-9A-Za-z_.-]+", "-", value or "").strip("-")
    return clean[:80] or datetime.now().strftime("%Y%m%d-%H%M%S")


def pending_meta_path(chunk_id: str) -> Path:
    return PENDING_DIR / f"{safe_log_name(chunk_id)}.json"


def pending_audio_path(chunk_id: str, suffix: str) -> Path:
    clean_suffix = suffix if suffix.startswith(".") else f".{suffix}"
    return PENDING_DIR / f"{safe_log_name(chunk_id)}{clean_suffix}"


def list_pending_chunks() -> list[dict]:
    items = []
    for meta_path in sorted(PENDING_DIR.glob("*.json")):
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            audio_path = Path(data.get("audio_path", ""))
            if audio_path.exists():
                items.append(data)
        except Exception:
            continue
    return items


def save_pending_chunk(source_path: Path, original_filename: str, reason: str, speaker_separation: bool, audio_language: str = "ja") -> dict:
    chunk_id = datetime.now().strftime("%Y%m%d%H%M%S%f")
    suffix = source_path.suffix or Path(original_filename).suffix or ".webm"
    target_path = pending_audio_path(chunk_id, suffix)
    shutil.copy2(source_path, target_path)
    metadata = {
        "id": chunk_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "filename": original_filename,
        "audio_path": str(target_path),
        "speaker_separation": speaker_separation,
        "audio_language": normalize_audio_language(audio_language),
        "reason": reason,
        "attempts": 0,
    }
    pending_meta_path(chunk_id).write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    return metadata


def delete_pending_chunk(chunk_id: str):
    meta_path = pending_meta_path(chunk_id)
    if not meta_path.exists():
        return
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    audio_path = Path(data.get("audio_path", ""))
    if audio_path.exists():
        audio_path.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)


def transcribe_audio_file(audio_path: Path, speaker_separation: bool, provider: str | None = None, model: str | None = None, audio_language: str = "ja") -> tuple[str, str]:
    upload_path = audio_path
    selected_provider = (provider or TRANSCRIBE_PROVIDER).lower()
    provider_used = selected_provider
    try:
        if selected_provider == "gemini":
            upload_path = convert_audio_for_gemini(audio_path)
            text = transcribe_with_gemini(upload_path, speaker_separation, model, audio_language)
        else:
            text = transcribe_with_openai(audio_path, speaker_separation, model, audio_language)
    except Exception as primary_error:
        if ALLOW_GEMINI_FALLBACK and selected_provider != "gemini" and request_api_key("gemini"):
            provider_used = "gemini"
            try:
                upload_path = convert_audio_for_gemini(audio_path)
                text = transcribe_with_gemini(upload_path, speaker_separation, audio_language=audio_language)
            except Exception as fallback_error:
                raise RuntimeError(
                    f"{selected_provider}での文字起こしに失敗しました: {primary_error}; "
                    f"geminiフォールバックにも失敗しました: {fallback_error}"
                ) from primary_error
        else:
            raise RuntimeError(f"{selected_provider}での文字起こしに失敗しました: {primary_error}") from primary_error
    finally:
        if upload_path != audio_path:
            try:
                upload_path.unlink(missing_ok=True)
            except Exception:
                pass

    corrected_text, _ = apply_dictionary_corrections(text)
    return corrected_text, provider_used


def upload_log_file(path: Path, session_id: str) -> str | None:
    if not LOG_BUCKET:
        return None
    if storage is None:
        raise RuntimeError("google-cloud-storage がインストールされていないため、Cloud Storageへ保存できません。")
    client = storage.Client()
    bucket = client.bucket(LOG_BUCKET)
    blob_name = f"seminotes/{session_id}/{path.name}"
    blob = bucket.blob(blob_name)
    blob.upload_from_filename(str(path))
    return f"gs://{LOG_BUCKET}/{blob_name}"


def archive_path(archive_id: str) -> Path:
    return ARCHIVE_DIR / f"{safe_log_name(archive_id)}.json"


def archive_blob_name(archive_id: str) -> str:
    return f"seminotes-archives/{safe_log_name(archive_id)}.json"


def archive_bucket():
    if not LOG_BUCKET:
        return None
    if storage is None:
        raise RuntimeError("google-cloud-storage がインストールされていないため、Cloud Storageへ保存できません。")
    return storage.Client().bucket(LOG_BUCKET)


def archive_summary(data: dict) -> dict:
    return {
        "id": data.get("id", ""),
        "name": data.get("name", ""),
        "started_at": data.get("started_at", ""),
        "ended_at": data.get("ended_at", ""),
        "duration_seconds": data.get("duration_seconds", 0),
        "updated_at": data.get("updated_at", ""),
    }


def save_archive_record(payload: dict) -> dict:
    started_at = str(payload.get("started_at") or datetime.now().isoformat(timespec="seconds"))
    archive_id = safe_log_name(str(payload.get("id") or started_at.replace(":", "").replace("-", "").replace("T", "-")[:32]))
    now = datetime.now().isoformat(timespec="seconds")
    data = {
        "id": archive_id,
        "name": str(payload.get("name") or "").strip(),
        "started_at": started_at,
        "ended_at": str(payload.get("ended_at") or now),
        "duration_seconds": float(payload.get("duration_seconds") or 0),
        "updated_at": now,
        "transcript": str(payload.get("transcript") or ""),
        "transcript_english": str(payload.get("transcript_english") or ""),
        "translation_pairs": payload.get("translation_pairs") if isinstance(payload.get("translation_pairs"), list) else [],
        "summary": str(payload.get("summary") or ""),
        "keypoints": str(payload.get("keypoints") or ""),
        "metadata": payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
    }
    path = archive_path(archive_id)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    bucket = archive_bucket()
    if bucket:
        bucket.blob(archive_blob_name(archive_id)).upload_from_filename(str(path))
    return data


def load_archive_record(archive_id: str) -> dict:
    archive_id = safe_log_name(archive_id)
    path = archive_path(archive_id)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    bucket = archive_bucket()
    if bucket:
        blob = bucket.blob(archive_blob_name(archive_id))
        if blob.exists():
            text = blob.download_as_text(encoding="utf-8")
            path.write_text(text, encoding="utf-8")
            return json.loads(text)
    raise FileNotFoundError("保存データが見つかりません。")


def list_archive_records() -> list[dict]:
    records = {}
    for path in ARCHIVE_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            records[str(data.get("id") or path.stem)] = archive_summary(data)
        except Exception:
            continue
    bucket = archive_bucket()
    if bucket:
        for blob in bucket.list_blobs(prefix="seminotes-archives/"):
            if not blob.name.endswith(".json"):
                continue
            try:
                data = json.loads(blob.download_as_text(encoding="utf-8"))
                records[str(data.get("id") or Path(blob.name).stem)] = archive_summary(data)
            except Exception:
                continue
    return sorted(records.values(), key=lambda item: item.get("started_at") or "", reverse=True)


def delete_archive_record(archive_id: str):
    archive_id = safe_log_name(archive_id)
    archive_path(archive_id).unlink(missing_ok=True)
    bucket = archive_bucket()
    if bucket:
        blob = bucket.blob(archive_blob_name(archive_id))
        if blob.exists():
            blob.delete()


def append_session_log(payload: dict) -> dict:
    session_id = safe_log_name(str(payload.get("sessionId") or "seminotes"))
    now = datetime.now().isoformat(timespec="seconds")
    event = str(payload.get("event") or "snapshot")
    base_path = LOG_DIR / f"{session_id}"
    jsonl_path = base_path.with_suffix(".jsonl")
    md_path = base_path.with_suffix(".md")
    txt_path = base_path.with_suffix(".txt")
    history_txt_path = LOG_DIR / f"{session_id}.history.txt"

    record = {"time": now, "event": event, **payload}
    with jsonl_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    transcript = str(payload.get("transcript") or "").strip()
    summary = str(payload.get("summary") or "").strip()
    keypoints = str(payload.get("keypoints") or "").strip()
    chunk_text = str(payload.get("chunkText") or "").strip()
    plain_sections = [
        "Semi-notes log",
        "",
        f"Session: {session_id}",
        f"Updated: {now}",
        f"Last event: {event}",
        "",
        "文字",
        transcript or "（なし）",
        "",
        "要約",
        summary or "（なし）",
        "",
        "重要",
        keypoints or "（なし）",
    ]
    latest_text = "\n".join(plain_sections).strip() + "\n"
    with txt_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(latest_text)

    with history_txt_path.open("a", encoding="utf-8", newline="\n") as f:
        f.write("\n" + "=" * 40 + "\n")
        f.write(f"{now} / {event}\n")
        f.write("=" * 40 + "\n\n")
        if chunk_text:
            f.write(f"最新チャンク\n{chunk_text}\n\n")
        f.write(latest_text)

    with md_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write("# Semi-notes log\n\n")
        f.write(f"- Session: {session_id}\n")
        f.write(f"- Updated: {now}\n")
        f.write(f"- Last event: {event}\n\n")
        if transcript:
            f.write(f"## 文字\n\n{transcript}\n\n")
        if summary:
            f.write(f"## 要約\n\n{summary}\n\n")
        if keypoints:
            f.write(f"## 重要・キーワード\n\n{keypoints}\n\n")
        if chunk_text:
            f.write(f"## 最新チャンク\n\n{chunk_text}\n")

    result = {
        "jsonl": str(jsonl_path),
        "markdown": str(md_path),
        "text": str(txt_path),
        "text_history": str(history_txt_path),
    }
    try:
        jsonl_gs = upload_log_file(jsonl_path, session_id)
        md_gs = upload_log_file(md_path, session_id)
        txt_gs = upload_log_file(txt_path, session_id)
        history_txt_gs = upload_log_file(history_txt_path, session_id)
        if jsonl_gs:
            result["jsonl_gs"] = jsonl_gs
        if md_gs:
            result["markdown_gs"] = md_gs
        if txt_gs:
            result["text_gs"] = txt_gs
        if history_txt_gs:
            result["text_history_gs"] = history_txt_gs
    except Exception as e:
        result["storage_error"] = str(e)
    return result


@app.get("/login")
def login_form():
    if not APP_PASSWORD or session.get("authenticated"):
        return redirect("/")
    return LOGIN_HTML.replace("__ERROR__", "")


@app.post("/login")
def login_submit():
    if not APP_PASSWORD:
        return redirect("/")
    password = request.form.get("password", "")
    if secrets.compare_digest(password, APP_PASSWORD):
        session["authenticated"] = True
        return redirect("/")
    return LOGIN_HTML.replace("__ERROR__", "パスワードが違います。"), 401


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/login" if APP_PASSWORD else "/")


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/favicon.ico")
def favicon():
    response = send_from_directory(app.static_folder, "favicon.ico", mimetype="image/x-icon", max_age=0)
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.get("/health")
def health():
    return jsonify(
        {
            "ok": True,
            "version": APP_VERSION,
            "upload_dir": str(UPLOAD_DIR),
            "pending_dir": str(PENDING_DIR),
            "pending_count": len(list_pending_chunks()),
            "log_dir": str(LOG_DIR),
            "log_bucket": LOG_BUCKET,
            "auth_enabled": bool(APP_PASSWORD),
            "transcribe_provider": TRANSCRIBE_PROVIDER,
            "summary_provider": SUMMARY_PROVIDER,
            "openai_transcribe_model": OPENAI_TRANSCRIBE_MODEL,
            "openai_realtime_transcribe_model": OPENAI_REALTIME_TRANSCRIBE_MODEL,
            "openai_summary_model": OPENAI_SUMMARY_MODEL,
            "gemini_summary_model": GEMINI_SUMMARY_MODEL,
            "anthropic_key_configured": bool(request_api_key("claude")),
            "anthropic_summary_model": ANTHROPIC_SUMMARY_MODEL,
            "allow_gemini_fallback": ALLOW_GEMINI_FALLBACK,
            "openai_key_configured": bool(request_api_key("openai")),
            "google_key_configured": bool(request_api_key("gemini")),
            "gemini_key_configured": bool(request_api_key("gemini")),
            "dictionary_path": str(DICTIONARY_PATH),
            "dictionary_count": len(load_dictionary_entries()),
            "ffmpeg": get_ffmpeg_path(),
        }
    )


@app.get("/api/pricing")
def pricing():
    return jsonify(
        {
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "items": MODEL_PRICING,
            "sources": PRICING_SOURCES,
        }
    )


@app.get("/api/dictionary")
def dictionary_get_api():
    try:
        return jsonify({"items": load_dictionary_entries(), "path": str(DICTIONARY_PATH)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/dictionary")
def dictionary_save_api():
    data = request.get_json(silent=True) or {}
    try:
        entries = data.get("items")
        if entries is None:
            entries = data
        saved = save_dictionary_entries(entries)
        return jsonify({"ok": True, "items": saved, "path": str(DICTIONARY_PATH)})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.post("/api/dictionary/apply")
def dictionary_apply_api():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    entries = data.get("items")
    try:
        corrected, changes = apply_dictionary_corrections(text, normalize_dictionary_entries(entries) if entries else None)
        return jsonify({"text": corrected, "changes": changes})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.get("/api/reference-context")
def reference_context_get_api():
    try:
        store = load_reference_context_store()
        return jsonify({
            "item": active_reference_context(store),
            "store": store,
            "profiles": store.get("profiles") or [],
            "active_id": store.get("active_id", ""),
            "path": str(REFERENCE_CONTEXT_PATH),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/reference-context")
def reference_context_save_api():
    data = request.get_json(silent=True) or {}
    try:
        if isinstance(data.get("store"), dict):
            store = save_reference_context_store(data.get("store"))
            item = active_reference_context(store)
        else:
            item_data = data.get("item") if isinstance(data.get("item"), dict) else data
            item = save_reference_context(item_data)
            store = load_reference_context_store()
        return jsonify({
            "ok": True,
            "item": item,
            "store": store,
            "profiles": store.get("profiles") or [],
            "active_id": store.get("active_id", ""),
            "path": str(REFERENCE_CONTEXT_PATH),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.post("/api/reference-context/extract")
def reference_context_extract_api():
    data = request.get_json(silent=True) or {}
    source_text = str(data.get("source_text") or "")
    title = str(data.get("title") or "").strip()
    provider = (data.get("provider") or SUMMARY_PROVIDER).lower()
    model = (data.get("model") or "").strip() or None
    try:
        extracted = extract_reference_terms(source_text, provider, model)
        current = normalize_reference_context(data.get("item") if isinstance(data.get("item"), dict) else active_reference_context())
        item = save_reference_context(
            {
                **current,
                "enabled": True,
                "title": title or current.get("title") or "参照資料",
                "description": extracted.get("description") or current.get("description", ""),
                "source_text": source_text,
                "terms": extracted.get("terms") or [],
                "dictionary_candidates": extracted.get("dictionary_candidates") or [],
            }
        )
        store = load_reference_context_store()
        return jsonify({
            "ok": True,
            "item": item,
            "store": store,
            "profiles": store.get("profiles") or [],
            "active_id": store.get("active_id", ""),
        })
    except Exception as e:
        status = api_error_status(e, default=400)
        return jsonify(api_error_payload(e, status)), status


@app.post("/api/reference-context/apply-dictionary")
def reference_context_apply_dictionary_api():
    data = request.get_json(silent=True) or {}
    try:
        ctx = normalize_reference_context(data.get("item")) if isinstance(data.get("item"), dict) else load_reference_context()
        candidates = ctx.get("dictionary_candidates") or []
        merged = merge_dictionary_entries(load_dictionary_entries(), candidates)
        saved = save_dictionary_entries(merged)
        return jsonify({"ok": True, "items": saved, "added": len(candidates)})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.post("/api/log")
def log_snapshot():
    data = request.get_json(silent=True) or {}
    try:
        paths = append_session_log(data)
        return jsonify({"ok": True, **paths})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/archives")
def archive_list_api():
    try:
        return jsonify({"items": list_archive_records()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/archives")
def archive_save_api():
    data = request.get_json(silent=True) or {}
    try:
        saved = save_archive_record(data)
        return jsonify({"ok": True, "item": archive_summary(saved)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/archives/<archive_id>")
def archive_get_api(archive_id: str):
    try:
        return jsonify(load_archive_record(archive_id))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.delete("/api/archives/<archive_id>")
def archive_delete_api(archive_id: str):
    try:
        delete_archive_record(archive_id)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/pending")
def pending_list():
    return jsonify({"count": len(list_pending_chunks()), "items": list_pending_chunks()})


@app.post("/api/pending/retry")
def pending_retry():
    retried = []
    failed = []
    for item in list_pending_chunks():
        chunk_id = item.get("id", "")
        audio_path = Path(item.get("audio_path", ""))
        try:
            text, provider_used = transcribe_audio_file(audio_path, bool(item.get("speaker_separation")), audio_language=item.get("audio_language") or "ja")
            delete_pending_chunk(chunk_id)
            retried.append(
                {
                    "id": chunk_id,
                    "text": text,
                    "provider": provider_used,
                    "filename": item.get("filename", ""),
                }
            )
        except Exception as e:
            item["attempts"] = int(item.get("attempts") or 0) + 1
            item["reason"] = api_error_payload(e).get("error") or str(e)
            item["last_attempt_at"] = datetime.now().isoformat(timespec="seconds")
            pending_meta_path(chunk_id).write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
            failed.append({"id": chunk_id, **api_error_payload(e), "filename": item.get("filename", "")})
    return jsonify({"retried": retried, "failed": failed, "count": len(list_pending_chunks())})



@app.post("/api/transcribe")
def transcribe_audio():
    if "audio" not in request.files:
        return jsonify({"error": "audio ファイルがありません。"}), 400

    audio = request.files["audio"]
    if not audio.filename:
        return jsonify({"error": "ファイル名が空です。"}), 400

    speaker_separation = request.form.get("speaker_separation") == "1"
    provider = (request.form.get("provider") or TRANSCRIBE_PROVIDER).lower()
    model = (request.form.get("model") or "").strip() or None
    audio_language = normalize_audio_language(request.form.get("audio_language") or "ja")
    if provider == "claude":
        return jsonify({"error": "Claude は音声ファイル文字起こしには未対応です。要約・整形で使用してください。"}), 400
    filename = secure_filename(audio.filename)
    suffix = Path(filename).suffix or ".webm"
    temp_path = None
    upload_path = None

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix, dir=UPLOAD_DIR) as tmp:
            audio.save(tmp.name)
            temp_path = Path(tmp.name)
    except Exception as e:
        return jsonify({"error": f"音声の一時保存に失敗しました: {e}"}), 500

    try:
        text, provider_used = transcribe_audio_file(temp_path, speaker_separation, provider, model, audio_language)
        return jsonify({"text": text, "provider": provider_used})

    except Exception as e:
        print(f"transcribe failed; saved pending chunk when possible: {e}")
        error_payload = api_error_payload(e)
        pending = save_pending_chunk(temp_path, filename, error_payload["error"], speaker_separation, audio_language) if temp_path else {}
        if pending:
            return jsonify(
                {
                    **error_payload,
                    "message": "文字起こしに失敗したため、未処理として保存しました。",
                    "pending": True,
                    "pending_id": pending.get("id"),
                    "pending_count": len(list_pending_chunks()),
                }
            ), 202
        status = api_error_status(e, default=500)
        return jsonify(api_error_payload(e, status)), status

    finally:
        if temp_path:
            try:
                temp_path.unlink(missing_ok=True)
            except Exception:
                pass
        if upload_path and upload_path != temp_path:
            try:
                upload_path.unlink(missing_ok=True)
            except Exception:
                pass


@app.post("/api/realtime/token")
def realtime_token():
    api_key = request_api_key("openai")
    if not api_key:
        return jsonify({"error": "OPENAI_API_KEY が未設定です。"}), 500

    body = request.get_json(silent=True, cache=False) or {}
    audio_language = normalize_audio_language(request.args.get("audio_language") or body.get("audio_language") or "ja")
    payload = {
        "session": {
            "type": "transcription",
            "audio": {
                "input": {
                    "format": {
                        "type": "audio/pcm",
                        "rate": 24000,
                    },
                    "transcription": {
                        "model": OPENAI_REALTIME_TRANSCRIBE_MODEL,
                        "language": audio_language,
                    },
                    "turn_detection": None,
                }
            },
        }
    }

    request_body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "https://api.openai.com/v1/realtime/client_secrets",
        data=request_body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "OpenAI-Safety-Identifier": "seminotes-local",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            raw = response.read().decode("utf-8")
            return app.response_class(raw, status=response.status, mimetype="application/json")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"error": raw or str(e)}
        status = e.code or 500
        detail = json.dumps(data, ensure_ascii=False) if isinstance(data, dict) else str(data)
        return jsonify(api_error_payload(detail, status)), status
    except Exception as e:
        return jsonify(api_error_payload(f"Realtime token の作成に失敗しました: {e}", 500)), 500



@app.post("/api/summarize")
def summarize_text():
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    context = (data.get("context") or "").strip()
    provider = (data.get("provider") or SUMMARY_PROVIDER).lower()
    model = (data.get("model") or "").strip() or None
    if not text:
        return jsonify({"error": "text が空です。"}), 400

    try:
        text, dictionary_changes = apply_dictionary_corrections(text)
        provider_used = provider
        try:
            if provider == "gemini":
                data = summarize_with_gemini(text, model, context)
            elif provider == "claude":
                data = summarize_with_claude(text, model, context)
            else:
                data = summarize_with_openai(text, model, context)
        except Exception as primary_error:
            if ALLOW_GEMINI_FALLBACK and provider != "gemini" and request_api_key("gemini"):
                provider_used = "gemini"
                data = summarize_with_gemini(text, context=context)
            else:
                raise RuntimeError(f"{provider}での要約に失敗しました: {primary_error}") from primary_error

        return jsonify({**data, "provider": provider_used, "corrected_text": text, "dictionary_changes": dictionary_changes})

    except Exception as e:
        status = api_error_status(e, default=500)
        return jsonify(api_error_payload(e, status)), status


@app.post("/api/translate")
def translate_text_api():
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    provider = (data.get("provider") or SUMMARY_PROVIDER).lower()
    model = (data.get("model") or "").strip() or None
    if not text:
        return jsonify({"text": ""})

    # If text includes Japanese characters, assume it's already Japanese and return as-is
    if re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", text):
        return jsonify({"text": text, "detected": "ja"})

    try:
        if provider == "gemini" and request_api_key("gemini"):
            client = get_client()
            prompt = f"以下の英文を自然な日本語に翻訳してください。出力はプレーンテキストのみにして下さい。\n\n{text}"
            resp = generate_content_with_retry(client, model=model or GEMINI_SUMMARY_MODEL, contents=[prompt])
            translated = (resp.text or "").strip()
            provider_used = "gemini"
        elif provider == "claude" and request_api_key("claude"):
            prompt = f"Translate the following English to natural Japanese. Output plain text only.\n\n{text}"
            translated = generate_claude_text(prompt, model)
            provider_used = "claude"
        else:
            # default to OpenAI
            prompt = (
                "次の英文を、意味を損なわない自然な日本語に翻訳してください。出力はプレーンテキストのみ。\n\n" + text
            )
            translated = generate_openai_text(prompt, model or OPENAI_SUMMARY_MODEL)
            provider_used = "openai"

        translated = clean_model_text(translated)
        return jsonify({"text": translated, "provider": provider_used})
    except Exception as e:
        status = api_error_status(e, default=500)
        return jsonify(api_error_payload(e, status)), status


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5001"))
    app.run(debug=False, use_reloader=False, host=host, port=port)
