/* Workspace Monitor
 *
 * GNOME switches workspaces on every display at once. This makes
 * Ctrl+Alt+Left/Right switch only the chosen display: windows on the other
 * displays are stuck to all workspaces for the length of the switch, then put
 * back on the new workspace, so they never move. Windows that other displays
 * had parked on the destination workspace are swapped onto the one being left,
 * so nothing unexpected appears on them either.
 *
 * Super+Alt+Left/Right still switches every display together.
 *
 * Ctrl+Alt+Up/Down (when "cycle-monitors" is on) chooses the display. With
 * "all-displays" on, every override is removed and GNOME behaves normally.
 *
 * Needs per-display workspaces (org.gnome.mutter workspaces-only-on-primary
 * false); the extension sets that while enabled and restores it on disable.
 * It stays enabled on the lock screen so locking does not toggle that setting
 * and shuffle windows on the other displays.
 */
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as ModalDialog from 'resource:///org/gnome/shell/ui/modalDialog.js';
import * as Dialog from 'resource:///org/gnome/shell/ui/dialog.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const DBUS_PATH = '/org/gnome/Shell/Extensions/WorkspaceMonitor';
const DBUS_XML = `<node>
  <interface name="org.gnome.Shell.Extensions.WorkspaceMonitor">
    <method name="Open"/>
  </interface>
</node>`;

const MODES = Shell.ActionMode.NORMAL | Shell.ActionMode.OVERVIEW;
const SWITCH = ['switch-to-workspace-left', 'switch-to-workspace-right',
    'move-to-workspace-left', 'move-to-workspace-right'];
const CYCLE = ['switch-to-workspace-up', 'switch-to-workspace-down'];
const SKIP_TYPES = [Meta.WindowType.DESKTOP, Meta.WindowType.DOCK];
const TILING_ASSISTANT = 'tiling-assistant@ubuntu.com';

export default class WorkspaceMonitor extends Extension {
    enable() {
        this._settings = this.getSettings();
        this._mutter = new Gio.Settings({schema_id: 'org.gnome.mutter'});
        this._savedOnlyOnPrimary = this._mutter.get_boolean('workspaces-only-on-primary');
        this._mutter.set_boolean('workspaces-only-on-primary', false);
        this._overridden = new Set();
        this._busy = false;
        this._timeout = 0;
        this._dialog = null;
        this._twm = null;
        this._loadTilingAssistant();

        this._settings.connectObject(
            'changed::cycle-monitors', () => this._sync(),
            'changed::all-displays', () => this._sync(), this);
        this._sync();

        this._dbus = Gio.DBusExportedObject.wrapJSObject(DBUS_XML, this);
        this._dbus.export(Gio.DBus.session, DBUS_PATH);
    }

    // Tiling Assistant untiles a tiled window whenever its workspace changes.
    // The per-display switch briefly sticks and re-homes the other displays'
    // windows, which would untile them. Its own escape hatch (_ignoreWsChange,
    // used for dynamic workspace add/remove) is set while we shuffle. GJS caches
    // modules by URI, so importing its file gives the live class.
    async _loadTilingAssistant() {
        try {
            const ext = Main.extensionManager.lookup(TILING_ASSISTANT);
            if (!ext?.dir)
                return;
            const uri = ext.dir.get_child('src/extension/tilingWindowManager.js').get_uri();
            const mod = await import(uri);
            if (this._settings)
                this._twm = mod.TilingWindowManager ?? null;
        } catch (e) {
            console.warn(`Workspace Monitor: Tiling Assistant not hooked: ${e}`);
        }
    }

    _quietly(fn) {
        const twm = this._twm;
        const saved = twm ? twm._ignoreWsChange : false;
        if (twm)
            twm._ignoreWsChange = true;
        try {
            fn();
        } finally {
            if (twm)
                twm._ignoreWsChange = saved;
        }
    }

