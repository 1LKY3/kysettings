// Monitor Brightness: a Quick Settings slider for external monitors.
//
// GNOME's own brightness slider only drives laptop backlights. Desktop monitors
// take brightness over DDC/CI (VCP feature 0x10), which ddcutil speaks. The
// main slider sets every monitor; the arrow opens one slider per monitor.
// Ky Settings > Display > Monitors installs ddcutil and turns this on.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Slider} from 'resource:///org/gnome/shell/ui/slider.js';
import {QuickSlider, SystemIndicator} from 'resource:///org/gnome/shell/ui/quickSettings.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const BRIGHTNESS = '10';
const REDETECT_SECONDS = 3;   // monitors need a moment after hotplug before DDC answers

function ddcutil(args, cancellable) {
    return new Promise((resolve, reject) => {
        let proc;
        try {
            proc = Gio.Subprocess.new(['ddcutil', ...args],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
        } catch (e) {
            reject(e);
            return;
        }
        proc.communicate_utf8_async(null, cancellable, (p, res) => {
            try {
                const [, out, err] = p.communicate_utf8_finish(res);
                if (p.get_successful())
                    resolve(out);
                else
                    reject(new Error((err || out || '').trim() || `ddcutil ${args.join(' ')} failed`));
            } catch (e) {
                reject(e);
            }
        });
    });
}

// `ddcutil detect --terse`: one block per display. Blocks headed "Invalid display"
// are monitors that do not answer DDC/CI; they are skipped.
export function parseDetect(text) {
    const found = [];
    let current = null;
    for (const line of text.split('\n')) {
        if (/^\S/.test(line)) {
            current = /^Display \d+/.test(line) ? {bus: null, name: ''} : null;
            if (current)
                found.push(current);
            continue;
        }
        if (!current)
            continue;
        const bus = line.match(/I2C bus:\s+\/dev\/i2c-(\d+)/);
        if (bus)
            current.bus = bus[1];
        const monitor = line.match(/Monitor:\s+(.*)/);
        if (monitor) {
            const parts = monitor[1].trim().split(':');
            current.name = (parts[1] || parts[0]).trim();
        }
    }
    return found.filter(d => d.bus !== null);
}

// `ddcutil getvcp 10 --terse` → "VCP 10 C <current> <max>"
export function parseVcp(text) {
    const m = text.match(/^VCP 10 C (\d+) (\d+)/m);
    return m ? {current: Number(m[1]), max: Number(m[2])} : null;
}

class Monitor {
    constructor(bus, name, cancellable) {
        this.bus = bus;
        this.name = name || `Monitor on bus ${bus}`;
        this.current = null;
        this.max = 100;
        this._cancellable = cancellable;
        this._busy = false;
        this._pending = null;
    }

    get fraction() {
        return this.max > 0 ? Math.min(1, this.current / this.max) : 0;
    }

    async read() {
        if (this._busy || this._pending !== null)
            return;   // a write is in flight; our value is the newer one
        const vcp = parseVcp(await ddcutil(['--bus', this.bus, 'getvcp', BRIGHTNESS, '--terse'],
            this._cancellable));
        if (!vcp)
            throw new Error(`${this.name} did not report brightness`);
        if (this._busy || this._pending !== null)
            return;
        this.current = vcp.current;
        this.max = vcp.max;
    }

    // Coalesces: while one write runs, only the latest requested value waits.
    setFraction(fraction) {
        this._pending = Math.round(fraction * this.max);
        this.current = this._pending;
        if (!this._busy)
            this._drain();
    }

    async _drain() {
        this._busy = true;
        while (this._pending !== null && !this._cancellable.is_cancelled()) {
            const value = this._pending;
            this._pending = null;
            try {
                await ddcutil(['--bus', this.bus, '--noverify', 'setvcp', BRIGHTNESS, String(value)],
                    this._cancellable);
            } catch (e) {
                if (!this._cancellable.is_cancelled())
                    console.warn(`ky-brightness: ${this.name}: ${e.message}`);
            }
        }
        this._busy = false;
    }
}

const BrightnessItem = GObject.registerClass(
class BrightnessItem extends QuickSlider {
    _init() {
        super._init({iconName: 'display-brightness-symbolic'});
        this.slider.accessible_name = 'Monitor brightness';
        this._mainId = this.slider.connect('notify::value', () => this._mainChanged());

        this.menu.setHeader('display-brightness-symbolic', 'Monitor Brightness');
        this._section = new PopupMenu.PopupMenuSection();
        this.menu.addMenuItem(this._section);

        this._cancellable = new Gio.Cancellable();
        this._monitors = [];
        this._rows = [];
        this._generation = 0;
        this.visible = false;
        this.menuEnabled = false;
        this.connect('destroy', () => this._cancellable.cancel());
    }

    async detect() {
        const generation = ++this._generation;
        let found = [];
        try {
            found = parseDetect(await ddcutil(['detect', '--terse'], this._cancellable));
        } catch (e) {
            if (!this._cancellable.is_cancelled())
                console.log(`ky-brightness: no monitors found: ${e.message}`);
        }
        if (generation !== this._generation || this._cancellable.is_cancelled())
            return;
        const monitors = found.map(d => new Monitor(d.bus, d.name, this._cancellable));
        await Promise.all(monitors.map(m => m.read().catch(e => {
            if (!this._cancellable.is_cancelled())
                console.log(`ky-brightness: ${e.message}`);
        })));
        if (generation !== this._generation || this._cancellable.is_cancelled())
            return;
        this._monitors = monitors.filter(m => m.current !== null);
        this._buildRows();
        this._sync();
    }

    async refresh() {
        await Promise.all(this._monitors.map(m => m.read().catch(() => {})));
        if (!this._cancellable.is_cancelled())
            this._sync();
    }

    _buildRows() {
        this._section.removeAll();
        this._rows = this._monitors.map((monitor, i) => {
            const dup = this._monitors.filter(m => m.name === monitor.name).length > 1;
            const item = new PopupMenu.PopupBaseMenuItem({activate: false});
            const box = new St.BoxLayout({vertical: true, x_expand: true});
            box.add_child(new St.Label({text: dup ? `${monitor.name} (${i + 1})` : monitor.name}));
            const slider = new Slider(monitor.fraction);
            slider.accessible_name = monitor.name;
            const id = slider.connect('notify::value', () => {
                monitor.setFraction(slider.value);
                this._setQuietly(this.slider, this._mainId, this._average());
            });
            box.add_child(slider);
            item.add_child(box);
            this._section.addMenuItem(item);
            return {monitor, slider, id};
        });
    }

    _average() {
        if (!this._monitors.length)
            return 0;
        return this._monitors.reduce((sum, m) => sum + m.fraction, 0) / this._monitors.length;
    }

    _mainChanged() {
        for (const row of this._rows) {
            row.monitor.setFraction(this.slider.value);
            this._setQuietly(row.slider, row.id, this.slider.value);
        }
    }

    _setQuietly(slider, id, value) {
        slider.block_signal_handler(id);
        slider.value = value;
        slider.unblock_signal_handler(id);
    }

    _sync() {
        this.visible = this._monitors.length > 0;
        this.menuEnabled = this._monitors.length > 1;
        this._setQuietly(this.slider, this._mainId, this._average());
        for (const row of this._rows)
            this._setQuietly(row.slider, row.id, row.monitor.fraction);
    }
});

const Indicator = GObject.registerClass(
class Indicator extends SystemIndicator {
    _init() {
        super._init();
        this.item = new BrightnessItem();
        this.quickSettingsItems.push(this.item);
    }
});

export default class KyBrightnessExtension extends Extension {
    enable() {
        const qs = Main.panel.statusArea.quickSettings;
        this._indicator = new Indicator();
        qs.addExternalIndicator(this._indicator, 2);
        this._placeUnderVolume(qs);

        this._openId = qs.menu.connect('open-state-changed', (_menu, open) => {
            if (open)
                this._indicator.item.refresh();
        });
        this._monitorsId = Main.layoutManager.connect('monitors-changed', () => {
            if (this._redetectId)
                GLib.source_remove(this._redetectId);
            this._redetectId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, REDETECT_SECONDS, () => {
                this._redetectId = 0;
                this._indicator.item.detect();
                return GLib.SOURCE_REMOVE;
            });
        });
        this._indicator.item.detect();
    }

    // External items land at the bottom of the grid; move ours to where GNOME's
    // own (laptop-only) brightness slider sits, right under the volume sliders.
    // At login the built-in items may not be in the grid yet, so wait for them.
    _placeUnderVolume(qs) {
        const item = this._indicator.item;
        const grid = item.get_parent();
        const place = () => {
            const anchor = qs._brightness?.quickSettingsItems?.at(-1);
            if (!anchor || anchor.get_parent() !== grid)
                return false;
            grid.set_child_above_sibling(item, anchor);
            return true;
        };
        if (grid && !place()) {
            this._grid = grid;
            this._gridId = grid.connect('child-added', () => {
                if (place()) {
                    grid.disconnect(this._gridId);
                    this._gridId = 0;
                }
            });
        }
    }

    disable() {
        const qs = Main.panel.statusArea.quickSettings;
        if (this._redetectId)
            GLib.source_remove(this._redetectId);
        if (this._gridId)
            this._grid.disconnect(this._gridId);
        qs.menu.disconnect(this._openId);
        Main.layoutManager.disconnect(this._monitorsId);
        this._indicator.quickSettingsItems.forEach(item => item.destroy());
        this._indicator.destroy();
        this._indicator = null;
        this._grid = null;
        this._redetectId = this._gridId = this._openId = this._monitorsId = 0;
    }
}
