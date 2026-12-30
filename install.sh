#!/bin/sh
# Guided install and update of Jellyfin Torrent Manager. Run it from the folder of the app:
#
#     ./install.sh
#
# The app gets its own folder, with the program, config.toml and the data. This source folder is
# only read, so you can delete it afterwards or keep it for the next update.

set -eu

NAME=jellyfin-torrent-manager
UNIT="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$NAME.service"
SOURCE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)

INSTALL=        # the folder of the installed app
CONFIG=         # its config.toml
STOPPED=no      # whether we stopped a service that has to be started again
SWAPPING=no     # whether the program in $INSTALL is being replaced
TEMP=

# Questions

say() { printf '%s\n' "$*"; }
title() { printf '\n== %s ==\n' "$*"; }
die() {
    printf '\nError: %s\n' "$*" >&2
    exit 1
}

# ask <question> [default]: the reply is in $ANSWER
ask() {
    if [ -n "${2:-}" ]; then
        printf '%s [%s]: ' "$1" "$2"
    else
        printf '%s: ' "$1"
    fi
    IFS= read -r ANSWER || die "No answer, so nothing more was done."
    ANSWER=${ANSWER:-${2:-}}
}

# yes <question> <y or n>: succeeds if the reply is yes
yes() {
    while :; do
        if [ "$2" = y ]; then printf '%s [Y/n]: ' "$1"; else printf '%s [y/N]: ' "$1"; fi
        IFS= read -r ANSWER || die "No answer, so nothing more was done."
        case ${ANSWER:-$2} in
            [Yy] | [Yy][Ee][Ss]) return 0 ;;
            [Nn] | [Nn][Oo]) return 1 ;;
        esac
        say "  Please answer y or n."
    done
}

# ask_number <question> <default> <lowest> <highest>
ask_number() {
    while :; do
        ask "$1" "$2"
        case $ANSWER in
            *[!0-9]* | ??????????* | 0?*) ;;
            *) if [ "$ANSWER" -ge "$3" ] && [ "$ANSWER" -le "$4" ]; then return; fi ;;
        esac
        say "  Please enter a number from $3 to $4."
    done
}

