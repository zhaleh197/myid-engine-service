# MyID engine service (internal)

The verification engines (document OCR, selfie capture, face match,
anti-spoof, active liveness, document forensics) as an **internal,
stateless service** behind MyID's API. MyID is the only caller: it keeps
the cases, users, history and decisions; this service only computes.

- Design and contract: [specs/01-engine-service.md](specs/01-engine-service.md)
- The engines themselves live in the [`kyc`](https://github.com/zhaleh197/kyc)
  project and are installed from it as a pinned package. Nothing is copied
  here; an engine improvement reaches this service by moving the pin.

```
 phone / web ──► MyID API (public) ──► engine service (internal)
```

## Endpoints (`/internal/v1`, `Authorization: Bearer <service token>`)

| Method | Path | In | Out |
|---|---|---|---|
| POST | `/ocr` | card photo, `profile` | fields, values, card portrait |
| POST | `/forensics` | card photo, `profile` | editing signals |
| POST | `/selfie` | short video (+ optional still) | selfie + `selfie_token` |
| POST | `/face-match` | card portrait, selfie, `selfie_token` | similarity |
| POST | `/antispoof` | selfie, `selfie_token` | live score |
| POST | `/liveness/challenge` | `task_count` | tasks + `challenge_token` |
| POST | `/liveness` | video, selfie, `selfie_token`, `challenge_token` | tasks done, identity, spoof |
| GET | `/info` | – | versions, model hashes, thresholds |

`GET /health` and `GET /ready` need no token (for the platform's probes).

A verification in MyID, in order:

1. `/ocr` on the card photo → keep the values and `portrait_base64`.
2. `/liveness/challenge` → show the tasks in the app.
3. The app records the selfie clip and the liveness clip.
4. `/selfie` → keep `selfie_base64` and `selfie_token`.
5. `/face-match` (portrait vs selfie), `/antispoof` (selfie),
   `/liveness` (clip vs challenge, same selfie).
6. MyID combines the results into its verdict and stores them, with
   `/info`'s versions.

## Run locally

Next to a `kyc` checkout (`E:\1405\kyc`):

```
python -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
copy .env.example .env        # then set ENGINE_DEV=true, or real tokens and key
.venv\Scripts\uvicorn engine_service.app:app --port 8100
```

Tests (fake engines, no models needed): `.venv\Scripts\python -m pytest`.

## Deploy

`docker build --secret id=github_token,env=GITHUB_TOKEN -t myid-engine-service .`
then run it on the internal network only, with the models mounted at
`/models` and `ENGINE_SERVICE_TOKENS` / `ENGINE_SIGNING_KEY` as secrets. It
refuses to start without them. See spec §6 and §8.
