import os
import re
import uuid
import glob
import shutil
import urllib.request
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import yt_dlp

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)
COOKIES_PATH = BASE_DIR / "cookies.txt"

# ---- DropLink upload config (override these in Render > Environment, don't hardcode in prod) ----
DROPLINK_BASE_URL = os.environ.get("DROPLINK_BASE_URL", "https://droplink-gomt.onrender.com")
DROPLINK_API_KEY = os.environ.get("DROPLINK_API_KEY", "dl_1d0e18fdb832ea45c35c3052accaa4c074f7f710")
DROPLINK_UPLOAD_PATH = "/api/upload/file"
DROPLINK_SHORTEN = os.environ.get("DROPLINK_SHORTEN", "true")
MAX_CHUNK_MB = int(os.environ.get("MAX_CHUNK_MB", "180"))
MAX_CHUNK_BYTES = MAX_CHUNK_MB * 1024 * 1024

app = FastAPI(title="YouTube Downloader API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def base_opts(extra: dict | None = None) -> dict:
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
    if COOKIES_PATH.exists():
        opts["cookiefile"] = str(COOKIES_PATH)
    if extra:
        opts.update(extra)
    return opts


def clean_filename(name: str) -> str:
    name = name or "download"
    return re.sub(r'[\\/*?:"<>|]', "_", name).strip()[:150]


def delete_quiet(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# DropLink upload helper
# ---------------------------------------------------------------------------
def upload_to_droplink(filepath: str) -> dict:
    """Uploads one file to the DropLink server. Raises on any failure so the
    caller can fall back to serving the file from this server instead."""
    url = DROPLINK_BASE_URL.rstrip("/") + DROPLINK_UPLOAD_PATH
    headers = {"X-API-Key": DROPLINK_API_KEY}
    with open(filepath, "rb") as f:
        files = {"file": (os.path.basename(filepath), f)}
        data = {"shorten": DROPLINK_SHORTEN}
        resp = requests.post(url, headers=headers, files=files, data=data, timeout=1200)

    if resp.status_code == 401:
        raise RuntimeError("DropLink: invalid API key")
    if resp.status_code == 429:
        raise RuntimeError("DropLink: daily upload quota reached")
    resp.raise_for_status()

    payload = resp.json()
    if not payload.get("success"):
        raise RuntimeError(f"DropLink upload rejected: {payload}")
    return payload


def split_file(filepath: str, chunk_bytes: int) -> list[str]:
    """Splits a file into sequential byte-range parts. Concatenating the parts
    back together in order (e.g. `cat part1 part2 part3 > video.mp4`) exactly
    reconstructs the original file, since this is a raw byte split."""
    size = os.path.getsize(filepath)
    if size <= chunk_bytes:
        return [filepath]

    base, ext = os.path.splitext(filepath)
    parts = []
    with open(filepath, "rb") as src:
        idx = 1
        while True:
            chunk = src.read(chunk_bytes)
            if not chunk:
                break
            part_path = f"{base}.part{idx}{ext}"
            with open(part_path, "wb") as out:
                out.write(chunk)
            parts.append(part_path)
            idx += 1
    return parts


def relay_file(filepath: str) -> dict:
    """Try DropLink first; if that fails, fall back to serving the file from
    this server's own /api/files/{token} route instead. Either way, the
    original local copy on THIS server is removed once it's no longer needed."""
    filename = os.path.basename(filepath)
    try:
        result = upload_to_droplink(filepath)
        delete_quiet(filepath)
        return {
            "url": result["url"],
            "size": result.get("size", os.path.getsize(filepath) if os.path.exists(filepath) else None),
            "source": "droplink",
        }
    except Exception:
        size = os.path.getsize(filepath)
        token = filename  # already a random uuid-based name, safe to use as a token
        local_url = f"/api/files/{token}"
        return {"url": local_url, "size": size, "source": "local-fallback"}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"status": "ok", "cookies_loaded": COOKIES_PATH.exists()}


@app.get("/api/info")
def get_info(url: str, include_channel: bool = False):
    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Video info fetch failed: {e}")

    heights = sorted(
        {f.get("height") for f in info.get("formats", []) if f.get("height") and f.get("vcodec") != "none"},
        reverse=True,
    )

    data = {
        "id": info.get("id"),
        "title": info.get("title"),
        "description": info.get("description"),
        "tags": info.get("tags", []) or [],
        "thumbnail": info.get("thumbnail"),
        "duration_seconds": info.get("duration"),
        "view_count": info.get("view_count"),
        "upload_date": info.get("upload_date"),
        "webpage_url": info.get("webpage_url"),
        "available_heights": heights,
    }

    if include_channel:
        channel_thumbs = info.get("channel_thumbnails") or []
        logo = channel_thumbs[-1]["url"] if channel_thumbs else None
        data["channel"] = {
            "name": info.get("channel") or info.get("uploader"),
            "id": info.get("channel_id"),
            "url": info.get("channel_url") or info.get("uploader_url"),
            "subscriber_count": info.get("channel_follower_count"),
            "logo": logo,
        }

    return JSONResponse(data)


class DownloadRequest(BaseModel):
    url: str
    kind: str = "video"          # video | audio | thumbnail | channel_logo
    quality: str | None = "best"  # "best" or a height like "1080", "720", "480", "360"


@app.post("/api/download")
def download(req: DownloadRequest):
    """POST-only by design (safer than GET: the source URL isn't left sitting
    in server/proxy access logs or browser history as a query string)."""
    if req.kind not in ("video", "audio", "thumbnail", "channel_logo"):
        raise HTTPException(status_code=400, detail="kind must be video, audio, thumbnail or channel_logo")

    job_id = uuid.uuid4().hex

    try:
        if req.kind in ("thumbnail", "channel_logo"):
            with yt_dlp.YoutubeDL(base_opts()) as ydl:
                info = ydl.extract_info(req.url, download=False)
            if req.kind == "thumbnail":
                src = info.get("thumbnail")
            else:
                thumbs = info.get("channel_thumbnails") or []
                src = thumbs[-1]["url"] if thumbs else None
            if not src:
                raise HTTPException(status_code=404, detail="Not available for this video")
            local_path = str(DOWNLOAD_DIR / f"{job_id}.jpg")
            urllib.request.urlretrieve(src, local_path)
            file_info = relay_file(local_path)
            return {"success": True, "kind": req.kind, "multipart": False, "files": [
                {"part": 1, **file_info}
            ]}

        # video or audio
        if req.kind == "audio":
            fmt = "bestaudio/best"
        else:
            if req.quality and req.quality != "best" and req.quality.isdigit():
                h = req.quality
                fmt = f"bestvideo[height<={h}]+bestaudio[height<={h}]/best[height<={h}]"
            else:
                fmt = "bestvideo+bestaudio/best"

        opts = base_opts({
            "format": fmt,
            "outtmpl": str(DOWNLOAD_DIR / f"{job_id}.%(ext)s"),
            "skip_download": False,
        })
        if req.kind == "video":
            opts["merge_output_format"] = "mp4"
        else:
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(req.url, download=True)

        matches = glob.glob(str(DOWNLOAD_DIR / f"{job_id}.*"))
        if not matches:
            raise HTTPException(status_code=500, detail="File missing after download")
        filepath = matches[0]

        parts = split_file(filepath, MAX_CHUNK_BYTES)
        multipart = len(parts) > 1
        if multipart:
            delete_quiet(filepath)  # original whole file is no longer needed once split

        files = []
        for i, part_path in enumerate(parts, start=1):
            info = relay_file(part_path)
            files.append({"part": i, **info})

        note = None
        if multipart:
            note = (
                f"ফাইলটা {len(parts)} ভাগে ভাগ করা হয়েছে কারণ এটা {MAX_CHUNK_MB}MB সীমার চেয়ে বড়। "
                "সব অংশ ক্রমানুসারে ডাউনলোড করে একসাথে জোড়া দিলে (concatenate) আসল ফাইল ফিরে পাবে, "
                "যেমন: `cat part1 part2 part3 > output.mp4` (Linux/Mac) বা "
                "`copy /b part1+part2+part3 output.mp4` (Windows)।"
            )

        return {"success": True, "kind": req.kind, "quality": req.quality, "multipart": multipart,
                "files": files, "note": note}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Download failed: {e}")


@app.get("/api/files/{token}")
def serve_fallback_file(token: str, background_tasks: BackgroundTasks):
    """Only reached when DropLink upload failed for a given file/part and we
    kept it on this server instead. Deletes the file once it has been sent."""
    safe_token = os.path.basename(token)  # no path traversal
    path = DOWNLOAD_DIR / safe_token
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found or already downloaded")
    background_tasks.add_task(delete_quiet, str(path))
    return FileResponse(str(path), filename=safe_token, background=background_tasks)


app.mount("/", StaticFiles(directory=str(BASE_DIR / "static"), html=True), name="static")
