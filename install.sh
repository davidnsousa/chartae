#!/usr/bin/env bash
# install.sh - chartae installer (from the deskapp2 install_template.sh).
#
#   ./install.sh               install, or update an existing install
#   ./install.sh --uninstall   remove chartae completely, -R for short
#   ./install.sh --help        show usage
#
# Installs the shared copy at /opt/chartae (needs sudo, since it's a
# system directory shared by all users):
#
#   /opt/chartae/chartae      the launcher (from launcher.sh):
#                             /usr/local/bin/chartae and the app-menu entry
#                             point here; it only starts the app
#   /opt/chartae/install.sh   a copy of this script, so
#                             'chartae --uninstall' works once the source
#                             folder is gone
#   /opt/chartae/.venv        Python venv, kept across updates
#
# Each user's own library (copies of PDFs they've opened) lives separately,
# in the data folder they chose on first run (see ~/.config/chartae/config.json),
# not under /opt.

set -euo pipefail

COMMAND_NAME="chartae"
INSTALL_DIR="/opt/chartae"
LAUNCHER="$INSTALL_DIR/$COMMAND_NAME"
APP_FILE="main.py"
REQ_FILE="requirements.txt"
STATIC_DIR="static"
DESKTOP_FILE="/usr/local/share/applications/$COMMAND_NAME.desktop"
# yes: systemd listens on PORT for every user and starts the app on the
# first visit (it stops itself again once the last tab is closed), so a
# bookmark or a tab restored after a reboot just works and nothing runs
# while it isn't used; no: it only starts from the menu or the command
SOCKET_ACTIVATION=yes
PORT="8242"   # keep in sync with PORT in launcher.sh
UNIT_DIR="/usr/local/lib/systemd/user"
SOCKET_UNIT="$COMMAND_NAME.socket"
SERVICE_UNIT="$COMMAND_NAME.service"
# pacman packages the app needs besides Python itself
SYSTEM_PKGS=(python)
# nice to have: installed if missing, but the app works without them
# (inter-font: the typeface of Settings -> Style -> Modern; hunspell: the
# spell checker the writing editor uses)
OPTIONAL_PKGS=(inter-font hunspell)
# spelling dictionaries installed when the language has none yet:
# English from the Arch repos...
EN_DICT_PKG="hunspell-en_gb"
# ...and European Portuguese with the pre-1990-agreement spelling, which
# Arch only has in the AUR (and that package needs qt6-webengine just to
# build), so it comes straight from its upstream, the same source the AUR
# package uses, into the directory hunspell searches for local additions
PT_DICT_NAME="pt_PT-preao"
PT_DICT_URL="https://natura.di.uminho.pt/download/sources/Dictionaries/hunspell/LATEST/hunspell-pt_PT-preao-latest.tar.gz"
LOCAL_DICT_DIR="/usr/local/share/hunspell"
DICT_DIRS=("$HOME/.local/share/hunspell" "$LOCAL_DICT_DIR" /usr/share/hunspell /usr/share/myspell/dicts)

GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[1;33m'; NC='\033[0m'

info()  { echo -e "${GREEN}[*]${NC} $1"; }
warn()  { echo -e "${YELLOW}[!]${NC} $1"; }
error() { echo -e "${RED}[x]${NC} $1"; }

confirm() {
    local reply
    read -r -p "$1 [y/n]: " reply
    case "$reply" in
        y|Y|yes|Yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

usage() {
    cat <<'EOF'
install.sh - install, update or remove chartae

usage:
  ./install.sh                  install chartae, or update an existing install
                                (needs sudo, since it installs/updates the
                                shared copy at /opt/chartae)
  ./install.sh --uninstall, -R  remove chartae completely (app dir + symlink +
                                app-menu entry); same as 'chartae --uninstall'
  ./install.sh --help           show this help

once installed, see 'chartae --help' for how to use it.
EOF
}

server_pids() {
    # chartae servers this user is running from the installed copy
    pgrep -u "$(id -u)" -f "^$INSTALL_DIR/.venv/bin/python $INSTALL_DIR/$APP_FILE" || true
}

stop_running() {
    # Stop this user's running chartae, so it doesn't keep serving the old
    # code (or hold files under $INSTALL_DIR) during an update or uninstall.
    # Prints the launcher arguments to start it again the same way (e.g.
    # "--port 9000", read from the process's CHARTAE_PORT), or "-" for the
    # defaults; prints nothing if it wasn't running.
    local pids pid port i
    pids="$(server_pids)"
    [ -z "$pids" ] && return
    pid="${pids%%$'\n'*}"
    port="$(tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null | sed -n 's/^CHARTAE_PORT=//p' || true)"
    warn "Stopping the running chartae server (open chartae tabs reconnect once it's back)." >&2
    # shellcheck disable=SC2086
    kill $pids 2>/dev/null || true
    for i in $(seq 50); do
        [ -z "$(server_pids)" ] && break
        sleep 0.1
    done
    pids="$(server_pids)"
    # shellcheck disable=SC2086
    [ -n "$pids" ] && kill -9 $pids 2>/dev/null || true
    if [ -n "$port" ]; then echo "--port $port"; else echo "-"; fi
}

have_user_systemd() {
    command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]
}

stop_socket() {
    # Stop this user's listening socket (and the server it started), so
    # nothing starts chartae while its files are being replaced or removed
    have_user_systemd || return 0
    systemctl --user stop "$SOCKET_UNIT" "$SERVICE_UNIT" >/dev/null 2>&1 || true
}

install_socket_units() {
    # systemd user units shared by all users: the socket listens on PORT
    # from login on (costs no memory), and the first connection starts the
    # service, which serves that request and every later one until the last
    # tab is closed - then the server exits and the socket waits again
    if [ "$SOCKET_ACTIVATION" != yes ] || ! have_user_systemd; then
        remove_socket_units quiet
        return 0
    fi
    sudo mkdir -p "$UNIT_DIR"
    sudo tee "$UNIT_DIR/$SOCKET_UNIT" >/dev/null <<EOF
[Unit]
Description=$COMMAND_NAME - starts it on the first visit to http://127.0.0.1:$PORT

[Socket]
ListenStream=127.0.0.1:$PORT

[Install]
WantedBy=sockets.target
EOF
    sudo tee "$UNIT_DIR/$SERVICE_UNIT" >/dev/null <<EOF
[Unit]
Description=$COMMAND_NAME (started on demand by $SOCKET_UNIT)
Requires=$SOCKET_UNIT
After=$SOCKET_UNIT

[Service]
Type=simple
Environment=CHARTAE_PORT=$PORT
ExecStart=$INSTALL_DIR/.venv/bin/python $INSTALL_DIR/$APP_FILE
# it exits by itself once no tab is open; the socket starts it again
Restart=no
EOF
    sudo chmod 644 "$UNIT_DIR/$SOCKET_UNIT" "$UNIT_DIR/$SERVICE_UNIT"
    # enabled for every user from their next login on...
    sudo systemctl --global enable "$SOCKET_UNIT" >/dev/null 2>&1 \
        || warn "Couldn't enable $SOCKET_UNIT for every user - others can run 'systemctl --user enable --now $SOCKET_UNIT'"
    # ...and for this user right away
    systemctl --user daemon-reload
    if systemctl --user start "$SOCKET_UNIT"; then
        info "Starts on demand: opening http://127.0.0.1:$PORT starts $COMMAND_NAME ($UNIT_DIR/$SOCKET_UNIT)"
    else
        warn "Couldn't listen on port $PORT (something else is using it?) - start $COMMAND_NAME from the app menu instead."
    fi
}

remove_socket_units() {
    [ -f "$UNIT_DIR/$SOCKET_UNIT" ] || [ -f "$UNIT_DIR/$SERVICE_UNIT" ] || return 0
    stop_socket
    sudo systemctl --global disable "$SOCKET_UNIT" >/dev/null 2>&1 || true
    sudo rm -f "${UNIT_DIR:?}/${SOCKET_UNIT:?}" "${UNIT_DIR:?}/${SERVICE_UNIT:?}"
    if have_user_systemd; then systemctl --user daemon-reload || true; fi
    [ "${1:-}" = quiet ] || info "Removed the systemd units from $UNIT_DIR"
}

uninstall() {
    local symlink_path="/usr/local/bin/$COMMAND_NAME"

    warn "This will remove:"
    [ -d "$INSTALL_DIR" ]  && echo "    $INSTALL_DIR (app + venv, needs sudo - system directory)"
    [ -L "$symlink_path" ] && echo "    $symlink_path (symlink, needs sudo)"
    [ -f "$DESKTOP_FILE" ] && echo "    $DESKTOP_FILE (app-menu entry, needs sudo)"
    [ -f "$UNIT_DIR/$SOCKET_UNIT" ] && echo "    $UNIT_DIR/$SOCKET_UNIT and $SERVICE_UNIT (start on demand, needs sudo)"
    if [ ! -d "$INSTALL_DIR" ] && [ ! -L "$symlink_path" ] && [ ! -f "$DESKTOP_FILE" ] && [ ! -f "$UNIT_DIR/$SOCKET_UNIT" ]; then
        info "Nothing to remove - $COMMAND_NAME is not installed."
        exit 0
    fi
    warn "Your PDFs and your Chartae library copies are never touched by this uninstall (they live in the data folder you chose on first run, not under $INSTALL_DIR)."
    if ! confirm "Remove $COMMAND_NAME completely?"; then
        error "Aborted."
        exit 1
    fi

    remove_socket_units
    stop_running >/dev/null

    if [ -L "$symlink_path" ]; then
        local target
        target="$(readlink -f "$symlink_path" 2>/dev/null || true)"
        if [ "$target" = "$LAUNCHER" ]; then
            warn "Removing $symlink_path needs sudo, since it is a system directory."
            sudo rm "$symlink_path"
            info "Removed $symlink_path"
        else
            warn "$symlink_path points elsewhere ($target) - leaving it untouched."
        fi
    fi

    if [ -f "$DESKTOP_FILE" ]; then
        sudo rm "$DESKTOP_FILE"
        command -v update-desktop-database >/dev/null 2>&1 && sudo update-desktop-database -q "$(dirname "$DESKTOP_FILE")" || true
        info "Removed $DESKTOP_FILE"
    fi

    if [ -d "$INSTALL_DIR" ]; then
        warn "Removing $INSTALL_DIR needs sudo, since it is a system directory."
        sudo rm -rf "$INSTALL_DIR" "$INSTALL_DIR.new" "$INSTALL_DIR.old"
        info "Removed $INSTALL_DIR"
    fi

    info "$COMMAND_NAME removed."
    exit 0
}

check_system_deps() {
    if ! command -v pacman >/dev/null 2>&1; then
        warn "pacman not found - make sure these (or your distro's equivalents) are installed: ${SYSTEM_PKGS[*]}"
        if command -v fc-list >/dev/null 2>&1 && ! fc-list : family | grep -qi '^inter'; then
            warn "Optional: install the Inter font for the Modern style (Settings -> Style)"
        fi
        return
    fi
    local missing=() pkg
    for pkg in "${SYSTEM_PKGS[@]}"; do
        pacman -Q "$pkg" >/dev/null 2>&1 || missing+=("$pkg")
    done
    if [ "${#missing[@]}" -gt 0 ]; then
        warn "Missing: ${missing[*]} - installing with pacman (needs sudo, since it writes to system directories)."
        sudo pacman -S --needed --noconfirm "${missing[@]}"
    fi
    info "System dependencies OK"
    local optional=()
    for pkg in "${OPTIONAL_PKGS[@]}"; do
        pacman -Q "$pkg" >/dev/null 2>&1 || optional+=("$pkg")
    done
    if [ "${#optional[@]}" -gt 0 ]; then
        info "Installing ${optional[*]} with pacman (used by the Modern style; needs sudo)"
        sudo pacman -S --needed --noconfirm "${optional[@]}" \
            || warn "Could not install ${optional[*]} - the Modern style falls back to another font"
    fi
}

have_dict() {
    # is there a dictionary whose file name matches this glob (e.g. "en_*")?
    local d f
    for d in "${DICT_DIRS[@]}"; do
        for f in "$d"/$1.dic; do
            [ -e "$f" ] && return 0
        done
    done
    return 1
}

install_dictionaries() {
    # English and pre-agreement European Portuguese for the spell checker,
    # each only when no dictionary for it is there yet. Never fatal: without
    # them the app works, the spell checker just has fewer languages.
    if ! have_dict "en_*"; then
        if command -v pacman >/dev/null 2>&1; then
            info "Installing English spelling dictionaries ($EN_DICT_PKG) with pacman (needs sudo)"
            sudo pacman -S --needed --noconfirm "$EN_DICT_PKG" \
                || warn "Could not install $EN_DICT_PKG - try 'sudo pacman -Syu $EN_DICT_PKG'"
        else
            warn "No English spelling dictionary found - install your distro's hunspell English dictionary"
        fi
    fi
    if ! have_dict "$PT_DICT_NAME"; then
        local tmp files
        tmp="$(mktemp -d)"
        info "Downloading the Portuguese (pre-agreement) spelling dictionary into $LOCAL_DICT_DIR (needs sudo)"
        if curl -fsSL --max-time 120 -o "$tmp/dict.tar.gz" "$PT_DICT_URL" \
            && mkdir "$tmp/x" && tar -xzf "$tmp/dict.tar.gz" -C "$tmp/x" --no-same-owner \
            && files="$(find "$tmp/x" -type f \( -name "$PT_DICT_NAME.aff" -o -name "$PT_DICT_NAME.dic" \))" \
            && [ "$(printf '%s\n' "$files" | grep -c .)" -eq 2 ]; then
            # shellcheck disable=SC2086
            sudo install -Dm644 $files -t "$LOCAL_DICT_DIR"
            info "Installed $LOCAL_DICT_DIR/$PT_DICT_NAME.{aff,dic}"
        else
            warn "Could not download the Portuguese dictionary - from the AUR: hunspell-pt_pt-preao"
        fi
        rm -rf "$tmp"
    fi
}

stage_files() {
    # Copy the new app files into $INSTALL_DIR.new first, so a failed copy
    # leaves the current install untouched (swap_in_staged moves it into place)
    local source_dir="$1" staged="$INSTALL_DIR.new"

    sudo rm -rf "$staged" "$INSTALL_DIR.old"   # leftovers from an interrupted run
    sudo mkdir -p "$staged"
    sudo cp "$source_dir/$APP_FILE"      "$staged/$APP_FILE"
    sudo cp "$source_dir/$REQ_FILE"      "$staged/$REQ_FILE"
    sudo cp -r "$source_dir/$STATIC_DIR" "$staged/$STATIC_DIR"
    sudo cp "$source_dir/install.sh"     "$staged/install.sh"
    sudo cp "$source_dir/launcher.sh"    "$staged/$COMMAND_NAME"
    sudo chmod +x "$staged/$COMMAND_NAME" "$staged/install.sh"
    # Readable by every user whatever the umask was when the files were copied
    sudo chmod -R a+rX "$staged"
}

swap_in_staged() {
    # Move the staged copy into place, carrying the existing .venv over so
    # already-installed Python packages are reused (see install_deps)
    local staged="$INSTALL_DIR.new"

    if [ -d "$INSTALL_DIR" ]; then
        info "Updating existing install at $INSTALL_DIR (needs sudo; your PDFs and chartae data live in your chosen data folder, never under $INSTALL_DIR)"
        [ -d "$INSTALL_DIR/.venv" ] && sudo mv "$INSTALL_DIR/.venv" "$staged/.venv"
        sudo mv "$INSTALL_DIR" "$INSTALL_DIR.old"
        sudo mv "$staged" "$INSTALL_DIR"
        sudo rm -rf "$INSTALL_DIR.old"
    else
        info "Installing to $INSTALL_DIR (needs sudo, since it's a system directory shared by all users)"
        sudo mv "$staged" "$INSTALL_DIR"
    fi
    info "Copied app files to $INSTALL_DIR"
}

manage_symlink() {
    local symlink_path="/usr/local/bin/$COMMAND_NAME"
    local target="$LAUNCHER"

    if [ -L "$symlink_path" ]; then
        local current_target
        current_target="$(readlink -f "$symlink_path" 2>/dev/null || true)"
        if [ "$current_target" = "$target" ]; then
            info "'$COMMAND_NAME' already points to installed copy - nothing to do"
            return
        fi
        warn "'$COMMAND_NAME' exists but points elsewhere ($current_target)."
        warn "Updating $symlink_path needs sudo, since it is a system directory."
        sudo ln -sf "$target" "$symlink_path"
        info "Updated: $COMMAND_NAME -> $target"
    elif [ -e "$symlink_path" ]; then
        error "$symlink_path exists and isn't a symlink this script manages - leaving it untouched."
    else
        warn "Creating $symlink_path needs sudo, since it is a system directory."
        sudo ln -s "$target" "$symlink_path"
        info "Created: $COMMAND_NAME -> $target (launch from anywhere: terminal, dmenu)"
    fi
}

install_desktop_file() {
    # App-menu entry for every user; it runs 'chartae --open' (see launcher.sh)
    sudo mkdir -p "$(dirname "$DESKTOP_FILE")"
    sudo tee "$DESKTOP_FILE" >/dev/null <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Chartae
GenericName=PDF Library
Comment=Read and organize your PDFs' highlights, notes and references
Icon=$INSTALL_DIR/static/icon.svg
Exec=$LAUNCHER --open
Terminal=false
Categories=Office;
Keywords=pdf;library;highlights;annotations;references;
StartupNotify=false
EOF
    sudo chmod 644 "$DESKTOP_FILE"
    command -v update-desktop-database >/dev/null 2>&1 && sudo update-desktop-database -q "$(dirname "$DESKTOP_FILE")" || true
    info "App-menu entry: $DESKTOP_FILE"
}

setup_venv() {
    local venv_dir="$INSTALL_DIR/.venv"
    # A venv is tied to the Python version that made it: after a pacman
    # upgrade to a new Python (e.g. 3.14 -> 3.15) its packages - pip
    # included - are no longer importable, so start over with a fresh one
    if [ -d "$venv_dir" ] && ! "$venv_dir/bin/python" -c "import pip" >/dev/null 2>&1; then
        warn "The venv at $venv_dir no longer works (Python was probably upgraded) - recreating it (needs sudo)."
        sudo rm -rf "$venv_dir"
    fi
    if [ ! -d "$venv_dir" ]; then
        info "Creating virtual environment at $venv_dir (needs sudo, since $INSTALL_DIR is a system directory)"
        sudo python3 -m venv "$venv_dir"
    fi
}

install_deps() {
    # Run pip only when requirements.txt differs from the one last installed
    # (its hash is kept in the venv), so re-runs are fast and changed or
    # newly pinned versions are still picked up
    local stamp="$INSTALL_DIR/.venv/.requirements.sha256" hash
    hash="$(sha256sum "$INSTALL_DIR/$REQ_FILE" | cut -d' ' -f1)"
    if [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$hash" ]; then
        info "Python dependencies already satisfied"
        return
    fi
    info "Installing Python dependencies from $REQ_FILE (needs sudo, since the venv lives under $INSTALL_DIR)"
    sudo "$INSTALL_DIR/.venv/bin/pip" install -q --disable-pip-version-check -r "$INSTALL_DIR/$REQ_FILE"
    echo "$hash" | sudo tee "$stamp" >/dev/null
}

save_installed_date() {
    # The date of the commit being installed, for the app's update check.
    # Nothing is saved when this copy isn't a git clone, and the check stays off.
    local source_dir="$1" state="$HOME/.local/state/$COMMAND_NAME" date
    if date="$(git -C "$source_dir" log -1 --format=%cI 2>/dev/null)" && [ -n "$date" ]; then
        mkdir -p "$state"
        echo "$date" > "$state/installed"
    fi
}

next_steps() {
    cat <<EOF

  chartae is installed. Start it from the app menu, or run
  'chartae' in a terminal. See 'chartae --help' for all options.

EOF
}

main() {
    case "${1:-}" in
        "")                     ;;
        --help|-h)              usage; exit 0 ;;
        --uninstall|-R|--R)     uninstall ;;
        *)                      error "Unknown option $1"; usage; exit 1 ;;
    esac

    local source_dir
    source_dir="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
    if [ "$source_dir" = "$INSTALL_DIR" ]; then
        error "This is the installed copy - run install.sh from the source folder to update."
        exit 1
    fi

    check_system_deps
    install_dictionaries
    stage_files "$source_dir"
    # stopped only once the new files are staged, so it's down as briefly as possible
    local restart_args
    stop_socket
    restart_args="$(stop_running)"
    swap_in_staged
    save_installed_date "$source_dir"
    manage_symlink
    install_desktop_file
    setup_venv
    install_deps
    install_socket_units
    if [ "$restart_args" = "-" ] && [ "$SOCKET_ACTIVATION" = yes ] && have_user_systemd \
        && systemctl --user is-active --quiet "$SOCKET_UNIT"; then
        # on the default port the socket starts it again as soon as an open tab reconnects
        info "Open chartae tabs reconnect to the new code by themselves"
        restart_args=""
    fi
    if [ -n "$restart_args" ]; then
        # back in the background, like the app menu starts it; open tabs reconnect
        [ "$restart_args" = "-" ] && restart_args=""
        # shellcheck disable=SC2086
        "$LAUNCHER" $restart_args --start
        info "Restarted the chartae server with the new code"
    fi
    next_steps
}

main "$@"
