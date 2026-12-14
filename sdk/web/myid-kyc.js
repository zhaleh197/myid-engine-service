/*!
 * MyID KYC web SDK 0.1.0
 *
 * Live selfie and liveness in the browser: opens the front camera, streams
 * frames to MyID's API, shows the server's hints and tasks, and resolves with
 * the result. No dependencies, no build step.
 *
 *   import { selfie, liveness } from './myid-kyc.js';
 *   const s = await selfie({ container: '#camera', api: '/kyc', headers: { Authorization: 'Bearer ' + token } });
 *   const l = await liveness({ container: '#camera', api: '/kyc', headers: { ... } });
 *
 * It only talks to `api` (MyID's own API), never to the engines: MyID's
 * backend authenticates the user and forwards each call to the internal
 * engine service (see docs/MYID_INTEGRATION.md). Every decision is made on
 * the server; this code only shows the way.
 */

const VERSION = '0.1.0';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const TEXT = {
  fa: {
    starting: 'در حال روشن کردن دوربین…',
    good: 'خوب است، همین‌طور بمانید…',
    holdStill: 'عالی - ثابت بمانید…',
    captured: 'سلفی گرفته شد ✓',
    expired: 'زمان تمام شد؛ دوباره تلاش کنید',
    verified: 'تأیید شد ✓',
    failed: 'تأیید نشد',
    noCamera: 'این مرورگر اینجا به دوربین دسترسی ندارد (HTTPS لازم است).',
    denied: 'اجازهٔ دسترسی به دوربین داده نشد.',
    network: 'ارتباط با سرور برقرار نشد.',
    cancelled: 'متوقف شد.',
    tasks: { BLINK: 'پلک زدن', TURN_LEFT: 'چرخش به چپ', TURN_RIGHT: 'چرخش به راست', SMILE: 'لبخند', MOVE_CLOSER: 'نزدیک شدن' },
  },
  en: {
    starting: 'Starting the camera…',
    good: 'Good, stay like this…',
    holdStill: 'Great - hold still…',
    captured: 'Selfie captured ✓',
    expired: 'Time is up; please try again',
    verified: 'Verified ✓',
    failed: 'Not verified',
    noCamera: 'This browser cannot open the camera here (it needs HTTPS).',
    denied: 'Camera permission was not given.',
    network: 'Could not reach the server.',
    cancelled: 'Stopped.',
    tasks: { BLINK: 'Blink', TURN_LEFT: 'Turn left', TURN_RIGHT: 'Turn right', SMILE: 'Smile', MOVE_CLOSER: 'Move closer' },
  },
};
// Liveness hints come from the server in Persian only.
const LIVENESS_HINT_EN = { no_face: 'Keep your face in the frame', multiple_faces: 'Only you should be in the frame' };

/** An error with a stable `code` (camera_unavailable, camera_denied, network, http, cancelled) and the server's body. */
export class KycError extends Error {
  constructor(code, message, { status, body } = {}) {
    super(message);
    this.name = 'KycError';
    this.code = code;
    this.status = status;
    this.body = body;
  }
}

// ------------------------------------------------------------------ transport

function client(opts, t) {
  const base = opts.api.replace(/\/+$/, '');
  const headers = async () => (typeof opts.headers === 'function' ? await opts.headers() : opts.headers || {});

  async function call(method, path, { form, json } = {}) {
    const init = { method, headers: { ...(await headers()) }, credentials: opts.credentials || 'same-origin' };
    if (form) init.body = form;
    if (json !== undefined) {
      init.body = JSON.stringify(json);
      init.headers['Content-Type'] = 'application/json';
    }
    let res;
    try {
      res = await fetch(base + path, init);
    } catch (err) {
      throw new KycError('network', t.network, { body: String(err) });
    }
    const text = await res.text();
    let body = null;
    try {
      body = text ? JSON.parse(text) : null;
    } catch {
      body = text;
    }
    if (!res.ok) {
      const message = (body && (body.message_fa && opts.lang !== 'en' ? body.message_fa : body.message)) || `HTTP ${res.status}`;
      throw new KycError('http', message, { status: res.status, body });
    }
    return body;
  }
  const file = (blob, name) => {
    const form = new FormData();
    form.append('file', blob, name);
    return form;
  };
  return {
    post: (path, json) => call('POST', path, { json }),
    send: (path, blob, name = 'frame.jpg') => call('POST', path, { form: file(blob, name) }),
    get: (path) => call('GET', path),
  };
}

// ------------------------------------------------------------------ camera

async function openCamera(video, width, stream, t) {
  if (!stream) {
    if (!navigator.mediaDevices?.getUserMedia) throw new KycError('camera_unavailable', t.noCamera);
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'user', width: { ideal: width } }, audio: false });
    } catch (err) {
      const denied = err && (err.name === 'NotAllowedError' || err.name === 'SecurityError');
      throw new KycError(denied ? 'camera_denied' : 'camera_unavailable', denied ? t.denied : t.noCamera, { body: String(err) });
    }
  }
  video.srcObject = stream;
  await video.play();
  if (!video.videoWidth) await new Promise((r) => video.addEventListener('loadedmetadata', r, { once: true }));
  return stream;
}

