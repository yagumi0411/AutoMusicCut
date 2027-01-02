// 复用各功能原有的任务轮询。只保留本页最近的任务，不保存到素材或浏览器。
(() => {
'use strict';
const el = id => document.getElementById(id);
const list = el('task-list'), tasks = new Map();
const names = {'批量识别':'批量识别歌名', '全文转写':'原声转写'};
const labels = {running:'进行中', done:'已完成', error:'失败', cancelled:'已取消',
  pausing:'等待暂停', paused:'已暂停', cancelling:'正在取消', offline:'连接中断'};
let hideTimer, sequence = 0;

function elapsed(sec) {
  const pad = n => String(n).padStart(2, '0');
  const s = Math.max(0, Math.floor(sec));
  return (s >= 3600 ? pad(Math.floor(s / 3600)) + ':' : '') + pad(Math.floor(s / 60) % 60) + ':' + pad(s % 60);
}
function stamp(seconds) {
  return new Date(seconds * 1000).toTimeString().slice(0,8);
}
function meter(bar, value) {
  if (value == null) bar.removeAttribute('value');
  else bar.value = value;
}
function details(item) {
  if (!item.box.open) return;
  const body = item.body;
  const follow = !body.textContent || body.scrollTop + body.clientHeight >= body.scrollHeight - 10;
  if (body.textContent !== item.lines) body.textContent = item.lines;
  if (follow) body.scrollTop = body.scrollHeight;
}
function create(id, data) {
  const row = document.createElement('article');
  row.className = 'task-row';
  row.innerHTML = `
    <details><summary>
      <span class="task-head"><strong></strong><span class="task-state"></span><b></b></span>
      <progress max="100"></progress>
      <span class="task-info"><span></span><time></time></span>
    </summary><pre></pre></details>
    <div class="task-actions" hidden><button>暂停</button><button>取消</button></div>`;
  const find = selector => row.querySelector(selector);
  const name = names[data.kind] || data.kind || '后台任务';
  const item = {id, row, name, start:data.started || Date.now()/1000, box:find('details'),
    state:find('.task-state'), amount:find('b'), bar:find('progress'), title:find('strong'),
    phase:find('.task-info span'), time:find('time'), body:find('pre'), actions:find('.task-actions')};
  item.title.textContent = name;
  item.bar.setAttribute('aria-label', name + '进度');
  item.box.ontoggle = () => details(item);
  item.actions.onclick = e => {
    if (e.target.tagName !== 'BUTTON' || batchView?.task_id !== id) return;
    controlBatch(e.target === item.actions.lastElementChild ? 'cancel' :
      batchView.control === 'running' ? 'pause' : 'resume');
  };
  tasks.set(id, item);
  list.prepend(row);
  return item;
}

function batch(view) {
  const item = tasks.get(view?.task_id);
  if (!item?.active) return;
  const group = item.actions;
  group.hidden = false;
  group.firstElementChild.textContent = view.control === 'paused' ? '继续' :
    view.control === 'pausing' ? '撤回暂停' : '暂停';
  for (const btn of group.children) btn.disabled = !!view.sending || view.control === 'cancelling';
}
function footer(last) {
  const count = el('task-count'), bar = el('task-progress'), text = el('progress');
  const running = Array.from(tasks.values()).filter(t => t.active);
  const current = running.filter(t => t.row.dataset.state !== 'paused').at(-1) || running.at(-1) || last;
  count.hidden = !running.length;
  count.textContent = running.length;
  bar.hidden = !running.length;
  meter(bar, current.value);
  text.style.display = 'block';
  const state = current.state.textContent;
  text.textContent = [current.name, state === labels.running && current.amount.textContent ? '' : state,
    current.amount.textContent].filter(Boolean).join(' · ');
  text.title = current.phase.textContent;
  clearTimeout(hideTimer);
  if (!running.length) hideTimer = setTimeout(() => { text.style.display = 'none'; }, 3500);
}

function update(id, data) {
  const item = tasks.get(id) || create(id, data);
  clearTimeout(item.timer);
  const now = Date.now()/1000;
  const messages = data.messages || item.messages || [];
  const times = data.message_times || item.times || [];
  if (item.active === false && data.status === 'running') {
    list.prepend(item.row);
    item.messages = null;
  }
  item.active = data.status === 'running';
  const state = item.active ? data.control || 'running' : data.status;
  item.row.dataset.state = state;
  item.state.textContent = labels[state] || state;
  const p = data.progress || item.progress;
  item.progress = p;
  const batchTask = data.kind === '批量识别';
  const fraction = p?.total > 0 ? Math.min(100, Math.floor(p.current * 100 / p.total)) : null;
  item.value = state === 'done' ? 100 : fraction;
  const amount = batchTask && p ? p.current + '/' + p.total + '  ' : '';
  item.amount.textContent = amount + (item.value == null ? '' : item.value + '%');
  item.bar.hidden = !item.active && item.value == null;
  meter(item.bar, item.value);
  const failed = (data.result?.items || data.result?.results || []).filter(r => r.error).length;
  if (state === 'done' && failed) {
    item.state.textContent = failed + ' 段失败';
    item.row.dataset.state = 'partial';
  }
  const msg = data.error || messages.at(-1) || (item.active ? '正在准备…' : item.state.textContent);
  item.phase.textContent = msg;
  item.phase.title = msg;
  item.time.textContent = '已用 ' + elapsed((data.finished || now) - item.start);
  item.time.title = '开始于 ' + stamp(item.start);
  if (!item.active || !item.messages || item.messages.length !== messages.length ||
      item.messages.at(-1) !== messages.at(-1) || item.times.at(-1) !== times.at(-1)) {
    item.messages = messages;
    item.times = times;
    const lines = messages.map((m,i) => (times[i] ? stamp(times[i]) + '  ' : '') + m);
    if (!lines.length) lines.push(stamp(item.start) + '  开始' + item.name);
    if (!item.active) lines.push(stamp(data.finished || now) + '  ' + (data.error || item.state.textContent));
    item.lines = lines.join('\n');
  }
  details(item);
  item.actions.hidden = true;
  if (item.active && batchTask && batchView?.task_id === id) batch(batchView);
  if (el('log').hidden) el('open-log').classList.add('accent');
  footer(item);
  if (!item.active) {
    tasks.delete(id);
    tasks.set(id, item);
    const history = Array.from(tasks.values()).filter(t => !t.active);
    list.insertBefore(item.row, history.at(-2)?.row || null);
    for (const old of history.slice(0,-30)) {
      old.row.remove();
      tasks.delete(old.id);
    }
  }
  return item;
}

// 切换素材时原面板可能停止轮询，仍跟进已显示的任务，正常轮询时不增加请求。
function keepWatching(item) {
  item.timer = setTimeout(() => {
    apiRequest('/api/task/' + item.id + '?summary=true').catch(() => {});
  }, 4000);
}
async function follow(id, request) {
  const previous = tasks.get(id);
  clearTimeout(previous?.timer);
  let data;
  try { data = await request; }
  catch (error) {
    if (error.name === 'AbortError') {
      if (previous?.active) keepWatching(previous);
    } else if (previous?.active) {
      update(id, {status:'offline',error:error.message});
    }
    throw error;
  }
  // 断线恢复时可能有两条轮询同时返回，较晚到达的旧响应不能让已结束的任务重新运行。
  if (previous?.active === false && previous.row.dataset.state !== 'offline' && data.status === 'running') return data;
  const switched = data.kind === '波形生成' && data.status === 'error' && data.error?.startsWith('已切换素材');
  const item = update(id, switched ? {...data, status:'cancelled'} : data);
  if (item.active) keepWatching(item);
  return data;
}

function upload(size) {
  const id = 'import-' + ++sequence;
  let last = -1;
  function report(loaded, error) {
    const done = loaded == null;
    const value = size ? Math.floor(100 * loaded / size) : 0;
    if (!done && value === last) return;
    last = value;
    update(id, {kind:'本机导入', status:error ? 'error' : done ? 'done' : 'running', error,
      progress:{current:done ? Math.max(0,last) : value,total:100}, messages:[done ? '传输结束' : '正在导入视频']});
  }
  report(0);
  return report;
}
window.taskLog = {follow, batch, upload};
})();
