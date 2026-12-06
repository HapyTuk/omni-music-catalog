import asyncio
import base64
import difflib
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("omni-backend")

AUDIO_CACHE_DIR = Path("/tmp/audio_cache")
LYRICS_CACHE_DIR = Path("/tmp/lyrics_cache")
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
LYRICS_CACHE_DIR.mkdir(parents=True, exist_ok=True)

MAX_AUDIO_CACHE_BYTES = 250 * 1024 * 1024  # 250 MB for Render Free ephemeral disk
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.getenv("GITHUB_REPO", "HapyTuk/omni-music-catalog").strip()

app = FastAPI(title="OmniMusic Cloud Backend", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

track_locks: Dict[str, asyncio.Lock] = {}


def get_track_lock(key: str) -> asyncio.Lock:
    if key not in track_locks:
        track_locks[key] = asyncio.Lock()
    return track_locks[key]


def normalize_key(artist: str, title: str) -> str:
    clean_a = re.sub(r"\s+", " ", (artist or "").strip().lower())
    clean_t = re.sub(r"\s+", " ", (title or "").strip().lower())
    return hashlib.sha256(f"{clean_a}|{clean_t}".encode("utf-8")).hexdigest()[:20]


def clean_query_parts(artist: str, title: str) -> tuple[str, str]:
    primary_artist = re.split(r"\s*(?:,|&|feat\.|ft\.|•|\s+[xXхХ]\s+)\s*", artist or "", flags=re.I)[0].strip()
    clean_title = re.sub(r"\((?:feat|ft|prod)\.?[^)]*\)", "", title or "", flags=re.I)
    clean_title = re.sub(r"\[[^\]]*\]", "", clean_title)
    clean_title = re.sub(r"\s+", " ", clean_title).strip()
    return primary_artist or (artist or "").strip(), clean_title or (title or "").strip()


def find_cached_audio(key: str) -> Optional[Path]:
    for ext in ("m4a", "mp3", "opus", "webm", "ogg"):
        p = AUDIO_CACHE_DIR / f"{key}.{ext}"
        if p.exists() and p.stat().st_size > 20_000:
            p.touch()
            return p
    return None


def prune_audio_cache():
    try:
        files = [p for p in AUDIO_CACHE_DIR.iterdir() if p.is_file()]
        total = sum(p.stat().st_size for p in files)
        if total <= MAX_AUDIO_CACHE_BYTES:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files:
            if total <= int(MAX_AUDIO_CACHE_BYTES * 0.7):
                break
            sz = p.stat().st_size
            p.unlink(missing_ok=True)
            total -= sz
    except Exception as e:
        log.warning("Cache prune error: %s", e)


def _score_entry(entry: dict, target_duration: int, artist: str, title: str) -> float:
    dur = int(entry.get("duration") or 0)
    if dur < 20 or dur > 900:
        return -1000.0
    score = 0.0
    entry_title = (entry.get("title") or "").lower()
    uploader = (entry.get("uploader") or entry.get("artist") or "").lower()
    combined = f"{entry_title} {uploader}"

    for token in re.findall(r"[a-zа-яё0-9]{2,}", title.lower()):
        if token in combined:
            score += 15.0
    for token in re.findall(r"[a-zа-яё0-9]{2,}", artist.lower()):
        if token in combined:
            score += 12.0

    if target_duration > 15:
        diff = abs(dur - target_duration)
        if diff <= 5:
            score += 35.0
        elif diff <= 15:
            score += 20.0
        elif diff <= 35:
            score += 5.0
        else:
            score -= min(40.0, diff * 0.4)

    q_lower = f"{artist} {title}".lower()
    for bad in ("cover", "karaoke", "instrumental", "1 hour", "10 hours", "reaction", "live"):
        if bad in entry_title and bad not in q_lower:
            score -= 25.0
    return score


def _download_best_audio_sync(key: str, artist: str, title: str, target_duration: int) -> Optional[Dict[str, Any]]:
    cached = find_cached_audio(key)
    if cached:
        return {"path": cached, "source": "OmniCloud Cache", "duration": target_duration}

    primary_artist, clean_title = clean_query_parts(artist, title)
    full_query = f"{artist} {title}".strip()
    clean_query = f"{primary_artist} {clean_title}".strip()

    search_plans = [
        ("SoundCloud", f"scsearch3:{full_query}"),
        ("YouTube", f"ytsearch4:{full_query} audio"),
    ]
    if clean_query.lower() != full_query.lower():
        search_plans.append(("SoundCloud", f"scsearch3:{clean_query}"))
        search_plans.append(("YouTube", f"ytsearch3:{clean_query} audio"))

    out_tmpl = str(AUDIO_CACHE_DIR / f"{key}.%(ext)s")
    best_url = None
    best_source = None
    best_dur = target_duration
    best_score = -999.0

    search_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": True,
        "socket_timeout": 8,
        "ignoreerrors": True,
    }

    for source_name, query_str in search_plans:
        try:
            with yt_dlp.YoutubeDL(search_opts) as ydl:
                info = ydl.extract_info(query_str, download=False)
                entries = (info or {}).get("entries") or []
                for entry in entries:
                    if not entry:
                        continue
                    url = entry.get("url") or entry.get("webpage_url")
                    if not url:
                        continue
                    sc = _score_entry(entry, target_duration, primary_artist, clean_title)
                    if source_name == "YouTube":
                        sc += 3.0
                    if sc > best_score:
                        best_score = sc
                        best_url = url
                        best_source = source_name
                        best_dur = int(entry.get("duration") or target_duration or 0)
            if best_url and best_score >= 45.0:
                break
        except Exception as e:
            log.warning("Search failed (%s): %s", query_str, e)

    if not best_url:
        return None

    dl_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio[ext=webm]/bestaudio/best",
        "outtmpl": out_tmpl,
        "noplaylist": True,
        "socket_timeout": 12,
        "retries": 2,
        "max_filesize": 20 * 1024 * 1024,
    }

    try:
        with yt_dlp.YoutubeDL(dl_opts) as ydl:
            info = ydl.extract_info(best_url, download=True)
            if info and info.get("duration"):
                best_dur = int(info["duration"])
    except Exception as e:
        log.error("Download failed for %s: %s", best_url, e)
        return None

    downloaded = find_cached_audio(key)
    if not downloaded:
        return None

    prune_audio_cache()
    return {"path": downloaded, "source": f"OmniCloud · {best_source}", "duration": best_dur}


