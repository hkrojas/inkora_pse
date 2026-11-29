import pytest

from config import settings
from schemas.guias import GuiaRemisionListResponse
from services import storage_service


def test_r2_private_rechaza_bucket_distinto_al_de_documentos(monkeypatch):
    monkeypatch.setattr(settings, "R2_DOCUMENTS_BUCKET", "inkora-documents")
    with pytest.raises(ValueError):
        storage_service.create_signed_storage_url("r2-private://inkora-assets/logos/a.png")
    with pytest.raises(ValueError):
        storage_service.download_private_storage_reference("r2-private://otro-bucket/a.pdf")


def test_guia_no_expone_referencias_privadas(monkeypatch):
    monkeypatch.setattr(
        storage_service, "resolve_storage_download_url",
        lambda value, **_: "https://firmada.example/a.pdf" if value.startswith("r2-private://") else value,
    )
    guia = GuiaRemisionListResponse.model_construct(
        sunat_pdf_url="r2-private://inkora-documents/guias/a.pdf",
        sunat_xml_url="https://smartpse.example/a.xml",
        sunat_cdr_url=None,
    )
    data = guia.model_dump(include={"sunat_pdf_url", "sunat_xml_url", "sunat_cdr_url"})
    assert data == {
        "sunat_pdf_url": "https://firmada.example/a.pdf",
        "sunat_xml_url": "https://smartpse.example/a.xml",
        "sunat_cdr_url": None,
    }