# ask_path <question> [default]: makes ~ and relative paths absolute
ask_path() {
    while :; do
        ask "$1" "${2:-}"
        # shellcheck disable=SC2088  # the ~ is what the user typed
        case $ANSWER in
            '') say "  Please enter a folder."; continue ;;
            '~') ANSWER=$HOME ;;
            '~/'*) ANSWER=$HOME/${ANSWER#'~/'} ;;
            /*) ;;
            *) ANSWER=$PWD/$ANSWER ;;
        esac
        if [ "$ANSWER" != / ]; then ANSWER=${ANSWER%/}; fi
        return
    done
}

# ask_folder <question> [default]: the folder exists and can be written to
ask_folder() {
    while :; do
        ask_path "$1" "${2:-}"
        folder=$ANSWER
        if [ ! -d "$folder" ]; then
            # Elsewhere a missing folder often means that a disk is not mounted.
            case $folder in "$HOME"/*) create=y ;; *) create=n ;; esac
            say "  $folder does not exist. If it is on another disk, check that it is mounted."
            yes "  Create it?" $create || continue
            mkdir -p -- "$folder" || continue
        fi
        if [ -w "$folder" ] && [ -x "$folder" ]; then
            ANSWER=$folder
            return
        fi
        say "  $(id -un) cannot write to $folder. Change its permissions or choose another one."
    done
}

toml() { printf '"%s"' "$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g')"; }
port_used() { ss -Hltn "sport = :$1" 2>/dev/null | grep -q .; }

# Service

has_systemd() {
    command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1
}
property() { systemctl --user show -p "$1" --value "$NAME"; }
has_service() { has_systemd && [ "$(property LoadState)" = loaded ]; }

stop_service() {
    if ! has_service; then return; fi
    case $(property ActiveState) in
        active | activating | reloading)
            say "Stopping the service. It saves its progress first."
            systemctl --user stop "$NAME" || die "The service could not be stopped."
            STOPPED=yes
            ;;
    esac
}

# Starts the service and succeeds once the page answers.
start_service() {
    if web_answers; then
        say "Another program already uses port $PORT."
        return 1
    fi
    systemctl --user reset-failed "$NAME" 2>/dev/null || :
    systemctl --user start "$NAME" || return 1
    printf 'Waiting for the app'
    tries=0
    while [ $tries -lt 30 ]; do
        sleep 1
        printf .
        if web_answers && [ "$(property ActiveState)" = active ]; then
            say " it is running."
            STOPPED=no
            return 0
        fi
        # It ended and systemd is waiting to try again, which will not help.
        case $(property SubState) in auto-restart* | failed | dead) break ;; esac
        tries=$((tries + 1))
    done
    say " it did not start. The last lines of its log:"
    journalctl --user -u "$NAME" -n 15 --no-pager -o cat 2>/dev/null || :
    return 1
}

write_unit() {
    mkdir -p -- "$(dirname -- "$UNIT")"
    cat >"$UNIT" <<END
[Unit]
Description=Jellyfin Torrent Manager

[Service]
WorkingDirectory=$INSTALL
ExecStart="$INSTALL/.venv/bin/$NAME"
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
END
    systemctl --user daemon-reload
    systemctl --user enable "$NAME"
}

# Program

find_uv() {
    PATH=$PATH:${XDG_BIN_HOME:-$HOME/.local/bin}:$HOME/.cargo/bin
    export PATH
    command -v uv >/dev/null 2>&1
}

require_uv() {
    if find_uv; then return; fi
    say "This needs uv, which downloads Python and the libraries: https://docs.astral.sh/uv/"
    yes "Download and install uv for $(id -un)?" y || die "Install uv yourself and start again."
    TEMP=$(mktemp)
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh -o "$TEMP" || die "uv could not be downloaded."
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$TEMP" https://astral.sh/uv/install.sh || die "uv could not be downloaded."
    else
        die "Downloading uv needs curl or wget. Install one of them and start again."
    fi
    sh "$TEMP" </dev/null || die "uv could not be installed."
    find_uv || die "uv was installed but cannot be found. Open a new terminal and start again."
}

# Prepares the new version next to the old one, which can keep running meanwhile.
build() {
    say "Preparing the program. The first time this downloads Python and the libraries."
    rm -rf -- "$INSTALL/.venv.new"
    (
        cd -- "$SOURCE"
        unset VIRTUAL_ENV
        # Relocatable, because the folder gets its real name later.
        uv venv --quiet --relocatable "$INSTALL/.venv.new" &&
            # Without --reinstall-package uv can use an older build of the same version number.
            UV_PROJECT_ENVIRONMENT="$INSTALL/.venv.new" uv sync --quiet --frozen --no-dev \
                --no-editable --reinstall-package "$NAME"
    ) || die "The program could not be prepared. Nothing was replaced."
}

# Lets the new version read the config. Sets $HOST, $PORT and $DATA.
check_config() {
    settings=$("$INSTALL/.venv.new/bin/python" -I - "$CONFIG" <<'END'
import sys
from pathlib import Path
from jellyfin_torrent_manager.config import ConfigError, load_config

try:
    config = load_config(Path(sys.argv[1]))
except ConfigError as error:
    sys.exit(str(error))
print(config.host, config.port, config.data_dir, sep="\n")
END
    ) || die "The new version cannot use these settings. The program was not replaced."
    HOST=$(printf '%s\n' "$settings" | sed -n 1p)
    PORT=$(printf '%s\n' "$settings" | sed -n 2p)
    DATA=$(printf '%s\n' "$settings" | sed -n 3p)
}

python() { "$INSTALL/.venv/bin/python" -I - "$@"; }

web_answers() {
    python "$HOST" "$PORT" <<'END'
import socket, sys

host = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}.get(sys.argv[1], sys.argv[1])
try:
    socket.create_connection((host, int(sys.argv[2])), timeout=2).close()
except OSError:
    sys.exit(1)
END
}

# The app holds a lock on this file for as long as it runs.
app_runs() {
    [ -e "$DATA/app.lock" ] || return 1
    "$INSTALL/.venv.new/bin/python" -I - "$DATA/app.lock" <<'END'
import fcntl, sys

with open(sys.argv[1], "a") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
sys.exit(1)
END
}

# Puts the new version in place and keeps the old one as .venv.old
swap() {
    stop_service
    if app_runs; then
        die "The app is still running outside the service. Close it and start again."
    fi
    rm -rf -- "$INSTALL/.venv.old"
    SWAPPING=yes
    if [ -e "$INSTALL/.venv" ]; then mv -- "$INSTALL/.venv" "$INSTALL/.venv.old"; fi
    mv -- "$INSTALL/.venv.new" "$INSTALL/.venv"
    SWAPPING=no
}

as_root() {
    if [ "$(id -u)" = 0 ]; then "$@"; else sudo "$@"; fi
}

install_ffmpeg() {
    if command -v apt-get >/dev/null 2>&1; then
        as_root apt-get install -y ffmpeg ||
            { as_root apt-get update && as_root apt-get install -y ffmpeg; }
    elif command -v dnf >/dev/null 2>&1; then
        as_root dnf install -y ffmpeg-free
    elif command -v pacman >/dev/null 2>&1; then
        as_root pacman -S --needed --noconfirm ffmpeg
    elif command -v zypper >/dev/null 2>&1; then
        as_root zypper --non-interactive install ffmpeg
    elif command -v apk >/dev/null 2>&1; then
        as_root apk add ffmpeg
    else
        return 1
    fi </dev/null
}

# Only translating needs it, so the app is installed either way.
offer_ffmpeg() {
    if command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1; then return; fi
    say
    say "Translating subtitles needs ffmpeg, which is not installed. Everything else works without."
    if yes "Install ffmpeg? (may ask for your password)" y; then
        install_ffmpeg || say "ffmpeg could not be installed. Install it yourself to translate subtitles."
    fi
}

version() {
    "$1/bin/python" -I -c \
        "from importlib.metadata import version; print(version('$NAME'))" 2>/dev/null || echo unknown
}

# Also runs after Ctrl-C and after an error: whatever was running before runs again.
clean_up() {
    status=$?
    trap - EXIT
    trap '' INT TERM HUP
    if [ -n "$TEMP" ]; then rm -f -- "$TEMP"; fi
    if [ -n "$INSTALL" ]; then
        if [ $SWAPPING = yes ] && [ ! -e "$INSTALL/.venv" ] && [ -e "$INSTALL/.venv.old" ]; then
            mv -- "$INSTALL/.venv.old" "$INSTALL/.venv"
        fi
        rm -rf -- "$INSTALL/.venv.new"
    fi
    if [ $STOPPED = yes ]; then
        say "Starting the service again."
        systemctl --user start "$NAME" || :
    fi
    exit $status
}

# Fresh install

ask_settings() {
    title "Settings"
    say "Press Enter to take the value in [brackets]. You can change all of this later in"
    say "$CONFIG"
    say
    ask_folder "Folder for the downloads, best on a local disk" "$HOME/Downloads/torrents"
    download_dir=$ANSWER

    say
    say "Address of the page: 0.0.0.0 = your whole network, 127.0.0.1 = only this computer."
    say "There is no login: everyone who can open the page can use it."
    ask "Address" 0.0.0.0
    host=$ANSWER
    while :; do
        ask_number "Port of the page" 8090 1 65535
        port=$ANSWER
        port_used "$port" || break
        yes "  A program already uses port $port. Take it anyway?" n && break
    done
    say
    say "Only if you use an https proxy that does not pass on the Host header: the address of"
    say "the page, such as https://torrents.example.com. Otherwise leave this empty."
    ask "Address behind the proxy"
    origins=
    if [ -n "$ANSWER" ]; then origins=$(toml "$ANSWER"); fi

    say
    ask_number "Port where other peers can connect to" 6881 0 65535
    torrent_port=$ANSWER
    if yes "Ask the router to open that port (UPnP)? It helps seeding" y; then
        upnp=true
    else
        upnp=false
    fi
    if yes "Also find peers without a tracker? Many magnet links need it" y; then
        peer_discovery=true
    else
        peer_discovery=false
    fi
    ask_number "Upload limit in kB per second, 0 = no limit" 0 0 999999999
    max_upload_kb=$ANSWER

    say
    say "Destinations are the folders you can move or copy finished downloads to, such as your"
    say "Jellyfin libraries. On a mounted disk, use a folder inside it and not the mount point."
    destinations=
    names='
'
    suggestion=Movies
    while yes "Add a destination?" "$([ -n "$suggestion" ] && echo y || echo n)"; do
        while :; do
            ask "  Name in the page" "$suggestion"
            name=$ANSWER
            case $names in
                *"
$name
"*) say "  There already is a destination with that name." ;;
                *) if [ -n "$name" ]; then break; fi ;;
            esac
        done
        ask_folder "  Folder"
        folder=$ANSWER
        kind=
        say "  Series are sorted into Show/Season 01, without the episodes you already have."
        if yes "  Is this a folder for series?" "$([ "$name" = "TV Shows" ] && echo y || echo n)"; then
            kind='
type = "series"'
        fi
        names="$names$name
"
        destinations="$destinations
[[destinations]]
name = $(toml "$name")
path = $(toml "$folder")$kind
"
        case $suggestion in Movies) suggestion="TV Shows" ;; *) suggestion= ;; esac
    done
}

write_config() {
    if [ -e "$CONFIG" ]; then
        backup="$CONFIG.$(date +%Y%m%d-%H%M%S).bak"
        cp -p -- "$CONFIG" "$backup"
        say "The old settings are kept in $backup"
    fi
    cat >"$CONFIG" <<END
# Settings of Jellyfin Torrent Manager. Restart the app after changing them.
# Relative paths count from the folder this file is in.

# Where the page is served: 0.0.0.0 = your whole network, 127.0.0.1 = only this computer.
host = $(toml "$host")
port = $port

# Torrents are downloaded here. The folder must exist, and is best on a local disk.
# If you change it later, move the files of unfinished torrents along.
download_dir = $(toml "$download_dir")

# The database and the log.
data_dir = "data"

torrent_port = $torrent_port  # where other peers can connect to
upnp = $upnp  # ask the router to open that port, which helps seeding
peer_discovery = $peer_discovery  # also find peers without a tracker; many magnet links need it
max_upload_kb = $max_upload_kb  # kB per second for all torrents together, 0 = no limit
allowed_origins = [$origins]  # see "Behind an https proxy" in the README

# The folders you can choose in the page. They must exist and are never created, so nothing
# ends up on the wrong disk when one is not mounted. For the same reason, use a folder inside
# a mounted disk and not the mount point itself.
#
# type = "series" sorts episodes into "Show/Season 01" folders and skips the ones you already
# have. Without it, a download keeps its own name and folder.
$destinations
END
}

fresh_install() {
    folder=${XDG_DATA_HOME:-$HOME/.local/share}/$NAME
    replaces_service=no
    if has_service; then
        folder=$(property WorkingDirectory)
        say
        say "The service is already installed, in $folder"
        yes "Replace it? Choose no to go back and update instead" n || die "Nothing was changed."
        replaces_service=yes
    fi

    title "Where"
    while :; do
        ask_path "Folder for the app, its settings and its data" "$folder"
        case $ANSWER in
            # These have a meaning in the file of the service.
            *[\"\\%\$]*) say "  Please choose a folder without \" \\ % or \$ in its name." ;;
            *) break ;;
        esac
    done
    mkdir -p -- "$ANSWER" || die "$ANSWER could not be created."
    INSTALL=$(CDPATH='' cd -- "$ANSWER" && pwd -P)
    CONFIG=$INSTALL/config.toml

    new_config=yes
    # The config.toml that comes with the app is only an example.
    if [ -e "$CONFIG" ] && ! grep -q '"/path/to/' "$CONFIG"; then
        if yes "There already are settings in this folder. Keep them?" y; then new_config=no; fi
    fi
    if [ $new_config = yes ]; then ask_settings; fi

    title "Service"
    service=no
    linger=no
    if ! has_systemd; then
        say "There is no systemd for $(id -un) here, so you will have to start the app yourself."
    elif [ $replaces_service = yes ]; then
        say "The service will be replaced."
        service=yes
    elif yes "Set up a service, so the app runs in the background and restarts after a crash?" y; then
        service=yes
    fi
    if [ $service = yes ] && [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != yes ] &&
        yes "Start it with the computer, also when $(id -un) is not logged in? (may ask for your password)" y; then
        linger=yes
    fi

    title "Ready"
    say "App:       $INSTALL"
    if [ $new_config = yes ]; then
        say "Downloads: $download_dir"
        say "Page:      $host, port $port"
        printf '%s' "$destinations" | sed -n 's/^path = "\(.*\)"$/Move to:   \1/p'
    else
        say "Settings:  $CONFIG (kept)"
    fi
    say "Service:   $service"
    yes "Install?" y || die "Nothing was installed."

    title "Installing"
    require_uv
    build
    if [ $new_config = yes ]; then write_config; fi
    check_config
    swap
    rm -rf -- "$INSTALL/.venv.old"
    if [ $service = yes ]; then
        write_unit
        if [ $linger = yes ]; then
            loginctl enable-linger "$(id -un)" 2>/dev/null ||
                sudo loginctl enable-linger "$(id -un)" ||
                say "That failed. Until you run this, it only runs while you are logged in:" \
                    "sudo loginctl enable-linger $(id -un)"
        fi
        STOPPED=no  # started below
        start_service || die "Everything is installed, but the app does not run yet. Correct
$CONFIG
and then run: systemctl --user restart $NAME"
    fi

    title "Done"
    if [ $service = no ]; then
        say "Start the app with:"
        say "  cd '$INSTALL' && .venv/bin/$NAME"
    fi
    address=$HOST
    case $HOST in
        0.0.0.0 | ::)
            address=$(hostname -I 2>/dev/null | cut -d ' ' -f 1) || :
            address=${address:-"<address of this computer>"}
            ;;
    esac
    say "Page:     http://$address:$PORT"
    say "Settings: $CONFIG"
    if [ $service = yes ]; then
        say "Restart:  systemctl --user restart $NAME"
        say "Log:      journalctl --user -u $NAME -f"
    fi
}

# Update

update() {
    title "Update"
    if has_service; then
        INSTALL=$(property WorkingDirectory)
        command=$(property ExecStart)
        case $command in
            *"path=$INSTALL/.venv/bin/$NAME ;"*) ;;
            *) INSTALL=; die "The service does not start the app from .venv in its own folder, so this
script cannot update it. See: systemctl --user cat $NAME" ;;
        esac
        say "The service is in $INSTALL"
    else
        say "There is no service for $(id -un)."
        ask_path "Folder where the app is installed" "${XDG_DATA_HOME:-$HOME/.local/share}/$NAME"
        [ -x "$ANSWER/.venv/bin/$NAME" ] || die "The app is not installed in $ANSWER"
        INSTALL=$ANSWER
        command=
    fi
    CONFIG=$(printf '%s\n' "$command" | sed -n 's/.* --config[= ]\([^ ;]*\).*/\1/p')
    case $CONFIG in
        '') CONFIG=$INSTALL/config.toml ;;
        /*) ;;
        *) CONFIG=$INSTALL/$CONFIG ;;
    esac

    new=$(sed -n 's/^version = "\(.*\)"/\1/p' "$SOURCE/pyproject.toml")
    say "Installed: $(version "$INSTALL/.venv")"
    say "New:       $new, from $SOURCE"
    say "Your settings and the list of torrents stay as they are."
    yes "Update?" y || die "Nothing was changed."

    require_uv
    build
    check_config
    swap
    if [ $STOPPED = no ]; then
        rm -rf -- "$INSTALL/.venv.old"
        title "Done"
        say "Updated to $new. The app was not running, so it was not started."
        return
    fi
    if ! start_service; then
        say "Going back to the version from before."
        systemctl --user stop "$NAME" || :
        rm -rf -- "$INSTALL/.venv"
        mv -- "$INSTALL/.venv.old" "$INSTALL/.venv"
        die "The new version did not start, so the old one was put back."
    fi
    rm -rf -- "$INSTALL/.venv.old"
    title "Done"
    say "Updated to $new, and the service is running."
}

# Start

[ "$(uname -s)" = Linux ] || die "This app only runs on Linux."
[ -f "$SOURCE/pyproject.toml" ] && [ -f "$SOURCE/uv.lock" ] ||
    die "install.sh has to stay in the folder of the app."
if [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ]; then
    die "Run this without sudo, as the user that should own the downloads."
fi
# Missing after su and in some containers, and systemctl --user needs it.
if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$(id -u)" ]; then
    XDG_RUNTIME_DIR=/run/user/$(id -u)
    export XDG_RUNTIME_DIR
fi

trap clean_up EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

say "Jellyfin Torrent Manager"
say
say "  1) Fresh install"
say "  2) Update the installed app to the version in this folder"
choice=1
if has_service; then choice=2; fi
ask_number "What do you want to do?" $choice 1 2
case $ANSWER in
    1) fresh_install ;;
    2) update ;;
esac
offer_ffmpeg
