# Stream to Shorts Studio

**Turn long streams and finished videos into ready-to-post vertical Shorts — locally, free, no watermarks.**

English · [Русский](README.ru.md)

Paste a Twitch or YouTube link — a live stream, a past stream or an already edited video — and the Studio
finds the best moments (chat spikes, voice and loudness for streams; replays, comment timestamps and the
transcript for edited videos), transcribes them, follows the action with the camera, places the
streamer's webcam, writes a hook and a title with a local LLM, and renders 1080×1920 clips with
karaoke subtitles, a hook stamp, an outro and a reel cover.

Everything runs on your Mac: ffmpeg + Whisper (MLX) + Ollama. No accounts, no API keys, no cloud.

## See it in action

<a href="docs/screenshots/studio-promo.mp4"><img src="docs/screenshots/studio-promo-poster.jpg" width="240" alt="Watch the 73-second promo"></a>

▶ [Watch the 73-second promo video](docs/screenshots/studio-promo.mp4) — made about this Studio.

![Studio](docs/screenshots/studio-main.png)

## Features

- **Studio in the browser** (`http://localhost:8765`): Twitch and YouTube tabs, a list of streamers and their videos.
- **Live mode (Twitch):** records the stream in 10-second chunks, reads chat, listens to the audio and cuts moments on its own. Press `M` to mark a moment by hand.
- **Past streams (VODs):** downloads only audio and chat first, finds spikes, then downloads just the chosen pieces.
- **Finished videos, not only streams:** paste any edited YouTube video (no live chat) — the Studio switches to edited mode on its own: it reads the "Most replayed" heatmap, timestamps in comments and the transcript, and snaps clip edges to the editor's own cuts so a clip never starts mid-shot. Local video files work from the command line.
- **Viewer clips as a signal:** moments that the stream's own viewers clipped on Twitch get a boost.
- **Smart layout:** finds the webcam automatically. Streamer as a band on top, or a small face in a corner for green-screen streamers, or clean full-screen gameplay. The crop follows the player smoothly.
- **Hooks and titles** written by a local model (Ollama, `qwen2.5:7b`), tied to what actually happens in the clip, never repeated. Falls back to built-in templates if Ollama is off.
- **Karaoke subtitles**, punch-in zooms on loud moments, cinematic outro with your logo, auto cover image for Reels.
- **Clips are sorted** into `clips/<Streamer>/<render date>/`, with `captions.md` (title, description, hashtags) next to them.
- **Trends tab:** what people search for and which Shorts are hot right now (tuned for GTA 6 by default).

![Trends](docs/screenshots/studio-trends.png)

## Requirements

- macOS on Apple Silicon (M1 or newer) — recommended. Intel Macs and Linux work in experimental mode (CPU transcription, software encoding).
- ~10 GB free disk space (Whisper model ~1.6 GB, hook model ~4.7 GB, plus your streams).
- 16 GB RAM recommended for the local hook model.

## Install

### Option A — let an AI agent do it (Claude Code or Codex)

Open Claude Code or Codex in an empty folder and say:

> Clone https://github.com/snikersdew-dev/stream-to-shorts-studio, install it following AGENTS.md and start the Studio.

The agent reads [`AGENTS.md`](AGENTS.md) (Claude Code reads it through [`CLAUDE.md`](CLAUDE.md)), runs the installer, checks the result and opens the Studio.

### Option B — by hand

```bash
git clone https://github.com/snikersdew-dev/stream-to-shorts-studio.git
cd stream-to-shorts-studio
./install.sh          # or ./install.sh --no-llm to skip the local hook model
./run.sh              # opens http://localhost:8765
```

`install.sh` installs Homebrew (if missing), ffmpeg, Python 3.12, a `.venv` with all packages, Ollama with `qwen2.5:7b`, creates `config.json` from `config.example.json` and runs a self-check.

Stop the Studio with `Ctrl+C` in the Terminal.

## How to use

1. Open the **Twitch** or **YouTube** tab and press **+ Add** to add a streamer (display name + channel).
2. Choose a mode on the streamer's page:
   - **● Watch the stream** (Twitch, live) — moments appear on the right already styled, with a preview.
   - **✂ Find moments automatically** — paste a link to a past stream or to any finished YouTube video (edited videos are detected automatically).
   - **Mark by hand** — `I` start, `O` end, `Enter` add a clip, space pause, arrows seek.
3. Fix the hook or the title if you like, nudge the edges with ±1 s.
4. Press **▶ Render** on a clip or **Render all new**.
5. Find clips in `~/StreamShorts/clips/<Streamer>/<date>/` with a cover `*_cover.jpg` and `captions.md`.

Command line (without the Studio):

```bash
source .venv/bin/activate
python er_clip.py go "LINK" [1:00:00-2:30:00]   # download + transcribe + find candidates
python er_clip.py analyze /path/stream.mp4       # transcript + candidates.md
python er_clip.py render /path/stream.mp4 clips.json   # format: examples/clips_example.json
python er_clip.py cover jobs/<job>.json <clip id> [second|auto]
```

## Configuration

All settings live in `config.json` (created from `config.example.json`). The most useful ones:

| Key | Default | What it does |
| --- | --- | --- |
| `channel_name`, `outro_name`, `logo_text` | Evidence Room / EVIDENCE ROOM / ER | your branding in prompts, outro and logo |
| `colors.yellow`, `colors.red` | brand colors | hook stamp and logo colors |
| `clips_dir`, `downloads_dir` | `~/StreamShorts/clips`, `~/StreamShorts/streams` | where clips and streams go |
| `language` | empty (auto) | stream language: `en`, `ru`, … |
| `whisper_model` | `mlx-community/whisper-large-v3-turbo` | speech model |
| `hook_model` | `qwen2.5:7b` | Ollama model for hooks and titles |
| `live_chat_z`, `live_loud_db` | 3.0, 12 | live-mode sensitivity (lower = more moments) |
| `live_before`, `live_after` | 25, 14 | seconds taken before and after a moment |
| `live_autorender` | false | render every live moment without review |
| `vod_max_moments`, `vod_min_gap` | 15, 60 | how many moments to take from a past stream |
| `cookies_browser` | empty | e.g. `chrome` for age-restricted videos |
| `encoder` | auto | `auto` (hardware on Mac) or `x264` |

Full list: [docs/CONFIG.md](docs/CONFIG.md). Style rules the Studio follows: [docs/RULES.md](docs/RULES.md).

## Adapting to another game or niche

Out of the box the hook prompts, templates and the Trends tab are tuned for GTA 6. To retarget, ask your agent:
"retarget the Studio to <game/niche> following AGENTS.md" — or edit the prompts in `er_live.py` and `SEEDS` in `er_trends.py`.

## Respect creators

The Studio is a tool. Before publishing clips of other people's streams, make sure you have the right to:
follow the streamer's clipping rules, credit them, and follow the platforms' policies on reused content.

## Credits

- Speech: [Whisper](https://github.com/openai/whisper) via [mlx-whisper](https://github.com/ml-explore/mlx-examples) / [faster-whisper](https://github.com/SYSTRAN/faster-whisper)
- Downloads: [yt-dlp](https://github.com/yt-dlp/yt-dlp), [streamlink](https://github.com/streamlink/streamlink), [chat-downloader](https://github.com/xenova/chat-downloader)
- Local LLM: [Ollama](https://ollama.com)
- Twitch viewer-clips idea: OpenShorts (`twitch_signals.py`, MIT)
- Third-party licenses: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)

## License

MIT — see [LICENSE](LICENSE). The bundled YOLOv8n model is AGPL-3.0 (see notices).
