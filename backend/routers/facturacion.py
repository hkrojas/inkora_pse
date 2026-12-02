from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, List

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import String, and_, case, cast, desc, func, or_
from sqlalchemy.orm import Session, joinedload

import crud
import fiscal_time
from config import settings
from fiscal_catalogs import (
    normalize_internal_product_code,
    normalize_sunat_unit_code,
    normalize_tax_affectation_code,
)
from services import emission_queue_service, facturacion_service, smartpse_response
from services import sale_dispatch_service
from services import inventory_service
from services import document_actions_service
from services import void_recovery_service
from services.fiscal_presentation_service import presentation_status_expression
from access_control import ROLE_ADMIN, ROLE_SUPERADMIN, get_effective_role
from services import calculations
from services import fiscal_provider_service
from services import beta_feature_flags
import models
import schemas
from api_dependencies import (
    get_current_user,
    get_db_tenant,
    require_document_emitter,
    require_emission_allowed,
    require_admin,
)
from api_utils import raise_internal_server_error
from rate_limit import limiter
from services import fiscal_artifact_service, pdf_storage_service
from services.fiscal_issue_service import resolve_issue_datetime, validate_credit_payment_schedule
from services.facturacion_background_service import process_direct_sunat_emission_bg
from models.tenants import (
    USAGE_LIMIT_KIND_BOLETA,
    USAGE_LIMIT_KIND_FACTURA,
    USAGE_LIMIT_KIND_NOTA_CREDITO,
    USAGE_LIMIT_KIND_NOTA_DEBITO,
)
from services.fiscal_balance_service import ensure_credit_note_within_available_amount
from crud._note_list_read import note_list_projection, note_list_response

router = APIRouter(tags=["facturacion"])

VALID_TIPOS_COMPROBANTE = {"01", "03", "07", "08"}
DOCUMENT_STATUS_FACTURADA = "facturada"
DOCUMENT_STATUS_ANULADA = "anulada"
DOCUMENT_STATUS_PENDIENTE = "pendiente"
DOCUMENT_KIND_QUOTATION = "quotation"
FISCAL_PAGE_STATUSES = ("sent", "pending", "rejected")


def _linked_dispatches(db: Session, tenant_id: int, document_id: int):
    dispatches = db.query(models.SaleDispatch).options(
        joinedload(models.SaleDispatch.lines),
        joinedload(models.SaleDispatch.guides),
    ).filter(
        models.SaleDispatch.tenant_id == tenant_id,
        models.SaleDispatch.fiscal_document_id == document_id,
    ).order_by(models.SaleDispatch.id.desc()).all()
    return [
        {
            "id": dispatch.id,
            "source_document_type": dispatch.source_document_type,
            "status": dispatch.status,
            "version": dispatch.version,
            "departure_confirmed_at": dispatch.departure_confirmed_at,
            "lines": [
                {
                    "document_line_id": line.fiscal_document_item_id,
                    "invoice_line_id": line.fiscal_document_item_id,
                    "quantity": line.quantity,
                    "unit": line.unit_code,
                    "reservation_status": line.reservation_status,
                }
                for line in dispatch.lines
            ],
            "guides": [
                {
                    "id": guide.id,
                    "type": guide.tipo_documento,
                    "number": f"{guide.serie}-{str(guide.correlativo).zfill(6)}",
                    "status": guide.estado,
                }
                for guide in dispatch.guides
            ],
        }
        for dispatch in dispatches
    ]


@router.get("/facturacion/comprobantes/{comprobante_id}/despacho-contexto")
def obtener_contexto_despacho_comprobante(
    comprobante_id: int,
    dispatch_id: int | None = Query(default=None),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    try:
        if dispatch_id is not None:
            dispatch = sale_dispatch_service.get_dispatch(db, current_user.tenant_id, dispatch_id)
            if not dispatch or dispatch.fiscal_document_id != comprobante_id:
                raise HTTPException(404, "Despacho no encontrado para el comprobante.")
        return sale_dispatch_service.get_sales_document_dispatch_context(
            db, current_user.tenant_id, comprobante_id, exclude_dispatch_id=dispatch_id
        )
    except sale_dispatch_service.DispatchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail())


@router.get("/facturacion/comprobantes/{comprobante_id}/guias")
def listar_guias_de_comprobante(
    comprobante_id: int,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    try:
        sale_dispatch_service.get_sales_document_dispatch_context(
            db, current_user.tenant_id, comprobante_id
        )
    except sale_dispatch_service.DispatchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail())
    return _linked_dispatches(db, current_user.tenant_id, comprobante_id)


@router.post("/facturacion/comprobantes/{comprobante_id}/conciliar-despacho-historico")
def conciliar_despacho_historico_comprobante(
    comprobante_id: int,
    payload: schemas.HistoricalDispatchReconciliation,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_admin),
):
    try:
        document = sale_dispatch_service.reconcile_historical_document(
            db, current_user.tenant_id, current_user.id, comprobante_id, payload
        )
        return {"document_id": document.id, "document_type": document.tipo_comprobante, "status": document.dispatch_reconciliation_status}
    except sale_dispatch_service.DispatchError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail())


@router.get("/facturacion/facturas/{factura_id}/despacho-contexto")
def obtener_contexto_despacho_factura(
    factura_id: int,
    dispatch_id: int | None = Query(default=None),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    try:
        if not crud.get_cotizacion(db, factura_id, current_user):
            raise HTTPException(404, "Factura no encontrada para el usuario autenticado.")
        if dispatch_id is not None:
            dispatch = sale_dispatch_service.get_dispatch(db, current_user.tenant_id, dispatch_id)
            if not dispatch or dispatch.fiscal_document_id != factura_id:
                raise HTTPException(404, "Despacho no encontrado para la factura.")
        return sale_dispatch_service.get_invoice_dispatch_context(
            db, current_user.tenant_id, factura_id, exclude_dispatch_id=dispatch_id
        )
    except sale_dispatch_service.DispatchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail())


@router.get("/facturacion/facturas/{factura_id}/guias")
def listar_guias_de_factura(
    factura_id: int,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    if not crud.get_cotizacion(db, factura_id, current_user):
        raise HTTPException(404, "Factura no encontrada para el usuario autenticado.")
    try:
        sale_dispatch_service.get_invoice_dispatch_context(
            db, current_user.tenant_id, factura_id
        )
    except sale_dispatch_service.DispatchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail())
    return _linked_dispatches(db, current_user.tenant_id, factura_id)


@router.post("/facturacion/facturas/{factura_id}/conciliar-despacho-historico")
def conciliar_despacho_historico(
    factura_id: int,
    payload: schemas.HistoricalDispatchReconciliation,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_admin),
):
    try:
        invoice = sale_dispatch_service.reconcile_historical_invoice(
            db, current_user.tenant_id, current_user.id, factura_id, payload
        )
        return {"invoice_id": invoice.id, "status": invoice.dispatch_reconciliation_status}
    except sale_dispatch_service.DispatchError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail())


def _parse_date_bounds(desde: str | None, hasta: str | None) -> tuple[datetime | None, datetime | None]:
    desde_dt = None
    hasta_dt = None
    if desde:
        try:
            desde_dt = datetime.fromisoformat(desde if len(desde) > 10 else f"{desde}T00:00:00")
        except ValueError:
            _raise_bad_request("Fecha 'desde' invalida. Usa formato YYYY-MM-DD.")
    if hasta:
        try:
            hasta_dt = datetime.fromisoformat(hasta if len(hasta) > 10 else f"{hasta}T23:59:59")
        except ValueError:
            _raise_bad_request("Fecha 'hasta' invalida. Usa formato YYYY-MM-DD.")
    return desde_dt, hasta_dt


def _fiscal_doc_tab_filter(tab: str | None):
    normalized = (tab or "all").strip().lower()
    status = presentation_status_expression(models.Cotizacion)
    if normalized == "pending":
        return status.in_(['pending', 'pending_confirmation'])
    if normalized in {'draft', 'emitted', 'rejected', 'voided'}:
        return status == normalized
    return None


def _fiscal_doc_counts(base_query) -> dict[str, int]:
    def count_for(tab: str) -> int:
        query = base_query.with_entities(func.count(models.Cotizacion.id))
        filter_expr = _fiscal_doc_tab_filter(tab)
        if filter_expr is not None:
            query = query.filter(filter_expr)
        return query.scalar() or 0

    return {
        "all": count_for("all"),
        "draft": count_for("draft"),
        "emitted": count_for("emitted"),
        "pending": count_for("pending"),
        "rejected": count_for("rejected"),
        "voided": count_for("voided"),
    }


def _fiscal_doc_counts_aggregate(base_query) -> dict[str, int]:
    """Return all fiscal list tab counts in one database round trip."""
    status = presentation_status_expression(models.Cotizacion)
    row = base_query.with_entities(
        func.count(models.Cotizacion.id).label("all_count"),
        func.sum(case((status == "draft", 1), else_=0)).label("draft_count"),
        func.sum(case((status == "emitted", 1), else_=0)).label("emitted_count"),
        func.sum(
            case((status.in_(["pending", "pending_confirmation"]), 1), else_=0)
        ).label("pending_count"),
        func.sum(case((status == "rejected", 1), else_=0)).label("rejected_count"),
        func.sum(case((status == "voided", 1), else_=0)).label("voided_count"),
    ).one()
    values = row._mapping
    return {
        "all": int(values["all_count"] or 0),
        "draft": int(values["draft_count"] or 0),
        "emitted": int(values["emitted_count"] or 0),
        "pending": int(values["pending_count"] or 0),
        "rejected": int(values["rejected_count"] or 0),
        "voided": int(values["voided_count"] or 0),
    }