def _norm_word(w: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]", "", (w or "").lower().replace("ё", "е"))


def _align_plain_lyrics_with_whisper_words(
    plain_lyrics: str,
    whisper_words: List[Dict[str, Any]],
    whisper_segments: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    raw_lines = [ln.strip() for ln in (plain_lyrics or "").splitlines() if ln.strip()]
    clean_lines = [ln for ln in raw_lines if not re.fullmatch(r"\[[^\]]+\]", ln)]

    # If no plain lyrics provided, return Whisper segments directly
    if not clean_lines:
        out: List[Dict[str, Any]] = []
        for seg in whisper_segments:
            txt = (seg.get("text") or "").strip()
            if not txt:
                continue
            s_ms = max(0, int(round(float(seg.get("start", 0.0)) * 1000)))
            e_ms = max(s_ms + 250, int(round(float(seg.get("end", 0.0)) * 1000)))
            seg_words = [
                {
                    "text": (w.get("word") or "").strip(),
                    "startMs": max(0, int(round(float(w.get("start", 0.0)) * 1000))),
                    "endMs": max(80, int(round(float(w.get("end", 0.0)) * 1000))),
                }
                for w in whisper_words
                if (w.get("word") or "").strip()
                and float(w.get("start", 0.0)) * 1000 >= s_ms - 120
                and float(w.get("end", 0.0)) * 1000 <= e_ms + 120
            ]
            out.append({"timeMs": s_ms, "endMs": e_ms, "text": txt, "words": seg_words})
        return out

    # Flatten plain lyrics tokens with (line_idx, raw_token, norm_token)
    lyric_tokens: List[tuple[int, str, str]] = []
    for li, ln in enumerate(clean_lines):
        for tok in ln.split():
            if tok.strip():
                lyric_tokens.append((li, tok, _norm_word(tok)))

    w_norm = [_norm_word(w.get("word") or "") for w in whisper_words]
    l_norm = [t[2] for t in lyric_tokens]

    # SequenceMatcher aligns human-written lyrics to Whisper word timestamps
    matcher = difflib.SequenceMatcher(None, l_norm, w_norm, autojunk=False)
    matched_times: List[Optional[tuple[int, int]]] = [None] * len(lyric_tokens)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                w = whisper_words[j1 + k]
                s_ms = max(0, int(round(float(w.get("start", 0.0)) * 1000)))
                e_ms = max(s_ms + 80, int(round(float(w.get("end", 0.0)) * 1000)))
                matched_times[i1 + k] = (s_ms, e_ms)
        elif tag == "replace" and (i2 - i1) > 0 and (j2 - j1) > 0:
            # Interpolate smoothly across replaced span using Whisper's exact span start..end
            span_start = max(0, int(round(float(whisper_words[j1].get("start", 0.0)) * 1000)))
            span_end = max(span_start + 120, int(round(float(whisper_words[j2 - 1].get("end", 0.0)) * 1000)))
            count = i2 - i1
            step = max(80, (span_end - span_start) // count)
            for k in range(count):
                s_ms = span_start + k * step
                e_ms = span_end if k == count - 1 else min(span_end, s_ms + step)
                matched_times[i1 + k] = (s_ms, max(s_ms + 80, e_ms))

    # Fill any remaining unmatched tokens by interpolating between nearest anchors
    anchors = [(idx, t) for idx, t in enumerate(matched_times) if t is not None]
    if not anchors:
        return []

    for idx in range(len(matched_times)):
        if matched_times[idx] is not None:
            continue
        prev_a = next((a for a in reversed(anchors) if a[0] < idx), None)
        next_a = next((a for a in anchors if a[0] > idx), None)
        if prev_a and next_a:
            p_idx, (_, p_end) = prev_a
            n_idx, (n_start, _) = next_a
            frac = (idx - p_idx) / max(1, (n_idx - p_idx))
            est = int(p_end + (n_start - p_end) * frac)
            matched_times[idx] = (max(0, est), max(80, est + 260))
        elif prev_a:
            p_idx, (_, p_end) = prev_a
            est = p_end + (idx - p_idx) * 260
            matched_times[idx] = (est, est + 260)
        elif next_a:
            n_idx, (n_start, _) = next_a
            est = max(0, n_start - (n_idx - idx) * 260)
            matched_times[idx] = (est, est + 260)

    # Reconstruct lines with word-level timings
    lines_words: Dict[int, List[Dict[str, Any]]] = {i: [] for i in range(len(clean_lines))}
    for idx, (li, raw_tok, _) in enumerate(lyric_tokens):
        st, en = matched_times[idx] or (0, 200)
        lines_words[li].append({"text": raw_tok, "startMs": st, "endMs": max(st + 80, en)})

    output: List[Dict[str, Any]] = []
    for li, ln in enumerate(clean_lines):
        ws = lines_words.get(li) or []
        if not ws:
            continue
        s_ms = ws[0]["startMs"]
        e_ms = max(s_ms + 250, ws[-1]["endMs"])
        output.append({"timeMs": s_ms, "endMs": e_ms, "text": ln, "words": ws})
    return output


async def _transcribe_groq_whisper(audio_path: Path, lang_hint: str) -> Optional[dict]:
    if not GROQ_API_KEY:
        return None
    send_path = audio_path
    tmp_mp3: Optional[Path] = None
    # Groq limit is 25 MB; compress only if > 18 MB
    if audio_path.stat().st_size > 18 * 1024 * 1024:
        tmp_mp3 = AUDIO_CACHE_DIR / f"{audio_path.stem}_groq.mp3"
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(audio_path), "-ac", "1", "-b:a", "48k", str(tmp_mp3)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
        if tmp_mp3.exists() and tmp_mp3.stat().st_size > 10_000:
            send_path = tmp_mp3

    try:
        async with httpx.AsyncClient(timeout=35.0) as client:
            with open(send_path, "rb") as f:
                files = {"file": (send_path.name, f, "audio/mpeg")}
                data = [
                    ("model", "whisper-large-v3-turbo"),
                    ("response_format", "verbose_json"),
                    ("timestamp_granularities[]", "word"),
                    ("timestamp_granularities[]", "segment"),
                    ("temperature", "0"),
                ]
                if lang_hint:
                    data.append(("language", lang_hint))
                r = await client.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                    files=files,
                    data=data,
                )
                if r.status_code == 200:
                    return r.json()
                log.warning("Groq HTTP %d: %s", r.status_code, r.text[:250])
                return None
    except Exception as e:
        log.error("Groq request failed: %s", e)
        return None
    finally:
        if tmp_mp3 and tmp_mp3.exists():
            tmp_mp3.unlink(missing_ok=True)


async def _fetch_github_cached_lyrics(key: str) -> Optional[dict]:
    if not GITHUB_REPO:
        return None
    url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/lyrics/{key}.json"
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.get(url)
            if r.status_code == 200:
                return r.json()
    except Exception:
        pass
    return None


async def _save_github_cached_lyrics(key: str, payload: dict):
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/lyrics/{key}.json"
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    encoded = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            existing = await client.get(api_url, headers=headers)
            body: Dict[str, Any] = {"message": f"Cache synced lyrics {key}", "content": encoded}
            if existing.status_code == 200:
                body["sha"] = existing.json().get("sha")
            await client.put(api_url, headers=headers, json=body)
    except Exception as e:
        log.warning("GitHub lyrics save failed: %s", e)


class SyncLyricsRequest(BaseModel):
    artist: str
    title: str
    duration: int = 0
    plain_lyrics: str = ""


@app.get("/")
@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "omni-music-backend",
        "groq_enabled": bool(GROQ_API_KEY),
    }


