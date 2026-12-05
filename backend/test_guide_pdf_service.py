from datetime import datetime
import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from reportlab.lib.units import cm

from services import guide_pdf_service


SUNAT_QR_URL = (
    "https://e-factura.sunat.gob.pe/v1/contribuyente/gre/comprobantes/descargaqr"
    "?hashqr=/tcJ/QNiVAdtOt8ZmMNJEgnYeGN+DATOS+SINTETICOS="
)

CDR_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<ApplicationResponse xmlns="urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2">
  <cac:ReceiverParty><cac:PartyIdentification><cbc:ID>20606751509</cbc:ID></cac:PartyIdentification></cac:ReceiverParty>
  <cac:DocumentResponse>
    <cac:Response>
      <cbc:ReferenceID>T001-000001</cbc:ReferenceID>
      <cbc:ResponseCode>0</cbc:ResponseCode>
      <cbc:Description>El Comprobante numero T001-000001, ha sido aceptado</cbc:Description>
    </cac:Response>
    <cac:DocumentReference>
      <cbc:ID>T001-000001</cbc:ID>
      <cbc:DocumentDescription>{SUNAT_QR_URL}</cbc:DocumentDescription>
    </cac:DocumentReference>
  </cac:DocumentResponse>
</ApplicationResponse>
"""

SIGNED_GRE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<DespatchAdvice xmlns="urn:oasis:names:specification:ubl:schema:xsd:DespatchAdvice-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2">
  <cbc:ID>T009-77</cbc:ID>
  <cbc:IssueDate>2026-09-16</cbc:IssueDate>
  <cbc:IssueTime>15:45:12</cbc:IssueTime>
  <cbc:DespatchAdviceTypeCode>09</cbc:DespatchAdviceTypeCode>
  <cac:DespatchSupplierParty><cac:Party>
    <cac:PartyIdentification><cbc:ID>20606751509</cbc:ID></cac:PartyIdentification>
    <cac:PartyLegalEntity><cbc:RegistrationName>PAPELERIA XML SAC</cbc:RegistrationName></cac:PartyLegalEntity>
  </cac:Party></cac:DespatchSupplierParty>
</DespatchAdvice>
"""


def _tenant():
    return SimpleNamespace(
        business_name="PAPELERIA GRAFICA Y PUBLICITARIA SAC.",
        business_ruc="20606751509",
        business_address="AV. ALFONSO UGARTE 252 INT. 1023, LIMA",
        business_phone="999999999",
        business_email="ventas@papeleriagyp.test",
        primary_color="#004AAD",
        logo_filename=None,
    )


def _item(index=1):
    return SimpleNamespace(
        cantidad="1.0000",
        unidad_medida="NIU",
        codigo_producto=f"PROD-{index:03d}",
        descripcion=f"CB MAS UNA COPIA TAMAÑO A4 - LÍNEA {index}",
    )


