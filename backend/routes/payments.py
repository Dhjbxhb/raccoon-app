"""
Stripe Payment Routes

Handles all payment-related endpoints including:
- Plan listing
- Subscription creation
- Subscription management
- Stripe webhook processing
"""

from fastapi import APIRouter, Depends, HTTPException, Header, Request
from pydantic import BaseModel
from typing import Optional
from datetime import datetime, timezone
import asyncio
import logging
import os
import stripe
from pymongo.errors import DuplicateKeyError

from services.auth_service import AuthService
from services.subscription_service import subscription_service
from services.db_service import get_database
from services.email_service import send_premium_confirmation_email
from services import push_service
from models.subscription import (
    SubscriptionCreate, SubscriptionCancel, PaymentProvider,
    get_active_plans, get_plan_by_id, get_sale_plan_by_id, PremiumStatusResponse
)

router = APIRouter(prefix="/payments", tags=["payments"])

# Stripe configuration - will be set when Stripe is configured
STRIPE_SECRET_KEY = os.environ.get('STRIPE_SECRET_KEY')
STRIPE_WEBHOOK_SECRET = os.environ.get('STRIPE_WEBHOOK_SECRET')
STRIPE_ENABLED = bool(STRIPE_SECRET_KEY)
STRIPE_TIMEOUT_SECONDS = 10

logger = logging.getLogger(__name__)


# ============================================
# AUTH MIDDLEWARE
# ============================================

async def get_current_user(authorization: Optional[str] = Header(None)):
    """Verify user authentication"""
    if not authorization or not authorization.startswith('Bearer '):
        raise HTTPException(status_code=401, detail="Missing token")
    
    token = authorization.replace('Bearer ', '')
    payload = AuthService.decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid token")
    
    return payload


# ============================================
# PLAN ENDPOINTS
# ============================================

@router.get("/plans")
async def get_plans():
    """
    Get all available subscription plans.
    No authentication required.
    """
    plans = get_active_plans()
    
    return {
        'plans': [
            {
                'plan_id': p.plan_id,
                'plan_type': p.plan_type.value,
                'display_name': p.display_name,
                'description': p.description,
                'price': p.price_cents / 100,  # Convert to dollars for display
                'price_cents': p.price_cents,
                'currency': p.currency,
                'billing_period_days': p.billing_period_days,
                'features': p.features,
                'badge': p.badge,
                'savings_percent': p.savings_percent,
                'stripe_enabled': STRIPE_ENABLED and p.stripe_price_id is not None
            }
            for p in plans
        ],
        'stripe_enabled': STRIPE_ENABLED
    }


@router.get("/plan/{plan_id}")
async def get_plan(plan_id: str):
    """Get details for a specific plan"""
    plan = get_plan_by_id(plan_id)
    
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")
    
    return {
        'plan_id': plan.plan_id,
        'plan_type': plan.plan_type.value,
        'display_name': plan.display_name,
        'description': plan.description,
        'price': plan.price_cents / 100,
        'price_cents': plan.price_cents,
        'currency': plan.currency,
        'billing_period_days': plan.billing_period_days,
        'features': plan.features,
        'badge': plan.badge,
        'savings_percent': plan.savings_percent
    }


# ============================================
# PREMIUM STATUS ENDPOINTS
# ============================================

@router.get("/premium-status")
async def get_premium_status(user = Depends(get_current_user)) -> PremiumStatusResponse:
    """
    Get current user's premium status.
    This is the SOURCE OF TRUTH for premium access.
    """
    status = await subscription_service.get_premium_status(user['user_id'])
    return status


@router.get("/subscription")
async def get_current_subscription(user = Depends(get_current_user)):
    """Get user's current active subscription details"""
    subscription = await subscription_service.get_user_active_subscription(user['user_id'])
    
    if not subscription:
        return {
            'has_subscription': False,
            'subscription': None
        }
    
    plan = get_plan_by_id(subscription['plan_id'])
    
    return {
        'has_subscription': True,
        'subscription': {
            'subscription_id': subscription['subscription_id'],
            'plan_id': subscription['plan_id'],
            'plan_name': plan.display_name if plan else subscription['plan_type'],
            'plan_type': subscription['plan_type'],
            'status': subscription['status'],
            'start_date': subscription['start_date'],
            'expiry_date': subscription.get('expiry_date'),
            'auto_renew': subscription.get('auto_renew', False),
            'cancelled_at': subscription.get('cancelled_at'),
            'amount_paid': subscription.get('amount_paid'),
            'currency': subscription.get('currency'),
            'card_brand': subscription.get('card_brand'),
            'card_last4': subscription.get('card_last4')
        }
    }


