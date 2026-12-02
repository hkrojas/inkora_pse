import base64
import decimal
import json
import logging
import time
from datetime import datetime, timezone

import requests
from sqlalchemy.orm import Session

import models
import fiscal_time
from config import settings
from fiscal_catalogs import tax_affectation_bucket
from services import calculations
from services import fiscal_xml_service
from services import fiscal_qr_service
from services import smartpse_client
from services import smartpse_panel_client
from services import smartpse_gre_credentials
from services import smartpse_response
from services import smartpse_ubl_service
from services import gre_ubl_service
from services import storage_service
from services.quote_observation_service import observation_lines_to_plain_text
from tenant_access import (
    get_apisperu_token as _get_apisperu_token,
    get_company_address as _get_company_address,
    get_company_bank_accounts as _get_company_bank_accounts,
    get_company_name as _get_company_name,
    get_company_ruc as _get_company_ruc,
)


class FacturacionException(Exception):
    """Excepcion para errores de negocio en facturacion."""

    def __init__(self, message: str, provider_response: dict | None = None, *,
                 status_code: int | None = None, partial_result: dict | None = None):
        super().__init__(message)
        self.provider_response = provider_response or {}
        self.status_code = status_code
        self.partial_result = partial_result or {}


class FacturacionRejectedException(FacturacionException):
    def __init__(self, message: str, provider_response: dict | None = None, *, partial_result: dict | None = None):
        super().__init__(message, provider_response, partial_result=partial_result)


logger = logging.getLogger(__name__)


class SUNATDecimalEncoder(json.JSONEncoder):
    """Codificador JSON para serializar Decimal sin perder precision fiscal."""

    def default(self, obj):
        if isinstance(obj, decimal.Decimal):
            return float(obj)
        return super().default(obj)


UNIDADES = {
    0: "",
    1: "UN",
    2: "DOS",
    3: "TRES",
    4: "CUATRO",
    5: "CINCO",
    6: "SEIS",
    7: "SIETE",
    8: "OCHO",
    9: "NUEVE",
}
DECENAS = {
    10: "DIEZ",
    11: "ONCE",
    12: "DOCE",
    13: "TRECE",
    14: "CATORCE",
    15: "QUINCE",
    20: "VEINTE",
    30: "TREINTA",
    40: "CUARENTA",
    50: "CINCUENTA",
    60: "SESENTA",
    70: "SETENTA",
    80: "OCHENTA",
    90: "NOVENTA",
}
CENTENAS = {
    100: "CIEN",
    200: "DOSCIENTOS",
    300: "TRESCIENTOS",
    400: "CUATROCIENTOS",
    500: "QUINIENTOS",
    600: "SEISCIENTOS",
    700: "SETECIENTOS",
    800: "OCHOCIENTOS",
    900: "NOVECIENTOS",
}

DEFAULT_UBIGEO = "150101"
DEFAULT_PROVINCIA = "LIMA"
DEFAULT_DEPARTAMENTO = "LIMA"
DEFAULT_DISTRITO = "LIMA"
CPE_CORRELATIVE_WIDTH = 8
DEFAULT_TIMEOUT_SECONDS = 30
ASYNC_STATUS_MAX_ATTEMPTS = 5
ASYNC_STATUS_RETRY_SECONDS = 2


def numero_a_letras(numero):
    parte_entera = int(numero)
    parte_decimal = int(round((numero - parte_entera) * 100))
    letras = convert_number(parte_entera)
    return f"SON: {letras} CON {parte_decimal:02d}/100 SOLES"


def convert_number(n):
    if n == 0:
        return "CERO"
    if n < 10:
        return UNIDADES[n]
    if n < 20:
        return DECENAS.get(n, "DIECI" + UNIDADES[n - 10])
    if n < 30:
        return "VEINTI" + UNIDADES[n - 20] if n > 20 else "VEINTE"
    if n < 100:
        decena, unidad = divmod(n, 10)
        return DECENAS[decena * 10] + (" Y " + UNIDADES[unidad] if unidad > 0 else "")
    if n < 1000:
        if n == 100:
            return "CIEN"
        centena, resto = divmod(n, 100)
        prefijo = CENTENAS[centena * 100] if centena > 1 else "CIENTO"
        return prefijo + (" " + convert_number(resto) if resto > 0 else "")
    if n < 1000000:
        miles, resto = divmod(n, 1000)
        prefijo = convert_number(miles) + " MIL" if miles > 1 else "MIL"
        return prefijo + (" " + convert_number(resto) if resto > 0 else "")
    return "NUMERO DEMASIADO GRANDE"


def obtener_tipo_documento_codigo(tipo: str) -> str:
    if not tipo:
        return "1"

    tipo_normalizado = str(tipo).strip().upper()
    if tipo_normalizado.isdigit():
        return tipo_normalizado

    mapping = {
        "A": "A",
        "DNI": "1",
        "DOC. TRIB. NO DOM. SIN RUC": "0",
        "RUC": "6",
        "CE": "4",
        "CARNET DE EXTRANJERIA": "4",
        "PASAPORTE": "7",
        "PAS": "7",
        "CEDULA DIPLOMATICA": "A",
    }
    return mapping.get(tipo_normalizado, "1")


def _decode_jwt_payload_without_verification(token: str) -> dict:
    parts = (token or "").split(".")
    if len(parts) < 2 or not parts[1]:
        return {}

    payload = parts[1]
    padding = "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(f"{payload}{padding}".encode("utf-8"))
        data = json.loads(decoded.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError, json.JSONDecodeError):
        return {}


def _extract_token_company_ruc(token: str) -> str | None:
    payload = _decode_jwt_payload_without_verification(token)
    company_ruc = payload.get("company")
    if company_ruc is None:
        return None
    company_ruc = "".join(ch for ch in str(company_ruc) if ch.isdigit())
    return company_ruc or None


def _get_api_base_url(user) -> str:
    tenant = getattr(user, "tenant", None)
    base_url = getattr(tenant, "apisperu_url", None) or settings.API_URL
    base_url = (base_url or "").strip().rstrip("/")
    if not base_url:
        raise FacturacionException("No hay URL de ApisPeru configurada.")
    return base_url


def _safe_json(response) -> dict:
    try:
        data = response.json()
        return data if isinstance(data, dict) else {"data": data}
    except ValueError:
        return {"raw": response.text[:4000]}


def _stringify_error_candidate(candidate) -> str:
    if candidate is None:
        return ""
    if isinstance(candidate, str):
        return candidate.strip()
    if isinstance(candidate, list):
        parts = []
        for entry in candidate:
            if isinstance(entry, dict):
                field = entry.get("field")
                message = entry.get("message") or entry.get("description")
                if field and message:
                    parts.append(f"{field}: {message}")
                elif message:
                    parts.append(str(message))
                else:
                    parts.append(json.dumps(entry, ensure_ascii=False))
            else:
                parts.append(str(entry))
        return "; ".join(part for part in parts if part)
    if isinstance(candidate, dict):
        code = candidate.get("code")
        message = candidate.get("message") or candidate.get("description") or candidate.get("error")
        if code and message:
            return f"[{code}] {message}"
        if message:
            return str(message)
        return json.dumps(candidate, ensure_ascii=False)
    return str(candidate)


def _extract_provider_error_message(data: dict) -> str:
    sunat_response = data.get("sunatResponse") or data.get("sunat_response") or {}
    candidates = [
        sunat_response.get("error"),
        data.get("error"),
        data.get("errors"),
        sunat_response.get("message"),
        data.get("message"),
        data.get("raw"),
    ]
    for candidate in candidates:
        text = _stringify_error_candidate(candidate)
        if text:
            return text
    return "Respuesta no interpretable del proveedor fiscal."


def _normalize_links(data: dict) -> dict:
    candidate_links = data.get("links") or {}
    if not candidate_links and isinstance(data.get("sunat_response"), dict):
        candidate_links = data["sunat_response"].get("links") or {}
    if not candidate_links and isinstance(data.get("sunatResponse"), dict):
        candidate_links = data["sunatResponse"].get("links") or {}

    normalized = {}
    for key in ("xml", "pdf", "cdr"):
        value = candidate_links.get(key)
        if isinstance(value, str) and value.strip().lower().startswith(("http://", "https://")):
            normalized[key] = value.strip()
    return normalized


def _fetch_sale_qr_svg(
    user,
    xml_content: str | None,
    provider_hash: str | None = None,
) -> tuple[dict | None, str | None]:
    qr_payload = fiscal_qr_service.build_sunat_qr_payload(xml_content, provider_hash=provider_hash)
    if not qr_payload or not all(
        qr_payload.get(key)
        for key in ("ruc", "tipo", "serie", "numero", "emision", "clienteTipo", "clienteNumero")
    ):
        return qr_payload, None
    return qr_payload, None


def _attach_sale_artifacts(result: dict, user) -> dict:
    if not result.get("success"):
        return result

    xml_content = result.get("xml")
    qr_payload, qr_svg = _fetch_sale_qr_svg(user, xml_content, result.get("hash"))
    if qr_payload:
        result["qr_payload"] = qr_payload
    if qr_svg:
        result["qr_svg"] = qr_svg
    return result


def _build_address_payload(
    direccion: str | None,
    ubigeo: str | None = None,
    provincia: str | None = None,
    departamento: str | None = None,
    distrito: str | None = None,
) -> dict:
    return {
        "direccion": (direccion or "Direccion no declarada").strip(),
        "provincia": (provincia or DEFAULT_PROVINCIA).strip(),
        "departamento": (departamento or DEFAULT_DEPARTAMENTO).strip(),
        "distrito": (distrito or DEFAULT_DISTRITO).strip(),
        "ubigueo": (ubigeo or DEFAULT_UBIGEO).strip(),
    }


def _build_company_payload(user) -> dict:
    company_ruc = _get_company_ruc(user)
    company_name = _get_company_name(user)
    company_address = _get_company_address(user)

    if not company_ruc:
        raise FacturacionException("Emisor sin RUC configurado.")
    if not company_name:
        raise FacturacionException("Emisor sin razon social configurada.")

    return {
        "ruc": company_ruc,
        "razonSocial": company_name,
        "nombreComercial": company_name,
        "address": _build_address_payload(company_address),
    }


def _build_client_payload(cliente) -> dict:
    if not cliente:
        raise FacturacionException("Documento sin cliente asociado.")

    numero_documento = str(getattr(cliente, "numero_documento", "") or "").strip()
    if not numero_documento:
        raise FacturacionException("El cliente no tiene numero de documento configurado.")

    razon_social = getattr(cliente, "razon_social", None) or getattr(cliente, "nombre_comercial", None) or "-"
    return {
        "tipoDoc": obtener_tipo_documento_codigo(getattr(cliente, "tipo_documento", None)),
        "numDoc": numero_documento,
        "rznSocial": razon_social,
        "address": _build_address_payload(
            getattr(cliente, "direccion", None),
            getattr(cliente, "ubigeo", None),
        ),
    }


def _current_issue_datetime(value: datetime | None = None, *, plus_minutes: int = 0) -> str:
    return fiscal_time.iso_lima_wall_time(value, plus_minutes=plus_minutes)


def _gre_datetime(value: datetime | None = None) -> str:
    return fiscal_time.iso_lima(value)


def _build_batch_correlativo(reference_datetime=None) -> str:
    now = fiscal_time.now_lima()
    seconds_of_day = now.hour * 3600 + now.minute * 60 + now.second
    reference = reference_datetime or now.isoformat()
    return smartpse_ubl_service.normalize_batch_correlativo(
        {
            "correlativo": str(seconds_of_day).zfill(5),
            "fecGeneracion": reference,
            "fecResumen": reference,
            "fecComunicacion": reference,
        },
        "RC",
    )


def _document_number(documento) -> str:
    serie = getattr(documento, "serie", None)
    correlativo = getattr(documento, "correlativo", None)
    if not serie or correlativo is None:
        return "-"
    return f"{serie}-{str(correlativo).zfill(6)}"


def _provider_correlativo(value) -> str:
    """Canonical SUNAT/Smart PSE correlativo used in XML IDs and filenames."""
    return str(value or 0).strip().zfill(CPE_CORRELATIVE_WIDTH)


def _sync_invoice_totals(payload: dict) -> dict:
    total_gravada = calculations.redondear(payload.get("mtoOperGravadas", 0))
    total_exonerada = calculations.redondear(payload.get("mtoOperExoneradas", 0))
    total_inafecta = calculations.redondear(payload.get("mtoOperInafectas", 0))
    total_igv = calculations.redondear(payload.get("mtoIGV", payload.get("totalImpuestos", 0)))
    total_venta = calculations.redondear(
        payload.get("mtoImpVenta", payload.get("mtoImporteTotal", payload.get("subTotal", 0)))
    )
    valor_venta = calculations.redondear(total_gravada + total_exonerada + total_inafecta)

    payload["mtoOperGravadas"] = total_gravada
    payload["mtoOperExoneradas"] = total_exonerada
    payload["mtoOperInafectas"] = total_inafecta
    payload["mtoIGV"] = total_igv
    payload["valorVenta"] = valor_venta
    payload["totalImpuestos"] = total_igv
    payload["subTotal"] = total_venta
    payload["mtoImpVenta"] = total_venta
    payload["mtoImporteTotal"] = total_venta
    return payload


