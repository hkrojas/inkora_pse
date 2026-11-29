import time
from typing import Literal
from urllib.parse import quote, unquote

from config import settings
from logging_utils import get_logger
from r2_client import get_r2_client
from supabase_client import get_supabase_client


PRIVATE_STORAGE_SCHEME = "supabase-private"
R2_PRIVATE_STORAGE_SCHEME = "r2-private"
R2_PUBLIC_STORAGE_SCHEME = "r2-public"
DEFAULT_SIGNED_URL_TTL_SECONDS = 3600
logger = get_logger(__name__)


def build_storage_path(folder_name: str, filename: str) -> str:
    folder = (folder_name or "").strip().strip("/")
    name = (filename or "").strip().lstrip("/")
    if not name:
        raise ValueError("El archivo debe incluir un nombre valido.")
    return f"{folder}/{name}" if folder else name


def build_private_storage_reference(path: str, *, bucket: str | None = None, provider: str | None = None) -> str:
    provider = provider or settings.STORAGE_PROVIDER
    scheme = R2_PRIVATE_STORAGE_SCHEME if provider == "r2" else PRIVATE_STORAGE_SCHEME
    resolved_bucket = (bucket or _storage_bucket("private", provider=provider)).strip()
    normalized_path = (path or "").strip().lstrip("/")
    if not resolved_bucket or not normalized_path:
        raise ValueError("No se pudo construir la referencia privada de storage.")
    return f"{scheme}://{resolved_bucket}/{normalized_path}"


def parse_private_storage_reference(value: str | None) -> tuple[str, str] | None:
    if not value:
        return None
    scheme, separator, remainder = value.partition("://")
    if separator != "://" or scheme not in {PRIVATE_STORAGE_SCHEME, R2_PRIVATE_STORAGE_SCHEME}:
        return None
    bucket, separator, path = remainder.partition("/")
    if not bucket or separator != "/" or not path:
        return None
    return bucket, path


def is_private_storage_reference(value: str | None) -> bool:
    return parse_private_storage_reference(value) is not None


def is_remote_url(value: str | None) -> bool:
    normalized = (value or "").strip().lower()
    return normalized.startswith(("http://", "https://"))


def _storage_bucket(visibility: str, *, provider: str | None = None) -> str:
    provider = provider or settings.STORAGE_PROVIDER
    if visibility not in {"private", "public"}:
        raise ValueError("La visibilidad de storage debe ser 'private' o 'public'.")
    if provider == "r2":
        return settings.R2_ASSETS_BUCKET if visibility == "public" else settings.R2_DOCUMENTS_BUCKET
    return settings.SUPABASE_PUBLIC_ASSETS_BUCKET if visibility == "public" else settings.SUPABASE_STORAGE_BUCKET


def resolve_public_asset_url(value: str | None) -> str | None:
    """Resuelve referencias nuevas al leer; conserva URLs y nombres legacy."""
    if not value or not value.startswith(f"{R2_PUBLIC_STORAGE_SCHEME}://"):
        return value
    bucket, separator, path = value.split("://", 1)[1].partition("/")
    if not bucket or not separator or not path:
        raise ValueError("La referencia publica de R2 no es valida.")
    if not settings.PUBLIC_ASSETS_BASE_URL.strip():
        raise ValueError("PUBLIC_ASSETS_BASE_URL es obligatoria para resolver assets R2.")
    return f"{settings.PUBLIC_ASSETS_BASE_URL.rstrip('/')}/{quote(path)}"


def r2_public_asset_path(value: str) -> str | None:
    """Identifica assets propios para descargarlos sin pasar por el dominio publico."""
    prefix = f"{R2_PUBLIC_STORAGE_SCHEME}://"
    if value.startswith(prefix):
        bucket, separator, path = value[len(prefix):].partition("/")
        if bucket != settings.R2_ASSETS_BUCKET or not separator or not path:
            raise ValueError("La referencia no apunta al bucket publico de R2 configurado.")
        return path
    base = settings.PUBLIC_ASSETS_BASE_URL.strip().rstrip("/")
    if base and value.startswith(f"{base}/"):
        return unquote(value[len(base) + 1:].split("?", 1)[0].split("#", 1)[0])
    return None


