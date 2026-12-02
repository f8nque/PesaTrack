from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from budget.models import (
    EmailConfig,
    ReportDeliveryLog,
    TelegramConfig,
    WhatsAppConfig,
    WhatsAppDeliveryLog,
)
from budget.notifications import (
    build_report_url,
    create_or_refresh_snapshot,
    format_weekly_email_text,
    format_weekly_telegram_message,
    get_or_create_email_config,
    get_or_create_telegram_config,
    get_or_create_whatsapp_config,
    send_email_report,
    send_telegram_message,
)
from budget.reporting import compute_weekly_executive_summary, parse_week_spec
from budget.whatsapp import format_weekly_whatsapp_message, send_whatsapp_message


class Command(BaseCommand):
    help = 'Generate and send Weekly Executive Summary reports via Email, Telegram, and/or WhatsApp.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--channel',
            type=str,
            choices=['all', 'whatsapp', 'email', 'telegram'],
            default='all',
            help='Delivery channel to run: all (default), email, telegram, or whatsapp.',
        )
        parser.add_argument(
            '--week',
            type=str,
            default='',
            help='ISO week (e.g. 2026-W49), date (YYYY-MM-DD), or "current". Defaults to most recent completed week.',
        )
        parser.add_argument(
            '--user',
            type=str,
            default='',
            help='Target a specific username (otherwise sends to all users with the channel enabled).',
        )
        parser.add_argument(
            '--base-url',
            type=str,
            default='',
            help='Optional base URL (e.g. https://budget.example.com) for full report links.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview formatted messages without sending emails or calling external APIs.',
        )
        parser.add_argument(
            '--force',
            action='store_true',
            help='Send even if a summary for this week was already sent on that channel.',
        )

    def _resolve_configs(self, channel, user_obj):
        cfg_map = {
            'whatsapp': (WhatsAppConfig, get_or_create_whatsapp_config),
            'email': (EmailConfig, get_or_create_email_config),
            'telegram': (TelegramConfig, get_or_create_telegram_config),
        }
        model_cls, getter = cfg_map[channel]
        if user_obj is not None:
            return [getter(user_obj)]
        return list(model_cls.objects.filter(is_enabled=True).select_related('user'))

    def _already_sent(self, channel, user, week_slug):
        if channel == 'whatsapp':
            return WhatsAppDeliveryLog.objects.filter(
                user=user, week_slug=week_slug, status='sent'
            ).exists()
        return ReportDeliveryLog.objects.filter(
            user=user, channel=channel, week_slug=week_slug, status='sent'
        ).exists()

    def handle(self, *args, **options):
        channel_opt = options['channel']
        channels = ['whatsapp', 'email', 'telegram'] if channel_opt == 'all' else [channel_opt]
        week_arg = (options['week'] or '').strip() or None
        username = (options['user'] or '').strip()
        base_url = (options['base_url'] or '').strip()
        dry_run = bool(options['dry_run'])
        force = bool(options['force'])

        target_user = None
        if username:
            User = get_user_model()
            target_user = User.objects.filter(username=username).first()
            if not target_user:
                raise CommandError(f'User "{username}" not found.')

        sent_count = 0
        failed_count = 0
        matched_any = False

        for channel in channels:
            configs = self._resolve_configs(channel, target_user)
            if target_user is not None and channel_opt == 'all':
                configs = [c for c in configs if c.is_enabled]
            if not configs:
                continue
            matched_any = True

            for cfg in configs:
                user = cfg.user
                try:
                    tz = ZoneInfo(cfg.timezone_name or 'Africa/Nairobi')
                except (ZoneInfoNotFoundError, KeyError, ValueError):
                    tz = ZoneInfo('Africa/Nairobi')
                local_today = timezone.now().astimezone(tz).date()

                spec = parse_week_spec(week_arg, reference_date=local_today)
                week_slug = spec['week_slug']

                if not dry_run and not force and self._already_sent(channel, user, week_slug):
                    self.stdout.write(
                        self.style.NOTICE(
                            f'Skipping {user.username} [{channel}] ({week_slug}): already sent. Use --force to resend.'
                        )
                    )
                    continue

                summary = compute_weekly_executive_summary(user, week_slug, reference_date=local_today)
                report_url = build_report_url(
                    user, summary, config=cfg, base_url=base_url, create_snapshot=not dry_run
                )
                snapshot = (
                    create_or_refresh_snapshot(user, summary, report_url=report_url)
                    if (cfg.auto_snapshot_on_send and not dry_run)
                    else None
                )

                if channel == 'whatsapp':
                    preview_text = format_weekly_whatsapp_message(summary, report_url=report_url)
                elif channel == 'email':
                    preview_text = format_weekly_email_text(summary, report_url=report_url)
                else:
                    preview_text = format_weekly_telegram_message(summary, report_url=report_url, html_mode=False)

                if dry_run:
                    self.stdout.write(f'--- DRY RUN [{channel}]: {user.username} ({week_slug}) ---')
                    self.stdout.write(preview_text)
                    self.stdout.write('--- END DRY RUN ---')

                if not dry_run and channel == 'whatsapp' and cfg.provider == 'wa_me':
                    self.stdout.write(
                        self.style.WARNING(
                            f'{user.username} [whatsapp] ({week_slug}): provider is wa_me (click-to-chat only). '
                            f'Link: {report_url}'
                        )
                    )
                    continue

                if not dry_run and channel == 'telegram' and cfg.provider == 'share_link':
                    self.stdout.write(
                        self.style.WARNING(
                            f'{user.username} [telegram] ({week_slug}): provider is share_link (manual t.me link only). '
                            f'Link: {report_url}'
                        )
                    )
                    continue

                if channel == 'whatsapp':
                    ok, detail, _ = send_whatsapp_message(
                        cfg, preview_text, snapshot=snapshot, week_slug=week_slug,
                        report_url=report_url, dry_run=dry_run,
                    )
                elif channel == 'email':
                    ok, detail, _ = send_email_report(
                        cfg, summary, report_url=report_url, snapshot=snapshot, dry_run=dry_run,
                    )
                else:
                    ok, detail, _ = send_telegram_message(
                        cfg, summary, report_url=report_url, snapshot=snapshot, dry_run=dry_run,
                    )

                if ok:
                    sent_count += 1
                    self.stdout.write(self.style.SUCCESS(f'{user.username} [{channel}] ({week_slug}): {detail}'))
                else:
                    failed_count += 1
                    self.stderr.write(self.style.ERROR(f'{user.username} [{channel}] ({week_slug}) failed: {detail}'))

        if not matched_any:
            self.stdout.write(self.style.WARNING(f'No users have {channel_opt} weekly digest enabled.'))

        if failed_count:
            raise CommandError(f'Completed with {failed_count} failure(s) and {sent_count} success(es).')
