(() => {
'use strict';

function stamp(seconds) {
  const whole = Math.floor(seconds);
  const pad = value => String(value).padStart(2, '0');
  return [Math.floor(whole / 3600), Math.floor(whole / 60) % 60, whole % 60]
    .map(pad).join(':') + (seconds - whole).toFixed(7).slice(1).replace(/0+$/, '').replace(/\.$/, '');
}

function playing(rows, time) {
  let lo = 0, hi = rows.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (rows[mid].start <= time) lo = mid + 1;
    else hi = mid;
  }
  return lo && time < rows[lo - 1].end ? lo - 1 : -1;
}

function matches(text, query) {
  const word = query.trim();
  if (!word) return [];
  const literal = word.replace(/[.*+?^{}()|[\]\\]/g, '\\$&');
  return Array.from(text.matchAll(new RegExp(literal, 'giu')));
}

if (typeof module !== 'undefined') {
  module.exports = {stamp, playing, matches};
  return;
}

const el = id => document.getElementById('full-' + id);
const list = el('list'), player = document.getElementById('player');
let state, timer, current = -1, hits = [], selected = -1;

function show(full) {
  el('tab').classList.toggle('active', full);
  for (const id of ['tools', 'list', 'status']) el(id).hidden = !full;
  document.getElementById('transcript-content').hidden = full;
  if (full) {
    activeTranscriptKey = '';
    transcriptTabs.forEach(tab => tab.button.classList.remove('active'));
    sync(true);
  }
}

function reveal(node) {
  if (!node || !list.clientHeight) return;
  const rect = node.getBoundingClientRect(), box = list.getBoundingClientRect();
  if (rect.top < box.top || rect.bottom > box.bottom) {
    list.scrollTop += rect.top - box.top - Math.max(0, (box.height - rect.height) / 2);
  }
}

function sync(force = false) {
  if (!state || list.hidden) return;
  const index = playing(state.rows, player.currentTime);
  if (!force && index === current) return;
  list.children[current]?.classList.remove('speaking');
  current = index;
  const row = list.children[current];
  row?.classList.add('speaking');
  if (el('follow').checked) reveal(row);
}

function jump(row) {
  window.waveEditor?.locate(row.start);
  jumpTo(row.start);
}

function highlight(row, span) {
  let cursor = 0;
  span.replaceChildren();
  for (const match of matches(row.text, el('search').value)) {
    const mark = document.createElement('mark');
    mark.textContent = match[0];
    span.append(row.text.slice(cursor, match.index), mark);
    hits.push({row, mark});
    cursor = match.index + match[0].length;
  }
  span.append(row.text.slice(cursor));
}

function count() {
  el('count').textContent = el('search').value.trim() ? (selected + 1) + '/' + hits.length : '';
  el('prev').disabled = el('next').disabled = !hits.length;
}

function navigate(step) {
  if (!hits.length) return;
  hits[selected]?.mark.classList.remove('found');
  selected = selected < 0 ? (step > 0 ? 0 : hits.length - 1) :
    (selected + step + hits.length) % hits.length;
  const {mark, row} = hits[selected];
  mark.classList.add('found');
  count();
  jump(row);
  reveal(mark);
}

function clear() {
  list.replaceChildren();
  state.rows = [];
  hits = [];
  selected = current = -1;
  count();
}

function append(data) {
  if (!data.offset) clear();
  state.key = data.key;
  state.offset = data.count;
  for (const row of data.segments) {
    const button = document.createElement('button');
    const time = document.createElement('time'), span = document.createElement('span');
    time.textContent = stamp(row.start) + '–' + stamp(row.end);
    button.title = '从原声片段起点播放，非逐句时间';
    button.onclick = () => jump(row);
    highlight(row, span);
    button.append(time, span);
    list.append(button);
    state.rows.push(row);
  }
  count();
  sync();
}

async function refresh(session, start = false) {
  const button = el('start');
  button.disabled = true;
  try {
    if (start) {
      el('status').textContent = '正在准备原声…';
      const result = await apiRequest('/api/transcript', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({video: session.video, lang: session.lang})
      });
      if (state !== session) return;
      session.task = result.task_id;
    }
    const task = session.task && await apiRequest('/api/task/' + session.task);
    if (state !== session) return;
    const {video, lang, key, offset} = session;
    const data = await apiRequest('/api/transcript?' + new URLSearchParams({video, lang, key, offset}));
    if (state !== session) return;
    append(data);
    el('status').classList.toggle('finished', data.complete && session.rows.length > 0);
    session.task = data.task_id || (task?.status === 'running' ? session.task : null);
    if (data.complete) {
      button.textContent = '已完成';
      el('status').textContent = session.rows.length ? '按原声片段显示，点击时间播放' : '未识别到文字';
    } else if (session.task) {
      button.textContent = data.duration ? Math.floor(100 * data.processed / data.duration) + '%' : '准备中';
      el('status').textContent = '正在转写原声，可搜索已完成片段';
      timer = setTimeout(() => refresh(session), 1200);
    } else {
      if (task?.status === 'error') throw new Error(task.error);
      button.disabled = false;
      button.textContent = data.count ? '继续转写' : '转写原声';
      el('status').textContent = data.count ? '已恢复至 ' + stamp(data.processed) : '覆盖讲话与演唱，时间按片段显示';
    }
  } catch (error) {
    if (state !== session) return;
    session.task = null;
    button.disabled = false;
    button.textContent = '重试';
    el('status').textContent = '转写中断，已完成内容保留。' + error.message;
  }
}

function open(video, lang = 'auto') {
  clearTimeout(timer);
  state = {video, lang, key: '', offset: 0};
  el('lang').value = lang;
  el('search').value = '';
  el('status').textContent = '读取本地转写…';
  el('status').classList.remove('finished');
  el('start').textContent = '转写原声';
  clear();
  show(true);
  refresh(state);
}

function init() {
  el('tab').onclick = () => show(true);
  el('lang').onchange = () => { if (state) open(state.video, el('lang').value); };
  el('start').onclick = () => refresh(state, true);
  el('search').oninput = () => {
    selected = -1;
    hits = [];
    state?.rows.forEach((row, i) => highlight(row, list.children[i].lastElementChild));
    count();
    reveal(hits[0]?.mark);
  };
  el('search').onkeydown = e => {
    if (e.key === 'Enter' && !e.isComposing) {
      e.preventDefault();
      navigate(e.shiftKey ? -1 : 1);
    }
  };
  el('prev').onclick = () => navigate(-1);
  el('next').onclick = () => navigate(1);
  el('follow').onchange = () => sync(true);
  const stop = () => { el('follow').checked = false; };
  list.onwheel = list.ontouchmove = stop;
  list.onpointerdown = e => { if (e.target === list) stop(); };
  list.onkeydown = e => { if (/^(Arrow|Page|Home|End)/.test(e.key)) stop(); };
  for (const event of ['timeupdate', 'seeked']) player.addEventListener(event, () => sync());
  count();
}

function copyText() {
  if (list.hidden) return null;
  return (state?.rows || []).map(r => stamp(r.start) + '–' + stamp(r.end) + ' ' + r.text).join('\n');
}

window.fullTranscript = {init, open, show, copyText};
})();
