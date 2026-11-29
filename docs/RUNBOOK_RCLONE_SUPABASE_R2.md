# Runbook: copiar Supabase Storage → Cloudflare R2 con Rclone (Windows 11)

Objetivo: copiar los objetos de Supabase Storage a R2 sin modificar el origen y sin tocar la base de datos.
Este documento **no contiene credenciales reales**; usa placeholders. Ejecutar todo en PowerShell 7 o 5.1.

Alcance: solo `copy` de lectura/escritura de objetos. No se ejecutan `sync` ni `move`, no se borra nada en Supabase y no se reescribe la base.

## 0. Datos de la migración

| Dato | Valor |
| --- | --- |
| Project ref Supabase | `wiezwkosiuczpnbnvmef` |
| Endpoint S3 Supabase | `https://wiezwkosiuczpnbnvmef.storage.supabase.co/storage/v1/s3` |
| Región Supabase | la que muestre **Storage → S3 Configuration** (p. ej. `us-east-1`); no inventarla |
| Origen privado | bucket `printflow-archivos` — 1,610 objetos, ~1,036 MB |
| Origen público | bucket `inkora-public-assets` — 6 objetos, 2.6 MB |
| Destino privado | bucket R2 `inkora-documents` (espejo de rutas de `printflow-archivos`) |
| Destino público | bucket R2 `inkora-assets` (espejo de rutas de `inkora-public-assets`) |
| Endpoint R2 | `https://<ACCOUNT_ID>.r2.cloudflarestorage.com` |
| Egress esperado | ~1.04 GB desde Supabase (cuota Free: 5 GB/mes por organización) |

El formato del endpoint (`https://<ref>.storage.supabase.co/storage/v1/s3`, path style, S3v4) coincide con la documentación de Supabase "S3 Compatibility / S3 Authentication". Las claves S3 de Supabase **dan acceso a todos los buckets del proyecto y saltan RLS**: tratarlas como credenciales de servidor y revocarlas al terminar.

## 1. Instalación y verificación

```powershell
winget install --id Rclone.Rclone -e
```

Cerrar y abrir la terminal (para que el PATH se actualice), luego:

```powershell
rclone version
```

Requisitos:

- **rclone ≥ 1.66** en la primera línea (`rclone v1.66.0` o superior). Antes de 1.66 no existe `--metadata` y se perderían `Content-Type` y `Cache-Control`.
- Confirmar que el binario es de 64 bits y que `rclone config file` devuelve una ruta escribible (normalmente `%APPDATA%\rclone\rclone.conf`).

## 2. Configuración de los remotos

### 2.1 Ruta recomendada: `rclone config` interactivo

Ocultar los secretos del historial de PowerShell.

```powershell
rclone config
```

Remoto `supabase`:

| Pregunta | Valor |
| --- | --- |
| `Storage` | `s3` |
| `provider` | `Other` (Any other S3 compatible provider) |
| `env_auth` | `false` |
| `access_key_id` | la Access Key de **Storage → S3 Configuration → New access key** |
| `secret_access_key` | el secret correspondiente (solo se muestra una vez) |
| `region` | la región del panel (p. ej. `us-east-1`) |
| `endpoint` | `https://wiezwkosiuczpnbnvmef.storage.supabase.co/storage/v1/s3` |
| `location_constraint` | vacío |
| `acl` | `private` |
| `force_path_style` | `true` (**obligatorio**) |

Remoto `r2`:

| Pregunta | Valor |
| --- | --- |
| `Storage` | `s3` |
| `provider` | `Cloudflare` |
| `access_key_id` / `secret_access_key` | token S3 de **R2 → Manage API tokens** |
| `endpoint` | `https://<ACCOUNT_ID>.r2.cloudflarestorage.com` |
| `region` | `auto` |
| `acl` | `private` |
| `no_check_bucket` | `true` (evita que rclone intente crear el bucket con un token limitado) |

El token R2 debe ser **Object Read & Write** y estar limitado a `inkora-documents` e `inkora-assets`, con caducidad corta (horas o 1 día).

### 2.2 `rclone.conf` equivalente (solo placeholders)

```ini
[supabase]
type = s3
provider = Other
access_key_id = <SUPABASE_S3_ACCESS_KEY_ID>
secret_access_key = <SUPABASE_S3_SECRET_ACCESS_KEY>
endpoint = https://wiezwkosiuczpnbnvmef.storage.supabase.co/storage/v1/s3
region = <REGION_DEL_PANEL>
force_path_style = true
acl = private

[r2]
type = s3
provider = Cloudflare
access_key_id = <R2_ACCESS_KEY_ID>
secret_access_key = <R2_SECRET_ACCESS_KEY>
endpoint = https://<ACCOUNT_ID>.r2.cloudflarestorage.com
region = auto
acl = private
no_check_bucket = true
```

