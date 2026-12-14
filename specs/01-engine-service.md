# 01 — Engine service (internal)

Status: **in progress** (2026-12-09). Up-front spec; first implementation in
`engine_service/`.

## 1. Purpose

The verification engines built in the `kyc` project (OCR, face capture,
face match, anti-spoof, liveness, forensics) become the **internal
processing layer of MyID**. MyID's own API stays the only entry point for
clients; it validates requests, keeps the cases, the user history and the
panel data, and calls this service over the internal network for each
check. This service never talks to an end user and is never reachable from
outside.

```
 phone / web ──► MyID API (public) ──► engine service (internal, this repo)
                  │ cases, users, history,          │ OCR, selfie, face match,
                  │ policy, storage, LLM layer      │ anti-spoof, liveness, forensics
                  ▼                                  ▼
              MyID database                      nothing stored
```

The `kyc` project keeps living as it is (public demo API, pages, Swagger).
Both use the **same engine code**: this service installs `kyc` as a pinned
package and adds only the internal layer. No engine code is copied here.

## 2. Goals / non-goals

Goals:
- Engines reachable only by MyID's backend, authenticated per caller.
- **Stateless**: every request carries what it needs; nothing about a person
  is kept after the response (no files, no sessions, no database). Any
  replica can answer any request, so scaling is adding replicas.
- One stable, versioned internal contract, so MyID does not depend on how an
  engine works inside, and an engine can be replaced without changing
  MyID's public API.
- Every answer says which engine version, model and thresholds produced it,
  so MyID can store an auditable record.

Non-goals:
- Cases, verdicts, policy, users, tenants, history, archive: MyID's.
- The final decision. The engines return per-check decisions
  (`pass`/`review`/`fail`) and scores; MyID combines them (the `kyc`
  orchestrator policy, 07, is a reference for that, not a dependency).
- The planned LLM layer. It belongs in MyID (or as another internal
  service next to this one), see §9.
- Live per-frame guidance. Done on the device (§5.1).

## 3. Interface

Prefix `/internal/v1`. Images and videos are `multipart/form-data` files;
everything else is form fields. Every response is the `kyc` envelope:

```json
{"module": "liveness", "version": "0.1.0", "decision": "pass", "score": 1.0,
 "reasons": [{"code": "...", "severity": "error|warn|info", "message_en": "...", "message_fa": "...", "field": null}],
 "data": {...}, "elapsed_ms": 3120.4}
```

| Method | Path | Input | Output `data` |
|---|---|---|---|
| POST | `/ocr` | `file` (card photo), `profile`, `return_portrait`=true, `return_card`=false | fields, values, derived, quality, `portrait_base64` |
| POST | `/forensics` | `file`, `profile` | per-field editing signals (503 when not calibrated) |
| POST | `/selfie` | `video`, optional `still` | the chosen selfie: `selfie_base64`, `selfie_token`, box, landmarks, metrics |
| POST | `/face-match` | `reference` (card portrait or card photo), `selfie`, `selfie_token` | similarity, thresholds, reference face |
| POST | `/antispoof` | `selfie`, `selfie_token` | live score per model |
| POST | `/liveness/challenge` | optional `task_count` | `challenge_token`, `tasks` with Persian/English instructions, `expires_in_s` |
| POST | `/liveness` | `video`, `selfie`, `selfie_token`, `challenge_token` | tasks done, identity similarity, video anti-spoof scores |
| GET | `/info` | – | service, `kyc` package and module versions, model files with SHA-256, thresholds |

Unauthenticated, for the platform only: `GET /health` (process up),
`GET /ready` (models present and loadable).

Errors: `{"error": code, "message": ..., "details": {...}}` with the `kyc`
codes and HTTP statuses (400 `invalid_input`, 422 `image_quality`, 503
`model_not_available`, ...) plus:

| Status | `error` | When |
|---|---|---|
| 401 | `unauthorized` | missing or unknown service token |
| 413 | `payload_too_large` | file over its limit |
| 422 | `selfie_token_invalid` | token forged, expired, or not for this selfie |
| 422 | `challenge_token_invalid` | token forged or expired |
| 422 | `video_unreadable` | not a video OpenCV can decode, or no frames |
| 422 | `video_too_long` | longer than `ENGINE_MAX_VIDEO_SECONDS` |

## 4. The selfie token (why the engines can be stateless and still safe)

In `kyc` the server, not the client, picks the selfie and keeps it; later
checks get a `capture_id` and look the image up, so nobody can swap in a
different photo after the quality checks (02 §2). Here nothing is kept, so
the proof travels with the image instead:

`/selfie` returns the chosen JPEG plus `selfie_token` =
`base64url(payload) "." base64url(HMAC-SHA256(key, payload))`, where the
payload holds the JPEG's SHA-256, the face box, the 5 landmarks, the quality
metrics and the issue time. `/face-match`, `/antispoof` and `/liveness`
accept a selfie only with a valid token for exactly those bytes, not older
than `ENGINE_SELFIE_TOKEN_TTL_S` (default 1 h). The face box and landmarks
come from the token, so they are the ones the quality checks saw.

