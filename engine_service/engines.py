"""The kyc engines, driven statelessly (spec §4, §5), and as live sessions
for a camera stream (spec §5.5).

Every request brings what it needs. A selfie arrives with its token and is
turned into a short-lived in-memory `Capture` that the face match, anti-spoof
and liveness engines look up by id during that request only. Face capture and
liveness get a fresh pipeline (and so a fresh, private session store) per
request; their models are shared process-wide by kyc's model registry, so
this costs nothing.
"""

from __future__ import annotations

import contextlib
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable

import numpy as np
from kyc.core.config import Settings
from kyc.core.errors import ModelNotAvailable
from kyc.core.imaging import decode_image
from kyc.core.schemas import Decision, ModuleResult, Reason
from kyc.modules.face_capture.pipeline import SessionClosed as CaptureClosed
from kyc.modules.face_capture.session import Capture
from kyc.modules.liveness.pipeline import SessionClosed as LivenessClosed
from kyc.modules.liveness.session import TERMINAL, LivenessState
from kyc.modules.liveness.tasks import INSTRUCTIONS_EN, INSTRUCTIONS_FA

from . import tokens
from .config import EngineSettings
from .errors import ChallengeTokenInvalid, LiveSessionNotFound, SelfieTokenInvalid


class Captures:
    """Selfies held for the length of one request, by a random id."""

    def __init__(self):
        self._items: dict[str, Capture] = {}
        self._lock = threading.Lock()

    def get(self, capture_id: str) -> Capture | None:
        with self._lock:
            return self._items.get(capture_id)

    @contextlib.contextmanager
    def hold(self, capture: Capture):
        with self._lock:
            self._items[capture.capture_id] = capture
        try:
            yield capture.capture_id
        finally:
            with self._lock:
                self._items.pop(capture.capture_id, None)

    def __len__(self) -> int:
        return len(self._items)


