"""Auth, config, tokens and video reading (spec §4, §5.4, §6)."""

from __future__ import annotations

import os

import pytest

from engine_service import tokens
from engine_service.config import ConfigError, EngineSettings
from engine_service.errors import VideoTooLong, VideoUnreadable
from engine_service.video import sampled_frames

from .conftest import AUTH, KEY, write_video

# ---------------------------------------------------------------------- auth


def test_internal_routes_need_a_service_token(client):
    assert client.get("/health").json() == {"status": "ok"}  # the platform's probe needs none
    assert client.get("/internal/v1/info").status_code == 401
    assert client.get("/internal/v1/info", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/internal/v1/info", headers={"Authorization": "t" * 32}).status_code == 401  # no "Bearer"
    denied = client.post("/internal/v1/liveness/challenge")
    assert denied.status_code == 401 and denied.json()["error"] == "unauthorized"


def test_info_says_what_produces_the_answers(client):
    info = client.get("/internal/v1/info", headers=AUTH).json()
    assert info["contract"] == "/internal/v1" and info["service_version"] == "0.1.0"
    assert info["modules"]["liveness"] and info["thresholds"]["face_match"]["accept_above"] > 0
    assert "buffalo_l_w600k_r50.onnx" in info["models"]  # named by the settings, hashed when present


def test_no_swagger_or_browser_surface_by_default(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
    pre = client.options("/internal/v1/info", headers={"Origin": "https://evil.example",
                                                       "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in pre.headers


def test_the_request_id_is_kept_for_tracing(client):
    response = client.get("/internal/v1/info", headers={**AUTH, "X-Request-Id": "case-42-step-3"})
    assert response.headers["X-Request-Id"] == "case-42-step-3"
    assert client.get("/health").headers["X-Request-Id"]


def test_ready_lists_missing_models(client):
    ready = client.get("/ready")
    assert ready.status_code == 503 and "buffalo_l_det_10g.onnx" in ready.json()["missing_models"]


def test_the_service_refuses_to_start_unprotected():
    with pytest.raises(ConfigError):
        EngineSettings().checked()  # no tokens, no key
    with pytest.raises(ConfigError):
        EngineSettings(service_tokens={"myid-api": "t" * 32}, signing_key="short").checked()
    with pytest.raises(ConfigError):
        EngineSettings(service_tokens={"myid-api": "short"}, signing_key=KEY).checked()
    with pytest.raises(ConfigError):
        EngineSettings(service_tokens={"myid-api": "t" * 32}, signing_key=KEY, enabled=["ocr", "nope"]).checked()
    dev = EngineSettings(dev=True).checked()
    assert dev.service_tokens == {"dev": "dev"} and len(dev.signing_key) >= 32


def test_a_replica_serves_only_its_groups(world):
    world.engine_settings = world.engine_settings.model_copy(update={"enabled": ["ocr"]})
    client = world.client()
    assert client.post("/internal/v1/liveness/challenge", headers=AUTH).status_code == 404
    assert client.get("/internal/v1/info", headers=AUTH).json()["enabled"] == ["ocr"]


# ---------------------------------------------------------------------- tokens


def test_a_token_round_trips():
    token = tokens.sign("selfie", {"sha256": "abc"}, KEY, now=1000)
    assert tokens.verify(token, "selfie", [KEY], 60, now=1030)["sha256"] == "abc"


@pytest.mark.parametrize("change", ["tamper", "wrong_key", "expired", "kind", "garbage"])
def test_a_bad_token_is_refused(change):
    token = tokens.sign("selfie", {"sha256": "abc"}, KEY, now=1000)
    keys, now, kind = [KEY], 1030, "selfie"
    if change == "tamper":
        body, mac = token.split(".")
        token = tokens._b64(tokens._unb64(body).replace(b"abc", b"abd")) + "." + mac
    elif change == "wrong_key":
        keys = ["x" * 40]
    elif change == "expired":
        now = 1000 + 61
    elif change == "kind":
        kind = "challenge"
    else:
        token = "not-a-token"
    with pytest.raises(tokens.TokenError):
        tokens.verify(token, kind, keys, 60, now=now)


def test_a_previous_key_still_verifies_during_rotation():
    old = tokens.sign("challenge", {"tasks": ["BLINK"]}, "o" * 40, now=1000)
    assert tokens.verify(old, "challenge", [KEY, "o" * 40], 60, now=1001)["tasks"] == ["BLINK"]


# ---------------------------------------------------------------------- video


def test_a_clip_is_sampled_on_its_own_clock(tmp_path):
    data = write_video(tmp_path / "in.mp4", frames=30, fps=10.0, size=(1600, 1200))
    with sampled_frames(data, fps=4.0, max_seconds=20, max_side=800, temp_dir=str(tmp_path)) as frames:
        got = list(frames)
    times = [t for t, _ in got]
    assert times[0] == 0.0 and all(b - a >= 0.2 for a, b in zip(times, times[1:], strict=False))
    assert 10 <= len(got) <= 13  # 3 s at 4 fps
    assert max(got[0][1].shape[:2]) == 800  # downscaled


def test_the_temporary_file_is_always_deleted(tmp_path):
    temp = tmp_path / "t"
    temp.mkdir()
    data = write_video(tmp_path / "in.mp4", frames=40, fps=10.0)
    with pytest.raises(VideoTooLong), sampled_frames(data, fps=5, max_seconds=1.0, max_side=800,
                                                     temp_dir=str(temp)) as frames:
        list(frames)
    with pytest.raises(VideoUnreadable), sampled_frames(b"not a video", fps=5, max_seconds=20, max_side=800,
                                                        temp_dir=str(temp)) as frames:
        list(frames)
    assert os.listdir(temp) == []


def test_swagger_in_development_has_the_token_button(world):
    world.engine_settings = world.engine_settings.model_copy(update={"docs": True})
    schema = world.client().get("/openapi.json").json()
    assert schema["components"]["securitySchemes"]["ServiceToken"]["scheme"] == "bearer"
    assert schema["paths"]["/internal/v1/selfie"]["post"]["security"] == [{"ServiceToken": []}]
