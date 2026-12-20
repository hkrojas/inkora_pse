# Historial de cotizaciones y Emitidas SUNAT

Capturas locales con rutas API simuladas y datos sintéticos. Los dos temas usan los mismos registros: USD, pago total y parcial, nombres de más de 90 caracteres con y sin espacios, comprobantes vinculados aceptados/pendientes/rechazados y comprobante anulado. Emitidas incluye PDF disponible, PDF no disponible y seguimiento fiscal activo.

| Vista | Ancho | Tema | Antes | Después |
|---|---:|---|---|---|
| Historial | 390 | Claro | [PNG](before/history-390-light.png) | [PNG](after/history-390-light.png) |
| Historial | 390 | Oscuro | [PNG](before/history-390-dark.png) | [PNG](after/history-390-dark.png) |
| Historial | 1074 | Claro | [PNG](before/history-1074-light.png) | [PNG](after/history-1074-light.png) |
| Historial | 1074 | Oscuro | [PNG](before/history-1074-dark.png) | [PNG](after/history-1074-dark.png) |
| Historial | 1440 | Claro | [PNG](before/history-1440-light.png) | [PNG](after/history-1440-light.png) |
| Historial | 1440 | Oscuro | [PNG](before/history-1440-dark.png) | [PNG](after/history-1440-dark.png) |
| Emitidas SUNAT | 390 | Claro | [PNG](before/fiscal-390-light.png) | [PNG](after/fiscal-390-light.png) |
| Emitidas SUNAT | 390 | Oscuro | [PNG](before/fiscal-390-dark.png) | [PNG](after/fiscal-390-dark.png) |
| Emitidas SUNAT | 1074 | Claro | [PNG](before/fiscal-1074-light.png) | [PNG](after/fiscal-1074-light.png) |
| Emitidas SUNAT | 1074 | Oscuro | [PNG](before/fiscal-1074-dark.png) | [PNG](after/fiscal-1074-dark.png) |
| Emitidas SUNAT | 1440 | Claro | [PNG](before/fiscal-1440-light.png) | [PNG](after/fiscal-1440-light.png) |
| Emitidas SUNAT | 1440 | Oscuro | [PNG](before/fiscal-1440-dark.png) | [PNG](after/fiscal-1440-dark.png) |

A 1074 px el sidebar permanece abierto. La prueba `frontend/e2e/quote-history-layout.spec.js` verifica además 320, 768, 1024 y 1920 px, contención de todos los descendientes de cada celda, altura máxima de 160 px, cuatro tarjetas completas tras desplazarse a la lista y cierre/posición de los menús.

Para regenerar las capturas posteriores:

```powershell
$env:QUOTE_LAYOUT_CAPTURE = 'after'
python scripts/run_e2e_local.py --spec frontend/e2e/quote-history-layout.spec.js
Remove-Item Env:QUOTE_LAYOUT_CAPTURE
```

Las capturas anteriores se tomaron sobre la implementación previa al rediseño con el mismo harness y `QUOTE_LAYOUT_CAPTURE=before`. Esa variable únicamente omite las aserciones del diseño nuevo durante una captura de referencia.

Sin la variable, la prueba guarda y adjunta las capturas en el directorio de resultados de Playwright sin modificar estos archivos versionados.
