#!/usr/bin/env python3
"""Evidence Room — live Twitch watcher (started from Studio).

  python er_clip.py live <twitch_channel> <stem>

Records the stream in 10-second pieces (streamlink -> ffmpeg), reads the chat anonymously,
measures loudness, and when chat + sound spike it cuts the moment into
streams/<stem>/segNN.mp4, transcribes it, finds the webcam, writes a hook/title in the
channel style and adds a ready pick to jobs/<stem>_final.json — Studio shows it at once.
"""
import json, os, re, socket, subprocess, sys, threading, time, random, collections
from pathlib import Path

import numpy as np
import er_clip as E
import er_edited as EE
import er_twitch as TW
import er_cache as C

LAUGH = {":FACE_WITH_TEARS_OF_JOY:", ":ROLLING_ON_THE_FLOOR_LAUGHING:", ":SKULL:", "LUL", "LULW", "OMEGALUL", "KEKW", "KEK", "KEKL", "LMAO", "LMFAO", "LOL", "XD", "ICANT", "PEPELAUGH",
         "HAHA", "HAHAHA", "HAHAHAHA", "DEAD", "CRYING", "💀", "😂", "🤣", "LMAOOO", "LOOL"}
HYPE = {"POG", "POGGERS", "POGCHAMP", "POGU", "W", "WW", "WWW", "SHEESH", "NOWAY", "AINTNOWAY", "OMG", "LETSGO",
        "GOAT", "INSANE", "CLIP", "CLIPIT", "🔥", "😱"}
SCARE = {"MONKAS", "MONKAW", "WTF", "D:", "NOPE", "BRO", "😳", "WHAT", "WHAT?"}
FAIL = {"L", "LL", "RIP", "F", "BRUH", "OOF", "SADGE", "KEKWAIT"}
ALL = LAUGH | HYPE | SCARE | FAIL | E.HYPE

HOOKS = {
    "laugh": ["CHAT COULDN'T BREATHE", "HE WAS NOT READY FOR THIS", "THIS BROKE THE CHAT", "I CAN'T STOP REPLAYING THIS"],
    "hype": ["NOBODY EXPECTED THIS", "GTA 6 DID WHAT?!", "THIS IS INSANE", "CHAT WENT CRAZY"],
    "scare": ["WAIT FOR IT...", "HE DID NOT SEE THIS COMING", "WHAT JUST HAPPENED?!", "THIS GOT SCARY FAST"],
    "fail": ["THIS WENT SO WRONG", "WORST DECISION EVER", "IT WAS ALL GOING SO WELL", "HE SHOULD HAVE STOPPED"],
    "": ["WAIT FOR IT...", "WATCH TILL THE END", "CHAT LOST IT", "NOBODY EXPECTED THIS"],
}


def ensure_pkg(mod, pip_name):
    """import a module, installing it into this Python once if missing"""
    import importlib
    try:
        importlib.import_module(mod); return True
    except ImportError:
        print(f"installing {pip_name}…", flush=True)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", pip_name])
        try:
            importlib.invalidate_caches(); importlib.import_module(mod); return True
        except ImportError:
            return False


def yt_live_url(ch):
    ch = ch.strip()
    if ch.startswith("http"):
        return ch
    if re.fullmatch(r"UC[\w-]{22}", ch):
        return f"https://www.youtube.com/channel/{ch}/live"
    return f"https://www.youtube.com/@{ch.lstrip('@')}/live"


def yt_chat(url, on_msg, stop=lambda: False):
    """YouTube (live or replay) chat via chat-downloader; on_msg(seconds_or_None, user, text)."""
    if not ensure_pkg("chat_downloader", "chat-downloader"):
        print("chat-downloader not available — no chat", flush=True)
        return
    from chat_downloader import ChatDownloader
    chat = ChatDownloader().get_chat(url, message_groups=["messages"])
    for m in chat:
        if stop():
            break
        txt = m.get("message") or ""
        if txt:
            on_msg(m.get("time_in_seconds"), (m.get("author") or {}).get("name", "?"), txt)


def parse_ytchat_line(line):
    """one line of yt-dlp's live_chat.json -> [(video_offset_sec|None, wall|None, author, text)]"""
    try:
        obj = json.loads(line)
    except Exception:
        return []
    off = (obj.get("replayChatItemAction") or {}).get("videoOffsetTimeMsec")
    off = int(off) / 1000 if off not in (None, "") else None
    out = []

    def walk(o):
        if isinstance(o, dict):
            for key in ("liveChatTextMessageRenderer", "liveChatPaidMessageRenderer"):
                r = o.get(key)
                if isinstance(r, dict):
                    parts = []
                    for run in (r.get("message") or {}).get("runs", []):
                        if "text" in run:
                            parts.append(run["text"])
                        elif "emoji" in run:
                            e = run["emoji"]; eid = e.get("emojiId", "")
                            parts.append(eid if len(eid) <= 4 else ((e.get("shortcuts") or [""])[0]))
                    text = "".join(parts).strip()
                    if text:
                        ts = r.get("timestampUsec")
                        out.append((off, int(ts) / 1e6 if ts else None,
                                    (r.get("authorName") or {}).get("simpleText", "?"), text))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return out


def ytdlp_chat(url, workdir, on_msg, stop=lambda: False, cfg=None):
    """YouTube chat (live: in real time, past stream: the whole replay) through yt-dlp, which keeps
    up with YouTube changes. on_msg(video_offset_sec|None, wall|None, user, text)."""
    workdir = Path(workdir)
    final = workdir / "ytchat.live_chat.json"
    part = workdir / "ytchat.live_chat.json.part"
    for f in (final, part):
        if f.exists():
            f.unlink()
    cmd = E.ytdlp_cmd() + ["--no-warnings", "--skip-download", "--write-subs", "--sub-langs", "live_chat",
                           "-o", str(workdir / "ytchat.%(ext)s"), url]
    if cfg and cfg.get("cookies_browser"):
        cmd += ["--cookies-from-browser", cfg["cookies_browser"]]
    log = open(workdir / "ytchat.log", "w")
    p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    pos, rest, got = 0, "", 0
    try:
        while True:
            f = part if part.exists() else final
            new = ""
            if f.exists():
                with open(f, encoding="utf-8", errors="replace") as fh:
                    fh.seek(pos); new = fh.read(); pos = fh.tell()
            if new:
                rest += new
                *lines, rest = rest.split("\n")
                for ln in lines:
                    for m in parse_ytchat_line(ln):
                        on_msg(*m); got += 1
            if stop():
                break
            if p.poll() is not None and not new:
                for m in parse_ytchat_line(rest):
                    on_msg(*m); got += 1
                break
            time.sleep(1)
    finally:
        if p.poll() is None:
            p.terminate()
        log.close()
    if not got:
        tail = (workdir / "ytchat.log").read_text(errors="replace")[-300:]
        print("youtube chat via yt-dlp: no messages.", tail.strip().replace("\n", " | "), flush=True)
        ytdlp_chat.last_error = tail.strip().splitlines()[-1][:200] if tail.strip() else "yt-dlp ничего не вернул"
    return got


def is_youtube(url):
    return "youtube.com" in url or "youtu.be" in url


def clear_raw(rec):
    """delete the raw 10-second pieces of a recording; returns bytes freed"""
    freed = 0
    for f in Path(rec).glob("*"):
        if f.is_file() and (f.suffix in (".ts", ".csv") or f.name == "source.log"):
            try:
                freed += f.stat().st_size; f.unlink()
            except Exception:
                pass
    return freed


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()


def used_texts():
    """hooks and titles already used in any clip (normalised)"""
    hs, ts = set(), set()
    for f in E.JOBS.glob("*_final.json"):
        try:
            for p in json.loads(f.read_text(encoding="utf-8")):
                if not p.get("removed"):
                    hs.add(norm(p.get("hook", ""))); ts.add(norm(p.get("title", "")))
                for h in p.get("hooks_tried", []):          # variants already shown for this clip
                    hs.add(norm(h))
        except Exception:
            pass
    return hs, ts


BAD = re.compile(r"\b(fuck\w*|shit\w*|bitch\w*|nigg\w*|dick\w*|ass|asses|pussy|cunt|gay|retard\w*)\b", re.I)
FILLER = {"oh", "my", "god", "gosh", "goodness", "no", "yes", "yeah", "okay", "ok", "bro", "wait", "what", "go",
          "come", "on", "hold", "now", "alright", "all", "right", "let", "let's", "lets", "huh", "yo", "man", "dude",
          "so", "uh", "um", "like", "the", "a", "an", "and", "is", "it", "i", "you", "we", "me", "this", "that",
          "just", "get", "got", "here", "there", "chat", "guys", "real", "quick", "please", "thank", "thanks",
          "hey", "nah", "lol", "boy", "sir", "yo", "i'm", "it's", "that's", "y'all", "gonna", "to", "of", "in"}
