#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TikTok -> YouTube Shorts tự động (chỉ dùng cho video của CHÍNH BẠN).

Mỗi lần chạy xử lý 1 video:
  1. Lấy video: ưu tiên file trong inbox/, không có thì lấy link đầu tiên trong queue.txt
  2. Tách lấy lời nói (bỏ nhạc gốc của TikTok) bằng Demucs
  3. Nếu thư mục music/ có nhạc đã được cấp phép cho YouTube -> thêm làm nhạc nền nhỏ
  4. Đăng lên YouTube, ghi vào done.txt và xoá khỏi hàng đợi
"""
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORK = Path(tempfile.gettempdir()) / "yt_work"  # thư mục tạm, nằm ngoài repo
QUEUE = ROOT / "queue.txt"
DONE = ROOT / "done.txt"
FAILED = ROOT / "failed.txt"   # link lỗi: gỡ khỏi hàng đợi để không chặn các link sau
INBOX = ROOT / "inbox"
MUSIC = ROOT / "music"

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".ogg", ".aac", ".flac"}


def env(name, default):
    value = os.getenv(name)
    return value.strip() if value and value.strip() else default


# ---- Cấu hình (chỉnh trong file daily.yml, không cần sửa ở đây) ----
PRIVACY = env("PRIVACY", "public")          # public | unlisted | private
AUDIO_MODE = env("AUDIO_MODE", "auto")      # auto | speech_only | keep
MUSIC_VOLUME = float(env("MUSIC_VOLUME", "0.12"))
CATEGORY_ID = env("CATEGORY_ID", "27")      # 27 = Giáo dục, 28 = Khoa học & Công nghệ
SYNTHETIC_MEDIA = env("SYNTHETIC_MEDIA", "true").lower() == "true"
DESCRIPTION_FOOTER = env("DESCRIPTION_FOOTER", "")
EXTRA_TAGS = [t.strip() for t in env("EXTRA_TAGS", "").split(",") if t.strip()]

MUSIC_ONLY_VOLUME = 0.6   # khi video không có lời nói, nhạc nền to hơn
SPEECH_MIN_DB = -48.0     # thấp hơn mức này coi như không có lời nói
MAX_SKIPS = 3             # tối đa số video bị bỏ qua trong 1 lần chạy
FFMPEG = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]


class Skip(Exception):
    """Video này không dùng được -> bỏ qua, thử video kế tiếp."""


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def run(cmd, capture=False):
    cmd = [str(c) for c in cmd]
    log("$ " + " ".join(cmd)[:250])
    try:
        return subprocess.run(cmd, check=True, text=True, capture_output=capture)
    except subprocess.CalledProcessError as e:
        if capture and e.stderr:
            log("Chi tiết lỗi: " + e.stderr[-800:])
        raise


# ------------------------------------------------------------------ hàng đợi
def read_queue():
    if not QUEUE.exists():
        return []
    done_text = DONE.read_text(encoding="utf-8") if DONE.exists() else ""
    urls = []
    for line in QUEUE.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s in done_text:
            continue
        urls.append(s)
    return urls


def pick_job():
    if INBOX.exists():
        files = sorted(p for p in INBOX.iterdir()
                       if p.is_file() and p.suffix.lower() in VIDEO_EXT)
        if files:
            return {"kind": "file", "path": files[0]}
    urls = read_queue()
    if urls:
        return {"kind": "url", "url": urls[0]}
    return None


def mark_done(job, video_id=None, note=None):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    ref = job["url"] if job["kind"] == "url" else job["path"].name
    result = f"https://youtube.com/shorts/{video_id}" if video_id else (note or "")
    with DONE.open("a", encoding="utf-8") as f:
        f.write(f"{stamp} | {ref} | {result}\n")
    if job["kind"] == "url":
        lines = QUEUE.read_text(encoding="utf-8").splitlines()
        kept = [ln for ln in lines if ln.strip() != job["url"]]
        QUEUE.write_text("\n".join(kept) + "\n", encoding="utf-8")
    else:
        job["path"].unlink()


def move_to_failed(job, exc):
    """Gỡ link lỗi khỏi queue.txt và ghi lý do vào failed.txt, để link sau không bị kẹt."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    reason = " ".join(str(exc).split())[:300]
    with FAILED.open("a", encoding="utf-8") as f:
        f.write(f"{stamp} | {job['url']} | {reason}\n")
    lines = QUEUE.read_text(encoding="utf-8").splitlines()
    kept = [ln for ln in lines if ln.strip() != job["url"]]
    QUEUE.write_text("\n".join(kept) + "\n", encoding="utf-8")


