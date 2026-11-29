# Plan: migración de Supabase Storage a Cloudflare R2

Estado: **plan, sin ejecutar**. Fecha: 2026-11-28.
Revisado con Gemini 4 Neon (Antigravity); los hallazgos marcados como verificados se comprobaron en el código.

## Motivo

La cuota de Supabase Storage del plan Free (1 GB, medido como promedio del ciclo) está llena: ~1.03 GB en 1,526 archivos. Pasamos el almacenamiento a R2 en buckets exclusivos de Inkora, separados de `papeleragyp-media` y `papeleragyp-private`, que no se tocan.

## Decisiones tomadas

| Tema | Decisión |
| --- | --- |
| Buckets | `inkora-documents` (privado) e `inkora-assets` (público), más `inkora-documents-staging` e `inkora-assets-staging`. |
| Acceso público | `r2.dev` mientras estemos en pruebas. Dominio propio antes del lanzamiento real. |
| URLs públicas | La base guarda **solo la ruta**. La URL se arma al leer con `PUBLIC_ASSETS_BASE_URL`, así cambiar de `r2.dev` a dominio propio es solo una variable. |
| Archivos existentes | Se copian todos a R2 con Rclone y se reescriben las referencias en la base. |
| Cliente | `boto3` (R2 es compatible con S3). |

## Inventario actual (verificado en el código)

**Puntos de acceso a Storage**
- `backend/services/storage_service.py`: subir, firmar URL (TTL 1 h), descargar, health check. Referencias privadas `supabase-private://<bucket>/<ruta>`.
- `backend/supabase_client.py`: cliente Supabase.
- `backend/services/catalog_media_service.py:14,51-62`: sube WebP del catálogo con el cliente Supabase directo, `x-upsert: false`, `cache-control: immutable`, graba `storage_provider="supabase"`.
- `backend/services/catalog_public_service.py:40`: arma la URL con `SUPABASE_URL/storage/v1/object/public/...` e ignora `storage_provider`.
- `backend/routers/tenants.py:336-343,382-389`: logo y QR de pago, pasan `bucket_name=settings.SUPABASE_PUBLIC_ASSETS_BUCKET` y guardan la URL pública completa.
- `backend/services/pdf_generator.py:412-417`: descarga logo y QR por HTTP con `@lru_cache` y `timeout=2`.
- `backend/services/sunat_service.py:193-200`: descarga el certificado digital por HTTP desde `sunat_cert_url`.
- `backend/config.py:201` y `backend/deploy_staging.sh:144`: exigen Supabase Storage fuera de local.
- Worker de emisión (`backend/run_emission_worker.py`, `backend/services/emission_queue_service.py`): genera y sube PDFs en segundo plano.

**Columnas con referencias a archivos**

| Tabla / columna | Contenido |
| --- | --- |
| `cotizaciones.sunat_pdf_url`, `sunat_cdr_url`, `sunat_xml_url` | `supabase-private://` o URLs de SmartPSE/ApisPeru |
| `guias_remision.sunat_pdf_url`, `sunat_cdr_url`, `sunat_xml_url` | Igual |
| `tenants.logo_filename` | URL pública de supabase.co |
| `tenants.bank_accounts` (JSON, `tipo = payment_qr_image`) | URL del QR de pago |
| `tenants.sunat_cert_url` | Certificado digital (auditar si alguien lo usa) |
| `users.logo_filename`, `users.bank_accounts` | Respaldo legacy que el PDF todavía lee |
| `cotizaciones.quote_payment_methods` | Auditar: no debería tener URLs, y entra en el fingerprint del PDF |
| `catalog_assets.storage_provider`, `bucket`, `object_key`, `variants` | Imágenes del catálogo |

## Cambios en el backend

1. **Dependencia y configuración**
   - Agregar `boto3` a `requirements.in` y `requirements-lock.txt`.
   - Variables nuevas: `STORAGE_PROVIDER` (`supabase` | `r2`), `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_DOCUMENTS_BUCKET`, `R2_ASSETS_BUCKET`, `PUBLIC_ASSETS_BASE_URL`.
   - `config.py` exige las variables del proveedor activo; las de Supabase quedan opcionales mientras existan referencias históricas.