PUNCHY = {"why", "how", "who", "never", "died", "dead", "slow", "fast", "crazy", "insane", "random", "worst",
          "best", "first", "last", "stuck", "lost", "broke", "stole", "steal", "shot", "kill", "run", "cop", "cops",
          "police", "car", "bike", "boat", "shark", "fish", "money", "gun", "house", "shower", "sleep"}


def dedupe_repeats(text):
    """'I'm being seen, I'm being seen, I'm being seen' -> 'I'm being seen, I'm being seen'"""
    parts = [p.strip() for p in re.split(r"(?<=[,.!?])\s+", text) if p.strip()]
    out = []
    for p in parts:
        if len(out) >= 2 and norm(p) == norm(out[-1]) == norm(out[-2]):
            continue
        out.append(p)
    return " ".join(out)


def _pieces(text):
    """sentences; long ones are cut at commas; a phrase repeated in a row becomes 'X, X'"""
    text = re.sub(r"\b((?:\w+'?\w*\s+){1,4}\w+'?\w*)(?:[,\s]+\1\b)+", r"\1, \1", text, flags=re.I)
    for sent in re.split(r"(?<=[.!?])\s+", text):
        if len(sent.split()) <= 9:
            yield sent
            continue
        for part in re.split(r"(?<=,)\s+", sent):
            part = part.rstrip(",")
            w = part.split()
            if len(w) <= 9:
                yield part
            else:                                       # unpunctuated speech: short windows of it
                for n_ in (5, 6):
                    for i in range(0, len(w) - n_ + 1):
                        yield " ".join(w[i:i + n_])


def quote_hooks(phrases, t_moment=None):
    """Real lines of the streamer, best first: concrete, short, emotional, near the moment, clean."""
    cands = []
    for st, text in phrases:
        for sent in _pieces(dedupe_repeats(text)):
            sent = sent.strip(" -\"'")
            w = sent.split()
            if not (2 <= len(w) <= 9) or BAD.search(sent) or sent.endswith("-"):
                continue
            nw = norm(sent).split()
            content = [x for x in nw if x not in FILLER and len(x) > 2]
            if not content:
                continue                                   # "oh my god!", "no no no" say nothing about the clip
            sc = 1.2 * len(content) + 1.5 * sum(1 for x in nw if x in PUNCHY)
            sc += 2.5 if sent.endswith(("!", "?")) else 0
            sc += 1.5 if 3 <= len(w) <= 7 else 0
            if t_moment is not None:
                sc -= min(3.0, abs(st - t_moment) / 8)
            cands.append((sc, sent))
    out, seen = [], set()
    for sc, sent in sorted(cands, key=lambda c: -c[0]):
        h = sent.upper().rstrip(".,")
        if norm(h) not in seen and len(h) <= 48:
            seen.add(norm(h)); out.append(h)
    return out[:6]


def chat_hooks(chat_all, name):
    """When the streamer says nothing usable: what chat actually did."""
    if not chat_all:
        return []
    out = []
    cnt = collections.Counter()
    for t in chat_all:
        for w in set(words_of(t)) | {ch for ch in t if ch in "💀😂🤣😭"}:
            if w in ALL or w in "💀😂🤣😭":
                cnt[w] += 1
    for w, c in cnt.most_common(3):
        if c >= 5:
            word = {"💀": "💀", "😂": "😂", "🤣": "🤣", "😭": "😭"}.get(w, w)
            out.append(f"{c} PEOPLE TYPED {word} AT ONCE")
    loud = [t for t in chat_all if 3 <= len(t) <= 30 and not BAD.search(t) and not t.startswith("@")]
    for t in sorted(dict.fromkeys(x.upper() for x in loud), key=lambda m: -msg_weight(m))[:3]:
        if len(set(norm(t).split()) - FILLER) >= 1 and len(t.split()) >= 2:
            out.append(f'CHAT: "{t}"')
    return out


def make_title(name, hook):
    """title from a hook, never with the streamer's name"""
    h = hook.strip().rstrip("!?.")
    q = h[:1] + h[1:].lower() if h.isupper() else h
    q = re.sub(r"\bi\b", "I", q)
    q = re.sub(r"\bi'(m|ll|d|ve)\b", lambda m: "I'" + m.group(1), q)
    q = re.sub(r"\bgta\b", "GTA", q)
    if "PEOPLE TYPED" in hook:
        return f"Chat broke in GTA 6: {q.lower()}"[:90]
    if hook.startswith("CHAT:"):
        return f"Chat had one thing to say in GTA 6: {q[5:].strip()}"[:90]
    end = hook.strip()[-1] if hook.strip()[-1:] in "!?" else ""
    return f'"{q}{end}" in GTA 6'[:90]


def strip_name(text, name):
    """remove the streamer's name / nickname from a model answer"""
    if not name:
        return text
    parts = [re.escape(name)] + [re.escape(w) for w in name.split() if len(w) > 3]
    t = re.sub(r"\b(" + "|".join(parts) + r")'s\b", "His", text, flags=re.I)
    t = re.sub(r"\b(" + "|".join(parts) + r")\b\s*(in GTA 6\s*[:\-|]\s*)?", "", t, flags=re.I)
    t = re.sub(r"\s{2,}", " ", t).strip(" :-|")
    return t[:1].upper() + t[1:] if t else text


def short_context(said):
    s = dedupe_repeats(BAD.sub("", said or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return (s[:120].rsplit(" ", 1)[0] + "…") if len(s) > 120 else s


_OLLAMA_TRIED = {"t": 0}


def start_ollama():
    """If Ollama is installed but not running, start it once (free local model for hooks)."""
    import urllib.request, shutil
    try:
        urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2); return True
    except Exception:
        pass
    if time.time() - _OLLAMA_TRIED["t"] < 1800:
        return False
    _OLLAMA_TRIED["t"] = time.time()
    exe = shutil.which("ollama") or next((p for p in ("/opt/homebrew/bin/ollama", "/usr/local/bin/ollama",
                                                    "/Applications/Ollama.app/Contents/Resources/ollama")
                                          if os.path.exists(p)), None)
    if not exe:
        return False
    print("starting ollama…", flush=True)
    subprocess.Popen([exe, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    time.sleep(4)
    return True


_VISION = {"warned": False}


def screen_desc(video, t0, t1, t_m, cfg):
    """What the viewer SEES in the clip, from 3 frames, via a local Ollama vision model (free).
    Idea from OpenShorts hook_grounding.py: the hook used to be written from the transcript only,
    so silent action (a chase, a crash) got generic hooks. Returns "" when anything is missing."""
    if not cfg.get("hook_vision", True):
        return ""
    import urllib.request, base64, tempfile
    model = cfg.get("vision_model", "qwen2.5vl:7b")
    try:
        start_ollama()
        tags = json.load(urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3))
        names = {m["name"] for m in tags.get("models", [])}
        if model not in names and model + ":latest" not in names:
            if not _VISION["warned"]:
                print(f"vision model {model} not installed — hooks from speech/chat only. "
                      f"Install once: ollama pull {model}", flush=True)
                _VISION["warned"] = True
            return ""
        t_m = min(max(t_m, t0), t1)
        times = sorted({round(min(max(t, t0 + 0.3), t1 - 0.3), 2) for t in (t_m - 3, t_m + 1, t_m + 5)})
        imgs = []
        with tempfile.TemporaryDirectory() as td:
            for i, t in enumerate(times):
                fp = Path(td) / f"f{i}.jpg"
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
                                "-vf", "scale=896:-2", "-q:v", "4", str(fp)], check=True)
                imgs.append(base64.b64encode(fp.read_bytes()).decode())
        prompt = ("These are frames from a GTA 6 gameplay stream, in time order, a few seconds apart. "
                  "In 1-2 short sentences say what concretely happens IN THE GAME: vehicles, people, police, "
                  "weapons, animals, the place, what goes wrong. Be specific and literal. Ignore the streamer's "
                  "webcam, the chat, the minimap and other UI. Do not guess anyone's name. English.")
        req = urllib.request.Request("http://127.0.0.1:11434/api/generate", data=json.dumps(
            {"model": model, "prompt": prompt, "images": imgs, "stream": False, "keep_alive": "2m",
             "options": {"temperature": 0.2}}).encode(), headers={"Content-Type": "application/json"})
        t_start = time.time()
        txt = str(json.load(urllib.request.urlopen(req, timeout=cfg.get("vision_timeout", 180))).get("response", ""))
        txt = " ".join(txt.split())[:400]
        print(f"on screen ({time.time() - t_start:.0f}s): {txt}", flush=True)
        return txt
    except Exception as e:
        print("vision off:", e, flush=True)
        return ""


def words_of(text):
    return [w.strip("!?.,:;\"'()").upper() for w in text.replace("!", " ! ").split()]


def msg_weight(text):
    ws = words_of(text)
    hype = any(w in ALL for w in ws) or (text.isupper() and len(text) > 3) or "!!" in text \
        or any(ch in text for ch in "💀😂🤣😱🔥")
    return 1.7 if hype else 1.0


