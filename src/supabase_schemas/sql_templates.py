"""
Pure SQL generation for supabase-schemas - no database connection required.

The DB-backed commands in ``schema_manager`` issue statements through psycopg2.
These helpers render the *exact same SQL* as plain strings so you can:

  * preview / review the SQL before running it,
  * pipe it into ``psql`` or a migration tool,
  * generate per-tenant SQL in environments without a live connection
    (CI, the supabase-schemas web playground, etc.).

Every template here is kept in lock-step with the behaviour of the matching
function in ``schema_manager`` so the printed SQL and the executed SQL agree.
"""
from __future__ import annotations

from typing import List

from .schema_manager import sanitize_schema_name


def _users_view_sql(schema: str) -> str:
    """auth.users view injection block - mirrors create_app_schema()/clone_schema()."""
    return (
        "DO $$\n"
        "BEGIN\n"
        "  EXECUTE 'CREATE OR REPLACE VIEW ' || quote_ident('" + schema + "') || '.users AS\n"
        "    SELECT id, email, created_at, updated_at,\n"
        "           raw_user_meta_data->>''full_name'' AS full_name,\n"
        "           raw_user_meta_data->>''role'' AS role\n"
        "    FROM auth.users';\n"
        "  BEGIN\n"
        "    EXECUTE 'GRANT SELECT ON ' || quote_ident('" + schema + "') || "
        "'.users TO anon, authenticated, service_role';\n"
        "  EXCEPTION WHEN undefined_object THEN NULL;\n"
        "  END;\n"
        "EXCEPTION\n"
        "  WHEN undefined_table THEN RAISE NOTICE 'auth.users not found, skipping users view';\n"
        "  WHEN insufficient_privilege THEN RAISE NOTICE 'Insufficient privileges to create users view';\n"
        "END $$;"
    )


def _migrations_table_sql(schema: str) -> str:
    return (
        'CREATE TABLE IF NOT EXISTS "' + schema + '"._migrations (\n'
        "  id             SERIAL PRIMARY KEY,\n"
        "  migration_name TEXT NOT NULL UNIQUE,\n"
        "  applied_at     TIMESTAMP WITH TIME ZONE DEFAULT NOW()\n"
        ");"
    )


def build_create_sql(tenant_id: str) -> str:
    """SQL for ``create`` - ensure_schema_exposed + _migrations + users view."""
    schema = sanitize_schema_name(tenant_id)
    return (
        f"-- supabase-schemas create {tenant_id}\n"
        f"-- tenant schema: {schema}\n\n"
        "-- 1. create schema + grant usage (anon, authenticated, service_role)\n"
        f"SELECT public.ensure_schema_exposed('{schema}');\n\n"
        "-- 2. per-tenant migration tracking table\n"
        f"{_migrations_table_sql(schema)}\n\n"
        "-- 3. inject auth.users view into the tenant schema\n"
        f"{_users_view_sql(schema)}"
    )


def build_list_sql() -> str:
    """SQL for ``list`` - all app_* schemas in the project."""
    return (
        "-- supabase-schemas list\n"
        "SELECT schema_name\n"
        "FROM information_schema.schemata\n"
        "WHERE schema_name LIKE 'app_%'\n"
        "ORDER BY schema_name;"
    )


def build_drop_sql(tenant_id: str) -> str:
    """SQL for ``drop`` - DROP SCHEMA ... CASCADE (destructive)."""
    schema = sanitize_schema_name(tenant_id)
    return (
        f"-- supabase-schemas drop {tenant_id}\n"
        f"-- WARNING: destructive - removes the schema and ALL of its objects & data\n"
        f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;'
    )


