# نزّل · Nazzel

A small self-hosted link downloader. Paste a link from a social platform, choose a video quality or MP3 bitrate, watch the progress, then save the file.
It uses [yt-dlp](https://github.com/yt-dlp/yt-dlp), so it supports YouTube, Facebook, Instagram, TikTok, X, Vimeo, Reddit, SoundCloud and many other sites.

## Run with Docker (recommended)

```bash
docker compose up -d --build
```
Open `http://<server-ip>:8000` on your phone.

## Run without Docker

You need Python 3.10 or newer and **ffmpeg** on your PATH.

```bash
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

## Settings (environment variables)

| Variable | Default | What it does |
|---|---|---|
| `NAZZEL_MAX_JOBS` | `2` | Number of downloads that run at once (the rest wait in a queue) |
| `NAZZEL_FILE_TTL` | `3600` | Seconds before a finished file is deleted from the server |
| `NAZZEL_DOWNLOAD_DIR` | `./downloads` | Where files are stored while they are being prepared |
| `NAZZEL_TOKEN` | — | When set, the app asks for this token once and stores it in the browser |
| `NAZZEL_COOKIES` | — | Path to a Netscape `cookies.txt` file for posts that need a login (private Instagram, age-restricted videos) |

**If the server is reachable from the internet, set `NAZZEL_TOKEN`.** Without it, anyone who finds the URL can use your bandwidth.

## How it works

| Endpoint | Purpose |
|---|---|
| `POST /api/info` `{url}` | Title, thumbnail, duration, video qualities (height, fps, estimated size) and MP3 options |
| `POST /api/download` `{url, kind:"video", height}` or `{url, kind:"audio", bitrate:128\|192\|320}` | Starts a job and returns `{id}` |
| `GET /api/jobs/{id}/events` | Server-sent events: `phase`, `percent`, `speed`, `eta`, `part/parts` |
| `GET /api/jobs/{id}/file` | The finished file |
| `DELETE /api/jobs/{id}` | Cancels the job |

Phases: `queued` → `preparing` → `downloading` → `downloading_audio` → `merging` / `converting` → `done` (or `error` / `cancelled`).
Video is saved as MP4. When the video and audio arrive as separate streams, they are merged into one file.

## When a site stops working

Platforms change often. Update yt-dlp: `pip install -U yt-dlp`. The Docker image does this automatically each time the container starts.

---
Personal use only. Download only content you have the right to download.
