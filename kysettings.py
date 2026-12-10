#!/usr/bin/env python3
"""KySettings - Custom GNOME Settings"""

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gtk, Adw, Gdk, Gio, GLib
import subprocess
import fcntl
import hashlib
import json
import os
import stat
import signal
import sys
import tarfile
import tempfile
import threading
import urllib.request
import pathlib
import ky_desktop
import ky_pc_page
from datetime import datetime, timedelta

__version__ = "0.5.3"
# The old update server (kysettings.dustforge.com) is gone. Its manifest and
# checksum came from the same host as the code, so anyone holding that address
# could push an installer. Updates are disabled until releases are signed.
UPDATE_MANIFEST_URL = None


def _version_tuple(value):
    parts = []
    for piece in str(value).split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)

CONFIG_DIR = pathlib.Path.home() / ".config" / "kysettings"
FIRST_RUN_FLAG = CONFIG_DIR / ".installed"
SS_CLEANUP_FLAG = CONFIG_DIR / ".ss_cleanup"
WINDOW_STATE = CONFIG_DIR / "window.json"
GAME_MUTE_SCRIPT = os.path.expanduser("~/.local/bin/game-auto-mute.py")
GAME_MUTE_AUTOSTART = pathlib.Path.home() / ".config" / "autostart" / "game-auto-mute.desktop"
GAME_MUTE_LOCK = pathlib.Path.home() / ".config" / "kysettings" / "game-auto-mute.lock"
# Wireless > Wifi > reset. It runs as root through pkexec, so install.sh puts it
# root-owned in /usr/local/sbin: a copy the user can edit would let any program
# running as the user get root the next time Reset is clicked.
WIFI_RESET = "/usr/local/sbin/wifi-reset"
WIFI_RESET_STATUS = "/run/wifi-reset.status"
# Presence opts the daemon into the experimental shell-backed focus source.
GAME_MUTE_WAYLAND_FLAG = (
    pathlib.Path.home() / ".config" / "kysettings" / "wayland-focus.enabled")
# Files integration. The extension is installed inert and reads the flag at
# menu time, so the toggle applies without restarting Files.
COPY_PATH_FLAG = CONFIG_DIR / "copy-path.enabled"
COPY_PATH_EXTENSION = (
    pathlib.Path.home() / ".local/share/nautilus-python/extensions/ky-copy-path.py")

# Written verbatim by the in-app Install button. Keep in sync with
# scripts/game-auto-mute, which install.sh copies into ~/.local/bin.
GAME_MUTE_SCRIPT_SOURCE = r'''#!/usr/bin/env python3
"""Auto-mute games when their window loses focus.

Watches _NET_ACTIVE_WINDOW (Xwayland/X11) and mutes every PipeWire output
stream that belongs to a game process which does not own the focused window.
Only streams this script muted are ever unmuted again, so a manual mute is
never undone. On exit everything it muted is restored.

Extra detection markers (one lowercase substring per line, matched against a
process's cmdline) can be added in ~/.config/kysettings/game-mute-markers.txt
"""

import fcntl
import json
import os
import re
import select
import signal
import subprocess
import sys
import pathlib

POLL_INTERVAL = 2.0  # re-scan even without a focus change, to catch new streams
MAX_ANCESTRY = 12

CONFIG_DIR = pathlib.Path.home() / ".config" / "kysettings"
EXTRA_MARKERS_FILE = CONFIG_DIR / "game-mute-markers.txt"
LOCK_FILE = CONFIG_DIR / "game-auto-mute.lock"
# Written by Ky Settings' experimental toggle; absent means X11-only.
WAYLAND_FOCUS_FLAG = CONFIG_DIR / "wayland-focus.enabled"

# A process is a game if any of these appear in its cmdline or an ancestor's.
GAME_MARKERS = (
    "/steamapps/",          # anything Steam actually installed
    "steamlaunch appid=",   # Steam's reaper wrapper
    "wine64-preloader",
    "wine-preloader",
    "wineserver",
    "/proton",
    "proton_dist",
    "lutris",
    "heroic",
    "bottles",
    "legendary",
    "prismlauncher",
    "multimc",
    "atlauncher",
    "minecraft",
)

# Never treat these as games even if a marker matches somewhere.
BINARY_DENYLIST = {
    "steam",
    "steamwebhelper",
    "steamerrorreporter",
    "pressure-vessel-adverb",
}

DEBUG = os.environ.get("GAME_AUTO_MUTE_DEBUG") == "1"


def log(msg):
    if DEBUG:
        print(msg, file=sys.stderr, flush=True)


def run(cmd):
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=5
        ).stdout
    except Exception:
        return ""


def load_markers():
    markers = list(GAME_MARKERS)
    try:
        for line in EXTRA_MARKERS_FILE.read_text().splitlines():
            line = line.strip().lower()
            if line and not line.startswith("#"):
                markers.append(line)
    except Exception:
        pass
    return tuple(markers)


MARKERS = load_markers()


# --------------------------------------------------------------------------
# process helpers
# --------------------------------------------------------------------------

def cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace").lower()
    except OSError:
        return ""


def binary_name(pid):
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe")).lower()
    except OSError:
        return ""


def parent_of(pid):
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read().decode("utf-8", "replace")
        # comm can contain spaces/parens, so split after the final ')'
        return int(data[data.rindex(")") + 1:].split()[1])
    except (OSError, ValueError):
        return 0


def ancestry(pid):
    """pid plus its parents, closest first."""
    chain = []
    while pid and pid > 1 and len(chain) < MAX_ANCESTRY:
        chain.append(pid)
        pid = parent_of(pid)
    return chain


def is_game(pid):
    if binary_name(pid) in BINARY_DENYLIST:
        return False
    for ancestor in ancestry(pid):
        text = cmdline(ancestor)
        if any(marker in text for marker in MARKERS):
            return True
    return False


def same_process_group(a, b):
    """True if a and b are the same process or one is an ancestor of the other."""
    if not a or not b:
        return False
    if a == b:
        return True
    return a in ancestry(b) or b in ancestry(a)


# --------------------------------------------------------------------------
# pipewire helpers
# --------------------------------------------------------------------------

def audio_streams():
    """[(node_id, pid, name)] for every audio output stream."""
    try:
        dump = json.loads(run(["pw-dump"]) or "[]")
    except json.JSONDecodeError:
        return []

    streams = []
    for obj in dump:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        props = (obj.get("info") or {}).get("props") or {}
        if props.get("media.class") != "Stream/Output/Audio":
            continue
        pid = props.get("application.process.id")
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        name = props.get("application.name") or props.get("node.name") or str(pid)
        streams.append((obj["id"], pid, name))
    return streams


def set_mute(node_id, muted):
    subprocess.run(
        ["wpctl", "set-mute", str(node_id), "1" if muted else "0"],
        capture_output=True,
    )


# --------------------------------------------------------------------------
# focus helpers
# --------------------------------------------------------------------------

UNAVAILABLE = object()  # shell helper not answering, as opposed to "no focus"

FOCUS_BUS = "org.kysettings.Focus"
FOCUS_PATH = "/org/kysettings/Focus"


def shell_focused_pid():
    """Focused PID according to GNOME Shell, or UNAVAILABLE if it can't answer.

    Needs the ky-focus extension. Wayland gives clients no way to ask which
    window has focus, and GNOME's own Introspect API refuses callers that aren't
    on its allowlist, so a shell extension is the only source.
    """
    out = run(["gdbus", "call", "--session", "--dest", FOCUS_BUS,
               "--object-path", FOCUS_PATH,
               "--method", f"{FOCUS_BUS}.GetFocusedPid"])
    match = re.search(r"\((\d+),?\)", out)
    if not match:
        return UNAVAILABLE
    return int(match.group(1)) or None


def x11_focused_pid():
    """PID owning the focused X window, or None (0x0 = a Wayland-native window)."""
    out = run(["xprop", "-root", "_NET_ACTIVE_WINDOW"])
    match = re.search(r"(0x[0-9a-fA-F]+)", out)
    if not match or int(match.group(1), 16) == 0:
        return None
    out = run(["xprop", "-id", match.group(1), "_NET_WM_PID"])
    match = re.search(r"=\s*(\d+)", out)
    return int(match.group(1)) if match else None


def wayland_focus_enabled():
    """Whether to consult the shell for focus. Opt-in, off by default.

    The X11 path is the proven one and stays in charge unless this flag is set
    by Ky Settings, so turning the experiment off restores exactly the previous
    behaviour with no code path in common.
    """
    return WAYLAND_FOCUS_FLAG.exists()


def focused_pid():
    """PID owning the focused window, or None if nothing relevant has focus.

    With the experiment on, the shell is asked first because it is the only
    thing that can see Wayland-native windows. They never appear in
    _NET_ACTIVE_WINDOW, which reports 0x0 for them — indistinguishable from
    "nothing is focused", so a focused Wayland-native game looks unfocused and
    gets muted while you are playing it. X11 answers everything else, and is
    still the fallback whenever the shell cannot be reached.
    """
    if wayland_focus_enabled():
        pid = shell_focused_pid()
        if pid is not UNAVAILABLE:
            return pid
    return x11_focused_pid()


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

muted_by_us = set()


def restore_all():
    for node_id in list(muted_by_us):
        set_mute(node_id, False)
    muted_by_us.clear()


def sync():
    focus = focused_pid()
    live = set()

    for node_id, pid, name in audio_streams():
        if not is_game(pid):
            continue
        live.add(node_id)
        if same_process_group(focus, pid):
            if node_id in muted_by_us:
                set_mute(node_id, False)
                muted_by_us.discard(node_id)
                log(f"unmute {name} (node {node_id})")
        elif node_id not in muted_by_us:
            set_mute(node_id, True)
            muted_by_us.add(node_id)
            log(f"mute {name} (node {node_id})")

    # streams that disappeared (game closed) no longer need restoring
    muted_by_us.intersection_update(live)


def acquire_lock():
    """Single-instance guard. Returns the fd, or None if already running."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    os.truncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


def spawn(cmd):
    """Start a line-emitting watcher, or None if it can't run."""
    try:
        return subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except Exception:
        return None


def main():
    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":0"

    if acquire_lock() is None:
        log("already running, exiting")
        return

    def bail(*_):
        restore_all()
        sys.exit(0)

    signal.signal(signal.SIGTERM, bail)
    signal.signal(signal.SIGINT, bail)
    signal.signal(signal.SIGHUP, bail)

    experimental = wayland_focus_enabled()
    if experimental and shell_focused_pid() is UNAVAILABLE:
        log("wayland focus enabled but ky-focus is not answering; using X11")
        experimental = False
    log(f"game-auto-mute started, {len(MARKERS)} markers, "
        f"focus source: {'shell + X11 (experimental)' if experimental else 'X11'}")
    sync()

    # Two independent wake-ups: X11 focus changes, and the shell's FocusChanged
    # for Wayland-native windows. Either may be absent; the poll timeout below
    # keeps things correct even when both are.
    watchers = [w for w in (
        spawn(["xprop", "-root", "-spy", "_NET_ACTIVE_WINDOW"]),
        spawn(["gdbus", "monitor", "--session", "--dest", FOCUS_BUS])
        if experimental else None,
    ) if w is not None]

    try:
        while True:
            live = [w for w in watchers if w.poll() is None]
            if watchers and not live:
                break  # every watcher died; nothing left to wait on
            ready, _, _ = select.select([w.stdout for w in live], [], [],
                                        POLL_INTERVAL)
            for stream in ready:
                if not stream.readline():
                    # EOF: drop that watcher, keep going on whatever remains.
                    watchers = [w for w in watchers if w.stdout is not stream]
            sync()
    finally:
        for w in watchers:
            w.terminate()
        restore_all()


if __name__ == "__main__":
    main()
'''

# Fallback only — the real size is whatever the window was last closed at.
# 1000 wide is the measured natural width of the six-tab view switcher; below
# that GTK ellipsises the page titles down to "...". 800 tall fits the longest
# page without scrolling.
DEFAULT_WINDOW_SIZE = (1000, 800)
# Restored sizes are clamped up to this so the titles stay readable on open.
MIN_WINDOW_SIZE = (1000, 700)


def load_window_state():
    """Return (width, height, maximized) from the last session."""
    try:
        state = json.loads(WINDOW_STATE.read_text())
        width = max(int(state["width"]), MIN_WINDOW_SIZE[0])
        height = max(int(state["height"]), MIN_WINDOW_SIZE[1])
        return width, height, bool(state.get("maximized", False))
    except Exception:
        return DEFAULT_WINDOW_SIZE[0], DEFAULT_WINDOW_SIZE[1], False


def save_window_state(win):
    """Remember the window size so it reopens the way it was left."""
    try:
        WINDOW_STATE.parent.mkdir(parents=True, exist_ok=True)
        width, height = win.get_default_size()
        WINDOW_STATE.write_text(json.dumps({
            "width": width,
            "height": height,
            "maximized": win.is_maximized(),
        }))
    except Exception as e:
        print(f"Failed to save window size: {e}")

