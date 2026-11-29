"""models/tenants.py — Tenant, User, AuditLog, Subscription, SubscriptionPayment."""
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String, Text, false
from sqlalchemy.orm import relationship

APISPERU_TOKEN_STATUS_OK = "ok"
APISPERU_TOKEN_STATUS_INVALID = "invalid"
APISPERU_TOKEN_STATUS_UNCHECKED = "unchecked"
SMARTPSE_STATUS_OK = "ok"
SMARTPSE_STATUS_INVALID = "invalid"
SMARTPSE_STATUS_UNCHECKED = "unchecked"
SMARTPSE_GRE_STATUS_OK = "ok"
SMARTPSE_GRE_STATUS_INVALID = "invalid"
SMARTPSE_GRE_STATUS_UNCHECKED = "unchecked"

from database import Base

# ==========================================
# TENANT
# ==========================================

class Tenant(Base):
    __tablename__ = "tenants"
    __table_args__ = (
        Index(
            "ix_tenants_scale_lookup",
            "id",
            "business_ruc",
            "is_active",
            "smartpse_gre_status",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime, default=datetime.now)
    is_active = Column(Boolean, default=True)
    inventory_enabled = Column(Boolean, nullable=False, default=False, server_default=false())
    inventory_started_at = Column(DateTime, nullable=True)
    fiscal_contingency_mode = Column(Boolean, nullable=False, default=False, server_default=false())
    fiscal_contingency_reason = Column(Text, nullable=True)
    fiscal_contingency_started_at = Column(DateTime, nullable=True)

    business_name = Column(String, nullable=False)
    business_ruc = Column(String, nullable=False, unique=True, index=True)
    business_address = Column(String, nullable=True)
    business_phone = Column(String, nullable=True)
    logo_filename = Column(String, nullable=True)

    primary_color = Column(String, default="#2563EB")
    pdf_note_1 = Column(Text, nullable=True)
    pdf_note_1_color = Column(String, default="#FF0000")
    pdf_note_2 = Column(Text, nullable=True)

    bank_accounts = Column(JSON, nullable=True)
    quote_default_wallet_id = Column(String, nullable=True)

    apisperu_token = Column(String, nullable=True)
    apisperu_url = Column(String, nullable=True)
    apisperu_token_status = Column(String, default=APISPERU_TOKEN_STATUS_UNCHECKED, nullable=True)
    apisperu_token_checked_at = Column(DateTime, nullable=True)
    smartpse_company_id = Column(String, nullable=True)
    smartpse_environment = Column(String, default="demo", nullable=True)
    smartpse_usuario_secundaria = Column(String, nullable=True)
    smartpse_token_acceso = Column(String, nullable=True)
    smartpse_status = Column(String, default=SMARTPSE_STATUS_UNCHECKED, nullable=True)
    smartpse_checked_at = Column(DateTime, nullable=True)
    smartpse_remote_active = Column(Boolean, nullable=True)
    smartpse_remote_estado = Column(String, nullable=True)
    smartpse_remote_synced_at = Column(DateTime, nullable=True)
    smartpse_start_date = Column(DateTime, nullable=True)
    smartpse_end_date = Column(DateTime, nullable=True)
    smartpse_firmas_usadas = Column(Integer, nullable=True)

    # Identidad fiscal confirmada por empresa. Estos valores no son editables
    # por usuarios tenant porque determinan serie y correlativo ante SUNAT.
    fiscal_invoice_series = Column(String(4), nullable=True)
    fiscal_invoice_series_floor = Column(Integer, nullable=True)
    fiscal_boleta_series = Column(String(4), nullable=True)
    fiscal_boleta_series_floor = Column(Integer, nullable=True)
    fiscal_gre_remitente_series = Column(String(4), nullable=True)
    fiscal_gre_remitente_series_floor = Column(Integer, nullable=True)
    fiscal_gre_transportista_series = Column(String(4), nullable=True)
    fiscal_gre_transportista_series_floor = Column(Integer, nullable=True)

    sunat_gre_client_id = Column(String, nullable=True)
    sunat_gre_client_secret = Column(String, nullable=True)
    smartpse_gre_sol_username = Column(String, nullable=True)
    smartpse_gre_sol_password_enc = Column(Text, nullable=True)
    smartpse_gre_client_id = Column(String, nullable=True)
    smartpse_gre_client_secret_enc = Column(Text, nullable=True)
    smartpse_gre_status = Column(String, default=SMARTPSE_GRE_STATUS_UNCHECKED, nullable=True)
    smartpse_gre_checked_at = Column(DateTime, nullable=True)

    plan_type = Column(String, default="Free")
    plan_start_date = Column(DateTime, default=datetime.now)
    plan_end_date = Column(DateTime, nullable=True)
    invoice_limit = Column(Integer, default=50)
    invoices_used = Column(Integer, default=0)

    sunat_usuario_sol = Column(String, nullable=True)
    sunat_clave_sol = Column(String, nullable=True)
    sunat_cert_password = Column(String, nullable=True)
    sunat_cert_url = Column(String, nullable=True)

    users = relationship("User", back_populates="tenant")
    clientes = relationship("Cliente", back_populates="tenant")
    productos = relationship("Producto", back_populates="tenant")
    warehouses = relationship("Warehouse")
    cotizaciones = relationship("Cotizacion", back_populates="tenant")
    guias_remision = relationship("GuiaRemision", back_populates="tenant")
    pagos = relationship("Pago", back_populates="tenant")
    insumos = relationship("Insumo", back_populates="tenant")
    recetas = relationship("RecetaBOM", back_populates="tenant")
    ordenes_produccion = relationship("OrdenProduccion", back_populates="tenant")
    proveedores = relationship("Proveedor", back_populates="tenant")
    subscription = relationship("Subscription", back_populates="tenant", uselist=False)
    subscription_payments = relationship("SubscriptionPayment", back_populates="tenant")
    emission_jobs = relationship("DocumentEmissionJob", back_populates="tenant")
    resumenes_diarios = relationship("ResumenDiario", back_populates="tenant")
    reversiones_fiscales = relationship("ReversionFiscal", back_populates="tenant")
    retenciones_fiscales = relationship("RetencionFiscal", back_populates="tenant")
    percepciones_fiscales = relationship("PercepcionFiscal", back_populates="tenant")
    product_entitlements = relationship("TenantProductEntitlement", back_populates="tenant")
    catalog_site = relationship("CatalogSite", back_populates="tenant", uselist=False)

    @property
    def payment_qr_filename(self):
        from services.storage_service import resolve_public_asset_url

        for method in self.bank_accounts or []:
            if isinstance(method, dict) and method.get("tipo") == "payment_qr_image":
                return resolve_public_asset_url(method.get("url") or method.get("payment_qr_filename"))
        return None


# ==========================================
# USER
# ==========================================

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True)
    hashed_password = Column(String)
    nombre_completo = Column(String)
    rol = Column(String, default="vendedor")
    is_superadmin = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)
    last_login_at = Column(DateTime, nullable=True)
    must_change_password = Column(Boolean, default=False, nullable=False)
    password_changed_at = Column(DateTime, nullable=True)

    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    tenant = relationship("Tenant", back_populates="users")

    business_name = Column(String, nullable=True)
    business_ruc = Column(String, nullable=True)
    business_address = Column(String, nullable=True)
    business_phone = Column(String, nullable=True)
    logo_filename = Column(String, nullable=True)
    primary_color = Column(String, default="#2563EB")
    pdf_note_1 = Column(Text, nullable=True)
    pdf_note_1_color = Column(String, default="#FF0000")
    pdf_note_2 = Column(Text, nullable=True)
    bank_accounts = Column(JSON, nullable=True)
    apisperu_token = Column(String, nullable=True)
    apisperu_url = Column(String, nullable=True)

    cotizaciones = relationship("Cotizacion", back_populates="usuario")
    emission_jobs = relationship("DocumentEmissionJob", back_populates="created_by_user")


