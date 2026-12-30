const test = require('node:test');
const assert = require('node:assert/strict');
const {stamp, playing, matches} = require('../static/transcript.js');

test('time labels retain source sample precision', () => {
  assert.equal(stamp(3661.985), '01:01:01.985');
  assert.equal(stamp(1 / 16000), '00:00:00.0000625');
  assert.equal(stamp(360000), '100:00:00');
});

test('highlight uses half-open intervals with silent gaps', () => {
  const rows = [{start:0, end:29.99}, {start:29.99, end:45}, {start:60, end:70}];
  assert.deepEqual([0, 29.99, 45, 59, 60, 70].map(t => playing(rows, t)), [0,1,-1,-1,2,-1]);
});

test('literal matches preserve original case and repeated hit positions', () => {
  assert.deepEqual(matches('a+B A+b', ' a+b ').map(m => [m.index,m[0]]), [[0,'a+B'],[4,'A+b']]);
  assert.equal(matches('晚安星空，晚安', '晚安').length, 2);
  assert.equal(matches('abc', ' ').length, 0);
});

test('six hour seek retains fractional boundaries', () => {
  const rows = Array.from({length:720}, (_, i) => ({start:30*i, end:30*i+29.99}));
  assert.equal(playing(rows, 21599.98), 719);
  assert.equal(playing(rows, 21599.99), -1);
});