# Mountain palette sampled from the shared K1/K2 Voidflow wallpaper.
# This provider is process-local: it themes KySettings without changing other
# GTK applications or replacing Ky's system-wide Yaru configuration.
MOUNTAIN_CSS = b"""
@define-color accent_color #E8B877;
@define-color accent_bg_color #B07A3E;
@define-color accent_fg_color #1C1A16;
@define-color destructive_color #E8906A;
@define-color destructive_bg_color #A4533A;
@define-color destructive_fg_color #F1EDE4;
@define-color success_color #9FB8A3;
@define-color success_bg_color #56705C;
@define-color success_fg_color #F1EDE4;
@define-color warning_color #F0C88F;
@define-color warning_bg_color #8C6244;
@define-color warning_fg_color #F1EDE4;
@define-color error_color #E8906A;
@define-color error_bg_color #A4533A;
@define-color error_fg_color #F1EDE4;
@define-color window_bg_color #1E2328;
@define-color window_fg_color #E9E5DC;
@define-color view_bg_color #232930;
@define-color view_fg_color #E9E5DC;
@define-color headerbar_bg_color #353D45;
@define-color headerbar_fg_color #E9E5DC;
@define-color headerbar_border_color #4C5660;
@define-color headerbar_backdrop_color #2A3138;
@define-color headerbar_shade_color rgba(10, 13, 12, 0.6);
@define-color card_bg_color #2E363E;
@define-color card_fg_color #E9E5DC;
@define-color card_shade_color rgba(10, 13, 12, 0.5);
@define-color dialog_bg_color #272E35;
@define-color dialog_fg_color #E9E5DC;
@define-color popover_bg_color #2E363E;
@define-color popover_fg_color #E9E5DC;
@define-color shade_color rgba(10, 13, 12, 0.55);
@define-color scrollbar_outline_color rgba(10, 13, 12, 0.7);

/* Palette from the Mount Fuji dusk wallpaper: faded blacks, slate teal sky,
   warm off-white snow, amber town lights. Grain is the photo's own grain,
   lifted from the dark water into a tile at the same strength. */
window.mountain-theme {
    background-color: #1E2328;
    /* The photo top to bottom: pale blue-gray sky, the mountain's blue-gray,
       a brown band where the trees meet its base, then the near-black
       wind-swept water. */
    background-image: url("@GRAIN@"),
        linear-gradient(to bottom, #48525B 0%, #333B43 22%, #272D34 48%,
                        #2B2A28 64%, #1B1F24 82%, #15181C 100%);
    background-size: 256px 256px, 100% 100%;
    background-repeat: repeat, no-repeat;
    color: #E9E5DC;
}

window.mountain-theme headerbar.mountain-header {
    background-image: url("@GRAIN@"),
        linear-gradient(to bottom, #5A646D, #48525B);
    background-size: 256px 256px, 100% 100%;
    background-repeat: repeat, no-repeat;
    color: #F1F0EB;
    border-bottom: 1px solid #4C5660;
    box-shadow: none;
}

window.mountain-theme preferencespage,
window.mountain-theme .mountain-content,
window.mountain-theme scrolledwindow,
window.mountain-theme viewport {
    background: none;
    color: #E9E5DC;
}

window.mountain-theme .boxed-list,
window.mountain-theme .card {
    /* see-through so the window grain shows; no second grain layer.
       Tinted like the soft light on the water. */
    background-color: alpha(#2A3139, 0.74);
    border: 1px solid alpha(#C9D2DA, 0.09);
}

/* GNOME fades the whole top bar to half strength while another window has
   focus, which made the tabs look disabled. Keep them at full strength. */
window.mountain-theme headerbar:backdrop > windowhandle {
    filter: none;
}
window.mountain-theme viewswitcher button {
    color: #F1F0EB;
}
window.mountain-theme viewswitcher button:hover {
    background-color: alpha(#F1F0EB, 0.08);
}
window.mountain-theme viewswitcher button:checked {
    color: #F6D4AB;
    background-color: alpha(#E8B877, 0.16);
}

window.mountain-theme .pc-hero {
    background-image: linear-gradient(135deg, rgba(90, 100, 109, 0.55), rgba(39, 45, 52, 0.85));
    background-size: 100% 100%;
}

window.mountain-theme actionrow,
window.mountain-theme expanderrow,
window.mountain-theme row {
    color: #E9E5DC;
    background-color: transparent;
}

window.mountain-theme row:hover {
    background-color: alpha(#E8B877, 0.06);
}

window.mountain-theme .dim-label,
window.mountain-theme row .subtitle {
    color: alpha(#E9E5DC, 0.72);
}

window.mountain-theme button {
    border-color: alpha(#9A8B74, 0.55);
}

window.mountain-theme button:hover {
    background-color: alpha(#9A8B74, 0.26);
}

/* Switches and sliders light up like the town lights. */
window.mountain-theme switch:checked,
window.mountain-theme scale highlight,
window.mountain-theme progressbar progress {
    background-color: #D9A05C;
}

window.mountain-theme switch:checked slider {
    background-color: #F6D4AB;
}

window.mountain-theme selection,
window.mountain-theme *:selected {
    background-color: #8C6244;
    color: #F6EEE2;
}
"""

def grain_texture_path():
    """The film-grain tile lifted from the wallpaper photo (tools/make_grain.py)."""
    here = pathlib.Path(os.path.realpath(__file__)).parent
    for path in (pathlib.Path.home() / ".local/share/kysettings/grain.png",
                 here / "theme" / "grain.png"):
        if path.exists():
            return path
    return None

# Custom keybinding paths
KEYBINDING_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings"
KEYBINDING_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"
SCREENSHOT_BINDINGS = ("<Ctrl><Shift>s", "<Shift><Super>s")

