"""Medición sintética local; no accede a red, credenciales ni bases reales.

Ejecutar desde la raíz: python scripts/measure_pdf_memory.py --count 30
Cada tipo se mide en un proceso nuevo; RSS muestreado cada 5 ms (psutil).
El script queda fuera de la lista positiva de release_guard.
"""
import argparse
import gc
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import patch


def measure(kind, count, sample_dir=None):
    # Valores exclusivamente sintéticos antes de cargar settings (sin .env).
    os.environ.update(ENVIRONMENT="test", DATABASE_URL="sqlite://", SECRET_KEY="pdf-benchmark-synthetic")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    import psutil
    import qrcode
    from PIL import Image, ImageDraw
    from services import pdf_generator

    # Textura reproducible con detalle y transparencia: no pretende copiar un tenant real.
    import random
    rng = random.Random(2026)
    texture = Image.frombytes("L", (756, 378), rng.randbytes(756 * 378))
    logo = texture.resize((3024, 1512), Image.Resampling.NEAREST).convert("RGBA")
    logo.putalpha(240)
    ImageDraw.Draw(logo).text((200, 600), "INKORA SYNTHETIC", fill="navy", stroke_width=3)
    qr = qrcode.make("https://example.test/pago/sintetico").convert("RGBA").resize((720, 720), Image.Resampling.NEAREST)
    assets = {}
    for name, image in (("logo", logo), ("qr", qr)):
        with io.BytesIO() as buf:
            image.save(buf, format="PNG")
            assets[f"https://benchmark.invalid/{name}.png"] = buf.getvalue()
        image.close()
    texture.close()
    del logo, qr, texture
    tenant = NS(primary_color="#004aad", business_ruc="20123456789", logo_filename="https://benchmark.invalid/logo.png",
                business_name="Empresa sintética SAC", business_address="Dirección sintética", business_phone="999999999",
                bank_accounts=[{"tipo": "payment_qr_image", "url": "https://benchmark.invalid/qr.png"}],
                pdf_note_1="Medición local", pdf_note_2="", pdf_note_1_color="#000000")
    doc = NS(cliente=NS(razon_social="Cliente sintético", tipo_documento="6", numero_documento="20999999999", direccion="Lima"),
             items=[NS(descripcion="Producto sintético", cantidad=1, precio_unitario=118)], moneda="PEN",
             serie="COT" if kind == "cotizacion" else "F001", correlativo=1, created_at=datetime(2026, 11, 1),
             tipo_comprobante="01", estado="aceptado", total=118, igv=18, subtotal=100)
    pdf_generator._load_remote_logo_bytes.cache_clear()
    process = psutil.Process()
    gc.collect()
    before = process.memory_info().rss
    peak = [before]
    stop = threading.Event()

    def sample():
        while not stop.wait(0.005):
            peak[0] = max(peak[0], process.memory_info().rss)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    sizes = []
    def download(url, **kwargs):
        return NS(status_code=200, content=assets[url], raise_for_status=lambda: None)
    try:
        with patch.object(pdf_generator.requests, "get", side_effect=download), patch.object(pdf_generator.storage_service, "r2_public_asset_path", return_value=None):
            for index in range(count):
                buf = pdf_generator.create_pdf_buffer(doc, tenant, "cotizacion" if kind == "cotizacion" else "comprobante")
                sizes.append(len(buf.getvalue()))
                if sample_dir and index == 0:
                    destination = Path(sample_dir)
                    destination.mkdir(parents=True, exist_ok=True)
                    (destination / f"{kind}.pdf").write_bytes(buf.getvalue())
                buf.close()
        gc.collect()
        after = process.memory_info().rss
        peak[0] = max(peak[0], after)
    finally:
        stop.set()
        sampler.join()
    return dict(tipo=kind, n=count, pdf_mean_bytes=sum(sizes) / count,
                rss_before_mib=before / 2**20, rss_after_mib=after / 2**20, rss_peak_mib=peak[0] / 2**20)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=30)
    parser.add_argument("--kind", choices=["cotizacion", "factura"])
    parser.add_argument("--sample-dir", help="Directorio opcional para inspeccionar el primer PDF sintético de cada lote")
    args = parser.parse_args()
    if args.count < 1:
        parser.error("count debe ser positivo")
    if args.kind:
        print(json.dumps(measure(args.kind, args.count, args.sample_dir)))
    else:
        results = []
        for kind in ("cotizacion", "factura"):
            command = [sys.executable, __file__, "--count", str(args.count), "--kind", kind]
            if args.sample_dir:
                command.extend(["--sample-dir", args.sample_dir])
            result = subprocess.run(command, check=True, capture_output=True, text=True)
            results.append(json.loads(result.stdout.strip().splitlines()[-1]))
        print(json.dumps(results, indent=2))
