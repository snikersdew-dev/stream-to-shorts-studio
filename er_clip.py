#!/usr/bin/env python3
"""Evidence Room clipper: long stream -> vertical shorts.

Commands:
  analyze VIDEO        transcribe (Whisper) + find loud moments -> VIDEO_work/
  render  VIDEO CLIPS  cut clips listed in CLIPS (json) -> out/CASE_###.mp4
  layout  VIDEO [SEC]  save a frame to check facecam position (config.json)
  studio               local web tool: watch a VOD, mark clips -> jobs/*.json
  prep    JOB.json     download marked pieces as raw material + review file for Claude
  final   JOB.json     render Claude's picks from jobs/<job>_final.json
"""
import json, os, subprocess, sys, math, re, shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
CFG_PATH = HERE / "config.json"
FONTS = HERE / "fonts"
OUT_W, OUT_H = 1080, 1920
CAM_V = 4      # webcam detection version: older meta is re-detected
TRACK_V = 6    # action tracking version: older tracks are recomputed


# ---------------------------------------------------------------- utils
def load_cfg():
    if not CFG_PATH.exists():                       # first run: start from the shipped defaults
        import shutil
        shutil.copyfile(HERE / "config.example.json", CFG_PATH)
    with open(CFG_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_cfg(cfg):
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- library (streamers / videos) + picks
LIB_PATH = HERE / "library.json"
JOBS = HERE / "jobs"


def code_version():
    """changes whenever the scripts are updated — running recordings restart onto new code"""
    return int(max((HERE / f).stat().st_mtime for f in ("er_clip.py", "er_live.py") if (HERE / f).exists()))


def ytdlp_cmd():
    """yt-dlp of this Python (the one pip updates), else the one on PATH"""
    import importlib.util
    return [sys.executable, "-m", "yt_dlp"] if importlib.util.find_spec("yt_dlp") else ["yt-dlp"]


def streams_dir(cfg=None):
    cfg = cfg or load_cfg()
    return Path(cfg.get("downloads_dir", str(HERE.parent / "streams"))).expanduser()


def lib_load():
    try:
        lib = json.loads(LIB_PATH.read_text(encoding="utf-8"))
    except Exception:
        lib = {}
    lib.setdefault("streamers", []); lib.setdefault("videos", [])
    return lib


def lib_save(lib):
    tmp = LIB_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(lib, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, LIB_PATH)


def streamer_for_stem(stem):
    lib = lib_load()
    v = next((v for v in lib["videos"] if v["id"] == stem), None)
    if not v:
        return None
    return next((s for s in lib["streamers"] if s["id"] == v["streamer"]), None)


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|]+', " ", str(s)).strip()
    return s or "unknown"


def streamer_dir(st, cfg=None, dated=False):
    """clips/<streamer>/ ; with dated=True -> clips/<streamer>/<YYYY-MM-DD of the render>/"""
    import time as _t
    cfg = cfg or load_cfg()
    base = Path(cfg.get("clips_dir", str(HERE.parent / "clips"))).expanduser()
    d = base / safe_name(st["name"]) if st else HERE / "out"
    if dated:
        d = d / _t.strftime("%Y-%m-%d")
    d.mkdir(parents=True, exist_ok=True)
    return d


class _Lock:
    """Exclusive file lock (several processes write the same picks / meta files)."""
    def __init__(self, path):
        self.path = Path(path)

    def __enter__(self):
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        import fcntl
        fcntl.flock(self.f, fcntl.LOCK_UN); self.f.close()


def final_path(stem):
    return JOBS / f"{stem}_final.json"


def read_picks(stem):
    fp = final_path(stem)
    if not fp.exists():
        return []
    try:
        picks = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:
        return []
    for i, p in enumerate(picks):
        p.setdefault("id", f"p{i + 1}")
    return picks


def write_picks(stem, picks):
    JOBS.mkdir(exist_ok=True)
    fp = final_path(stem)
    tmp = fp.with_suffix(".tmp")
    tmp.write_text(json.dumps(picks, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, fp)


def update_picks(stem, fn):
    """Read-modify-write the picks file under a lock; fn(picks) edits the list in place."""
    with _Lock(JOBS / f".{stem}.lock"):
        picks = read_picks(stem)
        fn(picks)
        write_picks(stem, picks)
        return picks


def meta_update(dest, entries):
    """Merge {seg_name: meta} into dest/meta.json under a lock."""
    dest = Path(dest)
    with _Lock(dest / ".meta.lock"):
        mp = dest / "meta.json"
        meta = json.loads(mp.read_text(encoding="utf-8")) if mp.exists() else {}
        meta.update(entries)
        tmp = mp.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        os.replace(tmp, mp)
        return meta


def run(cmd):
    print("$", " ".join(str(c) for c in cmd[:6]), "...")
    subprocess.run([str(c) for c in cmd], check=True, stdin=subprocess.DEVNULL)


_VT = None


def has_videotoolbox():
    """Apple's hardware H.264 encoder (M-series media engine) present in this ffmpeg?"""
    global _VT
    if _VT is None:
        try:
            enc = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
            _VT = "h264_videotoolbox" in enc and sys.platform == "darwin"
        except Exception:
            _VT = False
    return _VT


def venc(cfg, kind="final", crf=None, force_sw=False):
    """Video encoder args. config.json "encoder": "auto" (default: hardware on Mac) | "x264".
    kind: "final" = the Short itself, "temp" = intermediate pieces (fast, high bitrate)."""
    want = (cfg or {}).get("encoder", "auto")
    if not force_sw and want != "x264" and has_videotoolbox():
        br = {"final": cfg.get("vt_bitrate", "16M"), "temp": cfg.get("vt_bitrate_temp", "24M")}[kind]
        return ["-c:v", "h264_videotoolbox", "-b:v", br, "-maxrate", "30M", "-bufsize", "60M",
                "-profile:v", "high", "-pix_fmt", "yuv420p"]
    if kind == "final":
        return ["-c:v", "libx264", "-preset", cfg.get("x264_preset", "veryfast"),
                "-crf", str(crf if crf is not None else cfg.get("crf", 17)),
                "-maxrate", "25M", "-bufsize", "50M", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf if crf is not None else 18), "-pix_fmt", "yuv420p"]


def run_enc(cmd, cfg):
    """run() an ffmpeg command built with venc(); if the hardware encoder refuses, redo it in software."""
    try:
        run(cmd)
    except subprocess.CalledProcessError:
        if "h264_videotoolbox" not in [str(c) for c in cmd]:
            raise
        print("hardware encoder failed — retrying with libx264")
        cfg["encoder"] = "x264"     # in memory only: the outro of this clip must match for the concat
        i = [str(c) for c in cmd].index("-c:v")
        j = i + 1
        while j < len(cmd) and str(cmd[j]) != "-pix_fmt":
            j += 1
        run(cmd[:i] + venc(cfg, "final", force_sw=True) + cmd[j + 2:])


def probe(video):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,r_frame_rate:format=duration", "-of", "json", str(video)],
        check=True, capture_output=True, text=True).stdout
    j = json.loads(out)
    s = j["streams"][0]
    num, den = s["r_frame_rate"].split("/")
    return int(s["width"]), int(s["height"]), float(num) / float(den), float(j["format"]["duration"])


def work_dir(video):
    d = Path(video).with_suffix("")
    d = d.parent / (d.name + "_work")
    d.mkdir(exist_ok=True)
    return d


