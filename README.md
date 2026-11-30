# SahiLabel – product label checker for small sellers and shoppers

Techfest IIT Bombay · Campus to Cloud Hackathon (AWS) · Team Runtime_Terrors

Take a photo of a packaged product's label and get a plain answer, in your own language, that you can also listen to:
**Looks good / Needs fixing / Please check / Retake photo / No label found**, with what is missing and how to fix it.
Checks Indian Legal Metrology (Packaged Commodities) rules, plus a first-pass FSSAI module for food.

**Live app:** https://main.d1ahcw4u7odbcm.amplifyapp.com/

## Idea
The AI only *reads* the label. Plain Python rules *decide*. The same label always gets the same verdict and every finding points to a rule.
No photo is stored; only the verdict (no label text) is kept for 30 days.

## Architecture
Amplify Hosting (installable web app) → API Gateway (HTTP API) → Lambda → Amazon Bedrock (vision models) → rule engine → Amazon Translate / Bedrock (23 languages) → Amazon Polly (voice) → DynamoDB (verdict only, 30-day TTL).
See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Repo layout
| Path | What it is |
|---|---|
| `backend/` | Lambda code: `lambda_function.py` (routes), `checker.py` (rule engine), `ocr_extract.py` (browser-OCR fallback parser), `rules.json` (the rules, v0.4.0), `translator.py`, `speech.py`, `languages.json` |
| `frontend/` | Installable web app: `index.html`, `app.js`, `styles.css`, `i18n.json`, `languages.json`, `config.js`, `manifest.webmanifest`, `sw.js`, `voices.html`, `icons/` |
| `docs/` | `ARCHITECTURE.md`, `DEPLOY.md` (original deploy guide) |

## Deploy (short)
1. Zip the contents of `backend/` (so `lambda_function.py` is at the top level) and upload to a Python Lambda. Set env vars `MODEL_ID` (Bedrock model / inference profile), optionally `MODEL_ID_FINE`, and `ALLOWED_ORIGIN` (your app URL).
2. Put an HTTP API in front of the Lambda and set its URL as `API_URL` in `frontend/config.js`.
3. Zip the contents of `frontend/` and deploy it on AWS Amplify Hosting.

No secrets are stored in this repository.

## Limits
A quick helper, not legal advice. Legal Metrology rules checked as of 21 September 2026. FSSAI items are a first pass and exemptions are shown as "please check", never as failures.
