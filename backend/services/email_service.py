"""Transactional email sending via Resend."""

import os
import logging
from contextvars import ContextVar
from datetime import datetime

import httpx

logger = logging.getLogger(__name__)
_email_request = ContextVar('email_request', default=False)


def _filter_transport_log(_record: logging.LogRecord) -> bool:
    return not _email_request.get()


# HTTP transport traces can contain response headers and exception details.
for _logger_name in (
    'httpx', 'httpcore.connection', 'httpcore.http11', 'httpcore.http2',
    'httpcore.proxy', 'httpcore.socks',
):
    logging.getLogger(_logger_name).addFilter(_filter_transport_log)

RESEND_API_KEY = os.environ.get('RESEND_API_KEY')
EMAIL_FROM = os.environ.get('EMAIL_FROM', 'Raccoon App <noreply@raccoon.com.co>')
FRONTEND_URL = os.environ.get('FRONTEND_URL', 'https://raccoon.com.co')

RESEND_API_URL = 'https://api.resend.com/emails'


async def _send_email(to_email: str, subject: str, html: str) -> bool:
    """Send an email via Resend and report whether the request was accepted."""
    if not RESEND_API_KEY:
        logger.warning("Email send skipped (provider_not_configured)")
        return False

    request_context = _email_request.set(True)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                RESEND_API_URL,
                headers={'Authorization': f'Bearer {RESEND_API_KEY}'},
                json={'from': EMAIL_FROM, 'to': [to_email], 'subject': subject, 'html': html}
            )
        if response.status_code >= 400:
            logger.warning("Email send failed (provider_http_error, status=%d)", response.status_code)
            return False
        return True
    except httpx.TimeoutException:
        logger.warning("Email send failed (provider_timeout)")
        return False
    except httpx.RequestError:
        logger.warning("Email send failed (provider_transport_error)")
        return False
    except Exception:
        logger.warning("Email send failed (provider_error)")
        return False
    finally:
        _email_request.reset(request_context)


def _email_wrapper(preheader: str, body_html: str) -> str:
    """Shared HTML shell for all transactional emails - mascot header,
    consistent footer.

    This is a deliberately dark-themed design (dark navy/purple card, light
    text) that must render exactly as authored regardless of the device's
    system dark-mode setting. Without `color-scheme`/`supported-color-schemes`
    meta tags, Apple Mail's automatic dark-mode "smart" color adjustment
    assumes emails are light-themed by default and rewrites background/text
    colors for contrast - which clashes with our already-dark palette and
    washes everything out (most visible on iPhone Mail). Declaring
    `content="light"` tells clients this content is intentionally fixed and
    should not be auto-adjusted. `!important` and `bgcolor`/`color` HTML
    attributes (not just inline CSS) are extra belt-and-suspenders for
    Outlook/Gmail clients that also try to override colors in dark mode.
    """
    mascot_url = f"{FRONTEND_URL}/assets/raccoon-mascot-email.png"
    return f"""<!DOCTYPE html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta http-equiv="X-UA-Compatible" content="IE=edge" />
  <meta name="color-scheme" content="light" />
  <meta name="supported-color-schemes" content="light" />
  <title>Raccoon App</title>
  <style>
    :root {{ color-scheme: light; supported-color-schemes: light; }}
    body {{ margin:0 !important; padding:0 !important; background-color:#0a0818 !important; }}
    table {{ border-collapse:collapse; }}
    /* Belt-and-suspenders against Gmail/Outlook.com forcing their own dark-mode palette */
    [data-ogsc] .rc-bg-outer, [data-ogsb] .rc-bg-outer {{ background-color:#0a0818 !important; }}
    [data-ogsc] .rc-bg-card, [data-ogsb] .rc-bg-card {{ background-color:#1a1530 !important; }}
    [data-ogsc] .rc-text, [data-ogsc] .rc-text * {{ color:#d1d5db !important; }}
  </style>
</head>
<body style="margin:0;padding:0;background-color:#0a0818;" bgcolor="#0a0818">
    <div style="display:none;max-height:0;overflow:hidden;">{preheader}</div>
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#0a0818" class="rc-bg-outer" style="background-color:#0a0818;padding:32px 16px;">
        <tr>
          <td align="center">
            <table role="presentation" width="480" cellpadding="0" cellspacing="0" bgcolor="#1a1530" class="rc-bg-card" style="max-width:480px;width:100%;background:linear-gradient(180deg,#1a1530,#120e24);background-color:#1a1530;border:1px solid rgba(255,255,255,0.08);border-radius:20px;overflow:hidden;">
              <tr>
                <td align="center" style="padding:36px 32px 8px 32px;">
                  <img src="{mascot_url}" width="72" height="72" alt="Raccoon App" style="border-radius:50%;display:block;margin:0 auto 16px auto;box-shadow:0 0 24px rgba(124,58,237,0.5);" />
                  <div style="font-family:Arial,sans-serif;font-size:20px;font-weight:700;color:#ffffff !important;">Raccoon App</div>
                </td>
              </tr>
              <tr>
                <td class="rc-text" style="padding:8px 36px 36px 36px;font-family:Arial,sans-serif;color:#d1d5db !important;font-size:15px;line-height:1.6;">
                  {body_html}
                </td>
              </tr>
            </table>
            <p style="font-family:Arial,sans-serif;font-size:12px;color:#6b7280 !important;margin-top:20px;">
              Raccoon App &middot; This is an automated message, please don't reply.
            </p>
          </td>
        </tr>
      </table>
</body>
</html>
    """


