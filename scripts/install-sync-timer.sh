#!/usr/bin/env bash
# Install the systemd user timer that runs `social-archive.py sync` hourly.
set -euo pipefail

NAME=chat-archive-sync
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"

usage() {
    cat >&2 <<USAGE
Usage: $0 <config-path>               install and start the timer
       $0 --dest <dir> <config-path>  only write the unit files into <dir>
       $0 --uninstall                 stop the timer and remove the units
USAGE
    exit 2
}

die() {
    echo "Error: $1" >&2
    exit 1
}

if [[ "${1:-}" == "--uninstall" ]]; then
    [[ $# -eq 1 ]] || usage
    # A timer that was never installed is not an error.
    systemctl --user disable --now "$NAME.timer" || true
    rm -f "$UNIT_DIR/$NAME.service" "$UNIT_DIR/$NAME.timer"
    systemctl --user daemon-reload
    echo "Removed $NAME.timer"
    exit 0
fi

dest=""
if [[ "${1:-}" == "--dest" ]]; then
    [[ $# -ge 2 ]] || usage
    dest="$2"
    shift 2
fi
[[ $# -eq 1 && "$1" != -* ]] || usage

PYTHON="$REPO/venv/bin/python"
[[ -x "$PYTHON" ]] || die "$PYTHON not found; create the venv first (see README.md)"
[[ -f "$1" ]] || die "config file not found: $1"
CONFIG="$(realpath -s -- "$1")"

for path in "$REPO" "$CONFIG"; do
    case "$path" in
        *[\"\\\$]* | *$'\n'*) die "path has a character that a unit file cannot hold: $path" ;;
    esac
done

# % starts a specifier in a unit file.
repo=${REPO//%/%%}
python=${PYTHON//%/%%}
config=${CONFIG//%/%%}
unit="$(<"$REPO/systemd/$NAME.service.in")"
unit=${unit//@REPO@/"$repo"}
unit=${unit//@PYTHON@/"$python"}
unit=${unit//@CONFIG@/"$config"}

target="${dest:-$UNIT_DIR}"
mkdir -p "$target"
printf '%s\n' "$unit" > "$target/$NAME.service"
cp "$REPO/systemd/$NAME.timer" "$target/$NAME.timer"

if [[ -n "$dest" ]]; then
    echo "Wrote $NAME.service and $NAME.timer to $dest"
    exit 0
fi

systemctl --user daemon-reload
systemctl --user enable --now "$NAME.timer"
echo "Installed $NAME.timer; see: systemctl --user list-timers $NAME.timer"
