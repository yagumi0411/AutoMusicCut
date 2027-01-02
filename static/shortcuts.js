// 全局编辑快捷键。输入框、弹窗、拖动手势的局部按键仍由各自的控件处理。
window.editorKeys = (() => {
  'use strict';
  const groups = {
    '播放与定位': {
      play: ['播放 / 暂停', 'Space'],
      back: ['后退 0.1 秒', 'ArrowLeft'], forward: ['前进 0.1 秒', 'ArrowRight'],
      back5: ['后退 5 秒', 'Shift+ArrowLeft'], forward5: ['前进 5 秒', 'Shift+ArrowRight'],
      prev: ['上一个候选', 'ArrowUp'], next: ['下一个候选', 'ArrowDown'],
    },
    '片段与清单': {
      start: ['设置起点', 'I'], end: ['设置终点', 'O'],
      add: ['加入清单并前进', 'Enter'], save: ['保存清单', 'Ctrl+S'],
      undo: ['撤销', 'Ctrl+Z'], redo: ['重做', 'Ctrl+Y'], redoAlt: ['重做（备用）', 'Ctrl+Shift+Z'],
    },
  };
  const actions = Object.assign({}, ...Object.values(groups));
  const ids = Object.keys(actions);
  const defaults = Object.fromEntries(ids.map(id => [id, actions[id][1]]));
  const storageKey = 'amc_shortcuts_v1';
  const el = id => document.getElementById(id);
  const dialog = el('shortcut-settings'), tip = el('shortcut-tip');
  const symbols = {Space:'空格', ArrowLeft:'←', ArrowRight:'→', ArrowUp:'↑', ArrowDown:'↓'};
  const display = key => key.split('+').map(k => symbols[k] || k).join('+');
  const punctuation = {BracketLeft:'[', BracketRight:']', Comma:',', Period:'.', Slash:'/', Semicolon:';'};
  const allowed = /^(Ctrl\+)?(Alt\+)?(Shift\+)?([A-Z0-9\[\],.\/;]|Arrow(Up|Down|Left|Right)|Space|Enter|Home|End|PageUp|PageDown|Insert|Delete|Backspace|F[1-9]|F1[0-2])$/;
  const reserved = /^(F5|F11|F12|Ctrl\+(Shift\+)?([0-9TLNRWOP]|F5)|Alt\+(F4|ArrowLeft|ArrowRight|Space))$/;

  function chord(e) {
    // Shift+数字及中文标点布局下，按物理键显示，避免组合被记录成 ! 或 ，。
    const key = punctuation[e.code] || (/^Digit\d$/.test(e.code) ? e.code.slice(-1) :
      e.key === ' ' ? 'Space' : e.key.length === 1 ? e.key.toUpperCase() : e.key);
    return (e.ctrlKey || e.metaKey ? 'Ctrl+' : '') + (e.altKey ? 'Alt+' : '') +
      (e.shiftKey ? 'Shift+' : '') + key;
  }
  function restore() {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey));
      if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return defaults;
      const values = ids.map(id => Object.hasOwn(saved, id) ? saved[id] : defaults[id]);
      const used = values.filter(Boolean);
      if (values.every(k => typeof k === 'string' && (!k || (allowed.test(k) && !reserved.test(k)))) &&
          new Set(used).size === used.length) return Object.fromEntries(ids.map((id,i) => [id, values[i]]));
    } catch {}
    return defaults;
  }
  let bindings = restore(), draft, recording;
  const buttons = {};
  const label = id => display(bindings[id]);
  function action(e) {
    const key = chord(e);
    return ids.find(id => bindings[id] === key);
  }
  function message(text, warn = false) {
    tip.textContent = text;
    tip.classList.toggle('warn', warn);
  }
  function render(active = null) {
    recording = active;
    for (const id of ids) {
      const button = buttons[id];
      button.textContent = id === active ? '请按键…' : display(draft[id]) || '未绑定';
      button.setAttribute('aria-pressed', String(id === active));
      button.setAttribute('aria-label', actions[id][0] + '，' + button.textContent);
      button.nextElementSibling.disabled = !draft[id];
    }
    message(active ? '正在设置「' + actions[active][0] + '」，按 Esc 取消录入。' :
      '点击按键后按下新组合，支持 Ctrl、Alt、Shift。点击 × 清除绑定。');
  }
  function init(onChange) {
    for (const [title, group] of Object.entries(groups)) {
      const section = document.createElement('div');
      section.innerHTML = '<h3>' + title + '</h3>';
      for (const [id, [name]] of Object.entries(group)) {
        const row = document.createElement('div');
        row.className = 'shortcut-row';
        row.innerHTML = '<span>' + name + '</span><button class="shortcut-key"></button>' +
          '<button class="shortcut-clear" aria-label="清除' + name + '快捷键" title="清除绑定">×</button>';
        const button = buttons[id] = row.querySelector('.shortcut-key');
        button.onclick = () => render(recording === id ? null : id);
        button.onblur = () => { if (recording === id) render(); };
        button.nextElementSibling.onclick = () => { draft[id] = ''; render(); button.focus(); };
        section.append(row);
      }
      el('shortcut-groups').append(section);
    }
    el('settings').onclick = () => {
      draft = {...bindings};
      render();
      dialog.showModal();
    };
    dialog.onkeydown = e => {
      if (!recording || e.key === 'Tab') return;
      e.preventDefault();
      if (e.key === 'Escape') return render();
      if (e.repeat || e.isComposing || e.keyCode === 229 ||
          ['Control','Meta','Alt','Shift'].includes(e.key)) return;
      const key = chord(e);
      if (!allowed.test(key) || reserved.test(key)) return message('该按键不支持或由浏览器保留，请换一个组合。', true);
      const other = ids.find(id => id !== recording && draft[id] === key);
      if (other) return message(display(key) + ' 已用于「' + actions[other][0] + '」，请先清除原绑定或改用其他按键。', true);
      draft[recording] = key;
      render();
    };
    el('shortcut-reset').onclick = () => { draft = {...defaults}; render(); };
    el('shortcut-close').onclick = el('shortcut-cancel').onclick = () => dialog.close();
    el('shortcut-save').onclick = () => {
      try { localStorage.setItem(storageKey, JSON.stringify(draft)); }
      catch { return message('无法保存，请允许浏览器使用本地存储后重试。', true); }
      bindings = draft;
      onChange();
      dialog.close();
    };
    onChange();
  }
  function describe(button, title, ...commands) {
    const keys = commands.map(id => bindings[id]).filter(Boolean);
    button.title = [title, ...keys.map(display)].join(' · ');
    if (keys.length) button.setAttribute('aria-keyshortcuts', keys.join(' ').replaceAll('Ctrl+', 'Control+'));
    else button.removeAttribute('aria-keyshortcuts');
  }
  return {init, action, label, describe};
})();
