# BOSS Bot — DEPLOYMENT
**מדריך פריסה מעשי. עודכן: 26/08/2026**
פרטי הסביבה והדגלים נמצאים ב-`.env.example`; בדיקת schema ידנית מתועדת
ב-`tools/check_airtable_schema_runtime.py`.

---

## ארכיטקטורת הפריסה

```
GitHub (main)
    │
    ▼
Render (Backend — Python/Flask)        Vercel (Frontend — TMA)
https://my-bot-jqz2.onrender.com       https://[tma].vercel.app
    │
    ├── /telegram  ← Telegram webhook
    ├── /whatsapp  ← Twilio WhatsApp webhook
    ├── /voice     ← Twilio Voice webhook
    ├── /api/*     ← TMA API endpoints
    └── /health    ← בדיקת חיות (public endpoint, returns limited status)
```

---

## פריסה רגילה — Render

### 1. Push ל-main
```bash
git push origin main
```

### 2. אמת deploy בפועל
```bash
# בדוק commit hash ב-Render Dashboard → Events
# השווה ל:
git ls-remote origin main
# אם שונה — Render עדיין על commit ישן, המתן או trigger manual deploy
```

### 3. בדוק חיות
```bash
curl https://my-bot-jqz2.onrender.com/health
# צפוי: {"status": "ok"} — `/health` is intentionally limited; owner-authenticated detail is at `/api/owner/health`.
```

### 4. שלח בדיקת smoke מטלגרם
```
שלום          ← בדיקת router
דוח בוקר     ← בדיקת Airtable + Digest
```

---

## פריסה ראשונה / סביבה חדשה

```bash
# 1. Clone
git clone https://github.com/10026782/My-bot.git
cd My-bot

# 2. Dependencies
python3 -m pip install -r requirements.txt

# 3. ENV
cp .env.example .env
# מלא את הערכים הנדרשים לפי ההערות ב-.env.example

# 4. רישום Telegram Webhook — פעם אחת בלבד
SETUP_WEBHOOK=1 python3 app.py
# לאחר רישום, הסר SETUP_WEBHOOK מה-env

# 5. רישום Twilio Webhooks — ידני
# Render URL → Twilio Console:
# WhatsApp: https://my-bot-jqz2.onrender.com/whatsapp
# Voice:    https://my-bot-jqz2.onrender.com/voice/incoming
```

---

## Render — הגדרות נדרשות

| הגדרה | ערך |
|-------|-----|
| Build Command | `pip install -r requirements.txt` |
| Start Command | `gunicorn app:app` |
| Pre-Deploy Command | `python -m core.predeploy` — **confirmed wired**, verified live 2026-08-28 (see below) |
| Python Version | 3.11 (live: `3.11.0` exactly, via `PYTHON_VERSION` env var) |
| Auto-Deploy | **No** — corrected 2026-08-28; live Render config reports `autoDeploy: "no"`, not the "Yes" previously documented here. Deploys are manual/dashboard-triggered. |
| Health Check Path | **Not configured** — corrected 2026-08-28; live Render config reports `healthCheckPath: ""`, not `/health` as previously documented here. `/health` exists in `app.py` but Render is not currently polling it as a platform health check. |

**Pre-Deploy Command:** `core/predeploy.py` runs PostgreSQL migrations (`core/database_migrations.py::run_migrations()`, Phase 4B0.1A atomic coordination if `FEATURE_ATOMIC_CLAIMS=true`) and, only if those succeed, the Emergency Stop preflight (`core/emergency_stop_preflight.py`). Blocks deploy if either stage fails. Idempotent — safe to run repeatedly on each deploy. See `docs/PHASE_4B0_1C_STAGING_WIRING.md` for more details.

**Startup migrations (any plan, 12/12/2026):** Render's Pre-Deploy Command exists only on paid instance types. The same idempotent migrations also run from gunicorn's `on_starting` hook (`gunicorn.conf.py` → `core/database_migrations.py`), once in the master before the worker forks and before the port is bound, so the schema exists on the free plan too. Fail-open by default (CRITICAL log, the server still starts); `STARTUP_MIGRATIONS_STRICT=1` aborts the start instead, `STARTUP_MIGRATIONS=0` disables it. The Emergency Stop preflight runs only in the Pre-Deploy Command. While the Pre-Deploy Command is still wired, both run; that is a harmless re-run.

**Live verification (2026-08-28):** the three corrections above, plus `FEATURE_ATOMIC_CLAIMS=true` and `DATABASE_URL` both being set in production (PostgreSQL is **required** today, not staging-only), were confirmed via a read-only `GET /v1/services` / `GET /v1/services/{id}/env-vars` call against the Render API (service `srv-d80ehsf7f7vs73cq5rn0`, plan `starter`, region `virginia`). No Render configuration was changed to obtain this. Full detail: `docs/operations/ORACLE_MIGRATION_M0.md`.