def build_clone_sql(source_id: str, target_id: str, tables: List[str] | None = None) -> str:
    """SQL for ``clone`` - structure-only copy (LIKE INCLUDING ALL)."""
    source = sanitize_schema_name(source_id)
    target = sanitize_schema_name(target_id)
    tables = tables or []
    if tables:
        clone_stmts = "\n".join(
            f'CREATE TABLE "{target}"."{t}" (LIKE "{source}"."{t}" INCLUDING ALL);'
            for t in tables
        )
    else:
        clone_stmts = "-- no tables listed - add table names to emit CREATE TABLE ... (LIKE ...) statements"
    return (
        f"-- supabase-schemas clone {source_id} {target_id}\n"
        f"-- structure-only clone: {source} -> {target}\n\n"
        f"SELECT public.ensure_schema_exposed('{target}');\n\n"
        f"{_migrations_table_sql(target)}\n\n"
        "-- clone tables WITH indexes, constraints, defaults & sequences (no data)\n"
        f"{clone_stmts}\n\n"
        f"{_users_view_sql(target)}"
    )


def build_export_sql(tenant_id: str, tables: List[str] | None = None) -> str:
    """SQL for ``export`` - the per-table manifest counts that back the JSON dump."""
    schema = sanitize_schema_name(tenant_id)
    tables = tables or []
    if tables:
        selects = "\nUNION ALL\n".join(
            f"SELECT '{t}' AS table_name, COUNT(*) AS rows FROM \"{schema}\".\"{t}\""
            for t in tables
        )
        dumps = "\n".join(f'-- dump: SELECT * FROM "{schema}"."{t}";' for t in tables)
    else:
        selects = (
            "SELECT table_name, NULL::bigint AS rows\n"
            "FROM information_schema.tables\n"
            f"WHERE table_schema = '{schema}'\n"
            "  AND table_type = 'BASE TABLE'\n"
            "  AND table_name <> '_migrations'"
        )
        dumps = "-- dump each table: SELECT * FROM <schema>.<table>;"
    return (
        f"-- supabase-schemas export {tenant_id} -o {tenant_id}.json\n"
        "-- manifest: per-table row counts for the JSON dump\n\n"
        f"{selects}\n"
        "ORDER BY table_name;\n\n"
        f"{dumps}"
    )


def build_migrate_sql(tenant_id: str, migration_name: str = "0001_init.sql") -> str:
    """SQL for ``migrate`` - search_path + skip-set + record one migration."""
    schema = sanitize_schema_name(tenant_id)
    return (
        f"-- supabase-schemas migrate {tenant_id} --migrations-dir ./migrations\n"
        "-- .sql files apply in sorted order; already-applied files are skipped\n\n"
        f'SET search_path TO "{schema}", public;\n\n'
        "-- skip set: already-applied migrations\n"
        f'SELECT migration_name FROM "{schema}"._migrations;\n\n'
        f"-- for each new file (public. references rewritten to \"{schema}\".):\n"
        f"--   <contents of {migration_name}>\n"
        f'INSERT INTO "{schema}"._migrations (migration_name)\n'
        f"VALUES ('{migration_name}')\n"
        "ON CONFLICT (migration_name) DO NOTHING;\n\n"
        "SET search_path TO public;"
    )


# Commands that can be rendered as standalone SQL via the `sql` subcommand.
SQL_COMMANDS = ("create", "list", "drop", "clone", "export", "migrate")


def render_sql(command: str, **kwargs) -> str:
    """Dispatch helper used by the `supabase-schemas sql <command>` CLI."""
    if command == "create":
        return build_create_sql(kwargs["tenant_id"])
    if command == "list":
        return build_list_sql()
    if command == "drop":
        return build_drop_sql(kwargs["tenant_id"])
    if command == "clone":
        return build_clone_sql(
            kwargs["source_id"], kwargs["target_id"], kwargs.get("tables")
        )
    if command == "export":
        return build_export_sql(kwargs["tenant_id"], kwargs.get("tables"))
    if command == "migrate":
        return build_migrate_sql(kwargs["tenant_id"])
    raise ValueError(f"Unknown SQL command: {command!r}")


__all__ = [
    "build_create_sql",
    "build_list_sql",
    "build_drop_sql",
    "build_clone_sql",
    "build_export_sql",
    "build_migrate_sql",
    "render_sql",
    "SQL_COMMANDS",
]
