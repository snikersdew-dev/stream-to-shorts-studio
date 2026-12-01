#!/usr/bin/env python3
"""Evidence Room — what the stream's own viewers clipped, as a hint for the moment finder.

Idea taken from OpenShorts (twitch_signals.py, MIT). A Twitch VOD comes with evidence no
transcript or loudness curve has: the clips viewers made. Each clip knows where in the VOD it
starts and how many views it got. A chase or a crash is often a scream and ten seconds of
nobody talking, which chat/loudness can miss — viewers still clip it.

No account and no keys: the same public GraphQL endpoint the twitch.tv site and yt-dlp use.
Anonymous access gives the top-100 clips of a channel per period (day/week/month/all time)
plus the first page of the VOD's own clips; together that covers the moments that matter.

Everything is best effort: any failure returns [] and the VOD search runs exactly as before.

  python er_twitch.py https://www.twitch.tv/videos/2932305259     # quick check from Terminal
"""
import json, math, re, sys, urllib.request
from urllib.parse import urlparse

GQL = "https://gql.twitch.tv/gql"
CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"   # twitch.tv web client (public, used by yt-dlp too)
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
PERIODS = ("LAST_DAY", "LAST_WEEK", "LAST_MONTH", "ALL_TIME")
_VOD_PATH = re.compile(r"^/(?:[^/]+/)?(?:videos?|v)/(\d+)/?$")
CLIP_FIELDS = "slug title viewCount durationSeconds videoOffsetSeconds video{id}"


def parse_vod_id(url):
    """'https://www.twitch.tv/videos/123' -> '123'; channels, clips, YouTube -> None."""
    try:
        p = urlparse(str(url or "").strip())
    except ValueError:
        return None
    if (p.hostname or "").lower() not in ("twitch.tv", "www.twitch.tv", "m.twitch.tv"):
        return None
    m = _VOD_PATH.match(p.path or "")
    return m.group(1) if m else None