For current environment checks, run `python3 scripts/render_env_verify.py --service-id <srv-id>`.
It prints only allowlisted feature-flag states and secret presence; never print raw
`/env-vars` API output.

**Environment Variables:** הוסף את המשתנים מ-`.env.example` ב-Render Dashboard → Environment. For atomic claims (staging only), also set:
```
FEATURE_ATOMIC_CLAIMS=true
DATABASE_URL=postgresql://...  # Or individual DATABASE_HOST, DATABASE_PORT, etc.
```

---

## Vercel (TMA Frontend)

```bash
# פריסה ידנית
cd tma-frontend/
vercel --prod

# או: Auto-deploy מ-GitHub (מומלץ)
# Vercel Dashboard → Git Integration → main branch
```

**Environment Variables ב-Vercel:**
```
VITE_API_URL=https://my-bot-jqz2.onrender.com
VITE_DEV_TELEGRAM_ID=7228089151  # local development only; do not use as production auth
```

---

## Feature Flags — מה פועל בפרודקשן

ברירת מחדל: **כבוי** לכולם, אלא אם צוין אחרת ב-`feature_flags.py`.
השתמש בשמות הדגלים המדויקים הבאים; אין שמות חלופיים לדגלי domain או lead:

> **תוקן 01/09/2026** (`BOSS_CURRENT_STATE.md` TR-23) — קריאה ישירה של Render env (read-only API, לא הסקה ממסמכים) מצאה ש-`LEAD_CAPTURE` בפועל **`false`** בפרודקשן, לא `true` כפי שתועד כאן קודם. הטבלה למטה משקפת את הערכים שאומתו בפועל ב-01/09/2026 — ייתכן שינו מאז; לפני הסתמכות, אמת מול Render Dashboard.

```bash
LEAD_CAPTURE=false              # WhatsApp lead capture — כבוי בפועל, בניגוד לתיעוד הקודם כאן
LEAD_SCORING=true                # מוגדר true, אך אינרטי כל עוד LEAD_CAPTURE=false (השער המוקדם ב-lead_capture.py חוסם לפני שמגיעים לניקוד)
LEAD_MEMORY=true                 # מוגדר true, אינרטי מאותה סיבה
FEATURE_ACTION_GATEWAY=true
FEATURE_DECISION_HUB=true
FEATURE_MEDIA_UPLOAD=true
FEATURE_VOICE_NOTES=true
FEATURE_MARKETING_BRIDGE=true
FEATURE_SINGLE_SPEAKER_APPROVAL_UX=true
FEATURE_DETERMINISTIC_APPROVAL_COST_CUTS=true
```

**לא להדליק בלי בדיקה מפורשת (מצב מאומת 01/09/2026):**
```bash
FOLLOWUP_AUTOMATION=false        # לא מופיע ב-env — כבוי כברירת מחדל
WHATSAPP_CANONICAL_LEAD_WRITE=   # לא מוגדר — כבוי; חסום גם ע"י OWNER_USER_ID_MAPPINGS ריק (ר' TR-22)
VOICE_CANONICAL_LEAD_WRITE=      # לא מוגדר — כבוי; חסום גם ע"י OWNER_USER_ID_MAPPINGS ריק וגם VOICE_IVR כבוי
VOICE_IVR=                       # לא מוגדר — כבוי
```

---

## בדיקת בריאות מלאה לאחר פריסה

```bash
# 1. HTTP health
curl https://my-bot-jqz2.onrender.com/health

# 2. Python syntax and on-demand Airtable schema diagnostic
python3 -m py_compile app.py
python3 tools/check_airtable_schema_runtime.py --dry-run

# 3. Airtable connectivity (מטלגרם)
# שלח: "בדיקת מערכת"

# 4. Cost Watchdog
# בדוק AI_Usage_Daily ב-Airtable — שורה של היום קיימת
```

---

## Rollback

```bash
# זיהוי commit תקין אחרון
git log --oneline -10

# Revert
git revert HEAD
git push origin main

# או: Render Dashboard → Events → בחר deploy קודם → "Redeploy"
```

---

## בעיות ידועות בפריסה

| בעיה | סיבה | פתרון |
|------|------|--------|
| Render על commit ישן | `git log origin/main` מהקאש המקומי | השווה ל-`git ls-remote origin main` |
| 403 מ-Airtable | Base ID שגוי או שם טבלה לא מדויק | בדוק `AIRTABLE_BASE_ID` ושמות טבלאות עם עברית מלאה |
| Webhook לא מגיע | Twilio URL לא מעודכן | עדכן ב-Twilio Console ידנית |
| TMA לא טוען | CORS או VITE_API_URL שגוי | בדוק `VITE_API_URL` ב-Vercel ואת `TMA_ALLOWED_ORIGINS` ב-Render env |
