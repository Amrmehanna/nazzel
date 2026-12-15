"""نزّل (Nazzel) — a small self-hosted link downloader built on yt-dlp + ffmpeg."""
import asyncio
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE = Path(__file__).resolve().parent
DL_DIR = Path(os.environ.get("NAZZEL_DOWNLOAD_DIR", BASE / "downloads")).resolve()
DL_DIR.mkdir(parents=True, exist_ok=True)
FILE_TTL = int(os.environ.get("NAZZEL_FILE_TTL", "3600"))   # seconds a finished file is kept
MAX_JOBS = int(os.environ.get("NAZZEL_MAX_JOBS", "2"))      # downloads running at once
COOKIES = os.environ.get("NAZZEL_COOKIES")                  # optional cookies.txt for login-only posts
TOKEN = os.environ.get("NAZZEL_TOKEN")                      # optional access token
AUDIO_BITRATES = (128, 192, 320)
TERMINAL = ("done", "error", "cancelled")

app = FastAPI(title="Nazzel")
jobs: dict = {}
slots = threading.Semaphore(MAX_JOBS)


# ---------------------------------------------------------------- helpers
@app.middleware("http")
async def token_guard(request: Request, call_next):
    if TOKEN and request.url.path.startswith("/api/"):
        given = request.headers.get("x-nazzel-token") or request.query_params.get("token")
        if given != TOKEN:
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


def ydl_opts(**extra):
    o = {"quiet": True, "no_warnings": True, "noprogress": True,
         "noplaylist": True, "playlist_items": "1", "socket_timeout": 20}
    if COOKIES:
        o["cookiefile"] = COOKIES
    o.update(extra)
    return o


def clean_url(u: str) -> str:
    u = (u or "").strip()
    if len(u) > 2048 or not re.match(r"^https?://\S+$", u, re.I):
        raise HTTPException(400, "invalid_url")
    return u


def error_code(e: Exception) -> str:
    m = str(e).lower()
    if "unsupported url" in m:
        return "unsupported"
    if any(k in m for k in ("login", "private", "sign in", "cookies", "age")):
        return "private"
    if "requested format" in m:
        return "format"
    if any(k in m for k in ("timed out", "unable to download", "http error", "network")):
        return "network"
    return "generic"


def short_msg(e: Exception) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "")[:300]


def first_entry(info: dict) -> dict:
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise yt_dlp.utils.DownloadError("No media found in this link")
        return entries[0]
    return info


def est_size(f: Optional[dict], duration) -> Optional[float]:
    if not f:
        return None
    s = f.get("filesize") or f.get("filesize_approx")
    if not s and f.get("tbr") and duration:
        s = f["tbr"] * 1000 / 8 * duration
    return s or None


def has_audio(f):
    return f.get("acodec") != "none"


def has_video(f):
    return f.get("vcodec") != "none" and f.get("ext") not in ("mhtml",)


def build_choices(info: dict) -> dict:
    dur = info.get("duration")
    fmts = info.get("formats") or [info]
    audio_only = [f for f in fmts if has_audio(f) and f.get("vcodec") == "none"]
    best_audio = max(audio_only, key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)
    audio_size = est_size(best_audio, dur)

    by_h: dict = {}
    for f in fmts:
        if not has_video(f):
            continue
        h = f.get("height") or 0
        by_h.setdefault(h, []).append(f)

    videos = []
    for h, cands in by_h.items():
        best = max(cands, key=lambda f: (f.get("ext") == "mp4", f.get("tbr") or 0, f.get("fps") or 0))
        size = est_size(best, dur)
        if size and not has_audio(best) and audio_size:
            size += audio_size
        videos.append({
            "height": h,
            "label": f"{h}p" if h else None,
            "fps": round(best["fps"]) if best.get("fps") else None,
            "size": round(size) if size else None,
        })
    videos.sort(key=lambda v: v["height"], reverse=True)

    has_any_audio = any(has_audio(f) for f in fmts)
    audios = [{"bitrate": b, "size": round(b * 1000 / 8 * dur) if dur else None}
              for b in AUDIO_BITRATES] if has_any_audio else []
    return {"videos": videos, "audios": audios}


