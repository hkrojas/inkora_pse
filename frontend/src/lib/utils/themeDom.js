export function applyThemeToRoot(root, resolved, metaEl) {
  root.classList.remove(resolved === 'dark' ? 'light' : 'dark');
  root.classList.add(resolved);
  root.dataset.theme = resolved;
  metaEl?.setAttribute('content', resolved === 'dark' ? '#0f1a10' : '#eef1f4');
}

// The controller lives in the provider ref; all scheduling is injectable for tests.
export function createThemeTransitionController(root, { raf, cancelRaf, isHidden }) {
  let frameId = null;

  function cancel() {
    if (frameId !== null) cancelRaf(frameId);
    frameId = null;
    root.classList.remove('theme-no-transition');
  }

  function apply(updateTheme) {
    cancel();
    if (isHidden()) {
      updateTheme();
      return;
    }
    root.classList.add('theme-no-transition');
    updateTheme();
    // Let the new theme paint before restoring hover/focus transitions.
    frameId = raf(() => {
      frameId = raf(() => {
        frameId = null;
        root.classList.remove('theme-no-transition');
      });
    });
  }

  return { apply, cancel };
}
