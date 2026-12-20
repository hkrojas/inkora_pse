# Plan: rediseño de la tabla del historial de cotizaciones y de "Emitidas SUNAT"

Fecha: 2026-12-19. Alcance: solo frontend (`frontend/src/pages/CotizacionesPage.jsx`, `frontend/src/styles/cotizacionesHistory.css`, reglas de `frontend/src/styles/globals.css` que tocan estas dos tablas, pruebas). Sin cambios de backend, API ni contratos.

## 1. Diagnóstico (medido en producción el 2026-12-19, datos reales, solo lectura)

Tabla del historial (`.cotizaciones-history-table`, vista `?view=history`):

| Viewport | Ancho tabla | Desborde máximo por columna |
|---|---|---|
| 1920 | 1614 px | ninguno |
| 1440 | 1134 px | Acciones 24, Pago 17, Fecha 5, Total/Saldo 6 |
| 1074 (sidebar abierto) | 769 px | **Acciones 111**, Pago 49, Fecha 34, Total/Saldo 31, Comprobante 29 |
| 900 (sidebar cerrado) | 846 px | Pago 42, Fecha 28, Total/Saldo 26, Comprobante 18 |
| 390 (iPhone) | tarjetas | cada cotización = 455 px de alto; 15 tarjetas ≈ 7 360 px |

Causas:
1. `table-layout: fixed` con anchos en porcentaje + `overflow: visible` en `.ink-td` y en `.cotizaciones-history-scroll` + `white-space: nowrap` en fecha, montos, insignias y botones → el contenido se monta sobre las columnas vecinas.
2. Anchos de columna definidos dos veces con valores distintos: `styles/cotizacionesHistory.css` (líneas ~153-202, suma 103 %) y `styles/globals.css` (líneas ~19811-19890).
3. Cuatro botones con texto (Ver, PDF, Emitir, Más ≈ 300 px) en una columna de 183-270 px. El cambio a menú compacto depende del viewport (`max-width: 768px`), no del ancho real del contenedor.
4. `.history-payment-badge { min-width: 104px }` en una columna de 67-99 px.
5. Comprobante apila número + píldora → filas de 82 px frente a 53 px. Nombres largos sin límite → filas de hasta 142 px.
6. Móvil: se muestran los 9 campos; la etiqueta de "N° cotización" hereda `font-mono-label` del `td`; "F. emision" sin tilde; "1-15 de 685" se parte en dos líneas.

Vista "Emitidas SUNAT" (`.fiscal-records-table`, a la que se salta tras emitir desde el historial porque `handleEmitirSuccess` hace `setView('fiscal')`):
7. `globals.css` ~19600: `.fiscal-records-scroll > .fiscal-records-table { min-width: 1040px; }` → con sidebar abierto la tabla mide 1040 px dentro de una tarjeta de 770 px; sus 10 columnas quedan iguales (104 px); Ver/PDF/Más fuera de la pantalla (scroll horizontal); nombres partidos palabra por palabra.

Datos (BD producción, 687 cotizaciones): 0 en USD; saldo ≠ total solo en 55 (las que tienen pagos).

## 2. Diseño objetivo

### 2.1 Historial — escritorio y tablet (tabla)

De 9 a 5 columnas:

| Columna | Contenido |
|---|---|
| Cotización | Número (enlace al detalle `/cotizaciones/:id`) y debajo la fecha de emisión en texto secundario. Sin recuadro gris en la fecha. |
| Cliente | Razón social limitada a 2 líneas (`-webkit-line-clamp: 2`, `title` con el nombre completo) y RUC/DNI debajo. |
| Total | `S/ 810.00` (o `$` si moneda USD). Si `saldo_pendiente` ≠ `total_venta`, segunda línea "Saldo S/ x". Se elimina la columna M. y la columna Saldo. |
| Estado | Una sola línea/píldora compacta que combina comprobante y pago: sin comprobante → "Sin comprobante" + texto de pago ("Por cobrar"/"Pagado"/"Parcial"); con comprobante → número fiscal + estado SUNAT (Aceptado/Pendiente/Rechazado/Anulado) en una línea, y el pago en texto pequeño debajo. |
| Acciones | Un botón principal + menú ⋯. Sin comprobante → **Emitir**; con comprobante → **PDF**. El menú ⋯ contiene Ver detalle, PDF (si no es el principal), Editar, Duplicar, Copiar enlace, WhatsApp, Correo, WhatsApp + correo, Eliminar (mismas condiciones que hoy). |

