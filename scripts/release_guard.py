"""Inkora: validate the canonical source, freeze and verify one delivery.

Never deploy the working tree or a historical release directory directly.
This tool does not deploy, modify a database, or read environment secrets.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED = {'venv', 'node_modules', '__pycache__', '.git', '.pytest_cache', 'dist', 'output', 'logos', 'pruebas', 'pruebas qwen', 'e2e'}
BACKEND_DIRS = {'crud', 'models', 'routers', 'schemas', 'services', 'alembic'}
CONFIG_FILES = ('Dockerfile', '.dockerignore', 'railway.json',
                'backend/Dockerfile', 'backend/.dockerignore',
                'frontend/package.json',
                'frontend/package-lock.json', 'frontend/index.html', 'frontend/vite.config.js',
                'frontend/tailwind.config.js', 'frontend/postcss.config.js', 'frontend/vercel.json',
                'backend/requirements.in', 'backend/requirements.txt',
                'backend/requirements-lock.txt', 'backend/alembic.ini')
BACKEND_ROOT_FILES = {
    '__init__.py', 'access_control.py', 'api_dependencies.py', 'api_utils.py',
    'config.py', 'database.py', 'fiscal_catalogs.py', 'fiscal_time.py',
    'launch_migrations.py',
    'http_security.py', 'logging_utils.py', 'main.py', 'migrate_analytics.py',
    'migrate_auth_passwords.py', 'migrate_beta_integrity.py',
    'migrate_cobranza_indexes.py', 'migrate_cotizacion_cuotas_pago.py',
    'migrate_cotizacion_item_codigo_producto.py',
    'migrate_document_flow_phase4.py', 'migrate_emission_jobs.py',
    'migrate_emission_reliability.py', 'migrate_fases_1_7.py',
    'migrate_fiscal_pdf_artifacts.py', 'migrate_gre_credentials.py',
    'migrate_gre_extended_fields.py', 'migrate_guias_cliente_id.py',
    'migrate_multitenancy.py', 'migrate_note_reason_fields.py',
    'migrate_pagos.py', 'migrate_percepciones_fiscales.py',
    'migrate_phase6_launch_polish.py', 'migrate_phase8_onboarding.py',
    'migrate_phase9_beta.py', 'migrate_productos_moneda.py',
    'migrate_resumenes_diarios.py', 'migrate_retenciones_fiscales.py',
    'migrate_reversiones_fiscales.py', 'migrate_saas_phase5.py',
    'r2_client.py', 'rate_limit.py', 'run_emission_worker.py', 'run_launch_migrations.py',
    'security.py', 'supabase_client.py', 'tenant_access.py',
}
FEATURES = {
    'frontend/src/components/documents/FiscalDocumentActions.jsx': ['retry_artifacts', 'retry_emission', 'ActionMenu', 'useFiscalTracking', 'credit_note', 'debit_note'],
    'frontend/src/pages/CotizacionesPage.jsx': ['ActionMenu', 'FiscalDocumentActions', 'buildFiscalListQuery'],
    'frontend/src/components/ui/ActionMenu.jsx': ['Escape', 'aria-expanded', 'createPortal'],
    'frontend/src/hooks/useFiscalTracking.js': ['emission-jobs', 'AbortController', 'background: true'],
    'frontend/src/pages/ConfiguracionPage.jsx': ['PaymentQrCropper', 'communicationTemplates'],
    'frontend/src/pages/SuperadminPage.jsx': ['viewingContingencyOf', 'accessRequests'],
    'frontend/src/pages/InventarioPage.jsx': ['submitBulk', 'openWarehouseEdit'],
    'frontend/src/pages/InternalTransfersPage.jsx': ['Nuevo traslado', 'Almacenes'],
    'frontend/src/pages/InternalTransferNewPage.jsx': ['Nuevo traslado interno', 'manual_goods_confirmed'],
    'frontend/src/pages/InternalTransferDetailPage.jsx': ['Preparar viaje', 'Reservar para este viaje', 'Confirmar salida física', 'Registrar recepción', 'Crear borrador GRE'],
    'frontend/src/pages/EstablishmentsPage.jsx': ['Código SUNAT', 'Verificar datos fiscales', 'Vincular almacén'],
    'frontend/src/App.jsx': ['GuiaNuevaPage', 'AccessRequestPage', 'LandingPage'],
    'frontend/src/lib/utils/documents.js': ['tenant?.fiscal_invoice_series', 'tenant?.fiscal_boleta_series'],
    'backend/services/document_actions_service.py': ['pending_confirmation', '1033'],
    'backend/services/internal_transfer_service.py': ['create_dispatch', 'confirm_departure', 'receive_dispatch', 'motivo_traslado="04"'],
    'backend/routers/internal_transfers.py': ['/traslados-internos', '/establecimientos'],
}
HASH_MODE_RAW_V1 = 'raw-v1'
HASH_MODE_CANONICAL_TEXT_V1 = 'canonical-text-v1'
CURRENT_HASH_MODE = HASH_MODE_CANONICAL_TEXT_V1
SUPPORTED_HASH_MODES = {HASH_MODE_RAW_V1, HASH_MODE_CANONICAL_TEXT_V1}


def _canonical_content(data, *, hash_mode):
    if hash_mode == HASH_MODE_RAW_V1:
        return data
    if hash_mode != HASH_MODE_CANONICAL_TEXT_V1:
        raise ValueError(f'Modo de huella no soportado: {hash_mode}')
    if b'\x00' in data:
        return data
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return data
    return text.replace('\r\n', '\n').replace('\r', '\n').encode('utf-8')


def digest(path, *, hash_mode=CURRENT_HASH_MODE):
    content = _canonical_content(path.read_bytes(), hash_mode=hash_mode)
    return hashlib.sha256(content).hexdigest()


def manifest_digest(files, *, hash_mode):
    payload = files if hash_mode == HASH_MODE_RAW_V1 else {
        'hash_mode': hash_mode,
        'files': files,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def _is_release_file(relative: str) -> bool:
    relative = relative.replace('\\', '/').strip('/')
    if relative in CONFIG_FILES:
        return True
    parts = Path(relative).parts
    if not parts or any(part in EXCLUDED or part.startswith('.') for part in parts):
        return False
    if parts[0] == 'backend':
        if len(parts) == 2:
            return parts[1] in BACKEND_ROOT_FILES
        return len(parts) > 2 and parts[1] in BACKEND_DIRS and Path(relative).suffix == '.py'
    return tuple(parts[0:2]) in {('frontend', 'src'), ('frontend', 'static')}


def dirty_release_paths(root):
    dirty = set()
    commands = (
        ['git', '-C', str(root), 'diff', '--name-only', '-z'],
        ['git', '-C', str(root), 'diff', '--cached', '--name-only', '-z'],
        ['git', '-C', str(root), 'ls-files', '--others', '--exclude-standard', '-z'],
    )
    for command in commands:
        completed = subprocess.run(command, capture_output=True, check=True)
        for raw_path in completed.stdout.split(b'\0'):
            if not raw_path:
                continue
            path = raw_path.decode('utf-8', errors='strict')
            if _is_release_file(path):
                dirty.add(path)
    return sorted(dirty)


def require_clean_release_tree(root):
    dirty = dirty_release_paths(root)
    if dirty:
        formatted = '\n'.join(f'- {path}' for path in dirty)
        raise ValueError(
            'El contenido publicable tiene cambios sin commit. '
            'Confirma primero el commit exacto antes de congelar la entrega:\n'
            f'{formatted}'
        )


def require_current_main(root, *, remote='inkora_pse'):
    """Require production candidates to match a freshly fetched main exactly.

    This check deliberately includes tracked tests and delivery tooling, which
    are outside the runtime manifest. Historical rollback verification never
    calls it.
    """
    def git(*arguments):
        completed = subprocess.run(
            ['git', '-C', str(root), *arguments],
            capture_output=True,
            text=True,
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
        )
        if completed.returncode:
            # Git diagnostics can include credential-bearing remote URLs.
            raise ValueError('No se pudo comprobar main mediante Git; publicación bloqueada.')
        return completed.stdout.strip()

    if not remote or remote not in git('remote').splitlines():
        raise ValueError('El remoto indicado no está configurado; publicación bloqueada.')
    git('fetch', '--no-tags', '--no-recurse-submodules', '--', remote, 'refs/heads/main')
    current_main = git('rev-parse', 'FETCH_HEAD^{commit}')
    candidate = git('rev-parse', 'HEAD^{commit}')
    if candidate != current_main:
        raise ValueError(
            f'HEAD ({candidate}) no coincide con main actualizado ({current_main}). '
            'Integra main y vuelve a validar antes de publicar.'
        )
    dirty = git('status', '--porcelain=v1', '--untracked-files=no', '--ignore-submodules=none')
    if dirty:
        raise ValueError(
            'Hay archivos seguidos por Git con cambios sin commit '
            '(incluidas pruebas y herramientas). Publicación bloqueada:\n' + dirty
        )


def source_files(root, *, hash_mode=CURRENT_HASH_MODE):
    files = set()
    for rel in CONFIG_FILES:
        path = root / rel
        if path.is_file():
            files.add(rel)
    for base in ('backend', 'frontend/src', 'frontend/static'):
        for path in (root / base).rglob('*'):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(root)
            if not _is_release_file(rel.as_posix()):
                continue
            if path.suffix.lower() in {'.pem', '.key', '.pfx', '.p12', '.db', '.sqlite', '.log'}:
                raise ValueError(f'Archivo privado no permitido: {rel}')
            files.add(rel.as_posix())
    return {rel: digest(root / rel, hash_mode=hash_mode) for rel in sorted(files)}


def validate_backend_import_closure(root, files):
    """Ensure every local backend module imported by the package is shipped.

    The release remains a positive allowlist, but an imported root module can no
    longer be omitted silently. Package imports such as ``services.foo`` are
    already covered by BACKEND_DIRS and are checked through their root package.
    """
    included = set(files)
    backend = root / 'backend'
    errors = set()
    for relative in sorted(included):
        if not relative.startswith('backend/') or not relative.endswith('.py'):
            continue
        path = root / relative
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=relative)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            raise ValueError(f'No se pudo analizar {relative}: {exc}') from exc
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split('.', 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split('.', 1)[0])
        for module in imported:
            candidate = f'backend/{module}.py'
            if (backend / f'{module}.py').is_file() and candidate not in included:
                errors.add(f'{relative} importa {candidate}, pero el paquete lo omite')
    if errors:
        raise ValueError('\n'.join(sorted(errors)))


def validate_features(root, *, hash_mode=CURRENT_HASH_MODE):
    errors = []
    for rel, markers in FEATURES.items():
        path = root / rel
        content = path.read_text(encoding='utf-8') if path.is_file() else ''
        errors.extend(f'{rel}: falta {marker}' for marker in markers if marker not in content)
    assets = json.loads((ROOT / 'contracts/release_assets.json').read_text(encoding='utf-8'))
    for rel, expected in assets.items():
        path = root / rel
        if not path.is_file() or digest(path, hash_mode=hash_mode) != expected:
            errors.append(f'Identidad visual no aprobada: {rel}')
    if errors:
        raise ValueError('\n'.join(errors))


def manifest(root):
    require_clean_release_tree(root)
    validate_features(root, hash_mode=CURRENT_HASH_MODE)
    files = source_files(root, hash_mode=CURRENT_HASH_MODE)
    validate_backend_import_closure(root, files)
    value = manifest_digest(files, hash_mode=CURRENT_HASH_MODE)
    revision = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    return {
        'base_revision': revision,
        'hash_mode': CURRENT_HASH_MODE,
        'content_sha256': value,
        'files': files,
    }


def verify(package):
    data = json.loads((package / 'release-manifest.json').read_text(encoding='utf-8'))
    files = data['files']
    validate_backend_import_closure(package, files)
    legacy_manifest = 'hash_mode' not in data
    hash_mode = data.get('hash_mode', HASH_MODE_RAW_V1)
    if hash_mode not in SUPPORTED_HASH_MODES:
        raise ValueError(f'Modo de huella no soportado: {hash_mode}')
    for rel, expected in files.items():
        path = package / rel
        if not path.resolve().is_relative_to(package.resolve()):
            raise ValueError('Ruta fuera del paquete')
        if not path.is_file() or digest(path, hash_mode=hash_mode) != expected:
            raise ValueError(f'Paquete modificado: {rel}')
    actual = {p.relative_to(package).as_posix() for p in package.rglob('*') if p.is_file()}
    permitted = set(files) | {'release-manifest.json', 'backend/release.json', 'frontend/static/release.json'}
    extra = actual - permitted
    if extra:
        raise ValueError(f'Archivos ajenos al manifiesto: {sorted(extra)}')
    expected_digest = manifest_digest(files, hash_mode=hash_mode)
    if expected_digest != data['content_sha256']:
        raise ValueError('Huella del manifiesto inválida')
    for rel in ('backend/release.json', 'frontend/static/release.json'):
        meta = json.loads((package / rel).read_text(encoding='utf-8'))
        if meta != {key: data[key] for key in ('base_revision', 'content_sha256')}:
            raise ValueError('Backend y frontend no pertenecen a la misma entrega')
    # Historical packages are verified against their immutable manifest for
    # rollback. Applying today's feature markers retroactively would reject an
    # intact older release merely because the product evolved afterwards.
    if not legacy_manifest:
        validate_features(package, hash_mode=hash_mode)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['check', 'package', 'verify'])
    parser.add_argument('--destination', type=Path)
    parser.add_argument('--approved-sha256')
    parser.add_argument('--require-current-main', action='store_true',
                        help='Exige HEAD igual a main recién obtenido y todos los archivos seguidos limpios.')
    parser.add_argument('--remote', default='inkora_pse',
                        help='Remoto de main para --require-current-main (por defecto: inkora_pse).')
    args = parser.parse_args()
    if args.command == 'verify':
        if args.require_current_main:
            parser.error('--require-current-main solo se admite en check/package; verify conserva el rollback histórico.')
        if not args.destination:
            parser.error('verify requiere --destination')
        data = verify(args.destination.resolve())
    else:
        if args.require_current_main:
            require_current_main(ROOT, remote=args.remote)
        data = manifest(ROOT)
        if args.command == 'package':
            if args.approved_sha256 != data['content_sha256']:
                parser.error('Revisar check y proporcionar su --approved-sha256; el árbol cambió o no fue aprobado.')
            dest = args.destination
            if dest is None:
                parser.error('package requiere un directorio nuevo --destination')
            dest = dest.resolve()
            if not dest.is_relative_to(ROOT / 'tmp') or dest.exists():
                parser.error('El destino debe ser nuevo y estar dentro de tmp de la raíz canónica')
            dest.mkdir(parents=True)
            for rel in data['files']:
                target = dest / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, target)
            (dest / 'release-manifest.json').write_text(json.dumps(data, indent=2), encoding='utf-8')
            metadata = json.dumps({key: data[key] for key in ('base_revision', 'content_sha256')})
            (dest / 'backend/release.json').write_text(metadata, encoding='utf-8')
            (dest / 'frontend/static/release.json').write_text(metadata, encoding='utf-8')
            verify(dest)
    print(json.dumps({key: value for key, value in data.items() if key != 'files'} | {'files': len(data['files'])}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError) as exc:
        print(f'PUBLICACIÓN BLOQUEADA: {exc}', file=sys.stderr)
        sys.exit(1)
