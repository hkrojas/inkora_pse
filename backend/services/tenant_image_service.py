"""Imágenes del tenant acotadas antes de almacenarlas o decodificarlas en ReportLab."""
import io
from contextlib import ExitStack

from PIL import Image, ImageOps, UnidentifiedImageError


LOGO_MAX_SIZE = 600
PAYMENT_QR_MAX_SIZE = 400
# Límite explícito previo a load/verify: como máximo 64 MB de píxeles RGBA.
MAX_IMAGE_PIXELS = 16_000_000


def normalize_tenant_image(content: bytes, max_size: int = LOGO_MAX_SIZE) -> bytes:
    """Devuelve PNG sin metadatos, sin ampliar, conservando proporción y alfa.

    600 px en 151 pt son 286 dpi; 400 px en el QR de cobro (93.6 pt)
    son 308 dpi. PNG evita pérdidas en texto y módulos de QR, incluso sin alfa.
    No se cachean ni los bytes originales ni los objetos Pillow decodificados.
    """
    if max_size not in (LOGO_MAX_SIZE, PAYMENT_QR_MAX_SIZE):
        raise ValueError("Límite de imagen no permitido.")
    try:
        with Image.open(io.BytesIO(content)) as source:
            if source.width * source.height > MAX_IMAGE_PIXELS:
                raise ValueError("La imagen excede el límite de 16 megapíxeles.")
            if source.format not in {"PNG", "JPEG", "WEBP"}:
                raise ValueError("Formato de imagen no permitido.")
            source.verify()
        with ExitStack() as stack:
            source = stack.enter_context(Image.open(io.BytesIO(content)))
            # Reducir antes de las copias de orientación/conversión evita mantener
            # varias superficies RGBA a resolución completa simultáneamente.
            if source.mode == "P" or "transparency" in source.info:
                source = stack.enter_context(source.convert("RGBA" if "transparency" in source.info else "RGB"))
            source.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
            with ImageOps.exif_transpose(source) as oriented:
                has_alpha = "A" in oriented.getbands() or "transparency" in oriented.info
                with oriented.convert("RGBA" if has_alpha else "RGB") as image:
                    # No propagar EXIF/ICC ni metadatos arbitrarios al PNG.
                    image.info.clear()
                    with io.BytesIO() as output:
                        image.save(output, format="PNG")
                        return output.getvalue()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("La imagen excede el límite de píxeles permitido.") from exc
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ValueError("Imagen inválida o dañada.") from exc
