import base64
import html
import json
import smtplib
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.urls import reverse
from django.utils import timezone

from .models import (
    EmailConfig,
    ReportDeliveryLog,
    TelegramConfig,
    WeeklyReportSnapshot,
    WhatsAppConfig,
)

DIGEST_MAX_CHARS = 4000


def _fmt_money(value, currency='KES'):
    try:
        num = Decimal(str(value or 0))
    except Exception:
        num = Decimal('0')
    sign = '-' if num < 0 else ''
    return f"{sign}{currency} {abs(num):,.2f}"


def _post_json(url, payload, headers=None, timeout=15):
    data = json.dumps(payload).encode('utf-8')
    req_headers = {'Content-Type': 'application/json', **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=req_headers, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode('utf-8', errors='replace')


def _post_form(url, fields, auth_basic=None, timeout=15):
    data = urllib.parse.urlencode(fields).encode('utf-8')
    headers = {'Content-Type': 'application/x-www-form-urlencoded'}
    if auth_basic:
        token = base64.b64encode(f"{auth_basic[0]}:{auth_basic[1]}".encode('utf-8')).decode('ascii')
        headers['Authorization'] = f"Basic {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode('utf-8', errors='replace')


def get_or_create_whatsapp_config(user):
    """Fetch or lazily initialize a user's WhatsAppConfig."""
    cfg, _ = WhatsAppConfig.objects.get_or_create(user=user)
    return cfg


def get_or_create_email_config(user):
    """Fetch or lazily initialize a user's EmailConfig."""
    cfg, _ = EmailConfig.objects.get_or_create(user=user)
    return cfg


def get_or_create_telegram_config(user):
    """Fetch or lazily initialize a user's TelegramConfig."""
    cfg, _ = TelegramConfig.objects.get_or_create(user=user)
    return cfg


def _absolutize_path(path, config=None, request=None, base_url=''):
    cfg_base = getattr(config, 'base_url', '') if config is not None else ''
    clean_base = (base_url or cfg_base or '').strip().rstrip('/')
    if clean_base:
        return f"{clean_base}{path}"
    if request is not None:
        return request.build_absolute_uri(path)
    return path


def create_or_refresh_snapshot(user, summary, report_url=''):
    """Create or update the WeeklyReportSnapshot for a user & week."""
    week_start = date.fromisoformat(summary['week_start'])
    week_end = date.fromisoformat(summary['week_end'])
    wa_text = format_weekly_digest_text(summary, report_url=report_url, bold_style='whatsapp')

    snapshot, created = WeeklyReportSnapshot.objects.get_or_create(
        user=user,
        week_slug=summary['week_slug'],
        defaults={
            'week_start': week_start,
            'week_end': week_end,
            'payload': summary,
            'whatsapp_text': wa_text,
            'generated_at': timezone.now(),
        },
    )
    if not created:
        snapshot.week_start = week_start
        snapshot.week_end = week_end
        snapshot.payload = summary
        if report_url or not snapshot.whatsapp_text:
            snapshot.whatsapp_text = wa_text
        snapshot.generated_at = timezone.now()
        snapshot.save(update_fields=[
            'week_start', 'week_end', 'payload', 'whatsapp_text', 'generated_at', 'updated_at',
        ])
    return snapshot


def build_report_links(user, summary, config=None, request=None, base_url='', create_snapshot=True):
    """
    Build direct and revocable snapshot share links for a Weekly Executive Summary.
    Returns {'report_url': str, 'direct_url': str, 'share_url': str}.
    """
    week_slug = summary['week_slug']
    direct_path = reverse('weekly_report_detail', kwargs={'week_slug': week_slug})
    direct_url = _absolutize_path(direct_path, config=config, request=request, base_url=base_url)

    include_share = True if config is None else bool(getattr(config, 'include_share_link', True))
    share_url = ''
    if include_share:
        if create_snapshot:
            snapshot = create_or_refresh_snapshot(user, summary)
        else:
            snapshot = WeeklyReportSnapshot.objects.filter(user=user, week_slug=week_slug).first()
        if snapshot and snapshot.is_share_active:
            share_path = reverse('weekly_report_shared', kwargs={'token': snapshot.share_token})
            share_url = _absolutize_path(share_path, config=config, request=request, base_url=base_url)

    return {
        'report_url': share_url or direct_url,
        'direct_url': direct_url,
        'share_url': share_url,
    }


def build_report_url(user, summary, config=None, request=None, base_url='', create_snapshot=True):
    """Build the primary link (shareable snapshot URL if enabled, else direct URL) for a report."""
    cfg = config or get_or_create_whatsapp_config(user)
    return build_report_links(
        user,
        summary,
        config=cfg,
        request=request,
        base_url=base_url,
        create_snapshot=create_snapshot,
    )['report_url']


def _build_digest_sections(summary):
    """Build structured label-value sections shared by WhatsApp, Email, and Telegram digests."""
    c = summary.get('currency', 'KES')
    kpis = summary.get('kpis', {})
    budget = summary.get('budget')
    burn = summary.get('burn', {})
    splits = summary.get('cycle_splits', [])
    groupings = summary.get('grouping_blocks', [])
    at_risk = summary.get('at_risk_items', [])
    top_spent = summary.get('top_spent_categories', [])
    accounts = summary.get('accounts', [])
    audit = summary.get('audit', {})

    kpi_items = []
    if summary.get('is_zero_spend'):
        kpi_items.append(('Week Spend', f"{_fmt_money(0, c)} (No expenses recorded)"))
    else:
        kpi_items.append((
            'Week Spend',
            f"{_fmt_money(kpis.get('week_spend', 0), c)} ({_fmt_money(kpis.get('week_daily_avg', 0), c)}/day)",
        ))

    if kpis.get('week_income', 0) > 0:
        kpi_items.append(('Week Income', _fmt_money(kpis['week_income'], c)))

    if budget:
        kpi_items.append((
            f"Cycle ({budget['name']})",
            f"{_fmt_money(budget['cycle_spent'], c)} / {_fmt_money(budget['budget_cap'], c)} ({burn.get('budget_used_pct', 0)}%)",
        ))
        kpi_items.append((
            'Remaining Budget',
            f"{_fmt_money(budget['remaining_budget'], c)} | Unallocated: {_fmt_money(budget['unallocated_amount'], c)}",
        ))
        kpi_items.append((
            'Pace',
            f"{burn.get('pace_label', 'N/A')} (Actual {_fmt_money(burn.get('actual_daily_burn', 0), c)}/day vs Target {_fmt_money(burn.get('target_daily_burn', 0), c)}/day)",
        ))
        kpi_items.append(('Projected Cycle End', _fmt_money(burn.get('projected_total', 0), c)))
    else:
        kpi_items.append(('Budget Cycle', 'No active budget overlaps this week.'))

    split_bullets = []
    if len(splits) > 1:
        for sp in splits:
            split_bullets.append(
                f"{sp['budget_name']} ({sp['overlap_days']}d): {_fmt_money(sp['week_spend'], c)}"
            )

    category_bullets = []
    active_groups = [g for g in groupings if g.get('week_actual', 0) > 0] or groupings[:3]
    for g in sorted(active_groups, key=lambda x: (-x['week_actual'], x['priority']))[:3]:
        category_bullets.append(
            f"{g['name']}: {_fmt_money(g['week_actual'], c)} this wk ({g['pct']}% of cycle)"
        )
    if at_risk:
        risk_labels = [f"{item['name']} ({item['pct']}%)" for item in at_risk[:3]]
        category_bullets.append(f"Nearing/Over 100%: {', '.join(risk_labels)}")
    if top_spent:
        top_item = top_spent[0]
        spike_note = " [SPIKE]" if top_item.get('is_spike') else ""
        category_bullets.append(
            f"Top Spend Item: {top_item['name']} ({_fmt_money(top_item['amount'], c)}){spike_note}"
        )

    account_bullets = []
    if accounts:
        liquid_accts = [a for a in accounts if not a.get('is_pot')]
        ranked = sorted(
            liquid_accts or accounts,
            key=lambda a: (
                0 if a.get('kind') == 'mpesa' else (1 if a.get('is_default') else 2),
                -a.get('week_outflow', 0),
                -a.get('balance', 0),
            ),
        )
        for acct in ranked[:3]:
            out_note = (
                f" | wk out {_fmt_money(acct['week_outflow'], c)}"
                if acct.get('week_outflow', 0) > 0
                else ""
            )
            low_note = " [LOW]" if acct.get('is_low_balance') else ""
            account_bullets.append(
                f"{acct['name']}: {_fmt_money(acct['balance'], c)}{out_note}{low_note}"
            )

    audit_bullets = list(audit.get('callouts', [])[:3])

    return {
        'title': 'Pesa Track Weekly Exec Summary',
        'subtitle': f"Week of {summary['week_label']} ({summary['week_slug']})",
        'kpi_items': kpi_items,
        'split_bullets': split_bullets,
        'category_bullets': category_bullets,
        'account_bullets': account_bullets,
        'audit_bullets': audit_bullets,
    }


def format_weekly_digest_text(summary, report_url='', bold_style='whatsapp', max_chars=DIGEST_MAX_CHARS):
    """
    Format a concise plain-text or WhatsApp/Telegram-styled Weekly Executive Summary.
    bold_style: 'whatsapp' (*text*), 'plain' (no markers), or 'telegram_html' (<b>text</b>).
    """
    sec = _build_digest_sections(summary)
    is_tg_html = bold_style == 'telegram_html'

    def esc(val):
        return html.escape(str(val)) if is_tg_html else str(val)

    def bold(val):
        s = esc(val)
        if bold_style == 'whatsapp':
            return f"*{s}*"
        if is_tg_html:
            return f"<b>{s}</b>"
        return s

    lines = [
        bold(sec['title']),
        esc(sec['subtitle']),
        "",
    ]

    for label, val in sec['kpi_items']:
        lines.append(f"{bold(label + ':')} {esc(val)}")

    def _add_block(heading, items):
        if not items:
            return
        lines.append("")
        lines.append(bold(heading + ':'))
        for item in items:
            lines.append(f"• {esc(item)}")

    _add_block('Cycle Split (Overlapping Week)', sec['split_bullets'])
    _add_block('Category Highlights', sec['category_bullets'])
    _add_block('Accounts Snapshot', sec['account_bullets'])
    _add_block('Audit Callouts', sec['audit_bullets'])

    if report_url:
        lines.append("")
        if is_tg_html and (report_url.startswith('http://') or report_url.startswith('https://')):
            safe_url = html.escape(report_url, quote=True)
            lines.append(f'🔗 <a href="{safe_url}">Open Full Weekly Report</a>')
            lines.append(f'<code>{html.escape(report_url)}</code>')
        else:
            lines.append(f"Full Report: {esc(report_url)}")

    text = "\n".join(lines).strip()
    if max_chars and len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text


def format_weekly_email_subject(summary):
    return f"Pesa Track Weekly Exec Summary • {summary['week_slug']} ({summary['week_label']})"


def format_weekly_email_text(summary, report_url=''):
    return format_weekly_digest_text(
        summary, report_url=report_url, bold_style='plain', max_chars=0
    )


def format_weekly_email_html(summary, report_url=''):
    """Render a clean, responsive HTML email body matching the Weekly Executive Summary."""
    sec = _build_digest_sections(summary)
    c = summary.get('currency', 'KES')
    kpis = summary.get('kpis', {})
    budget = summary.get('budget')
    burn = summary.get('burn', {})
    accts_summary = summary.get('accounts_summary', {})

    def _bullet_rows(items):
        if not items:
            return ''
        lis = ''.join(
            f'<li style="margin:0 0 6px 0;color:#334155;font-size:14px;line-height:1.45;">{html.escape(item)}</li>'
            for item in items
        )
        return f'<ul style="margin:8px 0 0 0;padding-left:18px;">{lis}</ul>'

    def _section_card(heading, body_html):
        if not body_html:
            return ''
        return (
            '<div style="margin-top:16px;padding:16px;border:1px solid #e2e8f0;border-radius:12px;background:#ffffff;">'
            f'<div style="font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;color:#64748b;">{html.escape(heading)}</div>'
            f'{body_html}'
            '</div>'
        )

    kpi_cards = (
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:separate;border-spacing:8px;margin:12px -8px 0 -8px;">'
        '<tr>'
        '<td width="50%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px;vertical-align:top;">'
        '<div style="font-size:11px;font-weight:700;text-transform:uppercase;color:#64748b;">Spent This Week</div>'
        f'<div style="margin-top:4px;font-size:20px;font-weight:700;color:#ea580c;">{html.escape(_fmt_money(kpis.get("week_spend", 0), c))}</div>'
        f'<div style="margin-top:2px;font-size:12px;color:#64748b;">{html.escape(_fmt_money(kpis.get("week_daily_avg", 0), c))}/day &bull; {int(kpis.get("week_tx_count", 0))} txns</div>'
        '</td>'
        '<td width="50%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px;vertical-align:top;">'
        '<div style="font-size:11px;font-weight:700;text-transform:uppercase;color:#64748b;">Liquid Cash Available</div>'
        f'<div style="margin-top:4px;font-size:20px;font-weight:700;color:#0f172a;">{html.escape(_fmt_money(accts_summary.get("liquid_balance", 0), c))}</div>'
        f'<div style="margin-top:2px;font-size:12px;color:#64748b;">Pots: {html.escape(_fmt_money(accts_summary.get("pots_balance", 0), c))}</div>'
        '</td>'
        '</tr>'
    )

    if budget:
        kpi_cards += (
            '<tr>'
            '<td width="50%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px;vertical-align:top;">'
            f'<div style="font-size:11px;font-weight:700;text-transform:uppercase;color:#64748b;">Cycle ({html.escape(budget["name"])})</div>'
            f'<div style="margin-top:4px;font-size:18px;font-weight:700;color:#0f172a;">{html.escape(_fmt_money(budget["cycle_spent"], c))}</div>'
            f'<div style="margin-top:2px;font-size:12px;color:#64748b;">of {html.escape(_fmt_money(budget["budget_cap"], c))} ({burn.get("budget_used_pct", 0)}%)</div>'
            '</td>'
            '<td width="50%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px;vertical-align:top;">'
            '<div style="font-size:11px;font-weight:700;text-transform:uppercase;color:#64748b;">Remaining &amp; Pace</div>'
            f'<div style="margin-top:4px;font-size:18px;font-weight:700;color:#059669;">{html.escape(_fmt_money(budget["remaining_budget"], c))}</div>'
            f'<div style="margin-top:2px;font-size:12px;color:#64748b;">{html.escape(burn.get("pace_label", "N/A"))} &bull; Proj {html.escape(_fmt_money(burn.get("projected_total", 0), c))}</div>'
            '</td>'
            '</tr>'
        )
    kpi_cards += '</table>'

    cta_html = ''
    if report_url:
        safe_url = html.escape(report_url, quote=True)
        cta_html = (
            '<div style="margin-top:20px;padding:16px;border-radius:12px;background:#fff7ed;border:1px solid #fed7aa;text-align:center;">'
            f'<a href="{safe_url}" style="display:inline-block;background:#ea580c;color:#ffffff;text-decoration:none;font-weight:700;font-size:14px;padding:11px 22px;border-radius:999px;">Open Full Weekly Report &rarr;</a>'
            f'<div style="margin-top:10px;font-size:12px;color:#64748b;word-break:break-all;">Report Link: <a href="{safe_url}" style="color:#ea580c;">{html.escape(report_url)}</a></div>'
            '</div>'
        )

    sections_html = (
        _section_card('Cycle Split (Overlapping Week)', _bullet_rows(sec['split_bullets']))
        + _section_card('Category Highlights', _bullet_rows(sec['category_bullets']))
        + _section_card('Accounts Snapshot', _bullet_rows(sec['account_bullets']))
        + _section_card('Audit Callouts', _bullet_rows(sec['audit_bullets']))
    )

    return (
        '<!doctype html><html><body style="margin:0;padding:24px 12px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#0f172a;">'
        '<div style="max-width:640px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:16px;padding:24px;">'
        '<div style="display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #e2e8f0;padding-bottom:14px;">'
        '<div>'
        '<div style="font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:#ea580c;">Pesa Track</div>'
        f'<h1 style="margin:4px 0 0 0;font-size:22px;line-height:1.25;color:#0f172a;">{html.escape(sec["title"])}</h1>'
        f'<p style="margin:4px 0 0 0;font-size:14px;color:#64748b;">{html.escape(sec["subtitle"])}</p>'
        '</div>'
        '</div>'
        f'{kpi_cards}'
        f'{sections_html}'
        f'{cta_html}'
        '<p style="margin:20px 0 0 0;font-size:11px;color:#94a3b8;text-align:center;">Sent by Pesa Track Budget Management</p>'
        '</div></body></html>'
    )


def format_weekly_telegram_message(summary, report_url='', html_mode=True):
    """Format a Weekly Executive Summary for Telegram (HTML parse_mode or plain text)."""
    return format_weekly_digest_text(
        summary,
        report_url=report_url,
        bold_style='telegram_html' if html_mode else 'plain',
        max_chars=DIGEST_MAX_CHARS,
    )


def build_telegram_share_url(message_text, report_url=''):
    """Build a free t.me/share/url link for manual sharing in Telegram."""
    params = {'text': message_text or ''}
    if report_url and (report_url.startswith('http://') or report_url.startswith('https://')):
        params['url'] = report_url
    return f"https://t.me/share/url?{urllib.parse.urlencode(params)}"


def _record_channel_log(config, channel, recipient, status, detail, preview, snapshot=None, week_slug='', dry_run=False):
    log = ReportDeliveryLog.objects.create(
        user=config.user,
        channel=channel,
        snapshot=snapshot,
        week_slug=week_slug,
        provider=config.provider,
        recipient=recipient,
        status=status,
        detail=detail,
        message_preview=preview[:2000],
    )
    if not dry_run:
        config.last_status = status
        config.last_error = '' if status == 'sent' else detail
        if status == 'sent':
            config.last_sent_at = timezone.now()
        config.save(update_fields=['last_status', 'last_error', 'last_sent_at', 'updated_at'])
    return log


def send_email_report(config, summary, report_url='', snapshot=None, dry_run=False):
    """
    Send the Weekly Executive Summary via Email (Gmail SMTP, Custom SMTP, or Django Default Mailer).
    Returns (ok: bool, detail: str, log: ReportDeliveryLog).
    """
    recipient = (config.recipient_email or '').strip()
    week_slug = summary.get('week_slug', '')
    subject = format_weekly_email_subject(summary)
    text_body = format_weekly_email_text(summary, report_url=report_url)
    html_body = format_weekly_email_html(summary, report_url=report_url)

    if dry_run:
        log = _record_channel_log(
            config, 'email', recipient, 'dry_run',
            f"Dry run prepared for provider '{config.provider}'.",
            f"Subject: {subject}\n\n{text_body}",
            snapshot=snapshot, week_slug=week_slug, dry_run=True,
        )
        return True, f"Dry run ready ({config.get_provider_display()}).", log

    try:
        if not recipient:
            raise ValueError("Recipient email address is required.")

        if config.provider == 'gmail_smtp':
            username = (config.smtp_username or '').strip()
            password = (config.smtp_password or '').strip()
            if not username or not password:
                raise ValueError(
                    "Gmail SMTP requires your Gmail address and a 16-character Google App Password."
                )
            connection = get_connection(
                backend='django.core.mail.backends.smtp.EmailBackend',
                host='smtp.gmail.com',
                port=587,
                username=username,
                password=password,
                use_tls=True,
                use_ssl=False,
                timeout=15,
            )
            sender = (config.from_email or '').strip() or username
        elif config.provider == 'custom_smtp':
            host = (config.smtp_host or '').strip()
            if not host:
                raise ValueError("Custom SMTP provider requires an SMTP host.")
            port = int(config.smtp_port or (465 if config.smtp_use_ssl else 587))
            username = (config.smtp_username or '').strip() or None
            password = (config.smtp_password or '').strip() or None
            connection = get_connection(
                backend='django.core.mail.backends.smtp.EmailBackend',
                host=host,
                port=port,
                username=username,
                password=password,
                use_tls=bool(config.smtp_use_tls),
                use_ssl=bool(config.smtp_use_ssl),
                timeout=15,
            )
            sender = (
                (config.from_email or '').strip()
                or (config.smtp_username or '').strip()
                or getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@pesatrack.local')
            )
        elif config.provider == 'django_default':
            connection = get_connection()
            sender = (
                (config.from_email or '').strip()
                or getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@pesatrack.local')
            )
        else:
            raise ValueError(f"Unsupported email provider: {config.provider}")

        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=sender,
            to=[recipient],
            connection=connection,
        )
        msg.attach_alternative(html_body, 'text/html')
        msg.send(fail_silently=False)

        detail = f"Email sent to {recipient} via {config.get_provider_display()}."
        log = _record_channel_log(
            config, 'email', recipient, 'sent', detail,
            f"Subject: {subject}\n\n{text_body}",
            snapshot=snapshot, week_slug=week_slug, dry_run=False,
        )
        return True, detail, log

    except (smtplib.SMTPException, OSError, TimeoutError, ValueError) as exc:
        err_msg = str(exc)
        log = _record_channel_log(
            config, 'email', recipient, 'failed', err_msg,
            f"Subject: {subject}\n\n{text_body}",
            snapshot=snapshot, week_slug=week_slug, dry_run=False,
        )
        return False, err_msg, log


