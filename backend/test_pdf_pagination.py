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
        for k in (3, 4, 5, 6):
            assert text.count(f'LINEA {k} texto') == sum(1 for i in range(n) if (3, 4, 5, 6)[i % 4] >= k)


def test_descripcion_patologica():
    with render(1, descriptions=['<br/>'.join(f'LINEA {j} & detalle' for j in range(40))]) as pdf:
        assert len(pdf) >= 1
        assert "IT0001" in "\n".join(p.get_text() for p in pdf)


def test_sin_items():
    with render(0) as pdf:
        assert len(pdf) == 1
        assert 'OP. GRAVADAS' in pdf[0].get_text()


@pytest.mark.parametrize('lines', [12, 20, 40])
def test_fila_alta_y_resumen(lines):
    description = '\n'.join(f'LINEA {j}: Bolsa de papel kraft natural de alta resistencia con impresion offset a todo color en una cara' for j in range(1, lines + 1))
    with render(1, descriptions=[description]) as pdf:
        texts = [page.get_text() for page in pdf]
        assert 'OP. GRAVADAS' in texts[-1]
        assert 'IT0001' in ''.join(texts)
        if lines == 12:
            assert [int('IT0001' in text) for text in texts] == [1, 0]
            assert 'IT0001' in texts[0] and 'CONTINUACIÓN' in texts[-1]
        if lines == 20:
            assert 'continúa en la página siguiente' in texts[0]
            assert 'LINEA 20:' in texts[1]


def test_geometria_y_pie_cotizacion():
    with render(40) as pdf:
        for i, page in enumerate(pdf):
            number = page.search_for(f'Página {i+1} de {len(pdf)}')[0]
            assert page.rect.height - number.y1 >= .35 * 72 / 2.54
            content = [b for b in page.get_text('blocks') if b[4].strip() and 'Página ' not in b[4]]
            assert max(b[3] for b in content) < number.y0
            if i:
                assert page.search_for('CONTINUACIÓN')[0].y1 < page.search_for('DESCRIPCIÓN')[0].y0
    with render(25, 'quote') as pdf:
        texts = [page.get_text() for page in pdf]
        assert all('Condiciones sujetas' not in text for text in texts[:-1])
        assert 'Condiciones sujetas' in texts[-1]


def test_logo_con_y():
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet
    company = dict(name='PAPELERIA Y GRAFICA & ASOCIADOS', logo_source=None)
    logo = pdf_generator._build_logo_block(company, colors.blue, 100, getSampleStyleSheet()['Normal'])
    assert logo.getPlainText() == 'PAPELERIA Y GRAFICA & ASOCIADOS'


def test_rendimiento_80_items():
    from time import perf_counter
    start = perf_counter()
    with render(80) as pdf:
        assert len(pdf) > 1
    assert perf_counter() - start < 3


@pytest.mark.parametrize('count', [40, 80])
def test_xml_40_items(count):
    from test_pdf_generator import SAMPLE_INVOICE_XML
    import re
    row = re.search(r'<cac:InvoiceLine>.*?</cac:InvoiceLine>', SAMPLE_INVOICE_XML, re.S).group()
    rows = ''.join(row.replace('ITEM-001', f'XML-{i:04d}') for i in range(1, count + 1))
    xml = SAMPLE_INVOICE_XML.replace(row, rows)
    doc = make_document(0)
    doc.sunat_xml_content = xml
    with pymupdf.open(stream=pdf_generator.create_comprobante_pdf(doc, make_tenant()).getvalue(), filetype='pdf') as pdf:
        text = '\n'.join(page.get_text() for page in pdf)
        assert all(text.count(f'XML-{i:04d}') == 1 for i in range(1, count + 1))


def test_razon_social_y_monto_extensos():
    doc = make_document(25)
    doc.items[0].precio_unitario = 123456789.99
    tenant = make_tenant(business_name='EMPRESA INDUSTRIAL COMERCIAL Y SERVICIOS GENERALES DE IMPRESION GRAFICA DEL PERU SOCIEDAD ANONIMA CERRADA')
    with pymupdf.open(stream=pdf_generator.create_comprobante_pdf(doc, tenant).getvalue(), filetype='pdf') as pdf:
        assert 'CONTINUACIÓN' in pdf[1].get_text()
        assert 'SON:' in pdf[-1].get_text()