def _fiscal_doc_list_columns():
    has_xml = or_(
        func.coalesce(models.Cotizacion.sunat_xml_url, "") != "",
        func.coalesce(models.Cotizacion.sunat_xml_content, "") != "",
    )
    has_cdr = or_(
        func.coalesce(models.Cotizacion.sunat_cdr_url, "") != "",
        func.coalesce(models.Cotizacion.sunat_cdr_content, "") != "",
    )
    return (
        models.Cotizacion.id.label("id"),
        models.Cotizacion.uuid_publico.label("uuid_publico"),
        models.Cotizacion.serie.label("serie"),
        models.Cotizacion.correlativo.label("correlativo"),
        models.Cotizacion.fecha_emision.label("fecha_emision"),
        models.Cotizacion.fecha_vencimiento.label("fecha_vencimiento"),
        models.Cotizacion.moneda.label("moneda"),
        models.Cotizacion.estado.label("estado"),
        models.Cotizacion.document_kind.label("document_kind"),
        models.Cotizacion.source_quote_id.label("source_quote_id"),
        models.Cotizacion.internal_order_number.label("internal_order_number"),
        models.Cotizacion.observaciones.label("observaciones"),
        models.Cotizacion.condicion_pago.label("condicion_pago"),
        models.Cotizacion.total_gravada.label("total_gravada"),
        models.Cotizacion.total_igv.label("total_igv"),
        models.Cotizacion.total_venta.label("total_venta"),
        models.Cotizacion.tipo_comprobante.label("tipo_comprobante"),
        models.Cotizacion.sunat_xml_url.label("sunat_xml_url"),
        models.Cotizacion.sunat_pdf_url.label("sunat_pdf_url"),
        models.Cotizacion.sunat_cdr_url.label("sunat_cdr_url"),
        models.Cotizacion.sunat_error.label("sunat_error"),
        models.Cotizacion.provider_endpoint.label("provider_endpoint"),
        models.Cotizacion.provider_status_code.label("provider_status_code"),
        models.Cotizacion.provider_document_name.label("provider_document_name"),
        models.Cotizacion.provider_verification_status.label("provider_verification_status"),
        models.Cotizacion.provider_verified_at.label("provider_verified_at"),
        models.Cotizacion.provider_verification_error.label("provider_verification_error"),
        models.Cotizacion.monto_pagado.label("monto_pagado"),
        models.Cotizacion.saldo_pendiente.label("saldo_pendiente"),
        has_xml.label("has_sunat_xml"),
        has_cdr.label("has_sunat_cdr"),
        (and_(models.Cotizacion.estado != 'anulada',
              func.coalesce(models.Cotizacion.provider_verification_status, '') != 'rejected',
              func.coalesce(models.Cotizacion.sunat_xml_content, '') != '',
              or_(func.coalesce(models.Cotizacion.provider_response["inkora_evidence"]["signed_xml_sha256"].as_string(), '') != '',
                  and_(models.Cotizacion.estado == 'facturada', has_cdr)))).label("has_deliverable_fiscal_xml"),
        models.Cliente.id.label("cliente_id"),
        models.Cliente.tipo_documento.label("cliente_tipo_documento"),
        models.Cliente.numero_documento.label("cliente_numero_documento"),
        models.Cliente.razon_social.label("cliente_razon_social"),
        models.Cliente.nombre_comercial.label("cliente_nombre_comercial"),
    )


def _fiscal_doc_list_response(row) -> schemas.FiscalDocumentListResponse:
    values = dict(row._mapping)
    total = values["total_venta"] or 0
    paid = values["monto_pagado"] or 0
    if paid >= total and total > 0:
        payment_status = "pagado"
    elif values["fecha_vencimiento"] is not None and datetime.now() > values["fecha_vencimiento"]:
        payment_status = "vencido"
    elif paid > 0:
        payment_status = "parcial"
    else:
        payment_status = "pendiente"

    verification = values["provider_verification_status"]
    sunat_accepted = bool(
        (not verification or verification == "verified")
        and values["has_sunat_cdr"]
        and not values["sunat_error"]
    )
    cliente = None
    if values["cliente_id"] is not None:
        cliente = {
            "id": values["cliente_id"],
            "tipo_documento": values["cliente_tipo_documento"],
            "numero_documento": values["cliente_numero_documento"],
            "razon_social": values["cliente_razon_social"],
            "nombre_comercial": values["cliente_nombre_comercial"],
            "nombre": None,
        }

    correlativo = values["correlativo"]
    document_number = None
    if values["serie"] and correlativo is not None:
        document_number = f'{values["serie"]}-{str(correlativo).zfill(6)}'

    payload = {
        key: values[key]
        for key in (
            "id", "uuid_publico", "serie", "correlativo", "fecha_emision",
            "fecha_vencimiento", "moneda", "estado", "document_kind",
            "source_quote_id", "internal_order_number", "observaciones",
            "condicion_pago", "total_gravada", "total_igv", "total_venta",
            "tipo_comprobante", "sunat_xml_url", "sunat_pdf_url", "sunat_cdr_url",
            "sunat_error", "provider_endpoint", "provider_status_code",
            "provider_document_name", "provider_verification_status",
            "provider_verified_at", "provider_verification_error", "monto_pagado",
            "saldo_pendiente", "has_sunat_xml", "has_sunat_cdr", "has_deliverable_fiscal_xml",
        )
    }
    payload.update(
        cliente=cliente,
        document_number=document_number,
        payment_status=payment_status,
        sunat_accepted=sunat_accepted,
    )
    return schemas.FiscalDocumentListResponse(**payload)


def _status_counts(base_query, model) -> dict[str, int]:
    counts = {"all": base_query.with_entities(func.count(model.id)).scalar() or 0}
    for status in FISCAL_PAGE_STATUSES:
        counts[status] = (
            base_query.with_entities(func.count(model.id))
            .filter(model.status == status)
            .scalar()
            or 0
        )
    return counts


def _quota_error(exc: "crud.QuotaExceededError") -> HTTPException:
    lim = exc.limit
    return HTTPException(
        status_code=402,
        detail={
            "code": "QUOTA_EXCEEDED",
            "message": (
                f"Cuota de {lim.document_kind} excedida: {exc.used}/{lim.max_count} "
                f"({lim.period}). Contacta al superadmin para ampliar el limite."
            ),
            "limit_kind": lim.document_kind,
            "period": lim.period,
            "max": lim.max_count,
            "used": exc.used,
            "scope": "user" if lim.user_id else "tenant",
            "contact": "contacto@inkora.pe",
        },
    )


def _kind_from_tipo_comprobante(tipo: str) -> str | None:
    if tipo == "01":
        return USAGE_LIMIT_KIND_FACTURA
    if tipo == "03":
        return USAGE_LIMIT_KIND_BOLETA
    if tipo == "07":
        return USAGE_LIMIT_KIND_NOTA_CREDITO
    if tipo == "08":
        return USAGE_LIMIT_KIND_NOTA_DEBITO
    return None


def _raise_not_found(message: str) -> None:
    raise HTTPException(404, message)


def _raise_bad_request(detail: str) -> None:
    raise HTTPException(400, detail)


def _raise_value_error_as_http(exc: ValueError) -> None:
    detail = str(exc)
    normalized = detail.lower().replace("í", "i").replace("Ã­", "i")
    if "limite de documentos" in normalized:
        raise HTTPException(status_code=402, detail=detail)
    raise HTTPException(400, detail)


def _get_quote_or_404(
    db: Session,
    cotizacion_id: int,
    current_user: models.User,
):
    quote = crud.get_cotizacion(db, cotizacion_id, current_user)
    if not quote:
        _raise_not_found("Documento no encontrado")
    return quote


def _ensure_commercial_quote(quote) -> None:
    if quote.document_kind != DOCUMENT_KIND_QUOTATION:
        _raise_bad_request("La ruta de facturacion solo acepta cotizaciones comerciales.")


def _ensure_no_active_linked_fiscal_document(
    db: Session,
    quote,
    tenant_id: int,
) -> None:
    linked_fiscal_document = crud.get_latest_fiscal_document_for_quote(
        db,
        quote.id,
        tenant_id,
    )
    if linked_fiscal_document and linked_fiscal_document.estado != DOCUMENT_STATUS_ANULADA:
        _raise_bad_request(
            (
                f"Operacion bloqueada: La cotizacion {quote.serie}-{quote.correlativo} "
                f"ya tiene un documento fiscal asociado ({linked_fiscal_document.serie}-"
                f"{str(linked_fiscal_document.correlativo).zfill(6)}). "
                "Anule el documento existente antes de emitir uno nuevo."
            ),
        )


def _get_tenant_emission_capabilities(
    db: Session,
    tenant_id: int,
) -> tuple[models.Tenant | None, bool, bool]:
    tenant = db.query(models.Tenant).filter(models.Tenant.id == tenant_id).first()
    has_smartpse = fiscal_provider_service.has_smartpse_credentials(tenant)
    return tenant, False, has_smartpse


def _ensure_emission_credentials(
    db: Session,
    tenant_id: int,
) -> tuple[models.Tenant | None, bool, bool]:
    tenant, has_direct_sunat, has_smartpse = _get_tenant_emission_capabilities(db, tenant_id)
    if not has_smartpse:
        reason = fiscal_provider_service.smartpse_block_reason(tenant)
        detail = (
            "Pre-validacion fallida: El tenant no tiene credenciales Smart PSE configuradas. "
            f"{reason or 'Contacta al administrador para aprovisionar Smart PSE.'}"
        )
        raise HTTPException(
            status_code=400,
            detail=detail,
        )
    return tenant, has_direct_sunat, has_smartpse


