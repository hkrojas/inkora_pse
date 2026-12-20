import { expect, test } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import path from 'node:path';
import { attachCriticalErrorCollector } from './helpers/assertions';

const apiOrigin = new URL(process.env.E2E_API_URL || 'http://localhost:8000').origin;
const longName = 'CORPORACIÓN INTERNACIONAL DE SERVICIOS INDUSTRIALES Y COMERCIALES DEL PACÍFICO SOCIEDAD ANÓNIMA CERRADA';
const client = { id: 1, razon_social: longName, numero_documento: '20191308868', tipo_documento: '6', direccion: 'AV. LIMA 100', ubigeo: '150101' };
const quotes = Array.from({ length: 8 }, (_, i) => ({
  id: i + 1, serie: 'COT', correlativo: i + 1, document_kind: 'quotation', tipo_comprobante: '00', estado: 'pendiente',
  fecha_emision: '2026-12-19T10:00:00-05:00', moneda: i === 1 ? 'USD' : 'PEN', total_venta: 123456.78,
  saldo_pendiente: i === 1 ? 0 : i === 2 ? 300 : 123456.78,
  payment_status: i === 1 ? 'pagado' : i === 2 ? 'parcial' : i === 6 ? 'vencido' : 'pendiente',
  cliente: { ...client, razon_social: i % 2 ? longName.replaceAll(' ', '') : longName }, items: [],
  ...(i >= 3 && i <= 5 ? { linked_fiscal_document_id: 100 + i, linked_fiscal_document_number: `F001-00000${i}`, linked_fiscal_document_status: ['facturada', 'pendiente', 'rechazada'][i - 3] } : {}),
  ...(i === 7 ? { linked_fiscal_document_number: 'F001-000009', linked_fiscal_document_status: 'anulada' } : {}),
}));
const fiscalDocs = [0, 1, 2].map((i) => ({
  ...quotes[i], id: 103 + i, serie: 'F001', correlativo: i + 3, document_kind: 'fiscal_document', tipo_comprobante: '01',
  estado: i === 0 ? 'facturada' : 'pendiente', fiscal_status: i === 0 ? 'emitted' : 'pending',
  has_deliverable_fiscal_xml: i !== 1,
}));

async function openHarness(browser, baseURL, width, theme = 'light') {
  const context = await browser.newContext({ baseURL, viewport: { width, height: 844 }, storageState: { cookies: [], origins: [] } });
  await context.addInitScript(({ theme }) => {
    localStorage.setItem('token', 'quote-layout-synthetic');
    localStorage.setItem('inkora-theme', theme);
    localStorage.setItem('sidebar-collapsed', 'false');
  }, { theme });
  const page = await context.newPage();
  const errors = attachCriticalErrorCollector(page);
  const fiscalCalls = [];
  let emitted = false;
  await page.route('**/*', async (route) => {
    const req = route.request(), url = new URL(req.url());
    if (!['fetch', 'xhr'].includes(req.resourceType())) {
      if (url.origin === new URL(baseURL).origin || ['data:', 'blob:'].includes(url.protocol)) return route.continue();
      return route.abort();
    }
    if (url.origin !== apiOrigin) return route.abort();
    const pathname = url.pathname.replace(/\/$/, '');
    let data = {};
    if (pathname === '/users/me') data = { id: 9, tenant_id: 74, rol: 'admin', nombre_completo: 'QA Layout', email: 'layout@inkora.test', must_change_password: false };
    else if (pathname === '/tenant') data = { id: 74, business_name: 'Inkora QA', business_ruc: '20999999999', is_active: true, inventory_enabled: false };
    else if (pathname === '/tenant/subscription-status') data = { fiscal_feature_flags: {} };
    else if (pathname === '/sunat/exchange-rate') data = { compra: 3.7, venta: 3.72 };
    else if (pathname === '/cotizaciones/page') data = { items: quotes, total: quotes.length };
    else if (pathname === '/facturas-emitidas/page') {
      fiscalCalls.push(Object.fromEntries(url.searchParams));
      data = { items: emitted ? [fiscalDocs[0], ...fiscalDocs.slice(1)] : fiscalDocs, total: 3, counts: { all: 3, emitted: 1, pending: 2 } };
    } else if (pathname === '/clientes/page') data = { items: [client], total: 1 };
    else if (pathname === '/productos/page') data = { items: [], total: 0 };
    else if (pathname === '/inventario/almacenes') data = [];
    else if (pathname.includes('/disponibilidad')) data = { inventory_enabled: false, sufficient: true };
    else if (pathname === '/cotizaciones/1/facturar') { emitted = true; data = { success: true, queued: true, resource_id: 103, job_id: 77, job_status: 'queued' }; }
    else if (pathname.endsWith('/acciones')) data = { job_id: pathname.includes('/105/') ? 77 : null, job_status: pathname.includes('/105/') ? 'queued' : null, retry_emission: false };
    else if (pathname === '/emission-jobs/77') data = { id: 77, resource_id: 105, status: 'queued', action: 'emit_fiscal_document' };
    else if (/^\/cotizaciones\/\d+$/.test(pathname)) data = fiscalDocs.find((d) => d.id === Number(pathname.split('/').at(-1))) || { ...fiscalDocs[0], id: 106 };
    else if (pathname.endsWith('/pagos') || pathname.endsWith('/guias')) data = [];
    else if (pathname.endsWith('/pdf/download')) return route.fulfill({ contentType: 'application/pdf', body: '%PDF-1.4\n%%EOF' });
    await route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
  });
  return { context, page, fiscalCalls, errors };
}

