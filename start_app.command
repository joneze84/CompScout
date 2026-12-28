#!/bin/bash
# CompScout launcher for Mac. Double-click to start.
cd "$(dirname "$0")" || exit 1

# The data folder is chosen on the app's Settings page and kept in data_folder.txt.
FOLDER=""
[ -f data_folder.txt ] && IFS= read -r FOLDER < data_folder.txt
case "$FOLDER" in /*) ;; *) FOLDER="" ;; esac
[ -n "$COMPSCOUT_HOME" ] && export COMPSCOUT_FIXED=1
export COMPSCOUT_HOME="${COMPSCOUT_HOME:-${FOLDER:-$HOME/.compscout}}"
export PLAYWRIGHT_BROWSERS_PATH="$COMPSCOUT_HOME/browsers"
export PYTHONUTF8=1
VENV="$COMPSCOUT_HOME/venv"
VPY="$VENV/bin/python"
if ! mkdir -p "$COMPSCOUT_HOME"; then
    echo "The data folder $COMPSCOUT_HOME could not be opened."
    echo "If it is on a drive that is unplugged, connect the drive and try again."
    echo "To go back to the standard folder, delete data_folder.txt from this folder."
    read -r -p "Press Return to close. "
    exit 1
fi

fail() {
    echo
    echo "CompScout could not start. The messages above say why."
    echo "Check your internet connection, then double-click this file to try again."
    read -r -p "Press Return to close. "
    exit 1
}

if [ -e "$VENV" ] && ! "$VPY" -c "import sys" >/dev/null 2>&1; then
    echo "The app's Python setup is damaged, so it will be rebuilt."
    rm -rf "$VENV"
fi

if [ ! -x "$VPY" ]; then
    PY=""
    for candidate in python3.13 python3.12 python3.11 python3.10 python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
        if "$candidate" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
            PY="$candidate"
            break
        fi
    done
    if [ -z "$PY" ]; then
        echo "CompScout needs Python 3.10 or newer. The download page is opening now."
        echo "Install it, then double-click this file again."
        open "https://www.python.org/downloads/macos/"
        read -r -p "Press Return to close. "
        exit 1
    fi
    echo "Setting up CompScout. This happens once and takes a few minutes."
    "$PY" -m venv "$VENV" || fail
fi

if ! cmp -s requirements.txt "$VENV/installed.txt" || [ ! -d "$PLAYWRIGHT_BROWSERS_PATH" ]; then
    echo "Installing packages..."
    "$VPY" -m pip install --disable-pip-version-check --no-cache-dir --quiet --upgrade -r requirements.txt || fail
    echo "Installing the background browser..."
    "$VPY" -m playwright install chromium || fail
    cp requirements.txt "$VENV/installed.txt"
fi

if curl -fs --max-time 2 http://127.0.0.1:8765/_stcore/health >/dev/null 2>&1; then
    echo "CompScout is already running. Opening it in your browser."
    open "http://localhost:8765"
    exit 0
fi

"$VPY" database.py || fail

echo
echo "CompScout is starting at http://localhost:8765"
echo "Keep this window open while you use it. Close it to stop."
echo
"$VPY" -m streamlit run app.py || fail