def _guide(**overrides):
    values = {
        "tipo_documento": "09",
        "serie": "T001",
        "correlativo": 1,
        "fecha_emision": datetime(2026, 9, 17, 9, 0),
        "fecha_traslado": datetime(2026, 9, 18, 8, 0),
        "estado": "pendiente_smartpse",
        "provider_response": {},
        "sunat_hash": None,
        "cotizacion": SimpleNamespace(document_number="FA01-000178", serie="FA01", correlativo=178, tipo_comprobante="01", cliente=None),
        "fiscal_document_id": 1,
        "goods_invoice_reference": None,
        "related_guide": None,
        "external_gre_reference": None,
        "cliente": SimpleNamespace(
            razon_social="CONTIPAPERSA S.A.C.",
            nombre=None,
            numero_documento="20602861091",
            direccion="CAL. LAS ACACIAS MZA. I LOTE. 5",
        ),
        "cliente_nombre": "CONTIPAPERSA S.A.C.",
        "cliente_documento": "20602861091",
        "destinatario_razon_social": "CONTIPAPERSA S.A.C.",
        "destinatario_nro_doc": "20602861091",
        "motivo_traslado": "01",
        "descripcion_motivo": "VENTA",
        "modalidad_traslado": "02",
        "fecha_entrega_transportista": None,
        "indicador_m1_l": False,
        "registrar_vehiculo_transportista": False,
        "transportista_acuerdo_confirmado_at": None,
        "observaciones": None,
        "internal_order_number": None,
        "peso_bruto_total": "1.000",
        "unidad_medida_peso": "KGM",
        "numero_bultos": 1,
        "partida_ubigeo": "150101",
        "partida_direccion": "AV. ALFONSO UGARTE 252 INT. 1023, LIMA",
        "partida_codigo_local": None,
        "llegada_ubigeo": "150118",
        "llegada_direccion": "CAL. LAS ACACIAS MZA. I LOTE. 5, LURIGANCHO",
        "llegada_codigo_local": None,
        "num_contenedor": None,
        "cod_puerto": None,
        "transportista_razon_social": None,
        "transportista_ruc": None,
        "transportista_nro_mtc": None,
        "vehiculo_placa": "ABC123",
        "vehiculo_nro_circulacion": None,
        "conductor_tipo_doc": "1",
        "conductor_nro_doc": "72758912",
        "conductor_nombres": "ANA",
        "conductor_apellidos": "ROJAS",
        "conductor_licencia": "Q12345678",
        "items": [_item()],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_pdf_guia_pendiente_usa_diseno_inkora_y_estado_humano():
    pdf_bytes = guide_pdf_service.build_guide_pdf(_guide(), _tenant())

    assert pdf_bytes.startswith(b"%PDF")
    assert len(pdf_bytes) > 3_500
    assert guide_pdf_service._STATUS_META["pendiente_smartpse"] == (
        "PENDIENTE DE ACEPTACIÓN",
        "PENDIENTE DE ACEPTACIÓN",
    )
    assert guide_pdf_service._invoice_reference(_guide()) == "FA01-000178"


def test_pdf_resumen_omite_estado_interno_y_mantiene_fechas_en_una_fila():
    captured = {}

    class FakeDocument:
        def __init__(self, *args, **kwargs):
            pass

        def addPageTemplates(self, templates):
            pass

        def build(self, elements, **kwargs):
            captured["elements"] = elements

    guide = _guide(estado="emitida")

    with patch("services.guide_pdf_service.BaseDocTemplate", FakeDocument):
        guide_pdf_service.build_guide_pdf(guide, _tenant())

    summary = captured["elements"][3]
    summary_cells = summary._cellvalues[0]
    summary_text = " ".join((cell[0] if isinstance(cell, tuple) else cell).getPlainText() for cell in summary_cells)

    assert len(summary._cellvalues) == 1
    assert len(summary_cells) == 2
    assert "Fecha de emisión:" in summary_text
    assert "Hora:" in summary_text
    assert "Fecha de traslado:" in summary_text
    assert "Estado:" not in summary_text
    assert "ACEPTADA POR SUNAT" not in summary_text


def test_pdf_titulos_gre_09_y_31_caben_en_dos_lineas_del_recuadro():
    captured_titles = []
    document_box = guide_pdf_service.pdf_generator._RoundedDocumentBox

    def capture_document_box(*args, **kwargs):
        captured_titles.append(kwargs["title_paragraph"])
        return document_box(*args, **kwargs)

    with patch(
        "services.guide_pdf_service.pdf_generator._RoundedDocumentBox",
        side_effect=capture_document_box,
    ):
        guide_pdf_service.build_guide_pdf(_guide(tipo_documento="09"), _tenant())
        guide_pdf_service.build_guide_pdf(_guide(tipo_documento="31"), _tenant())

    assert len(captured_titles) == 2
    for title in captured_titles:
        title.wrap((4.9 * cm) - 12, 100)
        assert len(title.blPara.lines) == 2


def test_pdf_traslado_interno_muestra_transferencia_y_codigos_locales_sin_factura():
    guide = _guide(
        estado="emitida",
        provider_response={"cdr": CDR_XML},
        motivo_traslado="04",
        descripcion_motivo="TRASLADO ENTRE ESTABLECIMIENTOS DE LA MISMA EMPRESA",
        cotizacion=None,
        cliente=None,
        destinatario_razon_social="PAPELERIA GRAFICA Y PUBLICITARIA SAC.",
        destinatario_nro_doc="20606751509",
        internal_order_number="TI-18",
        partida_codigo_local="0000",
        llegada_codigo_local="0001",
    )

    with patch("services.guide_pdf_service._label_value", wraps=guide_pdf_service._label_value) as label_value:
        pdf_bytes = guide_pdf_service.build_guide_pdf(guide, _tenant())

    rendered_rows = [(call.args[0], str(call.args[1])) for call in label_value.call_args_list]
    assert pdf_bytes.startswith(b"%PDF")
    assert ("Transf. interna", "TI-18") in rendered_rows
    assert any(label == "Punto de partida" and value.startswith("0000") for label, value in rendered_rows)
    assert any(label == "Punto de llegada" and value.startswith("0001") for label, value in rendered_rows)
    assert all(label not in {"Factura de bienes", "Boleta de venta"} for label, _ in rendered_rows)
    assert guide_pdf_service._cdr_qr_content(guide, _tenant()) == SUNAT_QR_URL


@pytest.mark.parametrize("document_type,series", [("09", "T001"), ("31", "V001")])
def test_pdf_guia_aceptada_construye_qr_desde_cdr_sin_payload_imagen_ni_hash_del_proveedor(document_type, series):
    guide = _guide(
        tipo_documento=document_type,
        serie=series,
        estado="emitida",
        provider_response={"cdr": CDR_XML.replace("T001", series)},
    )

    with patch("services.guide_pdf_service._qr_image", wraps=guide_pdf_service._qr_image) as qr_image:
        pdf_bytes = guide_pdf_service.build_guide_pdf(guide, _tenant())

    assert pdf_bytes.startswith(b"%PDF")
    assert len(re.findall(rb"/Type\s*/Page\b", pdf_bytes)) == 1
    qr_image.assert_called_once_with(SUNAT_QR_URL)
    assert guide_pdf_service._cdr_qr_content(guide, _tenant()) == SUNAT_QR_URL


def test_pdf_guia_multipagina_qr_en_primera_pagina_y_productos_en_orden():
    import pymupdf
    guide = _guide(estado="emitida", provider_response={"cdr": CDR_XML}, items=[_item(i) for i in range(1, 26)])
    doc = pymupdf.open(stream=guide_pdf_service.build_guide_pdf(guide, _tenant()), filetype="pdf")
    assert len(doc) > 1
    assert doc[0].get_images()
    assert "PROD-001" in doc[0].get_text()
    assert all(not page.get_images() for page in list(doc)[1:])
    text = " ".join(page.get_text() for page in doc)
    positions = [text.index(f"PROD-{i:03d}") for i in range(1, 26)]
    assert positions == sorted(positions)
    assert all(text.count(f"PROD-{i:03d}") == 1 for i in range(1, 26))


@pytest.mark.parametrize("count,description", [(5, "descripción extensa " * 35), (10, "\n".join(["párrafo extenso " * 11] * 4)), (1, "muy largo " * 1000)])
def test_descripciones_largas_sin_desbordamiento(count, description):
    import pymupdf
    items = [_item(i) for i in range(1, count + 1)]
    for item in items:
        item.descripcion = description
    guide = _guide(estado="emitida", provider_response={"cdr": CDR_XML}, items=items)
    doc = pymupdf.open(stream=guide_pdf_service.build_guide_pdf(guide, _tenant()), filetype="pdf")
    assert doc[0].get_images()
    assert "PROD-001" in " ".join(page.get_text() for page in doc)
    text = " ".join(page.get_text() for page in doc)
    positions = [text.index(f"PROD-{i:03d}") for i in range(1, count + 1)]
    assert positions == sorted(positions)
    assert all(text.count(f"PROD-{i:03d}") == 1 for i in range(1, count + 1))


def test_pdf_guia_no_inventa_qr_si_cdr_no_contiene_informacion_para_construirlo():
    guide = _guide(
        estado="emitida",
        provider_response={
            "cdr": CDR_XML.replace(f"<cbc:DocumentDescription>{SUNAT_QR_URL}</cbc:DocumentDescription>", ""),
            "qr_content": "CAMPO-NO-VALIDADO",
        },
        sunat_hash="HASH-DEMO-ACEPTADO",
    )

    with patch("services.guide_pdf_service._qr_image", wraps=guide_pdf_service._qr_image) as qr_image:
        pdf_bytes = guide_pdf_service.build_guide_pdf(guide, _tenant())

    assert pdf_bytes.startswith(b"%PDF")
    qr_image.assert_not_called()
    assert guide_pdf_service._cdr_qr_content(guide, _tenant()) is None


def test_pdf_guia_pendiente_no_imprime_qr_aunque_tenga_cdr():
    guide = _guide(provider_response={"cdr": CDR_XML})
    with patch("services.guide_pdf_service._qr_image") as qr_image:
        guide_pdf_service.build_guide_pdf(guide, _tenant())
    qr_image.assert_not_called()


def test_pdf_guia_no_imprime_qr_si_xml_firmado_y_cdr_identifican_documentos_distintos():
    guide = _guide(estado="emitida", provider_response={"cdr": CDR_XML}, sunat_xml_content=SIGNED_GRE_XML)
    with patch("services.guide_pdf_service._qr_image") as qr_image:
        guide_pdf_service.build_guide_pdf(guide, _tenant())
    qr_image.assert_not_called()


def test_pdf_guia_con_cdr_de_otro_tenant_no_imprime_qr():
    guide = _guide(estado="emitida", provider_response={"cdr": CDR_XML.replace("20606751509", "20600000001")})
    with patch("services.guide_pdf_service._qr_image") as qr_image:
        guide_pdf_service.build_guide_pdf(guide, _tenant())
    qr_image.assert_not_called()


def test_pdf_guia_prioriza_punto_de_llegada_sobre_direccion_actual_del_cliente():
    guide = _guide(llegada_direccion="DESTINO FISCAL CONGELADO")

    assert guide_pdf_service._recipient(guide)[2] == "DESTINO FISCAL CONGELADO"


def test_pdf_guia_prioriza_identidad_y_hora_del_xml_firmado():
    guide = _guide(sunat_xml_content=SIGNED_GRE_XML)

    identity = guide_pdf_service._fiscal_identity(guide)

    assert guide_pdf_service._guide_number(guide) == "T009-77"
    assert identity["issue_date"] == "2026-09-16"
    assert identity["issue_time"] == "15:45:12"
    assert identity["issuer_name"] == "PAPELERIA XML SAC"
    assert guide_pdf_service._format_time(identity["issue_time"]) == "15:45"




def test_pdf_gre_31_muestra_emisor_transportista_y_gre_remitente():
    guide = _guide(
        tipo_documento="31",
        serie="V001",
        external_gre_reference=SimpleNamespace(series="T001", number=88, issuer_ruc="20111111111"),
        transportista_razon_social="TRANSPORTES INKORA SAC",
        transportista_ruc="20555555555",
        transportista_nro_mtc="MTC-12345",
        remitente_razon_social="REMITENTE SAC", remitente_nro_doc="20111111111",
        pagador_flete_tipo="Tercero", pagador_tipo_doc="6", pagador_nro_doc="20222222222", pagador_razon_social="PAGADOR SAC",
    )

    import pymupdf
    pdf_bytes = guide_pdf_service.build_guide_pdf(guide, _tenant())
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    text = " ".join(page.get_text() for page in doc)
    assert all(value in text for value in ("REMITENTE SAC", "PAGADOR SAC", "MTC-12345", "PAPELERIA GRAFICA"))
    assert "TRANSPORTES INKORA SAC" not in text and "20555555555" not in text
    assert pdf_bytes.startswith(b"%PDF")
    assert guide_pdf_service._gre_reference(guide) == "T001-000088"
    assert guide_pdf_service._guide_number(guide) == "V001-000001"


def test_pdf_guia_extensa_distribuye_todos_los_productos_en_orden():
    import pymupdf
    guide = _guide(items=[_item(index) for index in range(1, 76)])
    doc = pymupdf.open(stream=guide_pdf_service.build_guide_pdf(guide, _tenant()), filetype="pdf")
    assert len(doc) < 8
    text = " ".join(page.get_text() for page in doc)
    positions = [text.index(f"PROD-{i:03d}") for i in range(1, 76)]
    assert positions == sorted(positions)
    assert all(text.count(f"PROD-{i:03d}") == 1 for i in range(1, 76))


def test_pdf_boleta_m1l_muestra_origen_y_no_inventa_conductor():
    guide = _guide(
        cotizacion=SimpleNamespace(document_number="B001-000178", serie="B001", correlativo=178, tipo_comprobante="03", cliente=None),
        modalidad_traslado="01",
        fecha_entrega_transportista=datetime(2026, 9, 18, 10, 0),
        indicador_m1_l=True,
        conductor_nro_doc=None,
        conductor_nombres=None,
        conductor_apellidos=None,
        conductor_licencia=None,
        observaciones="Entrega coordinada con el destinatario.",
    )

    with patch("services.guide_pdf_service._label_value", wraps=guide_pdf_service._label_value) as label_value:
        pdf_bytes = guide_pdf_service.build_guide_pdf(guide, _tenant())

    rendered_rows = [(call.args[0], str(call.args[1])) for call in label_value.call_args_list]
    assert pdf_bytes.startswith(b"%PDF")
    assert ("Boleta de venta", "B001-000178") in rendered_rows
    assert any(label == "Escenario" and "M1/L" in value for label, value in rendered_rows)
    assert b"%PDF" in pdf_bytes
    assert all(label != "Documento conductor" for label, _ in rendered_rows)


@pytest.mark.parametrize("tipo,modalidad,m1,registro,esperado", [
    ("31", "01", False, False, (True, True)),
    ("09", "02", False, False, (True, True)),
    ("09", "02", True, False, (True, False)),
    ("09", "01", False, False, (False, False)),
    ("09", "01", False, True, (True, True)),
    ("09", "01", True, True, (True, False)),
])
def test_tabla_vehiculo_conductor(tipo, modalidad, m1, registro, esperado):
    guide = _guide(tipo_documento=tipo, modalidad_traslado=modalidad, indicador_m1_l=m1, registrar_vehiculo_transportista=registro)
    assert guide_pdf_service._declares_vehicle_and_driver(guide) == esperado


def test_referencias_y_pagador_segun_tipo():
    external = SimpleNamespace(series="T001", number=88, issuer_ruc="20111111111")
    guide = _guide(tipo_documento="31", external_gre_reference=external, remitente_razon_social="REMITENTE SAC", remitente_nro_doc="20111111111", pagador_flete_tipo="Tercero", pagador_tipo_doc="6", pagador_nro_doc="20222222222", pagador_razon_social="TERCERO SAC")
    with patch("services.guide_pdf_service._label_value", wraps=guide_pdf_service._label_value) as labels:
        guide_pdf_service.build_guide_pdf(guide, _tenant())
    rows = [(c.args[0], str(c.args[1])) for c in labels.call_args_list]
    assert any(k == "Remitente" and "REMITENTE SAC" in v for k, v in rows)
    assert any(k == "Pagador del flete" and "TERCERO SAC" in v for k, v in rows)
    assert any(k == "GRE remitente" and "20111111111" in v for k, v in rows)
    assert not {"Motivo", "Modalidad", "Factura de bienes", "Boleta de venta"} & {k for k, _ in rows}
    for g in [_guide(fiscal_document_id=None), _guide(external_gre_reference=external)]:
        with patch("services.guide_pdf_service._label_value", wraps=guide_pdf_service._label_value) as labels:
            guide_pdf_service.build_guide_pdf(g, _tenant())
        keys = [c.args[0] for c in labels.call_args_list]
        assert "GRE remitente" not in keys
        if not g.fiscal_document_id:
            assert "Factura de bienes" not in keys


def test_emitida_sin_cdr_y_ruc_de_xml_en_pie():
    guide = _guide(estado="emitida", sunat_xml_content=SIGNED_GRE_XML.replace("20606751509", "20111111111"))
    seen = []
    original = guide_pdf_service.Paragraph
    def capture(text, *args, **kwargs):
        seen.append(str(text))
        return original(text, *args, **kwargs)
    with patch("services.guide_pdf_service.Paragraph", side_effect=capture):
        guide_pdf_service.build_guide_pdf(guide, _tenant())
    assert "EMITIDA — SIN EVIDENCIA CDR" in seen
    assert "ACEPTADA POR SUNAT" not in seen
    # Accepted CDR without QR uses the signed XML RUC for the alternative verification.
    guide.provider_response = {"cdr": CDR_XML.replace(f"<cbc:DocumentDescription>{SUNAT_QR_URL}</cbc:DocumentDescription>", "")}
    seen.clear()
    with patch("services.guide_pdf_service.Paragraph", side_effect=capture):
        guide_pdf_service.build_guide_pdf(guide, _tenant())
    assert any("sustento alternativo: RUC 20111111111" in x for x in seen)


def test_observacion_extrema_no_desborda_y_no_repite_qr():
    import pymupdf
    guide = _guide(estado="emitida", provider_response={"cdr": CDR_XML}, observaciones="observacion extensa " * 2000)
    doc = pymupdf.open(stream=guide_pdf_service.build_guide_pdf(guide, _tenant()), filetype="pdf")
    assert doc[0].get_images()
    assert all(not page.get_images() for page in list(doc)[1:])
    assert "OBSERVACIONES" in doc[-1].get_text()


def test_maximos_qr_una_vez_y_productos():
    import pymupdf
    guide = _guide(estado="emitida", provider_response={"cdr": CDR_XML}, partida_direccion="A" * 500, llegada_direccion="B" * 500, destinatario_razon_social="N" * 500, items=[_item(i) for i in range(1, 4)])
    doc = pymupdf.open(stream=guide_pdf_service.build_guide_pdf(guide, _tenant()), filetype="pdf")
    assert [len(page.get_images()) for page in doc] == [1] + [0] * (len(doc) - 1)
    text = " ".join(page.get_text() for page in doc)
    assert all(text.count(f"PROD-{i:03d}") == 1 for i in range(1, 4))


def test_motivo_nota_y_factura_con_transferencia():
    import pymupdf
    for guide, expected in [(_guide(motivo_traslado="04", descripcion_motivo="Motivo particular"), ["Motivo particular", "FA01-000178", "Transf. interna"]), (_guide(tipo_documento="31", descripcion_motivo="Nota declarada"), ["Nota declarada"]), (_guide(motivo_traslado="13", descripcion_motivo="Libre"), ["Libre"])]:
        doc = pymupdf.open(stream=guide_pdf_service.build_guide_pdf(guide, _tenant()), filetype="pdf")
        text = " ".join(page.get_text() for page in doc)
        assert all(value in text for value in expected)


def test_publico_registro_y_sin_items():
    import pymupdf
    for registered in (False, True):
        guide = _guide(modalidad_traslado="01", registrar_vehiculo_transportista=registered, items=[])
        doc = pymupdf.open(stream=guide_pdf_service.build_guide_pdf(guide, _tenant()), filetype="pdf")
        text = " ".join(page.get_text() for page in doc)
        assert ("ABC123" in text) == registered
        assert ("72758912" in text) == registered


def test_observaciones_y_descripcion_legibles():
    import pymupdf
    item = _item(); item.descripcion = "DESCRIPCION " * 58
    guide = _guide(items=[item], observaciones="OBSERVACION " * 41)
    doc = pymupdf.open(stream=guide_pdf_service.build_guide_pdf(guide, _tenant()), filetype="pdf")
    spans = [span for page in doc for block in page.get_text("dict")["blocks"] if "lines" in block for line in block["lines"] for span in line["spans"]]
    for word in ("OBSERVACION", "DESCRIPCION"):
        matching = [span["size"] for span in spans if word in span["text"] and span["text"].count(word) > 1]
        assert matching and min(matching) >= 6