def _build_async_job_response(
    job,
    *,
    message: str,
    resource_id: int,
    internal_order_number: str | None,
) -> JSONResponse:
    return JSONResponse(
        status_code=202,
        content=emission_queue_service.build_job_acceptance_payload(
            job,
            message=message,
            resource_id=resource_id,
            resource_type=models.EMISSION_JOB_RESOURCE_COTIZACION,
            internal_order_number=internal_order_number,
        ),
    )


def _build_direct_emission_response(
    *,
    source_quote_id: int,
    fiscal_document,
) -> dict[str, Any]:
    return {
        "success": True,
        "source_quote_id": source_quote_id,
        "document_id": fiscal_document.id,
        "internal_order_number": fiscal_document.internal_order_number,
        "message": "Emision directa iniciada. El comprobante se procesara en segundo plano.",
        "sunat_response": {
            "success": True,
            "cdrResponse": {"description": "En cola para envio directo"},
        },
    }


def _attach_document_metadata(
    resultado: dict[str, Any],
    *,
    source_quote_id: int | None = None,
    document_id: int | None = None,
    internal_order_number: str | None = None,
) -> dict[str, Any]:
    if source_quote_id is not None:
        resultado["source_quote_id"] = source_quote_id
    if document_id is not None:
        resultado["document_id"] = document_id
    if internal_order_number is not None:
        resultado["internal_order_number"] = internal_order_number
    return resultado


def _resolve_fiscal_document_or_404(
    db: Session,
    comprobante_id: int,
    tenant_id: int,
    *,
    not_found_message: str,
):
    fiscal_document = crud.resolve_fiscal_document_reference(db, comprobante_id, tenant_id)
    if not fiscal_document:
        _raise_not_found(not_found_message)
    return fiscal_document


def _ensure_note_target_is_facturada(doc_afectado) -> None:
    if doc_afectado.estado not in (DOCUMENT_STATUS_FACTURADA,):
        _raise_bad_request(
            (
                "Operacion bloqueada: Solo se pueden emitir Notas de Credito/Debito "
                "contra comprobantes en estado 'facturada'. "
                f"Estado actual del documento {doc_afectado.serie}-{doc_afectado.correlativo}: "
                f"'{doc_afectado.estado}'."
            ),
        )
    if doc_afectado.sunat_error or not (doc_afectado.sunat_xml_url or doc_afectado.sunat_xml_content):
        _raise_bad_request(
            (
                "Operacion bloqueada: Solo se pueden emitir Notas de Credito/Debito "
                "contra comprobantes aceptados por SUNAT."
            )
        )


def _ensure_document_can_be_voided(comprobante, db: Session | None = None) -> None:
    if db is not None:
        try:
            inventory_service.ensure_document_void_inventory_safe(db, comprobante)
        except ValueError as exc:
            _raise_bad_request(str(exc))
    if db is not None and sale_dispatch_service.active_dispatch_allocation_exists(
        db, comprobante.tenant_id, comprobante.id
    ):
        _raise_bad_request(
            "Operacion bloqueada: la factura tiene cantidades reservadas, una GRE aceptada o una salida confirmada. Resuelva primero la incidencia logística y fiscal."
        )
    if comprobante.estado == DOCUMENT_STATUS_FACTURADA:
        sunat_error = getattr(comprobante, "sunat_error", None)
        xml_url = getattr(comprobante, "sunat_xml_url", None)
        xml_content = getattr(comprobante, "sunat_xml_content", None)
        has_sunat_error = isinstance(sunat_error, str) and bool(sunat_error.strip())
        has_sunat_artifact = (
            (isinstance(xml_url, str) and bool(xml_url.strip()))
            or (isinstance(xml_content, str) and bool(xml_content.strip()))
        )
        if not has_sunat_error and has_sunat_artifact:
            return
        _raise_bad_request(
            (
                "Operacion bloqueada: Solo se pueden dar de baja comprobantes "
                "aceptados por SUNAT."
            )
        )

    estado_msg = {
        DOCUMENT_STATUS_PENDIENTE: (
            "El documento aun no ha sido emitido ante SUNAT. No requiere anulacion."
        ),
        DOCUMENT_STATUS_ANULADA: (
            "El documento ya fue anulado previamente. No se puede procesar dos veces."
        ),
    }
    _raise_bad_request(
        "Operacion bloqueada: "
        f"{estado_msg.get(comprobante.estado, f'Estado invalido: {comprobante.estado}')}"
    )


def _run_facturacion_action(
    operation_name: str,
    error_message: str,
    action: Callable[[], Any],
):
    try:
        return action()
    except facturacion_service.FacturacionException as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise_internal_server_error(operation_name, error_message, exc)


def _raise_legacy_fiscal_endpoint_gone(replacement_path: str) -> None:
    raise HTTPException(
        status_code=410,
        detail=(
            "Endpoint fiscal legacy desactivado para launch. "
            f"Usa la ruta persistente {replacement_path}."
        ),
    )


def _validate_issue_date_not_future(quote) -> None:
    fecha_emision = getattr(quote, "fecha_emision", None)
    if not fecha_emision:
        return

    today = fiscal_time.today_lima()
    if fecha_emision.date() > today:
        raise HTTPException(
            400,
            "Pre-validacion fallida: La fecha de emision no puede ser futura.",
        )


def _validate_sunat_line_item(item, index: int) -> None:
    descripcion = str(getattr(item, "descripcion", "") or "").strip()
    if not descripcion:
        raise HTTPException(
            400,
            f"Pre-validacion fallida: El item {index} no tiene descripcion.",
        )
    if len(descripcion) > 500:
        raise HTTPException(
            400,
            f"Pre-validacion fallida: La descripcion del item {index} excede 500 caracteres.",
        )

    if calculations.to_decimal(getattr(item, "cantidad", 0)) <= 0:
        raise HTTPException(
            400,
            f"Pre-validacion fallida: La cantidad del item {index} debe ser mayor a cero.",
        )
    if calculations.to_decimal(getattr(item, "precio_unitario", 0)) <= 0:
        raise HTTPException(
            400,
            f"Pre-validacion fallida: El precio del item {index} debe ser mayor a cero.",
        )

    unidad = getattr(item, "unidad_medida", None)
    afectacion = getattr(item, "tipo_afectacion_igv", None)
    codigo = getattr(item, "codigo_producto", None)
    try:
        normalize_sunat_unit_code(unidad if isinstance(unidad, str) else None)
        normalize_tax_affectation_code(afectacion if isinstance(afectacion, str) else None)
        normalize_internal_product_code(codigo if isinstance(codigo, str) else None)
    except ValueError as exc:
        raise HTTPException(
            400,
            f"Pre-validacion fallida en item {index}: {exc}",
        ) from exc


def _validate_credit_payment_schedule(quote, *, issue_datetime=None) -> None:
    try:
        validate_credit_payment_schedule(quote, issue_datetime=issue_datetime)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _require_beta_fiscal_feature(
    db: Session,
    current_user: models.User,
    feature_key: str,
) -> None:
    beta_feature_flags.require_fiscal_feature_enabled(
        db,
        current_user.tenant_id,
        feature_key,
        current_user=current_user,
    )


def _validate_launch_operation(tipo_operacion: str | None) -> None:
    normalized = str(tipo_operacion or "0101").strip() or "0101"
    if normalized != "0101":
        raise HTTPException(
            400,
            (
                "Pre-validacion fallida: Por ahora solo se emite venta interna "
                "(tipoOperacion 0101). Exportacion y detraccion manual requieren "
                "campos fiscales adicionales."
            ),
        )


def _validate_serie_override(tipo_comprobante: str, serie_override: str | None) -> None:
    if not serie_override:
        return

    serie = serie_override.strip().upper()
    if len(serie) != 4 or not serie.isalnum():
        raise HTTPException(
            400,
            "Pre-validacion fallida: La serie debe tener 4 caracteres alfanumericos.",
        )

    if serie.isdigit():
        return
    if tipo_comprobante == "01" and not serie.startswith("F"):
        raise HTTPException(
            400,
            "Pre-validacion fallida: Las facturas deben usar serie Fxxx o serie numerica de contingencia.",
        )
    if tipo_comprobante == "03" and not serie.startswith("B"):
        raise HTTPException(
            400,
            "Pre-validacion fallida: Las boletas deben usar serie Bxxx o serie numerica de contingencia.",
        )


def _validar_pre_emision(quote, tipo_comprobante: str, *, issue_datetime=None):
    """
    Valida los pre-requisitos antes de enviar a SUNAT.
    Lanza HTTPException 400 con mensaje claro si algo no está listo.
    """
    cliente = quote.cliente

    # 1. Cliente asignado
    if not cliente:
        raise HTTPException(400, "Pre-validacion fallida: La cotizacion no tiene cliente asignado.")

    # 2. Documento de identidad del cliente
    if not cliente.numero_documento or len(cliente.numero_documento.strip()) < 8:
        raise HTTPException(
            400,
            "Pre-validacion fallida: El cliente no tiene numero de documento valido (minimo 8 digitos).",
        )

    # 3. Para facturas (tipo 01): el cliente debe tener RUC (11 digitos, tipo 6)
    if tipo_comprobante == "01":
        if cliente.tipo_documento != "6" or len(cliente.numero_documento.strip()) != 11:
            raise HTTPException(
                400,
                (
                    "Pre-validacion fallida: Las Facturas (tipo 01) requieren que el cliente "
                    "tenga RUC (11 digitos, tipo_documento='6'). "
                    f"Documento actual: {cliente.numero_documento} (tipo {cliente.tipo_documento})."
                ),
            )

    # 4. tipo_comprobante debe ser valido
    if tipo_comprobante not in VALID_TIPOS_COMPROBANTE:
        raise HTTPException(
            400,
            f"Pre-validacion fallida: tipo_comprobante '{tipo_comprobante}' no valido. "
            f"Valores permitidos: {', '.join(sorted(VALID_TIPOS_COMPROBANTE))}.",
        )

    # 5. Monto de venta debe ser > 0
    if not quote.total_venta or quote.total_venta <= 0:
        raise HTTPException(
            400,
            "Pre-validacion fallida: La cotizacion tiene total_venta igual a cero. No se puede facturar.",
        )

    # 6. Debe tener al menos un item
    if not quote.items:
        raise HTTPException(
            400,
            "Pre-validacion fallida: La cotizacion no tiene items. Agregue al menos un producto o servicio.",
        )

    # 7-8. Fecha y lineas fiscales listas para APISPeru/SUNAT
    _validate_issue_date_not_future(quote)
    _validate_credit_payment_schedule(quote, issue_datetime=issue_datetime)

    for index, item in enumerate(quote.items, start=1):
        _validate_sunat_line_item(item, index)

    if quote.estado == DOCUMENT_STATUS_ANULADA:
        raise HTTPException(
            400,
            "Pre-validacion fallida: No se puede facturar una cotizacion anulada.",
        )


