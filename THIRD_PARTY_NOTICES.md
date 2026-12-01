# Third-party notices

The MIT license in `LICENSE` covers the code of this repository. Bundled third-party files keep their own licenses:

| File | Author | License |
| --- | --- | --- |
| `models/yolov8n.onnx` | Ultralytics (YOLOv8n, exported to ONNX, 416×416 input) | AGPL-3.0 — https://github.com/ultralytics/ultralytics/blob/main/LICENSE |
| `fonts/Anton-Regular.ttf` | Vernon Adams | SIL Open Font License 1.1 |
| `fonts/Inter.ttf` | Rasmus Andersson | SIL Open Font License 1.1 |

The model is optional: if `models/yolov8n.onnx` is removed, camera tracking falls back to other cues.
If you build a closed-source or commercial product on this repository, check the AGPL-3.0 terms for the model or remove it.

Python packages installed by `install.sh` (numpy, Pillow, OpenCV, yt-dlp, streamlink, chat-downloader, mlx-whisper, faster-whisper) and tools (ffmpeg, Ollama) are not bundled; they come with their own licenses.

The idea of using Twitch viewer clips as a moment signal comes from OpenShorts (`twitch_signals.py`, MIT).
