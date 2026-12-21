import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {panelModel} from './panel-model.js';

// The Shell only draws the control menu. All decoding, rendering, subprocess
// ownership and configuration stay in the user's Wallflow service.
export default class WallflowPanel extends Extension {
    enable() {
        this._active = true;
        this._launcher = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', 'wallflow']);
        this._snapshot = null;
        this._commandError = "";
        this._model = panelModel(null);
        this._busy = false;
        this._refreshing = false;
        this._epoch = 0;
        this._ticks = 0;
        this._cancellable = new Gio.Cancellable();

        this._indicator = new PanelMenu.Button(0.0, 'Wallflow wallpapers', false);
        this._icon = new St.Icon({icon_name: 'video-display-symbolic', style_class: 'system-status-icon'});
        this._indicator.add_child(this._icon);
        const menu = this._indicator.menu;

        this._heading = new PopupMenu.PopupMenuItem('Connecting to Wallflow…', {reactive: false, can_focus: false});
        menu.addMenuItem(this._heading);
        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._playItem = this._actionItem(menu, 'Start wallpapers', () => this._command([this._model.playAction]));
        this._pauseItem = this._actionItem(menu, 'Pause all wallpapers', () => this._command([this._model.pauseAction]));
        this._nextItem = this._actionItem(menu, 'Next wallpaper', () => this._command(['next']));
        this._pauseItem.setSensitive(false);
        this._nextItem.setSensitive(false);

        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._displays = new PopupMenu.PopupSubMenuMenuItem('Displays');
        menu.addMenuItem(this._displays);
        this._monitorSignature = null;
        this._monitorItems = [];

        this._options = new PopupMenu.PopupSubMenuMenuItem('Playback preferences');
        menu.addMenuItem(this._options);
        this._switches = {};
        const prefs = [
            ['pause_max', 'Pause covered display'],
            ['pause_all_max', 'Pause all when maximized'],
            ['pause_lock', 'Pause on screen lock'],
            ['pause_battery', 'Pause on battery'],
            ['autostart', 'Start after login'],
        ];
        for (const [key, label] of prefs) {
            const item = new PopupMenu.PopupSwitchMenuItem(label, false);
            this._options.menu.addMenuItem(item);
            this._switches[key] = item;
            item.setSensitive(false);
            item.connect('toggled', (_item, state) => {
                if (!this._applyingModel)
                    this._command(['preference', key, state ? 'on' : 'off']);
            });
        }

        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._actionItem(menu, 'Open Wallflow manager', () => this._openManager());
        this._errorItem = new PopupMenu.PopupMenuItem('', {reactive: false, can_focus: false});
        menu.addMenuItem(this._errorItem);
        this._errorItem.hide();

        Main.panel.addToStatusArea(this.uuid, this._indicator);
        this._openSignal = menu.connect('open-state-changed', (_menu, open) => {
            if (open)
                this._refresh();
        });
        // Poll only every 15s when closed; 3s when open. No frame updates in Shell.
        this._timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 3, () => {
            if (!this._active)
                return GLib.SOURCE_REMOVE;
            this._ticks++;
            if (menu.isOpen || this._ticks % 5 === 0)
                this._refresh();
            return GLib.SOURCE_CONTINUE;
        });
        this._refresh();
    }

    _actionItem(menu, label, handler) {
        const item = new PopupMenu.PopupMenuItem(label);
        item.connect('activate', handler);
        menu.addMenuItem(item);
        return item;
    }

    _call(args, done) {
        const token = this._cancellable;
        try {
            const proc = Gio.Subprocess.new([this._launcher, ...args],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
            proc.communicate_utf8_async(null, token, (process, result) => {
                if (!this._active || token !== this._cancellable || token.is_cancelled())
                    return;
                let output, error = null;
                try {
                    const [, stdout, stderr] = process.communicate_utf8_finish(result);
                    output = stdout;
                    if (!process.get_successful())
                        error = Error((stderr || 'Wallflow command failed').trim());
                } catch (e) {
                    error = e;
                }
                done(error, output);
            });
        } catch (e) {
            if (this._active && token === this._cancellable)
                done(e, null);
        }
    }

    _refresh() {
        if (!this._active || this._busy || this._refreshing)
            return;
        this._refreshing = true;
        const epoch = this._epoch;
        this._call(['panel-status'], (error, output) => {
            this._refreshing = false;
            if (!this._active)
                return;
            if (this._busy || epoch !== this._epoch) {
                // Ignore an old status reply after a user command.
                if (!this._busy)
                    this._refresh();
                return;
            }
            if (error) {
                this._snapshot = null;
                this._model = panelModel(null);
                this._applyModel();
                this._showError(error.message);
                return;
            }
            try {
                const snapshot = JSON.parse(output);
                if (!snapshot || snapshot.ok !== true)
                    throw Error('Invalid playback status');
                this._snapshot = snapshot;
                this._model = panelModel(snapshot);
                this._applyModel();
            } catch (e) {
                this._showError(e.message);
            }
        });
    }

    _command(args) {
        if (this._busy || !this._active)
            return;
        this._busy = true;
        this._commandError = "";
        this._epoch++;
        this._heading.label.set_text('Updating wallpapers…');
        this._setControlsSensitive(false);
        this._call(args, error => {
            if (!this._active)
                return;
            this._busy = false;
            this._commandError = error ? error.message : "";
            this._applyModel();
            this._refresh();
        });
    }

    _setControlsSensitive(enabled) {
        this._playItem.setSensitive(enabled);
        this._pauseItem.setSensitive(enabled && this._model.canPause);
        this._nextItem.setSensitive(enabled && this._model.canNext);
        for (const item of Object.values(this._switches))
            item.setSensitive(enabled && this._snapshot !== null);
        for (const item of this._monitorItems)
            item.setSensitive(enabled);
    }

    _applyModel() {
        const model = this._model;
        this._applyingModel = true;
        try {
            this._heading.label.set_text(model.title);
            this._icon.icon_name = model.icon;
            this._playItem.label.set_text(model.playLabel);
            this._pauseItem.label.set_text(model.pauseLabel);
            for (const [key, item] of Object.entries(this._switches))
                item.setToggleState(model.preferences[key] === true);

            const signature = JSON.stringify(model.monitors.map(m => [m.name, m.title, m.on]));
            if (signature !== this._monitorSignature) {
                this._monitorSignature = signature;
                this._displays.menu.removeAll();
                this._monitorItems = [];
                if (!model.monitors.length) {
                    this._displays.menu.addMenuItem(new PopupMenu.PopupMenuItem('No displays detected',
                        {reactive: false, can_focus: false}));
                }
                for (const monitor of model.monitors) {
                    const item = new PopupMenu.PopupSwitchMenuItem(monitor.title, monitor.on);
                    item.connect('toggled', (_item, state) => {
                        if (!this._applyingModel)
                            this._command(['monitor', monitor.name, state ? 'on' : 'off']);
                    });
                    this._monitorItems.push(item);
                    this._displays.menu.addMenuItem(item);
                }
            }
            for (let i = 0; i < model.monitors.length; i++)
                this._monitorItems[i]?.setToggleState(model.monitors[i].on);
            this._setControlsSensitive(!this._busy);
            this._showError(this._commandError || model.error);
        } finally {
            this._applyingModel = false;
        }
    }

    _showError(message) {
        const text = (message ?? '').toString().trim().replace(/\s+/g, ' ');
        this._errorItem.label.set_text(text.length > 96 ? text.slice(0, 93) + '…' : text);
        if (text)
            this._errorItem.show();
        else
            this._errorItem.hide();
    }

    _openManager() {
        try {
            // GUI is a separate process; no waiting/blocking the GNOME main loop.
            const app = Gio.DesktopAppInfo?.new('wallflow.desktop');
            if (app)
                app.launch([], null);
            else
                Gio.Subprocess.new([this._launcher, 'gui'], Gio.SubprocessFlags.NONE);
        } catch (e) {
            this._showError(e.message);
        }
    }

    disable() {
        // Disable removes only the controls. The user's wallpapers stay running.
        this._active = false;
        this._epoch++;
        if (this._timer) {
            GLib.Source.remove(this._timer);
            this._timer = 0;
        }
        this._cancellable?.cancel();
        if (this._indicator) {
            if (this._openSignal)
                this._indicator.menu.disconnect(this._openSignal);
            this._indicator.destroy();
        }
        this._indicator = null;
        this._icon = null;
        this._cancellable = null;
        this._snapshot = null;
        this._monitorItems = [];
        this._switches = {};
        this._openSignal = 0;
    }
}
