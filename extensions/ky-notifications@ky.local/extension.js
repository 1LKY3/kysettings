// Ky Notifications: hide chosen GNOME Shell notifications.
//
// GNOME Shell's own notifications (like "Screenshot captured") have no on/off
// in Settings > Notifications. This drops them as they arrive, per a GSettings
// key that Ky Settings > Display > Notifications toggles. Add new kinds to
// RULES (source title, in GNOME Shell's own translation) plus a schema key.

import Gettext from 'gettext';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const shell = Gettext.domain('gnome-shell');
const RULES = [
    {key: 'screenshot', titles: () => [shell.gettext('Screenshot')]},
];

export default class KyNotificationsExtension extends Extension {
    enable() {
        this._settings = this.getSettings();
        this._addedId = Main.messageTray.connect('source-added', (_tray, source) => this._check(source));
    }

    disable() {
        Main.messageTray.disconnect(this._addedId);
        this._addedId = 0;
        this._settings = null;
    }

    _check(source) {
        const rule = RULES.find(r => r.titles().includes(source.title));
        if (!rule || this._settings.get_boolean(rule.key))
            return;
        // Main.messageTray.add(source) comes just before source.addNotification(n):
        // swallow that notification, then remove the empty source.
        source.addNotification = notification => {
            notification.destroy();
            source.destroy();
        };
    }
}
