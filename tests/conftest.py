"""Fakes for the engines: the service layer is tested without any model."""

from __future__ import annotations

import base64

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from kyc.core.config import AntiSpoofSettings, LivenessSettings, Settings
from kyc.core.face.detector import Face
from kyc.core.schemas import Decision, ModuleResult
from kyc.modules.face_capture.session import Capture
from kyc.modules.liveness.pipeline import LivenessPipeline
from kyc.modules.liveness.tasks import FrameMeasure

from engine_service.app import create_app
from engine_service.config import EngineSettings
from engine_service.engines import Engines

TOKEN = "t" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}
OTHER = "o" * 32
OTHER_AUTH = {"Authorization": f"Bearer {OTHER}"}
KEY = "k" * 40

FRONT = FrameMeasure(yaw=0.0, eye_openness=0.30, mouth_width=1.0, face_height=200.0)
FACE = Face(box=(240.0, 130.0, 400.0, 350.0), score=0.9,
            kps=np.array([[290, 210], [350, 210], [320, 240], [296, 268], [344, 268]], np.float32))


def m(**kw) -> FrameMeasure:
    return FrameMeasure(**{**FRONT.__dict__, **kw})


def frame(value: int = 128) -> np.ndarray:
    image = np.full((480, 640, 3), value, np.uint8)
    for k in range(240, 400, 8):
        image[130:350, k : k + 2] = 40
    return image


def jpeg(image: np.ndarray) -> bytes:
    return cv2.imencode(".jpg", image)[1].tobytes()


def write_video(path, frames: int, fps: float = 10.0, size=(320, 240)) -> bytes:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, size)
    for i in range(frames):
        writer.write(np.full((size[1], size[0], 3), (i * 7) % 255, np.uint8))
    writer.release()
    return path.read_bytes()


class FakeOcr:
    def __init__(self):
        self.calls = []

    def run_bytes(self, data, profile, *, return_portrait=False, return_card=False):
        self.calls.append((profile, return_portrait, return_card))
        return ModuleResult(module="ocr", decision=Decision.PASS, score=0.9,
                            data={"values": {"national_id": "0012345679"}})


class FakeCapturePipeline:
    """Qualifies after `ok_after` frames; accepts the still unless `reject_still`."""

    def __init__(self, ok_after=2, reject_still=False):
        self.ok_after, self.reject_still = ok_after, reject_still
        self.frames, self.stills = [], []
        self.state = "SEARCHING"
        self.capture = None
        self.discarded = []
        self.store = type("Store", (), {"discard": lambda _, sid: self.discarded.append(sid)})()

    def start(self, check_modes=None):
        self.check_modes = check_modes
        return type("S", (), {"session_id": "s1"})()

    def _fb(self, hints=()):
        return {"state": self.state, "hints": [{"code": c, "severity": "error", "message_en": c, "message_fa": c}
                                               for c in hints]}

    def submit_frame(self, sid, image):
        self.frames.append(image)
        if len(self.frames) >= self.ok_after:
            self.state = "READY_FOR_STILL"
            return self._fb()
        return self._fb(["face_too_small"])

    def submit_still(self, sid, image):
        self.stills.append(image)
        if self.reject_still:
            self.state = "SEARCHING"
            self.frames = []
            return self._fb(["still_face_mismatch"])
        self.state = "CAPTURED"
        self.capture = Capture(capture_id="cap-x", session_id=sid, jpeg=jpeg(image), face_box=FACE.box,
                               kps=FACE.kps, metrics={"sharpness": 150.0}, score=0.9)
        return self._fb()

    def result(self, sid, include_selfie=False):
        if self.state != "CAPTURED":
            from kyc.modules.face_capture.pipeline import SessionClosed

            raise SessionClosed("Capture session has not finished yet")
        return ModuleResult(module="face_quality", decision=Decision.PASS, score=0.9, data={
            "capture_id": "cap-x", "face_box": list(FACE.box), "metrics": {"sharpness": 150.0},
            "selfie_base64": base64.b64encode(self.capture.jpeg).decode()})

    def get_capture(self, capture_id):
        return self.capture if capture_id == "cap-x" else None


class FakeLookupEngine:
    """Face match / anti-spoof: records the selfie it found by id."""

    def __init__(self, lookup, module):
        self.lookup, self.module, self.seen = lookup, module, []

    def verify(self, *args):
        capture = self.lookup(args[-1])
        assert capture is not None, "the selfie must be held during the call"
        self.seen.append(capture)
        return ModuleResult(module=self.module, decision=Decision.PASS, score=0.8, data={"capture_id": args[-1]})


class Script:
    """One scripted measurement per frame (None = no face); the last repeats."""

    def __init__(self, measures):
        self.measures, self.i = list(measures), 0

    def peek(self):
        return self.measures[min(self.i, len(self.measures) - 1)]

    def next(self):
        out = self.peek()
        self.i += 1
        return out


class FakeDetector:
    def __init__(self, script):
        self.script = script

    def detect(self, image, conf_threshold=0.5):
        return [] if self.script.peek() is None else [FACE]


class FakeLandmarker:
    def landmarks(self, image, face):
        return np.zeros((106, 2), np.float32)


class FakeEmbedder:
    def embed(self, image, face):
        return np.array([1.0, 0.0])


class FakeSpoof:
    scale, name = 4.0, "fake"

    def live_probabilities(self, crops):
        return np.full(len(crops), 0.9)


class InOrder:
    def sample(self, population, k):
        return list(population)[:k]


class World:
    """The service with fake engines, and everything a test may inspect."""

    def __init__(self, tmp_path):
        self.settings = Settings(liveness=LivenessSettings(task_pool=["BLINK", "SMILE", "TURN_LEFT"],
                                                           tasks_per_session=2),
                                 antispoof=AntiSpoofSettings(), models_dir=tmp_path / "models")
        self.engine_settings = EngineSettings(service_tokens={"myid-api": TOKEN, "other": OTHER}, signing_key=KEY)
        self.ocr = FakeOcr()
        self.capture = FakeCapturePipeline()
        self.lookups: dict[str, FakeLookupEngine] = {}
        self.script = Script([FRONT])

    def liveness(self, lookup):
        p = LivenessPipeline(self.settings, capture_lookup=lookup,
                             detector_factory=lambda: FakeDetector(self.script),
                             landmarker_factory=FakeLandmarker, embedder_factory=FakeEmbedder,
                             antispoof_factory=lambda: [FakeSpoof()], rng=InOrder())
        p._measure = lambda face, landmarks: self.script.next()
        return p

    def engines(self) -> Engines:
        def lookup_engine(module):
            def make(lookup):
                self.lookups[module] = FakeLookupEngine(lookup, module)
                return self.lookups[module]
            return make

        return Engines(self.settings, self.engine_settings.checked(), ocr=lambda: self.ocr, forensics=lambda: None,
                       face_match=lookup_engine("face_match"), antispoof=lookup_engine("antispoof"),
                       capture=lambda: self.capture, liveness=self.liveness, rng=InOrder())

    def client(self) -> TestClient:
        self.app = create_app(self.engine_settings, self.settings, self.engines())
        return TestClient(self.app)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def client(world):
    return world.client()