2. **Cliente R2** (`backend/r2_client.py`) con `botocore.config.Config`:
   `signature_version="s3v4"`, `region_name="auto"`, `s3={"addressing_style": "path"}`, `request_checksum_calculation="when_required"`, `response_checksum_validation="when_required"`. Sin esto, boto3 ≥ 1.36 falla al subir a R2.

3. **`storage_service` por proveedor y visibilidad**
   - Las funciones reciben `visibility="private" | "public"` en lugar de un nombre de bucket; el servicio resuelve el bucket.
   - Referencias nuevas: privados `r2-private://inkora-documents/<ruta>`, públicos `r2-public://inkora-assets/<ruta>`.
   - `parse_private_storage_reference` / `is_private_storage_reference` reconocen `supabase-private://` y `r2-private://` (los usan `pdf_storage_service`, `fiscal_artifact_service`, `routers/cotizaciones.py:299` y `facturacion_service.py:2444`).
   - Firma con presigned GET de R2. No sobrescribir con `IfNoneMatch="*"` cuando `allow_overwrite=False`.
   - Una función `public_asset_url(ref)` arma `{PUBLIC_ASSETS_BASE_URL}/{ruta}` (sin nombre de bucket en el path).
   - `check_storage_ready()` con `head_bucket` + `list_objects_v2(MaxKeys=1)`.

4. **Logos y QR**: `routers/tenants.py` sube con `visibility="public"` y guarda la referencia, no la URL. Los schemas o el PDF resuelven la URL al leer.

5. **Catálogo**: `catalog_media_service` pasa por `storage_service` y graba `storage_provider="r2"`; `catalog_public_service` arma la URL según `storage_provider`.

6. **PDF**: `_load_remote_logo_bytes` no cachea `None`, timeout de 5 s, y para referencias o URLs propias lee directo de R2 con boto3. (Este fallo ya existe hoy: un error en la primera descarga deja el PDF sin logo hasta reiniciar.)

7. **Certificado digital**: si algún tenant tiene `sunat_cert_url` en Supabase, pasa a `inkora-documents` y se lee con `download_private_storage_reference`. Nunca al bucket público.

8. **Pruebas**: actualizar `test_storage_service.py`, `test_tenant_uploads.py`, `test_fiscal_pdf_delivery*.py` y `test_pdf_generator.py` con R2 simulado (`moto` o stub). Nuevas: lectura retrocompatible de `supabase-private://`, URL pública desde `PUBLIC_ASSETS_BASE_URL`, no sobrescritura, y dry-run del script sin cambios.

## Script de reescritura de la base

`backend/migrate_storage_refs_to_r2.py`, con `--dry-run` por defecto.

- Conexión directa a Postgres (no el pooler 6543) y SQL sin filtro de tenant.
- Toca solo valores que empiecen por `supabase-private://` o `https://<ref>.supabase.co/storage/v1/object/`. Nunca URLs de SmartPSE o ApisPeru.
- Reescrituras:
  - `supabase-private://printflow-archivos/<ruta>` → `r2-private://inkora-documents/<ruta>`
  - URL pública `.../inkora-public-assets/<ruta>` → `r2-public://inkora-assets/<ruta>`
  - `catalog_assets`: `storage_provider='r2'`, `bucket='inkora-assets'` (`WHERE storage_provider='supabase'`, respeta `uq_catalog_asset_object`); subir `catalog_sites.content_version`.
- Antes de aplicar, guarda cada cambio en una tabla `storage_migration_map (tabla, id, columna, valor_anterior, valor_nuevo)` para poder deshacerlo.
- Una sola transacción para todo (son pocas filas).
- Reporte: filas por columna, valores sin cambiar y referencias huérfanas (en la base pero no en Storage).

## Copia de archivos con Rclone (desde la PC Windows)

Remotos: `supabase` (S3 de Supabase, Storage → S3 Configuration, `force_path_style = true`) y `r2` (token temporal).

