"""The engines driven statelessly: documents, selfie, its token, liveness on video."""

from __future__ import annotations

import base64

from engine_service import tokens

from .conftest import AUTH, FRONT, KEY, FakeCapturePipeline, Script, frame, jpeg, m, write_video


def selfie(client, tmp_path, **files):
    video = write_video(tmp_path / "selfie.mp4", frames=20)
    response = client.post("/internal/v1/selfie", headers=AUTH,
                           files={"video": ("v.mp4", video, "video/mp4"), **files})
    assert response.status_code == 200, response.text
    return response.json()


def selfie_files(result):
    image = base64.b64decode(result["data"]["selfie_base64"])
    return {"selfie": ("s.jpg", image, "image/jpeg")}, {"selfie_token": result["data"]["selfie_token"]}


# ---------------------------------------------------------------------- documents


def test_ocr_returns_the_portrait_by_default(client, world):
    r = client.post("/internal/v1/ocr", headers=AUTH, files={"file": ("c.jpg", jpeg(frame()), "image/jpeg")},
                    data={"profile": "iq_national_card_front"})
    assert r.status_code == 200 and r.json()["module"] == "ocr"
    assert world.ocr.calls == [("iq_national_card_front", True, False)]  # MyID needs it for face match


def test_files_over_the_limit_are_refused_before_decoding(world):
    world.engine_settings = world.engine_settings.model_copy(update={"max_image_bytes": 1000})
    client = world.client()
    r = client.post("/internal/v1/ocr", headers=AUTH, files={"file": ("c.jpg", b"x" * 1001, "image/jpeg")})
    assert r.status_code == 413 and r.json()["error"] == "payload_too_large"
    assert world.ocr.calls == []


def test_forensics_switched_off_says_so(client):
    r = client.post("/internal/v1/forensics", headers=AUTH, files={"file": ("c.jpg", jpeg(frame()), "image/jpeg")})
    assert r.status_code == 503 and r.json()["error"] == "model_not_available"


# ---------------------------------------------------------------------- selfie


def test_a_clip_gives_a_selfie_with_a_token(client, world, tmp_path):
    result = selfie(client, tmp_path)
    assert result["decision"] == "pass" and "capture_id" not in result["data"]
    claims = tokens.verify(result["data"]["selfie_token"], "selfie", [KEY], 60)
    assert claims["sha256"] == tokens.sha256(base64.b64decode(result["data"]["selfie_base64"]))
    assert claims["box"] == [240.0, 130.0, 400.0, 350.0]
    assert len(world.capture.frames) == 2 and result["data"]["still_used"] is False


def test_the_still_photo_is_used_when_sent(client, world, tmp_path):
    still = jpeg(frame(90))
    result = selfie(client, tmp_path, still=("still.jpg", still, "image/jpeg"))
    assert result["data"]["still_used"] is True and world.capture.stills[0].mean() < 100


def test_no_usable_selfie_says_what_went_wrong(world, tmp_path):
    world.capture = FakeCapturePipeline(ok_after=1000)
    result = selfie(world.client(), tmp_path)
    assert result["decision"] == "fail"
    assert [r["code"] for r in result["reasons"]] == ["no_usable_selfie", "face_too_small"]


# ---------------------------------------------------------------------- selfie checks


def test_face_match_and_antispoof_take_the_selfie_with_its_token(client, world, tmp_path):
    files, form = selfie_files(selfie(client, tmp_path))
    r = client.post("/internal/v1/face-match", headers=AUTH, data=form,
                    files={"reference": ("p.jpg", jpeg(frame()), "image/jpeg"), **files})
    assert r.status_code == 200 and "capture_id" not in r.json()["data"]
    seen = world.lookups["face_match"].seen[0]
    assert seen.face_box == (240.0, 130.0, 400.0, 350.0) and seen.metrics == {"sharpness": 150.0}
    assert client.post("/internal/v1/antispoof", headers=AUTH, data=form, files=files).status_code == 200
    assert len(world.app.state.engines.captures) == 0  # nothing kept after the request


def test_a_selfie_that_did_not_pass_the_checks_is_refused(client, world, tmp_path):
    files, form = selfie_files(selfie(client, tmp_path))
    other = {"selfie": ("s.jpg", jpeg(frame(30)), "image/jpeg")}
    r = client.post("/internal/v1/antispoof", headers=AUTH, data=form, files=other)
    assert r.status_code == 422 and r.json()["error"] == "selfie_token_invalid"
    forged = {"selfie_token": tokens.sign("selfie", {"sha256": "x"}, "f" * 40)}
    assert client.post("/internal/v1/antispoof", headers=AUTH, data=forged, files=files).status_code == 422
    assert "antispoof" not in world.lookups or world.lookups["antispoof"].seen == []


# ---------------------------------------------------------------------- liveness