def send_telegram_message(config, summary, report_url='', snapshot=None, dry_run=False):
    """
    Send the Weekly Executive Summary via Telegram Bot API (free) or t.me/share link.
    Returns (ok: bool, detail: str, log: ReportDeliveryLog).
    """
    chat_id = (config.chat_id or '').strip()
    week_slug = summary.get('week_slug', '')
    plain_text = format_weekly_telegram_message(summary, report_url=report_url, html_mode=False)
    html_text = format_weekly_telegram_message(summary, report_url=report_url, html_mode=True)

    if dry_run:
        log = _record_channel_log(
            config, 'telegram', chat_id, 'dry_run',
            f"Dry run prepared for provider '{config.provider}'.",
            plain_text,
            snapshot=snapshot, week_slug=week_slug, dry_run=True,
        )
        return True, f"Dry run ready ({config.get_provider_display()}).", log

    if config.provider == 'share_link':
        share_url = build_telegram_share_url(plain_text, report_url=report_url)
        log = _record_channel_log(
            config, 'telegram', chat_id or 't.me/share', 'sent',
            f"Generated Telegram share link: {share_url}",
            plain_text,
            snapshot=snapshot, week_slug=week_slug, dry_run=False,
        )
        return True, share_url, log

    try:
        if config.provider != 'bot_api':
            raise ValueError(f"Unsupported Telegram provider: {config.provider}")

        token = (config.bot_token or '').strip()
        if not token or not chat_id:
            raise ValueError("Telegram Bot API requires both a Bot Token and a Chat ID.")

        endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            'chat_id': chat_id,
            'text': html_text,
            'parse_mode': 'HTML',
            'disable_notification': bool(config.disable_notification),
            'disable_web_page_preview': False,
        }
        status_code, body = _post_json(endpoint, payload)
        try:
            parsed = json.loads(body) if body else {}
        except ValueError:
            parsed = {}
        if parsed and parsed.get('ok') is False:
            raise ValueError(f"Telegram API error: {parsed.get('description', body[:240])}")

        msg_id = (parsed.get('result') or {}).get('message_id') if isinstance(parsed, dict) else None
        detail = (
            f"Telegram message #{msg_id} sent to chat {chat_id}."
            if msg_id
            else f"Telegram HTTP {status_code}: {body[:200]}"
        )
        log = _record_channel_log(
            config, 'telegram', chat_id, 'sent', detail,
            plain_text,
            snapshot=snapshot, week_slug=week_slug, dry_run=False,
        )
        return True, detail, log

    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode('utf-8', errors='replace') if exc.fp else str(exc)
        err_msg = f"HTTP {exc.code}: {err_body[:300]}"
        log = _record_channel_log(
            config, 'telegram', chat_id, 'failed', err_msg,
            plain_text,
            snapshot=snapshot, week_slug=week_slug, dry_run=False,
        )
        return False, err_msg, log
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        err_msg = str(exc)
        log = _record_channel_log(
            config, 'telegram', chat_id, 'failed', err_msg,
            plain_text,
            snapshot=snapshot, week_slug=week_slug, dry_run=False,
        )
        return False, err_msg, log
