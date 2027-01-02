(() => {
'use strict';

const clamp = (x, min, max) => Math.max(min, Math.min(x, max));
function zoomView(left, span, total, ratio, anchor) {
  const size = clamp(Math.round(span * ratio), Math.min(10, total), total);
  return {left: clamp(left + (span - size) * anchor, 0, total - size), span: size};
}
function toTick(x, width, left, span, total) {
  return clamp(Math.round(left + clamp(x / width, 0, 1) * span), 0, total);
}
function crossing(last, point, box) {
  const dx = point.clientX - last.clientX, dy = point.clientY - last.clientY;
  const tx = dx ? ((dx < 0 ? box.left : box.right) - last.clientX) / dx : Infinity;
  const ty = dy ? ((dy < 0 ? box.top : box.bottom) - last.clientY) / dy : Infinity;
  return last.clientX + dx * Math.min(1, tx, ty);
}
function clipRange(a, b, selection) {
  if (selection && a >= selection.a && a <= selection.b) return {...selection};
  return {a: Math.min(a, b), b: Math.max(a, b)};
}
function hit(x, y, a, b, pos) {
  if (y >= 19 && Math.min(Math.abs(x - a), Math.abs(x - b)) <= 7) {
    return Math.abs(x - a) <= Math.abs(x - b) ? 'a' : 'b';
  }
  return Math.abs(x - pos) <= 7 ? 'play' : 'pan';
}
// 按画布实际比例合并不足 2 像素的区间，不改原始数据，放大时可立即恢复。
function visibleZones(data, size, width) {
  const limit = Math.ceil(2 * size / width);
  if (data.zoneLimit === limit) return data.visibleZones;
  const runs = data.zones, result = [];
  let start = runs[0]?.[0];
  for (let i = 0; i < runs.length; i++) {
    const [, end, kind] = runs[i], prev = result.at(-1), next = runs[i+1];
    if (prev && prev[2] === kind) {
      prev[1] = end;
    } else if (end - start < limit && (prev || next)) {
      if (prev && (!next || prev[2] === next[2] || prev[1]-prev[0] >= next[1]-next[0])) {
        prev[1] = end;
      } else {
        continue; // 保留起点，让下一段覆盖当前短段。
      }
    } else {
      result.push([start, end, kind]);
    }
    start = end;
  }
  data.zoneLimit = limit;
  data.visibleZones = result;
  return result;
}
if (typeof module !== 'undefined' && module.exports) {
  module.exports = {zoomView, toTick, crossing, clipRange, hit, visibleZones};
  return;
}

const el = id => document.getElementById(id);
const keys = window.editorKeys;
const player = el('player'), overview = el('overview'), detail = el('wave-overlay');
const client = crypto.randomUUID?.() || String(Math.random());
let source = '', generation = 0, ready = false, total = 0, left = 0, span = 0;
let heightStep = 0; // 仅控制主波形显示，每三档高度翻倍。
let selected = null, cancel = null, frame = 0, timer = 0, pending = null;
let selecting = false, dropCell = null, addingCandidate = false;
const candidates = new Map(), past = [], future = [];
const layers = [overview, el('wave-data')];
const zoneColors = ['', '#579dff', '#36d399', '#a78bfa'];
let showZones = true;
try { showZones = localStorage.getItem('amc_wave_zones') !== 'off'; } catch {}
const volume = createVolumeEditor({
  player, surface, color, gesture, status, record, focus,
  getView: () => ({left, span, total, ready, selected:valid(selected) ? range(selected) : null}),
  busy: () => !!cancel,
  repaint: () => layers.forEach(paint),
});

function status(text, retry = false) {
  el('wave-status').textContent = text;
  el('wave-status').title = text;
  el('wave-retry').hidden = !retry;
}
function shortcutHint() {
  if (!ready || !el('wave-retry').hidden) return;
  const hint = selected?.original ? [
    keys.label('prev') && keys.label('prev') + ' 上一段',
    keys.label('next') && keys.label('next') + ' 下一段',
    keys.label('add') && keys.label('add') + ' 加入清单并前进',
  ] : ['Ctrl + 滚轮调整波形高度', 'Shift 拖动划选',
       keys.label('play') && keys.label('play') + ' 播放', '拖橙色指针到清单时间框'];
  status(hint.filter(Boolean).join(' · ') || '拖动选区边缘调整起止时间');
}
function updateShortcuts() {
  keys.describe(el('mark-a'), '用播放位置设置起点', 'start');
  keys.describe(el('mark-b'), '用播放位置设置终点', 'end');
  keys.describe(el('wave-play'), '播放或暂停', 'play');
  keys.describe(el('toggle-play'), '播放或暂停', 'play');
  keys.describe(el('btn-save-songs'), '保存清单', 'save');
  keys.describe(el('wave-undo'), '撤销', 'undo');
  keys.describe(el('wave-redo'), '重做', 'redo', 'redoAlt');
  keys.describe(el('wave-clock'), '定位播放指针 · 微调 0.1 秒或移动 5 秒', 'back', 'forward', 'back5', 'forward5');
  sync();
  shortcutHint();
}
function open(video, volumeData) {
  cancel?.();
  selecting = false;
  el('wave-select').setAttribute('aria-pressed','false');
  source = video;
  heightStep = 0;
  selected = null;
  total = left = span = 0;
  past.length = future.length = 0;
  candidates.clear();
  volume.open(video, volumeData);
  sync();
  prepare();
}
async function prepare() {
  const token = ++generation;
  ready = false;
  volume.sync();
  clearTimeout(timer);
  timer = 0;
  pending?.abort();
  pending = new AbortController();
  const signal = pending.signal;
  for (const layer of layers) {
    layer.request?.abort();
    layer.data = null;
  }
  draw();
  status('准备音轨…');
  try {
    const task = await apiRequest('/api/waveform/prepare', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({video: source, client}), signal,
    });
    while (token === generation) {
      const result = await apiRequest('/api/task/' + task.task_id, {signal});
      if (token !== generation) return;
      if (result.status === 'error') throw Error(result.error);
      if (result.status === 'done') {
        ready = true;
        total = Math.max(1, Math.ceil(result.result.duration * 10));
        span = Math.min(3000, total);
        left = 0;
        shortcutHint();
        volume.sync();
        focus();
        resume();
        return;
      }
      const progress = result.messages?.at(-1);
      if (progress?.startsWith('生成波形')) status(progress);
      await new Promise(resolve => setTimeout(resolve, 550));
    }
  } catch (err) {
    if (token === generation) status('波形不可用 · ' + err.message, true);
  }
}

// 检测完成后只刷新两个波形图层，保留视区、选区和编辑历史。
function refreshZones() {
  for (const canvas of layers) {
    canvas.request?.abort();
    canvas.data = null;
    fetchLayer(canvas);
  }
}

// 局部视区预取左右各半屏，平移时先重绘已有部分。
async function fetchLayer(canvas) {
  const width = canvas.clientWidth;
  if (!ready || !width) return;
  const all = canvas === overview;
  const from = all ? 0 : left, size = all ? total : span;
  const scale = size / width, data = canvas.data;
  if (data && data.from <= from && data.to >= from + size &&
      scale / data.scale > .7 && scale / data.scale < 1.4) {
    canvas.request?.abort();
    return;
  }
  const start = Math.max(0, from - size / 2), end = Math.min(total, from + 1.5 * size);
  const params = new URLSearchParams({video: source, start: start / 10, end: end / 10,
    width: Math.min(8192, Math.ceil((end - start) / scale * 1.5))});
  canvas.request?.abort();
  canvas.request = new AbortController();
  const signal = canvas.request.signal;
  try {
    const result = await apiRequest('/api/waveform?' + params, {signal});
    if (signal.aborted) return;
    canvas.data = {...result, from: start, to: end, scale};
    paint(canvas);
  } catch (err) {
    if (!signal.aborted) status('波形读取失败 · ' + err.message, true);
  }
}

function surface(canvas) {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w || !h) return null;
  const dpr = Math.min(2, devicePixelRatio || 1);
  if (canvas.width !== Math.round(w*dpr)) canvas.width = Math.round(w*dpr);
  if (canvas.height !== Math.round(h*dpr)) canvas.height = Math.round(h*dpr);
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  return {ctx, w, h};
}
function color(name) {
  return getComputedStyle(document.body).getPropertyValue('--' + name);
}
function paint(canvas) {
  const surfaceInfo = surface(canvas);
  if (!surfaceInfo || !ready) return;
  const {ctx, w, h} = surfaceInfo;
  const all = canvas === overview, data = canvas.data;
  const offset = all ? 0 : left, size = all ? total : span;
  const top = all ? 0 : 19, mid = (h + top) / 2;
  ctx.fillStyle = color('line');
  ctx.fillRect(0, mid, w, 1);
  if (!all) {
    const steps = [1,2,5,10,20,50,100,150,300,600,1200,3000,6000,18000,36000,72000];
    const step = steps.find(n => n * w / size > 96) || 144000;
    ctx.font = '11px Consolas, monospace';
    ctx.fillStyle = color('muted');
    for (let t = Math.ceil(left / step)*step; t < left + span; t += step) {
      const x = (t-left)*w/span;
      ctx.fillText(formatTicks(t), x+3, 12);
      ctx.fillRect(x, 13, 1, 5);
    }
  }
  if (data) {
    ctx.fillStyle = color('wave');
    const dx = data.step * 10 * w / size;
    const scale = (h-top) / 65536 * (all ? 1 : 2 ** (heightStep / 3));
    if (!all && heightStep > 0) {
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, top, w, h-top);
      ctx.clip();
    }
    const first = (data.start * 10 - offset) * w / size;
    const ranges = volume.ranges;
    let j = 0;
    for (let i = 0; i < data.peaks.length; i += 2) {
      const x = first + i / 2 * dx;
      if (x < -dx || x > w) continue;
      const tick = (data.start + i / 2 * data.step) * 10;
      while (j < ranges.length && tick >= ranges[j][1]) j++;
      const gain = j < ranges.length && tick >= ranges[j][0] ? ranges[j][2] / 100 : 1;
      const low = clamp(data.peaks[i]*gain,-32768,32767), high = clamp(data.peaks[i+1]*gain,-32768,32767);
      ctx.fillRect(Math.floor(x), mid-high*scale, Math.ceil(dx), Math.max(1,(high-low)*scale));
    }
    if (!all && heightStep > 0) ctx.restore();
    if (showZones && data.zones) {
      const height = all ? 3 : 4;
      for (const [start, end, kind] of visibleZones(data, size, w)) {
        if (!kind) continue;
        const a = Math.round((start-offset)*w/size), b = Math.round((end-offset)*w/size);
        if (b <= 0 || a >= w || b <= a) continue;
        ctx.fillStyle = zoneColors[kind];
        ctx.fillRect(a, h-height, b-a, height);
      }
    }
  }
  if (all) {
    ctx.strokeStyle = color('accent');
    ctx.strokeRect(left*w/total+.5, .5, Math.max(2, span*w/total-1), h-1);
  }
}
function xOf(tick) {
  return (tick - left) * detail.clientWidth / span;
}
function overlay() {
  const s = surface(detail);
  if (!s || !ready) return;
  const {ctx, h} = s;
  if (valid(selected)) {
    const a = xOf(selected.a), b = xOf(selected.b);
    ctx.fillStyle = color('accent');
    ctx.globalAlpha = .16;
    ctx.fillRect(a, 18, b-a, h-18);
    ctx.globalAlpha = 1;
    for (const x of [a,b]) {
      ctx.fillRect(x-1, 18, 2, h-18);
      ctx.fillRect(x-4, 18, 8, 9);
    }
  }
  if (selected?.draft && selected.b === null) {
    ctx.fillStyle = color('accent');
    ctx.fillRect(xOf(selected.a)-1, 18, 2, h-18);
  }
  ctx.fillStyle = color('play');
  const x = xOf(player.currentTime * 10);
  volume.position(x, s.w);
  ctx.fillRect(x-1, 0, 2, h);
  ctx.beginPath();
  ctx.moveTo(x-6, 0); ctx.lineTo(x+6, 0); ctx.lineTo(x, 8); ctx.fill();
}
function draw() {
  layers.forEach(paint);
  volume.draw();
  overlay();
  if (ready && detail.clientWidth && !timer) {
    timer = setTimeout(() => { timer = 0; layers.forEach(fetchLayer); }, 50);
  }
}
function view(start, size = span) {
  if (!ready) return;
  span = Math.min(total, size);
  left = clamp(start, 0, total-span);
  draw();
}
function zoom(ratio, anchor = .5) {
  if (!ready || cancel) return;
  const next = zoomView(left, span, total, ratio, anchor);
  view(next.left, next.span);
}
function focus() {
  if (!ready) return;
  if (!valid(selected)) return draw();
  const size = Math.min(total, Math.max(100, Math.round((selected.b-selected.a)*1.25)));
  view((selected.a+selected.b-size)/2, size);
}
function playFrame() {
  frame = 0;
  if (!ready || !detail.clientWidth) return;
  overlay();
  if (!player.paused) frame = requestAnimationFrame(playFrame);
}
function resume() {
  if (!frame && ready && detail.clientWidth) frame = requestAnimationFrame(playFrame);
}