def liveness(client, tmp_path, frames=20, fps=10.0, challenge=None):
    files, form = selfie_files(selfie(client, tmp_path))
    challenge = challenge or client.post("/internal/v1/liveness/challenge", headers=AUTH).json()["challenge_token"]
    video = write_video(tmp_path / "live.mp4", frames=frames, fps=fps)
    return client.post("/internal/v1/liveness", headers=AUTH,
                       data={**form, "challenge_token": challenge},
                       files={"video": ("l.mp4", video, "video/mp4"), **files})


def test_the_challenge_comes_before_the_recording(client):
    c = client.post("/internal/v1/liveness/challenge", headers=AUTH, data={"task_count": 1}).json()
    assert [t["task"] for t in c["tasks"]] == ["BLINK"] and c["tasks"][0]["instruction_fa"]
    assert tokens.verify(c["challenge_token"], "challenge", [KEY], 60)["tasks"] == ["BLINK"]


def test_a_person_doing_the_tasks_on_video_passes(client, world, tmp_path):
    world.script = Script([FRONT, FRONT, m(eye_openness=0.1), FRONT, m(mouth_width=1.2)])  # baseline, blink, smile
    r = liveness(client, tmp_path)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"] == "pass" and body["data"]["state"] == "VERIFIED"
    assert [t["task"] for t in body["data"]["tasks"]] == ["BLINK", "SMILE"]  # the challenge's tasks


def test_a_clip_that_ends_early_fails(client, world, tmp_path):
    world.script = Script([FRONT])
    body = liveness(client, tmp_path).json()
    assert body["decision"] == "fail" and [r["code"] for r in body["reasons"]] == ["video_ended"]


def test_time_limits_follow_the_video_not_the_processing(client, world, tmp_path):
    world.script = Script([FRONT])  # never blinks; the clip lasts 12 s, the limit is 8 s
    body = liveness(client, tmp_path, frames=120, fps=10.0).json()
    assert [r["code"] for r in body["reasons"]] == ["task_timeout"]


def test_a_forged_challenge_is_refused(client, tmp_path):
    forged = tokens.sign("challenge", {"tasks": ["BLINK"]}, "f" * 40)
    r = liveness(client, tmp_path, challenge=forged)
    assert r.status_code == 422 and r.json()["error"] == "challenge_token_invalid"


def test_profile_is_a_list_with_a_default(world):
    world.engine_settings = world.engine_settings.model_copy(update={"docs": True})
    client = world.client()
    schema = client.get("/openapi.json").json()
    ref = schema["paths"]["/internal/v1/ocr"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]["$ref"]
    profile = schema["components"]["schemas"][ref.split("/")[-1]]["properties"]["profile"]
    enum = schema["components"]["schemas"][profile["$ref"].split("/")[-1]]["enum"] if "$ref" in profile else profile["enum"]
    assert enum[0] == "ir_national_card_front" and "iq_national_card_front" in enum
    r = client.post("/internal/v1/ocr", headers=AUTH, files={"file": ("c.jpg", jpeg(frame()), "image/jpeg")},
                    data={"profile": "nope"})
    assert r.status_code == 422 and world.ocr.calls == []
    client.post("/internal/v1/ocr", headers=AUTH, files={"file": ("c.jpg", jpeg(frame()), "image/jpeg")})
    assert world.ocr.calls == [("ir_national_card_front", True, False)]


def test_myid_chooses_the_selfie_checks(client, world, tmp_path):
    video = write_video(tmp_path / "selfie.mp4", frames=20)
    r = client.post("/internal/v1/selfie", headers=AUTH, files={"video": ("v.mp4", video, "video/mp4")},
                    data={"check_background": "off", "check_gaze": "info"})
    assert r.status_code == 200, r.text
    assert world.capture.check_modes == {"background": "off", "gaze": "info"}  # only what differs from the defaults
    modes = r.json()["data"]["check_modes"]
    assert modes["background"] == "off" and modes["sharpness"] == "block" and modes["even_lighting"] == "info"
    bad = client.post("/internal/v1/selfie", headers=AUTH, files={"video": ("v.mp4", video, "video/mp4")},
                      data={"check_background": "maybe"})
    assert bad.status_code == 422


def test_the_checks_can_be_locked_per_deployment(world, tmp_path):
    world.engine_settings = world.engine_settings.model_copy(update={"check_overrides": False})
    client = world.client()
    video = write_video(tmp_path / "selfie.mp4", frames=20)
    r = client.post("/internal/v1/selfie", headers=AUTH, files={"video": ("v.mp4", video, "video/mp4")},
                    data={"check_background": "off"})
    assert r.status_code == 403 and r.json()["error"] == "checks_locked"
    ok = client.post("/internal/v1/selfie", headers=AUTH, files={"video": ("v.mp4", video, "video/mp4")})
    assert ok.status_code == 200  # the defaults are always fine


def test_the_real_capture_pipeline_accepts_the_chosen_checks():
    from kyc.core.config import Settings

    from engine_service.config import EngineSettings
    from engine_service.engines import build

    engines = build(Settings(), EngineSettings(service_tokens={"a": "t" * 32}, signing_key=KEY).checked())
    session = engines._capture_factory().start({"background": "off"})  # no ChecksLocked
    assert session.check_modes == {"background": "off"}
