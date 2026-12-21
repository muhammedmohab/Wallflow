// Pure status presentation: independently testable without GNOME Shell.
export function panelModel(snapshot) {
    const s = snapshot ?? {};
    const running = s.service === 'running';
    const enabled = running && s.enabled === true;
    const players = Object.values(s.players ?? {});
    const playing = players.filter(p => p.running && p.paused !== true).length;
    const paused = players.filter(p => p.running && p.paused === true).length;
    const manualPause = s.manual_pause === true;
    let title;
    let icon = 'video-display-symbolic';
    if (s.service === 'unavailable') {
        title = 'Service not responding';
    } else if (!running) {
        title = 'Wallpaper service stopped';
    } else if (!enabled) {
        title = 'Wallpapers stopped';
    } else if (manualPause || (paused && !playing)) {
        title = 'Wallpapers paused';
        icon = 'media-playback-pause-symbolic';
    } else if (playing || paused) {
        title = `${playing} playing · ${paused} paused`;
    } else {
        title = 'Ready · select a wallpaper';
    }
    const monitors = (Array.isArray(s.monitors) ? s.monitors : []).map(m => {
        const player = s.players?.[m.name];
        const on = s.monitor_enabled?.[m.name] !== false;
        let state = 'Off';
        if (on) {
            state = !player?.running ? 'Ready' : player.paused ? 'Paused' : 'Playing';
        }
        return {name: m.name, title: `${m.name} · ${state}`, on, geometry: m.geometry ?? ''};
    });
    const error = [s.error, ...players.map(p => p.error)].find(v => typeof v === 'string' && v.length > 0) ?? '';
    return {title, icon, enabled, manualPause, playAction: enabled ? 'stop' : 'start',
        playLabel: enabled ? 'Stop wallpapers' : 'Start wallpapers',
        pauseAction: manualPause ? 'resume' : 'pause',
        pauseLabel: manualPause ? 'Resume wallpapers' : 'Pause all wallpapers',
        canPause: enabled, canNext: enabled,
        monitors, preferences: s.preferences ?? {}, error};
}