// 候选保留原始数据，以原始范围区分筛选后重新创建的行。清单各自持有独立边界。
const range = item => ({a: item.a, b: item.b});
const valid = item => item && item.a != null && item.b != null && item.a >= 0 && item.b > item.a;
function candidate(original, row) {
  const key = [original.index, original.start, original.end].join(':');
  let item = candidates.get(key);
  if (!item) {
    item = {original, data: {...original}, a: parseTicks(original.start_str), b: parseTicks(original.end_str)};
    candidates.set(key, item);
  }
  item.row = row;
  row.segment = item;
  row.classList.toggle('selected', item === selected);
  return item.data;
}
function resetCandidateRows() {
  candidates.forEach(item => item.row = null);
}
function sync() {
  const ok = !!valid(selected);
  el('edit-source').textContent = !selected ? '未选择片段' : selected.draft ? '自由选区' :
    selected.original ? '候选 ' + selected.original.index : '清单 ' + selected.row.rowIndex;
  for (const k of ['a','b']) {
    const input = el('edit-' + k);
    input.disabled = !ok;
    input.value = ok ? formatTicks(selected[k]) : '';
  }
  el('edit-length').textContent = ok ? '时长 ' + formatTicks(selected.b-selected.a) : '';
  el('wave-add').disabled = el('wave-append').disabled = !ok;
  el('mark-a').textContent = selected?.draft ? '起 ' + formatTicks(selected.a) : ('起点 ' + keys.label('start')).trim();
  el('mark-b').textContent = selected?.draft && ok ? '止 ' + formatTicks(selected.b) : ('终点 ' + keys.label('end')).trim();
  el('time-panel').querySelectorAll('[data-adjust]').forEach(b => b.disabled = !ok);
  el('wave-undo').disabled = !past.length;
  el('wave-redo').disabled = !future.length;
  volume.sync();
  overlay();
}
function select(row, locate = true) {
  selected?.row?.classList.remove('selected');
  selected = row?.segment || null;
  row?.classList.add('selected');
  sync();
  if (locate) focus();
  shortcutHint();
}
function moveCandidate(step) {
  const list = [...el('tbl-cand').querySelectorAll('tbody tr.cand')];
  if (!list.length) return status('当前没有可用候选');
  const index = list.indexOf(selected?.row);
  const row = list[index < 0 ? (step > 0 ? 0 : list.length - 1) : index + step];
  if (!row) return status(step > 0 ? '已到最后一段' : '已到第一段');
  select(row);
  row.scrollIntoView({block:'nearest', inline:'nearest'});
  row.focus({preventScroll:true});
  if (el('chk-player').checked && Number.isFinite(player.duration)) seek(selected.a);
}
async function addAndAdvance() {
  const item = selected;
  if (addingCandidate || !item?.original || !item.row || !songsLoaded) return;
  const {row, a, b} = item, focusBeforeSave = document.activeElement;
  // 保存失败时新增行仍留在表中，重试不能再追加一条。
  const exists = [...rows().rows].some(r => r.segment?.a === a && r.segment.b === b);
  addingCandidate = true;
  try {
    const saved = exists ? await saveSongs() : await addCandidate(item.data);
    if (!saved || selected !== item || item.row !== row || item.a !== a || item.b !== b) return;
    if (songsDirty || cancel || document.activeElement !== focusBeforeSave ||
        document.querySelector('dialog[open], .modal[style*="flex"]')) return;
    moveCandidate(1);
    if (selected === item) status('已保存，当前是最后一段');
  } finally {
    addingCandidate = false;
  }
}
function update(item, pair) {
  Object.assign(item, pair);
  if (item.draft) { sync(); return; }
  const {row, a, b} = item;
  if (item.original) {
    Object.assign(item.data, {start: a/10, end: b/10, duration: (b-a)/10,
      start_str: formatTicks(a), end_str: formatTicks(b)});
    if (row) {
      row.cells[1].textContent = item.data.start_str;
      row.cells[2].textContent = item.data.end_str;
      row.cells[3].textContent = '时长 ' + formatTicks(b-a, true);
      for (const i of [1, 2]) {
        const label = i === 1 ? '开始' : '结束';
        row.cells[i].setAttribute('aria-label', '试听第 ' + item.original.index + ' 段' + label + '位置 ' + row.cells[i].textContent);
      }
    }
  } else {
    item.start.value = formatTicks(a);
    item.end.value = formatTicks(b);
    item.refresh();
  }
  if (selected === item) sync();
}
function record(action) {
  past.push(action);
  if (past.length > 100) past.shift();
  future.length = 0;
  sync();
}
function commit(item, before) {
  if (item.a === before.a && item.b === before.b) return;
  if (item.draft) return sync();
  if (!item.original) markSongsDirty();
  if (valid(before)) record({item, before, after: range(item)});
  else { future.length = 0; sync(); }
}
function adjust(k, tick) {
  if (!valid(selected)) return;
  const next = {...range(selected), [k]: tick};
  const error = checkRange(next.a, next.b);
  if (error || tick < 0 || (ready && tick > total)) {
    sync();
    el('edit-length').textContent = error || '时间超出范围';
    return;
  }
  const before = range(selected);
  update(selected, next);
  commit(selected, before);
  if (tick < left || tick > left + span) focus();
}
function bindSong(row, start, end, refresh) {
  const item = {row, start, end, refresh, a: parseTicks(start.value), b: parseTicks(end.value)};
  row.segment = item;
  row.querySelectorAll('.take-time').forEach(button => {
    button.onclick = () => fillTime(button.parentElement, Math.round(player.currentTime * 10));
  });
  row.onclick = e => {
    if (e.target.closest('button,.export-check')) return;
    if (selected !== item || !e.target.closest('input')) select(row);
  };
  function changed() {
    const pair = {a: parseTicks(start.value), b: parseTicks(end.value)};
    if (checkRange(pair.a, pair.b)) return;
    const before = range(item);
    Object.assign(item, pair);
    if (selected !== item) select(row);
    commit(item, before);
    if (item.a < left || item.b > left + span) focus();
  }
  for (const input of [start,end]) {
    input.addEventListener('change', changed);
    input.addEventListener('focus', () => { if (selected !== item) select(row); });
  }
  row.querySelectorAll('[data-step]').forEach(button => button.addEventListener('click', changed));
}
function rows() {
  return el('tbl-songs').querySelector('tbody');
}
function renumber() {
  if (!rows().rows.length) {
    rows().innerHTML = '<tr><td colspan="5">从左侧候选段加入清单，或点击“添加片段”手动填写。</td></tr>';
  }
  [...rows().rows].forEach((row, i) => {
    if (!row.segment) return;
    row.cells[0].querySelector('span').textContent = i + 1;
    row.querySelectorAll('[aria-label]').forEach(node => {
      node.setAttribute('aria-label', node.getAttribute('aria-label').replace(/第 \d+ 段/, '第 ' + (i+1) + ' 段'));
    });
  });
}
function added(row, autosave = true) {
  record({row, index: row.sectionRowIndex, add: true, autosave});
}
function remove(row) {
  const index = row.sectionRowIndex;
  if (selected === row.segment) select(null);
  row.remove();
  renumber();
  markSongsDirty();
  record({row, index, add: false, autosave: true});
  return saveSongs();
}
function history(undo) {
  if (cancel) return;
  const action = (undo ? past : future).pop();
  if (!action) return;
  const {item, row, index, add, autosave} = action;
  if (action.volume) {
    volume.restore(undo ? action.before : action.after);
  } else if (item) {
    update(item, undo ? action.before : action.after);
    if (item.row) select(item.row);
    if (!item.original) markSongsDirty();
  } else {
    if (add !== undo) {
      rows().querySelector('td[colspan]')?.parentElement.remove();
      rows().insertBefore(row, rows().rows[index] || null);
      select(row);
    } else {
      if (selected === row.segment) select(null);
      row.remove();
    }
    renumber();
    markSongsDirty();
    if (autosave) saveSongs();
  }
  (undo ? future : past).push(action);
  sync();
}
function append(pair) {
  if (!valid(pair) || !songsLoaded || checkRange(pair.a, pair.b)) return;
  const same = selected && selected.a === pair.a && selected.b === pair.b;
  appendSongRow(same ? suggestedTitle(selected.data) : '', formatTicks(pair.a), formatTicks(pair.b)).catch(reportError);
}

