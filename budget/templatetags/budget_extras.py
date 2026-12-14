from decimal import Decimal, InvalidOperation
from django import template
from django.conf import settings

register = template.Library()

ACCOUNT_KINDS_META = {
    'bank': {'name': 'Bank Account', 'icon': '🏦'},
    'mpesa': {'name': 'M-Pesa Mobile Money', 'icon': '📱'},
    'cash': {'name': 'Cash Wallet', 'icon': '💵'},
    'sacco': {'name': 'SACCO Account', 'icon': '🤝'},
    'mmf': {'name': 'Money Market Fund (MMF)', 'icon': '📈'},
    'investment': {'name': 'Investment / Stocks', 'icon': '💎'},
    'credit_card': {'name': 'Credit Card', 'icon': '💳'},
    'debtors': {'name': 'Debtors', 'icon': '🧾'},
    'creditors': {'name': 'Creditors', 'icon': '💸'},
}

REVENUE_SOURCE_TYPES_META = {
    'salary': {'name': 'Salary / Employment', 'icon': '💼'},
    'service': {'name': 'Service Rendered', 'icon': '🛠️'},
    'business': {'name': 'Business / Sales', 'icon': '🏪'},
    'freelance': {'name': 'Freelance / Gig', 'icon': '💻'},
    'rental': {'name': 'Rental Income', 'icon': '🏠'},
    'investment': {'name': 'Dividends / Interest', 'icon': '📈'},
    'gift': {'name': 'Gift / Allowance', 'icon': '🎁'},
    'other': {'name': 'Other Revenue', 'icon': '💰'},
}


@register.filter
def money(value):
    """Format a numeric value with the configured currency (default KES)."""
    currency = getattr(settings, 'CURRENCY', 'KES')
    try:
        num = Decimal(str(value or 0))
    except (InvalidOperation, ValueError, TypeError):
        num = Decimal('0')
    sign = '-' if num < 0 else ''
    return f"{sign}{currency} {abs(num):,.2f}"


@register.filter
def abs_val(value):
    """Return the absolute numeric value."""
    try:
        return abs(Decimal(str(value or 0)))
    except (InvalidOperation, ValueError, TypeError):
        return 0


@register.filter
def kind_icon(kind):
    """Return emoji icon for an account kind."""
    return ACCOUNT_KINDS_META.get(kind, {}).get('icon', '💰')


@register.filter
def kind_name(kind):
    """Return human-readable label for an account kind."""
    return ACCOUNT_KINDS_META.get(kind, {}).get('name', str(kind))


@register.filter
def revenue_type_icon(source_type):
    """Return emoji icon for a revenue source type."""
    return REVENUE_SOURCE_TYPES_META.get(source_type, {}).get('icon', '💰')


@register.filter
def revenue_type_name(source_type):
    """Return human-readable label for a revenue source type."""
    return REVENUE_SOURCE_TYPES_META.get(source_type, {}).get('name', str(source_type))


@register.filter
def get_item(mapping, key):
    """Lookup a key in a dict from a template."""
    if isinstance(mapping, dict):
        return mapping.get(key)
    return None
