"""Push subscription management - opt-in/opt-out for Web Push notifications."""

from fastapi import APIRouter, Request, HTTPException, status
from pydantic import BaseModel

from middleware.auth_middleware import verify_token
from services import push_service

router = APIRouter(prefix="/push", tags=["push"])


class PushKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscriptionRequest(BaseModel):
    endpoint: str
    keys: PushKeys


class PushUnsubscribeRequest(BaseModel):
    endpoint: str


@router.post("/subscribe")
async def subscribe(data: PushSubscriptionRequest, request: Request):
    """Save or refresh this device's push subscription for the current user."""
    payload = await verify_token(request)
    if payload.get('is_guest'):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Guests cannot enable notifications")

    await push_service.save_subscription(
        user_id=payload['user_id'],
        subscription_info={'endpoint': data.endpoint, 'keys': data.keys.model_dump()},
    )
    return {'success': True}


@router.post("/unsubscribe")
async def unsubscribe(data: PushUnsubscribeRequest, request: Request):
    """Opt out: stop sending push notifications to this device."""
    payload = await verify_token(request)
    await push_service.remove_subscription(data.endpoint, user_id=payload['user_id'])
    return {'success': True}
