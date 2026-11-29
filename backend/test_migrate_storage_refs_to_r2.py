from sqlalchemy import create_engine, text
import pytest

from migrate_storage_refs_to_r2 import execute, parser, rewrite

PRIVATE = 'supabase-private://printflow-archivos/facturas/abc.pdf'
PUBLIC = 'https://ref.supabase.co/storage/v1/object/public/inkora-public-assets/payment_qrs/abc.png'


def options(*args):
    return parser().parse_args(list(args))


@pytest.fixture
def engine():
    engine = create_engine('sqlite://')
    with engine.begin() as c:
        c.execute(text('CREATE TABLE cotizaciones (id INTEGER PRIMARY KEY, sunat_pdf_url TEXT, sunat_cdr_url TEXT, sunat_xml_url TEXT, quote_payment_methods JSON)'))
        c.execute(text('CREATE TABLE tenants (id INTEGER PRIMARY KEY, logo_filename TEXT, bank_accounts JSON, sunat_cert_url TEXT)'))
        c.execute(text('CREATE TABLE users (id INTEGER PRIMARY KEY, logo_filename TEXT, bank_accounts JSON)'))
        c.execute(text('CREATE TABLE guias_remision (id INTEGER PRIMARY KEY, sunat_pdf_url TEXT, sunat_cdr_url TEXT, sunat_xml_url TEXT)'))
        c.execute(text('INSERT INTO cotizaciones (id, sunat_pdf_url, sunat_cdr_url, quote_payment_methods) VALUES (1, :pdf, :cdr, :snap)'), {'pdf': PRIVATE, 'cdr': 'https://smartpse.com/file', 'snap': '[{"url":"https://ref.supabase.co/otro"}]'})
        c.execute(text('INSERT INTO tenants (id, logo_filename, bank_accounts) VALUES (1, :logo, :accounts)'), {'logo': PUBLIC, 'accounts': '[{"tipo":"bank","url":"https://example.com"},{"tipo":"payment_qr_image","url":"' + PUBLIC + '","payment_qr_filename":"' + PRIVATE + '"},{"tipo":"wallet","numero":"123"}]'})
    return engine


def test_contrato_y_valores_ajenos():
    o = options()
    assert rewrite(PRIVATE, o) == 'r2-private://inkora-documents/facturas/abc.pdf'
    assert rewrite(PUBLIC, o) == 'r2-public://inkora-assets/payment_qrs/abc.png'
    for value in [None, 'archivo.pdf', 'https://apisperu.com/file', 'https://ref.supabase.co/storage/v1/object/sign/inkora-public-assets/a', 'supabase-private://otro/a', 'https://ref.supabase.co.evil/storage/v1/object/public/inkora-public-assets/a']:
        assert rewrite(value, o) == value
    assert rewrite(PRIVATE, options('--dest-private-bucket', 'nuevo')) == 'r2-private://nuevo/facturas/abc.pdf'


def test_dry_run_apply_idempotencia_y_rollback(engine, tmp_path):
    keys = tmp_path / 'keys.txt'
    report = execute(engine, options('--list-object-keys', str(keys)))
    assert report['total'] == 3
    assert any(x['ubicacion'] == 'cotizaciones.quote_payment_methods' for x in report['revision_manual'])
    assert 'inkora-documents/facturas/abc.pdf' in keys.read_text()
    with engine.connect() as c:
        assert c.execute(text('SELECT sunat_pdf_url FROM cotizaciones')).scalar_one() == PRIVATE
        assert not c.dialect.has_table(c, 'storage_migration_map')
    applied = execute(engine, options('--apply'))
    with engine.connect() as c:
        import json
        raw = c.execute(text('SELECT bank_accounts FROM tenants')).scalar_one()
        accounts = json.loads(raw) if isinstance(raw, str) else raw
        assert accounts[0] == {'tipo': 'bank', 'url': 'https://example.com'}
        assert accounts[1]['url'].startswith('r2-public://')
        assert accounts[1]['payment_qr_filename'].startswith('r2-private://')
        assert accounts[2] == {'tipo': 'wallet', 'numero': '123'}
    assert execute(engine, options('--apply'))['total'] == 0
    assert execute(engine, options('--rollback', applied['run_id']))['total'] == 3
    execute(engine, options('--rollback', applied['run_id'], '--apply'))
    with engine.connect() as c:
        assert c.execute(text('SELECT sunat_pdf_url FROM cotizaciones')).scalar_one() == PRIVATE
        assert c.execute(text('SELECT logo_filename FROM tenants')).scalar_one() == PUBLIC