Reglas de layout:
- Un único lugar define anchos (en `cotizacionesHistory.css`); eliminar las reglas duplicadas de `globals.css` para `.cotizaciones-history-table` (sin tocar otras tablas).
- Nada puede salir de su celda: quitar `overflow: visible` de las celdas (mantener el menú desplegable visible con el mecanismo actual de `z-index`/portal de `ActionMenu`), permitir que el texto se ajuste o se corte con elipsis, `min-width: 0` donde haga falta.
- Las acciones nunca desbordan: el par botón principal + ⋯ cabe en ≥ 320 px. Usar container queries sobre la tarjeta del historial (`container-type: inline-size`) para pasar a la vista de tarjetas cuando el contenedor sea < ~720 px, en lugar de depender del viewport.
- Mantener aria-labels existentes usados por E2E: `Más acciones de COT-xxxxxx`, `Emitir factura o boleta desde esta cotizacion`, `Descargar PDF de cotizacion`, `Ver detalle de cotizacion` (este último pasa al enlace del número o al menú, conservando el texto accesible).

**Decisión pendiente (por defecto en este plan):** no hacer clicable toda la fila; el número de cotización es el enlace al detalle. Evita clics accidentales y conflictos con el menú.

### 2.2 Historial — móvil / contenedor estrecho (tarjeta compacta ≈ 140 px)

```
COT-000685 · 19/12/2026                 S/ 810.00
CORPORACION TSU SUSHI PERU S.A.C.  (2 líneas máx.)
20610030484                       Saldo S/ 300.00 (solo si distinto)
[● Sin comprobante · Por cobrar]       [Emitir] [⋯]
```
- Sin etiquetas por campo (`data-label`) salvo donde aporte; sin fila de moneda.
- Contador "1-15 de 685" en una línea.
- Objetivo: ≥ 4 cotizaciones visibles en 390×844.

### 2.3 "Emitidas SUNAT"

- Quitar `min-width: 1040px`. Columnas: Comprobante (número + tipo como etiqueta pequeña + fecha debajo), Cliente (2 líneas + documento), Total (base gravada e IGV pasan a un `title`/detalle), Estado SUNAT, Acciones. Eliminar columna M.
- Acciones con el mismo patrón que el resto de documentos (`Ver`, `PDF`, `Más`), siempre dentro de su celda, sin scroll horizontal de página a 320, 390, 1024, 1074 (sidebar abierto) y 1440.
- Conservar la selección de fila (`isSelected` / `ink-table-row--active`) y el panel de acciones del registro seleccionado.

**Decisión pendiente (por defecto en este plan):** después de emitir se mantiene el salto a "Emitidas SUNAT" (comportamiento actual) porque, corregida la tabla, el salto deja de romper el layout; el mensaje de éxito actual no cambia.

## 3. Pruebas y aceptación

- E2E nuevo (`frontend/e2e/quote-history-layout.spec.js`, con el harness de rutas simuladas que ya usan otras specs): a 320, 390, 768, 1024, 1074 con sidebar, 1440 y 1920:
  - ningún hijo de celda sobresale de su `td` (> 1 px) en historial ni en Emitidas SUNAT;
  - `document.documentElement.scrollWidth <= innerWidth`;
  - el botón principal y ⋯ están dentro de su celda/tarjeta y en la misma fila;
  - en 390×844 caben ≥ 4 tarjetas en la primera pantalla de la lista;
  - nombres de 90+ caracteres no superan 2 líneas;
  - una cotización con saldo ≠ total muestra "Saldo"; con saldo = total no.
- Mantener verdes `dialog-system.spec.js`, `fiscal-issue-date.spec.js`, `fiscal-delivery.spec.js`, `uniform-pagination.spec.js` y el resto de la suite.
- Unitarias de frontend, lint, build y presupuesto de bundle.
- Capturas antes/después a 390, 1074 y 1440 adjuntas al PR.
- Modo oscuro revisado (las reglas `.dark` / `[data-theme='dark']` existentes deben seguir aplicando).

## 4. Fuera de alcance
- Cambios de API, backend o datos; filtros y tarjetas resumen superiores; otras tablas (facturas, boletas, guías, notas) salvo que compartan una regla que haya que mover.

## 5. Ajustes tras la revisión de planificación (Neon High, 2026-12-19) — prevalecen sobre lo anterior

