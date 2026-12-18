import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import ban_service, camera_moderation, moderation_enforcement
from services.camera_moderation import (
    FRAME_PREFIX,
    MAX_FRAME_BYTES,
    STATUS_CLEAR,
    STATUS_CONFIRMED,
    STATUS_INVALID,
    STATUS_UNAVAILABLE,
    CameraVerifier,
    is_valid_frame,
)


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

SMALL_FRAME = FRAME_PREFIX + base64.b64encode(b'synthetic-jpeg-bytes').decode()


def _response(flagged, **categories):
    fields = dict(
        sexual=False, sexual_minors=False, harassment=False, harassment_threatening=False,
        hate=False, hate_threatening=False, violence=False, violence_graphic=False,
    )
    fields.update(categories)
    return SimpleNamespace(results=[SimpleNamespace(
        flagged=flagged, categories=SimpleNamespace(model_dump=lambda: fields),
    )])


def _verifier_with(monkeypatch, create=None):
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    verifier = CameraVerifier()
    if create is not None:
        verifier.api_key = 'synthetic-key'
        verifier._client = SimpleNamespace(moderations=SimpleNamespace(create=create))
    return verifier


# --- Frame validation -------------------------------------------------------

def test_valid_small_jpeg_frame_is_accepted():
    assert is_valid_frame(SMALL_FRAME)


@pytest.mark.parametrize('value', [
    None,
    123,
    'data:image/png;base64,' + base64.b64encode(b'x').decode(),
    FRAME_PREFIX + '***not base64***',
    FRAME_PREFIX,
])
def test_invalid_frames_are_rejected(value):
    assert not is_valid_frame(value)


def test_oversized_frame_is_rejected():
    assert not is_valid_frame(FRAME_PREFIX + base64.b64encode(b'x' * (MAX_FRAME_BYTES + 1)).decode())


# --- Verifier outcomes -----------------------------------------------------------

class _FakeDetector:
    def __init__(self, detections=None, error=None):
        self.detections = detections or []
        self.error = error
        self.received = None

    def detect(self, image):
        self.received = image
        if self.error:
            raise self.error
        return self.detections


def _local(monkeypatch, detector):
    monkeypatch.setattr(camera_moderation, '_get_local_detector', lambda: detector)


async def test_verifier_without_key_reports_unavailable_when_model_fails(monkeypatch):
    _local(monkeypatch, _FakeDetector(error=RuntimeError('model missing')))
    verifier = _verifier_with(monkeypatch)
    assert await verifier.verify(SMALL_FRAME) == (STATUS_UNAVAILABLE, None)


async def test_local_nudity_above_threshold_is_confirmed(monkeypatch):
    detector = _FakeDetector([{'class': 'FEMALE_BREAST_EXPOSED', 'score': 0.9, 'box': [0, 0, 1, 1]}])
    _local(monkeypatch, detector)
    verifier = _verifier_with(monkeypatch)
    assert await verifier.verify(SMALL_FRAME) == (STATUS_CONFIRMED, 'nudity')
    assert detector.received == b'synthetic-jpeg-bytes'


async def test_local_low_score_or_non_nudity_class_is_clear(monkeypatch):
    _local(monkeypatch, _FakeDetector([
        {'class': 'MALE_GENITALIA_EXPOSED', 'score': 0.3, 'box': [0, 0, 1, 1]},
        {'class': 'FEET_EXPOSED', 'score': 0.99, 'box': [0, 0, 1, 1]},
        {'class': 'MALE_BREAST_EXPOSED', 'score': 0.99, 'box': [0, 0, 1, 1]},
    ]))
    verifier = _verifier_with(monkeypatch)
    assert await verifier.verify(SMALL_FRAME) == (STATUS_CLEAR, None)


async def test_local_path_rejects_invalid_frame_before_detection(monkeypatch):
    detector = _FakeDetector()
    _local(monkeypatch, detector)
    verifier = _verifier_with(monkeypatch)
    assert await verifier.verify('not a frame') == (STATUS_INVALID, None)
    assert detector.received is None


