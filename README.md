# Resume Review Portal: backend

Python 3.13 + FastAPI API for the Resume Review & Community Portal. It stores form submissions and resumes in Supabase and books 15-minute calls through the Calendly API. This is the only part that holds secrets; the frontend only knows this API's URL.

## Run locally

```bash
uv sync
cp .env.example .env              # fill in the values
uv run uvicorn src.main:app --reload --port 8787   # API docs at /api/docs
uv run pytest                     # tests (no real Supabase or Calendly needed)
```

## Deploy

Start command: `uvicorn src.main:app --host 0.0.0.0 --port $PORT`.
Set every variable from `.env.example` in the host's environment settings, with `ALLOWED_ORIGINS` set to the frontend URL (for example the Vercel URL). Never commit `.env`.

## API

| Method & path | Purpose |
|---|---|
| `GET /api/health` | Health check |
| `GET /api/public-config` | WhatsApp / Instagram links and the form options |
| `POST /api/candidates` | Candidate form + PDF (rate-limited) |
| `POST /api/reviewers` | Reviewer form + PDF (rate-limited) |
| `GET /api/slots/month?month=YYYY-MM` | Open and taken times for one month |
| `POST /api/meetings/book` | Book a time through the Calendly API (rate-limited) |
| `POST /api/meetings/confirm` | Record a booking made in the fallback Calendly form |

Every 2 minutes the backend copies bookings, cancellations and reschedules from Calendly into the `meetings` table.

## Database changes

SQL migrations live in `migrations/`. Apply pending ones with `uv run python -m scripts.migrate` (needs `SUPABASE_DB_URL` in `.env`; `--status` lists them).