MyID stores the selfie and its token with the case and sends both back. A
selfie that did not pass `/selfie` (or was edited since) is refused.

The signing key (`ENGINE_SIGNING_KEY`) is separate from the service tokens
and never leaves the engine service. Rotating it invalidates tokens in
flight (cases in progress retake the selfie); a previous key can be listed
in `ENGINE_SIGNING_KEYS_PREVIOUS` to verify, never to sign, during rotation.

## 5. Video instead of a frame stream

### 5.1 Why

In `kyc` the camera streams frames to the server during capture and
liveness, and the server answers each frame with a hint. Session state lives
in one process, so a deployment needs sticky routing or a shared store, and
every frame crosses MyID and the internal network.

Here the device records a short video and uploads it once to MyID, which
passes it on. The engines are stateless and a replica processes the whole
clip. Live hints ("come closer", "turn left") are shown by the app on the
device, from its own light face detection; the server's checks on the
video stay the authority.

### 5.2 Selfie (`/selfie`)

`video` (≤ `ENGINE_MAX_VIDEO_BYTES`, default 25 MB; ≤
`ENGINE_MAX_VIDEO_SECONDS`, default 20 s), optionally `still` (a photo from
the same camera right after the clip, recommended: higher resolution than a
video frame).

The clip is sampled at `ENGINE_SELFIE_SAMPLE_FPS` (default 4) and run
through the `kyc` face-capture session exactly as a frame stream: the same
quality checks, the same streak of good frames. When the stream qualifies,
`still` (or, without one, the next sampled frame) is submitted as the still
and must match the stream's face (`still_face_mismatch`) and not be blurrier
(`face_blurry`). No qualifying stream → `fail` with the most frequent
hints, so MyID can tell the person what to fix.

**Which checks apply is MyID's choice.** Each selfie check group of 02
(`single_person`, `distance`, `lighting`, `even_lighting`, `sharpness`,
`head_pose`, `eyes_open`, `mouth_closed`, `gaze`, `no_cover`, `background`)
is a form field `check_<group>` = `block` (must pass), `info` (reported in
`reasons` only) or `off` (skipped); empty means the deployment's default
(`KYC_FACE_QUALITY_CHECK_MODES`). In `kyc` only a debug or demo deployment
lets a request relax a check, because the request comes from the end user's
device; here it comes from MyID's backend, where the policy lives. The
answer's `data.check_modes` records what the selfie was judged by.
`ENGINE_CHECK_OVERRIDES=false` locks a deployment to its defaults (403
`checks_locked` when a request differs). A face must always be found, and
the still must always show the same person as the clip.

### 5.3 Liveness (`/liveness/challenge`, `/liveness`)

1. MyID asks for a challenge **before** the recording. The engine picks the
   tasks at random from the pool (`task_count`, default the `kyc` setting,
   3) and returns them with a signed `challenge_token` (tasks, nonce,
   expiry `ENGINE_CHALLENGE_TTL_S`, default 300 s).
2. The app shows the tasks one after another while recording.
3. MyID sends the video, the selfie (+ token) and the challenge token.
4. The engine runs the `kyc` liveness session on the clip at
   `ENGINE_LIVENESS_SAMPLE_FPS` (default 5) **with the video's own
   timestamps**, so the time limits measure the person, not the processing
   speed. Tasks in the challenge's order; identity against the selfie and
   anti-spoof on frames as in 05.
5. A clip that ends before every task is done → `fail`, `video_ended`.

The engine cannot remember challenges, so **MyID must use a challenge
once** (mark it used in the case). The token's expiry bounds the damage if
it does not.

### 5.4 Video format

Whatever OpenCV's bundled FFmpeg reads: MP4 (H.264) and WebM (VP8/VP9) from
browsers' `MediaRecorder` and phone cameras. Rotation metadata is applied.
The front camera's video must **not be mirrored** (05's left/right). The
clip is written to a private temporary file only because OpenCV reads from
a path, and deleted before the response, also on errors.

Timestamps: the container's frame times; if they are missing or not
increasing (some WebM files), frame index / FPS; if FPS is missing,
30.

### 5.5 Live camera sessions (the web SDK)

Status: added 2026-12-14, when MyID chose to keep its live, guided capture
on the web. The video endpoints above stay for clients that record.

The browser runs the web SDK (`sdk/web/myid-kyc.js`): it opens the camera,
streams frames to **MyID's** API and shows the hints and tasks MyID passes
back. MyID forwards each call to the engine (`docs/MYID_INTEGRATION.md`):

| Method | Path | |
|---|---|---|
| POST | `/selfie/sessions` | open; `check_*` fields as for `/selfie` |
| POST | `/selfie/sessions/{id}/frames` | one frame → `state`, `primary_hint`, `hints` |
| POST | `/selfie/sessions/{id}/still` | the photo, once `state` is `READY_FOR_STILL` |
| GET | `/selfie/sessions/{id}/result` | the selfie + `selfie_token` (§4); the session is then forgotten |
| POST | `/liveness/sessions` | open on a selfie + its token → tasks |
| POST | `/liveness/sessions/{id}/frames` | one frame → `state`, current task, instruction, time left |
| GET | `/liveness/sessions/{id}/result` | the verdict; the session is then forgotten |

