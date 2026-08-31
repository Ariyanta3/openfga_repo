"""
scripts/fga_rollback.py

Rolls back (or forward) which OpenFGA model version is marked active for a
store. Models are immutable in OpenFGA, so "rollback" never deletes or
rewrites anything in OpenFGA itself — it only repoints the "active" flag in
our Postgres tracking table and refreshes the Redis cache to match.

IMPORTANT: this only rolls back the MODEL. Relationship tuples written
while a newer model was active are NOT rolled back. If the version you're
rolling back from added new tuples, those tuples remain in OpenFGA.

Usage:
    python fga_rollback.py                        # roll back one step, store from FGA_STORE_ID env
    python fga_rollback.py --version 003           # roll back to a specific version
    python fga_rollback.py --store-id X            # explicit store instead of env var
    python fga_rollback.py --store-id X --version 003
    python fga_rollback.py --yes                   # skip the y/n confirmation prompt

Required environment variables:
    POSTGRES_USER
    POSTGRES_PASSWORD
    POSTGRES_DB
    POSTGRES_HOST
    POSTGRES_PORT
    REDIS_HOST
    REDIS_PORT
    REDIS_DB
    FGA_STORE_ID   optional if --store-id is passed explicitly
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

import asyncpg
import redis.asyncio as aioredis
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

TTL_SECONDS = 604800  # 7 days, matches fga_init.py


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Roll back (or forward) the active OpenFGA model version for a store.",
        epilog="""\
Examples:
  Roll back one step, store from FGA_STORE_ID in .env:
    python fga_rollback.py

  Roll back to a specific version:
    python fga_rollback.py --version 003

  Roll back a specific store explicitly:
    python fga_rollback.py --store-id 01M13TT3PHN23A4BTXCNSGTSF4 --version 002

  Skip the confirmation prompt (for scripts/CI):
    python fga_rollback.py --version 003 --yes

Parameters:
  --store-id  Optional. OpenFGA store ID. Falls back to FGA_STORE_ID in
              .env if omitted.
  --version   Optional. Version to roll back to. If omitted, rolls back
              one step from whatever is currently active.
  --yes       Optional flag. Skips the y/n confirmation prompt.
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--store-id", default=None, help="OpenFGA store ID. Falls back to FGA_STORE_ID env var.")
    parser.add_argument("--version", default=None, help="Version to roll back to. Default: one step back.")
    parser.add_argument("--yes", action="store_true", help="Skip the y/n confirmation prompt.")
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


def build_redis_url() -> str:
    host = load_env("REDIS_HOST", required=True)
    port = load_env("REDIS_PORT", default="6379")
    db = load_env("REDIS_DB", default="0")
    return f"redis://{host}:{port}/{db}"


async def get_active_row(conn: asyncpg.Connection, store_id: str) -> asyncpg.Record | None:
    return await conn.fetchrow(
        """
        SELECT version, model_id, model_file, created_at
        FROM openfga_model_versions
        WHERE store_id = $1 AND is_active = TRUE
        """,
        store_id,
    )


async def get_all_versions(conn: asyncpg.Connection, store_id: str) -> list[asyncpg.Record]:
    return await conn.fetch(
        """
        SELECT version, model_id, model_file, created_at
        FROM openfga_model_versions
        WHERE store_id = $1
        ORDER BY created_at
        """,
        store_id,
    )


async def get_version_row(conn: asyncpg.Connection, store_id: str, version: str) -> asyncpg.Record | None:
    return await conn.fetchrow(
        """
        SELECT version, model_id, model_file, created_at
        FROM openfga_model_versions
        WHERE store_id = $1 AND version = $2
        """,
        store_id,
        version,
    )


async def set_active_version(conn: asyncpg.Connection, store_id: str, version: str) -> None:
    async with conn.transaction():
        await conn.execute(
            "UPDATE openfga_model_versions SET is_active = FALSE WHERE store_id = $1",
            store_id,
        )
        await conn.execute(
            "UPDATE openfga_model_versions SET is_active = TRUE WHERE store_id = $1 AND version = $2",
            store_id,
            version,
        )


