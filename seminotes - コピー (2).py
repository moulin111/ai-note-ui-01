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
APP_VERSION = "seminotes-cloud-ready-20260420"
APP_PASSWORD = os.getenv("SEMINOTES_PASSWORD", "")
LOG_BUCKET = os.getenv("SEMINOTES_LOG_BUCKET", "")
TRANSCRIBE_PROVIDER = os.getenv("TRANSCRIBE_PROVIDER", "openai").lower()
SUMMARY_PROVIDER = os.getenv("SUMMARY_PROVIDER", "openai").lower()
OPENAI_TRANSCRIBE_MODEL = os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-transcribe")
OPENAI_SUMMARY_MODEL = os.getenv("OPENAI_SUMMARY_MODEL", "gpt-5.4-mini")
OPENAI_REALTIME_TRANSCRIBE_MODEL = os.getenv("OPENAI_REALTIME_TRANSCRIBE_MODEL", "gpt-realtime-whisper")
GEMINI_SUMMARY_MODEL = os.getenv("GEMINI_SUMMARY_MODEL", "gemini-3-flash-preview")
ANTHROPIC_SUMMARY_MODEL = os.getenv("ANTHROPIC_SUMMARY_MODEL", "claude-sonnet-4-6")
ALLOW_GEMINI_FALLBACK = os.getenv("ALLOW_GEMINI_FALLBACK", "0").lower() in {"1", "true", "yes", "on"}
KNOWN_FFMPEG = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages" / "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe" / "ffmpeg-8.1-full_build" / "bin" / "ffmpeg.exe"

MODEL_PRICING = [
    {"purpose": "B文字", "provider": "OpenAI", "model": "gpt-realtime-whisper", "input": "$0.017 / 分", "output": "$0.00028 / 秒", "note": "B Realtime用。OpenAI公式のRealtime transcription時間課金。"},
    {"purpose": "A文字", "provider": "OpenAI", "model": "gpt-4o-transcribe", "input": "$2.50 / 1M tok", "output": "$10.00 / 1M tok", "note": "音声トークン課金。"},
    {"purpose": "A文字", "provider": "OpenAI", "model": "gpt-4o-mini-transcribe", "input": "$1.25 / 1M tok", "output": "$5.00 / 1M tok", "note": "音声トークン課金。"},
    {"purpose": "A文字", "provider": "OpenAI", "model": "whisper-1", "input": "-", "output": "-", "note": "従来Whisper。価格はOpenAI側の音声料金を確認。"},
    {"purpose": "要約", "provider": "OpenAI", "model": "gpt-5.5", "input": "$5.00 / 1M tok", "output": "$30.00 / 1M tok", "note": "短い文脈。長文脈は別単価。"},
    {"purpose": "要約", "provider": "OpenAI", "model": "gpt-5.4", "input": "$2.50 / 1M tok", "output": "$15.00 / 1M tok", "note": "短い文脈。"},
    {"purpose": "要約", "provider": "OpenAI", "model": "gpt-5.4-mini", "input": "$0.75 / 1M tok", "output": "$4.50 / 1M tok", "note": "通常候補。"},
    {"purpose": "文字/要約", "provider": "Gemini", "model": "gemini-3.1-pro-preview", "input": "$2.00 / 1M tok", "output": "$12.00 / 1M tok", "note": "20万tok以下。長文脈は別単価。"},
    {"purpose": "文字/要約", "provider": "Gemini", "model": "gemini-3-flash-preview", "input": "$0.50 / 1M tok", "output": "$3.00 / 1M tok", "note": "音声入力は $1.00 / 1M tok。"},
    {"purpose": "文字/要約", "provider": "Gemini", "model": "gemini-2.5-flash", "input": "$0.30 / 1M tok", "output": "$2.50 / 1M tok", "note": "音声入力は $1.00 / 1M tok。"},
    {"purpose": "文字/要約", "provider": "Gemini", "model": "gemini-2.5-pro", "input": "$1.25 / 1M tok", "output": "$10.00 / 1M tok", "note": "20万tok以下。長文脈は別単価。"},
    {"purpose": "要約", "provider": "Claude", "model": "claude-opus-4-7", "input": "$5 / 1M tok", "output": "$25 / 1M tok", "note": "高性能。"},
    {"purpose": "要約", "provider": "Claude", "model": "claude-sonnet-4-6", "input": "$3 / 1M tok", "output": "$15 / 1M tok", "note": "バランス型。"},
    {"purpose": "要約", "provider": "Claude", "model": "claude-haiku-4-5-20251001", "input": "$1 / 1M tok", "output": "$5 / 1M tok", "note": "高速・安価。"},
]
PRICING_SOURCES = [
    "https://openai.com/api/pricing/",
    "https://ai.google.dev/gemini-api/docs/pricing",
    "https://platform.claude.com/docs/en/about-claude/pricing",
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
        return jsonify({"error": str(error)}), 500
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
        raise RuntimeError(raw or str(e)) from e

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


def transcribe_with_openai(audio_path: Path, speaker_separation: bool = False, model: str | None = None, audio_language: str = "ja") -> str:
    client = get_openai_client()
    language = normalize_audio_language(audio_language)
    language_name = "英語" if language == "en" else "日本語"
    prompt = (
        f"{language_name}のニュース、講義、会話をできるだけ正確に文字起こししてください。"
        "勝手な要約や補完はせず、聞き取れない箇所は（不明）としてください。"
        "固有名詞や数字は、確信が低い場合に無理に別語へ置き換えないでください。"
    )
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
""".strip()

    response = generate_content_with_retry(
        client,
        model=model or "gemini-2.5-flash",
        contents=[prompt, uploaded_file],
    )
    return (response.text or "").strip()


def build_context_block(context: str | None) -> str:
    clean = (context or "").strip()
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

    return text, provider_used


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


@app.post("/api/log")
def log_snapshot():
    data = request.get_json(silent=True) or {}
    try:
        paths = append_session_log(data)
        return jsonify({"ok": True, **paths})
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
            item["reason"] = str(e)
            item["last_attempt_at"] = datetime.now().isoformat(timespec="seconds")
            pending_meta_path(chunk_id).write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
            failed.append({"id": chunk_id, "error": str(e), "filename": item.get("filename", "")})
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
        pending = save_pending_chunk(temp_path, filename, str(e), speaker_separation, audio_language) if temp_path else {}
        if pending:
            return jsonify(
                {
                    "error": str(e),
                    "message": "文字起こしに失敗したため、未処理として保存しました。",
                    "retryable": True,
                    "pending": True,
                    "pending_id": pending.get("id"),
                    "pending_count": len(list_pending_chunks()),
                }
            ), 202
        status = 503 if is_transient_gemini_error(e) else 500
        return jsonify({"error": str(e), "retryable": status == 503}), status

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
        return jsonify(data), status
    except Exception as e:
        return jsonify({"error": f"Realtime token の作成に失敗しました: {e}"}), 500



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

        return jsonify({**data, "provider": provider_used})

    except Exception as e:
        status = 503 if is_transient_gemini_error(e) else 500
        return jsonify({"error": str(e), "retryable": status == 503}), status


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5001"))
    app.run(debug=False, use_reloader=False, host=host, port=port)