function draft(a, b = null) {
  selected?.row?.classList.remove('selected');
  selected = {draft:true, a, b};
  sync();
}
function mark(k) {
  if (!source || cancel || !Number.isFinite(player.duration)) return;
  const tick = Math.round(player.currentTime * 10);
  if (selected?.original) {
    if (!selected.row) return status('当前候选已被过滤，请重新选择');
    adjust(k, tick);
    return;
  }
  if (selected?.row) {
    const input = k === 'a' ? selected.start : selected.end;
    fillTime(input.parentElement, tick);
    return;
  }
  if (k === 'a') {
    draft(tick);
    status('已设起点，移动指针后' + (keys.label('end') ? '按 ' + keys.label('end') : '点击终点') + ' 设置终点');
  } else if (!selected?.draft || tick <= selected.a) {
    status('请先' + (keys.label('start') ? '按 ' + keys.label('start') : '点击起点') + ' 设置更早的起点');
  } else {
    draft(selected.a, tick);
    status('选区长 ' + formatTicks(tick-selected.a) + ' · 点击 ＋ 清单 或拖入清单');
  }
}
function fillTime(cell, tick) {
  if (!songsLoaded || !Number.isFinite(player.duration)) return;
  const row = cell.closest('tr'), item = row.segment;
  const start = cell.contains(item.start);
  const before = {a:parseTicks(item.start.value), b:parseTicks(item.end.value)};
  const next = {...before, [start ? 'a' : 'b']:tick};
  const error = checkRange(next.a, next.b);
  if (error && !(start && before.b === 0 && before.a === 0)) {
    status(error);
    el('save-state').textContent = error;
    return;
  }
  update(item, next);
  select(row, false);
  commit(item, before);
  status(error ? '起点已填，请继续设置终点' : '已填写' + (start ? '起点 ' : '终点 ') + formatTicks(tick));
}

