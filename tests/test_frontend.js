// 运行: node tests/test_frontend.js（无需安装测试依赖）
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const row = name => ({name, start_str: '00:00:01', end_str: '00:00:05'});
const response = (data, ok = true) => ({ok, status: ok ? 200 : 400, json: async () => data});
const deferred = () => {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
};
const flush = () => new Promise(setImmediate);

function harness(storage = {getItem: () => '', setItem() {}}) {
  const elements = new Map(), requests = [], songs = new Map();
  const hooks = [];
  class Element {
    constructor(tag = 'div') {
      this.tag = tag;
      this.children = [];
      this.inputs = {};
      this.style = {};
      this.dataset = {};
      this.value = '';
      this.valueAsNumber = NaN;
      this.textContent = '';
      this.classList = {add() {}, remove() {}, toggle() {}};
    }
    set innerHTML(html) {
      this.html = html;
      this.children = [];
      for (const name of ['name', 'start', 'end']) {
        const match = html.match(new RegExp(`class="in-${name}"[^>]*value="([^"]*)"`));
        if (match) this.inputs[`.in-${name}`] = {value: match[1], focus() {}};
      }
    }
    get innerHTML() { return this.html || ''; }
    appendChild(child) { child.parent = this; this.children.push(child); }
    get lastElementChild() { return this.children.at(-1); }
    remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); }
    querySelector(selector) {
      if (selector === 'tbody') return this.body || (this.body = new Element('tbody'));
      if (selector === 'td[colspan]') return this.innerHTML.includes('colspan=') ? {} : null;
      if (selector in this.inputs) return this.inputs[selector];
      return this.inputs[selector] || (this.inputs[selector] = new Element());
    }
    querySelectorAll() { return []; }
    addEventListener() {}
    setAttribute() {}
    removeAttribute() {}
    focus() {}
  }
  const get = id => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const context = vm.createContext({
    document: {
      getElementById: get, createElement: tag => new Element(tag), addEventListener() {},
      querySelectorAll: selector => selector === '#tbl-songs tbody tr' ? get('tbl-songs').querySelector('tbody').children : [],
      body: {style: {}},
    },
    window: {addEventListener() {}},
    localStorage: storage,
    setTimeout() {}, alert() {}, confirm: () => true,
    fetch: async (url, options = {}) => {
      const body = options.body ? JSON.parse(options.body) : undefined;
      requests.push({url, body});
      const hook = hooks.findIndex(item => item.matches(url, body));
      if (hook !== -1) return hooks.splice(hook, 1)[0].handle(url, body);
      if (url === '/api/select-video') return response({video: body.video, result: `${body.video}/result`});
      if (url.startsWith('/api/candidates?')) return response({exists: false, candidates: []});
      if (url.startsWith('/api/songs?')) return response({songs: songs.get(new URL(url, 'http://localhost').searchParams.get('video')) || []});
      if (url === '/api/songs') { songs.set(body.video, body.songs); return response({count: body.songs.length}); }
      if (url.startsWith('/api/task/')) return response({status: 'done', messages: [], result: {items: [], out_dir: 'A/result'}});
      return response({task_id: 'test-task'});
    },
  });
  vm.runInContext(script, context);
  return {
    context, requests, songs, get, hooks,
    state: name => vm.runInContext(name, context),
    names: () => get('tbl-songs').querySelector('tbody').children.map(tr => tr.querySelector('.in-name').value),
    edit(name) {
      get('tbl-songs').querySelector('tbody').children[0].querySelector('.in-name').value = name;
      context.markSongsDirty();
    },
  };
}

const tests = [];
const test = (name, run) => tests.push({name, run});

test('waveform opens once per accepted video and added rows retain independent times', async () => {
  const h = harness(), opened = [], added = [];
  h.state('window').waveEditor = {
    open: video => opened.push(video), added: row => added.push(row),
    bindSong() {}, resetCandidateRows() {},
  };
  await h.context.setVideo('A');
  await h.context.setVideo('A');
  const candidate = {start_str: '00:00:11.3', end_str: '00:00:13.5'};
  await h.context.addCandidate(candidate);
  candidate.start_str = '00:00:12.0';
  assert.equal(added[0].querySelector('.in-start').value, '00:00:11.3');
  h.edit('Unsaved');
  h.hooks.push({matches: url => url === '/api/songs', handle: () => response({detail:'invalid'}, false)});
  await assert.rejects(h.context.setVideo('B'));
  assert.deepEqual(opened, ['A']);
  await h.context.setVideo('B');
  assert.deepEqual(opened, ['A', 'B']);
});

