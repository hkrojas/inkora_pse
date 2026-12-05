# Plan: rediseño y corrección del PDF de la GRE (09/31)

Fecha: 2026-12-04 · Archivo principal: `backend/services/guide_pdf_service.py` · Tests: `backend/test_guide_pdf_service.py`
Origen: revisión de diseño (DeepSeek Flash) + pedido del usuario de distribuir los datos en dos columnas.
Muestras actuales: `C:\Users\HP\AppData\Local\Temp\inkora_gre_review\` (scripts `make_*.py` reutilizables).

## Objetivo

1. Que el PDF **siempre se genere** y que el QR quede en la primera hoja, aunque las descripciones sean largas.
2. Que la representación impresa **refleje exactamente lo que declara el XML** (sin omitir ni inventar datos).
3. Que los datos ocupen **menos altura**: tarjetas en dos columnas, mejor uso del A4.
4. Pulido visual menor sin romper la coherencia con factura/boleta (`pdf_generator.py`).

Fuera de alcance: cambiar el XML/payload, cambiar `pdf_generator.py` de factura/boleta (salvo agregar un helper reutilizable si hace falta, sin cambiar su comportamiento), cambiar tipografía a otra familia.

## Fuente de verdad para la fase fiscal

La condición de qué se imprime debe replicar `_base_payload_gre` en `backend/services/facturacion_service.py` (~1840–1975). Recomendación: extraer en `guide_pdf_service.py` pequeños predicados puros (p. ej. `_declares_vehicle_and_driver(guide)`, `_related_documents(guide)`) con tests que fijen la tabla de verdad, en vez de duplicar condiciones inline.

Tabla de verdad vehículo/conductor (según payload):

| Caso | Transportista | Vehículo | Conductor |
|---|---|---|---|
| 31 | tenant (emisor) + MTC | placa, circulación, codEmisor, nroAutorizacion | sí |
| 09 privado (`02`) sin M1/L | — | placa (+opc.) | sí |
| 09 privado M1/L | — | solo placa | no |
| 09 público sin M1/L, `registrar_vehiculo_transportista=False` | RUC/razón/MTC | **no** | **no** |
| 09 público sin M1/L, `registrar_vehiculo_transportista=True` | RUC/razón/MTC | sí | sí |
| 09 público M1/L | — | solo placa | no |

Documentos relacionados (según payload):
- 09: factura/boleta **solo si** `guide.fiscal_document_id` y la cotización tiene serie/correlativo; etiqueta por `tipo_comprobante` (01 Factura, 03 Boleta). Si no, no imprimir “Referencia de bienes no consignada” como si fuera documento relacionado → ver decisión D3.
- 31: GRE remitente (`external_gre_reference`, tipo 09, con RUC emisor). No mostrar factura/boleta.
- Traslado interno (motivo 04): mantener “Transferencia interna”.

## Fase 1 — Fidelidad fiscal (bajo riesgo, sin tocar paginación)

1. **GRE 31: remitente y pagador.** Nueva tarjeta/bloque “REMITENTE” con tipo doc + número + razón social (`remitente_*`). Fila “Pagador del flete”: `Remitente` o `Tercero` + doc/razón (`pagador_*`).
2. **Documentos relacionados** según tabla anterior (09 vs 31).
3. **Vehículo/conductor** según tabla de verdad. En 09 público sin registro: no mostrar vehículo/conductor; el escenario ya dice “requiere GRE transportista 31”.
4. **Campos XML faltantes** cuando existan: `sustento_peso`, `ind_transbordo`, `vehiculo_cod_emisor`, `vehiculo_nro_autorizacion`.
5. **Estado sin CDR:** si `estado == "emitida"` pero no hay CDR aceptado, la etiqueta del pie debe ser “EMITIDA — SIN EVIDENCIA CDR” (no “ACEPTADA POR SUNAT”). No tocar `_STATUS_META` (test línea ~138).
6. **RUC del pie** = RUC firmado del XML (`fiscal_identity["issuer_ruc"]`), con fallback al tenant.
7. **Legibilidad de códigos:** tipo de documento con etiqueta (`RUC 2060…`, `DNI 7275…`; reutilizar `pdf_generator.obtener_etiqueta_tipo_doc`), unidad visible (`pdf_generator._display_unit_code`: NIU→UND), peso “1 kg” / unidad legible, código local por defecto `0000` cuando es `None` (como el XML).

Tests nuevos fase 1: tabla de verdad vehículo/conductor; 31 imprime remitente/pagador y GRE relacionada y no factura; 09 sin `fiscal_document_id` no imprime factura; emitida sin CDR no dice “ACEPTADA POR SUNAT”; RUC del pie desde XML.

## Fase 2 — Distribución en dos columnas + paginación por altura

### 2a. Distribución (pedido del usuario)

- Helper nuevo `_kv_grid(pairs, width, ...)`: grilla de 4 columnas (etiqueta/valor/etiqueta/valor ≈ 18/32/18/32) para pares cortos; filas de ancho completo (`SPAN`) para valores largos (razón social, direcciones, observaciones).
- Tarjetas lado a lado con un helper `_side_by_side(left_card, right_card, ratio)`:
  - Fila 1: **Destinatario** (≈54 %) | **Traslado** (≈46 %). En 31, la fila 1 es **Remitente | Destinatario** y Traslado pasa a grilla full-width.
  - **Ruta** full-width: Partida y Llegada, cada una “código local · ubigeo · dirección”.
  - **Transporte**: Transportista (full-width si aplica) + **Vehículo | Conductor** lado a lado. Omitir la tarjeta si no hay filas.
- “BIENES A TRASLADAR” con el mismo encabezado de tarjeta que las demás.
- **Observaciones** salen de “Traslado” a un bloque full-width después de Bienes (conservar la llamada `_label_value("Observaciones", …)` o actualizar el test que la busca).
- Las dos tarjetas de una fila deben tener la misma altura (rellenar la más corta) para que los bordes redondeados queden alineados.
- Restricción de test: el resumen de fechas debe seguir siendo `elements[2]` (test ~145) o actualizar ese test.

### 2b. Paginación por altura real

- Reemplazar el conteo fijo (5 con QR / 8 sin QR / 10 continuación) por medición: `Table.wrap(width, H)` de cada fila de bienes con el ancho real de Descripción.
- Primera página: capacidad = alto disponible − alto de metadatos − alto del pie (con QR si aplica). Continuaciones: alto disponible − cabecera de continuación − pie compacto.
- La tabla de bienes debe poder partirse: o bien la paginación garantiza que cada chunk cabe (y una fila individual más alta que una página se trunca/achica con `KeepInFrame(mode="shrink")` como último recurso), o bien se usa un contenedor redondeado splittable. **Nunca** `LayoutError`.
- **QR en la primera hoja siempre** (invariante existente). Pie fijo al fondo de la página 1: decidir entre (a) flowable con `Spacer` calculado o (b) dibujo en canvas (`onFirstPage`). Ver decisión D1.
- “Página X de Y” en el número de página.
- Mantener `_paginate_item_rows` como función pura (ahora por alturas) para poder testearla sin ReportLab completo.

Tests fase 2: reescribir los tests de chunks exactos (~239, ~261, ~374) como invariantes: todos los ítems una vez y en orden; ninguna página desborda (build real sin excepción); QR en la página 1 si aceptada; regresión con 5×~700 caracteres y 10×4 párrafos (hoy `LayoutError`); 1 ítem largo no deja página 1 vacía; 75 ítems generan menos páginas que hoy.

## Fase 3 — Pulido visual

- Título del recuadro: 09 y 31 con el mismo tamaño (≈11.2/13.4) en 2 líneas; si “TRANSPORTISTA” no cabe, título “GUÍA DE REMISIÓN ELECTRÓNICA” + subtítulo “REMITENTE/TRANSPORTISTA” en el pie del recuadro. Test ~173 solo cuenta 2 líneas.
- Franja de fechas con `primary` del tenant (quitar `#1747C8`).
- Colores semánticos del estado: pendiente ámbar `#B45309`, aceptada verde `#15803D`, rechazada rojo `#B91C1C`, cancelada gris `#475569`.
- Contraste: si `primary` es claro (luminancia > ~0.6), texto oscuro en bandas/cabecera de tabla.
- Márgenes: arriba/abajo 0.6 cm; número de página a 0.5 cm, 7.5 pt `#475569`.
- Marca de agua alpha 0.07.
- Pie: añadir `www.sunat.gob.pe`; metadatos PDF (`author`, `subject`, `creator`).
- Tabla de bienes: anchos N° 5 / Cant. 9 / Unidad 8 / Código 14 / Descripción 64 %.
- Logo fallback: no repetir el nombre dos veces cuando no hay logo (ver D4).

