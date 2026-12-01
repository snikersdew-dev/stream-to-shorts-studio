#!/usr/bin/env python3
"""Evidence Room — one shared cache of what was already downloaded from a stream.

Idea from OpenShorts (source_cache.py, MIT): the same video is often fetched again —
a second search over a past stream, manual marks after the automatic search, the same VOD
added twice. Every repeat used to download again. Now:

  * the sound and the chat of a past stream are kept once per video id;
  * every downloaded piece (yt-dlp --download-sections) is kept with its time range;
    a later request inside an already downloaded range is cut locally in seconds
    instead of going back to Twitch/YouTube.

Files are hard links (no extra disk space while the original piece exists).
Lives in <streams>/_cache/<video id>/, entries older than cache_days (7) are removed and the
whole cache is kept under cache_max_gb (40), least recently used out first.
Everything is best effort: on any problem the caller simply downloads as before.

  python er_cache.py        # show what is cached
"""
import json, os, re, shutil, subprocess, sys, time
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import er_clip as E


def video_key(url):
    """'tw_2932305259' / 'yt_qSyo5d-dVzA' for a Twitch VOD / YouTube video, else None (live, channel, file)."""
    try:
        u = urlparse(str(url or "").strip())
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if host.endswith("twitch.tv"):
        m = re.match(r"^/(?:[^/]+/)?videos?/(\d+)", u.path or "")
        return f"tw_{m.group(1)}" if m else None
    if host.endswith("youtube.com") or host == "youtu.be":
        if host == "youtu.be":
            vid = (u.path or "").strip("/")
        else:
            vid = (parse_qs(u.query).get("v") or [""])[0]
            if not vid:
                m = re.match(r"^/(?:live|shorts|embed)/([\w-]{11})", u.path or "")
                vid = m.group(1) if m else ""
        return f"yt_{vid}" if re.fullmatch(r"[\w-]{11}", vid or "") else None
    return None


def root(cfg=None):
    d = E.streams_dir(cfg) / "_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _dir(url, cfg=None, make=True):
    k = video_key(url)
    if not k:
        return None
    d = root(cfg) / k
    if make:
        d.mkdir(exist_ok=True)
    return d if d.exists() else None


def link(src, dst):
    """Hard link (same disk, no extra space), else copy."""
    src, dst = Path(src), Path(dst)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)
    return dst


def _index(d):
    try:
        return json.loads((d / "index.json").read_text())
    except Exception:
        return {"pieces": []}


def _save_index(d, idx):
    tmp = d / f".index.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(idx)); os.replace(tmp, d / "index.json")


def _touch(d):
    try:
        os.utime(d)
    except OSError:
        pass


# ------------------------------------------------------------ sound and chat of a whole stream
def get_file(url, name, dest, cfg=None):
    """Cached whole-stream file (e.g. 'vod_audio.m4a', 'vod_chat.json') -> linked into dest. Path or None."""
    d = _dir(url, cfg, make=False)
    if not d:
        return None
    hits = sorted(d.glob(name))
    if not hits:
        return None
    _touch(d)
    out = link(hits[0], Path(dest) / hits[0].name)
    print(f"cache: {hits[0].name} reused", flush=True)
    return out


def put_file(url, path, cfg=None):
    try:
        d = _dir(url, cfg)
        if d and Path(path).exists():
            link(path, d / Path(path).name)
            cleanup(cfg)
    except Exception as e:
        print("cache put:", e, flush=True)


# ------------------------------------------------------------ pieces
def height_of(fmt):
    m = re.search(r"height<=(\d+)", fmt or "")
    return int(m.group(1)) if m else 1080


def get_piece(url, a, b, out, cfg=None, height=1080):
    """If [a, b] (seconds of the stream) lies inside a cached piece of at least this quality,
    cut it into `out` locally and return True."""
    try:
        d = _dir(url, cfg, make=False)
        if not d:
            return False
        idx = _index(d)
        for p in sorted(idx["pieces"], key=lambda p: p["b"] - p["a"]):
            f = d / p["file"]
            if p["a"] <= a + 0.05 and p["b"] >= b - 0.05 and p.get("h", 1080) >= height and f.exists():
                cfg = cfg or E.load_cfg()
                if abs(p["a"] - a) < 0.05 and abs(p["b"] - b) < 0.05:
                    link(f, out)
                else:
                    E.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a - p['a']:.3f}", "-i", str(f),
                           "-t", f"{b - a:.3f}", *E.venc(cfg, "temp"), "-c:a", "aac", "-b:a", "192k",
                           "-movflags", "+faststart", str(out)])
                _touch(d)
                print(f"cache: {E.ts(a)}-{E.ts(b)} cut from an already downloaded piece", flush=True)
                return Path(out).exists()
    except Exception as e:
        print("cache get:", e, flush=True)
    return False


def put_piece(url, a, b, path, cfg=None, height=1080):
    try:
        d = _dir(url, cfg)
        if not d or not Path(path).exists():
            return
        idx = _index(d)
        name = f"p_{a:.2f}_{b:.2f}_{height}.mp4"
        link(path, d / name)
        idx["pieces"] = [p for p in idx["pieces"] if p["file"] != name] + [
            {"a": round(a, 2), "b": round(b, 2), "h": height, "file": name, "t": time.time()}]
        _save_index(d, idx)
        cleanup(cfg)
    except Exception as e:
        print("cache put:", e, flush=True)


# ------------------------------------------------------------ housekeeping
_LAST_CLEAN = {"t": 0}


def cleanup(cfg=None, force=False):
    if not force and time.time() - _LAST_CLEAN["t"] < 600:
        return
    _LAST_CLEAN["t"] = time.time()
    cfg = cfg or E.load_cfg()
    r = root(cfg)
    max_age = cfg.get("cache_days", 7) * 86400
    max_bytes = cfg.get("cache_max_gb", 40) * 1024 ** 3
    dirs = [d for d in r.iterdir() if d.is_dir()]
    for d in dirs:
        if time.time() - d.stat().st_mtime > max_age:
            shutil.rmtree(d, ignore_errors=True)
    dirs = sorted((d for d in r.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime)

    def size(d):
        return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
    sizes = {d: size(d) for d in dirs}
    total = sum(sizes.values())
    for d in dirs:
        if total <= max_bytes:
            break
        total -= sizes[d]
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    r = root()
    tot = 0
    for d in sorted(r.iterdir()):
        if d.is_dir():
            s = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            tot += s
            idx = _index(d)
            print(f"{d.name:24} {s / 1e9:6.2f} GB  pieces {len(idx['pieces'])}  "
                  f"files {', '.join(f.name for f in d.glob('vod_*'))}")
    print(f"total {tot / 1e9:.2f} GB in {r}")