    disable() {
        this._twm = null;
        this._dbus?.unexport();
        this._dbus = null;
        this._dialog?.close();
        this._dialog = null;
        if (this._timeout) {
            GLib.source_remove(this._timeout);
            this._timeout = 0;
        }
        this._finishPending();
        for (const name of this._overridden)
            this._restoreHandler(name);
        this._overridden.clear();
        this._settings.disconnectObject(this);
        this._settings = null;
        this._mutter.set_boolean('workspaces-only-on-primary', this._savedOnlyOnPrimary);
        this._mutter = null;
    }

    // D-Bus: KySettings' "Choose Monitor" button and ~/.local/bin/workspace-monitor.
    Open() {
        if (Main.sessionMode.isLocked)
            return;
        this._openChooser();
    }

    /* Keybinding handlers */

    _sync() {
        const perDisplay = !this._settings.get_boolean('all-displays');
        const cycle = perDisplay && this._settings.get_boolean('cycle-monitors');
        for (const name of SWITCH)
            this._setOverride(name, perDisplay, this._onSwitch.bind(this));
        for (const name of CYCLE)
            this._setOverride(name, cycle, this._onCycle.bind(this));
    }

    _setOverride(name, on, handler) {
        if (on && !this._overridden.has(name)) {
            Main.wm.setCustomKeybindingHandler(name, MODES, handler);
            this._overridden.add(name);
        } else if (!on && this._overridden.has(name)) {
            this._restoreHandler(name);
            this._overridden.delete(name);
        }
    }

    _restoreHandler(name) {
        // Same registration GNOME Shell makes for these actions in windowManager.js.
        Main.wm.setCustomKeybindingHandler(name, MODES,
            Main.wm._showWorkspaceSwitcher.bind(Main.wm));
    }

    _onSwitch(display, window, binding) {
        // Super+Alt+Left/Right keeps GNOME's switch of every display at once.
        if (binding.get_mask() & (Clutter.ModifierType.SUPER_MASK | Clutter.ModifierType.MOD4_MASK)) {
            Main.wm._showWorkspaceSwitcher(display, window, binding);
            return;
        }
        const [action, , , side] = binding.get_name().split('-');
        const direction = side === 'left' ? Meta.MotionDirection.LEFT : Meta.MotionDirection.RIGHT;
        if (action === 'move') {
            if (!window || window.is_always_on_all_workspaces())
                return;
            this._switch(window.get_monitor(), direction, window);
        } else {
            this._switch(this._target(), direction, null);
        }
    }

    _onCycle(display, window, binding) {
        const order = this._displayOrder();
        if (order.length < 2)
            return;
        const step = binding.get_name().endsWith('-down') ? 1 : -1;
        const pos = order.indexOf(this._target());
        this._choose(order[(pos + step + order.length) % order.length]);
    }

    /* Displays */

    // Layout indices sorted left to right, then top to bottom.
    _displayOrder() {
        return [...Main.layoutManager.monitors]
            .sort((a, b) => a.x - b.x || a.y - b.y)
            .map(m => m.index);
    }

    _target() {
        const index = this._settings.get_int('target-monitor');
        const count = Main.layoutManager.monitors.length;
        return index >= 0 && index < count ? index : Main.layoutManager.primaryIndex;
    }

    _label(index) {
        const order = this._displayOrder();
        const m = Main.layoutManager.monitors[index];
        let text = `Display ${order.indexOf(index) + 1}`;
        if (index === Main.layoutManager.primaryIndex)
            text += ' (main)';
        return m ? `${text}  ${m.width}×${m.height}` : text;
    }

    _choose(index) {
        this._settings.set_int('target-monitor', index);
        this._osd(index, this._label(index));
        const win = this._topWindow(index, global.workspace_manager.get_active_workspace());
        if (win)
            Main.activateWindow(win);
    }

    _osd(index, label) {
        const icon = Gio.ThemedIcon.new('video-display-symbolic');
        const osd = Main.osdWindowManager;
        if (typeof osd.showOne === 'function')
            osd.showOne(index, icon, label, null, null);
        else
            osd.show(index, icon, label, null, null);
    }