def download_r2_public_asset(value: str) -> bytes:
    path = r2_public_asset_path(value)
    if not path:
        raise ValueError("El archivo no es un asset publico propio de R2.")
    return _download_r2_object(settings.R2_ASSETS_BUCKET, path)


def _download_r2_object(bucket: str, path: str) -> bytes:
    body = get_r2_client().get_object(Bucket=bucket, Key=path)["Body"]
    try:
        return body.read()
    finally:
        body.close()


def _require_r2_documents_bucket(bucket: str) -> None:
    # Una referencia r2-private:// solo puede apuntar al bucket privado configurado.
    if bucket != settings.R2_DOCUMENTS_BUCKET:
        raise ValueError("La referencia privada no apunta al bucket de documentos de R2 configurado.")


def _resolve_bucket_and_path(value: str) -> tuple[str, str]:
    parsed = parse_private_storage_reference(value)
    if parsed:
        if value.startswith(f"{R2_PRIVATE_STORAGE_SCHEME}://"):
            _require_r2_documents_bucket(parsed[0])
        return parsed
    normalized = (value or "").strip().lstrip("/")
    if not normalized:
        raise ValueError("No hay una ruta de storage para firmar.")
    if "://" in normalized:
        raise ValueError("La referencia no apunta a storage privado.")
    return _storage_bucket("private"), normalized


def create_signed_storage_url(
    value: str,
    *,
    expires_in_seconds: int = DEFAULT_SIGNED_URL_TTL_SECONDS,
) -> str:
    bucket, path = _resolve_bucket_and_path(value)
    if value.startswith(f"{R2_PRIVATE_STORAGE_SCHEME}://") or (
        not is_private_storage_reference(value) and settings.STORAGE_PROVIDER == "r2"
    ):
        return get_r2_client().generate_presigned_url(
            "get_object", Params={"Bucket": bucket, "Key": path}, ExpiresIn=expires_in_seconds,
        )
    client = get_supabase_client()
    signed = client.storage.from_(bucket).create_signed_url(path, expires_in_seconds)
    return signed.get("signedURL") or signed.get("signedUrl") or ""


def resolve_storage_download_url(
    value: str | None,
    *,
    expires_in_seconds: int = DEFAULT_SIGNED_URL_TTL_SECONDS,
) -> str | None:
    if not value:
        return None
    if is_remote_url(value):
        return value
    return create_signed_storage_url(value, expires_in_seconds=expires_in_seconds)


def download_private_storage_reference(value: str) -> bytes:
    parsed = parse_private_storage_reference(value)
    if not parsed:
        raise ValueError("La referencia no apunta a storage privado.")
    bucket, path = parsed
    if value.startswith(f"{R2_PRIVATE_STORAGE_SCHEME}://"):
        _require_r2_documents_bucket(bucket)
        return _download_r2_object(bucket, path)
    content = get_supabase_client().storage.from_(bucket).download(path)
    if isinstance(content, bytes):
        return content
    if hasattr(content, "content"):
        return content.content
    raise ValueError("Storage no devolvio bytes para el archivo solicitado.")