function gesture(event, move, finish) {
  const target = event.currentTarget, id = event.pointerId;
  event.preventDefault();
  target.setPointerCapture(id);
  const moving = e => { if (e.pointerId === id) move(e); };
  const end = e => { if (e.pointerId === id) stop(e.type !== 'pointerup', e); };
  const events = ['pointercancel','lostpointercapture','pointerup'];
  function stop(abort, e) {
    cancel = null;
    target.removeEventListener('pointermove', moving);
    events.forEach(type => target.removeEventListener(type, end));
    if (target.hasPointerCapture(id)) target.releasePointerCapture(id);
    el('panel-songs').classList.remove('receiving');
    el('wave-ghost').hidden = true;
    finish(abort, e);
  }
  cancel = () => stop(true);
  target.addEventListener('pointermove', moving);
  events.forEach(type => target.addEventListener(type, end));
}
function seek(tick) {
  if (!el('chk-player').checked) {
    if (el('chk-player').disabled) return status('请先打开视频预览');
    el('chk-player').click();
  }
  player.currentTime = clamp(tick/10, 0, Number.isFinite(player.duration) ? player.duration : total/10);
  overlay();
}
function mode(e, box) {
  return hit(e.clientX-box.left, e.clientY-box.top,
    valid(selected) ? xOf(selected.a) : Infinity, valid(selected) ? xOf(selected.b) : Infinity,
    xOf(player.currentTime*10));
}
function receives(p) {
  return songsLoaded && document.elementFromPoint(p.clientX, p.clientY)?.closest('#panel-songs');
}
function begin(e) {
  if (!ready || cancel || e.button !== 0) return;
  // 先确认上一个文本输入，避免保存或拖动时读到尚未提交的边界。
  if (document.activeElement instanceof HTMLInputElement) document.activeElement.blur();
  detail.focus({preventScroll:true});
  const box = detail.getBoundingClientRect(), origin = left, startSpan = span;
  const item = selected, initial = valid(item) ? range(item) : null, oldPos = player.currentTime;
  const at = (x, offset = origin) => toTick(x - box.left, box.width, offset, startSpan, total);
  const down = at(e.clientX), kind = e.shiftKey || selecting ? 'select' : mode(e, box);
  if (kind === 'play') player.pause();
  let moved = false, last = e, exit = null, clip = null, pointer = e, animation = 0;
  function boundary() {
    const t = at(pointer.clientX, left);
    const pair = kind === 'a' ? {a: Math.min(initial.b-1, t), b: initial.b}
      : {a: initial.a, b: Math.max(initial.a+1, t)};
    if (!checkRange(pair.a, pair.b)) update(item, pair);
  }
  function edge() {
    const x = pointer.clientX;
    const dir = x < box.left+32 ? -1 : x > box.right-32 ? 1 : 0;
    const next = clamp(left + dir * Math.max(.1, 4*span/box.width), 0, total-span);
    if (left !== next) { view(next); boundary(); }
    animation = requestAnimationFrame(edge);
  }
  function move(p) {
    const dx = p.clientX-e.clientX, dy = p.clientY-e.clientY;
    if (!moved && Math.hypot(dx, dy) < 4) return;
    moved = true;
    if (kind === 'select') {
      const tick = at(p.clientX);
      draft(Math.min(down,tick), Math.max(down,tick));
      return;
    }
    if (kind === 'play') {
      dropCell?.classList.remove('receiving');
      dropCell = document.elementFromPoint(p.clientX,p.clientY)?.closest('#tbl-songs .boundary');
      dropCell?.classList.add('receiving');
      const outside = p.clientY < box.top || p.clientY > box.bottom;
      const ghost = el('wave-ghost');
      ghost.hidden = !outside;
      if (!outside) return seek(at(p.clientX));
      ghost.textContent = '填入 ' + fmtH(oldPos);
      ghost.style.left = p.clientX + 10 + 'px';
      ghost.style.top = Math.max(0,p.clientY-35) + 'px';
      return;
    }
    if (kind !== 'pan') {
      pointer = p;
      boundary();
      if (!animation) animation = requestAnimationFrame(edge);
      return;
    }
    if (!clip) {
      const outside = Math.max(box.left-p.clientX, p.clientX-box.right, box.top-p.clientY, p.clientY-box.bottom);
      if (outside <= 0) { last = p; exit = null; }
      else if (exit === null) exit = at(crossing(last, p, box));
      if (outside < 22) return view(origin - dx*startSpan/box.width);
      view(origin);
      clip = clipRange(down, exit, initial);
    }
    const ghost = el('wave-ghost');
    ghost.hidden = false;
    ghost.textContent = valid(clip) ? formatTicks(clip.a) + ' → ' + formatTicks(clip.b) +
      ' · ' + formatTicks(clip.b-clip.a, true) : '区间过短';
    ghost.style.left = Math.max(0, Math.min(innerWidth-ghost.offsetWidth-6, p.clientX+12))+'px';
    ghost.style.top = Math.max(0, p.clientY-42)+'px';
    el('panel-songs').classList.toggle('receiving', !!(valid(clip) && receives(p)));
  }
  gesture(e, move, (abort, p) => {
    cancelAnimationFrame(animation);
    dropCell?.classList.remove('receiving');
    dropCell = null;
    if (kind === 'select') {
      if (abort || !moved || !valid(selected)) {
        selected = item;
        item?.row?.classList.add('selected');
        if (!abort) seek(down);
        sync();
      } else {
        selecting = false;
        el('wave-select').setAttribute('aria-pressed','false');
        status('选区长 ' + formatTicks(selected.b-selected.a) + ' · 拖边缘微调或加入清单');
      }
      return;
    }
    if (kind === 'play' && !abort && moved) {
      const cell = document.elementFromPoint(p.clientX,p.clientY)?.closest('#tbl-songs .boundary');
      if (cell) {
        seek(oldPos*10);
        fillTime(cell, Math.round(oldPos*10));
      }
      return;
    }
    if (abort) {
      view(origin);
      if (kind === 'play') seek(oldPos*10);
      else if (kind !== 'pan') update(item, initial);
    } else if (clip) {
      if (receives(p)) append(clip);
    } else if (kind === 'pan' && !moved) seek(down);
    else if (kind === 'a' || kind === 'b') commit(item, initial);
  });
}

