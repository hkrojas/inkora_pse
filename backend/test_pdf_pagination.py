from datetime import datetime
from types import SimpleNamespace

import pymupdf
import pytest

from services import pdf_generator


def make_tenant(**kw):
    data = dict(primary_color='#004aad', business_ruc='20606751509', logo_filename=None,
                business_name='PAPELERIA GRAFICA Y PUBLICITARIA SAC.', business_address='AV. LIMA 123',
                business_phone='949985395', business_email='ventas@test', bank_accounts=[],
                pdf_note_1='Nota comercial', pdf_note_2=None)
    data.update(kw)
    return SimpleNamespace(**data)


def make_document(n, kind='01', descriptions=None):
    items = [SimpleNamespace(codigo=f'IT{i:04d}', descripcion=(descriptions[(i-1) % len(descriptions)] if descriptions else f'Bolsa de papel kraft N{i} con impresion a un color en una cara'), cantidad=1000, precio_unitario=0.27, unidad_medida='NIU') for i in range(1, n+1)]
    return SimpleNamespace(cliente=SimpleNamespace(razon_social='CLIENTE SAC', tipo_documento='6', numero_documento='20111111111', direccion='LIMA'), items=items, moneda='PEN', serie='F001', correlativo=123, fecha_emision=datetime(2026,12,5), created_at=datetime(2026,12,5), tipo_comprobante=kind)


def render(n, kind='01', descriptions=None):
    doc = make_document(n, kind, descriptions)
    buf = pdf_generator.generar_pdf_cotizacion(doc, make_tenant()) if kind == 'quote' else pdf_generator.create_comprobante_pdf(doc, make_tenant())
    return pymupdf.open(stream=buf.getvalue(), filetype='pdf')


@pytest.mark.parametrize('kind,n', [('01',n) for n in (1,10,15,17,18,20,24,25,40,80)] + [('03',40),('07',25),('08',25)] + [('quote',n) for n in (3,10,15,20,25)])
def test_paginacion_conserva_items_y_resumen(kind, n):
    with render(n, kind) as pdf:
        texts = [p.get_text() for p in pdf]
        combined = '\n'.join(texts)
        positions = [combined.index(f'IT{i:04d}') for i in range(1,n+1)]
        assert positions == sorted(positions)
        assert all(combined.count(f'IT{i:04d}') == 1 for i in range(1,n+1))
        assert all(any(f'IT{i:04d}' in text for i in range(1,n+1)) for text in texts)
        assert 'OP. GRAVADAS' in texts[-1] and 'SON:' in texts[-1]
        if kind != 'quote':
            assert 'www.sunat.gob.pe' in texts[-1]
        for index, text in enumerate(texts):
            assert 'DESCRIPCI' in text
            if len(texts) > 1:
                assert f'Página {index+1} de {len(texts)}' in text
                if index:
                    assert 'CONTINUACIÓN' in text and '20606751509' in text
            else:
                assert 'Página 1 de 1' not in text


@pytest.mark.parametrize('n', [5,15])
def test_descripciones_multilinea(n):
    descriptions = ['<br/>'.join(f'LINEA {j} texto' for j in range(1,k+1)) for k in (3,4,5,6)]
    with render(n, descriptions=descriptions) as pdf:
        text = '\n'.join(p.get_text() for p in pdf)
        assert 'LINEA 3 texto' in text and 'LINEA 6 texto' in text


def test_descripcion_patologica():
    with render(1, descriptions=['<br/>'.join(f'LINEA {j} & detalle' for j in range(40))]) as pdf:
        assert len(pdf) >= 1
