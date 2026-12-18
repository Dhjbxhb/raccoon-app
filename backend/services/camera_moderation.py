"""
Server-side check for camera frames flagged on a partner's video.

The browser decides which frames to send. This module is the authority: a frame
counts only when a server-side check confirms it. Two checks exist:
- OpenAI moderation, used when OPENAI_API_KEY is set (covers sexual and violent content).
- NudeNet, a local ONNX model used when no key is set (nudity only, no account needed).

Frames are validated, checked in memory for one request, and never stored or logged.
"""

import asyncio
import base64
import binascii
import logging
import os
import threading
from typing import Optional, Tuple

from openai import AsyncOpenAI

from services.moderation_service import AI_TIMEOUT_SECONDS, MODERATION_MODEL, VIOLATION_FIELDS

logger = logging.getLogger(__name__)

FRAME_PREFIX = 'data:image/jpeg;base64,'
MAX_FRAME_BYTES = 300_000

STATUS_CONFIRMED = 'confirmed'
STATUS_CLEAR = 'clear'
STATUS_UNAVAILABLE = 'unavailable'
STATUS_INVALID = 'invalid'

# NudeNet classes that count as sexual nudity. Male chest exposure is left out
# because shirtless frames are common and not a violation.
NUDITY_CLASSES = frozenset({
    'FEMALE_GENITALIA_EXPOSED',
    'MALE_GENITALIA_EXPOSED',
    'ANUS_EXPOSED',
    'FEMALE_BREAST_EXPOSED',
})
NUDITY_MIN_SCORE = 0.6
NUDITY_CATEGORY = 'nudity'

_local_detector = None
_local_detector_lock = threading.Lock()


def _decode_frame(data_url: object) -> Optional[bytes]:
    """Return the JPEG bytes of a valid bounded data URL, or None."""
    if not isinstance(data_url, str) or not data_url.startswith(FRAME_PREFIX):
        return None
    payload = data_url[len(FRAME_PREFIX):]
    if not payload or len(payload) > MAX_FRAME_BYTES * 4 // 3 + 4:
        return None
    try:
        decoded = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None
    return decoded if 0 < len(decoded) <= MAX_FRAME_BYTES else None


def is_valid_frame(data_url: object) -> bool:
    """Accept only a bounded JPEG data URL with valid base64 content."""
    return _decode_frame(data_url) is not None


def _get_local_detector():
    """Load the NudeNet model once. Imported lazily so the server starts without it."""
    global _local_detector
    with _local_detector_lock:
        if _local_detector is None:
            from nudenet import NudeDetector
            _local_detector = NudeDetector()
        return _local_detector


def _detect_nudity(jpeg_bytes: bytes) -> bool:
    """Run NudeNet on in-memory bytes. CPU-bound: call through asyncio.to_thread."""
    detections = _get_local_detector().detect(jpeg_bytes)
    return any(
        d['class'] in NUDITY_CLASSES and d['score'] >= NUDITY_MIN_SCORE
        for d in detections
    )


class CameraVerifier:
    def __init__(self):
        self.api_key = os.environ.get('OPENAI_API_KEY')
        self._client = (
            AsyncOpenAI(api_key=self.api_key, timeout=AI_TIMEOUT_SECONDS, max_retries=0)
            if self.api_key else None
        )

    async def verify(self, data_url: object) -> Tuple[str, Optional[str]]:
        """Return (status, category). Only STATUS_CONFIRMED carries a category."""
        jpeg_bytes = _decode_frame(data_url)
        if jpeg_bytes is None:
            return STATUS_INVALID, None
        if self._client is None:
            return await self._verify_locally(jpeg_bytes)

        try:
            response = await asyncio.wait_for(
                self._client.moderations.create(
                    model=MODERATION_MODEL,
                    input=[{'type': 'image_url', 'image_url': {'url': data_url}}],
                ),
                timeout=AI_TIMEOUT_SECONDS + 2,
            )
            result = response.results[0]
        except Exception as e:
            # Log the error type only; the frame must not reach logs.
            logger.error('Camera verification unavailable (%s)', type(e).__name__)
            return STATUS_UNAVAILABLE, None

        if not result.flagged:
            return STATUS_CLEAR, None
        categories = result.categories.model_dump()
        category = next((name for name in VIOLATION_FIELDS if categories.get(name)), None)
        return (STATUS_CONFIRMED, category) if category else (STATUS_CLEAR, None)

    async def _verify_locally(self, jpeg_bytes: bytes) -> Tuple[str, Optional[str]]:
        try:
            nudity = await asyncio.wait_for(
                asyncio.to_thread(_detect_nudity, jpeg_bytes),
                timeout=AI_TIMEOUT_SECONDS + 2,
            )
        except Exception as e:
            # Log the error type only; the frame must not reach logs.
            logger.error('Local camera verification unavailable (%s)', type(e).__name__)
            return STATUS_UNAVAILABLE, None
        return (STATUS_CONFIRMED, NUDITY_CATEGORY) if nudity else (STATUS_CLEAR, None)


camera_verifier = CameraVerifier()