@router.post("/cotizaciones/{cotizacion_id}/facturar")
@limiter.limit("10/minute")
def emitir_comprobante(
    request: Request,
    cotizacion_id: int,
    payload: schemas.FacturarPayload,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
    _emission_check: models.User = Depends(require_emission_allowed),
    mode: str | None = Query(default=None, pattern="^(sync|async)$"),
):
    quote = _get_quote_or_404(db, cotizacion_id, current_user)
    _ensure_commercial_quote(quote)

    # Pre-validación estructural antes de crear registro o contactar SUNAT
    try:
        issue_datetime = resolve_issue_datetime(payload.tipo_comprobante, payload.fecha_emision)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    _validar_pre_emision(quote, payload.tipo_comprobante, issue_datetime=issue_datetime)
    _validate_launch_operation(payload.tipo_operacion)
    _validate_serie_override(payload.tipo_comprobante, payload.serie_override)

    # Enforcement de cuotas (Fase 2 superadmin) — nunca bloquea cotizaciones
    kind = _kind_from_tipo_comprobante(payload.tipo_comprobante)
    if kind and not current_user.is_superadmin:
        try:
            crud.check_emission_quota(db, current_user.tenant_id, current_user.id, kind)
        except crud.QuotaExceededError as exc:
            raise _quota_error(exc)

    _ensure_no_active_linked_fiscal_document(db, quote, current_user.tenant_id)

    # Verificar que el tenant tiene alguna vía de emisión configurada
    _tenant, has_direct_sunat, _has_apisperu = _ensure_emission_credentials(
        db,
        current_user.tenant_id,
    )

    try:
        fiscal_document = crud.create_fiscal_document_from_quote(
            db,
            quote,
            current_user.id,
            payload.tipo_comprobante,
            payload.serie_override,
            fecha_emision=payload.fecha_emision,
        )

        resolved_mode = emission_queue_service.resolve_emission_mode(
            mode, tenant_id=current_user.tenant_id, tipo_comprobante=payload.tipo_comprobante)
        if resolved_mode == emission_queue_service.EMISSION_MODE_ASYNC:
            if payload.warehouse_id is not None:
                fiscal_document.warehouse_id = payload.warehouse_id
            can_override_stock = get_effective_role(current_user) in {ROLE_ADMIN, ROLE_SUPERADMIN}
            if payload.allow_negative_stock and not can_override_stock:
                db.delete(fiscal_document)
                db.commit()
                raise HTTPException(403, "Solo un administrador puede autorizar stock negativo.")
            if payload.allow_negative_stock and not (payload.negative_stock_reason or "").strip():
                db.delete(fiscal_document)
                db.commit()
                raise HTTPException(422, "Indique el motivo para autorizar stock negativo.")
            try:
                inventory_service.create_document_holds(
                    db,
                    fiscal_document,
                    current_user.id,
                    allow_negative=payload.allow_negative_stock and can_override_stock,
                    override_reason=payload.negative_stock_reason,
                )
                db.commit()
                db.refresh(fiscal_document)
            except Exception:
                db.rollback()
                stale_document = db.query(models.Cotizacion).filter(
                    models.Cotizacion.id == fiscal_document.id,
                    models.Cotizacion.tenant_id == current_user.tenant_id,
                ).first()
                if stale_document and stale_document.estado == DOCUMENT_STATUS_PENDIENTE:
                    db.delete(stale_document)
                    db.commit()
                raise
            job, _ = emission_queue_service.enqueue_fiscal_document_job(
                db,
                fiscal_document,
                current_user,
                tipo_comprobante=payload.tipo_comprobante,
            )
            return _build_async_job_response(
                job,
                message="Documento encolado para emisión fiscal.",
                resource_id=fiscal_document.id,
                internal_order_number=fiscal_document.internal_order_number,
            )

        if has_direct_sunat:
            background_tasks.add_task(
                process_direct_sunat_emission_bg,
                fiscal_document.id,
                current_user.tenant_id,
            )
            background_tasks.add_task(
                pdf_storage_service.process_pdf_background,
                fiscal_document.id,
                current_user.tenant_id,
            )

            return _build_direct_emission_response(
                source_quote_id=quote.id,
                fiscal_document=fiscal_document,
            )

        resultado = facturacion_service.emitir_factura(
            fiscal_document,
            db,
            current_user,
            tipo_doc_override=payload.tipo_comprobante,
            tipo_operacion_override=payload.tipo_operacion,
            serie_override=payload.serie_override,
        )
        crud.guardar_respuesta_sunat(
            db,
            fiscal_document.id,
            resultado,
            tenant_id=current_user.tenant_id,
        )
        if payload.warehouse_id is not None:
            fiscal_document.warehouse_id = payload.warehouse_id
        can_override_stock = get_effective_role(current_user) in {ROLE_ADMIN, ROLE_SUPERADMIN}
        if payload.allow_negative_stock and not can_override_stock:
            db.delete(fiscal_document)
            db.commit()
            raise HTTPException(403, "Solo un administrador puede autorizar stock negativo.")
        if payload.allow_negative_stock and not (payload.negative_stock_reason or "").strip():
            db.delete(fiscal_document)
            db.commit()
            raise HTTPException(422, "Indique el motivo para autorizar stock negativo.")
        try:
            inventory_service.create_document_holds(
                db,
                fiscal_document,
                current_user.id,
                allow_negative=payload.allow_negative_stock and can_override_stock,
                override_reason=payload.negative_stock_reason,
            )
            db.commit()
            db.refresh(fiscal_document)
        except Exception:
            db.rollback()
            stale_document = db.query(models.Cotizacion).filter(
                models.Cotizacion.id == fiscal_document.id,
                models.Cotizacion.tenant_id == current_user.tenant_id,
            ).first()
            if stale_document and stale_document.estado == DOCUMENT_STATUS_PENDIENTE:
                db.delete(stale_document)
                db.commit()
            raise
        if resultado.get("cdr_xml"):
            background_tasks.add_task(
                fiscal_artifact_service.process_cdr_background,
                fiscal_document.id,
                current_user.tenant_id,
                resultado.get("cdr_xml"),
            )

        background_tasks.add_task(
            pdf_storage_service.process_pdf_background,
            fiscal_document.id,
            current_user.tenant_id,
        )
        return _attach_document_metadata(
            resultado,
            source_quote_id=quote.id,
            document_id=fiscal_document.id,
            internal_order_number=fiscal_document.internal_order_number,
        )

    except ValueError as exc:
        _raise_value_error_as_http(exc)

    except facturacion_service.FacturacionException as exc:
        if "fiscal_document" in locals() and fiscal_document:
            crud.guardar_error_sunat(
                db,
                fiscal_document.id,
                str(exc),
                tenant_id=current_user.tenant_id,
            )
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise_internal_server_error(
            "emitir_comprobante",
            "Error en el servicio de facturacion.",
            exc,
        )


