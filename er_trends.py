"""GTA 6 trends for the Studio: what people search on YouTube right now, what the community talks about,
and which GTA 6 Shorts blew up this week. Free sources, no API keys. Cached in jobs/trends.json."""
import json, re, subprocess, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / "jobs" / "trends.json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
SEEDS = ["gta 6", "gta 6 how to", "gta 6 secret", "gta 6 funny", "gta 6 mission", "gta 6 easter egg",
         "gta 6 jason", "gta 6 lucia", "gta 6 car", "gta 6 cops", "gta 6 glitch", "gta 6 money",
         "gta 6 vs gta 5", "gta 6 streamer", "gta 6 reaction"] + [f"gta 6 {c}" for c in "abcdefghijklmnoprstuvwy"]
STOP = {"gta", "6", "vi", "gta6", "gtavi", "the", "a", "an", "in", "on", "of", "to", "and", "is", "it", "his", "he",
        "her", "she", "you", "your", "for", "with", "this", "that", "at", "bro", "my", "me", "i", "be", "was", "are",
        "game", "grand", "theft", "auto", "shorts", "video", "new", "so", "just", "what", "how", "why", "when"}


def _get(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _suggest(q):
    url = "https://suggestqueries.google.com/complete/search?client=firefox&ds=yt&hl=en&gl=us&q=" + urllib.parse.quote(q)
    try:
        return json.loads(_get(url))[1]
    except Exception:
        return []


def searches():
    """YouTube autocomplete around 'gta 6': the higher and the more often a phrase shows up, the hotter."""
    score, first = {}, {}
    with ThreadPoolExecutor(8) as ex:
        for seed, sugs in zip(SEEDS, ex.map(_suggest, SEEDS)):
            for i, s in enumerate(sugs[:10]):
                s = re.sub(r"\s+", " ", s.strip().lower())
                if s in ("gta 6", "gta vi", "gta6") or not re.search(r"gta ?(6|vi)", s):
                    continue
                score[s] = score.get(s, 0) + (10 - i) * (1.5 if seed == "gta 6" else 1)
                first.setdefault(s, seed)
    out = sorted(score, key=lambda k: -score[k])
    return [{"q": q, "score": round(score[q], 1)} for q in out[:60]]


def reddit():
    out = []
    for sub in ("GTA6", "GTA"):
        try:
            data = json.loads(_get(f"https://www.reddit.com/r/{sub}/hot.json?limit=40&raw_json=1"))
        except Exception:
            continue
        for ch in data.get("data", {}).get("children", []):
            d = ch.get("data", {})
            if d.get("stickied") or d.get("score", 0) < 50:
                continue
            if sub == "GTA" and not re.search(r"\b(gta ?6|vi|jason|lucia|leonida|vice city)\b", d.get("title", ""), re.I):
                continue
            out.append({"title": d.get("title", ""), "score": d.get("score", 0), "comments": d.get("num_comments", 0),
                        "url": "https://www.reddit.com" + d.get("permalink", ""), "sub": sub})
    out.sort(key=lambda x: -x["score"])
    return out[:25]


def hot_shorts(ytdlp="yt-dlp"):
    """GTA 6 videos under 4 min uploaded this week, sorted by views (YouTube search filter)."""
    url = "https://www.youtube.com/results?search_query=gta+6&sp=CAMSBAgDGAE%253D"
    try:
        cmd = (ytdlp if isinstance(ytdlp, list) else [ytdlp]) + ["--flat-playlist", "-J", "--playlist-end", "30", url]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        js = json.loads(r.stdout or "{}")
    except Exception:
        return []
    out = []
    for e in js.get("entries") or []:
        if not e.get("title"):
            continue
        out.append({"title": e["title"], "views": e.get("view_count") or 0, "channel": e.get("channel") or e.get("uploader") or "",
                    "url": e.get("url") or f"https://www.youtube.com/shorts/{e.get('id', '')}", "duration": e.get("duration")})
    out.sort(key=lambda x: -(x["views"] or 0))
    return out[:30]


def get(force=False, max_age_min=30, ytdlp="yt-dlp", quick=False):
    """Cached trends. quick=True never waits for the network if any cache exists (used while writing texts)."""
    try:
        cached = json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        cached = None
    fresh = cached and time.time() - cached.get("updated", 0) < max_age_min * 60
    if cached and (fresh or quick) and not force:
        return cached
    res = {"updated": time.time()}
    with ThreadPoolExecutor(3) as ex:
        fs, fr, fh = ex.submit(searches), ex.submit(reddit), ex.submit(hot_shorts, ytdlp)
        res["searches"], res["reddit"], res["shorts"] = fs.result(), fr.result(), fh.result()
    if not any(res[k] for k in ("searches", "reddit", "shorts")) and cached:
        cached["error"] = "нет сети — показаны прошлые тренды"
        return cached
    CACHE.parent.mkdir(exist_ok=True)
    CACHE.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    return res


def words(text):
    return {w for w in re.findall(r"[a-z0-9']+", (text or "").lower()) if w not in STOP and len(w) > 2}


def match(text, trends=None, n=8):
    """Search phrases that fit this clip (shared meaningful words), best first; plus the hottest generic ones."""
    trends = trends or get(quick=True)
    ws = words(text)
    scored = []
    for i, s in enumerate(trends.get("searches", [])):
        common = ws & words(s["q"])
        if common:
            scored.append((len(common) * 10 + s["score"] / 10, s["q"]))
    scored.sort(reverse=True)
    out = [q for _, q in scored[:n]]
    return out


def prompt_hint(text):
    """One line for the text writer: real search phrases that fit this clip."""
    try:
        t = get(quick=True)
        fit = match(text, t, 6)
        top = [s["q"] for s in t.get("searches", [])[:8] if s["q"] not in fit]
    except Exception:
        return ""
    if not fit and not top:
        return ""
    return ("What people search on YouTube about GTA 6 right now (real autocomplete). If one of these phrases truly "
            "matches what happens in THIS clip, work its exact words naturally into the TITLE so the Short ranks in search; "
            f"if none fits, ignore them. Fitting this clip: {'; '.join(fit) or '-'}. Hot overall: {'; '.join(top) or '-'}.\n")


if __name__ == "__main__":
    t = get(force=True)
    print(len(t["searches"]), "searches,", len(t["reddit"]), "reddit,", len(t["shorts"]), "shorts")
    for s in t["searches"][:15]:
        print(" ", s["q"], s["score"])
