import assert from 'node:assert/strict';
import test from 'node:test';
import { applyThemeToRoot, createThemeTransitionController } from './themeDom.js';

function harness() {
  const classes = new Set(['light', 'u-noise']);
  const root = {
    classList: {
      add: (...names) => names.forEach((name) => classes.add(name)),
      remove: (...names) => names.forEach((name) => classes.delete(name)),
    },
    dataset: {},
  };
  let nextId = 0;
  let hidden = false;
  const frames = new Map();
  const controller = createThemeTransitionController(root, {
    raf: (callback) => { const id = nextId++; frames.set(id, callback); return id; },
    cancelRaf: (id) => frames.delete(id),
    isHidden: () => hidden,
  });
  function frame() {
    const callbacks = [...frames.values()];
    frames.clear();
    callbacks.forEach((callback) => callback());
  }
  return { root, classes, frames, controller, frame, hide: () => { hidden = true; } };
}

test('aplica clases, data-theme y meta sin afectar clases ajenas; admite meta ausente', () => {
  const { root, classes } = harness();
  const attributes = {};
  const meta = { setAttribute: (key, value) => { attributes[key] = value; } };
  applyThemeToRoot(root, 'dark', meta);
  applyThemeToRoot(root, 'dark', meta);
  assert.deepEqual([...classes].sort(), ['dark', 'u-noise']);
  assert.equal(root.dataset.theme, 'dark');
  assert.equal(attributes.content, '#0f1a10');
  applyThemeToRoot(root, 'light', meta);
  assert.equal(attributes.content, '#eef1f4');
  applyThemeToRoot(root, 'light');
  assert.equal(root.dataset.theme, 'light');
  assert.deepEqual([...classes].sort(), ['light', 'u-noise']);
});

test('suprime antes de actualizar y restaura solo después de dos frames', () => {
  const h = harness();
  h.controller.apply(() => {
    assert.ok(h.classes.has('theme-no-transition'));
    applyThemeToRoot(h.root, 'dark');
  });
  assert.equal(h.root.dataset.theme, 'dark');
  h.frame();
  assert.ok(h.classes.has('theme-no-transition'));
  h.frame();
  assert.ok(!h.classes.has('theme-no-transition'));
  assert.equal(h.frames.size, 0);
});

for (const elapsedFrames of [0, 1]) {
  test(`un cambio rápido cancela el frame pendiente después de ${elapsedFrames} frames`, () => {
    const h = harness();
    h.controller.apply(() => applyThemeToRoot(h.root, 'dark'));
    if (elapsedFrames) h.frame();
    h.controller.apply(() => applyThemeToRoot(h.root, 'light'));
    assert.equal(h.frames.size, 1);
    h.frame();
    assert.ok(h.classes.has('theme-no-transition'));
    h.frame();
    assert.ok(!h.classes.has('theme-no-transition'));
    assert.equal(h.root.dataset.theme, 'light');
  });

  test(`cancelar limpia supresión y callbacks después de ${elapsedFrames} frames`, () => {
    const h = harness();
    h.controller.apply(() => {});
    if (elapsedFrames) h.frame();
    h.controller.cancel();
    h.controller.cancel();
    assert.equal(h.frames.size, 0);
    assert.ok(!h.classes.has('theme-no-transition'));
  });
}

test('un documento oculto actualiza sin supresión y cancela trabajo anterior', () => {
  const h = harness();
  h.controller.apply(() => applyThemeToRoot(h.root, 'dark'));
  h.hide();
  h.controller.apply(() => applyThemeToRoot(h.root, 'light'));
  assert.equal(h.root.dataset.theme, 'light');
  assert.equal(h.frames.size, 0);
  assert.ok(!h.classes.has('theme-no-transition'));
});