def emotion(texts):
    score = collections.Counter()
    for t in texts:
        ws = set(words_of(t)) | {ch for ch in t if ch in "💀😂🤣😱🔥😳"}
        if ws & LAUGH: score["laugh"] += 1
        if ws & HYPE: score["hype"] += 1
        if ws & SCARE: score["scare"] += 1
        if ws & FAIL: score["fail"] += 1
    return score.most_common(1)[0][0] if score else ""


def trends_hint(said, hook=None):
    try:
        import er_trends
        return er_trends.prompt_hint(f"{hook or ''} {said or ''}")
    except Exception:
        return ""


class Engine:
    """Shared by live recording and past-stream search: turn a cut piece into a ready pick."""

    def finish_segment(self, name, out, start, end, off, chat_texts, job):
        cfg = self.cfg
        wd = E.work_dir(out)
        wav = wd / "audio.wav"
        E.extract_audio(out, wav)
        data = E.transcribe(wav, wd / "transcript.json", cfg)
        fc = E.detect_facecam(out, cfg)
        fo = E.detect_focus(out, cfg, fc)
        entry = {"facecam": fc, "focus": fo, "offset": off, "cam_v": E.CAM_V}
        try:                                            # same webcam all stream: reuse an exact window edge
            mp = self.dir / "meta.json"
            old = json.loads(mp.read_text()) if mp.exists() else {}
            old[name] = entry
            E.borrow_rect(old)
            fixed = E.fix_stream_cam(old, self.dir.name)  # webcam missed here but found in the rest of the stream
            if name in fixed:
                old[name]["focus"] = E.detect_focus(out, cfg, old[name]["facecam"])
            entry = old[name]; fc = entry["facecam"]
            for k in fixed:
                if k != name and (self.dir / k).exists():
                    old[k]["focus"] = E.detect_focus(self.dir / k, cfg, old[k]["facecam"])
            others = {k: old[k] for k in fixed if k != name}
            if others:
                E.meta_update(self.dir, others)
        except Exception as e:
            print("cam fix failed:", e, flush=True)
        E.meta_update(self.dir, {name: entry})
        said = " ".join(s["text"] for s in E.segs_between(data, start, end)).strip()
        loud_msgs = list(dict.fromkeys(sorted(chat_texts, key=lambda m: -msg_weight(m))))[:6]
        emo = emotion(chat_texts)
        phrases = [(sg["start"], sg["text"]) for sg in E.segs_between(data, start, end)]
        self.screen = screen_desc(out, start, end, start + self.before, cfg)
        try:
            hook, title, desc = self.write_texts(said, loud_msgs, emo, phrases, chat_texts, start + self.before - 0.0)
        except ValueError:
            hook, title, desc = "", "GTA 6", "#gta6 #shorts"
        extra = dict(getattr(self, "extra", {}) or {}); self.extra = {}
        pick = {"id": f"c{int(time.time() * 1000)}", "seg": name, "start": round(start, 2), "end": round(end, 2),
                "hook": hook, "title": title, "description": desc, "streamer": self.name,
                "auto": job["kind"], "reason": job["reason"], "score": job["score"], "at": E.ts(job["t"]),
                "at_sec": round(job["t"], 1),
                "said": said[:400], "chat": [m[:60] for m in loud_msgs], "created": time.time(), **extra}
        if self.screen:
            pick["screen"] = self.screen
        layout = cfg.get("cam_layout", "pipfocus") if fc else cfg.get("nocam_layout", "fill")
        if layout in ("fill", "pipfocus", "bandfocus") and cfg.get("track", True):
            ar = E.track_ar(layout if fc and not fc.get("cutout") else "fill", cfg)
            tr = E.focus_track(out, start - 3, end + 3, cfg, fc, ar)
            pick["track_v"] = E.TRACK_V
            if fc and fc.get("cutout"):
                pick["track_cut"] = 2
            if tr:
                pick["track"] = tr; pick["track_ar"] = ar
            else:
                pick["track_none"] = True
        E.update_picks(self.stem, lambda ps: ps.append(pick))
        self.picks_n += 1
        print(f"READY {name} {start:.1f}-{end:.1f}: {hook}", flush=True)
        if cfg.get("live_autorender"):
            subprocess.run([sys.executable, "-u", str(E.HERE / "er_clip.py"), "final", f"jobs/{self.stem}.json", pick["id"]])
        return pick

    def write_texts(self, said, chat, emo, phrases=(), chat_all=(), t_moment=None):
        """Hook / title / description tied to what really happens in the clip, never repeating
        any hook or title already used on the channel."""
        tag = re.sub(r"[^a-z0-9]", "", self.name.lower()) or "gta6"
        used_h, used_t = used_texts()
        res = self.llm(said, chat, emo, tag, sorted(used_h)[-80:])
        if res and norm(res[0]) not in used_h and norm(res[1]) not in used_t:
            return res
        for hook in quote_hooks(phrases, t_moment) + chat_hooks(chat_all, self.name):
            if norm(hook) in used_h:
                continue
            title = make_title(self.name, hook)
            if norm(title) in used_t:
                continue
            desc = f"{short_context(said) or hook.capitalize()} #gta6 #{tag} #shorts"
            return hook, title, desc[:300]
        for temp in (1.0, 1.2):                           # quotes are used up: ask the model for a bolder take
            res = self.llm(said, chat, emo, tag, sorted(used_h)[-80:], temp=temp, force=True)
            if res and norm(res[0]) not in used_h and norm(res[1]) not in used_t:
                return res
        if getattr(self, "strict", False):
            raise ValueError("новых вариантов не осталось — впиши хук вручную")
        best = (quote_hooks(phrases, t_moment) + chat_hooks(chat_all, self.name))[:1]
        if best:                                          # a real line of the clip, even if seen before
            return best[0], make_title(self.name, best[0]), f"GTA 6. #gta6 #{tag} #shorts"
        raise ValueError("нечего взять для хука: нет речи и чата")

    def llm(self, said, chat, emo, tag, used=(), temp=0.8, force=False, fixed_hook=None):
        """Optional: hook/title from a local Ollama model (free). Started automatically if installed."""
        screen = getattr(self, "screen", "") or ""
        if self.cfg.get("hook_llm", "ollama") != "ollama" or not (said or screen) or (time.time() < self.llm_retry and not force):
            return None
        import urllib.request
        start_ollama()
        try:
            if not self.llm_model:
                self.llm_model = self.cfg.get("hook_model")
                if not self.llm_model:
                    tags = json.load(urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3))
                    names = [m["name"] for m in tags.get("models", []) if "embed" not in m["name"]]
                    if not names:
                        raise RuntimeError("no ollama models")
                    self.llm_model = names[0]
            prompt = (
                f"You write the text for '{self.cfg.get('channel_name', 'Evidence Room')}', a YouTube Shorts channel with the best GTA 6 moments of "
                f"streamers. Streamer: {self.name}.\n"
                f"What the streamer says in this clip (auto transcript, may be messy): \"{said[:700]}\"\n"
                f"Chat reaction: {' | '.join(chat) or '-'} (mood: {emo or 'unknown'})\n"
                + (f"What is ON SCREEN in the clip (from the video frames): \"{screen}\"\n"
                   "The hook must name what the viewer actually SEES happen; use the speech only if it fits the picture.\n"
                   if screen else "") + "\n"
                "HOOK: max 6 words, ALL CAPS, English, no emoji (it is drawn on the video). Built on ONE concrete detail of this clip: a real quote, "
                "an object, a person, what goes wrong. Make the viewer want to see what happens. "
                "Good hooks from this channel: \"JASON HAS NO LUNGS\", \"WHY WAS A COP RIGHT THERE?!\", \"HIS FIRST ARREST IN GTA 6\", "
                "\"I WILL SLAY THIS BEAST\", \"THE BRIDGE GOES UP AND DOWN?!\", \"22 MILLION FOLLOWERS MID-MISSION\", "
                "\"SLEEPING IN OUTSIDE CLOTHES?!\". Never generic: no 'wait for it', 'chat lost it', "
                "'you won't believe', 'insane moment'.\n"
                "TITLE: short and bold, max 50 chars, English, Gen Z / gaming slang tone, says what concretely "
                "happens, one emoji at the end is ok (💀😭🔥🔫), e.g. \"GTA 6 stealth lasted 3 seconds 💀\", "
                "\"aimed at the shark, hit a random fish 😭\", \"bro went to bed fully dressed in GTA 6\".\n"
                "NEVER put the streamer's name or nickname in the hook, the title or the description text "
                "(use he / bro / no subject at all). No slurs, no swearing.\n"
                "DESCRIPTION: one short punchy line, lowercase, cheeky, a fresh detail that is not in the title, "
                f"then #gta6 #{tag} #shorts. Never use the words hilarious, epic, insane, crazy, funny, moment.\n"
                + trends_hint(said, fixed_hook) +
                f"Already used on the channel, do NOT repeat or paraphrase: {'; '.join(list(used)[-40:]) or '-'}\n"
                + (f"The HOOK is already chosen, keep it exactly: \"{fixed_hook}\". Write the other texts for it.\n" if fixed_hook else "")
                + "Also write: title_ru and description_ru (natural Russian translations in the same bold youth style, "
                "Russian gamer slang ok, hashtags #gta6 #shorts only), ig_caption (Instagram Reels caption in English: "
                "one short cheeky line + emoji, empty line, then 5 hashtags: #gta6 #gta6clips #gamingreels #gta and one "
                "more fitting tag) and ig_caption_ru (the same caption in Russian, hashtags unchanged).\n"
                "Answer with JSON only: {\"hook\": ..., \"title\": ..., \"description\": ..., \"title_ru\": ..., "
                "\"description_ru\": ..., \"ig_caption\": ..., \"ig_caption_ru\": ...}"
            )
            req = urllib.request.Request("http://127.0.0.1:11434/api/generate", data=json.dumps(
                {"model": self.llm_model, "prompt": prompt, "stream": False, "format": "json",
                 "options": {"temperature": temp}}).encode(), headers={"Content-Type": "application/json"})
            r = json.loads(json.load(urllib.request.urlopen(req, timeout=90))["response"])
            hook = fixed_hook or E.strip_emoji(strip_name(str(r.get("hook", "")).strip(), self.name)).upper()[:60]
            if not hook:
                return None
            self.extra = {}
            for k in ("title_ru", "description_ru", "ig_caption", "ig_caption_ru"):
                v = str(r.get(k, "") or "").strip()
                if v:
                    if k.startswith("ig_") or k.startswith("description"):
                        body, sep, tags = v.partition("#")
                        v = strip_name(body, self.name).rstrip() + (("\n\n" if k.startswith("ig_") else " ") + "#" + tags if sep else "")
                    else:
                        v = strip_name(v, self.name)
                    self.extra[k] = v[:400]
            title = strip_name(str(r.get("title", "")), self.name)[:100]
            desc = str(r.get("description", ""))
            body, sep, tags = desc.partition("#")
            return hook, title, (strip_name(body, self.name) + (" #" + tags if sep else ""))[:300]
        except Exception as e:
            print("hook llm off:", e, flush=True)
            self.llm_model = None
            self.llm_retry = time.time() + 600
            return None


