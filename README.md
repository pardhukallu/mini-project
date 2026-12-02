# ShadowWatch — Personal Data Exposure Monitor

ShadowWatch is a self-hosted privacy auditing app. It combines account authentication, email breach lookups, public username checks, DNS email-authentication checks, a Chrome extension permission inventory, evidence-based scoring, remediation guidance, and JSON audit exports.

## What is real vs. demo data?

- **Email breaches:** Email lookups use the XposedOrNot free community API. No API key is required. The free endpoint is limited to 25 checks/hour and 100/day per IP; rate limits and upstream failures are reported as errors, never as clean results.
- **Email existence:** Before a breach lookup, the backend verifies that the mailbox exists. It first probes the recipient's mail server directly over SMTP (free, no message sent). If outbound port 25 is blocked — common on Render, Vercel and most cloud hosts — it falls back to a hosted live-SMTP probe (MailTester Ninja free tier: 10 checks/day per IP). A confirmed-invalid address is rejected with HTTP 422 and the breach lookup never runs. If neither probe can decide, the scan proceeds but is marked inconclusive rather than clean.
- **Username OSINT:** Checks public profiles through each platform's official API where one exists (GitHub, Hacker News, Dev.to, Medium, Keybase, GitLab, Twitter/X) and through public profile pages elsewhere. Reddit, Instagram and LinkedIn block automated checks from server networks; those rows are reported as unverifiable with a direct link so you can confirm manually.
- **Domain audit:** Resolves public DNS TXT/MX records for SPF, DMARC, DKIM (common selectors), and MX; probes SMTP STARTTLS on up to two MX hosts. An unreachable MX host is reported as unverified, not automatically called insecure. DKIM absence across common selectors is not proof that no DKIM selector exists.
- **Browser extension:** Reads enabled installed extension metadata and declared permissions locally. It does not inspect browsing history, page content, cookies, keystrokes, or live activity. It syncs only after the user supplies an access token.
- **AI advice:** Gemini 3.8 Flash through Google's Interactions API is optional. Structured JSON output is validated against a strict Pydantic schema. Without a key or if generation/validation fails, deterministic recommendations are generated from stored scan evidence.
- **Privacy score:** A transparent heuristic based on the latest scan for each target. It is an educational indicator, not a certified security rating.

## Requirements

- Python 3.11+
- Node.js 20.19+ or 22.12+
- npm
- Optional: PostgreSQL and a Gemini API key (XposedOrNot email breach checks need no key)

## Run locally (Windows PowerShell)

### 1. Backend

```powershell
cd backend
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python run.py
```

The API runs at `http://127.0.0.1:8000`; interactive docs: `http://127.0.0.1:8000/docs`.

SQLite is the default and creates `backend/shadowwatch.db`. For PostgreSQL, set `DATABASE_URL` in `.env` to `postgresql+asyncpg://user:password@localhost:5432/shadowwatch`.

### 2. Frontend (new terminal)

```powershell
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`. Vite proxies `/api` to the backend.

### 3. Optional API keys

Edit `backend/.env`:

```env
GEMINI_API_KEY=your_google_gemini_api_key
```

Breach lookups cannot tell whether a mailbox actually exists. By default (`EMAIL_VERIFICATION_PROVIDER=auto`) the backend probes the recipient's mail server directly with SMTP (no API key, no email sent). When outbound port 25 is blocked — as on Render, Vercel and most cloud hosts — it automatically falls back to a hosted live-SMTP probe. A mailbox the server explicitly rejects (for example a random `@gmail.com` address) is blocked before the breach lookup runs.

The hosted fallback uses MailTester Ninja's free key (`EMAIL_VERIFICATION_MAILTESTER_KEY=free`), which allows 10 checks/day per IP, one every 30 seconds. Set `EMAIL_VERIFICATION_FALLBACK_ENABLED=false` to disable it. For higher volume, configure a paid provider instead:

```env
EMAIL_VERIFICATION_PROVIDER=abstract   # abstract, hunter, or zerobounce
EMAIL_VERIFICATION_API_KEY=your_provider_api_key
```

When verification cannot complete (blocked port, catch-all server, rate limit, timeout), the app still performs the breach lookup but marks the result as inconclusive rather than clean. Restart the backend after changing environment values. Never commit `.env` or share API keys.

## Chrome extension

1. Start the backend and sign into ShadowWatch.
2. Open `chrome://extensions` and enable **Developer mode**.
3. Click **Load unpacked** and select the `extension/` folder.
4. Open the ShadowWatch extension popup, enter the local backend URL and a ShadowWatch access token, then run the audit.
5. Review the Browser Permissions section in the app.

The extension uses `management` permission to enumerate extension metadata. Only install it from source you trust. Its token is stored in extension local storage for convenience; remove it on shared machines.

## Tests

```powershell
cd backend
python -m pytest -q
```

## API overview

- `POST /api/v1/auth/register`, `/login`, `/refresh`, `/logout`
- `POST /api/v1/scans/email-breach`
- `POST /api/v1/footprint/username-scan`
- `POST /api/v1/footprint/domain-audit`
- `POST /api/v1/permissions/report`
- `GET /api/v1/intelligence/score`
- `GET /api/v1/intelligence/recommendations`
- `GET /api/v1/reports/export`
- `GET /api/v1/dashboard/overview`

## Security notes before deployment

Change `SECRET_KEY` to a long random value, use HTTPS, configure exact CORS origins, keep API keys server-side, use PostgreSQL with backups, and review token storage/rotation policy before exposing the service publicly. The local development setup is not a production deployment template.


### Removed module

Password exposure checking has been removed from the user interface, API, scoring model, and scan history. Existing historical `password_check` records, if present in an older database, are ignored by dashboard scoring and hidden from scan history; they are not deleted automatically.
