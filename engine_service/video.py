"""Reading a recorded clip as timed frames (spec §5.4).

OpenCV reads videos from a path, so the clip is written to a private
temporary file and deleted when reading ends - also on errors. Frames are
sampled at a fixed rate on the video's own clock and downscaled, and are
yielded one at a time: a 20 s 1080p clip is never held in memory whole.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Iterator

import cv2
import numpy as np

from .errors import VideoTooLong, VideoUnreadable

DEFAULT_FPS = 30.0


@contextlib.contextmanager
def sampled_frames(
    data: bytes, *, fps: float, max_seconds: float, max_side: int, temp_dir: str | None = None
) -> Iterator[Iterator[tuple[float, np.ndarray]]]:
    """`with sampled_frames(...) as frames: for t, image in frames: ...` where
    `t` is seconds from the start of the clip."""
    fd, path = tempfile.mkstemp(suffix=".video", dir=temp_dir)
    cap = None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            raise VideoUnreadable("The video could not be decoded (expected MP4 or WebM)",
                                  message_fa="ویدیو قابل خواندن نیست")
        yield _frames(cap, fps, max_seconds, max_side)
    finally:
        if cap is not None:
            cap.release()
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)


def _frames(cap: cv2.VideoCapture, fps: float, max_seconds: float, max_side: int):
    native_fps = cap.get(cv2.CAP_PROP_FPS)
    if not native_fps or native_fps <= 0 or native_fps > 240:
        native_fps = DEFAULT_FPS
    step = 1.0 / fps
    next_t = 0.0
    last_t = -1.0
    index = -1
    yielded = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        index += 1
        t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
        # Some WebM files have no usable frame times: count frames instead.
        if t <= last_t or (t == 0.0 and index > 0):
            t = index / native_fps
        last_t = t
        if t > max_seconds:
            raise VideoTooLong(f"The video is longer than {max_seconds:g} s",
                               details={"max_seconds": max_seconds},
                               message_fa=f"ویدیو بیش از {max_seconds:g} ثانیه است")
        if t + 1e-6 < next_t:
            continue
        next_t = t + step
        yielded += 1
        yield round(t, 3), _limit(frame, max_side)
    if yielded == 0:
        raise VideoUnreadable("The video has no frames", message_fa="ویدیو هیچ تصویری ندارد")


def _limit(image: np.ndarray, max_side: int) -> np.ndarray:
    h, w = image.shape[:2]
    side = max(h, w)
    if side <= max_side:
        return image
    scale = max_side / side
    return cv2.resize(image, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