class Engines:
    """What the routes call. The pipelines are injected, so tests run with fakes."""

    def __init__(
        self,
        settings: Settings,
        engine_settings: EngineSettings,
        *,
        ocr: Callable[[], object],
        forensics: Callable[[], object | None],
        face_match: Callable[[Callable], object],
        antispoof: Callable[[Callable], object],
        capture: Callable[[], object],
        liveness: Callable[[Callable], object],
        rng=None,
    ):
        self.settings = settings
        self.engine = engine_settings
        self.captures = Captures()
        self._make = {"ocr": ocr, "forensics": forensics}
        self._shared: dict[str, object] = {}
        self._shared_lock = threading.Lock()
        self._face_match_factory = face_match
        self._antispoof_factory = antispoof
        self._capture_factory = capture
        self._liveness_factory = liveness
        self._rng = rng or secrets.SystemRandom()  # tasks must not be predictable
        self._owners: dict[tuple[str, str], dict] = {}
        self._owners_lock = threading.Lock()

    def _single(self, name: str, factory: Callable[[], object]):
        with self._shared_lock:
            if name not in self._shared:
                self._shared[name] = factory()
            return self._shared[name]

    # ------------------------------------------------------------------ documents

    def ocr(self, data: bytes, profile: str | None, *, return_portrait: bool, return_card: bool) -> ModuleResult:
        pipeline = self._single("ocr", self._make["ocr"])
        return pipeline.run_bytes(data, profile, return_portrait=return_portrait, return_card=return_card)

    def forensics(self, data: bytes, profile: str | None) -> ModuleResult:
        pipeline = self._single("forensics", self._make["forensics"])
        if pipeline is None:
            raise ModelNotAvailable("Forensics is switched off in this deployment")
        pipeline.require_calibration()  # before the OCR: refuse fast, never "pass" unchecked
        read = self.ocr(data, profile, return_portrait=False, return_card=False)
        return pipeline.run(data, read.data.get("source_boxes", {}))

    # ------------------------------------------------------------------ selfie

    def selfie(self, frames: Iterable[tuple[float, np.ndarray]], still: np.ndarray | None,
               check_modes: dict[str, str] | None = None) -> ModuleResult:
        """Run the face-capture session over a recorded clip (spec §5.2)."""
        pipeline = self._capture_factory()
        session = pipeline.start(check_modes or None)
        sid = session.session_id
        state = "SEARCHING"
        still_used = False
        seen: Counter = Counter()
        texts: dict[str, dict] = {}
        sampled = 0

        def take(feedback: dict) -> str:
            for hint in feedback.get("hints", []):
                if hint.get("severity") == "error":
                    seen[hint["code"]] += 1
                    texts[hint["code"]] = hint
            return feedback["state"]

        try:
            for _, frame in frames:
                sampled += 1
                if state == "CAPTURED":
                    break
                if state == "READY_FOR_STILL":
                    image = still if still is not None and not still_used else frame
                    still_used = still_used or image is still
                    state = take(pipeline.submit_still(sid, image))
                else:
                    state = take(pipeline.submit_frame(sid, frame))
            if state == "READY_FOR_STILL" and still is not None and not still_used:
                state = take(pipeline.submit_still(sid, still))
        except CaptureClosed:
            pass  # too many frames, or the session's time ran out: judged below

        if state != "CAPTURED":
            return _no_selfie(seen, texts, sampled)
        result = self._signed_selfie(pipeline, sid)
        result.data["frames_sampled"] = sampled
        result.data["still_used"] = still_used
        return result

    def _signed_selfie(self, pipeline, sid: str) -> ModuleResult:
        """The finished capture session's result, with the selfie and its token."""
        result = pipeline.result(sid, include_selfie=True)
        capture = pipeline.get_capture(result.data.pop("capture_id", None) or "")
        if capture is None:
            return result  # the session ended without a selfie (expired): the result says why
        result.data["selfie_token"] = tokens.sign("selfie", {
            "sha256": tokens.sha256(capture.jpeg),
            "box": [float(v) for v in capture.face_box],
            "kps": np.asarray(capture.kps, float).round(2).tolist(),
            "metrics": {k: float(v) for k, v in capture.metrics.items()},
            "score": float(capture.score),
        }, self.engine.signing_key)
        return result

    def _capture_from(self, jpeg: bytes, token: str) -> Capture:
        try:
            claims = tokens.verify(token, "selfie", self.engine.verify_keys, self.engine.selfie_token_ttl_s)
        except tokens.TokenError as exc:
            raise SelfieTokenInvalid(f"Selfie token rejected: {exc}",
                                     message_fa="سلفی معتبر نیست؛ دوباره سلفی بگیرید") from exc
        if claims["sha256"] != tokens.sha256(jpeg):
            raise SelfieTokenInvalid("The selfie is not the one this token was issued for",
                                     message_fa="سلفی معتبر نیست؛ دوباره سلفی بگیرید")
        return Capture(capture_id=secrets.token_urlsafe(16), session_id="token", jpeg=jpeg,
                       face_box=tuple(claims["box"]), kps=np.asarray(claims["kps"], np.float32),
                       metrics=claims["metrics"], score=claims["score"])

    # ------------------------------------------------------------------ selfie checks

    def face_match(self, reference: bytes, selfie: bytes, token: str) -> ModuleResult:
        capture = self._capture_from(selfie, token)
        reference_image = decode_image(reference)
        pipeline = self._single("face_match", lambda: self._face_match_factory(self.captures.get))
        with self.captures.hold(capture) as cid:
            result = pipeline.verify(reference_image, cid)
        result.data.pop("capture_id", None)
        return result

    def antispoof(self, selfie: bytes, token: str) -> ModuleResult:
        capture = self._capture_from(selfie, token)
        pipeline = self._single("antispoof", lambda: self._antispoof_factory(self.captures.get))
        with self.captures.hold(capture) as cid:
            result = pipeline.verify(cid)
        result.data.pop("capture_id", None)
        return result

    # ------------------------------------------------------------------ liveness

    def challenge(self, task_count: int | None) -> dict:
        cfg = self.settings.liveness
        count = task_count if task_count is not None else cfg.tasks_per_session
        names = self._rng.sample(cfg.task_pool, max(1, min(count, len(cfg.task_pool))))
        token = tokens.sign("challenge", {"tasks": names, "nonce": secrets.token_urlsafe(12)},
                            self.engine.signing_key)
        return {
            "challenge_token": token,
            "tasks": _task_list(names),
            "first_instruction_fa": INSTRUCTIONS_FA["BASELINE"],
            "first_instruction_en": INSTRUCTIONS_EN["BASELINE"],
            "task_time_limit_s": cfg.task_time_limit_s,
            "expires_in_s": self.engine.challenge_ttl_s,
        }

    def liveness(self, frames: Iterable[tuple[float, np.ndarray]], selfie: bytes, selfie_token: str,
                 challenge_token: str) -> ModuleResult:
        try:
            challenge = tokens.verify(challenge_token, "challenge", self.engine.verify_keys,
                                      self.engine.challenge_ttl_s)
        except tokens.TokenError as exc:
            raise ChallengeTokenInvalid(f"Challenge token rejected: {exc}",
                                        message_fa="زمان این مرحله تمام شده؛ دوباره شروع کنید") from exc
        capture = self._capture_from(selfie, selfie_token)
        pipeline = self._liveness_factory(self.captures.get)
        with self.captures.hold(capture) as cid:
            session = pipeline.start(cid, tasks=challenge["tasks"])
            sid, t0 = session.session_id, session.started_at
            for t, frame in frames:
                if session.state in TERMINAL:
                    break
                try:
                    pipeline.submit_frame(sid, frame, now=t0 + t)
                except LivenessClosed:
                    break
            if session.state not in TERMINAL:
                with session.lock:
                    session.state = LivenessState.FAILED
                    session.failure = Reason.error(
                        "video_ended", "The video ended before every task was done",
                        "ویدیو پیش از انجام همهٔ کارها تمام شد؛ دوباره تلاش کنید")
            result = pipeline.result(sid)
        result.data.pop("capture_id", None)
        return result


    # ------------------------------------------------------------------ live sessions (spec §5.5)

    def _live_capture(self):
        return self._single("live_capture", self._capture_factory)

    def _live_liveness(self):
        return self._single("live_liveness", lambda: self._liveness_factory(self.captures.get))

    def _own(self, kind: str, session_id: str, caller: str) -> dict:
        """A session is visible only to the caller that opened it; anything
        else is "not found", with no hint that it exists."""
        with self._owners_lock:
            entry = self._owners.get((kind, session_id))
        if entry is None or entry["caller"] != caller:
            raise LiveSessionNotFound("Unknown or expired session")
        return entry

    def _open(self, kind: str, session_id: str, caller: str, ttl_s: float, **extra) -> None:
        now = time.time()
        with self._owners_lock:
            for key in [k for k, v in self._owners.items() if v["expires_at"] < now]:
                del self._owners[key]
            self._owners[(kind, session_id)] = {"caller": caller, "expires_at": now + ttl_s * 2, **extra}

    def _close(self, kind: str, session_id: str) -> None:
        with self._owners_lock:
            self._owners.pop((kind, session_id), None)

    def live_selfie_start(self, caller: str, check_modes: dict[str, str], resolved: dict[str, str]) -> dict:
        pipeline = self._live_capture()
        session = pipeline.start(check_modes or None)
        ttl = self.settings.face_quality.session_ttl_s
        self._open("selfie", session.session_id, caller, ttl, check_modes=resolved)
        return {"session_id": session.session_id, "expires_in_s": ttl, "check_modes": resolved}

    def live_selfie_frame(self, caller: str, session_id: str, image: np.ndarray, *, still: bool) -> dict:
        self._own("selfie", session_id, caller)
        pipeline = self._live_capture()
        feedback = (pipeline.submit_still if still else pipeline.submit_frame)(session_id, image)
        feedback.pop("capture_id", None)
        return feedback

    def live_selfie_result(self, caller: str, session_id: str) -> ModuleResult:
        entry = self._own("selfie", session_id, caller)
        pipeline = self._live_capture()
        result = self._signed_selfie(pipeline, session_id)  # 409 while the session is still open
        result.data["check_modes"] = entry["check_modes"]
        pipeline.store.discard(session_id)  # the selfie now lives with MyID only
        self._close("selfie", session_id)
        return result

    def live_liveness_start(self, caller: str, selfie: bytes, selfie_token: str, task_count: int | None) -> dict:
        capture = self._capture_from(selfie, selfie_token)
        pipeline = self._live_liveness()
        with self.captures.hold(capture) as cid:
            session = pipeline.start(cid, task_count)
        ttl = self.settings.liveness.session_ttl_s
        self._open("liveness", session.session_id, caller, ttl)
        return {
            "session_id": session.session_id,
            "tasks": _task_list(t.name for t in session.tasks),
            "first_instruction_fa": INSTRUCTIONS_FA["BASELINE"],
            "first_instruction_en": INSTRUCTIONS_EN["BASELINE"],
            "task_time_limit_s": self.settings.liveness.task_time_limit_s,
            "expires_in_s": ttl,
        }

    def live_liveness_frame(self, caller: str, session_id: str, image: np.ndarray) -> dict:
        self._own("liveness", session_id, caller)
        feedback = self._live_liveness().submit_frame(session_id, image)
        feedback.pop("measure", None)
        return feedback

    def live_liveness_result(self, caller: str, session_id: str) -> ModuleResult:
        self._own("liveness", session_id, caller)
        pipeline = self._live_liveness()
        result = pipeline.result(session_id)  # 409 while the person is still doing the tasks
        result.data.pop("capture_id", None)
        pipeline.store.discard(session_id)
        self._close("liveness", session_id)
        return result