@router.get("/subscription-history")
async def get_subscription_history(user = Depends(get_current_user)):
    """Get user's subscription history"""
    history = await subscription_service.get_subscription_history(user['user_id'])
    
    return {
        'subscriptions': [
            {
                'subscription_id': s['subscription_id'],
                'plan_type': s['plan_type'],
                'status': s['status'],
                'start_date': s['start_date'],
                'expiry_date': s.get('expiry_date'),
                'amount_paid': s.get('amount_paid', 0) / 100,  # Convert to dollars
                'currency': s.get('currency', 'usd'),
                'card_brand': s.get('card_brand'),
                'card_last4': s.get('card_last4'),
                'created_at': s['created_at']
            }
            for s in history
        ]
    }


class BillingPortalRequest(BaseModel):
    return_url: str


@router.post("/billing-portal")
async def create_billing_portal_session(
    data: BillingPortalRequest,
    user = Depends(get_current_user)
):
    """
    Open Stripe's hosted Billing Portal, where the user can view receipts
    and manage the payment method saved on their Stripe customer record.
    Requires the Customer Portal to be activated in the Stripe Dashboard.
    """
    if not STRIPE_ENABLED:
        raise HTTPException(status_code=503, detail="Billing is not configured.")

    if not _is_allowed_return_url(data.return_url):
        raise HTTPException(status_code=400, detail="Invalid return URL")

    history = await subscription_service.get_subscription_history(user['user_id'], limit=20)
    customer_id = next(
        (s.get('provider_customer_id') for s in history if s.get('provider_customer_id')),
        None
    )
    if not customer_id:
        raise HTTPException(status_code=404, detail="No billing account found for this user.")

    stripe.api_key = STRIPE_SECRET_KEY
    try:
        portal_session = await asyncio.wait_for(
            asyncio.to_thread(
                stripe.billing_portal.Session.create,
                customer=customer_id,
                return_url=data.return_url,
            ),
            timeout=STRIPE_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.error('Stripe billing portal session failed (%s)', type(e).__name__)
        raise HTTPException(status_code=502, detail="Billing portal unavailable. Please try again.")

    return {'success': True, 'portal_url': portal_session.url}


# ============================================
# SUBSCRIPTION MANAGEMENT ENDPOINTS
# ============================================

class CreateSubscriptionRequest(BaseModel):
    plan_id: str
    payment_method_id: Optional[str] = None  # For Stripe
    promo_code: Optional[str] = None


class CreateCheckoutRequest(BaseModel):
    plan_id: str
    success_url: str
    cancel_url: str


@router.post("/create-subscription")
async def create_subscription(
    data: CreateSubscriptionRequest, 
    user = Depends(get_current_user)
):
    """
    Create a new subscription.
    
    Direct premium activation is disabled.
    Users must complete payment through the backend-controlled checkout flow.
    """
    plan = get_sale_plan_by_id(data.plan_id)
    if not plan:
        raise HTTPException(status_code=400, detail="Invalid plan selected")
    
    # Check for existing subscription
    existing = await subscription_service.get_user_active_subscription(user['user_id'])
    if existing:
        raise HTTPException(
            status_code=400, 
            detail="You already have an active subscription. Please cancel it first."
        )
    
    if not STRIPE_ENABLED:
        raise HTTPException(
            status_code=503,
            detail="Payments are temporarily unavailable. Premium cannot be activated without a completed payment."
        )

    raise HTTPException(
        status_code=403,
        detail="Direct subscription activation is disabled. Complete payment through Stripe checkout."
    )


@router.post("/create-checkout-session")
async def create_checkout_session(
    data: CreateCheckoutRequest,
    user = Depends(get_current_user)
):
    """
    Create a Stripe Checkout Session for payment.
    
    This is the preferred flow for Stripe integration:
    1. Frontend calls this endpoint with plan_id
    2. Backend creates Stripe Checkout Session
    3. Frontend redirects to Stripe-hosted checkout
    4. Stripe sends webhook on success/failure
    """
    plan = get_sale_plan_by_id(data.plan_id)
    if not plan:
        raise HTTPException(status_code=400, detail="Invalid plan selected")
    
    if user.get('is_guest'):
        raise HTTPException(status_code=403, detail="Create an account to purchase Premium")

    if not STRIPE_ENABLED:
        raise HTTPException(
            status_code=503,
            detail="Stripe checkout is not configured. Premium purchases are unavailable in this environment."
        )

    if not (_is_allowed_return_url(data.success_url) and _is_allowed_return_url(data.cancel_url)):
        raise HTTPException(status_code=400, detail="Invalid return URL")

    stripe.api_key = STRIPE_SECRET_KEY
    try:
        session = await asyncio.wait_for(
            asyncio.to_thread(
                stripe.checkout.Session.create,
                mode='payment',
                payment_method_types=['card'],
                customer_creation='always',
                line_items=[{
                    'price_data': {
                        'currency': 'usd',
                        'unit_amount': plan.price_cents,
                        'product_data': {'name': f'Raccoon Premium - {plan.display_name}'},
                    },
                    'quantity': 1,
                }],
                success_url=data.success_url,
                cancel_url=data.cancel_url,
                client_reference_id=user['user_id'],
                metadata={'user_id': user['user_id'], 'plan_id': plan.plan_id},
            ),
            timeout=STRIPE_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.error('Stripe checkout session failed (%s)', type(e).__name__)
        raise HTTPException(status_code=502, detail="Payment provider unavailable. Please try again.")

    return {'success': True, 'checkout_url': session.url, 'session_id': session.id}


def _allowed_return_origins() -> list[str]:
    origins = [os.environ.get('FRONTEND_URL', '')]
    origins += [o.strip() for o in os.environ.get('CORS_ORIGINS', '').split(',')]
    return [o.rstrip('/') for o in origins if o.strip()]


def _is_allowed_return_url(url: str) -> bool:
    """Only send users back to our own site (prevents open redirects)."""
    if not isinstance(url, str):
        return False
    for origin in _allowed_return_origins():
        if url == origin or (url.startswith(origin) and url[len(origin)] in '/?'):
            return True
    return False


@router.post("/cancel-subscription")
async def cancel_subscription(
    data: SubscriptionCancel,
    user = Depends(get_current_user)
):
    """
    Cancel user's subscription.
    
    By default, cancels at period end.
    Set immediate=True to cancel immediately.
    """
    subscription = await subscription_service.get_user_active_subscription(user['user_id'])
    
    if not subscription:
        raise HTTPException(status_code=404, detail="No active subscription found")
    
    success, message = await subscription_service.cancel_subscription(
        user_id=user['user_id'],
        subscription_id=subscription['subscription_id'],
        reason=data.reason,
        immediate=data.immediate
    )
    
    if not success:
        raise HTTPException(status_code=400, detail=message)
    
    # If Stripe is enabled, also cancel on Stripe
    if STRIPE_ENABLED and subscription.get('provider_subscription_id'):
        # import stripe
        # stripe.api_key = STRIPE_SECRET_KEY
        # stripe.Subscription.modify(
        #     subscription['provider_subscription_id'],
        #     cancel_at_period_end=not data.immediate
        # )
        pass
    
    return {
        'success': True,
        'message': message,
        'immediate': data.immediate
    }


@router.post("/reactivate-subscription")
async def reactivate_subscription(user = Depends(get_current_user)):
    """
    Reactivate a cancelled subscription (if still within billing period).
    """
    subscription = await subscription_service.get_user_active_subscription(user['user_id'])
    
    if not subscription:
        raise HTTPException(status_code=404, detail="No subscription to reactivate")
    
    if subscription.get('cancelled_at') is None:
        raise HTTPException(status_code=400, detail="Subscription is not cancelled")
    
    from services.db_service import get_database
    db = get_database()
    
    await db['subscriptions'].update_one(
        {'subscription_id': subscription['subscription_id']},
        {'$set': {
            'cancelled_at': None,
            'auto_renew': True,
            'updated_at': datetime.now(timezone.utc).isoformat()
        }}
    )
    
    return {
        'success': True,
        'message': 'Subscription reactivated'
    }


# ============================================
# STRIPE WEBHOOK ENDPOINT
# ============================================

@router.post("/webhook/stripe")
async def stripe_webhook(request: Request):
    """Verify the Stripe signature, then process the event once."""
    if not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Stripe webhook unavailable")

    signature = request.headers.get("Stripe-Signature")
    if not signature:
        raise HTTPException(status_code=400, detail="Invalid Stripe webhook")

    try:
        event = stripe.Webhook.construct_event(
            await request.body(), signature, STRIPE_WEBHOOK_SECRET
        )
    except (ValueError, stripe.SignatureVerificationError) as exc:
        raise HTTPException(status_code=400, detail="Invalid Stripe webhook") from exc

    try:
        status = await handle_verified_event(event)
    except Exception:
        # 500 makes Stripe retry the event later.
        raise HTTPException(status_code=500, detail="Event processing failed; Stripe will retry")
    return {'received': True, 'status': status}


async def handle_verified_event(event) -> str:
    """Process a verified event exactly once. The event id is the idempotency key."""
    event_id = event['id']
    if event['type'] != 'checkout.session.completed':
        return 'ignored'

    events = get_database()['stripe_events']
    try:
        await events.insert_one({
            '_id': event_id,
            'type': event['type'],
            'received_at': datetime.now(timezone.utc).isoformat(),
        })
    except DuplicateKeyError:
        return 'duplicate'

    try:
        return await _grant_checkout_premium(event['data']['object'])
    except Exception:
        # Release the marker so Stripe's retry can process this event again.
        await events.delete_one({'_id': event_id})
        raise


async def _get_checkout_card_details(session: dict) -> tuple[Optional[str], Optional[str]]:
    """Best-effort lookup of the card brand/last4 used for a checkout session.

    Never returns a full card number - Stripe never gives us one. If the
    lookup fails for any reason, Premium should still be granted, so this
    swallows errors and returns (None, None) instead of raising.
    """
    payment_intent_id = session.get('payment_intent')
    if not payment_intent_id:
        return None, None
    try:
        intent = await asyncio.wait_for(
            asyncio.to_thread(
                stripe.PaymentIntent.retrieve,
                payment_intent_id,
                expand=['payment_method'],
            ),
            timeout=STRIPE_TIMEOUT_SECONDS,
        )
        payment_method = intent.get('payment_method')
        card = (payment_method or {}).get('card') or {}
        return card.get('brand'), card.get('last4')
    except Exception:
        logger.warning('Could not fetch card details for checkout %s', session.get('id'))
        return None, None


async def _send_premium_confirmation(user_id: str, plan, subscription_data: Optional[dict]) -> None:
    """Best-effort confirmation email + push. Never raises - a failed send must not undo a grant."""
    if not subscription_data:
        return
    try:
        users = subscription_service.get_users_collection()
        user = await users.find_one({'user_id': user_id}, {'email': 1})
        email = (user or {}).get('email')
        if email:
            await send_premium_confirmation_email(
                to_email=email,
                plan_name=plan.display_name,
                amount_paid_cents=subscription_data.get('amount_paid', plan.price_cents),
                currency=subscription_data.get('currency', plan.currency),
                expiry_date=subscription_data.get('expiry_date'),
            )
    except Exception:
        logger.warning('Could not send Premium confirmation email for user %s', user_id)

    await push_service.send_push(
        user_id, 'Premium is active! 🎉',
        f'Thanks for going Premium with {plan.display_name}.',
        tag='premium_start',
    )


async def _grant_checkout_premium(session: dict) -> str:
    """Grant Premium only for a paid checkout whose amount matches the plan on sale."""
    if session.get('mode') != 'payment' or session.get('payment_status') != 'paid':
        return 'not_paid'

    metadata = session.get('metadata') or {}
    plan = get_sale_plan_by_id(metadata.get('plan_id', ''))
    user_id = metadata.get('user_id')
    if plan is None or not user_id:
        logger.error('Paid checkout %s has no valid plan or user; not granted', session.get('id'))
        return 'invalid_metadata'

    if session.get('amount_total') != plan.price_cents or session.get('currency') != 'usd':
        logger.error('Paid checkout %s amount does not match plan %s; not granted', session.get('id'), plan.plan_id)
        return 'amount_mismatch'

    card_brand, card_last4 = await _get_checkout_card_details(session)

    success, message, subscription_data = await subscription_service.create_subscription(
        user_id=user_id,
        plan_id=plan.plan_id,
        provider=PaymentProvider.STRIPE,
        provider_subscription_id=None,
        provider_customer_id=session.get('customer'),
        amount_paid=session.get('amount_total', 0),
        card_brand=card_brand,
        card_last4=card_last4,
    )
    if success:
        await _send_premium_confirmation(user_id, plan, subscription_data)
        return 'granted'
    if message == 'User already has an active subscription':
        # Paid, but Premium is already active. Needs admin review rather than a silent grant.
        logger.warning('Paid checkout %s for a user with active Premium needs review', session.get('id'))
        return 'needs_review'
    raise RuntimeError(f'Premium grant failed: {message}')


async def process_stripe_event(event_type: str, data: dict):
    """
    Process Stripe webhook events asynchronously.
    
    This function handles the business logic for each event type.
    """
    try:
        if event_type == 'checkout.session.completed':
            # New subscription or one-time payment completed
            user_id = data.get('metadata', {}).get('user_id')
            plan_id = data.get('metadata', {}).get('plan_id')
            subscription_id = data.get('subscription')
            customer_id = data.get('customer')
            
            if user_id and plan_id:
                await subscription_service.create_subscription(
                    user_id=user_id,
                    plan_id=plan_id,
                    provider=PaymentProvider.STRIPE,
                    provider_subscription_id=subscription_id,
                    provider_customer_id=customer_id,
                    amount_paid=data.get('amount_total', 0)
                )
        
        elif event_type == 'invoice.paid':
            # Subscription renewal payment successful
            subscription_id = data.get('subscription')
            if subscription_id:
                # Find our subscription by Stripe subscription ID
                from services.db_service import get_database
                db = get_database()
                subscription = await db['subscriptions'].find_one(
                    {'provider_subscription_id': subscription_id},
                    {'_id': 0}
                )
                if subscription:
                    await subscription_service.renew_subscription(
                        subscription['subscription_id'],
                        amount_paid=data.get('amount_paid', 0)
                    )
        
        elif event_type == 'invoice.payment_failed':
            # Payment failed
            subscription_id = data.get('subscription')
            if subscription_id:
                from services.db_service import get_database
                db = get_database()
                subscription = await db['subscriptions'].find_one(
                    {'provider_subscription_id': subscription_id},
                    {'_id': 0}
                )
                if subscription:
                    await subscription_service.handle_payment_failed(
                        subscription['subscription_id']
                    )
        
        elif event_type == 'customer.subscription.deleted':
            # Subscription cancelled on Stripe
            subscription_id = data.get('id')
            if subscription_id:
                from services.db_service import get_database
                db = get_database()
                subscription = await db['subscriptions'].find_one(
                    {'provider_subscription_id': subscription_id},
                    {'_id': 0}
                )
                if subscription:
                    await subscription_service.cancel_subscription(
                        user_id=subscription['user_id'],
                        subscription_id=subscription['subscription_id'],
                        reason='Cancelled via Stripe',
                        immediate=True
                    )
        
        elif event_type == 'customer.subscription.updated':
            # Subscription updated (e.g., plan change, renewal date change)
            subscription_id = data.get('id')
            status = data.get('status')
            
            if subscription_id:
                from services.db_service import get_database
                db = get_database()
                subscription = await db['subscriptions'].find_one(
                    {'provider_subscription_id': subscription_id},
                    {'_id': 0}
                )
                if subscription:
                    # Map Stripe status to our status
                    status_map = {
                        'active': 'active',
                        'past_due': 'past_due',
                        'canceled': 'cancelled',
                        'unpaid': 'past_due',
                        'trialing': 'trialing'
                    }
                    new_status = status_map.get(status, 'active')
                    
                    await db['subscriptions'].update_one(
                        {'subscription_id': subscription['subscription_id']},
                        {'$set': {
                            'status': new_status,
                            'updated_at': datetime.now(timezone.utc).isoformat()
                        }}
                    )
    
    except Exception as e:
        # Log error but don't raise - webhook should always return 200
        print(f"Error processing Stripe event {event_type}: {e}")


# ============================================
# ADMIN ENDPOINTS
# ============================================

async def get_admin_user(authorization: Optional[str] = Header(None)):
    """Verify admin access"""
    if not authorization or not authorization.startswith('Bearer '):
        raise HTTPException(status_code=401, detail="Missing token")
    
    token = authorization.replace('Bearer ', '')
    payload = AuthService.decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid token")
    
    if not payload.get('is_admin', False):
        raise HTTPException(status_code=403, detail="Admin access required")
    
    return payload


@router.post("/admin/grant-premium")
async def admin_grant_premium(
    user_id: str,
    plan_id: str,
    admin = Depends(get_admin_user)
):
    """Admin endpoint to grant premium to a user"""
    plan = get_plan_by_id(plan_id)
    if not plan:
        raise HTTPException(status_code=400, detail="Invalid plan")
    
    success, message, subscription = await subscription_service.create_subscription(
        user_id=user_id,
        plan_id=plan_id,
        provider=PaymentProvider.ADMIN_GRANT,
        amount_paid=0
    )
    
    if not success:
        raise HTTPException(status_code=400, detail=message)
    
    return {
        'success': True,
        'message': message,
        'subscription_id': subscription['subscription_id'] if subscription else None
    }


@router.post("/admin/process-expirations")
async def admin_process_expirations(admin = Depends(get_admin_user)):
    """Manually trigger expiration processing"""
    count = await subscription_service.process_expired_subscriptions()
    return {
        'success': True,
        'expired_count': count
    }
