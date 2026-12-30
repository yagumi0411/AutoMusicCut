const test = require('node:test');
const assert = require('node:assert/strict');
const {defaults, valid, restore, indices, summary} = require('../static/export.js');

test('single export does not change checked rows', () => {
  const choices = [false, true, true];
  assert.deepEqual(indices(choices, 0), [0]);
  assert.deepEqual(indices(choices), [1,2]);
  assert.deepEqual(indices([false, false]), []);
});
test('all presets are valid, unknown keys and invalid values are rejected', () => {
  for (const config of Object.values(defaults)) assert.ok(valid(config));
  for (const change of [{crf:52}, {preset:'bad'}, {audio_bitrate:'0'}, {overwrite:true}, {container:'m4a'}]) {
    assert.equal(valid({...defaults.h264,...change}), false);
  }
});
test('local profiles exclude output directory, selection, pad and overwrite', () => {
  const prefs = restore(() => JSON.stringify({
    version:1, last:defaults.h265, pad:3, overwrite:true, out_dir:'elsewhere', selected_indices:[1],
    profiles:[{name:'A',config:defaults.mp3},{name:'B',config:{mode:'bad'}}],
  }));
  assert.deepEqual(prefs,{version:1,last:defaults.h265,profiles:[{name:'A',config:defaults.mp3}]});
});
test('corrupt and inaccessible preferences fall back to copy', () => {
  for (const read of [()=>'{',()=>null,()=>{throw Error();},()=>JSON.stringify({version:2})]) {
    assert.deepEqual(restore(read).last,defaults.copy);
  }
});
test('result counts do not include skips or failures as successful exports', () => {
  assert.equal(summary([{actual:5},{skipped:true},{error:'encoding error'}]), '成功 1 · 跳过 1 · 失败 1');
});
