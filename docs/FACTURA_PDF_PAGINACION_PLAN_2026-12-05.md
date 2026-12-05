# Plan: paginación por altura del PDF de factura / boleta / notas / cotización

Fecha: 2026-12-05 · Base: `main` @ `26b7436`
Archivo principal: `backend/services/pdf_generator.py` (builder vivo `_build_modern_pdf_buffer`, ~2010-2945)
Evidencia: revisión DeepSeek Flash en `C:\Users\HP\AppData\Local\Temp\inkora_fact_review\INFORME_REVISION_PDF_FACTURA.md` (PDF/PNG reproducibles).

## Problema (confirmado)

La tabla de ítems es una sola `Table` envuelta en `_AutoRoundedContainerBox` (622-664), que no implementa `split()`. Resultado "todo o nada":

| Ítems (desc. 2 líneas) | Hoy |
|---|---|
| 10 | QR solo en p2 |
| 15-17 | totales + monto + QR solos en p2 |
| 18-24 | p1 vacía (solo cabecera/cliente), QR en p3 |
| ≥25 | `LayoutError`, no se genera PDF |

Igual en boleta, NC/ND y cotización (mismo builder). Sin cabecera de continuación ni "Página X de Y". Ruta XML de producción: `LayoutError` a 40 ítems.

## Objetivo / no-objetivos

- Objetivo: nunca `LayoutError`; p1 nunca vacía de ítems cuando caben ≥1; totales + monto en letras + pie/QR siempre juntos en la última página; cabecera de continuación y "Página X de Y" en documentos multipágina.
- Diseño visual de una página **idéntico** (estilos, colores, medidas, orden). Un documento que hoy cabe en 1 página sigue en 1 página.
- **Fuera de alcance** (PR aparte, Fase futura): imprimir cuotas/forma de pago, detracción, observaciones y hash legible en factura/boleta. Limpieza de código muerto (`create_pdf_buffer` 1644-2008, `_build_quote_pdf_buffer` 1333-1641, `client_card`/`detail_table` duplicados) solo si es trivial y no cambia salida; si no, otro PR.
- Incluido (una línea): `_build_logo_block` (1296) deja de hacer `fallback_name.replace(" Y ", "<br/>")`, que hace desaparecer la "Y" del nombre (ej. "PAPELERIA Y GRAFICA" → "PAPELERIA / GRAFICA"). Ajustar con la misma solución que usó la guía en `feat/gre-pdf-redesign` (nombre completo, el Paragraph envuelve solo).

## Diseño

### 1. Plantilla
Mantener `SimpleDocTemplate` (el test `test_pdf_generator.py:561-566` parchea `pdf_generator.SimpleDocTemplate`). Usar `onFirstPage`/`onLaterPages` + `canvasmaker=_NumberedCanvas`.

### 2. Medición
- Extraer `_build_detail_rows(...)` y `_build_detail_table(rows, col_widths, ...)` (mismos estilos que 2549-2603). Los `colWidths` se calculan **una vez con todas las líneas** (`_build_quote_detail_col_widths`) y se reutilizan en todos los chunks para que las columnas no "bailen" entre páginas.
- Altura de cada fila: envolver una tabla `[header, fila]` con el mismo estilo y restar la altura del header (o usar `Table._rowHeights` tras `wrap`). Incluye el padding vertical real.
- `frame_h` = altura útil real del frame (A4 − márgenes − 2×6pt de padding del Frame). Medir los flowables con `wrap(ancho_total, frame_h)`.
- `tail_h` = gap + totals_row + gap + total_bar + gap + footer_block (pie de comprobante) — medido.
- `first_cap` = frame_h − header_container − gap − client_card − gap − table_header − safety (2pt) − borde del contenedor.
- `later_cap` = frame_h − reserva de cabecera de continuación − table_header − safety.

### 3. Algoritmo (greedy + reserva del tail)
1. Empaquetar hacia adelante en chunks: p1 con `first_cap`, las siguientes con `later_cap`.
2. Si `sum(último chunk) + tail_h > cap(última página)`: mover filas del final del último chunk a un chunk nuevo hasta que quepan, **dejando al menos 1 fila con el tail** (nunca una página de "solo totales/QR"). Si ni 1 fila + tail cabe en una página de continuación (tail gigante; no debería pasar), el tail va solo en su página con cabecera de continuación.
3. Fila patológica (una sola fila más alta que `later_cap`, p. ej. descripción de 40 líneas): envolver la descripción en `KeepInFrame(mode="shrink")` con alto máx = `later_cap − header − margen`, y fuente mínima legible; si aun así no cabe, truncar con "…". Nunca dejar salir `LayoutError`. Si la 1ª fila no cabe en `first_cap` pero sí en `later_cap`, se permite que la tabla empiece en p2 **solo** en ese caso (p1 con cabecera/cliente), documentado en test.
4. Cada chunk → su propia `Table(repeatRows=1)` con header → envuelta en `_AutoRoundedContainerBox` (sin tocar la clase; la guía la usa). `PageBreak()` entre chunks.
5. Orden: header_container, gap, client_card, gap, chunk1, [PageBreak, Spacer(reserva cont.), chunk2]…, gap, totals_row, gap, total_bar, gap, footer_block.