# ------------------------------------------------------------------ lấy video
def download_tiktok(url):
    for p in WORK.glob("input.*"):
        p.unlink()
    base = ["yt-dlp", "--no-playlist", "--no-warnings", "--retries", "3",
            "--socket-timeout", "30", "--write-info-json",
            "--merge-output-format", "mp4", "-o", WORK / "input.%(ext)s"]
    ok = False
    for extra in (["--impersonate", "chrome"], []):
        try:
            run(base + extra + [url])
            ok = True
            break
        except subprocess.CalledProcessError:
            log("Tải thất bại, thử cách khác...")
    if not ok:
        raise RuntimeError(
            "Không tải được video TikTok (TikTok hay chặn máy chủ của GitHub). "
            "Cách khác: bỏ file video vào thư mục inbox/ rồi chạy lại.")
    candidates = [p for p in WORK.glob("input.*") if p.suffix.lower() in VIDEO_EXT]
    if not candidates:
        raise RuntimeError("yt-dlp chạy xong nhưng không thấy file video.")
    caption = ""
    info_file = WORK / "input.info.json"
    if info_file.exists():
        info = json.loads(info_file.read_text(encoding="utf-8"))
        caption = info.get("description") or info.get("title") or ""
    return max(candidates, key=lambda p: p.stat().st_size), caption


def probe(path):
    out = run(["ffprobe", "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", path], capture=True).stdout
    data = json.loads(out)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise Skip("file không có hình")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    return {"duration": duration, "width": int(video["width"]),
            "height": int(video["height"]), "has_audio": has_audio}


# ------------------------------------------------------------------ âm thanh
def mean_volume_db(path):
    r = run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-vn",
             "-af", "volumedetect", "-f", "null", "-"], capture=True)
    m = re.search(r"mean_volume:\s*(\S+)\s*dB", r.stderr)
    try:
        return float(m.group(1))
    except (AttributeError, ValueError):
        return -91.0


def separate_vocals(video):
    """Tách lời nói khỏi nhạc bằng Demucs, trả về đường dẫn file vocals.wav."""
    audio = WORK / "audio.wav"
    run(FFMPEG + ["-i", video, "-vn", "-ac", "2", "-ar", "44100",
         "-c:a", "pcm_s16le", audio])
    out_dir = WORK / "sep"
    run([sys.executable, "-m", "demucs.separate", "-n", "htdemucs",
         "--two-stems=vocals", "-d", "cpu", "-o", out_dir, audio])
    vocals = out_dir / "htdemucs" / "audio" / "vocals.wav"
    if not vocals.exists():
        raise RuntimeError("Demucs chạy xong nhưng không tạo ra file lời nói.")
    return vocals


def build_audio(vocals, duration, music, speech_ok):
    """Tạo track âm thanh cuối: lời nói (+ nhạc nền nhỏ, tự nhỏ đi khi có lời)."""
    out = WORK / "final_audio.m4a"
    d = f"{duration:.3f}"
    fade = f"afade=t=out:st={max(duration - 2.0, 0):.3f}:d=2"
    norm = "loudnorm=I=-14:TP=-1.5:LRA=11"
    fmt = "aformat=sample_rates=44100:channel_layouts=stereo"
    enc = ["-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", out]

    if speech_ok and music:
        graph = (
            f"[0:a]{fmt},apad=whole_dur={d},asplit=2[v1][v2];"
            f"[1:a]{fmt},volume={MUSIC_VOLUME}[m];"
            f"[m][v2]sidechaincompress=threshold=0.04:ratio=8:attack=20:release=300[md];"
            f"[md]{fade}[mf];"
            f"[v1][mf]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[mix];"
            f"[mix]{norm}[out]"
        )
        run(FFMPEG + ["-i", vocals, "-stream_loop", "-1", "-i", music,
             "-t", d, "-filter_complex", graph, "-map", "[out]"] + enc)
    elif speech_ok:
        run(FFMPEG + ["-i", vocals, "-t", d,
             "-af", f"{fmt},apad=whole_dur={d},{norm}"] + enc)
    else:
        run(FFMPEG + ["-stream_loop", "-1", "-i", music, "-t", d,
             "-af", f"{fmt},volume={MUSIC_ONLY_VOLUME},{fade},{norm}"] + enc)
    return out