# ---------------------------------------------------------------- API
class InfoReq(BaseModel):
    url: str


class DownloadReq(BaseModel):
    url: str
    kind: str                       # "video" | "audio"
    height: Optional[int] = None    # for video; 0 = original/best
    bitrate: Optional[int] = None   # for audio


@app.post("/api/info")
def api_info(req: InfoReq):
    url = clean_url(req.url)
    try:
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            info = first_entry(ydl.extract_info(url, download=False))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(422, {"code": error_code(e), "message": short_msg(e)})
    return {
        "title": info.get("title") or info.get("id") or "video",
        "uploader": info.get("uploader") or info.get("channel"),
        "platform": info.get("extractor_key"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        **build_choices(info),
    }


@app.post("/api/download")
def api_download(req: DownloadReq):
    url = clean_url(req.url)
    if req.kind not in ("video", "audio"):
        raise HTTPException(400, "invalid_kind")
    if req.kind == "audio" and req.bitrate not in AUDIO_BITRATES:
        raise HTTPException(400, "invalid_bitrate")
    jid = uuid.uuid4().hex[:12]
    jobs[jid] = {"id": jid, "phase": "queued", "percent": 0.0, "speed": None, "eta": None,
                 "downloaded": None, "total": None, "part": 0, "parts": 1,
                 "filename": None, "error": None, "message": None,
                 "created": time.time(), "cancel": False}
    threading.Thread(target=run_job, args=(jid, url, req), daemon=True).start()
    return {"id": jid}


def public(j: dict) -> dict:
    return {k: v for k, v in j.items() if k not in ("cancel", "path", "created")}


@app.get("/api/jobs/{jid}")
def api_job(jid: str):
    j = jobs.get(jid) or _404()
    return public(j)


@app.get("/api/jobs/{jid}/events")
async def api_events(jid: str):
    jobs.get(jid) or _404()

    async def stream():
        last, idle = None, 0.0
        while True:
            j = jobs.get(jid)
            if not j:
                break
            snap = json.dumps(public(j), ensure_ascii=False)
            if snap != last:
                yield f"data: {snap}\n\n"
                last, idle = snap, 0.0
            elif idle > 15:
                yield ": ping\n\n"
                idle = 0.0
            if j["phase"] in TERMINAL:
                break
            await asyncio.sleep(0.4)
            idle += 0.4

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.delete("/api/jobs/{jid}")
def api_cancel(jid: str):
    j = jobs.get(jid) or _404()
    j["cancel"] = True
    if j["phase"] == "queued":
        j["phase"] = "cancelled"
    return {"ok": True}


@app.get("/api/jobs/{jid}/file")
def api_file(jid: str):
    j = jobs.get(jid) or _404()
    p = j.get("path")
    if j["phase"] != "done" or not p or not Path(p).exists():
        raise HTTPException(404, "not_ready")
    return FileResponse(p, filename=j["filename"], media_type="application/octet-stream")


def _404():
    raise HTTPException(404, "not_found")


# ---------------------------------------------------------------- worker
def run_job(jid: str, url: str, req: DownloadReq):
    job = jobs[jid]
    with slots:
        if job["cancel"]:
            job["phase"] = "cancelled"
            return
        work = DL_DIR / jid
        work.mkdir(parents=True, exist_ok=True)
        job["phase"] = "preparing"

        if req.kind == "video":
            h = req.height or 0
            if h:
                fmt = (f"bv[height={h}][ext=mp4]+ba[ext=m4a]/bv[height={h}]+ba/b[height={h}]"
                       f"/bv[height<={h}]+ba/b[height<={h}]/b")
            else:
                fmt = "bv[ext=mp4]+ba[ext=m4a]/bv+ba/b"
            extra = {"format": fmt, "merge_output_format": "mp4"}
        else:
            extra = {"format": "ba/b", "postprocessors": [{
                "key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                "preferredquality": str(req.bitrate)}]}

        state = {"seen": [], "weights": [1.0], "post": False}

        def check_cancel():
            if job["cancel"]:
                raise yt_dlp.utils.DownloadCancelled("cancelled")

        def progress(d):
            check_cancel()
            if d["status"] != "downloading":
                return
            fn = d.get("filename")
            if fn not in state["seen"]:
                state["seen"].append(fn)
            idx = min(state["seen"].index(fn), len(state["weights"]) - 1)
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            if total:
                frac = min(done / total, 1.0)
            elif d.get("fragment_count"):
                frac = (d.get("fragment_index") or 0) / d["fragment_count"]
            else:
                frac = 0.0
            share = 92.0 if state["post"] else 100.0
            w = state["weights"]
            overall = (sum(w[:idx]) + w[idx] * frac) * share
            vc = (d.get("info_dict") or {}).get("vcodec")
            job.update(
                phase="downloading_audio" if (vc == "none" and req.kind == "video") else "downloading",
                percent=round(min(overall, share), 1), speed=d.get("speed"), eta=d.get("eta"),
                downloaded=done, total=total, part=idx + 1, parts=len(w))

        def post(d):
            check_cancel()
            if d["status"] == "started":
                name = d.get("postprocessor") or ""
                if name == "Merger":
                    job.update(phase="merging", percent=95.0, speed=None, eta=None)
                elif name == "ExtractAudio":
                    job.update(phase="converting", percent=95.0, speed=None, eta=None)
                elif name not in ("MoveFiles",):
                    job.update(phase="processing", speed=None, eta=None)

        opts = ydl_opts(outtmpl=str(work / "%(title).90B.%(ext)s"), progress_hooks=[progress],
                        postprocessor_hooks=[post], **extra)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = first_entry(ydl.extract_info(url, download=False))
                check_cancel()
                req_fmts = info.get("requested_formats") or [info]
                sizes = [est_size(f, info.get("duration")) or 0 for f in req_fmts]
                tot = sum(sizes)
                state["weights"] = [s / tot for s in sizes] if tot and all(sizes) \
                    else [1 / len(req_fmts)] * len(req_fmts)
                state["post"] = len(req_fmts) > 1 or req.kind == "audio"
                job["parts"] = len(req_fmts)
                ydl.process_ie_result(info, download=True)

            files = [p for p in work.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
            if not files:
                raise RuntimeError("No output file was produced")
            out = max(files, key=lambda p: p.stat().st_size)
            title = re.sub(r'[\\/:*?"<>|\r\n]+', " ", info.get("title") or "nazzel").strip()[:90]
            tag = f"{info.get('height')}p" if req.kind == "video" and info.get("height") \
                else (f"{req.bitrate}kbps" if req.kind == "audio" else "")
            job.update(phase="done", percent=100.0, speed=None, eta=None, path=str(out),
                       total=out.stat().st_size,
                       filename=f"{title}{' - ' + tag if tag else ''}{out.suffix}")
        except yt_dlp.utils.DownloadCancelled:
            job.update(phase="cancelled")
            shutil.rmtree(work, ignore_errors=True)
        except Exception as e:  # noqa: BLE001
            if job["cancel"]:
                job.update(phase="cancelled")
            else:
                job.update(phase="error", error=error_code(e), message=short_msg(e))
            shutil.rmtree(work, ignore_errors=True)


def janitor():
    while True:
        time.sleep(300)
        now = time.time()
        for jid, j in list(jobs.items()):
            if j["phase"] in TERMINAL and now - j["created"] > FILE_TTL:
                shutil.rmtree(DL_DIR / jid, ignore_errors=True)
                jobs.pop(jid, None)
        for d in DL_DIR.iterdir():
            if d.is_dir() and d.name not in jobs and now - d.stat().st_mtime > FILE_TTL:
                shutil.rmtree(d, ignore_errors=True)


threading.Thread(target=janitor, daemon=True).start()
app.mount("/", StaticFiles(directory=BASE / "static", html=True), name="static")