@app.get("/api/resolve")
async def resolve_track(
    artist: str = Query(..., min_length=1),
    title: str = Query(..., min_length=1),
    duration: int = Query(0),
):
    key = normalize_key(artist, title)
    lock = get_track_lock(key)
    async with lock:
        result = await asyncio.to_thread(_download_best_audio_sync, key, artist, title, duration)

    if not result:
        raise HTTPException(status_code=404, detail="Audio stream not found")

    return {
        "ok": True,
        "id": key,
        "stream_url": f"/api/proxy/{key}",
        "source": result["source"],
        "duration": result["duration"],
    }


@app.get("/api/proxy/{track_id}")
async def proxy_audio(track_id: str):
    if not re.fullmatch(r"[a-f0-9]{12,32}", track_id):
        raise HTTPException(status_code=400, detail="Invalid track id")
    audio_path = find_cached_audio(track_id)
    if not audio_path:
        raise HTTPException(status_code=404, detail="Cached audio expired")

    ext = audio_path.suffix.lower().lstrip(".")
    media_types = {
        "m4a": "audio/mp4",
        "mp3": "audio/mpeg",
        "opus": "audio/opus",
        "webm": "audio/webm",
        "ogg": "audio/ogg",
    }
    return FileResponse(
        path=str(audio_path),
        media_type=media_types.get(ext, "audio/mpeg"),
        filename=audio_path.name,
    )


