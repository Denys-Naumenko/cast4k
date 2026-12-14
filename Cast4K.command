#!/bin/bash
# Подвійний клік у Finder → запускає Cast4K і відкриває його в браузері.
set -e
cd "$(dirname "$0")"

if ! command -v ffmpeg >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    echo "Встановлюю ffmpeg (один раз)…"
    brew install ffmpeg
  else
    echo "⚠️  Потрібен ffmpeg для MKV. Встанови Homebrew (https://brew.sh), потім: brew install ffmpeg"
  fi
fi

if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo "Перший запуск: готую оточення…"
  # pychromecast потребує Python 3.11+, а системний на macOS — 3.9
  PY=""
  for c in python3.13 python3.12 python3.14 python3.11 /opt/homebrew/bin/python3 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then PY="$c"; break; fi
  done
  if [ -z "$PY" ]; then
    echo "⚠️  Потрібен Python 3.11+. Встанови: brew install python"; read -r -p "Enter щоб закрити…"; exit 1
  fi
  rm -rf .venv
  "$PY" -m venv .venv
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt
fi

if [ -x .venv/bin/python ] && ! .venv/bin/python -c "import segno, pychromecast, androidtvremote2, haphilipsjs" 2>/dev/null; then
  .venv/bin/pip install -q -r requirements.txt
fi

# caffeinate: Mac не засинає, поки йде фільм
exec caffeinate -i .venv/bin/python -m cast4k "$@"
