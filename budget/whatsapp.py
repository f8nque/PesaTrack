import re
import urllib.error
import urllib.parse

from django.utils import timezone

from .models import WhatsAppDeliveryLog
from .notifications import (
    DIGEST_MAX_CHARS as WHATSAPP_MAX_CHARS,
    _post_form,
    _post_json,
    build_report_links,
    build_report_url,
    create_or_refresh_snapshot,
    format_weekly_digest_text,
    get_or_create_whatsapp_config,
)


def normalize_phone_digits(phone):
    """Return digits only from a phone number string."""
    return re.sub(r'\D+', '', str(phone or ''))


def normalize_e164(phone):
    """Normalize phone to +<digits> if digits exist, else empty string."""
    digits = normalize_phone_digits(phone)
    return f"+{digits}" if digits else ''


def build_wa_me_url(recipient_number, message_text):
    """Build a WhatsApp Click-to-Chat URL with pre-filled text."""
    digits = normalize_phone_digits(recipient_number)
    encoded = urllib.parse.quote(message_text or '', safe='')
    if digits:
        return f"https://wa.me/{digits}?text={encoded}"
    return f"https://wa.me/?text={encoded}"


def format_weekly_whatsapp_message(summary, report_url=''):
    """
    Format a concise, scannable plain-text WhatsApp executive summary.
    Uses short lines, KES formatting, and WhatsApp *bold* markers only.
    """
    return format_weekly_digest_text(
        summary,
        report_url=report_url,
        bold_style='whatsapp',
        max_chars=WHATSAPP_MAX_CHARS,
    )


def send_whatsapp_message(config, message_text, snapshot=None, week_slug='', report_url='', dry_run=False):
    """
    Dispatch a formatted WhatsApp message using the user's configured provider.
    Returns (ok: bool, detail: str, log: WhatsAppDeliveryLog).
    """
    recipient = normalize_e164(config.recipient_number) or (config.recipient_number or '').strip()

    def _record(status, detail):
        log = WhatsAppDeliveryLog.objects.create(
            user=config.user,
            snapshot=snapshot,
            week_slug=week_slug,
            provider=config.provider,
            recipient=recipient,
            status=status,
            detail=detail,
            message_preview=message_text[:2000],
        )
        if not dry_run:
            config.last_status = status
            config.last_error = '' if status == 'sent' else detail
            if status == 'sent':
                config.last_sent_at = timezone.now()
            config.save(update_fields=['last_status', 'last_error', 'last_sent_at', 'updated_at'])
        return log

    if dry_run:
        log = _record('dry_run', f"Dry run prepared for provider '{config.provider}'.")
        return True, f"Dry run ready ({config.get_provider_display()}).", log

    if config.provider == 'wa_me':
        wa_url = build_wa_me_url(recipient, message_text)
        log = _record('sent', f"Generated WhatsApp Click-to-Chat link: {wa_url}")
        return True, wa_url, log

    try:
        if config.provider == 'meta_cloud':
            if not config.meta_phone_number_id or not config.meta_access_token or not recipient:
                raise ValueError(
                    "Meta Cloud API requires Phone Number ID, Access Token, and Recipient Number."
                )
            to_digits = normalize_phone_digits(recipient)
            endpoint = f"https://graph.facebook.com/v20.0/{config.meta_phone_number_id.strip()}/messages"
            if config.meta_template_name.strip():
                payload = {
                    'messaging_product': 'whatsapp',
                    'to': to_digits,
                    'type': 'template',
                    'template': {
                        'name': config.meta_template_name.strip(),
                        'language': {'code': (config.meta_template_language or 'en').strip()},
                        'components': [
                            {
                                'type': 'body',
                                'parameters': [{'type': 'text', 'text': message_text[:1024]}],
                            }
                        ],
                    },
                }
            else:
                payload = {
                    'messaging_product': 'whatsapp',
                    'to': to_digits,
                    'type': 'text',
                    'text': {'preview_url': bool(report_url), 'body': message_text},
                }
            status_code, body = _post_json(
                endpoint,
                payload,
                headers={'Authorization': f"Bearer {config.meta_access_token.strip()}"},
            )
            detail = f"Meta Cloud API HTTP {status_code}: {body[:240]}"
            log = _record('sent', detail)
            return True, detail, log

        if config.provider == 'twilio':
            if (
                not config.twilio_account_sid
                or not config.twilio_auth_token
                or not config.twilio_from_number
                or not recipient
            ):
                raise ValueError(
                    "Twilio WhatsApp requires Account SID, Auth Token, From Number, and Recipient Number."
                )
            sid = config.twilio_account_sid.strip()
            from_num = config.twilio_from_number.strip()
            if not from_num.startswith('whatsapp:'):
                from_num = f"whatsapp:{normalize_e164(from_num) or from_num}"
            to_num = recipient if recipient.startswith('whatsapp:') else f"whatsapp:{recipient}"
            endpoint = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
            status_code, body = _post_form(
                endpoint,
                {'From': from_num, 'To': to_num, 'Body': message_text},
                auth_basic=(sid, config.twilio_auth_token.strip()),
            )
            detail = f"Twilio HTTP {status_code}: {body[:240]}"
            log = _record('sent', detail)
            return True, detail, log

        if config.provider == 'webhook':
            if not config.webhook_url.strip():
                raise ValueError("Custom Webhook provider requires a Webhook URL.")
            headers = {}
            if config.webhook_auth_token.strip():
                headers['Authorization'] = f"Bearer {config.webhook_auth_token.strip()}"
            payload = {
                'recipient': recipient,
                'week_slug': week_slug,
                'message': message_text,
                'report_url': report_url,
            }
            status_code, body = _post_json(config.webhook_url.strip(), payload, headers=headers)
            detail = f"Webhook HTTP {status_code}: {body[:240]}"
            log = _record('sent', detail)
            return True, detail, log

        raise ValueError(f"Unsupported WhatsApp provider: {config.provider}")

    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode('utf-8', errors='replace') if exc.fp else str(exc)
        err_msg = f"HTTP {exc.code}: {err_body[:300]}"
        log = _record('failed', err_msg)
        return False, err_msg, log
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        err_msg = str(exc)
        log = _record('failed', err_msg)
        return False, err_msg, log
