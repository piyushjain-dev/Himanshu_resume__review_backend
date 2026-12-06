# Resume Review Portal: backend

Python 3.13 + FastAPI API for the Resume Review & Community Portal.

- Form submissions go to a **Google Sheet**, in three tabs: `candidates`, `reviewers` and `meetings`.
- Resumes (PDF or DOCX) go to a **Google Drive folder**, and the sheet row links to the file.
- Calls are booked through the **Calendly API**.

This is the only part that holds secrets. The frontend only knows this API's URL.

## Run locally

```bash
uv sync
cp .env.example .env              # fill in the values
uv run uvicorn src.main:app --reload --port 8787   # API docs at /api/docs
uv run pytest                     # tests (no real Google or Calendly needed)
```

## Google Sheet setup (once)

The backend never signs in to Google itself. It calls a small Google Apps Script web app ([apps_script/Code.gs](apps_script/Code.gs)). The script runs as the sheet's owner and writes the row and the resume file.

1. Create a Google Sheet. Open **Extensions → Apps Script**, replace the code with `apps_script/Code.gs`, and save.
2. Generate a secret with `openssl rand -hex 24`. Put it in `SECRET` at the top of the script.
3. If needed, change `FOLDER_ID` (the resume folder) in the script.
4. Select `setup` and press **Run**, then allow access. This creates the three tabs and checks the Drive folder.
5. **Deploy → New deployment → Web app**, with Execute as: **Me** and Who has access: **Anyone**. Copy the URL that ends in `/exec`.
6. In `.env`, set `SHEETS_WEBHOOK_URL` to that URL and `SHEETS_WEBHOOK_SECRET` to the same secret.

After changing the script, use **Deploy → Manage deployments → Edit → New version**. This keeps the same URL.

## Deploy (GCP VM)

The backend runs on a VM. It is served at `127.0.0.1:8787` by the systemd service `rrp`, behind Caddy for HTTPS.
Every variable from `.env.example` goes in `~/backend/.env` on the VM. Set `ALLOWED_ORIGINS` to the frontend URL and `TRUST_PROXY_HEADERS=true`.

To update the VM after a push:

```bash
cd ~/backend && git pull && uv sync --no-dev && sudo systemctl restart rrp
```

## API

| Method & path | Purpose |
|---|---|
| `GET /api/health` | Health check |
| `GET /api/public-config` | WhatsApp / Instagram links and the form options |
| `POST /api/resumes` | Save a resume in Drive as soon as it's picked; returns a token for the form (rate-limited) |
| `POST /api/candidates` | Candidate form + resume (rate-limited) |
| `POST /api/reviewers` | Reviewer form + resume (rate-limited) |
| `GET /api/slots/month?month=YYYY-MM` | Open and taken times for one month |
| `POST /api/meetings/book` | Book a time through the Calendly API (rate-limited) |
| `POST /api/meetings/confirm` | Record a booking made in the fallback Calendly form |

Every booking made from the site adds a row to the `meetings` tab. Cancellations and reschedules are not copied to the sheet: Calendly stays the source of truth for those.
