"""Edited / produced YouTube videos (no live chat).

A finished YouTube video has no chat and its loudness is already flattened by the editor, so the
chat+voice detector finds nothing. Here the moments come from what the video and its viewers tell us:
  * the "Most replayed" heatmap YouTube shows over the timeline
  * timestamps people write in the comments ("4:32 i'm dead")
  * the transcript, rated by the local model (punchline, reveal, fail, reaction)
  * a little loudness, as a tie-breaker only
Clip edges then snap to the editor's own cuts, so a clip never starts or ends mid-shot.
"""
import json, math, re, subprocess, time, urllib.request
from pathlib import Path

import numpy as np

TS = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?![\d:])")


# ------------------------------------------------------------------ yt-dlp with a readable error
def run_cap(cmd, tries=3, timeout=None, label="yt-dlp"):
    """Run a command, retry a couple of times, and on failure raise with the tool's own ERROR line."""
    last = ""
    for k in range(tries):
        try:
            p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            last = f"timeout after {timeout}s"
            print(f"{label}: {last} (try {k + 1}/{tries})", flush=True)
            continue
        if p.returncode == 0:
            return p.stdout
        lines = [l for l in (p.stderr or p.stdout or "").strip().splitlines() if l.strip()]
        last = next((l for l in reversed(lines) if "ERROR" in l), lines[-1] if lines else f"exit {p.returncode}")
        print(f"{label} failed (try {k + 1}/{tries}): {last}", flush=True)
        if k < tries - 1:
            time.sleep(4 * (k + 1))
    raise RuntimeError(f"{label}: {last.strip()[-300:]}")


def fetch_info(base_cmd, url, out_json, max_comments=600):
    """Video metadata incl. heatmap, chapters and top comments (cached in the stream folder)."""
    out_json = Path(out_json)
    if out_json.exists():
        try:
            return json.loads(out_json.read_text())
        except Exception:
            pass
    info = None
    try:
        raw = run_cap(base_cmd + ["-J", "--skip-download", "--write-comments", "--extractor-args",
                                  f"youtube:max_comments={max_comments},all,0,0;comment_sort=top", url],
                      tries=2, timeout=420, label="yt-dlp info+comments")
        info = json.loads(raw)
    except Exception as e:
        print("comments skipped:", e, flush=True)
    if info is None:
        info = json.loads(run_cap(base_cmd + ["-J", "--skip-download", url], tries=2, timeout=180, label="yt-dlp info"))
    keep = {k: info.get(k) for k in ("id", "title", "duration", "heatmap", "chapters", "description",
                                     "channel", "view_count", "like_count")}
    keep["comments"] = [{"text": c.get("text", ""), "likes": c.get("like_count") or 0}
                        for c in (info.get("comments") or []) if c.get("text")]
    out_json.write_text(json.dumps(keep, ensure_ascii=False))
    return keep


# ------------------------------------------------------------------ signals, one value per second
def _norm(x):
    x = np.asarray(x, dtype=float)
    if not len(x) or x.max() <= 0:
        return np.zeros_like(x)
    base = float(np.median(x))
    return np.clip((x - base) / (x.max() - base + 1e-9), 0, 1)


def _bumps(n, points, sigma):
    """Sum of gaussian bumps [(t, weight)] on a 1 s grid."""
    y = np.zeros(n)
    if not points:
        return y
    r = int(3 * sigma)
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    for t, w in points:
        c = int(round(t))
        a, b = max(0, c - r), min(n, c + r + 1)
        if a < b:
            y[a:b] += w * k[a - (c - r):b - (c - r)]
    return y


def heat_curve(info, n, skip_intro=20):
    """YouTube 'Most replayed' -> 0..1 per second (the first seconds are always replayed, so damp them)."""
    H = np.zeros(n)
    for h in info.get("heatmap") or []:
        a, b = int(h.get("start_time", 0)), int(math.ceil(h.get("end_time", 0)))
        a, b = max(0, a), min(n, max(b, a + 1))
        H[a:b] = np.maximum(H[a:b], float(h.get("value", 0)))
    H[:skip_intro] *= np.linspace(0.2, 1, min(skip_intro, n))
    return _norm(H)


