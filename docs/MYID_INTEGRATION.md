# Integrating the web SDK with MyID's backend

For MyID's backend and front-end teams. Three parts:

```
 browser: MyID page + myid-kyc.js ──► MyID public API ──► engine service (internal)
          camera, frames, hints          user auth, case,      checks every frame,
                                         forwards each call     keeps the live session
```

The SDK never sees the engine service, its address or its token. It calls
**MyID's** API with the user's own authentication; MyID forwards each call
with the service token and keeps whatever matters for the case.

## 1. Routes MyID exposes to the SDK

Under a base path of MyID's choice (the SDK's `api` option), for example
`/kyc`. Each one is a thin forward to the engine service:

| SDK calls (MyID public) | MyID forwards to (engine, internal) | MyID also |
|---|---|---|
| `POST {api}/selfie/sessions` | `POST /internal/v1/selfie/sessions` | chooses the checks (`check_*` form fields) by its policy; remembers which user/case owns the `session_id` |
| `POST {api}/selfie/sessions/{id}/frames` (multipart `file`) | `POST /internal/v1/selfie/sessions/{id}/frames` | checks the session is this user's |
| `POST {api}/selfie/sessions/{id}/still` (multipart `file`) | `POST /internal/v1/selfie/sessions/{id}/still` | same |
| `GET {api}/selfie/sessions/{id}/result` | `GET /internal/v1/selfie/sessions/{id}/result` | **stores `data.selfie_base64` and `data.selfie_token` with the case**; returns the browser only the decision and reasons (not the token) |
| `POST {api}/liveness/sessions` | `POST /internal/v1/liveness/sessions` | **attaches the case's stored selfie and token** (multipart `selfie`, `selfie_token`); the browser sends nothing |
| `POST {api}/liveness/sessions/{id}/frames` (multipart `file`) | `POST /internal/v1/liveness/sessions/{id}/frames` | checks the session is this user's |
| `GET {api}/liveness/sessions/{id}/result` | `GET /internal/v1/liveness/sessions/{id}/result` | stores the result with the case |

Every forward adds `Authorization: Bearer <MyID's service token>` and an
`X-Request-Id` (for example the case id + step), and passes the engine's
status code and JSON body back unchanged except where the table says.

Frame answers are small JSON (`state`, hints, current task, time left); pass
them through as they are: the SDK reads them.

After the selfie, MyID runs the rest itself, server to server, with the
stored selfie and token: `/internal/v1/face-match` (card portrait from
`/ocr` against the selfie) and `/internal/v1/antispoof`.

### Why the selfie and token go to MyID, not the browser

The token proves the engine approved exactly that image. If the browser held
it, a user could replay someone else's approved selfie into their own case.
MyID keeps both with the case and is the only one that sends them back.

## 2. The SDK on MyID's page

```html
<div id="camera"></div>
<script type="module">
  import MyIdKyc from '/static/myid-kyc.js';

  const auth = { Authorization: 'Bearer ' + userToken };   // MyID's own user auth
  const selfie = await MyIdKyc.selfie({ container: '#camera', api: '/kyc', headers: auth, lang: 'fa' });
  if (selfie.decision !== 'fail') {
    const live = await MyIdKyc.liveness({ container: '#camera', api: '/kyc', headers: auth, lang: 'fa' });
  }
</script>
```

Options for both calls:

| Option | |
|---|---|
| `container` | element or CSS selector the camera view is drawn in |
| `api` | MyID's base path for the routes above |
| `headers` | object, or async function returning one (fresh token per call) |
| `credentials` | `fetch` credentials, e.g. `'include'` for cookie auth |
| `lang` | `'fa'` (default, right-to-left) or `'en'` |
| `startBody` | JSON sent with the session's opening call (e.g. MyID's case id) |
| `onUpdate(feedback)` | called with every frame answer |
| `signal` | an `AbortController`'s signal, to stop |

Each call resolves with MyID's answer to the `result` route, or rejects with
a `KycError` whose `code` is `camera_denied`, `camera_unavailable`,
`network`, `http` (with `status` and the server's `body`) or `cancelled`.

The page must be served over **HTTPS** (browsers only open the camera on
HTTPS or localhost), and if MyID sets a `Permissions-Policy` header it must
allow `camera=(self)`.

## 3. Operating notes

- **Live sessions live in the engine process.** Run the engine service with
  **one worker**, or route every call of a session to the same replica
  (sticky by `session_id`). A shared session store (Redis) is the next step
  when one process is not enough. The recorded-video endpoints (`/selfie`,
  `/liveness`) have no such limit.
- Traffic: about 3 frames/s for the selfie and 6 frames/s for liveness, each
  roughly 60-120 KB. A selfie takes 3-10 s, liveness 10-25 s.
- Limit frame calls per user at MyID (e.g. 10/s) and keep request bodies at
  most a few MB on these routes (a still photo can be 3-5 MB).
- A session expires after 120 s (`expires_in_s`); the SDK stops and fetches
  the result, which then says why.
- After `result`, the engine forgets the session and the selfie.

## 4. Trying it without MyID

`python scripts/dev.py` and open `http://127.0.0.1:8100/dev/`. There
`/dev/myid/...` plays MyID's part (forwards to the engines, keeps the
selfie). A photo can stand in for the camera on machines without one; it
should pass the selfie and fail anti-spoof and liveness, as a photo must.
