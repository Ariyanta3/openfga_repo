"""
scripts/fga_status.py

Shows the currently active OpenFGA model version, per Postgres tracking
table (openfga_model_versions), joined against OpenFGA's own internal
`store` table for the human-readable store name. Read-only — makes no
changes.

Assumes openfga_model_versions and OpenFGA's own `store` table live in the
same Postgres database (i.e. this script's POSTGRES_* env vars point at the
same database OpenFGA itself was configured to use as its datastore).

Usage:
    python fga_status.py                        # show ALL stores' active versions
    python fga_status.py --store-id STORE_ID     # show one store's active version, by ID
    python fga_status.py --store-name NAME       # show one store's active version, by name
    python fga_status.py --store-id STORE_ID --history   # + full version history for that store

Required environment variables:
    POSTGRES_USER
    POSTGRES_PASSWORD
    POSTGRES_DB
    POSTGRES_HOST
    POSTGRES_PORT
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

import asyncpg
from dotenv import load_dotenv


DDL = """
CREATE TABLE IF NOT EXISTS openfga_model_versions (
    id BIGSERIAL PRIMARY KEY,
    store_id VARCHAR(100) NOT NULL,
    version VARCHAR(50) NOT NULL,
    model_id VARCHAR(100) NOT NULL,
    model_file VARCHAR(255) NOT NULL,
    git_commit VARCHAR(100),
    is_active BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(store_id, version),
    UNIQUE(store_id, model_id)
);
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Show the active OpenFGA model version for a store, or all stores.",
        epilog="""\
Examples:
  Show all stores' active versions:
    python fga_status.py

  Show one store's active version, by store ID:
    python fga_status.py --store-id 01M13TT3PHN23A4BTXCNSGTSF4

  Show one store's active version, by store name:
    python fga_status.py --store-name sastasundar

  Show one store's full version history:
    python fga_status.py --store-id 01M13TT3PHN23A4BTXCNSGTSF4 --history

Parameters:
  --store-id    Optional. OpenFGA store ID to look up.
  --store-name  Optional. OpenFGA store name to look up (resolved via
                OpenFGA's own `store` table). Alternative to --store-id.
                If both are omitted, every store's active version is
                listed. If both are given, --store-id wins.
  --history     Optional. Also print every version ever deployed for the
                given store, marking which one is active. Requires
                --store-id or --store-name.
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--store-id",
        default=None,
        help="Look up by OpenFGA store ID. If omitted (along with --store-name), shows every store.",
    )
    parser.add_argument(
        "--store-name",
        default=None,
        help="Look up by OpenFGA store name, instead of --store-id.",
    )
    parser.add_argument(
        "--history",
        action="store_true",
        help="Also show the full version history (requires --store-id or --store-name).",
    )
    return parser.parse_args()


def load_env(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        print(f"ERROR: required environment variable {name} is not set", file=sys.stderr)
        sys.exit(1)
    return value


def build_postgres_dsn() -> str:
    user = load_env("POSTGRES_USER", required=True)
    password = load_env("POSTGRES_PASSWORD", required=True)
    db = load_env("POSTGRES_DB", required=True)
    host = load_env("POSTGRES_HOST", required=True)
    port = load_env("POSTGRES_PORT", default="5432")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


async def get_store_names(conn: asyncpg.Connection, store_ids: list[str]) -> dict[str, str]:
    """
    Looks up store names from OpenFGA's own `store` table (not ours) for
    the given list of store IDs. Returns {store_id: name}. If OpenFGA's
    `store` table isn't reachable/present in this database, returns an
    empty dict rather than failing the whole script.
    """
    if not store_ids:
        return {}
    try:
        rows = await conn.fetch(
            "SELECT id, name FROM store WHERE id = ANY($1) AND deleted_at IS NULL",
            store_ids,
        )
        return {row["id"]: row["name"] for row in rows}
    except asyncpg.PostgresError as exc:
        print(
            f"WARNING: could not read OpenFGA's `store` table for names ({exc}). "
            "Showing store IDs only.",
            file=sys.stderr,
        )
        return {}


async def resolve_store_id_by_name(conn: asyncpg.Connection, store_name: str) -> str | None:
    try:
        row = await conn.fetchrow(
            "SELECT id FROM store WHERE name = $1 AND deleted_at IS NULL LIMIT 1",
            store_name,
        )
        return row["id"] if row else None
    except asyncpg.PostgresError as exc:
        print(f"ERROR: could not query OpenFGA's `store` table ({exc}).", file=sys.stderr)
        sys.exit(1)


async def show_all_stores(conn: asyncpg.Connection) -> None:
    rows = await conn.fetch(
        """
        SELECT store_id, version, model_id, model_file, created_at
        FROM openfga_model_versions
        WHERE is_active = TRUE
        ORDER BY store_id
        """
    )

    if not rows:
        print("No active models found. Run fga_init.py first.")
        return

    names = await get_store_names(conn, [row["store_id"] for row in rows])

    print(f"{'STORE NAME':<20} {'STORE ID':<30} {'VERSION':<10} {'MODEL ID':<30} MODEL FILE")
    print("-" * 130)
    for row in rows:
        store_name = names.get(row["store_id"], "(unknown)")
        print(
            f"{store_name:<20} {row['store_id']:<30} {row['version']:<10} "
            f"{row['model_id']:<30} {row['model_file']}"
        )


async def show_one_store(conn: asyncpg.Connection, store_id: str, history: bool) -> None:
    active_row = await conn.fetchrow(
        """
        SELECT version, model_id, model_file, created_at
        FROM openfga_model_versions
        WHERE store_id = $1 AND is_active = TRUE
        """,
        store_id,
    )

    if not active_row:
        all_versions = await conn.fetch(
            "SELECT version FROM openfga_model_versions WHERE store_id = $1 ORDER BY created_at",
            store_id,
        )
        if not all_versions:
            print(f"ERROR: no models found for store '{store_id}'. Check the store ID/name, or run fga_init.py first.", file=sys.stderr)
        else:
            versions = ", ".join(r["version"] for r in all_versions)
            print(
                f"ERROR: store '{store_id}' has model versions [{versions}] recorded, "
                f"but none is marked active. The tracking table may be in an inconsistent state.",
                file=sys.stderr,
            )
        sys.exit(1)

    names = await get_store_names(conn, [store_id])
    store_name = names.get(store_id, "(unknown)")

    print(f"Store name    : {store_name}")
    print(f"Store ID      : {store_id}")
    print(f"Active version: {active_row['version']}")
    print(f"Model ID      : {active_row['model_id']}")
    print(f"Model file    : {active_row['model_file']}")
    print(f"Deployed at   : {active_row['created_at']}")

    if history:
        rows = await conn.fetch(
            """
            SELECT version, model_id, model_file, is_active, created_at
            FROM openfga_model_versions
            WHERE store_id = $1
            ORDER BY created_at
            """,
            store_id,
        )
        print("\nFull history:")
        print(f"{'VERSION':<10} {'MODEL ID':<30} {'ACTIVE':<8} {'CREATED AT':<20} MODEL FILE")
        print("-" * 100)
        for row in rows:
            active_marker = "yes" if row["is_active"] else ""
            print(
                f"{row['version']:<10} {row['model_id']:<30} {active_marker:<8} "
                f"{str(row['created_at']):<20} {row['model_file']}"
            )


async def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    args = parse_args()

    if args.history and not args.store_id and not args.store_name:
        print("ERROR: --history requires --store-id or --store-name.", file=sys.stderr)
        sys.exit(1)

    dsn = build_postgres_dsn()
    conn = await asyncpg.connect(dsn=dsn)
    try:
        await conn.execute(DDL)

        store_id = args.store_id
        if not store_id and args.store_name:
            store_id = await resolve_store_id_by_name(conn, args.store_name)
            if not store_id:
                print(f"ERROR: no store found with name '{args.store_name}' in OpenFGA's store table.", file=sys.stderr)
                sys.exit(1)

        if store_id:
            await show_one_store(conn, store_id, args.history)
        else:
            await show_all_stores(conn)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())