test('transcript opens only for accepted assets and clip tabs keep separate content', async () => {
  const h = harness(), events = [];
  h.state('window').fullTranscript = {
    open: video => events.push(video), show: full => events.push(full),
  };
  await h.context.setVideo('A');
  await h.context.setVideo('A');
  h.context.setTranscriptTab('clip', 'clip', 'lyrics');
  assert.equal(h.state('transcriptTabs.get("clip").text'), 'lyrics');
  await h.context.setVideo('B');
  assert.deepEqual(events, ['A', false, 'B']);
  assert.equal(h.state('transcriptTabs.size'), 0);
});

test('legacy and decimal times use the same integer ticks', () => {
  const h = harness();
  for (const text of ['005841', '58:41', '00:58:41']) {
    assert.equal(h.context.parseTicks(text), 35210);
    assert.equal(h.context.parseTicks(text + '.3'), 35213);
  }
  for (const text of ['-00:00:01', '01:60', '60:00', '00:01.12', '00:01.', 'NaN', 'Infinity']) {
    assert.equal(h.context.parseTicks(text), null);
  }
  assert.equal(h.state('fmtH(59.95)'), '00:01:00.0');
  assert.equal(h.state('fmtH(3599.95, true)'), '01:00:00.0');
  assert.equal(h.state('fmtH(0.05)'), '00:00:00.1');
});

test('fine seeks pause, carry and clamp without accumulating drift', () => {
  const h = harness(), p = h.get('player');
  p.duration = 14400.04;
  p.currentTime = 3599.9;
  p.pause = () => { p.paused = true; };
  for (let i = 0; i < 1000; i++) h.context.nudge(0.1);
  assert.equal(p.currentTime, 3699.9);
  assert.equal(p.paused, true);
  for (let i = 0; i < 1000; i++) h.context.nudge(-0.1);
  assert.equal(p.currentTime, 3599.9);
  p.currentTime = 0;
  h.context.nudge(-0.1);
  assert.equal(p.currentTime, 0);
  p.currentTime = 14400;
  h.context.nudge(0.1);
  assert.equal(p.currentTime, p.duration);
  p.paused = false;
  h.context.nudge(-5);
  assert.equal(p.paused, false);
});

test('fractional boundaries survive saving and an invalid edit cannot overwrite them', async () => {
  const h = harness();
  await h.context.setVideo('A');
  await h.context.appendSongRow('Test', '005959.9', '01:00:00');
  const saved = h.songs.get('A')[0];
  assert.equal(saved.start_str, '00:59:59.9');
  assert.equal(saved.end_str, '01:00:00.0');
  const tr = h.get('tbl-songs').querySelector('tbody').children[0];
  assert.equal(tr.querySelector('.length').textContent, '时长 00:00:00.1');
  for (const value of ['00:59:59.9', '00:59:59.8', '01:00:00.01']) {
    tr.querySelector('.in-end').value = value;
    h.context.markSongsDirty();
    assert.equal(await h.context.saveSongs(), false);
    assert.equal(h.songs.get('A')[0], saved);
    assert.equal(h.state('songsDirty'), true);
  }
});

test('blocked browser storage does not prevent opening or editing a video', async () => {
  const denied = () => { throw Error('storage denied'); };
  const h = harness({getItem: denied, setItem: denied});
  await h.context.setVideo('A');
  await h.context.appendSongRow('Manual', '00:00:01', '00:00:05');
  assert.deepEqual(h.names(), ['Manual']);
  assert.equal(h.songs.get('A')[0].name, 'Manual');
});

test('reopening the same player keeps the loaded source and speed', async () => {
  const h = harness();
  const player = h.get('player');
  let loads = 0;
  Object.defineProperty(player, 'src', {set() { loads++; }});
  h.get('chk-player').checked = true;
  await h.context.setVideo('A');
  h.context.setRate(1.5);
  h.context.initPlayer();
  assert.equal(loads, 1);
  assert.equal(player.playbackRate, 1.5);
  h.get('chk-player').checked = false;
  await h.context.setVideo('B');
  assert.equal(loads, 1);
  h.get('chk-player').checked = true;
  h.context.initPlayer();
  assert.equal(loads, 2);
  assert.equal(player.dataset.src, '/api/stream?path=B');
});