def ts(sec):
    sec = max(0, sec)
    h = int(sec // 3600); m = int(sec % 3600 // 60); s = sec % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


# ---------------------------------------------------------------- analyze
def extract_audio(video, wav):
    if wav.exists():
        return
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", video, "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", wav])


def transcribe(wav, out_json, cfg):
    if out_json.exists():
        print("transcript exists, skip")
        return json.load(open(out_json, encoding="utf-8"))
    try:
        import mlx_whisper
        res = mlx_whisper.transcribe(str(wav), path_or_hf_repo=cfg["whisper_model"],
                                     word_timestamps=True, condition_on_previous_text=False,
                                     task=cfg.get("task", "transcribe"),
                                     language=cfg.get("language") or None, verbose=False)
    except ImportError:
        from faster_whisper import WhisperModel
        model = WhisperModel(cfg.get("faster_whisper_model", "small"), compute_type="int8")
        segs, _ = model.transcribe(str(wav), word_timestamps=True,
                                   language=cfg.get("language") or None)
        res = {"segments": [{"start": s.start, "end": s.end, "text": s.text,
                             "words": [{"word": w.word, "start": w.start, "end": w.end}
                                       for w in (s.words or [])]} for s in segs]}
    data = {"segments": [{"start": s["start"], "end": s["end"], "text": s["text"].strip(),
                          "words": [{"w": w["word"].strip(), "s": round(w["start"], 2),
                                     "e": round(w["end"], 2)} for w in s.get("words", [])]}
                         for s in res["segments"]]}
    json.dump(data, open(out_json, "w", encoding="utf-8"), ensure_ascii=False)
    return data


def loudness(wav, step=1.0):
    import numpy as np, wave
    with wave.open(str(wav)) as w:
        sr = w.getframerate(); n = w.getnframes()
        a = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768
    hop = int(sr * step)
    k = len(a) // hop
    rms = np.sqrt((a[:k * hop].reshape(k, hop) ** 2).mean(axis=1) + 1e-9)
    db = 20 * np.log10(rms)
    return db


HYPE = {"LUL", "LULW", "OMEGALUL", "KEKW", "KEK", "LMAO", "LOL", "XD", "POG", "POGGERS", "POGCHAMP",
        "PAUSECHAMP", "MONKAS", "MONKAW", "WTF", "W", "L", "PEPELAUGH", "ICANT", "CLIP", "CLIPIT", "NO", "NOWAY",
        "OMG", "SHEESH", "HAHA", "HAHAHA", "AINTNOWAY", "DEAD", "BRO"}


def load_chat(video):
    """Twitch chat JSON (yt-dlp rechat or TwitchDownloader). Returns list of (sec, text) or []."""
    v = Path(video)
    cands = sorted(v.parent.glob(v.stem + "*chat*.json")) + sorted(v.parent.glob("*.rechat.json"))
    for c in cands:
        try:
            j = json.load(open(c, encoding="utf-8"))
        except Exception:
            continue
        com = j.get("comments", j) if isinstance(j, dict) else j
        out = []
        for m in com if isinstance(com, list) else []:
            t = m.get("content_offset_seconds")
            msg = m.get("message", {})
            body = msg.get("body") if isinstance(msg, dict) else msg
            if t is not None and body:
                out.append((float(t), str(body)))
        if out:
            print(f"chat: {len(out)} messages from {c.name}")
            return out
    return []


def chat_curve(chat, n_sec, lag):
    import numpy as np
    cnt = np.zeros(n_sec)
    for t, body in chat:
        i = int(t - lag)
        if 0 <= i < n_sec:
            words = body.upper().replace("!", " ! ").split()
            hype = any(w.strip("!?.") in HYPE for w in words) or (body.isupper() and len(body) > 3) or "!!" in body
            cnt[i] += 1.6 if hype else 1.0
    return cnt


def zscore_local(x, win_short=5, win_long=121):
    import numpy as np
    sm = np.convolve(x, np.ones(win_short) / win_short, mode="same")
    base = np.convolve(x, np.ones(win_long) / win_long, mode="same")
    dev = np.sqrt(np.convolve((x - base) ** 2, np.ones(win_long) / win_long, mode="same")) + 1e-6
    return (sm - base) / dev


def find_peaks(db, cfg, chat_cnt=None):
    import numpy as np
    score = zscore_local(db)
    if chat_cnt is not None and chat_cnt.sum() > 0:
        score = score + cfg.get("chat_weight", 1.0) * zscore_local(chat_cnt, 8, 181)
    order = np.argsort(-score)
    picked = []
    gap = cfg.get("min_gap_sec", 75)
    for i in order:
        if score[i] < cfg.get("min_score", 1.5):
            break
        if all(abs(i - p) >= gap for p, _ in picked):
            picked.append((int(i), float(score[i])))
        if len(picked) >= cfg.get("max_candidates", 20):
            break
    return sorted(picked)


def is_junk(seg):
    """Whisper hallucination on music/game audio: long segment of the same few words."""
    ws = seg["text"].split()
    if len(ws) < 6:
        return False
    uniq = len(set(ws)) / len(ws)
    return uniq < 0.35 or (seg["end"] - seg["start"] > 20 and uniq < 0.6)


def segs_between(data, a, b):
    return [s for s in data["segments"] if s["end"] >= a and s["start"] <= b and not is_junk(s)]


def analyze(video):
    import numpy as np
    cfg = load_cfg()
    wd = work_dir(video)
    wav = wd / "audio.wav"
    extract_audio(video, wav)
    data = transcribe(wav, wd / "transcript.json", cfg)
    with open(wd / "transcript.txt", "w", encoding="utf-8") as f:
        for s in data["segments"]:
            if not is_junk(s):
                f.write(f"[{ts(s['start'])}] {s['text']}\n")
    db = loudness(wav)
    chat = load_chat(video)
    lag = cfg.get("chat_lag_sec", 6)
    cc = chat_curve(chat, len(db), lag) if chat else None
    peaks = find_peaks(db, cfg, cc)
    before, after = cfg.get("ctx_before", 35), cfg.get("ctx_after", 20)
    with open(wd / "candidates.md", "w", encoding="utf-8") as f:
        f.write(f"# {Path(video).name} | chat: {'yes' if chat else 'no'}\n")
        for n, (sec, sc) in enumerate(peaks, 1):
            info = f"score {sc:.1f}"
            if cc is not None:
                base = max(0.2, float(np.median(cc[max(0, sec - 120):sec + 120])))
                info += f", chat x{cc[max(0, sec - 5):sec + 10].mean() / base:.1f}"
            f.write(f"\n## {n} @{int(sec)}s ({ts(sec)}) {info}\n")
            # merge transcript into ~6s lines to keep this file short
            line, l0 = [], None
            for s in segs_between(data, sec - before, sec + after):
                if l0 is None:
                    l0 = s["start"]
                line.append(s["text"])
                if s["end"] - l0 >= 6:
                    f.write(f"{int(l0)}-{int(s['end'])}: {' '.join(line)}\n"); line, l0 = [], None
            if line:
                f.write(f"{int(l0)}+: {' '.join(line)}\n")
            if chat:
                win = [b for t, b in chat if sec - 2 <= t - lag <= sec + 12]
                hype = [b for b in win if any(w.strip("!?.") in HYPE for w in b.upper().split()) or "!!" in b]
                msgs = (hype + [b for b in win if b not in hype])[:6]
                if msgs:
                    f.write("chat: " + " | ".join(m[:40] for m in msgs) + "\n")
    print(f"\nDone: {wd}/candidates.md ({len(peaks)} moments). Tell Claude it's ready.")


def fetch(url, section=None):
    """Download a Twitch/YouTube VOD (+ Twitch chat if available) into the project folder."""
    cfg = load_cfg()
    dest = Path(cfg.get("downloads_dir", str(HERE.parent / "streams"))).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    tmpl = str(dest / "%(uploader)s_%(id)s.%(ext)s")
    base = ["yt-dlp", "--no-playlist", "-o", tmpl]
    if cfg.get("cookies_browser"):
        base += ["--cookies-from-browser", cfg["cookies_browser"]]
    vid = base + ["-f", "bv*[height<=1080]+ba/b[height<=1080]", "--merge-output-format", "mp4"]
    if section:
        vid += ["--download-sections", f"*{section}"]
    run(vid + [url])
    name = subprocess.run(base + ["--print", "filename", "--merge-output-format", "mp4", url],
                          capture_output=True, text=True).stdout.strip().splitlines()[-1]
    video = Path(name).with_suffix(".mp4")
    if "twitch" in url:
        r = subprocess.run(base + ["--skip-download", "--write-subs", "--sub-langs", "rechat",
                                   "--sub-format", "json", url])
        if r.returncode != 0:
            print("chat not downloaded, continuing without chat")
    return video


# ---------------------------------------------------------------- overlays (PNG)
def font(name, size):
    from PIL import ImageFont
    return ImageFont.truetype(str(FONTS / name), size)


def png_stamp(text, path, cfg):
    from PIL import Image, ImageDraw
    f = font("Anton-Regular.ttf", 58)
    red = tuple(cfg["colors"]["red"])
    w = int(f.getlength(text) + 70)
    im = Image.new("RGBA", (w, 120), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((4, 4, w - 4, 116), radius=12, fill=(11, 11, 11, 150), outline=red + (240,), width=7)
    bb = f.getbbox(text)
    d.text(((w - (bb[2] - bb[0])) / 2 - bb[0], (120 - (bb[3] - bb[1])) / 2 - bb[1]), text,
           font=f, fill=red + (240,))
    im.rotate(-8, expand=True, resample=Image.BICUBIC).save(path)


def wrap(text, f, maxw):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if f.getlength(t) <= maxw or not cur:
            cur = t
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines


HOOK_STYLES = ("stamp", "caption", "tape", "meme", "neon")
HOOK_STYLE_RU = {"stamp": "Штамп", "caption": "Крупный текст", "tape": "Лента копов", "meme": "Мем-плашка", "neon": "Неон"}
_HOOK_KW = {
    "tape": "COP COPS POLICE ARREST ARRESTED WANTED JAIL BUSTED CHASE HEIST ROB ROBBERY ROBBED STARS SIRENS CUFFS "
            "CUFFED CRIME STOLE STEAL STOLEN BANK GUN GUNS SHOOTOUT SWAT FBI PRISON ESCAPE GETAWAY",
    "neon": "NIGHT VICE BEACH CAR CARS DRIVE DRIVING CLUB PARTY SUNSET MIAMI LAMBO RIDE BOAT DRIFT MUSIC DANCE "
            "RADIO VIBE VIBES CITY STRIP NEON YACHT JETSKI BIKE SPEED FAST LUXURY RICH MONEY",
    "meme": "BRO WHY NPC LOL LMAO BRUH WHAT HOW NAH FUNNY DUMB IDIOT GLITCH BUG RAGDOLL KAREN SUS COOKED",
    "caption": "INSANE CRAZY GOAT CLUTCH FIRST NEW SECRET HIDDEN BEST BIGGEST HUGE EPIC WORLD RECORD PERFECT "
               "ONE SHOT LEGEND ALREADY",
    "stamp": "DEAD DIED DIE WASTED CRASH CRASHED RIP NO WAY CAUGHT SHARK SHARKS FAIL FAILED EXPLODED BOOM SCARY "
             "LASTED SECONDS GONE LOST WRONG",
}
_LAUGH = ("LOL", "LMAO", "KEKW", "OMEGALUL", "ICANT", "😂", "🤣", "💀", "XD", "HAHA")


def auto_hook_style(p, recent=()):
    """Pick a hook look from what the clip is about; never the same as the last clip, rarely as the one before."""
    import hashlib, re
    words = set(re.findall(r"[A-Z]+", (p.get("hook", "") + " " + p.get("title", "")).upper()))
    said = set(re.findall(r"[A-Z]+", (p.get("said") or "").upper()))
    chat = " ".join(p.get("chat") or []).upper()
    seed = int(hashlib.md5((p.get("hook", "") + p.get("id", "")).encode()).hexdigest()[:6], 16)
    score = {}
    for i, s in enumerate(HOOK_STYLES):
        kw = set(_HOOK_KW[s].split())
        score[s] = (3.5 if s == "tape" else 3) * len(words & kw) + 0.7 * len(said & kw) + ((seed >> (3 * i)) & 7) / 10
    score["meme"] += min(3, sum(chat.count(x) for x in _LAUGH) * 0.4)
    if "?" in p.get("hook", ""):
        score["meme"] += 1
    if "!" in p.get("hook", ""):
        score["caption"] += 0.6
    recent = list(recent)
    if recent:
        score[recent[-1]] -= 100
    if len(recent) > 1:
        score[recent[-2]] -= 2.5
    if len(recent) > 2:
        score[recent[-3]] -= 1
    return max(score, key=score.get)


def ensure_hook_styles(stem):
    """Give every pick a hook style (stored in the picks file so preview and render agree)."""
    if not final_path(stem).exists() or all(p.get("hook_style") for p in read_picks(stem)):
        return
    cfg = load_cfg()
    recent = list(cfg.get("recent_hook_styles", []))

    def fill(ps):
        for p in ps:
            if p.get("hook_style"):
                continue
            if p.get("rendered"):
                p["hook_style"] = "stamp"                      # already out with the old red stamp
                continue
            p["hook_style"] = auto_hook_style(p, recent)
            recent.append(p["hook_style"])
    update_picks(stem, fill)
    cfg = load_cfg()
    cfg["recent_hook_styles"] = recent[-6:]
    save_cfg(cfg)


def _anim(st, n, fps, hs, fade, kind, W_, H_, folder):
    """Write h%04d.png: st (RGBA card) animated by kind on a W_ x H_ transparent canvas."""
    from PIL import Image
    shake = [(0, 0), (9, -6), (-7, 5), (4, -3), (-2, 1)]
    flick = [1, .15, 1, .35, 1, 1, .55, 1]
    for i in range(n):
        t = i / fps
        sc, al, dx, dy = 1.0, 1.0, 0, 0
        if kind == "slam":                                    # stamp: falls from big, shakes
            if t < .16:
                k = t / .16; sc, al = 1.7 - .7 * k * k, min(1.0, k * 2)
            j = round((t - .16) * fps)
            dx, dy = shake[j] if 0 <= j < len(shake) else (0, 0)
        elif kind == "punch":                                 # caption: quick zoom with overshoot
            if t < .2:
                k = t / .2; sc = 1.3 - .38 * k if k < .7 else .92 + .08 * (k - .7) / .3; al = min(1.0, k * 3)
        elif kind == "slide":                                 # tape: shoots in from the left
            if t < .22:
                k = 1 - (1 - t / .22) ** 3; dx = int(-(W_) * (1 - k))
        elif kind == "pop":                                   # meme: bouncy pop
            if t < .24:
                k = t / .24; sc = .55 + .6 * k if k < .6 else 1.15 - .15 * (k - .6) / .4
        elif kind == "flicker":                               # neon: sign switching on
            j = int(t * fps / max(1, fps // 15))
            al = flick[j] if j < len(flick) else 1.0
        if t > hs - fade:
            al *= max(0.0, (hs - t) / fade)
        fr = Image.new("RGBA", (W_, H_), (0, 0, 0, 0))
        w, h = max(1, int(st.width * sc)), max(1, int(st.height * sc))
        im = st.resize((w, h), Image.BICUBIC) if (w, h) != st.size else st.copy()
        if al < 1:
            im.putalpha(im.split()[3].point(lambda v: int(v * al)))
        fr.paste(im, ((W_ - w) // 2 + dx, (H_ - h) // 2 + dy), im)
        fr.save(folder / f"h{i:04d}.png", compress_level=1)


def hook_card(text, style, cfg):
    """Static RGBA card for the hook in a given style. Returns (image, anim, centre_y, dim)."""
    from PIL import Image, ImageDraw, ImageFilter
    T = text.upper()
    yellow = (242, 210, 0)
    if style == "caption":
        f = font("Anton-Regular.ttf", 132); lh = 140
        lines = wrap(T, f, OUT_W - 150)
        tw = max(f.getlength(l) for l in lines)
        bw, bh = int(tw + 80), int(lh * len(lines) + 60)
        st = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        sh = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        d, ds = ImageDraw.Draw(st), ImageDraw.Draw(sh)
        hi = len(lines) - 1 if len(lines) > 1 else None        # last line in yellow = the punch
        for i, l in enumerate(lines):
            bb = f.getbbox(l); x = (bw - f.getlength(l)) / 2; y = 30 + i * lh - bb[1]
            ds.text((x + 8, y + 10), l, font=f, fill=(0, 0, 0, 170))
            d.text((x, y), l, font=f, fill=(yellow if i == hi else (255, 255, 255)) + (255,),
                   stroke_width=11, stroke_fill=(0, 0, 0, 255))
        sh = sh.filter(ImageFilter.GaussianBlur(8)); sh.alpha_composite(st)
        return sh.rotate(-3, expand=True, resample=Image.BICUBIC), "punch", 0.5, 0.35
    if style == "tape":
        f = font("Anton-Regular.ttf", 96); lh = 104
        lines = wrap(T, f, OUT_W - 200)
        bw = OUT_W + 420; th = int(lh * len(lines) + 70)
        bh = th + 600
        st = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        # back tape: crossed, repeated warning
        f2 = font("Anton-Regular.ttf", 44)
        back = Image.new("RGBA", (bw, 84), (0, 0, 0, 0)); db = ImageDraw.Draw(back)
        db.rectangle((0, 0, bw, 84), fill=(214, 182, 0, 235))
        msg = "POLICE LINE  •  DO NOT CROSS  •  "; x = -30
        while x < bw:
            db.text((x, 12), msg, font=f2, fill=(20, 20, 20, 255)); x += f2.getlength(msg)
        back = back.rotate(20, expand=True, resample=Image.BICUBIC)
        back = back.crop(((back.width - bw) // 2, 0, (back.width - bw) // 2 + bw, back.height))
        st.alpha_composite(back, (0, max(0, (bh - back.height) // 2)))
        front = Image.new("RGBA", (bw, th), (0, 0, 0, 0)); d = ImageDraw.Draw(front)
        d.rectangle((0, 0, bw, th), fill=(250, 214, 0, 255))
        for x in range(-40, bw, 56):                          # hazard stripes along both edges
            for y0 in (0, th - 16):
                d.polygon([(x, y0), (x + 28, y0), (x + 44, y0 + 16), (x + 16, y0 + 16)], fill=(15, 15, 15, 255))
        for i, l in enumerate(lines):
            bb = f.getbbox(l)
            d.text(((bw - f.getlength(l)) / 2, 36 + i * lh - bb[1]), l, font=f, fill=(12, 12, 12, 255))
        sh = Image.new("RGBA", front.size, (0, 0, 0, 0))
        ImageDraw.Draw(sh).rectangle((0, 12, bw, th), fill=(0, 0, 0, 150))
        sh = sh.filter(ImageFilter.GaussianBlur(10))
        st.alpha_composite(sh, (0, (bh - th) // 2 + 8)); st.alpha_composite(front, (0, (bh - th) // 2))
        return st.rotate(-5, expand=True, resample=Image.BICUBIC), "slide", 0.5, 0.4
    if style == "meme":
        f = font("Anton-Regular.ttf", 90); lh = 100
        lines = wrap(T, f, OUT_W - 260)
        tw = max(f.getlength(l) for l in lines)
        bw, bh = int(tw + 110), int(lh * len(lines) + 70)
        pad = 30
        st = Image.new("RGBA", (bw + 2 * pad, bh + 2 * pad), (0, 0, 0, 0))
        sh = Image.new("RGBA", st.size, (0, 0, 0, 0))
        ImageDraw.Draw(sh).rounded_rectangle((pad + 6, pad + 14, pad + bw + 6, pad + bh + 14), radius=34, fill=(0, 0, 0, 140))
        st.alpha_composite(sh.filter(ImageFilter.GaussianBlur(12)))
        d = ImageDraw.Draw(st)
        d.rounded_rectangle((pad, pad, pad + bw, pad + bh), radius=34, fill=(255, 255, 255, 255))
        for i, l in enumerate(lines):
            bb = f.getbbox(l)
            d.text((pad + (bw - f.getlength(l)) / 2, pad + 35 + i * lh - bb[1]), l, font=f, fill=(10, 10, 10, 255))
        return st.rotate(2, expand=True, resample=Image.BICUBIC), "pop", 0.34, 0.18
    if style == "neon":
        f = font("Anton-Regular.ttf", 128); lh = 142
        lines = wrap(T, f, OUT_W - 220)
        tw = max(f.getlength(l) for l in lines)
        pad = 90
        bw, bh = int(tw + 2 * pad), int(lh * len(lines) + 2 * pad)
        pink, cyan = (255, 46, 160), (0, 232, 255)

        def layer(fill, stroke=0, sfill=None):
            im = Image.new("RGBA", (bw, bh), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
            for i, l in enumerate(lines):
                bb = f.getbbox(l)
                d.text(((bw - f.getlength(l)) / 2, pad + i * lh - bb[1]), l, font=f, fill=fill,
                       stroke_width=stroke, stroke_fill=sfill)
            return im
        glow = layer(pink + (255,), 14, pink + (255,)).filter(ImageFilter.GaussianBlur(30))
        tight = layer(pink + (255,), 8, pink + (255,)).filter(ImageFilter.GaussianBlur(9))
        out = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        for g in (glow, glow, glow, tight, tight):
            out.alpha_composite(g)
        out.alpha_composite(layer(cyan + (0,), 9, cyan + (255,)).filter(ImageFilter.GaussianBlur(5)))
        out.alpha_composite(layer((0, 0, 0, 0), 5, cyan + (255,)))
        out.alpha_composite(layer((255, 236, 248, 255), 0))
        return out.rotate(-4, expand=True, resample=Image.BICUBIC), "flicker", 0.45, 0.55
    # stamp (classic red rubber stamp)
    red = tuple(cfg["colors"].get("stamp", [255, 59, 48]))
    f = font("Anton-Regular.ttf", 104); lh = 116
    lines = wrap(T, f, OUT_W - 260)
    tw = max(f.getlength(l) for l in lines)
    bw, bh = int(tw + 110), int(lh * len(lines) + 70)
    st = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(st)
    d.rounded_rectangle((6, 6, bw - 6, bh - 6), radius=18, outline=red + (255,), width=12)
    for i, l in enumerate(lines):
        bb = f.getbbox(l)
        d.text(((bw - f.getlength(l)) / 2, 35 + i * lh - bb[1] + 4), l, font=f, fill=red + (255,))
    return st.rotate(-6, expand=True, resample=Image.BICUBIC), "slam", cfg.get("hook_center", 0.5), cfg.get("hook_dim", 0.45)


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\U0000FE00-\U0000FE0F"
                    "\U0000200D\U000020E3\U0001F1E6-\U0001F1FF\U0000E000-\U0000F8FF\U00002190-\U000021FF]+")


def strip_emoji(text):
    """The hook font has no emoji (they render as boxes): keep the words and punctuation only.
    Titles and descriptions keep their emoji — only the text drawn on the video goes through this."""
    return re.sub(r"\s{2,}", " ", _EMOJI.sub("", str(text or ""))).strip()


def hook_frames(text, folder, fps, cfg, style="stamp"):
    """Animated hook overlay as a PNG sequence. Returns (w, h, centre_y, dim)."""
    text = strip_emoji(text)
    st, kind, cy, dim = hook_card(text, style if style in HOOK_STYLES else "stamp", cfg)
    grow = 1.7 if kind == "slam" else (1.3 if kind in ("punch", "pop") else 1.0)
    W_, H_ = int(st.width * grow), int(st.height * grow)
    if kind == "slide":
        W_ = max(W_, OUT_W)
    hs = cfg["hook_sec"]
    folder.mkdir(exist_ok=True)
    _anim(st, max(1, round(hs * fps)), fps, hs, 0.45, kind, W_, H_, folder)
    return W_, H_, cy, dim


def pip_assets(w, h, tmp, cfg):
    """Glass frame for the facecam: rounded mask, frosted rim mask, thin light edge, soft shadow."""
    from PIL import Image, ImageDraw, ImageFilter
    r = cfg.get("pip_radius", 30)
    m = cfg.get("pip_glass", 12)          # width of the frosted rim
    sh = 40                               # shadow padding
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=r, fill=255)
    mp = tmp / "pip_mask.png"; mask.save(mp)
    W2, H2 = w + 2 * m, h + 2 * m
    gm = Image.new("L", (W2, H2), 0)
    ImageDraw.Draw(gm).rounded_rectangle((0, 0, W2 - 1, H2 - 1), radius=r + m, fill=255)
    gp = tmp / "pip_glass_mask.png"; gm.save(gp)
    rim = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    d = ImageDraw.Draw(rim)
    d.rounded_rectangle((0, 0, W2 - 1, H2 - 1), radius=r + m, outline=(255, 255, 255, 110), width=2)
    d.rounded_rectangle((m - 1, m - 1, W2 - m, H2 - m), radius=r + 1, outline=(255, 255, 255, 60), width=1)
    hl = Image.new("L", (W2, H2), 0)        # soft top highlight on the glass
    ImageDraw.Draw(hl).rounded_rectangle((0, 0, W2 - 1, H2 // 3), radius=r + m, fill=40)
    ring = gm.copy()
    ImageDraw.Draw(ring).rounded_rectangle((m, m, m + w - 1, m + h - 1), radius=r, fill=0)
    hl = Image.composite(hl, Image.new("L", (W2, H2), 0), ring)
    white = Image.new("RGBA", (W2, H2), (255, 255, 255, 0)); white.putalpha(hl)
    rim = Image.alpha_composite(white, rim)
    rp = tmp / "pip_rim.png"; rim.save(rp)
    shadow = Image.new("L", (W2 + 2 * sh, H2 + 2 * sh), 0)
    ImageDraw.Draw(shadow).rounded_rectangle((sh, sh + 10, sh + W2, sh + H2 + 10), radius=r + m, fill=130)
    shadow = shadow.filter(ImageFilter.GaussianBlur(18))
    sp_img = Image.new("RGBA", shadow.size, (0, 0, 0, 0)); sp_img.putalpha(shadow)
    sp = tmp / "pip_shadow.png"; sp_img.save(sp)
    return mp, gp, rp, sp, m, sh


def png_tag(text, path, cfg):
    from PIL import Image, ImageDraw
    f = font("Inter.ttf", 40)
    try:
        f.set_variation_by_axes([14, 800])
    except Exception:
        pass
    w = int(f.getlength(text) + 48)
    im = Image.new("RGBA", (w, 70), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, w, 70), radius=35, fill=(11, 11, 11, 200))
    bb = f.getbbox(text)
    d.text((24, (70 - (bb[3] - bb[1])) / 2 - bb[1]), text, font=f, fill=(255, 255, 255, 255))
    im.save(path)


# ---------------------------------------------------------------- subtitles (ASS, karaoke)
def ass_time(t):
    t = max(0, t)
    h = int(t // 3600); m = int(t % 3600 // 60); s = t % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


def ass_escape(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")")


def sub_events(words, start, end, cfg):
    """Karaoke events [(t0, t1, line_words, active_index)] in source seconds.
    A word is shown only while it is spoken (+ a short hold) — silence clears the screen.
    Lines break on pauses, so a line never waits for the next sentence."""
    hold = cfg.get("sub_hold", 0.35)          # keep the last word a moment after it ends
    max_word = cfg.get("sub_max_word", 1.0)   # Whisper stretches words over silence; cap them
    gap_break = cfg.get("sub_gap_break", 0.6)
    n = cfg.get("words_per_line", 3)
    ws = sorted((dict(w) for w in words if w.get("w") and w["e"] > start and w["s"] < end), key=lambda w: w["s"])
    for w in ws:
        w["e"] = min(w["e"], w["s"] + max_word)
    groups, cur = [], []
    for w in ws:
        if cur and (len(cur) >= n or w["s"] - cur[-1]["e"] > gap_break):
            groups.append(cur); cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    ev = []
    for g in groups:
        for j, w in enumerate(g):
            a = max(w["s"], start)
            b = g[j + 1]["s"] if j + 1 < len(g) else w["e"] + hold
            b = min(b, w["e"] + hold, end)
            if b > a:
                ev.append((a, b, g, j))
    # never overlap the next line
    for i in range(len(ev) - 1):
        if ev[i][1] > ev[i + 1][0]:
            ev[i] = (ev[i][0], ev[i + 1][0], ev[i][2], ev[i][3])
    return [e for e in ev if e[1] > e[0]]


def make_ass(words, start, end, path, cfg, sub_y):
    yel = cfg["colors"]["yellow"]
    def bgr(c): return f"&H00{c[2]:02X}{c[1]:02X}{c[0]:02X}"
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {OUT_W}
PlayResY: {OUT_H}
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Sub,Anton,{cfg['sub_size']},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,0,0,0,100,100,2,0,1,{max(3, round(cfg['sub_size'] * 0.064))},{max(2, round(cfg['sub_size'] * 0.027))},5,60,60,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for a, b, chunk, j in sub_events(words, start, end, cfg):
        parts = []
        for k, x in enumerate(chunk):
            t = ass_escape(x["w"].upper())
            parts.append("{\\c" + bgr(yel) + "&\\fscx112\\fscy112}" + t + "{\\c&H00FFFFFF&\\fscx100\\fscy100}" if k == j else t)
        text = "{\\pos(%d,%d)}" % (OUT_W // 2, sub_y) + " ".join(parts)
        lines.append(f"Dialogue: 0,{ass_time(a - start)},{ass_time(b - start)},Sub,,0,0,0,,{text}")
    with open(path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(lines) + "\n")



# ---------------------------------------------------------------- outro (ER stamp)
def logo_png(cfg, width=900):
    """ER on a yellow tape strip, transparent background."""
    from PIL import Image, ImageDraw
    yel = tuple(cfg["colors"]["yellow"]); red = tuple(cfg["colors"]["red"])
    W_, H_ = width, int(width * 0.27)
    band = Image.new("RGBA", (W_, H_), yel + (255,))
    d = ImageDraw.Draw(band)
    e = max(6, H_ // 22)
    d.rectangle((0, e, W_, e * 2), fill=(11, 11, 11, 255))
    d.rectangle((0, H_ - e * 2, W_, H_ - e), fill=(11, 11, 11, 255))
    f = font("Anton-Regular.ttf", int(H_ * 0.78))
    bb = f.getbbox(cfg.get("logo_text", "ER"))
    tw = f.getlength(cfg.get("logo_text", "ER"))
    dot = int(H_ * 0.22)
    x = (W_ - tw - dot * 1.6) / 2
    d.text((x, (H_ - (bb[3] - bb[1])) / 2 - bb[1]), cfg.get("logo_text", "ER"), font=f, fill=(11, 11, 11, 255))
    cx = x + tw + dot * 0.9
    d.ellipse((cx, H_ / 2 - dot / 2, cx + dot, H_ / 2 + dot / 2), fill=red + (255,))
    return band.rotate(10, expand=True, resample=Image.BICUBIC)


def logo_square(cfg, size=520):
    """Channel mark: yellow rounded square, black ER, red dot."""
    from PIL import Image, ImageDraw
    yel = tuple(cfg["colors"]["yellow"]); red = tuple(cfg["colors"]["red"])
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, size - 1, size - 1), radius=int(size * 0.12), fill=yel + (255,))
    f = font("Anton-Regular.ttf", int(size * 0.62))
    bb = f.getbbox(cfg.get("logo_text", "ER"))
    tw = f.getlength(cfg.get("logo_text", "ER"))
    d.text(((size - tw) / 2 - size * 0.04, (size - (bb[3] - bb[1])) / 2 - bb[1]), cfg.get("logo_text", "ER"), font=f, fill=(11, 11, 11, 255))
    r = int(size * 0.075)
    cx, cy = int(size * 0.82), int(size * 0.80)
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=red + (255,))
    return im


def make_outro(clip, fps, cfg, tmp):
    """Cinematic end card: last frame blurs and darkens, logo fades in large and settles."""
    from PIL import Image, ImageEnhance, ImageFilter
    sec = cfg.get("outro_sec", 1.6)
    n = max(1, round(sec * fps))
    last = tmp / "last.png"
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-sseof", "-0.2", "-i", clip, "-update", "1", "-frames:v", "1", last])
    bg = Image.open(last).convert("RGB").resize((OUT_W, OUT_H))
    blurred = ImageEnhance.Brightness(bg.filter(ImageFilter.GaussianBlur(28))).enhance(0.42)
    logo = logo_square(cfg, 640)
    tilt = cfg.get("outro_tilt", 6)                 # same slight tilt as the channel mark
    if tilt:
        logo = logo.rotate(tilt, expand=True, resample=Image.BICUBIC)
    # small caption under the logo: channel name + call to action
    cap = Image.new("RGBA", (OUT_W, 200), (0, 0, 0, 0))
    from PIL import ImageDraw as _D
    cd = _D.Draw(cap)
    f1 = font("Inter.ttf", 46); f2 = font("Inter.ttf", 34)
    for f_ in (f1, f2):
        try:
            f_.set_variation_by_axes([14, 800])
        except Exception:
            pass
    def spaced(d_, y, text, f_, fill, sp):
        w_ = sum(f_.getlength(ch) for ch in text) + sp * (len(text) - 1)
        x = (OUT_W - w_) / 2
        for ch in text:
            d_.text((x + 2, y + 3), ch, font=f_, fill=(0, 0, 0, 160))
            d_.text((x, y), ch, font=f_, fill=fill)
            x += f_.getlength(ch) + sp
    spaced(cd, 20, cfg.get("outro_name", "EVIDENCE ROOM"), f1, (255, 255, 255, 235), 10)
    spaced(cd, 96, cfg.get("outro_cta", "SUBSCRIBE"), f2, tuple(cfg["colors"]["yellow"]) + (255,), 12)
    t_bg = 0.35          # blur/darken transition
    t_in, t_set = 0.25, 1.05   # logo appears -> settles
    out = tmp / "outro.mp4"
    tin = f"{t_in:.2f}"
    p = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-y", "-v", "error",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{OUT_W}x{OUT_H}", "-r", str(fps), "-i", "-",
         "-f", "lavfi", "-i", f"sine=frequency=48:duration={sec}:sample_rate=48000",
         "-f", "lavfi", "-i", f"sine=frequency=196:duration={sec}:sample_rate=48000",
         "-f", "lavfi", "-i", f"sine=frequency=293.66:duration={sec}:sample_rate=48000",
         "-f", "lavfi", "-i", f"anoisesrc=d={sec}:c=pink:a=0.5:r=48000",
         "-filter_complex",
         # sub boom when the logo appears
         f"[1:a]volume=0:enable='lt(t,{tin})',afade=t=out:st={tin}:d=1.1,volume=1.6[boom];"
         # soft chord shimmer
         f"[2:a][3:a]amix=inputs=2:normalize=0,volume=0:enable='lt(t,{tin})',"
         f"afade=t=in:st={tin}:d=0.08,afade=t=out:st={t_in + 0.1:.2f}:d=1.2,volume=0.35[pad];"
         # airy whoosh rising into the hit
         f"[4:a]highpass=f=1800,lowpass=f=9000,afade=t=in:st=0:d={tin},afade=t=out:st={tin}:d=0.35,volume=0.5[air];"
         f"[boom][pad][air]amix=inputs=3:normalize=0,aecho=0.8:0.6:90|170:0.35|0.2,"
         f"volume=3.2,alimiter=limit=0.9,aformat=sample_rates=48000:channel_layouts=stereo[a]",
         "-map", "0:v", "-map", "[a]", "-t", f"{n / fps:.3f}",
         *venc(cfg, "final", crf=20),
         "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", str(out)],
        stdin=subprocess.PIPE)
    for i in range(n):
        t = i / fps
        k = min(1.0, t / t_bg)
        k = k * k * (3 - 2 * k)
        frame = Image.blend(bg, blurred, k)
        if t >= t_in:
            u = min(1.0, (t - t_in) / (t_set - t_in))
            e = 1 - (1 - u) ** 3                      # ease-out cubic
            scale = 1.55 - 0.55 * e
            alpha = min(1.0, (t - t_in) / 0.35)
            lw = int(logo.width * 0.62 * scale)
            lh = int(logo.height * 0.62 * scale)
            lg = logo.resize((lw, lh), Image.LANCZOS)
            if alpha < 1:
                lg.putalpha(lg.split()[3].point(lambda v: int(v * alpha)))
            frame = frame.copy()
            frame.paste(lg, ((OUT_W - lw) // 2, (OUT_H - lh) // 2), lg)
            ca = min(1.0, max(0.0, (t - t_set + 0.15) / 0.3))     # caption fades in as logo settles
            if ca > 0:
                c2 = cap if ca >= 1 else cap.copy()
                if ca < 1:
                    c2.putalpha(c2.split()[3].point(lambda v: int(v * ca)))
                frame.paste(c2, (0, OUT_H // 2 + int(logo.height * 0.62 / 2) + 30), c2)
        p.stdin.write(frame.tobytes())
    p.stdin.close()
    p.wait()
    if p.returncode:
        raise RuntimeError("outro render failed")
    return out


def append_outro(clip, fps, cfg, tmp):
    outro = make_outro(clip, fps, cfg, tmp)
    lst = tmp / "concat.txt"
    lst.write_text(f"file '{Path(clip).resolve()}'\nfile '{outro.resolve()}'\n")
    joined = tmp / "joined.mp4"
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst,
         "-c", "copy", "-movflags", "+faststart", joined])
    shutil.move(str(joined), str(clip))


def snap_bounds(words, start, end, cfg):
    """Start on a word boundary, end after the current sentence/pause instead of mid-word."""
    ws = sorted((w for w in words if w["w"]), key=lambda w: w["s"])
    pre = [w for w in ws if w["s"] <= start]
    if pre and pre[-1]["e"] > start:
        start = pre[-1]["s"] - 0.15
    max_ext = cfg.get("end_extend_max", 6.0)
    pause = cfg.get("end_pause", 0.7)
    after = [w for w in ws if w["e"] > end - 0.3 and w["s"] < end + max_ext]
    new_end = end
    for i, w in enumerate(after):
        nxt = after[i + 1]["s"] if i + 1 < len(after) else w["e"] + 9
        new_end = w["e"]
        ends_sentence = w["w"].rstrip().endswith((".", "!", "?"))
        if nxt - w["e"] >= pause or (ends_sentence and w["e"] >= end):
            break
    return max(0, start), new_end + cfg.get("end_tail", 0.5)


def subs_to_words(subs, src_words=None):
    """Translated lines -> word timings that follow the streamer's real speech.
    Each line is anchored to the original words spoken inside its window; English words
    are spread across the actual speaking time (pauses skipped)."""
    out = []
    src = sorted((w for w in (src_words or []) if w.get("w")), key=lambda w: w["s"])
    prev_end = -1.0
    for sb in sorted(subs, key=lambda x: float(x["start"])):
        ws = sb["text"].split()
        if not ws:
            continue
        a, b = max(float(sb["start"]), prev_end), float(sb["end"])
        if b <= a:
            continue
        spoken = [(max(w["s"], a), min(w["e"], b + 0.3)) for w in src
                  if (w["s"] + w["e"]) / 2 >= a - 0.1 and (w["s"] + w["e"]) / 2 <= b + 0.1 and w["e"] > w["s"]]
        spoken = [(x, y) for x, y in spoken if y > x]
        if not spoken:
            spoken = [(a, b)]
        # merge tiny gaps so short pauses inside a phrase don't split words
        merged = [list(spoken[0])]
        for s0, e0 in spoken[1:]:
            if s0 - merged[-1][1] < 0.25:
                merged[-1][1] = max(merged[-1][1], e0)
            else:
                merged.append([s0, e0])
        total_t = sum(e - s for s, e in merged)
        weights = [len(w) + 2 for w in ws]
        wsum = sum(weights)

        def at(frac):
            left = frac * total_t
            for s0, e0 in merged:
                d = e0 - s0
                if left <= d:
                    return s0 + left
                left -= d
            return merged[-1][1]

        acc = 0
        for w, wt in zip(ws, weights):
            s_ = at(acc / wsum); acc += wt; e_ = at(acc / wsum)
            out.append({"w": w, "s": round(s_, 2), "e": round(max(e_, s_ + 0.12), 2)})
        prev_end = merged[-1][1]
    return out


def expand_intervals(video, words, start, end, cfg):
    """At most ONE zoom per clip: the single most intense reaction, capped so the small
    corner window is shown for >= (1 - expand_max_share) of the clip. Times relative to clip start."""
    import numpy as np
    L = end - start
    wav = work_dir(video) / "audio.wav"
    if not wav.exists() or L < 4:
        return []
    db = loudness(wav, step=0.25)
    a, b = int(start * 4), int(end * 4)
    seg = db[a:b]
    if len(seg) < 8:
        return []
    base = np.median(db[max(0, a - 240):b + 240])
    sm = np.convolve(seg - base, np.ones(3) / 3, mode="same")
    pk = int(np.argmax(sm))
    if sm[pk] < cfg.get("expand_db", 7):
        return []                                   # nothing intense enough -> no zoom
    thr = sm[pk] * 0.5
    i = pk
    while i > 0 and sm[i - 1] >= thr:
        i -= 1
    j = pk
    while j < len(sm) - 1 and sm[j + 1] >= thr:
        j += 1
    s0, e0 = i / 4 - 0.4, (j + 1) / 4 + 1.0
    max_len = max(cfg.get("expand_min", 1.2), L * cfg.get("expand_max_share", 0.2))
    if e0 - s0 > max_len:                           # keep it centred on the peak
        c = pk / 4
        s0, e0 = c - max_len * 0.35, c + max_len * 0.65
    s0, e0 = max(0.0, s0), min(L, e0)
    if e0 - s0 < cfg.get("expand_min", 1.2):
        e0 = min(L, s0 + cfg.get("expand_min", 1.2))
    return [(s0, e0)]


def progress_expr(iv, T):
    """ffmpeg expression 0..1 (smoothstep) that is 1 inside the intervals, with T-second ramps."""
    if not iv:
        return "0"
    parts = [f"clip(min((t-{a:.2f})/{T},({b:.2f}-t)/{T}),0,1)" for a, b in iv]
    e = parts[0]
    for p_ in parts[1:]:
        e = f"max({e},{p_})"
    return f"st(0,{e});ld(0)*ld(0)*(3-2*ld(0))"



def detect_facecam(video, cfg, force_cutout=False):
    """Find a webcam: a face that stays in the same place across sampled frames.
    Returns a crop box {x,y,w,h} (band-shaped) or None when there is no streamer on screen."""
    try:
        import cv2
    except ImportError:
        print("!! opencv not installed (pip install opencv-python-headless) — using facecam from config")
        fc = cfg.get("facecam", {})
        return fc if fc.get("w") else None
    vw, vh, _, dur = probe(video)
    tmpd = work_dir(video) / "faces"
    tmpd.mkdir(exist_ok=True)
    n = cfg.get("face_samples", 8)
    try:
        casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        ok = not casc.empty()
    except Exception:
        ok = False
    if not ok:
        print('!! face detector unavailable (pip install "opencv-python-headless<5") — using facecam from config')
        fc = cfg.get("facecam", {})
        return fc if fc.get("w") else None
    boxes, grays, imgs = [], [], []
    for k in range(n):
        t = dur * (k + 0.5) / n
        fp = tmpd / f"f{k}.jpg"
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1", str(fp)])
        img = cv2.imread(str(fp))
        if img is None:
            continue
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        grays.append(g); imgs.append(img)
        for (x, y, w, h) in casc.detectMultiScale(g, 1.1, 6, minSize=(int(vh * 0.05), int(vh * 0.05))):
            boxes.append((k, x + w / 2, y + h / 2, w, h))
    shutil.rmtree(tmpd, ignore_errors=True)
    tol = vw * 0.05
    best = []
    for b in boxes:
        grp = [o for o in boxes if abs(o[1] - b[1]) < tol and abs(o[2] - b[2]) < tol]
        if len({o[0] for o in grp}) > len({o[0] for o in best}):
            best = grp
    if len({o[0] for o in best}) < max(3, int(n * 0.5)):
        best = webcam_by_person(imgs, grays, vw, vh, n)    # caps, glasses, headsets defeat the face detector
        if best:
            print("webcam: found by person detector", flush=True)
        else:
            best = webcam_cutout(imgs, vw, vh, n, cfg)      # green-screen streamer drawn right over the game
            if not best:
                return None
            print("webcam: green-screen streamer in a corner", flush=True)
    cx = sum(o[1] for o in best) / len(best); cy = sum(o[2] for o in best) / len(best)
    fw = sum(o[3] for o in best) / len(best)
    band_ar = OUT_W / (OUT_H * cfg.get("split_cam_h", 480) / OUT_H)
    w = min(vw, fw * cfg.get("face_zoom", 4.2)); h = w / band_ar
    if h > vh:
        h = vh; w = h * band_ar
    x = min(max(0, cx - w / 2), vw - w); y = min(max(0, cy - h * 0.45), vh - h)
    fh = sum(o[4] for o in best) / len(best)
    px, py, pw, ph = pip_box(grays, cx, cy, fw, vw, vh, cfg)
    e2 = lambda v: int(v) // 2 * 2
    res = {"x": e2(x), "y": e2(y), "w": e2(w), "h": e2(h),
           "face": {"x": e2(cx - fw / 2), "y": e2(cy - fh / 2), "w": e2(fw), "h": e2(fh)},
           "pip": {"x": e2(px), "y": e2(py), "w": e2(pw), "h": e2(ph)}}
    if len(best[0]) > 5:                                   # green-screen streamer: no real window
        rx, ry, rw, rh = best[0][5]
        res["rect"] = {"x": e2(rx), "y": e2(ry), "w": e2(rw), "h": e2(rh), "top_exact": False}
        res["cutout"] = True
        return res
    cut = cutout_check(grays, imgs, res, vw, vh, cfg, force_cutout)
    if cut:
        res["rect"] = cut; res["cutout"] = True
        print("webcam: cut-out people over the game (no room behind them)", flush=True)
        return res
    rc = cam_rect(grays, cx, cy, fw, vw, vh)
    if rc:
        res["rect"] = {"x": e2(rc[0]), "y": e2(rc[1]), "w": e2(rc[2]), "h": e2(rc[3]), "top_exact": bool(rc[4])}
    return res


def cutout_check(grays, imgs, fc, vw, vh, cfg=None, force=False):
    """Webcam found by its face, but is it a window with a room, or people cut out (green screen /
    edited video like MrBeast) and laid over the bottom of the game? Beside and above a face in a
    window the picture hardly changes (wall, shelves); around cut-out people the game keeps moving.
    Returns the people region {x,y,w,h} (all of them, down to the frame edge) or None."""
    import numpy as np
    cfg = cfg or {}
    if not cfg.get("cutout_cam", True) or len(grays) < 4 or not fc.get("face"):
        return None
    pb = fc.get("pip") or fc
    if pb["y"] + pb["h"] < vh * 0.94:                      # only figures standing on the bottom edge
        return None
    std = np.stack([g.astype(np.float32) for g in grays]).std(axis=0)
    fs = float(np.median(std)) + 1e-3
    f = fc["face"]; x, y, w, h = f["x"], f["y"], f["w"], f["h"]
    parts = [std[y:y + h, max(0, x - int(w * 0.8)):max(0, x - int(w * 0.3))],
             std[y:y + h, min(vw, x + w + int(w * 0.3)):min(vw, x + w + int(w * 0.8))],
             std[max(0, y - int(h * 0.9)):max(0, y - int(h * 0.35)), x:x + w]]
    vals = [float(np.median(a)) / fs for a in parts if a.size]
    if not force and (not vals or min(vals) < cfg.get("cutout_motion", 0.55)):
        return None                                        # still background next to the face: a real window
    fcx = x + w / 2
    xs0, xs1, ys0 = [], [], []
    for img in imgs:
        bx = [b for b in yolo_people(img, 0.4) if b[3] >= vh * 0.88 and (b[3] - b[1]) < vh * 0.75
              and abs((b[0] + b[2]) / 2 - fcx) < vw * 0.3
              and b[1] >= y - h * 1.2]                     # heads at the level of the faces, not the game hero
        if bx:
            xs0.append(min(b[0] for b in bx)); xs1.append(max(b[2] for b in bx)); ys0.append(min(b[1] for b in bx))
    if len(xs0) >= max(2, len(imgs) // 3):
        x0, x1, y0 = float(np.median(xs0)), float(np.median(xs1)), float(np.median(ys0))
    else:
        x0, x1, y0 = pb["x"], pb["x"] + pb["w"], pb["y"]
    x0 = max(0.0, x0 - vw * 0.02); x1 = min(float(vw), x1 + vw * 0.02); y0 = max(0.0, y0 - vh * 0.04)
    e2 = lambda v: int(v) // 2 * 2
    return {"x": e2(x0), "y": e2(y0), "w": e2(x1 - x0), "h": e2(vh - y0), "top_exact": False}


def yolo_people(bgr, min_conf=0.4):
    """YOLOv8n person boxes [(x0, y0, x1, y1, conf)] in frame px."""
    import numpy as np, cv2
    mp = HERE / "models" / "yolov8n.onnx"
    if not mp.exists():
        return []
    if "net" not in _YOLO:
        _YOLO["net"] = cv2.dnn.readNetFromONNX(str(mp))
    net = _YOLO["net"]
    h, w = bgr.shape[:2]; S = 416                          # the bundled model has a fixed 416x416 input
    sc = S / max(h, w)
    img = np.full((S, S, 3), 114, np.uint8)
    img[:int(h * sc), :int(w * sc)] = cv2.resize(bgr, (int(w * sc), int(h * sc)))
    net.setInput(cv2.dnn.blobFromImage(img, 1 / 255.0, (S, S), swapRB=True))
    try:
        out = net.forward()[0].T
    except Exception as e:
        print("person detector failed:", e)
        return []
    conf = out[:, 4]                                       # class 0 = person
    keep = np.nonzero((conf > min_conf) & (out[:, 4:].argmax(1) == 0))[0]
    if not len(keep):
        return []
    rects = [[float(out[i, 0] - out[i, 2] / 2), float(out[i, 1] - out[i, 3] / 2), float(out[i, 2]), float(out[i, 3])] for i in keep]
    idx = cv2.dnn.NMSBoxes(rects, conf[keep].tolist(), min_conf, 0.5)
    res = []
    for j in np.array(idx).flatten():
        x, y, bw, bh = rects[j]
        res.append((x / sc, y / sc, (x + bw) / sc, (y + bh) / sc, float(conf[keep[j]])))
    return res


def webcam_by_person(imgs, grays, vw, vh, n):
    """Webcam = a person that stays in the same place in every sample while the picture
    around it (a room) barely changes, unlike the game. Returns face-like boxes [(k, cx, cy, fw, fh)]."""
    import numpy as np
    if len(grays) < 3:
        return []
    std = np.stack([g.astype(np.float32) for g in grays]).std(axis=0)
    frame_std = float(np.median(std)) + 1e-3
    det = []
    for k, img in enumerate(imgs):
        for x0, y0, x1, y1, c in yolo_people(img):
            bw, bh = x1 - x0, y1 - y0
            if bh > vh * 0.6 or bw > vw * 0.4 or bh < vh * 0.06:
                continue                                    # the game hero is big; a webcam is a small inset
            det.append((k, (x0 + x1) / 2, (y0 + y1) / 2, bw, bh, x0, y0, x1, y1))
    tol = vw * 0.04
    best = []
    for d in det:
        grp = [o for o in det if abs(o[1] - d[1]) < tol and abs(o[2] - d[2]) < tol and abs(o[3] - d[3]) < d[3] * 0.35]
        if len({o[0] for o in grp}) > len({o[0] for o in best}):
            best = grp
    if len({o[0] for o in best}) < max(3, int(n * 0.6)):
        return []
    x0 = int(max(0, np.median([o[5] for o in best]))); y0 = int(max(0, np.median([o[6] for o in best])))
    x1 = int(min(vw, np.median([o[7] for o in best]))); y1 = int(min(vh, np.median([o[8] for o in best])))
    inside = float(np.median(std[y0:y1, x0:x1])) if y1 > y0 and x1 > x0 else frame_std
    if inside > frame_std * 0.6:                            # changes like the game around it -> not a webcam
        return []
    bw, bh = x1 - x0, y1 - y0
    fw = min(bw * 0.42, bh * 0.45)                          # head inside an upper-body box
    cx = (x0 + x1) / 2; cy = y0 + fw * 0.65
    return [(o[0], cx, cy, fw, fw) for o in best]


def webcam_cutout(imgs, vw, vh, n, cfg=None):
    """Green-screen (cut-out) streamer composited straight over the game: no window, no room, the
    game moves behind the person, so webcam_by_person rejects it. Rule from OpenShorts camera_inset.py:
    a webcam is SMALL, OFF-CENTRE, pressed to a frame edge and stays on the same pixels in most
    samples; the GTA hero is big and centred, passers-by move. Returns face-like boxes like
    webcam_by_person, or []."""
    import numpy as np
    cfg = cfg or {}
    if not cfg.get("cutout_cam", True) or len(imgs) < 3:
        return []
    det = []
    for k, img in enumerate(imgs):
        for x0, y0, x1, y1, c in yolo_people(img, 0.45):
            bw, bh = x1 - x0, y1 - y0
            if bh > vh * 0.55 or bh < vh * 0.12 or bw > vw * 0.35:
                continue
            cxn = (x0 + x1) / 2 / vw
            margin = 0.06
            near_edge = x0 <= vw * margin or x1 >= vw * (1 - margin) or y1 >= vh * (1 - margin) or y0 <= vh * margin
            if abs(cxn - 0.5) < 0.18 or not near_edge:
                continue
            det.append((k, (x0 + x1) / 2, (y0 + y1) / 2, bw, bh, x0, y0, x1, y1))
    tol = vw * 0.05
    best = []
    for d in det:
        grp = [o for o in det if abs(o[1] - d[1]) < tol and abs(o[2] - d[2]) < tol and abs(o[4] - d[4]) < d[4] * 0.3]
        if len({o[0] for o in grp}) > len({o[0] for o in best}):
            best = grp
    if len({o[0] for o in best}) < max(3, int(len(imgs) * 0.6)):
        return []
    x0 = float(np.median([o[5] for o in best])); y0 = float(np.median([o[6] for o in best]))
    x1 = float(np.median([o[7] for o in best])); y1 = float(np.median([o[8] for o in best]))
    bw, bh = x1 - x0, y1 - y0
    fw = bw * 0.55                                          # the head sits at the top of the person box
    cx = (x0 + x1) / 2; cy = y0 + fw * 0.55
    # no window to snap to: the "window" is the person with some game around (head + shoulders)
    rw = min(vw, bw * 1.8); rx = min(max(0.0, cx - rw / 2), vw - rw)
    ry = max(0.0, y0 - bh * 0.15); rh = min(vh - ry, bh * 0.95)
    box = (rx, ry, rw, rh)
    return [(o[0], cx, cy, fw, fw, box) for o in best]


_FFV = {}


def ffmpeg_major():
    if "v" not in _FFV:
        try:
            out = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout
            m = re.search(r"ffmpeg version n?(\d+)\.", out)
            _FFV["v"] = int(m.group(1)) if m else 99           # git builds have no number: assume new
        except Exception:
            _FFV["v"] = 0
    return _FFV["v"]


def punch_beats(video, start, length, cfg):
    """Moments to punch in on (idea from OpenShorts punch_in.py): sharp jumps of loudness (a scream,
    a crash, a shot) in this clip, at least punch_gap s apart, not under the hook, at most
    one per ~12 s. Returns seconds inside the clip."""
    import numpy as np
    if ffmpeg_major() < 5:                                 # ffmpeg 4 garbles frames when the crop size changes
        if not _FFV.get("warned"):
            print("  punch-in off: ffmpeg 5+ needed (brew upgrade ffmpeg)"); _FFV["warned"] = True
        return []
    sr, hop = 8000, 400                                    # 50 ms steps
    try:
        raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", str(video),
                              "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"], capture_output=True, check=True).stdout
    except Exception:
        return []
    a = np.frombuffer(raw[:len(raw) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768
    k = len(a) // hop
    if k < 40:
        return []
    db = 20 * np.log10(np.sqrt((a[:k * hop].reshape(k, hop) ** 2).mean(axis=1)) + 1e-6)
    sm = np.convolve(db, np.ones(3) / 3, mode="same")
    base = np.array([np.median(sm[max(0, i - 60):i]) if i > 5 else sm[0] for i in range(k)])   # last 3 s
    onset = sm - base
    loud_floor = float(np.median(sm)) + cfg.get("punch_loud_db", 5)
    lo = (cfg.get("hook_sec", 2.2) + 0.4) / 0.05
    hi = k - 1.6 / 0.05
    cand = [i for i in range(1, k - 1) if lo <= i <= hi and onset[i] >= cfg.get("punch_db", 9)
            and sm[i] >= loud_floor and onset[i] >= onset[i - 1] and onset[i] >= onset[i + 1]]
    cand.sort(key=lambda i: -onset[i])
    n_max = max(1, min(cfg.get("punch_max", 3), int(length / 12)))
    gap = cfg.get("punch_gap", 4.0) / 0.05
    picked = []
    for i in cand:
        if all(abs(i - j) >= gap for j in picked):
            picked.append(i)
        if len(picked) >= n_max:
            break
    return sorted(round(i * 0.05, 2) for i in picked)


def punch_zoom(t, beats, cfg):
    """Zoom factor at clip time t: snap in (0.15 s), hold (0.7 s), drift out (1.0 s) — how a camera
    operator does it, so it reads as intent, not as drift."""
    zmax = cfg.get("punch_zoom", 1.12)
    att, hold, rel = 0.15, cfg.get("punch_hold", 0.7), cfg.get("punch_release", 1.0)
    e = 0.0
    for b in beats:
        d = t - (b - 0.1)                                  # land just before the peak
        if d < 0 or d > att + hold + rel:
            continue
        if d < att:
            v = 1 - (1 - d / att) ** 3                     # ease-out
        elif d < att + hold:
            v = 1.0
        else:
            u = (d - att - hold) / rel
            v = 1 - u * u * (3 - 2 * u)                    # smooth release
        e = max(e, v)
    return 1 + (zmax - 1) * e


def hook_spot(frames, hw, hh, default_cy, sub_y, cfg, top_px=None):
    """Where the hook goes so it does not cover a face (idea from OpenShorts hook_placement.py).
    frames: clean BGR frames of the finished layout (1080x1920) from the hook's own seconds.
    Faces (grown up to the hair) and heads of people (streamer, GTA characters) are scored for
    every candidate height between the top UI and the captions; the least covered height wins,
    ties go to the old spot, so a clip with no face anywhere renders exactly as before."""
    import numpy as np, cv2
    top = max(cfg.get("hook_top_margin", 190), top_px or 0) + hh / 2
    bottom = sub_y - cfg.get("hook_sub_gap", 130) - hh / 2
    if bottom <= top or not frames:
        return default_cy
    boxes = []                                             # (frame, x0, y0, x1, y1)
    try:
        casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    except Exception:
        casc = None
    faces, people = [], []
    for k, img in enumerate(frames):
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        if casc is not None and not casc.empty():
            faces += [(k, x, y, w, h) for (x, y, w, h) in casc.detectMultiScale(g, 1.1, 6, minSize=(60, 60))]
        for x0, y0, x1, y1, c in yolo_people(img, 0.45):
            bh = y1 - y0
            if bh < 90:
                continue
            people.append((k, x0, y0, x1, y1))
            boxes.append((k, x0, y0 - bh * 0.05, x1, y0 + bh * 0.35))   # the head end of a person
    for k, x, y, w, h in faces:
        # the face detector also "sees" faces in leaves and walls: keep a face only if it is inside
        # a person, or shows up again at the same place in another frame
        in_person = any(p[0] == k and p[1] <= x + w / 2 <= p[3] and p[2] <= y + h / 2 <= p[4] for p in people)
        again = any(f[0] != k and abs(f[1] - x) < 120 and abs(f[2] - y) < 120 for f in faces)
        if in_person or again:
            boxes.append((k, x - w * 0.15, y - h * 0.45, x + w * 1.15, y + h * 1.5))   # hair .. chin
    if not boxes:
        return default_cy
    hx0, hx1 = (OUT_W - hw) / 2, (OUT_W + hw) / 2

    def covered(cy):
        y0, y1 = cy - hh / 2, cy + hh / 2
        cover = 0.0
        for k, bx0, by0, bx1, by1 in boxes:
            ix = max(0.0, min(hx1, bx1) - max(hx0, bx0)); iy = max(0.0, min(y1, by1) - max(y0, by0))
            cover += ix * iy / max(1.0, (bx1 - bx0) * (by1 - by0))
        return cover / len(frames)
    base = covered(default_cy)
    if base < cfg.get("hook_move_min", 0.08) and top <= default_cy <= bottom:
        return default_cy                                  # nothing real under the hook: keep the usual spot
    best, best_key = default_cy, None
    cands = sorted(set([float(default_cy)] + list(np.arange(top, bottom + 1, 20.0))))
    for cy in cands:
        if not (top <= cy <= bottom) and cy != default_cy:
            continue
        cover = covered(cy)
        key = (round(cover / 0.05), abs(cy - default_cy))     # 5%-steps: small differences don't move it
        if best_key is None or key < best_key:
            best, best_key = cy, key
    if best != default_cy:
        print(f"  hook moved off a face: y {int(default_cy)} -> {int(best)}", flush=True)
    return best


def cam_rect(grays, cx, cy, fw, vw, vh):
    """Whole webcam window: around the face the picture is static (a room) while outside it the game
    keeps changing. Each border = where per-pixel change over the samples jumps from low to high.
    Returns (x, y, w, h) or None."""
    import numpy as np
    if len(grays) < 4:
        return None
    std = np.stack([g.astype(np.float32) for g in grays]).std(axis=0)
    H, W = std.shape
    cx, cy, fw = int(cx), int(cy), max(8.0, fw)
    hb = int(fw * 0.6)
    rows = std[max(0, cy - hb):min(H, cy + hb)]
    cols = std[:, max(0, cx - hb):min(W, cx + hb)]
    colm = rows.mean(axis=0); rowm = cols.mean(axis=1)
    k = max(4, int(fw * 0.15))

    def border(prof, lo, hi, inside_is_after):
        """the transition closest to the face where the outside changes and the inside is static"""
        xs = range(max(k, lo), min(len(prof) - k, hi))
        sc = {x: ((prof[x - k:x].mean() - prof[x:x + k].mean()) if inside_is_after
                  else (prof[x:x + k].mean() - prof[x - k:x].mean())) for x in xs}
        if not sc:
            return None
        top = max(sc.values())
        if top <= 6:
            return None
        good = [x for x, v in sc.items() if v >= max(6, top * 0.5)]
        # inside_is_after: the face is after (larger x) -> the closest is the largest x
        x0 = max(good) if inside_is_after else min(good)
        while (x0 + 1 if inside_is_after else x0 - 1) in sc and \
                sc[x0 + 1 if inside_is_after else x0 - 1] > sc[x0]:          # climb to the local peak
            x0 = x0 + 1 if inside_is_after else x0 - 1
        return x0
    L = border(colm, int(cx - fw * 7), int(cx - fw * 0.8), True)
    R = border(colm, int(cx + fw * 0.8), int(cx + fw * 7), False)
    T = border(rowm, int(cy - fw * 5), int(cy - fw * 0.8), True)
    B = border(rowm, int(cy + fw * 0.8), int(cy + fw * 5), False)
    # a window glued to the frame edge has no border there
    if L is None and cx - fw * 7 <= 0: L = 0
    if R is None and cx + fw * 7 >= W: R = W
    if T is None and cy - fw * 5 <= 0: T = 0
    if B is None and cy + fw * 5 >= H: B = H
    if None in (L, R, T, B) or R - L < fw * 1.8 or B - T < fw * 1.5:
        return None
    # refine each border on the crisp frame line of the webcam (median picture), so neither
    # a strip of game nor a line of chat stays inside the window
    med = np.median(np.stack([g.astype(np.float32) for g in grays]), axis=0)
    gy = np.abs(np.diff(med, axis=0)); gx = np.abs(np.diff(med, axis=1))
    fy0, fy1 = int(cy - fw * 0.5), int(cy + fw * 0.6)

    def line(prof_fn, lo, hi, closest_high):
        """the crisp straight line nearest to the face (the webcam's own frame), not the strongest one"""
        hits = [v for v in range(max(0, lo), max(0, hi)) if prof_fn(v) > 0.5]
        if not hits:
            return None
        v = max(hits) if closest_high else min(hits)
        while (v - 1 if closest_high else v + 1) in hits and \
                prof_fn(v - 1 if closest_high else v + 1) > prof_fn(v):        # the sharpest row of that edge
            v = v - 1 if closest_high else v + 1
        return v
    xs_ = slice(int(max(0, L + 4)), int(min(W - 1, R - 4)))
    ys_ = slice(int(max(0, T + 4)), int(min(H - 1, B - 4)))
    t2 = line(lambda v: (gy[v, xs_] > 12).mean(), int(T - 40), fy0 - 2, True)
    b2 = line(lambda v: (gy[v, xs_] > 12).mean(), fy1 + 2, min(H - 1, int(B + 40)), False)
    if t2 is not None: T = t2 + 1
    if b2 is not None: B = b2 + 1
    top_exact = t2 is not None
    ys_ = slice(int(max(0, T + 4)), int(min(H - 1, B - 4)))
    if L > 0:
        l2 = line(lambda v: (gx[ys_, v] > 12).mean(), int(L - 40), min(int(L + 60), int(cx - fw)), True)
        if l2 is not None: L = l2 + 1
    if R < W:
        r2_ = line(lambda v: (gx[ys_, v] > 12).mean(), max(int(R - 60), int(cx + fw)), min(W - 1, int(R + 40)), False)
        if r2_ is not None: R = r2_ + 1
    if R - L < fw * 1.8 or B - T < fw * 1.5:
        return None
    return int(L), int(T), int(R - L), int(B - T), top_exact


def pip_box(grays, cx, cy, fw, vw, vh, cfg):
    """Box around the face for the corner window. If the webcam is a rectangle,
    snap to its borders so no gameplay leaks into the window."""
    import numpy as np
    pw = min(vw, fw * cfg.get("pip_face_zoom", 2.6)); ph = min(vh, pw * 0.8)
    L, R = cx - pw / 2, cx + pw / 2
    T, B = cy - ph * 0.42, cy + ph * 0.58
    if grays:
        med = np.median(np.stack([g.astype(np.float32) for g in grays]), axis=0)
        H, W = med.shape
        gx = np.abs(np.diff(med, axis=1)); gy = np.abs(np.diff(med, axis=0))
        def edge(strip, axis, lo, last):
            """straight border = a line where most pixels have a strong step; take the one closest to the face"""
            if strip.size == 0:
                return None
            prof = (strip > 10).mean(axis=axis)
            hits = np.nonzero(prof > 0.45)[0]
            if not hits.size:
                return None
            return lo + int(hits[-1] if last else hits[0]) + 1
        xs0, xs1 = int(max(0, cx - fw * 0.9)), int(min(W - 1, cx + fw * 0.9))
        a, b = int(max(0, cy - fw * 3)), int(cy - fw * 0.3)
        t = edge(gy[a:b, xs0:xs1], 1, a, True) if b > a else None
        a, b = int(cy + fw * 0.5), int(min(H - 1, cy + fw * 3))
        bt = edge(gy[a:b, xs0:xs1], 1, a, False) if b > a else None
        ys0 = int(max(t or 0, cy - fw * 0.3)); ys1 = int(min(bt or H - 1, cy + fw * 1.2, H - 1))
        a, b = int(cx + fw * 0.6), int(min(W - 1, cx + fw * 3))
        r = edge(gx[ys0:ys1, a:b], 0, a, False) if b > a else None
        a, b = int(max(0, cx - fw * 3)), int(cx - fw * 0.6)
        l = edge(gx[ys0:ys1, a:b], 0, a, True) if b > a else None
        if r is not None: R = min(R, r - 2)
        if l is not None: L = max(L, l + 2)
        if t is not None: T = max(T, t + 2)
        if bt is not None: B = min(B, bt - 2)
    L, T = max(0, L), max(0, T); R, B = min(vw, R), min(vh, B)
    w, h = R - L, B - T
    if w > h * 1.4:                        # keep the window roughly square around the face
        w = h * 1.4; L = min(max(L, cx - w / 2), R - w)
    elif h > w * 1.2:
        h = w * 1.2; T = min(max(T, cy - h * 0.42), B - h)
    return L, T, w, h


def borrow_rect(meta):
    """The webcam does not move during a stream: a piece whose window edge was not found exactly
    takes the exact window of another piece with the face in the same place. Returns changed names."""
    exact = [(n, m["facecam"]) for n, m in meta.items()
             if (m.get("facecam") or {}).get("rect", {}).get("top_exact")]
    changed = []
    for name, m in meta.items():
        fc = m.get("facecam")
        if not fc or fc.get("rect", {}).get("top_exact") or not fc.get("face"):
            continue
        for _, ef in exact:
            if abs(ef["face"]["x"] - fc["face"]["x"]) < 30 and abs(ef["face"]["y"] - fc["face"]["y"]) < 30:
                fc["rect"] = dict(ef["rect"]); changed.append(name); break
    return changed


def _face_c(fc):
    f = (fc or {}).get("face")
    return (f["x"] + f["w"] / 2, f["y"] + f["h"] / 2) if f else None


def fix_stream_cam(meta, stem=None, tol=90):
    """The webcam does not move during a stream, but per-piece detection can miss it (headset, beanie,
    looking down) or lock onto an in-game face. Majority vote across pieces (plus the streamer's
    remembered webcam) -> pieces with no webcam or a lone outlier get the stream's webcam.
    Returns the names of changed pieces."""
    st = streamer_for_stem(stem) if stem else None
    known = (st or {}).get("cam")
    pts = [(n, _face_c(m.get("facecam"))) for n, m in meta.items() if _face_c(m.get("facecam"))]
    groups = []
    for n, c in pts:
        groups.append([o for o, oc in pts if abs(oc[0] - c[0]) < tol and abs(oc[1] - c[1]) < tol])
    best = max(groups, key=len) if groups else []
    ref = None
    if len(best) >= 2:
        # the piece with an exact window edge is the best template
        ref = next((meta[n]["facecam"] for n in best if meta[n]["facecam"].get("rect", {}).get("top_exact")),
                   meta[best[0]]["facecam"])
    elif known:
        ref = known
    if not ref:
        return []
    rc = _face_c(ref)
    changed = []
    for n, m in meta.items():
        c = _face_c(m.get("facecam"))
        if c and abs(c[0] - rc[0]) < tol and abs(c[1] - rc[1]) < tol:
            continue
        lone = c is None or sum(1 for _, oc in pts if abs(oc[0] - c[0]) < tol and abs(oc[1] - c[1]) < tol) < 2
        if lone:
            m["facecam"] = json.loads(json.dumps(ref)); m["cam_from"] = "stream"
            changed.append(n)
    if st and len(best) >= 2:                       # remember for this streamer's next streams
        cam = json.loads(json.dumps(ref))
        if cam != known:
            lib = lib_load()
            for s_ in lib["streamers"]:
                if s_["id"] == st["id"]:
                    s_["cam"] = cam
            lib_save(lib)
    if changed:
        print("webcam: taken from the rest of the stream for", ", ".join(sorted(changed)), flush=True)
    return changed


def ensure_meta(dest, cfg):
    """Fill in webcam window / focus for segments prepared by an older version."""
    mp = Path(dest) / "meta.json"
    if not mp.exists():
        return {}
    meta = json.loads(mp.read_text(encoding="utf-8")); changed = {}
    for name, m in meta.items():
        seg = Path(dest) / name
        if not seg.exists():
            continue
        if m.get("cam_v") != CAM_V:
            m["facecam"] = detect_facecam(seg, cfg); m["focus"] = detect_focus(seg, cfg, m["facecam"])
            m["cam_v"] = CAM_V; changed[name] = m
        elif m.get("facecam") and m["facecam"].get("face") and not m["facecam"].get("cutout") \
                and m.get("cutout_checked") != 2:                        # found before the cut-out check
            fc = detect_facecam(seg, cfg)
            m["cutout_checked"] = 2; changed[name] = m
            if fc and fc.get("cutout"):
                m["facecam"] = fc; m["focus"] = detect_focus(seg, cfg, fc)
        elif not m.get("facecam") and not m.get("cutout_checked"):   # no webcam found before the
            fc = detect_facecam(seg, cfg)                                # green-screen check existed
            m["cutout_checked"] = True; changed[name] = m
            if fc:
                m["facecam"] = fc; m["focus"] = detect_focus(seg, cfg, fc)
        elif "focus" not in m:
            m["focus"] = detect_focus(seg, cfg, m.get("facecam")); changed[name] = m
    # cut-out people are a property of the whole video: if most pieces show them, the rest do too
    cams = [k_ for k_, m_ in meta.items() if (m_.get("facecam") or {}).get("face") and (Path(dest) / k_).exists()]
    cuts_ = [k_ for k_ in cams if meta[k_]["facecam"].get("cutout")]
    if cuts_ and len(cuts_) * 2 >= len(cams):
        for k_ in cams:
            if k_ not in cuts_ and meta[k_].get("cutout_forced") != 1:
                fc = detect_facecam(Path(dest) / k_, cfg, force_cutout=True)
                meta[k_]["cutout_forced"] = 1; changed[k_] = meta[k_]
                if fc and fc.get("cutout"):
                    meta[k_]["facecam"] = fc; meta[k_]["focus"] = detect_focus(Path(dest) / k_, cfg, fc)
    for name in borrow_rect(meta):
        changed[name] = meta[name]
    for name in fix_stream_cam(meta, Path(dest).name):
        seg = Path(dest) / name
        if seg.exists():
            meta[name]["focus"] = detect_focus(seg, cfg, meta[name]["facecam"])
        changed[name] = meta[name]
    if changed:
        meta = meta_update(dest, changed)
    return meta


_YOLO = {}


def detect_objects(bgr):
    """people / vehicles / animals via YOLOv8n (OpenCV DNN). Returns [(x0, x1, y0, y1, weight)] in frame px."""
    import numpy as np, cv2
    mp = HERE / "models" / "yolov8n.onnx"
    if not mp.exists():
        return []
    if "net" not in _YOLO:
        _YOLO["net"] = cv2.dnn.readNetFromONNX(str(mp))
    net = _YOLO["net"]
    h, w = bgr.shape[:2]; S = 416
    sc = S / max(h, w)
    img = np.full((S, S, 3), 114, np.uint8)
    img[:int(h * sc), :int(w * sc)] = cv2.resize(bgr, (int(w * sc), int(h * sc)))
    net.setInput(cv2.dnn.blobFromImage(img, 1 / 255.0, (S, S), swapRB=True))
    out = net.forward()[0].T                              # N x 84
    cls = out[:, 4:]; ci = cls.argmax(1); cs = cls.max(1)
    W8 = {0: 3.0, 67: 4.0, 62: 2.0, 63: 2.0, 16: 2.0, 15: 1.5, 1: 1.5, 3: 1.8, 2: 1.4, 5: 1.0, 7: 1.0, 8: 1.0, 4: 1.0}
    keep = [i for i in np.nonzero(cs > 0.35)[0] if int(ci[i]) in W8]
    if not keep:
        return []
    bx = out[keep, :4]; sc_ = cs[keep]
    rects = [[float(cx - bw / 2), float(cy - bh / 2), float(bw), float(bh)] for cx, cy, bw, bh in bx]
    idx = cv2.dnn.NMSBoxes(rects, sc_.tolist(), 0.35, 0.5)
    res = []
    for j in np.array(idx).flatten():
        x, y, bw, bh = rects[j]; c = int(ci[keep[j]])
        area = (bw * bh) / (S * S)
        res.append((x / sc, (x + bw) / sc, y / sc, (y + bh) / sc, W8[c] * float(sc_[j]) * min(1.0, area * 8) ** 0.5))
    return res


def band_crop(fc, band, vw, vh):
    """Webcam area for the top band: as much of the real webcam window as fits the band shape
    (less upscaling = sharper face), centred on the face, never outside the window."""
    ar = OUT_W / band
    face = fc.get("face") or fc.get("pip") or fc
    fcx, fcy = face["x"] + face["w"] / 2, face["y"] + face["h"] / 2
    rc = fc.get("rect")
    if rc:                                                # step inside the window: its edges often touch
        m = max(4, int(rc["h"] * 0.03))                   # the stream's chat / alerts right under it
        rc = {"x": rc["x"] + (m if rc["x"] > 0 else 0), "y": rc["y"] + m,
              "w": rc["w"] - (m if rc["x"] > 0 else 0) - (m if rc["x"] + rc["w"] < vw else 0), "h": rc["h"] - 2 * m}
    if rc and rc["w"] >= face["w"] * 1.8 and rc["h"] > face["h"]:
        bw = min(rc["w"], rc["h"] * ar); bh = bw / ar
        x0, x1, y0, y1 = rc["x"], rc["x"] + rc["w"], rc["y"], rc["y"] + rc["h"]
    else:                                                 # old way: the box around the face
        wb = fc.get("pip") or fc
        bw = fc["w"]; bh = bw / ar
        if bh > wb["h"]:
            bh = wb["h"]; bw = bh * ar
        x0, x1, y0, y1 = 0, vw, wb["y"], wb["y"] + wb["h"]
    bw, bh = int(min(bw, vw)) // 2 * 2, int(min(bh, vh)) // 2 * 2
    bx = min(max(x0, fcx - bw / 2), x1 - bw)
    top_ok = bool(rc and fc.get("rect", {}).get("top_exact"))
    if top_ok and face["y"] + face["h"] * 1.4 <= y0 + bh:
        by = y0                                           # flush with the webcam's top line
    else:                                                 # tall webcam window: keep the whole face + chin
        by = min(max(y0, fcy - bh * 0.5), y1 - bh)
        pb = fc.get("pip")
        if not rc and pb and pb["y"] <= face["y"] and by < pb["y"] <= by + bh * 0.3:
            by = pb["y"]                                  # the snapped top border of the face box
    bx = int(min(max(0, bx), vw - bw)) // 2 * 2
    by = int(min(max(0, by), vh - bh)) // 2 * 2
    return bx, by, bw, bh


def track_ar(layout, cfg):
    """aspect (w/h) of the game window that follows the action, per layout"""
    if layout == "bandfocus":
        return OUT_W / (OUT_H - band_px(cfg))
    return 9 / 16


def band_px(cfg):
    return int(cfg.get("band_px", 560)) // 2 * 2


def focus_track(video, t0, t1, cfg, cam=None, ar=9 / 16):
    """Moving 9:16 window (full height) that follows the action: [[t, x], ...] in segment seconds.
    People/vehicles (YOLO) > motion > centre. Smooth inside a shot, jumps on hard cuts."""
    import numpy as np
    vw, vh, _, dur = probe(video)
    t0 = max(0.0, t0); t1 = min(dur, t1)
    fps = cfg.get("track_fps", 5)
    sw, sh = 416, int(round(vh * 416 / vw)) // 2 * 2
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t0:.3f}", "-t", f"{t1 - t0:.3f}", "-i", str(video),
                          "-vf", f"fps={fps},scale={sw}:{sh},format=bgr24", "-f", "rawvideo", "-"],
                         capture_output=True).stdout
    n = len(raw) // (sw * sh * 3)
    if n < 2:
        return None
    col = np.frombuffer(raw[:n * sw * sh * 3], dtype=np.uint8).reshape(n, sh, sw, 3)
    fr = col.astype(np.float32).mean(axis=3)
    k = sw / vw
    cw = min(vw, vh * ar)
    ww = max(4, int(round(cw * k)))
    if ww >= sw:
        return None
    mask = np.ones((sh, sw), np.float32)
    if cam:
        for box in ((cam.get("pip") or cam), cam.get("face")):
            if box:
                x0, y0 = int(box["x"] * k), int(box["y"] * k)
                mask[max(0, y0 - 3):y0 + int(box["h"] * k) + 3, max(0, x0 - 3):x0 + int(box["w"] * k) + 3] = 0
    pos = np.arange(sw - ww + 1) + ww / 2
    prior = np.exp(-((pos - sw / 2) / (sw * cfg.get("track_center_sigma", 0.30))) ** 2 / 2)
    cam_x = None
    cut_rect = cam.get("rect") if cam and cam.get("cutout") else None
    if cut_rect:                                       # people laid over the bottom of the game: the window may
        rx0, ry0 = cut_rect["x"] * k, cut_rect["y"] * k  # pass over them, their own detections are ignored
        rx1, ry1 = rx0 + cut_rect["w"] * k, ry0 + cut_rect["h"] * k
    if cam and not cut_rect and (cam.get("pip") or cam.get("w")):
        bx = [b for b in (cam.get("pip"), cam if cam.get("w") else None, cam.get("face")) if b]
        mg = vw * cfg.get("track_cam_margin", 0.04)      # overlay frame is usually wider than the webcam itself
        cam_x = ((min(b["x"] for b in bx) - mg) * k, (max(b["x"] + b["w"] for b in bx) + mg) * k)

    cam_pen = np.zeros(len(pos))                       # keep the streamer's own webcam/chat overlay out of the window
    if cam_x:
        c0, c1 = cam_x
        lo_, hi_ = pos - ww / 2, pos + ww / 2
        ov = np.clip(np.minimum(hi_, c1) - np.maximum(lo_, c0), 0, None)
        cam_pen = ov / max(1.0, c1 - c0) + 0.5 * (ov > 0)  # even a sliver of the overlay looks bad
        cam_pen *= cfg.get("track_cam_penalty", 1.0)

    # side panels of the stream layout (webcam + chat column, chat box at an edge): the picture there
    # hardly changes while the game does. Keep them out of the window, like the webcam itself.
    pstd = fr.std(axis=0)
    static = pstd < max(4.0, 0.3 * float(np.median(pstd)))
    colst = static[int(sh * 0.08):int(sh * 0.92)].mean(axis=0)
    thr = cfg.get("panel_static", 0.45)
    edge_w = int(sw * 0.30)
    side = []
    l_ = 0
    while l_ < edge_w and colst[l_] > thr:
        l_ += 1
    if l_ >= sw * 0.04:
        side.append((0, l_))
    r_ = sw
    while sw - r_ < edge_w and colst[r_ - 1] > thr:
        r_ -= 1
    if sw - r_ >= sw * 0.04:
        side.append((r_, sw))
    for c0, c1 in side:
        lo_, hi_ = pos - ww / 2, pos + ww / 2
        ov = np.clip(np.minimum(hi_, c1) - np.maximum(lo_, c0), 0, None)
        cam_pen = cam_pen + (ov / max(1.0, c1 - c0) + 0.5 * (ov > 0)) * cfg.get("track_cam_penalty", 1.0)
    if side:
        print("track: keeping stream side panels out:", [(int(a_ / k), int(b_ / k)) for a_, b_ in side], flush=True)

    def shift_of(a_, b_):                              # global camera motion (phase correlation)
        F = np.fft.fft2(a_ - a_.mean()) * np.conj(np.fft.fft2(b_ - b_.mean()))
        r = np.abs(np.fft.ifft2(F / (np.abs(F) + 1e-6)))
        dy, dx = np.unravel_index(r.argmax(), r.shape)
        return (dy - sh if dy > sh // 2 else dy), (dx - sw if dx > sw // 2 else dx)

    # objects detected once per sample; static figures in a corner (PNG-tuber avatar, mascot,
    # sponsor art) are overlays, not the game: they must not pull the window
    dets = [detect_objects(col[i]) for i in range(n)]
    static = overlay_boxes(dets, sw, sh, n)
    for x0, x1, y0, y1 in static:
        mask[max(0, int(y0) - 3):int(y1) + 3, max(0, int(x0) - 3):int(x1) + 3] = 0   # their animation is not action
    if static:
        print("track: ignoring overlay figure(s):", [tuple(int(v / k) for v in b_) for b_ in static], flush=True)

    # where the window may go: never over the webcam column or a side panel (when there is room)
    win_lo, win_hi = 0.0, float(sw - ww)
    blocks = list(side) + ([cam_x] if cam_x else [])
    for c0, c1 in blocks:
        if (c0 + c1) / 2 < sw / 2:
            win_lo = max(win_lo, c1)
        else:
            win_hi = min(win_hi, c0 - ww)
    if win_lo > win_hi:                                  # no room: least overlap, i.e. stay in the middle
        win_lo = win_hi = float(sw - ww) / 2
    hero_t = []
    centers, cuts, prev, prev_h = [], [0], None, None
    min_shot = int(fps * cfg.get("track_min_shot", 2.5))
    for i in range(n):
        f = fr[i]
        mot = np.zeros_like(f)
        hist = np.histogram(f, bins=32, range=(0, 255))[0].astype(np.float32)
        hist /= hist.sum() + 1e-6
        if prev is not None:
            # a real scene cut changes the whole picture (histogram), fast driving does not
            corr = float(np.corrcoef(hist, prev_h)[0, 1]) if hist.std() > 0 and prev_h.std() > 0 else 1.0
            if corr < cfg.get("cut_corr", 0.35) and np.abs(f - prev).mean() > cfg.get("cut_thresh", 32) \
                    and i - cuts[-1] >= min_shot:
                cuts.append(i)
            else:
                dy, dx = shift_of(f, prev)
                pm = np.roll(np.roll(prev, dy, axis=0), dx, axis=1)
                mot = np.clip(np.abs(f - pm) - 10, 0, None)
                m = 6
                mot[:m] = 0; mot[-m:] = 0; mot[:, :m] = 0; mot[:, -m:] = 0
        prev, prev_h = f, hist
        # the GTA camera keeps the player (on foot or in a car) near the middle of the picture:
        # follow the biggest person / vehicle close to the middle, otherwise stay in the middle
        best, hx = 0.0, None
        for x0, x1, y0, y1, wt in dets[i]:
            if cam_x and x0 >= cam_x[0] and x1 <= cam_x[1]:
                continue                                 # the streamer's own webcam
            cxo, cyo = (x0 + x1) / 2, (y0 + y1) / 2
            if cut_rect and rx0 <= cxo <= rx1 and ry0 <= cyo <= ry1:
                continue                                 # one of the cut-out people
            if any(a0 - 4 <= cxo <= a1 + 4 and b0 - 4 <= cyo <= b1 + 4 for a0, a1, b0, b1 in static):
                continue                                 # overlay figure
            if not (sw * 0.2 < cxo < sw * 0.8 and sh * 0.25 < cyo):
                continue                                 # far edges: parked cars, passers-by
            cen = max(0.0, 1 - abs(cxo - sw / 2) / (sw * 0.3))
            sc_ = wt * (0.3 + cen)
            if sc_ > best:
                best, hx = sc_, cxo
        tc = sw / 2 if hx is None else sw / 2 + (hx - sw / 2) * cfg.get("hero_follow", 0.85)
        x_ = tc - ww / 2
        if cut_rect:                                   # slide off the cut-out people as far as the hero allows:
            hc = sw / 2 if hx is None else hx          # he stays at least cutout_hero_margin inside the window
            mg_ = ww * cfg.get("cutout_hero_margin", 0.18)
            if (rx0 + rx1) / 2 < sw / 2 and x_ < rx1:
                x_ = max(x_, min(rx1 + 2, hc - mg_))
            elif (rx0 + rx1) / 2 >= sw / 2 and x_ + ww > rx0:
                x_ = min(x_, max(rx0 - ww - 2, hc + mg_ - ww))
        hero_t.append(min(max(x_, win_lo), win_hi))
    cuts.append(n)
    xs = np.zeros(n)
    dead = ww * cfg.get("track_deadzone", 0.16)          # the hero may wander this much before the frame follows
    sig = max(1.0, fps * cfg.get("track_smooth_sec", 0.9))   # camera-operator smoothing (ease in / ease out)
    vmax = ww * cfg.get("track_max_speed", 0.35) / fps    # never pan faster than this (window widths per second)
    for a, b in zip(cuts[:-1], cuts[1:]):
        if b <= a:
            continue
        L = b - a
        raw = np.array(hero_t[a:b], float)
        if L >= 5:                                        # one-frame flips between two targets are noise
            raw = np.array([np.median(raw[max(0, j - 4):j + 5]) for j in range(L)])
        # 1) where to look: hold still until the target clearly leaves the dead zone (no chasing small wobbles)
        hold = np.zeros(L); cur = float(np.median(raw[:min(L, 5)]))
        for j in range(L):
            if abs(raw[j] - cur) > dead:
                cur = raw[j]
            hold[j] = cur
        # 2) smooth the steps into gentle pans (gaussian, edges held)
        r = int(3 * sig)
        ker = np.exp(-0.5 * (np.arange(-r, r + 1) / sig) ** 2); ker /= ker.sum()
        sm = np.convolve(np.pad(hold, r, mode="edge"), ker, "valid")
        # 3) speed limit, both directions, so a long move never whips
        for j in range(1, L):
            sm[j] = sm[j - 1] + np.clip(sm[j] - sm[j - 1], -vmax, vmax)
        for j in range(L - 2, -1, -1):
            sm[j] = sm[j + 1] + np.clip(sm[j] - sm[j + 1], -vmax, vmax)
        r2 = int(1.5 * sig)                               # 4) round off the corners left by the speed limit
        k2 = np.exp(-0.5 * (np.arange(-r2, r2 + 1) / (sig / 2)) ** 2); k2 /= k2.sum()
        xs[a:b] = np.convolve(np.pad(sm, r2, mode="edge"), k2, "valid")
    # a "cut" with a small jump is not a real scene change: glide over it instead of jumping
    big = ww * cfg.get("track_cut_jump", 0.35)
    bounds = [0] + [c for c in cuts[1:-1] if abs(xs[c] - xs[c - 1]) > big] + [n]
    r2 = int(1.5 * sig)
    k2 = np.exp(-0.5 * (np.arange(-r2, r2 + 1) / (sig / 2)) ** 2); k2 /= k2.sum()
    for a, b in zip(bounds[:-1], bounds[1:]):
        seg_ = xs[a:b].copy()
        for j in range(1, len(seg_)):
            seg_[j] = seg_[j - 1] + np.clip(seg_[j] - seg_[j - 1], -vmax, vmax)
        for j in range(len(seg_) - 2, -1, -1):
            seg_[j] = seg_[j + 1] + np.clip(seg_[j] - seg_[j + 1], -vmax, vmax)
        if len(seg_) > 3:
            seg_ = np.convolve(np.pad(seg_, r2, mode="edge"), k2, "valid")
        xs[a:b] = seg_
    out = []
    for i in range(n):
        x = min(max(0, xs[i] / k), vw - cw)
        out.append([round(t0 + i / fps, 3), round(float(x), 1)])
    return out


def overlay_boxes(dets, sw, sh, n):
    """Boxes that sit in exactly the same place in most samples and away from the middle of the
    picture (where the game hero lives): stream overlays such as avatars. Returns [(x0, x1, y0, y1)]."""
    import numpy as np
    allb = [(i, d) for i, ds in enumerate(dets) for d in ds]
    if n < 5 or not allb:
        return []
    tol = sw * 0.025
    out, used = [], set()
    for idx, (i, d) in enumerate(allb):
        if idx in used:
            continue
        cx, cy, w = (d[0] + d[1]) / 2, (d[2] + d[3]) / 2, d[1] - d[0]
        grp = [(j, e) for j, (fi, e) in enumerate(allb)
               if abs((e[0] + e[1]) / 2 - cx) < tol and abs((e[2] + e[3]) / 2 - cy) < tol and abs((e[1] - e[0]) - w) < w * 0.2]
        frames = {allb[j][0] for j, _ in grp}
        if len(frames) < n * 0.6:
            continue
        gx = np.median([(e[0] + e[1]) / 2 for _, e in grp]) / sw
        gy = np.median([(e[2] + e[3]) / 2 for _, e in grp]) / sh
        if 0.32 < gx < 0.68 and 0.25 < gy < 0.75:
            continue                                     # middle of the screen = the hero, keep it
        used.update(j for j, _ in grp)
        out.append(tuple(float(np.median([e[q] for _, e in grp])) for q in range(4)))
    return out


def track_x(track, t):
    """window x at segment time t: smooth (Catmull-Rom) inside a shot, a clean jump on a scene cut."""
    if not track:
        return None
    if t <= track[0][0]:
        return track[0][1]
    n = len(track)
    for j in range(n - 1):
        (ta, xa), (tb, xb) = track[j], track[j + 1]
        if ta <= t <= tb:
            if abs(xb - xa) > 120:         # scene cut: hold, then jump
                return xa
            u = (t - ta) / max(1e-6, tb - ta)
            xp = track[j - 1][1] if j > 0 and abs(track[j - 1][1] - xa) <= 120 else xa
            xn = track[j + 2][1] if j + 2 < n and abs(track[j + 2][1] - xb) <= 120 else xb
            return 0.5 * ((2 * xa) + (-xp + xb) * u + (2 * xp - 5 * xa + 4 * xb - xn) * u * u
                          + (-xp + 3 * xa - 3 * xb + xn) * u ** 3)
    return track[-1][1]


def detect_focus(video, cfg, cam=None):
    """Where the action is: accumulate frame-to-frame motion (webcam area ignored) and
    return a 9:16 crop box around it."""
    import numpy as np
    vw, vh, _, dur = probe(video)
    sw = 320; sh = int(round(vh * sw / vw)) // 2 * 2
    fps = max(1.0, min(4.0, 48 / max(dur, 1)))
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(video), "-vf", f"fps={fps},scale={sw}:{sh},format=gray",
                          "-f", "rawvideo", "-"], capture_output=True).stdout
    n = len(raw) // (sw * sh)
    if n < 3:
        return None
    fr = np.frombuffer(raw[:n * sw * sh], dtype=np.uint8).reshape(n, sh, sw).astype(np.float32)
    mot = np.abs(np.diff(fr, axis=0)).mean(axis=0)
    k = sw / vw
    if cam:
        for box in ((cam.get("pip") or cam), cam.get("face")):
            if box:
                x0, y0 = int(box["x"] * k), int(box["y"] * k)
                mot[max(0, y0 - 4):y0 + int(box["h"] * k) + 4, max(0, x0 - 4):x0 + int(box["w"] * k) + 4] = 0
    mot[mot < np.percentile(mot, 70)] = 0
    tot = mot.sum()
    if tot <= 0:
        return None
    ys, xs = np.indices(mot.shape)
    cx = (xs * mot).sum() / tot / k; cy = (ys * mot).sum() / tot / k
    colm = mot.sum(axis=0); rowm = mot.sum(axis=1)
    def span(arr):
        c = np.cumsum(arr) / arr.sum()
        return np.searchsorted(c, 0.08), np.searchsorted(c, 0.92)
    ry0, ry1 = span(rowm)
    # the playing area = rows with real motion (the game window); keep its whole height
    # the game screen = pixels that change at all (static UI, taskbar, black bars don't)
    c0, c1 = int(max(0, cx * k - sw * 0.12)), int(min(sw, cx * k + sw * 0.12))
    live = (fr.std(axis=0) > 6)[:, c0:c1].mean(axis=1) > 0.5
    rows = np.nonzero(live)[0]
    if rows.size > sh * 0.3:
        ry0, ry1 = rows[0], rows[-1] + 1
    h = max(vh * cfg.get("focus_min_h", 0.75), (ry1 - ry0) / k)
    h = min(h, vh); w = h * 9 / 16
    if w > vw:
        w = vw; h = w * 16 / 9
    cy = (ry0 + ry1) / 2 / k
    x = min(max(0, cx - w / 2), vw - w); y = min(max(0, cy - h / 2), vh - h)
    e2 = lambda v: int(v) // 2 * 2
    return {"x": e2(x), "y": e2(y), "w": e2(w), "h": e2(h)}

# ---------------------------------------------------------------- render
CAM_SHARP = "unsharp=5:5:0.8:5:5:0.0"     # webcam is a small inset blown up 2-4x: restore edges


def hq_scale(chain, cfg):
    """Lanczos for every resize (default bicubic is soft on big upscales) + light sharpening of
    the upscaled game picture."""
    flags = cfg.get("scale_flags", "lanczos")
    chain = re.sub(r"(scale=[^,;\[\]]+)", lambda m: m.group(1) if ("flags=" in m.group(1) or "'" in m.group(1)) else m.group(1) + f":flags={flags}", chain)
    sh = cfg.get("game_sharpen", 0.35)
    if sh:
        chain = chain.replace("[game];", f",unsharp=5:5:{sh}:5:5:0.0[game];", 1) if "[game];" in chain else chain
    return chain


COVER_SUFFIX = "_cover.jpg"


def cover_path(clip_file):
    """reel cover that sits next to a rendered clip: CASE_029.mp4 -> CASE_029_cover.jpg"""
    clip_file = Path(clip_file)
    return clip_file.with_name(clip_file.stem + COVER_SUFFIX)


def auto_cover_t(video, start, length, cfg):
    """seconds from clip start: the loudest moment after the hook (reaction = the event), not the last seconds"""
    lo = min(length * 0.5, cfg.get("hook_sec", 2.2) + 1.0)
    hi = max(lo + 0.5, length - 1.5)
    wav = work_dir(video) / "audio.wav"
    try:
        if wav.exists():
            step = 0.5
            db = loudness(wav, step)
            a, b = int((start + lo) / step), int((start + hi) / step)
            if b > a and b <= len(db):
                i = a + int(db[a:b].argmax())
                return min(max(lo, i * step - start - 0.4), hi)
    except Exception as e:
        print("cover: loudness failed:", e)
    return lo + (hi - lo) * 0.6


def make_cover(frame_png, hook, div_y, out_jpg, cfg, style="stamp"):
    """frame of the clip (no subtitles / tag / hook overlay) + the hook as a red rubber stamp.
    No CASE numbers, no streamer names. Text stays inside the 3:4 grid crop of the profile."""
    from PIL import Image, ImageDraw, ImageFilter
    hook = strip_emoji(hook)
    W, H = OUT_W, OUT_H
    yel = tuple(cfg["colors"]["yellow"]); red = tuple(cfg["colors"]["red"])
    im = Image.open(frame_png).convert("RGBA").resize((W, H))
    d = ImageDraw.Draw(im)
    if div_y:
        d.rectangle((0, div_y - 7, W, div_y + 7), fill=yel)
    text = re.sub(r"[^\w\s'’!?.,&%#$:\-\"/+]", "", (hook or "")).upper().strip()
    text = re.sub(r"\s+", " ", text)
    if text and style in HOOK_STYLES and style != "stamp":
        # same look as the hook in the video, so the cover and the first second match
        card, _, _, dim = hook_card(text, style, cfg)
        if style == "neon":
            im.alpha_composite(Image.new("RGBA", (W, H), (8, 0, 20, int(255 * dim * 0.7))))
        elif style == "caption":
            im.alpha_composite(Image.new("RGBA", (W, H), (0, 0, 0, 70)))
        lim = W + 600 if style == "tape" else 940
        k = min(1.0, lim / card.width, 760 / card.height)
        if k < 1:
            card = card.resize((int(card.width * k), int(card.height * k)), Image.LANCZOS)
        top = (div_y - int(card.height * 0.3)) if div_y else int(H * cfg.get("cover_text_y", 0.33)) - card.height // 2
        top = min(max(top, 200), H - 200 - card.height)
        im.alpha_composite(card, ((W - card.width) // 2, top)) if card.width <= W else im.paste(card, ((W - card.width) // 2, top), card)
        im.convert("RGB").save(out_jpg, quality=92)
        return out_jpg
    if text:
        maxw = 800
        for size in range(124, 60, -6):
            f = font("Anton-Regular.ttf", size)
            lines = wrap(text, f, maxw)
            if len(lines) <= 3:
                break
        lh = int(size * 1.16)
        tw = max(f.getlength(l) for l in lines)
        sw, sh = int(tw + 120), int(lh * len(lines) + 70)
        st = Image.new("RGBA", (sw, sh), (0, 0, 0, 0)); sd = ImageDraw.Draw(st)
        sd.rounded_rectangle((0, 0, sw, sh), radius=22, fill=(250, 248, 240, 242))
        sd.rounded_rectangle((14, 14, sw - 14, sh - 14), radius=14, outline=red + (255,), width=12)
        y = (sh - lh * len(lines)) / 2
        for l in lines:
            bb = f.getbbox(l)
            sd.text(((sw - f.getlength(l)) / 2, y + (lh - (bb[3] - bb[1])) / 2 - bb[1]), l, font=f, fill=red + (255,))
            y += lh
        st = st.rotate(cfg.get("cover_tilt", 5), expand=True, resample=Image.BICUBIC)
        shd = Image.new("RGBA", st.size, (0, 0, 0, 255))
        shd.putalpha(st.split()[3].filter(ImageFilter.GaussianBlur(20)).point(lambda v: int(v * 0.6)))
        # on a split layout the stamp hangs mostly below the line, so the streamer's face stays visible
        top = (div_y - int(st.height * 0.32)) if div_y else int(H * cfg.get("cover_text_y", 0.33)) - st.height // 2
        top = min(max(top, 270), H - 270 - st.height)
        x = (W - st.width) // 2
        im.alpha_composite(shd, (x + 8, top + 16)); im.alpha_composite(st, (x, top))
    im.convert("RGB").save(out_jpg, quality=92)
    return out_jpg


def render(video, clips_json, only=None, out_dir=None, cover_only=False, cover_name=None):
    cfg = load_cfg()
    vw, vh, fps, dur = probe(video)
    wd = work_dir(video)
    tr = wd / "transcript.json"
    words = []
    if tr.exists():
        for s in json.load(open(tr, encoding="utf-8"))["segments"]:
            if not is_junk(s):
                words += s["words"]
    clips = json.load(open(clips_json, encoding="utf-8"))
    if only:
        pick = [int(x) for x in str(only).split(",") if x.strip()]
        clips = [clips[i - 1] for i in pick if 1 <= i <= len(clips)]
    out_dir = Path(out_dir) if out_dir else HERE / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = wd / "tmp"
    tmp.mkdir(exist_ok=True)
    meta = []
    outs = []
    for c in clips:
        cfg = load_cfg()                      # another render may have bumped next_case
        num = cfg["next_case"]
        name = cover_name or f"CASE_{num:03d}"
        start, end = float(c["start"]), float(c["end"])
        snap_src = subs_to_words(c["subs"], words) if c.get("subs") else words
        if snap_src and cfg.get("snap", True):
            start, end = snap_bounds(snap_src, start, end, cfg)
        end = min(end, dur)
        length = end - start
        layout = c.get("layout", cfg["layout"])
        fc = c.get("facecam", cfg["facecam"])
        if c.get("facecam", "unset") is None and layout not in ("blur", "fill"):
            layout = cfg.get("nocam_layout", "fill")
        fc = fc or {}
        if fc.get("cutout") and fc.get("rect") and cfg.get("cutout_layout", "overlay") == "overlay" \
                and layout in ("bandfocus", "pipfocus", "split", "dynamic", "pip"):
            layout = "cutout"                     # cut-out people: game full screen, people over its bottom
        has_cam = layout == "split" and fc.get("w", 0) > 0

        stamp = None
        if cfg.get("case_stamp", False):
            stamp = tmp / f"{name}_stamp.png"; png_stamp(f"CASE #{num:03d}", stamp, cfg)
        out_fps = min(60, round(fps))
        hook_dir = tmp / f"{name}_hook"
        hook_style = c.get("hook_style") or auto_hook_style(c)
        hook_wh = hook_frames(c["hook"], hook_dir, out_fps, cfg, hook_style) if strip_emoji(c.get("hook")) else None
        tag = None
        if c.get("streamer"):
            tag = tmp / f"{name}_tag.png"
            png_tag("@" + c["streamer"].lstrip("@"), tag, cfg)

        dyn = layout == "dynamic" and fc.get("w", 0) > 0
        pip = layout == "pip" and fc.get("w", 0) > 0
        extra_inputs = []
        fo = c.get("focus")
        game916 = (f"[0:v]crop={fo['w']}:{fo['h']}:{fo['x']}:{fo['y']},scale={OUT_W}:{OUT_H}" if fo
                   else f"[0:v]scale=-2:{OUT_H},crop={OUT_W}:{OUT_H}")
        tr = c.get("track")
        tr_w = vh * c.get("track_ar", 9 / 16)            # the track stores left edges of a window this wide

        beats = punch_beats(video, start, length, cfg) if cfg.get("punch_in", True) else []
        if beats:
            print("  punch-in at:", ", ".join(f"{b:.1f}s" for b in beats))

        def tracked(win_w, out_w, out_h):
            """full-height window of win_w px whose centre follows the track (and pushes in on beats)"""
            win_w = int(min(vw, win_w)) // 2 * 2
            H0 = vh // 2 * 2
            if not tr and not beats:
                cx = (fo["x"] + fo["w"] / 2) if fo else vw / 2
                x = int(min(max(0, cx - win_w / 2), vw - win_w)) // 2 * 2
                return f"[0:v]crop={win_w}:{H0}:{x}:0,scale={out_w}:{out_h}"
            rate = min(60, round(fps))                    # one position per output frame -> no stepping
            lines, last = [], (None, None, None, None)
            for i in range(int(length * rate) + 2):
                t = i / rate
                if tr:
                    cx = track_x(tr, start + t) + tr_w / 2
                else:
                    cx = (fo["x"] + fo["w"] / 2) if fo else vw / 2
                z = punch_zoom(t, beats, cfg) if beats else 1.0
                w_ = int(win_w / z) // 2 * 2; h_ = int(H0 / z) // 2 * 2
                x_ = int(round(min(max(0, cx - w_ / 2), vw - w_)))
                y_ = int(round((H0 - h_) * 0.45))           # a touch above centre: heads, not feet
                cmds = []
                if w_ != last[0]:
                    cmds += [f"crop@trk w {w_}", f"crop@trk h {h_}"]
                if x_ != last[2]:
                    cmds.append(f"crop@trk x {x_}")
                if y_ != last[3]:
                    cmds.append(f"crop@trk y {y_}")
                if cmds:
                    lines.append(f"{t:.4f} " + ", ".join(cmds) + ";")
                if i == 0:
                    x0_ = x_
                last = (w_, h_, x_, y_)
            cmdf = tmp / f"{name}_track.cmd"
            cmdf.write_text("\n".join(lines), encoding="utf-8")
            return (f"[0:v]sendcmd=f='{cmdf}',format=yuv444p,crop@trk=w={win_w}:h={H0}:x={x0_}:y=0:exact=1,"
                    f"scale={out_w}:{out_h}")

        if tr and layout in ("fill", "pipfocus"):       # window follows the hero / action shot by shot
            game916 = tracked(vh * 9 / 16, OUT_W, OUT_H)
        if layout == "cutout":                    # cut-out people: clean game full screen + small faces window
            rc = fc["rect"]
            # only the heads: the top part of the people region (below it is game we already show)
            fa = fc.get("face") or {"y": rc["y"] + rc["h"] * 0.3, "h": rc["h"] * 0.3}
            hy0 = int(max(rc["y"], fa["y"] - fa["h"] * 0.5)) // 2 * 2   # hair .. chin and a bit of shoulders
            hh_ = int(min(vh, fa["y"] + fa["h"] * 1.4) - hy0) // 2 * 2
            rc = dict(rc, y=hy0)
            pw_ = int(OUT_W * cfg.get("cutout_pip_width", 0.56)) // 2 * 2
            ph_ = int(pw_ * hh_ / max(2, rc["w"])) // 2 * 2
            rad = cfg.get("pip_radius", 30)
            from PIL import Image as _Im, ImageDraw as _Dr
            mask_f, rim_f = tmp / f"{name}_cutmask.png", tmp / f"{name}_cutrim.png"
            mk = _Im.new("L", (pw_, ph_), 0); _Dr.Draw(mk).rounded_rectangle((0, 0, pw_ - 1, ph_ - 1), rad, fill=255)
            mk.save(mask_f)
            rm = _Im.new("RGBA", (pw_, ph_), (0, 0, 0, 0))
            _Dr.Draw(rm).rounded_rectangle((1, 1, pw_ - 2, ph_ - 2), rad, outline=(255, 255, 255, 210), width=4)
            rm.save(rim_f)
            px_, py_ = cfg.get("cutout_pip_x", 36), OUT_H - ph_ - cfg.get("cutout_pip_bottom", 70)
            show = float(cfg.get("cutout_show_sec", 5.0))      # 0 = the whole clip
            fade_ = (f",fade=t=out:st={max(0.0, show - 0.5):.2f}:d=0.5:alpha=1" if 0 < show < length else "")
            g = (f"{tracked(vh * 9 / 16, OUT_W, OUT_H)}[game];"
                 f"[0:v]crop={rc['w']}:{hh_}:{rc['x']}:{rc['y']},scale={pw_}:{ph_},format=rgba[pp];"
                 f"[pp][MASK]alphamerge,format=rgba[pm];[pm][RIM]overlay=0:0:format=auto,format=rgba{fade_}[ppl];"
                 f"[game][ppl]overlay={px_}:{py_}:format=auto"
                 + (f":enable='lt(t,{show:.2f})'" if 0 < show < length else "") + "[base]")
            extra_inputs = [mask_f, rim_f]
            sub_y = int(OUT_H * 0.66)
            tag_xy = (30, 200)
        elif layout == "bandfocus" and fc and fc.get("w"):   # streamer band on top, wider game below
            band = band_px(cfg); gh = OUT_H - band
            bx, by, bw, bh = band_crop(fc, band, vw, vh)
            g = (f"{tracked(vh * OUT_W / gh, OUT_W, gh)}[game];"
                 f"[0:v]crop={bw}:{bh}:{bx}:{by},scale={OUT_W}:{band},{CAM_SHARP}[cam];[cam][game]vstack[base]")
            sub_y = int(band + gh * 0.62)
            tag_xy = (30, band + 24)
        elif layout == "pipfocus" and fc and fc.get("pip"):
            pb = fc["pip"]
            pw_ = int(OUT_W * cfg.get("pip_width", 0.40)) // 2 * 2
            ph_ = int(pw_ * pb["h"] / pb["w"]) // 2 * 2
            mx, my = cfg.get("pip_margin_x", 0), cfg.get("pip_margin_y", 0)
            sub_y = int(OUT_H * 0.66)
            g = (f"{game916}[game];[0:v]crop={pb['w']}:{pb['h']}:{pb['x']}:{pb['y']},scale={pw_}:{ph_},{CAM_SHARP}[cam];"
                 f"[game][cam]overlay={mx if cfg.get('pip_side', 'left') == 'left' else OUT_W - pw_ - mx}:{my}[base]")
            tag_xy = (30, 200)
        elif layout == "blur":                    # edited videos: whole 16:9 frame + blurred full-screen backdrop
            fh = int(OUT_W * vh / vw * cfg.get("blur_zoom", 1.0)) // 2 * 2
            fy = int(OUT_H * 0.40 - fh / 2) // 2 * 2
            sub_y = min(OUT_H - 200, fy + fh + 110)
            g = (f"[0:v]split[a][b];[a]scale=-2:{OUT_H},crop={OUT_W}:{OUT_H},boxblur=30:3,eq=brightness=-0.18[bg];"
                 f"[b]scale={OUT_W}:{fh}[fg];[bg][fg]overlay=0:{fy}[base]")
            tag_xy = (30, 200)
        elif layout in ("fill", "pipfocus", "bandfocus"):     # no streamer on screen: action fills the whole frame
            sub_y = int(OUT_H * 0.66)
            g = f"{game916}[base]"
            tag_xy = (30, 200)
        elif dyn:
            band_h = int(OUT_H * cfg.get("band_h", 0.25)) // 2 * 2
            ar = OUT_W / band_h                                   # band aspect, used in both states
            cw = fc["w"]; ch = int(round(cw / ar)) // 2 * 2
            if ch > fc["h"]:
                ch = fc["h"]; cw = int(round(ch * ar)) // 2 * 2
            cx = fc["x"] + (fc["w"] - cw) // 2; cy = fc["y"] + (fc["h"] - ch) // 2
            pw = int(OUT_W * cfg.get("dyn_pip_width", 0.40)) // 2 * 2
            x0, y0 = cfg.get("dyn_pip_x", 36), cfg.get("dyn_pip_y", 150)
            iv = expand_intervals(video, words, start, end, cfg)
            P = progress_expr(iv, cfg.get("expand_ramp", 0.35))
            print("  expand at:", ", ".join(f"{a:.1f}-{b:.1f}s" for a, b in iv) or "none")
            sub_y = int(OUT_H * 0.64)
            g = (f"[0:v]scale=-2:{OUT_H},crop={OUT_W}:{OUT_H}[game];"
                 f"[0:v]crop={cw}:{ch}:{cx}:{cy},"
                 f"scale=w='trunc(({pw}+({OUT_W}-{pw})*({P}))/2)*2':h=-2:eval=frame[cam];"
                 f"[game][cam]overlay=x='{x0}*(1-({P}))':y='{y0}*(1-({P}))':eval=frame[base]")
            tag_xy = (x0, band_h + 24)
        elif pip:
            pw = int(OUT_W * cfg.get("pip_width", 0.42)) // 2 * 2
            ph = int(pw * fc["h"] / fc["w"]) // 2 * 2
            mp, gp, rp, sp, m, sh = pip_assets(pw, ph, tmp, cfg)
            b = m
            px = 40 + m if cfg.get("pip_pos", "top-right") == "top-left" else OUT_W - pw - 40 - m
            py = cfg.get("pip_top", 170) + m
            sub_y = int(OUT_H * 0.64)
            g = (f"[0:v]scale=-2:{OUT_H},crop={OUT_W}:{OUT_H},split[game][gsrc];"
                 f"[gsrc]crop={pw + 2 * m}:{ph + 2 * m}:{px - m}:{py - m},boxblur=22:2,"
                 f"eq=brightness=0.07:saturation=1.15,format=rgba[gl0];[gl0][GMASK]alphamerge[glass];"
                 f"[0:v]crop={fc['w']}:{fc['h']}:{fc['x']}:{fc['y']},scale={pw}:{ph},format=rgba[cam0];"
                 f"[cam0][MASK]alphamerge[cam];"
                 f"[game][SHADOW]overlay={px - m - sh}:{py - m - sh}[g0];"
                 f"[g0][glass]overlay={px - m}:{py - m}[g1];"
                 f"[g1][cam]overlay={px}:{py}[g2];[g2][RIM]overlay={px - m}:{py - m}[base]")
            extra_inputs = [mp, rp, gp, sp]
            tag_xy = (px, py + ph + b + 14)
        elif has_cam:
            cam_h = cfg["split_cam_h"]
            game_h = OUT_H - cam_h
            sub_y = int(cam_h + game_h * 0.62)
            g = (f"[0:v]crop=iw*{cfg['game_crop_w']}:ih:(iw-iw*{cfg['game_crop_w']})/2:0,"
                 f"scale={OUT_W}:{game_h}:force_original_aspect_ratio=increase,crop={OUT_W}:{game_h}[game];"
                 f"[0:v]crop={fc['w']}:{fc['h']}:{fc['x']}:{fc['y']},"
                 f"scale={OUT_W}:{cam_h}:force_original_aspect_ratio=increase,crop={OUT_W}:{cam_h}[cam];"
                 f"[cam][game]vstack=inputs=2[base]")
            tag_xy = (30, cam_h - 100)
        else:
            sub_y = int(OUT_H * 0.70)
            fg_h = int(OUT_W * vh / vw * cfg.get("full_zoom", 1.35))
            g = (f"[0:v]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase,crop={OUT_W}:{OUT_H},"
                 f"boxblur=30:3,eq=brightness=-0.12[bg];"
                 f"[0:v]scale=-2:{fg_h},crop={OUT_W}:{fg_h}[fg];"
                 f"[bg][fg]overlay=0:(H-h)/2[base]")
            tag_xy = (30, (OUT_H - fg_h) // 2 - 100)

        div_y = (band_px(cfg) if layout == "bandfocus" and fc and fc.get("w")
                 else cfg["split_cam_h"] if has_cam and not (dyn or pip) and layout == "split" else None)

        def cover_now(dst):
            """one clean frame of the same layout (no subs / tag / hook) -> stamped reel cover"""
            at = c.get("cover_at")
            t_c = (float(at) - start) if at is not None else auto_cover_t(video, start, length, cfg)
            t_c = min(max(0.0, t_c), max(0.0, length - 0.1))
            cin = ["-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", video]
            for ex in extra_inputs:
                cin += ["-i", ex]
            ch = g
            for k, tok in enumerate(["[MASK]", "[RIM]", "[GMASK]", "[SHADOW]"][:len(extra_inputs)]):
                ch = ch.replace(tok, f"[{k + 1}:v]")
            ch = hq_scale(ch + f";[base]select='gte(t,{t_c:.3f})'[cv]", cfg)
            png = tmp / f"{name}_cover.png"
            run(["ffmpeg", "-nostdin", "-y", "-v", "error", *cin, "-filter_complex", ch, "-map", "[cv]", "-frames:v", "1", png])
            make_cover(png, c.get("hook"), div_y, dst, cfg, hook_style)
            print("cover", dst, f"(at {t_c:.1f}s)")
            return dst

        if cover_only:
            outs.append(cover_now(cover_path(out_dir / f"{name}.mp4")))
            continue

        ass = tmp / f"{name}.ass"
        clip_words = subs_to_words(c["subs"], words) if c.get("subs") else words
        make_ass(clip_words, start, end, ass, cfg, sub_y)
        ass_f = str(ass).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        fonts_f = str(FONTS).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        chain = g + f";[base]subtitles='{ass_f}':fontsdir='{fonts_f}'[s]"
        chain += f";[0:a]afade=t=out:st={max(0, length - 0.35):.2f}:d=0.35[aout]"
        inputs = ["-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", video]
        idx = 1
        for ex in extra_inputs:
            inputs += ["-i", ex]
        if extra_inputs:
            for k, tok in enumerate(["[MASK]", "[RIM]", "[GMASK]", "[SHADOW]"][:len(extra_inputs)]):
                chain = chain.replace(tok, f"[{k + 1}:v]")
            idx = 1 + len(extra_inputs)
        last = "s"
        if stamp:
            inputs += ["-i", stamp]
            chain += f";[{last}][{idx}:v]overlay=W-w-30:40[v{idx}]"; last = f"v{idx}"; idx += 1
        if tag:
            inputs += ["-i", tag]
            chain += f";[{last}][{idx}:v]overlay={tag_xy[0]}:{tag_xy[1]}[v{idx}]"; last = f"v{idx}"; idx += 1
        if hook_wh:
            hs = cfg["hook_sec"]
            dim = hook_wh[3]
            hook_cy = OUT_H * hook_wh[2]
            if cfg.get("hook_auto_pos", True):
                try:                                       # a few clean frames of the hook's seconds
                    import cv2
                    cin = ["-ss", f"{start:.3f}", "-t", f"{min(length, hs):.3f}", "-i", video]
                    for ex in extra_inputs:
                        cin += ["-i", ex]
                    ch = g
                    for k, tok in enumerate(["[MASK]", "[RIM]", "[GMASK]", "[SHADOW]"][:len(extra_inputs)]):
                        ch = ch.replace(tok, f"[{k + 1}:v]")
                    ch = hq_scale(ch + f";[base]fps={3 / max(0.5, hs):.3f}[hp]", cfg)
                    hpd = tmp / f"{name}_hookpos"; hpd.mkdir(exist_ok=True)
                    run(["ffmpeg", "-nostdin", "-y", "-v", "error", *cin, "-filter_complex", ch, "-map", "[hp]",
                         "-frames:v", "3", str(hpd / "f%d.jpg")])
                    frames = [im for im in (cv2.imread(str(f)) for f in sorted(hpd.glob("f*.jpg"))) if im is not None]
                    top_px = (band_px(cfg) - hook_wh[1] * 0.2) if (layout == "bandfocus" and fc and fc.get("w")) else None
                    hook_cy = hook_spot(frames, hook_wh[0], hook_wh[1], hook_cy, sub_y, cfg, top_px)
                except Exception as e:
                    print("  hook placement skipped:", e)
            hy = int(hook_cy - hook_wh[1] / 2)
            inputs += ["-framerate", str(out_fps), "-i", str(hook_dir / "h%04d.png")]
            chain += (f";color=c=black:s={OUT_W}x{OUT_H}:r={out_fps}:d={hs:.2f},format=rgba,"
                      f"colorchannelmixer=aa={dim},fade=t=out:st={hs - 0.45:.2f}:d=0.45:alpha=1[dk]"
                      f";[{last}][dk]overlay=0:0:eof_action=pass[dm]"
                      f";[dm][{idx}:v]overlay=(W-w)/2:{hy}:eof_action=pass[v{idx}]")
            last = f"v{idx}"; idx += 1
        out = out_dir / f"{name}.mp4"
        chain = hq_scale(chain, cfg)
        cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", *inputs, "-filter_complex", chain,
               "-map", f"[{last}]", "-map", "[aout]",
               "-r", str(out_fps), *venc(cfg, "final"),
               "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
               "-movflags", "+faststart", out]
        import time as _tm
        _t0 = _tm.time()
        run_enc(cmd, cfg)
        print(f"encoded {name} in {_tm.time() - _t0:.1f}s ({'videotoolbox' if 'h264_videotoolbox' in cmd else 'x264'})")
        if cfg.get("outro", True):
            append_outro(out, out_fps, cfg, tmp)
        if cfg.get("cover", True):
            try:
                cover_now(cover_path(out))
            except Exception as e:
                print("cover failed:", e)
        meta.append({"file": out.name, "case": num, "start": ts(start), "end": ts(end),
                     **{k: c[k] for k in ("title", "description", "streamer", "hook") if k in c}})
        cfg = load_cfg()
        cfg["next_case"] = max(cfg.get("next_case", 0), num + 1)
        save_cfg(cfg)
        outs.append(out)
        print("OK", out)
    if cover_only:
        shutil.rmtree(tmp, ignore_errors=True)
        return outs
    with open(out_dir / "captions.md", "a", encoding="utf-8") as f:
        for m in meta:
            f.write(f"## {m['file']}  (CASE #{m['case']:03d}, {m['start']}-{m['end']})\n")
            f.write(f"Title: {m.get('title', '')}\n\n{m.get('description', '')}\n\n")
    shutil.rmtree(tmp, ignore_errors=True)
    return outs


def layout_frame(video, sec=60):
    wd = work_dir(video)
    out = wd / "frame.png"
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", str(sec), "-i", video, "-frames:v", "1", out])
    vw, vh, _, _ = probe(video)
    print(f"Frame saved: {out}  (video {vw}x{vh})")


# ---------------------------------------------------------------- studio (local web tool) + cut
LIVE_PROCS = {}


def live_status(stem, cfg=None):
    sp = streams_dir(cfg) / stem / "live_status.json"
    try:
        st = json.loads(sp.read_text(encoding="utf-8"))
    except Exception:
        return {"state": "none", "alive": False}
    import time
    age = time.time() - st.get("updated", 0)
    pid_ok = False
    pr = LIVE_PROCS.get(stem)
    if pr is not None and pr.poll() is not None:     # our child and it has exited
        st["alive"] = False
        return st
    if st.get("pid") and age < 600:
        try:
            os.kill(int(st["pid"]), 0); pid_ok = True
        except (OSError, ValueError):
            pass
    st["alive"] = st.get("state") not in ("stopped", "error") and (age < 20 or pid_ok)
    return st


def vod_status(stem, cfg=None):
    sp = streams_dir(cfg) / stem / "vod_status.json"
    try:
        st = json.loads(sp.read_text(encoding="utf-8"))
    except Exception:
        return {"state": "none", "alive": False}
    pid_ok = False
    pr = VOD_PROCS.get(stem)
    if pr is not None and pr.poll() is not None:
        pid_ok = False
    elif st.get("pid"):
        try:
            os.kill(int(st["pid"]), 0); pid_ok = True
        except (OSError, ValueError):
            pass
    st["alive"] = pid_ok and st.get("state") not in ("done", "error")
    if st.get("state") not in ("done", "error") and not pid_ok:
        st["state"], st["msg"] = "error", "процесс остановился — запусти поиск снова"
    return st


VOD_PROCS = {}


def studio(port=8765):
    import http.server, webbrowser, time, threading, queue
    from urllib.parse import unquote, parse_qs, urlparse
    JOBS.mkdir(exist_ok=True)

    # ---- render queue: one clip at a time (shared tmp dirs and CASE numbers)
    RQ = queue.Queue()
    RSTATE = {}            # "stem|id" -> queued / rendering / error

    def worker():
        while True:
            stem, pid = RQ.get()
            key = f"{stem}|{pid}"
            RSTATE[key] = "rendering"
            log = JOBS / f"{stem}_render.log"
            with open(log, "a", encoding="utf-8") as lf:
                lf.write(f"\n=== render {pid} {time.strftime('%H:%M:%S')}\n"); lf.flush()
                r = subprocess.run([sys.executable, "-u", str(HERE / "er_clip.py"), "final", f"jobs/{stem}.json", pid],
                                   cwd=str(HERE), stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            if r.returncode == 0:
                RSTATE.pop(key, None)
            else:
                RSTATE[key] = "error"
    threading.Thread(target=worker, daemon=True).start()

    def body_json(h):
        n = int(h.headers.get("Content-Length", 0))
        return json.loads(h.rfile.read(n) or b"{}")

    def new_stem(prefix):
        return f"{re.sub(r'[^A-Za-z0-9_-]', '', prefix)[:40] or 'video'}_{time.strftime('%m%d_%H%M%S')}"

    RESTARTING = set()

    def restart_live(stem):
        v = next((v for v in lib_load()["videos"] if v["id"] == stem), None)
        st_obj = v and next((s for s in lib_load()["streamers"] if s["id"] == v["streamer"]), None)
        if not st_obj:
            raise ValueError("нет такого эфира")
        dd = streams_dir() / stem
        (dd / "STOP").write_text("1")
        RESTARTING.add(stem)

        def again():
            try:
                for _ in range(90):                   # wait until the old process has finished
                    if live_status(stem).get("state") == "stopped":
                        break
                    time.sleep(1)
                try:
                    (dd / "STOP").unlink()
                except FileNotFoundError:
                    pass
                spawn_live(st_obj["channel"], stem)
                time.sleep(25)
            finally:
                RESTARTING.discard(stem)
        threading.Thread(target=again, daemon=True).start()

    def spawn_live(channel, stem):
        log = open(JOBS / f"{stem}_live.log", "a", encoding="utf-8")
        LIVE_PROCS[stem] = subprocess.Popen([sys.executable, "-u", str(HERE / "er_clip.py"), "live", channel, stem],
                                            cwd=str(HERE), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)

    def watchdog():
        """A recording stops only by the Stop button. If its process died (crash, Mac restart,
        Studio restarted) it is started again for the same session."""
        while True:
            time.sleep(15)
            try:
                lib = lib_load()
                cfg = load_cfg()
                lives = [v for v in lib["videos"] if v.get("kind") == "live"]
                alive_ch = set()
                for v in lives:
                    if live_status(v["id"], cfg).get("alive"):
                        alive_ch.add(v.get("url"))
                cur = code_version()
                for v in lives:
                    stem = v["id"]
                    d = streams_dir(cfg) / stem
                    st = live_status(stem, cfg)
                    if st.get("alive") and st.get("code") != cur and stem not in RESTARTING \
                            and time.time() - st.get("started", time.time()) > 20:
                        print(f"watchdog: {stem} runs old code — restarting onto the new one", flush=True)
                        restart_live(stem)
                        continue
                    if st.get("alive") or st.get("state") in ("stopped", "error", "none") or (d / "STOP").exists():
                        continue
                    pr = LIVE_PROCS.get(stem)
                    if pr and pr.poll() is None:
                        continue
                    if time.time() - st.get("updated", 0) > 12 * 3600:
                        continue
                    if v.get("url") in alive_ch:          # this channel is already recorded by a newer session
                        st["state"] = "stopped"; st.pop("alive", None)
                        (d / "live_status.json").write_text(json.dumps(st, ensure_ascii=False))
                        continue
                    st_obj = next((s for s in lib["streamers"] if s["id"] == v["streamer"]), None)
                    if not st_obj:
                        continue
                    print(f"watchdog: restarting live {stem}", flush=True)
                    spawn_live(st_obj["channel"], stem)
                    alive_ch.add(v.get("url"))
            except Exception as e:
                print("watchdog:", e, flush=True)
    threading.Thread(target=watchdog, daemon=True).start()

    def clean_stopped():
        """raw pieces of recordings that are no longer running take a lot of disk; moments stay"""
        import er_live
        time.sleep(20)                                  # let the watchdog resume crashed recordings first
        freed = 0
        for v in lib_load()["videos"]:
            if v.get("kind") != "live":
                continue
            st = live_status(v["id"])
            if st.get("alive") or v["id"] in RESTARTING or st.get("state") not in ("stopped", "error", "none"):
                continue
            freed += er_live.clear_raw(streams_dir() / v["id"] / "rec")
        if freed:
            print(f"freed {freed / 1e9:.1f} GB of raw recordings of stopped streams", flush=True)
    threading.Thread(target=clean_stopped, daemon=True).start()

    def start_live(st):
        stem = new_stem("live_" + st["channel"])
        lib = lib_load()
        url = f"https://twitch.tv/{st['channel']}" if st.get("platform") == "twitch" else f"https://www.youtube.com/@{st['channel']}/live"
        lib["videos"].append({"id": stem, "streamer": st["id"], "kind": "live", "url": url,
                              "title": "Эфир " + time.strftime("%d.%m %H:%M"), "created": time.time()})
        lib_save(lib)
        (streams_dir() / stem).mkdir(parents=True, exist_ok=True)
        spawn_live(st["channel"], stem)
        return stem

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj):
            return self._send(200, json.dumps(obj, ensure_ascii=False).encode(), "application/json")

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: unquote(v[0]) for k, v in parse_qs(u.query).items()}
            if self.path.startswith("/media/"):
                parts = unquote(self.path[len("/media/"):].split("?")[0]).split("/")
                if len(parts) != 2:
                    return self._send(404, b"", "text/plain")
                fp = streams_dir() / Path(parts[0]).name / Path(parts[1]).name
                if not fp.exists():
                    return self._send(404, b"", "text/plain")
                size = fp.stat().st_size
                rng = self.headers.get("Range")
                a, b = 0, size - 1
                if rng and rng.startswith("bytes="):
                    x, y = rng[6:].split("-")
                    a = int(x) if x else 0
                    b = int(y) if y else min(size - 1, a + 4 * 1024 * 1024)
                self.send_response(206 if rng else 200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(b - a + 1))
                if rng:
                    self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
                self.end_headers()
                with open(fp, "rb") as f:
                    f.seek(a)
                    left = b - a + 1
                    while left > 0:
                        chunk = f.read(min(262144, left))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break
                        left -= len(chunk)
                return
            if self.path.startswith("/fonts/"):
                fp = FONTS / Path(self.path[len("/fonts/"):]).name
                if fp.exists():
                    return self._send(200, fp.read_bytes(), "font/ttf")
                return self._send(404, b"", "text/plain")
            if u.path == "/api/library":
                lib = lib_load()
                cfg = load_cfg()
                for v in lib["videos"]:
                    if v.get("kind") == "live":
                        v["alive"] = live_status(v["id"], cfg).get("alive", False)
                    else:
                        v["picks"] = final_path(v["id"]).exists()
                        vs = vod_status(v["id"], cfg)
                        v["auto"] = vs.get("state") if vs.get("state") != "none" else None
                        v["auto_alive"] = vs.get("alive", False)
                return self._json(lib)
            if u.path == "/api/job":
                fp = JOBS / f"{Path(q.get('stem', '')).name}.json"
                return self._json(json.loads(fp.read_text(encoding="utf-8")) if fp.exists() else {})
            if u.path == "/api/trends":                  # GTA 6 trends: searches / reddit / hot shorts
                import er_trends
                return self._json(er_trends.get(force=bool(q.get("force")), ytdlp=ytdlp_cmd(),
                                                max_age_min=load_cfg().get("trends_ttl_min", 30)))
            if u.path == "/api/trends/match":            # search phrases that fit one clip
                import er_trends
                st = Path(q.get("job", "")).stem
                pk = next((p for p in read_picks(st) if p["id"] == q.get("id")), None) if final_path(st).exists() else None
                if not pk:
                    return self._json({"match": []})
                txt = " ".join(str(pk.get(k) or "") for k in ("hook", "title", "description", "said", "reason"))
                return self._json({"match": er_trends.match(txt, er_trends.get(quick=True, ytdlp=ytdlp_cmd()), 8)})
            if u.path == "/api/vod/status":
                return self._json(vod_status(Path(q.get("stem", "")).name))
            if u.path == "/api/live/status":
                return self._json(live_status(Path(q.get("stem", "")).name))
            if u.path == "/api/render_status":
                stem = Path(q.get("stem", "")).name
                return self._json({k.split("|", 1)[1]: v for k, v in list(RSTATE.items()) if k.startswith(stem + "|")})
            if u.path in ("/meta", "/words"):
                cfg = load_cfg()
                st = Path(q.get("job", "")).stem
                base = streams_dir(cfg) / st
                if u.path == "/meta":
                    meta = ensure_meta(base, cfg)
                    body = json.dumps({"meta": meta, "cfg": {k: cfg.get(k) for k in
                                       ("split_cam_h", "game_crop_w", "hook_sec", "words_per_line", "pip_width", "pip_side", "band_px", "cam_layout", "nocam_layout", "sub_size")}}).encode()
                    return self._send(200, body, "application/json")
                seg = base / Path(q.get("seg", "")).name
                tp = work_dir(seg) / "transcript.json" if seg.exists() else None
                words = []
                if tp and tp.exists():
                    for sg in json.loads(tp.read_text(encoding="utf-8"))["segments"]:
                        if not is_junk(sg):
                            words += sg["words"]
                return self._send(200, json.dumps(words).encode(), "application/json")
            if u.path == "/hookcard":                        # the hook card exactly as the render draws it
                import io
                st_, kind, cy, dim = hook_card(q.get("text", "")[:200] or " ", q.get("style", "stamp"), load_cfg())
                buf = io.BytesIO(); st_.save(buf, "PNG")
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("X-Hook", json.dumps({"anim": kind, "cy": cy, "dim": dim}))
                self.send_header("Access-Control-Expose-Headers", "X-Hook")
                self.send_header("Content-Length", str(buf.tell()))
                self.end_headers(); self.wfile.write(buf.getvalue())
                return None
            if u.path == "/final":
                st = Path(q.get("job", "")).stem
                if final_path(st).exists() and q.get("tracks") != "0":
                    try:
                        cfg = load_cfg()
                        ensure_tracks(st, streams_dir(cfg) / st, cfg)
                    except Exception as e:
                        print("track failed:", e)
                try:
                    ensure_hook_styles(st)
                except Exception as e:
                    print("hook style failed:", e)
                return self._json(read_picks(st))
            if u.path == "/status":
                st = Path(q.get("job", "")).stem
                return self._json({"review": (JOBS / f"{st}_review.md").exists(), "final": final_path(st).exists()})
            if u.path == "/log":
                lp = JOBS / Path(q.get("name", "")).name
                txt = lp.read_text(encoding="utf-8", errors="replace")[-4000:] if lp.exists() else ""
                return self._send(200, txt.encode(), "text/plain; charset=utf-8")
            if u.path == "/cover":                      # reel cover of a rendered pick (?dl=1 -> download)
                st = Path(q.get("job", "")).stem
                pk = next((p for p in read_picks(st) if p["id"] == q.get("id")), None) if final_path(st).exists() else None
                fp = cover_path(Path(pk["rendered_dir"]) / pk["rendered"]) if pk and pk.get("rendered") and pk.get("rendered_dir") else None
                if not fp or not fp.exists():
                    return self._send(404, b"", "text/plain")
                body = fp.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if q.get("dl"):
                    self.send_header("Content-Disposition", f'attachment; filename="{fp.name}"')
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path in ("/", "/index.html"):
                return self._send(200, (HERE / "studio.html").read_bytes(), "text/html; charset=utf-8")
            self._send(404, b"not found", "text/plain")

        def do_POST(self):
            try:
                d = body_json(self)
                return self._json(self.post(self.path, d) or {"ok": True})
            except Exception as e:
                import traceback; traceback.print_exc()
                return self._json({"ok": False, "error": str(e)})

        def post(self, path, d):
            if path == "/api/streamer":
                lib = lib_load()
                ch = d.get("channel", "").strip()
                m = re.search(r"twitch\.tv/([A-Za-z0-9_]+)", ch) or re.search(r"youtube\.com/(?:@|channel/)([\w.-]+)", ch)
                if m:
                    ch = m.group(1)
                ch = ch.lstrip("@").strip()
                if d.get("platform") == "twitch":
                    ch = ch.lower()
                name = d.get("name", "").strip() or ch
                if not name:
                    raise ValueError("Нужно имя или канал")
                st = {"id": "s" + str(int(time.time() * 1000)), "platform": d.get("platform", "twitch"),
                      "name": name, "channel": ch}
                lib["streamers"].append(st); lib_save(lib)
                return {"ok": True, "streamer": st}
            if path == "/api/streamer_del":
                lib = lib_load()
                lib["streamers"] = [s for s in lib["streamers"] if s["id"] != d["id"]]
                lib["videos"] = [v for v in lib["videos"] if v["streamer"] != d["id"]]
                lib_save(lib); return None
            if path == "/api/video":
                lib = lib_load()
                url = d["url"].strip()
                old = next((v for v in lib["videos"] if v["streamer"] == d["streamer"] and v.get("url") == url), None)
                if old:
                    return {"ok": True, "video": old}
                m = re.search(r"videos/(\d+)|(?:v=|youtu\.be/|live/|shorts/)([\w-]{11})", url)
                vid = (m.group(1) or m.group(2)) if m else "video"
                v = {"id": new_stem(vid), "streamer": d["streamer"], "kind": "vod", "url": url,
                     "title": d.get("title") or ("Запись " + time.strftime("%d.%m %H:%M")), "created": time.time()}
                lib["videos"].append(v); lib_save(lib)
                return {"ok": True, "video": v}
            if path == "/api/video_del":
                lib = lib_load()
                lib["videos"] = [v for v in lib["videos"] if v["id"] != d["id"]]
                lib_save(lib); return None
            if path == "/api/video_rename":
                lib = lib_load()
                for v in lib["videos"]:
                    if v["id"] == d["id"]:
                        v["title"] = d["title"][:80]
                lib_save(lib); return None
            if path == "/api/open":
                st = next((s for s in lib_load()["streamers"] if s["id"] == d["streamer"]), None)
                folder = streamer_dir(st)
                subprocess.Popen(["open", str(folder)])
                return {"ok": True, "path": str(folder)}
            if path in ("/api/cover/make", "/api/cover/reveal"):
                st = Path(d["job"]).stem
                if path == "/api/cover/make":            # blocking: a cover is one frame, a few seconds
                    at = d.get("at")
                    r = subprocess.run([sys.executable, "-u", str(HERE / "er_clip.py"), "cover", f"jobs/{st}.json", d["id"],
                                        "auto" if at in (None, "auto") else f"{float(at):.3f}"],
                                       cwd=str(HERE), capture_output=True, text=True, stdin=subprocess.DEVNULL)
                    if r.returncode != 0:
                        raise RuntimeError((r.stderr or r.stdout).strip()[-400:] or "cover failed")
                pk = next((p for p in read_picks(st) if p["id"] == d["id"]), None)
                if not pk or not pk.get("rendered"):
                    raise ValueError("Сначала отрендери клип")
                fp = cover_path(Path(pk["rendered_dir"]) / pk["rendered"])
                if path == "/api/cover/reveal":
                    if not fp.exists():
                        raise ValueError("Обложки ещё нет — нажми «Сделать обложку»")
                    subprocess.Popen(["open", "-R", str(fp)])
                return {"ok": True, "path": str(fp), "exists": fp.exists(), "cover_at": pk.get("cover_at")}
            if path == "/api/texts":                     # titles / descriptions / captions, hook stays
                import er_live
                return {"ok": True, **er_live.retext(Path(d["job"]).stem, d["id"])}
            if path == "/api/rehook":                    # another hook for one clip
                import er_live
                return {"ok": True, **er_live.rehook(Path(d["job"]).stem, d["id"])}
            if path == "/api/vod/auto":                 # find moments in a past stream
                stem = Path(d["stem"]).name
                if vod_status(stem).get("alive"):
                    return {"ok": True, "existing": True}
                (streams_dir() / stem).mkdir(parents=True, exist_ok=True)
                log = open(JOBS / f"{stem}_vod.log", "a", encoding="utf-8")
                VOD_PROCS[stem] = subprocess.Popen([sys.executable, "-u", str(HERE / "er_clip.py"), "vod", stem],
                                                   cwd=str(HERE), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
                (streams_dir() / stem / "vod_status.json").write_text(json.dumps(
                    {"state": "start", "msg": "запускаю…", "updated": time.time(), "pid": VOD_PROCS[stem].pid}))
                return {"ok": True}
            if path == "/api/streamer_update":
                lib = lib_load()
                for s_ in lib["streamers"]:
                    if s_["id"] == d["id"]:
                        ch = d.get("channel", s_.get("channel", "")).strip()
                        m = re.search(r"twitch\.tv/([A-Za-z0-9_]+)", ch) or re.search(r"youtube\.com/(?:@|channel/)([\w.-]+)", ch)
                        if m:
                            ch = m.group(1)
                        ch = ch.lstrip("@")
                        s_["channel"] = ch.lower() if s_["platform"] == "twitch" else ch
                        if d.get("name"):
                            s_["name"] = d["name"].strip()
                lib_save(lib); return None
            if path == "/api/live/start":
                st = next((s for s in lib_load()["streamers"] if s["id"] == d["streamer"]), None)
                if not st or not st.get("channel"):
                    raise ValueError("Сначала укажи канал стримера")
                for v in lib_load()["videos"]:
                    if v["streamer"] == st["id"] and v.get("kind") == "live" and live_status(v["id"]).get("alive"):
                        return {"ok": True, "stem": v["id"], "existing": True}
                return {"ok": True, "stem": start_live(st)}
            if path == "/api/live/stop":
                stem = Path(d["stem"]).name
                (streams_dir() / stem / "STOP").write_text("1")
                return None
            if path == "/api/live/restart":              # apply new code/settings, same session
                restart_live(Path(d["stem"]).name)
                return None
            if path == "/api/live/mark":
                stem = Path(d["stem"]).name
                with open(streams_dir() / stem / "marks.jsonl", "a") as f:
                    f.write(json.dumps({"wall": time.time()}) + "\n")
                return None
            if path == "/save":                          # marks of a VOD
                stem = Path(d.get("stem") or new_stem("video")).name
                job = {"url": d["url"].strip(), "clips": d["clips"], "streamer": d.get("streamer")}
                (JOBS / f"{stem}.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
                return {"ok": True, "file": f"jobs/{stem}.json"}
            if path == "/final_save":                    # merge edits by pick id
                st = Path(d["job"]).stem
                edits = {p["id"]: p for p in d["picks"] if p.get("id")}
                keys = ("start", "end", "hook", "title", "description", "removed", "layout", "yt_published", "yt_url",
                        "title_ru", "description_ru", "ig_caption", "ig_caption_ru", "ig_published", "ig_url", "hook_style")
                def apply(ps):
                    for p in ps:
                        e = edits.get(p["id"])
                        if e:
                            for k in keys:
                                if k in e:
                                    p[k] = e[k]
                update_picks(st, apply)
                return None
            if path == "/render":
                st = Path(d["job"]).stem
                ids = d.get("ids") or [p["id"] for p in read_picks(st) if not p.get("removed") and not p.get("rendered")]
                for pid in ids:
                    key = f"{st}|{pid}"
                    if RSTATE.get(key) in ("queued", "rendering"):
                        continue
                    RSTATE[key] = "queued"; RQ.put((st, pid))
                return {"ok": True, "queued": ids}
            if path == "/cut":
                f = d["file"]
                log = JOBS / (Path(f).stem + ".log")
                with open(log, "w", encoding="utf-8") as lf:
                    subprocess.Popen([sys.executable, "-u", str(HERE / "er_clip.py"), "prep", f],
                                     cwd=str(HERE), stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                return {"ok": True, "log": log.name}
            raise ValueError("unknown " + path)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    url = f"http://localhost:{port}"
    print(f"Studio: {url}   (Ctrl+C to stop; live recordings keep running — stop them in Studio)")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


def job_paths(job_path):
    cfg = load_cfg()
    job_path = Path(job_path)
    if not job_path.is_absolute():
        job_path = HERE / job_path
    stem = job_path.stem
    dest = Path(cfg.get("downloads_dir", str(HERE.parent / "streams"))).expanduser() / stem
    return cfg, job_path, stem, dest


def prep(job_path):
    """Download the marked pieces (+padding) as raw material, transcribe, detect webcam,
    and write a compact review file for Claude to pick the real peak moments."""
    import numpy as np
    cfg, job_path, stem, dest = job_paths(job_path)
    job = json.load(open(job_path, encoding="utf-8"))
    url, clips = job["url"], job["clips"]
    pad = cfg.get("cut_pad", 12)
    dest.mkdir(parents=True, exist_ok=True)
    local = Path(url).expanduser().exists()
    meta, out = {}, [f"# {stem} | {url}\n", "times below are seconds INSIDE each segment\n"]
    for i, c in enumerate(clips, 1):
        s = max(0.0, float(c["start"]) - pad)
        e = float(c["end"]) + pad
        seg = dest / f"seg{i:02d}.mp4"
        if not seg.exists():
            if local:
                run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{s:.2f}", "-to", f"{e:.2f}", "-i",
                     str(Path(url).expanduser()), *venc(cfg, "temp"),
                     "-c:a", "aac", str(seg)])
            else:
                cmd = ["yt-dlp", "--no-playlist", "-f", "bv*[height<=1080]+ba/b[height<=1080]",
                       "--merge-output-format", "mp4", "--download-sections", f"*{s:.2f}-{e:.2f}",
                       "-o", str(seg)]
                if cfg.get("cookies_browser"):
                    cmd += ["--cookies-from-browser", cfg["cookies_browser"]]
                import er_cache
                if not er_cache.get_piece(url, s, e, seg, cfg, 1080):
                    run(cmd + [url])
                    er_cache.put_piece(url, s, e, seg, cfg, 1080)
        wd = work_dir(seg)
        wav = wd / "audio.wav"
        extract_audio(seg, wav)
        data = transcribe(wav, wd / "transcript.json", cfg)
        fc = detect_facecam(seg, cfg)
        focus = detect_focus(seg, cfg, fc)
        meta[seg.name] = {"facecam": fc, "focus": focus, "offset": s, "cam_v": CAM_V}
        print(f"seg{i:02d}: webcam {'found' if fc else 'NOT found -> full screen'}")
        db = loudness(wav, step=0.5)
        z = (db - np.median(db)) / (db.std() + 1e-6)
        peaks = sorted(np.argsort(-z)[:4] / 2)
        out.append(f"\n## {seg.name} | {len(db) / 2:.0f}s | webcam: {'yes' if fc else 'no'} | "
                   f"marked {float(c['start']) - s:.0f}-{float(c['end']) - s:.0f}s")
        if c.get("hook"):
            out.append(f"user hook: {c['hook']}")
        out.append("loud at: " + ", ".join(f"{p:.0f}s" for p in peaks))
        for sg in data["segments"]:
            if not is_junk(sg):
                out.append(f"{sg['start']:.1f}-{sg['end']:.1f}: {sg['text']}")
    meta_update(dest, meta)                   # merge: the folder may also hold auto-found moments
    (HERE / "jobs" / f"{stem}_review.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"\nREADY: jobs/{stem}_review.md — tell Claude «готово», he picks the peaks and writes jobs/{stem}_final.json")


def ensure_tracks(stem, dest, cfg, meta=None):
    """Compute the moving 9:16 window for no-webcam picks once and cache it in <stem>_final.json."""
    if not final_path(stem).exists():
        return []
    picks = read_picks(stem)
    meta = meta if meta is not None else ensure_meta(dest, cfg)
    tracks = {}
    for pk in picks:
        if pk.get("removed") or pk.get("seg") not in meta:
            continue
        m = meta.get(pk["seg"], {})
        lay = pk.get("layout") or (cfg.get("cam_layout", "pipfocus") if m.get("facecam") else cfg.get("nocam_layout", "fill"))
        if lay not in ("fill", "pipfocus", "bandfocus") or not cfg.get("track", True):
            continue
        ar_ = track_ar(lay if m.get("facecam") and not m["facecam"].get("cutout") else "fill", cfg)
        is_cut = bool((m.get("facecam") or {}).get("cutout"))
        if pk.get("track_v") == TRACK_V and (pk.get("track_none") or abs(pk.get("track_ar", 9 / 16) - ar_) < 1e-3) \
                and (not is_cut or pk.get("track_cut") == 2):
            continue                                   # cached and made for this layout
        tr = focus_track(Path(dest) / pk["seg"], float(pk["start"]) - 3, float(pk["end"]) + 3, cfg, m.get("facecam"), ar_)
        if tr:
            tracks[pk["id"] + "#ar"] = ar_
        if is_cut:
            tracks[pk["id"] + "#cut"] = 2
        tracks[pk["id"]] = tr or None
        if tr:
            print(f"track: {pk['seg']} {pk['start']}-{pk['end']} ({len(tr)} pts)", flush=True)
    if tracks:
        def put(ps):
            for p in ps:
                if p["id"] in tracks:
                    p["track_v"] = TRACK_V
                    if p["id"] + "#cut" in tracks:
                        p["track_cut"] = 2
                    if tracks[p["id"]]:
                        p["track"] = tracks[p["id"]]
                        p["track_ar"] = tracks.get(p["id"] + "#ar", 9 / 16)
                        p.pop("track_none", None)
                    else:
                        p.pop("track", None); p["track_none"] = True
        picks = update_picks(stem, put)
    return picks


def render_job(job_path, only=None):
    """Render picks from jobs/<stem>_final.json into the streamer's folder.
    only: list of pick ids (None = every pick that is not removed)."""
    cfg, job_path, stem, dest = job_paths(job_path)
    stem = stem.replace("_final", "")
    dest = dest.parent / stem
    st = streamer_for_stem(stem)
    meta = ensure_meta(dest, cfg)
    picks = ensure_tracks(stem, dest, cfg, meta)
    todo = [p for p in picks if not p.get("removed") and (only is None or p["id"] in only)]
    for pk in todo:
        seg = dest / pk["seg"]
        one = {k: v for k, v in pk.items() if k not in ("seg", "id", "removed", "rendered", "chat", "said", "reason")}
        if st and not one.get("streamer"):
            one["streamer"] = st["name"]
        m = meta.get(pk["seg"], {})
        one["facecam"] = m.get("facecam")
        one["focus"] = m.get("focus")
        if "layout" not in one:
            one["layout"] = cfg.get("cam_layout", "pipfocus") if one["facecam"] else cfg.get("nocam_layout", "fill")
        cj = work_dir(seg) / f"clip_{pk['id']}.json"
        cj.write_text(json.dumps([one], ensure_ascii=False), encoding="utf-8")
        out_dir = streamer_dir(st, cfg, dated=True)        # a render after midnight goes to the new day
        outs = render(str(seg), str(cj), out_dir=out_dir)
        if outs:
            def mark(ps, pid=pk["id"], f=outs[0]):
                for p in ps:
                    if p["id"] == pid:
                        p["rendered"] = f.name; p["rendered_dir"] = str(f.parent)
            update_picks(stem, mark)
    print(f"\nDone: {len(todo)} clips in {streamer_dir(st, cfg, dated=True)}")


def render_cover(job_path, pid, at=None):
    """re-make the reel cover of an already rendered pick; at = second in the segment (None = auto / last pick)"""
    cfg, job_path, stem, dest = job_paths(job_path)
    stem = stem.replace("_final", "")
    dest = dest.parent / stem
    st = streamer_for_stem(stem)
    meta = ensure_meta(dest, cfg)
    pk = next((p for p in read_picks(stem) if p["id"] == pid), None)
    if not pk or not pk.get("rendered"):
        raise SystemExit("clip is not rendered yet")
    if at not in (None, "", "auto"):
        pk["cover_at"] = float(at)
    elif at == "auto":
        pk.pop("cover_at", None)
    seg = dest / pk["seg"]
    one = {k: v for k, v in pk.items() if k not in ("seg", "id", "removed", "rendered", "chat", "said", "reason")}
    m = meta.get(pk["seg"], {})
    one["facecam"] = m.get("facecam"); one["focus"] = m.get("focus")
    if "layout" not in one:
        one["layout"] = cfg.get("cam_layout", "pipfocus") if one["facecam"] else cfg.get("nocam_layout", "fill")
    cj = work_dir(seg) / f"cover_{pid}.json"
    cj.write_text(json.dumps([one], ensure_ascii=False), encoding="utf-8")
    render(str(seg), str(cj), out_dir=pk.get("rendered_dir"), cover_only=True, cover_name=Path(pk["rendered"]).stem)

    def put(ps):
        for p in ps:
            if p["id"] == pid:
                if "cover_at" in pk:
                    p["cover_at"] = pk["cover_at"]
                else:
                    p.pop("cover_at", None)
    update_picks(stem, put)


def cut(job_path):
    prep(job_path)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "studio":
        studio(int(sys.argv[2]) if len(sys.argv) > 2 else 8765); sys.exit(0)
    if len(sys.argv) < 3:
        print(__doc__); sys.exit(1)
    cmd, video = sys.argv[1], sys.argv[2]
    if cmd in ("cut", "prep"):
        prep(video); sys.exit(0)
    if cmd == "final":
        render_job(video, sys.argv[3].split(",") if len(sys.argv) > 3 and sys.argv[3] else None); sys.exit(0)
    if cmd == "cover":                   # cover JOB PICK_ID [SECONDS|auto]  — re-make a reel cover
        render_cover(video, sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None); sys.exit(0)
    if cmd == "vod":                     # vod STEM  — find moments in a past stream (started by Studio)
        import er_live
        er_live.vod_main(video); sys.exit(0)
    if cmd == "live":                    # live CHANNEL STEM  (started by Studio)
        import er_live
        er_live.main(video, sys.argv[3] if len(sys.argv) > 3 else None); sys.exit(0)
    if cmd == "go":                      # go URL [HH:MM:SS-HH:MM:SS]
        v = fetch(video, sys.argv[3] if len(sys.argv) > 3 else None)
        print("video:", v)
        analyze(str(v))
    elif cmd == "analyze":
        analyze(video)
    elif cmd == "render":
        render(video, sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None)
    elif cmd == "layout":
        layout_frame(video, float(sys.argv[3]) if len(sys.argv) > 3 else 60)
    else:
        print(__doc__)