async function assertContained(page, selector) {
  const problems = await page.locator(`${selector} tbody td`).evaluateAll((cells) => cells.flatMap((cell) => {
    const outer = cell.getBoundingClientRect();
    return [...cell.querySelectorAll('*')].filter((child) => {
      const rect = child.getBoundingClientRect();
      return rect.width && rect.height && (rect.left < outer.left - 1 || rect.right > outer.right + 1 || rect.top < outer.top - 1 || rect.bottom > outer.bottom + 1);
    }).map((child) => ({ cell: cell.className, child: child.className, text: child.textContent }));
  }));
  expect(problems).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
}

const baseline = process.env.QUOTE_LAYOUT_CAPTURE === 'before';
for (const width of baseline ? [390, 1074, 1440] : [320, 390, 768, 1024, 1074, 1440, 1920]) {
  for (const theme of [390, 1074, 1440].includes(width) ? ['light', 'dark'] : ['light']) {
    test(`tablas ${width}px ${theme}${baseline ? ' antes' : ''}`, async ({ browser, baseURL }, info) => {
      const h = await openHarness(browser, baseURL, width, theme);
      try {
        for (const view of ['history', 'fiscal']) {
          await h.page.goto(`/cotizaciones?view=${view}`);
          const selector = view === 'history' ? '.cotizaciones-history-table' : '.fiscal-records-table';
          const table = h.page.locator(selector);
          await expect(table.locator('tbody tr')).toHaveCount(view === 'history' ? 8 : 3);
          if (width === 1074) {
            await expect(h.page.locator('aside')).toBeVisible();
            expect((await h.page.locator('aside').boundingBox()).width).toBeGreaterThan(240);
          }
          if (view === 'fiscal') await expect(table.locator('.fiscal-tracking-badge')).toBeVisible();
          await table.scrollIntoViewIfNeeded();
          if ([390, 1074, 1440].includes(width)) {
            const folder = process.env.QUOTE_LAYOUT_CAPTURE
              ? path.resolve('..', 'docs', 'artifacts', 'quote-history', baseline ? 'before' : 'after')
              : path.dirname(info.outputPath('capture.png'));
            await mkdir(folder, { recursive: true });
            const file = path.join(folder, `${view}-${width}-${theme}.png`);
            await h.page.screenshot({ path: file });
            await info.attach(`${view}-${width}-${theme}`, { path: file, contentType: 'image/png' });
          }
          if (baseline) continue;
          await assertContained(h.page, selector);
          await expect(table.locator('thead th')).toHaveCount(5);
          const nameLines = await table.locator('.history-client-name').evaluateAll((els) => els.map((el) => el.getBoundingClientRect().height / parseFloat(getComputedStyle(el).lineHeight)));
          expect(Math.max(...nameLines)).toBeLessThanOrEqual(2.01);
          if (view === 'history') {
            const rows = table.locator('tbody tr');
            await expect(rows.nth(1).locator('.history-total-cell')).not.toContainText('Saldo');
            await expect(rows.nth(2).locator('.history-total-cell')).toContainText('Saldo');
            await expect(rows.nth(0).locator('.history-total-cell')).not.toContainText('Saldo');
            await expect(rows.nth(1).locator('.history-total-cell')).toContainText('$');
            await expect(rows.nth(3).locator('.history-row-actions > a')).toHaveText('Ver');
            await expect(rows.nth(7).locator('.history-row-actions > button').first()).toHaveText('Emitir');
            const sizes = await rows.evaluateAll((els) => els.map((el) => el.getBoundingClientRect().height));
            if (await rows.first().evaluate((el) => getComputedStyle(el).display === 'grid')) {
              expect(Math.max(...sizes)).toBeLessThanOrEqual(160);
              expect(await rows.evaluateAll((els) => Math.max(...els.slice(1).map((el, i) => el.getBoundingClientRect().top - els[i].getBoundingClientRect().bottom)))).toBeLessThanOrEqual(12);
            }
            await expect(rows.nth(3).locator('.history-status-cell')).toContainText('Aceptado');
            await expect(rows.nth(4).locator('.history-status-cell')).toContainText('Pendiente');
            await expect(rows.nth(5).locator('.history-status-cell')).toContainText('Rechazado');
            await expect(rows.first().getByRole('link', { name: 'COT-000001', exact: true })).toHaveAttribute('href', '/cotizaciones/1');
            if (width === 390) {
              await rows.first().scrollIntoViewIfNeeded();
              await h.page.evaluate(() => {
                const main = document.querySelector('main');
                main.scrollTo({ top: main.scrollTop + document.querySelector('.cotizaciones-history-table tbody').getBoundingClientRect().top - main.getBoundingClientRect().top, behavior: 'instant' });
              });
              expect(await rows.evaluateAll((els) => els.filter((el) => { const r = el.getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight; }).length)).toBeGreaterThanOrEqual(4);
            }
            const positions = await table.locator('.history-row-actions').evaluateAll((els) => els.map((el) => [...el.children].map((child) => child.getBoundingClientRect().top)));
            positions.forEach(([a, b]) => expect(Math.abs(a - b)).toBeLessThanOrEqual(1));
          } else {
            const row = table.locator('tbody tr').first();
            await row.click(); await expect(row).toHaveAttribute('aria-selected', 'true');
            await row.focus(); await row.press('Enter'); await expect(row).toHaveAttribute('aria-selected', 'false');
            await row.press('Space'); await expect(row).toHaveAttribute('aria-selected', 'true');
            await expect(row.locator('.fiscal-actions > button')).toHaveText(['Ver', 'PDF', 'Más']);
            await expect(table.locator('tbody tr').nth(1).locator('.fiscal-actions > button')).toHaveText(['Más']);
          }
          const more = table.getByRole('button', { name: /Más acciones de/ }).first();
          await more.click();
          const menu = h.page.locator('.ink-action-menu');
          await expect(menu).toBeVisible();
          const rect = await menu.boundingBox();
          expect(rect.x).toBeGreaterThanOrEqual(0); expect(rect.x + rect.width).toBeLessThanOrEqual(width);
          expect(rect.y).toBeGreaterThanOrEqual(0); expect(rect.y + rect.height).toBeLessThanOrEqual(844);
          if (view === 'fiscal') await expect(table.locator('tbody tr').first()).toHaveAttribute('aria-selected', 'true');
          await h.page.keyboard.press('Escape'); await expect(menu).toHaveCount(0); await expect(more).toBeFocused();
          if (view === 'history') {
            const rows = table.locator('tbody tr');
            for (const index of [3, 4]) {
              await rows.nth(index).getByRole('button', { name: /Más acciones de/ }).click();
              await expect(menu.getByRole('link', { name: 'Ver detalle de cotizacion', exact: true })).toBeVisible();
              await expect(menu.getByRole('button', { name: 'Descargar PDF de cotizacion' })).toBeVisible();
              await expect(menu.getByRole('button', { name: 'PDF del comprobante', exact: true })).toHaveCount(index === 3 ? 1 : 0);
              await h.page.keyboard.press('Escape');
            }
          } else {
            const trackingRow = table.locator('tbody tr').nth(2);
            await trackingRow.click();
            await trackingRow.locator('.fiscal-tracking-badge').click();
            await expect(h.page.getByRole('dialog', { name: /Seguimiento/ })).toBeVisible();
            await expect(trackingRow).toHaveAttribute('aria-selected', 'true');
            await h.page.keyboard.press('Escape');
            await expect(trackingRow).toHaveAttribute('aria-selected', 'true');
          }
        }
        h.errors.assertClean();
      } finally { await h.context.close(); }
    });
  }
}