```
rclone copy supabase:printflow-archivos r2:inkora-documents --metadata --s3-upload-cutoff=100M --transfers=4 --checkers=8 --tpslimit=10 --retries=5 --low-level-retries=10 --progress
rclone copy supabase:inkora-public-assets r2:inkora-assets --metadata --s3-upload-cutoff=100M --transfers=4 --checkers=8 --tpslimit=10 --retries=5 --low-level-retries=10 --progress
rclone check supabase:printflow-archivos r2:inkora-documents
rclone check supabase:inkora-public-assets r2:inkora-assets
```

- Solo `copy`, nunca `sync` ni `move`.
- `check` sin `--download` (compara tamaño y MD5, casi sin egress). `--download` solo para los que no cuadren.
- Revisar con `head-object` que se conservaron `Content-Type` y `Cache-Control` en un PDF, un logo y una imagen del catálogo.
- Las rutas se conservan. Los públicos quedan en la raíz de `inkora-assets` con la misma ruta que tenían en `inkora-public-assets`.
- Egress estimado en Supabase: ~1.1 GB (cuota Free: 5 GB/mes compartidos por toda la organización).

## Orden de ejecución

0. **Comprobaciones previas**
   - En el panel de Supabase (Organization → Usage): egress usado, fecha de reinicio del ciclo y si hay aviso de *grace period* o *restricted*.
   - Probar lectura S3 de Supabase con `rclone ls` y la descarga de un archivo. Si responde 402, esperar al reinicio del ciclo o subir a Pro un mes.
   - Ejecutar el script en `--dry-run` como auditoría de todas las columnas de la tabla anterior.
1. Crear los cuatro buckets y los tokens (ver Seguridad). Activar `r2.dev` solo en `inkora-assets` e `inkora-assets-staging`. CORS en assets: `GET, HEAD` desde los dominios de Inkora y `http://localhost:5173`.
2. Implementar los cambios del backend en una rama y pasar las pruebas.
3. **Staging:** desplegar **API y worker de emisión juntos** con `STORAGE_PROVIDER=r2`. Desde aquí lo nuevo va a R2 y lo viejo se lee de Supabase.
4. Copiar con Rclone y verificar.
5. Segunda pasada de `rclone copy` (recoge lo que se haya subido durante el despliegue).
6. Script de la base: dry-run, revisar el reporte, ejecutar.
7. Probar PDFs, CDR, XML, logos, QR y catálogo, antiguos y nuevos.
8. Repetir 3 a 7 en producción.
9. **Cuarentena de 7 a 14 días**: quitar las variables de Supabase Storage en Railway (no `DATABASE_URL`) y confirmar que no hay errores.
10. Vaciar los buckets de Supabase, quitar `supabase` de las dependencias y el soporte de `supabase-private://`.

**Rollback:** mientras Supabase conserve los archivos, volver a `STORAGE_PROVIDER=supabase` y restaurar la base desde `storage_migration_map`.

## Seguridad

- Tokens R2 con permiso *Object Read & Write* limitados por bucket, nunca de cuenta completa:
  - Producción: `inkora-documents`, `inkora-assets`.
  - Staging: `inkora-documents-staging`, `inkora-assets-staging`.
  - Migración (PC Windows): los buckets de Inkora, con expiración corta; revocar al terminar.
- `inkora-documents` sin `r2.dev` y sin dominio propio. Los documentos fiscales solo salen con URL firmada.
- El certificado digital nunca va al bucket público.

## Antes del lanzamiento real

- Dominio propio para `inkora-assets` (por ejemplo `assets.<dominio>`), que debe estar en esa cuenta de Cloudflare. Cambiar `PUBLIC_ASSETS_BASE_URL` y desactivar `r2.dev`.
- Revisar que el WAF / Bot Fight Mode del dominio no bloquee al backend si alguna descarga sigue siendo por HTTP.

## Fuera de alcance (otro PR)

- Bajar a 5–10 min la validez de la URL firmada del enlace público del PDF (`backend/routers/cotizaciones.py:223-250`).
- No mostrar el detalle de la excepción al cliente en `backend/routers/cotizaciones.py:29`.
