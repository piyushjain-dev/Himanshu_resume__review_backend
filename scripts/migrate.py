"""Apply SQL migrations from migrations/ in filename order, once each.

    uv run python -m scripts.migrate            # apply pending migrations
    uv run python -m scripts.migrate --status   # list applied / pending

Needs SUPABASE_DB_URL in backend/.env. Each migration runs in its own transaction and is
recorded in public.schema_migrations, so re-running is safe.
"""

import os
import sys
from pathlib import Path

import psycopg

from src.config import BACKEND_DIR

MIGRATIONS_DIR = BACKEND_DIR / "migrations"


def db_url() -> str:
    url = os.environ.get("SUPABASE_DB_URL")
    if not url:
        for line in (BACKEND_DIR / ".env").read_text().splitlines():
            if line.startswith("SUPABASE_DB_URL="):
                url = line.split("=", 1)[1].strip()
    if not url:
        sys.exit("SUPABASE_DB_URL is not set in backend/.env")
    return url


def main() -> int:
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    with psycopg.connect(db_url(), connect_timeout=15, autocommit=True) as conn:
        conn.execute(
            "create table if not exists public.schema_migrations "
            "(version text primary key, applied_at timestamptz not null default now())"
        )
        conn.execute("alter table public.schema_migrations enable row level security")
        conn.execute("revoke all on public.schema_migrations from anon, authenticated")
        applied = {r[0] for r in conn.execute("select version from public.schema_migrations")}

        if "--status" in sys.argv:
            for f in files:
                print(f"{'applied' if f.name in applied else 'PENDING':8} {f.name}")
            return 0

        pending = [f for f in files if f.name not in applied]
        if not pending:
            print("Database is up to date.")
        for f in pending:
            print(f"Applying {f.name} ...", end=" ", flush=True)
            with conn.transaction():
                conn.execute(Path(f).read_text())
                conn.execute("insert into public.schema_migrations (version) values (%s)", (f.name,))
            print("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