function init() {
  keys.init(updateShortcuts);
  el('wave-retry').onclick = prepare;
  el('wave-out').onclick = () => zoom(1.45);
  el('wave-in').onclick = () => zoom(.68);
  el('wave-focus').onclick = focus;
  el('wave-clock').onclick = () => view(player.currentTime * 10 - span / 2);
  const zones = el('wave-zones');
  zones.setAttribute('aria-pressed', String(showZones));
  zones.onclick = () => {
    showZones = !showZones;
    zones.setAttribute('aria-pressed', String(showZones));
    try { localStorage.setItem('amc_wave_zones', showZones ? 'on' : 'off'); } catch {}
    layers.forEach(paint);
  };
  el('wave-overview').onclick = () => { overview.hidden = !overview.hidden; draw(); };
  el('wave-add').onclick = el('wave-append').onclick = () => append(selected);
  el('wave-select').onclick = () => {
    selecting = !selecting;
    el('wave-select').setAttribute('aria-pressed',String(selecting));
    status(selecting ? '在波形上按住左键拖出起止区间' : '拖动平移 · Shift 拖动划选');
  };
  el('mark-a').onclick = () => mark('a');
  el('mark-b').onclick = () => mark('b');
  el('wave-play').onclick = () => el('toggle-play').click();
  el('wave-speed').onchange = e => setRate(Number(e.target.value));
  for (const event of ['play','pause']) player.addEventListener(event, () => {
    el('wave-play').textContent = player.paused ? '播放' : '暂停';
  });
  el('wave-undo').onclick = () => history(true);
  el('wave-redo').onclick = () => history(false);
  for (const k of ['a','b']) {
    const input = el('edit-' + k);
    input.onchange = () => adjust(k, parseTicks(input.value));
    input.onkeydown = e => { if (e.key === 'Enter') input.blur(); };
    input.parentElement.querySelectorAll('button').forEach(btn => {
      btn.onclick = () => adjust(k, selected[k] + Number(btn.dataset.adjust));
    });
  }
  document.addEventListener('keydown', e => {
    if (document.querySelector('dialog[open]')) return;
    if (e.key === 'Escape' && cancel) {
      cancel();
      e.preventDefault();
      return;
    }
    if (e.defaultPrevented || e.isComposing || e.keyCode === 229 || !el('menu').hidden ||
        document.querySelector('.modal[style*="flex"]')) return;
    const action = keys.action(e);
    if (!action) return;
    const editing = e.target.closest('input,textarea,select,[contenteditable],[role=separator]');
    // 保留在歌名框内按 Ctrl+S 保存的习惯，自定义组合不抢占粘贴等输入操作。
    if (editing && !(action === 'save' && (e.ctrlKey || e.metaKey) &&
        !e.altKey && !e.shiftKey && e.key.toLowerCase() === 's')) return;
    if (e.key === 'Enter' && e.target.closest('button,a,[role=button]')) return;
    if (action === 'save') {
      e.preventDefault();
      if (!e.repeat) el('btn-save-songs').click();
      return;
    }
    if (!source || cancel || (e.key === ' ' && e.target.closest('video,[role=button]'))) return;
    if (['prev','next','add'].includes(action) && e.target.closest('video,#full-list,[role=button]')) return;
    if (action === 'add' && (!selected?.original || !selected.row)) return;
    e.preventDefault();
    if (e.repeat && ['play','start','end','add'].includes(action)) return;
    switch (action) {
      case 'play': el('toggle-play').click(); break;
      case 'start': mark('a'); break;
      case 'end': mark('b'); break;
      case 'prev': case 'next': moveCandidate(action === 'next' ? 1 : -1); break;
      case 'add': addAndAdvance().catch(reportError); break;
      case 'undo': case 'redo': case 'redoAlt': history(action === 'undo'); break;
      default: nudge({back:-.1, forward:.1, back5:-5, forward5:5}[action]);
    }
  });
  window.addEventListener('blur', () => cancel?.());
  detail.onpointerdown = begin;
  detail.tabIndex = 0;
  detail.onpointermove = e => {
    if (cancel || !ready) return;
    const k = mode(e, detail.getBoundingClientRect());
    detail.style.cursor = selecting || e.shiftKey ? 'crosshair' : k === 'pan' ? 'grab' : k === 'play' ? 'col-resize' : 'ew-resize';
  };
  detail.onwheel = e => {
    e.preventDefault();
    if (!e.deltaY || !ready || cancel) return;
    if (e.ctrlKey) {
      heightStep = clamp(heightStep - Math.sign(e.deltaY), -6, 12);
      paint(el('wave-data'));
      status('波形高度 ' + Number((2 ** (heightStep / 3)).toFixed(2)) + '× · Ctrl + 滚轮调整，不改变音量');
      return;
    }
    zoom(e.deltaY < 0 ? .77 : 1/.77, e.offsetX/detail.clientWidth);
  };
  overview.onpointerdown = e => {
    if (!ready || cancel || e.button !== 0) return;
    const box = overview.getBoundingClientRect(), origin = left;
    const pan = p => view((p.clientX-box.left)*total/box.width - span/2);
    pan(e);
    gesture(e, pan, abort => { if (abort) view(origin); });
  };
  player.addEventListener('play', resume);
  player.addEventListener('seeked', overlay);
  player.addEventListener('pause', overlay);
  new ResizeObserver(() => { cancel?.(); draw(); resume(); }).observe(detail);
  new MutationObserver(draw).observe(document.body, {attributes: true, attributeFilter: ['class']});
}
window.waveEditor = {init, open, volume, refreshZones, candidate, resetCandidateRows, select, bindSong, added, remove,
  locate(seconds) {
    if (!cancel) view(Math.round(seconds * 10 - span * .25));
  },
  cancelGesture: () => cancel?.()};
})();