def _task_list(names) -> list[dict]:
    return [{"task": n, "instruction_fa": INSTRUCTIONS_FA[n], "instruction_en": INSTRUCTIONS_EN[n]} for n in names]


def _no_selfie(seen: Counter, texts: dict[str, dict], sampled: int) -> ModuleResult:
    reasons = [Reason.error("no_usable_selfie", "No frame of the video was good enough for a selfie",
                            "از این ویدیو سلفی مناسبی به دست نیامد؛ دوباره تلاش کنید")]
    for code, _ in seen.most_common(2):
        hint = texts[code]
        reasons.append(Reason.warn(code, hint.get("message_en", ""), hint.get("message_fa", "")))
    return ModuleResult(module="face_quality", decision=Decision.FAIL, score=0.0, reasons=reasons,
                        data={"frames_sampled": sampled, "hints_seen": dict(seen.most_common())})


def build(settings: Settings, engine_settings: EngineSettings) -> Engines:
    """The real engines, from the kyc package."""
    from kyc.modules.antispoof.pipeline import AntiSpoofPipeline
    from kyc.modules.face_capture.pipeline import FaceCapturePipeline
    from kyc.modules.face_match.pipeline import FaceMatchPipeline
    from kyc.modules.forensics.pipeline import DocumentForensicsPipeline
    from kyc.modules.liveness.pipeline import LivenessPipeline
    from kyc.modules.ocr.pipeline import DocumentOcrPipeline

    return Engines(
        settings, engine_settings,
        ocr=lambda: DocumentOcrPipeline(settings),
        forensics=lambda: DocumentForensicsPipeline(settings) if settings.forensics.enabled else None,
        face_match=lambda lookup: FaceMatchPipeline(settings, capture_lookup=lookup),
        antispoof=lambda lookup: AntiSpoofPipeline(settings, capture_lookup=lookup),
        # MyID, not an end user, chooses the checks (spec §5.2), so per-request
        # modes are honoured here when the deployment allows it.
        capture=lambda: FaceCapturePipeline(
            settings.model_copy(update={"adjustable_checks": engine_settings.check_overrides})),
        liveness=lambda lookup: LivenessPipeline(settings, capture_lookup=lookup),
    )
