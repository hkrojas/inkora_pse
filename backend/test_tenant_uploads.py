from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api_dependencies import get_current_user, get_db, get_db_tenant
from config import settings
from conftest import make_cliente, make_cotizacion, make_tenant, make_user
from routers import tenants as tenants_router
from services import storage_service


def _client_for_user(db_session, user):
    app = FastAPI()
    app.include_router(tenants_router.router)

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_db_tenant] = override_db
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


def test_tenant_asset_upload_limit_is_25mb():
    assert settings.MAX_LOGO_UPLOAD_BYTES == 25 * 1024 * 1024


def test_upload_payment_qr_updates_tenant_payment_qr_without_500(db_session, monkeypatch):
    tenant = make_tenant(db_session, "QR01")
    admin = make_user(db_session, tenant, email="qr-admin@test.com", rol="admin")
    client = _client_for_user(db_session, admin)
    captured = {}

    def fake_upload_to_storage(
        file_bytes,
        folder_name,
        filename,
        content_type,
        *,
        visibility="private",
        allow_overwrite=True,
    ):
        captured.update(
            {
                "file_bytes": file_bytes,
                "folder_name": folder_name,
                "filename": filename,
                "content_type": content_type,
                "visibility": visibility,
                "allow_overwrite": allow_overwrite,
            }
        )
        return f"https://cdn.test/inkora-public-assets/{folder_name}/{filename}"

    monkeypatch.setattr(tenants_router.storage_service, "upload_to_storage", fake_upload_to_storage)

    response = client.post(
        "/users/upload-payment-qr",
        files={"file": ("qr-cobro.png", b"\x89PNG\r\n\x1a\nqr", "image/png")},
    )

    assert response.status_code == 200
    assert captured["folder_name"] == "payment_qrs"
    assert captured["filename"].startswith("payment_qr_")
    assert captured["content_type"] == "image/png"
    assert captured["visibility"] == "public"
    assert captured["allow_overwrite"] is False

    body = response.json()
    db_session.refresh(tenant)
    assert body["url"].startswith("https://cdn.test/inkora-public-assets/payment_qrs/payment_qr_")
    assert tenant.payment_qr_filename == body["url"]


def test_upload_payment_qr_invalidates_cached_quotation_pdfs(db_session, monkeypatch):
    tenant = make_tenant(db_session, "QR02")
    admin = make_user(db_session, tenant, email="qr-admin-2@test.com", rol="admin")
    cliente = make_cliente(db_session, tenant, "QR02")
    quote = make_cotizacion(db_session, tenant, admin, cliente)
    quote.sunat_pdf_url = "supabase-private://inkora-private/cotizaciones/tenant_1/COT-000001.pdf"
    db_session.commit()
    client = _client_for_user(db_session, admin)

    def fake_upload_to_storage(
        file_bytes,
        folder_name,
        filename,
        content_type,
        *,
        visibility="private",
        allow_overwrite=True,
    ):
        return f"https://cdn.test/inkora-public-assets/{folder_name}/{filename}"

    monkeypatch.setattr(tenants_router.storage_service, "upload_to_storage", fake_upload_to_storage)

    response = client.post(
        "/users/upload-payment-qr",
        files={"file": ("qr-cobro.png", b"\x89PNG\r\n\x1a\nqr", "image/png")},
    )

    assert response.status_code == 200
    db_session.refresh(quote)
    assert quote.sunat_pdf_url is None


def test_upload_logo_updates_tenant_logo_without_500(db_session, monkeypatch):
    tenant = make_tenant(db_session, "LG01")
    admin = make_user(db_session, tenant, email="logo-admin@test.com", rol="admin")
    client = _client_for_user(db_session, admin)
    captured = {}

    def fake_upload_to_storage(
        file_bytes,
        folder_name,
        filename,
        content_type,
        *,
        visibility="private",
        allow_overwrite=True,
    ):
        captured.update(
            {
                "file_bytes": file_bytes,
                "folder_name": folder_name,
                "filename": filename,
                "content_type": content_type,
                "visibility": visibility,
                "allow_overwrite": allow_overwrite,
            }
        )
        return f"https://cdn.test/inkora-public-assets/{folder_name}/{filename}"

    monkeypatch.setattr(tenants_router.storage_service, "upload_to_storage", fake_upload_to_storage)

    response = client.post(
        "/users/upload-logo",
        files={"file": ("logo.png", b"\x89PNG\r\n\x1a\nlogo", "image/png")},
    )

    assert response.status_code == 200
    assert captured["folder_name"] == "logos"
    assert captured["filename"].startswith("logo_")
    assert captured["content_type"] == "image/png"
    assert captured["visibility"] == "public"
    assert captured["allow_overwrite"] is False

    body = response.json()
    db_session.refresh(tenant)
    assert body["url"].startswith("https://cdn.test/inkora-public-assets/logos/logo_")
    assert tenant.logo_filename == body["url"]


@pytest.mark.parametrize("asset", ["logo", "payment-qr"])
def test_r2_upload_persists_reference_and_api_returns_resolved_url(db_session, monkeypatch, asset):
    tenant = make_tenant(db_session, "R201")
    admin = make_user(db_session, tenant, email="r2-admin@test.com", rol="admin")
    client = _client_for_user(db_session, admin)
    monkeypatch.setattr(settings, "STORAGE_PROVIDER", "r2")
    monkeypatch.setattr(settings, "R2_ASSETS_BUCKET", "inkora-assets")
    monkeypatch.setattr(settings, "PUBLIC_ASSETS_BASE_URL", "https://assets.test/")
    uploads = []

    class FakeR2:
        def put_object(self, **kwargs):
            uploads.append(kwargs)

    monkeypatch.setattr(storage_service, "get_r2_client", lambda: FakeR2())
    response = client.post(f"/users/upload-{asset}", files={"file": ("asset.png", b"\x89PNG\r\n\x1a\nasset", "image/png")})
    assert response.status_code == 200
    uploaded = uploads[0]
    path = uploaded["Key"]
    assert uploaded["Bucket"] == "inkora-assets"
    assert uploaded["IfNoneMatch"] == "*" and uploaded["ContentType"] == "image/png"
    public_url = f"https://assets.test/{path}"
    assert response.json() == {"url": public_url}
    db_session.refresh(tenant)
    if asset == "logo":
        assert tenant.logo_filename == f"r2-public://inkora-assets/{path}"
    else:
        assert tenant.bank_accounts[-1]["url"] == f"r2-public://inkora-assets/{path}"
        assert tenant.payment_qr_filename == public_url
    read = client.get("/tenant/")
    assert read.status_code == 200
    assert read.json()["logo_filename" if asset == "logo" else "payment_qr_filename"] == public_url
    if asset != "logo":
        assert read.json()["bank_accounts"][-1]["url"] == public_url
        # La serializacion no sustituye las referencias en el modelo ORM.
        assert tenant.bank_accounts[-1]["url"].startswith("r2-public://")