def mux(video, audio):
    """Ghép hình gốc với âm thanh mới."""
    out = WORK / "final.mp4"
    base = FFMPEG + ["-i", video, "-i", audio, "-map", "0:v:0", "-map", "1:a:0",
            "-shortest", "-movflags", "+faststart"]
    try:
        run(base + ["-c:v", "copy", "-c:a", "copy", out])
    except subprocess.CalledProcessError:
        log("Không giữ nguyên hình được, mã hoá lại (lâu hơn một chút)...")
        run(base + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                    "-pix_fmt", "yuv420p", "-c:a", "copy", out])
    return out


# ------------------------------------------------------------------ YouTube
def make_metadata(caption):
    caption = (caption or "").strip()
    hashtags, seen = [], {"shorts"}
    for t in re.findall(r"#([^\s#,]+)", caption):
        if t.lower() not in seen and len(t) <= 30:
            seen.add(t.lower())
            hashtags.append(t)
    text = re.sub(r"#[^\s#]+", " ", caption)
    text = re.sub(r"\s+", " ", text).strip().replace("<", "").replace(">", "")
    title = text or "Giải mã hiện tượng"
    if len(title) > 95:
        title = title[:95].rsplit(" ", 1)[0]

    tags, total = [], 0
    for t in hashtags + EXTRA_TAGS:
        if "<" in t or ">" in t or total + len(t) + 3 > 450:
            continue
        tags.append(t)
        total += len(t) + 3

    parts = [text] if text else []
    if hashtags:
        parts.append(" ".join("#" + t for t in hashtags[:10]))
    parts.append("#Shorts")
    if DESCRIPTION_FOOTER:
        parts.append(DESCRIPTION_FOOTER)
    return title, "\n\n".join(parts), tags


def yt_credentials():
    """Đọc 3 secret YouTube. Tự bỏ khoảng trắng, xuống dòng và dấu nháy thừa khi dán.
    Chỉ ghi log độ dài và định dạng, không ghi giá trị secret."""
    client_id = os.environ.get("YT_CLIENT_ID", "").strip().strip("\"'")
    client_secret = os.environ.get("YT_CLIENT_SECRET", "").strip().strip("\"'")
    raw_token = os.environ.get("YT_REFRESH_TOKEN", "")
    found = re.search(r'1//[^\s"\'},]+', raw_token)
    refresh_token = found.group(0) if found else ""

    log("Kiểm tra secret YouTube (chỉ hiện độ dài và định dạng):")
    log(f"  YT_CLIENT_ID: {len(client_id)} ký tự, "
        f"đúng đuôi .apps.googleusercontent.com: {client_id.endswith('.apps.googleusercontent.com')}")
    log(f"  YT_CLIENT_SECRET: {len(client_secret)} ký tự, "
        f"bắt đầu bằng GOCSPX-: {client_secret.startswith('GOCSPX-')}")
    log(f"  YT_REFRESH_TOKEN: {len(raw_token.strip())} ký tự, "
        f"tìm thấy dạng 1//...: {bool(refresh_token)}")
    if not refresh_token:
        raise RuntimeError(
            "YT_REFRESH_TOKEN không chứa token dạng 1//... "
            "Hãy cập nhật lại secret chỉ với phần token, không kèm dấu nháy hay chữ khác.")
    return client_id, client_secret, refresh_token