# ==========================================
# AUDIT LOG
# ==========================================

class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, default=datetime.now)

    user_id = Column(Integer, ForeignKey("users.id"))
    user = relationship("User")

    action = Column(String)
    entity_type = Column(String)
    entity_id = Column(Integer, nullable=True)
    details = Column(Text, nullable=True)
    ip_address = Column(String, nullable=True)
    user_agent = Column(String, nullable=True)


# ==========================================
# SUBSCRIPCION SAAS
# ==========================================

SUBSCRIPTION_STATUS_ACTIVE = "active"
SUBSCRIPTION_STATUS_SUSPENDED = "suspended"
SUBSCRIPTION_STATUS_TRIAL = "trial"
SUBSCRIPTION_STATUS_EXPIRED = "expired"
SUBSCRIPTION_STATUS_CANCELLED = "cancelled"

ONBOARDING_STATUS_NOT_STARTED = "not_started"
ONBOARDING_STATUS_IN_PROGRESS = "in_progress"
ONBOARDING_STATUS_COMPLETED = "completed"


class Subscription(Base):
    __tablename__ = "subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, unique=True, index=True)
    tenant = relationship("Tenant", back_populates="subscription")

    status = Column(String, default=SUBSCRIPTION_STATUS_TRIAL, nullable=False, index=True)
    plan_code = Column(String, default="launch", nullable=False)
    current_price = Column(Numeric(10, 2), nullable=True)
    founder_price = Column(Numeric(10, 2), nullable=True)

    billing_started_at = Column(DateTime, nullable=True)
    billing_due_at = Column(DateTime, nullable=True)
    grace_until = Column(DateTime, nullable=True)

    max_users = Column(Integer, default=5, nullable=True)
    max_documents = Column(Integer, default=500, nullable=True)
    documents_used = Column(Integer, default=0, nullable=False)
    beta_feature_flags = Column(JSON, nullable=True)

    onboarding_status = Column(String, default=ONBOARDING_STATUS_NOT_STARTED, nullable=False)
    notes_internal = Column(Text, nullable=True)
    is_pilot = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class SubscriptionPayment(Base):
    __tablename__ = "subscription_payments"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    tenant = relationship("Tenant", back_populates="subscription_payments")

    amount = Column(Numeric(10, 2), nullable=False)
    currency = Column(String, default="PEN", nullable=False)
    method = Column(String, nullable=False)
    reference = Column(String, nullable=True)
    paid_at = Column(DateTime, nullable=True)
    validated_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    validated_by = relationship("User")
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)