def _gql(query, timeout=15):
    req = urllib.request.Request(GQL, data=json.dumps({"query": query}).encode(),
                                 headers={"Client-ID": CLIENT_ID, "User-Agent": UA,
                                          "Content-Type": "text/plain;charset=UTF-8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = json.loads(r.read().decode("utf-8", "replace"))
    return body.get("data") or {}


def fetch_viewer_clips(vod_id, timeout=15):
    """[{start, duration, views, title, slug}] in VOD seconds, most viewed first. [] on any failure."""
    if not vod_id:
        return []
    try:
        v = (_gql(f'query{{video(id:"{vod_id}"){{id lengthSeconds owner{{login}}}}}}', timeout).get("video")) or {}
        login = ((v.get("owner") or {}).get("login") or "").lower()
        if not login or not re.fullmatch(r"[a-z0-9_]{2,30}", login):
            return []
        seen = {}

        def take(edges):
            for e in edges or []:
                c = (e or {}).get("node") or {}
                if str(((c.get("video") or {}).get("id")) or "") != str(vod_id):
                    continue
                if c.get("videoOffsetSeconds") is None or not c.get("slug"):
                    continue          # the VOD was not available when it was cut
                seen[c["slug"]] = {"start": float(c["videoOffsetSeconds"]),
                                   "duration": float(c.get("durationSeconds") or 30),
                                   "views": int(c.get("viewCount") or 0),
                                   "title": (c.get("title") or "")[:80], "slug": c["slug"]}

        for period in PERIODS:
            try:
                d = _gql(f'query{{user(login:"{login}"){{clips(first:100, criteria:{{period:{period}, sort:VIEWS_DESC}})'
                         f'{{edges{{node{{{CLIP_FIELDS}}}}}}}}}}}', timeout)
                take((((d.get("user") or {}).get("clips")) or {}).get("edges"))
            except Exception as e:
                print(f"viewer clips ({period}): {e}", flush=True)
        try:
            d = _gql(f'query{{video(id:"{vod_id}"){{clips(first:100){{edges{{node{{{CLIP_FIELDS}}}}}}}}}}}', timeout)
            take((((d.get("video") or {}).get("clips")) or {}).get("edges"))
        except Exception as e:
            print(f"viewer clips (vod): {e}", flush=True)
    except Exception as e:
        print(f"viewer clips unavailable: {type(e).__name__}: {e}", flush=True)
        return []
    out = sorted(seen.values(), key=lambda c: -c["views"])
    return out


def weight(c):
    """One clip = 1, plus a log of its views: 30k views ~ 11, 100 views ~ 5.6."""
    return 1.0 + math.log1p(max(0, c.get("views", 0)))


def hot_spots(clips, n_sec, before=25, after=14, join=20):
    """Group clips whose endings are close (viewers clip the 30 s *before* they press the button,
    so the moment sits near the clip's end). Returns [{t, clips, views, heat}] hottest first,
    where t is the moment time in the same sense as find_moments (cut = t-before .. t+after)."""
    ends = sorted(((c["start"] + c["duration"], c) for c in clips
                   if 0 <= c["start"] < n_sec), key=lambda x: x[0])
    groups, cur = [], []
    for e, c in ends:
        if cur and e - cur[-1][0] > join:
            groups.append(cur); cur = []
        cur.append((e, c))
    if cur:
        groups.append(cur)
    spots = []
    for g in groups:
        heat = sum(weight(c) for _, c in g)
        # the most viewed clip of the group decides where the moment is
        e_best, c_best = max(g, key=lambda x: x[1]["views"])
        t = max(float(before), min(float(n_sec - after), e_best - 6.0))
        spots.append({"t": int(t), "clips": len(g), "views": sum(c["views"] for _, c in g),
                      "heat": round(heat, 2), "title": c_best.get("title", "")})
    spots.sort(key=lambda s: -s["heat"])
    return spots


def heat_near(spots, t, before=25, after=14, slack=15):
    """Viewer-clip spots whose moment falls inside this cut window (with a little slack:
    a clip's end is only a rough mark of the moment)."""
    return [s for s in spots if t - before - slack <= s["t"] <= t + after + slack]


def merge(moments, spots, gap, max_n, share=0.34, before=25, after=14):
    """moments: [(t, score, ratio, loud)] from chat+loudness, best first.
    Returns the new list (same tuples, best first) and {t: info} for the moments viewers clipped.
    - a moment that viewers also clipped gets a boost;
    - up to `share` of the list (at least 2 slots) is reserved for the hottest spots that
      chat/loudness missed, replacing the weakest moments nobody clipped."""
    info = {}
    if not spots:
        return list(moments), info
    scored = []
    for m in moments:
        near = heat_near(spots, m[0], before, after)
        if near:
            h = sum(s["heat"] for s in near)
            info[m[0]] = {"clips": sum(s["clips"] for s in near), "views": sum(s["views"] for s in near)}
            m = (m[0], m[1] + 0.5 * h, m[2], m[3])
        scored.append(m)
    scored.sort(key=lambda m: -m[1])
    reserve = max(2, int(round(max_n * share)))
    added = 0
    for s in spots:
        if added >= reserve:
            break
        if any(abs(s["t"] - m[0]) < gap for m in scored):
            continue                       # already covered by a chat/loudness moment
        cand = (s["t"], 0.5 * s["heat"], 0.0, 0.0)
        if len(scored) < max_n:
            scored.append(cand)
        else:
            weak = [i for i in range(len(scored) - 1, -1, -1) if scored[i][0] not in info]
            if not weak:
                break
            del scored[weak[0]]
            scored.append(cand)
        info[s["t"]] = {"clips": s["clips"], "views": s["views"], "only_viewers": True}
        added += 1
    scored.sort(key=lambda m: -m[1])
    return scored, info


def describe(i):
    v = i["views"]
    vs = f"{v / 1000:.0f}k" if v >= 10000 else (f"{v / 1000:.1f}k" if v >= 1000 else str(v))
    return f"клипы зрителей: {i['clips']} ({vs} просм.)"


if __name__ == "__main__":
    vid = parse_vod_id(sys.argv[1]) if len(sys.argv) > 1 else None
    if not vid:
        raise SystemExit("usage: python er_twitch.py https://www.twitch.tv/videos/<id>")
    cl = fetch_viewer_clips(vid)
    print(f"{len(cl)} viewer clips on VOD {vid}")
    for s in hot_spots(cl, 10 ** 7)[:15]:
        h, r = divmod(s["t"], 3600)
        print(f"  {h}:{r // 60:02d}:{r % 60:02d}  clips {s['clips']:>3}  views {s['views']:>7}  {s['title']}")