P0 (obligatorios):
1. **Botón principal con comprobante vinculado = `Ver`** (no `PDF`): `handleOpenPdf(item)` descarga el PDF de la *cotización*, no del comprobante, y junto al folio fiscal confundiría. Sin comprobante → `Emitir`. El menú ⋯ incluye "Ver detalle" como primer ítem, "PDF de la cotización" y, si hay comprobante vinculado, "PDF del comprobante" (`/cotizaciones/${linked_fiscal_document_id}/pdf/download`, mismo flujo que `FiscalDocumentActions`/`DocumentDownloadActions`, solo si hay artefacto disponible; si no, omitirlo).
2. **Línea "Saldo" solo en pagos parciales:** `saldo_pendiente > 0 && saldo_pendiente < total_venta`. Pagada (saldo 0) → sin línea.
3. **Incluir explícitamente estos bloques de `globals.css`:**
   - ~546-573 `@media (max-width: 768px) .ink-table` (tr/td a block + `::before attr(data-label)`): neutralizarlo para `.cotizaciones-history-table` y `.fiscal-records-table` o las container queries competirán.
   - ~20063-20081 `@media (max-width: 900px)` que alterna `.history-actions-desktop`/`.history-actions-mobile`: eliminar junto con el segundo `<ActionMenu>` duplicado del JSX (~2848-2909). Un solo juego de acciones.
   - ~19613-19809 modo móvil de `.fiscal-records-table` por `:nth-child(1..10)`: reemplazar por clases semánticas + container query.
   - **No tocar** `.history-action-button` ni `.row-action-icon` (~19915-19986): son compartidos.
   - Borrar código muerto `tr:has(...[open])` / `<details>` (cotizacionesHistory.css 6-9, globals ~19988-20037): `ActionMenu` usa `createPortal` + `position: fixed`.
4. **No poner `aria-label="Ver detalle de cotizacion"` sobre el enlace del número:** el enlace conserva su nombre visible (`COT-000685`). Mantener `Más acciones de COT-xxxxxx` y `Emitir factura o boleta desde esta cotizacion`.

P1:
5. **Pago con color semántico propio** (Por cobrar/Parcial/Vencido con contraste visible; Pagado discreto), para que una factura Aceptada pero impaga no parezca resuelta. Comprobante vinculado `anulada` → se trata como "Sin comprobante" (regla actual `hasLinked`), no como "Anulado".
6. **Anchos:** fijos/`clamp` para Cotización, Total y Acciones; Cliente `width: auto` (patrón `.ink-note-table`, globals ~5690-5708). Container queries como `.ink-note-table` / `@container fiscal-documents`. Emitidas SUNAT con umbral más holgado (~860 px) y el ajuste estrecho de 320/360 px aplicado a `.fiscal-records-table .fiscal-actions` sin romper `uniform-pagination.spec.js`. Emitidas SUNAT reutiliza `<FiscalDocumentActions>`.
7. **Modo oscuro:** las píldoras/estados/footer nuevos usan tokens (`--color-surface*`, `--color-success-bg`, `--color-warning-bg`, `--color-error-bg` o los existentes equivalentes); hoy tienen colores claros fijos sin override.
8. El número `COT-xxxxxx` debe verse clicable (color de enlace, subrayado en hover, foco visible, área táctil ≥ 44 px en móvil). Trade-off aceptado: PDF de una cotización sin emitir pasa a 2 clics (⋯ → PDF).
9. Tras emitir desde el historial se mantiene el salto a Emitidas SUNAT, pero **limpiando los filtros de esa vista** (y preseleccionando el comprobante nuevo si la respuesta trae su id) para que no parezca desaparecido.
10. Base gravada e IGV no dependen de `title`: el desglose queda en el detalle y el PDF.

P2:
11. `ActionMenu`: si el disparador es solo ícono, renderizar `{triggerLabel && <span>…</span>}` manteniendo el default `'Más'`.
12. Mantener `onClick={(e) => e.stopPropagation()}` en `.fiscal-record-actions`.
13. Criterios de aceptación adicionales:
    - Tarjeta móvil ≤ 160 px de alto con gap ≤ 12 px (≥ 4 tarjetas completas en 844 px de alto al desplazarse a la lista).
    - `ActionMenu` abierto a 320 y 390 px queda dentro del viewport y cierra con Escape.
    - Emitidas SUNAT a 320, 390, 1074 (sidebar) y 1440 con PDF listo (Ver+PDF+Más), sin PDF (Más) y con `fiscal-tracking-badge`; selección de fila con clic y Enter/Espacio sin perderla al abrir Más o un modal (locators acotados a `tbody`).
    - Datos borde: USD, pagada (sin "Saldo"), parcial (con "Saldo"), razón social de 90+ caracteres con y sin espacios, comprobante vinculado Aceptado/Pendiente/Rechazado.
    - Capturas en modo oscuro a 390 y 1074 px.