### 4. Cabecera de continuación (páginas 2+)
Dibujada en `onLaterPages` (no flowable), dentro de la reserva superior del frame: nombre comercial + RUC a la izquierda; tipo de comprobante + serie-número a la derecha (ej. "FACTURA ELECTRÓNICA F001-000123"), línea fina `color_borde` debajo. Altura fija (~34pt) reservada con un `Spacer` al inicio de cada página ≥2 (o reduciendo `later_cap`). Cotización: "COTIZACIÓN N° …".

### 5. "Página X de Y"
`_NumberedCanvas` (adaptar el de `guide_pdf_service.py` en la rama `feat/gre-pdf-redesign`, ~386-405; no importar de la guía para no acoplar; si se prefiere compartir, moverlo a un helper en `pdf_generator.py` y que la guía lo importe — decidir por menor diff). Solo se dibuja cuando total de páginas > 1, en el margen inferior derecho, fuente 7pt gris, sin invadir el pie (el pie del comprobante va como flowable, con `bottomMargin` actual de 0.5cm: dibujar a ~0.25cm del borde o reservar).

### 6. Pie de cotización
Hoy `_should_pin_footer_to_page_bottom` ancla el pie al fondo de p1 vía `onFirstPage` cuando todo cabe en 1 página. Mantener ese comportamiento solo para el caso 1 página (test 960-1022). En multipágina el pie va como parte del tail en la última página (no anclado). `_resolve_footer_spacer_height` se conserva para el caso 1 página.

### 7. Notas de crédito / débito
Mismo builder (`is_comprobante=True`); validar títulos 07/08 en la cabecera de continuación.

## Tests (backend/test_pdf_generator.py o archivo nuevo `test_pdf_pagination.py`)
PyMuPDF ya está pineado en `requirements-test.txt` de la rama de la guía (`PyMuPDF==1.26.7`); aquí agregarlo igual (misma versión) para que ambas ramas no conflicten en contenido.

1. Matriz factura 1/10/15/17/18/20/24/25/40/80 ítems (desc. 2 líneas): sin excepción; cada código de ítem aparece exactamente una vez y en orden; "OP. GRAVADAS", "SON:" y el texto del pie/QR en la **última** página; ninguna página sin ítems salvo que sea la única; p1 contiene ≥1 ítem.
2. Descripciones 3-6 líneas: 5 y 15 ítems; todas las líneas presentes.
3. Una descripción de 40 líneas: genera PDF, sin `LayoutError`.
4. Cabecera de tabla en cada página con ítems; cabecera de continuación (RUC + serie-número) en p≥2; "Página i de N" en cada página cuando N>1 y ausente cuando N=1.
5. Boleta 40, NC 25, ND 25, cotización 10/15/20/25: mismas invariantes.
6. Ruta XML (`sunat_xml_content`) 40 ítems: sin error.
7. Regresión 1 página: factura 1 ítem y cotización 3 ítems siguen en 1 página (test existente 960-1022 intacto).
8. Rendimiento: 80 ítems < 3 s.
9. Logo fallback: nombre con " Y " conserva la "Y".
Actualizar conscientemente (no borrar sin reemplazo) los tests de helpers 391-416, 459-468, 1149-1168 si cambian. Correr también `test_guide_pdf_service.py` y `test_fiscal_pdf_delivery*.py`.

## Entrega
Rama `fix/factura-pdf-paginacion` desde `main`. Commits pequeños: (1) tests de reproducción, (2) paginador + reserva tail, (3) continuación + numeración, (4) logo "Y". Sin push ni PR hasta confirmación del usuario. Generar PDFs/PNG de muestra (10, 18, 25, 40, 80 ítems; boleta 40; cotización 20; desc. 40 líneas) en una carpeta temporal para revisión visual.

---

## Acuerdo final (Claude + Gemini Neon) — PREVALECE sobre lo anterior

