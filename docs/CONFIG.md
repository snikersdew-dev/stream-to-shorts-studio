# Configuration reference

`config.json` is created from `config.example.json` on first run. Unknown keys are ignored; missing keys use the defaults below.

## Keys in config.example.json

| Key | Default | What it does |
| --- | --- | --- |
| `whisper_model` | `"mlx-community/whisper-large-v3-turbo"` | MLX Whisper model (Apple Silicon) |
| `language` | `""` | Stream language (en, ru, …); empty = auto-detect |
| `layout` | `"dynamic"` | Default layout: dynamic (auto), split, full |
| `facecam` | `{"x": 1496, "y": 4, "w": 418, "h": 250}` | Manual webcam box in the source video (x, y, w, h); auto-detection overrides when found |
| `split_cam_h` | `480` | Webcam block height in split layout (px of 1920) |
| `game_crop_w` | `0.62` | Share of the source width taken for gameplay |
| `full_zoom` | `1.35` | Zoom for full-screen gameplay |
| `sub_size` | `80` | Subtitle font size |
| `words_per_line` | `3` | Words per subtitle line |
| `hook_sec` | `2.2` | How long the hook stamp stays, seconds |
| `hook_y` | `230` | Hook stamp vertical position, px |
| `min_gap_sec` | `75` | Minimum seconds between candidate moments |
| `max_candidates` | `20` | How many candidates to list |
| `next_case` | `1` | Next clip number used in file names |
| `colors` | `{"yellow": [242, 210, 0], "red": [215, 38, 30]}` | Brand colors (RGB): yellow = hook stamp/logo, red = accent |
| `outro` | `true` | Add the animated outro card at the end |
| `outro_sec` | `1.8` | Outro length, seconds |
| `task` | `"transcribe"` | transcribe or translate (Whisper task) |
| `chat_weight` | `1.0` | Weight of chat spikes in the score |
| `chat_lag_sec` | `6` | How late chat reacts after the event, seconds |
| `min_score` | `1.5` | Minimum score for a candidate (sensitivity) |
| `ctx_before` | `35` | Context seconds before a candidate in the review |
| `ctx_after` | `20` | Context seconds after a candidate in the review |
| `snap` | `true` | Snap clip end to a pause in speech |
| `end_extend_max` | `6.0` | Max seconds the end may be extended to reach a pause |
| `end_pause` | `0.7` | Pause length that counts as an end, seconds |
| `end_tail` | `0.5` | Extra tail after the last word, seconds |
| `cookies_browser` | `""` | Browser to take cookies from for yt-dlp (chrome, safari, …); empty = none |
| `downloads_dir` | `"~/StreamShorts/streams"` | Where streams and pieces are downloaded |
| `pip_width` | `0.4` | Corner face (PiP) width as a share of the frame |
| `pip_pos` | `"top-right"` | Corner face position |
| `pip_top` | `170` | Corner face top offset, px |
| `pip_radius` | `30` | Corner face corner radius, px |
| `pip_glass` | `12` | Glass border thickness around the corner face, px |
| `band_h` | `0.25` | Webcam band height as a share of the frame |
| `dyn_pip_width` | `0.4` | Corner face width in the dynamic layout |
| `dyn_pip_x` | `36` | Corner face x in the dynamic layout, px |
| `dyn_pip_y` | `150` | Corner face y in the dynamic layout, px |
| `expand_db` | `7` | Loudness above the stream's median (dB) that triggers a zoom-in |
| `expand_min_loud` | `0.5` | Not used by the current code (kept for compatibility) |
| `expand_pause` | `2.0` | Not used by the current code (kept for compatibility) |
| `expand_min` | `1.2` | Minimum zoom-in duration, seconds |
| `expand_ramp` | `0.35` | Zoom-in ease time, seconds |
| `cam_layout` | `"bandfocus"` | Layout when a webcam is found (bandfocus = band on top + focused game) |
| `pip_margin_x` | `0` | Corner face horizontal margin, px |
| `pip_margin_y` | `0` | Corner face vertical margin, px |
| `pip_face_zoom` | `2.6` | How tightly the corner face is cropped |
| `focus_min_h` | `0.75` | Minimum share of height the focused game crop keeps |
| `nocam_layout` | `"fill"` | Layout without a webcam (fill = full-screen game) |
| `pip_side` | `"left"` | Side of the corner face for green-screen streamers |
| `band_px` | `560` | Webcam band height, px |
| `hook_model` | `"qwen2.5:7b"` | Ollama model for hooks and titles |
| `clips_dir` | `"~/StreamShorts/clips"` | Where finished clips go (per streamer / date) |
| `outro_name` | `"EVIDENCE ROOM"` | Text under the logo in the outro card |
| `logo_text` | `"ER"` | 1–3 letters drawn on the logo |
| `channel_name` | `"Evidence Room"` | Your channel name, used in the hook-writing prompt |

## Optional keys (not in the example file)

| Key | Default | What it does |
| --- | --- | --- |
| `live_quality` | `1080p60,1080p,…,best` | Live recording quality |
| `live_chat_z` | `3.0` | Chat spike sensitivity (lower = more moments) |
| `live_ratio` | `2.0` | Chat rate ratio for a spike |
| `live_loud_db` | `12` | How much louder than usual a shout/explosion must be |
| `live_before` | `25` | Seconds before a live moment |
| `live_after` | `14` | Seconds after a live moment |
| `live_min_gap` | `45` | Minimum seconds between live moments |
| `live_chat_lag` | `5` | Chat delay in live mode |
| `live_autorender` | `false` | Render every live moment right away |
| `live_keep_min` | `90` | Minutes of raw live stream kept on disk |
| `vod_max_moments` | `15` | Best moments taken from a past stream |
| `vod_min_gap` | `60` | Minimum seconds between them |
| `cut_pad` | `12` | Extra seconds around hand-marked pieces |
| `cover` | `true` | Make a Reels cover for every clip |
| `cover_text_y` | `0.33` | Hook position on the cover |
| `cover_tilt` | `5` | Hook tilt on the cover, degrees |
| `case_stamp` | `false` | Draw the clip number on the video (keep off) |
| `encoder` | `auto` | auto = hardware (VideoToolbox) on Mac, x264 = software |
| `faster_whisper_model` | `small` | Model for non-Apple-Silicon machines |
| `hook_llm` | `ollama` | Hook writer; anything else = templates |
| `edited_mode` | `true` | Finished YouTube videos without chat switch to edited mode automatically |
| `edited_before`, `edited_after` | `12`, `18` | Seconds before / after a moment in edited videos |
| `edited_max_comments` | `600` | How many comments to read for timestamps |
| `edited_llm_mode` | `two_stage` | How the local model rates the transcript (`two_stage` or single pass) |