@router.post("/notas/emitir")
@limiter.limit("10/minute")
def emitir_nota(
    request: Request,
    nota_data: schemas.NotaCreate,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
    _emission_check: models.User = Depends(require_emission_allowed),
    mode: str | None = Query(default=None, pattern="^(sync|async)$"),
):
    doc_afectado = _resolve_fiscal_document_or_404(
        db,
        nota_data.comprobante_afectado_id,
        current_user.tenant_id,
        not_found_message="Comprobante afectado no encontrado",
    )
    _ensure_note_target_is_facturada(doc_afectado)
    if not nota_data.items and not nota_data.legacy_full_adjustment:
        raise HTTPException(
            status_code=422,
            detail=(
                "La ruta legacy requiere lineas o un ajuste explicito. "
                "Use /notas para guardar un borrador calculado antes de emitir."
            ),
        )
    try:
        note_feature = beta_feature_flags.feature_for_note_type(nota_data.tipo_nota)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    _require_beta_fiscal_feature(db, current_user, note_feature)

    if not current_user.is_superadmin:
        nota_kind = (
            USAGE_LIMIT_KIND_NOTA_CREDITO if nota_data.tipo_nota == "credito"
            else USAGE_LIMIT_KIND_NOTA_DEBITO
        )
        try:
            crud.check_emission_quota(db, current_user.tenant_id, current_user.id, nota_kind)
        except crud.QuotaExceededError as exc:
            raise _quota_error(exc)

    try:
        db_nota = crud.crear_nota_credito_debito(
            db=db,
            doc_afectado=doc_afectado,
            usuario_id=current_user.id,
            tipo_nota=nota_data.tipo_nota,
            cod_motivo=nota_data.cod_motivo,
            descripcion_motivo=nota_data.descripcion_motivo,
            items=nota_data.items,
            inventory_impact=nota_data.inventory_impact,
            inventory_return_warehouse_id=nota_data.inventory_return_warehouse_id,
        )

        resolved_mode = emission_queue_service.resolve_emission_mode(mode)
        if resolved_mode == emission_queue_service.EMISSION_MODE_ASYNC:
            job, _ = emission_queue_service.enqueue_note_job(
                db,
                db_nota,
                current_user,
                tipo_nota=nota_data.tipo_nota,
                cod_motivo=nota_data.cod_motivo,
                descripcion_motivo=nota_data.descripcion_motivo,
            )
            return _build_async_job_response(
                job,
                message="Nota encolada para emisión fiscal.",
                resource_id=db_nota.id,
                internal_order_number=db_nota.internal_order_number,
            )

        ensure_credit_note_within_available_amount(
            db,
            current_user.tenant_id,
            db_nota.id,
        )
        resultado = facturacion_service.emitir_nota(
            nota=db_nota,
            doc_afectado=doc_afectado,
            user=current_user,
            cod_motivo=nota_data.cod_motivo,
            descripcion=nota_data.descripcion_motivo,
            tipo_nota=nota_data.tipo_nota,
        )
        updated_note = crud.guardar_respuesta_sunat(
            db,
            db_nota.id,
            resultado,
            tenant_id=current_user.tenant_id,
        )
        if resultado.get("cdr_xml"):
            background_tasks.add_task(
                fiscal_artifact_service.process_cdr_background,
                db_nota.id,
                current_user.tenant_id,
                resultado.get("cdr_xml"),
            )
        if (
            resultado.get("success")
            and updated_note
            and updated_note.estado != DOCUMENT_STATUS_FACTURADA
        ):
            raise HTTPException(
                status_code=409,
                detail=updated_note.sunat_error
                or "La nota no pudo marcarse como aceptada.",
            )
        return resultado
    except HTTPException:
        raise
    except ValueError as exc:
        if "db_nota" in locals() and db_nota:
            crud.guardar_error_sunat(
                db,
                db_nota.id,
                str(exc),
                tenant_id=current_user.tenant_id,
            )
        _raise_value_error_as_http(exc)
    except facturacion_service.FacturacionException as exc:
        if "db_nota" in locals() and db_nota:
            crud.guardar_error_sunat(
                db,
                db_nota.id,
                str(exc),
                tenant_id=current_user.tenant_id,
            )
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise_internal_server_error(
            "emitir_nota",
            "Error en el servicio de notas electronicas.",
            exc,
        )


@router.post("/bajas/anular")
@limiter.limit("10/minute")
def anular_documento(
    request: Request,
    data: schemas.AnulacionCreate,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
    _emission_check: models.User = Depends(require_emission_allowed),
    mode: str | None = Query(default=None, pattern="^(sync|async)$"),
):
    _require_beta_fiscal_feature(
        db,
        current_user,
        beta_feature_flags.FISCAL_FEATURE_VOIDING,
    )
    comprobante = _resolve_fiscal_document_or_404(
        db,
        data.comprobante_id,
        current_user.tenant_id,
        not_found_message="Comprobante no encontrado",
    )
    _ensure_document_can_be_voided(comprobante, db)
    if not data.confirmed_not_delivered:
        _raise_bad_request("Confirme que el comprobante no fue entregado ni puesto a disposición del cliente. Si ya fue otorgado, revise la nota de crédito.")

    try:
        emission_queue_service.resolve_emission_mode(mode)  # validate legacy mode
        job, _ = emission_queue_service.enqueue_void_document_job(
            db, comprobante, current_user, motivo=data.motivo, fecha_baja=data.fecha_baja)
        return _build_async_job_response(
            job, message="Solicitud de baja registrada; Inkora confirmará su resultado automáticamente.",
            resource_id=comprobante.id, internal_order_number=comprobante.internal_order_number)
    except ValueError as exc:
        _raise_value_error_as_http(exc)
    except facturacion_service.FacturacionException as exc:
        crud.guardar_error_sunat(
            db,
            comprobante.id,
            str(exc),
            tenant_id=current_user.tenant_id,
        )
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise_internal_server_error(
            "anular_documento",
            "Error al anular el documento.",
            exc,
        )


