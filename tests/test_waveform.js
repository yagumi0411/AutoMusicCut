const test = require('node:test');
const assert = require('node:assert/strict');
const {zoomView, toTick, crossing, clipRange, hit} = require('../static/waveform.js');

test('zoom keeps the mouse time stationary except at file edges', () => {
  const view = zoomView(500, 200, 2000, .5, .3);
  assert.equal(view.left + view.span * .3, 560);
  assert.deepEqual(zoomView(0, 500, 600, 3, .8), {left: 0, span: 600});
  assert.equal(zoomView(0, 8, 8, .5, .5).span, 8);
});

test('viewport uses tenth-second coordinates with clamped edges', () => {
  assert.equal(toTick(500, 1000, 108000, 100, 144000), 108050);
  assert.equal(toTick(-50, 1000, 100, 400, 800), 100);
  assert.equal(toTick(1100, 1000, 100, 400, 800), 500);
});

test('fast drags interpolate the first horizontal or vertical crossing', () => {
  const box = {left: 10, right: 110, top: 20, bottom: 80};
  const last = {clientX: 60, clientY: 50};
  assert.equal(crossing(last, {clientX: 100, clientY: -10}, box), 80);
  assert.equal(crossing(last, {clientX: 180, clientY: 65}, box), 110);
  assert.equal(crossing(last, {clientX: 0, clientY: 50}, box), 10);
});

test('drag inside copies selection while reverse drag outside swaps endpoints', () => {
  const selection = {a: 150, b: 450};
  const copy = clipRange(200, 600, selection);
  assert.deepEqual(copy, selection);
  assert.notEqual(copy, selection);
  assert.deepEqual(clipRange(550, 100, selection), {a: 100, b: 550});
  assert.deepEqual(clipRange(50, 200, null), {a: 50, b: 200});
});

test('handles win over playhead below the ruler and pan is last', () => {
  assert.equal(hit(20, 50, 20, 70, 20), 'a');
  assert.equal(hit(70, 50, 20, 70, 70), 'b');
  assert.equal(hit(70, 10, 20, 70, 70), 'play');
  assert.equal(hit(50, 60, 20, 70, 70), 'pan');
});