@app.post("/api/sync-lyrics")
async def sync_lyrics(req: SyncLyricsRequest):
    key = normalize_key(req.artist, req.title)
    cache_file = LYRICS_CACHE_DIR / f"{key}.json"

    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    gh_cached = await _fetch_github_cached_lyrics(key)
    if gh_cached and gh_cached.get("lines"):
        cache_file.write_text(json.dumps(gh_cached, ensure_ascii=False), encoding="utf-8")
        return gh_cached

    if not GROQ_API_KEY:
        raise HTTPException(status_code=503, detail="GROQ_API_KEY not configured")

    lock = get_track_lock(key)
    async with lock:
        audio_info = await asyncio.to_thread(
            _download_best_audio_sync, key, req.artist, req.title, req.duration
        )

    if not audio_info:
        raise HTTPException(status_code=404, detail="Cannot download audio for lyrics alignment")

    t0 = time.time()
    lang_hint = "ru" if re.search(r"[а-яА-ЯёЁ]", f"{req.artist} {req.title} {req.plain_lyrics}") else "en"
    groq_res = await _transcribe_groq_whisper(audio_info["path"], lang_hint)
    if not groq_res:
        raise HTTPException(status_code=502, detail="Groq transcription failed")

    lines = _align_plain_lyrics_with_whisper_words(
        req.plain_lyrics,
        groq_res.get("words") or [],
        groq_res.get("segments") or [],
    )
    elapsed = round(time.time() - t0, 2)
    log.info("Groq-aligned '%s - %s' (%d lines) in %.2fs", req.artist, req.title, len(lines), elapsed)

    if not lines:
        raise HTTPException(status_code=422, detail="Alignment produced no lines")

    payload = {
        "ok": True,
        "source": "OmniSync AI",
        "elapsed_sec": elapsed,
        "lines": lines,
    }
    cache_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    asyncio.create_task(_save_github_cached_lyrics(key, payload))
    return payload