def test_catalogo_y_rollback_atomico(engine):
    with engine.begin() as c:
        c.execute(text('CREATE TABLE catalog_sites (id INTEGER PRIMARY KEY, content_version INTEGER NOT NULL)'))
        c.execute(text('CREATE TABLE catalog_assets (id INTEGER PRIMARY KEY, catalog_id INTEGER, storage_provider TEXT, bucket TEXT, object_key TEXT, UNIQUE(storage_provider, bucket, object_key))'))
        c.execute(text("INSERT INTO catalog_sites VALUES (1, 4)"))
        c.execute(text("INSERT INTO catalog_assets VALUES (1, 1, 'supabase', 'inkora-public-assets', 'a.png'), (2, 1, 'supabase', 'inkora-public-assets', 'b.png')"))
    report = execute(engine, options('--apply'))
    with engine.connect() as c:
        assert c.execute(text('SELECT content_version FROM catalog_sites')).scalar_one() == 5
        assert c.execute(text("SELECT count(*) FROM catalog_assets WHERE storage_provider = 'r2' AND bucket = 'inkora-assets'")).scalar_one() == 2
    execute(engine, options('--rollback', report['run_id'], '--apply'))
    with engine.connect() as c:
        assert c.execute(text('SELECT content_version FROM catalog_sites')).scalar_one() == 4
        assert c.execute(text("SELECT count(*) FROM catalog_assets WHERE storage_provider = 'supabase'")).scalar_one() == 2


def test_conflicto_catalogo_revierte_todo(engine):
    with engine.begin() as c:
        c.execute(text('CREATE TABLE catalog_sites (id INTEGER PRIMARY KEY, content_version INTEGER NOT NULL)'))
        c.execute(text('CREATE TABLE catalog_assets (id INTEGER PRIMARY KEY, catalog_id INTEGER, storage_provider TEXT, bucket TEXT, object_key TEXT, UNIQUE(storage_provider, bucket, object_key))'))
        c.execute(text('INSERT INTO catalog_sites VALUES (1, 1)'))
        c.execute(text("INSERT INTO catalog_assets VALUES (1, 1, 'supabase', 'inkora-public-assets', 'a'), (2, 1, 'r2', 'inkora-assets', 'a')"))
    with pytest.raises(Exception):
        execute(engine, options('--apply'))
    with engine.connect() as c:
        assert c.execute(text('SELECT sunat_pdf_url FROM cotizaciones')).scalar_one() == PRIVATE
        assert c.execute(text('SELECT content_version FROM catalog_sites')).scalar_one() == 1


def test_rollback_detecta_cambios_posteriores(engine):
    report = execute(engine, options('--apply'))
    with engine.begin() as c:
        c.execute(text("UPDATE tenants SET logo_filename = 'editado' WHERE id = 1"))
    with pytest.raises(ValueError, match='Conflicto'):
        execute(engine, options('--rollback', report['run_id'], '--apply'))
    with engine.connect() as c:
        assert c.execute(text('SELECT sunat_pdf_url FROM cotizaciones')).scalar_one().startswith('r2-private://')
        assert c.execute(text('SELECT logo_filename FROM tenants')).scalar_one() == 'editado'


def test_url_publica_decodifica_ruta_e_ignora_query():
    o = options()
    base = 'https://ref.supabase.co/storage/v1/object/public/inkora-public-assets/'
    assert rewrite(base + 'logos/mi%20logo.png', o) == 'r2-public://inkora-assets/logos/mi logo.png'
    assert rewrite(base + 'logos/a.png?download=a.png', o) == 'r2-public://inkora-assets/logos/a.png'
    for value in ['https://example?x.supabase.co/storage/v1/object/public/inkora-public-assets/a.png',
                  'https://example#x.supabase.co/storage/v1/object/public/inkora-public-assets/a.png',
                  'http://ref.supabase.co/storage/v1/object/public/inkora-public-assets/a.png',
                  'https://a.b.supabase.co/storage/v1/object/public/inkora-public-assets/a.png',
                  base]:
        assert rewrite(value, o) == value


def test_normaliza_postgres_url():
    from migrate_storage_refs_to_r2 import normalize_database_url
    assert normalize_database_url('postgres://u:p@h:5432/db').drivername == 'postgresql'
    assert normalize_database_url('postgresql://u:p@h:5432/db').drivername == 'postgresql'


def test_reporte_no_expone_datos_bancarios_ni_tokens(engine):
    with engine.begin() as c:
        c.execute(text("UPDATE tenants SET bank_accounts = :a WHERE id = 1"),
                  {'a': '[{"tipo":"bank","cuenta":"1919870450013","cci":"00219100987045001355"},{"tipo":"payment_qr_image","url":"' + PUBLIC + '"}]'})
        c.execute(text("UPDATE cotizaciones SET sunat_xml_url = 'https://ref.supabase.co/storage/v1/object/sign/x/a.xml?token=SECRETO' WHERE id = 1"))
    dumped = str(execute(engine, options()))
    assert '1919870450013' not in dumped and '00219100987045001355' not in dumped
    assert 'SECRETO' not in dumped


def test_rollback_dry_run_reporta_conflictos(engine):
    report = execute(engine, options('--apply'))
    with engine.begin() as c:
        c.execute(text("UPDATE tenants SET logo_filename = 'editado' WHERE id = 1"))
    simulated = execute(engine, options('--rollback', report['run_id']))
    assert simulated['conflictos'] == ['tenants, fila 1, columna logo_filename']


def test_rutas_de_salida_invalidas_se_detectan_antes(tmp_path):
    from migrate_storage_refs_to_r2 import check_output_paths
    with pytest.raises(ValueError):
        check_output_paths(options('--report-json', str(tmp_path / 'no-existe' / 'r.json')))
    check_output_paths(options('--report-json', str(tmp_path / 'r.json')))