class KySettings(Adw.Application):
    def __init__(self):
        super().__init__(application_id='com.ky.settings')
        self.connect('activate', self.on_activate)

        self._initializing = True

        # Screenshot cleanup loop (every hour)
        GLib.timeout_add_seconds(3600, self.cleanup_screenshots_loop)
        # Run once on startup too (after a short delay to not block UI)
        GLib.timeout_add_seconds(5, self.cleanup_screenshots_loop)

    def on_activate(self, app):
        self.install_mountain_theme()
        self.win = Adw.ApplicationWindow(application=app)
        self.win.set_title("Ky Settings")
        width, height, maximized = load_window_state()
        self.win.set_default_size(width, height)
        if maximized:
            self.win.maximize()
        self.win.connect("close-request", self.on_window_close)
        self.win.add_css_class("mountain-theme")

        # Main layout: header on top; the page tabs move to a bar at the bottom
        # when the window is narrow (half or quarter screen).
        box = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.add_css_class("mountain-header")
        box.add_top_bar(header)

        # Stack for multiple pages
        self.stack = Adw.ViewStack()
        self.stack.add_css_class("mountain-content")

        # Add pages; PC comes first so it is the leftmost tab and opens by default
        self.add_pc_page()
        self.add_display_page()
        self.add_effects_page()
        self.add_wireless_page()
        self.add_keyboard_page()
        self.add_privacy_page()

        self._initializing = False

        # Switcher in header if multiple pages
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        switcher_bar = Adw.ViewSwitcherBar()
        switcher_bar.set_stack(self.stack)
        box.add_bottom_bar(switcher_bar)

        box.set_content(self.stack)
        self.win.set_content(box)
        self.win.set_size_request(540, 400)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        narrow.add_setter(switcher, "visible", False)
        narrow.add_setter(switcher_bar, "reveal", True)
        self.win.add_breakpoint(narrow)
        # The PC page's two columns stack into one at half-screen width and below.
        pc_columns = getattr(getattr(self, "pc_page", None), "columns", None)
        if pc_columns is not None:
            stacked = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 1100sp"))
            stacked.add_setter(pc_columns, "orientation", Gtk.Orientation.VERTICAL)
            stacked.add_setter(pc_columns, "homogeneous", False)
            stacked.connect("apply", lambda *_: self.pc_page.set_compact(True))
            stacked.connect("unapply", lambda *_: self.pc_page.set_compact(False))
            self.win.add_breakpoint(stacked)
        self._wire_desktop_refresh()
        self.win.connect("notify::is-active", self._queue_desktop_refresh)
        # Open on a given tab (KYSETTINGS_PAGE=pc), maximized if asked; used when
        # relaunching after an update so the window comes back where it was.
        page = os.environ.get("KYSETTINGS_PAGE")
        if page and self.stack.get_child_by_name(page):
            self.stack.set_visible_child_name(page)
        if os.environ.get("KYSETTINGS_MAXIMIZED") == "1":
            self.win.maximize()
        self.win.present()
        self._refresh_desktop_status()

        if not FIRST_RUN_FLAG.exists():
            self.show_welcome()
            FIRST_RUN_FLAG.parent.mkdir(parents=True, exist_ok=True)
            FIRST_RUN_FLAG.touch()

    def on_window_close(self, win):
        """Save the window size on close so it reopens the same way."""
        save_window_state(win)
        return False

    def install_mountain_theme(self):
        """Apply the wallpaper-derived palette only inside KySettings."""
        if getattr(self, "mountain_css", None) is not None:
            return
        self.mountain_css = Gtk.CssProvider()
        grain = grain_texture_path()
        css = (MOUNTAIN_CSS.replace(b"@GRAIN@", grain.as_uri().encode()) if grain
               else MOUNTAIN_CSS.replace(b'url("@GRAIN@")', b"none"))
        self.mountain_css.load_from_data(css)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            self.mountain_css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def show_welcome(self):
        dialog = Adw.MessageDialog(
            transient_for=self.win,
            heading="Welcome to Ky Settings",
            body=(
                "Enable Kyle's Desktop on the Display page to apply your complete preset.\n\n"
                "Your previous setup will be saved for restoration. "
                "Individual settings remain available below and on the other pages."
            ),
        )
        dialog.add_response("ok", "Got it")
        dialog.present()

    def _terminal_helper(self):
        source = pathlib.Path(__file__).resolve().parent / "scripts/ky-terminal"
        return str(source if source.exists() else
                   pathlib.Path.home() / ".local/bin/ky-terminal")

    def _refresh_terminal(self):
        row = self.terminal_row
        try:
            result = subprocess.run(
                ["/usr/bin/python3", self._terminal_helper(), "status"],
                capture_output=True, text=True, timeout=5)
            if result.returncode:
                raise RuntimeError(result.stderr.strip())
            row.handler_block(self._terminal_handler)
            try:
                row.set_active(result.stdout.strip() == "enabled")
            finally:
                row.handler_unblock(self._terminal_handler)
            row.set_sensitive(True)
            row.set_subtitle("Terminal shortcuts and Files. Applies system-wide; "
                             "OFF restores the previous choice. Administrator authentication required.")
        except Exception as exc:
            row.set_sensitive(False)
            row.set_subtitle(f"Could not read terminal setting: {exc}")

    def on_terminal_toggle(self, row, _):
        row.set_sensitive(False)
        row.set_subtitle("Applying terminal choice; administrator authentication may be requested…")
        try:
            process = Gio.Subprocess.new(
                ["/usr/bin/python3", self._terminal_helper(),
                 "enable" if row.get_active() else "disable"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
            self.hold()
            process.communicate_utf8_async(None, None, self._terminal_done)
        except GLib.Error as exc:
            self._refresh_terminal()
            self.terminal_row.set_subtitle(str(exc))

    def _terminal_done(self, process, result):
        try:
            _, stdout, stderr = process.communicate_utf8_finish(result)
            self._refresh_terminal()
            self._refresh_desktop_status()
            if process.get_successful():
                self.terminal_row.set_subtitle(stdout.strip())
            else:
                dialog = Adw.MessageDialog(transient_for=self.win,
                    heading="Terminal Change Failed",
                    body=stderr.strip() or "The change was cancelled. Previous settings are saved for retry.")
                dialog.add_response("ok", "OK")
                dialog.present()
        finally:
            self.release()

    CHROME_AGENT_SCRIPT = pathlib.Path.home() / ".local/share/chrome-agent/chrome-agent.sh"
    # Root-owned: only a sudoer can create it (pkexec asks for their own
    # password each time), so an agent running as this user cannot turn it on.
    CHROME_AGENT_FLAG = pathlib.Path("/var/lib/chrome-agent/enabled")
    CHROME_AGENT_SUBTITLE = ("Mirror your Chrome logins into a debug copy agents "
                             "can drive. Turning ON needs a sudoer's password; OFF closes it, "
                             "wipes the copy and blocks access")
    REFRESH_BROWSERS_SUBTITLE = ("Restart Chrome into the debug browser, restoring your "
                                 "tabs and anchored windows")

    def _chrome_agent_enabled(self):
        try:
            st = self.CHROME_AGENT_FLAG.lstat()
        except OSError:
            return False
        return st.st_uid == 0 and stat.S_ISREG(st.st_mode)

    def _refresh_chrome_agent(self):
        row = self.chrome_agent_row
        row.handler_block(self._chrome_agent_handler)
        try:
            row.set_active(self._chrome_agent_enabled())
        finally:
            row.handler_unblock(self._chrome_agent_handler)
        if self.CHROME_AGENT_SCRIPT.exists():
            row.set_sensitive(True)
            row.set_subtitle(self.CHROME_AGENT_SUBTITLE)
        else:
            row.set_sensitive(False)
            row.set_subtitle("Not installed — chrome-agent is missing from ~/.local/share")
        button = getattr(self, "refresh_button", None)
        if button is not None:
            button.set_sensitive(row.get_active() and self.CHROME_AGENT_SCRIPT.exists())

    def on_chrome_agent_toggle(self, row, _pspec):
        if self._initializing:
            return
        row.set_sensitive(False)
        row.set_subtitle("Waiting for your password…" if row.get_active()
                         else "Turning off Chrome agent access…")
        action = "enable" if row.get_active() else "disable"
        try:
            process = Gio.Subprocess.new(
                [str(self.CHROME_AGENT_SCRIPT), action],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
            self.hold()
            process.communicate_utf8_async(None, None, self._chrome_agent_done)
        except GLib.Error as exc:
            self._refresh_chrome_agent()
            row.set_subtitle(str(exc))

    def _chrome_agent_done(self, process, result):
        try:
            _, stdout, stderr = process.communicate_utf8_finish(result)
            self._refresh_chrome_agent()
            if not process.get_successful():
                dialog = Adw.MessageDialog(transient_for=self.win,
                    heading="Chrome Agent Change Failed",
                    body=stderr.strip() or "The change did not complete.")
                dialog.add_response("ok", "OK")
                dialog.present()
        finally:
            self.release()

    def _refresh_update_row(self):
        self.update_row.set_subtitle(f"Version {__version__}")
        self.update_button.set_sensitive(True)

    def on_check_updates(self, _button):
        if not UPDATE_MANIFEST_URL:
            dialog = Adw.MessageDialog(transient_for=self.win,
                heading="In-App Updates Are Off",
                body="To update, run in a terminal:\n\n"
                     "cd ~/src/kysettings && git pull && ./install.sh")
            dialog.add_response("ok", "OK")
            dialog.present()
            return
        self.update_button.set_sensitive(False)
        self.update_row.set_subtitle(f"Version {__version__} — checking…")
        threading.Thread(target=self._check_updates_worker, daemon=True).start()

    def _check_updates_worker(self):
        try:
            with urllib.request.urlopen(UPDATE_MANIFEST_URL, timeout=15) as response:
                manifest = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            GLib.idle_add(self._updates_failed, f"Could not check for updates: {exc}")
            return
        version = str(manifest.get("version", "")).strip()
        if not version:
            GLib.idle_add(self._updates_failed, "The update manifest is missing a version.")
            return
        if _version_tuple(version) <= _version_tuple(__version__):
            GLib.idle_add(self._updates_latest, version)
            return
        GLib.idle_add(self._updates_available, manifest)

    def _updates_latest(self, version):
        self.update_button.set_sensitive(True)
        self.update_row.set_subtitle(f"Version {__version__} — up to date")

    def _updates_failed(self, message):
        self.update_button.set_sensitive(True)
        self.update_row.set_subtitle(f"Version {__version__}")
        dialog = Adw.MessageDialog(transient_for=self.win,
            heading="Update Check Failed", body=message)
        dialog.add_response("ok", "OK")
        dialog.present()

    def _updates_available(self, manifest):
        self.update_button.set_sensitive(True)
        self.update_row.set_subtitle(f"Version {__version__} — {manifest['version']} available")
        notes = str(manifest.get("notes", "")).strip() or "A new version is ready to install."
        dialog = Adw.MessageDialog(transient_for=self.win,
            heading=f"Ky Settings {manifest['version']} is available", body=notes)
        dialog.add_response("later", "Later")
        dialog.add_response("install", "Install Update")
        dialog.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", self._on_update_response, manifest)
        dialog.present()

    def _on_update_response(self, _dialog, response, manifest):
        if response != "install":
            return
        self.update_button.set_sensitive(False)
        self.update_row.set_subtitle("Downloading update…")
        threading.Thread(target=self._install_update_worker, args=(manifest,), daemon=True).start()

    def _install_update_worker(self, manifest):
        try:
            url = manifest["url"]
            expected = str(manifest.get("sha256", "")).lower()
            with urllib.request.urlopen(url, timeout=180) as response:
                payload = response.read()
            digest = hashlib.sha256(payload).hexdigest()
            if expected and digest != expected:
                raise RuntimeError("Downloaded release failed its checksum")
            workdir = pathlib.Path(tempfile.mkdtemp(prefix="kysettings-update-"))
            archive = workdir / "release.tar.gz"
            archive.write_bytes(payload)
            extract_dir = workdir / "src"
            extract_dir.mkdir()
            with tarfile.open(archive) as tar:
                tar.extractall(extract_dir, filter="data")
            entries = [entry for entry in extract_dir.iterdir() if entry.is_dir()]
            root = entries[0] if len(entries) == 1 else extract_dir
            installer = root / "install.sh"
            if not installer.exists():
                raise RuntimeError("Release archive has no installer")
            GLib.idle_add(self.update_row.set_subtitle, "Installing update…")
            environment = dict(os.environ, KYSETTINGS_NO_LAUNCH="1")
            result = subprocess.run(["bash", str(installer)], cwd=root, env=environment,
                                    capture_output=True, text=True, timeout=600)
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or "The installer failed")
        except Exception as exc:
            GLib.idle_add(self._updates_failed, f"Update failed: {exc}")
            return
        GLib.idle_add(self._updates_installed, str(manifest["version"]))

    def _updates_installed(self, version):
        self.update_button.set_sensitive(True)
        self.update_row.set_subtitle(f"Version {version} installed — restart to use it")
        dialog = Adw.MessageDialog(transient_for=self.win,
            heading=f"Ky Settings {version} installed",
            body="Restart Ky Settings to use the new version.")
        dialog.add_response("later", "Later")
        dialog.add_response("restart", "Restart Now")
        dialog.set_response_appearance("restart", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", self._on_restart_response)
        dialog.present()

    def _on_restart_response(self, _dialog, response):
        if response == "restart":
            Gio.Subprocess.new(["setsid", "kysettings"], Gio.SubprocessFlags.NONE)
            self.quit()

    def on_refresh_browsers(self, _button):
        if not self._chrome_agent_enabled():
            return
        self.refresh_button.set_sensitive(False)
        self.refresh_row.set_subtitle("Refreshing browsers — tabs and windows will restore…")
        try:
            process = Gio.Subprocess.new(
                [str(self.CHROME_AGENT_SCRIPT), "refresh"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
            self.hold()
            process.communicate_utf8_async(None, None, self._refresh_browsers_done)
        except GLib.Error as exc:
            self.refresh_row.set_subtitle(str(exc))

    def _refresh_browsers_done(self, process, result):
        try:
            _, stdout, stderr = process.communicate_utf8_finish(result)
            self.refresh_row.set_subtitle(self.REFRESH_BROWSERS_SUBTITLE)
            self._refresh_chrome_agent()
            if not process.get_successful():
                dialog = Adw.MessageDialog(transient_for=self.win,
                    heading="Browser Refresh Failed",
                    body=stderr.strip() or stdout.strip() or "The refresh did not complete.")
                dialog.add_response("ok", "OK")
                dialog.present()
        finally:
            self.release()

    PREVIEWS_SUBTITLE = ("Show thumbnails of pictures in Files. Ubuntu 24.04 blocks the sandbox "
                         "Files uses to make them; this allows it. Needs administrator authentication.")

    def _previews_helper(self):
        local = pathlib.Path(__file__).resolve().parent / "scripts" / "file-previews"
        return str(local if local.exists() else pathlib.Path.home() / ".local/bin/file-previews")

    def _refresh_previews(self):
        row = self.previews_row
        try:
            r = subprocess.run(["/usr/bin/python3", self._previews_helper(), "status"],
                               capture_output=True, text=True, timeout=10)
            if r.returncode:
                raise RuntimeError(r.stderr.strip())
            st = r.stdout.strip()
            if self._previews_handler:
                row.handler_block(self._previews_handler)
            try:
                row.set_active(st in ("enabled", "not-needed"))
            finally:
                if self._previews_handler:
                    row.handler_unblock(self._previews_handler)
            row.set_sensitive(st != "not-needed")
            row.set_subtitle("Thumbnails already work on this system." if st == "not-needed"
                             else self.PREVIEWS_SUBTITLE)
        except Exception as exc:
            row.set_sensitive(False)
            row.set_subtitle(f"Could not read the Picture Previews setting: {exc}")

    def on_previews_toggle(self, row, _pspec):
        if self._initializing:
            return
        row.set_sensitive(False)
        row.set_subtitle("Waiting for administrator authentication…")
        try:
            proc = Gio.Subprocess.new(
                ["pkexec", "/usr/bin/python3", self._previews_helper(),
                 "enable" if row.get_active() else "disable"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as exc:
            self._refresh_previews()
            self._keychron_super_error(str(exc))
            return
        self.hold()
        proc.communicate_utf8_async(None, None, self._previews_done)

    def _previews_done(self, proc, result):
        try:
            _, _, stderr = proc.communicate_utf8_finish(result)
            if proc.get_successful() and self.previews_row.get_active():
                ky_desktop.clear_failed_thumbnails()
            self._refresh_previews()
            self._refresh_desktop_status()
            if not proc.get_successful():
                dialog = Adw.MessageDialog(transient_for=self.win, heading="Picture Previews Change Failed",
                                           body=stderr.strip() or "The change was cancelled or could not be applied.")
                dialog.add_response("ok", "OK")
                dialog.present()
        except GLib.Error as exc:
            self._refresh_previews()
        finally:
            self.release()

    BRIGHTNESS_UUID = "ky-brightness@ky.local"
    BRIGHTNESS_SUBTITLE = ("Add a slider for your monitors' brightness to the top-right menu. It changes "
                           "the monitors themselves (DDC/CI); the arrow sets each monitor separately.")

    def _brightness_helper(self):
        local = pathlib.Path(__file__).resolve().parent / "scripts" / "monitor-brightness"
        return str(local if local.exists() else pathlib.Path.home() / ".local/bin/monitor-brightness")

    def _brightness_status(self):
        r = subprocess.run(["/usr/bin/python3", self._brightness_helper(), "status"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode:
            raise RuntimeError(r.stderr.strip() or "status check failed")
        return r.stdout.strip()

    def _refresh_brightness(self):
        row = self.brightness_row
        enabled = self._is_extension_enabled(self.BRIGHTNESS_UUID)
        row.handler_block(self._brightness_handler)
        try:
            row.set_active(enabled)
        finally:
            row.handler_unblock(self._brightness_handler)
        pending = False
        if not self._is_extension_installed(self.BRIGHTNESS_UUID):
            row.set_sensitive(False)
            row.set_subtitle("Not installed — run ./install.sh from the kysettings repo")
        else:
            row.set_sensitive(True)
            try:
                st = self._brightness_status()
            except Exception as exc:
                st = None
                row.set_subtitle(f"Could not check monitor access: {exc}")
            if st is not None:
                pending = enabled and not self._is_extension_loaded(self.BRIGHTNESS_UUID)
                if enabled and st != "ready":
                    row.set_subtitle("Monitor access is not set up. Switch off and on again to set it up.")
                elif pending:
                    row.set_subtitle("Log out and back in to load the slider")
                else:
                    row.set_subtitle(self.BRIGHTNESS_SUBTITLE)
        self.brightness_pending_row.set_visible(pending)

    def _brightness_error(self, body):
        dialog = Adw.MessageDialog(transient_for=self.win, heading="Brightness Slider Change Failed",
                                   body=body)
        dialog.add_response("ok", "OK")
        dialog.present()

    def on_brightness_toggle(self, row, _pspec):
        if self._initializing:
            return
        if not row.get_active():
            self._set_extension_enabled(self.BRIGHTNESS_UUID, False)
            self._refresh_brightness()
            self._refresh_desktop_status()
            return
        try:
            st = self._brightness_status()
        except Exception as exc:
            self._refresh_brightness()
            self._brightness_error(str(exc))
            return
        if st == "ready":
            self._brightness_enable()
            return
        if st == "unsupported":
            self._refresh_brightness()
            self._brightness_error("This system has no apt-get. Install ddcutil with its package "
                                   "manager, then switch the slider on again.")
            return
        row.set_sensitive(False)
        row.set_subtitle("Installing monitor control (ddcutil); waiting for administrator authentication…")
        try:
            proc = Gio.Subprocess.new(
                ["pkexec", "/usr/bin/python3", self._brightness_helper(), "setup"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as exc:
            self._refresh_brightness()
            self._brightness_error(str(exc))
            return
        self.hold()
        proc.communicate_utf8_async(None, None, self._brightness_setup_done)

    def _brightness_setup_done(self, proc, result):
        try:
            try:
                _, _, stderr = proc.communicate_utf8_finish(result)
                ok = proc.get_successful()
            except GLib.Error as exc:
                ok, stderr = False, str(exc)
            if ok:
                try:
                    st = self._brightness_status()
                except Exception as exc:
                    st = str(exc)
                if st == "ready":
                    self._brightness_enable()
                    return
                stderr = ("ddcutil is installed, but this account still cannot reach the monitors "
                          "(no readable /dev/i2c-* bus). Log out and back in, then switch it on again.")
            self._refresh_brightness()
            self._brightness_error(stderr.strip() or "The setup was cancelled or could not be completed.")
        finally:
            self.release()

    def _brightness_enable(self):
        if not self._set_extension_enabled(self.BRIGHTNESS_UUID, True):
            self._brightness_error("Could not enable the Monitor Brightness extension.")
        self._refresh_brightness()
        self._refresh_desktop_status()

    NOTIFICATIONS_UUID = "ky-notifications@ky.local"

    def _notif_settings(self):
        schema_dir = pathlib.Path.home() / f".local/share/gnome-shell/extensions/{self.NOTIFICATIONS_UUID}/schemas"
        source = Gio.SettingsSchemaSource.new_from_directory(
            str(schema_dir), Gio.SettingsSchemaSource.get_default(), False)
        schema = source.lookup("org.gnome.shell.extensions.ky-notifications", False)
        if schema is None:
            raise RuntimeError("Ky Notifications is not installed")
        return Gio.Settings.new_full(schema, None, None)

    def _refresh_notifications(self):
        row = self.screenshot_notif_row
        try:
            shown = self._notif_settings().get_boolean("screenshot")
        except (GLib.Error, RuntimeError):
            row.set_sensitive(False)
            row.set_subtitle("Not installed — run ./install.sh from the kysettings repo")
            self.notif_pending_row.set_visible(False)
            return
        enabled = self._is_extension_enabled(self.NOTIFICATIONS_UUID)
        row.handler_block(self._screenshot_notif_handler)
        try:
            row.set_active(shown or not enabled)
        finally:
            row.handler_unblock(self._screenshot_notif_handler)
        self.notif_pending_row.set_visible(
            enabled and not shown and not self._is_extension_loaded(self.NOTIFICATIONS_UUID))

    def on_screenshot_notif_toggle(self, row, _pspec):
        if self._initializing:
            return
        try:
            self._notif_settings().set_boolean("screenshot", row.get_active())
            Gio.Settings.sync()
            if not row.get_active():
                self._set_extension_enabled(self.NOTIFICATIONS_UUID, True)
        except (GLib.Error, RuntimeError) as exc:
            dialog = Adw.MessageDialog(transient_for=self.win, heading="Notification Change Failed",
                                       body=str(exc))
            dialog.add_response("ok", "OK")
            dialog.present()
        self._refresh_notifications()
        self._refresh_desktop_status()

    COPY_PATH_SUBTITLE = ("Add Copy Path to Files right-click menus for "
                          "pictures, files, and folders")

    def _is_copy_path_installed(self):
        return COPY_PATH_EXTENSION.exists()

    def _refresh_copy_path(self):
        row = self.copy_path_row
        row.handler_block(self._copy_path_handler)
        try:
            row.set_active(COPY_PATH_FLAG.exists())
        finally:
            row.handler_unblock(self._copy_path_handler)
        if self._is_copy_path_installed():
            row.set_sensitive(True)
            row.set_subtitle(self.COPY_PATH_SUBTITLE)
        else:
            row.set_sensitive(False)
            row.set_subtitle("Not installed — run ./install.sh from the kysettings repo")

    def on_copy_path_toggle(self, row, _pspec):
        if self._initializing:
            return
        try:
            if row.get_active():
                COPY_PATH_FLAG.parent.mkdir(parents=True, exist_ok=True)
                COPY_PATH_FLAG.touch()
            else:
                COPY_PATH_FLAG.unlink(missing_ok=True)
        except OSError as exc:
            row.set_active(not row.get_active())
            row.set_subtitle(f"Could not change Copy Path: {exc}")
            return
        row.set_subtitle(self.COPY_PATH_SUBTITLE)

    def add_display_page(self):
        page = Adw.PreferencesPage()
        page.set_title("Display")

        # Updates group — first thing on the first page: version + update check.
        updates_group = Adw.PreferencesGroup()
        updates_group.set_title("Updates")

        update_row = Adw.ActionRow()
        update_row.set_title("Ky Settings")
        self.update_row = update_row
        self.update_button = Gtk.Button(label="Check for Updates", valign=Gtk.Align.CENTER)
        self.update_button.connect("clicked", self.on_check_updates)
        update_row.add_suffix(self.update_button)
        updates_group.add(update_row)
        self._refresh_update_row()
        page.add(updates_group)

        # Desktop Settings group
        desktop_group = Adw.PreferencesGroup()
        desktop_group.set_title("Desktop")
        desktop_group.set_description("Your complete desktop preset and individual overrides")

        desktop_row = Adw.SwitchRow()
        desktop_row.set_title("Kyle's Desktop")
        desktop_row.set_subtitle("Apply the full preset; OFF restores your saved previous setup")
        self.desktop_row = desktop_row
        self._desktop_handler = desktop_row.connect("notify::active", self.on_desktop_toggle)
        desktop_group.add(desktop_row)
        self.desktop_status_row = Adw.ActionRow(title="Preset: Checking…")
        self.desktop_status_row.set_subtitle("Checking the actual settings")
        self.desktop_reapply = Gtk.Button(label="Reapply", valign=Gtk.Align.CENTER)
        self.desktop_reapply.connect("clicked", lambda *_: self._start_desktop_change("apply"))
        self.desktop_status_row.add_suffix(self.desktop_reapply)
        desktop_group.add(self.desktop_status_row)

        terminal_row = Adw.SwitchRow(title="Use LXTerminal as Default")
        self.terminal_row = terminal_row
        self._terminal_handler = terminal_row.connect(
            "notify::active", self.on_terminal_toggle)
        desktop_group.add(terminal_row)
        self._refresh_terminal()

        hide_bar_row = Adw.SwitchRow()
        hide_bar_row.set_title("Hide Top Bar")
        hide_bar_row.set_subtitle("Auto-hide the GNOME top bar")
        hide_bar_row.set_active(self._is_hide_top_bar_enabled())
        hide_bar_row.connect("notify::active", self.on_hide_top_bar_toggle)
        desktop_group.add(hide_bar_row)

        logout_row = Adw.ActionRow()
        logout_row.set_title("Restart Session")
        logout_row.set_subtitle("Log out and back in to apply extension changes")
        logout_btn = Gtk.Button(label="Log Out")
        logout_btn.set_valign(Gtk.Align.CENTER)
        logout_btn.add_css_class("destructive-action")
        logout_btn.connect("clicked", self.on_restart_session)
        logout_row.add_suffix(logout_btn)
        desktop_group.add(logout_row)

        page.add(desktop_group)

        monitors_group = Adw.PreferencesGroup()
        monitors_group.set_title("Monitors")
        brightness_row = Adw.SwitchRow(title="Brightness Slider")
        self.brightness_row = brightness_row
        self._brightness_handler = brightness_row.connect("notify::active", self.on_brightness_toggle)
        monitors_group.add(brightness_row)
        # Only shown while the switch is on but the shell has not loaded the
        # extension yet (Wayland loads new extensions at login).
        brightness_pending = Adw.ActionRow(title="Finish Enabling",
                                           subtitle="The slider loads at your next login")
        brightness_logout = Gtk.Button(label="Log Out", valign=Gtk.Align.CENTER)
        brightness_logout.add_css_class("destructive-action")
        brightness_logout.connect("clicked", self.on_restart_session)
        brightness_pending.add_suffix(brightness_logout)
        monitors_group.add(brightness_pending)
        self.brightness_pending_row = brightness_pending
        self._refresh_brightness()
        page.add(monitors_group)

        notif_group = Adw.PreferencesGroup()
        notif_group.set_title("Notifications")
        notif_group.set_description("Turn off GNOME pop-ups that Settings has no switch for")
        screenshot_row = Adw.SwitchRow(title="Screenshot Notifications",
                                       subtitle="Show \u201cScreenshot captured\u201d after taking a screenshot")
        self.screenshot_notif_row = screenshot_row
        self._screenshot_notif_handler = screenshot_row.connect("notify::active", self.on_screenshot_notif_toggle)
        notif_group.add(screenshot_row)
        notif_pending = Adw.ActionRow(title="Finish Turning Off",
                                      subtitle="Takes effect at your next login")
        notif_logout = Gtk.Button(label="Log Out", valign=Gtk.Align.CENTER)
        notif_logout.add_css_class("destructive-action")
        notif_logout.connect("clicked", self.on_restart_session)
        notif_pending.add_suffix(notif_logout)
        notif_group.add(notif_pending)
        self.notif_pending_row = notif_pending
        self._refresh_notifications()
        page.add(notif_group)

        workspace_group = Adw.PreferencesGroup()
        workspace_group.set_title("Workspaces")
        workspace_group.set_description(
            "Choose which monitor Ctrl+Alt+Left/Right controls."
        )
        workspace_row = Adw.ActionRow()
        workspace_row.set_title("Workspace Monitor")
        workspace_row.set_subtitle(
            "Open the monitor menu. Your primary display, panel, and dock stay in place."
        )
        workspace_btn = Gtk.Button(label="Choose Monitor")
        workspace_btn.set_valign(Gtk.Align.CENTER)
        workspace_btn.connect("clicked", self.on_workspace_monitor)
        workspace_row.add_suffix(workspace_btn)
        workspace_row.set_activatable_widget(workspace_btn)
        all_row = Adw.ActionRow()
        all_row.set_title("All Displays Together")
        all_row.set_subtitle("Ctrl+Alt+Left/Right switches workspaces on every display.")
        all_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        all_row.add_suffix(all_switch)
        all_row.set_activatable_widget(all_switch)
        workspace_group.add(all_row)
        workspace_group.add(workspace_row)
        cycle_row = Adw.ActionRow()
        cycle_row.set_title("Cycle Monitors with Keyboard")
        cycle_row.set_subtitle("Ctrl+Alt+Up/Down chooses the display. Left/Right switches its workspace.")
        cycle_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        cycle_row.add_suffix(cycle_switch)
        cycle_row.set_activatable_widget(cycle_switch)
        try:
            schema_dir = pathlib.Path.home() / ".local/share/gnome-shell/extensions/workspace-monitor-mvp@ky.local/schemas"
            source = Gio.SettingsSchemaSource.new_from_directory(str(schema_dir), Gio.SettingsSchemaSource.get_default(), False)
            schema = source.lookup("org.gnome.shell.extensions.workspace-monitor", False)
            if schema is None:
                raise RuntimeError("Workspace Monitor update is not installed")
            self._workspace_cycle_settings = Gio.Settings.new_full(schema, None, None)
            self._workspace_cycle_settings.bind("cycle-monitors", cycle_switch, "active", Gio.SettingsBindFlags.DEFAULT)
            if not schema.has_key("all-displays"):
                raise RuntimeError("Workspace Monitor mode update is not installed")
            self._workspace_cycle_settings.bind("all-displays", all_switch, "active", Gio.SettingsBindFlags.DEFAULT)
            for control in [workspace_row, cycle_row]:
                self._workspace_cycle_settings.bind("all-displays", control, "sensitive",
                    Gio.SettingsBindFlags.GET | Gio.SettingsBindFlags.INVERT_BOOLEAN | Gio.SettingsBindFlags.NO_SENSITIVITY)
        except (GLib.Error, RuntimeError):
            all_row.set_sensitive(False)
            cycle_row.set_sensitive(False)
            cycle_row.set_subtitle("Install the Workspace Monitor update to enable this shortcut.")
        workspace_group.add(cycle_row)
        wm_prefs = Gio.Settings.new("org.gnome.desktop.wm.preferences")
        self._workspace_mutter = Gio.Settings.new("org.gnome.mutter")
        auto_row = Adw.SwitchRow()
        auto_row.set_title("Automatic Workspaces")
        auto_row.set_subtitle("GNOME adds and removes workspaces as you use them (always one empty at the end).")
        self._workspace_mutter.bind("dynamic-workspaces", auto_row, "active", Gio.SettingsBindFlags.DEFAULT)
        workspace_group.add(auto_row)
        count_row = Adw.SpinRow.new_with_range(1, 36, 1)
        count_row.set_title("Workspaces Available")
        count_row.set_subtitle("A fixed number of workspaces. Turn off Automatic Workspaces to use it.")
        wm_prefs.bind("num-workspaces", count_row, "value", Gio.SettingsBindFlags.DEFAULT)
        self._workspace_mutter.bind("dynamic-workspaces", count_row, "sensitive",
            Gio.SettingsBindFlags.GET | Gio.SettingsBindFlags.INVERT_BOOLEAN | Gio.SettingsBindFlags.NO_SENSITIVITY)
        self._workspace_prefs = wm_prefs
        workspace_group.add(count_row)
        page.add(workspace_group)

        # Screen Off group
        group = Adw.PreferencesGroup()
        group.set_title("Screen Off")
        group.set_description("Monitor power off timeout")

        row = Adw.ComboRow()
        row.set_title("Turn Off Monitor After")

        self.blank_options = [
            ("Never", 0),
            ("1 minute", 60),
            ("2 minutes", 120),
            ("3 minutes", 180),
            ("5 minutes", 300),
            ("10 minutes", 600),
            ("15 minutes", 900),
            ("30 minutes", 1800),
            ("1 hour", 3600),
            ("2 hours", 7200),
            ("3 hours", 10800),
            ("4 hours", 14400),
        ]

        model = Gtk.StringList()
        for label, _ in self.blank_options:
            model.append(label)
        row.set_model(model)

        # Current value
        settings = Gio.Settings.new("org.gnome.desktop.session")
        current = settings.get_uint("idle-delay")
        for i, (_, val) in enumerate(self.blank_options):
            if val == current:
                row.set_selected(i)
                break

        row.connect("notify::selected", self.on_blank_changed)
        group.add(row)

        # Apply DPMS monitor-off on startup to match current setting
        self._set_monitor_off(current)

        page.add(group)

        # Application group
        app_group = Adw.PreferencesGroup()
        app_group.set_title("Application")

        # Pin to dash toggle
        pin_row = Adw.SwitchRow()
        pin_row.set_title("Pin to Dash")
        pin_row.set_subtitle("Keep Ky Settings in the dock")
        pin_row.set_active(self.is_pinned_to_dash())
        pin_row.connect("notify::active", self.on_pin_toggle)
        app_group.add(pin_row)

        page.add(app_group)

        # Audio/Gaming group
        audio_group = Adw.PreferencesGroup()
        audio_group.set_title("Gaming")

        # Game auto-mute install row
        mc_install_row = Adw.ActionRow()
        mc_install_row.set_title("Game Auto-Mute Script")
        mc_install_row.set_subtitle("Covers Steam/Proton, Minecraft, Lutris, Heroic and Bottles")
        self.game_mute_btn = Gtk.Button(label="Installed" if self.is_game_mute_installed() else "Install")
        self.game_mute_btn.set_valign(Gtk.Align.CENTER)
        self.game_mute_btn.set_sensitive(not self.is_game_mute_installed())
        self.game_mute_btn.connect("clicked", self.on_game_mute_install)
        mc_install_row.add_suffix(self.game_mute_btn)
        audio_group.add(mc_install_row)

        # Game auto-mute toggle
        mc_mute_row = Adw.SwitchRow()
        mc_mute_row.set_title("Game Auto-Mute")
        mc_mute_row.set_subtitle("Mute any running game while its window is not focused")
        mc_mute_row.set_active(self.is_game_mute_enabled())
        mc_mute_row.set_sensitive(self.is_game_mute_installed())
        mc_mute_row.connect("notify::active", self.on_game_mute_toggle)
        audio_group.add(mc_mute_row)
        self.game_mute_row = mc_mute_row

        # Parallel to the row above rather than folded into it: the X11 path is
        # proven, this one is not, so it stays separately switchable until it is.
        wl_focus_row = Adw.SwitchRow()
        wl_focus_row.set_title("Wayland Focus (Experimental)")
        wl_focus_row.set_subtitle(self.WAYLAND_FOCUS_SUBTITLE)
        wl_focus_row.set_active(self.is_wayland_focus_enabled())
        wl_focus_row.set_sensitive(self.is_game_mute_installed())
        wl_focus_row.connect("notify::active", self.on_wayland_focus_toggle)
        audio_group.add(wl_focus_row)
        self.wayland_focus_row = wl_focus_row

        page.add(audio_group)

        # Dock group
        dock_group = Adw.PreferencesGroup()
        dock_group.set_title("Dock")

        minimize_row = Adw.SwitchRow()
        minimize_row.set_title("Minimize on Right-Click")
        pending = (self._is_dash_minimize_enabled() and
                   not self._is_dash_minimize_loaded())
        minimize_row.set_subtitle("Log out and back in to load the extension"
                                  if pending else self.DASH_MINIMIZE_SUBTITLE)
        minimize_row.set_active(self._is_dash_minimize_enabled())
        minimize_row.connect("notify::active", self.on_dash_minimize_toggle)
        dock_group.add(minimize_row)
        self.dash_minimize_row = minimize_row

        # Only shown while the toggle is on but the shell has not loaded the
        # extension yet, i.e. between the first switch-on and the next login.
        pending_row = Adw.ActionRow()
        pending_row.set_title("Finish Enabling")
        pending_row.set_subtitle("The extension loads at your next login")
        pending_btn = Gtk.Button(label="Log Out")
        pending_btn.set_valign(Gtk.Align.CENTER)
        pending_btn.add_css_class("destructive-action")
        pending_btn.connect("clicked", self.on_restart_session)
        pending_row.add_suffix(pending_btn)
        pending_row.set_visible(pending)
        dock_group.add(pending_row)
        self.dash_minimize_pending_row = pending_row

        # Ubuntu Dock settings, bound straight to its gsettings so the
        # switches follow changes made anywhere else too.
        dock_schema = Gio.SettingsSchemaSource.get_default().lookup(
            "org.gnome.shell.extensions.dash-to-dock", True)
        if dock_schema:
            self._dock_settings = Gio.Settings.new("org.gnome.shell.extensions.dash-to-dock")

            center_row = Adw.SwitchRow()
            center_row.set_title("Center Icons")
            center_row.set_subtitle("Keep the dock icons in the middle of the bar")
            self._dock_settings.bind("always-center-icons", center_row, "active",
                                     Gio.SettingsBindFlags.DEFAULT)
            dock_group.add(center_row)

            hide_row = Adw.SwitchRow()
            hide_row.set_title("Always Auto-Hide")
            hide_row.set_subtitle("Hide the dock even when no window is in the way")
            # Intellihide only hides when a window overlaps the dock; off means always hide.
            self._dock_settings.bind("intellihide", hide_row, "active",
                                     Gio.SettingsBindFlags.DEFAULT | Gio.SettingsBindFlags.INVERT_BOOLEAN)
            hide_row.connect("notify::active", self.on_dock_always_hide_toggle)
            dock_group.add(hide_row)

        page.add(dock_group)

        files_group = Adw.PreferencesGroup()
        files_group.set_title("Files")

        copy_path_row = Adw.SwitchRow(title="Copy Path on Right-Click")
        self.copy_path_row = copy_path_row
        self._copy_path_handler = copy_path_row.connect(
            "notify::active", self.on_copy_path_toggle)
        files_group.add(copy_path_row)
        self._refresh_copy_path()

        previews_row = Adw.SwitchRow(title="Picture Previews")
        self.previews_row = previews_row
        self._previews_handler = None
        self._refresh_previews()
        self._previews_handler = previews_row.connect("notify::active", self.on_previews_toggle)
        files_group.add(previews_row)

        page.add(files_group)

        self.stack.add_titled(page, "display", "Display")
        self.stack.get_page(page).set_icon_name("video-display-symbolic")

    def is_pinned_to_dash(self):
        """Check if app is in GNOME favorites."""
        try:
            settings = Gio.Settings.new("org.gnome.shell")
            favorites = settings.get_strv("favorite-apps")
            return "com.ky.settings.desktop" in favorites
        except:
            return False

    def on_pin_toggle(self, row, _):
        """Add or remove app from GNOME dash favorites."""
        if self._initializing:
            return
        try:
            settings = Gio.Settings.new("org.gnome.shell")
            favorites = list(settings.get_strv("favorite-apps"))

            if row.get_active():
                if "com.ky.settings.desktop" not in favorites:
                    favorites.append("com.ky.settings.desktop")
            else:
                if "com.ky.settings.desktop" in favorites:
                    favorites.remove("com.ky.settings.desktop")

            settings.set_strv("favorite-apps", favorites)
        except Exception as e:
            print(f"Error toggling pin: {e}")

    def _desktop_command(self, action, callback):
        process = Gio.Subprocess.new(
            ["/usr/bin/python3", str(pathlib.Path(ky_desktop.__file__).resolve()), action],
            Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
        self.hold()
        process.communicate_utf8_async(None, None, callback)

    def _refresh_desktop_status(self, *_):
        if not hasattr(self, "desktop_row") or getattr(self, "_desktop_busy", False):
            return
        if getattr(self, "_desktop_status_running", False):
            self._desktop_refresh_again = True
            return
        self._desktop_status_running = True
        try:
            self._desktop_command("status", self._desktop_status_done)
        except GLib.Error as exc:
            self._desktop_status_running = False
            self.desktop_status_row.set_subtitle(str(exc))

    def _desktop_status_done(self, process, result):
        try:
            _, stdout, stderr = process.communicate_utf8_finish(result)
            if not process.get_successful():
                raise RuntimeError(stderr.strip() or "Could not read preset status")
            data = json.loads(stdout)
            if getattr(self, "_desktop_busy", False):
                return
            self.desktop_row.handler_block(self._desktop_handler)
            try:
                self.desktop_row.set_active(data["managed"])
            finally:
                self.desktop_row.handler_unblock(self._desktop_handler)
            self.desktop_status_row.set_title("Preset: " + data["status"])
            details = data["errors"] + data["unavailable"] + data["pending"] + data["differences"]
            if details:
                text = "; ".join(ky_desktop.describe(x) for x in details[:3])
                if len(details) > 3:
                    text += f"; and {len(details) - 3} more"
            elif data["managed"]:
                text = "All preset settings match. OFF restores the state saved before applying."
            else:
                text = "Enable to apply the full preset and save your current setup."
            self.desktop_status_row.set_subtitle(text)
            self.desktop_reapply.set_label("Reapply" if data["managed"] else "Apply")
        except Exception as exc:
            self.desktop_status_row.set_title("Preset: Status unavailable")
            self.desktop_status_row.set_subtitle(str(exc))
        finally:
            self._desktop_status_running = False
            self.release()
            if getattr(self, "_desktop_refresh_again", False):
                self._desktop_refresh_again = False
                self._refresh_desktop_status()

    def _queue_desktop_refresh(self, *_):
        if self._initializing or getattr(self, "_desktop_busy", False):
            return
        if getattr(self, "_desktop_refresh_source", 0):
            GLib.source_remove(self._desktop_refresh_source)
        def refresh():
            self._desktop_refresh_source = 0
            self._refresh_desktop_status()
            return False
        self._desktop_refresh_source = GLib.timeout_add(300, refresh)

    def _wire_desktop_refresh(self):
        def visit(widget):
            if widget not in (self.desktop_row,):
                if isinstance(widget, (Adw.SwitchRow, Gtk.Switch)):
                    widget.connect("notify::active", self._queue_desktop_refresh)
                elif isinstance(widget, Adw.ComboRow):
                    widget.connect("notify::selected", self._queue_desktop_refresh)
                elif isinstance(widget, Gtk.Scale):
                    widget.connect("value-changed", self._queue_desktop_refresh)
            child = widget.get_first_child()
            while child:
                visit(child)
                child = child.get_next_sibling()
        visit(self.stack)

    def on_desktop_toggle(self, row, _):
        if not self._initializing:
            self._start_desktop_change("apply" if row.get_active() else "restore")

    def _start_desktop_change(self, action):
        if getattr(self, "_desktop_busy", False):
            return
        self._desktop_busy = True
        self.stack.set_sensitive(False)
        self.desktop_status_row.set_title("Applying preset…" if action == "apply" else "Restoring previous setup…")
        self.desktop_status_row.set_subtitle("Administrator authentication may be requested for system settings.")
        try:
            self._desktop_command(action, self._desktop_change_done)
        except GLib.Error as exc:
            self._desktop_busy = False
            self.stack.set_sensitive(True)
            self.desktop_status_row.set_subtitle(str(exc))

    def _desktop_change_done(self, process, result):
        try:
            _, stdout, stderr = process.communicate_utf8_finish(result)
            data = json.loads(stdout) if stdout.strip() else {}
            errors = data.get("errors", [])
            if not process.get_successful() and not errors:
                errors = [stderr.strip() or "The change could not be completed."]
            # Rebuild controls from the actual settings without firing their handlers.
            self._initializing = True
            visible = self.stack.get_visible_child_name()
            pages = self.stack.get_pages()
            children = [pages.get_item(i).get_child() for i in range(pages.get_n_items())]
            pc = self.stack.get_child_by_name("pc")
            for child in children:
                self.stack.remove(child)
            self.stack.add_titled(pc, "pc", "PC")
            self.stack.get_page(pc).set_icon_name("power-profile-performance-symbolic")
            for build in [self.add_display_page, self.add_effects_page, self.add_wireless_page,
                          self.add_keyboard_page]:
                build()
            self.add_privacy_page()
            self.stack.set_visible_child_name(visible)
            self._wire_desktop_refresh()
            if errors:
                dialog = Adw.MessageDialog(transient_for=self.win,
                    heading="Preset Needs Attention", body="\n".join(errors) +
                    "\n\nYour saved previous state has been kept. Use Reapply to retry, or turn the preset off to restore it.")
                dialog.add_response("ok", "OK")
                dialog.present()
        except Exception as exc:
            self.desktop_status_row.set_subtitle(str(exc))
        finally:
            self._initializing = False
            self._desktop_busy = False
            self.stack.set_sensitive(True)
            self.release()
            self._refresh_desktop_status()

    HIDE_TOP_BAR_UUID = "hidetopbar@mathieu.bidon.ca"

    def on_restart_session(self, button):
        """Log out with confirmation dialog."""
        dialog = Adw.MessageDialog(
            transient_for=self.win,
            heading="Log Out?",
            body="This will end your session. Unsaved work will be lost.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("logout", "Log Out")
        dialog.set_response_appearance("logout", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.connect("response", self._on_logout_response)
        dialog.present()

    def _on_logout_response(self, dialog, response):
        if response == "logout":
            subprocess.Popen(["gnome-session-quit", "--no-prompt"])

    def _is_hide_top_bar_enabled(self):
        """Check if Hide Top Bar extension is installed and active."""
        try:
            result = subprocess.run(
                ["gnome-extensions", "info", self.HIDE_TOP_BAR_UUID],
                capture_output=True, text=True, timeout=5
            )
            return "State: ACTIVE" in result.stdout or "State: ENABLED" in result.stdout
        except Exception:
            return False

    def _is_hide_top_bar_installed(self):
        """Check if Hide Top Bar extension is installed."""
        try:
            result = subprocess.run(
                ["gnome-extensions", "info", self.HIDE_TOP_BAR_UUID],
                capture_output=True, text=True, timeout=5
            )
            return result.returncode == 0
        except Exception:
            return False

    def _install_hide_top_bar_via_dbus(self):
        """Install Hide Top Bar via GNOME Shell dbus (triggers scan + enable)."""
        try:
            subprocess.run(
                ["gdbus", "call", "--session",
                 "--dest", "org.gnome.Shell.Extensions",
                 "--object-path", "/org/gnome/Shell/Extensions",
                 "--method", "org.gnome.Shell.Extensions.InstallRemoteExtension",
                 self.HIDE_TOP_BAR_UUID],
                capture_output=True, timeout=15
            )
            return True
        except Exception as e:
            print(f"Failed to install Hide Top Bar via dbus: {e}")
            return False

    def on_hide_top_bar_toggle(self, row, _pspec):
        """Enable or disable the Hide Top Bar extension."""
        if self._initializing:
            return
        enable = row.get_active()

        if enable and not self._is_hide_top_bar_installed():
            row.set_subtitle("Installing extension...")
            if not self._install_hide_top_bar_via_dbus():
                row.set_subtitle("Install failed — check internet connection")
                row.set_active(False)
                return
            # dbus install auto-enables, so we're done
            row.set_subtitle("Auto-hide the GNOME top bar")
            return

        action = "enable" if enable else "disable"
        try:
            subprocess.run(
                ["gnome-extensions", action, self.HIDE_TOP_BAR_UUID],
                capture_output=True, timeout=5
            )
        except Exception as e:
            print(f"Failed to {action} Hide Top Bar: {e}")
            row.set_active(not enable)
        row.set_subtitle("Auto-hide the GNOME top bar")

    DASH_MINIMIZE_UUID = "dash-minimize@ky.local"
    DASH_MINIMIZE_SUBTITLE = "Add a Minimize entry to dock icon right-click menus"

    @staticmethod
    def _is_extension_installed(uuid):
        """Files are on disk, whether or not the shell has loaded them."""
        return os.path.isdir(os.path.expanduser(
            f"~/.local/share/gnome-shell/extensions/{uuid}"))

    @staticmethod
    def _is_extension_loaded(uuid):
        """The running shell knows about it, so toggling takes effect now."""
        try:
            result = subprocess.run(
                ["gnome-extensions", "info", uuid],
                capture_output=True, text=True, timeout=5
            )
            return result.returncode == 0
        except Exception:
            return False

    @staticmethod
    def _is_extension_enabled(uuid):
        try:
            settings = Gio.Settings.new("org.gnome.shell")
            return uuid in settings.get_strv("enabled-extensions")
        except Exception:
            return False

    @staticmethod
    def _set_extension_enabled(uuid, enable):
        try:
            ky_desktop.extension_set(uuid, enable)
            return True
        except Exception as exc:
            print(f"Could not change extension {uuid}: {exc}")
            return False

    def on_dock_always_hide_toggle(self, row, _pspec):
        # Always-hide needs the dock's auto-hide on and the dock not pinned.
        if row.get_active():
            self._dock_settings.set_boolean("autohide", True)
            self._dock_settings.set_boolean("dock-fixed", False)

    def _is_dash_minimize_enabled(self):
        return self._is_extension_enabled(self.DASH_MINIMIZE_UUID)

    def _is_dash_minimize_loaded(self):
        return self._is_extension_loaded(self.DASH_MINIMIZE_UUID)

    def on_dash_minimize_toggle(self, row, _pspec):
        """Enable or disable the Dash Minimize extension."""
        if self._initializing:
            return
        enable = row.get_active()

        if enable and not self._is_extension_installed(self.DASH_MINIMIZE_UUID):
            row.set_subtitle("Not installed — run ./install.sh from the kysettings repo")
            row.set_active(False)
            return

        if not self._set_extension_enabled(self.DASH_MINIMIZE_UUID, enable):
            row.set_active(not enable)
            row.set_subtitle(self.DASH_MINIMIZE_SUBTITLE)
            return

        pending = enable and not self._is_dash_minimize_loaded()
        row.set_subtitle("Log out and back in to load the extension"
                         if pending else self.DASH_MINIMIZE_SUBTITLE)
        self.dash_minimize_pending_row.set_visible(pending)

    def is_game_mute_installed(self):
        """Check if the game auto-mute script is installed."""
        return os.path.exists(GAME_MUTE_SCRIPT)

    def is_game_mute_running(self):
        """True if the daemon holds its single-instance lock.

        Deliberately not `pgrep -f`: that matches any command line which merely
        mentions the script, which made the switch read as "on" while nothing
        was actually running.
        """
        try:
            fd = os.open(GAME_MUTE_LOCK, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            return False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)

    def game_mute_pid(self):
        """PID recorded by the running daemon, or None."""
        try:
            return int(GAME_MUTE_LOCK.read_text().strip())
        except (OSError, ValueError):
            return None

    def stop_game_mute(self):
        """Stop the daemon by PID so it can unmute what it muted."""
        pid = self.game_mute_pid()
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    def is_game_mute_enabled(self):
        """The switch is on if the daemon runs now or is set to run at login."""
        return GAME_MUTE_AUTOSTART.exists() or self.is_game_mute_running()

    def set_game_mute_autostart(self, enabled):
        """Add or remove the autostart entry so the toggle survives a reboot."""
        try:
            if enabled:
                GAME_MUTE_AUTOSTART.parent.mkdir(parents=True, exist_ok=True)
                GAME_MUTE_AUTOSTART.write_text(
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    "Name=Game Auto-Mute\n"
                    "Comment=Mute games while their window is not focused\n"
                    f"Exec={GAME_MUTE_SCRIPT}\n"
                    "X-GNOME-Autostart-enabled=true\n"
                    "NoDisplay=true\n"
                )
            else:
                GAME_MUTE_AUTOSTART.unlink(missing_ok=True)
        except Exception as e:
            print(f"Failed to update game auto-mute autostart: {e}")

    def on_game_mute_install(self, button):
        """Install the game auto-mute script and its dependencies."""
        button.set_sensitive(False)
        button.set_label("Installing...")

        # xprop/xdotool come from x11-utils and xdotool
        for tool, pkg in (("xprop", "x11-utils"), ("xdotool", "xdotool")):
            try:
                subprocess.run(["which", tool], check=True, capture_output=True)
            except subprocess.CalledProcessError:
                subprocess.Popen(
                    ["pkexec", "apt", "install", "-y", pkg],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

        os.makedirs(os.path.dirname(GAME_MUTE_SCRIPT), exist_ok=True)
        with open(GAME_MUTE_SCRIPT, "w") as f:
            f.write(GAME_MUTE_SCRIPT_SOURCE)
        os.chmod(GAME_MUTE_SCRIPT, 0o755)

        GLib.timeout_add(3000, self._game_mute_install_done)

    def _game_mute_install_done(self):
        if self.is_game_mute_installed():
            self.game_mute_btn.set_label("Installed")
            self.game_mute_row.set_sensitive(True)
        else:
            self.game_mute_btn.set_label("Install")
            self.game_mute_btn.set_sensitive(True)
        return False

    KY_FOCUS_UUID = "ky-focus@ky.local"
    WAYLAND_FOCUS_SUBTITLE = "Also mute Wayland-native games, not just Xwayland ones"

    def is_wayland_focus_enabled(self):
        return GAME_MUTE_WAYLAND_FLAG.exists()

    def on_wayland_focus_toggle(self, row, _pspec):
        """Opt in to the shell-backed focus source for game auto-mute.

        Two things have to line up: the flag the daemon reads, and the ky-focus
        extension that answers it. Turning this off removes both, which puts the
        daemon back on the X11 path it has always used.
        """
        if self._initializing:
            return
        enable = row.get_active()

        try:
            if enable:
                GAME_MUTE_WAYLAND_FLAG.parent.mkdir(parents=True, exist_ok=True)
                GAME_MUTE_WAYLAND_FLAG.touch()
            else:
                GAME_MUTE_WAYLAND_FLAG.unlink(missing_ok=True)
        except Exception as e:
            print(f"Failed to update Wayland focus flag: {e}")
            row.set_active(not enable)
            return

        self._set_extension_enabled(self.KY_FOCUS_UUID, enable)

        # The daemon picks the flag up per-check, but it decides at startup
        # whether to watch the shell's FocusChanged signal, so restart it to get
        # instant reactions instead of waiting for the next poll.
        if self.is_game_mute_running():
            self.stop_game_mute()
            subprocess.Popen(
                [GAME_MUTE_SCRIPT],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        if enable and not self._is_extension_loaded(self.KY_FOCUS_UUID):
            row.set_subtitle("Log out and back in to load the focus helper")
        else:
            row.set_subtitle(self.WAYLAND_FOCUS_SUBTITLE)

    def on_game_mute_toggle(self, row, _):
        if self._initializing:
            return
        try:
            if row.get_active():
                ky_desktop.game_mute_feature().apply()
            else:
                self.set_game_mute_autostart(False)
                ky_desktop.mute_set(False)
        except Exception as exc:
            row.set_subtitle(str(exc))
        self._queue_desktop_refresh()


    # =========================================================================
    # EFFECTS PAGE
    # =========================================================================

    def add_effects_page(self):
        page = Adw.PreferencesPage()
        page.set_title("Effects")

        bms_installed = self._is_blur_my_shell_installed()

        # ── Group: Blur my Shell ─────────────────────────────────────────────
        bms_group = Adw.PreferencesGroup()
        bms_group.set_title("Blur my Shell")
        bms_group.set_description("Open-source GNOME extension for frosted glass effects")

        bms_row = Adw.ActionRow()
        bms_row.set_title("Extension Status")
        if bms_installed:
            bms_row.set_subtitle("Installed and active" if self._is_extension_enabled("blur-my-shell@aunetx")
                                 else "Installed; extension is disabled")
            ok_icon = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
            ok_icon.add_css_class("success")
            ok_icon.set_valign(Gtk.Align.CENTER)
            bms_row.add_suffix(ok_icon)
        else:
            bms_row.set_subtitle("Required for effects — installs via pip + gnome-extensions")
            self.bms_install_btn = Gtk.Button(label="Install")
            self.bms_install_btn.set_valign(Gtk.Align.CENTER)
            self.bms_install_btn.add_css_class("suggested-action")
            self.bms_install_btn.connect("clicked", self.on_blur_my_shell_install)
            bms_row.add_suffix(self.bms_install_btn)
        bms_group.add(bms_row)
        page.add(bms_group)

        # ── Group: Application Windows ───────────────────────────────────────
        app_group = Adw.PreferencesGroup()
        app_group.set_title("Application Windows")
        app_group.set_description("Blur and transparency for all open windows")
        app_group.set_sensitive(bms_installed)

        app_blur_row = Adw.SwitchRow()
        app_blur_row.set_title("Enable Window Effects")
        app_blur_row.set_subtitle("Apply blur and transparency to all app windows")
        app_blur_row.set_active(self._bms_get_bool("applications", "blur"))
        app_blur_row.connect("notify::active", self.on_app_effects_toggle)
        app_group.add(app_blur_row)

        # Blur amount slider
        blur_row = Adw.ActionRow()
        blur_row.set_title("Blur Amount")
        blur_row.set_subtitle("Radius of the frosted glass blur")
        blur_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 50, 1)
        blur_scale.set_value(self._bms_get_int("applications", "sigma"))
        blur_scale.set_size_request(220, -1)
        blur_scale.set_valign(Gtk.Align.CENTER)
        blur_scale.set_draw_value(True)
        blur_scale.add_mark(0,  Gtk.PositionType.BOTTOM, "Off")
        blur_scale.add_mark(50, Gtk.PositionType.BOTTOM, "Max")
        blur_scale.connect("value-changed", self.on_blur_sigma_changed)
        blur_row.add_suffix(blur_scale)
        app_group.add(blur_row)

        # Transparency slider
        trans_row = Adw.ActionRow()
        trans_row.set_title("Transparency")
        trans_row.set_subtitle("How see-through windows appear")
        trans_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 5)
        opacity_raw = self._bms_get_int("applications", "opacity")
        trans_scale.set_value(round((255 - opacity_raw) / 255 * 100))
        trans_scale.set_size_request(220, -1)
        trans_scale.set_valign(Gtk.Align.CENTER)
        trans_scale.set_draw_value(True)
        trans_scale.set_format_value_func(lambda _, v: f"{int(v)}%")
        trans_scale.add_mark(0,   Gtk.PositionType.BOTTOM, "Solid")
        trans_scale.add_mark(100, Gtk.PositionType.BOTTOM, "Clear")
        trans_scale.connect("value-changed", self.on_transparency_changed)
        trans_row.add_suffix(trans_scale)
        app_group.add(trans_row)

        page.add(app_group)

        # ── Group: Panel & Overview ──────────────────────────────────────────
        panel_group = Adw.PreferencesGroup()
        panel_group.set_title("Panel and Overview")
        panel_group.set_description("Blur effects for the top bar and activities overview")
        panel_group.set_sensitive(bms_installed)

        panel_row = Adw.SwitchRow()
        panel_row.set_title("Blur Top Bar")
        panel_row.set_subtitle("Frosted glass on the GNOME top bar")
        panel_row.set_active(self._bms_get_bool("panel", "blur"))
        panel_row.connect("notify::active", self.on_panel_blur_toggle)
        panel_group.add(panel_row)

        overview_row = Adw.SwitchRow()
        overview_row.set_title("Blur Overview")
        overview_row.set_subtitle("Blur the desktop when pressing Super")
        overview_row.set_active(self._bms_get_bool("overview", "blur"))
        overview_row.connect("notify::active", self.on_overview_blur_toggle)
        panel_group.add(overview_row)

        page.add(panel_group)

        self.stack.add_titled(page, "effects", "Effects")
        self.stack.get_page(page).set_icon_name("preferences-other-symbolic")

    # ── Blur my Shell helpers ─────────────────────────────────────────────────

    def _is_blur_my_shell_installed(self):
        try:
            result = subprocess.run(
                ["gnome-extensions", "list"],
                capture_output=True, text=True, timeout=5
            )
            return "blur-my-shell@aunetx" in result.stdout
        except Exception:
            return False

    def _bms_schema(self, sub):
        """Return a Settings object for a BMS sub-schema, or None if not installed."""
        schema_id = f"org.gnome.shell.extensions.blur-my-shell.{sub}"
        try:
            return ky_desktop.settings(schema_id)
        except RuntimeError:
            return None

    def _bms_get_bool(self, sub, key):
        s = self._bms_schema(sub)
        return s.get_boolean(key) if s else False

    def _bms_get_int(self, sub, key):
        s = self._bms_schema(sub)
        return s.get_int(key) if s else 0

    def _bms_set_bool(self, sub, key, value):
        s = self._bms_schema(sub)
        if s:
            ky_desktop.put(f"org.gnome.shell.extensions.blur-my-shell.{sub}", key, value)
            if value:
                ky_desktop.extension_set("blur-my-shell@aunetx", True)

    def _bms_set_int(self, sub, key, value):
        s = self._bms_schema(sub)
        if s:
            s.set_int(key, value)

    # ── Effects event handlers ────────────────────────────────────────────────

    def on_app_effects_toggle(self, row, _):
        self._bms_set_bool("applications", "blur", row.get_active())

    def on_blur_sigma_changed(self, scale):
        self._bms_set_int("applications", "sigma", int(scale.get_value()))

    def on_transparency_changed(self, scale):
        opacity = round((100 - scale.get_value()) / 100 * 255)
        self._bms_set_int("applications", "opacity", opacity)

    def on_panel_blur_toggle(self, row, _):
        self._bms_set_bool("panel", "blur", row.get_active())

    def on_overview_blur_toggle(self, row, _):
        self._bms_set_bool("overview", "blur", row.get_active())

    def on_blur_my_shell_install(self, button):
        button.set_sensitive(False)
        button.set_label("Installing…")
        import threading
        threading.Thread(target=self._install_blur_my_shell, daemon=True).start()

    def _install_blur_my_shell(self):
        import shutil
        try:
            # Install gnome-extensions-cli (provides `gext`) if not present
            if not shutil.which("gext") and not os.path.exists(os.path.expanduser("~/.local/bin/gext")):
                subprocess.run(
                    ["pip3", "install", "--user", "--quiet", "gnome-extensions-cli"],
                    capture_output=True, timeout=90
                )
            gext = shutil.which("gext") or os.path.expanduser("~/.local/bin/gext")
            subprocess.run([gext, "install", "blur-my-shell@aunetx"],
                           capture_output=True, timeout=90)
            subprocess.run(["gnome-extensions", "enable", "blur-my-shell@aunetx"],
                           capture_output=True, timeout=10)
            success = self._is_blur_my_shell_installed()
        except Exception:
            success = False
        GLib.idle_add(self._blur_install_done, success)

    def _blur_install_done(self, success):
        if success:
            self.bms_install_btn.set_label("Installed — log out to activate")
            self.bms_install_btn.add_css_class("success")
        else:
            self.bms_install_btn.set_label("Install")
            self.bms_install_btn.set_sensitive(True)
        return False

    def add_wireless_page(self):
        page = Adw.PreferencesPage()
        page.set_title("Wireless")

        # Wifi group
        wifi_group = Adw.PreferencesGroup()
        wifi_group.set_title("Wifi")

        wifi_reset_row = Adw.ActionRow()
        wifi_reset_row.set_title("reset")
        wifi_reset_row.set_subtitle(self._wifi_reset_subtitle())
        wifi_reset_btn = Gtk.Button(label="Reset")
        wifi_reset_btn.set_valign(Gtk.Align.CENTER)
        wifi_reset_btn.set_sensitive(os.path.exists(WIFI_RESET))
        wifi_reset_btn.connect("clicked", self.on_wifi_reset)
        wifi_reset_row.add_suffix(wifi_reset_btn)
        wifi_group.add(wifi_reset_row)
        self.wifi_reset_row = wifi_reset_row

        page.add(wifi_group)

        # Bluetooth group
        bt_group = Adw.PreferencesGroup()
        bt_group.set_title("Bluetooth")

        bt_power_row = Adw.SwitchRow()
        bt_power_row.set_title("Bluetooth")
        bt_power_row.set_subtitle("Turn adapter on or off")
        bt_power_row.set_active(self.is_bluetooth_powered())
        bt_power_row.connect("notify::active", self.on_bluetooth_power_toggle)
        bt_group.add(bt_power_row)
        self.bt_power_row = bt_power_row

        bt_reset_row = Adw.ActionRow()
        bt_reset_row.set_title("Reset Adapter")
        bt_reset_row.set_subtitle("Reset adapter, scan, and reconnect devices")
        bt_reset_btn = Gtk.Button(label="Reset")
        bt_reset_btn.set_valign(Gtk.Align.CENTER)
        bt_reset_btn.connect("clicked", self.on_bluetooth_reset)
        bt_reset_row.add_suffix(bt_reset_btn)
        bt_group.add(bt_reset_row)

        page.add(bt_group)

        # PDANet+ Proxy group
        pda_group = Adw.PreferencesGroup()
        pda_group.set_title("PDANet+ Proxy")
        pda_group.set_description("Route traffic through PDANet+ WiFi tether")

        # System proxy toggle (gsettings — browsers, GUI apps, CLI tools)
        pda_toggle_row = Adw.SwitchRow()
        pda_toggle_row.set_title("PDANet+ Proxy")
        pda_toggle_row.set_subtitle("192.168.49.1:8000 — system proxy via tether")
        pda_toggle_row.set_active(self.is_pdanet_proxy_active())
        pda_toggle_row.connect("notify::active", self.on_pdanet_proxy_toggle)
        pda_group.add(pda_toggle_row)
        self.pda_toggle_row = pda_toggle_row

        # Redsocks — transparent proxy for ALL TCP traffic
        pda_redsocks_toggle = Adw.SwitchRow()
        pda_redsocks_toggle.set_title("Transparent Proxy (redsocks)")
        if self.is_redsocks_installed():
            pda_redsocks_toggle.set_subtitle("All TCP traffic via iptables — captures every app")
            pda_redsocks_toggle.set_active(self.is_redsocks_proxy_running())
        else:
            pda_redsocks_toggle.set_subtitle("redsocks missing — run ./install.sh to fix")
            pda_redsocks_toggle.set_sensitive(False)
        pda_redsocks_toggle.connect("notify::active", self.on_redsocks_proxy_toggle)
        pda_group.add(pda_redsocks_toggle)
        self.pda_redsocks_toggle = pda_redsocks_toggle

        page.add(pda_group)
        self.stack.add_titled(page, "wireless", "Wireless")
        self.stack.get_page(page).set_icon_name("network-wireless-symbolic")

    def _wifi_reset_subtitle(self):
        """Idle subtitle for the reset row: the last result, if any."""
        if not os.path.exists(WIFI_RESET):
            return "Not installed. Run ./install.sh"
        try:
            with open(WIFI_RESET_STATUS) as f:
                last = f.read().strip()
        except OSError:
            last = ""
        if last.startswith(("OK", "POOR", "FAILED")):
            return f"Last reset: {last}"
        return "Reset the Wi-Fi driver, adapter hardware, and connection"

    def on_wifi_reset(self, button):
        """Full Wi-Fi reset: driver stack, adapter hardware, services, reconnect."""
        button.set_sensitive(False)
        button.set_label("Resetting...")
        self.wifi_reset_row.set_subtitle("Waiting for your password...")
        self._wifi_reset_started = datetime.now().timestamp()
        self._wifi_reset_proc = subprocess.Popen(
            ["pkexec", WIFI_RESET],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        GLib.timeout_add(1000, self._wifi_reset_poll, button)

    def _wifi_reset_status(self):
        """This run's progress or result line from wifi-reset ("" if none yet)."""
        try:
            if os.path.getmtime(WIFI_RESET_STATUS) < self._wifi_reset_started - 1:
                return ""  # left over from an earlier run
            with open(WIFI_RESET_STATUS) as f:
                return f.read().strip()
        except OSError:
            return ""

    def _wifi_reset_poll(self, button):
        ret = self._wifi_reset_proc.poll()
        status = self._wifi_reset_status()
        if ret is None:
            if status:
                elapsed = int(datetime.now().timestamp() - self._wifi_reset_started)
                self.wifi_reset_row.set_subtitle(status)
                button.set_label(f"Resetting... ({elapsed}s)")
            return True  # wifi-reset bounds its own waits
        button.set_sensitive(True)
        if ret in (126, 127) and not status:
            # pkexec: password dialog dismissed (126) or not authorized (127)
            self.wifi_reset_row.set_subtitle("Not run: the password dialog was cancelled")
            button.set_label("Reset")
            return False
        self.wifi_reset_row.set_subtitle(status or f"wifi-reset stopped with code {ret}")
        button.set_label({0: "Reset ✓", 2: "Reset (weak)"}.get(ret, "Reset ✗"))
        GLib.timeout_add(8000, self._wifi_reset_label_clear, button)
        return False

    def _wifi_reset_label_clear(self, button):
        button.set_label("Reset")
        return False

    def is_bluetooth_powered(self):
        """Check if Bluetooth adapter is powered on."""
        try:
            result = subprocess.run(
                ["bluetoothctl", "show"],
                capture_output=True, text=True, timeout=5
            )
            return "Powered: yes" in result.stdout
        except:
            return False

    def on_bluetooth_power_toggle(self, row, _):
        """Toggle Bluetooth adapter power."""
        if self._initializing:
            return
        state = "on" if row.get_active() else "off"
        subprocess.run(
            ["bluetoothctl", "power", state],
            capture_output=True, timeout=5
        )

    def on_bluetooth_reset(self, button):
        """Full reset: adapter reset + scan + reconnect paired devices."""
        button.set_sensitive(False)
        button.set_label("Resetting...")
        self._bt_reset_proc = subprocess.Popen(
            ["pkexec", os.path.expanduser("~/.local/bin/bt-reset")],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Poll every 2s until the process finishes (up to 60s)
        self._bt_reset_polls = 0
        GLib.timeout_add(2000, self._bluetooth_reset_poll, button)

    def _bluetooth_reset_poll(self, button):
        self._bt_reset_polls += 1
        ret = self._bt_reset_proc.poll()
        if ret is None and self._bt_reset_polls < 30:
            # Still running — update label with elapsed time
            elapsed = self._bt_reset_polls * 2
            button.set_label(f"Resetting... ({elapsed}s)")
            return True  # keep polling
        # Done (or timed out)
        button.set_sensitive(True)
        # Check if A2DP came up by reading the log
        try:
            log = open("/tmp/bt-reset.log").read()
            if "A2DP transport verified OK" in log:
                button.set_label("Reset ✓")
            else:
                button.set_label("Reset (no A2DP)")
        except Exception:
            button.set_label("Reset")
        self._bluetooth_refresh_state()
        GLib.timeout_add(5000, self._bluetooth_reset_label_clear, button)
        return False

    def _bluetooth_reset_label_clear(self, button):
        button.set_label("Reset")
        return False

    def _bluetooth_refresh_state(self):
        powered = self.is_bluetooth_powered()
        self.bt_power_row.set_active(powered)
        return False

    # === PDANET+ PROXY FUNCTIONS ===
    def is_redsocks_installed(self):
        """Check if redsocks is installed."""
        try:
            result = subprocess.run(["which", "redsocks"], capture_output=True)
            return result.returncode == 0
        except:
            return False


    def is_redsocks_proxy_running(self):
        """Check if redsocks transparent proxy is active (no root needed)."""
        try:
            result = subprocess.run(
                [os.path.expanduser("~/.local/bin/pdanet-proxy"), "status"],
                capture_output=True, text=True, timeout=5
            )
            return "running" in result.stdout
        except:
            return False

    def on_redsocks_proxy_toggle(self, row, _):
        """Start or stop the redsocks transparent proxy."""
        if self._initializing:
            return
        script = os.path.expanduser("~/.local/bin/pdanet-proxy")
        if row.get_active():
            self._redsocks_action = "start"
            self._redsocks_proc = subprocess.Popen(
                ["pkexec", script, "start"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        else:
            self._redsocks_action = "stop"
            self._redsocks_proc = subprocess.Popen(
                ["pkexec", script, "stop"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        GLib.timeout_add(500, self._redsocks_poll, row)

    def _redsocks_poll(self, row):
        """Poll until pkexec process finishes, then verify."""
        if hasattr(self, '_redsocks_proc') and self._redsocks_proc:
            rc = self._redsocks_proc.poll()
            if rc is None:
                # Still running (user typing password) — check again in 500ms
                return True

            output = ""
            try:
                output = self._redsocks_proc.stdout.read().decode(errors='replace')
            except Exception:
                pass

            running = self.is_redsocks_proxy_running()
            wanted = self._redsocks_action == "start"

            if running != wanted:
                self._initializing = True
                row.set_active(running)
                self._initializing = False
                msg = output.strip() if output.strip() else (
                    "Could not start proxy. Is PDANet WiFi connected?"
                    if wanted else "Could not stop proxy."
                )
                dialog = Adw.MessageDialog(
                    transient_for=self.win,
                    heading="Proxy Error",
                    body=msg,
                )
                dialog.add_response("ok", "OK")
                dialog.present()
        return False

    _PDANET_PROXY_HOST = "192.168.49.1"
    _PDANET_PROXY_PORT = 8000
    _PDANET_IGNORE_HOSTS = "['localhost', '127.0.0.0/8', '::1', '192.168.49.*']"
    _PDANET_ENV_FILE = os.path.expanduser("~/.proxy_env")

    def is_pdanet_proxy_active(self):
        """Check if GNOME system proxy is set to PDANet+."""
        try:
            result = subprocess.run(
                ["gsettings", "get", "org.gnome.system.proxy", "mode"],
                capture_output=True, text=True, timeout=5
            )
            if "'manual'" not in result.stdout:
                return False
            result = subprocess.run(
                ["gsettings", "get", "org.gnome.system.proxy.http", "host"],
                capture_output=True, text=True, timeout=5
            )
            return self._PDANET_PROXY_HOST in result.stdout
        except:
            return False

    def on_pdanet_proxy_toggle(self, row, _):
        """Toggle PDANet+ system proxy via GNOME gsettings."""
        if self._initializing:
            return
        if row.get_active():
            self._pdanet_proxy_enable()
        else:
            self._pdanet_proxy_disable()

    def _pdanet_proxy_enable(self):
        """Set GNOME system proxy + env vars for CLI tools."""
        host = self._PDANET_PROXY_HOST
        port = str(self._PDANET_PROXY_PORT)
        proxy_url = f"http://{host}:{port}"

        # 1. GNOME system proxy (browsers, GUI apps)
        cmds = [
            ["gsettings", "set", "org.gnome.system.proxy", "mode", "manual"],
            ["gsettings", "set", "org.gnome.system.proxy.http", "host", host],
            ["gsettings", "set", "org.gnome.system.proxy.http", "port", port],
            ["gsettings", "set", "org.gnome.system.proxy.https", "host", host],
            ["gsettings", "set", "org.gnome.system.proxy.https", "port", port],
            ["gsettings", "set", "org.gnome.system.proxy", "ignore-hosts", self._PDANET_IGNORE_HOSTS],
        ]
        for cmd in cmds:
            subprocess.run(cmd, capture_output=True, timeout=5)

        # 2. Env var file sourced by shells (curl, wget, git, apt, pip, etc.)
        no_proxy = "localhost,127.0.0.0/8,::1,192.168.49.*"
        env_content = (
            f'export http_proxy="{proxy_url}"\n'
            f'export https_proxy="{proxy_url}"\n'
            f'export HTTP_PROXY="{proxy_url}"\n'
            f'export HTTPS_PROXY="{proxy_url}"\n'
            f'export no_proxy="{no_proxy}"\n'
            f'export NO_PROXY="{no_proxy}"\n'
        )
        try:
            with open(self._PDANET_ENV_FILE, "w") as f:
                f.write(env_content)
        except Exception:
            pass

        # Ensure bashrc sources the env file
        self._ensure_bashrc_hook()

        # 3. apt proxy (needs its own config)
        apt_conf = f'Acquire::http::Proxy "{proxy_url}";\nAcquire::https::Proxy "{proxy_url}";\n'
        try:
            # Piped to tee rather than interpolated into `pkexec bash -c`: the
            # content never becomes shell syntax, so it cannot break out of the
            # quoting and run as root. Host and port are constants today, but
            # this stops being safe the moment they are made editable.
            subprocess.run(
                ["pkexec", "tee", "/etc/apt/apt.conf.d/99pdanet-proxy"],
                input=apt_conf, text=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10,
            )
        except Exception:
            pass

    def _pdanet_proxy_disable(self):
        """Reset all proxy settings to defaults."""
        # 1. GNOME system proxy
        cmds = [
            ["gsettings", "set", "org.gnome.system.proxy", "mode", "none"],
            ["gsettings", "reset", "org.gnome.system.proxy.http", "host"],
            ["gsettings", "reset", "org.gnome.system.proxy.http", "port"],
            ["gsettings", "reset", "org.gnome.system.proxy.https", "host"],
            ["gsettings", "reset", "org.gnome.system.proxy.https", "port"],
            ["gsettings", "reset", "org.gnome.system.proxy", "ignore-hosts"],
        ]
        for cmd in cmds:
            subprocess.run(cmd, capture_output=True, timeout=5)

        # 2. Remove env var file
        try:
            os.remove(self._PDANET_ENV_FILE)
        except FileNotFoundError:
            pass

        # 3. Remove apt proxy config
        try:
            subprocess.run(
                ["pkexec", "rm", "-f", "/etc/apt/apt.conf.d/99pdanet-proxy"],
                capture_output=True, timeout=10,
            )
        except Exception:
            pass

    def _ensure_bashrc_hook(self):
        """Add proxy_env source line to ~/.bashrc if not already present."""
        bashrc = os.path.expanduser("~/.bashrc")
        hook = '[ -f ~/.proxy_env ] && . ~/.proxy_env'
        try:
            existing = ""
            if os.path.exists(bashrc):
                with open(bashrc, "r") as f:
                    existing = f.read()
            if hook not in existing:
                with open(bashrc, "a") as f:
                    f.write(f"\n# PDANet proxy env vars (managed by kysettings)\n{hook}\n")
        except Exception:
            pass

    def on_workspace_monitor(self, button):
        try:
            subprocess.Popen([os.path.expanduser("~/.local/bin/workspace-monitor")])
        except OSError as error:
            dialog = Adw.MessageDialog(
                transient_for=self.win,
                heading="Could Not Open Workspace Monitor",
                body=str(error),
            )
            dialog.add_response("close", "Close")
            dialog.present()

    def on_blank_changed(self, row, _):
        if self._initializing:
            return
        _, seconds = self.blank_options[row.get_selected()]
        # Set GNOME idle-delay (controls when screen action triggers)
        Gio.Settings.new("org.gnome.desktop.session").set_uint("idle-delay", seconds)
        # Use DPMS to power off the monitor (not just blank)
        self._set_monitor_off(seconds)

    def _set_monitor_off(self, seconds):
        """Configure DPMS to turn monitor OFF instead of just blanking."""
        # Disable screensaver blanking — we want DPMS power off instead
        subprocess.run(
            ["gsettings", "set", "org.gnome.desktop.screensaver", "idle-activation-enabled", "false"],
            capture_output=True, timeout=5
        )
        # Disable idle dimming
        subprocess.run(
            ["gsettings", "set", "org.gnome.settings-daemon.plugins.power", "idle-dim", "false"],
            capture_output=True, timeout=5
        )
        if seconds == 0:
            # "Never" — disable DPMS entirely
            subprocess.run(["xset", "dpms", "0", "0", "0"], capture_output=True, timeout=5)
            subprocess.run(["xset", "-dpms"], capture_output=True, timeout=5)
        else:
            # Set DPMS: no standby, no suspend, off after <seconds>
            subprocess.run(["xset", "dpms", "0", "0", str(seconds)], capture_output=True, timeout=5)
            subprocess.run(["xset", "+dpms"], capture_output=True, timeout=5)

    def add_keyboard_page(self):
        page = Adw.PreferencesPage()
        page.set_title("Keyboard")

        super_group = Adw.PreferencesGroup(title="Super Key")
        super_row = Adw.SwitchRow(title="Keychron Super Key")
        self.keychron_super_row = super_row
        self._keychron_super_handler = None
        self._refresh_keychron_super()
        self._keychron_super_handler = super_row.connect(
            "notify::active", self.on_keychron_super_toggle)
        super_group.add(super_row)
        page.add(super_group)

        # Shortcuts group
        group = Adw.PreferencesGroup()
        group.set_title("Custom Shortcuts")
        group.set_description("Quick typing shortcuts")

        # Type Date toggle
        row = Adw.SwitchRow()
        row.set_title("Type Date")
        row.set_subtitle("Ctrl + Alt + . copies YYYY-MM-DD HH:MM:SS to clipboard")

        # Check if keybinding exists
        row.set_active(self.has_keybinding("ky-insert-date"))
        row.connect("notify::active", self.on_date_toggle)

        group.add(row)

        # Screenshot toggle
        ss_row = Adw.SwitchRow()
        ss_row.set_title("Screenshot Shortcuts")
        ss_row.set_subtitle(
            "Ctrl + Shift + S or Super + Shift + S opens screenshot selection")
        screenshot_settings = Gio.Settings.new("org.gnome.shell.keybindings")
        bindings = list(screenshot_settings.get_strv("show-screenshot-ui"))
        ss_row.set_active(all(binding in bindings
                              for binding in SCREENSHOT_BINDINGS))
        ss_row.connect("notify::active", self.on_screenshot_toggle)
        group.add(ss_row)

        page.add(group)

        # Speech to Text group
        stt_group = Adw.PreferencesGroup()
        stt_group.set_title("Speech to Text")
        stt_group.set_description("Dictate into any window using Speech Note")

        # Install row
        stt_install_row = Adw.ActionRow()
        stt_install_row.set_title("Speech Note")
        stt_install_row.set_subtitle("Offline speech-to-text engine (Flatpak)")
        self.stt_install_btn = Gtk.Button(label="Installed" if self.is_speech_note_installed() else "Install")
        self.stt_install_btn.set_valign(Gtk.Align.CENTER)
        self.stt_install_btn.set_sensitive(not self.is_speech_note_installed())
        self.stt_install_btn.connect("clicked", self.on_speech_note_install)
        stt_install_row.add_suffix(self.stt_install_btn)
        stt_group.add(stt_install_row)

        # Speech Lock install row
        sl_install_row = Adw.ActionRow()
        sl_install_row.set_title("Speech Lock Script")
        sl_install_row.set_subtitle("Locks dictation to one window (requires xdotool, xclip)")
        self.sl_install_btn = Gtk.Button(label="Installed" if self.is_speech_lock_installed() else "Install")
        self.sl_install_btn.set_valign(Gtk.Align.CENTER)
        self.sl_install_btn.set_sensitive(not self.is_speech_lock_installed())
        self.sl_install_btn.connect("clicked", self.on_speech_lock_install)
        sl_install_row.add_suffix(self.sl_install_btn)
        stt_group.add(sl_install_row)

        # Speech Lock run button
        sl_run_row = Adw.ActionRow()
        sl_run_row.set_title("Run Speech Lock")
        sl_run_row.set_subtitle(
            "Opens a terminal. Click target window, then dictate "
            "in Speech Note (clipboard mode). Text auto-pastes into "
            "the locked window. X11 only."
        )
        self.sl_run_btn = Gtk.Button(label="Run")
        self.sl_run_btn.set_valign(Gtk.Align.CENTER)
        self.sl_run_btn.set_sensitive(self.is_speech_lock_installed())
        self.sl_run_btn.connect("clicked", self.on_speech_lock_run)
        sl_run_row.add_suffix(self.sl_run_btn)
        stt_group.add(sl_run_row)
        self.sl_run_row = sl_run_row

        page.add(stt_group)

        self.stack.add_titled(page, "keyboard", "Keyboard")
        self.stack.get_page(page).set_icon_name("input-keyboard-symbolic")

    def _keychron_super_helper(self):
        local = pathlib.Path(__file__).resolve().parent / "scripts" / "keychron-super"
        return str(local if local.exists() else
                   pathlib.Path.home() / ".local/bin/keychron-super")

    def _refresh_keychron_super(self):
        row = self.keychron_super_row
        try:
            result = subprocess.run(
                ["/usr/bin/python3", self._keychron_super_helper(), "status"],
                capture_output=True, text=True, timeout=5)
            if result.returncode:
                raise RuntimeError(result.stderr.strip())
            handler = getattr(self, "_keychron_super_handler", None)
            if handler:
                row.handler_block(handler)
            try:
                row.set_active(result.stdout.strip() == "enabled")
            finally:
                if handler:
                    row.handler_unblock(handler)
            row.set_sensitive(True)
            overlay = ky_desktop.get(ky_desktop.MUTTER, "overlay-key")
            if row.get_active() and overlay != "Super_R":
                row.set_subtitle(f"The Super key is mapped to Super_R, but GNOME’s overview key is "
                                 f"{overlay}, so no Super key works. Turn this off and on again to fix it.")
            else:
                row.set_subtitle("Match the mouse’s right Super key on your Keychron K4. Also sets "
                                 "GNOME’s overview key to Super_R. Changes apply immediately and "
                                 "require administrator authentication.")
        except Exception as exc:
            row.set_sensitive(False)
            row.set_subtitle(f"Could not read the Super key setting: {exc}")

    def on_keychron_super_toggle(self, row, _):
        if self._initializing:
            return
        row.set_sensitive(False)
        row.set_subtitle("Waiting for administrator authentication…")
        try:
            process = Gio.Subprocess.new(
                ["pkexec", "/usr/bin/python3", self._keychron_super_helper(),
                 "enable" if row.get_active() else "disable"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as exc:
            self._refresh_keychron_super()
            self._keychron_super_error(str(exc))
            return
        self.hold()
        process.communicate_utf8_async(None, None, self._keychron_super_done)

    def _keychron_super_done(self, process, result):
        try:
            _, stdout, stderr = process.communicate_utf8_finish(result)
            if process.get_successful():
                # The remap sends Super_R; GNOME's overview key has to match.
                try:
                    ky_desktop.keychron_overlay(self.keychron_super_row.get_active())
                except Exception as exc:
                    stderr = f"The key was remapped, but GNOME’s overview key could not be changed: {exc}"
                    process = None
            self._refresh_keychron_super()
            self._refresh_desktop_status()
            if process is None or not process.get_successful():
                self._keychron_super_error(
                    stderr.strip() or "The change was cancelled or could not be applied.")
        except GLib.Error as exc:
            self._refresh_keychron_super()
            self._keychron_super_error(str(exc))
        finally:
            self.release()

    def _keychron_super_error(self, message):
        dialog = Adw.MessageDialog(transient_for=self.win,
                                  heading="Super Key Change Failed", body=message)
        dialog.add_response("ok", "OK")
        dialog.present()

    def get_custom_keybindings(self):
        """Get list of custom keybinding paths."""
        settings = Gio.Settings.new("org.gnome.settings-daemon.plugins.media-keys")
        return list(settings.get_strv("custom-keybindings"))

    def has_keybinding(self, name):
        """Check if a keybinding with this name exists."""
        for path in self.get_custom_keybindings():
            try:
                kb = Gio.Settings.new_with_path(KEYBINDING_SCHEMA, path)
                if kb.get_string("name") == name:
                    return True
            except:
                pass
        return False

    def add_keybinding(self, name, command, binding):
        """Add a custom keybinding."""
        settings = Gio.Settings.new("org.gnome.settings-daemon.plugins.media-keys")
        paths = self.get_custom_keybindings()

        # Find next available slot
        i = 0
        while f"{KEYBINDING_PATH}/custom{i}/" in paths:
            i += 1
        new_path = f"{KEYBINDING_PATH}/custom{i}/"

        # Add to list
        paths.append(new_path)
        settings.set_strv("custom-keybindings", paths)

        # Configure the keybinding
        kb = Gio.Settings.new_with_path(KEYBINDING_SCHEMA, new_path)
        kb.set_string("name", name)
        kb.set_string("command", command)
        kb.set_string("binding", binding)

    def remove_keybinding(self, name):
        """Remove a keybinding by name."""
        settings = Gio.Settings.new("org.gnome.settings-daemon.plugins.media-keys")
        paths = self.get_custom_keybindings()
        new_paths = []

        for path in paths:
            try:
                kb = Gio.Settings.new_with_path(KEYBINDING_SCHEMA, path)
                if kb.get_string("name") != name:
                    new_paths.append(path)
                else:
                    # Reset the keybinding
                    kb.reset("name")
                    kb.reset("command")
                    kb.reset("binding")
            except:
                new_paths.append(path)

        settings.set_strv("custom-keybindings", new_paths)

    def on_date_toggle(self, row, _):
        if self._initializing:
            return
        if row.get_active():
            ky_desktop.date_feature().apply()
        else:
            self.remove_keybinding("ky-insert-date")

    def on_screenshot_toggle(self, row, _):
        settings = Gio.Settings.new("org.gnome.shell.keybindings")
        bindings = list(settings.get_strv("show-screenshot-ui"))
        bindings = [binding for binding in bindings
                    if binding != "<Control><Shift>s"]
        if row.get_active():
            for binding in SCREENSHOT_BINDINGS:
                if binding not in bindings:
                    bindings.append(binding)
        else:
            bindings = [binding for binding in bindings
                        if binding not in SCREENSHOT_BINDINGS]
        settings.set_strv("show-screenshot-ui", bindings)

    # === SPEECH TO TEXT FUNCTIONS ===
    def is_speech_note_installed(self):
        """Check if Speech Note is installed via Flatpak."""
        try:
            result = subprocess.run(
                ["flatpak", "list", "--app", "--columns=application"],
                capture_output=True, text=True, timeout=5
            )
            return "net.mkiol.SpeechNote" in result.stdout
        except:
            return False

    def on_speech_note_install(self, button):
        """Install Speech Note via Flatpak."""
        button.set_sensitive(False)
        button.set_label("Installing...")
        subprocess.Popen(
            ["flatpak", "install", "-y", "flathub", "net.mkiol.SpeechNote"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        GLib.timeout_add(30000, self._speech_note_install_done)

    def _speech_note_install_done(self):
        if self.is_speech_note_installed():
            self.stt_install_btn.set_label("Installed")
        else:
            self.stt_install_btn.set_label("Install")
            self.stt_install_btn.set_sensitive(True)
        return False

    # === SPEECH LOCK FUNCTIONS ===
    def is_speech_lock_installed(self):
        """Check if speech-lock script and deps are installed."""
        script = os.path.expanduser("~/.local/bin/speech-lock")
        return os.path.exists(script)

    def on_speech_lock_install(self, button):
        """Install speech-lock script and dependencies (xdotool, xclip)."""
        button.set_sensitive(False)
        button.set_label("Installing...")

        # Install xdotool and xclip if missing
        deps_needed = []
        for cmd in ["xdotool", "xclip"]:
            if subprocess.run(["which", cmd], capture_output=True).returncode != 0:
                deps_needed.append(cmd)
        if deps_needed:
            subprocess.Popen(
                ["pkexec", "apt", "install", "-y"] + deps_needed,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        # Copy the script
        script_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "speech-lock")
        script_dst = os.path.expanduser("~/.local/bin/speech-lock")
        os.makedirs(os.path.dirname(script_dst), exist_ok=True)

        if os.path.exists(script_src):
            import shutil
            shutil.copy2(script_src, script_dst)
            os.chmod(script_dst, 0o755)

        GLib.timeout_add(5000, self._speech_lock_install_done)

    def _speech_lock_install_done(self):
        if self.is_speech_lock_installed():
            self.sl_install_btn.set_label("Installed")
            self.sl_run_btn.set_sensitive(True)
        else:
            self.sl_install_btn.set_label("Install")
            self.sl_install_btn.set_sensitive(True)
        return False

    def on_speech_lock_run(self, button):
        """Launch speech-lock in a terminal window."""
        script = os.path.expanduser("~/.local/bin/speech-lock")
        subprocess.Popen(
            ["x-terminal-emulator", "-e", "python3", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def add_pc_page(self):
        """Live CPU, effective memory (RAM + zram + swap) and network graphs."""
        self.pc_page = ky_pc_page.PCPage(self.stack)
        self.stack.add_titled(self.pc_page.page, "pc", "PC")
        self.stack.get_page(self.pc_page.page).set_icon_name("power-profile-performance-symbolic")

    def add_privacy_page(self):
        page = Adw.PreferencesPage()
        page.set_title("Privacy")

        # Agent access group — a privacy boundary, not a display preference.
        agent_group = Adw.PreferencesGroup()
        agent_group.set_title("Agent")
        agent_group.set_description("What the opencode assistant may reach on this machine")

        chrome_agent_row = Adw.SwitchRow()
        chrome_agent_row.set_title("Agent Chrome Access")
        self.chrome_agent_row = chrome_agent_row
        self._chrome_agent_handler = chrome_agent_row.connect(
            "notify::active", self.on_chrome_agent_toggle)
        agent_group.add(chrome_agent_row)

        refresh_row = Adw.ActionRow()
        refresh_row.set_title("Refresh All Browsers")
        refresh_row.set_subtitle(self.REFRESH_BROWSERS_SUBTITLE)
        self.refresh_row = refresh_row
        self.refresh_button = Gtk.Button(label="Refresh", valign=Gtk.Align.CENTER)
        self.refresh_button.connect("clicked", self.on_refresh_browsers)
        refresh_row.add_suffix(self.refresh_button)
        agent_group.add(refresh_row)

        self._refresh_chrome_agent()
        page.add(agent_group)

        # Cleanup group
        cleanup_group = Adw.PreferencesGroup()
        cleanup_group.set_title("Cleanup")
        cleanup_group.set_description("Manage temporary and old files")

        # Screenshot cleanup toggle
        ss_row = Adw.SwitchRow()
        ss_row.set_title("Auto-delete Screenshots")
        ss_row.set_subtitle("Delete screenshots older than 24 hours from Pictures/Screenshots")
        ss_row.set_active(self.is_ss_cleanup_enabled())
        ss_row.connect("notify::active", self.on_ss_cleanup_toggle)
        cleanup_group.add(ss_row)

        page.add(cleanup_group)
        self.stack.add_titled(page, "privacy", "Privacy")
        self.stack.get_page(page).set_icon_name("security-high-symbolic")

    def is_ss_cleanup_enabled(self):
        """Check if screenshot cleanup is enabled."""
        return SS_CLEANUP_FLAG.exists()

    def on_ss_cleanup_toggle(self, row, _):
        """Enable or disable screenshot cleanup."""
        if self._initializing:
            return
        if row.get_active():
            SS_CLEANUP_FLAG.touch()
            # Run cleanup immediately
            self.cleanup_screenshots_loop()
        else:
            if SS_CLEANUP_FLAG.exists():
                SS_CLEANUP_FLAG.unlink()

    def cleanup_screenshots_loop(self):
        """Background loop to delete old screenshots."""
        if not self.is_ss_cleanup_enabled():
            return True # Keep the timer running

        ss_dir = pathlib.Path.home() / "Pictures" / "Screenshots"
        if not ss_dir.exists():
            return True

        now = datetime.now()
        cutoff = now - timedelta(hours=24)

        try:
            for file in ss_dir.glob("Screenshot from *.png"):
                if file.is_file():
                    mtime = datetime.fromtimestamp(file.stat().st_mtime)
                    if mtime < cutoff:
                        print(f"Deleting old screenshot: {file}")
                        file.unlink()
        except Exception as e:
            print(f"Error during screenshot cleanup: {e}")

        return True # Keep the timer running

if __name__ == "__main__":
    if "--version" in sys.argv:
        print(f"kysettings {__version__}")
        sys.exit(0)
    if "--restore-desktop" in sys.argv:
        sys.exit(ky_desktop.main(["restore"]))
    KySettings().run(None)
