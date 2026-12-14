"""Live camera sessions (spec §5.5): the web SDK's path through MyID."""

from __future__ import annotations

import base64

from engine_service import tokens

from .conftest import AUTH, FRONT, KEY, OTHER_AUTH, Script, frame, jpeg, m

FRAME = {"file": ("f.jpg", jpeg(frame()), "image/jpeg")}
S = "/internal/v1/selfie/sessions"
L = "/internal/v1/liveness/sessions"


def live_selfie(client, **checks):
    opened = client.post(S, headers=AUTH, data=checks)
    assert opened.status_code == 200, opened.text
    sid = opened.json()["session_id"]
    states = [client.post(f"{S}/{sid}/frames", headers=AUTH, files=FRAME).json()["state"] for _ in range(2)]
    still = client.post(f"{S}/{sid}/still", headers=AUTH, files=FRAME).json()
    return sid, states, still


def test_a_live_selfie_streams_hints_then_gives_the_selfie_with_its_token(client, world):
    sid, states, still = live_selfie(client, check_background="off")
    assert states == ["SEARCHING", "READY_FOR_STILL"] and still["state"] == "CAPTURED"
    assert "capture_id" not in still
    assert world.capture.check_modes == {"background": "off"}
    result = client.get(f"{S}/{sid}/result", headers=AUTH).json()
    claims = tokens.verify(result["data"]["selfie_token"], "selfie", [KEY], 60)
    assert claims["sha256"] == tokens.sha256(base64.b64decode(result["data"]["selfie_base64"]))
    assert result["data"]["check_modes"]["background"] == "off"
    assert world.capture.discarded == [sid]  # nothing biometric stays in the engine
    assert client.get(f"{S}/{sid}/result", headers=AUTH).status_code == 404


def test_the_hints_say_what_to_fix(client):
    sid = client.post(S, headers=AUTH).json()["session_id"]
    first = client.post(f"{S}/{sid}/frames", headers=AUTH, files=FRAME).json()
    assert [h["code"] for h in first["hints"]] == ["face_too_small"]


def test_the_result_waits_for_the_selfie(client):
    sid = client.post(S, headers=AUTH).json()["session_id"]
    assert client.get(f"{S}/{sid}/result", headers=AUTH).status_code == 409


def test_a_session_belongs_to_the_caller_that_opened_it(client):
    sid = client.post(S, headers=AUTH).json()["session_id"]
    assert client.post(f"{S}/{sid}/frames", headers=OTHER_AUTH, files=FRAME).status_code == 404
    assert client.get(f"{S}/{sid}/result", headers=OTHER_AUTH).status_code == 404
    assert client.post(f"{S}/nope/frames", headers=AUTH, files=FRAME).status_code == 404


def selfie_of(client):
    sid, _, _ = live_selfie(client)
    data = client.get(f"{S}/{sid}/result", headers=AUTH).json()["data"]
    return {"selfie": ("s.jpg", base64.b64decode(data["selfie_base64"]), "image/jpeg")}, {"selfie_token": data["selfie_token"]}


def test_live_liveness_guides_task_by_task(client, world):
    world.script = Script([FRONT, FRONT, m(eye_openness=0.1), FRONT, m(mouth_width=1.2)])  # baseline, blink, smile
    files, form = selfie_of(client)
    opened = client.post(L, headers=AUTH, data=form, files=files).json()
    assert [t["task"] for t in opened["tasks"]] == ["BLINK", "SMILE"] and opened["first_instruction_fa"]
    lid = opened["session_id"]
    steps = [client.post(f"{L}/{lid}/frames", headers=AUTH, files=FRAME).json() for _ in range(5)]
    assert steps[1]["state"] == "RUNNING" and steps[1]["step"] == "BLINK" and steps[1]["instruction_fa"]
    assert steps[-1]["state"] == "VERIFIED"
    result = client.get(f"{L}/{lid}/result", headers=AUTH).json()
    assert result["decision"] == "pass" and "capture_id" not in result["data"]
    assert client.get(f"{L}/{lid}/result", headers=AUTH).status_code == 404  # forgotten


def test_live_liveness_needs_a_selfie_the_engine_approved(client):
    forged = {"selfie_token": tokens.sign("selfie", {"sha256": "x"}, "f" * 40)}
    r = client.post(L, headers=AUTH, data=forged, files={"selfie": ("s.jpg", jpeg(frame()), "image/jpeg")})
    assert r.status_code == 422 and r.json()["error"] == "selfie_token_invalid"


def test_live_liveness_belongs_to_its_caller(client):
    files, form = selfie_of(client)
    lid = client.post(L, headers=AUTH, data=form, files=files).json()["session_id"]
    assert client.post(f"{L}/{lid}/frames", headers=OTHER_AUTH, files=FRAME).status_code == 404


def test_the_myid_stand_in_exists_only_in_development(client, world):
    assert client.get("/dev/").status_code == 404
    assert client.post("/dev/myid/selfie/sessions").status_code == 404
    world.engine_settings = world.engine_settings.model_copy(update={"dev": True})
    dev = world.client()
    assert "MyIdKyc" in dev.get("/dev/").text
    assert "export async function selfie" in dev.get("/dev/sdk/myid-kyc.js").text


def test_the_stand_in_keeps_the_selfie_from_the_browser(world):
    world.engine_settings = world.engine_settings.model_copy(update={"dev": True})
    client = world.client()
    sid = client.post("/dev/myid/selfie/sessions", json={"checks": {"background": "off"}}).json()["session_id"]
    for _ in range(2):
        client.post(f"/dev/myid/selfie/sessions/{sid}/frames", files=FRAME)
    client.post(f"/dev/myid/selfie/sessions/{sid}/still", files=FRAME)
    result = client.get(f"/dev/myid/selfie/sessions/{sid}/result").json()
    assert "selfie_token" not in result["data"] and "selfie_base64" not in result["data"]
    assert result["antispoof"]["decision"] == "pass"
    assert world.capture.check_modes == {"background": "off"}
    opened = client.post("/dev/myid/liveness/sessions")
    assert opened.status_code == 200 and opened.json()["tasks"]
