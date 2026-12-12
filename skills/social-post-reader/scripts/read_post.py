#!/usr/bin/env python3
"""Read a social media post (or a local video/image file) and write a report.

Usage:
    python read_post.py <url-or-file> [--out DIR] [--model small] [--cookies FILE]
                        [--no-video] [--force-transcribe] [--max-frames 12]

What it does, in order, keeping going when a step fails:
  1. Metadata + caption via yt-dlp (title, author, date, stats, description).
  2. Platform captions/subtitles when the site has them (YouTube etc.).
  3. Downloads the media (video, or every file of a carousel).
  4. Transcribes speech locally with faster-whisper (free, no API key).
  5. Grabs evenly spaced frames + 2x2 contact sheets so on-screen text and
     visuals can be read by looking at the images.
  6. If yt-dlp can't handle the link (blocked, login wall, or not a video
     page), fetches the page itself and pulls the title, preview/caption meta
     tags, visible text and any embedded videos (which it then tries too).

Everything ends up in <out>/report.md; the path is printed on the last line.
Only free, local tools are used. Missing Python packages are pip-installed on
first run; ffmpeg must be installed on the system.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import html
import html.parser
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".3gp", ".ts"}
AUDIO_EXT = {".m4a", ".mp3", ".aac", ".ogg", ".opus", ".wav", ".flac"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".bmp"}
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


# --------------------------------------------------------------------------- deps
def ensure(pkg: str, module: str):
    try:
        return importlib.import_module(module)
    except ImportError:
        pass
    base = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", pkg]
    for extra in ([], ["--user"], ["--break-system-packages"]):
        if subprocess.run(base + extra, capture_output=True).returncode == 0:
            break
    importlib.invalidate_caches()
    return importlib.import_module(module)


def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


# --------------------------------------------------------------------------- helpers
def explain_error(msg: str) -> str:
    m = msg.lower()
    if "ip address is blocked" in m or "blocked from accessing" in m:
        return "The site blocks this computer's network (common for cloud servers)."
    if "sign in" in m or "login" in m or "log in" in m or "cookies" in m or "empty media response" in m:
        return "The site wants a logged-in account to show this post to automated tools."
    if "403" in m or "forbidden" in m:
        return "The site refused the download from this network."
    if "429" in m or "too many requests" in m:
        return "The site is rate-limiting requests right now; trying later may work."
    if "unsupported url" in m:
        return "Not a page yt-dlp knows as a video post (handled as a normal web page instead)."
    if "private" in m:
        return "The post is private."
    if "unavailable" in m or "removed" in m or "not available" in m or "404" in m:
        return "The post looks deleted, region-locked or otherwise unavailable."
    return "Unclassified error (see the raw message)."


def short(msg: str, n: int = 300) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(msg)).strip()
    return msg if len(msg) <= n else msg[:n] + "..."


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def clean_vtt(path: str) -> str:
    """Subtitle file -> plain text, with the rolling duplicates of auto-captions removed."""
    out: list[str] = []
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if (not line or line == "WEBVTT" or "-->" in line or line.isdigit()
                or re.match(r"^(Kind|Language|NOTE|STYLE|Region):?", line)):
            continue
        line = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
        if line and (not out or line != out[-1]):
            out.append(line)
    text = " ".join(out)
    return re.sub(r"\s+", " ", text).strip()


def ffprobe(path: str) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
                        "-show_streams", path], capture_output=True, text=True)
    try:
        return json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        return {}


# --------------------------------------------------------------------------- media processing
def transcribe(path: str, model_name: str, notes: list[str]) -> list[tuple[float, float, str]] | None:
    np = ensure("numpy", "numpy")
    try:
        fw = ensure("faster-whisper", "faster_whisper")
    except Exception as e:  # noqa: BLE001
        notes.append(f"Speech transcription unavailable: could not install faster-whisper ({short(e)}).")
        return None
    # Decode with ffmpeg ourselves: avoids PyAV version mismatches inside faster-whisper.
    raw = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", path, "-vn", "-f", "s16le",
                          "-ac", "1", "-ar", "16000", "-"], capture_output=True).stdout
    if len(raw) < 16000:  # under half a second of audio
        return []
    audio = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    try:
        model = fw.WhisperModel(model_name, device="cpu", compute_type="int8")
        segs, info = model.transcribe(audio, vad_filter=True, beam_size=5)
        result = [(s.start, s.end, s.text.strip()) for s in segs if s.text.strip()]
        notes.append(f"Speech language detected by Whisper: {info.language} "
                     f"(confidence {info.language_probability:.0%}).")
        return result
    except Exception as e:  # noqa: BLE001
        notes.append(f"Speech transcription failed: {short(e)}")
        return None


def extract_frames(path: str, outdir: Path, duration: float, max_frames: int) -> tuple[list[str], list[str]]:
    outdir.mkdir(parents=True, exist_ok=True)
    if duration <= 0:
        duration = 1
    n = max(1, min(max_frames, int(duration // 2) + 1))
    frames: list[str] = []
    for i in range(n):
        t = duration * (i + 0.5) / n
        f = outdir / f"frame_{i + 1:02d}_{fmt_ts(t).replace(':', 'm')}s.jpg"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", f"{t:.2f}", "-i", path,
                        "-frames:v", "1", "-vf", "scale='min(1024,iw)':-2", "-q:v", "3", str(f)],
                       capture_output=True)
        if f.exists() and f.stat().st_size > 0:
            frames.append(str(f))
    sheets: list[str] = []
    for k in range(0, len(frames), 4):
        group = frames[k:k + 4]
        sheet = outdir / f"sheet_{k // 4 + 1:02d}.jpg"
        inputs: list[str] = []
        for g in group:
            inputs += ["-i", g]
        cells = len(group)
        layout = "|".join(["0_0", "w0_0", "0_h0", "w0_h0"][:cells])
        filt = "".join(f"[{j}:v]scale=640:-2,pad=640:ih:0:0[s{j}];" for j in range(cells))
        if cells == 1:
            filt += "[s0]copy[out]"
        else:
            filt += "".join(f"[s{j}]" for j in range(cells)) + f"xstack=inputs={cells}:layout={layout}:fill=black[out]"
        r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *inputs, "-filter_complex", filt,
                            "-map", "[out]", "-q:v", "3", str(sheet)], capture_output=True)
        if r.returncode == 0 and sheet.exists():
            sheets.append(str(sheet))
    return frames, sheets


def process_media(path: str, outdir: Path, args, notes: list[str], have_captions: str | None) -> dict:
    """Return {'kind', 'path', 'duration', 'transcript', 'frames', 'sheets'}."""
    ext = Path(path).suffix.lower()
    item: dict = {"path": path, "kind": "file", "duration": 0.0, "transcript": None,
                  "frames": [], "sheets": []}
    if ext in IMAGE_EXT:
        item["kind"] = "image"
        return item
    if not have_ffmpeg():
        notes.append("ffmpeg is not installed, so the video could not be transcribed or "
                     "turned into frames (install it: `brew install ffmpeg` / `sudo apt install ffmpeg`).")
        return item
    info = ffprobe(path)
    streams = info.get("streams", [])
    has_video = any(s.get("codec_type") == "video" and s.get("disposition", {}).get("attached_pic", 0) == 0
                    for s in streams)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    try:
        item["duration"] = float(info.get("format", {}).get("duration") or 0)
    except ValueError:
        pass
    item["kind"] = "video" if has_video else ("audio" if has_audio else "file")
    if has_video and item["duration"] < 0.5:  # a still image in a video container
        item["kind"] = "image"
    if has_audio:
        skip = have_captions == "manual" or (have_captions == "auto" and item["duration"] > 600)
        if skip and not args.force_transcribe:
            notes.append("Skipped local transcription because the platform's own captions were "
                         "available (use --force-transcribe to run Whisper anyway).")
        else:
            model = args.model or ("small" if item["duration"] <= 900 else "base")
            item["transcript"] = transcribe(path, model, notes)
    if has_video:
        stem = Path(path).stem
        item["frames"], item["sheets"] = extract_frames(path, outdir / "frames" / stem,
                                                        item["duration"], args.max_frames)
    return item


# --------------------------------------------------------------------------- yt-dlp
class Quiet:
    def __init__(self):
        self.errors: list[str] = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        self.errors.append(msg)


def ytdlp_extract(url: str, outdir: Path, args, notes: list[str]) -> dict:
    yt_dlp = ensure("yt-dlp", "yt_dlp")
    res: dict = {"info": None, "subs": [], "sub_kind": None, "files": [], "errors": []}
    base = {"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 30,
            "http_headers": {"User-Agent": UA}}
    if args.cookies:
        base["cookiefile"] = args.cookies

    # 1. metadata
    log = Quiet()
    try:
        with yt_dlp.YoutubeDL({**base, "logger": log, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        res["info"] = ydl.sanitize_info(info)
    except Exception as e:  # noqa: BLE001
        res["errors"].append(("metadata", short(e)))
        return res
    info = res["info"]
    (outdir / "metadata.json").write_text(json.dumps(info, indent=1, default=str)[:2_000_000])

    # 2. platform captions (original language + English only, to avoid rate limits)
    entries = info.get("entries") or [info]
    first = entries[0] if entries else info
    manual, auto = first.get("subtitles") or {}, first.get("automatic_captions") or {}
    want = [lang for lang in manual if lang.startswith("en") or lang.endswith("-orig")][:2] or list(manual)[:1]
    kind = "manual" if want else None
    if not want:
        want = [lang for lang in auto if lang.endswith("-orig")][:1] + [l for l in ("en",) if l in auto]
        kind = "auto" if want else None
    if want and info.get("_type") != "playlist":
        try:
            opts = {**base, "logger": Quiet(), "skip_download": True, "subtitleslangs": want,
                    "writesubtitles": kind == "manual", "writeautomaticsub": kind == "auto",
                    "subtitlesformat": "vtt/best", "outtmpl": str(outdir / "subs" / "captions.%(ext)s")}
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.process_ie_result(dict(info), download=True)
        except Exception as e:  # noqa: BLE001
            res["errors"].append(("captions", short(e)))
        res["subs"] = sorted(glob.glob(str(outdir / "subs" / "captions*.vtt")))
        res["sub_kind"] = kind if res["subs"] else None

    # 3. media download
    if not args.no_video:
        log = Quiet()
        opts = {**base, "logger": log,
                "format": "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b",
                "merge_output_format": "mp4",
                "outtmpl": str(outdir / "media" / "%(playlist_index|0)02d_%(id)s.%(ext)s"),
                "max_filesize": 1_500_000_000, "playlistend": 30, "ignoreerrors": True}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.process_ie_result(dict(info), download=True)
        except Exception as e:  # noqa: BLE001
            res["errors"].append(("download", short(e)))
        for m in log.errors:
            res["errors"].append(("download", short(m)))
        res["files"] = sorted(f for f in glob.glob(str(outdir / "media" / "*"))
                              if not f.endswith((".part", ".ytdl", ".json")))
        if not res["files"] and not any(k == "download" for k, _ in res["errors"]):
            res["errors"].append(("download", "No media file was produced."))
    return res


# --------------------------------------------------------------------------- web page fallback
class PageParser(html.parser.HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self.text: list[str] = []
        self.media: list[str] = []
        self.jsonld: list[str] = []
        self._skip = 0
        self._in_title = False
        self._in_jsonld = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            noise = key.endswith((":width", ":height", ":type", ":alt", ":card", ":site_name"))
            if key and a.get("content") and not noise and (key.startswith(("og:", "twitter:", "article:"))
                                                           or key in ("description", "author", "keywords")):
                self.meta.setdefault(key, a["content"])
        elif tag == "title":
            self._in_title = True
        elif tag == "script" and (a.get("type") or "").lower() == "application/ld+json":
            self._in_jsonld = True
        if tag in ("video", "source", "iframe", "embed") and a.get("src"):
            self.media.append(a["src"])
        if tag in self.SKIP:
            self._skip += 1
        if tag in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "section", "article", "tr"):
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag == "script":
            self._in_jsonld = False
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._in_jsonld:
            self.jsonld.append(data)
        elif not self._skip:
            self.text.append(data)


def fetch_page(url: str, notes: list[str]) -> dict | None:
    if not shutil.which("curl"):
        notes.append("curl is not installed, so the page itself could not be fetched.")
        return None
    r = subprocess.run(["curl", "-sSL", "--compressed", "-m", "40", "-A", UA,
                        "-H", "Accept-Language: en-US,en;q=0.9", "-w", "\n%{http_code} %{url_effective}", url],
                       capture_output=True)
    body = r.stdout.decode("utf-8", errors="replace")
    body, _, tail = body.rpartition("\n")
    code, _, final = tail.partition(" ")
    if r.returncode != 0:
        notes.append(f"Page fetch failed: {short(r.stderr.decode(errors='replace'))}")
        return None
    p = PageParser()
    try:
        p.feed(body)
    except Exception:  # noqa: BLE001
        pass
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.text))
    lines, seen = [], set()
    for line in (l.strip() for l in text.split("\n")):
        if line and line not in seen:
            seen.add(line)
            lines.append(line)
    media = [p.meta[k] for k in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream",
                                 "twitter:player") if k in p.meta]
    for m in p.media:
        if m.startswith("//"):
            m = "https:" + m
        if m.startswith("http"):
            media.append(m)
    for m in re.findall(r"https?://(?:www\.)?(?:youtube\.com/(?:embed/|watch\?v=|shorts/)|youtu\.be/|"
                        r"player\.vimeo\.com/video/|(?:www\.)?tiktok\.com/@[^\"'\s/]+/video/|"
                        r"(?:www\.)?instagram\.com/(?:reel|p)/)[A-Za-z0-9_\-]+", body):
        media.append(m)
    media = list(dict.fromkeys(media))
    return {"status": code, "final_url": final, "title": html.unescape(p.title.strip()),
            "meta": p.meta, "text": "\n".join(lines), "media": media, "preview": None}


def save_preview(page: dict, outdir: Path) -> None:
    """Download the page's preview image (for a social post this is usually the video thumbnail)."""
    img = page["meta"].get("og:image") or page["meta"].get("twitter:image")
    if not img or not shutil.which("curl"):
        return
    dest = outdir / "preview_image"
    r = subprocess.run(["curl", "-sSL", "-m", "30", "-A", UA, "-o", str(dest), img], capture_output=True)
    if r.returncode == 0 and dest.exists() and dest.stat().st_size > 500:
        head = dest.read_bytes()[:12]
        ext = ".png" if head.startswith(b"\x89PNG") else ".webp" if head[8:12] == b"WEBP" else \
            ".gif" if head.startswith(b"GIF") else ".jpg" if head.startswith(b"\xff\xd8") else None
        if ext:
            final = dest.with_suffix(ext)
            dest.rename(final)
            page["preview"] = str(final)
            return
    dest.unlink(missing_ok=True)


