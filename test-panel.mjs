import assert from 'node:assert/strict';
import test from 'node:test';
import {readFileSync} from 'node:fs';
// Import without a dependency on Node ES-module package configuration.
const source = readFileSync(new URL('./extension/panel-model.js', import.meta.url));
const {panelModel} = await import('data:text/javascript;base64,' + source.toString('base64'));

test('offline service offers start', () => {
    const m = panelModel(null);
    assert.equal(m.playAction, 'start');
    assert.equal(m.canPause, false);
    assert.equal(m.canNext, false);
    assert.equal(m.title, 'Wallpaper service stopped');
});
test('playing both displays enables independent monitor and pause controls', () => {
    const m = panelModel({service:'running',enabled:true,manual_pause:false,
        monitors:[{name:'HDMI-1'},{name:'eDP-1'}],
        players:{'HDMI-1':{running:true,paused:false},'eDP-1':{running:true,paused:false}},
        preferences:{pause_max:true,autostart:false}});
    assert.equal(m.title,'2 playing · 0 paused');
    assert.equal(m.playAction,'stop');
    assert.equal(m.pauseAction,'pause');
    assert.equal(m.monitors.length,2);
    assert.equal(m.monitors[1].title,'eDP-1 · Playing');
    assert.equal(m.preferences.pause_max,true);
});
test('manual pause toggles to resume',()=>{
    const m=panelModel({service:'running',enabled:true,manual_pause:true,players:{A:{running:true,paused:true}}});
    assert.equal(m.pauseAction,'resume');
    assert.equal(m.icon,'media-playback-pause-symbolic');
});
test('automatic pause does not offer incorrect manual resume',()=>{
    const m=panelModel({service:'running',enabled:true,manual_pause:false,players:{A:{running:true,paused:true},B:{running:true,paused:false}}});
    assert.equal(m.pauseAction,'pause');
    assert.equal(m.title,'1 playing · 1 paused');
});
test('disabled monitor and playback error reflected',()=>{
    const m=panelModel({service:'running',enabled:true,monitors:[{name:'A'},{name:'B'}],monitor_enabled:{B:false},
        players:{A:{running:false,error:'XVideo port unavailable'}}});
    assert.equal(m.monitors[1].on,false);
    assert.equal(m.monitors[1].title,'B · Off');
    assert.equal(m.error,'XVideo port unavailable');
});
