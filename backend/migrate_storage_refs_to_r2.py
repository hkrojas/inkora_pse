from __future__ import annotations

import argparse
import json
import os
import re
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

from sqlalchemy import (Column, DateTime, Integer, MetaData, Table, Text, create_engine,
                        inspect, select, func)
from sqlalchemy.engine import make_url

COLUMNS = {
    'cotizaciones': ('sunat_pdf_url', 'sunat_cdr_url', 'sunat_xml_url'),
    'guias_remision': ('sunat_pdf_url', 'sunat_cdr_url', 'sunat_xml_url'),
    'tenants': ('logo_filename', 'bank_accounts', 'sunat_cert_url'),
    'users': ('logo_filename', 'bank_accounts'),
}
UUID = re.compile(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
SUPABASE_PROJECT_HOST = re.compile(r'^[a-z0-9-]+\.supabase\.co$')


def mask(value):
    # Quita query/fragmento (tokens de URLs firmadas) y oculta UUIDs.
    return UUID.sub('<uuid>', re.sub(r'[?#][^\s"\']*', '', str(value)))


def summarize(value, column):
    """Representacion para reportes: nunca expone datos bancarios ni tokens."""
    if column == 'bank_accounts':
        try:
            entries = json.loads(value) if isinstance(value, str) else value
        except ValueError:
            return '<bank_accounts>'
        urls = [mask(entry.get(key)) for entry in entries or [] if isinstance(entry, dict)
                and entry.get('tipo') == 'payment_qr_image'
                for key in ('url', 'payment_qr_filename') if entry.get(key)]
        return {'payment_qr_image': urls}
    return mask(value)


def public_object_key(value, bucket):
    """Devuelve la clave del objeto si `value` es una URL publica de Supabase del bucket indicado."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or parts.port is not None or parts.username or not SUPABASE_PROJECT_HOST.match(host):
        return None
    prefix = '/storage/v1/object/public/' + bucket + '/'
    if not parts.path.startswith(prefix):
        return None
    key = unquote(parts.path[len(prefix):])
    return key or None


def rewrite(value, options):
    if not isinstance(value, str):
        return value
    private = 'supabase-private://' + options.source_private_bucket + '/'
    if value.startswith(private) and value[len(private):]:
        return 'r2-private://' + options.dest_private_bucket + '/' + value[len(private):]
    key = public_object_key(value, options.source_public_bucket)
    return 'r2-public://' + options.dest_public_bucket + '/' + key if key else value


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)


def encoded(value, column):
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if column == 'bank_accounts' else str(value)


def decoded(value, column, table):
    if column == 'bank_accounts':
        return json.loads(value)
    if table == 'catalog_sites' and column == 'content_version':
        return int(value)
    return value


def map_table(metadata):
    return Table('storage_migration_map', metadata,
                 Column('id', Integer, primary_key=True, autoincrement=True),
                 Column('run_id', Text, nullable=False), Column('tabla', Text, nullable=False),
                 Column('fila_id', Text, nullable=False), Column('columna', Text, nullable=False),
                 Column('valor_anterior', Text), Column('valor_nuevo', Text),
                 Column('created_at', DateTime(timezone=True), server_default=func.now()))


def execute(engine, options):
    run_id = options.rollback or str(uuid.uuid4())
    changes, unmatched, keys = [], [], set()
    with engine.begin() as conn:
        inspector = inspect(conn)
        names = set(inspector.get_table_names())
        metadata = MetaData()
        tables = {name: Table(name, metadata, autoload_with=conn) for name in names
                  if name in set(COLUMNS) | {'catalog_assets', 'catalog_sites'}}
        migration_map = map_table(MetaData())

        def add(table, row_id, column, old, new):
            changes.append(dict(tabla=table, fila_id=str(row_id), columna=column,
                                valor_anterior=encoded(old, column), valor_nuevo=encoded(new, column)))

        def scan(value, location, eligible=True):
            for item in strings(value):
                mapped = rewrite(item, options) if eligible else item
                if mapped != item or (eligible and mapped.startswith(('r2-private://', 'r2-public://'))):
                    keys.add(mapped.split('://', 1)[1])
                elif 'supabase' in item.lower():
                    unmatched.append({'ubicacion': location, 'valor': mask(item)})

        if options.rollback:
            if 'storage_migration_map' not in names:
                raise ValueError('No existe storage_migration_map; no se puede revertir.')
            rows = conn.execute(select(migration_map).where(migration_map.c.run_id == run_id).order_by(migration_map.c.id.desc())).mappings().all()
            if not rows:
                raise ValueError('No hay cambios registrados para el run_id indicado.')
            for row in rows:
                changes.append({key: row[key] for key in ('tabla', 'fila_id', 'columna', 'valor_anterior', 'valor_nuevo')})
        else:
            for name, columns in COLUMNS.items():
                if name not in tables:
                    continue
                table = tables[name]
                available = [c for c in columns if c in table.c]
                if name == 'cotizaciones' and 'quote_payment_methods' in table.c:
                    available.append('quote_payment_methods')
                # Sin FOR UPDATE: solo se bloquean despues las filas que cambian,
                # verificando que su valor siga siendo el leido.
                query = select(table.c.id, *(table.c[c] for c in available))
                for row in conn.execute(query).mappings():
                    for col in available:
                        old = row[col]
                        location = f'{name}.{col}'
                        if col == 'quote_payment_methods':
                            for item in strings(old):
                                if 'supabase' in item.lower():
                                    unmatched.append({'ubicacion': location, 'valor': mask(item)})
                            continue
                        if col == 'bank_accounts':
                            new = json.loads(json.dumps(old))
                            if isinstance(new, list):
                                for entry in new:
                                    if isinstance(entry, dict) and entry.get('tipo') == 'payment_qr_image':
                                        for key in ('url', 'payment_qr_filename'):
                                            if key in entry:
                                                entry[key] = rewrite(entry[key], options)
                            if isinstance(old, list):
                                for entry in old:
                                    if isinstance(entry, dict) and entry.get('tipo') == 'payment_qr_image':
                                        for key, value in entry.items():
                                            scan(value, location, key in ('url', 'payment_qr_filename'))
                                    else:
                                        scan(entry, location, False)
                            else:
                                scan(old, location, False)
                        else:
                            new = rewrite(old, options)
                            scan(old, location)
                        if new != old:
                            add(name, row['id'], col, old, new)
            if 'catalog_assets' in tables:
                if 'catalog_sites' not in tables:
                    raise ValueError('Existe catalog_assets pero falta catalog_sites.')
                assets, sites = tables['catalog_assets'], tables['catalog_sites']
                query = select(assets).where(assets.c.storage_provider.in_(['supabase', 'r2']))
                site_ids = set()
                for row in conn.execute(query).mappings():
                    if row['storage_provider'] == 'r2':
                        if row['bucket'] == options.dest_public_bucket:
                            keys.add(row['bucket'] + '/' + row['object_key'])
                        continue
                    if row['bucket'] != options.source_public_bucket:
                        unmatched.append({'ubicacion': 'catalog_assets.bucket', 'valor': mask(row['bucket'])})
                        continue
                    keys.add(options.dest_public_bucket + '/' + row['object_key'])
                    add('catalog_assets', row['id'], 'storage_provider', 'supabase', 'r2')
                    add('catalog_assets', row['id'], 'bucket', row['bucket'], options.dest_public_bucket)
                    site_ids.add(row['catalog_id'])
                for site_id in site_ids:
                    query = select(sites.c.id, sites.c.content_version).where(sites.c.id == site_id)
                    row = conn.execute(query).mappings().one()
                    add('catalog_sites', site_id, 'content_version', row['content_version'], row['content_version'] + 1)

        # Verificacion de conflictos en ambos modos; solo en --apply se bloquea y se escribe.
        conflicts = []
        if options.apply and not options.rollback:
            migration_map.create(conn, checkfirst=True)
        grouped = {}
        for change in changes:
            grouped.setdefault((change['tabla'], change['fila_id']), []).append(change)
        for (name, row_id), group in grouped.items():
            if name not in tables:
                raise ValueError(f'No existe la tabla {name}.')
            table = tables[name]
            query = select(table).where(table.c.id == row_id)
            if options.apply:
                query = query.with_for_update()
            row = conn.execute(query).mappings().one_or_none()
            values = {}
            for change in group:
                col = change['columna']
                expected = change['valor_nuevo'] if options.rollback else change['valor_anterior']
                target = change['valor_anterior'] if options.rollback else change['valor_nuevo']
                if row is None or encoded(row[col], col) != expected:
                    conflicts.append(f'{name}, fila {row_id}, columna {col}')
                    continue
                values[col] = decoded(target, col, name)
            if conflicts and options.apply:
                raise ValueError(f'Conflicto en {conflicts[0]}; se cancela toda la operación.')
            if options.apply:
                conn.execute(table.update().where(table.c.id == row_id).values(**values))
        if options.apply and not options.rollback and changes:
            conn.execute(migration_map.insert(), [dict(change, run_id=run_id) for change in changes])

    counts = Counter(f"{c['tabla']}.{c['columna']}" for c in changes)
    report = {'run_id': run_id, 'modo': 'apply' if options.apply else 'dry-run',
              'operacion': 'rollback' if options.rollback else 'migracion', 'total': len(changes),
              'por_columna': dict(sorted(counts.items())),
              'conflictos': conflicts,
              'ejemplos': [dict(ubicacion=f"{c['tabla']}.{c['columna']}",
                                anterior=summarize(c['valor_anterior'], c['columna']),
                                nuevo=summarize(c['valor_nuevo'], c['columna'])) for c in changes[:10]],
              'revision_manual': unmatched}
    if options.apply:
        # Los datos ya estan confirmados: anunciar el run_id antes de escribir archivos.
        print(f"Transaccion confirmada. run_id={run_id} ({len(changes)} cambios)", flush=True)
    try:
        if options.report_json:
            Path(options.report_json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        if options.list_object_keys:
            Path(options.list_object_keys).write_text(''.join(k + '\n' for k in sorted(keys)), encoding='utf-8')
    except OSError as exc:
        if options.apply:
            raise RuntimeError(f'Los cambios YA se confirmaron (run_id={run_id}), pero no se pudieron escribir los archivos de salida: {exc}') from exc
        raise
    return report


def check_output_paths(options):
    for value in (options.report_json, options.list_object_keys):
        if value:
            parent = Path(value).resolve().parent
            if not parent.is_dir() or not os.access(parent, os.W_OK):
                raise ValueError(f'No se puede escribir en {parent}; corrija la ruta antes de ejecutar.')


def normalize_database_url(value):
    url = make_url(value)
    if url.drivername in ('postgres', 'postgres+psycopg2'):
        url = url.set(drivername=url.drivername.replace('postgres', 'postgresql', 1))
    return url


def parser():
    p = argparse.ArgumentParser(description='Reescribe referencias de Supabase Storage a R2.')
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true', help='Aplica los cambios en una transacción.')
    mode.add_argument('--dry-run', action='store_true', help='Solo muestra los cambios (predeterminado).')
    p.add_argument('--database-url', default=os.getenv('DATABASE_URL'))
    p.add_argument('--allow-pooler', action='store_true')
    p.add_argument('--rollback', metavar='RUN_ID')
    p.add_argument('--source-private-bucket', default='printflow-archivos')
    p.add_argument('--dest-private-bucket', default='inkora-documents')
    p.add_argument('--source-public-bucket', default='inkora-public-assets')
    p.add_argument('--dest-public-bucket', default='inkora-assets')
    p.add_argument('--report-json')
    p.add_argument('--list-object-keys')
    return p


def main():
    p = parser()
    options = p.parse_args()
    if not options.database_url:
        p.error('Indique --database-url o DATABASE_URL.')
    url = normalize_database_url(options.database_url)
    try:
        check_output_paths(options)
    except ValueError as exc:
        p.error(str(exc))
    if url.port == 6543 and not options.allow_pooler:
        p.error('La URL usa el puerto del pooler 6543; use conexión directa o --allow-pooler.')
    if url.port == 6543:
        print('Advertencia: se está usando el pooler en el puerto 6543.')
    engine = create_engine(url)
    try:
        report = execute(engine, options)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        engine.dispose()


if __name__ == '__main__':
    main()