for (const idKey of ['resource_id', 'document_id']) {
  test(`emitir limpia filtros fiscales y selecciona el nuevo comprobante (${idKey})`, async ({ browser, baseURL }) => {
    test.skip(baseline);
    const h = await openHarness(browser, baseURL, 1440);
    try {
      await h.page.route(`${apiOrigin}/cotizaciones/1/facturar**`, (route) => route.fulfill({
        contentType: 'application/json', body: JSON.stringify({ success: true, queued: true, [idKey]: 104, job_id: 77, job_status: 'queued' }),
      }));
      await h.page.goto('/cotizaciones?view=history&q=antigua&desde=2020-01-01&hasta=2020-01-02&moneda=USD');
      await h.page.getByRole('button', { name: 'Emitir factura o boleta desde esta cotizacion' }).first().click();
      await h.page.getByRole('button', { name: 'Emitir Factura', exact: true }).click();
      const rows = h.page.locator('.fiscal-records-table tbody tr');
      await expect(rows.nth(1)).toHaveAttribute('aria-selected', 'true');
      await expect(rows.nth(1)).toContainText('F001-000004');
      await expect(rows.nth(0)).not.toHaveAttribute('aria-selected', 'true');
      expect(h.fiscalCalls.at(-1)).toMatchObject({ skip: '0' });
      for (const key of ['q', 'desde', 'hasta', 'moneda', 'serie', 'numero', 'tipo', 'forma_pago']) expect(h.fiscalCalls.at(-1)[key]).toBeUndefined();
      h.errors.assertClean();
    } finally { await h.context.close(); }
  });
}

test('PDF vinculado fuera de la página fiscal se comprueba al abrir Más', async ({ browser, baseURL }) => {
  test.skip(baseline);
  const h = await openHarness(browser, baseURL, 390);
  try {
    await h.page.route(`${apiOrigin}/cotizaciones/page**`, (route) => route.fulfill({
      contentType: 'application/json', body: JSON.stringify({ items: [{ ...quotes[3], linked_fiscal_document_id: 106 }], total: 1 }),
    }));
    await h.page.goto('/cotizaciones?view=history');
    await h.page.getByRole('button', { name: 'Más acciones de COT-000004' }).click();
    const pdf = h.page.locator('.ink-action-menu').getByRole('button', { name: 'PDF del comprobante', exact: true });
    await expect(pdf).toBeVisible();
    const downloaded = h.page.waitForEvent('download');
    const request = h.page.waitForRequest(`${apiOrigin}/cotizaciones/106/pdf/download`);
    await pdf.click();
    await request;
    await downloaded;
    h.errors.assertClean();
  } finally { await h.context.close(); }
});