# --------------------------------------------------------------------------- oEmbed fallback
OEMBED = [
    (r"(youtube\.com|youtu\.be)/", "https://www.youtube.com/oembed?format=json&url="),
    (r"tiktok\.com/", "https://www.tiktok.com/oembed?url="),
    (r"(twitter\.com|x\.com)/", "https://publish.twitter.com/oembed?omit_script=1&url="),
    (r"vimeo\.com/", "https://vimeo.com/api/oembed.json?url="),
    (r"reddit\.com/", "https://www.reddit.com/oembed?url="),
]


def fetch_oembed(url: str, outdir: Path) -> dict | None:
    """Public embed-preview endpoints often still answer when the post page itself is blocked."""
    from urllib.parse import quote
    ep = next((e for pat, e in OEMBED if re.search(pat, url)), None)
    if not ep or not shutil.which("curl"):
        return None
    r = subprocess.run(["curl", "-sSL", "-m", "20", "-A", UA, ep + quote(url, safe="")], capture_output=True)
    try:
        data = json.loads(r.stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    out = {k: data[k] for k in ("title", "author_name", "author_url", "provider_name", "thumbnail_url")
           if data.get(k)}
    body = re.sub(r"<script.*?</script>", "", data.get("html") or "", flags=re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " ", body))
    text = re.sub(r"\s+", " ", text).strip()
    if text:
        out["embed_text"] = text
    if out.get("thumbnail_url"):
        dest = outdir / "thumbnail.jpg"
        subprocess.run(["curl", "-sSL", "-m", "30", "-A", UA, "-o", str(dest), out["thumbnail_url"]],
                       capture_output=True)
        if dest.exists() and dest.stat().st_size > 500:
            out["thumbnail_file"] = str(dest)
    return out if (out.keys() - {"provider_name"}) else None