test('switch loads the requested session and saves old edits to the old video', async () => {
  const h = harness();
  h.songs.set('A', [row('Song A')]);
  h.songs.set('B', [row('Song B')]);
  await h.context.setVideo('A');
  h.edit('Edited A');
  await h.context.setVideo('B');
  assert.deepEqual(h.names(), ['Song B']);
  assert.equal(h.songs.get('A')[0].name, 'Edited A');
  assert.equal(h.state('outDir'), 'B/result');
  assert(h.requests.some(r => r.url === '/api/songs?video=B'));
  assert(h.requests.some(r => r.url === '/api/candidates?video=B'));
});

test('failed save blocks switching and retains the editable old list', async () => {
  const h = harness();
  h.songs.set('A', [row('Song A')]);
  await h.context.setVideo('A');
  h.edit('Unsaved A');
  h.hooks.push({matches: url => url === '/api/songs', handle: () => response({detail: 'Invalid time'}, false)});
  await assert.rejects(h.context.setVideo('B'), /保存失败/);
  assert.equal(h.state('currentVideo'), 'A');
  assert.deepEqual(h.names(), ['Unsaved A']);
  assert(!h.requests.some(r => r.url === '/api/select-video' && r.body.video === 'B'));
});

test('late songs response cannot replace the newer session', async () => {
  const h = harness(), pending = deferred();
  h.songs.set('A', [row('Song A')]);
  h.songs.set('B', [row('Song B')]);
  await h.context.setVideo('A');
  h.hooks.push({matches: url => url === '/api/songs?video=A', handle: () => pending.promise});
  const oldLoad = h.context.loadSongs();
  await h.context.setVideo('B');
  pending.resolve(response({songs: [row('Old A')]}));
  await oldLoad;
  assert.deepEqual(h.names(), ['Song B']);
});

test('saving during session load cannot clear the stored list', async () => {
  const h = harness(), pending = deferred();
  h.songs.set('B', [row('Song B')]);
  h.hooks.push({matches: url => url === '/api/songs?video=B', handle: () => pending.promise});
  const switching = h.context.setVideo('B');
  await flush();
  assert.equal(await h.context.saveSongs(), false);
  await assert.rejects(h.context.appendSongRow('Wrong row', '00:00:01', '00:00:05'), /尚未加载/);
  assert.equal(h.songs.get('B')[0].name, 'Song B');
  assert.equal(h.get('btn-add-row').disabled, true);
  pending.resolve(response({songs: [row('Song B')]}));
  await switching;
  assert.deepEqual(h.names(), ['Song B']);
  assert.equal(h.get('btn-add-row').disabled, false);
});

test('late reload cannot discard edits made while loading', async () => {
  const h = harness(), pending = deferred();
  h.songs.set('A', [row('Song A')]);
  await h.context.setVideo('A');
  h.hooks.push({matches: url => url === '/api/songs?video=A', handle: () => pending.promise});
  const loading = h.context.loadSongs();
  h.edit('New edit');
  pending.resolve(response({songs: [row('Old saved row')]}));
  await loading;
  assert.deepEqual(h.names(), ['New edit']);
  assert.equal(h.state('songsDirty'), true);
});

test('rapid selections keep the latest selection despite response order', async () => {
  const h = harness(), pending = deferred();
  h.hooks.push({matches: (url, body) => url === '/api/select-video' && body.video === 'B', handle: () => pending.promise});
  const selectingB = h.context.setVideo('B');
  await h.context.setVideo('C');
  pending.resolve(response({video: 'B', result: 'B/result'}));
  assert.equal(await selectingB, false);
  assert.equal(h.state('currentVideo'), 'C');
  assert.equal(h.state('outDir'), 'C/result');
});

test('save requests are ordered and retain their captured video and rows', async () => {
  const h = harness(), pending = deferred();
  h.songs.set('A', [row('Song A')]);
  await h.context.setVideo('A');
  h.edit('First edit');
  h.hooks.push({matches: url => url === '/api/songs', handle: () => pending.promise});
  const first = h.context.saveSongs();
  await flush();
  h.edit('Second edit');
  const second = h.context.saveSongs();
  await flush();
  assert.equal(h.requests.filter(r => r.url === '/api/songs').length, 1);
  pending.resolve(response({count: 1}));
  assert.equal(await first, true);
  assert.equal(await second, true);
  assert.equal(h.songs.get('A')[0].name, 'Second edit');
  assert.equal(h.state('songsDirty'), false);
});

