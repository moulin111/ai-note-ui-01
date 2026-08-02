import time
import os
import shutil
import subprocess
import tempfile
import traceback
from pathlib import Path
from datetime import datetime
import json
import re

from flask import Flask, jsonify, request, send_from_directory
from google import genai
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename



BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
UPLOAD_DIR = Path(tempfile.gettempdir()) / "seminotes_uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)
APP_VERSION = "seminotes-temp-upload-dir-20260419"
KNOWN_FFMPEG = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages" / "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe" / "ffmpeg-8.1-full_build" / "bin" / "ffmpeg.exe"

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024


@app.after_request
def add_local_dev_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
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
    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY が未設定です。")
    return genai.Client(api_key=api_key)


def is_transient_gemini_error(error: Exception) -> bool:
    message = str(error)
    return any(token in message for token in ("503", "UNAVAILABLE", "temporar", "high demand"))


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


def append_session_log(payload: dict) -> dict:
    session_id = safe_log_name(str(payload.get("sessionId") or "seminotes"))
    now = datetime.now().isoformat(timespec="seconds")
    event = str(payload.get("event") or "snapshot")
    base_path = LOG_DIR / f"{session_id}"
    jsonl_path = base_path.with_suffix(".jsonl")
    md_path = base_path.with_suffix(".md")

    record = {"time": now, "event": event, **payload}
    with jsonl_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    transcript = str(payload.get("transcript") or "").strip()
    summary = str(payload.get("summary") or "").strip()
    keypoints = str(payload.get("keypoints") or "").strip()
    chunk_text = str(payload.get("chunkText") or "").strip()

    with md_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(f"# Semi-notes log\n\n")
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

    return {"jsonl": str(jsonl_path), "markdown": str(md_path)}


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/health")
def health():
    return jsonify(
        {
            "ok": True,
            "version": APP_VERSION,
            "upload_dir": str(UPLOAD_DIR),
            "log_dir": str(LOG_DIR),
            "ffmpeg": get_ffmpeg_path(),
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



@app.post("/api/transcribe")
def transcribe_audio():
    if "audio" not in request.files:
        return jsonify({"error": "audio ファイルがありません。"}), 400

    audio = request.files["audio"]
    if not audio.filename:
        return jsonify({"error": "ファイル名が空です。"}), 400

    speaker_separation = request.form.get("speaker_separation") == "1"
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
        client = get_client()
        upload_path = convert_audio_for_gemini(temp_path)
        try:
            uploaded_file = client.files.upload(file=str(upload_path))
        except Exception as e:
            raise RuntimeError(f"Geminiへの音声アップロードに失敗しました: {e}") from e

        try:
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
        except Exception as e:
            raise RuntimeError(f"Gemini音声ファイルの準備確認に失敗しました: {e}") from e

        speaker_rule = (
            "・可能な範囲で話者の交代を推定し、「話者1:」「話者2:」のように行頭へ付ける\n"
            "・同一人物だと判断できる発話は同じ話者番号を使う\n"
            "・判断できない場合は無理に分けず、「話者不明:」を使う"
            if speaker_separation
            else "・話者ラベルは付けない"
        )

        prompt = f"""
以下の音声を日本語でできるだけ自然に文字起こししてください。

条件:
{speaker_rule}
・勝手な要約はしない
・聞き取れない箇所は（不明）とする
・プレーンテキストのみ返す
""".strip()

        try:
            response = generate_content_with_retry(
                client,
                model="gemini-2.5-flash",
                contents=[prompt, uploaded_file],
            )
        except Exception as e:
            raise RuntimeError(f"Geminiでの文字起こしに失敗しました: {e}") from e

        text = (response.text or "").strip()
        return jsonify({"text": text})

    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500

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



@app.post("/api/summarize")
def summarize_text():
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "text が空です。"}), 400

    try:
        client = get_client()

        summary_prompt = f"""
以下の日本語テキストを、内容量に応じて詳しく要約してください。

条件:
・文数や長さに上限は設けない
・話題、流れ、主旨、具体例、重要な補足を省略しすぎない
・セミナー記録として後で読み返せる密度にする
・必要なら段落や箇条書きを使ってよい

{text}
""".strip()

        keypoints_prompt = f"""
以下の日本語テキストから、重要ポイントを抽出して箇条書きで出力してください。

条件:
・各行は「・」で始める
・項目数や長さに上限は設けない
・内容の重複は禁止
・重要度の高い順に並べる
・不要な一般論は省く

{text}
""".strip()

        keywords_prompt = f"""
以下の日本語テキストから、重要なキーワードを抽出してください。

条件:
・名詞中心
・個数に上限は設けない
・重複禁止
・重要度順
・説明文は禁止

出力形式:
キーワードを「、」区切りで1行で出力

{text}
""".strip()

        summary_res = generate_content_with_retry(
            client,
            model="gemini-2.5-flash",
            contents=summary_prompt,
        )

        keypoints_res = generate_content_with_retry(
            client,
            model="gemini-2.5-flash",
            contents=keypoints_prompt,
        )

        keywords_res = generate_content_with_retry(
            client,
            model="gemini-2.5-flash",
            contents=keywords_prompt,
        )

        return jsonify(
            {
                "summary": (summary_res.text or "").strip(),
                "keypoints": (keypoints_res.text or "").strip(),
                "keywords": (keywords_res.text or "").strip(),
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(debug=False, use_reloader=False, host="127.0.0.1", port=5001)
