// node tests/test_workspace.js
const test = require('node:test');
const assert = require('node:assert/strict');
const {preset, restore, normalize, dock, leaves} = require('../static/workspace.js');

const ids = tree => leaves(tree).flatMap(n => n.tabs);
const tab = id => ({tabs: [id], id});
const stored = data => restore(() => JSON.stringify({version: 1, wavePanels: true, layout: 'c', ...data}));

for (const type of ['a', 'b']) {
  test('preset ' + type + ' has seven unique panels and no shared state', () => {
    const tree = preset(type);
    assert.deepEqual(ids(tree).sort(), ['cand', 'controls', 'lyrics', 'songs', 'time', 'video', 'wave']);
    assert.deepEqual(normalize(tree), tree);
    tree.r = .1;
    assert.notEqual(preset(type).r, .1);
  });
}

for (const [zone, axis] of ['x', 'x', 'y', 'y'].entries()) {
  test('dock at workspace edge ' + zone + ' after collapsing old parent', () => {
    const tree = dock(preset('a'), 'cand', {zone, outer: true, share: .28});
    assert.equal(tree.axis, axis);
    assert.deepEqual(tree[zone % 2 ? 'b' : 'a'], tab('cand'));
    assert.equal(tree.r, zone % 2 ? .72 : .28);
    assert.deepEqual(normalize(tree), tree);
    assert.equal(ids(tree).length, 7);
  });
}

test('three columns keep songs below video and transcript on the right', () => {
  const layout = preset('a');
  assert.equal(layout.a.b.a.a.id, 'video');
  assert.equal(layout.a.b.a.b.id, 'songs');
  assert.equal(layout.a.b.b.id, 'lyrics');
  assert.deepEqual(layout.b, {id:'wave', tabs:['wave','time','controls']});
});

test('merge, reorder and split a tab from its own group', () => {
  let tree = preset('a').a;
  const target = tree.a;
  tree = dock(tree, 'songs', {zone: 4, target});
  assert.deepEqual(target, {tabs: ['cand', 'songs'], id: 'songs'});
  tree = dock(tree, 'cand', {zone: 4, target});
  assert.deepEqual(target, {tabs: ['songs', 'cand'], id: 'cand'});
  tree = dock(tree, 'cand', {zone: 2, share: .5, target});
  assert.deepEqual(tree.a, {axis: 'y', r: .5, a: tab('cand'), b: tab('songs')});
});

test('closing the active tab falls back to another tab and keeps the last panel', () => {
  let tree = {tabs: ['log', 'lyrics'], id: 'lyrics'};
  tree = dock(tree, 'lyrics', {zone: -1});
  assert.deepEqual(tree, tab('log'));
  assert.deepEqual(dock(tree, 'log', {zone: -1}), tab('log'));
});

test('round trip preserves active tab, order, hidden panels, ratios and lock', () => {
  const custom = {axis: 'x', r: .32, a: tab('cand'), b: {tabs: ['log','songs'], id: 'songs'}};
  assert.deepEqual(stored({custom, theme: 'light', locked: true}),
    {custom, light: true, locked: true, layout: 'c'});
});

test('legacy custom layout gets wave and time only once', () => {
  const custom = {tabs: ['lyrics', 'video'], id: 'video'};
  const upgraded = stored({wavePanels: false, custom});
  assert.deepEqual(upgraded.custom.a, custom);
  assert.deepEqual(ids(upgraded.custom), ['lyrics', 'video', 'wave', 'time']);
  assert.deepEqual(stored({custom}).custom, custom);
});

test('invalid IDs, duplicate tabs and empty branches are discarded', () => {
  const a = {tabs: ['missing', 'constructor', 'video', 'video'], id: 'unknown'};
  assert.deepEqual(normalize({axis: 'x', a, b: tab('video')}), tab('video'));
  assert.deepEqual(normalize({axis: 'x', a, b: {tabs: []}}), tab('video'));
  assert.equal(normalize({axis: 'z', a, b: tab('log')}), null);
});

test('invalid ratios are repaired', () => {
  for (const r of [-1, 0, '0.4', Infinity, NaN, 2]) {
    assert.equal(normalize({...preset('a'), r}).r, .5);
  }
});

test('missing, corrupt, oversized or inaccessible settings cannot break startup', () => {
  for (const read of [() => null, () => '{', () => ' '.repeat(17000), () => {throw Error();}]) {
    assert.deepEqual(restore(read).custom, preset('a'));
  }
  assert.equal(stored({custom: {tabs: []}}).layout, 'a');
  assert.equal(stored({version: 2, custom: preset('b')}).incompatible, true);
});

test('excessively deep input is bounded', () => {
  let root = tab('video');
  for (let i = 0; i < 10000; i++) root = {axis: 'x', a: root, b: null};
  assert.equal(normalize(root), null);
});