async def update_redis(redis_url: str, store_id: str, model_id: str) -> bool:
    """Returns True on success, False if the Redis write failed (non-fatal)."""
    client = aioredis.from_url(redis_url, decode_responses=True)
    try:
        key = f"fga:store:{store_id}:active_model"
        await client.set(key, model_id, ex=TTL_SECONDS)
        print(f"Redis cache updated: {key} -> {model_id} (TTL {TTL_SECONDS}s)")
        return True
    except Exception as exc:  # noqa: BLE001 - deliberately broad, this path is a warning not a crash
        print(
            f"WARNING: Postgres was updated, but the Redis cache update failed ({exc}). "
            "Reads will fall back to Postgres until this is fixed — just slower.",
            file=sys.stderr,
        )
        return False
    finally:
        await client.aclose()


def confirm(prompt: str) -> bool:
    answer = input(f"{prompt} [y/N]: ").strip().lower()
    return answer in ("y", "yes")


async def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    args = parse_args()

    store_id = args.store_id or os.environ.get("FGA_STORE_ID")
    if not store_id:
        print("ERROR: no store specified. Pass --store-id or set FGA_STORE_ID in .env.", file=sys.stderr)
        sys.exit(1)

    database_url = build_postgres_dsn()
    redis_url = build_redis_url()

    conn = await asyncpg.connect(dsn=database_url)
    try:
        await conn.execute(DDL)

        current = await get_active_row(conn, store_id)
        if not current:
            all_versions = await get_all_versions(conn, store_id)
            if not all_versions:
                print(f"ERROR: no models found for store '{store_id}'. Run fga_init.py first.", file=sys.stderr)
            else:
                print(
                    f"ERROR: store '{store_id}' has model versions recorded, but none is "
                    f"marked active. The tracking table may be in an inconsistent state.",
                    file=sys.stderr,
                )
            sys.exit(1)

        # Determine the target row.
        if args.version:
            target = await get_version_row(conn, store_id, args.version)
            if not target:
                all_versions = await get_all_versions(conn, store_id)
                available = ", ".join(r["version"] for r in all_versions)
                print(
                    f"ERROR: version '{args.version}' not found for store '{store_id}'. "
                    f"Available versions: {available}",
                    file=sys.stderr,
                )
                sys.exit(1)

            if target["version"] == current["version"]:
                print(
                    f"Version {target['version']} is already active. Nothing to roll back — "
                    f"just refreshing the Redis cache in case it went stale."
                )
                await update_redis(redis_url, store_id, target["model_id"])
                return

            is_forward = target["created_at"] > current["created_at"]
            if is_forward:
                print(
                    f"NOTE: target version {target['version']} is NEWER than current version "
                    f"{current['version']} (by deployment time). This is a roll-FORWARD, not a rollback."
                )
        else:
            all_versions = await get_all_versions(conn, store_id)
            older = [r for r in all_versions if r["created_at"] < current["created_at"]]
            if not older:
                print(
                    f"ERROR: already at the oldest recorded version ({current['version']}) "
                    f"for store '{store_id}'. Nothing to roll back to.",
                    file=sys.stderr,
                )
                sys.exit(1)
            target = older[-1]  # the one immediately before current

        # Confirmation.
        print(f"\nStore       : {store_id}")
        print(f"Current     : version {current['version']} (model {current['model_id']})")
        print(f"Rolling to  : version {target['version']} (model {target['model_id']})")
        print(
            "\nNote: this only repoints which model is active. Relationship tuples are "
            "NOT rolled back — if the current version added new tuples, they will remain "
            "in OpenFGA after this rollback."
        )

        if not args.yes:
            if not confirm("\nProceed?"):
                print("Aborted. No changes made.")
                return

        await set_active_version(conn, store_id, target["version"])
        print(f"\nPostgres updated: version {target['version']} is now ACTIVE for store '{store_id}'.")

        await update_redis(redis_url, store_id, target["model_id"])

        print("\nRollback complete.")
        print(f"  Store ID : {store_id}")
        print(f"  Version  : {target['version']}")
        print(f"  Model ID : {target['model_id']}")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())