# --------------------------------------------------------------------------- report
def render(src: str, outdir: Path, yd: dict | None, page: dict | None, items: list[dict],
           notes: list[str], embedded: list[tuple[str, str]], oembed: dict | None = None) -> str:
    L: list[str] = ["# Post report", "", f"- **Source:** {src}"]
    if oembed:
        L += ["", "## Embed preview (the site's public oEmbed info)", ""]
        names = {"title": "Title / caption", "author_name": "Author", "author_url": "Author link",
                 "provider_name": "Platform", "embed_text": "Post text",
                 "thumbnail_file": "Thumbnail (open it to see it)"}
        L += [f"- **{names[k]}:** {v}" for k, v in oembed.items() if k in names]
    info = (yd or {}).get("info") or {}
    if info:
        def g(k):
            return info.get(k)
        date = g("upload_date") or ""
        if re.fullmatch(r"\d{8}", date):
            date = f"{date[:4]}-{date[4:6]}-{date[6:]}"
        rows = [("Platform", g("extractor_key")), ("Title", g("title")),
                ("Author", " / ".join(str(x) for x in dict.fromkeys(
                    [g("uploader"), g("channel"), g("uploader_id")]) if x)),
                ("Posted", date), ("Duration", fmt_ts(g("duration")) if g("duration") else None),
                ("Views", g("view_count")), ("Likes", g("like_count")), ("Comments", g("comment_count")),
                ("Reposts", g("repost_count")), ("Link", g("webpage_url")),
                ("Items in post", len(info["entries"]) if info.get("entries") else None),
                ("Tags", ", ".join(g("tags") or [])[:300] or None),
                ("Music", " - ".join(x for x in (g("artist"), g("track")) if x) or None)]
        L += [f"- **{k}:** {v}" for k, v in rows if v not in (None, "", 0)]
        desc = g("description") or ""
        if not desc and info.get("entries"):
            desc = (info["entries"][0] or {}).get("description") or ""
        L += ["", "## Caption / description", "", desc.strip() or "_(none)_"]
        if g("chapters"):
            L += ["", "## Chapters", ""] + [f"- {fmt_ts(c['start_time'])} {c.get('title', '')}" for c in g("chapters")]
    if yd and yd.get("subs"):
        who = "auto-generated by the site" if yd["sub_kind"] == "auto" else "provided by the creator"
        L += ["", f"## Platform captions ({who})"]
        for s in yd["subs"]:
            L += ["", f"`{Path(s).name}`", "", clean_vtt(s)[:60000]]
    for it in items:
        name = Path(it["path"]).name
        L += ["", f"## Media: {name} ({it['kind']}" + (f", {fmt_ts(it['duration'])}" if it["duration"] else "") + ")",
              "", f"File: `{it['path']}`"]
        if it["transcript"] is not None:
            L += ["", "### Speech transcript (Whisper, local)", ""]
            if not it["transcript"]:
                L.append("_(no speech detected)_")
            else:
                buf, start = [], it["transcript"][0][0]
                for (s, e, t) in it["transcript"]:
                    if not buf:
                        start = s
                    buf.append(t)
                    if e - start >= 20:
                        L.append(f"[{fmt_ts(start)}] " + " ".join(buf))
                        buf = []
                if buf:
                    L.append(f"[{fmt_ts(start)}] " + " ".join(buf))
        if it["sheets"]:
            L += ["", "### Frames to look at (on-screen text and visuals)", "",
                  "Contact sheets, 4 frames each, in time order (left-right, top-bottom):"]
            L += [f"- `{s}`" for s in it["sheets"]]
            L += ["", "Individual frames (open these to read small text):"]
            L += [f"- `{f}`" for f in it["frames"]]
        if it["kind"] == "image":
            L += ["", "This is a still image: open the file above to read it."]
    for url, report in embedded:
        L += ["", f"## Embedded media found on the page: {url}", "", f"Separate report: `{report}`"]
    if page:
        L += ["", "## Web page", "", f"- **HTTP status:** {page['status']}",
              f"- **Final URL:** {page['final_url']}", f"- **Page title:** {page['title'] or '(none)'}"]
        for k, v in page["meta"].items():
            L.append(f"- **{k}:** {v[:500]}")
        if page.get("preview"):
            L.append(f"- **Preview image (open it to see it):** `{page['preview']}`")
        if page["media"]:
            L += ["- **Media links on page:** " + ", ".join(page["media"][:10])]
        L += ["", "### Visible text", "", page["text"][:20000] or "_(no visible text: the page "
              "probably builds itself with JavaScript or hides content behind a login)_"]
    errs = (yd or {}).get("errors") or []
    if errs or notes:
        L += ["", "## Problems and notes", ""]
        for step, msg in errs:
            L.append(f"- **{step}:** {explain_error(msg)} Raw: `{msg}`")
        L += [f"- {n}" for n in notes]
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- main
def run(src: str, outdir: Path, args, depth: int = 0) -> Path:
    outdir.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []
    yd = page = None
    items: list[dict] = []
    embedded: list[tuple[str, str]] = []
    oembed = None

    if os.path.exists(src):
        files = [str(Path(src).resolve())]
    else:
        url = src if re.match(r"^[a-z]+://", src) else "https://" + src
        yd = ytdlp_extract(url, outdir, args, notes)
        files = yd["files"]
        info = yd.get("info") or {}
        if not info or info.get("extractor_key", "").lower() == "generic" or not files:
            if not info:
                oembed = fetch_oembed(url, outdir)
            page = fetch_page(url, notes)
            if page:
                save_preview(page, outdir)
            if page and depth == 0 and not files:
                for m in page["media"][:3]:
                    if m.rstrip("/") == url.rstrip("/"):
                        continue
                    sub = outdir / f"embedded_{len(embedded) + 1}"
                    rep = run(m, sub, args, depth + 1)
                    embedded.append((m, str(rep)))
    for f in files:
        items.append(process_media(f, outdir, args, notes, (yd or {}).get("sub_kind")))

    report = outdir / "report.md"
    report.write_text(render(src, outdir, yd, page, items, notes, embedded, oembed), encoding="utf-8")
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", help="Post URL or path to a local video/image file")
    ap.add_argument("--out", help="Output folder (default: a new folder in the system temp dir)")
    ap.add_argument("--model", help="Whisper model: tiny, base, small (default), medium, large-v3")
    ap.add_argument("--cookies", help="Netscape cookies.txt for sites that need a login (only if the user supplies it)")
    ap.add_argument("--no-video", action="store_true", help="Metadata and captions only; skip the media download")
    ap.add_argument("--force-transcribe", action="store_true", help="Run Whisper even when platform captions exist")
    ap.add_argument("--max-frames", type=int, default=12)
    args = ap.parse_args()

    slug = re.sub(r"[^A-Za-z0-9]+", "-", args.source)[-50:].strip("-") or "post"
    out = Path(args.out) if args.out else Path(tempfile.gettempdir()) / "social-post-reader" / \
        f"{dt.datetime.now():%Y%m%d-%H%M%S}-{slug}"
    t0 = time.time()
    report = run(args.source, out, args)
    print(f"Done in {time.time() - t0:.0f}s")
    print(f"REPORT: {report}")


if __name__ == "__main__":
    main()
