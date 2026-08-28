"""
scripts/fga_init.py

First-time environment initialization for the OpenFGA authorization layer.

Responsibilities (per architecture plan section 9):
    1. Connect to OpenFGA.
    2. Create the Store if required.
    3. Write the initial authorization model.
    4. Receive the model ID.
    5. Record the model in PostgreSQL.
    6. Mark it as active.
    7. Store the active model ID in Redis.
    8. Set Redis TTL.

Usage:
    python scripts/fga_init.py --model openfga/models/v001.fga

Required environment variables:
    FGA_API_URL             e.g. http://localhost:8080
    POSTGRES_USER
    POSTGRES_PASSWORD
    POSTGRES_DB
    POSTGRES_HOST
    POSTGRES_PORT
    REDIS_HOST
    REDIS_PORT
    REDIS_DB
    FGA_MODEL_CACHE_TTL       seconds, defaults to 604800 (7 days)
    FGA_STORE_NAME            optional, defaults to "sastasundar"
    FGA_STORE_ID              optional. If set, reuse an existing store
                              instead of creating a new one.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import asyncpg
import redis.asyncio as aioredis
from dotenv import load_dotenv
from openfga_sdk import ClientConfiguration, OpenFgaClient
from openfga_sdk.client.models import ClientWriteRequest  # noqa: F401 (kept for future tuple bootstrap)
from openfga_sdk.sync import OpenFgaClient as OpenFgaClientSync  # not used, kept explicit for clarity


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
    parser = argparse.ArgumentParser(description="Initialize OpenFGA store + model + tracking state.")
    parser.add_argument(
        "--model",
        default=str(Path(__file__).resolve().parent.parent / "fga_example" / "versions" / "model.fga"),
        help="Path to the initial .fga model file (default: fga_example/versions/model.fga)",
    )
    parser.add_argument(
        "--version",
        default="001",
        help="Version label to record for this model (default: 001)",
    )
    parser.add_argument(
        "--git-commit",
        default=None,
        help="Git commit hash associated with this model file (optional)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Write a new model to OpenFGA even if this store/version was already initialized",
    )
    return parser.parse_args()


def parse_ttl_seconds(value: str) -> int:
    """
    Parses an integer number of seconds, allowing simple multiplication
    expressions like "7*24*60*60" (as written in the .env file) in addition
    to a plain integer like "604800".
    """
    value = value.strip()
    if "*" in value:
        result = 1
        for part in value.split("*"):
            result *= int(part.strip())
        return result
    return int(value)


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


def load_fga_model_from_dsl(model_path: Path) -> dict:
    """
    Reads a .fga (DSL) file and transforms it into the JSON authorization
    model OpenFGA's API expects. Shells out to the OpenFGA CLI (`fga model
    transform`), since the openfga-sdk package does not ship a DSL->JSON
    transformer itself. Requires the `fga` CLI to be installed and on PATH:
    https://github.com/openfga/cli
    """
    if model_path.suffix == ".json":
        return json.loads(model_path.read_text(encoding="utf-8"))

    import shutil
    import subprocess

    fga_cli = shutil.which("fga")
    if not fga_cli:
        print(
            "ERROR: the `fga` CLI was not found on PATH. Install it from "
            "https://github.com/openfga/cli and rerun, or pre-compile the "
            f"model manually with `fga model transform --file {model_path} "
            f"--output {model_path.with_suffix('.json')}` and pass the .json "
            "file via --model.",
            file=sys.stderr,
        )
        sys.exit(1)

    json_path = model_path.with_suffix(".json")
    result = subprocess.run(
        [fga_cli, "model", "transform", "--file", str(model_path), "--output-format", "json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"ERROR: `fga model transform` failed:\n{result.stderr}", file=sys.stderr)
        sys.exit(1)

    print(f"Transformed DSL -> JSON: {json_path}")
    json_path.write_text(result.stdout, encoding="utf-8")
    return json.loads(json_path.read_text(encoding="utf-8"))


async def get_or_create_store(client: OpenFgaClient, store_name: str, existing_store_id: str | None) -> str:
    if existing_store_id:
        print(f"Reusing existing OpenFGA store: {existing_store_id}")
        return existing_store_id

    print(f"Creating new OpenFGA store: {store_name}")
    response = await client.create_store(body={"name": store_name})
    store_id = response.id
    print(f"Created store: {store_id}")
    return store_id


async def write_model(client: OpenFgaClient, model_json: dict) -> str:
    response = await client.write_authorization_model(body=model_json)
    model_id = response.authorization_model_id
    print(f"Model written to OpenFGA. Model ID: {model_id}")
    return model_id


async def get_existing_model(dsn: str, store_id: str, version: str) -> str | None:
    conn = await asyncpg.connect(dsn=dsn)
    try:
        await conn.execute(DDL)
        row = await conn.fetchrow(
            "SELECT model_id FROM openfga_model_versions WHERE store_id = $1 AND version = $2",
            store_id,
            version,
        )
        return row["model_id"] if row else None
    finally:
        await conn.close()


async def record_model_in_postgres(
    dsn: str,
    store_id: str,
    version: str,
    model_id: str,
    model_file: str,
    git_commit: str | None,
) -> None:
    conn = await asyncpg.connect(dsn=dsn)
    try:
        async with conn.transaction():
            await conn.execute(DDL)

            # Deactivate any previously active model for this store (idempotency
            # safeguard in case fga_init.py is re-run against an existing store).
            await conn.execute(
                "UPDATE openfga_model_versions SET is_active = FALSE WHERE store_id = $1",
                store_id,
            )

            await conn.execute(
                """
                INSERT INTO openfga_model_versions
                    (store_id, version, model_id, model_file, git_commit, is_active)
                VALUES ($1, $2, $3, $4, $5, TRUE)
                ON CONFLICT (store_id, version)
                DO UPDATE SET
                    model_id = EXCLUDED.model_id,
                    model_file = EXCLUDED.model_file,
                    git_commit = EXCLUDED.git_commit,
                    is_active = TRUE
                """,
                store_id,
                version,
                model_id,
                model_file,
                git_commit,
            )
        print(f"Recorded model {model_id} (version {version}) as ACTIVE in PostgreSQL.")
    finally:
        await conn.close()


async def populate_redis(redis_url: str, store_id: str, model_id: str, ttl_seconds: int) -> None:
    client = aioredis.from_url(redis_url, decode_responses=True)
    try:
        key = f"fga:store:{store_id}:active_model"
        await client.set(key, model_id, ex=ttl_seconds)
        print(f"Redis cache populated: {key} -> {model_id} (TTL {ttl_seconds}s)")
    finally:
        await client.aclose()


async def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    args = parse_args()

    fga_api_url = load_env("FGA_API_URL", required=True)
    database_url = build_postgres_dsn()
    redis_url = build_redis_url()
    ttl_seconds = 604800  # parse_ttl_seconds(load_env("FGA_MODEL_CACHE_TTL", default="604800"))
    store_name = load_env("FGA_STORE_NAME", default="sastasundar")
    existing_store_id = os.environ.get("FGA_STORE_ID")  # optional, not required

    model_path = Path(args.model)
    if not model_path.exists():
        print(f"ERROR: model file not found: {model_path}", file=sys.stderr)
        print(f"  Resolved to : {model_path.resolve()}", file=sys.stderr)
        print(f"  Current dir : {Path.cwd()}", file=sys.stderr)
        sys.exit(1)

    model_json = load_fga_model_from_dsl(model_path)

    configuration = ClientConfiguration(api_url=fga_api_url)
    async with OpenFgaClient(configuration) as fga_client:
        store_id = await get_or_create_store(fga_client, store_name, existing_store_id)

        existing_model_id = None if args.force else await get_existing_model(database_url, store_id, args.version)

        if existing_model_id:
            print(
                f"Store {store_id} / version {args.version} already initialized "
                f"with model {existing_model_id}. Skipping OpenFGA write (use --force to override)."
            )
            model_id = existing_model_id
        else:
            # Point subsequent SDK calls (write_authorization_model) at this store.
            fga_client.set_store_id(store_id)
            model_id = await write_model(fga_client, model_json)

            await record_model_in_postgres(
                dsn=database_url,
                store_id=store_id,
                version=args.version,
                model_id=model_id,
                model_file=str(model_path),
                git_commit=args.git_commit,
            )

    await populate_redis(redis_url, store_id, model_id, ttl_seconds)

    print("\nInitialization complete.")
    print(f"  Store ID : {store_id}")
    print(f"  Model ID : {model_id}")
    print(f"  Version  : {args.version}")
    print("\nAdd this to your .env if FGA_STORE_ID is not already set:")
    print(f"  FGA_STORE_ID={store_id}")


if __name__ == "__main__":
    asyncio.run(main())