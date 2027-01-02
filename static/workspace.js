(() => {
'use strict';

const key = 'amc.workspace.v1';
const panels = {
  cand: ['panel-cand', '候选片段'],
  video: ['video-wrap', '视频预览'],
  controls: ['player-ctrl', '播放微调'],
  lyrics: ['transcript-panel', '音频转文字'],
  songs: ['panel-songs', '剪切清单'],
  log: ['log', '任务日志'],
  wave: ['wave-panel', '音频波形'],
  time: ['time-panel', '选区微调'],
};
const titles = Object.fromEntries(Object.entries(panels).map(([k, v]) => [k, v[1]]));
const clamp = (n, a, b) => Math.min(b, Math.max(a, n));
const leaf=id=>({tabs:[id],id}), split=(axis,r,a,b)=>({axis,r,a,b}), X=(...v)=>split('x',...v),Y=(...v)=>split('y',...v);
function preset(type) {
  const player = leaf('video');
  const wave = {tabs:['wave','time','controls'], id:'wave'};
  if (type === 'b') {
    return Y(.45, X(.265, leaf('cand'), X(.65, player, leaf('lyrics'))),
      Y(.53, wave, leaf('songs')));
  }
  return Y(.69, X(.235, leaf('cand'), X(.67, Y(.61, player, leaf('songs')), leaf('lyrics'))), wave);
}
function withWave(top) {
  return Y(.66, top, Y(.78, leaf('wave'), leaf('time')));
}

// 只从白名单重建布局。关闭的面板不在树中，不能按“缺失”自动补回。
function normalize(root) {
  const seen = new Set();
  let count = 0;
  function visit(node, depth) {
    if (!node || typeof node !== 'object' || depth > 12 || ++count > 40) return null;
    if (Array.isArray(node.tabs)) {
      const tabs = [];
      for (const id of node.tabs) {
        if (typeof id === 'string' && Object.hasOwn(panels, id) && !seen.has(id)) {
          seen.add(id);
          tabs.push(id);
        }
      }
      if (!tabs.length) return null;
      return {tabs, id: tabs.includes(node.id) ? node.id : tabs[0]};
    }
    if (!['x', 'y'].includes(node.axis)) return null;
    const a = visit(node.a, depth + 1), b = visit(node.b, depth + 1);
    if (!a || !b) return a || b;
    const r = Number.isFinite(node.r) && node.r > 0 && node.r < 1 ? node.r : .5;
    return split(node.axis, r, a, b);
  }
  return visit(root, 0);
}

function restore(read) {
  const defaults = {layout: 'a', custom: preset('a'), locked: false, light: false};
  try {
    const raw = read(key);
    if (!raw) return defaults;
    if (raw.length > 16384) throw Error();
    const data = JSON.parse(raw);
    if (data?.version !== 1) {
      return {...defaults, incompatible: true, warning: '布局版本不兼容，暂用默认布局'};
    }
    let custom = normalize(data.custom);
    if (!custom || !['a', 'b', 'c'].includes(data.layout)) throw Error();
    if (!data.wavePanels && !leaves(custom).some(n => n.tabs.some(id => id === 'wave' || id === 'time'))) {
      custom = withWave(custom);
    }
    return {layout: data.layout, custom, locked: data.locked === true, light: data.theme === 'light'};
  } catch {
    return {...defaults, warning: '无法读取布局，已使用默认布局'};
  }
}

function replace(n,target,value){
 if(n===target)return value;
 if(!n.tabs){n.a=replace(n.a,target,value);n.b=replace(n.b,target,value);return n.a&&n.b?n:n.a||n.b}
 return n;
}
function dock(tree, t, drop) {
  const {zone, outer, share} = drop;
  const from = leaves(tree).find(n => n.tabs.includes(t));
  if (!from || (from.tabs.length === 1 && (from === tree || from === drop.target))) return tree;
  from.tabs.splice(from.tabs.indexOf(t), 1);
  if (!from.tabs.length) tree = replace(tree, from, null);
  else if (from.id === t) from.id = from.tabs[0];
  if (zone === -1) return tree;
  // 先折叠原位置，再确定整个工作区的根节点。
  const target = outer ? tree : drop.target;
  if (zone === 4) {
    target.tabs.push(t);
    target.id = t;
    return tree;
  }
  const axis = zone < 2 ? 'x' : 'y';
  const branch = zone % 2 ? split(axis, 1-share, target, leaf(t)) : split(axis, share, leaf(t), target);
  return replace(tree, target, branch);
}
function leaves(n) {
  return n.tabs ? [n] : [...leaves(n.a), ...leaves(n.b)];
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = {preset, restore, normalize, dock, leaves};
  return;
}
const $ = id => document.getElementById(id);
const paths={wave:'M2 10v4m4-9v14M10 2v20m4-15v10m4-13v16m4-10v4',film:'M3 5h18v14H3zM7 5v14M17 5v14M3 10h4m10 0h4M3 15h4m10 0h4',grid:'M3 4h18v16H3zM10 4v16m0-8h11',sun:'M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0M12 1v2m0 18v2M1 12h2m18 0h2M4 4l2 2m12 12 2 2M4 20l2-2M18 6l2-2',cand:'M4 6h2m4 0h10M4 12h2m4 0h10M4 18h2m4 0h10',songs:'M10 19V5l10-2v13M10 9l10-2M10 19a3 2 0 1 1-6 0 3 2 0 1 1 6 0m10-3a3 2 0 1 1-6 0 3 2 0 1 1 6 0',lyrics:'M4 5h16M4 10h16M4 15h11M4 20h7',play:'M7 4v16l13-8Z',pause:'M8 5v14m8-14v14',time:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 6v6l4 2',max:'M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5',close:'M6 6l12 12M6 18 18 6'};
const icon=k=>'<svg class="icon" viewBox="0 0 24 24"><path d="'+paths[k]+'"/></svg>';
document.querySelectorAll('[data-i]').forEach(e=>e.outerHTML=icon(e.dataset.i));
let notice;
function toast(msg) {
  $('toast').textContent = msg;
  $('toast').hidden = false;
  clearTimeout(notice);
  notice = setTimeout(() => $('toast').hidden = true, 3000);
}

const saved = restore(k => localStorage.getItem(k));
let {layout, custom, locked, incompatible} = saved;
let tree = layout === 'c' ? custom : preset(layout);
let full = null, drag = null, videoOpen = null;
document.body.classList.toggle('light', saved.light);

function save() {
  if (layout === 'c') custom = tree;
  if (incompatible) return toast('当前布局仅本次有效，恢复默认布局后可保存');
  const theme = document.body.classList.contains('light') ? 'light' : 'dark';
  try {
    localStorage.setItem(key, JSON.stringify({version: 1, wavePanels: true, layout, custom, locked, theme}));
  } catch {
    toast('无法保存布局，本次会话仍可使用');
  }
}
function locate(id) {
  return leaves(tree).find(n => n.tabs.includes(id));
}
function commitLayout(){
 layout='c';full=null;render();save();
}
function hide(id) {
  if (tree.tabs?.length === 1) {
    $('chk-player').checked = !!locate('video');
    return toast('至少保留一个面板');
  }
  tree = dock(tree, id, {zone: -1});
  commitLayout();
}
function show(id) {
  const group = locate(id);
  if (group) {
    group.id = id;
    full = null;
    render();
    save();
  } else {
    tree = Y(.73, tree, leaf(id));
    commitLayout();
  }
}
function button(label,html,click){
 const b=document.createElement('button');b.title=label;b.setAttribute('aria-label',label);b.innerHTML=html;b.onclick=click;return b;
}
function minimum(n, axis) {
  if (n.tabs) {
    const sizes = axis === 'x'
      ? {cand: 250, songs: 276, controls: 320}
      : {cand: 240, songs: 206, controls: 104, video: 132, lyrics: 100, wave: 160, time: 78};
    return Math.max(...n.tabs.map(id => sizes[id] || (axis === 'x' ? 190 : 95)));
  }
  const a = minimum(n.a, axis), b = minimum(n.b, axis);
  return n.axis === axis ? a + b + 6 : Math.max(a, b);
}
function build(n){
 const e=document.createElement('div');
 e.style.minWidth=minimum(n,'x')+'px';e.style.minHeight=minimum(n,'y')+'px';
 if(!n.tabs){
  e.className='split '+n.axis;
  const a=build(n.a),b=build(n.b),g=document.createElement('div');
  const resize=()=>{a.style.flex=n.r+' 1 0px';b.style.flex=(1-n.r)+' 1 0px'};
  g.className='grip';g.title='拖动调整大小，双击均分';resize();
  g.tabIndex=locked ? -1 : 0;
  g.setAttribute('role','separator');
  g.setAttribute('aria-orientation',n.axis==='x'?'vertical':'horizontal');
  g.setAttribute('aria-label','调整面板尺寸');
  g.onkeydown=ev=>{
   const keys=n.axis==='x'?['ArrowLeft','ArrowRight']:['ArrowUp','ArrowDown'];
   if(locked||!keys.includes(ev.key))return;
   ev.preventDefault();
   n.r=clamp(n.r+(ev.key===keys[0]?-.03:.03),.01,.99);
   layout='c';$('layout').value=layout;resize();positionPanels();save();
  };
  g.ondblclick=()=>{if(!locked){n.r=.5;commitLayout()}};
  g.onpointerdown=ev=>{
   if(locked||ev.button!==0)return;
   const horiz=n.axis==='x',rect=e.getBoundingClientRect(),size=(horiz?rect.width:rect.height)-6,old=n.r;
   g.classList.add('resizing');
   gesture(ev,p=>{
    n.r=clamp((horiz?p.clientX-rect.left-3:p.clientY-rect.top-3)/size,minimum(n.a,n.axis)/size,1-minimum(n.b,n.axis)/size);resize();positionPanels()
   },cancel=>{
    g.classList.remove('resizing');
    if(cancel||Math.abs(n.r-old)<.001){n.r=old;resize();positionPanels()}
    else commitLayout();
   });
  };
  e.append(a,g,b);return e;
 }
 e.className='leaf';e.node=n;
 const id=n.id,head=document.createElement('div'),tabs=document.createElement('div');
 head.className='head';tabs.className='tabs';
 for(const t of n.tabs){
  const tab=button(titles[t],icon(({video:'film',controls:'play',log:'lyrics'})[t]||t)+titles[t],()=>{
   if(n.id!==t){n.id=t;render();save()}
  });
  tab.className='tab'+(t===id?' current':'');
  tab.dataset.panel=t;
  tabs.append(tab);
 }
 head.append(tabs);
 const meta=document.createElement('small');meta.className='spacer';meta.id='meta-'+id;head.append(meta);
 const maximize=()=>{full=full?null:n;render()};
 head.append(button(full?'还原':'最大化',icon('max'),maximize));
 if(!locked)head.append(button('隐藏',icon('close'),()=>hide(id)));
 const isTitle=ev=>!ev.target.closest('button:not(.tab)');
 head.ondblclick=ev=>{if(isTitle(ev))maximize()};
 if(!locked&&!full)head.onpointerdown=ev=>{
  if(isTitle(ev))movePanel(ev,ev.target.closest('.tab')?.dataset.panel||id);
 };
 e.append(head);
 return e;
}

// 只重建分隔线与标题。业务面板始终挂在 stage，避免视频断流及输入内容丢失。
function positionPanels() {
  const stage = $('stage').getBoundingClientRect();
  const slots = [...$('layout-tree').querySelectorAll('.leaf')].map(el => {
    const r = el.getBoundingClientRect();
    const top = el.firstElementChild.getBoundingClientRect().bottom;
    return [el, {left: r.left-stage.left+'px', top: top-stage.top+'px',
      width: r.width+'px', height: Math.max(0, r.bottom-top)+'px'}];
  });
  const visible = new Set();
  for (const [el, box] of slots) {
    const panel = $(panels[el.node.id][0]);
    visible.add(panel);
    panel.slotElement = el;
    Object.assign(panel.style, box);
  }
  for (const [id] of Object.values(panels)) {
    const panel = $(id);
    panel.hidden = !visible.has(panel);
  }
}

function render() {
  const active = !!locate('video');
  $('chk-player').checked = active;
  $('chk-player').disabled = $('layout').disabled = locked;
  if (!active && videoOpen) $('player').pause();
  if (active && videoOpen === false) initPlayer();
  videoOpen = active;
  $('layout').value = layout;
  $('menu').hidden = true;
  $('lock').textContent = locked ? '解锁布局' : '锁定布局';
  $('lock').setAttribute('aria-pressed', String(locked));
  $('work').classList.toggle('movable', !locked && !full);
  $('work').classList.toggle('locked', locked);
  $('layout-tree').replaceChildren(build(full || tree));
  positionPanels();
  $('hint').textContent = full ? '双击标题或按 Esc 还原' : locked ? '布局已锁定' : '拖动标题停靠 · 双击最大化';
}

function gesture(ev,move,finish){
 if(drag||ev.button!==0)return;
 ev.preventDefault();
 const id=ev.pointerId,el=ev.currentTarget;
 el.setPointerCapture(id);
 const onMove=p=>{if(p.pointerId===id)move(p)};
 const end=p=>{if(p.pointerId===id)stop(p.type!=='pointerup',p)};
 function stop(cancel,p){
  drag=null;
  el.removeEventListener('pointermove',onMove);
  for(const k of ['pointerup','pointercancel','lostpointercapture'])el.removeEventListener(k,end);
  if(el.hasPointerCapture(id))el.releasePointerCapture(id);
  $('ghost').hidden=$('dock').hidden=true;
  finish(cancel,p);
 }
 drag=()=>stop(true);el.addEventListener('pointermove',onMove);
 for(const k of ['pointerup','pointercancel','lostpointercapture'])el.addEventListener(k,end);
}
function floating(p,msg){
 const g=$('ghost');g.hidden=false;g.textContent=msg;
 g.style.left=Math.max(0,Math.min(innerWidth-g.offsetWidth-8,p.clientX+16))+'px';
 g.style.top=Math.max(0,p.clientY-g.offsetHeight-10)+'px';
}
function dockAt(p,t){
 const work=$('work'),w=work.getBoundingClientRect();
 const edges=[p.clientX-w.left,w.right-p.clientX,p.clientY-w.top,w.bottom-p.clientY];
 const distance=Math.min(...edges);
 if(distance<0)return null;
 const outer=distance<22;
 const hit=document.elementFromPoint(p.clientX,p.clientY);
 const element=hit?.closest('.leaf') || hit?.closest('.panel')?.slotElement;
 if(!outer&&(!element||element.node===locate(t)&&element.node.tabs.length===1))return null;
 const rect=outer?w:element.getBoundingClientRect();
 const x=(p.clientX-rect.left)/rect.width,y=(p.clientY-rect.top)/rect.height;
 const sides=[x,1-x,y,1-y],nearest=Math.min(...sides);
 const zone=outer?edges.indexOf(distance):nearest>.28?4:sides.indexOf(nearest);
 const share=outer ? .28 : .5;
 return {outer,zone,share,rect,target:outer?null:element.node};
}
function movePanel(ev,t){
 let moved=false;
 gesture(ev,p=>{
  if(!moved&&Math.hypot(p.clientX-ev.clientX,p.clientY-ev.clientY)<5)return;
  moved=true;
  const drop=dockAt(p,t),d=$('dock');
  d.hidden=!drop;
  floating(p,titles[t]+(drop?'':' · 松开取消'));
  if(!drop)return;
  const {zone,outer,share,rect}=drop;
  let {left,top,width,height}=rect;
  if(zone<2){width*=share;if(zone===1)left=rect.right-width}
  else if(zone<4){height*=share;if(zone===3)top=rect.bottom-height}
  Object.assign(d.style,{left:left+'px',top:top+'px',width:width+'px',height:height+'px'});
  d.textContent=zone===4?'合并标签':(outer?'工作区':'面板')+['左侧','右侧','上方','下方'][zone];
 },(cancel,p)=>{
  if(cancel)return;
  if(!moved){
   const n=locate(t);
   if(n.id!==t){n.id=t;render();save()}
   return;
  }
  const drop=dockAt(p,t);
  if(!drop)return;
  tree = dock(tree, t, drop);
  commitLayout();
 });
}
$('layout').onchange=e=>{layout=e.target.value;tree=layout==='c'?custom:preset(layout);full=null;render();save()};
$('lock').onclick=()=>{locked=!locked;render();save()};
$('theme').onclick = () => { document.body.classList.toggle('light'); save(); };
$('chk-player').onchange = e => e.target.checked ? show('video') : hide('video');
$('open-log').onclick = () => {
  if (locked && !locate('log')) return toast('请先解锁布局以打开任务日志');
  show('log');
  $('open-log').classList.remove('accent');
  $('log').scrollTop = 0;
  $('log-body').scrollTop = $('log-body').scrollHeight;
};
$('panels').onclick = () => {
  const menu = $('menu');
  menu.hidden = !menu.hidden;
  if (menu.hidden) return;
  menu.replaceChildren();
  for (const [id, title] of Object.entries(titles)) {
    const visible = !!locate(id);
    const item = button(title, (visible ? '✓ ' : '＋ ') + title, () => visible ? hide(id) : show(id));
    item.disabled = locked;
    menu.append(item);
  }
  menu.append(button('恢复默认布局', '恢复默认布局', () => {
    incompatible = locked = false;
    layout = 'a';
    tree = preset('a');
    custom = preset('a');
    full = null;
    render();
    save();
  }));
  menu.style.top = $('panels').getBoundingClientRect().bottom + 4 + 'px';
};
document.addEventListener('pointerdown', e => {
  if (!e.target.closest('#panels,#menu')) $('menu').hidden = true;
});
window.addEventListener('blur', () => drag?.());
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape' || e.defaultPrevented || document.querySelector('dialog[open]')) return;
  if (drag) drag();
  else if (!$('menu').hidden) $('menu').hidden = true;
  else if (full) { full = null; render(); }
});
window.addEventListener('resize', () => { drag?.(); positionPanels(); });
render();
if (saved.warning) toast(saved.warning);
})();