class Live(Engine):
    def __init__(self, channel, stem):
        self.cfg = E.load_cfg()
        c = self.cfg
        st0 = E.streamer_for_stem(stem) if stem else None
        self.platform = (st0 or {}).get("platform", "twitch")
        self.channel = channel.lstrip("#@").strip()
        if self.platform == "twitch":
            self.channel = self.channel.lower()
        self.yt_id = None
        self.chat_note = ""
        self.ytdlp_updated = False
        self.code = E.code_version()
        self.stem = stem or f"live_{self.channel}_{time.strftime('%m%d_%H%M%S')}"
        self.dir = E.streams_dir(c) / self.stem
        self.rec = self.dir / "rec"
        self.rec.mkdir(parents=True, exist_ok=True)
        st = E.streamer_for_stem(self.stem)
        self.name = st["name"] if st else channel
        self.seg_sec = c.get("live_seg_sec", 10)
        self.lag = c.get("live_chat_lag", 5)            # chat reacts this many seconds after the moment
        self.before = c.get("live_before", 25)          # clip = moment - before ... moment + after
        self.after = c.get("live_after", 14)
        self.pad = c.get("live_pad", 8)                 # extra material on both sides for nudging in Studio
        self.gap = c.get("live_min_gap", 45)
        self.keep = c.get("live_keep_min", 90) * 60     # raw recording kept this long (seconds)
        self.segs = []          # {"f": Path, "t0", "t1"}
        self.tl_end = 0.0       # recorded timeline length (s)
        self.offs = collections.deque(maxlen=6)         # wall - timeline samples
        self.chat = collections.deque()                 # (wall, user, text)
        self.chat_total = 0
        self.db = {}            # timeline second -> dB
        self.pending = []       # moments waiting for footage / processing
        self.peaks = []         # accepted moments (timeline s)
        self.ev = None
        self.eval_t = None
        self.state, self.error = "starting", ""
        self.stop = False
        self.procs = []
        self.lock = threading.Lock()
        self.series = {}
        self.busy = ""
        self.llm_model, self.llm_retry = None, 0
        self.chat_log = open(self.dir / "chat.jsonl", "a", encoding="utf-8")
        self.status_lock = threading.Lock()
        nums = [int(m.group(1)) for f in self.dir.glob("seg*.mp4") for m in [re.match(r"seg(\d+)", f.stem)] if m]
        self.n_seg = max(nums, default=0)
        ts_nums = [int(f.stem[1:]) for f in self.rec.glob("s*.ts") if f.stem[1:].isdigit()]
        self.next_idx = max(ts_nums, default=-1) + 1
        mf = self.dir / "marks.jsonl"
        self.marks_pos = len(mf.read_text().splitlines()) if mf.exists() else 0
        try:
            self.picks_n = sum(1 for p in E.read_picks(self.stem) if p.get("auto"))
        except Exception:
            self.picks_n = 0
        try:                                            # recorder processes left by a crashed run
            import signal
            for pid in json.loads((self.dir / "live_status.json").read_text()).get("child_pids", []):
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except Exception:
                    pass
            time.sleep(1)
        except Exception:
            pass
        ts_nums = [int(f.stem[1:]) for f in self.rec.glob("s*.ts") if f.stem[1:].isdigit()]
        self.next_idx = max(ts_nums, default=-1) + 1
        if self.next_idx:
            for f in self.rec.glob("s*.ts"):            # pieces of the previous run are no longer on the timeline
                try:
                    f.unlink()
                except Exception:
                    pass
            print(f"resume: continue after piece {self.next_idx}, {self.n_seg} moments already cut", flush=True)
        self.started = time.time()
        self.recorder_done = False
        self.last_score = 0.0

    # ------------------------------------------------------------ timeline <-> wall clock
    @property
    def offset(self):
        return float(np.median(self.offs)) if self.offs else None

    def to_tl(self, wall):
        o = self.offset
        return None if o is None else wall - o

    # ------------------------------------------------------------ recording
    def ensure_streamlink(self):
        try:
            import streamlink  # noqa: F401
            return True
        except ImportError:
            self.state = "installing"; self.save_status()
            return ensure_pkg("streamlink", "streamlink")

    def resolve_yt(self):
        """id of the video that is live on the channel right now, else None"""
        cmd = E.ytdlp_cmd() + ["--no-warnings", "--skip-download", "--print", "%(id)s|%(is_live)s", yt_live_url(self.channel)]
        if self.cfg.get("cookies_browser"):
            cmd += ["--cookies-from-browser", self.cfg["cookies_browser"]]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        for line in r.stdout.splitlines():
            vid, _, live = line.partition("|")
            if live.strip() == "True" and vid:
                return vid.strip()
        return None

    def source_cmd(self):
        test = os.environ.get("ER_LIVE_TEST_SRC")
        if test:                                                    # simulate a live stream from a file
            return ["ffmpeg", "-v", "error", "-re", "-i", test, "-c", "copy", "-f", "mpegts", "-"]
        q = self.cfg.get("live_quality", "best")        # source quality (1440p/1080p/…), whatever the streamer sends
        url = f"https://www.youtube.com/watch?v={self.yt_id}" if self.platform == "youtube" else f"https://twitch.tv/{self.channel}"
        return [sys.executable, "-m", "streamlink", "--stdout", "--loglevel", "warning", url, q]

    def recorder(self):
        if not os.environ.get("ER_LIVE_TEST_SRC") and not self.ensure_streamlink():
            self.state, self.error = "error", "не удалось установить streamlink (pip install streamlink)"
            self.stop = True
            return
        while not self.stop:
            if self.platform == "youtube" and not os.environ.get("ER_LIVE_TEST_SRC"):
                try:
                    self.yt_id = self.resolve_yt()
                except Exception as e:
                    print("youtube:", e, flush=True); self.yt_id = None
                if not self.yt_id:
                    self.state = "waiting"
                    for _ in range(45):
                        if self.stop:
                            break
                        time.sleep(1)
                    continue
            csv = self.rec / f"list_{self.next_idx:06d}.csv"
            errf = open(self.rec / "source.log", "w")
            src = subprocess.Popen(self.source_cmd(), stdout=subprocess.PIPE, stderr=errf)
            ff = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
                                   "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
                                   "-f", "segment", "-segment_time", str(self.seg_sec),
                                   "-segment_start_number", str(self.next_idx),
                                   "-segment_list", str(csv), "-segment_list_type", "csv",
                                   "-reset_timestamps", "1", str(self.rec / "s%06d.ts")],
                                  stdin=src.stdout, stderr=subprocess.DEVNULL)
            src.stdout.close()
            self.procs = [src, ff]
            self.child_pids = [src.pid, ff.pid]
            seen, got = 0, False
            while True:
                done = ff.poll() is not None
                seen = self.read_csv(csv, seen)
                if seen and self.state != "recording":
                    self.state = "recording"; got = True
                if done:
                    break
                if self.stop:
                    for p in (src, ff):
                        try:
                            p.terminate()
                        except Exception:
                            pass
                    ff.wait(timeout=10)
                    self.read_csv(csv, seen)
                    break
                time.sleep(0.7)
            src.wait(timeout=10) if src.poll() is None else None
            errf.close()
            if self.stop:
                break
            if os.environ.get("ER_LIVE_TEST_SRC"):
                self.state = "ended"; self.stop_soon = True
                break
            err = (self.rec / "source.log").read_text(errors="replace")
            if "No playable streams" in err or "offline" in err.lower() or not got:
                self.state = "waiting"                   # streamer offline — try again later
                for _ in range(30):
                    if self.stop:
                        break
                    time.sleep(1)
            else:
                self.state = "reconnecting"
                time.sleep(3)

    def read_csv(self, csv, seen):
        if not csv.exists():
            return seen
        lines = [l for l in csv.read_text().splitlines() if l.strip()]
        for line in lines[seen:]:
            try:
                name, a, b = line.rsplit(",", 2)
                dur = float(b) - float(a)
            except ValueError:
                continue
            f = self.rec / name
            if dur <= 0 or not f.exists():
                continue
            t0 = self.tl_end
            self.tl_end = t0 + dur
            with self.lock:
                self.segs.append({"f": f, "t0": t0, "t1": self.tl_end})
                self.offs.append(time.time() - self.tl_end)
            m = re.search(r"(\d+)", name)
            if m:
                self.next_idx = max(self.next_idx, int(m.group(1)) + 1)
            self.measure(f, t0, dur)
        self.cleanup()
        return len(lines)

    def measure(self, f, t0, dur):
        sr = 8000
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(f), "-vn", "-ac", "1", "-ar", str(sr),
                              "-f", "s16le", "-"], capture_output=True).stdout
        a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768
        for k in range(int(round(dur))):
            ch = a[k * sr:(k + 1) * sr]
            if len(ch) > sr // 4:
                self.db[int(t0) + k] = float(20 * np.log10(np.sqrt((ch ** 2).mean()) + 1e-9))

    def cleanup(self):
        """Drop raw pieces older than live_keep_min (cut moments are kept as segNN.mp4)."""
        need = min([p["a"] - self.pad for p in self.pending] + [self.tl_end - self.keep])
        with self.lock:
            for s in self.segs:
                if s["t1"] < need and s["f"].exists():
                    try:
                        s["f"].unlink()
                    except Exception:
                        pass
        for k in [k for k in self.db if k < self.tl_end - self.keep - 60]:
            self.db.pop(k, None)

    # ------------------------------------------------------------ chat (anonymous IRC)
    def chat_loop(self):
        test = os.environ.get("ER_LIVE_TEST_CHAT")
        if test:                                                    # replay [[sec, user, text], ...]
            t_start = None
            for sec, user, text in json.load(open(test)):
                while not self.stop:
                    if self.offset is not None:
                        t_start = t_start or self.offset
                        if time.time() >= t_start + sec:
                            break
                    time.sleep(0.05)
                self.on_msg(user, text)
            return
        if self.platform == "youtube":
            while not self.stop:
                if not self.yt_id:
                    time.sleep(3); continue
                vid = self.yt_id
                self.chat_note = "подключаюсь к чату YouTube…"
                got = 0
                try:
                    got = ytdlp_chat(f"https://www.youtube.com/watch?v={vid}", self.dir,
                                     lambda _o, wall, u, x: self.on_msg(u, x, wall),
                                     lambda: self.stop or self.yt_id != vid, self.cfg)
                except Exception as e:
                    print("youtube chat:", e, flush=True)
                    ytdlp_chat.last_error = str(e)
                if not got and not self.stop:
                    err = getattr(ytdlp_chat, "last_error", "")
                    if not self.ytdlp_updated:
                        self.ytdlp_updated = True
                        self.chat_note = "чат не читается — обновляю yt-dlp и пробую снова…"
                        print("updating yt-dlp…", flush=True)
                        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-U", "yt-dlp"])
                        continue
                    self.chat_note = f"чат YouTube не читается: {err}"
                time.sleep(5)
            return
        while not self.stop:
            try:
                s = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=30)
                s.sendall(f"PASS SCHMOOPIIE\r\nNICK justinfan{random.randint(10000, 99999)}\r\n"
                          f"JOIN #{self.channel}\r\n".encode())
                s.settimeout(30)
                buf, last = b"", time.time()
                while not self.stop:
                    try:
                        data = s.recv(65536)
                    except socket.timeout:
                        if time.time() - last > 400:
                            break
                        continue
                    if not data:
                        break
                    last = time.time()
                    buf += data
                    *lines, buf = buf.split(b"\r\n")
                    for ln in lines:
                        l = ln.decode("utf-8", "replace")
                        if l.startswith("PING"):
                            s.sendall(("PONG" + l[4:] + "\r\n").encode())
                            continue
                        m = re.match(r":(\w+)!\S+ PRIVMSG #\S+ :(.*)", l)
                        if m:
                            self.on_msg(m.group(1), m.group(2).replace("\x01ACTION ", "").strip("\x01"))
                s.close()
            except Exception as e:
                print("chat:", e, flush=True)
                time.sleep(5)

    def on_msg(self, user, text, wall=None):
        w = time.time()
        if wall and abs(wall - w) < 120:          # YouTube gives the moment the message was sent
            w = wall
        self.chat.append((w, user, text))
        self.chat_total += 1
        while self.chat and self.chat[0][0] < w - 900:
            self.chat.popleft()
        try:
            self.chat_log.write(json.dumps([round(w, 2), user, text], ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ------------------------------------------------------------ detector
    def curves(self, lo, hi):
        """per-second chat weight (shifted back by lag) and dB for timeline seconds lo..hi"""
        n = hi - lo + 1
        C = np.zeros(n); U = [set() for _ in range(n)]
        o = self.offset
        for w, user, text in list(self.chat):
            i = int(w - o - self.lag) - lo
            if 0 <= i < n:
                C[i] += msg_weight(text); U[i].add(user)
        D = np.array([self.db.get(lo + i, np.nan) for i in range(n)])
        return C, np.array([len(u) for u in U], float), D

    def detect(self):
        if self.offset is None or self.tl_end < 20:
            return
        T = int(self.tl_end) - 4 - (10 if self.platform == "youtube" else 0)
        lo = max(0, T - 420)
        C, Uq, D = self.curves(lo, T)
        k = 6
        S = np.convolve(C, np.ones(k) / k, mode="same")
        cfg = self.cfg
        if self.eval_t is None:
            self.eval_t = max(lo + 30, T - 20)
        series_score = {}
        for t in range(self.eval_t + 1, T - 6):
            i = t - lo
            base = S[max(0, i - 180):max(0, i - 12)]
            dbase = D[max(0, i - 120):max(0, i - 4)]
            dbase = dbase[~np.isnan(dbase)]
            chat_z, ratio, active = 0.0, 0.0, False
            if len(base) >= 30:
                bm = float(base.mean())
                active = bm >= cfg.get("live_active_rate", 0.3)
                chat_z = (S[i] - bm) / (float(base.std()) + 0.25)
                ratio = S[i] / (bm + 0.05)
            loud = 0.0
            dn = D[max(0, i - 1):i + 2]
            dn = dn[~np.isnan(dn)]
            if len(dbase) >= 20 and len(dn):
                loud = float(dn.mean() - np.median(dbase))
            score = chat_z + 0.25 * max(0.0, loud)
            series_score[t] = round(score, 2)
            trig = (active and chat_z >= cfg.get("live_chat_z", 3.0) and ratio >= cfg.get("live_ratio", 2.0)) \
                or (loud >= cfg.get("live_loud_db", 12) and (not active or chat_z >= 1.0))
            self.last_score = score
            if trig:
                if self.ev is None:
                    self.ev = {"t0": t, "last": t, "best": score, "ratio": ratio, "loud": loud}
                ev = self.ev
                ev["last"] = t
                if score > ev["best"]:
                    ev["best"] = score
                ev["ratio"] = max(ev["ratio"], ratio); ev["loud"] = max(ev["loud"], loud)
            if self.ev and (t - self.ev["last"] >= 3 or t - self.ev["t0"] > 25):
                self.finish_event(self.ev); self.ev = None
        self.eval_t = max(self.eval_t, T - 7)
        # data for the Studio chart: last 10 minutes
        a = max(lo, T - 600)
        dd = D[a - lo:]
        med = float(np.nanmedian(dd)) if np.isfinite(dd).any() else 0.0
        self.series = {"t0": a, "chat": [round(float(x), 2) for x in S[a - lo:]],
                       "loud": [None if np.isnan(x) else round(float(x - med), 1) for x in dd],
                       "peaks": [round(p) for p in self.peaks if p >= a]}

    def finish_event(self, ev):
        t = ev["t0"]
        if any(abs(t - p) < self.gap for p in self.peaks):
            return
        bits = []
        if ev["ratio"] >= 1.5:
            bits.append(f"чат ×{ev['ratio']:.1f}")
        if ev["loud"] >= 4:
            bits.append(f"звук +{ev['loud']:.0f} дБ")
        self.add_moment(t, t - self.before, t + self.after, ", ".join(bits) or "всплеск", ev["best"], "auto")

    def add_moment(self, t, a, b, reason, score, kind):
        self.peaks.append(t)
        self.pending.append({"t": t, "a": max(0.0, a), "b": b, "reason": reason, "score": round(score, 1),
                             "kind": kind, "found": time.time()})
        print(f"moment @{E.ts(t)} ({reason})", flush=True)

    def poll_marks(self):
        mf = self.dir / "marks.jsonl"
        if not mf.exists() or self.offset is None:
            return
        lines = mf.read_text().splitlines()
        for l in lines[self.marks_pos:]:
            try:
                w = json.loads(l)["wall"]
            except Exception:
                continue
            t = self.to_tl(w) - self.cfg.get("live_mark_delay", 4)
            self.add_moment(t, t - self.before, t + self.cfg.get("live_mark_after", 8), "отмечено вручную", 0, "manual")
        self.marks_pos = len(lines)

    # ------------------------------------------------------------ cutting + channel styling
    def processor(self):
        while True:
            job = next((p for p in self.pending if p["b"] + self.pad <= self.tl_end), None)
            if job is None:
                if self.stop and self.recorder_done and not self.pending:
                    return
                time.sleep(1)
                continue
            try:
                self.busy = f"готовлю момент {E.ts(job['t'])}"
                self.make_pick(job)
            except Exception as e:
                import traceback; traceback.print_exc()
                print("moment failed:", e, flush=True)
            self.pending.remove(job)
            self.busy = ""

    def make_pick(self, job):
        cfg = self.cfg
        a0, b0 = job["a"] - self.pad, job["b"] + self.pad
        with self.lock:
            parts = [s for s in self.segs if s["t1"] > a0 and s["t0"] < b0 and s["f"].exists()]
        if not parts:
            print("no footage for moment", flush=True)
            return
        self.n_seg += 1
        name = f"seg{self.n_seg:02d}.mp4"
        out = self.dir / name
        lst = self.dir / f".{name}.txt"
        lst.write_text("".join(f"file '{s['f'].resolve()}'\n" for s in parts))
        E.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
               "-c", "copy", "-movflags", "+faststart", str(out)])
        lst.unlink()
        off = parts[0]["t0"]
        start, end = max(0.0, job["a"] - off), job["b"] - off
        o = self.offset
        win = [x[2] for x in list(self.chat) if o is not None and job["t"] - 3 <= x[0] - o - self.lag <= job["t"] + 15]
        self.finish_segment(name, out, start, end, off, win, job)

    # ------------------------------------------------------------ status for Studio
    def save_status(self):
        o = self.offset
        now = time.time()
        rate = sum(1 for w, *_ in list(self.chat) if w > now - 30) / 30
        st = {"state": self.state, "error": self.error, "channel": self.channel, "streamer": self.name,
              "platform": self.platform, "yt_id": self.yt_id, "code": self.code,
              "chat_note": "" if self.chat_total else self.chat_note,
              "rec_sec": round(self.tl_end, 1), "chat_total": self.chat_total, "chat_rate": round(rate, 2),
              "picks": self.picks_n, "busy": self.busy, "updated": now, "pid": os.getpid(),
              "child_pids": getattr(self, "child_pids", []),
              "started": self.started,
              "pending": [{"at": E.ts(p["t"]), "reason": p["reason"],
                           "wait": max(0, round(p["b"] + self.pad - self.tl_end))} for p in self.pending],
              "series": self.series, "live_edge": round(self.tl_end, 1),
              "offset": round(o, 2) if o is not None else None}
        p = self.dir / "live_status.json"
        with self.status_lock:
            tmp = self.dir / f".live_status.{os.getpid()}.{threading.get_ident()}.tmp"
            tmp.write_text(json.dumps(st, ensure_ascii=False))
            os.replace(tmp, p)

    def run(self):
        self.started = time.time()
        self.recorder_done = False
        rec = threading.Thread(target=self.recorder, daemon=True)
        rec.start()
        threading.Thread(target=self.chat_loop, daemon=True).start()
        proc = threading.Thread(target=self.processor, daemon=True)
        proc.start()
        stopf = self.dir / "STOP"
        if stopf.exists():
            stopf.unlink()
        print(f"live: {self.platform} {self.channel} -> {self.dir}", flush=True)
        while True:
            if stopf.exists() and not self.stop:
                print("stop requested", flush=True)
                self.stop = True
            if getattr(self, "stop_soon", False):
                self.stop = True
            try:
                self.poll_marks()
                self.detect()
            except Exception as e:
                import traceback; traceback.print_exc()
            if not rec.is_alive():
                self.recorder_done = True
                if self.ev:
                    self.finish_event(self.ev); self.ev = None
            if self.stop and self.recorder_done and not proc.is_alive():
                break
            if self.stop and self.recorder_done:
                # footage will not grow any more: shrink waiting moments to what we have
                for p in self.pending:
                    p["b"] = min(p["b"], self.tl_end - self.pad)
                self.pending = [p for p in self.pending if p["b"] - p["a"] > 8]
            self.save_status()
            time.sleep(2)
        if self.state != "error":
            self.state = "stopped"
        self.save_status()
        freed = clear_raw(self.rec)                     # cut moments (segNN.mp4) stay, raw pieces go
        print(f"live stopped, raw recording removed ({freed / 1e9:.1f} GB freed)", flush=True)