// Frames are sent as the camera sees them (not mirrored); only the preview is mirrored.
function grabFrame(video, maxWidth = 960, quality = 0.85) {
  const scale = Math.min(1, maxWidth / video.videoWidth);
  const canvas = document.createElement('canvas');
  canvas.width = Math.round(video.videoWidth * scale);
  canvas.height = Math.round(video.videoHeight * scale);
  canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', quality));
}

async function takeStill(stream, video) {
  const track = stream?.getVideoTracks()[0];
  if (track && 'ImageCapture' in window) {
    try {
      return await new window.ImageCapture(track).takePhoto();
    } catch {
      /* fall back to a frame */
    }
  }
  return grabFrame(video, 4096, 0.95);
}

// ------------------------------------------------------------------ view

const CSS = `
.myid-kyc{position:relative;overflow:hidden;border-radius:16px;background:#0b1020;color:#fff;font:14px/1.5 system-ui,Tahoma,sans-serif;aspect-ratio:4/3;max-width:640px;margin:auto}
.myid-kyc video{width:100%;height:100%;object-fit:cover;transform:scaleX(-1);display:block}
.myid-kyc .mk-oval{position:absolute;left:50%;top:8%;width:46%;height:80%;transform:translateX(-50%);border:3px dashed rgba(110,231,183,.9);border-radius:50%;pointer-events:none;transition:border-color .2s}
.myid-kyc .mk-oval.mk-warn{border-color:rgba(252,211,77,.85)}
.myid-kyc .mk-msg{position:absolute;inset-inline:12px;top:12px;padding:10px 14px;border-radius:12px;background:rgba(2,6,23,.82);text-align:center;font-weight:600;font-size:16px}
.myid-kyc .mk-msg:empty{display:none}
.myid-kyc .mk-bar{height:6px;margin:8px auto 0;max-width:260px;border-radius:9px;background:#1e293b;overflow:hidden}
.myid-kyc .mk-bar i{display:block;height:100%;background:#22d3ee;transition:width .15s}
.myid-kyc .mk-tasks{position:absolute;inset-inline:12px;bottom:12px;display:flex;flex-wrap:wrap;gap:6px;justify-content:center}
.myid-kyc .mk-task{padding:3px 10px;border-radius:99px;border:1px solid #475569;color:#cbd5e1;font-size:12px;background:rgba(2,6,23,.6)}
.myid-kyc .mk-task.mk-now{border-color:#22d3ee;color:#cffafe}
.myid-kyc .mk-task.mk-done{border-color:#10b981;color:#a7f3d0}
`;

function mount(container, lang) {
  const host = typeof container === 'string' ? document.querySelector(container) : container;
  if (!host) throw new KycError('config', 'container not found');
  if (!document.getElementById('myid-kyc-css')) {
    const style = document.createElement('style');
    style.id = 'myid-kyc-css';
    style.textContent = CSS;
    document.head.appendChild(style);
  }
  host.innerHTML = '';
  const root = document.createElement('div');
  root.className = 'myid-kyc';
  root.dir = lang === 'en' ? 'ltr' : 'rtl';
  root.innerHTML = '<video playsinline muted></video><div class="mk-oval"></div><div class="mk-msg"></div><div class="mk-tasks"></div>';
  host.appendChild(root);
  const $ = (s) => root.querySelector(s);
  return {
    root,
    video: $('video'),
    message(text, progress) {
      const msg = $('.mk-msg');
      msg.textContent = text || '';
      if (progress != null) {
        const bar = document.createElement('div');
        bar.className = 'mk-bar';
        bar.innerHTML = `<i style="width:${Math.max(0, Math.min(100, progress * 100))}%"></i>`;
        msg.appendChild(bar);
      }
    },
    warn(on) {
      $('.mk-oval').classList.toggle('mk-warn', !!on);
    },
    tasks(list, index, finished) {
      $('.mk-tasks').innerHTML = '';
      (list || []).forEach((task, i) => {
        const chip = document.createElement('span');
        chip.className = 'mk-task' + (finished || i < index ? ' mk-done' : i === index ? ' mk-now' : '');
        chip.textContent = (finished || i < index ? '✓ ' : `${i + 1}. `) + task.label;
        $('.mk-tasks').appendChild(chip);
      });
    },
  };
}

function setup(opts) {
  if (!opts || !opts.api || !opts.container) throw new KycError('config', 'container and api are required');
  const lang = opts.lang === 'en' ? 'en' : 'fa';
  const t = TEXT[lang];
  return { lang, t, view: mount(opts.container, lang), api: client({ ...opts, lang }, t) };
}

