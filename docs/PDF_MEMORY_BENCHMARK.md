# Medición local de imágenes PDF

Medición del 29/11/2026, Python 3.11.15, Windows, Pillow 11.3.0,
ReportLab 4.4.3, psutil 7.2.2. Base: `612680b8622ea36645747ed735cb509b3152a7d5`.
Se ejecutó el mismo script antes de modificar el runtime y después de la reducción.

```powershell
python scripts/measure_pdf_memory.py --count 30
python scripts/measure_pdf_memory.py --count 30 --sample-dir tmp/pdfs/memory-after
```

Cada lote genera 30 PDFs secuencialmente en un proceso nuevo. El tenant sintético
tiene un logo RGBA de 3024×1512 con textura reproducible y un QR RGBA de 720×720,
generados en memoria. Las descargas se simulan: no se conecta a red ni a bases de
datos ni usa credenciales reales. Cotización incluye logo y QR de cobro; factura
incluye logo y QR fiscal generado, según el comportamiento existente del producto.
No se conservan todos los PDFs en memoria; solo sus tamaños. La primera carga
de imágenes entra en la medición. RSS se muestrea cada 5 ms y se recoge GC al
principio y al final. La preparación de las imágenes ocurre antes del RSS inicial.

| Versión | Documento | N | PDF medio (bytes) | RSS inicial (MiB) | RSS final (MiB) | Pico RSS (MiB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Antes | Cotización | 30 | 801602 | 127.47 | 127.42 | 256.40 |
| Después | Cotización | 30 | 335871 | 125.93 | 128.70 | 164.06 |
| Antes | Factura | 30 | 791791 | 126.48 | 126.08 | 195.66 |
| Después | Factura | 30 | 324326 | 126.23 | 126.34 | 164.04 |

El PDF medio baja 58.1% en cotización y 59.0% en factura; el pico RSS observado
baja 36.0% y 16.2%, respectivamente. El RSS final es parecido: este ensayo corto
no demuestra una disminución de la retención durante semanas ni predice el costo
de Railway. El muestreo puede omitir picos inferiores a 5 ms y el allocator depende
del sistema operativo. La textura sintética no reproduce el contenido de un logo real.
La importación diferida de openpyxl se valida aparte; este script no importa la API
completa y no mide ese ahorro de arranque.

El script vive en `scripts/`, fuera de la lista positiva de `release_guard`; no se
incluye en el runtime ni añade dependencias al lock. `psutil` y el renderizador
PyMuPDF se usaron únicamente como herramientas locales. Los dos PDFs sintéticos
se renderizaron y revisaron: logo proporcionado, transparencia sin fondo negro,
QR de cobro y QR fiscal legibles, sin desbordamientos de la página.

## Decisiones de implementación

- PNG para logos y QR: conserva alfa y evita compresión con pérdidas en texto y
  módulos del QR. No amplía imágenes pequeñas, conserva proporción y orientación
  EXIF, elimina metadatos y produce una imagen estática.
- Logo máximo 600×600 px, encajado proporcionalmente en 151×76 pt (286 dpi en el
  caso horizontal medido). QR de cobro máximo 400×400 px en 93.6 pt (308 dpi).
  La caché admite ocho combinaciones de URL y límite y solo retiene PNG reducido.
- Validación antes de decodificar: máximo 16 millones de píxeles, formatos
  PNG/JPEG/WebP y verificación de integridad. Los errores de bombas de Pillow
  se traducen a validación de imagen. Las subidas se procesan en threadpool y
  guardan nombres UUID nuevos con extensión `.png` y MIME `image/png`.
- Los logos de guías ya pasan por `_build_logo_block` del generador compartido;
  los archivos locales antiguos también se reducen antes de ReportLab.
- No se reescribió ni borró ningún objeto existente de storage. No cambiaron el
  QR fiscal, dependencias, contratos HTTP, worker ni configuración de despliegue.

## Reciclado de API omitido por seguridad

El lock fija Uvicorn 0.35.0 y no incluye gunicorn. Se revisó el código de esa
versión: `--limit-max-requests` hace que el servidor termine limpiamente después
de cerrar conexiones y tareas; el CLI termina con código 0 si el arranque tuvo
éxito. `--workers 1` sigue ejecutando `server.run()` directamente, sin supervisor;
solo `workers > 1` activa `Multiprocess`. Tampoco ofrece jitter del límite.
`railway.json` usa `ON_FAILURE`, que no reinicia una salida limpia. Por ello
añadir el flag a los Dockerfiles podría dejar la API detenida. Dos workers
aumentarían el consumo base de RAM. Se conserva el arranque actual y se evita
añadir una dependencia o supervisor nuevo sin validación de despliegue aislado.

Fuentes verificadas:

- [CLI Uvicorn 0.35.0](https://github.com/encode/uvicorn/blob/0.35.0/uvicorn/main.py#L563-L578).
- [Límite y cierre Uvicorn 0.35.0](https://github.com/encode/uvicorn/blob/0.35.0/uvicorn/server.py#L230-L267).
- [Políticas de reinicio Railway](https://docs.railway.com/deployments/restart-policy).

No se publicaron servicios, no se ejecutaron migraciones ni se accedió a producción.
Esta medición y las suites locales no sustituyen las puertas de publicación del
procedimiento canónico.