# ================================================================ past stream (VOD): find moments offline
def chat_curve(msgs, n, lag):
    """msgs [(sec, user, text)] -> per-second hype-weighted chat curve shifted back by the reaction lag"""
    C = np.zeros(n)
    for sec, _u, text in msgs:
        i = int(sec - lag)
        if 0 <= i < n:
            C[i] += msg_weight(text)
    return C


def find_moments(C, D, cfg, gap, max_n):
    """Same rules as the live detector, over the whole stream at once.
    Returns [(t, score, ratio, loud)] best first."""
    n = len(D)
    k = 6
    S = np.convolve(C, np.ones(k) / k, mode="same")
    has_chat = C.sum() > 20
    evs, ev = [], None
    for t in range(30, n - 6):
        base = S[max(0, t - 180):t - 12]
        dbase = D[max(0, t - 120):t - 4]
        dbase = dbase[~np.isnan(dbase)]
        chat_z, ratio, active = 0.0, 0.0, False
        if has_chat and len(base) >= 30:
            bm = float(base.mean())
            active = bm >= cfg.get("live_active_rate", 0.3)
            chat_z = (S[t] - bm) / (float(base.std()) + 0.25)
            ratio = S[t] / (bm + 0.05)
        loud = 0.0
        dn = D[max(0, t - 1):t + 2]
        dn = dn[~np.isnan(dn)]
        if len(dbase) >= 20 and len(dn):
            loud = float(dn.mean() - np.median(dbase))
        score = chat_z + 0.25 * max(0.0, loud)
        trig = (active and chat_z >= cfg.get("live_chat_z", 3.0) and ratio >= cfg.get("live_ratio", 2.0)) \
            or (loud >= cfg.get("live_loud_db", 12) and (not active or chat_z >= 1.0))
        if trig:
            if ev is None:
                ev = {"t0": t, "last": t, "best": score, "ratio": ratio, "loud": loud}
            ev["last"] = t; ev["best"] = max(ev["best"], score)
            ev["ratio"] = max(ev["ratio"], ratio); ev["loud"] = max(ev["loud"], loud)
        if ev and (t - ev["last"] >= 3 or t - ev["t0"] > 25):
            evs.append(ev); ev = None
    if ev:
        evs.append(ev)
    picked = []
    for e in sorted(evs, key=lambda e: -e["best"]):
        if all(abs(e["t0"] - p["t0"]) >= gap for p in picked):
            picked.append(e)
        if len(picked) >= max_n:
            break
    return [(e["t0"], e["best"], e["ratio"], e["loud"]) for e in picked]