function checkCancel(signal, t) {
  if (signal?.aborted) throw new KycError('cancelled', t.cancelled);
}

// ------------------------------------------------------------------ flows

/**
 * Live selfie. Resolves with MyID's answer to GET {api}/selfie/sessions/{id}/result.
 *
 * Options: container (element or selector), api (MyID's base URL), headers (object or async
 * function), credentials, lang ('fa' | 'en'), startBody (JSON sent when opening the session,
 * e.g. MyID's own case id), onUpdate(feedback), signal (AbortSignal), stream (MediaStream, tests).
 */
export async function selfie(opts) {
  const { t, lang, view, api } = setup(opts);
  view.message(t.starting);
  const opened = await api.post('/selfie/sessions', opts.startBody);
  const sid = encodeURIComponent(opened.session_id);
  const stream = await openCamera(view.video, 1920, opts.stream, t);
  let last = null;
  try {
    for (;;) {
      checkCancel(opts.signal, t);
      const t0 = performance.now();
      let fb;
      try {
        fb = await api.send(`/selfie/sessions/${sid}/frames`, await grabFrame(view.video));
        if (fb.state === 'READY_FOR_STILL') {
          view.message(t.holdStill);
          fb = await api.send(`/selfie/sessions/${sid}/still`, await takeStill(stream, view.video), 'still.jpg');
        }
      } catch (err) {
        if (err.status === 404 || err.status === 409) break; // closed or expired: the result says why
        throw err;
      }
      last = fb;
      opts.onUpdate?.(fb);
      const hint = fb.primary_hint;
      view.warn(!!hint);
      view.message(hint ? (lang === 'en' ? hint.message_en : hint.message_fa) : fb.state === 'CAPTURED' ? t.captured : fb.state === 'EXPIRED' ? t.expired : t.good);
      if (fb.state === 'CAPTURED' || fb.state === 'EXPIRED') break;
      const wait = 330 - (performance.now() - t0);
      if (wait > 0) await sleep(wait);
    }
  } finally {
    if (!opts.stream) stream.getTracks().forEach((track) => track.stop());
    view.video.srcObject = null;
  }
  const result = await api.get(`/selfie/sessions/${sid}/result`);
  view.message(last?.state === 'CAPTURED' ? t.captured : t.expired);
  return result;
}

/**
 * Live liveness, on the selfie MyID kept from `selfie()`. Resolves with MyID's answer to
 * GET {api}/liveness/sessions/{id}/result. Options as for `selfie`.
 */
export async function liveness(opts) {
  const { t, lang, view, api } = setup(opts);
  view.message(t.starting);
  const opened = await api.post('/liveness/sessions', opts.startBody);
  const sid = encodeURIComponent(opened.session_id);
  const tasks = (opened.tasks || []).map((x) => ({ ...x, label: TEXT[lang].tasks[x.task] || x.task }));
  const limit = opened.task_time_limit_s || 8;
  const stream = await openCamera(view.video, 1280, opts.stream, t);
  view.tasks(tasks, -1);
  view.message(lang === 'en' ? opened.first_instruction_en : opened.first_instruction_fa);
  let fb = { state: 'BASELINE' };
  try {
    while (fb.state === 'BASELINE' || fb.state === 'RUNNING') {
      checkCancel(opts.signal, t);
      const t0 = performance.now();
      try {
        fb = await api.send(`/liveness/sessions/${sid}/frames`, await grabFrame(view.video));
      } catch (err) {
        if (err.status === 404 || err.status === 409) break;
        throw err;
      }
      opts.onUpdate?.(fb);
      const hint = fb.hint && (lang === 'en' ? LIVENESS_HINT_EN[fb.hint.code] || fb.hint.message_fa : fb.hint.message_fa);
      const instruction = lang === 'en' ? fb.instruction_en : fb.instruction_fa;
      view.warn(!!hint);
      view.tasks(tasks, fb.state === 'RUNNING' ? fb.task_index : fb.state === 'BASELINE' ? -1 : fb.task_index, fb.state === 'VERIFIED');
      if (fb.state === 'VERIFIED') view.message(t.verified);
      else if (fb.state === 'FAILED' || fb.state === 'EXPIRED') view.message(fb.failure ? (lang === 'en' ? fb.failure.message_en : fb.failure.message_fa) : t.failed);
      else view.message(hint || instruction, fb.time_remaining_s != null ? fb.time_remaining_s / limit : null);
      const wait = 150 - (performance.now() - t0);
      if (wait > 0) await sleep(wait);
    }
  } finally {
    if (!opts.stream) stream.getTracks().forEach((track) => track.stop());
    view.video.srcObject = null;
  }
  return api.get(`/liveness/sessions/${sid}/result`);
}

const MyIdKyc = { selfie, liveness, KycError, version: VERSION };
if (typeof window !== 'undefined') window.MyIdKyc = MyIdKyc;
export default MyIdKyc;