    _topWindow(index, workspace, exclude = []) {
        const windows = global.display.get_tab_list(Meta.TabList.NORMAL, workspace)
            .filter(w => w.get_monitor() === index && !w.minimized && !exclude.includes(w));
        return windows[0] ?? null;
    }

    _openChooser() {
        if (this._dialog)
            return;
        const dialog = new ModalDialog.ModalDialog({destroyOnClose: true});
        dialog.contentLayout.add_child(new Dialog.MessageDialogContent({
            title: 'Workspace Monitor',
            description: 'Ctrl+Alt+Left/Right will switch workspaces on this display. ' +
                'The others stay where they are.',
        }));
        const buttons = this._displayOrder().map(index => ({
            label: (index === this._target() ? '✓ ' : '') + this._label(index),
            action: () => {
                dialog.close();
                this._choose(index);
            },
        }));
        buttons.push({label: 'Cancel', action: () => dialog.close(), key: Clutter.KEY_Escape});
        dialog.setButtons(buttons);
        dialog.connect('destroy', () => {
            this._dialog = null;
        });
        this._dialog = dialog;
        dialog.open(global.get_current_time());
    }

    /* The per-display switch */

    _switch(monitor, direction, carry) {
        if (!Main.sessionMode.hasWorkspaces || this._busy)
            return;
        const manager = global.workspace_manager;
        const from = manager.get_active_workspace();
        const to = from.get_neighbor(direction);
        if (to === from)
            return;

        const focused = global.display.focus_window;
        const stay = [];
        this._quietly(() => {
            for (const win of global.display.list_all_windows()) {
                if (win.is_override_redirect() || win.is_on_all_workspaces() ||
                    SKIP_TYPES.includes(win.get_window_type()))
                    continue;
                if (win === carry) {
                    stay.push(win);
                } else if (win.get_monitor() !== monitor) {
                    const ws = win.get_workspace();
                    if (ws === from)
                        stay.push(win);
                    else if (ws === to)
                        win.change_workspace(from);
                }
            }
            for (const win of stay)
                win.stick();
        });

        // Never let GNOME pick a focus window itself: stuck windows count as being
        // on the new workspace, so it could briefly focus one on another display
        // (a game there would unmute). Keep focus put if this display is empty.
        const focus = carry ?? this._topWindow(monitor, to, stay) ??
            (stay.includes(focused) ? focused : null);
        // GNOME's slide animation moves every display's background, even though
        // only this display's windows change. Switch instantly instead.
        const time = global.get_current_time();
        const shouldAnimate = Main.wm._shouldAnimate;
        Main.wm._shouldAnimate = () => false;
        try {
            this._quietly(() => {
                if (focus)
                    to.activate_with_focus(focus, time);
                else
                    to.activate(time);
            });
        } finally {
            Main.wm._shouldAnimate = shouldAnimate;
        }
        this._osd(monitor, `Workspace ${to.index() + 1}`);

        // Unstick once the slide animation has finished; changing workspaces
        // mid-animation breaks GNOME's animation bookkeeping.
        this._busy = true;
        this._pending = {stay, to};
        let waited = 0;
        this._timeout = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 30, () => {
            waited += 30;
            if (Main.wm._switchInProgress && waited < 2000)
                return GLib.SOURCE_CONTINUE;
            this._timeout = 0;
            this._finishPending();
            return GLib.SOURCE_REMOVE;
        });
    }

    _finishPending() {
        if (!this._pending)
            return;
        const {stay, to} = this._pending;
        this._pending = null;
        this._busy = false;
        const target = global.workspace_manager.get_active_workspace() ?? to;
        this._quietly(() => {
            for (const win of stay) {
                try {
                    win.unstick();
                    win.change_workspace(target);
                } catch (e) {
                    // The window closed during the switch.
                }
            }
        });
    }
}
