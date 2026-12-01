#!/usr/bin/env bash
# Stream to Shorts Studio — one-command installer for macOS.
#   ./install.sh            full install (incl. local LLM for hooks, ~4.7 GB)
#   ./install.sh --no-llm   skip Ollama and the hook model
set -e
cd "$(dirname "$0")"
WITH_LLM=1
[ "$1" = "--no-llm" ] && WITH_LLM=0
HOOK_MODEL="qwen2.5:7b"

say() { printf "\n\033[1;33m==> %s\033[0m\n" "$1"; }
fail() { printf "\n\033[1;31mERROR: %s\033[0m\n" "$1"; exit 1; }

[ "$(uname)" = "Darwin" ] || echo "Warning: built and tested on macOS. Other systems are experimental."
[ "$(uname -m)" = "arm64" ] || echo "Warning: no Apple Silicon — speech will use faster-whisper on CPU (slower)."

say "1/6 Homebrew"
if ! command -v brew >/dev/null 2>&1; then
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  eval "$(/opt/homebrew/bin/brew shellenv 2>/dev/null || /usr/local/bin/brew shellenv)"
fi

say "2/6 ffmpeg and Python"
brew list ffmpeg >/dev/null 2>&1 || brew install ffmpeg
brew list python@3.12 >/dev/null 2>&1 || brew install python@3.12
PY="$(brew --prefix python@3.12)/bin/python3.12"
[ -x "$PY" ] || fail "python3.12 not found"

say "3/6 Python environment (.venv)"
[ -d .venv ] || "$PY" -m venv .venv
source .venv/bin/activate
python -m pip install -q --upgrade pip
python -m pip install -q -r requirements.txt

say "4/6 Settings"
[ -f config.json ] || cp config.example.json config.json
mkdir -p ~/StreamShorts/streams ~/StreamShorts/clips

if [ "$WITH_LLM" = "1" ]; then
  say "5/6 Ollama + $HOOK_MODEL (writes hooks and titles locally, free)"
  command -v ollama >/dev/null 2>&1 || brew install ollama
  (pgrep -x ollama >/dev/null || (ollama serve >/dev/null 2>&1 &)); sleep 3
  ollama list | grep -q "$HOOK_MODEL" || ollama pull "$HOOK_MODEL"
else
  say "5/6 Ollama skipped (hooks will use built-in templates)"
fi

say "6/6 Self-check"
python - <<'PY'
import importlib, shutil, sys
ok = True
for m in ("numpy", "PIL", "cv2", "yt_dlp", "streamlink", "chat_downloader"):
    try: importlib.import_module(m); print("  ok ", m)
    except Exception as e: ok = False; print("  FAIL", m, e)
try: importlib.import_module("mlx_whisper"); print("  ok  mlx_whisper")
except Exception:
    try: importlib.import_module("faster_whisper"); print("  ok  faster_whisper")
    except Exception as e: ok = False; print("  FAIL whisper", e)
for b in ("ffmpeg", "ffprobe"):
    print("  ok " if shutil.which(b) else "  FAIL", b); ok &= bool(shutil.which(b))
import py_compile
for f in ("er_clip.py", "er_live.py", "er_edited.py", "er_cache.py", "er_trends.py", "er_twitch.py"):
    py_compile.compile(f, doraise=True)
print("  ok  scripts compile")
sys.exit(0 if ok else 1)
PY

say "Done. Start the Studio with:  ./run.sh   (opens http://localhost:8765)"
echo "First transcription downloads the Whisper model once (~1.6 GB)."