def test_chunk_sintetico_no_equilibra():
    chunks, separate = pdf_generator._paginate_rows([1] * 10, 5, 5, 1)
    assert list(map(len, chunks)) == [5, 4, 1]
    assert not separate
    chunks, separate = pdf_generator._paginate_rows([1] * 40, 16, 23, 7)
    assert list(map(len, chunks)) == [16, 23, 1]
    assert not separate
    chunks, separate = pdf_generator._paginate_rows([1] * 80, 16, 23, 7)
    assert list(map(len, chunks)) == [16, 23, 23, 17, 1]
    assert not separate
    assert pdf_generator._paginate_rows([], 10, 10, 2) == ([[]], False)


def test_texto_usuario_escapado_en_pdf():
    doc = make_document(1, descriptions=['AT&T Caja <grande> Caja <grande'])
    doc.cliente.razon_social = 'AT&T'
    doc.cliente.direccion = 'Caja <grande>'
    tenant = make_tenant(business_name='PAPELERIA P&G Y ASOCIADOS')
    with pymupdf.open(stream=pdf_generator.create_comprobante_pdf(doc, tenant).getvalue(), filetype='pdf') as pdf:
        text = ''.join(p.get_text() for p in pdf)
        assert text.replace('\n', ' ').count('PAPELERIA P&G Y ASOCIADOS') == 2
        assert 'AT&T' in text and 'Caja <grande>' in text and 'Caja <grande' in text
        assert 'AT&T;' not in text


def test_xml_entidades_escapadas():
    from test_pdf_generator import SAMPLE_INVOICE_XML
    doc = make_document(0)
    doc.sunat_xml_content = SAMPLE_INVOICE_XML.replace('ITEM XML', 'AT&amp;T Caja &lt;grande&gt;')
    with pymupdf.open(stream=pdf_generator.create_comprobante_pdf(doc, make_tenant()).getvalue(), filetype='pdf') as pdf:
        text = ''.join(p.get_text() for p in pdf)
        assert 'AT&T' in text and 'Caja <grande>' in text


def test_truncado_ascii_y_codigo():
    desc = '\n'.join(f'LINEA {i}: texto largo de descripcion de producto para verificar truncado' for i in range(150))
    with render(1, descriptions=[desc]) as pdf:
        text = ''.join(p.get_text() for p in pdf)
        assert 'IT0001' in text and '...' in text and '\ufffd' not in text


def test_nombre_empresa_8000_caracteres():
    doc = make_document(25)
    with pymupdf.open(stream=pdf_generator.create_comprobante_pdf(doc, make_tenant(business_name='A' * 8000)).getvalue(), filetype='pdf') as pdf:
        assert len(pdf) > 1 and 'CONTINUACI\u00d3N' in pdf[1].get_text()
        assert '...' in pdf[1].get_text()


def test_usd_y_descripciones_vacias():
    doc = make_document(40, descriptions=['', ' ', 'Producto'])
    doc.moneda = 'USD'
    with pymupdf.open(stream=pdf_generator.create_comprobante_pdf(doc, make_tenant()).getvalue(), filetype='pdf') as pdf:
        text = ''.join(p.get_text() for p in pdf)
        assert all(text.count(f'IT{i:04d}') == 1 for i in range(1, 41))
        assert 'DOLARES AMERICANOS' in text


def test_cotizacion_sin_items():
    with render(0, 'quote') as pdf:
        assert len(pdf) == 1 and 'OP. GRAVADAS' in pdf[0].get_text()


def test_ruc_unidad_y_numero_escapados():
    doc = make_document(25)
    doc.items[0].unidad_medida = 'AT&T'
    doc.serie = 'A&amp;B'
    tenant = make_tenant(business_ruc='R&D')
    with pymupdf.open(stream=pdf_generator.create_comprobante_pdf(doc, tenant).getvalue(), filetype='pdf') as pdf:
        texts = [p.get_text() for p in pdf]
        assert len(texts) > 1
        assert 'AT&T' in texts[0] and 'AT&T;' not in texts[0]
        assert 'RUC R&D' in texts[0] and 'RUC: R&D' in texts[0] and 'R&D;' not in ''.join(texts)
        assert 'A&B-000123' in texts[0] and 'A&B-000123' in texts[1] and '&amp;' not in ''.join(texts)


def test_xml_no_decodifica_dos_veces():
    from test_pdf_generator import SAMPLE_INVOICE_XML
    doc = make_document(0)
    doc.sunat_xml_content = SAMPLE_INVOICE_XML.replace('ITEM XML', 'AT&amp;amp;T')
    with pymupdf.open(stream=pdf_generator.create_comprobante_pdf(doc, make_tenant()).getvalue(), filetype='pdf') as pdf:
        assert 'AT&amp;T' in ''.join(p.get_text() for p in pdf)
