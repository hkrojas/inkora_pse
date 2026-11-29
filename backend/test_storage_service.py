import pytest
from io import BytesIO
from unittest.mock import Mock

from botocore.exceptions import ClientError

from config import Settings
from routers import ops as ops_router
from services import storage_service
import supabase_client
import r2_client


@pytest.fixture
def fake_r2(monkeypatch):
    class FakeR2:
        def __init__(self):
            self.objects = {}
            self.uploads = []
            self.heads = []
            self.lists = []
            self.signatures = []

        def put_object(self, **kwargs):
            self.uploads.append(kwargs)
            key = (kwargs["Bucket"], kwargs["Key"])
            if kwargs.get("IfNoneMatch") == "*" and key in self.objects:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
            self.objects[key] = kwargs["Body"]

        def get_object(self, *, Bucket, Key):
            return {"Body": BytesIO(self.objects[(Bucket, Key)])}

        def generate_presigned_url(self, operation, **kwargs):
            self.signatures.append((operation, kwargs))
            return "https://r2.test/signed"

        def head_bucket(self, **kwargs):
            self.heads.append(kwargs)

        def list_objects_v2(self, **kwargs):
            self.lists.append(kwargs)
            return {}

    client = FakeR2()
    for name, value in {
        "STORAGE_PROVIDER": "r2", "R2_ACCOUNT_ID": "test-account", "R2_ACCESS_KEY_ID": "test-key",
        "R2_SECRET_ACCESS_KEY": "test-secret", "R2_DOCUMENTS_BUCKET": "inkora-documents",
        "R2_ASSETS_BUCKET": "inkora-assets", "PUBLIC_ASSETS_BASE_URL": "https://assets.test/",
    }.items():
        monkeypatch.setattr(storage_service.settings, name, value)
    monkeypatch.setattr(storage_service, "get_r2_client", lambda: client)
    return client


def test_upload_to_storage_does_not_request_upsert(monkeypatch):
    captured = {}

    class FakeBucket:
        def upload(self, *, path, file, file_options):
            captured["path"] = path
            captured["file"] = file
            captured["file_options"] = file_options

        def get_public_url(self, path):
            return f"https://cdn.test/{path}"

    class FakeStorage:
        def from_(self, bucket):
            captured["bucket"] = bucket
            return FakeBucket()

    class FakeClient:
        storage = FakeStorage()

    monkeypatch.setattr(storage_service, "get_supabase_client", lambda: FakeClient())
    monkeypatch.setattr(storage_service.settings, "SUPABASE_PUBLIC_ASSETS_BUCKET", "public-assets")

    result = storage_service.upload_to_storage(
        b"logo-bytes",
        "logos",
        "logo.png",
        "image/png",
        visibility="public",
        allow_overwrite=False,
    )

    assert result == "https://cdn.test/logos/logo.png"
    assert captured["bucket"] == "public-assets"
    assert captured["path"] == "logos/logo.png"
    assert captured["file"] == b"logo-bytes"
    assert captured["file_options"] == {"content-type": "image/png"}
    assert "upsert" not in captured["file_options"]
    assert "x-upsert" not in captured["file_options"]


def test_upload_to_storage_keeps_overwrite_enabled_by_default(monkeypatch):
    captured = {}

    class FakeBucket:
        def upload(self, *, path, file, file_options):
            captured["file_options"] = file_options

    class FakeStorage:
        def from_(self, bucket):
            return FakeBucket()

    class FakeClient:
        storage = FakeStorage()

    monkeypatch.setattr(storage_service, "get_supabase_client", lambda: FakeClient())
    monkeypatch.setattr(storage_service.settings, "SUPABASE_STORAGE_BUCKET", "test-bucket")

    result = storage_service.upload_to_storage(
        b"pdf-bytes",
        "cotizaciones/tenant_1",
        "F001-000001.pdf",
        "application/pdf",
    )

    assert result == "supabase-private://test-bucket/cotizaciones/tenant_1/F001-000001.pdf"
    assert captured["file_options"] == {
        "content-type": "application/pdf",
        "upsert": "true",
    }