## Decisiones abiertas

- **D1 – Pie con QR:** flowable con espaciador calculado (testeable en `elements`, test ~261 sigue casi igual) vs canvas (`onFirstPage`, más simple de fijar al fondo pero el test debe cambiar). Propuesta: flowable + `Spacer` calculado; el pie queda al fondo de la página 1 y antes del primer `PageBreak`.
- **D2 – Orden de implementación:** fase 1 y 2 en paralelo tocan el mismo archivo. Propuesta: **un solo implementador secuencial** (F1 → F2 → F3) en una rama, con commits por fase; revisión por otro modelo al final de cada fase.
- **D3 – 09 sin documento relacionado:** omitir la fila vs mostrar “Sin documento relacionado”. Propuesta: omitir.
- **D4 – Logo fallback:** monograma vs mostrar el nombre solo en la columna central y dejar el logo vacío. Propuesta: mostrar el nombre en la columna del logo y en la central solo RUC/dirección/contacto.

## Acuerdo final (Claude + Gemini Neon, 2026-12-04) — PREVALECE sobre lo anterior

Verificado contra `gre_ubl_service.py` y `facturacion_service.py`. Donde contradiga secciones previas, manda esto.

**Fase 1 (fidelidad fiscal) — añadidos/correcciones:**
- GRE 31: transportista = emisor (RUC/razón de `fiscal_identity` o tenant) + `transportista_nro_mtc`; ignorar `guide.transportista_ruc/razon_social`. **Omitir Motivo y Modalidad** (no van al XML de 31; ver `gre_ubl_service.py` `if tipo == "09"`). GRE relacionada **solo** desde `external_gre_reference` (serie-número + RUC emisor); migrar el test que usa `related_guide`.
- GRE 09: **nunca** imprimir `external_gre_reference` ni `related_guide` como “GRE remitente relacionada” (en 09 es la 31 del transportista registrada después y no está en el XML). Factura/boleta solo con `fiscal_document_id` + serie/correlativo; si no hay, omitir la fila (D3).
- Código local: partida → `"0000"` por defecto; llegada → `"0000"` solo si `motivo == "04"` o RUC destinatario == RUC emisor; si no, omitir.
- `vehiculo_cod_emisor` solo junto a `vehiculo_nro_autorizacion`. `ind_transbordo` solo si `True`. `sustento_peso`, contenedor y puerto se pueden mostrar si existen (dato operativo, no “campo XML”).
- 09 público: “Entrega al transportista” = `fecha_entrega_transportista or fecha_traslado`, siempre (también M1/L).
- `_recipient()` debe resolver `destinatario_tipo_doc` (replicar `_resolve_guide_recipient` de `facturacion_service.py`) para mostrar `RUC …`/`DNI …`.
- Código de producto vacío → `ITEM-001` (índice), como el payload.
- Motivos: etiquetas del catálogo 20 SUNAT (01, 02, 04, 08, 09, 13, 14, …) en vez de códigos crudos.
- `\n` → `<br/>` en descripciones y observaciones (medir y renderizar igual).
- Actualizar fixtures existentes (`_guide()`, test M1/L, test 31) a lo que exige el payload.