def upload(video_path, title, description, tags):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    client_id, client_secret, refresh_token = yt_credentials()
    creds = Credentials(
        None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    try:
        creds.refresh(Request())
    except Exception as e:
        raise RuntimeError(
            "Không đăng nhập được YouTube: refresh token sai hoặc đã hết hạn. "
            "Lấy lại YT_REFRESH_TOKEN, và nhớ bấm Publish app (In production) trong "
            f"Google Cloud để token không chết sau 7 ngày. Chi tiết: {e}")
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

    snippet = {
        "title": title,
        "description": description,
        "tags": tags,
        "categoryId": CATEGORY_ID,
        "defaultLanguage": "vi",
        "defaultAudioLanguage": "vi",
    }
    basic_status = {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False}
    status = {**basic_status, "containsSyntheticMedia": SYNTHETIC_MEDIA}
    attempts = [
        ("snippet,status,paidProductPlacementDetails",
         {"snippet": snippet, "status": status,
          "paidProductPlacementDetails": {"hasPaidProductPlacement": False}}),
        ("snippet,status", {"snippet": snippet, "status": status}),
        ("snippet,status", {"snippet": snippet, "status": basic_status}),
    ]
    for i, (part, body) in enumerate(attempts):
        try:
            media = MediaFileUpload(str(video_path), mimetype="video/mp4",
                                    chunksize=8 * 1024 * 1024, resumable=True)
            request = youtube.videos().insert(part=part, body=body, media_body=media)
            response = None
            while response is None:
                progress, response = request.next_chunk(num_retries=3)
                if progress:
                    log(f"Đang tải lên YouTube... {int(progress.progress() * 100)}%")
            return response["id"]
        except HttpError as e:
            if e.resp.status == 400 and i < len(attempts) - 1:
                log(f"YouTube từ chối một số trường tuỳ chọn, thử lại bản cơ bản. ({e})")
                continue
            raise


# ------------------------------------------------------------------ luồng chính
def process(job):
    if job["kind"] == "url":
        video, caption = download_tiktok(job["url"])
    else:
        video = job["path"]
        caption = re.sub(r"[_\-]+", " ", video.stem).strip()

    info = probe(video)
    log(f"Video {info['width']}x{info['height']}, dài {info['duration']:.1f}s, "
        f"{'có' if info['has_audio'] else 'không có'} âm thanh")

    if AUDIO_MODE == "keep":
        final = video
    else:
        musics = []
        if MUSIC.exists() and AUDIO_MODE == "auto":
            musics = [p for p in sorted(MUSIC.iterdir())
                      if p.is_file() and p.suffix.lower() in AUDIO_EXT]
        music = random.choice(musics) if musics else None

        vocals, speech_ok = None, False
        if info["has_audio"]:
            vocals = separate_vocals(video)
            level = mean_volume_db(vocals)
            speech_ok = level > SPEECH_MIN_DB
            log(f"Mức lời nói sau khi tách: {level:.1f} dB -> "
                f"{'có lời nói' if speech_ok else 'gần như không có lời nói'}")
        if not speech_ok and not music:
            raise Skip("video không có lời nói và thư mục music/ đang trống")

        audio = build_audio(vocals, info["duration"], music, speech_ok)
        final = mux(video, audio)

    title, description, tags = make_metadata(caption)
    log(f"Tiêu đề: {title}")
    return upload(final, title, description, tags)


def main():
    skips = 0
    while True:
        if WORK.exists():
            shutil.rmtree(WORK)
        WORK.mkdir(parents=True)

        job = pick_job()
        if not job:
            log("Không còn video nào trong inbox/ hoặc queue.txt -> hôm nay nghỉ.")
            return 0
        log("Xử lý: " + (job["url"] if job["kind"] == "url" else job["path"].name))
        try:
            video_id = process(job)
        except Skip as e:
            log(f"BỎ QUA: {e}")
            mark_done(job, note=f"BỎ QUA ({e})")
            skips += 1
            if skips >= MAX_SKIPS:
                log("Bỏ qua quá nhiều video liên tiếp, dừng lại.")
                return 1
            continue
        except Exception as exc:
            if job["kind"] == "url":
                move_to_failed(job, exc)
                log("Link này lỗi, đã chuyển sang failed.txt để không chặn hàng đợi. "
                    "Muốn thử lại thì gửi lại link cho bot.")
            raise
        mark_done(job, video_id)
        log(f"XONG: https://youtube.com/shorts/{video_id}")
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"LỖI: {exc}")
        raise
