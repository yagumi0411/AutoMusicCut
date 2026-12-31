(() => {
'use strict';
const defaults = {
  copy: {mode:'copy', container:'mp4'},
  h264: {mode:'h264', container:'mp4', crf:18, preset:'veryfast', audio_bitrate:'192k'},
  h265: {mode:'h265', container:'mp4', crf:23, preset:'fast', audio_bitrate:'192k'},
  m4a: {mode:'m4a', container:'m4a', audio_bitrate:'256k'},
  mp3: {mode:'mp3', container:'mp3', audio_bitrate:'320k'},
  custom: {mode:'custom', container:'mp4', params:'-c:v libx264 -crf 18 -preset veryfast -c:a aac -b:a 192k'},
};
const speeds = 'ultrafast superfast veryfast faster fast medium slow slower veryslow'.split(' ');
const rates = '64k 96k 128k 160k 192k 224k 256k 320k'.split(' ');
function valid(c) {
  if (!c || !Object.hasOwn(defaults, c.mode) || typeof c.mode !== 'string') return false;
  const base = defaults[c.mode];
  if (Object.keys(c).some(k => !Object.hasOwn(base,k))) return false;
  if (c.mode === 'custom') return ['mp4','m4a','mp3'].includes(c.container) &&
    typeof c.params === 'string' && c.params.length > 0 && c.params.length <= 1024;
  return c.container === base.container && (!base.audio_bitrate || rates.includes(c.audio_bitrate)) &&
    (!base.preset || (speeds.includes(c.preset) && Number.isInteger(c.crf) && c.crf >= 0 && c.crf <= 51));
}
function restore(read) {
  try {
    const data = JSON.parse(read());
    if (data.version === 1 && valid(data.last) && Array.isArray(data.profiles)) {
      return {version:1, last:data.last, profiles:data.profiles.filter(p =>
        p && typeof p.name === 'string' && p.name.length <= 32 && valid(p.config))};
    }
  } catch {}
  return {version:1, last:defaults.copy, profiles:[]};
}
function indices(checked, single) {
  return checked.flatMap((yes,i) => (single == null ? yes : i === single) ? [i] : []);
}
function summary(items) {
  const failed = items.filter(it => it.error).length;
  const skipped = items.filter(it => it.skipped).length;
  return '成功 ' + (items.length - failed - skipped) + ' · 跳过 ' + skipped + ' · 失败 ' + failed;
}
if (typeof module !== 'undefined' && module.exports) {
  module.exports = {defaults, restore, indices, valid, summary};
  return;
}

const key = 'amc.export.v1';
const prefs = restore(() => localStorage.getItem(key));
const ui = name => document.getElementById('export-' + name);
const dialog = ui('modal'), mode = ui('mode'), table = document.getElementById('tbl-songs');
const checks = () => [...table.querySelectorAll('.export-check')];
const post = (url, body) => apiRequest(url, {method:'POST',headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
let selection, songs, revision, editing, busy = false, request = 0, directoryRequest = 0;
const message = text => ui('message').textContent = text;
function savePrefs() {
  try { localStorage.setItem(key, JSON.stringify(prefs)); }
  catch { log('浏览器无法保存导出预设，本次会话仍可使用'); return false; }
  return true;
}
function count() {
  const boxes = checks(), n = boxes.filter(b => b.checked).length;
  ui('all').checked = n > 0 && n === boxes.length;
  ui('all').indeterminate = n > 0 && n < boxes.length;
  ui('count').textContent = '已选 ' + n + ' / ' + boxes.length;
  $('btn-cut').disabled = busy || !n;
  table.querySelectorAll('.export-one').forEach(btn => btn.disabled = busy);
}
new MutationObserver(count).observe(table.querySelector('tbody'), {childList:true});
table.addEventListener('change', e => { if (e.target.matches('.export-check')) count(); });
ui('all').onchange = () => {
  checks().forEach(b => b.checked = ui('all').checked);
  count();
};
table.addEventListener('click', e => {
  const button = e.target.closest('.export-one');
  if (button) open(button.closest('tr').sectionRowIndex);
});
function populate() {
  while (mode.options.length > 6) mode.remove(6);
  prefs.profiles.forEach((p,i) => mode.add(new Option('我的预设 · ' + p.name, String(i))));
}
for (const speed of speeds) ui('speed').add(new Option(speed,speed));
for (const rate of rates) ui('rate').add(new Option(rate,rate));
populate();
function apply(c) {
  editing = c.mode;
  ui('format').disabled = editing !== 'custom';
  ui('format').value = c.container;
  ui('crf').value = c.crf ?? 18;
  ui('speed').value = c.preset || 'veryfast';
  ui('rate').value = c.audio_bitrate || '192k';
  ui('crf').parentElement.hidden = ui('speed').parentElement.hidden = !c.preset;
  ui('rate').parentElement.hidden = !c.audio_bitrate;
  ui('advanced').hidden = editing !== 'custom';
  ui('params').value = c.params || '';
  ui('note').textContent = {
    copy:'直接复制原始流，速度快。实际切点受关键帧限制，部分源轨道可能与 MP4 不兼容。',
    h264:'CPU 重新编码视频和 AAC 音频。实际边界按帧率和音频时间基对齐。',
    h265:'H.265 + AAC，纯 CPU 编码可能较慢。实际边界受帧率和音频时间基限制。',
    m4a:'提取第一条音轨并编码为 AAC，不输出视频。',
    mp3:'提取第一条音轨并编码为 MP3，不输出视频。',
    custom:'只填写输出参数。复制的轨道仍受关键帧或音频包边界限制。',
  }[editing];
  if (window.waveEditor?.volume?.snapshot()?.ranges.length) {
    ui('note').textContent += ' 有音量调整的片段将处理第一条音轨，复制模式下改用 AAC，视频仍复制。';
  }
  invalidate();
}
function config() {
  const c = {...defaults[editing], container:ui('format').value};
  if (c.preset) {
    c.crf = ui('crf').valueAsNumber;
    c.preset = ui('speed').value;
  }
  if (c.audio_bitrate) c.audio_bitrate = ui('rate').value;
  if (editing === 'custom') c.params = ui('params').value.trim();
  if (!valid(c)) throw Error('请检查 CRF（0–51）、码率或自定义参数');
  return c;
}
function options() {
  if (revision !== videoRevision || JSON.stringify(songs) !== JSON.stringify(collectSongs())) {
    throw Error('清单或素材已变更，请重新打开导出设置');
  }
  const pad = ui('pad').valueAsNumber;
  if (!ui('pad').validity.valid || !Number.isFinite(pad)) throw Error('外扩须为非负秒数，最多一位小数');
  return {songs, selected_indices:selection, export:config(), pad, volume:window.waveEditor?.volume?.snapshot(),
    overwrite:ui('overwrite').checked, out_dir:ui('dir').value.trim()};
}
function open(single) {
  if (busy || !currentVideo || !songsLoaded) return;
  selection = indices(checks().map(b => b.checked), single);
  songs = collectSongs();
  if (!songs || !selection.length) return;
  revision = videoRevision;
  const duration = selection.reduce((sum,i) => sum + parseTicks(songs[i].end_str) - parseTicks(songs[i].start_str), 0);
  ui('scope').textContent = (single == null ? '已选 ' + selection.length + ' 首' : '单段 · ' + songs[single].name)
    + '　选段总时长 ' + formatTicks(duration);
  ui('overwrite').checked = false;
  ui('pad').value = '0';
  ui('dir').value = ui('name').value = '';
  ui('folders').hidden = true;
  ui('preview').open = false;
  mode.value = prefs.last.mode;
  apply(prefs.last);
  dialog.showModal();
}
function invalidate() {
  request++;
  message('');
  ui('commands').textContent = '';
  if (ui('preview').open) ui('preview').open = false;
}
mode.onchange = () => {
  const profile = prefs.profiles[Number(mode.value)];
  ui('name').value = profile?.name || '';
  apply(profile?.config || defaults[mode.value]);
};
dialog.querySelector('.export-grid').addEventListener('input', invalidate);
ui('default').onclick = () => {
  mode.value = 'copy';
  ui('pad').value = '0';
  ui('overwrite').checked = false;
  ui('dir').value = '';
  mode.onchange();
};
ui('close').onclick = () => dialog.close();
dialog.onclose = () => { request++; directoryRequest++; };
ui('help').onclick = () => ui('tips').classList.toggle('pinned');
async function check(store) {
  const token = ++request;
  try {
    const name = ui('name').value.trim();
    if (store && !name) throw Error('请填写预设名称');
    const opts = options();
    message('正在校验…');
    await window.waveEditor?.volume?.flush();
    const result = await post('/api/cut/preview', {video:currentVideo, ...opts});
    if (token !== request) return;
    ui('commands').textContent = result.items.map(i =>
      (i.skip ? '将跳过 · ' : '') + i.path + '\n' + i.command).join('\n\n');
    if (store) {
      const old = prefs.profiles.findIndex(p => p.name === name);
      if (old >= 0 && !confirm('替换同名预设「' + name + '」？')) return message('');
      const index = old >= 0 ? old : prefs.profiles.length;
      prefs.profiles[index] = {name, config:opts.export};
      populate();
      mode.value = String(index);
      message(savePrefs() ? '预设已保存' : '预设仅本次会话有效');
    } else message('参数校验通过，预计跳过 ' + result.items.filter(i => i.skip).length + ' 首');
  } catch (error) { if (token === request) message(error.message); }
}
ui('preview').ontoggle = () => { if (ui('preview').open) check(false); };
ui('store').onclick = () => check(true);
async function browseFolder(path) {
  const token = ++directoryRequest;
  try {
    const result = await apiRequest('/api/browse?path=' + encodeURIComponent(path));
    if (token !== directoryRequest) return;
    const list = ui('folders');
    list.hidden = false;
    list.replaceChildren();
    function add(label, action) {
      const button = document.createElement('button');
      button.textContent = label;
      button.onclick = action;
      list.append(button);
    }
    add('使用当前目录 · ' + result.path, () => {
      ui('dir').value = result.path;
      list.hidden = true;
      invalidate();
    });
    if (result.parent) add('返回上级目录', () => browseFolder(result.parent));
    result.entries.filter(e => e.is_dir).forEach(e => add(e.name, () => browseFolder(e.path)));
  } catch (error) { message(error.message); }
}
ui('browse').onclick = () => {
  if (!ui('folders').hidden) ui('folders').hidden = true;
  else browseFolder(ui('dir').value || outDir);
};
ui('submit').onclick = async () => {
  if (busy) return;
  try {
    const opts = options();
    busy = true;
    count();
    ui('submit').disabled = true;
    const token = ++request;
    message('校验设置并保存清单…');
    await window.waveEditor?.volume?.flush();
    await post('/api/cut/preview', {video:currentVideo, ...opts});
    if (!dialog.open || token !== request || revision !== videoRevision) return;
    dialog.querySelector('.export-body').inert = true;
    ui('close').disabled = true;
    await runExport(opts);
  } catch (err) {
    if (dialog.open) message(err.message);
    else reportError(err);
  } finally {
    busy = false;
    ui('progress').hidden = true;
    dialog.querySelector('.export-body').inert = false;
    ui('close').disabled = false;
    ui('submit').disabled = false;
    count();
  }
};
function started(config) {
  prefs.last = config;
  savePrefs();
  dialog.close();
  ui('progress').removeAttribute('value');
  ui('progress').hidden = false;
}
function report(result) {
  $('report-summary').textContent = summary(result.items);
  $('report-path').textContent = result.out_dir;
  const list = $('report-items');
  list.replaceChildren();
  for (const item of result.items) {
    const row = document.createElement('div');
    row.textContent = item.file + ' · ' + (item.error ? '失败 · ' + item.error :
      item.skipped ? '跳过 · ' + item.reason : '选段 ' + item.requested_str +
      ' · 请求 ' + item.target_str + ' · 实际 ' + item.actual_str);
    list.append(row);
  }
  ui('last').hidden = false;
  if (!document.querySelector('.modal[style*="flex"],dialog[open]')) ui('report').showModal();
}
ui('last').onclick = () => ui('report').showModal();
$('report-close').onclick = () => ui('report').close();
dialog.oncancel = e => { if (ui('close').disabled) e.preventDefault(); };
window.exportUI = {open, started, report, reset: () => {
  ui('last').hidden = ui('progress').hidden = true;
  dialog.close();
  ui('report').close();
}};
count();
})();
