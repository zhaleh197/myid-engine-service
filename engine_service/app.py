"""The internal HTTP surface (spec §3, §6).

    uvicorn engine_service.app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import logging
import time
import uuid
from enum import Enum
from functools import lru_cache
from importlib import metadata

from fastapi import APIRouter, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from kyc.core.config import Settings, get_settings
from kyc.core.errors import KycError
from kyc.core.imaging import decode_image
from kyc.core.schemas import ModuleResult
from kyc.modules.face_capture import quality
from kyc.modules.face_capture.pipeline import ChecksLocked
from kyc.modules.ocr.profiles import DEFAULT_PROFILE_ID, list_profiles

from . import __version__
from .config import EngineSettings, get_engine_settings
from .engines import Engines, build
from .errors import PayloadTooLarge, Unauthorized
from .video import sampled_frames

logger = logging.getLogger("engine_service")

PREFIX = "/internal/v1"

# The document types the OCR knows, so Swagger shows a list and an unknown
# value is refused before any work.
Profile = Enum("Profile", {p.id: p.id for p in list_profiles()}, type=str)
SELFIE_HELP = "The selfie from /selfie (`data.selfie_base64`, saved as a JPEG file)"
TOKEN_HELP = "`data.selfie_token` from /selfie, for exactly this selfie"
CheckMode = Enum("CheckMode", {m: m for m in quality.CHECK_MODES}, type=str)
CHECK_HELP = {
    "single_person": "Only one person in the frame / فقط یک نفر در کادر",
    "distance": "Face size and position: not too far, too close, off-centre or cut off / فاصله و جای صورت در کادر",
    "lighting": "Not too dark or too bright / نور کم یا زیاد",
    "even_lighting": "Light on both sides of the face / نور یکنواخت روی صورت",
    "sharpness": "Not blurry / تار نبودن",
    "head_pose": "Head straight, not turned or tilted / سر صاف و رو به دوربین",
    "eyes_open": "Eyes open / چشم باز",
    "mouth_closed": "Mouth closed / دهان بسته",
    "gaze": "Looking at the camera / نگاه به دوربین",
    "no_cover": "Nothing covering the face (mask, hand, sunglasses) / چیزی روی صورت نباشد",
    "background": "Plain background behind the person / پس‌زمینهٔ ساده",
}
CHECK_MODE_HELP = " `block` = must pass; `info` = only reported in `reasons`; `off` = not checked."
CHECK_HELP = {group: text + "." + CHECK_MODE_HELP for group, text in CHECK_HELP.items()}
SELFIE_DESCRIPTION = (
    "Runs the selfie checks over the clip and returns the chosen selfie with its `selfie_token`. Each "
    "`check_*` field chooses one check: `block` (must pass), `info` (reported only) or `off` (skipped); the "
    "defaults are this deployment's. `data.check_modes` says what the selfie was judged by. Some checks always "
    "block: a face must be found, and the still must show the same person as the clip.")
FRAME_HELP = "One camera frame as JPEG, about 960 px wide, not mirrored"
LIVE_SELFIE_DESCRIPTION = (
    "For a live camera (the web SDK): open a session, then send frames (2-3 per second). Each answer has "
    "`state` and a `primary_hint` to show. When `state` is `READY_FOR_STILL`, send a full-resolution photo to "
    "`/still`; when it is `CAPTURED`, get `/result` for the selfie and its `selfie_token`. The session lives in "
    "this process for `expires_in_s` and only the caller that opened it can use it. `check_*` as for /selfie.")
LIVE_LIVENESS_DESCRIPTION = (
    "For a live camera (the web SDK): open a session on the selfie from a live selfie session, then send frames "
    "(5-6 per second). Each answer gives `state` (`BASELINE`, `RUNNING`, `VERIFIED`, `FAILED`, `EXPIRED`), the "
    "current task's instruction and the time left; when the state is final, get `/result`.")
PROFILE_HELP = "Document type: " + "; ".join(f"`{p.id}` = {p.name_en} ({p.name_fa})" for p in list_profiles())


def create_app(engine_settings: EngineSettings | None = None, settings: Settings | None = None,
               engines: Engines | None = None) -> FastAPI:
    engine_settings = engine_settings.checked() if engine_settings else get_engine_settings()
    settings = settings or get_settings()
    engines = engines or build(settings, engine_settings)
    app = FastAPI(
        title="MyID engine service (internal)",
        version=__version__,
        description="Internal only: called by MyID's backend, never by clients. See specs/01-engine-service.md.",
        docs_url="/docs" if engine_settings.docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if engine_settings.docs else None,
    )
    app.state.engines = engines
    app.state.engine_settings = engine_settings
    app.state.settings = settings

    @app.middleware("http")
    async def authenticate_and_log(request: Request, call_next):
        started = time.perf_counter()
        request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        request.state.request_id = request_id
        request.state.caller = None
        if request.url.path.startswith("/internal/"):
            caller = _caller(request.headers.get("Authorization"), engine_settings)
            if caller is None:
                denied = Unauthorized("A valid service token is required")
                response = JSONResponse(status_code=401, content=denied.to_dict())
                response.headers["X-Request-Id"] = request_id
                logger.warning("request_id=%s path=%s status=401", request_id, request.url.path)
                return response
            request.state.caller = caller
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        # No image, value or token is ever logged: who, what, how it went, how long.
        logger.info("request_id=%s caller=%s %s %s status=%s ms=%.0f", request_id, request.state.caller,
                    request.method, request.url.path, response.status_code, (time.perf_counter() - started) * 1000)
        return response

    @app.exception_handler(KycError)
    async def handle_kyc_error(request: Request, exc: KycError) -> JSONResponse:
        if exc.http_status >= 500:
            logger.exception("request_id=%s engine error: %s", getattr(request.state, "request_id", "-"), exc.code)
        return JSONResponse(status_code=exc.http_status, content=exc.to_dict())

    @app.get("/health", include_in_schema=False)
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/ready", include_in_schema=False)
    def ready() -> JSONResponse:
        missing = [name for name in _model_files(settings) if not settings.model_path(name).is_file()]
        if missing:
            return JSONResponse(status_code=503, content={"status": "not_ready", "missing_models": missing})
        return JSONResponse(content={"status": "ready"})

    app.include_router(_routes(engine_settings, settings))
    if engine_settings.dev:
        from . import dev

        app.include_router(dev.router(settings, engine_settings.max_image_bytes))
    _document_auth(app)
    return app


def _document_auth(app: FastAPI) -> None:
    """Describe the service token in the OpenAPI schema, so Swagger (only
    served with ENGINE_DOCS=true) has an Authorize button. The middleware is
    what enforces it."""
    build = app.openapi

    def openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        schema = build()
        schema.setdefault("components", {}).setdefault("securitySchemes", {})["ServiceToken"] = {
            "type": "http", "scheme": "bearer", "description": "A token from ENGINE_SERVICE_TOKENS"}
        for path, operations in schema.get("paths", {}).items():
            if path.startswith("/internal/"):
                for operation in operations.values():
                    operation["security"] = [{"ServiceToken": []}]
        app.openapi_schema = schema
        return schema

    app.openapi = openapi


def _caller(header: str | None, engine_settings: EngineSettings) -> str | None:
    if not header or not header.startswith("Bearer "):
        return None
    given = header[len("Bearer "):].strip().encode()
    found = None
    for name, token in engine_settings.service_tokens.items():
        # Constant time, and every token is compared, so timing reveals nothing.
        if hmac.compare_digest(given, token.encode()):
            found = name
    return found


def _read(upload: UploadFile | None, limit: int, what: str) -> bytes | None:
    if upload is None:
        return None
    data = upload.file.read(limit + 1)
    if len(data) > limit:
        raise PayloadTooLarge(f"{what} is larger than {limit} bytes", details={"limit": limit})
    return data


def _engines(request: Request) -> Engines:
    return request.app.state.engines


def _routes(es: EngineSettings, settings: Settings) -> APIRouter:
    router = APIRouter(prefix=PREFIX)
    on = set(es.enabled)

    def frames(video: bytes, fps: float):
        return sampled_frames(video, fps=fps, max_seconds=es.max_video_seconds, max_side=es.video_max_side)

    if "ocr" in on:
        @router.post("/ocr", response_model=ModuleResult, summary="Read an identity document", tags=["documents"])
        def ocr(request: Request,
                file: UploadFile = File(..., description="Photo of the front of the card, as the camera took it"),
                profile: Profile = Form(Profile(DEFAULT_PROFILE_ID), description=PROFILE_HELP),
                return_portrait: bool = Form(True, description="Also return the face on the card "
                                             "(`data.portrait_base64`), for /face-match"),
                return_card: bool = Form(False, description="Also return the straightened card image")) -> ModuleResult:
            data = _read(file, es.max_image_bytes, "file")
            return _engines(request).ocr(data, profile.value, return_portrait=return_portrait,
                                         return_card=return_card)

    if "forensics" in on:
        @router.post("/forensics", response_model=ModuleResult, summary="Signs that a card photo was edited",
                     tags=["documents"])
        def forensics(request: Request,
                      file: UploadFile = File(..., description="The card photo as captured, not a screenshot"),
                      profile: Profile = Form(Profile(DEFAULT_PROFILE_ID), description=PROFILE_HELP)) -> ModuleResult:
            return _engines(request).forensics(_read(file, es.max_image_bytes, "file"), profile.value)

    if "selfie" in on:
        defaults = quality.resolve_modes(settings.face_quality.check_modes)

        def chosen(checks: dict) -> tuple[dict, dict]:
            """(every check's mode, the ones that differ from the deployment's)."""
            modes = {group: checks[f"check_{group}"].value for group in quality.CHECK_GROUPS}
            changed = {g: m for g, m in modes.items() if m != defaults[g]}
            if changed and not es.check_overrides:
                raise ChecksLocked("This deployment does not allow choosing the selfie checks",
                                   details={"changed": changed})
            return modes, changed

        # One dropdown per check in Swagger: the signatures are built from kyc's check groups.
        check_params = [
            inspect.Parameter(f"check_{group}", inspect.Parameter.KEYWORD_ONLY, annotation=CheckMode,
                              default=Form(CheckMode(defaults[group]), description=CHECK_HELP[group]))
            for group in quality.CHECK_GROUPS
        ]
        request_param = inspect.Parameter("request", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Request)

        def selfie(request: Request, video: UploadFile, still: UploadFile | None, **checks: CheckMode) -> ModuleResult:
            modes, changed = chosen(checks)
            clip = _read(video, es.max_video_bytes, "video")
            still_bytes = _read(still, es.max_image_bytes, "still")
            still_image = decode_image(still_bytes) if still_bytes else None
            with frames(clip, es.selfie_sample_fps) as sampled:
                result = _engines(request).selfie(sampled, still_image, changed)
            result.data["check_modes"] = modes  # what this selfie was judged by, for MyID's record
            return result

        selfie.__signature__ = inspect.Signature([
            request_param,
            inspect.Parameter("video", inspect.Parameter.KEYWORD_ONLY, annotation=UploadFile, default=File(
                ..., description="Short front-camera clip, MP4 or WebM, not mirrored")),
            inspect.Parameter("still", inspect.Parameter.KEYWORD_ONLY, annotation=UploadFile | None, default=File(
                None, description="Optional: a photo taken right after the clip (sharper than a video frame)")),
            *check_params,
        ], return_annotation=ModuleResult)
        router.post("/selfie", response_model=ModuleResult, summary="Choose the selfie from a short clip",
                    description=SELFIE_DESCRIPTION, tags=["recorded video"])(selfie)

        def selfie_session(request: Request, **checks: CheckMode) -> dict:
            modes, changed = chosen(checks)
            return _engines(request).live_selfie_start(request.state.caller, changed, modes)

        selfie_session.__signature__ = inspect.Signature([request_param, *check_params])
        router.post("/selfie/sessions", summary="Live selfie: open a session", tags=["live camera"],
                    description=LIVE_SELFIE_DESCRIPTION)(selfie_session)

        @router.post("/selfie/sessions/{session_id}/frames", summary="Live selfie: one camera frame -> hints",
                     tags=["live camera"])
        def selfie_frame(request: Request, session_id: str,
                         file: UploadFile = File(..., description=FRAME_HELP)) -> dict:
            image = decode_image(_read(file, es.max_image_bytes, "file"))
            return _engines(request).live_selfie_frame(request.state.caller, session_id, image, still=False)

        @router.post("/selfie/sessions/{session_id}/still", summary="Live selfie: the photo, once READY_FOR_STILL",
                     tags=["live camera"])
        def selfie_still(request: Request, session_id: str, file: UploadFile = File(
                ..., description="A full-resolution photo from the same camera")) -> dict:
            image = decode_image(_read(file, es.max_image_bytes, "file"))
            return _engines(request).live_selfie_frame(request.state.caller, session_id, image, still=True)

        @router.get("/selfie/sessions/{session_id}/result", response_model=ModuleResult,
                    summary="Live selfie: the selfie and its token (session is then forgotten)", tags=["live camera"])
        def selfie_result(request: Request, session_id: str) -> ModuleResult:
            return _engines(request).live_selfie_result(request.state.caller, session_id)

    if "face_match" in on:
        @router.post("/face-match", response_model=ModuleResult, summary="Card face vs selfie", tags=["selfie checks"])
        def face_match(request: Request,
                       reference: UploadFile = File(..., description="The card portrait (from /ocr) or the card photo"),
                       selfie: UploadFile = File(..., description=SELFIE_HELP),
                       selfie_token: str = Form(..., description=TOKEN_HELP)) -> ModuleResult:
            return _engines(request).face_match(_read(reference, es.max_image_bytes, "reference"),
                                                _read(selfie, es.max_image_bytes, "selfie"), selfie_token)

    if "antispoof" in on:
        @router.post("/antispoof", response_model=ModuleResult, summary="Is the selfie a live person",
                     tags=["selfie checks"])
        def antispoof(request: Request, selfie: UploadFile = File(..., description=SELFIE_HELP),
                      selfie_token: str = Form(..., description=TOKEN_HELP)) -> ModuleResult:
            return _engines(request).antispoof(_read(selfie, es.max_image_bytes, "selfie"), selfie_token)

    if "liveness" in on:
        @router.post("/liveness/challenge", summary="Tasks for the person to do on video", tags=["recorded video"])
        def challenge(request: Request, task_count: int | None = Form(
                None, ge=1, le=5, description="How many tasks (1-5); empty = the configured default")) -> dict:
            return _engines(request).challenge(task_count)

        @router.post("/liveness", response_model=ModuleResult, summary="Check a recorded liveness clip",
                     tags=["recorded video"])
        def liveness(request: Request,
                     video: UploadFile = File(..., description="Clip of the person doing the challenge's tasks"),
                     selfie: UploadFile = File(..., description=SELFIE_HELP),
                     selfie_token: str = Form(..., description=TOKEN_HELP),
                     challenge_token: str = Form(..., description="`challenge_token` from /liveness/challenge"),
                     ) -> ModuleResult:
            clip = _read(video, es.max_video_bytes, "video")
            selfie_bytes = _read(selfie, es.max_image_bytes, "selfie")
            with frames(clip, es.liveness_sample_fps) as sampled:
                return _engines(request).liveness(sampled, selfie_bytes, selfie_token, challenge_token)

        @router.post("/liveness/sessions", summary="Live liveness: open a session on a selfie", tags=["live camera"],
                     description=LIVE_LIVENESS_DESCRIPTION)
        def liveness_session(request: Request, selfie: UploadFile = File(..., description=SELFIE_HELP),
                             selfie_token: str = Form(..., description=TOKEN_HELP),
                             task_count: int | None = Form(None, ge=1, le=5, description="How many tasks (1-5); "
                                                           "empty = the configured default")) -> dict:
            return _engines(request).live_liveness_start(
                request.state.caller, _read(selfie, es.max_image_bytes, "selfie"), selfie_token, task_count)

        @router.post("/liveness/sessions/{session_id}/frames", summary="Live liveness: one camera frame -> next step",
                     tags=["live camera"])
        def liveness_frame(request: Request, session_id: str,
                           file: UploadFile = File(..., description=FRAME_HELP)) -> dict:
            image = decode_image(_read(file, es.max_image_bytes, "file"))
            return _engines(request).live_liveness_frame(request.state.caller, session_id, image)

        @router.get("/liveness/sessions/{session_id}/result", response_model=ModuleResult,
                    summary="Live liveness: the verdict (session is then forgotten)", tags=["live camera"])
        def liveness_result(request: Request, session_id: str) -> ModuleResult:
            return _engines(request).live_liveness_result(request.state.caller, session_id)

    @router.get("/info", summary="What produces the answers: versions, models, thresholds", tags=["service"])
    def info(request: Request) -> dict:
        settings: Settings = request.app.state.settings
        return {
            "service": "myid-engine-service",
            "service_version": __version__,
            "kyc_version": _package_version("kyc"),
            "contract": PREFIX,
            "enabled": sorted(on),
            "modules": _module_versions(),
            "models": _model_hashes(str(settings.models_dir), tuple(_model_files(settings))),
            "thresholds": _thresholds(settings),
        }

    return router


# ---------------------------------------------------------------------- info

SECTIONS = ("ocr", "face_quality", "face_match", "antispoof", "liveness", "forensics")


def _thresholds(settings: Settings) -> dict:
    return {name: getattr(settings, name).model_dump(mode="json") for name in SECTIONS}


def _model_files(settings: Settings) -> list[str]:
    """Every model file the engines' settings name (antispoof's carry a
    `:scale` suffix)."""
    names: set[str] = set()

    def walk(value):
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, str) and ".onnx" in value:
            names.add(value.split(":")[0])

    walk(_thresholds(settings))
    return sorted(names)


@lru_cache(maxsize=8)
def _model_hashes(models_dir: str, names: tuple[str, ...]) -> dict:
    from pathlib import Path

    out = {}
    for name in names:
        path = Path(models_dir) / name
        if not path.is_file():
            out[name] = None
            continue
        digest = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        out[name] = digest.hexdigest()
    return out


def _module_versions() -> dict:
    import importlib

    out = {}
    for module in ("ocr", "face_capture", "face_match", "antispoof", "liveness", "forensics"):
        try:
            mod = importlib.import_module(f"kyc.modules.{module}.pipeline")
            out[module] = getattr(mod, "MODULE_VERSION", None)
        except Exception:  # an engine that cannot even import is reported, not fatal here
            out[module] = None
    return out


def _package_version(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def __getattr__(name: str):
    # `uvicorn engine_service.app:app` builds the app on first use, so
    # importing this module (tests) does not need the production settings.
    if name == "app":
        return create_app()
    raise AttributeError(name)