def _construir_items_payload(items):
    items_payload = []
    totales = {
        "gravada": calculations.Decimal("0.00"),
        "exonerada": calculations.Decimal("0.00"),
        "inafecta": calculations.Decimal("0.00"),
        "igv": calculations.Decimal("0.00"),
        "venta": calculations.Decimal("0.00"),
    }

    for index, item in enumerate(items, start=1):
        afectacion = getattr(item, "tipo_afectacion_igv", None) or "10"
        calc = calculations.calcular_item(
            item.cantidad,
            item.precio_unitario,
            tipo_afectacion_igv=afectacion,
        )
        unidad = getattr(item, "unidad_medida", None) or calc["unidad_medida"]
        codigo_producto = getattr(item, "codigo_producto", None)
        if not codigo_producto:
            producto_id = getattr(item, "producto_id", None)
            codigo_producto = f"PROD-{producto_id}" if producto_id else f"ITEM-{index:03d}"

        bucket = tax_affectation_bucket(afectacion)
        totales[bucket] += calc["total_base_igv"]
        totales["igv"] += calc["total_igv"]
        totales["venta"] += calc["total_item"]

        items_payload.append(
            {
                "codProducto": codigo_producto,
                "unidad": unidad,
                "descripcion": item.descripcion,
                "cantidad": calc["cantidad"],
                "mtoValorUnitario": calc["valor_unitario"],
                "mtoValorVenta": calc["total_base_igv"],
                "mtoBaseIgv": calc["total_base_igv"],
                "porcentajeIgv": 18 if bucket == "gravada" else 0,
                "igv": calc["total_igv"],
                "tipAfeIgv": afectacion,
                "totalImpuestos": calc["total_igv"],
                "mtoPrecioUnitario": calc["precio_unitario"],
            }
        )

    return items_payload, {key: calculations.redondear(value) for key, value in totales.items()}


def _resolve_tipo_operacion(tipo_doc_comprobante: str, tipo_operacion_override: str | None = None) -> str:
    if tipo_operacion_override:
        return str(tipo_operacion_override).strip()
    return "0101"


def _parse_payment_date(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _build_payment_terms(cotizacion, moneda: str, monto_total):
    condicion_pago = str(getattr(cotizacion, "condicion_pago", "") or "").strip().lower()
    if not condicion_pago or condicion_pago == "contado":
        return {
            "formaPago": {
                "moneda": moneda,
                "tipo": "Contado",
            },
            "cuotas": None,
            "fecha_vencimiento": None,
        }

    fecha_vencimiento = getattr(cotizacion, "fecha_vencimiento", None)
    forma_pago = {
        "moneda": moneda,
        "tipo": "Credito",
        "monto": calculations.redondear(monto_total),
    }

    cuotas = []
    for cuota in getattr(cotizacion, "cuotas_pago", None) or []:
        if not isinstance(cuota, dict):
            continue
        fecha_pago = _parse_payment_date(cuota.get("fecha_pago") or cuota.get("fechaPago"))
        monto = calculations.redondear(cuota.get("monto", 0))
        if not fecha_pago or monto <= 0:
            continue
        cuotas.append(
            {
                "moneda": moneda,
                "monto": monto,
                "fechaPago": _current_issue_datetime(fecha_pago),
            }
        )

    if not cuotas and fecha_vencimiento:
        cuotas = [
            {
                "moneda": moneda,
                "monto": calculations.redondear(monto_total),
                "fechaPago": _current_issue_datetime(fecha_vencimiento),
            }
        ]

    resolved_due_date = None
    if cuotas:
        resolved_due_date = max(
            (_parse_payment_date(cuota["fechaPago"]) for cuota in cuotas),
            default=None,
        )

    return {
        "formaPago": forma_pago,
        "cuotas": cuotas or None,
        "fecha_vencimiento": resolved_due_date or fecha_vencimiento,
    }


def _base_payload(cotizacion, user, tipo_doc_comprobante, *, tipo_operacion_override: str | None = None):
    cliente = cotizacion.cliente
    if not cliente:
        raise FacturacionException("Cotizacion sin cliente.")
    if not cotizacion.items:
        raise FacturacionException("El documento no tiene items para emitir.")

    items_payload, totales = _construir_items_payload(cotizacion.items)
    fecha_emision = _current_issue_datetime(getattr(cotizacion, "fecha_emision", None))
    leyenda_monto = numero_a_letras(totales["venta"])

    payload = {
        "ublVersion": "2.1",
        "tipoDoc": tipo_doc_comprobante,
        "fechaEmision": fecha_emision,
        "tipoMoneda": getattr(cotizacion, "moneda", None) or "PEN",
        "company": _build_company_payload(user),
        "client": _build_client_payload(cliente),
        "mtoOperGravadas": totales["gravada"],
        "mtoOperExoneradas": totales["exonerada"],
        "mtoOperInafectas": totales["inafecta"],
        "mtoIGV": totales["igv"],
        "valorVenta": calculations.redondear(
            totales["gravada"] + totales["exonerada"] + totales["inafecta"]
        ),
        "totalImpuestos": totales["igv"],
        "subTotal": totales["venta"],
        "mtoImpVenta": totales["venta"],
        "mtoImporteTotal": totales["venta"],
        "details": items_payload,
        "legends": [{"code": "1000", "value": leyenda_monto}],
    }

    if tipo_doc_comprobante in {"01", "03"}:
        payload["tipoOperacion"] = _resolve_tipo_operacion(
            tipo_doc_comprobante,
            tipo_operacion_override=tipo_operacion_override,
        )
        payment_terms = _build_payment_terms(cotizacion, payload["tipoMoneda"], totales["venta"])
        payload["formaPago"] = payment_terms["formaPago"]
        if payment_terms["cuotas"]:
            payload["cuotas"] = payment_terms["cuotas"]
        if payment_terms["fecha_vencimiento"]:
            payload["fecVencimiento"] = _current_issue_datetime(payment_terms["fecha_vencimiento"])
        if getattr(cotizacion, "observaciones", None):
            payload["observacion"] = observation_lines_to_plain_text(cotizacion.observaciones)

    return payload, totales


UMBRAL_DETRACCION = calculations.Decimal("700.00")
PORCENTAJE_DETRACCION_IMPRENTA = calculations.Decimal("12.00")
CODIGO_DETRACCION_IMPRENTA = "012"


def _aplicar_detraccion(payload, cotizacion, user, db: Session):
    monto_total = calculations.to_decimal(
        payload.get("mtoImpVenta", payload.get("mtoImporteTotal", 0))
    )
    moneda = (cotizacion.moneda or "PEN").upper()
    tipo_doc = payload.get("tipoDoc", "00")
    tipo_operacion = str(payload.get("tipoOperacion") or "0101").strip()

    # El importe no determina por sí solo si una operación está sujeta al SPOT.
    # Solo se construye detracción cuando fue solicitada explícitamente.
    if tipo_operacion != "1001":
        return payload

    if moneda != "PEN" or tipo_doc != "01":
        raise ValueError("La operación 1001 solo es válida para facturas emitidas en PEN")
    if not bool(getattr(cotizacion, "sujeta_detraccion", False)):
        raise ValueError("La operación 1001 requiere configurar explícitamente la detracción")

    codigo_detraccion = getattr(cotizacion, "codigo_detraccion", None)
    if not isinstance(codigo_detraccion, (str, int)):
        codigo_detraccion = None
    codigo_detraccion = str(codigo_detraccion or "").strip().zfill(3)
    if len(codigo_detraccion) != 3 or not codigo_detraccion.isdigit() or codigo_detraccion == "000":
        raise ValueError("La detracción requiere un código válido del catálogo 54 de SUNAT")

    porcentaje = calculations.to_decimal(cotizacion.porcentaje_detraccion or 0)
    if porcentaje <= 0 or porcentaje > 100:
        raise ValueError("La detracción requiere un porcentaje válido")
    monto_detraccion = calculations.redondear(
        monto_total * porcentaje / calculations.Decimal("100")
    )

    cuenta_bn = cotizacion.cuenta_banco_nacion
    if not cuenta_bn:
        for cuenta in _get_company_bank_accounts(user):
            if isinstance(cuenta, dict) and "nacion" in (cuenta.get("banco", "")).lower():
                cuenta_bn = cuenta.get("cuenta", "")
                break
    cuenta_bn = str(cuenta_bn or "").strip()
    if not cuenta_bn:
        raise ValueError("La detracción requiere la cuenta del Banco de la Nación")

    payload["tipoOperacion"] = "1001"
    payload["detraccion"] = {
        "codBienDetraccion": codigo_detraccion,
        "codMedioPago": "001",
        "ctaBanco": cuenta_bn,
        "percent": porcentaje,
        "mount": monto_detraccion,
    }
    payload.setdefault("legends", []).append(
        {
            "code": "2006",
            "value": "Operacion sujeta al Sistema de Pago de Obligaciones Tributarias",
        }
    )

    cotizacion.sujeta_detraccion = True
    cotizacion.porcentaje_detraccion = porcentaje
    cotizacion.monto_detraccion = monto_detraccion
    cotizacion.cuenta_banco_nacion = cuenta_bn

    if db:
        try:
            db.commit()
        except Exception:
            db.rollback()

    return _sync_invoice_totals(payload)


def _aplicar_anticipos(payload, cotizacion, user):
    anticipos_json = cotizacion.anticipos_deducidos
    if not anticipos_json or not isinstance(anticipos_json, list):
        return payload

    anticipos_payload = []
    total_anticipos = calculations.Decimal("0.00")

    for anticipo in anticipos_json:
        monto = calculations.to_decimal(anticipo.get("monto", 0))
        total_anticipos += monto
        serie = anticipo.get("serie", "F001")
        correlativo = str(anticipo.get("correlativo", "1")).zfill(6)
        tipo_doc_anticipo = anticipo.get("tipo_doc", "02")
        anticipos_payload.append(
            {
                "nroDocRel": f"{serie}-{correlativo}",
                "tipoDocRel": tipo_doc_anticipo,
                "total": calculations.redondear(monto),
            }
        )

    total_anticipos = calculations.redondear(total_anticipos)
    anticipo_gravada = calculations.redondear(total_anticipos / calculations.FACTOR_IGV)
    anticipo_igv = calculations.redondear(total_anticipos - anticipo_gravada)

    payload["anticipos"] = anticipos_payload
    payload["totalAnticipos"] = total_anticipos
    payload["mtoOperGravadas"] = calculations.redondear(
        calculations.to_decimal(payload.get("mtoOperGravadas", 0)) - anticipo_gravada
    )
    payload["mtoIGV"] = calculations.redondear(
        calculations.to_decimal(payload.get("mtoIGV", 0)) - anticipo_igv
    )
    payload["mtoImpVenta"] = calculations.redondear(
        calculations.to_decimal(payload.get("mtoImpVenta", payload.get("mtoImporteTotal", 0)))
        - total_anticipos
    )

    cotizacion.total_anticipos = total_anticipos
    return _sync_invoice_totals(payload)


def _provider_request_headers(token: str) -> dict:
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }


def _build_async_status_params(user, ticket: str, payload: dict) -> dict:
    params = {"ticket": ticket}
    company = payload.get("company") if isinstance(payload, dict) else None
    company_ruc = None
    if isinstance(company, dict):
        company_ruc = company.get("ruc")
    company_ruc = company_ruc or _get_company_ruc(user)
    if company_ruc:
        params["ruc"] = str(company_ruc).strip()
    return params


def _is_pending_async_status_response(status_code: int, data: dict) -> bool:
    if status_code >= 500:
        return True

    error_text = _extract_provider_error_message(data).lower()
    code = str(data.get("code") or "").strip()
    provider_error = data.get("error")
    if isinstance(provider_error, dict):
        code = str(provider_error.get("code") or code).strip()

    pending_codes = {"0127", "98"}
    pending_fragments = (
        "ticket no existe",
        "ticket no encontrado",
        "en proceso",
        "procesando",
        "aun no ha sido procesado",
        "todavia no ha sido procesado",
    )

    return code in pending_codes or any(fragment in error_text for fragment in pending_fragments)


def _raise_for_provider_http_error(
    endpoint: str,
    status_code: int,
    data: dict,
    diagnostic: str | None = None,
) -> None:
    detail = _extract_provider_error_message(data)
    if diagnostic:
        detail = f"{detail}. {diagnostic}"
    raise FacturacionException(f"ApisPeru devolvio {status_code} en {endpoint}: {detail}")


