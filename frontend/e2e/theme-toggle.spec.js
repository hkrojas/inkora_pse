import { expect, test } from '@playwright/test';

async function expectTheme(page, theme, stored = theme) {
  await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
  await expect(page.locator('html')).toHaveClass(new RegExp(`\\b${theme}\\b`));
  await expect.poll(() => page.evaluate(() => localStorage.getItem('inkora-theme'))).toBe(stored);
  await expect(page.locator('html')).not.toHaveClass(/theme-no-transition/);
  const legacy = await page.evaluate(() => ({
    classes: [...document.documentElement.classList].filter((name) => name.startsWith('theme-switching')),
    variables: ['--theme-origin-x', '--theme-origin-y', '--theme-transition-color']
      .map((name) => document.documentElement.style.getPropertyValue(name)),
    animation: getComputedStyle(document.body, '::before').animationName,
  }));
  expect(legacy).toEqual({ classes: [], variables: ['', '', ''], animation: 'none' });
}

// React flushes discrete click updates at the microtask checkpoint, before paint.
async function clickBeforePaint(button, theme, stored = theme) {
  const snapshot = await button.evaluate(async (element) => {
    // Only transitions started by the theme change count; page-entry transitions may still be running.
    const before = new Set(document.getAnimations());
    const newTransitions = () => document.getAnimations()
      .filter((animation) => animation instanceof CSSTransition && !before.has(animation)).length;
    const nextFrame = () => new Promise((resolve) => requestAnimationFrame(resolve));
    element.click();
    await Promise.resolve();
    const root = document.documentElement;
    return {
      theme: root.dataset.theme,
      stored: localStorage.getItem('inkora-theme'),
      suppressed: root.classList.contains('theme-no-transition'),
      transition: getComputedStyle(element).transitionDuration,
      overlayAnimation: getComputedStyle(document.body, '::before').animationName,
      // After a painted frame, and once transitions are restored, the change must not animate colors.
      transitionsAfterPaint: await nextFrame().then(newTransitions),
      transitionsAfterRestore: await nextFrame().then(nextFrame).then(nextFrame).then(() => (
        root.classList.contains('theme-no-transition') ? 'still-suppressed' : newTransitions()
      )),
    };
  });
  expect(snapshot).toEqual({
    theme,
    stored,
    suppressed: true,
    transition: '0s',
    overlayAnimation: 'none',
    transitionsAfterPaint: 0,
    transitionsAfterRestore: 0,
  });
}

test.describe('tema en la aplicación autenticada', () => {
  test.beforeEach(async ({ page }) => {
    await page.emulateMedia({ colorScheme: 'light' });
    await page.goto('/dashboard');
    await page.evaluate(() => localStorage.setItem('inkora-theme', 'light'));
    await page.reload();
    await expectTheme(page, 'light');
  });

  test('sidebar: cambia antes del paint y persiste oscuro y claro al recargar', async ({ page }) => {
    const button = page.getByRole('button', { name: 'Cambiar tema', exact: true });
    for (const theme of ['dark', 'light']) {
      await expect(button).toBeVisible();
      await clickBeforePaint(button, theme);
      await expectTheme(page, theme);
      await page.reload();
      await expectTheme(page, theme);
    }
  });

  test('dos toggles rápidos cancelan los frames previos y restauran las transiciones', async ({ page }) => {
    const button = page.getByRole('button', { name: 'Cambiar tema', exact: true });
    await expect(button).toBeVisible();
    const result = await button.evaluate(async (element) => {
      element.click();
      await Promise.resolve();
      const first = document.documentElement.dataset.theme;
      element.click();
      await Promise.resolve();
      return { first, second: document.documentElement.dataset.theme };
    });
    expect(result).toEqual({ first: 'dark', second: 'light' });
    await expectTheme(page, 'light');
    expect(await button.evaluate((element) => getComputedStyle(element).transitionDuration)).not.toBe('0s');
  });

  test('Configuración: claro, oscuro y sistema responden a prefers-color-scheme', async ({ page }) => {
    await page.goto('/configuracion?tab=apariencia');
    const options = page.locator('.theme-options');
    for (const [label, theme] of [['Oscuro', 'dark'], ['Claro', 'light']]) {
      await clickBeforePaint(options.getByRole('button', { name: label, exact: true }), theme);
      await expectTheme(page, theme);
    }
    // Explicit mode ignores system changes, but choosing System uses the latest preference.
    await page.emulateMedia({ colorScheme: 'dark' });
    await expectTheme(page, 'light');
    await clickBeforePaint(options.getByRole('button', { name: 'Sistema', exact: true }), 'dark', 'system');
    await expectTheme(page, 'dark', 'system');
    await expect(options.getByRole('button', { name: 'Sistema', exact: true })).toHaveClass(/active/);
    for (const theme of ['light', 'dark', 'light']) {
      await page.emulateMedia({ colorScheme: theme });
      await expectTheme(page, theme, 'system');
      await expect(page.getByText('Tema activo:')).toContainText(theme === 'dark' ? 'Oscuro' : 'Claro');
    }
    await page.reload();
    await expectTheme(page, 'light', 'system');
    await page.emulateMedia({ colorScheme: 'dark' });
    await expectTheme(page, 'dark', 'system');
    await clickBeforePaint(page.getByRole('button', { name: 'Cambiar tema', exact: true }), 'light');
    await expectTheme(page, 'light');
  });
});

test.describe('AuthBrandPanel sin sesión', () => {
  test.use({ storageState: { cookies: [], origins: [] } });

  test('login: cambia y persiste ambos temas, también con movimiento reducido', async ({ page }) => {
    await page.emulateMedia({ colorScheme: 'light', reducedMotion: 'reduce' });
    await page.goto('/login');
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
    for (const theme of ['dark', 'light']) {
      const button = page.getByRole('button', { name: theme === 'dark' ? 'Cambiar a modo oscuro' : 'Cambiar a modo claro' });
      await expect(button).toBeVisible();
      await clickBeforePaint(button, theme);
      await expectTheme(page, theme);
      await page.reload();
      await expectTheme(page, theme);
    }
  });
});
