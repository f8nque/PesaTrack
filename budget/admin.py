from django.contrib import admin
from .models import (
    EmailConfig,
    ReportDeliveryLog,
    RevenueSource,
    TelegramConfig,
    WeeklyReportSnapshot,
    WhatsAppConfig,
    WhatsAppDeliveryLog,
)


@admin.register(RevenueSource)
class RevenueSourceAdmin(admin.ModelAdmin):
    list_display = ('user', 'name', 'source_type', 'payer_name', 'default_account', 'is_active')


@admin.register(WhatsAppConfig)
class WhatsAppConfigAdmin(admin.ModelAdmin):
    list_display = ('user', 'provider', 'is_enabled', 'recipient_number', 'last_status', 'last_sent_at')


@admin.register(EmailConfig)
class EmailConfigAdmin(admin.ModelAdmin):
    list_display = ('user', 'provider', 'is_enabled', 'recipient_email', 'last_status', 'last_sent_at')


@admin.register(TelegramConfig)
class TelegramConfigAdmin(admin.ModelAdmin):
    list_display = ('user', 'provider', 'is_enabled', 'chat_id', 'last_status', 'last_sent_at')


@admin.register(WeeklyReportSnapshot)
class WeeklyReportSnapshotAdmin(admin.ModelAdmin):
    list_display = ('user', 'week_slug', 'week_start', 'week_end', 'is_share_active', 'generated_at')


@admin.register(WhatsAppDeliveryLog)
class WhatsAppDeliveryLogAdmin(admin.ModelAdmin):
    list_display = ('user', 'week_slug', 'provider', 'status', 'recipient', 'created_at')


@admin.register(ReportDeliveryLog)
class ReportDeliveryLogAdmin(admin.ModelAdmin):
    list_display = ('user', 'channel', 'week_slug', 'provider', 'status', 'recipient', 'created_at')
