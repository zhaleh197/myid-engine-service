"""Development only (ENGINE_DEV=true): a stand-in for MyID's backend, so the
web SDK can be tried end to end on one machine.

    /dev/                 the SDK test page
    /dev/sdk/myid-kyc.js  the SDK
    /dev/myid/...         what MyID's public API would do: forward each call
                          to the engines and keep the selfie between steps

Never mounted outside development: it has no authentication at all.
"""

from __future__ import annotations

import base64
from pathlib import Path

from fastapi import APIRouter, Body, File, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from kyc.core.imaging import decode_image
from kyc.modules.face_capture import quality

from .errors import LiveSessionNotFound, PayloadTooLarge

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "sdk" / "web"
CALLER = "dev-myid"


def router(settings, max_image_bytes: int) -> APIRouter:
    r = APIRouter(prefix="/dev", include_in_schema=False)
    defaults = quality.resolve_modes(settings.face_quality.check_modes)

    def engines(request: Request):
        return request.app.state.engines

    def kept(request: Request) -> dict:
        if not hasattr(request.app.state, "dev_myid"):
            request.app.state.dev_myid = {}
        return request.app.state.dev_myid

    async def image(file: UploadFile):
        data = await file.read(max_image_bytes + 1)
        if len(data) > max_image_bytes:
            raise PayloadTooLarge(f"file is larger than {max_image_bytes} bytes")
        return decode_image(data)

    @r.get("/", response_class=HTMLResponse)
    def page() -> FileResponse:
        return FileResponse(SDK / "demo.html")

    @r.get("/sdk/myid-kyc.js")
    def sdk() -> FileResponse:
        return FileResponse(SDK / "myid-kyc.js", media_type="text/javascript")

    # --------------------------------------------------------------- selfie

    @r.post("/myid/selfie/sessions")
    def selfie_start(request: Request, body: dict | None = Body(None)) -> dict:
        # MyID's policy picks the checks; the test page sends them to play with.
        chosen = {g: m for g, m in ((body or {}).get("checks") or {}).items() if g in defaults}
        modes = {**defaults, **chosen}
        changed = {g: m for g, m in modes.items() if m != defaults[g]}
        return engines(request).live_selfie_start(CALLER, changed, modes)

    @r.post("/myid/selfie/sessions/{sid}/frames")
    async def selfie_frame(request: Request, sid: str, file: UploadFile = File(...)) -> dict:
        return engines(request).live_selfie_frame(CALLER, sid, await image(file), still=False)

    @r.post("/myid/selfie/sessions/{sid}/still")
    async def selfie_still(request: Request, sid: str, file: UploadFile = File(...)) -> dict:
        return engines(request).live_selfie_frame(CALLER, sid, await image(file), still=True)

    @r.get("/myid/selfie/sessions/{sid}/result")
    def selfie_result(request: Request, sid: str) -> dict:
        result = engines(request).live_selfie_result(CALLER, sid).model_dump(mode="json")
        data = result["data"]
        selfie_b64, token = data.pop("selfie_base64", None), data.pop("selfie_token", None)
        if selfie_b64 and token:
            # What MyID does: keep the selfie and its token with the case; the browser gets neither.
            kept(request)["selfie"] = (base64.b64decode(selfie_b64), token)
            anti = engines(request).antispoof(base64.b64decode(selfie_b64), token)
            result["antispoof"] = {"decision": anti.decision.value, "score": anti.score,
                                   "reasons": [x.code for x in anti.reasons]}
            data["preview"] = "data:image/jpeg;base64," + selfie_b64  # the test page shows it; MyID need not
        return result

    # --------------------------------------------------------------- liveness

    @r.post("/myid/liveness/sessions")
    def liveness_start(request: Request) -> dict:
        selfie = kept(request).get("selfie")
        if selfie is None:
            raise LiveSessionNotFound("Take the selfie first", message_fa="اول سلفی بگیرید")
        return engines(request).live_liveness_start(CALLER, selfie[0], selfie[1], None)

    @r.post("/myid/liveness/sessions/{sid}/frames")
    async def liveness_frame(request: Request, sid: str, file: UploadFile = File(...)) -> dict:
        return engines(request).live_liveness_frame(CALLER, sid, await image(file))

    @r.get("/myid/liveness/sessions/{sid}/result")
    def liveness_result(request: Request, sid: str) -> dict:
        return engines(request).live_liveness_result(CALLER, sid).model_dump(mode="json")

    return r