def comment_hits(info, n):
    """[(sec, weight, text)] from timestamps in comments. A comment listing many timestamps is a chapter
    list, not a reaction, so its weight is shared out."""
    hits = []
    for c in info.get("comments") or []:
        text = c.get("text", "")
        ts = []
        for m in TS.finditer(text):
            h, mm, ss = m.group(1), int(m.group(2)), int(m.group(3))
            if ss >= 60:
                continue
            sec = (int(h) * 3600 if h else 0) + mm * 60 + ss
            if 0 < sec < n:
                ts.append(sec)
        if not ts:
            continue
        w = (1.0 + math.log1p(c.get("likes") or 0) / 2) / len(ts)
        snippet = TS.sub("", text).strip()[:80]
        hits += [(s, w, snippet) for s in ts]
    return hits


def comment_curve(hits, n):
    return _norm(_bumps(n, [(s, w) for s, w, _ in hits], sigma=4))


def chapter_starts(info):
    return [(float(c.get("start_time", 0)), c.get("title", "")) for c in info.get("chapters") or []]


def loud_curve(D):
    """Loudness above the local level; only a tie-breaker for edited videos."""
    D = np.nan_to_num(np.asarray(D, dtype=float), nan=-60.0)
    n = len(D)
    if n < 10:
        return np.zeros(n)
    w = 61
    pad = np.pad(D, w // 2, mode="edge")
    med = np.array([np.median(pad[i:i + w]) for i in range(n)])
    return np.clip((D - med) / 10.0, 0, 1)


# ------------------------------------------------------------------ transcript rated by the local model
def _ollama(prompt, model, timeout=120):
    req = urllib.request.Request("http://127.0.0.1:11434/api/generate", data=json.dumps(
        {"model": model, "prompt": prompt, "stream": False, "format": "json",
         "options": {"temperature": 0.2, "num_ctx": 8192}}).encode(), headers={"Content-Type": "application/json"})
    return json.loads(json.load(urllib.request.urlopen(req, timeout=timeout))["response"])


def llm_hits(segments, n, model, title="", chunk=300, per_chunk=3, status=None):
    """Ask the local model for the clip-worthy beats in each ~5 min of transcript: [(sec, score 0..1, why)]."""
    hits = []
    for k, a in enumerate(range(0, n, chunk)):
        b = min(n, a + chunk)
        lines = [f"[{int(s['start'])}] {s['text'].strip()}" for s in segments
                 if a <= s["start"] < b and s.get("text", "").strip()]
        if len(lines) < 3:
            continue
        if status:
            status(f"читаю расшифровку… {k + 1}/{math.ceil(n / chunk)}")
        prompt = (
            "You pick moments for YouTube Shorts from a finished, edited YouTube video"
            + (f" called \"{title}\"" if title else "") + ".\n"
            "Transcript lines, each starts with [second]:\n" + "\n".join(lines)[:6000] + "\n\n"
            f"Pick up to {per_chunk} moments that work alone as a 20-35 s Short: a punchline, a fail, a shocking "
            "reveal, a big reaction, a twist, a challenge result. Skip intros, sponsor reads, outros and plain "
            "explanations. For each give the second where the payoff lands, a score 1-10 and a 3-6 word reason.\n"
            "Answer JSON only: {\"moments\": [{\"t\": 123, \"score\": 8, \"why\": \"...\"}]}"
        )
        try:
            r = _ollama(prompt, model)
            for m in (r.get("moments") or [])[:per_chunk]:
                t, sc = float(m.get("t", -1)), float(m.get("score", 0))
                if a <= t < b and sc >= 5:
                    hits.append((t, min(1.0, sc / 10), str(m.get("why", ""))[:60]))
        except Exception as e:
            print("llm chunk skipped:", e, flush=True)
    return hits


def _windows(segments, n, win=45):
    """Transcript cut into ~win-second windows that start and end on phrase borders."""
    out, cur, a = [], [], None
    for sg in segments:
        tx = sg.get("text", "").strip()
        if not tx:
            continue
        if a is None:
            a = sg["start"]
        cur.append(f"[{int(sg['start'])}] {tx}")
        if sg["end"] - a >= win:
            out.append({"id": len(out), "a": a, "b": sg["end"], "text": " ".join(cur)})
            cur, a = [], None
    if cur:
        if out and len(cur) < 3:                       # a short tail joins the last window
            out[-1]["text"] += " " + " ".join(cur); out[-1]["b"] = n
        else:
            out.append({"id": len(out), "a": a, "b": n, "text": " ".join(cur)})
    return out


def _batches(items, size):
    """Near-equal batches: a tail batch of one window would be judged against nothing."""
    if not items:
        return []
    k = math.ceil(len(items) / size)
    step = len(items) / k
    return [items[round(i * step):round((i + 1) * step)] for i in range(k)]


def llm_hits_2stage(segments, n, model, title="", status=None, max_n=15, batch=8):
    """Two passes, like OpenShorts clip_selection.py:
    1) every ~45 s window of the transcript gets a score 0-10 (nothing is "picked" per batch, so a part
       of the video full of great moments is not capped and a dull part does not fill its quota);
    2) the global top windows get a detail pass each: where exactly the payoff lands.
    Short, one-question prompts are also what a 7B local model answers most reliably.
    Returns [(sec, score 0..1, why)] like llm_hits."""
    wins = _windows(segments, n)
    if len(wins) < 2:
        return llm_hits(segments, n, model, title, status=status)
    scores = {}
    bs = _batches(wins, batch)
    for k, b in enumerate(bs, 1):
        if status:
            status(f"оцениваю куски расшифровки… {k}/{len(bs)}")
        listing = "\n\n".join(f"WINDOW {i + 1}: {w['text'][:900]}" for i, w in enumerate(b))
        prompt = (
            "You rate parts of a finished, edited YouTube video" + (f" called \"{title}\"" if title else "") +
            " for YouTube Shorts.\n" + listing + "\n\n"
            "Rate EVERY window 0-10: how well a 20-35 s Short cut from it would hold a viewer on its own. "
            "10 = a punchline, fail, shocking reveal, huge reaction or twist that lands without context; "
            "5 = mildly interesting; 0-2 = intro, sponsor read, outro, plain explanation, filler. "
            "Use the whole scale. Answer JSON only: "
            "{\"scores\": [{\"window\": 1, \"score\": 7, \"why\": \"3-6 words\"}, ...]} with one entry per window."
        )
        try:
            r = _ollama(prompt, model)
            for m in r.get("scores") or []:
                i = int(m.get("window", 0)) - 1
                if 0 <= i < len(b):
                    scores[b[i]["id"]] = (float(m.get("score", 0)), str(m.get("why", ""))[:60])
        except Exception as e:
            print("llm score batch skipped:", e, flush=True)
    if not scores:
        return llm_hits(segments, n, model, title, status=status)
    target = max(4, min(max_n + 3, int(n // 90) + 3))
    ranked = sorted(scores.items(), key=lambda kv: -kv[1][0])
    short = [wins[i] for i, (sc, _) in ranked[:target] if sc >= 5]
    print(f"llm: {len(scores)}/{len(wins)} windows scored, shortlist {len(short)}", flush=True)
    hits = []
    for j, w in enumerate(short, 1):
        if status:
            status(f"уточняю лучшие моменты… {j}/{len(short)}")
        sc0, why0 = scores[w["id"]]
        lines = [f"[{int(sg['start'])}] {sg['text'].strip()}" for sg in segments
                 if w["a"] - 10 <= sg["start"] <= w["b"] + 10 and sg.get("text", "").strip()]
        prompt = (
            "Transcript of a part of a YouTube video, each line starts with [second]:\n" + "\n".join(lines)[:5000] +
            "\n\nThis part was picked for a YouTube Short (" + why0 + "). Give the second where the payoff lands "
            "(the punchline, the fail, the reveal — not the setup), a score 1-10 for the Short and a 3-6 word reason. "
            "Answer JSON only: {\"t\": 123, \"score\": 8, \"why\": \"...\"}"
        )
        t, sc, why = None, sc0, why0
        try:
            r = _ollama(prompt, model)
            tt = float(r.get("t", -1))
            if w["a"] - 10 <= tt <= w["b"] + 10:
                t = tt
            sc = (sc0 + float(r.get("score", sc0))) / 2
            why = str(r.get("why", "") or why0)[:60]
        except Exception as e:
            print("llm detail skipped:", e, flush=True)
        if t is None:
            t = (w["a"] + w["b"]) / 2
        if sc >= 5:
            hits.append((t, min(1.0, sc / 10), why))
    return hits


# ------------------------------------------------------------------ combine and pick
def pick_moments(n, H, T, L, A, w, gap, max_n, min_score, intro=30, outro=20):
    """Weighted sum of the curves, smoothed; best peaks first, at least `gap` s apart."""
    S = w["heat"] * H + w["comments"] * T + w["llm"] * L + w["loud"] * A
    S = np.convolve(S, np.ones(5) / 5, mode="same")
    S[:min(intro, n)] *= 0.3
    if outro:
        S[max(0, n - outro):] *= 0.3
    order = np.argsort(-S)
    picked = []
    for t in order:
        if S[t] < min_score or len(picked) >= max_n:
            break
        if all(abs(int(t) - p) >= gap for p in picked):
            picked.append(int(t))
    return [(t, float(S[t])) for t in picked]


def reasons_at(t, H, T, L, A, hits_c, hits_l, chapters):
    bits = []
    if H[t] >= 0.5:
        bits.append(f"пересматривали ×{1 + 2 * H[t]:.1f}")
    nc = sum(1 for s, _, _ in hits_c if abs(s - t) <= 8)
    if nc:
        bits.append(f"таймкоды в комментах: {nc}")
    why = next((y for s, _, y in sorted(hits_l, key=lambda h: abs(h[0] - t)) if abs(s - t) <= 10), "")
    if why:
        bits.append(f"модель: {why}")
    if A[t] >= 0.5 and not bits:
        bits.append("всплеск звука")
    ch = [c for s, c in chapters if s <= t]
    if ch and ch[-1]:
        bits.append(f"глава «{ch[-1][:30]}»")
    return ", ".join(bits) or "сигналы зрителей"


def comments_near(hits_c, t, k=6):
    near = sorted([(abs(s - t), w, x) for s, w, x in hits_c if abs(s - t) <= 10 and x], key=lambda z: (z[0], -z[1]))
    return [x for _, _, x in near[:k]]


# ------------------------------------------------------------------ editor's cuts
def scene_cuts(video, thr=0.32):
    """Times (s, from the start of this file) where the editor cut to another shot."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-v", "info", "-i", str(video), "-an",
                        "-vf", f"select='gt(scene,{thr})',showinfo", "-f", "null", "-"],
                       capture_output=True, text=True)
    return [float(m.group(1)) for m in re.finditer(r"pts_time:([0-9.]+)", p.stderr)]


def snap(t, cuts, max_shift=3.5):
    near = [c for c in cuts if abs(c - t) <= max_shift]
    return min(near, key=lambda c: abs(c - t)) if near else t


def clip_bounds(s, e, cuts, total, lo=15, hi=45):
    s2, e2 = snap(s, cuts), snap(e, cuts)
    if not (lo <= e2 - s2 <= hi):
        s2, e2 = s, e
    return max(0.0, s2), min(total, e2)