class Vod(Engine):
    """Past stream: download only the sound + chat, find the spikes, then download just those pieces."""

    def __init__(self, stem):
        self.cfg = c = E.load_cfg()
        self.stem = stem
        self.dir = E.streams_dir(c) / stem
        self.dir.mkdir(parents=True, exist_ok=True)
        lib = E.lib_load()
        v = next((v for v in lib["videos"] if v["id"] == stem), None)
        if not v:
            raise SystemExit(f"no video {stem} in library")
        self.url = v["url"]
        st = next((s for s in lib["streamers"] if s["id"] == v["streamer"]), None)
        self.name = st["name"] if st else "streamer"
        self.lag = c.get("vod_chat_lag", c.get("live_chat_lag", 5))
        self.before, self.after = c.get("live_before", 25), c.get("live_after", 14)
        self.pad = c.get("live_pad", 8)
        self.gap = c.get("vod_min_gap", 60)
        self.max_n = c.get("vod_max_moments", 15)
        self.picks_n = 0
        self.llm_model, self.llm_retry = None, 0
        self.msgs, self.chat_state = [], "жду"
        self.info = {}

    def status(self, state, msg="", **kw):
        st = {"state": state, "msg": msg, "updated": time.time(), "pid": os.getpid(), "chat": len(self.msgs),
              "chat_state": self.chat_state, **self.info, **kw}
        p = self.dir / "vod_status.json"
        tmp = self.dir / f".vod_status.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(json.dumps(st, ensure_ascii=False)); os.replace(tmp, p)

    def ytdlp(self):
        cmd = ["yt-dlp", "--no-playlist", "--no-warnings"]
        if self.cfg.get("cookies_browser"):
            cmd += ["--cookies-from-browser", self.cfg["cookies_browser"]]
        return cmd

    def get_audio(self):
        test = os.environ.get("ER_VOD_TEST_SRC")
        if test:
            src = test
        else:
            have = sorted(self.dir.glob("vod_audio.*"))
            if not have and C.get_file(self.url, "vod_audio.*", self.dir, self.cfg):
                have = sorted(self.dir.glob("vod_audio.*"))
            if have:
                src = str(have[0])
            else:
                self.status("audio", "скачиваю звук записи…")
                EE.run_cap(self.ytdlp() + ["-f", "ba/bestaudio/worst", "-o", str(self.dir / "vod_audio.%(ext)s"), self.url],
                            timeout=3600, label="скачивание звука")
                src = str(sorted(self.dir.glob("vod_audio.*"))[0])
                C.put_file(self.url, src, self.cfg)
        self.status("audio", "считаю громкость…")
        sr = 8000
        p = subprocess.Popen(["ffmpeg", "-v", "error", "-i", src, "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
                             stdout=subprocess.PIPE)
        db = []
        while True:
            buf = p.stdout.read(sr * 2)
            if len(buf) < sr // 2:
                break
            a = np.frombuffer(buf[:len(buf) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768
            db.append(float(20 * np.log10(np.sqrt((a ** 2).mean()) + 1e-9)))
        p.wait()
        return np.array(db)

    def get_chat(self):
        test = os.environ.get("ER_VOD_TEST_CHAT")
        if test:
            self.msgs = [tuple(m) for m in json.load(open(test))]
            self.chat_state = "готово"; return
        cache = self.dir / "vod_chat.json"
        if not cache.exists():
            C.get_file(self.url, "vod_chat.json", self.dir, self.cfg)
        if cache.exists():
            self.msgs = [tuple(m) for m in json.loads(cache.read_text())]
            self.chat_state = "готово"; return
        self.chat_state = "скачиваю"
        t_end = time.time() + self.cfg.get("vod_chat_timeout", 1200)

        def add(sec, user, text):
            if sec is not None and sec >= 0:
                self.msgs.append((float(sec), user, text))
        try:
            if is_youtube(self.url):
                ytdlp_chat(self.url, self.dir, lambda off, _w, u, x: add(off, u, x), lambda: time.time() > t_end, self.cfg)
            else:
                yt_chat(self.url, add, lambda: time.time() > t_end)
            self.chat_state = "готово" if time.time() <= t_end else "частично (долго качался)"
        except Exception as e:
            print("chat:", e, flush=True)
            self.chat_state = "нет чата" if not self.msgs else "частично"
        if self.msgs:
            cache.write_text(json.dumps(self.msgs, ensure_ascii=False))
            if self.chat_state == "готово":          # only a complete chat goes to the shared cache
                C.put_file(self.url, cache, self.cfg)

    def viewer_clips(self, moments, n):
        """Twitch VOD: what viewers clipped (er_twitch.py) — boosts moments they also clipped and
        adds the hottest ones chat/loudness missed. Any failure: moments stay as they were."""
        cache = self.dir / "viewer_clips.json"
        try:
            if cache.exists() and time.time() - cache.stat().st_mtime < 6 * 3600:
                clips = json.loads(cache.read_text())
            else:
                self.status("analyze", "смотрю, что клипали зрители…")
                clips = TW.fetch_viewer_clips(TW.parse_vod_id(self.url))
                if clips:
                    cache.write_text(json.dumps(clips, ensure_ascii=False))
            self.info["viewer_clips"] = len(clips)
            if not clips:
                print("viewer clips: none (moments from chat + sound only)", flush=True)
                return moments, {}
            spots = TW.hot_spots(clips, n, self.before, self.after)
            out, info = TW.merge(moments, spots, self.gap, self.max_n,
                                 self.cfg.get("viewer_clips_share", 0.34), self.before, self.after)
            added = sum(1 for i in info.values() if i.get("only_viewers"))
            print(f"viewer clips: {len(clips)} on the VOD, {len(spots)} spots; "
                  f"{len(info) - added} moments confirmed, {added} added", flush=True)
            return out, info
        except Exception as e:
            print(f"viewer clips skipped: {e}", flush=True)
            return moments, {}

    def cut(self, a0, b0, out):
        test = os.environ.get("ER_VOD_TEST_SRC")
        if test:
            E.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a0:.2f}", "-to", f"{b0:.2f}", "-i", test,
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-c:a", "aac", str(out)])
            return
        if C.get_piece(self.url, a0, b0, out, self.cfg, 1440):
            return
        EE.run_cap(self.ytdlp() + ["-f", "bv*[height<=1440]+ba/b", "--merge-output-format", "mp4",
                              "--download-sections", f"*{a0:.2f}-{b0:.2f}", "--force-keyframes-at-cuts",
                              "-o", str(out), self.url], timeout=900, label="скачивание куска")
        C.put_piece(self.url, a0, b0, out, self.cfg, 1440)

    def run(self):
        try:
            self._run()
        except Exception as e:
            import traceback; traceback.print_exc()
            self.status("error", f"ошибка: {e}")
            raise

    def _run(self):
        self.status("start", "запускаю…")
        th = threading.Thread(target=self.get_chat, daemon=True)
        th.start()
        D = self.get_audio()
        n = len(D)
        self.info["duration"] = n
        while th.is_alive():
            self.status("chat", f"скачиваю чат… {len(self.msgs)} сообщений")
            th.join(3)
        C = chat_curve(self.msgs, n, self.lag)
        if C.sum() <= 20 and is_youtube(self.url) and self.cfg.get("edited_mode", True):
            return self._run_edited(D)
        self.status("analyze", "ищу всплески…")
        moments = find_moments(C, D, self.cfg, self.gap, self.max_n)
        vc_info = {}
        if self.cfg.get("viewer_clips", True) and not is_youtube(self.url):
            moments, vc_info = self.viewer_clips(moments, n)
        done_f = self.dir / "vod_done.json"
        done = json.loads(done_f.read_text()) if done_f.exists() else []
        todo = [m for m in moments if all(abs(m[0] - d) > 5 for d in done)]
        self.info["found"] = len(moments)
        print(f"moments: {len(moments)} ({len(todo)} new), chat {len(self.msgs)} msgs, {n} s", flush=True)
        nums = [int(m.group(1)) for f in self.dir.glob("auto*.mp4") for m in [re.match(r"auto(\d+)", f.stem)] if m]
        k = max(nums, default=0)
        for i, (t, score, ratio, loud) in enumerate(todo, 1):
            self.status("cutting", f"вырезаю и оформляю момент {i} из {len(todo)} ({E.ts(t)})", done=i - 1, total=len(todo))
            a0, b0 = max(0.0, t - self.before - self.pad), min(n, t + self.after + self.pad)
            k += 1
            name = f"auto{k:02d}.mp4"
            out = self.dir / name
            try:
                self.cut(a0, b0, out)
                if not out.exists():
                    raise RuntimeError("кусок не скачался")
                bits = ([f"чат ×{ratio:.1f}"] if ratio >= 1.5 else []) + ([f"звук +{loud:.0f} дБ"] if loud >= 4 else [])
                vi = vc_info.get(t)
                if vi:
                    bits.append(TW.describe(vi))
                texts = [m[2] for m in self.msgs if t - 3 <= m[0] - self.lag <= t + 15]
                job = {"t": t, "kind": "vod", "reason": ", ".join(bits) or "всплеск", "score": round(score, 1)}
                if vi:
                    job["viewer_clips"] = {"clips": vi["clips"], "views": vi["views"]}
                self.finish_segment(name, out, t - self.before - a0, t + self.after - a0, a0, texts, job)
            except Exception as e:
                import traceback; traceback.print_exc()
                print(f"moment {E.ts(t)} failed: {e}", flush=True)
            done.append(t); done_f.write_text(json.dumps(done))
        self.status("done", f"готово, новых моментов: {len(todo)}" if todo else "новых моментов не нашлось", done=len(todo), total=len(todo))
        print("VOD DONE", flush=True)


    def _run_edited(self, D):
        """Finished YouTube video without chat: replays, comment timestamps, transcript, editor's cuts."""
        c, n = self.cfg, len(D)
        self.info["mode"] = "edited"
        self.before, self.after = c.get("edited_before", 12), c.get("edited_after", 18)
        self.status("analyze", "смонтированное видео: читаю пересмотры и комментарии…")
        info = EE.fetch_info(self.ytdlp(), self.url, self.dir / "vod_info.json", c.get("edited_max_comments", 600))
        H = EE.heat_curve(info, n)
        hits_c = EE.comment_hits(info, n)
        T = EE.comment_curve(hits_c, n)
        chapters = EE.chapter_starts(info)
        L, hits_l = np.zeros(n), []
        if c.get("edited_llm", True):
            try:
                wd = self.dir / "vod_work"
                wd.mkdir(exist_ok=True)
                wav = wd / "audio.wav"
                if not wav.exists():
                    self.status("analyze", "готовлю звук для расшифровки…")
                    src = str(sorted(self.dir.glob("vod_audio.*"))[0])
                    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vn", "-ac", "1", "-ar", "16000", str(wav)],
                                   check=True)
                self.status("analyze", "расшифровываю речь (один раз, пару минут)…")
                data = E.transcribe(wav, wd / "transcript.json", c)
                start_ollama()
                pick = EE.llm_hits_2stage if c.get("edited_llm_mode", "two_stage") == "two_stage" else EE.llm_hits
                kw = {"max_n": self.max_n} if pick is EE.llm_hits_2stage else {}
                hits_l = pick(data.get("segments", []), n, c.get("hook_model") or "qwen2.5:7b",
                              info.get("title") or "", status=lambda m: self.status("analyze", m), **kw)
                L = EE._norm(EE._bumps(n, [(t, sc) for t, sc, _ in hits_l], sigma=3))
            except Exception as e:
                import traceback; traceback.print_exc()
                print("transcript/llm skipped:", e, flush=True)
        A = EE.loud_curve(D)
        have = {"heatmap": bool(H.max() > 0), "comment_ts": len(hits_c), "llm": len(hits_l), "chapters": len(chapters)}
        self.info["signals"] = have
        print("edited signals:", have, flush=True)
        w = {"heat": 1.0, "comments": 0.8, "llm": 0.7, "loud": 0.15, **c.get("edited_weights", {})}
        strong = have["heatmap"] or have["comment_ts"] or have["llm"]
        moments = EE.pick_moments(n, H, T, L, A, w, c.get("edited_min_gap", 45), self.max_n,
                                  c.get("edited_min_score", 0.3 if strong else 0.6))
        done_f = self.dir / "vod_done.json"
        done = json.loads(done_f.read_text()) if done_f.exists() else []
        todo = [m for m in moments if all(abs(m[0] - d) > 5 for d in done)]
        self.info["found"] = len(moments)
        print(f"edited moments: {len(moments)} ({len(todo)} new), {n} s", flush=True)
        nums = [int(m.group(1)) for f in self.dir.glob("auto*.mp4") for m in [re.match(r"auto(\d+)", f.stem)] if m]
        k = max(nums, default=0)
        for i, (t, score) in enumerate(todo, 1):
            self.status("cutting", f"вырезаю и оформляю момент {i} из {len(todo)} ({E.ts(t)})", done=i - 1, total=len(todo))
            a0, b0 = max(0.0, t - self.before - self.pad), min(n, t + self.after + self.pad)
            k += 1
            name = f"auto{k:02d}.mp4"
            out = self.dir / name
            try:
                self.cut(a0, b0, out)
                if not out.exists():
                    raise RuntimeError("кусок не скачался")
                s0, e0 = EE.clip_bounds(t - self.before - a0, t + self.after - a0, EE.scene_cuts(out), b0 - a0)
                job = {"t": t, "kind": "vod", "score": round(score * 10, 1),
                       "reason": EE.reasons_at(t, H, T, L, A, hits_c, hits_l, chapters)}
                self.finish_segment(name, out, s0, e0, a0, EE.comments_near(hits_c, t), job)
            except Exception as e:
                import traceback; traceback.print_exc()
                print(f"moment {E.ts(t)} failed: {e}", flush=True)
            done.append(t); done_f.write_text(json.dumps(done))
        sig = ", ".join(x for x, ok in (("пересмотры", have["heatmap"]), ("таймкоды", have["comment_ts"]),
                                         ("расшифровка", have["llm"])) if ok) or "только звук"
        self.status("done", (f"смонтированное видео ({sig}): новых моментов {len(todo)}" if todo
                             else f"смонтированное видео ({sig}): новых моментов не нашлось"),
                    done=len(todo), total=len(todo))
        print("VOD DONE", flush=True)


def rehook(stem, pid):
    """New hook/title for one clip (Studio button). Never repeats anything already used."""
    cfg = E.load_cfg()
    picks = E.read_picks(stem)
    p = next((x for x in picks if x["id"] == pid), None)
    if not p:
        raise ValueError("нет такого клипа")
    seg = E.streams_dir(cfg) / stem / p["seg"]
    tp = E.work_dir(seg) / "transcript.json" if seg.exists() else None
    data = json.loads(tp.read_text(encoding="utf-8")) if tp and tp.exists() else {"segments": []}
    start, end = float(p["start"]), float(p["end"])
    segs = E.segs_between(data, start, end)
    phrases = [(sg["start"], sg["text"]) for sg in segs]
    said = " ".join(sg["text"] for sg in segs)
    def remember(ps):
        for x in ps:
            if x["id"] == pid and x.get("hook"):
                x.setdefault("hooks_tried", [])
                if x["hook"] not in x["hooks_tried"]:
                    x["hooks_tried"].append(x["hook"])
    E.update_picks(stem, remember)
    w = Engine()
    w.cfg, w.name, w.llm_model, w.llm_retry, w.picks_n = cfg, p.get("streamer") or "Streamer", None, 0, 0
    w.strict = True
    chat = p.get("chat") or []
    t_m = start + cfg.get("live_before", 25) if p.get("auto") else (start + end) / 2
    w.screen = p.get("screen") or (screen_desc(seg, start, end, t_m, cfg) if seg.exists() else "")
    if w.screen and not p.get("screen"):
        E.update_picks(stem, lambda ps: [x.update(screen=w.screen) for x in ps if x["id"] == pid])
    w.extra = {}
    hook, title, desc = w.write_texts(said, chat, emotion(chat), phrases, chat, t_m)
    extra = dict(w.extra or {})

    def put(ps):
        for x in ps:
            if x["id"] == pid:
                x["hook"], x["title"], x["description"] = hook, title, desc
                x.update(extra)
    E.update_picks(stem, put)
    return {"hook": hook, "title": title, "description": desc, **extra}


def retext(stem, pid):
    """All publishing texts (EN/RU YouTube, Instagram caption) for a clip; the hook on the video stays."""
    cfg = E.load_cfg()
    p = next((x for x in E.read_picks(stem) if x["id"] == pid), None)
    if not p:
        raise ValueError("нет такого клипа")
    seg = E.streams_dir(cfg) / stem / p["seg"]
    tp = E.work_dir(seg) / "transcript.json" if seg.exists() else None
    data = json.loads(tp.read_text(encoding="utf-8")) if tp and tp.exists() else {"segments": []}
    said = " ".join(sg["text"] for sg in E.segs_between(data, float(p["start"]), float(p["end"])))
    w = Engine()
    w.cfg, w.name, w.llm_model, w.llm_retry, w.picks_n, w.extra = cfg, p.get("streamer") or "Streamer", None, 0, 0, {}
    w.screen = p.get("screen", "")
    chat = p.get("chat") or []
    tag = re.sub(r"[^a-z0-9]", "", w.name.lower()) or "gta6"
    used_h, used_t = used_texts()
    used_t.discard(norm(p.get("title", "")))
    res = None
    for temp in (0.8, 1.0):
        res = w.llm(said or p.get("hook", ""), chat, emotion(chat), tag, sorted(used_h)[-80:], temp=temp, force=True,
                    fixed_hook=p.get("hook") or None)
        if res and norm(res[1]) not in used_t:
            break
    if not res:
        raise ValueError("Ollama не ответила — проверь, что она запущена")
    out = {"title": res[1], "description": res[2], **(w.extra or {})}

    def put(ps):
        for x in ps:
            if x["id"] == pid:
                x.update(out)
    E.update_picks(stem, put)
    return out


def vod_main(stem):
    Vod(stem).run()


def main(channel, stem=None):
    Live(channel, stem).run()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
