#!/bin/bash
set -e

echo "=== KySettings Installer ==="

# game-auto-mute exists twice: as scripts/game-auto-mute, and verbatim inside
# kysettings.py so the in-app Install button can write it without the repo.
# Refuse to install a build where the two have drifted apart.
python3 - <<'DRIFT' || exit 1
import pathlib, re, sys
app = pathlib.Path("kysettings.py").read_text()
script = pathlib.Path("scripts/game-auto-mute").read_text()
m = re.search(r"GAME_MUTE_SCRIPT_SOURCE = r'''(.*?)'''", app, re.S)
if not m:
    sys.exit("ERROR: GAME_MUTE_SCRIPT_SOURCE not found in kysettings.py")
if m.group(1) != script:
    sys.exit("ERROR: scripts/game-auto-mute and the copy embedded in "
             "kysettings.py have drifted apart. Re-sync them before installing.")
DRIFT

# All dependencies — install everything upfront so nothing needs internet later
ALL_DEPS=(python3 python3-gi python3-gi-cairo gir1.2-adw-1 redsocks xdotool xclip wl-clipboard python3-nautilus)
MISSING=()
for pkg in "${ALL_DEPS[@]}"; do
    if ! dpkg -s "$pkg" &>/dev/null; then
        MISSING+=("$pkg")
    fi
done

if [ ${#MISSING[@]} -gt 0 ]; then
    echo "Installing dependencies: ${MISSING[*]}"
    sudo apt install -y "${MISSING[@]}"
fi

# Disable default redsocks service (we manage our own instance)
sudo systemctl stop redsocks 2>/dev/null || true
sudo systemctl disable redsocks 2>/dev/null || true

# Create directories
mkdir -p ~/.local/bin
mkdir -p ~/.local/share/applications
mkdir -p ~/.local/share/backgrounds

# Install main app
cp ky_desktop.py ~/.local/bin/ky_desktop.py
cp ky_stats.py ~/.local/bin/ky_stats.py
cp ky_pc_page.py ~/.local/bin/ky_pc_page.py
cp scripts/ky-memory ~/.local/bin/ky-memory
chmod +x ~/.local/bin/ky-memory
cp scripts/ky-gpu ~/.local/bin/ky-gpu
chmod +x ~/.local/bin/ky-gpu
cp scripts/ky-desktop ~/.local/bin/ky-desktop
chmod +x ~/.local/bin/ky-desktop
cp kysettings.py ~/.local/bin/kysettings
chmod +x ~/.local/bin/kysettings

# Install terminal selection and its Files integration source.
cp scripts/ky-terminal ~/.local/bin/ky-terminal
chmod +x ~/.local/bin/ky-terminal
mkdir -p ~/.local/share/kysettings
cp nautilus/ky-terminal.py ~/.local/share/kysettings/ky-terminal-nautilus.py
cp theme/grain.png ~/.local/share/kysettings/grain.png

# Install the Copy Path Files extension. It stays inert until the Display
# page toggle creates ~/.config/kysettings/copy-path.enabled, so the switch
# works in already-open Files windows without a restart.
mkdir -p ~/.local/share/nautilus-python/extensions
cp nautilus/ky-copy-path.py ~/.local/share/nautilus-python/extensions/ky-copy-path.py

# Install helper scripts
cp scripts/workspace-monitor ~/.local/bin/workspace-monitor
chmod +x ~/.local/bin/workspace-monitor
cp scripts/pdanet-proxy ~/.local/bin/pdanet-proxy
chmod +x ~/.local/bin/pdanet-proxy

cp scripts/pdanet ~/.local/bin/pdanet
chmod +x ~/.local/bin/pdanet

cp scripts/game-auto-mute ~/.local/bin/game-auto-mute.py
chmod +x ~/.local/bin/game-auto-mute.py

# Superseded by game-auto-mute; retire any leftover copy so the two daemons
# never fight over the same PipeWire streams.
pkill -f minecraft-auto-mute 2>/dev/null || true
rm -f ~/.local/bin/minecraft-auto-mute.sh

cp scripts/speech-lock ~/.local/bin/speech-lock
chmod +x ~/.local/bin/speech-lock

cp scripts/bt-reset ~/.local/bin/bt-reset
chmod +x ~/.local/bin/bt-reset

# wifi-reset runs as root (pkexec) from Wireless > Wifi > reset, so it lives
# root-owned in /usr/local/sbin: a copy in ~/.local/bin could be changed by any
# program running as you and then run as root the next time Reset is clicked.
if ! cmp -s scripts/wifi-reset /usr/local/sbin/wifi-reset; then
    echo "Installing wifi-reset to /usr/local/sbin (needs sudo)"
    sudo install -o root -g root -m 755 scripts/wifi-reset /usr/local/sbin/wifi-reset ||
        echo "WARNING: wifi-reset not installed; the Wifi reset button needs it"
fi
rm -f ~/.local/bin/wifi-reset

cp scripts/keychron-super ~/.local/bin/keychron-super
cp scripts/file-previews ~/.local/bin/file-previews
chmod +x ~/.local/bin/file-previews
cp scripts/monitor-brightness ~/.local/bin/monitor-brightness
chmod +x ~/.local/bin/monitor-brightness
chmod +x ~/.local/bin/keychron-super

# Ensure ~/.local/bin is in PATH
if ! echo "$PATH" | grep -q "$HOME/.local/bin"; then
    echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
    export PATH="$HOME/.local/bin:$PATH"
fi

# Install GNOME Shell extensions. Copying only puts them on disk — the shell
# scans for new extensions at session start, so they load at the next login,
# which is what the Display page's Restart Session button is for. Each has its
# own toggle in the app and none is enabled here.
mkdir -p ~/.local/share/gnome-shell/extensions
for ext in extensions/*/; do
    uuid="$(basename "$ext")"
    rm -rf "${HOME:?}/.local/share/gnome-shell/extensions/$uuid"
    cp -r "$ext" ~/.local/share/gnome-shell/extensions/
    if [ -d "$ext/schemas" ]; then
        glib-compile-schemas "$HOME/.local/share/gnome-shell/extensions/$uuid/schemas"
    fi
    echo "Installed extension: $uuid"
done

# Install icon
mkdir -p ~/.local/share/icons/hicolor/256x256/apps
cp icons/com.ky.settings.png ~/.local/share/icons/hicolor/256x256/apps/com.ky.settings.png
gtk-update-icon-cache ~/.local/share/icons/hicolor/ 2>/dev/null || true

# Install desktop entry
cp com.ky.settings.desktop ~/.local/share/applications/
update-desktop-database ~/.local/share/applications/ 2>/dev/null || true

# Install the portable Kyle's Desktop wallpaper. The app points GNOME at this
# user-owned path when the preset is enabled, so it works on every machine.
cp backgrounds/mount-fuji-dusk.jpg \
    ~/.local/share/backgrounds/mount-fuji-dusk.jpg

echo ""
echo "Installed successfully!"

# Launch the app (handles dash pinning on first run). The in-app updater sets
# KYSETTINGS_NO_LAUNCH and restart itself once installation succeeds.
[ -n "${KYSETTINGS_NO_LAUNCH:-}" ] || kysettings &
