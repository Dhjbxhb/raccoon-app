from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

router = APIRouter(prefix="/auth", tags=["authentication_extended"])

# ============================================
# APPLE LOGIN - Structure Ready
# ============================================

class AppleAuthRequest(BaseModel):
    authorization_code: str  # Apple authorization code
    id_token: str  # Apple ID token

class AppleAuthResponse(BaseModel):
    token: str
    user: dict

@router.post("/apple", response_model=AppleAuthResponse)
async def apple_login(data: AppleAuthRequest):
    """
    Apple Sign In - STRUCTURE READY
    
    To activate:
    1. Enroll in Apple Developer Program
    2. Configure Sign in with Apple
    3. Add APPLE_CLIENT_ID, APPLE_TEAM_ID, APPLE_KEY_ID to backend/.env
    4. Install: pip install python-jose cryptography
    5. Verify authorization code and id_token
    6. Create or login user
    7. Return JWT token
    """
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="Apple login not configured. Requires Apple Developer account."
    )

# ============================================
# STATUS CHECK - Shows which methods are ready
#
# Phone Number / OTP login is live via Firebase Phone Auth: the frontend's
# PhoneAuthSection.jsx verifies the number with the Firebase client SDK, then
# hands the verified ID token to POST /auth/social (provider="phone"), which
# verifies it server-side. The old /phone/request-otp and /phone/verify-otp
# stub endpoints that used to live here were a separate, never-activated SMS
# flow that always returned 501 and was never called by the frontend; they
# were removed so this status check doesn't misreport phone as unavailable.
# ============================================

@router.get("/methods")
async def get_auth_methods():
    """
    Returns available authentication methods
    """
    return {
        "email": {
            "available": True,
            "name": "Email & Password"
        },
        "guest": {
            "available": True,
            "name": "Guest Mode"
        },
        "google": {
            "available": True,
            "name": "Google Login"
        },
        "apple": {
            "available": False,
            "name": "Apple Sign In",
            "requires": "Apple Developer account credentials"
        },
        "phone": {
            "available": True,
            "name": "Phone Number (OTP)"
        }
    }