These run kyc's face-capture and liveness sessions exactly as the kyc demo
site does, so the guidance and the final decision come from the same
checks. Unlike the rest of this service they are **stateful**: a session
lives in the process that opened it, for `expires_in_s` (120 s), so a
deployment runs one worker or routes a session's calls to one replica
(§8). A session is visible only to the caller (service token) that opened
it; any other gets 404. The selfie leaves the engine with `result`; the
token in it is what MyID sends back for liveness, face match and anti-spoof.

## 6. Security

- **Network**: not exposed publicly. Kubernetes `ClusterIP` / a private
  subnet; only MyID's backend may connect (network policy / security group).
- **Caller authentication**: `Authorization: Bearer <token>` against
  `ENGINE_SERVICE_TOKENS` (`{"myid-api": "...", ...}`), constant-time
  compare; the caller's name goes to the logs. Several entries allow
  rotation without downtime. mTLS at the mesh or ingress can be added on
  top; it does not replace the tokens.
- **No storage**: images, videos, embeddings and OCR values are never
  written to disk or logs (the video temp file aside, §5.4). Logs carry the
  request id, caller, endpoint, decision, reason codes and timings only.
- **Integrity**: selfie and challenge tokens (§4, §5.3).
- **Limits**: per-file size limits before decoding; video length and frame
  count limits; one clip is processed by one worker, so a replica's
  concurrency is bounded by its worker count.
- **No browser surface**: no CORS, no pages; Swagger (`/docs`) only when
  `ENGINE_DOCS=true` (development).
- **Fail closed**: without `ENGINE_SERVICE_TOKENS` or `ENGINE_SIGNING_KEY`
  the service refuses to start, unless `ENGINE_DEV=true` (then a random
  signing key per process and the token `dev`, local use only).
- `X-Request-Id` from MyID is echoed and logged, to trace one verification
  across both services.

## 7. Versioning and audit

- The internal contract is `/internal/v1`. Additive changes (new fields,
  new reason codes) stay in v1; anything else is `/internal/v2`, served
  alongside v1 until MyID has moved.
- Each response carries the module's `version`; `GET /info` gives the
  service version, the installed `kyc` version, model file hashes and the
  active thresholds. MyID should store `/info`'s digest (or the relevant
  parts) with each case, so a verdict can be traced to exactly what
  produced it.
- The `kyc` package is pinned to a tag in `requirements.txt`. Upgrading the
  engines = moving the pin, running the tests, deploying.

## 8. Deployment and scaling

- One container with every engine to start with (they share face models
  and the ONNX runtime). CPU only, as in `kyc`.
- Models are mounted read-only at `KYC_MODELS_DIR`, never baked into the
  image.
- Horizontal scaling: stateless, any number of replicas behind the internal
  load balancer. OCR and liveness are the heaviest; if one becomes the
  bottleneck it can run as its own deployment of the same image with only
  its routes enabled (`ENGINE_ENABLED`), without code changes.
- `/ready` fails until the models are present, so a replica gets no traffic
  before it can answer.

## 9. The LLM layer (planned)

Not in this service. When it comes:
- It is **one more signal** in MyID's decision, able to send a case to
  manual review, never to approve on its own: its output is not
  deterministic or calibrated like the engines'.
- Text read from a card (OCR) is **untrusted input** to it: a forged
  document can carry instructions. Send structured values, not free text
  as instructions, and treat its answer as data.
- Identity data does not go to an external LLM provider without a data
  processing agreement; otherwise the model runs internally.

## 10. Open questions (for MyID)

- ~~Does MyID's client record video, or keep streaming frames?~~ Streaming,
  on the web: §5.5. Native apps later.
- Transport: HTTP/JSON+multipart (this spec) or gRPC. HTTP first; gRPC only
  if the per-call overhead matters next to seconds of model time.
- Re-verification (kyc spec 08) needs a stored face template per customer.
  In this architecture MyID stores it; the engine would compare a fresh
  selfie with a template MyID sends. Not in v1.
- Where forensics runs once calibrated: here, as `/forensics` already is.

## 11. Implementation status

| Part | Status |
|---|---|
| Service skeleton, auth, limits, errors, request id | done |
| `/ocr`, `/forensics`, `/face-match`, `/antispoof` | done |
| Selfie and challenge tokens | done |
| `/selfie`, `/liveness/challenge`, `/liveness` on video | done; tested with fake models, and end to end with the real models on clips made from still photos (selfie, face match and anti-spoof answer; liveness fails, as a photo must). **Not yet on real phone videos** |
| `/info` with model hashes | done |
| Real-video calibration (sample FPS, blink at video frame rates) | to do |
| Live camera sessions + web SDK + MyID integration guide (§5.5) | done; SDK tried end to end in a browser with the real models, a photo standing in for the camera. **Not yet with a real camera and person** |
| Shared session store (Redis) for several workers | to do, when one process is not enough |
| gRPC, re-verification, native SDKs | open (§10) |
