# AGENTS.md — instructions for AI coding agents (Claude Code, Codex, others)

This file tells an agent how to install, run, check and change **Stream to Shorts Studio**.
It cuts Shorts from live streams, past streams (VODs) and finished edited videos (e.g. YouTube uploads).
Talk to the user in their language. Ask before anything that costs money or deletes their files.

## 1. Install

Target: macOS on Apple Silicon. Intel Macs and Linux are experimental (CPU transcription, x264 encoding).

1. Check the machine: `uname -sm`, free disk (`df -h ~`, need ~10 GB), RAM (`sysctl -n hw.memsize`; under 16 GB → suggest `--no-llm`).
2. From the repo root run:
   ```bash
   ./install.sh            # full: Homebrew, ffmpeg, Python 3.12, .venv, packages, Ollama + qwen2.5:7b
   ./install.sh --no-llm   # without the local hook model (hooks fall back to templates)
   ```
   Homebrew installation may ask the user for their Mac password — tell them to type it in the Terminal themselves. Never type passwords for them.
3. The installer ends with a self-check. Every line must say `ok`. If a package fails, re-run
   `source .venv/bin/activate && pip install -r requirements.txt` and show the user the error.
4. `config.json` is created from `config.example.json`. Ask the user for their channel name and set
   `channel_name`, `outro_name` (UPPERCASE) and `logo_text` (1–3 letters). Optional: `colors`, `clips_dir`, `downloads_dir`.

## 2. Run

```bash
./run.sh          # Studio on http://localhost:8765, opens the browser
./run.sh 8800     # another port if 8765 is busy
```
The Studio is a local Python HTTP server (`er_clip.py studio`) serving `studio.html`. Stop it with `Ctrl+C`.
The first transcription downloads the Whisper model (~1.6 GB) — warn the user it takes a few minutes once.

### Smoke test
1. `source .venv/bin/activate && python -c "import er_clip, er_live, er_edited, er_cache, er_trends, er_twitch"`
2. Start the Studio, open `http://localhost:8765`, check that the Twitch / YouTube tabs render.
3. Optional edited-video test: on the YouTube tab add any channel, paste a link to a normal (non-stream) video and press "Find moments" — the status should say it is reading replays and comments.
4. Optional real test: add any streamer, paste a short past-stream link, press "Find moments automatically",
   render one clip, check the `.mp4` and `_cover.jpg` appear in `clips_dir/<Streamer>/<date>/`.

## 3. Map of the code

| File | Role |
| --- | --- |
| `er_clip.py` | CLI entry point and core: download, transcribe, find moments, layout/camera, render, covers, outro, the Studio HTTP server (`studio()`) |
| `er_live.py` | live Twitch / YouTube watcher: records chunks, reads chat, detects spikes, writes hooks with Ollama |
| `er_edited.py` | finished edited videos (YouTube uploads without live chat): "Most replayed" heatmap, comment timestamps, transcript rated by the local model, clip edges snapped to the editor's cuts. Turned on automatically in `er_live.py` when a YouTube link has almost no chat (`edited_mode`, default true) |
| `er_cache.py` | shared cache of downloaded pieces of a stream |
| `er_twitch.py` | Twitch viewer clips used as a moment signal (public web Client-ID, no login) |
| `er_trends.py` | Trends tab: search suggestions, Reddit, hot Shorts (`SEEDS` = topics) |
| `studio.html` | the whole Studio UI (single file, vanilla JS) |
| `fonts/` | Anton (hooks, logo) and Inter (subtitles) |
| `models/yolov8n.onnx` | person detector for camera tracking (416×416 input) |
| `config.example.json` | defaults; the user's copy is `config.json` (git-ignored) |

Working data (all git-ignored): `jobs/` (job JSON + logs: `*_render.log`, `*_live.log`, `*_vod.log`), `library.json` (streamers and videos), `out/`.

## 4. Rules the clips must follow (do not break when changing code)

Full list with reasons: [docs/RULES.md](docs/RULES.md). Short version:
- Stream chat never appears in a clip.
- No emoji in the hook drawn on the video. Titles and descriptions may have emoji.
- No streamer names or nicknames in hooks or titles.
- No `CASE ###` numbering anywhere a viewer sees it (video text, covers, titles, captions). File names may keep it.
- Hooks and titles never repeat between clips and must describe what actually happens in that clip — no generic templates.
- The camera crop follows the player's character smoothly, never jerky; the main character and key action stay in frame.
- Streamer with a webcam → webcam as a band on top, game below, no empty or blurred fields.
- Streamer cut out on a green screen (no background) → small face in a corner for the first few seconds, then clean full-screen gameplay. Never a band.
- Rendered clips go to `clips_dir/<Streamer>/<render date>/`.

## 5. Common changes

- **Retarget to another game or niche:** edit the hook prompt in `er_live.py` (search `You write the text for`), the template hooks (`HOOKS` near the top of `er_live.py`), the hashtag defaults (`#gta6`) in `er_live.py`, the vision prompt (`frames from a GTA 6 gameplay stream`), and `SEEDS` in `er_trends.py`. Keep the rules above.
- **Branding:** only `config.json` — `channel_name`, `outro_name`, `logo_text`, `colors`.
- **Hook model:** `hook_model` in `config.json`, then `ollama pull <model>`.
- After editing Python run `python -m py_compile er_*.py`. Running live recordings restart onto new code automatically.

## 6. Troubleshooting

| Symptom | Fix |
| --- | --- |
| Render hangs, log ends with `Enter command: <target>|all ...` | an old build let ffmpeg read the keyboard. This version passes `-nostdin`; kill leftovers: `pkill ffmpeg`, restart the Studio |
| `Address already in use` | Studio already running, or use `./run.sh 8800` |
| Hooks look like templates | Ollama is not running or has no model: `ollama serve` and `ollama pull qwen2.5:7b` |
| Twitch live does not start | `pip install -U streamlink yt-dlp` inside `.venv` |
| Age-restricted / members video fails | set `"cookies_browser": "chrome"` in `config.json` |
| Slow transcription on Intel/Linux | expected (CPU). Set `"faster_whisper_model": "small"` or `"base"` |

## 7. Do not

- Do not commit `config.json`, `library.json`, `jobs/`, streams, clips or cookies.
- Do not upload or publish clips for the user unless they ask.
- Do not remove the user's files; move things into a `_to_delete/` folder and tell them.
