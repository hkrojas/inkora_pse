"""Inkora printable representation for GRE 09 and GRE 31 documents."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from html import escape
from io import BytesIO
from xml.etree import ElementTree as ET

import qrcode
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm, inch
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    Image,
    BaseDocTemplate, Frame, PageTemplate, NextPageTemplate, Flowable,
    KeepInFrame, CondPageBreak,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from services import gre_qr_service, pdf_generator, smartpse_response


_STATUS_META = {
    "pendiente": ("BORRADOR", "BORRADOR - SIN VALIDEZ FISCAL"),
    "pendiente_smartpse": ("PENDIENTE DE ACEPTACIÓN", "PENDIENTE DE ACEPTACIÓN"),
    "emitida": ("ACEPTADA POR SUNAT", None),
    "rechazada": ("RECHAZADA", "RECHAZADA"),
    "cancelada": ("CANCELADA", "CANCELADA"),
    "cancelado": ("CANCELADA", "CANCELADA"),
    "cancelled": ("CANCELADA", "CANCELADA"),
}


def _text(value, fallback="-") -> str:
    rendered = str(value or "").strip()
    return escape(rendered).replace("\n", "<br/>") if rendered else fallback


def _format_date(value) -> str:
    if isinstance(value, (datetime, date)):
        return value.strftime("%d/%m/%Y")
    if value:
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime("%d/%m/%Y")
        except ValueError:
            return str(value)
    return "-"


def _format_time(value) -> str:
    if isinstance(value, datetime):
        return value.strftime("%H:%M")
    if value:
        text = str(value).strip()
        if "T" in text:
            text = text.split("T", 1)[1]
        return text[:5] or "-"
    return "-"


def _format_quantity(value) -> str:
    try:
        number = Decimal(str(value or 0))
    except Exception:
        return str(value or "0")
    if number == number.to_integral_value():
        return str(int(number))
    return f"{number:f}".rstrip("0").rstrip(".")


def _guide_number(guide) -> str:
    identity = smartpse_response.extract_gre_document_identity(
        getattr(guide, "sunat_xml_content", None)
    )
    if identity.get("document_id"):
        return str(identity["document_id"])
    return f"{guide.serie}-{str(guide.correlativo).zfill(6)}"


def _fiscal_identity(guide) -> dict:
    """Prefer the immutable signed GRE XML for identity and issue timestamps."""
    xml_content = getattr(guide, "sunat_xml_content", None)
    identity = smartpse_response.extract_gre_document_identity(xml_content)
    identity.update({"issue_date": None, "issue_time": None, "issuer_name": None})
    if not xml_content:
        return identity
    try:
        root = ET.fromstring(xml_content)
    except (ET.ParseError, TypeError):
        return identity
    ns = smartpse_response.NS
    identity["issue_date"] = root.findtext("cbc:IssueDate", namespaces=ns)
    identity["issue_time"] = root.findtext("cbc:IssueTime", namespaces=ns)
    identity["issuer_name"] = root.findtext(
        "cac:DespatchSupplierParty/cac:Party/cac:PartyLegalEntity/cbc:RegistrationName",
        namespaces=ns,
    )
    return identity


def _reference_number(reference) -> str | None:
    if not reference:
        return None
    explicit = getattr(reference, "document_number", None)
    if explicit:
        return str(explicit)
    series = getattr(reference, "serie", None) or getattr(reference, "series", None)
    number = getattr(reference, "correlativo", None) or getattr(reference, "number", None)
    if series and number is not None:
        rendered = str(number)
        return f"{series}-{rendered.zfill(6) if rendered.isdigit() else rendered}"
    return None


def _invoice_reference(guide) -> str:
    return (
        _reference_number(getattr(guide, "cotizacion", None))
        or _reference_number(getattr(guide, "goods_invoice_reference", None))
        or "Referencia de bienes no consignada"
    )


def _source_document_label(guide) -> str:
    source = getattr(guide, "cotizacion", None)
    reference = getattr(guide, "goods_invoice_reference", None)
    document_type = getattr(source, "tipo_comprobante", None) or getattr(reference, "document_type", None)
    return "Boleta de venta" if document_type == "03" else "Factura de bienes"


def _transport_scenario(guide) -> str:
    if guide.tipo_documento == "31":
        return "GRE del transportista"
    if getattr(guide, "indicador_m1_l", False):
        return "Vehículo M1/L - no requiere conductor"
    if guide.modalidad_traslado == "01" and getattr(guide, "registrar_vehiculo_transportista", False):
        return "Público - vehículo y conductor registrados por acuerdo"
    if guide.modalidad_traslado == "01":
        return "Público - requiere GRE transportista 31"
    return "Privado - vehículo y conductor"


def _gre_reference(guide) -> str | None:
    if guide.tipo_documento != "31":
        return None
    return _reference_number(getattr(guide, "external_gre_reference", None))


def _declares_vehicle_and_driver(guide):
    if guide.tipo_documento == "31":
        return True, True
    if getattr(guide, "indicador_m1_l", False):
        return True, False
    if guide.modalidad_traslado == "01":
        registered = bool(getattr(guide, "registrar_vehiculo_transportista", False))
        return registered, registered
    return True, True


def _document_label(kind, number):
    return f"{pdf_generator.obtener_etiqueta_tipo_doc(kind)} {number}" if number else "-"


def _recipient(guide, tenant=None) -> tuple[str, str, str]:
    client = getattr(guide, "cliente", None) or getattr(getattr(guide, "cotizacion", None), "cliente", None)
    if getattr(guide, "destinatario_nro_doc", None):
        name = getattr(guide, "destinatario_razon_social", None) or "-"
        number = guide.destinatario_nro_doc
        kind = getattr(guide, "destinatario_tipo_doc", None) or "6"
    elif client:
        name = getattr(client, "razon_social", None) or "-"
        number = getattr(client, "numero_documento", None) or "-"
        kind = str(getattr(client, "tipo_documento", None) or "1").strip().upper()
        kind = {"RUC": "6", "DNI": "1", "CE": "4", "CARNET DE EXTRANJERIA": "4", "PASAPORTE": "7", "PAS": "7"}.get(kind, kind)
    elif getattr(guide, "motivo_traslado", None) == "04" and tenant:
        name = getattr(tenant, "business_name", None) or "-"
        number = getattr(tenant, "business_ruc", None) or "-"
        kind = "6"
    else:
        name, number, kind = "Destinatario no consignado", "-", "1"
    address = getattr(guide, "llegada_direccion", None) or getattr(client, "direccion", None) or "-"
    return str(name), _document_label(kind, number), str(address)


def _cdr_details(guide) -> dict:
    details = {"accepted": False, "code": None, "description": None, "notes": []}
    cdr_xml = smartpse_response.extract_cdr_xml(getattr(guide, "provider_response", None))
    if not cdr_xml:
        return details
    try:
        root = ET.fromstring(cdr_xml)
    except ET.ParseError:
        return details
    for node in root.iter():
        local_name = node.tag.rsplit("}", 1)[-1]
        text = (node.text or "").strip()
        if local_name == "ResponseCode" and text and details["code"] is None:
            details["code"] = text
        elif local_name == "Description" and text and details["description"] is None:
            details["description"] = text
        elif local_name == "Note" and text:
            details["notes"].append(text)
    details["accepted"] = details["code"] == "0"
    return details


def _cdr_qr_content(guide, tenant) -> str | None:
    if guide.estado != "emitida":
        return None
    document_id = f"{guide.serie}-{guide.correlativo}"
    issuer_ruc = str(getattr(tenant, "business_ruc", None) or "").strip()
    signed_xml = getattr(guide, "sunat_xml_content", None)
    if signed_xml:
        identity = smartpse_response.extract_gre_document_identity(signed_xml)
        if (
            not gre_qr_service.document_id_matches(identity.get("document_id"), document_id)
            or identity.get("issuer_ruc") != issuer_ruc
            or identity.get("document_type") != guide.tipo_documento
        ):
            return None
    return gre_qr_service.extract_qr_content(
        smartpse_response.extract_cdr_xml(getattr(guide, "provider_response", None)),
        issuer_ruc=issuer_ruc,
        document_type=guide.tipo_documento,
        document_id=document_id,
    )


def _qr_image(content: str) -> Image:
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_Q, border=4, box_size=8)
    qr.add_data(content)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    # 36.8 mm: aligned with Inkora's fiscal footer and comfortably scannable.
    return Image(buffer, width=1.45 * inch, height=1.45 * inch)


class _TopRoundedBox(Flowable):
    def __init__(self, child, width, border, height=None):
        super().__init__()
        self.child, self.width, self.border, self.fixed_height = child, width, border, height

    def wrap(self, avail_width, avail_height):
        _, height = self.child.wrap(self.width, avail_height)
        self.height = max(height, self.fixed_height or 0)
        return self.width, self.height

    def draw(self):
        self.canv.saveState()
        path = self.canv.beginPath()
        path.roundRect(0, 0, self.width, self.height, 4.5)
        self.canv.clipPath(path, stroke=0, fill=0)
        self.child.drawOn(self.canv, 0, self.height - self.child._height)
        self.canv.restoreState()
        self.canv.saveState()
        self.canv.setStrokeColor(self.border)
        self.canv.roundRect(0, 0, self.width, self.height, 4.5, stroke=1, fill=0)
        self.canv.restoreState()


def _card(title: str, rows: list[list], width: float, styles: dict, palette: dict):
    data = [[Paragraph(escape(title), styles["section"]), ""]]
    spans = [("SPAN", (0, 0), (1, 0))]
    for row in rows:
        label = row[0].getPlainText().rstrip(":") if hasattr(row[0], "getPlainText") else ""
        if title == "OBSERVACIONES":
            data.append(row)
            spans.append(("SPAN", (0, len(data)-1), (1, len(data)-1)))
        elif label in {"Razón social", "Remitente"}:
            data.append([Paragraph(f"<b>{row[1].text}</b>", styles["body"]), ""])
            spans.append(("SPAN", (0, len(data)-1), (1, len(data)-1)))
        else:
            data.append(row)
    table = Table(data, colWidths=[width * (0.27 if width > 400 else 0.36), width * (0.73 if width > 400 else 0.64)])
    table.setStyle(TableStyle(spans + [
        ("BACKGROUND", (0, 0), (-1, 0), palette["soft"]),
        ("LINEBELOW", (0, 0), (-1, 0), 1, palette["border"]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, 0), 4), ("BOTTOMPADDING", (0, 0), (-1, 0), 4),
        ("TOPPADDING", (0, 1), (-1, -1), 1), ("BOTTOMPADDING", (0, 1), (-1, -1), 1),
    ]))
    return _TopRoundedBox(table, width, palette["border"])


def _kv_grid(pairs, width, full_width=()):
    """Compact two label/value pairs, spanning values that need the full line."""
    rows, spans = [], []
    pending = None
    for label, value in pairs:
        label_text = label.getPlainText().rstrip(":")
        if label_text in full_width:
            if pending:
                rows.append([*pending, "", ""])
                pending = None
            rows.append([label, value, "", ""])
            spans.append(("SPAN", (1, len(rows)-1), (3, len(rows)-1)))
        elif pending is None:
            pending = [label, value]
        else:
            rows.append([*pending, label, value])
            pending = None
    if pending:
        rows.append([*pending, "", ""])
    table = Table(rows or [["", "", "", ""]], colWidths=[width * x for x in (.18, .32, .18, .32)])
    table.setStyle(TableStyle(spans + [("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    return table


def _transport_column(rows, width):
    table = Table(rows or [["", ""]], colWidths=[width * .42, width * .58])
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    return table


def _full_rows(rows, width):
    table = Table(rows, colWidths=[width * .27, width * .73])
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    return table


def _transport_card(rows, width, styles, palette):
    carrier, vehicle, driver = [], [], []
    for row in rows:
        name = row[0].getPlainText().rstrip(":")
        if name in {"Transportista", "RUC transportista", "Registro MTC"}:
            carrier.append(row)
        elif name in {"Conductor", "Documento conductor", "Licencia"}:
            driver.append(row)
        else:
            vehicle.append(row)
    body = []
    if carrier:
        body.append([_full_rows(carrier, width - 16)])
    if vehicle or driver:
        if driver:
            half = (width - 16) / 2
            left = _transport_column(vehicle, half)
            right = _transport_column(driver, half)
            columns = Table([[left, right]], colWidths=[half, half])
            columns.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBEFORE", (1, 0), (1, 0), 1, palette["border"]),
                ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
            body.append([columns])
        else:
            body.append([_kv_grid(vehicle, width - 16)])
    header = Paragraph("TRANSPORTE, VEHÍCULO Y CONDUCTOR", styles["section"])
    table = Table([[header]] + body, colWidths=[width])
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (0, 0), palette["soft"]),
        ("LINEBELOW", (0, 0), (0, 0), 1, palette["border"]),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, 0), 4), ("BOTTOMPADDING", (0, 0), (-1, 0), 4),
        ("TOPPADDING", (0, 1), (-1, -1), 2), ("BOTTOMPADDING", (0, 1), (-1, -1), 2)]))
    return _TopRoundedBox(table, width, palette["border"])


def _side_by_side(left, right, width, gap=6):
    height = max(left.wrap(left.width, 10000)[1], right.wrap(right.width, 10000)[1])
    left.fixed_height = right.fixed_height = height
    table = Table([[left, right]], colWidths=[left.width, right.width], hAlign="LEFT")
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
    # Separate the cards without changing their measured widths.
    table._colWidths[0] += gap
    return table


class _NumberedCanvas(Canvas):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_pages = []

    def showPage(self):
        self._saved_pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._saved_pages)
        for state in self._saved_pages:
            self.__dict__.update(state)
            self.saveState()
            self.setFillColor(colors.HexColor("#475569"))
            self.setFont("Helvetica", 7.5)
            self.drawRightString(A4[0] - 0.7 * cm, 0.5 * cm, f"Página {self._pageNumber} de {total}")
            self.restoreState()
            Canvas.showPage(self)
        Canvas.save(self)


def _label_value(label: str, value, styles: dict) -> list:
    return [Paragraph(f"<b>{escape(label)}:</b>", styles["label"]), Paragraph(_text(value), styles["body"])]


def _build_header(guide, tenant, width: float, styles: dict, palette: dict, fiscal_identity: dict):
    company_data = pdf_generator._resolve_company_data(guide, tenant, None)
    if fiscal_identity.get("issuer_name"):
        company_data["name"] = fiscal_identity["issuer_name"]
    if fiscal_identity.get("issuer_ruc"):
        company_data["ruc"] = fiscal_identity["issuer_ruc"]

    header_height = 4.35 * cm
    header_col_1 = 8.0 * cm
    header_col_2 = 6.0 * cm
    header_col_3 = width - header_col_1 - header_col_2
    logo = pdf_generator._load_logo(company_data["logo_source"])
    has_logo = bool(logo)
    if not has_logo:
        logo = Paragraph(_text(company_data.get("name"), "INKORA").upper(), styles["logo"])
    logo_box = KeepInFrame(
        header_col_1 - 0.4 * cm,
        header_height - 18,
        [logo],
        mode="shrink",
        hAlign="CENTER",
        vAlign="MIDDLE",
    )

    contact = []
    if company_data.get("phone"):
        contact.append(f"Teléfono: {_text(company_data['phone'])}")
    if company_data.get("email"):
        contact.append(f"Email: {_text(company_data['email'])}")
    company_rows = [
        [Paragraph(_text(company_data.get("name"), "INKORA").upper(), styles["company"]) if has_logo else ""],
        [""],
        [Paragraph(f"RUC {_text(company_data.get('ruc'))}", styles["body"])],
        [""],
        [Paragraph(_text(company_data.get("address"), "Dirección no consignada"), styles["small"])],
    ]
    company_row_heights = [None, 0.4 * cm, None, 0.4 * cm, None]
    if contact:
        company_rows.extend([[""], [Paragraph("<br/>".join(contact), styles["small"])]] )
        company_row_heights.extend([0.4 * cm, None])
    company = Table(company_rows, colWidths=[header_col_2 - 0.4 * cm], rowHeights=company_row_heights)
    company.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
        )
    )
    company_box = KeepInFrame(
        header_col_2 - 0.4 * cm,
        header_height - 18,
        [company],
        mode="shrink",
        hAlign="CENTER",
        vAlign="TOP",
    )

    title = "GUÍA DE REMISIÓN<br/>ELECTRÓNICA"
    title_style = ParagraphStyle(
        f"GuideDocumentTitle{guide.tipo_documento or '09'}",
        parent=styles["document_title"], fontSize=11.2, leading=13.4,
    )
    subtitle = "REMITENTE" if guide.tipo_documento == "09" else "TRANSPORTISTA"
    document_box = pdf_generator._RoundedDocumentBox(
        width=4.9 * cm,
        height=3.45 * cm,
        stroke_color=palette["line"],
        title_paragraph=Paragraph(title, title_style),
        number_paragraph=Paragraph(_guide_number(guide), styles["document_number"]),
        footer_paragraph=Paragraph(f"{subtitle}<br/>RUC: {_text(company_data.get('ruc'))}", styles["document_footer"]),
        radius=4.5,
        stroke_width=1.5,
        band_fill=palette["primary"],
    )

    header = Table(
        [[logo_box, company_box, document_box]],
        colWidths=[header_col_1, header_col_2, header_col_3],
        rowHeights=[header_height],
    )
    header.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    header = pdf_generator._HeaderDividerBox(
        child=header,
        width=width,
        height=header_height,
        divider_positions=[header_col_1, header_col_1 + header_col_2],
        divider_color=palette["border"],
        divider_height=3.35 * cm,
        stroke_width=1,
    )
    container = pdf_generator._RoundedContainerBox(
        child=header,
        width=width,
        height=header_height,
        stroke_color=palette["border"],
        radius=4.5,
        stroke_width=1,
        padding=0,
    )
    container.hAlign = "LEFT"
    return container


def _build_items(items, start_index: int, width: float, styles: dict, palette: dict, max_description_height=300):
    rows = [[
        Paragraph("N°", styles["table_header"]),
        Paragraph("CANT.", styles["table_header"]),
        Paragraph("UNIDAD", styles["table_header"]),
        Paragraph("CÓDIGO", styles["table_header"]),
        Paragraph("DESCRIPCIÓN", styles["table_header"]),
    ]]
    for index, item in enumerate(items, start=start_index):
        rows.append(
            [
                Paragraph(str(index), styles["center"]),
                Paragraph(_format_quantity(item.cantidad), styles["center"]),
                Paragraph(_text(pdf_generator._display_unit_code(item.unidad_medida)), styles["center"]),
                Paragraph(_text(getattr(item, "codigo_producto", None) or f"ITEM-{index:03d}"), styles["center"]),
                KeepInFrame(width * 0.64 - 12, max_description_height, [Paragraph(_text(item.descripcion), styles["body"])], mode="shrink", hAlign="LEFT", vAlign="TOP"),
            ]
        )
    table = Table(rows, colWidths=[width * 0.05, width * 0.09, width * 0.08, width * 0.14, width * 0.64], repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), palette["primary"]),
                ("TEXTCOLOR", (0, 0), (-1, 0), palette.get("band_text", colors.white)),
                ("INNERGRID", (0, 0), (-1, -1), 0.8, palette["border"]),
                ("LINEBELOW", (0, 0), (-1, 0), 0.8, palette["border"]),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 4.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
            ]
        )
    )
    rounded = pdf_generator._AutoRoundedContainerBox(
        child=table,
        width=width,
        stroke_color=palette["border"],
        radius=4.5,
        stroke_width=1,
        padding=0,
    )
    rounded.hAlign = "LEFT"
    return rounded


def _build_continuation_header(
    guide,
    tenant,
    width: float,
    styles: dict,
    palette: dict,
    fiscal_identity: dict,
):
    """Identify every continuation page without repeating the full first-page header."""
    company_data = pdf_generator._resolve_company_data(guide, tenant, None)
    if fiscal_identity.get("issuer_name"):
        company_data["name"] = fiscal_identity["issuer_name"]
    if fiscal_identity.get("issuer_ruc"):
        company_data["ruc"] = fiscal_identity["issuer_ruc"]
    document_type = "GRE REMITENTE" if guide.tipo_documento == "09" else "GRE TRANSPORTISTA"
    table = Table(
        [[
            Paragraph(
                f"<b>{_text(company_data.get('name'), 'INKORA').upper()}</b><br/>"
                f"RUC {_text(company_data.get('ruc'))}",
                styles["body"],
            ),
            Paragraph(
                f"<b>{document_type} ELECTRÓNICA</b><br/>"
                f"<font size='13'><b>{_text(_guide_number(guide))}</b></font>",
                styles["continuation_number"],
            ),
        ]],
        colWidths=[width * 0.58, width * 0.42],
    )
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("LINEBEFORE", (1, 0), (1, 0), 1, palette["border"]),
                ("LEFTPADDING", (0, 0), (-1, -1), 12),
                ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    container = pdf_generator._AutoRoundedContainerBox(
        child=table,
        width=width,
        stroke_color=palette["border"],
        radius=4.5,
        stroke_width=1,
        padding=0,
    )
    container.hAlign = "LEFT"
    return container


def _paginate_item_rows(items, *, heights, first_capacity, continuation_capacity):
    """Greedily pack measured rows; preserve order and put at least one on page one."""
    pages = [[]]
    used = 0
    for item, height in zip(items, heights):
        capacity = first_capacity if len(pages) == 1 else continuation_capacity
        if pages[-1] and used + height > capacity:
            pages.append([])
            used = 0
        pages[-1].append(item)
        used += height
    return pages


def _build_footer(guide, tenant, width: float, styles: dict, palette: dict):
    status_label, _ = _STATUS_META.get(
        str(guide.estado or "").lower(), (str(guide.estado or "SIN ESTADO").upper(), None)
    )
    cdr_details = _cdr_details(guide)
    qr_content = _cdr_qr_content(guide, tenant)
    issuer_ruc = _fiscal_identity(guide).get("issuer_ruc") or getattr(tenant, "business_ruc", None)
    if str(guide.estado or "").lower() == "emitida" and not cdr_details["accepted"]:
        status_label = "EMITIDA — SIN EVIDENCIA CDR"
    if qr_content:
        right = [
            Paragraph(f"Representación impresa de la GRE {escape(guide.tipo_documento or '09')}.", styles["footer_title"]),
            Paragraph("Documento electrónico aceptado por SUNAT.", styles["body"]),
            Paragraph(
                f"Verificación: RUC {_text(issuer_ruc)} · "
                f"GRE {_text(_guide_number(guide))}",
                styles["body"],
            ),
            Paragraph("Consulta disponible en www.sunat.gob.pe", styles["link"]),
        ]
        if getattr(guide, "sunat_hash", None):
            right.append(Paragraph(f"Hash: {_text(guide.sunat_hash)}", styles["small"]))
        if cdr_details["notes"]:
            right.append(Paragraph(f"Observación CDR: {_text(' · '.join(cdr_details['notes']))}", styles["small"]))
        right_box = KeepInFrame(width * 0.70, 1.45 * inch, right, mode="shrink", vAlign="MIDDLE")
        footer = Table([[_qr_image(qr_content), right_box]], colWidths=[width * 0.25, width * 0.75])
        divider_positions = [width * 0.25]
    else:
        if str(guide.estado or "").lower() == "emitida" and cdr_details["accepted"]:
            message = (
                "Documento electrónico aceptado por SUNAT. No se pudo obtener información QR válida "
                f"del CDR; sustento alternativo: RUC {_text(issuer_ruc)}, "
                f"serie y número {_text(_guide_number(guide))}."
            )
        else:
            message = {
                "pendiente": "Borrador operativo. No acredita emisión ni aceptación fiscal.",
                "pendiente_smartpse": "Documento enviado o conciliándose. No acredita aceptación hasta disponer del CDR.",
                "rechazada": "Documento rechazado. No utilizar como constancia fiscal del traslado.",
                "cancelada": "Borrador cancelado. Las cantidades reservadas fueron liberadas.",
                "cancelado": "Borrador cancelado. Las cantidades reservadas fueron liberadas.",
                "cancelled": "Borrador cancelado. Las cantidades reservadas fueron liberadas.",
            }.get(str(guide.estado or "").lower(), "Representación sin evidencia CDR disponible.")
        footer = Table(
            [[Paragraph(status_label, styles["status"]), Paragraph(message, styles["body"])]],
            colWidths=[width * 0.30, width * 0.70],
        )
        divider_positions = [width * 0.30]
    footer.setStyle(
        TableStyle(
            [
                ("LINEABOVE", (0, 0), (-1, -1), 1.5, palette["line"]),
                ("LINEBELOW", (0, 0), (-1, -1), 1.5, palette["line"]),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 12),
                ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    footer = pdf_generator._AutoVerticalDividerBox(
        child=footer,
        width=width,
        divider_positions=divider_positions,
        divider_color=palette["border"],
        inset_y=0.3 * cm,
        stroke_width=1,
    )

    contact = pdf_generator._build_footer_contact_text(
        pdf_generator._resolve_company_data(guide, tenant, None)
    )
    contact_row = Table(
        [[
            Paragraph("XML, CDR y representación impresa disponibles en Inkora.", styles["small"]),
            Paragraph(_text(contact, ""), styles["small_right"]),
        ]],
        colWidths=[width * 0.62, width * 0.38],
    )
    contact_row.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
            ]
        )
    )
    block = Table([[footer], [contact_row]], colWidths=[width], splitByRow=0)
    block.setStyle(
        TableStyle(
            [
                ("NOSPLIT", (0, 0), (-1, -1)),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return block


def build_guide_pdf(guide, tenant) -> bytes:
    output = BytesIO()
    margin_lr = 0.7 * cm
    margin_tb = 0.6 * cm
    width = A4[0] - (margin_lr * 2)
    try:
        primary = colors.HexColor(getattr(tenant, "primary_color", None) or "#2563EB")
    except Exception:
        primary = colors.HexColor("#2563EB")
    luminance = 0.2126 * primary.red + 0.7152 * primary.green + 0.0722 * primary.blue
    ink = colors.HexColor("#1F2937") if luminance > 0.6 else primary
    band_text = colors.HexColor("#1F2937") if luminance > 0.6 else colors.white
    status_color = colors.HexColor({"pendiente": "#B45309", "pendiente_smartpse": "#B45309",
        "emitida": "#15803D" if _cdr_details(guide)["accepted"] else "#B45309",
        "rechazada": "#B91C1C", "cancelada": "#475569", "cancelado": "#475569",
        "cancelled": "#475569"}.get(str(guide.estado or "").lower(), "#475569"))
    palette = {
        "primary": primary,
        "line": ink,
        "band_text": band_text,
        "border": colors.HexColor("#C9D4E5"),
        "text": colors.HexColor("#1F2937"),
        "soft": colors.HexColor("#F8FAFF"),
    }

    base = getSampleStyleSheet()["Normal"]
    styles = {
        "body": ParagraphStyle("GuideBody", parent=base, fontName="Helvetica", fontSize=8.7, leading=10.2, textColor=palette["text"]),
        "small": ParagraphStyle("GuideSmall", parent=base, fontName="Helvetica", fontSize=8.0, leading=9.4, textColor=palette["text"]),
        "small_right": ParagraphStyle("GuideSmallRight", parent=base, fontName="Helvetica", fontSize=8.0, leading=9.4, alignment=TA_RIGHT, textColor=palette["text"]),
        "label": ParagraphStyle("GuideLabel", parent=base, fontName="Helvetica-Bold", fontSize=8.4, leading=10.0, textColor=palette["text"]),
        "center": ParagraphStyle("GuideCenter", parent=base, fontName="Helvetica", fontSize=8.2, leading=10, alignment=TA_CENTER, textColor=palette["text"]),
        "section": ParagraphStyle("GuideSection", parent=base, fontName="Helvetica-Bold", fontSize=10.7, leading=12.8, textColor=ink),
        "company": ParagraphStyle("GuideCompany", parent=base, fontName="Helvetica-Bold", fontSize=11.4, leading=13.2, textColor=palette["text"]),
        "logo": ParagraphStyle("GuideLogo", parent=base, fontName="Helvetica-Bold", fontSize=15, leading=18, alignment=TA_CENTER, textColor=ink),
        "document_title": ParagraphStyle("GuideDocumentTitle", parent=base, fontName="Helvetica-Bold", fontSize=11.2, leading=13.2, alignment=TA_CENTER, textColor=ink),
        "document_number": ParagraphStyle("GuideDocumentNumber", parent=base, fontName="Helvetica-Bold", fontSize=15.5, leading=18, alignment=TA_CENTER, textColor=band_text),
        "document_footer": ParagraphStyle("GuideDocumentFooter", parent=base, fontName="Helvetica-Bold", fontSize=9.0, leading=10.8, alignment=TA_CENTER, textColor=palette["text"]),
        "table_header": ParagraphStyle("GuideTableHeader", parent=base, fontName="Helvetica-Bold", fontSize=7.45, leading=8.91, alignment=TA_CENTER, textColor=band_text),
        "footer_title": ParagraphStyle("GuideFooterTitle", parent=base, fontName="Helvetica-Bold", fontSize=10.5, leading=14, textColor=ink),
        "link": ParagraphStyle("GuideLink", parent=base, fontName="Helvetica-Bold", fontSize=9, leading=11, textColor=ink),
        "status": ParagraphStyle("GuideStatus", parent=base, fontName="Helvetica-Bold", fontSize=9.0, leading=11, alignment=TA_CENTER, textColor=status_color),
        "summary": ParagraphStyle("GuideSummary", parent=base, fontName="Helvetica", fontSize=8.7, leading=10.2, textColor=palette["text"]),
        "summary_right": ParagraphStyle("GuideSummaryRight", parent=base, fontName="Helvetica", fontSize=8.7, leading=10.2, alignment=TA_RIGHT, textColor=palette["text"]),
        "continuation_number": ParagraphStyle("GuideContinuationNumber", parent=base, fontName="Helvetica", fontSize=8.5, leading=14, alignment=TA_RIGHT, textColor=ink),
    }

    fiscal_identity = _fiscal_identity(guide)
    footer = _build_footer(guide, tenant, width, styles, palette)
    footer_height = footer.wrap(width, A4[1])[1]
    bottom = 0.6 * cm
    footer_bottom = bottom + 10
    first_bottom = footer_bottom + footer_height + 8
    document = BaseDocTemplate(output, pagesize=A4, leftMargin=margin_lr, rightMargin=margin_lr,
        topMargin=margin_tb, bottomMargin=bottom, title=f"GRE {_guide_number(guide)}",
        author=str(fiscal_identity.get("issuer_name") or getattr(tenant, "business_name", "") or "Inkora"),
        subject="Guia de Remision Electronica", creator="Inkora")
    _, watermark = _STATUS_META.get(str(guide.estado or "").lower(), ("", None))

    def draw_page(canvas, doc):
        canvas.saveState()
        if watermark:
            canvas.setFillColor(colors.Color(0.45, 0.45, 0.45, alpha=0.07))
            canvas.setFont("Helvetica-Bold", 34)
            canvas.translate(A4[0] / 2, A4[1] / 2)
            canvas.rotate(32)
            canvas.drawCentredString(0, 0, watermark)
        canvas.restoreState()

    def draw_first(canvas, doc):
        draw_page(canvas, doc)
        if canvas.getPageNumber() == 1:
            footer.drawOn(canvas, margin_lr, footer_bottom)

    first_frame = Frame(margin_lr, first_bottom, width, A4[1] - margin_tb - first_bottom,
                        leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    continuation_header = _build_continuation_header(guide, tenant, width, styles, palette, fiscal_identity)
    continuation_height = continuation_header.wrap(width, A4[1])[1] + 10
    def draw_later(canvas, doc):
        draw_page(canvas, doc)
        continuation_header.drawOn(canvas, margin_lr, A4[1] - margin_tb - continuation_height + 10)

    later_frame = Frame(margin_lr, bottom, width, A4[1] - margin_tb - bottom - continuation_height,
                        leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    document.addPageTemplates([PageTemplate(id="first", frames=[first_frame], onPage=draw_first),
                               PageTemplate(id="later", frames=[later_frame], onPage=draw_later)])

    recipient_name, recipient_document, recipient_address = _recipient(guide, tenant)
    gre_reference = _gre_reference(guide)
    modality = "Transporte público" if guide.modalidad_traslado == "01" else "Transporte privado"
    motive_labels = {
        "01": "Venta", "02": "Compra", "03": "Venta con entrega a terceros",
        "04": "Traslado entre establecimientos de la misma empresa",
        "05": "Consignación", "06": "Devolución", "07": "Recojo de bienes transformados",
        "08": "Importación", "09": "Exportación", "13": "Otros no comprendidos en ningún código del presente catálogo",
        "14": "Venta sujeta a confirmación del comprador", "17": "Traslado de bienes para transformación",
        "18": "Traslado por emisor itinerante de comprobantes de pago", "19": "Traslado de mercancía extranjera",
    }
    motive = motive_labels.get(guide.motivo_traslado) or guide.descripcion_motivo or guide.motivo_traslado or "-"
    description = (getattr(guide, "descripcion_motivo", None) or "").strip()
    if guide.tipo_documento == "09" and description and description.casefold() != str(motive).casefold():
        motive = description if guide.motivo_traslado == "13" else f"{motive} ? {description}"
    issue_date = fiscal_identity.get("issue_date") or guide.fecha_emision
    issue_time = fiscal_identity.get("issue_time") or guide.fecha_emision

    summary = Table(
        [[
            Paragraph(
                "<b>Fecha de emisión:</b> "
                f"<nobr>{_format_date(issue_date)}</nobr>"
                "&nbsp;&nbsp;&nbsp;&nbsp;<b>Hora:</b> "
                f"<nobr>{_format_time(issue_time)}</nobr>",
                styles["summary"],
            ),
            Paragraph(
                "<b>Fecha de traslado:</b> "
                f"<nobr>{_format_date(guide.fecha_traslado)}</nobr>",
                styles["summary_right"],
            ),
        ]],
        colWidths=[width * 0.56, width * 0.44],
    )
    summary.setStyle(
        TableStyle(
            [
                ("LINEABOVE", (0, 0), (-1, -1), 1.6, ink),
                ("LINEBELOW", (0, 0), (-1, -1), 1.6, ink),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )

    recipient_rows = [
        _label_value("Razón social", recipient_name, styles),
        _label_value("Documento", recipient_document, styles),
    ]
    if guide.tipo_documento == "31":
        recipient_rows.extend([
            _label_value("Remitente", getattr(guide, "remitente_razon_social", None), styles),
            _label_value("Doc. remitente", _document_label(getattr(guide, "remitente_tipo_doc", None) or "6", getattr(guide, "remitente_nro_doc", None)), styles),
        ])
        if gre_reference:
            external = guide.external_gre_reference
            recipient_rows.append(_label_value("GRE remitente", f"{gre_reference} · RUC {getattr(external, 'issuer_ruc', None) or '-'}", styles))
    elif guide.motivo_traslado == "04":
        recipient_rows.append(_label_value("Transf. interna", getattr(guide, "internal_order_number", None) or "-", styles))
    if guide.tipo_documento == "09" and getattr(guide, "fiscal_document_id", None):
        invoice = getattr(guide, "cotizacion", None)
        if invoice and getattr(invoice, "serie", None) and getattr(invoice, "correlativo", None):
            recipient_rows.append(_label_value(_source_document_label(guide), f"{invoice.serie}-{str(invoice.correlativo).zfill(6)}", styles))

    transfer_rows = []
    if guide.tipo_documento == "09":
        transfer_rows.extend([_label_value("Motivo", motive, styles), _label_value("Modalidad", modality, styles)])
    else:
        payer = getattr(guide, "pagador_flete_tipo", None) or "Remitente"
        if payer == "Tercero":
            payer += " · " + _document_label(getattr(guide, "pagador_tipo_doc", None), getattr(guide, "pagador_nro_doc", None)) + " · " + (getattr(guide, "pagador_razon_social", None) or "-")
        transfer_rows.append(_label_value("Pagador del flete", payer, styles))
        transfer_rows.append(_label_value("Nota", getattr(guide, "descripcion_motivo", None) or "GUIA DE REMISION", styles))
    unit = "kg" if (guide.unidad_medida_peso or "KGM") == "KGM" else pdf_generator._display_unit_code(guide.unidad_medida_peso)
    transfer_rows.extend([
        _label_value("Peso bruto", f"{_format_quantity(guide.peso_bruto_total)} {unit}", styles),
        _label_value("Bultos", getattr(guide, "numero_bultos", None), styles),
        _label_value("Escenario", _transport_scenario(guide), styles),
    ])
    if guide.tipo_documento == "09" and guide.modalidad_traslado == "01":
        transfer_rows.append(_label_value("Entrega transp.", _format_date(getattr(guide, "fecha_entrega_transportista", None) or guide.fecha_traslado), styles))
    for label, field in [("Sustento de peso", "sustento_peso")]:
        if getattr(guide, field, None):
            transfer_rows.append(_label_value(label, getattr(guide, field), styles))
    if getattr(guide, "ind_transbordo", False):
        transfer_rows.append(_label_value("Transbordo", "Sí", styles))
    issuer_ruc = fiscal_identity.get("issuer_ruc") or getattr(tenant, "business_ruc", None)
    arrival_client = getattr(guide, "cliente", None) or getattr(getattr(guide, "cotizacion", None), "cliente", None)
    recipient_ruc = getattr(guide, "destinatario_nro_doc", None) or getattr(arrival_client, "numero_documento", None)
    arrival_code = getattr(guide, "llegada_codigo_local", None) or ("0000" if guide.motivo_traslado == "04" or recipient_ruc == issuer_ruc else "")
    route_rows = [
        _label_value("Punto de partida", f"{getattr(guide, 'partida_codigo_local', None) or '0000'} · {guide.partida_ubigeo or ''} {guide.partida_direccion or ''}".strip(" ·"), styles),
        _label_value("Punto de llegada", f"{arrival_code} · {guide.llegada_ubigeo or ''} {guide.llegada_direccion or ''}".strip(" ·"), styles),
    ]
    for label, field in [("Contenedor", "num_contenedor"), ("Puerto", "cod_puerto")]:
        if getattr(guide, field, None):
            route_rows.append(_label_value(label, getattr(guide, field), styles))

    transport_rows = []
    if guide.tipo_documento == "31" or (guide.modalidad_traslado == "01" and not getattr(guide, "indicador_m1_l", False)):
        carrier_name = (fiscal_identity.get("issuer_name") or getattr(tenant, "business_name", None)) if guide.tipo_documento == "31" else getattr(guide, "transportista_razon_social", None)
        carrier_ruc = issuer_ruc if guide.tipo_documento == "31" else getattr(guide, "transportista_ruc", None)
        transport_rows.extend([_label_value("Transportista", carrier_name, styles), _label_value("RUC transportista", carrier_ruc, styles)])
        if getattr(guide, "transportista_nro_mtc", None):
            transport_rows.append(_label_value("Registro MTC", guide.transportista_nro_mtc, styles))
    vehicle, driver = _declares_vehicle_and_driver(guide)
    if vehicle and getattr(guide, "vehiculo_placa", None):
        transport_rows.append(_label_value("Vehículo", guide.vehiculo_placa, styles))
    if vehicle and driver:
        for label, field in [("Nro. circulación", "vehiculo_nro_circulacion"), ("Nro. autorización", "vehiculo_nro_autorizacion")]:
            if getattr(guide, field, None):
                transport_rows.append(_label_value(label, getattr(guide, field), styles))
        if getattr(guide, "vehiculo_nro_autorizacion", None) and getattr(guide, "vehiculo_cod_emisor", None):
            transport_rows.append(_label_value("Código emisor", guide.vehiculo_cod_emisor, styles))
    if driver and getattr(guide, "conductor_nro_doc", None):
        transport_rows.extend([
            _label_value("Conductor", " ".join(filter(None, [getattr(guide, "conductor_nombres", None), getattr(guide, "conductor_apellidos", None)])), styles),
            _label_value("Documento conductor", _document_label(getattr(guide, "conductor_tipo_doc", None) or "1", guide.conductor_nro_doc), styles),
            _label_value("Licencia", getattr(guide, "conductor_licencia", None), styles),
        ])

    gap = 6
    left_width = (width - gap) * 0.54
    right_width = width - gap - left_width
    if guide.tipo_documento == "31":
        sender_rows = [row for row in recipient_rows if row[0].getPlainText().startswith(("Remitente", "Doc. remitente", "GRE remitente"))]
        recipient_rows = [row for row in recipient_rows if row not in sender_rows]
        first_cards = _side_by_side(_card("REMITENTE", sender_rows, left_width, styles, palette),
                                    _card("DESTINATARIO", recipient_rows, right_width, styles, palette), width, gap)
        transfer_grid = _full_rows(transfer_rows, width - 16)
        transfer_table = Table([[Paragraph("TRASLADO", styles["section"])], [transfer_grid]], colWidths=[width])
        transfer_table.setStyle(TableStyle([("BACKGROUND", (0, 0), (0, 0), palette["soft"]),
            ("LINEBELOW", (0, 0), (0, 0), 1, palette["border"]),
            ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
        extra_transfer = [Spacer(1, 3), _TopRoundedBox(transfer_table, width, palette["border"])]
    else:
        first_cards = _side_by_side(_card("DESTINATARIO Y DOCUMENTOS", recipient_rows, left_width, styles, palette),
                                    _card("TRASLADO", transfer_rows, right_width, styles, palette), width, gap)
        extra_transfer = []
    elements = [_build_header(guide, tenant, width, styles, palette, fiscal_identity), Spacer(1, 7), summary,
                Spacer(1, 4), first_cards, *extra_transfer, Spacer(1, 3),
                _card("RUTA DEL TRASLADO", route_rows, width, styles, palette)]
    if transport_rows:
        elements.extend([Spacer(1, 3), _transport_card(transport_rows, width, styles, palette)])

    # A metadata card must fit even if the schema allows unusually long fields.
    bounded = []
    for element in elements:
        natural_height = element.wrapOn(Canvas(BytesIO()), width, A4[1])[1]
        if natural_height > first_frame._height:
            bounded.extend([CondPageBreak(first_frame._height - 1),
                            KeepInFrame(width, first_frame._height - 1, [element], mode="shrink", hAlign="LEFT")])
        else:
            bounded.append(element)
    elements = bounded
    heading = Paragraph("BIENES A TRASLADAR", styles["section"])
    continuation_heading = Paragraph("BIENES A TRASLADAR · CONTINUACIÓN", styles["section"])
    observations = getattr(guide, "observaciones", None)
    observation_card = _card("OBSERVACIONES", [[Paragraph(_text(observations), styles["body"]), ""]], width, styles, palette) if observations else None
    def height(flowable):
        return flowable.wrapOn(Canvas(BytesIO()), width, A4[1])[1]
    if observation_card and height(observation_card) > later_frame._height - 8:
        observation_card = KeepInFrame(width, later_frame._height - 8, [observation_card], mode="shrink", hAlign="LEFT", vAlign="TOP")
    metadata_height = sum(height(e) for e in elements)
    table_header_height = height(_build_items([], 1, width, styles, palette))
    first_capacity = max(1, first_frame._height - metadata_height - height(heading) - table_header_height - 30)
    later_capacity = later_frame._height - height(continuation_header) - height(continuation_heading) - table_header_height - 30
    all_items = list(getattr(guide, "items", None) or [])
    # Use the actual goods table to measure every row, including multiline descriptions.
    max_description_height = max(10, later_capacity - 12)
    heights = [height(_build_items([item], i, width, styles, palette, max_description_height)) - table_header_height for i, item in enumerate(all_items, 1)]
    item_pages = _paginate_item_rows(all_items, heights=heights, first_capacity=first_capacity, continuation_capacity=later_capacity)
    if all_items and heights[0] > first_capacity:
        if heights[0] >= later_capacity - 15 and first_capacity > 100:
            max_description_height = first_capacity - 12
            heights = [height(_build_items([item], i, width, styles, palette, max_description_height)) - table_header_height for i, item in enumerate(all_items, 1)]
            item_pages = _paginate_item_rows(all_items, heights=heights, first_capacity=first_capacity, continuation_capacity=later_capacity)
        else:
            item_pages = [[]] + _paginate_item_rows(all_items, heights=heights, first_capacity=later_capacity, continuation_capacity=later_capacity)
    if observation_card and all_items:
        reserve = height(observation_card) + 8
        row_heights = {id(item): row_height for item, row_height in zip(all_items, heights)}
        last_capacity = first_capacity if len(item_pages) == 1 else later_capacity
        while len(item_pages[-1]) > 1 and sum(row_heights[id(item)] for item in item_pages[-1]) + reserve > last_capacity:
            moved = item_pages[-1].pop()
            item_pages.append([moved])
            last_capacity = later_capacity
    if item_pages[0] or not all_items:
        elements.extend([Spacer(1, 4), heading, Spacer(1, 3), _build_items(item_pages[0], 1, width, styles, palette, max_description_height)])
    if len(item_pages) > 1:
        elements.extend([Spacer(1, 3), Paragraph("Continúa en la página siguiente.", styles["small_right"])])
    next_index = len(item_pages[0]) + 1
    for page_items in item_pages[1:]:
        elements.extend([NextPageTemplate("later"), PageBreak(), continuation_heading, Spacer(1, 4), _build_items(page_items, next_index, width, styles, palette, max_description_height)])
        next_index += len(page_items)
    if observation_card:
        elements.extend([NextPageTemplate("later"), CondPageBreak(height(observation_card) + 4), Spacer(1, 4), observation_card])
    elements.insert(0, NextPageTemplate("later"))
    document.build(elements, canvasmaker=_NumberedCanvas)
    return output.getvalue()