def _diagnose_summary_provider_error(endpoint: str, data: dict) -> str | None:
    if endpoint != "/summary/send":
        return None

    sunat_error = (data.get("sunatResponse") or {}).get("error") or {}
    code = str(sunat_error.get("code") or data.get("code") or "").strip()
    xml = data.get("xml") or ""
    if code == "2992" and "<cbc:ID>1000</cbc:ID>" in xml and "<cbc:Percent>" not in xml:
        return (
            "ApisPeru genero el XML del resumen sin el nodo <cbc:Percent> para el tributo IGV "
            "(codigo 1000); el payload ya contiene montos tributarios y el bloqueo queda en el "
            "renderizado XML del proveedor"
        )
    return None


def _probe_render_diagnostic(user, payload: dict, endpoint: str) -> str | None:
    if endpoint != "/despatch/send":
        return None

    token = _get_apisperu_token(user)
    if not token:
        return None

    base_url = _get_api_base_url(user)
    render_endpoint = endpoint.replace("/send", "/xml")
    url = f"{base_url}{render_endpoint}"
    try:
        response = requests.post(
            url,
            data=json.dumps(payload, cls=SUNATDecimalEncoder),
            headers=_provider_request_headers(token),
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
    except requests.exceptions.RequestException:
        return None

    content_type = (response.headers.get("Content-Type") or "").lower()
    if response.status_code < 400 and ("xml" in content_type or response.text.lstrip().startswith("<?xml")):
        return (
            f"El payload si genero XML correctamente en {render_endpoint}; el fallo parece estar "
            "en la etapa de envio SUNAT o en la configuracion interna del proveedor"
        )
    return None


def _build_immediate_result(payload: dict, endpoint: str, status_code: int, data: dict) -> dict:
    sunat_response = data.get("sunatResponse") or {}
    cdr_response = sunat_response.get("cdrResponse") or {}
    success = (
        sunat_response.get("success") is True
        and not sunat_response.get("error")
        and str(cdr_response.get("code") or "0") == "0"
    )
    if not success:
        diagnostic = _diagnose_summary_provider_error(endpoint, data)
        detail = _extract_provider_error_message(data)
        if diagnostic:
            detail = f"{detail}. {diagnostic}"
        raise FacturacionException(
            f"ApisPeru rechazo {payload.get('tipoDoc')} {payload.get('serie')}-{payload.get('correlativo')}: "
            f"{detail}"
        )

    return {
        "success": True,
        "serie": payload.get("serie"),
        "correlativo": payload.get("correlativo"),
        "hash": data.get("hash"),
        "xml": data.get("xml"),
        "cdr_zip_base64": sunat_response.get("cdrZip"),
        "links": _normalize_links(data),
        "provider_status_code": status_code,
        "provider_endpoint": endpoint,
        "provider_response": data,
        "sunat_response": {
            "success": True,
            "error": None,
            "cdrZip": sunat_response.get("cdrZip"),
            "cdrResponse": cdr_response,
        },
    }


def _build_status_result(
    payload: dict,
    endpoint: str,
    status_code: int,
    data: dict,
    ticket: str,
    *,
    xml: str | None = None,
    hash_value: str | None = None,
) -> dict:
    cdr_response = data.get("cdrResponse") or {}
    success = (
        data.get("success") is True
        and not data.get("error")
        and str(data.get("code") or cdr_response.get("code") or "0") == "0"
    )
    if not success:
        raise FacturacionException(
            f"ApisPeru rechazo el ticket {ticket} en {endpoint}: {_extract_provider_error_message(data)}"
        )

    return {
        "success": True,
        "serie": payload.get("serie"),
        "correlativo": payload.get("correlativo"),
        "hash": hash_value,
        "xml": xml,
        "ticket": ticket,
        "cdr_zip_base64": data.get("cdrZip"),
        "links": _normalize_links(data),
        "provider_status_code": status_code,
        "provider_endpoint": endpoint,
        "provider_response": data,
        "sunat_response": {
            "success": True,
            "error": None,
            "ticket": ticket,
            "cdrZip": data.get("cdrZip"),
            "cdrResponse": cdr_response,
        },
    }


def _build_async_submission_result(payload: dict, endpoint: str, status_code: int, data: dict) -> dict:
    sunat_response = data.get("sunatResponse") or {}
    ticket = data.get("ticket") or sunat_response.get("ticket")
    if not ticket:
        return _build_immediate_result(payload, endpoint, status_code, data)

    return {
        "success": True,
        "pending": True,
        "serie": payload.get("serie"),
        "correlativo": payload.get("correlativo"),
        "hash": data.get("hash"),
        "xml": data.get("xml"),
        "ticket": ticket,
        "links": _normalize_links(data),
        "provider_status_code": status_code,
        "provider_endpoint": endpoint,
        "provider_response": data,
        "sunat_response": {
            "success": True,
            "error": None,
            "ticket": ticket,
            "cdrResponse": sunat_response.get("cdrResponse") or {},
        },
    }


def _poll_async_status(user, payload: dict, ticket: str, status_endpoint: str, *, xml=None, hash_value=None):
    token = _get_apisperu_token(user)
    if not token:
        raise FacturacionException("Falta Token API.")

    base_url = _get_api_base_url(user)
    url = f"{base_url}{status_endpoint}"
    params = _build_async_status_params(user, ticket, payload)
    last_status_code = None
    last_data = {}

    for attempt in range(1, ASYNC_STATUS_MAX_ATTEMPTS + 1):
        try:
            response = requests.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
        except requests.exceptions.Timeout as exc:
            raise FacturacionException(
                f"Timeout consultando ticket {ticket} en {status_endpoint}."
            ) from exc
        except requests.exceptions.ConnectionError as exc:
            raise FacturacionException(
                f"No se pudo consultar el ticket {ticket} en {status_endpoint}."
            ) from exc

        data = _safe_json(response)
        last_status_code = response.status_code
        last_data = data

        if response.status_code < 400 and (data.get("cdrResponse") or data.get("cdrZip")):
            return _build_status_result(
                payload,
                status_endpoint,
                response.status_code,
                data,
                ticket,
                xml=xml,
                hash_value=hash_value,
            )

        if attempt < ASYNC_STATUS_MAX_ATTEMPTS and _is_pending_async_status_response(response.status_code, data):
            time.sleep(ASYNC_STATUS_RETRY_SECONDS)
            continue

        if response.status_code >= 400:
            _raise_for_provider_http_error(status_endpoint, response.status_code, data)

        raise FacturacionException(
            f"ApisPeru devolvio el ticket {ticket} sin confirmacion final en {status_endpoint}: "
            f"{_extract_provider_error_message(data)}"
        )

    if last_status_code is not None and last_status_code >= 400:
        _raise_for_provider_http_error(status_endpoint, last_status_code, last_data)

    raise FacturacionException(
        f"El ticket {ticket} no quedo listo despues de {ASYNC_STATUS_MAX_ATTEMPTS} intentos en {status_endpoint}: "
        f"{_extract_provider_error_message(last_data)}"
    )


def _smartpse_demo_mode(user) -> bool:
    tenant = getattr(user, "tenant", None)
    environment = str(getattr(tenant, "smartpse_environment", "") or "").strip().lower()
    if environment in {"produccion", "production", "prod"}:
        if not settings.is_fiscal_production:
            raise FacturacionException(
                "Smart PSE esta configurado en produccion para el tenant, "
                "pero el runtime fiscal no tiene FISCAL_ENV=production. "
                "Emision bloqueada para evitar envio por ambiente demo."
            )
        return False
    if environment == "demo":
        return True
    if environment:
        raise FacturacionException(
            f"Ambiente Smart PSE no reconocido: {environment}. Emision bloqueada."
        )
    return not settings.is_fiscal_production


def _smartpse_gre_request_credentials(user) -> dict[str, str] | None:
    """Return GRE OAuth/SOL fields, allowing their omission only in demo."""
    tenant = getattr(user, "tenant", None)
    if smartpse_gre_credentials.has_complete_gre_credentials(tenant):
        try:
            payload = smartpse_gre_credentials.build_smartpse_gre_extra_payload(tenant)
            payload["environment"] = "demo" if _smartpse_demo_mode(user) else "produccion"
            return payload
        except (
            smartpse_gre_credentials.SmartPSEGreCredentialsError,
            smartpse_gre_credentials.secret_box.SecretBoxError,
        ) as exc:
            raise FacturacionException(str(exc)) from exc

    if _smartpse_demo_mode(user):
        return None

    missing = smartpse_gre_credentials.missing_gre_credential_fields(tenant)
    raise FacturacionException(
        "Faltan credenciales SUNAT GRE para emitir o consultar guias con Smart PSE "
        f"en produccion: {', '.join(missing)}."
    )


def _prepare_smartpse_payload(payload: dict, endpoint: str) -> dict:
    prepared = dict(payload or {})
    if endpoint == "/summary/send":
        prepared["tipoDoc"] = "RC"
        prepared["correlativo"] = smartpse_ubl_service.normalize_batch_correlativo(prepared, "RC")
    elif endpoint == "/voided/send":
        prepared["tipoDoc"] = "RA"
        prepared["correlativo"] = smartpse_ubl_service.normalize_batch_correlativo(prepared, "RA")
    elif endpoint == "/reversion/send":
        prepared["tipoDoc"] = "RR"
        prepared["correlativo"] = smartpse_ubl_service.normalize_batch_correlativo(prepared, "RR")
    elif endpoint in {"/retention/send", "/perception/send"}:
        raise FacturacionException(
            "Smart PSE v1 no esta habilitado para retenciones/percepciones en Inkora."
        )
    return prepared


def _build_smartpse_xml(payload: dict, endpoint: str) -> str:
    if endpoint in {"/invoice/send", "/note/send"}:
        return smartpse_ubl_service.build_sale_document_xml(payload)
    if endpoint == "/despatch/send":
        return gre_ubl_service.build_despatch_xml(payload)
    if endpoint == "/summary/send":
        return smartpse_ubl_service.build_summary_document_xml(payload)
    if endpoint in {"/voided/send", "/reversion/send"}:
        return smartpse_ubl_service.build_voided_document_xml(payload)
    raise FacturacionException(f"Endpoint Smart PSE no soportado: {endpoint}")


def _smartpse_expected_identity(payload: dict) -> dict:
    correlativo = str(payload.get("correlativo") or "").strip()
    if correlativo.isdigit():
        correlativo = _provider_correlativo(correlativo)
    fecha_emision = str(payload.get("fechaEmision") or "").strip()
    return {
        "ruc": str((payload.get("company") or {}).get("ruc") or "").strip() or None,
        "tipo_doc": str(payload.get("tipoDoc") or "").strip().zfill(2),
        "serie": str(payload.get("serie") or "").strip() or None,
        "correlativo": correlativo or None,
        "issue_date": fecha_emision[:10] if len(fecha_emision) >= 10 else None,
    }


def _smartpse_identity_mismatches(expected: dict, actual: dict) -> list[str]:
    labels = {
        "ruc": "RUC emisor",
        "tipo_doc": "tipo de documento",
        "serie": "serie",
        "correlativo": "correlativo",
        "issue_date": "fecha de emision",
    }
    mismatches: list[str] = []
    for key, label in labels.items():
        expected_value = expected.get(key)
        actual_value = actual.get(key)
        if expected_value and str(actual_value or "").strip() != str(expected_value).strip():
            mismatches.append(f"{label} esperado={expected_value} remoto={actual_value or 'sin valor'}")
    return mismatches


def _verify_smartpse_remote_document(
    client,
    tenant,
    payload: dict,
    nombre_archivo: str,
    *,
    require_cdr: bool,
    process_result: dict,
    process_response: dict,
    process_endpoint: str,
) -> dict:
    if (
        process_result.get("cdr_xml")
        and process_result.get("xml")
        and not process_result.get("pending")
    ):
        try:
            smartpse_response.validate_sale_cdr(process_result["cdr_xml"], payload)
        except smartpse_client.SmartPSEDefinitiveRejection as exc:
            raise FacturacionRejectedException(str(exc), exc.response_data) from exc
        except smartpse_client.SmartPSEException as exc:
            raise FacturacionException(str(exc), process_response, partial_result=process_result) from exc

        identity = smartpse_response.extract_sale_document_identity(process_result.get("xml"))
        mismatches = _smartpse_identity_mismatches(_smartpse_expected_identity(payload), identity)
        if mismatches:
            logger.warning(
                "smartpse.verify.result tenant_id=%s nombre_archivo=%s status=failed reason=mismatch",
                getattr(tenant, "id", None),
                nombre_archivo,
            )
            raise FacturacionException(
                "Smart PSE process verification mismatch: " + "; ".join(mismatches),
                process_response, partial_result=process_result
            )

        process_result["provider_endpoint"] = process_endpoint
        process_result["provider_response"] = {
            "process": process_response,
            "verification": None,
        }
        process_result["provider_document_name"] = nombre_archivo
        process_result["provider_verification_status"] = "verified"
        process_result["provider_verified_at"] = datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        )
        process_result["provider_verification_error"] = None
        logger.info(
            "smartpse.verify.result tenant_id=%s nombre_archivo=%s "
            "status=verified source=process_response hash=%s has_xml=true has_cdr=true",
            getattr(tenant, "id", None),
            nombre_archivo,
            process_result.get("hash"),
        )
        return process_result

    verification_response = None
    verification_result = None
    last_error = None
    for attempt in range(1, ASYNC_STATUS_MAX_ATTEMPTS + 1):
        try:
            verification_response = client.consult_ticket(tenant, nombre_archivo)
            verification_result = smartpse_response.build_smartpse_result(
                payload,
                verification_response,
                endpoint=f"/api/cpe/consultar/{nombre_archivo}",
                status_code=200,
                ticket=process_result.get("ticket"),
                require_cdr=require_cdr,
            )
            break
        except smartpse_client.SmartPSEException as exc:
            last_error = exc
            normalized_error = str(exc).lower()
            retryable_verification = any(
                fragment in normalized_error
                for fragment in (
                    "documento o ticket no encontrado",
                    "documento no encontrado",
                    "ticket no encontrado",
                    "no devolvio cdr",
                )
            )
            if retryable_verification and attempt < ASYNC_STATUS_MAX_ATTEMPTS:
                logger.info(
                    "smartpse.verify.retry tenant_id=%s nombre_archivo=%s attempt=%s max_attempts=%s",
                    getattr(tenant, "id", None),
                    nombre_archivo,
                    attempt,
                    ASYNC_STATUS_MAX_ATTEMPTS,
                )
                time.sleep(ASYNC_STATUS_RETRY_SECONDS)
                continue
            reason = "missing" if retryable_verification else "response"
            logger.warning(
                "smartpse.verify.result tenant_id=%s nombre_archivo=%s status=failed reason=%s",
                getattr(tenant, "id", None),
                nombre_archivo,
                reason,
            )
            raise FacturacionException(f"Smart PSE remote verification missing: {exc}",
                                      process_response, status_code=getattr(exc, "status_code", None),
                                      partial_result=process_result) from exc

    if verification_result is None:
        raise FacturacionException(
            f"Smart PSE remote verification missing: {last_error or 'sin resultado verificable'}",
            process_response, partial_result=process_result
        )

    identity = smartpse_response.extract_sale_document_identity(verification_result.get("xml"))
    mismatches = _smartpse_identity_mismatches(_smartpse_expected_identity(payload), identity)
    if mismatches:
        logger.warning(
            "smartpse.verify.result tenant_id=%s nombre_archivo=%s status=failed reason=mismatch",
            getattr(tenant, "id", None),
            nombre_archivo,
        )
        raise FacturacionException("Smart PSE remote verification mismatch: " + "; ".join(mismatches),
                                  process_response, partial_result=process_result)

    verification_result["provider_endpoint"] = process_endpoint
    verification_result["provider_response"] = {
        "process": process_response,
        "verification": verification_response,
    }
    verification_result["provider_document_name"] = nombre_archivo
    verification_result["provider_verification_status"] = "verified"
    verification_result["provider_verified_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    verification_result["provider_verification_error"] = None
    logger.info(
        "smartpse.verify.result tenant_id=%s nombre_archivo=%s status=verified hash=%s has_xml=%s has_cdr=%s",
        getattr(tenant, "id", None),
        nombre_archivo,
        verification_result.get("hash"),
        bool(verification_result.get("xml")),
        bool(verification_result.get("cdr_xml")),
    )
    return verification_result


def _poll_smartpse_ticket(
    client,
    tenant,
    payload: dict,
    ticket: str,
    consult_name: str,
    xml: str | None,
    hash_value: str | None,
):
    last_data = None
    last_error = None
    for attempt in range(1, ASYNC_STATUS_MAX_ATTEMPTS + 1):
        try:
            data = client.consult_ticket(tenant, consult_name)
        except smartpse_client.SmartPSEException as exc:
            last_error = exc
            if attempt < ASYNC_STATUS_MAX_ATTEMPTS:
                time.sleep(ASYNC_STATUS_RETRY_SECONDS)
                continue
            raise FacturacionException(str(exc)) from exc
        last_data = data
        if str(data.get("estado") or "").strip() == "202":
            time.sleep(ASYNC_STATUS_RETRY_SECONDS)
            continue
        if xml and not data.get("xml_firmado"):
            data = dict(data)
            data["xml_firmado"] = xml
        if hash_value and not data.get("codigo_hash"):
            data = dict(data)
            data["codigo_hash"] = hash_value
        try:
            return smartpse_response.build_smartpse_result(
                payload,
                data,
                endpoint=f"/api/cpe/consultar/{consult_name}",
                status_code=200,
                ticket=ticket,
            )
        except smartpse_client.SmartPSEException as exc:
            raise FacturacionException(str(exc)) from exc

    raise FacturacionException(
        f"El ticket Smart PSE {ticket} no quedo listo despues de {ASYNC_STATUS_MAX_ATTEMPTS} intentos: "
        f"{_extract_provider_error_message(last_data or {}) if last_data else str(last_error or '')}"
    )


def _enviar_a_smartpse(
    payload,
    user,
    endpoint,
    *,
    status_endpoint: str | None = None,
    poll_async: bool = True,
    extra_payload: dict | None = None,
    xml_content_override: str | None = None,
):
    tenant = getattr(user, "tenant", None)
    if not tenant:
        raise FacturacionException("Usuario sin tenant para emitir con Smart PSE.")

    provider_payload = _prepare_smartpse_payload(payload, endpoint)
    nombre_archivo = smartpse_ubl_service.build_smartpse_filename(provider_payload)
    xml_content = xml_content_override or _build_smartpse_xml(provider_payload, endpoint)
    client = smartpse_client.get_default_client()
    demo = _smartpse_demo_mode(user)
    provider_endpoint = "/api/cpe/procesar-demo" if demo else "/api/cpe/procesar"
    requires_remote_verification = endpoint in {"/invoice/send", "/note/send"}

    try:
        process_kwargs = {"demo": demo}
        if extra_payload is not None:
            process_kwargs["extra_payload"] = extra_payload
        logger.info(
            "smartpse.send.start tenant_id=%s ruc=%s tipo_doc=%s serie=%s correlativo=%s nombre_archivo=%s endpoint=%s",
            getattr(tenant, "id", None),
            (provider_payload.get("company") or {}).get("ruc"),
            provider_payload.get("tipoDoc"),
            provider_payload.get("serie"),
            provider_payload.get("correlativo"),
            nombre_archivo,
            provider_endpoint,
        )
        data = client.process_xml(
            tenant,
            nombre_archivo,
            xml_content.encode("utf-8"),
            **process_kwargs,
        )
        result = smartpse_response.build_smartpse_result(
            provider_payload,
            data,
            endpoint=provider_endpoint,
            status_code=200,
            # Facturas y notas aceptan el CDR síncrono cuando está completo;
            # si falta evidencia, el flujo posterior consulta sin reenviar.
            require_cdr=endpoint == "/despatch/send",
        )
        result["provider_document_name"] = nombre_archivo
        logger.info(
            "smartpse.send.result tenant_id=%s nombre_archivo=%s status=accepted hash=%s pending=%s has_xml=%s has_cdr=%s",
            getattr(tenant, "id", None),
            nombre_archivo,
            result.get("hash"),
            bool(result.get("pending")),
            bool(result.get("xml")),
            bool(result.get("cdr_xml")),
        )
    except smartpse_client.SmartPSEDefinitiveRejection as exc:
        raise FacturacionRejectedException(str(exc), exc.response_data) from exc
    except smartpse_client.SmartPSEException as exc:
        raise FacturacionException(str(exc), getattr(exc, "response_data", None),
                                  status_code=getattr(exc, "status_code", None)) from exc

    if requires_remote_verification:
        return _verify_smartpse_remote_document(
            client,
            tenant,
            provider_payload,
            nombre_archivo,
            require_cdr=True,
            process_result=result,
            process_response=data,
            process_endpoint=provider_endpoint,
        )

    if status_endpoint and result.get("pending") and result.get("ticket"):
        if not poll_async:
            return result
        return _poll_smartpse_ticket(
            client,
            tenant,
            provider_payload,
            result["ticket"],
            nombre_archivo,
            result.get("xml"),
            result.get("hash"),
        )
    return result


def _enviar_a_api(
    payload,
    user,
    endpoint,
    *,
    status_endpoint: str | None = None,
    poll_async: bool = True,
    extra_payload: dict | None = None,
    xml_content_override: str | None = None,
):
    return _enviar_a_smartpse(
        payload,
        user,
        endpoint,
        status_endpoint=status_endpoint,
        poll_async=poll_async,
        extra_payload=extra_payload,
        xml_content_override=xml_content_override,
    )


def emitir_factura(
    cotizacion: models.Cotizacion,
    db: Session,
    user: models.User,
    tipo_doc_override=None,
    tipo_operacion_override: str | None = None,
    serie_override: str | None = None,
    prepared_sale: dict | None = None,
):
    if prepared_sale:
        result = _enviar_a_api(prepared_sale["payload"], user, "/invoice/send",
                               xml_content_override=prepared_sale["unsigned_xml"])
        return _attach_sale_artifacts(result, user)
    if tipo_doc_override:
        tipo_comprobante = tipo_doc_override
    else:
        tipo_cliente = obtener_tipo_documento_codigo(cotizacion.cliente.tipo_documento)
        tipo_comprobante = "01" if tipo_cliente == "6" else "03"

    serie = serie_override or ("F001" if tipo_comprobante == "01" else "B001")
    payload, _ = _base_payload(
        cotizacion,
        user,
        tipo_comprobante,
        tipo_operacion_override=tipo_operacion_override,
    )
    payload["serie"] = serie_override or cotizacion.serie or serie
    payload["correlativo"] = _provider_correlativo(cotizacion.correlativo or cotizacion.id)

    payload = _aplicar_detraccion(payload, cotizacion, user, db)
    payload = _aplicar_anticipos(payload, cotizacion, user)
    payload = _sync_invoice_totals(payload)

    result = _enviar_a_api(payload, user, "/invoice/send")
    return _attach_sale_artifacts(result, user)


def prepare_sale_document(cotizacion, db, user, tipo_comprobante):
    """Freeze exact bytes and fiscal data before any provider submission."""
    payload, _ = _base_payload(cotizacion, user, tipo_comprobante)
    payload["serie"] = cotizacion.serie
    payload["correlativo"] = _provider_correlativo(cotizacion.correlativo or cotizacion.id)
    payload = _sync_invoice_totals(_aplicar_anticipos(_aplicar_detraccion(payload, cotizacion, user, db), cotizacion, user))
    payload = _prepare_smartpse_payload(payload, "/invoice/send")
    xml = _build_smartpse_xml(payload, "/invoice/send")
    # Decimal strings preserve the original precision when stored in JSON.
    frozen_payload = json.loads(json.dumps(payload, default=lambda value: str(value)))
    return {"payload": frozen_payload, "unsigned_xml": xml,
            "nombre_archivo": smartpse_ubl_service.build_smartpse_filename(payload), "stage": "prepared",
            "provider_environment": getattr(user.tenant, "smartpse_environment", None)}


def validate_sale_response_xml(payload: dict, response: dict, *, frozen_xml: str | None = None) -> dict:
    """Verify provider XML and preserve the exact bytes of an already signed sale."""
    from services import fiscal_evidence_service

    original = dict(response)
    normalized = dict(original)
    try:
        recovered_xml = None
        for key in ("xml_firmado", "xml"):
            if not original.get(key):
                continue
            candidate = smartpse_response.extract_xml_from_signed_zip(original[key])
            if not candidate:
                raise smartpse_client.SmartPSEException("La respuesta no contiene un XML fiscal verificable.")
            if (frozen_xml and candidate != frozen_xml) or (recovered_xml and candidate != recovered_xml):
                raise smartpse_client.SmartPSEException(
                    "El proveedor devolvio otro XML para una identidad ya firmada; requiere conciliacion.")
            recovered_xml = candidate
        verified_xml = frozen_xml or recovered_xml
        if verified_xml:
            fiscal_evidence_service.validate_signed_sale_xml(verified_xml, payload)
            normalized["xml_firmado"] = verified_xml
    except smartpse_client.SmartPSEException as exc:
        exc.response_data = original
        raise
    return normalized


def _recover_panel_invoice(cotizacion, tenant, prepared_sale, payload, nombre_archivo, *, validated_xml=None):
    """Recover cached evidence only for the frozen identity of an enrolled invoice."""
    environment = (prepared_sale or {}).get("provider_environment")
    if environment not in {"demo", "produccion"} or environment != tenant.smartpse_environment:
        raise FacturacionException("La recuperacion del panel requiere el ambiente fiscal original confirmado.")
    if (str(payload.get("tipoDoc")) != "01" or str(cotizacion.tipo_comprobante) != "01"
            or str((payload.get("company") or {}).get("ruc")) != str(tenant.business_ruc)
            or str(payload.get("serie")) != str(cotizacion.serie)
            or _provider_correlativo(payload.get("correlativo")) != _provider_correlativo(cotizacion.correlativo)
            or prepared_sale.get("nombre_archivo") != nombre_archivo):
        raise FacturacionException("La identidad fiscal original no coincide; recuperacion del panel bloqueada.")
    from services import fiscal_evidence_service
    local_xml = cotizacion.sunat_xml_content
    frozen_xml = local_xml or validated_xml
    if frozen_xml:
        fiscal_evidence_service.validate_signed_sale_xml(frozen_xml, payload)
    try:
        response = smartpse_panel_client.get_default_client().recover_invoice(
            tenant, nombre_archivo, environment=environment, include_xml=not bool(local_xml),
        )
    except smartpse_client.SmartPSEException as exc:
        exc.response_data = dict(exc.response_data or {}, recovery_source="smartpse_panel")
        raise
    response = dict(response, recovery_source="smartpse_panel")
    response = validate_sale_response_xml(payload, response, frozen_xml=frozen_xml)
    if not (response.get("xml_firmado") or response.get("xml")):
        response.pop("cdr", None)
        response["estado"] = 202
    if not response.get("cdr"):
        response["estado"] = 202
    return response


def _can_recover_consult_error_from_panel(exc: smartpse_client.SmartPSEException) -> bool:
    status = exc.status_code
    if status is not None:
        return type(status) is int and (status == 404 or 500 <= status < 600)
    return isinstance(exc.__cause__, (requests.exceptions.Timeout, requests.exceptions.ConnectionError))


def consultar_documento_fiscal(
    cotizacion: models.Cotizacion,
    user: models.User,
    *,
    tipo_doc_override: str | None = None,
    prepared_sale: dict | None = None,
):
    """Reconcile a submitted invoice/receipt without invoking the send endpoint."""
    tenant = getattr(user, "tenant", None)
    if not tenant or tenant.id != cotizacion.tenant_id:
        raise FacturacionException("El documento fiscal no pertenece al tenant autenticado.")

    tipo_comprobante = (
        tipo_doc_override
        or cotizacion.tipo_comprobante
        or ("01" if obtener_tipo_documento_codigo(cotizacion.cliente.tipo_documento) == "6" else "03")
    )
    if prepared_sale:
        payload = prepared_sale["payload"]
    else:
        payload, _ = _base_payload(cotizacion, user, tipo_comprobante)
        payload["serie"] = cotizacion.serie
        payload["correlativo"] = _provider_correlativo(cotizacion.correlativo or cotizacion.id)
    nombre_archivo = smartpse_ubl_service.build_smartpse_filename(payload)
    client = smartpse_client.get_default_client()
    panel_enabled = (str(tipo_comprobante) == "01" and str(payload.get("tipoDoc")) == "01"
                     and smartpse_panel_client.enabled_for_tenant(tenant.id))
    response = {}
    recovered_from_panel = False
    api_transport_failure = False
    validated_api_xml = None

    def recovery_metadata():
        metadata = {"recovery_source": "smartpse_panel"} if recovered_from_panel else {}
        if api_transport_failure:
            metadata["api_transport_failure"] = True
        return metadata

    try:
        try:
            response = dict(client.consult_ticket(tenant, nombre_archivo))
            response.pop("recovery_source", None)
            response.pop("api_transport_failure", None)
            response = validate_sale_response_xml(payload, response, frozen_xml=cotizacion.sunat_xml_content)
            validated_api_xml = response.get("xml_firmado")
        except smartpse_client.SmartPSEException as exc:
            exc.response_data = dict(exc.response_data or {})
            exc.response_data.pop("recovery_source", None)
            exc.response_data.pop("api_transport_failure", None)
            if not panel_enabled or not _can_recover_consult_error_from_panel(exc):
                raise
            api_transport_failure = exc.status_code != 404
            if exc.response_data.get("xml_firmado") or exc.response_data.get("xml"):
                validated_error = validate_sale_response_xml(
                    payload, exc.response_data, frozen_xml=cotizacion.sunat_xml_content)
                validated_api_xml = validated_error.get("xml_firmado")
            try:
                response = _recover_panel_invoice(cotizacion, tenant, prepared_sale, payload, nombre_archivo,
                                                 validated_xml=validated_api_xml)
                recovered_from_panel = True
            except (smartpse_client.SmartPSEException, FacturacionException):
                if exc.status_code == 404:
                    raise
                # Keep the API outage visible when the secondary read also fails.
                raise exc
        else:
            if panel_enabled and not response.get("cdr"):
                response = _recover_panel_invoice(cotizacion, tenant, prepared_sale, payload, nombre_archivo,
                                                 validated_xml=validated_api_xml)
                recovered_from_panel = True
        result = smartpse_response.build_smartpse_result(
            payload,
            response,
            endpoint=f"/api/cpe/consultar/{nombre_archivo}",
            status_code=200,
            require_cdr=True,
        )
        result.update(recovery_metadata())
    except smartpse_client.SmartPSEDefinitiveRejection as exc:
        raise FacturacionRejectedException(str(exc), response or exc.response_data,
                                           partial_result=recovery_metadata()) from exc
    except smartpse_client.SmartPSEException as exc:
        partial_result = recovery_metadata()
        if validated_api_xml:
            # Preserve the first verified bytes even when the secondary response
            # is discordant; error persistence must not freeze its replacement.
            partial_result["xml"] = validated_api_xml
        raise FacturacionException(str(exc), getattr(exc, "response_data", None),
                                  status_code=getattr(exc, "status_code", None),
                                  partial_result=partial_result) from exc

    if result.get("pending"):
        raise FacturacionException(
            f"Smart PSE mantiene {nombre_archivo} en proceso; se consultara nuevamente.",
            response, partial_result=result
        )

    try:
        smartpse_response.validate_sale_cdr(result.get("cdr_xml") or "", payload)
    except smartpse_client.SmartPSEDefinitiveRejection as exc:
        raise FacturacionRejectedException(str(exc), response or exc.response_data) from exc
    except smartpse_client.SmartPSEException as exc:
        raise FacturacionException(str(exc), response, partial_result=result) from exc

    identity = smartpse_response.extract_sale_document_identity(result.get("xml"))
    mismatches = _smartpse_identity_mismatches(_smartpse_expected_identity(payload), identity)
    if mismatches:
        raise FacturacionException(
            "Smart PSE remote verification mismatch: " + "; ".join(mismatches), response, partial_result=result
        )

    result["provider_document_name"] = nombre_archivo
    result["provider_verification_status"] = "verified"
    result["provider_verified_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    result["provider_verification_error"] = None
    return _attach_sale_artifacts(result, user)


def emitir_nota(
    nota: models.Cotizacion,
    doc_afectado: models.Cotizacion,
    user: models.User,
    cod_motivo: str,
    descripcion: str,
    tipo_nota: str,
):
    tipo_comprobante = "07" if tipo_nota == "credito" else "08"
    serie_nota = "FF01" if (doc_afectado.serie or "").startswith("F") else "BB01"

    payload, _ = _base_payload(nota, user, tipo_comprobante)
    payload["serie"] = nota.serie or serie_nota
    payload["correlativo"] = _provider_correlativo(nota.correlativo or nota.id)
    payload.update(
        _build_note_reference_payload(
            nota,
            doc_afectado=doc_afectado,
            cod_motivo=cod_motivo,
            descripcion=descripcion,
        )
    )
    payload["mtoImpVenta"] = calculations.redondear(
        payload.get("mtoImpVenta", payload.get("mtoImporteTotal", 0))
    )
    payload["mtoImporteTotal"] = payload["mtoImpVenta"]

    result = _enviar_a_api(payload, user, "/note/send")
    return _attach_sale_artifacts(result, user)


def _build_summary_payload(comprobante, motivo: str, user) -> dict:
    fecha_operacion = _current_issue_datetime()
    cliente = comprobante.cliente
    total = calculations.redondear(getattr(comprobante, "total_venta", 0))
    total_gravada = calculations.redondear(getattr(comprobante, "total_gravada", 0))
    total_inafecta = calculations.redondear(getattr(comprobante, "total_inafecta", 0))
    total_exonerada = calculations.redondear(getattr(comprobante, "total_exonerada", 0))
    total_igv = calculations.redondear(getattr(comprobante, "total_igv", 0))

    return {
        "fecGeneracion": fecha_operacion,
        "fecResumen": fiscal_time.iso_lima(comprobante.fecha_emision),
        "correlativo": _build_batch_correlativo(fecha_operacion),
        "moneda": comprobante.moneda or "PEN",
        "company": _build_company_payload(user),
        "details": [
            {
                "tipoDoc": comprobante.tipo_comprobante,
                "serieNro": _document_number(comprobante),
                "estado": "3",
                "clienteTipo": obtener_tipo_documento_codigo(getattr(cliente, "tipo_documento", None)),
                "clienteNro": str(getattr(cliente, "numero_documento", "00000000") or "00000000"),
                "total": total,
                "mtoOperGravadas": total_gravada,
                "mtoOperInafectas": total_inafecta,
                "mtoOperExoneradas": total_exonerada,
                "mtoOperExportacion": calculations.Decimal("0.00"),
                "mtoOperGratuitas": calculations.Decimal("0.00"),
                "mtoOtrosCargos": calculations.Decimal("0.00"),
                "mtoIGV": total_igv,
                "mtoIvap": calculations.Decimal("0.00"),
                "mtoIcbper": calculations.Decimal("0.00"),
                "mtoISC": calculations.Decimal("0.00"),
                "mtoOtrosTributos": calculations.Decimal("0.00"),
                "desMotivoBaja": motivo,
            }
        ],
    }


def anular_comprobante(comprobante: models.Cotizacion, motivo: str, user: models.User):
    fecha_generacion = fiscal_time.iso_lima(comprobante.fecha_emision)
    fecha_comunicacion = _current_issue_datetime()
    payload = {
        "correlativo": _build_batch_correlativo(fecha_comunicacion),
        "fecGeneracion": fecha_generacion,
        "fecComunicacion": fecha_comunicacion,
        "company": _build_company_payload(user),
        "details": [
            {
                "tipoDoc": comprobante.tipo_comprobante,
                "serie": comprobante.serie,
                "correlativo": str(comprobante.correlativo).zfill(6),
                "desMotivoBaja": motivo,
            }
        ],
    }
    if comprobante.tipo_comprobante == "03" or (
        comprobante.tipo_comprobante in {"07", "08"} and (comprobante.serie or "").startswith("B")
    ):
        summary_payload = _build_summary_payload(comprobante, motivo, user)
        return _enviar_a_api(
            summary_payload,
            user,
            "/summary/send",
            status_endpoint="/summary/status",
            poll_async=False,
        )

    return _enviar_a_api(
        payload,
        user,
        "/voided/send",
        status_endpoint="/voided/status",
        poll_async=False,
    )


def _resolve_guide_recipient(guia, user=None) -> dict:
    if getattr(guia, "destinatario_nro_doc", None):
        return {
            "tipoDoc": guia.destinatario_tipo_doc or "6",
            "numDoc": guia.destinatario_nro_doc,
            "rznSocial": guia.destinatario_razon_social or "-",
        }
    cotizacion = getattr(guia, "cotizacion", None)
    cliente = getattr(guia, "cliente", None) or (getattr(cotizacion, "cliente", None) if cotizacion else None)
    if not cliente and getattr(guia, "motivo_traslado", None) == "04" and user is not None:
        return {
            "tipoDoc": "6",
            "numDoc": _get_company_ruc(user),
            "rznSocial": _get_company_name(user),
        }
    if not cliente:
        raise FacturacionException(
            "La guia requiere un cliente destinatario o una cotizacion con cliente para construir el destinatario."
        )
    return {
        "tipoDoc": obtener_tipo_documento_codigo(cliente.tipo_documento),
        "numDoc": str(cliente.numero_documento).strip(),
        "rznSocial": cliente.razon_social or "-",
    }


def _build_company_payload_gre(user, *, establishment_code: str | None = None, address_override: str | None = None, ubigeo_override: str | None = None) -> dict:
    """Company payload para GRE: incluye codLocal requerido por SUNAT Nueva GRE."""
    company_ruc = _get_company_ruc(user)
    company_name = _get_company_name(user)
    company_address = _get_company_address(user)

    if not company_ruc:
        raise FacturacionException("Emisor sin RUC configurado.")
    if not company_name:
        raise FacturacionException("Emisor sin razon social configurada.")

    address = _build_address_payload(address_override or company_address)
    if ubigeo_override:
        address["ubigueo"] = ubigeo_override
    address["codLocal"] = establishment_code or "0000"

    return {
        "ruc": company_ruc,
        "razonSocial": company_name,
        "nombreComercial": company_name,
        "address": address,
    }


def _base_payload_gre(guia, user):
    cotizacion = getattr(guia, "cotizacion", None)
    cliente = getattr(guia, "cliente", None) or (getattr(cotizacion, "cliente", None) if cotizacion else None)
    destinatario_ruc = str(cliente.numero_documento).strip() if cliente and cliente.numero_documento else None
    company_ruc = _get_company_ruc(user)
    llegada = {
        "ubigueo": guia.llegada_ubigeo or DEFAULT_UBIGEO,
        "direccion": guia.llegada_direccion,
    }
    if destinatario_ruc:
        llegada["ruc"] = destinatario_ruc
    if getattr(guia, "llegada_codigo_local", None):
        llegada["codLocal"] = guia.llegada_codigo_local
    elif guia.motivo_traslado == "04" or (destinatario_ruc and destinatario_ruc == company_ruc):
        llegada["codLocal"] = "0000"
    if guia.motivo_traslado == "04":
        llegada["ruc"] = company_ruc

    tipo_documento = str(getattr(guia, "tipo_documento", None) or "09")
    if not getattr(guia, "serie", None):
        raise ValueError("La guía no tiene una serie fiscal asignada.")
    payload = {
        "version": 2022,
        "tipoDoc": tipo_documento,
        "serie": guia.serie,
        "correlativo": str(guia.correlativo).zfill(6),
        "fechaEmision": _gre_datetime(getattr(guia, "fecha_emision", None)),
        "observacion": guia.descripcion_motivo or "GUIA DE REMISION",
        "company": _build_company_payload_gre(
            user,
            establishment_code=getattr(guia, "partida_codigo_local", None),
            address_override=guia.partida_direccion if guia.motivo_traslado == "04" else None,
            ubigeo_override=guia.partida_ubigeo if guia.motivo_traslado == "04" else None,
        ),
        "destinatario": _resolve_guide_recipient(guia, user),
        "envio": {
            "codTraslado": guia.motivo_traslado,
            "desTraslado": (guia.descripcion_motivo or "VENTA").upper(),
            "modTraslado": guia.modalidad_traslado,
            "fecTraslado": _gre_datetime(guia.fecha_traslado),
            "pesoTotal": getattr(guia, "peso_bruto_total", 0),
            "undPesoTotal": guia.unidad_medida_peso or "KGM",
            "llegada": llegada,
            "partida": {
                "ubigueo": guia.partida_ubigeo or DEFAULT_UBIGEO,
                "direccion": guia.partida_direccion,
                "codLocal": getattr(guia, "partida_codigo_local", None) or "0000",
                "ruc": company_ruc,
            },
        },
        "details": [
            {
                "cantidad": item.cantidad,
                "unidad": item.unidad_medida or "NIU",
                "descripcion": item.descripcion,
                "codigo": item.codigo_producto or f"ITEM-{index:03d}",
            }
            for index, item in enumerate(guia.items, start=1)
        ],
    }
    if getattr(guia, "observaciones", None):
        payload["observacion"] = guia.observaciones

    if getattr(guia, "fiscal_document_id", None) and tipo_documento == "09":
        fiscal_document = getattr(guia, "cotizacion", None)
        if fiscal_document and fiscal_document.serie and fiscal_document.correlativo:
            payload["documentosRelacionados"] = [{
                "tipo_documento": fiscal_document.tipo_comprobante,
                "serie": fiscal_document.serie,
                "numero": str(fiscal_document.correlativo),
                "ruc_emisor": company_ruc,
            }]
    if tipo_documento == "31":
        payload["remitente"] = {
            "tipoDoc": guia.remitente_tipo_doc or "6",
            "numDoc": guia.remitente_nro_doc,
            "rznSocial": guia.remitente_razon_social,
        }
        payload["envio"]["pagadorFlete"] = guia.pagador_flete_tipo or "Remitente"
        if guia.pagador_flete_tipo == "Tercero":
            payload["pagador"] = {
                "tipoDoc": guia.pagador_tipo_doc,
                "numDoc": guia.pagador_nro_doc,
                "rznSocial": guia.pagador_razon_social,
            }
        references = []
        external = getattr(guia, "external_gre_reference", None)
        if external:
            references.append({
                "tipo_documento": "09",
                "serie": external.series,
                "numero": external.number,
                "ruc_emisor": external.issuer_ruc,
            })
        if references:
            payload["documentosRelacionados"] = references

    if guia.numero_bultos:
        payload["envio"]["numBultos"] = guia.numero_bultos
    if guia.sustento_peso:
        payload["envio"]["sustentoPeso"] = guia.sustento_peso
    if guia.ind_transbordo is not None:
        payload["envio"]["indTransbordo"] = bool(guia.ind_transbordo)
    payload["envio"]["indicadorM1L"] = bool(getattr(guia, "indicador_m1_l", False))
    payload["envio"]["registrarVehiculoTransportista"] = bool(
        getattr(guia, "registrar_vehiculo_transportista", False)
    )
    if guia.num_contenedor:
        payload["envio"]["numContenedor"] = guia.num_contenedor
    if guia.cod_puerto:
        payload["envio"]["codPuerto"] = guia.cod_puerto

    if tipo_documento == "31":
        # A GRE 31 is emitted by the carrier itself. Never let the seller or
        # form-supplied party become the issuer/carrier silently.
        payload["envio"]["transportista"] = {
            "tipoDoc": "6",
            "numDoc": company_ruc,
            "rznSocial": payload["company"]["razonSocial"],
            "nroMtc": guia.transportista_nro_mtc,
        }
        if not guia.vehiculo_placa or not guia.conductor_nro_doc:
            raise FacturacionException(
                "La GRE transportista requiere vehículo y conductor del tenant transportista."
            )
        payload["envio"]["vehiculo"] = {
            "placa": guia.vehiculo_placa,
            "nroCirculacion": guia.vehiculo_nro_circulacion,
            "codEmisor": guia.vehiculo_cod_emisor,
            "nroAutorizacion": guia.vehiculo_nro_autorizacion,
        }
        payload["envio"]["choferes"] = [{
            "tipo": "Principal",
            "tipoDoc": guia.conductor_tipo_doc or "1",
            "nroDoc": guia.conductor_nro_doc,
            "nombres": guia.conductor_nombres,
            "apellidos": guia.conductor_apellidos,
            "licencia": guia.conductor_licencia,
        }]
    elif guia.modalidad_traslado == "01":
        if not guia.transportista_ruc and not guia.indicador_m1_l:
            raise FacturacionException(
                "La guia con traslado publico requiere RUC del transportista."
            )
        payload["envio"]["fecEntrega"] = _gre_datetime(
            getattr(guia, "fecha_entrega_transportista", None) or guia.fecha_traslado
        )
        if guia.indicador_m1_l:
            payload["envio"]["vehiculo"] = {"placa": guia.vehiculo_placa}
        else:
            transportista = {
                "tipoDoc": "6",
                "numDoc": guia.transportista_ruc,
                "rznSocial": guia.transportista_razon_social or "-",
            }
            if guia.transportista_nro_mtc:
                transportista["nroMtc"] = guia.transportista_nro_mtc
            payload["envio"]["transportista"] = transportista
            payload["tercero"] = {
                "tipoDoc": "6",
                "numDoc": guia.transportista_ruc,
                "rznSocial": guia.transportista_razon_social or "-",
            }
        if getattr(guia, "registrar_vehiculo_transportista", False) and not guia.indicador_m1_l:
            payload["envio"]["vehiculo"] = {
                "placa": guia.vehiculo_placa,
                "nroCirculacion": guia.vehiculo_nro_circulacion,
                "codEmisor": guia.vehiculo_cod_emisor,
                "nroAutorizacion": guia.vehiculo_nro_autorizacion,
            }
            payload["envio"]["choferes"] = [{
                "tipo": "Principal",
                "tipoDoc": guia.conductor_tipo_doc or "1",
                "nroDoc": guia.conductor_nro_doc,
                "nombres": guia.conductor_nombres,
                "apellidos": guia.conductor_apellidos,
                "licencia": guia.conductor_licencia,
            }]
    elif guia.indicador_m1_l:
        payload["envio"]["vehiculo"] = {"placa": guia.vehiculo_placa}
    else:
        if not guia.vehiculo_placa or not guia.conductor_nro_doc:
            raise FacturacionException(
                "La guia con traslado privado requiere placa y documento del conductor."
            )
        payload["envio"]["vehiculo"] = {
            "placa": guia.vehiculo_placa,
        }
        if guia.vehiculo_nro_circulacion:
            payload["envio"]["vehiculo"]["nroCirculacion"] = guia.vehiculo_nro_circulacion
        if guia.vehiculo_cod_emisor:
            payload["envio"]["vehiculo"]["codEmisor"] = guia.vehiculo_cod_emisor
        if guia.vehiculo_nro_autorizacion:
            payload["envio"]["vehiculo"]["nroAutorizacion"] = guia.vehiculo_nro_autorizacion
        chofer = {
            "tipo": "Principal",
            "tipoDoc": guia.conductor_tipo_doc or "1",
            "nroDoc": guia.conductor_nro_doc,
        }
        if guia.conductor_nombres:
            chofer["nombres"] = guia.conductor_nombres
        if guia.conductor_apellidos:
            chofer["apellidos"] = guia.conductor_apellidos
        if guia.conductor_licencia:
            chofer["licencia"] = guia.conductor_licencia
        payload["envio"]["choferes"] = [chofer]

    return payload


def emitir_guia_remision(guia, user, *, prepared_payload=None, prepared_xml=None):
    payload = prepared_payload if prepared_payload is not None else _base_payload_gre(guia, user)
    if payload.get("company", {}).get("ruc") != _get_company_ruc(user):
        raise FacturacionException("El RUC emisor cambió después de encolar la guía.")
    if (payload.get("tipoDoc"), payload.get("serie"), int(payload.get("correlativo"))) != (
        str(getattr(guia, "tipo_documento", None) or "09"), guia.serie, guia.correlativo
    ):
        raise FacturacionException("El documento congelado no corresponde a la guía encolada.")
    extra_payload = _smartpse_gre_request_credentials(user)
    return _enviar_a_api(
        payload,
        user,
        "/despatch/send",
        status_endpoint=None,
        poll_async=False,
        extra_payload=extra_payload,
        xml_content_override=prepared_xml,
    )


def consultar_guia_remision(guia, user):
    """Obtain the definitive result of a previously submitted GRE without resending it."""
    tenant = getattr(user, "tenant", None)
    if not tenant or tenant.id != guia.tenant_id:
        raise FacturacionException("La guía no pertenece al tenant autenticado.")
    payload = guia.frozen_payload
    if not payload:
        raise FacturacionException("No existe un payload congelado para conciliar la guía.")
    name = smartpse_ubl_service.build_smartpse_filename(payload)
    client = smartpse_client.get_default_client()
    extra_payload = _smartpse_gre_request_credentials(user)
    try:
        consult_kwargs = {}
        if extra_payload is not None:
            consult_kwargs["extra_payload"] = extra_payload
        data = client.consult_ticket(tenant, name, **consult_kwargs)
        return smartpse_response.build_smartpse_result(
            payload,
            data,
            endpoint=f"/api/cpe/consultar/{name}",
            status_code=200,
            ticket=guia.sunat_ticket,
            require_cdr=True,
        )
    except smartpse_client.SmartPSEDefinitiveRejection as exc:
        raise FacturacionRejectedException(str(exc), exc.response_data) from exc
    except smartpse_client.SmartPSEException as exc:
        raise FacturacionException(str(exc)) from exc


def _summary_datetime(value) -> str:
    if isinstance(value, datetime):
        return _current_issue_datetime(value)
    text = str(value or "").strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return f"{text}T00:00:00-05:00"
    return text


def build_resumen_diario_payload(payload: dict, user) -> dict:
    """Build a manual RC; cancellations must use the fiscal void job."""
    prepared = dict(payload or {})
    if any(str(detail.get("estado") or "1").strip() == "3" for detail in prepared.get("details") or []):
        raise ValueError(
            "Para anular una boleta use la opción Dar de baja del comprobante; así Inkora la marca como anulada."
        )
    prepared["company"] = _build_company_payload(user)
    prepared["moneda"] = str(prepared.get("moneda") or "PEN").strip().upper()
    prepared["fecGeneracion"] = _summary_datetime(prepared.get("fecGeneracion"))
    prepared["fecResumen"] = _summary_datetime(prepared.get("fecResumen"))
    try:
        generation_date = datetime.fromisoformat(prepared["fecGeneracion"]).date()
        summary_date = datetime.fromisoformat(prepared["fecResumen"]).date()
    except (TypeError, ValueError) as exc:
        raise ValueError("Fecha de generación o de los comprobantes inválida.") from exc
    if summary_date > generation_date:
        raise ValueError("La fecha de los comprobantes (fecResumen) no puede ser posterior a la fecha de generación (fecGeneracion).")
    correlativo = str(prepared.get("correlativo") or "").strip().upper()
    prepared["correlativo"] = smartpse_ubl_service.normalize_batch_correlativo(
        {**prepared, "correlativo": correlativo},
        "RC",
    )
    if prepared["correlativo"].split("-", 1)[0] != generation_date.strftime("%Y%m%d"):
        raise ValueError("La fecha del correlativo RC debe coincidir con la fecha de generación (fecGeneracion).")

    normalized_details = []
    for detail in prepared.get("details") or []:
        normalized = dict(detail or {})
        for key in (
            "total",
            "mtoOperGravadas",
            "mtoOperInafectas",
            "mtoOperExoneradas",
            "mtoOperExportacion",
            "mtoOperGratuitas",
            "mtoOtrosCargos",
            "mtoIGV",
            "mtoIvap",
            "mtoIcbper",
            "mtoISC",
            "mtoOtrosTributos",
        ):
            normalized[key] = calculations.redondear(normalized.get(key, 0))
        normalized["tipoDoc"] = str(normalized.get("tipoDoc") or "03").zfill(2)
        serie_nro = str(normalized.get("serieNro") or "").strip().upper()
        if "-" in serie_nro:
            serie, numero = serie_nro.split("-", 1)
            if numero.isdigit():
                serie_nro = f"{serie}-{numero.zfill(6)}"
        normalized["serieNro"] = serie_nro
        normalized["estado"] = str(normalized.get("estado") or "1").strip()
        normalized["clienteTipo"] = str(normalized.get("clienteTipo") or "0").strip()
        normalized["clienteNro"] = str(normalized.get("clienteNro") or "00000000").strip()
        normalized_details.append(normalized)
    prepared["details"] = normalized_details
    return prepared


def emitir_resumen_diario(payload: dict, user, *, prepared: bool = False):
    provider_payload = payload if prepared else build_resumen_diario_payload(payload, user)
    return _enviar_a_api(
        provider_payload,
        user,
        "/summary/send",
        status_endpoint="/summary/status",
        poll_async=False,
    )


def consultar_resumen_diario(resumen, user):
    """Consult the frozen RC identity once, using the existing fiscal client."""
    if resumen.tenant_id != user.tenant_id:
        raise FacturacionException("Resumen diario no encontrado para esta empresa.")
    payload = dict(resumen.payload_snapshot or {})
    if not payload.get("correlativo") or not (payload.get("company") or {}).get("ruc"):
        raise FacturacionException("El resumen no conserva su identidad fiscal; requiere revisión.")
    if str(payload["company"]["ruc"]).strip() != _get_company_ruc(user):
        raise FacturacionException("El resumen conserva una identidad de otra empresa; requiere revisión.")
    provider_payload = _prepare_smartpse_payload(payload, "/summary/send")
    nombre_archivo = smartpse_ubl_service.build_smartpse_filename(provider_payload)
    try:
        consult_kwargs = {"extra_payload": {"environment": "demo"}} if _smartpse_demo_mode(user) else {}
        data = smartpse_client.get_default_client().consult_ticket(user.tenant, nombre_archivo, **consult_kwargs)
        return smartpse_response.build_smartpse_result(
            provider_payload, data,
            endpoint=f"/api/cpe/consultar/{nombre_archivo}",
            status_code=200, ticket=resumen.ticket,
        )
    except smartpse_client.SmartPSEDefinitiveRejection as exc:
        raise FacturacionRejectedException(str(exc), exc.response_data) from exc
    except smartpse_client.SmartPSEException as exc:
        raise FacturacionException(str(exc), exc.response_data,
                                  status_code=exc.status_code) from exc


def emitir_comunicacion_baja(payload: dict, user):
    return _enviar_a_api(
        payload,
        user,
        "/voided/send",
        status_endpoint="/voided/status",
        poll_async=False,
    )


def build_retencion_payload(payload: dict, user) -> dict:
    prepared = dict(payload or {})
    prepared["company"] = _build_company_payload(user)
    prepared["serie"] = str(prepared.get("serie") or "R001").strip().upper()
    prepared["correlativo"] = str(prepared.get("correlativo") or "").strip()
    prepared["fechaEmision"] = _summary_datetime(prepared.get("fechaEmision"))
    prepared["regimen"] = str(prepared.get("regimen") or prepared.get("regResolucion") or "01").strip().zfill(2)
    prepared["tasa"] = calculations.redondear(prepared.get("tasa") or 3)

    proveedor = dict(prepared.get("proveedor") or prepared.get("client") or {})
    proveedor["tipoDoc"] = str(proveedor.get("tipoDoc") or "6").strip()
    proveedor["numDoc"] = str(proveedor.get("numDoc") or "").strip()
    proveedor["rznSocial"] = str(proveedor.get("rznSocial") or proveedor.get("razonSocial") or "").strip()
    if "address" not in proveedor:
        proveedor["address"] = _build_address_payload(proveedor.get("direccion"))
    prepared["proveedor"] = proveedor
    prepared.pop("client", None)
    prepared.pop("regResolucion", None)

    normalized_details = []
    for detail in prepared.get("details") or []:
        normalized = dict(detail or {})
        serie_nro = str(normalized.pop("serieNro", "") or normalized.get("numDoc") or "").strip().upper()
        normalized["tipoDoc"] = str(normalized.get("tipoDoc") or "01").strip().zfill(2)
        normalized["numDoc"] = serie_nro
        normalized["fechaEmision"] = _summary_datetime(normalized.get("fechaEmision"))
        fecha_retencion = normalized.get("fechaRetencion") or normalized.get("fechaRet") or prepared.get("fechaEmision")
        normalized["fechaRetencion"] = _summary_datetime(fecha_retencion)
        normalized["moneda"] = str(normalized.get("moneda") or "PEN").strip().upper()

        imp_retenido = normalized.get("impRetenido", normalized.get("mtoRetenido", 0))
        imp_pagar = normalized.get("impPagar", normalized.get("impTotalPagado", 0))
        imp_total = normalized.get("impTotal", normalized.get("mtoBaseRet", 0))
        imp_retenido = calculations.redondear(imp_retenido)
        imp_pagar = calculations.redondear(imp_pagar)
        imp_total = calculations.redondear(imp_total or (imp_pagar + imp_retenido))

        normalized["impTotal"] = imp_total
        normalized["impRetenido"] = imp_retenido
        normalized["impPagar"] = imp_pagar
        normalized.pop("mtoRetenido", None)
        normalized.pop("impTotalPagado", None)
        normalized.pop("mtoBaseRet", None)
        normalized.pop("fechaRet", None)

        pagos = normalized.get("pagos") or [
            {
                "moneda": normalized["moneda"],
                "importe": imp_pagar,
                "fecha": normalized["fechaRetencion"],
            }
        ]
        normalized["pagos"] = [
            {
                "moneda": str(pago.get("moneda") or normalized["moneda"]).strip().upper(),
                "importe": calculations.redondear(pago.get("importe") or 0),
                "fecha": _summary_datetime(pago.get("fecha") or normalized["fechaRetencion"]),
            }
            for pago in pagos
        ]

        if "tipoCambio" in normalized and isinstance(normalized.get("tipoCambio"), dict):
            normalized["tipoCambio"] = {
                "fecha": _summary_datetime(normalized["tipoCambio"].get("fecha") or normalized["fechaRetencion"]),
                "factor": calculations.redondear(normalized["tipoCambio"].get("factor") or 1),
                "monedaObj": str(normalized["tipoCambio"].get("monedaObj") or normalized["moneda"]).strip().upper(),
                "monedaRef": str(normalized["tipoCambio"].get("monedaRef") or normalized["moneda"]).strip().upper(),
            }
        else:
            normalized["tipoCambio"] = {
                "fecha": normalized["fechaRetencion"],
                "factor": 1,
                "monedaObj": normalized["moneda"],
                "monedaRef": normalized["moneda"],
            }
        normalized_details.append(normalized)

    prepared["details"] = normalized_details
    if not prepared.get("impRetenido"):
        prepared["impRetenido"] = sum((item["impRetenido"] for item in normalized_details), calculations.Decimal("0.00"))
    if not prepared.get("impPagado"):
        prepared["impPagado"] = sum((item["impPagar"] for item in normalized_details), calculations.Decimal("0.00"))
    prepared["impRetenido"] = calculations.redondear(prepared.get("impRetenido") or 0)
    prepared["impPagado"] = calculations.redondear(prepared.get("impPagado") or 0)
    if not prepared.get("observacion"):
        prepared["observacion"] = "COMPROBANTE DE RETENCION"
    return prepared


def emitir_retencion(payload: dict, user, *, prepared: bool = False):
    provider_payload = payload if prepared else build_retencion_payload(payload, user)
    return _enviar_a_api(provider_payload, user, "/retention/send")


def build_percepcion_payload(payload: dict, user) -> dict:
    prepared = dict(payload or {})
    prepared["company"] = _build_company_payload(user)
    prepared["serie"] = str(prepared.get("serie") or "P001").strip().upper()
    prepared["correlativo"] = str(prepared.get("correlativo") or "").strip()
    prepared["fechaEmision"] = _summary_datetime(prepared.get("fechaEmision"))
    prepared["regimen"] = str(prepared.get("regimen") or prepared.get("regPercepcion") or "01").strip().zfill(2)
    prepared["tasa"] = calculations.redondear(prepared.get("tasa") or prepared.get("tasaPercepcion") or 2)

    cliente = dict(prepared.get("proveedor") or prepared.get("client") or prepared.get("cliente") or {})
    cliente["tipoDoc"] = str(cliente.get("tipoDoc") or "6").strip()
    cliente["numDoc"] = str(cliente.get("numDoc") or "").strip()
    cliente["rznSocial"] = str(cliente.get("rznSocial") or cliente.get("razonSocial") or "").strip()
    if "address" not in cliente:
        cliente["address"] = _build_address_payload(cliente.get("direccion"))
    prepared["proveedor"] = cliente
    prepared.pop("client", None)
    prepared.pop("cliente", None)
    prepared.pop("regPercepcion", None)
    prepared.pop("tasaPercepcion", None)
    prepared.pop("impTotalPercibido", None)

    normalized_details = []
    for detail in prepared.get("details") or []:
        normalized = dict(detail or {})
        serie_nro = str(normalized.pop("serieNro", "") or normalized.get("numDoc") or "").strip().upper()
        normalized["tipoDoc"] = str(normalized.get("tipoDoc") or "01").strip().zfill(2)
        normalized["numDoc"] = serie_nro
        normalized["fechaEmision"] = _summary_datetime(normalized.get("fechaEmision"))
        fecha_percepcion = (
            normalized.get("fechaPercepcion")
            or normalized.get("fechaPerc")
            or normalized.get("fechaCobro")
            or prepared.get("fechaEmision")
        )
        normalized["fechaPercepcion"] = _summary_datetime(fecha_percepcion)
        normalized["moneda"] = str(normalized.get("moneda") or "PEN").strip().upper()

        imp_percibido = normalized.get("impPercibido", normalized.get("impPercepcion", 0))
        imp_cobrar = normalized.get("impCobrar", normalized.get("impConPercepcion", 0))
        imp_total = normalized.get("impTotal", normalized.get("impSinPercepcion", 0))
        imp_percibido = calculations.redondear(imp_percibido)
        imp_cobrar = calculations.redondear(imp_cobrar)
        imp_total = calculations.redondear(imp_total or max(imp_cobrar - imp_percibido, calculations.Decimal("0.00")))

        normalized["impTotal"] = imp_total
        normalized["impPercibido"] = imp_percibido
        normalized["impCobrar"] = imp_cobrar or calculations.redondear(imp_total + imp_percibido)
        normalized.pop("impSinPercepcion", None)
        normalized.pop("impPercepcion", None)
        normalized.pop("impConPercepcion", None)
        normalized.pop("fechaPerc", None)
        normalized.pop("fechaCobro", None)

        cobros = normalized.get("cobros") or [
            {
                "moneda": normalized["moneda"],
                "importe": normalized["impCobrar"],
                "fecha": normalized["fechaPercepcion"],
            }
        ]
        normalized["cobros"] = [
            {
                "moneda": str(cobro.get("moneda") or normalized["moneda"]).strip().upper(),
                "importe": calculations.redondear(cobro.get("importe") or 0),
                "fecha": _summary_datetime(cobro.get("fecha") or normalized["fechaPercepcion"]),
            }
            for cobro in cobros
        ]

        if "tipoCambio" in normalized and isinstance(normalized.get("tipoCambio"), dict):
            normalized["tipoCambio"] = {
                "fecha": _summary_datetime(normalized["tipoCambio"].get("fecha") or normalized["fechaPercepcion"]),
                "factor": calculations.redondear(normalized["tipoCambio"].get("factor") or 1),
                "monedaObj": str(normalized["tipoCambio"].get("monedaObj") or normalized["moneda"]).strip().upper(),
                "monedaRef": str(normalized["tipoCambio"].get("monedaRef") or normalized["moneda"]).strip().upper(),
            }
        else:
            normalized["tipoCambio"] = {
                "fecha": normalized["fechaPercepcion"],
                "factor": 1,
                "monedaObj": normalized["moneda"],
                "monedaRef": normalized["moneda"],
            }
        normalized_details.append(normalized)

    prepared["details"] = normalized_details
    if not prepared.get("impPercibido"):
        prepared["impPercibido"] = sum((item["impPercibido"] for item in normalized_details), calculations.Decimal("0.00"))
    if not prepared.get("impCobrado"):
        prepared["impCobrado"] = sum((item["impCobrar"] for item in normalized_details), calculations.Decimal("0.00"))
    prepared["impPercibido"] = calculations.redondear(prepared.get("impPercibido") or 0)
    prepared["impCobrado"] = calculations.redondear(prepared.get("impCobrado") or 0)
    if not prepared.get("observacion"):
        prepared["observacion"] = "COMPROBANTE DE PERCEPCION"
    return prepared


def emitir_percepcion(payload: dict, user, *, prepared: bool = False):
    provider_payload = payload if prepared else build_percepcion_payload(payload, user)
    return _enviar_a_api(provider_payload, user, "/perception/send")


def build_reversion_payload(payload: dict, user) -> dict:
    prepared = dict(payload or {})
    prepared["company"] = _build_company_payload(user)
    prepared["fecGeneracion"] = _summary_datetime(prepared.get("fecGeneracion"))
    prepared["fecComunicacion"] = _summary_datetime(prepared.get("fecComunicacion"))
    correlativo = str(prepared.get("correlativo") or "").strip().upper()
    prepared["correlativo"] = smartpse_ubl_service.normalize_batch_correlativo(
        {**prepared, "correlativo": correlativo},
        "RR",
    )

    normalized_details = []
    for detail in prepared.get("details") or []:
        normalized = dict(detail or {})
        serie_nro = str(normalized.pop("serieNro", "") or "").strip().upper()
        if serie_nro and "-" in serie_nro and not normalized.get("serie"):
            serie, corr = serie_nro.split("-", 1)
            normalized["serie"] = serie
            normalized["correlativo"] = corr
        normalized["tipoDoc"] = str(normalized.get("tipoDoc") or "").strip().zfill(2)
        normalized["serie"] = str(normalized.get("serie") or "").strip().upper()
        normalized["correlativo"] = str(normalized.get("correlativo") or "").strip()
        normalized["desMotivoBaja"] = str(normalized.get("desMotivoBaja") or "").strip().upper()
        normalized_details.append(normalized)
    prepared["details"] = normalized_details
    return prepared


def emitir_reversion(payload: dict, user, *, prepared: bool = False, poll_async: bool = True):
    provider_payload = payload if prepared else build_reversion_payload(payload, user)
    return _enviar_a_api(
        provider_payload,
        user,
        "/reversion/send",
        status_endpoint="/reversion/status",
        poll_async=poll_async,
    )


def _build_minimal_lookup_payload(comprobante, user) -> dict:
    return {
        "tipoDoc": comprobante.tipo_comprobante,
        "serie": comprobante.serie,
        "correlativo": _provider_correlativo(comprobante.correlativo),
        "company": {"ruc": _get_company_ruc(user)},
    }


def _build_note_reference_payload(
    nota: models.Cotizacion,
    *,
    doc_afectado: models.Cotizacion | None = None,
    cod_motivo: str | None = None,
    descripcion: str | None = None,
) -> dict:
    documento_afectado = doc_afectado or getattr(nota, "nota_referencia", None)
    if not documento_afectado:
        raise FacturacionException(
            "La nota no tiene comprobante afectado referenciado para construir el payload."
        )

    motivo_codigo = (cod_motivo or getattr(nota, "nota_motivo_codigo", None) or "").strip()
    motivo_descripcion = (
        descripcion or getattr(nota, "nota_motivo_descripcion", None) or ""
    ).strip()
    if not motivo_codigo or not motivo_descripcion:
        raise FacturacionException(
            "La nota no tiene motivo persistido; no se puede reconstruir el payload de ApisPeru."
        )

    return {
        "tipDocAfectado": documento_afectado.tipo_comprobante,
        "numDocfectado": _document_number(documento_afectado),
        "codMotivo": motivo_codigo,
        "desMotivo": motivo_descripcion,
    }


def _build_download_payload(comprobante, user) -> dict:
    if comprobante.tipo_comprobante in {"01", "03"}:
        payload, _ = _base_payload(comprobante, user, comprobante.tipo_comprobante)
        payload["serie"] = comprobante.serie
        payload["correlativo"] = _provider_correlativo(comprobante.correlativo)
        return _sync_invoice_totals(payload)

    if comprobante.tipo_comprobante in {"07", "08"}:
        payload, _ = _base_payload(comprobante, user, comprobante.tipo_comprobante)
        payload["serie"] = comprobante.serie
        payload["correlativo"] = _provider_correlativo(comprobante.correlativo)
        payload.update(_build_note_reference_payload(comprobante))
        return _sync_invoice_totals(payload)

    return _build_minimal_lookup_payload(comprobante, user)


def descargar_archivo(tipo_archivo: str, comprobante: models.Cotizacion, user: models.User):
    if tipo_archivo == "xml":
        xml_content = getattr(comprobante, "sunat_xml_content", None)
        if isinstance(xml_content, str) and xml_content.strip():
            return xml_content.encode("utf-8")
        raise FacturacionException(
            f"No hay XML Smart PSE almacenado para {_document_number(comprobante)}."
        )

    if tipo_archivo == "cdr":
        cdr_reference = getattr(comprobante, "sunat_cdr_url", None)
        cdr_content = getattr(comprobante, "sunat_cdr_content", None)
        if storage_service.is_private_storage_reference(cdr_reference):
            try:
                return storage_service.download_private_storage_reference(cdr_reference)
            except Exception:
                if not isinstance(cdr_content, str) or not cdr_content.strip():
                    raise
                logging.getLogger(__name__).warning("cdr_storage_fallback_to_retained_xml")
        if isinstance(cdr_content, str) and cdr_content.strip():
            from services import fiscal_artifact_service

            return fiscal_artifact_service.package_cdr_xml_as_zip(
                cdr_content,
                filename=f"R-{comprobante.serie}-{str(comprobante.correlativo).zfill(8)}.xml",
            )
        raise FacturacionException(
            f"No hay CDR Smart PSE almacenado para {_document_number(comprobante)}."
        )

    raise FacturacionException(
        f"Smart PSE no entrega {tipo_archivo.upper()} renderizado en este flujo backend."
    )


def validate_apisperu_token(
    token: str,
    api_url: str | None = None,
    business_ruc: str | None = None,
) -> dict:
    token = (token or "").strip()
    business_ruc = "".join(ch for ch in str(business_ruc or "") if ch.isdigit()) or None
    token_company_ruc = _extract_token_company_ruc(token)
    matches_business_ruc = (
        token_company_ruc == business_ruc
        if business_ruc and token_company_ruc
        else None
    )
    if not token:
        return {
            "valid": False,
            "message": "Ingrese un token de ApisPeru para validarlo.",
            "provider_status_code": None,
            "provider_detail": None,
            "token_company_ruc": token_company_ruc,
            "matches_business_ruc": matches_business_ruc,
        }

    base_url = (api_url or settings.API_URL).strip().rstrip("/")
    if not base_url:
        return {
            "valid": False,
            "message": "No hay URL de ApisPeru configurada para la validacion.",
            "provider_status_code": None,
            "provider_detail": None,
            "token_company_ruc": token_company_ruc,
            "matches_business_ruc": matches_business_ruc,
        }

    url = f"{base_url}/invoice/send"

    try:
        response = requests.post(
            url,
            data="{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            timeout=15,
        )
    except requests.exceptions.Timeout:
        return {
            "valid": False,
            "message": "ApisPeru no respondio a tiempo al validar el token.",
            "provider_status_code": None,
            "provider_detail": "timeout",
            "token_company_ruc": token_company_ruc,
            "matches_business_ruc": matches_business_ruc,
        }
    except requests.exceptions.ConnectionError:
        return {
            "valid": False,
            "message": "No se pudo conectar con ApisPeru para validar el token.",
            "provider_status_code": None,
            "provider_detail": "connection_error",
            "token_company_ruc": token_company_ruc,
            "matches_business_ruc": matches_business_ruc,
        }

    provider_data = _safe_json(response)
    provider_detail_text = _extract_provider_error_message(provider_data)

    if response.status_code in {400, 422}:
        if business_ruc and token_company_ruc and token_company_ruc != business_ruc:
            return {
                "valid": False,
                "message": (
                    f"El token de ApisPeru es valido, pero pertenece al RUC {token_company_ruc} "
                    f"y no al RUC configurado ({business_ruc})."
                ),
                "provider_status_code": response.status_code,
                "provider_detail": provider_detail_text or "payload_validation_error",
                "token_company_ruc": token_company_ruc,
                "matches_business_ruc": False,
            }

        success_message = (
            "Token aceptado por ApisPeru. "
            "La respuesta del proveedor indica que el payload de prueba fue rechazado, "
            "lo cual confirma que el bearer token funciona."
        )
        if business_ruc and token_company_ruc == business_ruc:
            success_message = f"Token aceptado por ApisPeru y asociado al RUC {business_ruc}."
        elif business_ruc and not token_company_ruc:
            success_message = (
                "Token aceptado por ApisPeru. "
                "No se pudo verificar el RUC asociado desde el JWT del proveedor."
            )

        return {
            "valid": True,
            "message": success_message,
            "provider_status_code": response.status_code,
            "provider_detail": provider_detail_text or "payload_validation_error",
            "token_company_ruc": token_company_ruc,
            "matches_business_ruc": matches_business_ruc,
        }

    company_token_without_payload = (
        response.status_code == 404
        and token_company_ruc is not None
        and "empresa no encontrada" in provider_detail_text.lower()
    )
    if company_token_without_payload:
        if business_ruc and token_company_ruc != business_ruc:
            return {
                "valid": False,
                "message": (
                    f"El token de ApisPeru es valido, pero pertenece al RUC {token_company_ruc} "
                    f"y no al RUC configurado ({business_ruc})."
                ),
                "provider_status_code": response.status_code,
                "provider_detail": provider_detail_text or "company_mismatch",
                "token_company_ruc": token_company_ruc,
                "matches_business_ruc": False,
            }

        return {
            "valid": True,
            "message": (
                f"Token aceptado por ApisPeru y asociado al RUC {token_company_ruc}."
                if token_company_ruc
                else "Token aceptado por ApisPeru."
            ),
            "provider_status_code": response.status_code,
            "provider_detail": provider_detail_text or "company_not_found_without_payload",
            "token_company_ruc": token_company_ruc,
            "matches_business_ruc": matches_business_ruc,
        }

    if response.status_code in {401, 403}:
        return {
            "valid": False,
            "message": "ApisPeru rechazo el token ingresado.",
            "provider_status_code": response.status_code,
            "provider_detail": provider_detail_text or "unauthorized",
            "token_company_ruc": token_company_ruc,
            "matches_business_ruc": matches_business_ruc,
        }

    if response.status_code in {404, 405}:
        return {
            "valid": False,
            "message": "La URL de ApisPeru no es valida o no expone el endpoint esperado.",
            "provider_status_code": response.status_code,
            "provider_detail": provider_detail_text or "invalid_api_url",
            "token_company_ruc": token_company_ruc,
            "matches_business_ruc": matches_business_ruc,
        }

    if response.status_code >= 500:
        return {
            "valid": False,
            "message": "ApisPeru devolvio un error interno al validar el token.",
            "provider_status_code": response.status_code,
            "provider_detail": provider_detail_text or "provider_error",
            "token_company_ruc": token_company_ruc,
            "matches_business_ruc": matches_business_ruc,
        }

    return {
        "valid": False,
        "message": "No se pudo determinar con certeza si el token es valido.",
        "provider_status_code": response.status_code,
        "provider_detail": provider_detail_text or "unexpected_response",
        "token_company_ruc": token_company_ruc,
        "matches_business_ruc": matches_business_ruc,
    }