1. **Plantilla y márgenes:** `SimpleDocTemplate` + `canvasmaker=_NumberedCanvas` (definido en `pdf_generator.py`, sin importar de la guía). Primero se decide si todo cabe en **1 página** con `bottomMargin=0.5cm` y `frame_h = A4[1] - topMargin - bottomMargin - 12` (padding del Frame). Si cabe → salida idéntica a la actual, sin numeración. Si es multipágina → `doc.bottomMargin = 0.85cm` + `doc._calc()`, recalcular capacidades con ese `frame_h`, y dibujar "Página i de N" a `y = 0.45cm`, alineado al borde derecho real del contenido (`margin_lr + 6 + ancho_total` o lo que dé la medición exacta), fuente 7pt gris.
2. **Cabecera de continuación = Flowable**, no `onLaterPages`: `_build_continuation_header(...)` (Table compacta ancho `ancho_total`: razón social escapada + RUC a la izquierda; tipo + serie-número y "CONTINUACIÓN" a la derecha; línea inferior `color_borde`). Altura medida dinámicamente (tolera razón social de 2 líneas). Se inserta tras **cada** `PageBreak()` (también cuando el tail va solo), seguida de `Spacer(1, cont_gap)`.
3. **Medición:** `detail_col_widths` una vez con todas las líneas. Alturas con UNA `Table([header, *all_rows])` con estilo real, `wrap(ancho_total, 100_000)`, leer `_rowHeights` (header = [0], filas = [1:]); construir celdas frescas por chunk. `first_cap = frame_h − header_container − gap − client_card − gap − table_header − safety`; `later_cap = frame_h − cont_header − cont_gap − table_header − safety`; `safety = 5pt`. Flowables no-Table de ancho libre se miden con `ancho_total − 12` o se envuelven en `Table(colWidths=[ancho_total])`.
4. **Algoritmo:**
   - 0 ítems → `chunks=[[]]`, sin reserva de filas, sin `IndexError`.
   - Greedy con `first_cap` / `later_cap`. Si `h(fila0) > first_cap` y `<= later_cap`: la tabla empieza en p2 y p1 lleva el aviso "El detalle de ítems continúa en la página siguiente."
   - Reserva del tail: si `sum(chunks[-1]) + tail_h > cap(última)`: si `len(chunks[-1]) > 1` y `h(última fila) + tail_h <= later_cap` → `moved = chunks[-1].pop(); chunks.append([moved])`. Si no (chunk de 1 fila o ni 1 fila + tail cabe) → tail en página nueva con `PageBreak` + cabecera de continuación.
5. **Fila patológica** (fila > `later_cap`): `max_desc_h = later_cap − 2*detail_vertical_padding − safety`. Bajar fontSize/leading por escalones hasta piso 6.2pt; si aún excede, truncar por líneas/palabras respetando `<br/>` (nunca partir etiquetas ni entidades) con "…" + `logger.warning`; red final `KeepInFrame(..., mode="truncate")`. Nunca `LayoutError`.
6. **Cotización:** `_should_pin_footer_to_page_bottom` solo se evalúa si es 1 página y con `usable_height = frame_h` (corrige el bug latente de no descontar los 12pt). Multipágina → `footer_pinned=False`, el pie viaja en el tail de la última página con `Spacer(1, section_gap)`.
7. **Limpieza acotada en este PR:** eliminar el bloque muerto `detail_rows`/`detail_table` 2497-2547 (y `strip`/`client_card` sobrescritos 2324-2382 si se confirma que no cambian salida). Fix logo: nombre completo con `_html_escape`, sin `.replace(" Y ", "<br/>")`. Funciones legacy (1333-2008) → otro PR.
8. **Tests adicionales:** 0 ítems; 1 ítem de 12 líneas (tail en p2 con cabecera de continuación) y de 20 líneas (aviso en p1, ítem íntegro en p2); razón social larga + monto en letras de 2 líneas; cotización multipágina con pie solo en la última página; aserciones geométricas PyMuPDF (cabecera de continuación arriba de la tabla sin solape; "Página i de N" debajo del último bloque y ≥0.35cm del borde inferior); descripción de 40 líneas con `<br/>` y `&`.


## Decisiones y limitaciones de revisión (5 de diciembre de 2026)

- Se llenan las páginas y se traslada únicamente la última fila cuando hace falta espacio para el resumen. Un ítem de 12 líneas puede ocupar la primera página y dejar el resumen solo en la segunda, con cabecera de continuación; se acepta para mantener el ítem en la primera página.
- Limitación conocida: una ficha de cliente extremadamente grande puede dividirse automáticamente sin cabecera de continuación. Su corrección queda fuera de este trabajo.
- El indicador de truncado de descripciones usa tres puntos ASCII. La razón social de continuación se limita a dos líneas.