# ==========================================
# LIMITES DE EMISION (FASE 2 SUPERADMIN)
# ==========================================

USAGE_LIMIT_KIND_FACTURA = "fiscal_invoice"
USAGE_LIMIT_KIND_BOLETA = "fiscal_boleta"
USAGE_LIMIT_KIND_GUIA = "guia"
USAGE_LIMIT_KIND_NOTA_CREDITO = "nota_credito"
USAGE_LIMIT_KIND_NOTA_DEBITO = "nota_debito"

USAGE_LIMIT_KINDS = (
    USAGE_LIMIT_KIND_FACTURA,
    USAGE_LIMIT_KIND_BOLETA,
    USAGE_LIMIT_KIND_GUIA,
    USAGE_LIMIT_KIND_NOTA_CREDITO,
    USAGE_LIMIT_KIND_NOTA_DEBITO,
)

USAGE_LIMIT_PERIOD_MONTH = "month"
USAGE_LIMIT_PERIOD_DAY = "day"
USAGE_LIMIT_PERIOD_TOTAL = "total"

USAGE_LIMIT_PERIODS = (
    USAGE_LIMIT_PERIOD_MONTH,
    USAGE_LIMIT_PERIOD_DAY,
    USAGE_LIMIT_PERIOD_TOTAL,
)


class UsageLimit(Base):
    """
    Cuota configurable por superadmin sobre la emision de documentos fiscales.

    - tenant_id: tenant al que aplica (siempre requerido)
    - user_id NULL: limite a nivel tenant (suma de todos los usuarios)
    - user_id NOT NULL: limite individual a ese usuario
    - document_kind: tipo de documento limitado. NUNCA acepta 'quotation' (cotizaciones son ilimitadas).
    - period: ventana de evaluacion del conteo
    """
    __tablename__ = "usage_limits"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    document_kind = Column(String, nullable=False)
    period = Column(String, default=USAGE_LIMIT_PERIOD_MONTH, nullable=False)
    max_count = Column(Integer, nullable=False)
    notify_at_pct = Column(Integer, default=80)
    enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