def _code_html(code: str) -> str:
    """Large, letter-spaced display of a one-time code."""
    return f"""
    <div style="text-align:center;margin:28px 0;">
      <div style="display:inline-block;background-color:rgba(124,58,237,0.15);border:1px solid rgba(124,58,237,0.4);border-radius:12px;padding:16px 36px;">
        <span style="font-family:'Courier New',monospace;font-size:32px;font-weight:700;letter-spacing:10px;color:#ffffff !important;">{code}</span>
      </div>
    </div>
    """


async def send_password_reset_email(to_email: str, code: str) -> None:
    """Send the password-reset code."""
    body = f"""
      <h1 style="font-family:Arial,sans-serif;color:#ffffff !important;font-size:22px;margin:0 0 12px 0;text-align:center;">
        Reset your password
      </h1>
      <p style="text-align:center;margin:0 0 4px 0;color:#d1d5db !important;">
        We received a request to reset the password on your Raccoon App account.
      </p>
      <p style="text-align:center;margin:0;color:#d1d5db !important;">Enter this code on the reset page to continue.</p>
      {_code_html(code)}
      <p style="text-align:center;font-size:13px;color:#9ca3af !important;margin:0 0 4px 0;">
        This code expires in 15 minutes.
      </p>
      <p style="text-align:center;font-size:13px;color:#9ca3af !important;margin:0;">
        Didn't request this? You can safely ignore this email.
      </p>
    """
    html = _email_wrapper('Your Raccoon App password reset code', body)

    delivered = await _send_email(to_email, 'Your Raccoon App password reset code 🦝', html)
    if delivered:
        logger.debug("Email send accepted (password_reset)")
    else:
        logger.warning("Email send unsuccessful (password_reset)")


async def send_premium_confirmation_email(
    to_email: str,
    plan_name: str,
    amount_paid_cents: int,
    currency: str,
    expiry_date: str | None,
) -> None:
    """Send the thank-you email after a confirmed Premium purchase."""
    amount_display = f"{amount_paid_cents / 100:.2f} {currency.upper()}"
    if expiry_date:
        try:
            parsed = datetime.fromisoformat(expiry_date)
            period_line = f"Your Premium is valid until <strong style=\"color:#ffffff !important;\">{parsed.strftime('%B %d, %Y')}</strong>."
        except ValueError:
            period_line = "Your Premium is now active."
    else:
        period_line = "You now have <strong style=\"color:#ffffff !important;\">lifetime</strong> access to Premium."

    body = f"""
      <h1 style="font-family:Arial,sans-serif;color:#ffffff !important;font-size:22px;margin:0 0 12px 0;text-align:center;">
        Thanks for going Premium! 🎉
      </h1>
      <p style="text-align:center;margin:0 0 4px 0;color:#d1d5db !important;">
        Your payment for <strong style="color:#ffffff !important;">{plan_name}</strong> was successful.
      </p>
      <div style="text-align:center;margin:24px 0;">
        <div style="display:inline-block;background-color:rgba(124,58,237,0.15);border:1px solid rgba(124,58,237,0.4);border-radius:12px;padding:16px 36px;">
          <span style="font-family:Arial,sans-serif;font-size:24px;font-weight:700;color:#ffffff !important;">{amount_display}</span>
        </div>
      </div>
      <p style="text-align:center;margin:0 0 4px 0;color:#d1d5db !important;">{period_line}</p>
      <p style="text-align:center;font-size:13px;color:#9ca3af !important;margin:0 0 4px 0;">
        This was a one-time payment. It will not renew automatically.
      </p>
      <p style="text-align:center;font-size:13px;color:#9ca3af !important;margin:0;">
        Questions about your purchase? Reply to our support team any time.
      </p>
    """
    html = _email_wrapper('Thanks for going Premium on Raccoon App', body)

    delivered = await _send_email(to_email, 'Your Raccoon App Premium is active 🦝', html)
    if delivered:
        logger.debug("Email send accepted (premium_confirmation)")
    else:
        logger.warning("Email send unsuccessful (premium_confirmation)")


async def send_verification_email(to_email: str, code: str) -> None:
    """Send the email-verification code."""
    body = f"""
      <h1 style="font-family:Arial,sans-serif;color:#ffffff !important;font-size:22px;margin:0 0 12px 0;text-align:center;">
        Verify your email
      </h1>
      <p style="text-align:center;margin:0 0 4px 0;color:#d1d5db !important;">
        Thanks for signing up for Raccoon App! Enter this code to confirm your email address.
      </p>
      {_code_html(code)}
      <p style="text-align:center;font-size:13px;color:#9ca3af !important;margin:0 0 4px 0;">
        This code expires in 15 minutes.
      </p>
      <p style="text-align:center;font-size:13px;color:#9ca3af !important;margin:0;">
        Didn't create this account? You can safely ignore this email.
      </p>
    """
    html = _email_wrapper('Your Raccoon App verification code', body)

    delivered = await _send_email(to_email, 'Your Raccoon App verification code 🦝', html)
    if delivered:
        logger.debug("Email send accepted (verification)")
    else:
        logger.warning("Email send unsuccessful (verification)")
