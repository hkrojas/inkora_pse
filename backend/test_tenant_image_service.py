import io
import struct
import zlib
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

from services import pdf_generator
from services.tenant_image_service import normalize_tenant_image


def png(size, mode="RGBA"):
    with io.BytesIO() as buf:
        with Image.new(mode, size, (20, 80, 160, 128) if mode == "RGBA" else "blue") as image:
            image.save(buf, format="PNG")
        return buf.getvalue()


@pytest.mark.parametrize("size,limit,expected", [((3024, 1512), 600, (600, 300)), ((720, 720), 400, (400, 400)), ((100, 300), 600, (100, 300)), ((600, 1200), 600, (300, 600))])
def test_normalize_preserves_aspect_alpha_and_does_not_upscale(size, limit, expected):
    result = normalize_tenant_image(png(size), limit)
    with Image.open(io.BytesIO(result)) as image:
        assert image.size == expected
        assert image.format == "PNG"
        assert image.mode == "RGBA"
        assert image.getpixel((0, 0))[3] == 128
        assert not image.info


def test_palette_transparency_survives():
    with Image.open(io.BytesIO(png((1200, 600), "RGB"))) as source:
        image = source.convert("P")
        with io.BytesIO() as buf:
            image.save(buf, format="PNG", transparency=image.getpixel((0, 0)))
            result = normalize_tenant_image(buf.getvalue())
    with Image.open(io.BytesIO(result)) as normalized:
        assert normalized.mode == "RGBA"
        assert normalized.size == (600, 300)
        assert normalized.getextrema()[3] == (0, 0)


@pytest.mark.parametrize("content", [b"", b"invalid", b"\x89PNG\r\n\x1a\n", png((50, 50))[:40]])
def test_invalid_and_truncated_images_rejected(content):
    with pytest.raises(ValueError, match="inválida"):
        normalize_tenant_image(content)


def giant_png():
    # Encabezado válido de 20 MP sin asignar/decodificar los píxeles.
    content = png((10, 10))
    header = struct.pack(">II", 5000, 4000) + content[24:29]
    return content[:16] + header + struct.pack(">I", zlib.crc32(b"IHDR" + header)) + content[33:]


def test_giant_rejected_before_decode(monkeypatch):
    content = giant_png()
    load = Mock(side_effect=AssertionError("No debe decodificar"))
    monkeypatch.setattr(Image.Image, "load", load)
    with pytest.raises(ValueError, match="16 megapíxeles"):
        normalize_tenant_image(content)
    load.assert_not_called()


def test_pillow_bomb_is_reported_as_validation_error(monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1)
    with pytest.raises(ValueError, match="píxeles"):
        normalize_tenant_image(png((10, 10)))


def test_exif_orientation_and_rgb_preserved_without_metadata():
    with Image.new("RGB", (1200, 600), "blue") as source, io.BytesIO() as buf:
        exif = Image.Exif()
        exif[274] = 6
        source.save(buf, format="JPEG", exif=exif)
        result = normalize_tenant_image(buf.getvalue())
    with Image.open(io.BytesIO(result)) as image:
        assert image.size == (300, 600)
        assert image.mode == "RGB"
        assert not image.getexif()


def test_unsupported_format_is_rejected():
    with Image.new("RGB", (20, 20)) as image, io.BytesIO() as buf:
        image.save(buf, format="GIF")
        with pytest.raises(ValueError, match="Formato"):
            normalize_tenant_image(buf.getvalue())


def test_cache_contains_only_reduced_bytes_and_is_bounded(monkeypatch):
    original = png((3024, 1512))
    get = Mock(return_value=SimpleNamespace(status_code=200, content=original, raise_for_status=lambda: None))
    monkeypatch.setattr(pdf_generator.requests, "get", get)
    monkeypatch.setattr(pdf_generator.storage_service, "r2_public_asset_path", lambda url: None)
    cached = pdf_generator._load_remote_logo_bytes
    cached.cache_clear()
    try:
        for number in range(12):
            result = cached(f"https://example.test/{number}.png")
            with Image.open(io.BytesIO(result)) as image:
                assert image.size == (600, 300)
            assert len(result) < len(original)
        assert cached.cache_info().currsize == cached.cache_info().maxsize == 8
        cached("https://example.test/11.png")
        assert get.call_count == 12
        cached("https://example.test/0.png")
        assert get.call_count == 13
    finally:
        cached.cache_clear()


def test_local_logo_and_qr_reduced_without_distorting(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logos").mkdir()
    (tmp_path / "logos" / "logo.png").write_bytes(png((1000, 1000)))
    logo = pdf_generator._load_logo(SimpleNamespace(logo_filename="logo.png"))
    assert (logo.imageWidth, logo.imageHeight) == (600, 600)
    assert (logo.drawWidth, logo.drawHeight) == (76, 76)
    qr_path = tmp_path / "qr.png"
    qr_path.write_bytes(png((720, 360)))
    table = pdf_generator._build_uploaded_payment_qr_flowable([{"tipo": "payment_qr_image", "url": str(qr_path)}], 90, 100)
    qr = table._cellvalues[0][0]
    assert (qr.imageWidth, qr.imageHeight) == (400, 200)
    assert (qr.drawWidth, qr.drawHeight) == (90, 45)