async def test_verifier_rejects_invalid_frame_before_any_request(monkeypatch):
    create = AsyncMock()
    verifier = _verifier_with(monkeypatch, create)
    assert await verifier.verify('not a frame') == (STATUS_INVALID, None)
    create.assert_not_awaited()


async def test_confirmed_sexual_frame_returns_category_and_sends_image(monkeypatch):
    create = AsyncMock(return_value=_response(True, sexual=True))
    verifier = _verifier_with(monkeypatch, create)
    assert await verifier.verify(SMALL_FRAME) == (STATUS_CONFIRMED, 'sexual')
    kwargs = create.await_args.kwargs
    assert kwargs['model'] == 'omni-moderation-latest'
    assert kwargs['input'] == [{'type': 'image_url', 'image_url': {'url': SMALL_FRAME}}]


async def test_clear_frame_is_not_confirmed(monkeypatch):
    verifier = _verifier_with(monkeypatch, AsyncMock(return_value=_response(False)))
    assert await verifier.verify(SMALL_FRAME) == (STATUS_CLEAR, None)


async def test_flag_outside_confirmed_categories_is_clear(monkeypatch):
    # Only self-harm-style flags are not camera violations under the confirmed list.
    verifier = _verifier_with(monkeypatch, AsyncMock(return_value=SimpleNamespace(results=[
        SimpleNamespace(flagged=True, categories=SimpleNamespace(
            model_dump=lambda: dict(self_harm=True, sexual=False)))
    ])))
    assert await verifier.verify(SMALL_FRAME) == (STATUS_CLEAR, None)


async def test_provider_failure_is_unavailable_not_a_violation(monkeypatch):
    verifier = _verifier_with(monkeypatch, AsyncMock(side_effect=RuntimeError('down')))
    assert await verifier.verify(SMALL_FRAME) == (STATUS_UNAVAILABLE, None)


# --- Warning-then-suspension rule -----------------------------------------------------

async def test_first_camera_violation_is_a_warning(monkeypatch):
    log = AsyncMock()
    collection = SimpleNamespace(count_documents=AsyncMock(return_value=0))
    apply = AsyncMock()
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'get_collection', lambda: collection)
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', log)
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', apply)

    action, expiry, issued = await moderation_enforcement.handle_camera_violation('user-1', False, 'sexual')

    assert (action, expiry, issued) == (moderation_enforcement.CAMERA_WARNING, None, 1)
    apply.assert_not_awaited()
    assert log.await_args.kwargs['details']['trigger'] == 'camera_violation'


async def test_second_camera_violation_is_still_a_warning(monkeypatch):
    collection = SimpleNamespace(count_documents=AsyncMock(return_value=1))
    apply = AsyncMock()
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'get_collection', lambda: collection)
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', AsyncMock())
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', apply)

    action, expiry, issued = await moderation_enforcement.handle_camera_violation('user-1', False, 'sexual')

    assert (action, expiry, issued) == (moderation_enforcement.CAMERA_WARNING, None, 2)
    apply.assert_not_awaited()


async def test_third_camera_violation_suspends_for_ten_minutes(monkeypatch):
    collection = SimpleNamespace(count_documents=AsyncMock(return_value=2))
    apply = AsyncMock(return_value='2999-01-01T00:10:00+00:00')
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'get_collection', lambda: collection)
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', AsyncMock())
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', apply)

    action, expiry, issued = await moderation_enforcement.handle_camera_violation('user-1', True, 'sexual')

    assert (action, expiry, issued) == (moderation_enforcement.CAMERA_SUSPENDED, '2999-01-01T00:10:00+00:00', 3)
    assert apply.await_args.args[1] == 10
    assert apply.await_args.kwargs == {'is_guest': True}
    query = collection.count_documents.await_args.args[0]
    assert query['target_id'] == 'user-1' and query['action_type'] == 'auto_warning'