def test_check_storage_ready_verifies_bucket_access(monkeypatch):
    captured = {"get_bucket": [], "list_calls": []}

    class FakeBucket:
        def __init__(self, bucket):
            self.bucket = bucket

        def list(self, path="", options=None):
            captured["list_calls"].append((self.bucket, path, options))
            return []

    class FakeStorage:
        def get_bucket(self, bucket):
            captured["get_bucket"].append(bucket)
            return {"id": bucket}

        def from_(self, bucket):
            return FakeBucket(bucket)

    class FakeClient:
        storage = FakeStorage()

    monkeypatch.setattr(storage_service, "get_supabase_client", lambda: FakeClient())
    monkeypatch.setattr(storage_service.settings, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(storage_service.settings, "SUPABASE_SERVICE_ROLE_KEY", "server-key")
    monkeypatch.setattr(storage_service.settings, "SUPABASE_STORAGE_BUCKET", "test-bucket")
    monkeypatch.setattr(storage_service.settings, "SUPABASE_PUBLIC_ASSETS_BUCKET", "public-assets")

    result = storage_service.check_storage_ready()

    assert result["ok"] is True
    assert result["configured"] is True
    assert result["bucket"] == "test-bucket"
    assert result["public_assets_bucket"] == "public-assets"
    assert result["uses_server_key"] is True
    assert result["bucket_accessible"] is True
    assert result["objects_listable"] is True
    assert result["bucket_error"] is None
    assert result["list_error"] is None
    assert result["public_assets_bucket_accessible"] is True
    assert result["public_assets_objects_listable"] is True
    assert result["public_assets_bucket_error"] is None
    assert result["public_assets_list_error"] is None
    assert captured["get_bucket"] == ["test-bucket", "public-assets"]
    assert captured["list_calls"] == [
        ("test-bucket", "", {"limit": 1}),
        ("public-assets", "", {"limit": 1}),
    ]


def test_check_storage_ready_reports_sanitized_read_errors(monkeypatch):
    class FakeBucket:
        def list(self, path="", options=None):
            raise PermissionError("sensitive provider response")

    class FakeStorage:
        def get_bucket(self, bucket):
            raise RuntimeError("sensitive provider response")

        def from_(self, bucket):
            return FakeBucket()

    class FakeClient:
        storage = FakeStorage()

    monkeypatch.setattr(storage_service, "get_supabase_client", lambda: FakeClient())
    monkeypatch.setattr(storage_service.settings, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(storage_service.settings, "SUPABASE_SERVICE_ROLE_KEY", "server-key")
    monkeypatch.setattr(storage_service.settings, "SUPABASE_STORAGE_BUCKET", "test-bucket")
    monkeypatch.setattr(storage_service.settings, "SUPABASE_PUBLIC_ASSETS_BUCKET", "public-assets")

    result = storage_service.check_storage_ready()

    assert result["ok"] is False
    assert result["bucket_error"] == "RuntimeError"
    assert result["list_error"] == "PermissionError"
    assert result["public_assets_bucket_error"] == "RuntimeError"
    assert result["public_assets_list_error"] == "PermissionError"
    assert "sensitive provider response" not in str(result)


def test_ops_readiness_fails_when_storage_is_configured_but_inaccessible(monkeypatch):
    class FakeDb:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        def execute(self, statement):
            return None

    monkeypatch.setattr(ops_router, "SessionLocal", lambda: FakeDb())
    monkeypatch.setattr(
        ops_router.storage_service,
        "check_storage_ready",
        lambda: {
            "ok": False,
            "configured": True,
            "bucket": "private-bucket",
            "public_assets_bucket": "public-bucket",
            "uses_server_key": True,
            "bucket_accessible": False,
            "objects_listable": False,
            "bucket_error": "RuntimeError",
            "list_error": "PermissionError",
            "public_assets_bucket_accessible": False,
            "public_assets_objects_listable": False,
            "public_assets_bucket_error": "RuntimeError",
            "public_assets_list_error": "PermissionError",
        },
    )

    result = ops_router.readiness(None)

    assert result["ok"] is False
    assert result["checks"]["database"]["ok"] is True
    assert result["checks"]["storage"]["ok"] is False
    assert result["checks"]["storage"]["configured"] is True
    assert result["checks"]["storage"]["bucket_error"] == "RuntimeError"


def test_storage_client_requires_service_role_key_outside_local(monkeypatch):
    supabase_client._supabase_client = None
    monkeypatch.setattr(supabase_client.settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(supabase_client.settings, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(supabase_client.settings, "SUPABASE_KEY", "anon-key")
    monkeypatch.setattr(supabase_client.settings, "SUPABASE_SERVICE_ROLE_KEY", "")

    try:
        try:
            supabase_client.get_supabase_client()
        except RuntimeError as exc:
            assert "SUPABASE_SERVICE_ROLE_KEY" in str(exc)
        else:
            raise AssertionError("Expected service-role requirement outside local")
    finally:
        supabase_client._supabase_client = None


def test_settings_reject_public_storage_key_outside_local():
    with pytest.raises(ValueError, match="SUPABASE_SERVICE_ROLE_KEY"):
        Settings(
            ENVIRONMENT="staging",
            DATABASE_URL="postgresql://inkora:test@localhost/inkora",
            SECRET_KEY="test-secret",
            BACKEND_URL="https://api.inkora.test",
            FISCAL_ENV="beta",
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_KEY="anon-key",
            SUPABASE_SERVICE_ROLE_KEY="",
        )


def test_storage_client_allows_public_key_only_in_local(monkeypatch):
    sentinel = object()
    captured = {}
    supabase_client._supabase_client = None

    def fake_create_client(url, key):
        captured["url"] = url
        captured["key"] = key
        return sentinel

    monkeypatch.setattr(supabase_client.settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(supabase_client.settings, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(supabase_client.settings, "SUPABASE_KEY", "anon-key")
    monkeypatch.setattr(supabase_client.settings, "SUPABASE_SERVICE_ROLE_KEY", "")
    monkeypatch.setattr(supabase_client, "create_client", fake_create_client)

    try:
        assert supabase_client.get_supabase_client() is sentinel
        assert captured == {
            "url": "https://project.supabase.co",
            "key": "anon-key",
        }
    finally:
        supabase_client._supabase_client = None


@pytest.mark.parametrize("visibility,bucket,scheme,content_type,filename", [
    ("private", "inkora-documents", "r2-private", "application/pdf", "COT-603-xxxx.pdf"),
    ("private", "inkora-documents", "r2-private", "application/zip", "R-F001-1.zip"),
    ("private", "inkora-documents", "r2-private", "application/xml", "F001-1.xml"),
    ("public", "inkora-assets", "r2-public", "image/png", "logo_uuid.png"),
])
def test_r2_upload_reference_contract(fake_r2, visibility, bucket, scheme, content_type, filename):
    reference = storage_service.upload_to_storage(
        b"content", "cotizaciones/tenant_5" if visibility == "private" else "logos", filename,
        content_type, visibility=visibility, allow_overwrite=False,
    )
    folder = "cotizaciones/tenant_5" if visibility == "private" else "logos"
    assert reference == f"{scheme}://{bucket}/{folder}/{filename}"
    assert fake_r2.uploads == [{
        "Bucket": bucket, "Key": f"{folder}/{filename}", "Body": b"content",
        "ContentType": content_type, "IfNoneMatch": "*",
    }]


def test_r2_no_overwrite_is_conditional_and_default_allows_replacement(fake_r2):
    reference = storage_service.upload_to_storage(b"original", "docs", "test.pdf", "application/pdf", allow_overwrite=False)
    with pytest.raises(ClientError, match="PreconditionFailed"):
        storage_service.upload_to_storage(b"replacement", "docs", "test.pdf", "application/pdf", allow_overwrite=False)
    assert storage_service.download_private_storage_reference(reference) == b"original"
    storage_service.upload_to_storage(b"replacement", "docs", "test.pdf", "application/pdf")
    assert "IfNoneMatch" not in fake_r2.uploads[-1]
    assert storage_service.download_private_storage_reference(reference) == b"replacement"


@pytest.mark.parametrize("scheme", ["supabase-private", "r2-private"])
def test_private_reference_parser_accepts_both_contracts(scheme):
    value = f"{scheme}://bucket/cotizaciones/tenant_5/COT-603-xxxx.pdf"
    assert storage_service.parse_private_storage_reference(value) == ("bucket", "cotizaciones/tenant_5/COT-603-xxxx.pdf")
    assert storage_service.is_private_storage_reference(value)


@pytest.mark.parametrize("value", [None, "", "r2-private://bucket", "r2-private:///path", "supabase-private://bucket/", "r2-public://bucket/key", "https://example.test/key"])
def test_private_parser_rejects_incomplete_or_public_references(value):
    assert storage_service.parse_private_storage_reference(value) is None
    assert not storage_service.is_private_storage_reference(value)


@pytest.mark.parametrize("active_provider", ["r2", "supabase"])
def test_reads_and_signatures_follow_reference_provider(fake_r2, monkeypatch, active_provider):
    monkeypatch.setattr(storage_service.settings, "STORAGE_PROVIDER", active_provider)
    path = "cotizaciones/tenant_5/COT-603-xxxx.pdf"
    fake_r2.objects[("inkora-documents", path)] = b"r2-pdf"
    bucket = Mock()
    bucket.download.return_value = b"historical-pdf"
    bucket.create_signed_url.return_value = {"signedURL": "https://supabase.test/signed"}
    client = Mock()
    client.storage.from_.return_value = bucket
    monkeypatch.setattr(storage_service, "get_supabase_client", lambda: client)

    assert storage_service.download_private_storage_reference(f"r2-private://inkora-documents/{path}") == b"r2-pdf"
    assert storage_service.download_private_storage_reference(f"supabase-private://printflow-archivos/{path}") == b"historical-pdf"
    assert storage_service.create_signed_storage_url(f"r2-private://inkora-documents/{path}") == "https://r2.test/signed"
    assert fake_r2.signatures == [("get_object", {"Params": {"Bucket": "inkora-documents", "Key": path}, "ExpiresIn": 3600})]
    assert storage_service.create_signed_storage_url(f"supabase-private://printflow-archivos/{path}", expires_in_seconds=600) == "https://supabase.test/signed"
    bucket.create_signed_url.assert_called_once_with(path, 600)
    client.storage.from_.assert_called_with("printflow-archivos")


def test_resolve_public_asset_urls(fake_r2):
    assert storage_service.resolve_public_asset_url("r2-public://inkora-assets/logos/logo_uuid.png") == "https://assets.test/logos/logo_uuid.png"
    assert storage_service.resolve_public_asset_url("r2-public://inkora-assets/logos/logo con espacio.png") == "https://assets.test/logos/logo%20con%20espacio.png"
    assert storage_service.resolve_public_asset_url(None) is None
    for value in ["https://ref.supabase.co/storage/v1/object/public/inkora-public-assets/logos/old.png", "http://legacy.test/qr.png"]:
        assert storage_service.resolve_public_asset_url(value) == value
        assert storage_service.resolve_storage_download_url(value) == value
    for value in ["r2-public://inkora-assets", "r2-public:///key"]:
        with pytest.raises(ValueError):
            storage_service.resolve_public_asset_url(value)


def test_r2_health_check_keeps_ops_contract(fake_r2):
    result = storage_service.check_storage_ready()
    assert result["ok"] and result["configured"] and result["uses_server_key"]
    assert result["bucket"] == "inkora-documents" and result["public_assets_bucket"] == "inkora-assets"
    assert fake_r2.heads == [{"Bucket": "inkora-documents"}, {"Bucket": "inkora-assets"}]
    assert fake_r2.lists == [{"Bucket": "inkora-documents", "MaxKeys": 1}, {"Bucket": "inkora-assets", "MaxKeys": 1}]
    for prefix in ["", "public_assets_"]:
        assert result[f"{prefix}bucket_accessible"] and result[f"{prefix}objects_listable"]
        assert result[f"{prefix}bucket_error"] is None and result[f"{prefix}list_error"] is None


def test_r2_health_errors_are_sanitized(fake_r2, monkeypatch):
    monkeypatch.setattr(fake_r2, "head_bucket", Mock(side_effect=PermissionError("secret provider response")))
    result = storage_service.check_storage_ready()
    assert not result["ok"] and result["configured"]
    assert result["bucket_error"] == result["public_assets_bucket_error"] == "PermissionError"
    assert "secret provider response" not in str(result)


def test_r2_unconfigured_health_does_not_create_client(fake_r2, monkeypatch):
    monkeypatch.setattr(storage_service.settings, "R2_ACCESS_KEY_ID", "")
    getter = Mock(side_effect=AssertionError("No debe crear cliente sin configuracion"))
    monkeypatch.setattr(storage_service, "get_r2_client", getter)
    result = storage_service.check_storage_ready()
    assert not result["ok"] and not result["configured"]
    assert result["bucket_error"] == "StorageNotConfigured"
    getter.assert_not_called()


def _r2_settings(**overrides):
    return Settings(_env_file=None, **{
        "ENVIRONMENT": "staging", "DATABASE_URL": "sqlite://", "SECRET_KEY": "test-secret",
        "BACKEND_URL": "https://api.staging.test", "STORAGE_PROVIDER": "r2",
        "R2_ACCOUNT_ID": "account", "R2_ACCESS_KEY_ID": "key", "R2_SECRET_ACCESS_KEY": "secret",
        "R2_DOCUMENTS_BUCKET": "inkora-documents", "R2_ASSETS_BUCKET": "inkora-assets",
        "PUBLIC_ASSETS_BASE_URL": "https://assets.test/", "SUPABASE_URL": "",
        "SUPABASE_KEY": "", "SUPABASE_SERVICE_ROLE_KEY": "", **overrides,
    })


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_settings_r2_allows_optional_supabase(environment):
    # FISCAL_ENV explicito: no depender de variables del entorno que corre las pruebas.
    fiscal_env = "production" if environment == "production" else "beta"
    config = _r2_settings(ENVIRONMENT=environment, FISCAL_ENV=fiscal_env)
    assert config.has_storage and config.has_r2_storage and not config.has_supabase_storage
    assert config.PUBLIC_ASSETS_BASE_URL == "https://assets.test"


@pytest.mark.parametrize("variable", ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_DOCUMENTS_BUCKET", "R2_ASSETS_BUCKET", "PUBLIC_ASSETS_BASE_URL"])
def test_settings_r2_requires_active_provider_variables(variable):
    with pytest.raises(ValueError, match=variable):
        _r2_settings(**{variable: ""})


def test_settings_provider_default_and_validation():
    config = Settings(_env_file=None, ENVIRONMENT="test", DATABASE_URL="sqlite://", SECRET_KEY="test")
    assert config.STORAGE_PROVIDER == "supabase"
    assert _r2_settings(STORAGE_PROVIDER=" R2 ").STORAGE_PROVIDER == "r2"
    with pytest.raises(ValueError, match="STORAGE_PROVIDER"):
        _r2_settings(STORAGE_PROVIDER="other")
    with pytest.raises(ValueError, match="PUBLIC_ASSETS_BASE_URL"):
        _r2_settings(PUBLIC_ASSETS_BASE_URL="assets.test")
    with pytest.raises(ValueError, match="buckets distintos"):
        _r2_settings(R2_DOCUMENTS_BUCKET="inkora-assets")


def test_r2_client_is_lazy_singleton_with_required_configuration(monkeypatch):
    monkeypatch.setattr(r2_client, "_r2_client", None)
    for key, value in [("R2_ACCOUNT_ID", "test-account"), ("R2_ACCESS_KEY_ID", "test-key"), ("R2_SECRET_ACCESS_KEY", "test-secret")]:
        monkeypatch.setattr(r2_client.settings, key, value)
    create = Mock(return_value=object())
    monkeypatch.setattr(r2_client.boto3, "client", create)
    assert create.call_count == 0
    assert r2_client.get_r2_client() is r2_client.get_r2_client()
    create.assert_called_once()
    options = create.call_args.kwargs
    assert options["endpoint_url"] == "https://test-account.r2.cloudflarestorage.com"
    assert options["aws_access_key_id"] == "test-key" and options["aws_secret_access_key"] == "test-secret"
    config = options["config"]
    assert config.signature_version == "s3v4" and config.region_name == "auto"
    assert config.s3 == {"addressing_style": "path"}
    assert config.request_checksum_calculation == config.response_checksum_validation == "when_required"


def test_r2_missing_credentials_fail_before_sdk_creation(monkeypatch):
    monkeypatch.setattr(r2_client, "_r2_client", None)
    monkeypatch.setattr(r2_client.settings, "R2_ACCESS_KEY_ID", "")
    create = Mock()
    monkeypatch.setattr(r2_client.boto3, "client", create)
    with pytest.raises(RuntimeError, match="R2_ACCESS_KEY_ID"):
        r2_client.get_r2_client()
    create.assert_not_called()


def test_r2_sdk_accepts_conditional_upload_and_presigns_get_without_network(monkeypatch):
    import boto3
    from botocore.config import Config
    from botocore.stub import Stubber
    from urllib.parse import parse_qs, urlsplit

    client = boto3.client(
        "s3", endpoint_url="https://test-account.r2.cloudflarestorage.com",
        aws_access_key_id="test-key", aws_secret_access_key="test-secret",
        config=Config(signature_version="s3v4", region_name="auto", s3={"addressing_style": "path"},
                      request_checksum_calculation="when_required", response_checksum_validation="when_required"),
    )
    monkeypatch.setattr(storage_service, "get_r2_client", lambda: client)
    monkeypatch.setattr(storage_service.settings, "STORAGE_PROVIDER", "r2")
    monkeypatch.setattr(storage_service.settings, "R2_DOCUMENTS_BUCKET", "inkora-documents")
    try:
        with Stubber(client) as stub:
            stub.add_response("put_object", {"ETag": '"etag"'}, {
                "Bucket": "inkora-documents", "Key": "docs/test.pdf", "Body": b"pdf",
                "ContentType": "application/pdf", "IfNoneMatch": "*",
            })
            reference = storage_service.upload_to_storage(b"pdf", "docs", "test.pdf", "application/pdf", allow_overwrite=False)
            stub.assert_no_pending_responses()
        signed = storage_service.create_signed_storage_url(reference)
        parts = urlsplit(signed)
        assert parts.netloc == "test-account.r2.cloudflarestorage.com"
        assert parts.path == "/inkora-documents/docs/test.pdf"
        assert parse_qs(parts.query)["X-Amz-Expires"] == ["3600"]
        assert parse_qs(parts.query)["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    finally:
        client.close()


def test_sunat_certificate_uses_private_storage_reference(fake_r2, monkeypatch):
    from services.sunat_service import SUNATService

    fake_r2.objects[("inkora-documents", "certificates/tenant_5/cert.p12")] = b"private-certificate"
    assert SUNATService.get_cert_from_storage("r2-private://inkora-documents/certificates/tenant_5/cert.p12") == b"private-certificate"