@router.get("/notas/", response_model=List[schemas.FiscalNoteListResponse])
def list_notas(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    tipo_nota: str | None = Query(default=None, pattern="^(07|08|credito|debito|nc|nd)$"),
    estado: str | None = Query(default=None),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    from services.document_flow_service import DOCUMENT_KIND_CREDIT_NOTE, DOCUMENT_KIND_DEBIT_NOTE
    from sqlalchemy import desc, or_
    from sqlalchemy.orm import joinedload

    query = (
        db.query(models.Cotizacion)
        .options(
            joinedload(models.Cotizacion.cliente),
            joinedload(models.Cotizacion.source_quote),
            joinedload(models.Cotizacion.nota_referencia),
        )
        .filter(models.Cotizacion.document_kind.in_([DOCUMENT_KIND_CREDIT_NOTE, DOCUMENT_KIND_DEBIT_NOTE]))
        .filter(models.Cotizacion.tenant_id == current_user.tenant_id)
    )

    if tipo_nota:
        normalized_tipo = tipo_nota.strip().lower()
        query = query.filter(
            models.Cotizacion.tipo_comprobante == (
                "07" if normalized_tipo in {"07", "credito", "nc"} else "08"
            )
        )
    if estado:
        query = query.filter(models.Cotizacion.estado == estado)
    if desde:
        try:
            query = query.filter(models.Cotizacion.fecha_emision >= datetime.fromisoformat(desde))
        except ValueError:
            _raise_bad_request("Fecha 'desde' invalida. Usa formato YYYY-MM-DD.")
    if hasta:
        try:
            hasta_dt = datetime.fromisoformat(hasta)
            query = query.filter(models.Cotizacion.fecha_emision <= hasta_dt.replace(hour=23, minute=59, second=59))
        except ValueError:
            _raise_bad_request("Fecha 'hasta' invalida. Usa formato YYYY-MM-DD.")
    if q:
        term = f"%{q.strip()}%"
        query = query.outerjoin(models.Cliente, models.Cotizacion.cliente_id == models.Cliente.id).filter(
            or_(
                models.Cliente.razon_social.ilike(term),
                models.Cliente.nombre_comercial.ilike(term),
                models.Cliente.numero_documento.ilike(term),
                models.Cotizacion.serie.ilike(term),
                models.Cotizacion.document_number.ilike(term),
                models.Cotizacion.nota_motivo_descripcion.ilike(term),
            )
        )

    query = query.order_by(desc(models.Cotizacion.id))
    return query.offset(skip).limit(limit).all()


@router.get("/notas/page", response_model=schemas.FiscalNotePageResponse)
def list_notas_page(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    tipo_nota: str | None = Query(default=None, pattern="^(07|08|credito|debito|nc|nd)$"),
    tab: str | None = Query(default="all", pattern="^(all|draft|emitted|pending|rejected|voided)$"),
    estado: str | None = Query(default=None),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    from services.document_flow_service import DOCUMENT_KIND_CREDIT_NOTE, DOCUMENT_KIND_DEBIT_NOTE

    desde_dt, hasta_dt = _parse_date_bounds(desde, hasta)
    base = (
        db.query(models.Cotizacion)
        .filter(models.Cotizacion.document_kind.in_([DOCUMENT_KIND_CREDIT_NOTE, DOCUMENT_KIND_DEBIT_NOTE]))
        .filter(models.Cotizacion.tenant_id == current_user.tenant_id)
    )
    if tipo_nota:
        normalized_tipo = tipo_nota.strip().lower()
        base = base.filter(
            models.Cotizacion.tipo_comprobante == (
                "07" if normalized_tipo in {"07", "credito", "nc"} else "08"
            )
        )
    if estado:
        base = base.filter(models.Cotizacion.estado == estado)
    if desde_dt:
        base = base.filter(models.Cotizacion.fecha_emision >= desde_dt)
    if hasta_dt:
        base = base.filter(models.Cotizacion.fecha_emision <= hasta_dt)
    if q:
        term = f"%{q.strip()}%"
        base = base.outerjoin(models.Cliente, and_(
            models.Cotizacion.cliente_id == models.Cliente.id,
            models.Cliente.tenant_id == models.Cotizacion.tenant_id,
        )).filter(
            or_(
                models.Cliente.razon_social.ilike(term),
                models.Cliente.nombre_comercial.ilike(term),
                models.Cliente.numero_documento.ilike(term),
                models.Cotizacion.serie.ilike(term),
                models.Cotizacion.nota_motivo_descripcion.ilike(term),
            )
        )

    counts = _fiscal_doc_counts_aggregate(base)
    page_query = base
    tab_filter = _fiscal_doc_tab_filter(tab)
    if tab_filter is not None:
        page_query = page_query.filter(tab_filter)
    total = counts.get((tab or "all").strip().lower(), counts["all"])
    # Bound the page before evaluating XML evidence or joining its references.
    page_ids = (page_query.with_entities(models.Cotizacion.id.label("note_id"))
                .order_by(desc(models.Cotizacion.id)).offset(skip).limit(limit).subquery("note_page"))
    page = (db.query(models.Cotizacion)
            .join(page_ids, page_ids.c.note_id == models.Cotizacion.id)
            .filter(models.Cotizacion.tenant_id == current_user.tenant_id))
    rows = note_list_projection(page).order_by(desc(models.Cotizacion.id)).all()
    items = [note_list_response(row) for row in rows]
    return {"items": items, "total": total, "skip": skip, "limit": limit, "counts": counts}


@router.get("/facturas-emitidas/", response_model=List[schemas.FiscalDocumentListResponse])
def list_facturas_emitidas(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    tipo_comprobante: str | None = Query(default=None, pattern="^(01|03)$"),
    estado: str | None = Query(default=None),
    moneda: str | None = Query(default=None, pattern="^(PEN|USD)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    from services.document_flow_service import DOCUMENT_KIND_FISCAL_DOCUMENT
    from sqlalchemy import desc
    from sqlalchemy.orm import joinedload

    query = (
        db.query(models.Cotizacion)
        .options(
            joinedload(models.Cotizacion.cliente),
        )
        .filter(models.Cotizacion.document_kind == DOCUMENT_KIND_FISCAL_DOCUMENT)
        .filter(models.Cotizacion.tenant_id == current_user.tenant_id)
    )

    if tipo_comprobante:
        query = query.filter(models.Cotizacion.tipo_comprobante == tipo_comprobante)
    if estado:
        query = query.filter(models.Cotizacion.estado == estado)
    if moneda:
        query = query.filter(models.Cotizacion.moneda == moneda)
    if desde:
        try:
            query = query.filter(models.Cotizacion.fecha_emision >= datetime.fromisoformat(desde))
        except ValueError:
            _raise_bad_request("Fecha 'desde' invalida. Usa formato YYYY-MM-DD.")
    if hasta:
        try:
            hasta_dt = datetime.fromisoformat(hasta)
            query = query.filter(models.Cotizacion.fecha_emision <= hasta_dt.replace(hour=23, minute=59, second=59))
        except ValueError:
            _raise_bad_request("Fecha 'hasta' invalida. Usa formato YYYY-MM-DD.")
    if q:
        term = f"%{q.strip()}%"
        query = query.join(models.Cliente, models.Cotizacion.cliente_id == models.Cliente.id).filter(
            (models.Cliente.razon_social.ilike(term))
            | (models.Cliente.nombre_comercial.ilike(term))
            | (models.Cliente.numero_documento.ilike(term))
            | (models.Cotizacion.serie.ilike(term))
        )

    query = query.order_by(desc(models.Cotizacion.id))
    return query.offset(skip).limit(limit).all()


@router.get("/facturas-emitidas/page", response_model=schemas.FiscalDocumentPageResponse)
def list_facturas_emitidas_page(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    tipo_comprobante: str | None = Query(default=None, pattern="^(01|03)$"),
    tab: str | None = Query(default="all", pattern="^(all|draft|emitted|pending|rejected|voided)$"),
    estado: str | None = Query(default=None),
    moneda: str | None = Query(default=None, pattern="^(PEN|USD)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    documento_cliente: Annotated[str | None, Query(max_length=32)] = None,
    razon_social: Annotated[str | None, Query(max_length=160)] = None,
    serie: Annotated[str | None, Query(max_length=8)] = None,
    numero: Annotated[str | None, Query(max_length=16)] = None,
    forma_pago: Annotated[str | None, Query(pattern="^(contado|credito)$")] = None,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    from services.document_flow_service import DOCUMENT_KIND_FISCAL_DOCUMENT

    desde_dt, hasta_dt = _parse_date_bounds(desde, hasta)
    base = (
        db.query(models.Cotizacion)
        .outerjoin(models.Cliente, models.Cotizacion.cliente_id == models.Cliente.id)
        .filter(models.Cotizacion.document_kind == DOCUMENT_KIND_FISCAL_DOCUMENT)
        .filter(models.Cotizacion.tenant_id == current_user.tenant_id)
    )
    if tipo_comprobante:
        base = base.filter(models.Cotizacion.tipo_comprobante == tipo_comprobante)
    if estado:
        base = base.filter(models.Cotizacion.estado == estado)
    if moneda:
        base = base.filter(models.Cotizacion.moneda == moneda)
    if desde_dt:
        base = base.filter(models.Cotizacion.fecha_emision >= desde_dt)
    if hasta_dt:
        base = base.filter(models.Cotizacion.fecha_emision <= hasta_dt)
    if forma_pago:
        cash = func.coalesce(models.Cotizacion.condicion_pago, 'contado').in_(['', 'contado'])
        base = base.filter(cash if forma_pago == 'contado' else ~cash)
    if serie:
        base = base.filter(models.Cotizacion.serie.ilike(f'{serie.strip()}%'))
    if numero:
        base = base.filter(cast(models.Cotizacion.correlativo, String).contains(numero.strip().lstrip('0') or '0'))
    if documento_cliente:
        base = base.filter(models.Cliente.numero_documento.contains(documento_cliente.strip()))
    if razon_social:
        base = base.filter(models.Cliente.razon_social.ilike(f'%{razon_social.strip()}%'))
    if q:
        term = f"%{q.strip()}%"
        folio = q.strip().rsplit('-', 1)
        exact_folio = and_(models.Cotizacion.serie.ilike(folio[0]), models.Cotizacion.correlativo == int(folio[1])) if len(folio) == 2 and folio[1].isdigit() and len(folio[1]) <= 10 else False
        base = base.filter(
            or_(
                models.Cliente.razon_social.ilike(term),
                models.Cliente.nombre_comercial.ilike(term),
                models.Cliente.numero_documento.ilike(term),
                models.Cotizacion.serie.ilike(term),
                (models.Cotizacion.serie + '-' + cast(models.Cotizacion.correlativo, String)).ilike(term),
                exact_folio,
                cast(models.Cotizacion.correlativo, String).ilike(term),
            )
        )

    counts = _fiscal_doc_counts_aggregate(base)
    page_query = base
    tab_filter = _fiscal_doc_tab_filter(tab)
    if tab_filter is not None:
        page_query = page_query.filter(tab_filter)
    normalized_tab = (tab or "all").strip().lower()
    total = counts.get(normalized_tab, counts["all"])
    rows = (
        page_query.with_entities(*_fiscal_doc_list_columns())
        .order_by(desc(models.Cotizacion.id))
        .offset(skip)
        .limit(limit)
        .all()
    )
    items = [_fiscal_doc_list_response(row) for row in rows]
    return {"items": items, "total": total, "skip": skip, "limit": limit, "counts": counts}


@router.get("/retenciones/", response_model=List[schemas.RetencionResponse])
def list_retenciones(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    status: str | None = Query(default=None, pattern="^(sent|pending|rejected)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    desde_dt = None
    hasta_dt = None
    if desde:
        try:
            desde_dt = datetime.fromisoformat(desde if len(desde) > 10 else f"{desde}T00:00:00")
        except ValueError:
            _raise_bad_request("Fecha 'desde' invalida. Usa formato YYYY-MM-DD.")
    if hasta:
        try:
            hasta_dt = datetime.fromisoformat(hasta if len(hasta) > 10 else f"{hasta}T23:59:59")
        except ValueError:
            _raise_bad_request("Fecha 'hasta' invalida. Usa formato YYYY-MM-DD.")

    return crud.list_retenciones(
        db,
        current_user.tenant_id,
        skip=skip,
        limit=limit,
        status=status,
        desde=desde_dt,
        hasta=hasta_dt,
        q=q,
    )


@router.get("/retenciones/page", response_model=schemas.RetencionPageResponse)
def list_retenciones_page(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    status: str | None = Query(default=None, pattern="^(sent|pending|rejected)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    desde_dt, hasta_dt = _parse_date_bounds(desde, hasta)
    base = db.query(models.RetencionFiscal).filter(models.RetencionFiscal.tenant_id == current_user.tenant_id)
    if desde_dt:
        base = base.filter(models.RetencionFiscal.fecha_emision >= desde_dt)
    if hasta_dt:
        base = base.filter(models.RetencionFiscal.fecha_emision <= hasta_dt)
    if q:
        term = f"%{q.strip()}%"
        base = base.filter(
            or_(
                models.RetencionFiscal.serie.ilike(term),
                models.RetencionFiscal.correlativo.ilike(term),
                models.RetencionFiscal.proveedor_num_doc.ilike(term),
                models.RetencionFiscal.proveedor_rzn_social.ilike(term),
                models.RetencionFiscal.ticket.ilike(term),
                models.RetencionFiscal.sunat_error.ilike(term),
            )
        )
    counts = _status_counts(base, models.RetencionFiscal)
    page_query = base.filter(models.RetencionFiscal.status == status) if status else base
    total = page_query.with_entities(func.count(models.RetencionFiscal.id)).scalar() or 0
    items = page_query.order_by(desc(models.RetencionFiscal.id)).offset(skip).limit(limit).all()
    return {"items": items, "total": total, "skip": skip, "limit": limit, "counts": counts}


@router.post("/retenciones/emitir", response_model=schemas.RetencionResponse)
@limiter.limit("10/minute")
def emitir_retencion(
    request: Request,
    payload: schemas.RetencionCreate,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
    _emission_check: models.User = Depends(require_emission_allowed),
):
    _require_beta_fiscal_feature(
        db,
        current_user,
        beta_feature_flags.FISCAL_FEATURE_RETENTIONS,
    )
    provider_payload = facturacion_service.build_retencion_payload(
        payload.model_dump(),
        current_user,
    )
    retencion = crud.create_retencion(
        db,
        tenant_id=current_user.tenant_id,
        usuario_id=current_user.id,
        payload=provider_payload,
    )

    try:
        result = facturacion_service.emitir_retencion(provider_payload, current_user, prepared=True)
        return crud.mark_retencion_sent(
            db,
            retencion.id,
            result=result,
            tenant_id=current_user.tenant_id,
        )
    except facturacion_service.FacturacionException as exc:
        crud.mark_retencion_rejected(
            db,
            retencion.id,
            error=str(exc),
            tenant_id=current_user.tenant_id,
        )
        raise HTTPException(400, str(exc))
    except Exception as exc:
        crud.mark_retencion_rejected(
            db,
            retencion.id,
            error="Error interno al emitir retencion.",
            tenant_id=current_user.tenant_id,
        )
        raise_internal_server_error(
            "emitir_retencion",
            "Error al emitir retencion.",
            exc,
        )


@router.post("/retenciones/emitir-legacy", include_in_schema=False)
def emitir_retencion_legacy():
    _raise_legacy_fiscal_endpoint_gone("/retenciones/emitir")


@router.get("/percepciones/", response_model=List[schemas.PercepcionResponse])
def list_percepciones(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    status: str | None = Query(default=None, pattern="^(sent|pending|rejected)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    desde_dt = None
    hasta_dt = None
    if desde:
        try:
            desde_dt = datetime.fromisoformat(desde if len(desde) > 10 else f"{desde}T00:00:00")
        except ValueError:
            _raise_bad_request("Fecha 'desde' invalida. Usa formato YYYY-MM-DD.")
    if hasta:
        try:
            hasta_dt = datetime.fromisoformat(hasta if len(hasta) > 10 else f"{hasta}T23:59:59")
        except ValueError:
            _raise_bad_request("Fecha 'hasta' invalida. Usa formato YYYY-MM-DD.")

    return crud.list_percepciones(
        db,
        current_user.tenant_id,
        skip=skip,
        limit=limit,
        status=status,
        desde=desde_dt,
        hasta=hasta_dt,
        q=q,
    )


@router.get("/percepciones/page", response_model=schemas.PercepcionPageResponse)
def list_percepciones_page(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    status: str | None = Query(default=None, pattern="^(sent|pending|rejected)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    desde_dt, hasta_dt = _parse_date_bounds(desde, hasta)
    base = db.query(models.PercepcionFiscal).filter(models.PercepcionFiscal.tenant_id == current_user.tenant_id)
    if desde_dt:
        base = base.filter(models.PercepcionFiscal.fecha_emision >= desde_dt)
    if hasta_dt:
        base = base.filter(models.PercepcionFiscal.fecha_emision <= hasta_dt)
    if q:
        term = f"%{q.strip()}%"
        base = base.filter(
            or_(
                models.PercepcionFiscal.serie.ilike(term),
                models.PercepcionFiscal.correlativo.ilike(term),
                models.PercepcionFiscal.cliente_num_doc.ilike(term),
                models.PercepcionFiscal.cliente_rzn_social.ilike(term),
                models.PercepcionFiscal.ticket.ilike(term),
                models.PercepcionFiscal.sunat_error.ilike(term),
            )
        )
    counts = _status_counts(base, models.PercepcionFiscal)
    page_query = base.filter(models.PercepcionFiscal.status == status) if status else base
    total = page_query.with_entities(func.count(models.PercepcionFiscal.id)).scalar() or 0
    items = page_query.order_by(desc(models.PercepcionFiscal.id)).offset(skip).limit(limit).all()
    return {"items": items, "total": total, "skip": skip, "limit": limit, "counts": counts}


@router.post("/percepciones/emitir", response_model=schemas.PercepcionResponse)
@limiter.limit("10/minute")
def emitir_percepcion(
    request: Request,
    payload: schemas.PercepcionCreate,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
    _emission_check: models.User = Depends(require_emission_allowed),
):
    _require_beta_fiscal_feature(
        db,
        current_user,
        beta_feature_flags.FISCAL_FEATURE_PERCEPTIONS,
    )
    provider_payload = facturacion_service.build_percepcion_payload(
        payload.model_dump(),
        current_user,
    )
    percepcion = crud.create_percepcion(
        db,
        tenant_id=current_user.tenant_id,
        usuario_id=current_user.id,
        payload=provider_payload,
    )

    try:
        result = facturacion_service.emitir_percepcion(provider_payload, current_user, prepared=True)
        return crud.mark_percepcion_sent(
            db,
            percepcion.id,
            result=result,
            tenant_id=current_user.tenant_id,
        )
    except facturacion_service.FacturacionException as exc:
        crud.mark_percepcion_rejected(
            db,
            percepcion.id,
            error=str(exc),
            tenant_id=current_user.tenant_id,
        )
        raise HTTPException(400, str(exc))
    except Exception as exc:
        crud.mark_percepcion_rejected(
            db,
            percepcion.id,
            error="Error interno al emitir percepcion.",
            tenant_id=current_user.tenant_id,
        )
        raise_internal_server_error(
            "emitir_percepcion",
            "Error al emitir percepcion.",
            exc,
        )


@router.post("/percepciones/emitir-legacy", include_in_schema=False)
def emitir_percepcion_legacy():
    _raise_legacy_fiscal_endpoint_gone("/percepciones/emitir")


@router.get("/resumen-diario/", response_model=List[schemas.ResumenDiarioResponse])
def list_resumenes_diarios(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    status: str | None = Query(default=None, pattern="^(sent|pending|rejected)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    desde_dt = None
    hasta_dt = None
    if desde:
        try:
            desde_dt = datetime.fromisoformat(desde if len(desde) > 10 else f"{desde}T00:00:00")
        except ValueError:
            _raise_bad_request("Fecha 'desde' invalida. Usa formato YYYY-MM-DD.")
    if hasta:
        try:
            hasta_dt = datetime.fromisoformat(hasta if len(hasta) > 10 else f"{hasta}T23:59:59")
        except ValueError:
            _raise_bad_request("Fecha 'hasta' invalida. Usa formato YYYY-MM-DD.")

    return crud.list_resumenes_diarios(
        db,
        current_user.tenant_id,
        skip=skip,
        limit=limit,
        status=status,
        desde=desde_dt,
        hasta=hasta_dt,
        q=q,
    )


@router.get("/resumen-diario/page", response_model=schemas.ResumenDiarioPageResponse)
def list_resumenes_diarios_page(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    status: str | None = Query(default=None, pattern="^(sent|pending|rejected)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    desde_dt, hasta_dt = _parse_date_bounds(desde, hasta)
    base = db.query(models.ResumenDiario).filter(models.ResumenDiario.tenant_id == current_user.tenant_id)
    if desde_dt:
        base = base.filter(models.ResumenDiario.fec_resumen >= desde_dt)
    if hasta_dt:
        base = base.filter(models.ResumenDiario.fec_resumen <= hasta_dt)
    if q:
        term = f"%{q.strip()}%"
        base = base.filter(
            or_(
                models.ResumenDiario.correlativo.ilike(term),
                models.ResumenDiario.ticket.ilike(term),
                models.ResumenDiario.sunat_error.ilike(term),
            )
        )
    counts = _status_counts(base, models.ResumenDiario)
    page_query = base.filter(models.ResumenDiario.status == status) if status else base
    total = page_query.with_entities(func.count(models.ResumenDiario.id)).scalar() or 0
    items = page_query.order_by(desc(models.ResumenDiario.id)).offset(skip).limit(limit).all()
    return {"items": items, "total": total, "skip": skip, "limit": limit, "counts": counts}


@router.post("/resumen-diario/enviar", response_model=schemas.ResumenDiarioResponse)
@limiter.limit("10/minute")
def enviar_resumen_diario(
    request: Request,
    payload: schemas.ResumenDiarioCreate,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
    _emission_check: models.User = Depends(require_emission_allowed),
):
    _require_beta_fiscal_feature(
        db,
        current_user,
        beta_feature_flags.FISCAL_FEATURE_DAILY_SUMMARY,
    )
    try:
        provider_payload = facturacion_service.build_resumen_diario_payload(
            payload.model_dump(by_alias=True),
            current_user,
        )
        void_recovery_service.ensure_manual_batch_available(db, current_user.tenant_id, provider_payload)
    except ValueError as exc:
        _raise_value_error_as_http(exc)
    resumen = crud.create_resumen_diario(
        db,
        tenant_id=current_user.tenant_id,
        usuario_id=current_user.id,
        payload=provider_payload,
    )

    try:
        result = facturacion_service.emitir_resumen_diario(provider_payload, current_user, prepared=True)
        return crud.mark_resumen_diario_sent(
            db,
            resumen.id,
            result=result,
            tenant_id=current_user.tenant_id,
        )
    except facturacion_service.FacturacionRejectedException as exc:
        crud.mark_resumen_diario_rejected(
            db, resumen.id, error=str(exc), tenant_id=current_user.tenant_id,
            provider_response=exc.provider_response,
        )
        raise HTTPException(400, str(exc))
    except facturacion_service.FacturacionException as exc:
        crud.mark_resumen_diario_rejected(
            db,
            resumen.id,
            error=str(exc),
            tenant_id=current_user.tenant_id,
            provider_response=exc.provider_response,
            pending=True,
        )
        raise HTTPException(502, str(exc))
    except Exception as exc:
        crud.mark_resumen_diario_rejected(
            db,
            resumen.id,
            error="Error interno al enviar resumen diario.",
            tenant_id=current_user.tenant_id,
            pending=True,
        )
        raise_internal_server_error(
            "enviar_resumen_diario",
            "Error al enviar resumen diario.",
            exc,
        )


@router.post("/resumen-diario/{resumen_id}/consultar", response_model=schemas.ResumenDiarioResponse)
@limiter.limit("10/minute")
def consultar_resumen_diario(
    request: Request,
    resumen_id: int,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
    _emission_check: models.User = Depends(require_emission_allowed),
):
    resumen = db.query(models.ResumenDiario).filter(
        models.ResumenDiario.id == resumen_id,
        models.ResumenDiario.tenant_id == current_user.tenant_id,
    ).first()
    if not resumen:
        _raise_not_found("Resumen diario no encontrado.")
    _require_beta_fiscal_feature(db, current_user, beta_feature_flags.FISCAL_FEATURE_DAILY_SUMMARY)
    if smartpse_response.summary_cdr_status(resumen.payload_snapshot, resumen.provider_response) is not None:
        return crud.mark_resumen_diario_sent(
            db, resumen.id, result=resumen.provider_response, tenant_id=current_user.tenant_id,
        )
    try:
        result = facturacion_service.consultar_resumen_diario(resumen, current_user)
        return crud.mark_resumen_diario_sent(db, resumen.id, result=result, tenant_id=current_user.tenant_id)
    except facturacion_service.FacturacionRejectedException as exc:
        return crud.mark_resumen_diario_rejected(
            db, resumen.id, error=str(exc), tenant_id=current_user.tenant_id,
            provider_response=exc.provider_response,
        )
    except facturacion_service.FacturacionException as exc:
        crud.mark_resumen_diario_rejected(
            db, resumen.id, error=str(exc), tenant_id=current_user.tenant_id,
            provider_response=exc.provider_response, pending=True,
        )
        raise HTTPException(502, str(exc))


@router.get("/reversiones/", response_model=List[schemas.ReversionResponse])
def list_reversiones(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    status: str | None = Query(default=None, pattern="^(sent|pending|rejected)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    desde_dt = None
    hasta_dt = None
    if desde:
        try:
            desde_dt = datetime.fromisoformat(desde if len(desde) > 10 else f"{desde}T00:00:00")
        except ValueError:
            _raise_bad_request("Fecha 'desde' invalida. Usa formato YYYY-MM-DD.")
    if hasta:
        try:
            hasta_dt = datetime.fromisoformat(hasta if len(hasta) > 10 else f"{hasta}T23:59:59")
        except ValueError:
            _raise_bad_request("Fecha 'hasta' invalida. Usa formato YYYY-MM-DD.")

    return crud.list_reversiones(
        db,
        current_user.tenant_id,
        skip=skip,
        limit=limit,
        status=status,
        desde=desde_dt,
        hasta=hasta_dt,
        q=q,
    )


@router.get("/reversiones/page", response_model=schemas.ReversionPageResponse)
def list_reversiones_page(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=100),
    status: str | None = Query(default=None, pattern="^(sent|pending|rejected)$"),
    desde: str | None = Query(default=None),
    hasta: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    desde_dt, hasta_dt = _parse_date_bounds(desde, hasta)
    base = db.query(models.ReversionFiscal).filter(models.ReversionFiscal.tenant_id == current_user.tenant_id)
    if desde_dt:
        base = base.filter(models.ReversionFiscal.fec_comunicacion >= desde_dt)
    if hasta_dt:
        base = base.filter(models.ReversionFiscal.fec_comunicacion <= hasta_dt)
    if q:
        term = f"%{q.strip()}%"
        base = base.filter(
            or_(
                models.ReversionFiscal.correlativo.ilike(term),
                models.ReversionFiscal.ticket.ilike(term),
                models.ReversionFiscal.sunat_error.ilike(term),
            )
        )
    counts = _status_counts(base, models.ReversionFiscal)
    page_query = base.filter(models.ReversionFiscal.status == status) if status else base
    total = page_query.with_entities(func.count(models.ReversionFiscal.id)).scalar() or 0
    items = page_query.order_by(desc(models.ReversionFiscal.id)).offset(skip).limit(limit).all()
    return {"items": items, "total": total, "skip": skip, "limit": limit, "counts": counts}


@router.post("/reversiones/enviar", response_model=schemas.ReversionResponse)
@limiter.limit("10/minute")
def enviar_reversion(
    request: Request,
    payload: schemas.ReversionCreate,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
    _emission_check: models.User = Depends(require_emission_allowed),
):
    _require_beta_fiscal_feature(
        db,
        current_user,
        beta_feature_flags.FISCAL_FEATURE_REVERSIONS,
    )
    provider_payload = facturacion_service.build_reversion_payload(
        payload.model_dump(by_alias=True),
        current_user,
    )
    reversion = crud.create_reversion(
        db,
        tenant_id=current_user.tenant_id,
        usuario_id=current_user.id,
        payload=provider_payload,
    )

    try:
        result = facturacion_service.emitir_reversion(
            provider_payload,
            current_user,
            prepared=True,
            poll_async=False,
        )
        return crud.mark_reversion_sent(
            db,
            reversion.id,
            result=result,
            tenant_id=current_user.tenant_id,
        )
    except facturacion_service.FacturacionException as exc:
        crud.mark_reversion_rejected(
            db,
            reversion.id,
            error=str(exc),
            tenant_id=current_user.tenant_id,
        )
        raise HTTPException(400, str(exc))
    except Exception as exc:
        crud.mark_reversion_rejected(
            db,
            reversion.id,
            error="Error interno al enviar reversion.",
            tenant_id=current_user.tenant_id,
        )
        raise_internal_server_error(
            "enviar_reversion",
            "Error al enviar reversion.",
            exc,
        )


@router.post("/reversiones/enviar-legacy", include_in_schema=False)
def enviar_reversion_legacy():
    _raise_legacy_fiscal_endpoint_gone("/reversiones/enviar")


@router.post("/facturacion/{tipo_archivo}")
@limiter.limit("30/minute")
def recuperar_archivo_api(
    request: Request,
    tipo_archivo: str,
    payload: schemas.DescargaArchivoPayload,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    if tipo_archivo not in ["xml", "pdf", "cdr"]:
        _raise_bad_request("Tipo invalido")

    comprobante = _resolve_fiscal_document_or_404(
        db,
        payload.comprobante_id,
        current_user.tenant_id,
        not_found_message="Comprobante no encontrado",
    )

    try:
        contenido = facturacion_service.descargar_archivo(
            tipo_archivo,
            comprobante,
            current_user,
        )
        media_type = "application/pdf" if tipo_archivo == "pdf" else "application/xml"
        if tipo_archivo == "cdr":
            media_type = "application/zip"
        ext = tipo_archivo if tipo_archivo != "cdr" else "zip"
        filename = f"{comprobante.serie}-{comprobante.correlativo}.{ext}"
        return Response(
            content=contenido,
            media_type=media_type,
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    except facturacion_service.FacturacionException as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise_internal_server_error(
            "recuperar_archivo_api",
            "No se pudo recuperar el archivo solicitado.",
            exc,
        )


@router.get(
    "/emission-jobs/{job_id}",
    response_model=schemas.EmissionJobResponse,
    summary="Consultar estado de un job de emisión",
)
def get_emission_job_endpoint(
    job_id: int,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    job = crud.get_emission_job(db, job_id, current_user.tenant_id)
    if not job:
        raise HTTPException(404, "Job de emisión no encontrado.")
    return job


@router.get('/facturas-emitidas/{comprobante_id}/acciones')
def fiscal_document_actions(
    comprobante_id: int,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    document = _resolve_fiscal_document_or_404(db, comprobante_id, current_user.tenant_id, not_found_message='Comprobante no encontrado.')
    return document_actions_service.available_actions(db, document, current_user)


@router.post('/facturas-emitidas/{comprobante_id}/reintentar')
@limiter.limit('5/minute')
def retry_fiscal_document(
    request: Request,
    comprobante_id: int,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
    _emission_check: models.User = Depends(require_emission_allowed),
):
    document = db.query(models.Cotizacion).filter(
        models.Cotizacion.id == comprobante_id,
        models.Cotizacion.tenant_id == current_user.tenant_id,
    ).with_for_update().first()
    if not document:
        raise HTTPException(404, 'Comprobante no encontrado.')
    actions = document_actions_service.available_actions(db, document, current_user)
    if not actions['retry_emission']:
        raise HTTPException(409, actions['retry_block_reason'])
    _validar_pre_emision(document, document.tipo_comprobante)
    _ensure_emission_credentials(db, current_user.tenant_id)
    inventory_service.create_document_holds(db, document, current_user.id)
    existing = crud.get_emission_job_by_key(db, document.tenant_id, f'emit:fiscal:{document.id}')
    if existing:
        existing.max_attempts = max(existing.max_attempts or 0, (existing.attempts or 0) + 1)
    db.add(models.AuditLog(
        user_id=current_user.id, action='fiscal_retry_requested',
        entity_type='cotizacion', entity_id=document.id,
        details=f'tenant_id={document.tenant_id}; number={document.serie}-{document.correlativo}; same fiscal identity',
    ))
    job, _ = emission_queue_service.enqueue_fiscal_document_job(
        db, document, current_user, tipo_comprobante=document.tipo_comprobante,
    )
    return _build_async_job_response(
        job, message='Reintento encolado conservando serie y correlativo.',
        resource_id=document.id, internal_order_number=document.internal_order_number,
    )


@router.post('/facturacion/{comprobante_id}/artifacts/retry')
async def retry_fiscal_artifacts(
    comprobante_id: int,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(require_document_emitter),
):
    document = _resolve_fiscal_document_or_404(db, comprobante_id, current_user.tenant_id, not_found_message='Comprobante no encontrado.')
    if not document_actions_service.available_actions(db, document, current_user)['retry_artifacts']:
        raise HTTPException(409, 'Se requiere un comprobante vigente con XML firmado verificado para recuperar archivos.')
    try:
        if document.sunat_cdr_content:
            await fiscal_artifact_service.persist_cdr_artifact(db, document, document.sunat_cdr_content)
        reference = await pdf_storage_service.generate_and_upload_pdf(db, document, force=True)
    except Exception as exc:
        raise HTTPException(503, 'No se pudieron recuperar los archivos. La emisión fiscal no se ha repetido.') from exc
    if not reference:
        return JSONResponse(status_code=202, content={'message': 'El PDF sigue pendiente. Actualice la lista en unos segundos.'})
    return {'ok': True, 'comprobante_id': document.id, 'has_pdf': True}


@router.get(
    "/emission-jobs",
    response_model=list[schemas.EmissionJobResponse],
    summary="Listar jobs de emisión del tenant",
)
def list_emission_jobs_endpoint(
    status: str | None = Query(default=None),
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db_tenant),
    current_user: models.User = Depends(get_current_user),
):
    return crud.get_emission_jobs(
        db,
        current_user.tenant_id,
        status=status,
        skip=skip,
        limit=limit,
    )