test('editing during auto-save blocks switching instead of discarding edits', async () => {
  const h = harness(), pending = deferred();
  h.songs.set('A', [row('Song A')]);
  await h.context.setVideo('A');
  h.edit('First edit');
  h.hooks.push({matches: url => url === '/api/songs', handle: () => pending.promise});
  const switching = h.context.setVideo('B');
  const rejected = assert.rejects(switching, /发生修改/);
  await flush();
  h.edit('Newer edit');
  pending.resolve(response({count: 1}));
  await rejected;
  assert.equal(h.state('currentVideo'), 'A');
  assert.deepEqual(h.names(), ['Newer edit']);
});

test('analysis completion keeps unsaved manual edits', async () => {
  const h = harness();
  h.songs.set('A', [row('Song A')]);
  await h.context.setVideo('A');
  h.edit('Unsaved title');
  const count = h.requests.filter(r => r.url.startsWith('/api/songs?')).length;
  await h.get('btn-analyze').onclick();
  assert.deepEqual(h.names(), ['Unsaved title']);
  assert.equal(h.state('songsDirty'), true);
  assert.equal(h.requests.filter(r => r.url.startsWith('/api/songs?')).length, count);
});

test('adding a candidate carries its suggested title without replacing manual edits', async () => {
  const h = harness();
  await h.context.setVideo('A');
  const clip = {index:1, start:1, end:5, start_str:'00:00:01.0', end_str:'00:00:05.0'};
  clip.matchKey = h.context.matchKey(clip);
  h.context.publishMatch(clip.matchKey, {candidates:[{title:'First'}]});
  await h.context.addCandidate(clip);
  assert.deepEqual(h.names(), ['First']);
  h.edit('Manual');
  h.context.publishMatch(clip.matchKey, {candidates:[{title:'Second'}]});
  assert.deepEqual(h.names(), ['Manual']);
  await h.context.setVideo('B');
  assert.equal(h.context.suggestedTitle(clip), '');
});

test('spoken hints need manual confirmation before filling the title', () => {
  const h = harness();
  const hint = {title:'Example', sources:['announcement']};
  h.context.publishMatch('clip', {candidates:[hint]});
  assert.equal(h.context.suggestedTitle({matchKey:'clip'}), '');
  assert.equal(h.context.matchLabel(hint), '报幕提示 · 未核验');
});

test('old recognition results cannot populate the new video', async () => {
  const h = harness(), pending = deferred();
  await h.context.setVideo('A');
  vm.runInContext('var rendered = 0; renderRecognizeResult = () => { rendered++; };', h.context);
  h.hooks.push({matches: url => url.startsWith('/api/task/'), handle: () => pending.promise});
  h.get('use-netease').checked = true;
  const recognizing = h.context.recognizeSegment(1, 5, '00:00:01', '00:00:05');
  await flush();
  assert.equal(h.requests.find(r => r.url === '/api/recognize').body.use_netease, true);
  await h.context.setVideo('B');
  pending.resolve(response({status: 'done', messages: [], result: {candidates: []}}));
  await recognizing;
  assert.equal(h.state('rendered'), 0);
});

test('partial export saves the full list before sending the selected indices', async () => {
  const h = harness();
  h.songs.set('A', [row('First'), row('Second')]);
  await h.context.setVideo('A');
  h.edit('Still saved');
  const songs = h.context.collectSongs();
  await h.context.runExport({selected_indices:[1], export:{mode:'mp3'}, songs});
  assert.equal(h.songs.get('A').length, 2);
  assert.equal(h.songs.get('A')[0].name, 'Still saved');
  const request = h.requests.find(r => r.url === '/api/cut');
  assert.deepEqual(request.body.selected_indices, [1]);
  assert.equal(request.body.export.mode, 'mp3');
  assert.deepEqual(request.body.songs, h.songs.get('A'));
});

test('old cut completion does not change the new output directory', async () => {
  const h = harness(), pending = deferred();
  h.songs.set('A', [row('Song A')]);
  await h.context.setVideo('A');
  h.hooks.push({matches: url => url.startsWith('/api/task/'), handle: () => pending.promise});
  const cutting = h.get('btn-cut').onclick();
  await flush();
  await h.context.setVideo('B');
  pending.resolve(response({status: 'done', messages: [], result: {out_dir: 'A/result', items: []}}));
  await cutting;
  assert.equal(h.state('outDir'), 'B/result');
});

(async () => {
  for (const {name, run} of tests) {
    await run();
    console.log(`PASS ${name}`);
  }
  console.log(`${tests.length} frontend regression tests passed`);
})().catch(error => { console.error(error); process.exitCode = 1; });