Si se edita el archivo a mano: guardarlo en UTF-8 sin BOM, sin espacios alrededor de `=`, y restringir permisos al usuario actual.

### 2.3 Alternativa sin archivo: variables de entorno (solo esta sesión)

Las variables de configuración tienen prioridad y no se guardan en disco. En PowerShell:

```powershell
$env:RCLONE_CONFIG_SUPABASE_TYPE = 's3'
$env:RCLONE_CONFIG_SUPABASE_PROVIDER = 'Other'
$env:RCLONE_CONFIG_SUPABASE_ENDPOINT = 'https://wiezwkosiuczpnbnvmef.storage.supabase.co/storage/v1/s3'
$env:RCLONE_CONFIG_SUPABASE_REGION = '<REGION_DEL_PANEL>'
$env:RCLONE_CONFIG_SUPABASE_FORCE_PATH_STYLE = 'true'
$env:RCLONE_CONFIG_SUPABASE_ACCESS_KEY_ID = '<SUPABASE_S3_ACCESS_KEY_ID>'
$env:RCLONE_CONFIG_SUPABASE_SECRET_ACCESS_KEY = '<SUPABASE_S3_SECRET_ACCESS_KEY>'

$env:RCLONE_CONFIG_R2_TYPE = 's3'
$env:RCLONE_CONFIG_R2_PROVIDER = 'Cloudflare'
$env:RCLONE_CONFIG_R2_ENDPOINT = 'https://<ACCOUNT_ID>.r2.cloudflarestorage.com'
$env:RCLONE_CONFIG_R2_REGION = 'auto'
$env:RCLONE_CONFIG_R2_ACCESS_KEY_ID = '<R2_ACCESS_KEY_ID>'
$env:RCLONE_CONFIG_R2_SECRET_ACCESS_KEY = '<R2_SECRET_ACCESS_KEY>'
```

No usar `setx` en esta ruta: dejaría el secreto persistido en el perfil de usuario.

## 3. Prueba previa (antes de copiar 1 GB)

```powershell
rclone lsd supabase:
rclone lsd r2:
rclone size supabase:printflow-archivos
rclone size supabase:inkora-public-assets
```

Esperado (medido el 2026-11-29): 1,610 objetos / ~1,036 MiB en el primero y 6 objetos / ~2.6 MiB en el segundo; puede haber algunos más si hubo actividad. Anotar cifras exactas: son la referencia de la verificación.

Copiar **un solo archivo** y comprobar que llega con metadatos:

```powershell
rclone copyto "supabase:printflow-archivos/<ruta/de/un/pdf>" "r2:inkora-documents/<ruta/de/un/pdf>" --metadata -v
rclone lsjson "r2:inkora-documents/<ruta/de/un/pdf>" --metadata
```

Usar `copyto` (no `copy`) cuando el destino es un nombre de archivo; `copy` siempre interpreta el destino como carpeta.

Revisar en la salida que `Content-Type` sea `application/pdf` (no `application/octet-stream`) y que `Cache-Control` conserve el valor original.

Si aparece **HTTP 402** (cuota de Storage/egress excedida):

- Es cuota del plan, no un problema de credenciales. Reintentar no sirve.
- Revisar **Organization → Usage** (egress del ciclo y fecha de reinicio). En Free el egress es compartido por toda la organización.
- Opciones: esperar el reinicio del ciclo, subir a Pro un mes, o copiar por lotes con `--max-transfer` cuando quede cuota. Registrar la fecha y reprogramar.
- Un 402 a mitad de la copia es seguro: `copy` es idempotente y se retoma.

## 4. Copia

Siempre `copy`, **nunca `sync` ni `move`**: `sync` borraría en destino y `move` borraría el origen.

```powershell
$log = "$env:USERPROFILE\inkora-r2-copy-$(Get-Date -Format yyyyMMdd-HHmm).log"

rclone copy "supabase:printflow-archivos" "r2:inkora-documents" --metadata --s3-upload-cutoff=100M --transfers=4 --checkers=8 --tpslimit=10 --retries=5 --low-level-retries=10 --progress --log-file $log

rclone copy "supabase:inkora-public-assets" "r2:inkora-assets" --metadata --s3-upload-cutoff=100M --transfers=4 --checkers=8 --tpslimit=10 --retries=5 --low-level-retries=10 --progress --log-file $log
```

Notas:

- `copy` no sobrescribe si origen y destino coinciden en tamaño (y metadatos); es seguro repetirlo. Una **segunda pasada** al final recoge lo subido durante el despliegue.
- `--tpslimit=10` evita 429; si hay muchos 429, bajar a 5. Si la red es buena y no hay errores, se puede subir `--transfers` a 8.
- `--s3-upload-cutoff=100M`: los archivos mayores usan multipart; los menores, subida simple con MD5.
- `--log-file` sin `--log-level` registra INFO. Con `-v` el log es más detallado pero crece rápido.
- Al terminar, `$LASTEXITCODE` debe ser `0`. Revisar el log por `ERROR`, `Failed` y `402`.

## 5. Verificación

### 5.1 Integridad

```powershell
rclone check "supabase:printflow-archivos" "r2:inkora-documents"
rclone check "supabase:inkora-public-assets" "r2:inkora-assets"
```

Sin `--download`: compara tamaño y hash, sin bajar los archivos (egress casi nulo).

- Salida esperada: `0 differences found`.
- Si avisa que no hay hashes comparables (Supabase no expone MD5 cuando el objeto se subió por multipart), repetir con `--size-only`; si aun así hay dudas, usar `--download` solo sobre los archivos señalados.
- `rclone check` devuelve código 1 cuando hay diferencias; es normal y no implica corrupción.

Descargar únicamente los que no cuadren y guardar las listas:

```powershell
rclone check "supabase:printflow-archivos" "r2:inkora-documents" --download --differ differ.txt --missing-on-dst missing-dst.txt --missing-on-src missing-src.txt
```

- `--differ`: mismo nombre, contenido distinto.
- `--missing-on-dst`: existe en Supabase y **no** en R2 → volver a copiar (fallo de la primera pasada).
- `--missing-on-src`: existe en R2 y no en Supabase → objeto creado en R2 o ruta mal escrita; investigar, no borrar automáticamente.

### 5.2 Tamaño total

```powershell
rclone size "r2:inkora-documents"
rclone size "r2:inkora-assets"
```

Debe coincidir con el `rclone size` del origen (objetos y bytes).

### 5.3 Metadatos de muestra

```powershell
rclone lsjson "r2:inkora-documents/<ruta/de/un>.pdf" --metadata
rclone lsjson "r2:inkora-assets/<ruta/de/un>.png" --metadata
```

Comprobar en cada uno:

- `Content-Type` correcto (`application/pdf`, `image/png`, `image/webp`…).
- `Cache-Control` igual al original (los activos públicos suelen llevar `immutable`; los PDF privados, `private` o vacío).
- `Metadata.mtime` presente si se usó `--metadata`.

Ampliar a una muestra de 5–10 objetos por bucket, incluido al menos un PDF grande (>100 MB) si existe, para validar la ruta multipart.

## 6. Cruce con la lista de rutas de la base

El script de reescritura (`backend/migrate_storage_refs_to_r2.py`, en desarrollo) expondrá `--list-object-keys <archivo>`: escribe una línea por cada ruta referenciada en Postgres, **con el bucket destino como prefijo** (`inkora-documents/<ruta>` o `inkora-assets/<ruta>`). Confirmar el formato exacto cuando el script esté terminado. Objetivo: detectar referencias rotas (en base, sin objeto). Los objetos sin referencia (versiones viejas de PDF) son esperables y no bloquean.

```powershell
# Listado de R2 con el mismo prefijo de bucket que usa el script
rclone lsf "r2:inkora-documents" -R --files-only --fast-list | ForEach-Object { "inkora-documents/$_" } > r2-keys.txt
rclone lsf "r2:inkora-assets" -R --files-only --fast-list | ForEach-Object { "inkora-assets/$_" } >> r2-keys.txt

# Solo lee la base (dry-run por defecto); requiere DATABASE_URL de la conexión directa
python backend/migrate_storage_refs_to_r2.py --list-object-keys db-keys.txt
```

Comparar en PowerShell (normaliza CRLF, BOM y orden; `<=` = solo en base, `=>` = solo en R2):

```powershell
function Get-Keys($path) {
  Get-Content -LiteralPath $path |
    ForEach-Object { $_.Trim().TrimStart([char]0xFEFF) } |
    Where-Object { $_ } |
    Sort-Object -Unique
}

$db = Get-Keys .\db-keys.txt
$r2 = Get-Keys .\r2-keys.txt

Compare-Object $db $r2 | Sort-Object SideIndicator, InputObject | Format-Table -AutoSize
```

Interpretación:

- `<=` (solo en base): referencia rota; el archivo no llegó a R2 o la ruta cambió. Bloquea el corte.
- `=>` (solo en R2): objeto sin referencia en la base. Se esperan ~200 (versiones anteriores de PDF); no bloquea el corte.
- Sin filas: cobertura completa.

Guardar `r2-keys.txt`, `db-keys.txt` y la salida de `Compare-Object` junto al log de la copia como evidencia de la migración.

## 7. Limpieza

Con la verificación cerrada y la base reescrita:

1. Borrar los remotos:

   ```powershell
   rclone config delete supabase
   rclone config delete r2
   ```

2. Si se usaron variables de entorno, cerrar la terminal (o `Remove-Item Env:RCLONE_CONFIG_*`). Comprobar que no se usó `setx`:

   ```powershell
   [Environment]::GetEnvironmentVariables('User').Keys -match 'RCLONE|SUPABASE|R2'
   ```

3. Borrar `%APPDATA%\rclone\rclone.conf` si existía antes de esta tarea (o restaurar el respaldo).
4. **Revocar** la access key S3 en Supabase (Storage → S3 Configuration) y el token en R2 (Manage API tokens). Revocar es obligatorio, no basta con borrar el archivo local.
5. Borrar logs con `--log-level DEBUG` si contuvieran cabeceras; los logs INFO no incluyen secretos, pero pueden incluir rutas.
6. Limpiar el historial de PowerShell si se pegó algún valor: `Clear-History`.

## 8. Errores comunes

| Síntoma | Causa probable | Acción |
| --- | --- | --- |
| `SignatureDoesNotMatch` | Secret mal copiado, región distinta a la del panel, o `force_path_style` ausente | Regenerar la clave, copiar el secret completo, confirmar región y `force_path_style = true` |
| `403 Forbidden` al listar Supabase | Clave revocada, o el proyecto está pausado/limitado | Revisar S3 Configuration y el estado del proyecto |
| `403` al escribir en R2 | Token sin permiso sobre ese bucket, o token de cuenta completa mal scopeado | Verificar que el token incluya lectura y escritura en `inkora-documents` e `inkora-assets`; añadir `no_check_bucket = true` |
| `404`/`NoSuchBucket` con el bucket en el host | Path style desactivado (rclone intenta virtual-hosted) | `force_path_style = true` en `supabase`; no hace falta en `r2` |
| `400` con `x-amz-content-sha256` | Cliente/firmas incompatibles | Actualizar rclone; no usar `--s3-sign-acl` ni proveedores distintos de `Other`/`Cloudflare` |
| `429 TooManyRequests` / `SlowDown` | Exceso de TPS en R2 o Supabase | Bajar `--tpslimit` a 5 y `--transfers` a 2; mantener `--retries=5 --low-level-retries=10` |
| `RequestTimeTooSkewed` | Reloj de Windows desincronizado | `w32tm /resync` (PowerShell como administrador) y reintentar; la zona horaria no importa, se firma en UTC |
| `402 Payment Required` | Cuota de Storage/egress de Supabase excedida | Ver sección 3: esperar el ciclo, subir de plan o copiar por lotes |
| `--metadata` no reconocido | rclone < 1.66 | Actualizar (`winget upgrade Rclone.Rclone`) y repetir la copia |
| `check` reporta diferencias de hash en todo | ETag de origen no es MD5 (subida multipart o cifrado) | Repetir con `--size-only`; usar `--download` solo en los dudosos |
| `Content-Type: application/octet-stream` en R2 | Objeto de origen sin `Content-Type` o copia sin `--metadata` | Repetir el objeto con `--metadata`; si el origen ya está mal, corregir tras la migración |
| Rutas con `//` no encontradas | rclone normaliza dobles barras | Buscar esos objetos (`rclone lsf` con `grep`), copiarlos con `copyto` ruta por ruta o renombrarlos |
| `rclone` no se reconoce | PATH no recargado tras `winget` | Abrir terminal nueva o llamar a `& "$env:LOCALAPPDATA\Microsoft\WinGet\Links\rclone.exe"` |

## 9. Orden de ejecución (resumen)

1. `rclone version` ≥ 1.66.
2. Configurar `supabase` y `r2` (interactivo o variables de entorno).
3. `lsd` + `size` + copia de un archivo con `--metadata`.
4. `copy` del bucket privado y del público con el comando de la sección 4.
5. `check` (sin `--download`), `size` en ambos lados, `lsjson --metadata` de la muestra.
6. Segunda pasada de `copy` justo antes de reescribir la base.
7. `--list-object-keys` + `Compare-Object`; resolver diferencias.
8. Revocar claves y borrar la configuración local.
