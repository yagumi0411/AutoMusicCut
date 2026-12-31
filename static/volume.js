'use strict';

// 原素材时间轴，区间为 [起点 tick, 终点 tick, 音量百分比]，不修改歌曲选区。
function createVolumeEditor({player, surface, color, gesture, status, record, focus, getView, busy, repaint}) {
  const byId = id => document.getElementById(id);
  const lane = byId('volume-lane'), canvas = lane.querySelector('canvas');
  const labels = byId('volume-labels'), cursor = byId('volume-position');
  const toggle = byId('wave-volume'), song = byId('volume-song');
  const clamp = (x, lo, hi) => Math.max(lo, Math.min(x, hi));
  const hint = '横拖划选 · 上下拖线 · 点击数字输入 0–200%（100 恢复原声）';
  let video, source, ranges = [], committed = ranges, saved = ranges, saving = null;
  let edit = null, draft = null, context, gain;

  function replace(base, a, b, value) {
    const parts = [];
    for (const [l,r,v] of base) {
      if (l < a) parts.push([l, Math.min(a,r), v]);
      if (r > b) parts.push([Math.max(b,l), r, v]);
    }
    if (value !== 100) parts.push([a,b,value]);
    const result = [];
    for (const row of parts.sort((x,y) => x[0]-y[0])) {
      const last = result.at(-1);
      if (last && last[1] === row[0] && last[2] === row[2]) last[1] = row[1];
      else result.push(row);
    }
    return result;
  }

  function snapshot() {
    return source ? {source, ranges:committed} : undefined;
  }
  // 只在操作结束后写入。慢请求期间的后续操作合并为最新一次保存。
  async function flush() {
    if (saving) return saving;
    if (committed === saved) return;
    saving = (async () => {
      while (committed !== saved) {
        const current = committed;
        await apiRequest('/api/volume', {
          method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify({video, ...snapshot()}),
        });
        saved = current;
      }
    })();
    try { await saving; } finally { saving = null; }
  }

  // 只在有调音的素材上按需接入 Web Audio，跳转、变速或缓冲后重新对齐。
  function preview() {
    if (!context && (!ranges.length || player.paused)) return;
    try {
      if (!context) {
        context = new AudioContext();
        gain = context.createGain();
        context.createMediaElementSource(player).connect(gain).connect(context.destination);
      }
      if (!player.paused && context.state === 'suspended') context.resume();
      const param = gain.gain, now = context.currentTime, t = player.currentTime * 10;
      const current = ranges.find(([a,b]) => a <= t && t < b);
      param.cancelScheduledValues(now);
      param.setValueAtTime(current ? current[2]/100 : 1, now);
      if (player.paused || player.seeking || player.readyState < 3) return;
      const edges = new Map();
      for (const [a,b,v] of ranges) {
        if (a > t) edges.set(a, v/100);
        if (b > t) edges.set(b, 1);
      }
      const rate = player.playbackRate;
      if (rate <= 0) return;
      let previous = current ? current[2]/100 : 1;
      for (const [tick,value] of edges) {
        const at = now + (tick-t)/(10*rate);
        param.setValueAtTime(previous, at);
        param.linearRampToValueAtTime(value, at + .0125/rate);
        previous = value;
      }
    } catch (error) {
      status('音量试听不可用 · ' + error.message);
    }
  }
  for (const event of ['playing','seeked','pause','ratechange','waiting']) player.addEventListener(event, preview);

  function sync() {
    const {ready,selected} = getView();
    toggle.disabled = !ready || !source;
    toggle.classList.toggle('modified', !!ranges.length);
    song.disabled = !ready || !selected;
  }
  function restore(next) {
    committed = ranges = next;
    draft = null;
    sync();
    preview();
    repaint();
    draw();
    flush().catch(err => status('音量未保存 · ' + err.message));
  }
  function commit(before, after) {
    if (JSON.stringify(before) === JSON.stringify(after)) {
      ranges = before;
      draw();
      status(hint);
      return;
    }
    record({volume:true,before,after});
    restore(after);
    status(after.some(r => r[2] > 100) ? '音量超过 100% 可能失真 · ' + hint : hint);
  }
  function position(x,w) {
    if (lane.hidden) return;
    cursor.hidden = x < 0 || x >= w;
    cursor.style.left = x+'px';
  }

  function startEdit(row) {
    edit?.input.blur();
    const input = document.createElement('input');
    const label = document.createElement('label');
    const [a,b,v] = row;
    input.inputMode = 'numeric';
    input.setAttribute('aria-label','区间音量百分比');
    input.value = v ?? '';
    label.append(input,'%');
    edit = {row,input,label};
    draft = null;
    const finish = cancel => {
      if (edit?.input !== input) return;
      edit = null;
      const text = input.value.trim();
      if (cancel || !text) { draw(); status(hint); return; }
      if (!/^[0-9]{1,3}$/.test(text) || +text > 200) {
        draw(); status('请输入 0 到 200 的整数，已保留原音量'); return;
      }
      commit(ranges, replace(ranges,a,b,+text));
    };
    input.onkeydown = e => {
      if (e.key === 'Escape' || e.key === 'Enter') {
        e.preventDefault();
        finish(e.key === 'Escape');
      }
    };
    input.onblur = () => finish(false);
    status(formatTicks(a)+' – '+formatTicks(b)+' · 0–200%');
    draw();
    input.focus({preventScroll:true});
    input.select();
  }

  function draw() {
    if (lane.hidden) return;
    const s = surface(canvas), {left,span,ready} = getView();
    if (!s || !ready || !span) return;
    const {ctx,w,h} = s, x = t => (t-left)*w/span, y = v => Math.round(h-8-v*(h-16)/200);
    const zero = y(100), style = getComputedStyle(lane);
    const lower = style.getPropertyValue('--lower'), raise = style.getPropertyValue('--raise');
    const dim = color('muted'), accent = color('accent');
    position(x(player.currentTime*10),w);
    const active = edit?.row || draft;
    const marks = active ? [active] : [];
    let last = 0;
    for (const row of ranges) {
      const [a,b,v] = row;
      if (b <= left || a >= left+span) continue;
      const l = x(a), r = x(b), level = y(v);
      ctx.fillStyle = dim;
      if (l > last) ctx.fillRect(last,zero-1,l-last,2);
      last = r;
      ctx.fillStyle = ctx.strokeStyle = !v ? dim : v < 100 ? lower : raise;
      ctx.globalAlpha = .13;
      ctx.fillRect(l,zero,r-l,level-zero);
      ctx.globalAlpha = 1;
      ctx.beginPath();
      ctx.moveTo(l,zero); ctx.lineTo(l,level); ctx.lineTo(r,level); ctx.lineTo(r,zero);
      ctx.lineWidth = 2;
      ctx.stroke();
      for (const k of [l,r]) {
        ctx.beginPath(); ctx.arc(k,level,3,0,2*Math.PI); ctx.fill();
      }
      if (!active || b <= active[0] || a >= active[1]) marks.push(row);
    }
    ctx.fillStyle = dim;
    if (last < w) ctx.fillRect(last,zero-1,w-last,2);
    if (active) {
      ctx.fillStyle = accent;
      ctx.globalAlpha = .12;
      ctx.fillRect(x(active[0]),0,x(active[1])-x(active[0]),h);
      ctx.globalAlpha = 1;
      for (const t of active.slice(0,2)) ctx.fillRect(x(t)-1,0,2,h);
    }
    // 保留正在输入的节点，缩放和重绘时不打断数字输入。
    for (const child of [...labels.children]) if (child !== edit?.label) child.remove();
    const placed = [];
    for (const row of marks) {
      const [a,b,v] = row, level = y(v ?? 100);
      const mid = clamp((Math.max(0,x(a))+Math.min(w,x(b)))/2,28,w-28);
      const top = [level+(level>zero?14:-14),level+(level>zero?-14:14),12,h-12]
        .find(z => z>=11 && z<=h-11 && !placed.some(([u,k])=>Math.abs(u-mid)<52 && Math.abs(k-z)<23));
      if (top == null) continue;
      placed.push([mid,top]);
      const editing = row === edit?.row;
      const node = editing ? edit.label : document.createElement('button');
      if (!editing) {
        node.textContent = (v ?? '—')+'%';
        node.style.color = !v ? dim : v<100 ? lower : v>100 ? raise : accent;
        node.setAttribute('aria-label',formatTicks(a)+' 至 '+formatTicks(b)+' 调整音量 '+node.textContent);
        node.onpointerdown = e => e.preventDefault();
        node.onclick = () => startEdit(row);
      }
      node.style.left = mid+'px';
      node.style.top = top+'px';
      if (!node.isConnected) labels.append(node);
    }
  }

  function hit(e,box,view) {
    const tick = clamp(Math.round(view.left+(e.clientX-box.left)*view.span/box.width),0,view.total);
    const d = 6*view.span/box.width;
    let row = ranges.find(([a,b]) => a <= tick && tick < b);
    row ||= ranges.find(([a,b]) => Math.min(Math.abs(tick-a),Math.abs(tick-b)) <= d);
    if (!row) return {tick,mode:'new'};
    const edge = Math.min(d,(row[1]-row[0])/4);
    const mode = Math.abs(tick-row[0])<=edge ? 'left' : Math.abs(tick-row[1])<=edge ? 'right' : 'level';
    return {tick,mode,row};
  }
  lane.onpointermove = e => {
    if (busy()) return;
    const {mode} = hit(e,lane.getBoundingClientRect(),getView());
    lane.style.cursor = mode === 'new' ? 'crosshair' : mode === 'level' ? 'ns-resize' : 'ew-resize';
  };
  lane.onpointerdown = e => {
    const view = getView();
    if (busy() || !view.ready || e.button !== 0 || e.target.closest('button,input,label')) return;
    edit?.input.blur();
    const box = lane.getBoundingClientRect(), before = ranges;
    let {tick,mode,row} = hit(e,box,view), moved = false;
    gesture(e, p => {
      const dx = p.clientX-e.clientX, dy = p.clientY-e.clientY;
      if (!moved && Math.hypot(dx,dy)<3) return;
      if (!moved && mode==='level' && Math.abs(dx)>Math.abs(dy)) mode='new';
      moved = true;
      const t = hit(p,box,view).tick;
      if (mode === 'new') {
        draft = t === tick ? null : [Math.min(tick,t),Math.max(tick,t),100];
        if (draft && before.some(([a,b])=>a<draft[1] && b>draft[0])) draft[2] = null;
      } else {
        const [a,b,v] = row;
        draft = [mode==='left'?Math.min(t,b-1):a, mode==='right'?Math.max(t,a+1):b,
          mode==='level'?clamp(Math.round(v-dy*200/(box.height-16)),0,200):v];
        ranges = replace(before.filter(r=>r!==row), ...draft);
        preview();
        repaint();
      }
      if (draft) status(formatTicks(draft[0])+' – '+formatTicks(draft[1]));
      draw();
    }, abort => {
      const chosen = draft;
      draft = null;
      if (abort || !chosen) {
        ranges = before; preview(); repaint(); draw(); status(hint);
      } else if (mode==='new') startEdit(chosen);
      else commit(before,ranges);
    });
  };
  toggle.onclick = () => {
    lane.hidden = !lane.hidden;
    song.hidden = lane.hidden;
    toggle.setAttribute('aria-expanded', String(!lane.hidden));
    status(lane.hidden ? 'Shift 拖动划选 · 空格播放' : hint);
    draw();
  };
  song.onclick = () => {
    const {selected,total} = getView();
    if (!selected || selected.b > total) return status('请先选中有效的歌曲区间');
    focus();
    const {a,b} = selected;
    const v = ranges.find(r=>r[0]<=a && r[1]>=b)?.[2];
    startEdit([a,b,v ?? (ranges.some(r=>r[0]<b && r[1]>a) ? null : 100)]);
  };
  return {
    get ranges() { return ranges; },
    get dirty() { return !!saving || committed !== saved; },
    open(path,data) {
      video = path;
      source = data?.source;
      saved = committed = ranges = data?.ranges || [];
      draft = edit = null;
      lane.hidden = song.hidden = true;
      toggle.setAttribute('aria-expanded','false');
      labels.replaceChildren();
      if (data?.error) reportError(Error(data.error));
      preview();
    },
    snapshot, flush, sync, draw, position, restore,
  };
}
