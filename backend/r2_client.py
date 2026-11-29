"""Cliente S3 de R2, inicializado solo cuando se necesita acceso a objetos."""
from threading import Lock

import boto3
from botocore.config import Config

from config import settings


_r2_client = None
_client_lock = Lock()


def get_r2_client():
    global _r2_client
    if _r2_client is None:
        with _client_lock:
            if _r2_client is None:
                if not all(value.strip() for value in (
                    settings.R2_ACCOUNT_ID, settings.R2_ACCESS_KEY_ID, settings.R2_SECRET_ACCESS_KEY,
                )):
                    raise RuntimeError("R2 requiere R2_ACCOUNT_ID, R2_ACCESS_KEY_ID y R2_SECRET_ACCESS_KEY.")
                _r2_client = boto3.client(
                    "s3",
                    endpoint_url=f"https://{settings.R2_ACCOUNT_ID.strip()}.r2.cloudflarestorage.com",
                    aws_access_key_id=settings.R2_ACCESS_KEY_ID,
                    aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
                    config=Config(
                        signature_version="s3v4",
                        region_name="auto",
                        s3={"addressing_style": "path"},
                        request_checksum_calculation="when_required",
                        response_checksum_validation="when_required",
                        connect_timeout=5,
                        read_timeout=5,
                    ),
                )
    return _r2_client