**Fase 2 (layout + paginación):**
- **D1 cambia:** `BaseDocTemplate` con `PageTemplate("first")` (frame que termina encima del pie; el pie con QR se dibuja en `onPage` fijo al fondo) y `PageTemplate("later")` (frame a altura completa). Frames con `padding=0`. Patrón similar a `pdf_generator.py` ~2910–2929.
- `NumberedCanvas` para “Página X de Y” (compatible con los tests que usan `FakeDocument`).
- Paginación *greedy* por altura medida, colchón ~4 pt, sin balanceo de continuaciones. Reservar altura del aviso “Continúa…” en página 1 cuando haya más páginas. Fila individual más alta que el espacio disponible → `KeepInFrame(mode="shrink")` (o partir descripción) — nunca `LayoutError`, nunca página 1 sin bienes.
- Observaciones: bloque full-width **al final de la última página** tras el último chunk, con su altura reservada.
- Dos columnas: padding interno de tarjeta 8 pt; razón social en negrita como primera línea a todo el ancho de su media tarjeta (sin prefijo); **no duplicar `llegada_direccion`** en Destinatario (solo en Ruta; mantener el valor de `_recipient()[2]` por el test); `SPAN` también para Motivo largo, Escenario, Sustento de peso y Pagador tercero. Transporte = **una sola tarjeta** con Transportista arriba y Vehículo | Conductor con divisor interno, colapsando si no hay conductor (M1/L). Al igualar alturas de tarjetas vecinas, alineación superior (no usar el centrado de `_AutoRoundedContainerBox`; rellenar con fila vacía o contenedor top-aligned).
- 31: fila superior Remitente | Destinatario (razón social + doc).

**Fase 3:** como arriba, más: fallback sin logo construido en `guide_pdf_service.py` **sin** `.replace(" Y ", "<br/>")` (hoy borra la “Y” de la razón social); nombre solo en la columna del logo cuando no hay imagen. Contraste por luminancia también para texto `primary` sobre fondo claro. Si el subtítulo REMITENTE/TRANSPORTISTA va al pie del recuadro, verificar que quepa sin tocar `pdf_generator.py`.

**D2:** un solo implementador secuencial F1 → F2 → F3, un commit por fase, revisión por otro modelo al final. **D3:** omitir. **D4:** según Fase 3.

## Verificación

- `pytest backend/test_guide_pdf_service.py` + tests de servicios GRE relacionados.
- Regenerar las muestras (01–10, más casos largos) y comparar PNG antes/después; adjuntar rutas.
- Comprobar visualmente: 09 privado, 09 público con/sin registro, M1/L, 31 con remitente/pagador tercero, traslado interno, 25 y 75 ítems, descripciones largas, pendiente/rechazada/emitida sin CDR.