def upload_to_storage(
    file_bytes: bytes,
    folder_name: str,
    filename: str,
    content_type: str,
    *,
    visibility: Literal["private", "public"] = "private",
    allow_overwrite: bool = True,
    cache_control: str | None = None,
):
    """
    Sube un archivo al bucket configurado de forma sincrona.

    Retorna una referencia estable R2 o, en Supabase, URL publica/referencia privada.
    """
    if not file_bytes:
        raise ValueError("No se puede subir un archivo vacio.")
    if not content_type:
        raise ValueError("El archivo debe incluir un content_type valido.")

    provider = settings.STORAGE_PROVIDER
    bucket = _storage_bucket(visibility).strip()
    if not bucket:
        raise ValueError("El bucket de storage es obligatorio.")
    path = build_storage_path(folder_name, filename)

    started_at = time.perf_counter()
    file_options = {"content-type": content_type}
    if allow_overwrite:
        file_options["upsert"] = "true"
    if cache_control:
        file_options["cache-control"] = cache_control

    try:
        if provider == "r2":
            options = {"Bucket": bucket, "Key": path, "Body": file_bytes, "ContentType": content_type}
            if not allow_overwrite:
                options["IfNoneMatch"] = "*"
            if cache_control:
                options["CacheControl"] = cache_control
            get_r2_client().put_object(**options)
        else:
            client = get_supabase_client()
            client.storage.from_(bucket).upload(path=path, file=file_bytes, file_options=file_options)
    except Exception:
        duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
        logger.exception(
            "storage_upload_failed",
            extra={
                "event": "storage_upload_failed",
                "duration_ms": duration_ms,
                "context": f"bucket={bucket} path={path} bytes={len(file_bytes)}",
            },
        )
        raise
    else:
        duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
        logger.info(
            "storage_upload_completed",
            extra={
                "event": "storage_upload_completed",
                "duration_ms": duration_ms,
                "context": f"bucket={bucket} path={path} bytes={len(file_bytes)}",
            },
        )

    if visibility == "public":
        if provider == "r2":
            return f"{R2_PUBLIC_STORAGE_SCHEME}://{bucket}/{path}"
        return client.storage.from_(bucket).get_public_url(path)

    return build_private_storage_reference(path, bucket=bucket, provider=provider)


def check_storage_ready() -> dict:
    private_bucket = _storage_bucket("private").strip()
    public_assets_bucket = _storage_bucket("public").strip()
    if not settings.has_storage:
        return {
            "ok": False,
            "configured": False,
            "bucket": private_bucket,
            "public_assets_bucket": public_assets_bucket,
            "uses_server_key": False,
            "bucket_accessible": False,
            "objects_listable": False,
            "bucket_error": "StorageNotConfigured",
            "list_error": "StorageNotConfigured",
            "public_assets_bucket_accessible": False,
            "public_assets_objects_listable": False,
            "public_assets_bucket_error": "StorageNotConfigured",
            "public_assets_list_error": "StorageNotConfigured",
        }

    is_r2 = settings.STORAGE_PROVIDER == "r2"
    client = get_r2_client() if is_r2 else get_supabase_client()

    def check_bucket(bucket: str) -> dict:
        result = {
            "bucket_accessible": False,
            "objects_listable": False,
            "bucket_error": None,
            "list_error": None,
        }
        try:
            if is_r2:
                client.head_bucket(Bucket=bucket)
            else:
                client.storage.get_bucket(bucket)
            result["bucket_accessible"] = True
        except Exception as exc:
            result["bucket_error"] = type(exc).__name__

        try:
            if is_r2:
                client.list_objects_v2(Bucket=bucket, MaxKeys=1)
            else:
                client.storage.from_(bucket).list(path="", options={"limit": 1})
            result["objects_listable"] = True
        except Exception as exc:
            result["list_error"] = type(exc).__name__
        return result

    private_status = check_bucket(private_bucket)
    public_status = check_bucket(public_assets_bucket)
    ok = all(
        (
            private_status["bucket_accessible"],
            private_status["objects_listable"],
            public_status["bucket_accessible"],
            public_status["objects_listable"],
        )
    )

    return {
        "ok": ok,
        "configured": True,
        "bucket": private_bucket,
        "public_assets_bucket": public_assets_bucket,
        "uses_server_key": bool(settings.R2_SECRET_ACCESS_KEY.strip() if is_r2 else settings.SUPABASE_SERVICE_ROLE_KEY.strip()),
        **private_status,
        "public_assets_bucket_accessible": public_status["bucket_accessible"],
        "public_assets_objects_listable": public_status["objects_listable"],
        "public_assets_bucket_error": public_status["bucket_error"],
        "public_assets_list_error": public_status["list_error"],
    }
