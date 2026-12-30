import calendar
import json
from datetime import date, time as dt_time, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:
    from backports.zoneinfo import ZoneInfo, ZoneInfoNotFoundError


from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError
from django.db.models import Count, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .excel import build_xlsx
from .models import (
    Account, Budget, BudgetCategory, BudgetGroupCategory, BudgetItem,
    Creditor, Debt, EmailConfig, MpesaCategorizerModel, MpesaIngestConfig,
    MpesaMessage, ReportDeliveryLog, RevenueSource, SpentCategory,
    TelegramConfig, Transaction, WeeklyReportSnapshot, WhatsAppConfig,
    WhatsAppDeliveryLog, total,
)
from .mpesa import (
    get_or_create_mpesa_config, ingest_mpesa_messages, post_mpesa_messages,
    process_mpesa_messages, train_batch_mpesa_messages,
    train_single_mpesa_message,
)
from .notifications import (
    build_report_links, build_report_url, build_telegram_share_url,
    create_or_refresh_snapshot, format_weekly_email_html,
    format_weekly_email_subject, format_weekly_email_text,
    format_weekly_telegram_message, get_or_create_email_config,
    get_or_create_telegram_config, get_or_create_whatsapp_config,
    send_email_report, send_telegram_message,
)
from .reporting import compute_weekly_executive_summary, parse_week_spec
from .services import (
    build_categories_template_sheets, compute_account_insights,
    compute_budget_category_actual, compute_creditor_analysis, compute_debt_analysis,
    compute_period_budget_spend, compute_revenue_analysis, compute_summary,
    import_categories_from_xlsx, parse_month, reconcile_account_balance,
    resolve_default_account, resolve_or_create_revenue_source,
    resolve_or_register_creditor_account, resolve_or_register_debtor_account,
)
from .templatetags.budget_extras import ACCOUNT_KINDS_META, REVENUE_SOURCE_TYPES_META
from .whatsapp import (
    build_wa_me_url, format_weekly_whatsapp_message,
    normalize_e164, send_whatsapp_message,
)

NAV_GROUPS = [
    {
        'title': 'Daily',
        'items': [
            {'id': 'today', 'url_name': 'today', 'label': "Today's Spend"},
            {'id': 'mpesa', 'url_name': 'mpesa_inbox', 'label': 'Mpesa SMS'},
            {'id': 'transactions', 'url_name': 'transactions', 'label': 'Transaction'},
        ],
    },
    {
        'title': 'Accounts',
        'items': [
            {'id': 'budget', 'url_name': 'budget', 'label': 'Budget Plans'},
            {'id': 'accounts', 'url_name': 'accounts', 'label': 'Accounts'},
            {'id': 'revenue', 'url_name': 'revenue', 'label': 'Revenues & inflows'},
            {'id': 'debts', 'url_name': 'debts', 'label': 'Debts'},
            {'id': 'creditors', 'url_name': 'creditors', 'label': 'Creditors'},
        ],
    },
    {
        'title': 'Reports',
        'items': [
            {'id': 'reports', 'url_name': 'weekly_report', 'label': 'Weekly summary'},
            {'id': 'health_report', 'url_name': 'financial_health', 'label': 'Financial Health'},
        ],
    },
    {
        'title': 'Setup',
        'items': [
            {'id': 'categories', 'url_name': 'categories', 'label': 'Categories'},
            {'id': 'setup', 'setup_tab': 'whatsapp', 'url_name': 'setup_whatsapp', 'label': 'Whatsapp'},
            {'id': 'setup', 'setup_tab': 'email', 'url_name': 'setup_email', 'label': 'Email'},
            {'id': 'setup', 'setup_tab': 'telegram', 'url_name': 'setup_telegram', 'label': 'Telegram'},
        ],
    },
]

NAV_TABS = [item for grp in NAV_GROUPS for item in grp['items']]


def _base_context(active_tab):
    return {
        'nav_tabs': NAV_TABS,
        'nav_groups': NAV_GROUPS,
        'active_tab': active_tab,
        'currency': getattr(settings, 'CURRENCY', 'KES'),
    }


def _safe_redirect(request, fallback_name):
    nxt = request.POST.get('next') or request.GET.get('next')
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        return redirect(nxt)
    return redirect(fallback_name)


def _parse_decimal(raw, field_name='amount', allow_zero=False):
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f'Please enter a valid {field_name}.')
    if allow_zero:
        if val < 0:
            raise ValueError(f'{field_name.capitalize()} cannot be negative.')
    elif val <= 0:
        raise ValueError(f'{field_name.capitalize()} must be greater than zero.')
    return val


def _parse_date(raw, default=None):
    if not raw:
        return default or timezone.localdate()
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        return default or timezone.localdate()


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def login_view(request):
    if request.user.is_authenticated:
        return redirect('today')
    error = ''
    username = ''
    if request.method == 'POST':
        username = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            nxt = request.POST.get('next') or request.GET.get('next')
            if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
                return redirect(nxt)
            return redirect('today')
        error = 'Check your username and password.'
    return render(request, 'budget/login.html', {
        'mode': 'login',
        'error': error,
        'username': username,
        'next': request.GET.get('next', ''),
    })


def register_view(request):
    if request.user.is_authenticated:
        return redirect('today')
    error = ''
    username = ''
    if request.method == 'POST':
        username = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        if not username or not password:
            error = 'Username and password are required.'
        elif User.objects.filter(username=username).exists():
            error = 'That username is already taken.'
        else:
            user = User.objects.create_user(username=username, password=password)
            login(request, user)
            return redirect('today')
    return render(request, 'budget/login.html', {
        'mode': 'register',
        'error': error,
        'username': username,
        'next': '',
    })


@require_POST
def logout_view(request):
    logout(request)
    return redirect('login')


# ---------------------------------------------------------------------------
# Today's Spends (Landing Page)
# ---------------------------------------------------------------------------

def _format_fee_narrative(tx):
    """Build a clear, descriptive narrative for a transaction fee shown in Today's Spends."""
    from_name = tx.account.name if tx.account else 'Account'
    desc = (tx.description or '').strip()
    if tx.kind == 'transfer':
        to_name = tx.to_account.name if tx.to_account else 'Account'
        route = f"{from_name} → {to_name}"
        generic_defaults = {
            'account transfer',
            f'transfer: {from_name} -> {to_name}'.lower(),
            f'transfer: {from_name} → {to_name}'.lower(),
        }
        if desc and desc.lower() not in generic_defaults:
            return f"Transfer fee ({route}): {desc}"
        return f"Transfer fee: {route}"
    base = desc or (tx.spent_category.name if tx.spent_category else 'Expense')
    return f"Transaction fee ({from_name}): {base}"


@login_required
def today_view(request):
    today = timezone.localdate()
    all_today_txs = list(
        Transaction.objects.filter(
            user=request.user,
            transaction_date=today,
            kind__in=('expense', 'transfer','adjustment'),
        )
        .select_related(
            'account',
            'to_account',
            'spent_category__budget_category__grouping',
            'fee_budget_category__grouping',
        )
        .order_by('-id')
    )
    categories = list(
        SpentCategory.objects.filter(user=request.user)
        .select_related('budget_category__grouping', 'savings_account')
        .order_by('name')
    )
    active_categories = [c for c in categories if c.is_active]
    active_accounts = list(
        Account.objects.filter(user=request.user, is_archived=False)
        .exclude(kind__in=('debtors', 'creditors'))
        .order_by('-is_default', 'name')
    )
    for a in active_accounts:
        a.balance_str = f"{Decimal(a.balance or 0):.2f}"
    acct_bal_map = {a.id: a.balance_str for a in active_accounts}
    funded_accounts = [a for a in active_accounts if Decimal(a.balance or 0) > 0]
    default_account = next((a for a in funded_accounts if a.is_default), funded_accounts[0] if funded_accounts else None)

    all_spend_entries = []
    for tx in all_today_txs:
        acct_name = tx.account.name if tx.account else ''
        if tx.account_id and tx.account_id not in acct_bal_map:
            acct_bal_map[tx.account_id] = f"{Decimal(tx.account.balance or 0):.2f}"
        acct_bal_str = acct_bal_map.get(tx.account_id, '0.00')
        is_savings_tx = (
            tx.kind == 'transfer'
            and (
                tx.is_savings_reversal
                or (tx.spent_category and tx.spent_category.is_savings)
                or tx.budget_category_id
            )
        )
        if tx.kind == 'expense' or tx.kind == 'adjustment' or is_savings_tx:
            cat_name = (
                tx.spent_category.name
                if tx.spent_category
                else (tx.budget_category.name if tx.budget_category else 'Uncategorised')
            )
            adjustment_cat_name = tx.budget_category if tx.kind == 'adjustment' else cat_name
            cat_path = (
                tx.spent_category.full_path
                if (tx.spent_category and tx.spent_category.full_path != cat_name)
                else (f"{tx.budget_category.grouping.name} > {tx.budget_category.name}" if (is_savings_tx and tx.budget_category) else '')
            )
            subtitle_extra = ''
            if is_savings_tx:
                dest_name = tx.to_account.name if tx.to_account else 'Account'
                if tx.is_savings_reversal:
                    subtitle_extra = f"Undo budget spent • {acct_name} → {dest_name}"
                else:
                    subtitle_extra = f"Savings → {dest_name}"
            all_spend_entries.append({
                'id': tx.id,
                'is_fee': False,
                'parent_kind': tx.kind,
                'is_savings_transfer': bool(is_savings_tx),
                'is_savings_reversal': bool(tx.is_savings_reversal),
                'narrative': tx.description or cat_name,
                'raw_description': tx.description,
                'account_id': tx.account_id,
                'account_name': acct_name,
                'account_balance_str': acct_bal_str,
                'adjustment_account_name': adjustment_cat_name,
                'subtitle_extra': subtitle_extra,
                'spent_category_id': tx.spent_category_id,
                'category_name': cat_name,
                'category_path': cat_path,
                'transaction_date': tx.transaction_date,
                'amount': tx.amount,
                'is_active': tx.is_active,
                'debt_id': tx.debt_id,
            })

        if tx.fee and tx.fee > 0:
            if tx.fee_budget_category:
                fee_cat_name = tx.fee_budget_category.name
                fee_cat_path = f"{tx.fee_budget_category.grouping.name} > {tx.fee_budget_category.name}"
            else:
                fee_cat_name = 'Transfer Fee' if tx.kind == 'transfer' else 'Transaction Fee'
                fee_cat_path = 'Account Transfer Tariff' if tx.kind == 'transfer' else 'Transaction Tariff'
            subtitle_extra = (
                f"Transfer {tx.amount:,.2f} → {tx.to_account.name}"
                if tx.kind == 'transfer' and tx.to_account
                else f"Fee on {tx.kind}"
            )
            all_spend_entries.append({
                'id': tx.id,
                'is_fee': True,
                'parent_kind': tx.kind,
                'narrative': _format_fee_narrative(tx),
                'raw_description': tx.description,
                'account_id': tx.account_id,
                'account_name': acct_name,
                'subtitle_extra': subtitle_extra,
                'spent_category_id': None,
                'category_name': fee_cat_name,
                'category_path': fee_cat_path,
                'transaction_date': tx.transaction_date,
                'amount': tx.fee,
                'is_active': tx.is_active,
            })

    search_query = (request.GET.get('q') or '').strip()
    selected_cat_raw = (request.GET.get('category') or '').strip()
    show_deactivated = request.GET.get('show_deactivated') == '1'

    selected_cat_id = int(selected_cat_raw) if selected_cat_raw.isdigit() else None

    filtered_txs = []
    for entry in all_spend_entries:
        if not show_deactivated and not entry['is_active']:
            continue
        if selected_cat_id and entry['spent_category_id'] != selected_cat_id:
            continue
        if search_query:
            q = search_query.lower()
            haystack = ' '.join([
                entry['narrative'] or '',
                entry['category_name'] or '',
                entry['category_path'] or '',
                entry['account_name'] or '',
                entry['subtitle_extra'] or '',
            ]).lower()
            if q not in haystack:
                continue
        filtered_txs.append(entry)

    active_count = sum(1 for entry in all_spend_entries if entry['is_active'])
    deactivated_count = len(all_spend_entries) - active_count
    today_total = sum(
        (
            -entry['amount'] if entry.get('is_savings_reversal') else entry['amount']
            for entry in all_spend_entries if entry['is_active']
        ),
        Decimal('0')
    )

    # Map active recorded categories by date & account so modal JS can mark duplicates cleanly
    active_cat_dates = Transaction.objects.filter(
        user=request.user,
        is_active=True,
        spent_category__isnull=False,
        is_savings_reversal=False,
    ).values('id', 'spent_category_id', 'account_id', 'transaction_date')
    recorded_map = {}
    for row in active_cat_dates:
        d_str = row['transaction_date'].isoformat()
        recorded_map.setdefault(d_str, []).append({
            'tx_id': row['id'],
            'cat_id': row['spent_category_id'],
            'account_id': row['account_id'],
        })

    accounts_meta = {
        a.id: {
            'id': a.id,
            'name': a.name,
            'balance': float(a.balance or 0),
            'balance_str': a.balance_str,
            'display': f"{a.name} ({Decimal(a.balance or 0):,.2f})",
        }
        for a in active_accounts
    }

    ctx = {
        **_base_context('today'),
        'today': today,
        'today_iso': today.isoformat(),
        'transactions': filtered_txs,
        'categories': categories,
        'active_categories': active_categories,
        'active_accounts': active_accounts,
        'funded_accounts': funded_accounts,
        'default_account': default_account,
        'search_query': search_query,
        'selected_cat_id': selected_cat_id,
        'show_deactivated': show_deactivated,
        'stats': {
            'total': len(all_spend_entries),
            'active': active_count,
            'deactivated': deactivated_count,
        },
        'today_total': today_total,
        'recorded_map_json': json.dumps(recorded_map),
        'accounts_json': json.dumps(accounts_meta),
    }
    return render(request, 'budget/today.html', ctx)


@login_required
@require_POST
def today_save(request):
    tx_id = (request.POST.get('id') or '').strip()
    tx_date = _parse_date(request.POST.get('date'))
    cat_id_raw = (request.POST.get('category') or '').strip()
    acct_id_raw = (request.POST.get('account') or '').strip()
    narrative = (request.POST.get('narrative') or '').strip()
    is_active = request.POST.get('is_active') == 'on'

    try:
        amount = _parse_decimal(request.POST.get('amount'), 'amount')
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('today')

    spent_category = None
    if cat_id_raw:
        spent_category = get_object_or_404(SpentCategory, pk=cat_id_raw, user=request.user)

    account = None
    if acct_id_raw:
        account = get_object_or_404(Account, pk=acct_id_raw, user=request.user)
    else:
        account = resolve_default_account(request.user)

    instance = None
    if tx_id:
        instance = get_object_or_404(Transaction, pk=tx_id, user=request.user)
        if instance.kind == 'transfer' and instance.is_savings_reversal:
            messages.error(request, 'Edit savings reversal transfers from the Transactions page.')
            return redirect('today')
    else:
        is_active = True

    target_kind = 'expense'
    to_account = None
    is_savings_reversal = False
    if spent_category and spent_category.is_savings and spent_category.savings_account_id:
        target_kind = 'transfer'
        to_account = spent_category.savings_account
        if account and to_account.pk == account.pk:
            messages.error(
                request,
                f'"{spent_category.name}" transfers to "{to_account.name}". '
                f'Pick a different source account to fund this savings category.'
            )
            return redirect('today')

    # Enforce sufficient account balance when recording/keeping an active spend
    if is_active:
        bal_err = _validate_account_balance(account, amount, existing_tx=instance)
        if bal_err:
            messages.error(request, bal_err)
            return redirect('today')

    # Enforce one active entry per category, date, and account
    if spent_category and is_active and not is_savings_reversal:
        existing = _find_duplicate_category_tx(
            request.user, tx_date, spent_category, account,
            exclude_pk=instance.pk if instance else None,
        )
        if existing:
            acct_label = account.name if account else 'No account'
            messages.error(
                request,
                f'An entry for category "{spent_category.name}" on {tx_date} for "{acct_label}" '
                f'already exists (TX-{existing.id}). Only one entry per category, date, and account is allowed.'
            )
            return redirect('today')

    if instance:
        instance.kind = target_kind
        instance.transaction_date = tx_date
        instance.spent_category = spent_category
        instance.account = account
        instance.to_account = to_account
        instance.is_savings_reversal = is_savings_reversal
        instance.amount = amount
        instance.description = narrative
        instance.is_active = is_active
        instance.save()
        label = 'Savings transfer' if target_kind == 'transfer' else 'Spend'
        messages.success(request, f'{label} TX-{instance.id} updated.')
    else:
        tx = Transaction.objects.create(
            user=request.user,
            kind=target_kind,
            account=account,
            to_account=to_account,
            spent_category=spent_category,
            is_savings_reversal=is_savings_reversal,
            amount=amount,
            transaction_date=tx_date,
            description=narrative,
            is_active=True,
        )
        if target_kind == 'transfer':
            messages.success(
                request,
                f'Savings TX-{tx.id} transferred from {account.name} to {to_account.name} and deducted from budget.'
            )
        else:
            messages.success(request, f'Spend TX-{tx.id} recorded.')

    return redirect('today')


# ---------------------------------------------------------------------------
# Categories (3-tier)
# ---------------------------------------------------------------------------

@login_required
def categories_view(request):
    tab = request.GET.get('tab', 'grouping')
    if tab not in ('grouping', 'budget', 'spent'):
        tab = 'grouping'
    search_query = (request.GET.get('q') or '').strip()
    q = search_query.lower()

    groups = list(BudgetGroupCategory.objects.filter(user=request.user).order_by('priority', 'name'))
    budget_cats = list(
        BudgetCategory.objects.filter(user=request.user)
        .select_related('grouping')
        .order_by('grouping__priority', 'name')
    )
    spent_cats = list(
        SpentCategory.objects.filter(user=request.user)
        .select_related('budget_category__grouping', 'savings_account')
        .order_by('name')
    )
    savings_accounts = list(
        Account.objects.filter(user=request.user, is_archived=False)
        .exclude(kind__in=('debtors', 'creditors'))
        .order_by('-is_pot', 'name')
    )

    filtered_groups = [g for g in groups if not q or q in g.name.lower()]
    filtered_budget_cats = [
        b for b in budget_cats
        if not q or q in b.name.lower() or q in b.grouping.name.lower()
    ]
    filtered_spent_cats = [
        s for s in spent_cats
        if not q or q in s.name.lower() or q in s.full_path.lower()
        or (s.savings_account and q in s.savings_account.name.lower())
    ]

    ctx = {
        **_base_context('categories'),
        'current_tab': tab,
        'search_query': search_query,
        'groups': groups,
        'budget_cats': budget_cats,
        'spent_cats': spent_cats,
        'savings_accounts': savings_accounts,
        'filtered_groups': filtered_groups,
        'filtered_budget_cats': filtered_budget_cats,
        'filtered_spent_cats': filtered_spent_cats,
    }
    return render(request, 'budget/categories.html', ctx)


@login_required
@require_POST
def categories_save(request):
    tier = request.POST.get('tier', 'grouping')
    item_id = (request.POST.get('id') or '').strip()
    name = (request.POST.get('name') or '').strip()

    if not name:
        messages.error(request, 'Category name is required.')
        return redirect(f"{reverse('categories')}?tab={tier}")

    if tier == 'grouping':
        try:
            priority = int(request.POST.get('priority', 1))
            if not (1 <= priority <= 10):
                raise ValueError
        except ValueError:
            messages.error(request, 'Priority must be between 1 and 10.')
            return redirect(f"{reverse('categories')}?tab=grouping")

        if item_id:
            obj = get_object_or_404(BudgetGroupCategory, pk=item_id, user=request.user)
            obj.name = name
            obj.priority = priority
            obj.save()
            messages.success(request, f'Grouping "{obj.name}" updated.')
        else:
            obj = BudgetGroupCategory.objects.create(user=request.user, name=name, priority=priority)
            messages.success(request, f'Grouping "{obj.name}" created.')

    elif tier == 'budget':
        grouping_id = request.POST.get('grouping')
        if not grouping_id:
            messages.error(request, 'Please select a Budget Grouping Category.')
            return redirect(f"{reverse('categories')}?tab=budget")
        grouping = get_object_or_404(BudgetGroupCategory, pk=grouping_id, user=request.user)
        cat_type = request.POST.get('category_type', 'needs')
        if cat_type not in ('needs', 'wants', 'savings'):
            cat_type = 'needs'
        is_active = request.POST.get('is_active') == 'on'

        if item_id:
            obj = get_object_or_404(BudgetCategory, pk=item_id, user=request.user)
            obj.name = name
            obj.grouping = grouping
            obj.category_type = cat_type
            obj.is_active = is_active
            obj.save()
            messages.success(request, f'Budget category "{obj.name}" updated.')
        else:
            obj = BudgetCategory.objects.create(
                user=request.user,
                name=name,
                grouping=grouping,
                category_type=cat_type,
                is_active=is_active if 'is_active_submitted' in request.POST else True,
            )
            messages.success(request, f'Budget category "{obj.name}" created.')

    else:
        bcat_id = (request.POST.get('budget_category') or '').strip()
        bcat = get_object_or_404(BudgetCategory, pk=bcat_id, user=request.user) if bcat_id else None
        is_savings = request.POST.get('is_savings') == 'on'
        savings_acct_id = (request.POST.get('savings_account') or '').strip()
        savings_account = None
        if savings_acct_id and is_savings:
            savings_account = get_object_or_404(
                Account.objects.exclude(kind__in=('debtors', 'creditors')),
                pk=savings_acct_id,
                user=request.user,
            )
        is_active = request.POST.get('is_active') == 'on'

        if item_id:
            obj = get_object_or_404(SpentCategory, pk=item_id, user=request.user)
            obj.name = name
            obj.budget_category = bcat
            obj.is_savings = is_savings
            obj.savings_account = savings_account
            obj.is_active = is_active
            obj.save()
            messages.success(request, f'Spent category "{obj.name}" updated.')
        else:
            obj = SpentCategory.objects.create(
                user=request.user,
                name=name,
                budget_category=bcat,
                is_savings=is_savings,
                savings_account=savings_account,
                is_active=is_active if 'is_active_submitted' in request.POST else True,
            )
            messages.success(request, f'Spent category "{obj.name}" created.')

    return redirect(f"{reverse('categories')}?tab={tier}")


@login_required
@require_POST
def categories_delete(request, tier, pk):
    model_map = {
        'grouping': BudgetGroupCategory,
        'budget': BudgetCategory,
        'spent': SpentCategory,
    }
    model = model_map.get(tier)
    if not model:
        return redirect('categories')
    obj = get_object_or_404(model, pk=pk, user=request.user)
    obj_name = obj.name
    obj.delete()
    messages.success(request, f'"{obj_name}" deleted.')
    return redirect(f"{reverse('categories')}?tab={tier}")


@login_required
@require_POST
def categories_toggle(request, tier, pk):
    model_map = {
        'budget': BudgetCategory,
        'spent': SpentCategory,
    }
    model = model_map.get(tier)
    if not model:
        return redirect('categories')
    obj = get_object_or_404(model, pk=pk, user=request.user)
    obj.is_active = not obj.is_active
    obj.save(update_fields=['is_active'])
    state = 'activated' if obj.is_active else 'deactivated'
    messages.success(request, f'"{obj.name}" {state}.')
    return redirect(f"{reverse('categories')}?tab={tier}")


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------

@login_required
def transactions_view(request):
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)

    raw_date = (request.GET.get('date') or '').strip()
    raw_start = (request.GET.get('start_date') or '').strip()
    raw_end = (request.GET.get('end_date') or '').strip()
    raw_month = (request.GET.get('month') or '').strip()
    raw_mode = (request.GET.get('mode') or '').strip()

    tx_qs = Transaction.objects.filter(user=request.user)

    if raw_start or raw_end or raw_mode == 'interval':
        filter_mode = 'interval'
        start_date = _parse_date(raw_start, default=yesterday) if raw_start else None
        end_date = _parse_date(raw_end, default=today) if raw_end else None
        if start_date and end_date and start_date > end_date:
            start_date, end_date = end_date, start_date
        if start_date:
            tx_qs = tx_qs.filter(transaction_date__gte=start_date)
        if end_date:
            tx_qs = tx_qs.filter(transaction_date__lte=end_date)
        filter_date = start_date or end_date or yesterday
        month = (start_date or end_date or today).strftime('%Y-%m')
        if start_date and end_date:
            filter_label = f"{start_date.isoformat()} to {end_date.isoformat()}"
        elif start_date:
            filter_label = f"From {start_date.isoformat()}"
        elif end_date:
            filter_label = f"Up to {end_date.isoformat()}"
        else:
            filter_label = 'All Dates'
        query_params = {}
        if start_date:
            query_params['start_date'] = start_date.isoformat()
        if end_date:
            query_params['end_date'] = end_date.isoformat()
        current_filter_query = urlencode(query_params)
    elif raw_month or raw_mode == 'month':
        filter_mode = 'month'
        y, m, month = parse_month(raw_month)
        tx_qs = tx_qs.filter(transaction_date__year=y, transaction_date__month=m)
        filter_date = yesterday
        start_date = None
        end_date = None
        filter_label = month
        current_filter_query = urlencode({'month': month})
    else:
        filter_mode = 'day'
        filter_date = _parse_date(raw_date, default=yesterday) if raw_date else yesterday
        tx_qs = tx_qs.filter(transaction_date=filter_date)
        start_date = filter_date
        end_date = filter_date
        month = filter_date.strftime('%Y-%m')
        if filter_date == yesterday:
            filter_label = f"Yesterday ({filter_date.isoformat()})"
        elif filter_date == today:
            filter_label = f"Today ({filter_date.isoformat()})"
        else:
            filter_label = filter_date.isoformat()
        current_filter_query = urlencode({'date': filter_date.isoformat()}) if raw_date else ''

    items = list(
        tx_qs.select_related(
            'account',
            'to_account',
            'spent_category__budget_category__grouping',
            'spent_category__savings_account',
            'budget_category__grouping',
            'fee_budget_category__grouping',
            'debt',
            'creditor',
            'creditor_disbursement_of',
            'revenue_source',
        )
        .order_by('-transaction_date', '-id')
    )
    all_accounts_for_meta = list(Account.objects.filter(user=request.user).order_by('-is_default', 'name'))
    all_accounts = [a for a in all_accounts_for_meta if a.kind not in ('debtors', 'creditors')]
    active_accounts = [a for a in all_accounts if not a.is_archived]
    default_account = next((a for a in active_accounts if a.is_default), active_accounts[0] if active_accounts else None)
    spent_cats = list(
        SpentCategory.objects.filter(user=request.user, is_active=True)
        .select_related('budget_category__grouping', 'savings_account')
        .order_by('name')
    )
    savings_spent_cats = [c for c in spent_cats if c.is_savings]
    budget_categories = list(
        BudgetCategory.objects.filter(user=request.user, is_active=True)
        .select_related('grouping')
        .order_by('grouping__priority', 'name')
    )
    savings_spent_categories = list(
        SpentCategory.objects.filter(user=request.user, is_active=True, is_savings=True)
        .select_related('budget_category__grouping', 'savings_account')
        .order_by('name')
    )
    revenue_sources = list(
        RevenueSource.objects.filter(user=request.user, is_active=True)
        .order_by('name')
    )

    accounts_meta = {}
    for a in all_accounts_for_meta:
        bal = Decimal(a.balance or 0)
        a.balance_str = f"{bal:.2f}"
        accounts_meta[a.id] = {
            'id': a.id,
            'name': a.name,
            'kind': a.kind,
            'balance': float(bal),
            'balance_str': a.balance_str,
            'display': f"{a.name} ({bal:,.2f})",
            'minimum_balance': float(a.minimum_balance),
            'is_archived': a.is_archived,
        }

    for t in items:
        meta = accounts_meta.get(t.account_id)
        t.account_balance_str = meta['balance_str'] if meta else '0.00'
        t.is_creditor_disbursement = hasattr(t, 'creditor_disbursement_of') and t.creditor_disbursement_of is not None

    base_tx_url = reverse('transactions')
    current_filter_url = f"{base_tx_url}?{current_filter_query}" if current_filter_query else base_tx_url
    default_tx_date_iso = filter_date.isoformat() if filter_mode == 'day' else today.isoformat()

    ctx = {
        **_base_context('transactions'),
        'today_iso': today.isoformat(),
        'yesterday_iso': yesterday.isoformat(),
        'current_month': today.strftime('%Y-%m'),
        'default_tx_date_iso': default_tx_date_iso,
        'month': month,
        'filter_mode': filter_mode,
        'filter_date_iso': filter_date.isoformat() if filter_date else yesterday.isoformat(),
        'start_date_iso': start_date.isoformat() if start_date else '',
        'end_date_iso': end_date.isoformat() if end_date else '',
        'filter_label': filter_label,
        'current_filter_url': current_filter_url,
        'items': items,
        'active_accounts': active_accounts,
        'default_account': default_account,
        'spent_categories': spent_cats,
        'savings_spent_categories': savings_spent_cats,
        'budget_categories': budget_categories,
        'revenue_sources': revenue_sources,
        'accounts_json': json.dumps(accounts_meta),
    }
    return render(request, 'budget/transactions.html', ctx)


@login_required
@require_POST
def transactions_add(request):
    kind = request.POST.get('kind', 'expense')
    if kind not in ('expense', 'income', 'transfer'):
        kind = 'expense'

    acct_id = request.POST.get('account')
    to_acct_id = request.POST.get('to_account')
    cat_id = (request.POST.get('category') or '').strip()
    tx_date = _parse_date(request.POST.get('transaction_date'))
    description = (request.POST.get('description') or '').strip()

    try:
        amount = _parse_decimal(request.POST.get('amount'), 'amount')
        fee_raw = (request.POST.get('fee') or '').strip()
        fee = _parse_decimal(fee_raw, 'fee', allow_zero=True) if fee_raw else Decimal('0')
    except ValueError as exc:
        messages.error(request, str(exc))
        return _safe_redirect(request, 'transactions')

    account = get_object_or_404(Account, pk=acct_id, user=request.user) if acct_id else resolve_default_account(request.user)
    to_account = None
    spent_category = None
    budget_category = None
    is_savings_reversal = False

    if kind == 'transfer':
        is_savings_reversal = request.POST.get('is_savings_reversal') == 'on'
        xfer_cat_id = (request.POST.get('transfer_category') or request.POST.get('category') or '').strip()
        xfer_bcat_id = (request.POST.get('budget_category') or '').strip()
        if xfer_cat_id:
            spent_category = get_object_or_404(SpentCategory, pk=xfer_cat_id, user=request.user)
        if xfer_bcat_id.isdigit():
            budget_category = get_object_or_404(BudgetCategory, pk=int(xfer_bcat_id), user=request.user)
        if is_savings_reversal and not (spent_category or budget_category):
            messages.error(request, 'Select a savings or budget category to undo budget spent.')
            return _safe_redirect(request, 'transactions')
        if not to_acct_id and spent_category and spent_category.savings_account_id and not is_savings_reversal:
            to_account = spent_category.savings_account
        elif not to_acct_id:
            messages.error(request, 'Pick a destination account for the transfer.')
            return _safe_redirect(request, 'transactions')
        else:
            to_account = get_object_or_404(Account, pk=to_acct_id, user=request.user)
        if to_account.pk == account.pk:
            messages.error(request, 'Pick two different accounts for a transfer.')
            return _safe_redirect(request, 'transactions')
        if spent_category and not is_savings_reversal:
            existing = _find_duplicate_category_tx(request.user, tx_date, spent_category, account)
            if existing:
                acct_label = account.name if account else 'No account'
                messages.error(
                    request,
                    f'An entry for category "{spent_category.name}" on {tx_date} for "{acct_label}" '
                    f'already exists (TX-{existing.id}). Only one entry per category, date, and account is allowed.'
                )
                return _safe_redirect(request, 'transactions')
    elif kind == 'expense' and cat_id:
        spent_category = get_object_or_404(SpentCategory, pk=cat_id, user=request.user)
        if spent_category.is_savings and spent_category.savings_account_id:
            kind = 'transfer'
            to_account = spent_category.savings_account
            if to_account.pk == account.pk:
                messages.error(
                    request,
                    f'"{spent_category.name}" transfers to "{to_account.name}". '
                    f'Pick a different source account to fund this savings category.'
                )
                return _safe_redirect(request, 'transactions')
        existing = _find_duplicate_category_tx(request.user, tx_date, spent_category, account)
        if existing:
            acct_label = account.name if account else 'No account'
            messages.error(
                request,
                f'An entry for category "{spent_category.name}" on {tx_date} for "{acct_label}" '
                f'already exists (TX-{existing.id}). Only one entry per category, date, and account is allowed.'
            )
            return _safe_redirect(request, 'transactions')

    if kind == 'income':
        fee = Decimal('0')
        fee_budget_category = None
        rev_src_id = (request.POST.get('revenue_source') or '').strip()
        revenue_source = (
            get_object_or_404(RevenueSource, pk=int(rev_src_id), user=request.user)
            if rev_src_id.isdigit() else None
        )
    elif kind in ('expense', 'transfer'):
        revenue_source = None
        bal_err = _validate_account_balance(account, amount + fee)
        if bal_err:
            messages.error(request, bal_err)
            return _safe_redirect(request, 'transactions')
        fee_bcat_id = (request.POST.get('fee_budget_category') or '').strip()
        fee_budget_category = (
            get_object_or_404(BudgetCategory, pk=int(fee_bcat_id), user=request.user)
            if fee > 0 and fee_bcat_id.isdigit() else None
        )
    else:
        revenue_source = None
        fee_budget_category = None

    Transaction.objects.create(
        user=request.user,
        kind=kind,
        account=account,
        to_account=to_account,
        spent_category=spent_category,
        budget_category=budget_category,
        fee_budget_category=fee_budget_category,
        revenue_source=revenue_source,
        is_savings_reversal=is_savings_reversal,
        amount=amount,
        fee=fee,
        transaction_date=tx_date,
        description=description,
        is_active=True,
    )
    if kind == 'transfer' and is_savings_reversal:
        messages.success(request, 'Transfer recorded and budget spent reduced (reversal).')
    elif kind == 'transfer' and ((spent_category and spent_category.is_savings) or budget_category):
        messages.success(request, f'Savings transfer recorded to {to_account.name} and deducted from budget.')
    else:
        messages.success(request, f'{kind.capitalize()} recorded.')
    return _safe_redirect(request, 'transactions')


@login_required
@require_POST
def transactions_edit(request, pk):
    tx = get_object_or_404(Transaction, pk=pk, user=request.user)
    tx_date = _parse_date(request.POST.get('transaction_date'), default=tx.transaction_date)
    description = (request.POST.get('description') or '').strip()[:200]
    is_active = request.POST.get('is_active') == 'on'

    try:
        amount = _parse_decimal(request.POST.get('amount'), 'amount')
        fee_raw = (request.POST.get('fee') or '').strip()
        fee = _parse_decimal(fee_raw, 'fee', allow_zero=True) if fee_raw else Decimal('0')
    except ValueError as exc:
        messages.error(request, str(exc))
        return _safe_redirect(request, 'transactions')

    linked_disbursement = Creditor.objects.filter(disbursement_tx=tx).first()
    if tx.kind == 'adjustment' or tx.debt_id or tx.creditor_id or linked_disbursement:
        kind = tx.kind
    else:
        kind = request.POST.get('kind', tx.kind)
        if kind not in ('expense', 'income', 'transfer'):
            kind = tx.kind

    acct_id = (request.POST.get('account') or '').strip()
    if tx.creditor_id:
        account = tx.account
    elif acct_id:
        account = get_object_or_404(Account, pk=acct_id, user=request.user)
    else:
        account = tx.account or resolve_default_account(request.user)

    to_account = None
    spent_category = None
    budget_category = tx.budget_category if (tx.kind == 'adjustment' or tx.debt_id) else None
    fee_budget_category = None
    revenue_source = None
    is_savings_reversal = False

    if kind == 'transfer':
        if linked_disbursement:
            to_account = tx.to_account
        else:
            is_savings_reversal = request.POST.get('is_savings_reversal') == 'on'
            xfer_cat_id = (request.POST.get('transfer_category') or request.POST.get('category') or '').strip()
            xfer_bcat_id = (request.POST.get('budget_category') or '').strip()
            if xfer_cat_id and not tx.creditor_id:
                spent_category = get_object_or_404(SpentCategory, pk=xfer_cat_id, user=request.user)
            if xfer_bcat_id.isdigit() and not tx.creditor_id:
                budget_category = get_object_or_404(BudgetCategory, pk=int(xfer_bcat_id), user=request.user)
            if is_savings_reversal and not (spent_category or budget_category):
                messages.error(request, 'Select a savings or budget category to undo budget spent.')
                return _safe_redirect(request, 'transactions')
            to_acct_id = (request.POST.get('to_account') or '').strip()
            if not to_acct_id:
                if tx.creditor_id:
                    to_account = None
                elif spent_category and spent_category.savings_account_id and not is_savings_reversal:
                    to_account = spent_category.savings_account
                else:
                    messages.error(request, 'Pick a destination account for the transfer.')
                    return _safe_redirect(request, 'transactions')
            else:
                to_account = get_object_or_404(Account, pk=to_acct_id, user=request.user)
            if to_account and account and to_account.pk == account.pk:
                messages.error(request, 'Pick two different accounts for a transfer.')
                return _safe_redirect(request, 'transactions')
            if is_active and spent_category and not is_savings_reversal:
                existing = _find_duplicate_category_tx(
                    request.user, tx_date, spent_category, account, exclude_pk=tx.pk
                )
                if existing:
                    acct_label = account.name if account else 'No account'
                    messages.error(
                        request,
                        f'An entry for category "{spent_category.name}" on {tx_date} for "{acct_label}" '
                        f'already exists (TX-{existing.id}). Only one entry per category, date, and account is allowed.'
                    )
                    return _safe_redirect(request, 'transactions')
    elif kind == 'income' or kind == 'adjustment':
        fee = Decimal('0')
        if kind == 'income':
            rev_src_id = (request.POST.get('revenue_source') or '').strip()
            if rev_src_id.isdigit():
                revenue_source = get_object_or_404(RevenueSource, pk=int(rev_src_id), user=request.user)
    elif kind == 'expense':
        cat_id = (request.POST.get('category') or '').strip()
        if cat_id and not tx.debt_id:
            spent_category = get_object_or_404(SpentCategory, pk=cat_id, user=request.user)
            if spent_category.is_savings and spent_category.savings_account_id:
                kind = 'transfer'
                to_account = spent_category.savings_account
                if account and to_account.pk == account.pk:
                    messages.error(
                        request,
                        f'"{spent_category.name}" transfers to "{to_account.name}". '
                        f'Pick a different source account to fund this savings category.'
                    )
                    return _safe_redirect(request, 'transactions')
        if is_active and spent_category:
            existing = _find_duplicate_category_tx(
                request.user, tx_date, spent_category, account, exclude_pk=tx.pk
            )
            if existing:
                acct_label = account.name if account else 'No account'
                messages.error(
                    request,
                    f'An entry for category "{spent_category.name}" on {tx_date} for "{acct_label}" '
                    f'already exists (TX-{existing.id}). Only one entry per category, date, and account is allowed.'
                )
                return _safe_redirect(request, 'transactions')

    if kind in ('expense', 'transfer') and fee > 0:
        fee_bcat_id = (request.POST.get('fee_budget_category') or '').strip()
        if fee_bcat_id.isdigit():
            fee_budget_category = get_object_or_404(BudgetCategory, pk=int(fee_bcat_id), user=request.user)

    if is_active:
        if tx.debt:
            debt_err = _validate_debt_repayment_amount(tx.debt, amount, existing_tx=tx)
            if debt_err:
                messages.error(request, debt_err)
                return _safe_redirect(request, 'transactions')
        if tx.creditor:
            cred_err = _validate_creditor_payment_amount(tx.creditor, amount, existing_tx=tx)
            if cred_err:
                messages.error(request, cred_err)
                return _safe_redirect(request, 'transactions')
        is_non_liquid_source = bool(tx.creditor_id or (account and account.kind in ('debtors', 'creditors')))
        if (kind in ('expense', 'transfer') and not is_non_liquid_source) or (kind == 'adjustment' and tx.adjustment_type == 'debit'):
            bal_err = _validate_account_balance(account, amount + fee, existing_tx=tx)
            if bal_err:
                messages.error(request, bal_err)
                return _safe_redirect(request, 'transactions')

    tx.kind = kind
    tx.account = account
    tx.to_account = to_account
    tx.spent_category = spent_category
    tx.budget_category = budget_category
    tx.fee_budget_category = fee_budget_category
    tx.revenue_source = revenue_source
    tx.is_savings_reversal = is_savings_reversal
    tx.amount = amount
    tx.fee = fee
    tx.transaction_date = tx_date
    tx.description = description
    tx.is_active = is_active
    tx.save()
    messages.success(request, f'TX-{tx.id} updated.')
    return _safe_redirect(request, 'transactions')


@login_required
@require_POST
def transactions_add_charge(request, pk):
    tx = get_object_or_404(Transaction, pk=pk, user=request.user)
    if tx.kind != 'expense':
        messages.error(request, 'Additional charges can only be added to expense transactions.')
        return _safe_redirect(request, 'today')
    if not tx.is_active:
        messages.error(request, f'Cannot add charge to deactivated TX-{tx.id}. Activate it first.')
        return _safe_redirect(request, 'today')

    try:
        additional_amount = _parse_decimal(request.POST.get('amount'), 'additional charge')
    except ValueError as exc:
        messages.error(request, str(exc))
        return _safe_redirect(request, 'today')

    if tx.debt:
        debt_err = _validate_debt_repayment_amount(tx.debt, additional_amount)
        if debt_err:
            messages.error(request, debt_err)
            return _safe_redirect(request, 'today')

    bal_err = _validate_account_balance(tx.account, additional_amount)
    if bal_err:
        messages.error(request, bal_err)
        return _safe_redirect(request, 'today')

    tx.amount = Decimal(tx.amount or 0) + additional_amount
    note = (request.POST.get('note') or '').strip()
    if note:
        combined = f'{tx.description}; {note}' if tx.description else note
        tx.description = combined[:200]
    tx.save(update_fields=['amount', 'description', 'updated_at'])

    cat_label = tx.spent_category.name if tx.spent_category else 'Uncategorised'
    messages.success(
        request,
        f'Added {additional_amount:,.2f} charge to {cat_label} (TX-{tx.id} new total: {tx.amount:,.2f}).'
    )
    return _safe_redirect(request, 'today')


@login_required
@require_POST
def transactions_toggle(request, pk):
    tx = get_object_or_404(Transaction, pk=pk, user=request.user)
    if tx.is_active:
        tx.is_active = False
        tx.save(update_fields=['is_active'])
        messages.success(request, f'TX-{tx.id} deactivated.')
    else:
        if tx.spent_category and not tx.is_savings_reversal:
            dup = _find_duplicate_category_tx(
                request.user, tx.transaction_date, tx.spent_category, tx.account, exclude_pk=tx.pk
            )
            if dup:
                acct_label = tx.account.name if tx.account else 'No account'
                messages.error(
                    request,
                    f'Cannot activate: an active transaction for "{tx.spent_category.name}" '
                    f'on {tx.transaction_date} for "{acct_label}" already exists.'
                )
                return _safe_redirect(request, 'today')
        if tx.debt:
            err = _validate_debt_repayment_amount(tx.debt, tx.amount)
            if err:
                messages.error(request, f'Cannot activate: {err}')
                return _safe_redirect(request, 'today')
        if tx.creditor:
            err = _validate_creditor_payment_amount(tx.creditor, tx.amount)
            if err:
                messages.error(request, f'Cannot activate: {err}')
                return _safe_redirect(request, 'today')
        is_non_liquid_source = bool(tx.creditor_id or (tx.account and tx.account.kind in ('debtors', 'creditors')))
        if tx.kind in ('expense', 'transfer') and tx.account and not is_non_liquid_source:
            bal_err = _validate_account_balance(tx.account, Decimal(tx.amount or 0) + Decimal(tx.fee or 0))
            if bal_err:
                messages.error(request, f'Cannot activate: {bal_err}')
                return _safe_redirect(request, 'today')
        tx.is_active = True
        tx.save(update_fields=['is_active'])
        messages.success(request, f'TX-{tx.id} activated.')
    return _safe_redirect(request, 'today')


@login_required
@require_POST
def transactions_delete(request, pk):
    tx = get_object_or_404(Transaction, pk=pk, user=request.user)
    tx.delete()
    messages.success(request, 'Transaction deleted.')
    return _safe_redirect(request, 'transactions')


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

@login_required
def accounts_view(request):
    today = timezone.localdate()
    all_accounts = list(
        Account.objects.filter(user=request.user)
        .select_related('parent')
        .order_by('is_archived', '-is_default', 'name')
    )
    active_accounts = [a for a in all_accounts if not a.is_archived]
    archived_accounts = [a for a in all_accounts if a.is_archived]
    top_level_active = [a for a in active_accounts if a.parent_id is None]
    top_level_ids = {a.id for a in top_level_active}

    pots_by_parent = {}
    for a in active_accounts:
        if a.parent_id in top_level_ids:
            pots_by_parent.setdefault(a.parent_id, []).append(a)

    for a in top_level_active:
        a.pots_list = pots_by_parent.get(a.id, [])

    standalone_pots = [
        a for a in active_accounts
        if a.is_pot and a.parent_id and a.parent_id not in top_level_ids
    ]

    non_debtor_active = [a for a in active_accounts if a.kind not in ('debtors', 'creditors')]
    funded_accounts = [a for a in non_debtor_active if Decimal(a.balance or 0) > 0]
    total_net_worth = sum((a.balance for a in non_debtor_active), Decimal('0'))
    total_liquid = sum((a.balance for a in non_debtor_active if not a.is_pot), Decimal('0'))
    total_pots = sum((a.balance for a in non_debtor_active if a.is_pot), Decimal('0'))
    low_balance_count = sum(1 for a in non_debtor_active if a.is_low_balance)

    parent_options = [a for a in non_debtor_active if not a.is_pot]
    show_archived = request.GET.get('show_archived') == '1'

    # Optional server-rendered Insights modal when ?insights=<id>
    insights_account = None
    insights_data = None
    insights_id = (request.GET.get('insights') or '').strip()
    if insights_id.isdigit():
        insights_account = get_object_or_404(Account, pk=int(insights_id), user=request.user)
        timeframe = request.GET.get('timeframe', 'month')
        if timeframe not in ('month', 'all'):
            timeframe = 'month'
        insights_data = compute_account_insights(insights_account, timeframe=timeframe)

    accounts_meta = {
        a.id: {
            'id': a.id,
            'name': a.name,
            'kind': a.kind,
            'account_number': a.account_number,
            'opening_balance': float(a.opening_balance),
            'as_of_date': a.as_of_date.isoformat(),
            'minimum_balance': float(a.minimum_balance),
            'parent': a.parent_id or '',
            'is_pot': a.is_pot,
            'is_default': a.is_default,
            'balance': float(a.balance),
        }
        for a in all_accounts
    }

    account_kinds = [
        {'id': k, 'name': v['name'], 'icon': v['icon']}
        for k, v in ACCOUNT_KINDS_META.items()
    ]
    budget_categories = list(
        BudgetCategory.objects.filter(user=request.user, is_active=True)
        .select_related('grouping')
        .order_by('grouping__priority', 'name')
    )
    savings_spent_categories = list(
        SpentCategory.objects.filter(user=request.user, is_active=True, is_savings=True)
        .select_related('budget_category__grouping', 'savings_account')
        .order_by('name')
    )
    revenue_sources = list(
        RevenueSource.objects.filter(user=request.user, is_active=True)
        .select_related('default_account')
        .order_by('name')
    )
    revenue_sources_meta = {
        s.id: {
            'id': s.id,
            'name': s.name,
            'source_type': s.source_type,
            'payer_name': s.payer_name,
            'default_account_id': s.default_account_id or '',
        }
        for s in revenue_sources
    }

    ctx = {
        **_base_context('accounts'),
        'today_iso': today.isoformat(),
        'active_accounts': active_accounts,
        'non_party_active_accounts': non_debtor_active,
        'funded_accounts': funded_accounts,
        'archived_accounts': archived_accounts,
        'top_level_active': top_level_active,
        'standalone_pots': standalone_pots,
        'parent_options': parent_options,
        'show_archived': show_archived,
        'total_net_worth': total_net_worth,
        'total_liquid': total_liquid,
        'total_pots': total_pots,
        'low_balance_count': low_balance_count,
        'account_kinds': account_kinds,
        'budget_categories': budget_categories,
        'savings_spent_categories': savings_spent_categories,
        'revenue_sources': revenue_sources,
        'revenue_source_types': RevenueSource.SOURCE_TYPES,
        'revenue_sources_json': json.dumps(revenue_sources_meta),
        'accounts_json': json.dumps(accounts_meta),
        'insights_account': insights_account,
        'insights_data': insights_data,
    }
    return render(request, 'budget/accounts.html', ctx)


@login_required
@require_POST
def accounts_save(request):
    acct_id = (request.POST.get('id') or '').strip()
    name = (request.POST.get('name') or '').strip()
    kind = request.POST.get('kind', 'bank')
    account_number = (request.POST.get('account_number') or '').strip()
    as_of_date = _parse_date(request.POST.get('as_of_date'))
    parent_id = (request.POST.get('parent') or '').strip()
    is_pot = request.POST.get('is_pot') == 'on'
    is_default = request.POST.get('is_default') == 'on'

    if not name:
        messages.error(request, 'Account name is required.')
        return redirect('accounts')

    if kind not in ACCOUNT_KINDS_META:
        kind = 'bank'

    try:
        op_raw = (request.POST.get('opening_balance') or '').strip()
        opening_balance = Decimal(op_raw) if op_raw else Decimal('0')
        min_raw = (request.POST.get('minimum_balance') or '').strip()
        minimum_balance = _parse_decimal(min_raw, 'minimum balance', allow_zero=True) if min_raw else Decimal('0')
    except (InvalidOperation, ValueError) as exc:
        messages.error(request, str(exc) if isinstance(exc, ValueError) else 'Invalid numeric amount.')
        return redirect('accounts')

    parent = None
    if parent_id:
        parent = get_object_or_404(Account, pk=parent_id, user=request.user)

    if acct_id:
        acct = get_object_or_404(Account, pk=acct_id, user=request.user)
        if parent and parent.pk == acct.pk:
            parent = None
        if is_default:
            Account.objects.filter(user=request.user).exclude(pk=acct.pk).update(is_default=False)
        acct.name = name
        acct.kind = kind
        acct.account_number = account_number
        acct.opening_balance = opening_balance
        acct.as_of_date = as_of_date
        acct.minimum_balance = minimum_balance
        acct.parent = parent
        acct.is_pot = is_pot
        acct.is_default = is_default
        acct.save()
        messages.success(request, f'Account "{acct.name}" updated.')
    else:
        if not Account.objects.filter(user=request.user).exists():
            is_default = True
        elif is_default:
            Account.objects.filter(user=request.user).update(is_default=False)
        acct = Account.objects.create(
            user=request.user,
            name=name,
            kind=kind,
            account_number=account_number,
            opening_balance=opening_balance,
            as_of_date=as_of_date,
            minimum_balance=minimum_balance,
            parent=parent,
            is_pot=is_pot,
            is_default=is_default,
        )
        messages.success(request, f'Account "{acct.name}" created.')

    return redirect('accounts')


@login_required
@require_POST
def accounts_transfer(request):
    from_id = request.POST.get('from_account')
    to_id = request.POST.get('to_account')
    tx_date = _parse_date(request.POST.get('transaction_date'))
    raw_narrative = (request.POST.get('narrative') or '').strip()

    if not from_id or not to_id:
        messages.error(request, 'Please select both source and destination accounts.')
        return redirect('accounts')

    from_acct = get_object_or_404(Account, pk=from_id, user=request.user)
    to_acct = get_object_or_404(Account, pk=to_id, user=request.user)
    if from_acct.pk == to_acct.pk:
        messages.error(request, 'Pick two different accounts for a transfer.')
        return redirect('accounts')

    narrative = raw_narrative or f'Transfer: {from_acct.name} → {to_acct.name}'

    try:
        amount = _parse_decimal(request.POST.get('amount'), 'transfer amount')
        fee_raw = (request.POST.get('fee') or '').strip()
        fee = _parse_decimal(fee_raw, 'fee', allow_zero=True) if fee_raw else Decimal('0')
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('accounts')

    bal_err = _validate_account_balance(from_acct, amount + fee)
    if bal_err:
        messages.error(request, bal_err)
        return redirect('accounts')

    fee_bcat_id = (request.POST.get('fee_budget_category') or '').strip()
    fee_budget_category = (
        get_object_or_404(BudgetCategory, pk=int(fee_bcat_id), user=request.user)
        if fee > 0 and fee_bcat_id.isdigit() else None
    )

    is_savings_reversal = request.POST.get('is_savings_reversal') == 'on'
    scat_id = (request.POST.get('spent_category') or '').strip()
    spent_category = (
        get_object_or_404(SpentCategory, pk=int(scat_id), user=request.user)
        if scat_id.isdigit() else None
    )
    bcat_id = (request.POST.get('budget_category') or '').strip()
    budget_category = (
        get_object_or_404(BudgetCategory, pk=int(bcat_id), user=request.user)
        if bcat_id.isdigit() else None
    )
    if is_savings_reversal and not (spent_category or budget_category):
        messages.error(request, 'Select a savings or budget category to undo budget spent.')
        return redirect('accounts')
    if spent_category and not is_savings_reversal:
        existing = _find_duplicate_category_tx(request.user, tx_date, spent_category, from_acct)
        if existing:
            messages.error(
                request,
                f'An entry for category "{spent_category.name}" on {tx_date} for "{from_acct.name}" '
                f'already exists (TX-{existing.id}). Only one entry per category, date, and account is allowed.'
            )
            return redirect('accounts')

    Transaction.objects.create(
        user=request.user,
        kind='transfer',
        account=from_acct,
        to_account=to_acct,
        spent_category=spent_category,
        budget_category=budget_category,
        fee_budget_category=fee_budget_category,
        is_savings_reversal=is_savings_reversal,
        amount=amount,
        fee=fee,
        transaction_date=tx_date,
        description=narrative,
        is_active=True,
    )
    if is_savings_reversal:
        messages.success(request, f'Transferred {amount} from {from_acct.name} to {to_acct.name} and reduced budget spent.')
    elif spent_category or budget_category:
        messages.success(request, f'Savings transfer of {amount} from {from_acct.name} to {to_acct.name} recorded against budget.')
    else:
        messages.success(request, f'Transferred {amount} from {from_acct.name} to {to_acct.name}.')
    return redirect('accounts')


@login_required
@require_POST
def accounts_reconcile(request, pk):
    acct = get_object_or_404(Account, pk=pk, user=request.user)
    actual_raw = request.POST.get('actual_balance')
    reconcile_date = _parse_date(request.POST.get('date'))
    notes = (request.POST.get('notes') or '').strip()
    bcat_id = (request.POST.get('budget_category') or '').strip()
    budget_category = (
        get_object_or_404(BudgetCategory, pk=int(bcat_id), user=request.user)
        if bcat_id.isdigit() else None
    )

    try:
        tx, diff, _ = reconcile_account_balance(
            request.user, acct, actual_raw, reconcile_date=reconcile_date,
            notes=notes, budget_category=budget_category,
        )
    except Exception:
        messages.error(request, 'Invalid actual balance amount.')
        return redirect('accounts')

    if tx is None:
        messages.info(request, f'"{acct.name}" balance already matches actual balance. No adjustment needed.')
    elif tx.budget_category:
        messages.success(
            request,
            f'"{acct.name}" reconciled (adjustment of {diff:+,.2f} linked to "{tx.budget_category.name}").'
        )
    else:
        messages.success(request, f'"{acct.name}" reconciled (silent adjustment of {diff:+,.2f} recorded).')
    return redirect('accounts')


@login_required
@require_POST
def accounts_set_default(request, pk):
    acct = get_object_or_404(Account, pk=pk, user=request.user)
    Account.objects.filter(user=request.user).update(is_default=False)
    acct.is_default = True
    acct.save(update_fields=['is_default'])
    messages.success(request, f'"{acct.name}" set as default account.')
    return redirect('accounts')


@login_required
@require_POST
def accounts_archive(request, pk):
    acct = get_object_or_404(Account, pk=pk, user=request.user)
    acct.is_archived = True
    if acct.is_default:
        acct.is_default = False
        other = Account.objects.filter(user=request.user, is_archived=False).exclude(pk=acct.pk).first()
        if other:
            other.is_default = True
            other.save(update_fields=['is_default'])
    acct.save()
    messages.success(request, f'"{acct.name}" archived.')
    return redirect('accounts')


@login_required
@require_POST
def accounts_unarchive(request, pk):
    acct = get_object_or_404(Account, pk=pk, user=request.user)
    acct.is_archived = False
    acct.save(update_fields=['is_archived'])
    messages.success(request, f'"{acct.name}" restored.')
    return redirect(f"{reverse('accounts')}?show_archived=1")


@login_required
@require_POST
def accounts_delete(request, pk):
    acct = get_object_or_404(Account, pk=pk, user=request.user)
    name = acct.name
    acct.delete()
    messages.success(request, f'Account "{name}" deleted.')
    return redirect('accounts')


# ---------------------------------------------------------------------------
# Budget Plan
# ---------------------------------------------------------------------------

@login_required
def budget_view(request):
    today = timezone.localdate()
    budgets = list(Budget.objects.filter(user=request.user).order_by('-start_date', '-id'))
    budget_cats = list(
        BudgetCategory.objects.filter(user=request.user, is_active=True)
        .select_related('grouping')
        .order_by('grouping__priority', 'name')
    )
    group_cats = list(BudgetGroupCategory.objects.filter(user=request.user).order_by('priority', 'name'))

    selected_id_raw = (request.GET.get('budget') or '').strip()
    current_budget = None
    if selected_id_raw.isdigit():
        current_budget = next((b for b in budgets if b.id == int(selected_id_raw)), None)
    if current_budget is None and budgets:
        current_budget = next(
            (b for b in budgets if b.start_date <= today <= b.end_date),
            budgets[0],
        )

    grouped_items = []
    actual_spent_period = Decimal('0')
    burn_rate_pct = 0.0
    type_breakdown = {
        'needs_total': Decimal('0'),
        'wants_total': Decimal('0'),
        'savings_total': Decimal('0'),
        'needs_pct': 0.0,
        'wants_pct': 0.0,
        'savings_pct': 0.0,
    }

    if current_budget:
        period_txs = Transaction.objects.filter(
            user=request.user,
            is_active=True,
            transaction_date__gte=current_budget.start_date,
            transaction_date__lte=current_budget.end_date,
        )
        actual_spent_period = compute_period_budget_spend(period_txs)

        groups_map = {
            g.id: {
                'id': g.id,
                'name': g.name,
                'priority': g.priority,
                'items': [],
                'total_planned': Decimal('0'),
                'total_actual': Decimal('0'),
            }
            for g in group_cats
        }

        items = current_budget.items.select_related('budget_category__grouping').order_by(
            'budget_category__grouping__priority', 'budget_category__name'
        )
        type_totals = {'needs': Decimal('0'), 'wants': Decimal('0'), 'savings': Decimal('0')}
        for item in items:
            if item.budget_category:
                actual = compute_budget_category_actual(period_txs, item.budget_category)
                grp_id = item.budget_category.grouping_id
                cat_type = item.budget_category.category_type
            else:
                actual = Decimal('0')
                grp_id = None
                cat_type = 'needs'

            planned = item.amount or Decimal('0')
            if cat_type in type_totals:
                type_totals[cat_type] += planned
            else:
                type_totals['needs'] += planned

            pct = min(100, round(float(actual) / float(planned) * 100)) if planned else 0
            item_row = {
                'id': item.id,
                'budget_id': current_budget.id,
                'budget_category_id': item.budget_category_id,
                'budget_category_name': item.budget_category.name if item.budget_category else 'Unassigned',
                'category_type': cat_type,
                'amount': planned,
                'actual_spent': actual,
                'pct': pct,
                'is_over': actual > planned,
                'reason': item.reason,
            }

            bucket = groups_map.get(grp_id)
            if bucket is None:
                bucket = groups_map.setdefault('other', {
                    'id': 'other',
                    'name': 'General Expenses',
                    'priority': 99,
                    'items': [],
                    'total_planned': Decimal('0'),
                    'total_actual': Decimal('0'),
                })
            bucket['items'].append(item_row)
            bucket['total_planned'] += planned
            bucket['total_actual'] += actual

        grouped_items = [g for g in groups_map.values() if g['items']]

        total_planned = sum(type_totals.values(), Decimal('0'))
        type_breakdown = {
            'needs_total': type_totals['needs'],
            'wants_total': type_totals['wants'],
            'savings_total': type_totals['savings'],
            'needs_pct': round(float(type_totals['needs']) / float(total_planned) * 100, 1) if total_planned > 0 else 0.0,
            'wants_pct': round(float(type_totals['wants']) / float(total_planned) * 100, 1) if total_planned > 0 else 0.0,
            'savings_pct': round(float(type_totals['savings']) / float(total_planned) * 100, 1) if total_planned > 0 else 0.0,
        }

        allocated_amt = current_budget.allocated_amount or Decimal('0')
        budget_cap = allocated_amt if allocated_amt > 0 else total_planned
        burn_rate_pct = (
            round(float(actual_spent_period) / float(budget_cap) * 100, 1)
            if budget_cap > 0
            else 0.0
        )

    month_first = today.replace(day=1)
    last_day_num = calendar.monthrange(today.year, today.month)[1]
    month_last = today.replace(day=last_day_num)

    ctx = {
        **_base_context('budget'),
        'today': today,
        'default_budget_name': f'Budget {today.strftime("%Y-%m")}',
        'default_start': month_first.isoformat(),
        'default_end': month_last.isoformat(),
        'budgets': budgets,
        'current_budget': current_budget,
        'budget_categories': budget_cats,
        'grouped_items': grouped_items,
        'actual_spent_period': actual_spent_period,
        'burn_rate_pct': burn_rate_pct,
        'type_breakdown': type_breakdown,
    }
    return render(request, 'budget/budget.html', ctx)


@login_required
@require_POST
def budget_save(request):
    budget_id = (request.POST.get('id') or '').strip()
    name = (request.POST.get('name') or '').strip()
    description = (request.POST.get('description') or '').strip()
    start_date = _parse_date(request.POST.get('start_date'))
    end_date = _parse_date(request.POST.get('end_date'))

    if not name:
        messages.error(request, 'Budget name is required.')
        return redirect('budget')

    try:
        allocated_amount = _parse_decimal(request.POST.get('allocated_amount'), 'allocated budget amount', allow_zero=True)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('budget')

    if budget_id:
        b = get_object_or_404(Budget, pk=budget_id, user=request.user)
        b.name = name
        b.description = description
        b.start_date = start_date
        b.end_date = end_date
        b.allocated_amount = allocated_amount
        b.save()
        messages.success(request, f'Budget "{b.name}" updated.')
    else:
        b = Budget.objects.create(
            user=request.user,
            name=name,
            description=description,
            start_date=start_date,
            end_date=end_date,
            allocated_amount=allocated_amount,
        )
        messages.success(request, f'Budget "{b.name}" created.')

    return redirect(f"{reverse('budget')}?budget={b.id}")


@login_required
@require_POST
def budget_item_save(request):
    item_id = (request.POST.get('id') or '').strip()
    budget_id = (request.POST.get('budget') or '').strip()
    bcat_id = (request.POST.get('budget_category') or '').strip()
    reason = (request.POST.get('reason') or '').strip()

    b = get_object_or_404(Budget, pk=budget_id, user=request.user)
    try:
        amount = _parse_decimal(request.POST.get('amount'), 'planned amount')
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(f"{reverse('budget')}?budget={b.id}")

    if item_id:
        item = get_object_or_404(BudgetItem, pk=item_id, budget__user=request.user)
        item.amount = amount
        item.reason = reason
        item.save()
        messages.success(request, f'Budget item "{item.budget_category.name}" updated.')
    else:
        if not bcat_id:
            messages.error(request, 'Please select a Budget Category.')
            return redirect(f"{reverse('budget')}?budget={b.id}")
        bcat = get_object_or_404(BudgetCategory, pk=bcat_id, user=request.user)
        if not bcat.is_active:
            messages.error(request, f'"{bcat.name}" is deactivated and cannot be added to a budget.')
            return redirect(f"{reverse('budget')}?budget={b.id}")
        try:
            BudgetItem.objects.create(
                budget=b,
                budget_category=bcat,
                amount=amount,
                reason=reason,
            )
            messages.success(request, f'Added "{bcat.name}" to budget.')
        except IntegrityError:
            messages.error(request, f'"{bcat.name}" already has an allocation in this budget. Edit the existing item instead.')

    return redirect(f"{reverse('budget')}?budget={b.id}")


@login_required
@require_POST
def budget_item_delete(request, pk):
    item = get_object_or_404(BudgetItem, pk=pk, budget__user=request.user)
    budget_id = item.budget_id
    item.delete()
    messages.success(request, 'Budget item removed.')
    return redirect(f"{reverse('budget')}?budget={budget_id}")


# ---------------------------------------------------------------------------
# Debts (Credit Registration, Payments, Analysis)
# ---------------------------------------------------------------------------

def _render_debts(request, default_tab='credits'):
    today = timezone.localdate()
    tab = request.GET.get('tab', default_tab)
    if tab not in ('credits', 'payments', 'analysis'):
        tab = default_tab

    debts = list(
        Debt.objects.filter(user=request.user)
        .select_related('account', 'budget_category__grouping')
        .order_by('-registration_date', '-id')
    )
    total_borrowed = Decimal('0')
    total_repaid = Decimal('0')
    total_outstanding = Decimal('0')
    active_credits_count = 0

    for d in debts:
        paid = Decimal(d.total_paid or 0)
        bal = Decimal(d.balance or 0)
        d.paid_amount = paid
        d.remaining_str = f"{bal:.2f}"
        d.is_overdue = bool(d.service_date and bal > 0 and d.service_date < today)
        if d.principal and d.principal > 0:
            pct = float(paid / d.principal) * 100
            d.paid_pct = max(0, min(100, round(pct, 1)))
        else:
            d.paid_pct = 0
        total_borrowed += d.principal
        total_repaid += paid
        total_outstanding += bal
        if bal > 0:
            active_credits_count += 1

    unpaid_debts = [d for d in debts if d.balance > 0]

    debtor_accounts = list(
        Account.objects.filter(user=request.user, kind='debtors', is_archived=False)
        .order_by('name')
    )
    active_accounts = list(
        Account.objects.filter(user=request.user, is_archived=False)
        .exclude(kind__in=('debtors', 'creditors'))
        .order_by('-is_default', 'name')
    )
    for a in active_accounts:
        a.balance_str = f"{Decimal(a.balance or 0):.2f}"
    funded_accounts = [a for a in active_accounts if Decimal(a.balance or 0) > 0]
    default_account = next((a for a in funded_accounts if a.is_default), funded_accounts[0] if funded_accounts else None)

    # Payments tab filtering
    filter_debt_raw = (request.GET.get('debt') or '').strip()
    filter_debtor_raw = (request.GET.get('debtor') or '').strip()
    filter_year_raw = (request.GET.get('year') or '').strip()
    show_voided = request.GET.get('show_voided') == '1'

    filter_debt_id = int(filter_debt_raw) if filter_debt_raw.isdigit() else None
    filter_debtor_id = int(filter_debtor_raw) if filter_debtor_raw.isdigit() else None
    filter_year = int(filter_year_raw) if filter_year_raw.isdigit() else None

    budget_categories = list(
        BudgetCategory.objects.filter(user=request.user, is_active=True)
        .select_related('grouping')
        .order_by('grouping__priority', 'name')
    )

    repayments_qs = (
        Transaction.objects.filter(user=request.user, debt__isnull=False)
        .select_related('debt__account', 'debt__budget_category', 'account', 'budget_category')
        .order_by('-transaction_date', '-id')
    )
    if not show_voided:
        repayments_qs = repayments_qs.filter(is_active=True)
    if filter_debt_id:
        repayments_qs = repayments_qs.filter(debt_id=filter_debt_id)
    if filter_debtor_id:
        repayments_qs = repayments_qs.filter(debt__account_id=filter_debtor_id)
    if filter_year:
        repayments_qs = repayments_qs.filter(transaction_date__year=filter_year)

    repayments = list(repayments_qs)
    repayments_total_active = sum((tx.amount for tx in repayments if tx.is_active), Decimal('0'))

    # Analysis tab data
    analysis = compute_debt_analysis(request.user, year=request.GET.get('year'))
    analysis_metric = request.GET.get('metric', 'both')
    if analysis_metric not in ('both', 'taken', 'paid'):
        analysis_metric = 'both'

    ctx = {
        **_base_context('debts'),
        'current_tab': tab,
        'today_iso': today.isoformat(),
        'debts': debts,
        'unpaid_debts': unpaid_debts,
        'debtor_accounts': debtor_accounts,
        'budget_categories': budget_categories,
        'active_accounts': active_accounts,
        'payable_accounts': funded_accounts,
        'default_account': default_account,
        'total_borrowed': total_borrowed,
        'total_repaid': total_repaid,
        'total_outstanding': total_outstanding,
        'active_credits_count': active_credits_count,
        'repayments': repayments,
        'repayments_total_active': repayments_total_active,
        'filter_debt_id': filter_debt_id,
        'filter_debtor_id': filter_debtor_id,
        'filter_year': filter_year,
        'show_voided': show_voided,
        'preselect_debt_id': filter_debt_id,
        'analysis': analysis,
        'analysis_metric': analysis_metric,
    }
    return render(request, 'budget/debts.html', ctx)


@login_required
def debts_view(request):
    return _render_debts(request, default_tab='credits')


@login_required
def debts_payments(request):
    return _render_debts(request, default_tab='payments')


@login_required
def debts_analysis(request):
    return _render_debts(request, default_tab='analysis')


def _party_account_check(request, kind):
    name = (request.GET.get('name') or '').strip()
    if not name:
        return JsonResponse({'exists': False, 'account': None})
    acct = Account.objects.filter(
        user=request.user, kind=kind, name__iexact=name
    ).first()
    if not acct:
        return JsonResponse({'exists': False, 'account': None})
    return JsonResponse({
        'exists': True,
        'account': {
            'id': acct.id,
            'name': acct.name,
            'account_number': acct.account_number,
        },
    })


def _party_account_register(request, kind, fallback_url, label):
    name = (request.POST.get('name') or '').strip()
    account_number = (request.POST.get('account_number') or '').strip()
    if not name:
        messages.error(request, f'{label.capitalize()} account name is required.')
        return _safe_redirect(request, fallback_url)

    resolver = resolve_or_register_debtor_account if kind == 'debtors' else resolve_or_register_creditor_account
    acct, created = resolver(request.user, account_number=account_number, **{
        'debtor_name' if kind == 'debtors' else 'creditor_name': name,
    })
    if created:
        messages.success(request, f'Registered new {label} account "{acct.name}".')
    else:
        messages.info(request, f'{label.capitalize()} account "{acct.name}" already exists — ready to link.')
    return _safe_redirect(request, fallback_url)


@login_required
def debts_account_check(request):
    return _party_account_check(request, 'debtors')


@login_required
@require_POST
def debts_account_register(request):
    return _party_account_register(request, 'debtors', 'debts', 'debtor')


@login_required
@require_POST
def debts_add(request):
    debt_id = (request.POST.get('id') or '').strip()
    name = (request.POST.get('name') or '').strip()
    account_id = (request.POST.get('account') or '').strip()
    debtor_name = (request.POST.get('debtor_account_name') or '').strip()
    debtor_number = (request.POST.get('debtor_account_number') or '').strip()
    reg_date = _parse_date(request.POST.get('registration_date'))
    service_raw = (request.POST.get('service_date') or '').strip()
    service_date = _parse_date(service_raw) if service_raw else None
    comment = (request.POST.get('comment') or '').strip()
    bcat_id = (request.POST.get('budget_category') or '').strip()
    budget_category = (
        get_object_or_404(BudgetCategory, pk=int(bcat_id), user=request.user)
        if bcat_id.isdigit() else None
    )

    debtor_account, acct_created = resolve_or_register_debtor_account(
        request.user,
        account_id=account_id if account_id.isdigit() else None,
        debtor_name=debtor_name,
        account_number=debtor_number,
    )

    if not name and debtor_account:
        name = debtor_account.name

    if not name:
        messages.error(request, 'Please select or register a debtor account, or enter a loan name.')
        return redirect('debts')

    try:
        principal = _parse_decimal(request.POST.get('principal'), 'amount borrowed', allow_zero=True)
        ir_raw = (request.POST.get('interest_rate') or '').strip()
        interest_rate = _parse_decimal(ir_raw, 'interest rate', allow_zero=True) if ir_raw else Decimal('0')
        mp_raw = (request.POST.get('min_payment') or '').strip()
        min_payment = _parse_decimal(mp_raw, 'minimum payment', allow_zero=True) if mp_raw else Decimal('0')
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('debts')

    if debt_id:
        debt = get_object_or_404(Debt, pk=debt_id, user=request.user)
        debt.name = name
        debt.account = debtor_account
        debt.budget_category = budget_category
        debt.principal = principal
        debt.registration_date = reg_date
        debt.service_date = service_date
        debt.comment = comment
        debt.interest_rate = interest_rate
        debt.min_payment = min_payment
        debt.save()
        messages.success(request, f'Credit "{debt.name}" updated.')
    else:
        Debt.objects.create(
            user=request.user,
            account=debtor_account,
            budget_category=budget_category,
            name=name,
            principal=principal,
            registration_date=reg_date,
            service_date=service_date,
            comment=comment,
            interest_rate=interest_rate,
            min_payment=min_payment,
        )
        suffix = f' (new debtor account "{debtor_account.name}" registered)' if acct_created else ''
        messages.success(request, f'Credit "{name}" registered{suffix}.')

    return redirect('debts')


def _find_duplicate_category_tx(user, tx_date, spent_category, account, exclude_pk=None):
    """Return an active non-reversal transaction matching (user, date, spent_category, account), if any."""
    if not spent_category:
        return None
    qs = Transaction.objects.filter(
        user=user,
        transaction_date=tx_date,
        spent_category=spent_category,
        account=account,
        is_active=True,
        is_savings_reversal=False,
    )
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    return qs.first()


def _validate_account_balance(account, amount, existing_tx=None):
    """Return an error string if account lacks sufficient balance for amount, else None."""
    if not account:
        return 'Please select a valid payment account.'
    available = Decimal(account.balance or 0)
    if existing_tx and existing_tx.is_active and existing_tx.account_id == account.id:
        available += Decimal(existing_tx.amount or 0) + Decimal(existing_tx.fee or 0)
    if available <= 0:
        return f'Insufficient balance in "{account.name}" (available: {available:.2f}).'
    if amount > available:
        return (
            f'Amount ({amount:.2f}) exceeds available balance ({available:.2f}) '
            f'in "{account.name}".'
        )
    return None


def _validate_debt_repayment_amount(debt, amount, existing_tx=None):
    """Return an error string if amount cannot be applied to debt's remaining balance, else None."""
    remaining = Decimal(debt.balance or 0)
    if existing_tx and existing_tx.is_active and existing_tx.debt_id == debt.id:
        remaining += Decimal(existing_tx.amount or 0)
    if remaining <= 0:
        return f'"{debt.name}" is already settled.'
    if amount > remaining:
        return (
            f'Repayment amount ({amount:.2f}) cannot exceed the remaining balance '
            f'({remaining:.2f}) for "{debt.name}".'
        )
    return None


def _validate_creditor_payment_amount(creditor, amount, existing_tx=None):
    """Return an error string if amount cannot be applied to creditor's remaining balance, else None."""
    remaining = Decimal(creditor.balance or 0)
    if existing_tx and existing_tx.is_active and existing_tx.creditor_id == creditor.id:
        remaining += Decimal(existing_tx.amount or 0)
    if remaining <= 0:
        return f'"{creditor.name}" is already settled.'
    if amount > remaining:
        return (
            f'Payment amount ({amount:.2f}) cannot exceed the remaining balance '
            f'({remaining:.2f}) for "{creditor.name}".'
        )
    return None


def _record_debt_repayment(request, debt_id):
    debt = get_object_or_404(Debt, pk=debt_id, user=request.user)
    acct_id = request.POST.get('account')
    account = get_object_or_404(Account, pk=acct_id, user=request.user) if acct_id else resolve_default_account(request.user)
    tx_date = _parse_date(request.POST.get('transaction_date'))
    comment = (request.POST.get('comment') or request.POST.get('description') or '').strip()
    description = comment or f'Repayment: {debt.name}'
    bcat_id = (request.POST.get('budget_category') or '').strip()
    if bcat_id.isdigit():
        budget_category = get_object_or_404(BudgetCategory, pk=int(bcat_id), user=request.user)
    else:
        budget_category = debt.budget_category

    try:
        amount = _parse_decimal(request.POST.get('amount'), 'repayment amount')
    except ValueError as exc:
        messages.error(request, str(exc))
        return _safe_redirect(request, 'debts')

    err = _validate_debt_repayment_amount(debt, amount)
    if err:
        messages.error(request, err)
        return _safe_redirect(request, 'debts')

    bal_err = _validate_account_balance(account, amount)
    if bal_err:
        messages.error(request, bal_err)
        return _safe_redirect(request, 'debts')

    Transaction.objects.create(
        user=request.user,
        kind='expense',
        account=account,
        budget_category=budget_category,
        debt=debt,
        amount=amount,
        transaction_date=tx_date,
        description=description,
        is_active=True,
    )
    messages.success(request, f'Recorded repayment of {amount} for "{debt.name}".')
    return _safe_redirect(request, 'debts')


@login_required
@require_POST
def debts_repay(request, pk):
    return _record_debt_repayment(request, pk)


@login_required
@require_POST
def debts_repay_form(request):
    debt_id = (request.POST.get('debt') or '').strip()
    if not debt_id.isdigit():
        messages.error(request, 'Please select a credit / debt to repay.')
        return _safe_redirect(request, 'debts_payments')
    return _record_debt_repayment(request, int(debt_id))


@login_required
@require_POST
def debts_delete(request, pk):
    debt = get_object_or_404(Debt, pk=pk, user=request.user)
    name = debt.name
    debt.delete()
    messages.success(request, f'Debt "{name}" deleted.')
    return redirect('debts')


# ---------------------------------------------------------------------------
# Creditors (Receivables — People Who Have My Money, Payments, Analysis)
# ---------------------------------------------------------------------------

def _render_creditors(request, default_tab='records'):
    today = timezone.localdate()
    tab = request.GET.get('tab', default_tab)
    if tab not in ('records', 'payments', 'analysis'):
        tab = default_tab

    creditors = list(
        Creditor.objects.filter(user=request.user)
        .select_related('account', 'source_account', 'disbursement_tx')
        .order_by('-registration_date', '-id')
    )
    total_given = Decimal('0')
    total_received = Decimal('0')
    total_outstanding = Decimal('0')
    active_creditors_count = 0

    for c in creditors:
        received = Decimal(c.total_received or 0)
        bal = Decimal(c.balance or 0)
        c.received_amount = received
        c.remaining_str = f"{bal:.2f}"
        c.is_overdue = bool(c.due_date and bal > 0 and c.due_date < today)
        if c.principal and c.principal > 0:
            pct = float(received / c.principal) * 100
            c.received_pct = max(0, min(100, round(pct, 1)))
        else:
            c.received_pct = 0
        total_given += c.principal
        total_received += received
        total_outstanding += bal
        if bal > 0:
            active_creditors_count += 1

    unpaid_creditors = [c for c in creditors if c.balance > 0]

    creditor_accounts = list(
        Account.objects.filter(user=request.user, kind='creditors', is_archived=False)
        .order_by('name')
    )
    active_accounts = list(
        Account.objects.filter(user=request.user, is_archived=False)
        .exclude(kind__in=('debtors', 'creditors'))
        .order_by('-is_default', 'name')
    )
    for a in active_accounts:
        a.balance_str = f"{Decimal(a.balance or 0):.2f}"
    funded_accounts = [a for a in active_accounts if Decimal(a.balance or 0) > 0]
    default_account = next((a for a in active_accounts if a.is_default), active_accounts[0] if active_accounts else None)

    filter_creditor_raw = (request.GET.get('creditor') or '').strip()
    filter_account_raw = (request.GET.get('creditor_account') or '').strip()
    filter_year_raw = (request.GET.get('year') or '').strip()
    show_voided = request.GET.get('show_voided') == '1'

    filter_creditor_id = int(filter_creditor_raw) if filter_creditor_raw.isdigit() else None
    filter_account_id = int(filter_account_raw) if filter_account_raw.isdigit() else None
    filter_year = int(filter_year_raw) if filter_year_raw.isdigit() else None

    payments_qs = (
        Transaction.objects.filter(user=request.user, creditor__isnull=False)
        .select_related('creditor__account', 'account', 'to_account')
        .order_by('-transaction_date', '-id')
    )
    if not show_voided:
        payments_qs = payments_qs.filter(is_active=True)
    if filter_creditor_id:
        payments_qs = payments_qs.filter(creditor_id=filter_creditor_id)
    if filter_account_id:
        payments_qs = payments_qs.filter(creditor__account_id=filter_account_id)
    if filter_year:
        payments_qs = payments_qs.filter(transaction_date__year=filter_year)

    payments = list(payments_qs)
    payments_total_active = sum((tx.amount for tx in payments if tx.is_active), Decimal('0'))

    analysis = compute_creditor_analysis(request.user, year=request.GET.get('year'))
    analysis_metric = request.GET.get('metric', 'both')
    if analysis_metric not in ('both', 'given', 'received'):
        analysis_metric = 'both'

    ctx = {
        **_base_context('creditors'),
        'current_tab': tab,
        'today_iso': today.isoformat(),
        'creditors': creditors,
        'unpaid_creditors': unpaid_creditors,
        'creditor_accounts': creditor_accounts,
        'active_accounts': active_accounts,
        'funded_accounts': funded_accounts,
        'default_account': default_account,
        'total_given': total_given,
        'total_received': total_received,
        'total_outstanding': total_outstanding,
        'active_creditors_count': active_creditors_count,
        'payments': payments,
        'payments_total_active': payments_total_active,
        'filter_creditor_id': filter_creditor_id,
        'filter_account_id': filter_account_id,
        'filter_year': filter_year,
        'show_voided': show_voided,
        'preselect_creditor_id': filter_creditor_id,
        'analysis': analysis,
        'analysis_metric': analysis_metric,
    }
    return render(request, 'budget/creditors.html', ctx)


@login_required
def creditors_view(request):
    return _render_creditors(request, default_tab='records')


@login_required
def creditors_payments(request):
    return _render_creditors(request, default_tab='payments')


@login_required
def creditors_analysis(request):
    return _render_creditors(request, default_tab='analysis')


@login_required
def creditors_account_check(request):
    return _party_account_check(request, 'creditors')


@login_required
@require_POST
def creditors_account_register(request):
    return _party_account_register(request, 'creditors', 'creditors', 'creditor')


@login_required
@require_POST
def creditors_add(request):
    creditor_id = (request.POST.get('id') or '').strip()
    name = (request.POST.get('name') or '').strip()
    account_id = (request.POST.get('account') or '').strip()
    creditor_name = (request.POST.get('creditor_account_name') or '').strip()
    creditor_number = (request.POST.get('creditor_account_number') or '').strip()
    source_acct_id = (request.POST.get('source_account') or '').strip()
    reg_date = _parse_date(request.POST.get('registration_date'))
    due_raw = (request.POST.get('due_date') or '').strip()
    due_date = _parse_date(due_raw) if due_raw else None
    comment = (request.POST.get('comment') or '').strip()

    creditor_account, acct_created = resolve_or_register_creditor_account(
        request.user,
        account_id=account_id if account_id.isdigit() else None,
        creditor_name=creditor_name,
        account_number=creditor_number,
    )

    if not name and creditor_account:
        name = creditor_account.name

    if not name:
        messages.error(request, 'Please select or register a creditor account, or enter a reference name.')
        return redirect('creditors')

    try:
        principal = _parse_decimal(request.POST.get('principal'), 'amount given')
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('creditors')

    source_account = None
    if source_acct_id.isdigit():
        source_account = get_object_or_404(Account, pk=int(source_acct_id), user=request.user)
        if source_account.kind in ('debtors', 'creditors'):
            messages.error(request, 'Please choose a valid liquid account to disburse from.')
            return redirect('creditors')

    if creditor_id:
        creditor = get_object_or_404(Creditor, pk=creditor_id, user=request.user)
        already_received = Decimal(creditor.total_received or 0)
        if principal < already_received:
            messages.error(
                request,
                f'Principal ({principal:.2f}) cannot be less than already received payments ({already_received:.2f}).'
            )
            return redirect('creditors')

        if source_account:
            bal_err = _validate_account_balance(source_account, principal, existing_tx=creditor.disbursement_tx)
            if bal_err:
                messages.error(request, bal_err)
                return redirect('creditors')

        creditor.name = name
        creditor.account = creditor_account
        creditor.source_account = source_account
        creditor.principal = principal
        creditor.registration_date = reg_date
        creditor.due_date = due_date
        creditor.comment = comment

        if source_account:
            desc = comment or f'Given to {name}'
            if creditor.disbursement_tx:
                dtx = creditor.disbursement_tx
                dtx.kind = 'transfer'
                dtx.account = source_account
                dtx.to_account = creditor_account
                dtx.amount = principal
                dtx.transaction_date = reg_date
                dtx.description = desc[:200]
                dtx.is_active = True
                dtx.save()
            else:
                creditor.disbursement_tx = Transaction.objects.create(
                    user=request.user,
                    kind='transfer',
                    account=source_account,
                    to_account=creditor_account,
                    amount=principal,
                    transaction_date=reg_date,
                    description=desc[:200],
                    is_active=True,
                )
        elif creditor.disbursement_tx:
            old_tx = creditor.disbursement_tx
            creditor.disbursement_tx = None
            creditor.save()
            old_tx.delete()
            messages.success(request, f'Creditor "{creditor.name}" updated.')
            return redirect('creditors')

        creditor.save()
        messages.success(request, f'Creditor "{creditor.name}" updated.')
    else:
        if source_account:
            bal_err = _validate_account_balance(source_account, principal)
            if bal_err:
                messages.error(request, bal_err)
                return redirect('creditors')

        disbursement_tx = None
        if source_account:
            desc = comment or f'Given to {name}'
            disbursement_tx = Transaction.objects.create(
                user=request.user,
                kind='transfer',
                account=source_account,
                to_account=creditor_account,
                amount=principal,
                transaction_date=reg_date,
                description=desc[:200],
                is_active=True,
            )

        Creditor.objects.create(
            user=request.user,
            account=creditor_account,
            source_account=source_account,
            disbursement_tx=disbursement_tx,
            name=name,
            principal=principal,
            registration_date=reg_date,
            due_date=due_date,
            comment=comment,
        )
        suffix = f' (new creditor account "{creditor_account.name}" registered)' if acct_created else ''
        messages.success(request, f'Creditor "{name}" registered{suffix}.')

    return redirect('creditors')


def _record_creditor_payment(request, creditor_id):
    creditor = get_object_or_404(Creditor, pk=creditor_id, user=request.user)
    to_acct_id = (request.POST.get('to_account') or request.POST.get('account') or '').strip()
    deposit_account = None
    if to_acct_id:
        deposit_account = get_object_or_404(Account, pk=to_acct_id, user=request.user)
        if deposit_account.kind in ('debtors', 'creditors'):
            messages.error(request, 'Please select a valid liquid account to deposit payment into.')
            return _safe_redirect(request, 'creditors')

    tx_date = _parse_date(request.POST.get('transaction_date'))
    comment = (request.POST.get('comment') or request.POST.get('description') or '').strip()
    description = comment or f'Payment from {creditor.name}'

    try:
        amount = _parse_decimal(request.POST.get('amount'), 'payment amount')
    except ValueError as exc:
        messages.error(request, str(exc))
        return _safe_redirect(request, 'creditors')

    err = _validate_creditor_payment_amount(creditor, amount)
    if err:
        messages.error(request, err)
        return _safe_redirect(request, 'creditors')

    Transaction.objects.create(
        user=request.user,
        kind='transfer',
        account=creditor.account,
        to_account=deposit_account,
        creditor=creditor,
        amount=amount,
        transaction_date=tx_date,
        description=description[:200],
        is_active=True,
    )
    if deposit_account:
        messages.success(
            request,
            f'Recorded payment of {amount} from "{creditor.name}" into "{deposit_account.name}".'
        )
    else:
        messages.success(
            request,
            f'Recorded payment of {amount} from "{creditor.name}" (existing balance; not added to any account).'
        )
    return _safe_redirect(request, 'creditors')


@login_required
@require_POST
def creditors_receive(request, pk):
    return _record_creditor_payment(request, pk)


@login_required
@require_POST
def creditors_receive_form(request):
    creditor_id = (request.POST.get('creditor') or '').strip()
    if not creditor_id.isdigit():
        messages.error(request, 'Please select a creditor to update payment for.')
        return _safe_redirect(request, 'creditors_payments')
    return _record_creditor_payment(request, int(creditor_id))


@login_required
@require_POST
def creditors_delete(request, pk):
    creditor = get_object_or_404(Creditor, pk=pk, user=request.user)
    name = creditor.name
    creditor.delete()
    messages.success(request, f'Creditor "{name}" deleted.')
    return redirect('creditors')


# ---------------------------------------------------------------------------
# Revenue & Inflows (Salary, Services Rendered, Business, etc.)
# ---------------------------------------------------------------------------

def _render_revenue(request, default_tab='sources'):
    today = timezone.localdate()
    tab = request.GET.get('tab', default_tab)
    if tab not in ('sources', 'inflows', 'analysis'):
        tab = default_tab

    sources = list(
        RevenueSource.objects.filter(user=request.user)
        .select_related('default_account')
        .order_by('-is_active', 'name', 'id')
    )
    active_income_txs = Transaction.objects.filter(user=request.user, is_active=True, kind='income')

    month_totals_by_source = {
        row['revenue_source_id']: Decimal(row['t'] or 0)
        for row in active_income_txs.filter(
            transaction_date__year=today.year,
            transaction_date__month=today.month,
            revenue_source__isnull=False,
        )
        .values('revenue_source_id')
        .annotate(t=Sum('amount'))
    }
    # Compute exact counts & sums cleanly per source
    source_stats = {
        row['revenue_source_id']: (Decimal(row['t'] or 0), row['cnt'])
        for row in active_income_txs.filter(revenue_source__isnull=False)
        .values('revenue_source_id')
        .annotate(t=Sum('amount'), cnt=Count('id'))
    }

    top_source = None
    for src in sources:
        all_amt, cnt = source_stats.get(src.id, (Decimal('0'), 0))
        src.received_amount = all_amt
        src.received_tx_count = cnt
        src.month_amount = month_totals_by_source.get(src.id, Decimal('0'))
        if src.is_active and (top_source is None or src.received_amount > top_source.received_amount):
            if src.received_amount > 0:
                top_source = src

    active_sources = [s for s in sources if s.is_active]
    liquid_accounts = list(
        Account.objects.filter(user=request.user, is_archived=False)
        .exclude(kind__in=('debtors', 'creditors'))
        .order_by('-is_default', 'name')
    )
    default_account = next((a for a in liquid_accounts if a.is_default), liquid_accounts[0] if liquid_accounts else None)

    month_inflow_total = Decimal(
        active_income_txs.filter(transaction_date__year=today.year, transaction_date__month=today.month)
        .aggregate(t=Sum('amount'))['t'] or 0
    )
    all_time_inflow_total = Decimal(active_income_txs.aggregate(t=Sum('amount'))['t'] or 0)

    filter_source_raw = (request.GET.get('source') or '').strip()
    filter_account_raw = (request.GET.get('account') or '').strip()
    filter_year_raw = (request.GET.get('year') or '').strip()
    show_voided = request.GET.get('show_voided') == '1'

    filter_source_id = int(filter_source_raw) if filter_source_raw.isdigit() else (
        'general' if filter_source_raw == 'general' else None
    )
    filter_account_id = int(filter_account_raw) if filter_account_raw.isdigit() else None
    filter_year = int(filter_year_raw) if filter_year_raw.isdigit() else None

    inflows_qs = (
        Transaction.objects.filter(user=request.user, kind='income')
        .select_related('account', 'revenue_source')
        .order_by('-transaction_date', '-id')
    )
    if not show_voided:
        inflows_qs = inflows_qs.filter(is_active=True)
    if filter_source_id == 'general':
        inflows_qs = inflows_qs.filter(revenue_source__isnull=True)
    elif isinstance(filter_source_id, int):
        inflows_qs = inflows_qs.filter(revenue_source_id=filter_source_id)
    if filter_account_id:
        inflows_qs = inflows_qs.filter(account_id=filter_account_id)
    if filter_year:
        inflows_qs = inflows_qs.filter(transaction_date__year=filter_year)

    inflows = list(inflows_qs)
    inflows_total_active = sum((tx.amount for tx in inflows if tx.is_active), Decimal('0'))

    analysis = compute_revenue_analysis(request.user, year=request.GET.get('year'))

    sources_meta = {
        s.id: {
            'id': s.id,
            'name': s.name,
            'source_type': s.source_type,
            'payer_name': s.payer_name,
            'default_account_id': s.default_account_id or '',
            'description': s.description,
            'is_active': s.is_active,
        }
        for s in sources
    }
    source_types = [
        {'id': code, 'name': label, 'icon': REVENUE_SOURCE_TYPES_META.get(code, {}).get('icon', '💰')}
        for code, label in RevenueSource.SOURCE_TYPES
    ]

    ctx = {
        **_base_context('revenue'),
        'current_tab': tab,
        'today_iso': today.isoformat(),
        'sources': sources,
        'active_sources': active_sources,
        'liquid_accounts': liquid_accounts,
        'default_account': default_account,
        'month_inflow_total': month_inflow_total,
        'all_time_inflow_total': all_time_inflow_total,
        'active_sources_count': len(active_sources),
        'top_source': top_source,
        'inflows': inflows,
        'inflows_total_active': inflows_total_active,
        'filter_source_id': filter_source_id,
        'filter_account_id': filter_account_id,
        'filter_year': filter_year,
        'show_voided': show_voided,
        'preselect_source_id': filter_source_id if isinstance(filter_source_id, int) else None,
        'analysis': analysis,
        'source_types': source_types,
        'sources_json': json.dumps(sources_meta),
    }
    return render(request, 'budget/revenue.html', ctx)


@login_required
def revenue_view(request):
    return _render_revenue(request, default_tab='sources')


@login_required
def revenue_inflows(request):
    return _render_revenue(request, default_tab='inflows')


@login_required
def revenue_analysis(request):
    return _render_revenue(request, default_tab='analysis')


@login_required
@require_POST
def revenue_source_save(request):
    source_id = (request.POST.get('id') or '').strip()
    name = (request.POST.get('name') or '').strip()
    source_type = (request.POST.get('source_type') or 'salary').strip()
    payer_name = (request.POST.get('payer_name') or '').strip()
    default_acct_id = (request.POST.get('default_account') or '').strip()
    description = (request.POST.get('description') or '').strip()

    if not name:
        messages.error(request, 'Revenue source name is required.')
        return _safe_redirect(request, 'revenue')

    valid_types = {code for code, _ in RevenueSource.SOURCE_TYPES}
    if source_type not in valid_types:
        source_type = 'other'

    default_account = None
    if default_acct_id.isdigit():
        default_account = get_object_or_404(Account, pk=int(default_acct_id), user=request.user)
        if default_account.kind in ('debtors', 'creditors'):
            messages.error(request, 'Default receiving account must be a liquid account.')
            return _safe_redirect(request, 'revenue')

    if source_id:
        src = get_object_or_404(RevenueSource, pk=int(source_id), user=request.user)
        src.name = name[:100]
        src.source_type = source_type
        src.payer_name = payer_name[:120]
        src.default_account = default_account
        src.description = description
        src.save()
        messages.success(request, f'Revenue source "{src.name}" updated.')
    else:
        existing = RevenueSource.objects.filter(user=request.user, name__iexact=name).first()
        if existing:
            messages.error(request, f'A revenue source named "{existing.name}" already exists.')
            return _safe_redirect(request, 'revenue')
        src = RevenueSource.objects.create(
            user=request.user,
            name=name[:100],
            source_type=source_type,
            payer_name=payer_name[:120],
            default_account=default_account,
            description=description,
            is_active=True,
        )
        messages.success(request, f'Revenue source "{src.name}" created.')

    return _safe_redirect(request, 'revenue')


@login_required
@require_POST
def revenue_source_toggle(request, pk):
    src = get_object_or_404(RevenueSource, pk=pk, user=request.user)
    src.is_active = not src.is_active
    src.save(update_fields=['is_active', 'updated_at'])
    state = 'activated' if src.is_active else 'archived'
    messages.success(request, f'Revenue source "{src.name}" {state}.')
    return _safe_redirect(request, 'revenue')


@login_required
@require_POST
def revenue_source_delete(request, pk):
    src = get_object_or_404(RevenueSource, pk=pk, user=request.user)
    name = src.name
    src.delete()
    messages.success(request, f'Revenue source "{name}" deleted.')
    return _safe_redirect(request, 'revenue')


@login_required
@require_POST
def revenue_receive(request):
    source_id_raw = (request.POST.get('revenue_source') or '').strip()
    new_source_name = (request.POST.get('new_source_name') or '').strip()
    source_type = (request.POST.get('source_type') or 'other').strip()
    payer_name = (request.POST.get('payer_name') or '').strip()
    acct_id_raw = (request.POST.get('account') or '').strip()
    tx_date = _parse_date(request.POST.get('transaction_date'))
    description = (request.POST.get('description') or '').strip()

    try:
        amount = _parse_decimal(request.POST.get('amount'), 'amount received')
        fee_raw = (request.POST.get('fee') or '').strip()
        fee = _parse_decimal(fee_raw, 'receiving fee', allow_zero=True) if fee_raw else Decimal('0')
    except ValueError as exc:
        messages.error(request, str(exc))
        return _safe_redirect(request, 'revenue')

    if fee >= amount:
        messages.error(request, 'Receiving fee cannot be greater than or equal to the amount received.')
        return _safe_redirect(request, 'revenue')

    if acct_id_raw.isdigit():
        account = get_object_or_404(Account, pk=int(acct_id_raw), user=request.user)
    else:
        account = None

    if not account or account.kind in ('debtors', 'creditors') or account.is_archived:
        messages.error(request, 'Please select a valid active liquid account to receive money into.')
        return _safe_redirect(request, 'revenue')

    if source_id_raw.isdigit():
        revenue_source = get_object_or_404(RevenueSource, pk=int(source_id_raw), user=request.user)
        created_src = False
    elif new_source_name:
        revenue_source, created_src = resolve_or_create_revenue_source(
            request.user,
            source_name=new_source_name,
            source_type=source_type,
            payer_name=payer_name,
            default_account=account,
        )
    else:
        messages.error(request, 'Please select a revenue source or enter a new source name.')
        return _safe_redirect(request, 'revenue')

    if not description:
        if revenue_source.payer_name:
            description = f"{revenue_source.name} — {revenue_source.payer_name}"
        else:
            description = revenue_source.name

    Transaction.objects.create(
        user=request.user,
        kind='income',
        account=account,
        revenue_source=revenue_source,
        amount=amount,
        fee=fee,
        transaction_date=tx_date,
        description=description[:200],
        is_active=True,
    )
    suffix = f' (new source "{revenue_source.name}" saved)' if created_src else ''
    messages.success(
        request,
        f'Recorded inflow of {amount:,.2f} from "{revenue_source.name}" into "{account.name}"{suffix}.'
    )
    return _safe_redirect(request, 'revenue')


# ---------------------------------------------------------------------------
# Setup (Bulk Excel Import)
# ---------------------------------------------------------------------------

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB


@login_required
def setup_view(request):
    ctx = {
        **_base_context('setup'),
        'setup_tab': 'categories',
        'groups_count': BudgetGroupCategory.objects.filter(user=request.user).count(),
        'budget_cats_count': BudgetCategory.objects.filter(user=request.user).count(),
        'spent_cats_count': SpentCategory.objects.filter(user=request.user).count(),
        'upload_result': request.session.pop('setup_upload_result', None),
        'upload_errors': request.session.pop('setup_upload_errors', None),
    }
    return render(request, 'budget/setup.html', ctx)


def _parse_and_apply_digest_schedule(request, config):
    """Validate and apply shared schedule, timezone, and report-link settings onto a channel config."""
    try:
        delivery_day = int(request.POST.get('delivery_day', config.delivery_day))
        if not (0 <= delivery_day <= 6):
            raise ValueError
    except (ValueError, TypeError):
        messages.error(request, 'Invalid delivery day selected.')
        return False

    raw_time = (request.POST.get('delivery_time') or '').strip()
    delivery_time = config.delivery_time
    if raw_time:
        try:
            parts = [int(p) for p in raw_time.split(':')]
            delivery_time = dt_time(parts[0], parts[1])
        except (ValueError, IndexError, TypeError):
            messages.error(request, 'Please provide a valid delivery time (HH:MM).')
            return False

    tz_name = (request.POST.get('timezone_name') or 'Africa/Nairobi').strip()
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        messages.error(request, f'Unknown timezone "{tz_name}". Example: Africa/Nairobi.')
        return False

    base_url = (request.POST.get('base_url') or '').strip()
    if base_url and not (base_url.startswith('http://') or base_url.startswith('https://')):
        messages.error(request, 'Base URL must start with http:// or https://.')
        return False

    config.is_enabled = request.POST.get('is_enabled') == 'on'
    config.delivery_day = delivery_day
    config.delivery_time = delivery_time
    config.timezone_name = tz_name
    config.include_share_link = request.POST.get('include_share_link') == 'on'
    config.auto_snapshot_on_send = request.POST.get('auto_snapshot_on_send') == 'on'
    config.base_url = base_url
    return True


@login_required
def setup_whatsapp_view(request):
    config = get_or_create_whatsapp_config(request.user)
    summary = compute_weekly_executive_summary(request.user)
    report_links = build_report_links(
        request.user, summary, config=config, request=request, create_snapshot=False
    )
    report_url = report_links['report_url']
    preview_text = format_weekly_whatsapp_message(summary, report_url=report_url)
    wa_me_url = build_wa_me_url(config.recipient_number, preview_text)
    logs = list(WhatsAppDeliveryLog.objects.filter(user=request.user)[:12])

    ctx = {
        **_base_context('setup'),
        'setup_tab': 'whatsapp',
        'config': config,
        'provider_choices': WhatsAppConfig.PROVIDERS,
        'weekday_choices': WhatsAppConfig.WEEKDAYS,
        'has_meta_token': bool(config.meta_access_token),
        'has_twilio_token': bool(config.twilio_auth_token),
        'has_webhook_token': bool(config.webhook_auth_token),
        'preview_summary': summary,
        'preview_text': preview_text,
        'report_links': report_links,
        'wa_me_url': wa_me_url,
        'logs': logs,
        'last_wa_me_url': request.session.pop('setup_wa_me_url', ''),
    }
    return render(request, 'budget/setup_whatsapp.html', ctx)


@login_required
@require_POST
def setup_whatsapp_save(request):
    config = get_or_create_whatsapp_config(request.user)

    provider = (request.POST.get('provider') or 'wa_me').strip()
    valid_providers = {k for k, _ in WhatsAppConfig.PROVIDERS}
    if provider not in valid_providers:
        provider = 'wa_me'

    raw_phone = (request.POST.get('recipient_number') or '').strip()
    normalized_phone = normalize_e164(raw_phone) if raw_phone else ''
    if raw_phone and not normalized_phone:
        messages.error(request, 'Please enter a valid WhatsApp recipient number (e.g. +254712345678).')
        return redirect('setup_whatsapp')

    if not _parse_and_apply_digest_schedule(request, config):
        return redirect('setup_whatsapp')

    webhook_url = (request.POST.get('webhook_url') or '').strip()
    if webhook_url and not (webhook_url.startswith('http://') or webhook_url.startswith('https://')):
        messages.error(request, 'Webhook URL must start with http:// or https://.')
        return redirect('setup_whatsapp')

    config.provider = provider
    config.recipient_number = normalized_phone

    config.meta_phone_number_id = (request.POST.get('meta_phone_number_id') or '').strip()
    config.meta_template_name = (request.POST.get('meta_template_name') or '').strip()
    config.meta_template_language = (request.POST.get('meta_template_language') or 'en').strip() or 'en'
    if request.POST.get('clear_meta_token') == 'on':
        config.meta_access_token = ''
    elif (request.POST.get('meta_access_token') or '').strip():
        config.meta_access_token = request.POST['meta_access_token'].strip()

    config.twilio_account_sid = (request.POST.get('twilio_account_sid') or '').strip()
    config.twilio_from_number = (request.POST.get('twilio_from_number') or '').strip()
    if request.POST.get('clear_twilio_token') == 'on':
        config.twilio_auth_token = ''
    elif (request.POST.get('twilio_auth_token') or '').strip():
        config.twilio_auth_token = request.POST['twilio_auth_token'].strip()

    config.webhook_url = webhook_url
    if request.POST.get('clear_webhook_token') == 'on':
        config.webhook_auth_token = ''
    elif (request.POST.get('webhook_auth_token') or '').strip():
        config.webhook_auth_token = request.POST['webhook_auth_token'].strip()

    config.save()
    messages.success(request, 'WhatsApp settings saved.')
    return redirect('setup_whatsapp')


@login_required
@require_POST
def setup_whatsapp_test(request):
    config = get_or_create_whatsapp_config(request.user)
    week_param = (request.POST.get('week') or '').strip() or None
    dry_run = request.POST.get('mode') == 'dry_run'

    summary = compute_weekly_executive_summary(request.user, week_param)
    report_url = build_report_url(
        request.user, summary, config=config, request=request, create_snapshot=not dry_run
    )
    snapshot = (
        create_or_refresh_snapshot(request.user, summary, report_url=report_url)
        if (config.auto_snapshot_on_send and not dry_run)
        else None
    )
    message_text = format_weekly_whatsapp_message(summary, report_url=report_url)

    ok, detail, _ = send_whatsapp_message(
        config,
        message_text,
        snapshot=snapshot,
        week_slug=summary['week_slug'],
        report_url=report_url,
        dry_run=dry_run,
    )
    if dry_run:
        messages.info(request, f"Dry run recorded for {summary['week_slug']}: {detail}")
    elif ok:
        if config.provider == 'wa_me':
            request.session['setup_wa_me_url'] = detail
            messages.success(request, f"WhatsApp Click-to-Chat link prepared for {summary['week_slug']}. Click 'Open WhatsApp Link' below.")
        else:
            messages.success(request, f"Test summary sent for {summary['week_slug']}: {detail}")
    else:
        messages.error(request, f"Test send failed: {detail}")
    return redirect('setup_whatsapp')


@login_required
def setup_email_view(request):
    config = get_or_create_email_config(request.user)
    summary = compute_weekly_executive_summary(request.user)
    report_links = build_report_links(
        request.user, summary, config=config, request=request, create_snapshot=False
    )
    report_url = report_links['report_url']
    email_subject = format_weekly_email_subject(summary)
    preview_text = format_weekly_email_text(summary, report_url=report_url)
    preview_html = format_weekly_email_html(summary, report_url=report_url)
    logs = list(ReportDeliveryLog.objects.filter(user=request.user, channel='email')[:12])

    ctx = {
        **_base_context('setup'),
        'setup_tab': 'email',
        'config': config,
        'provider_choices': EmailConfig.PROVIDERS,
        'weekday_choices': EmailConfig.WEEKDAYS,
        'has_smtp_password': bool(config.smtp_password),
        'preview_summary': summary,
        'email_subject': email_subject,
        'preview_text': preview_text,
        'preview_html': preview_html,
        'report_links': report_links,
        'logs': logs,
    }
    return render(request, 'budget/setup_email.html', ctx)


@login_required
@require_POST
def setup_email_save(request):
    config = get_or_create_email_config(request.user)

    provider = (request.POST.get('provider') or 'gmail_smtp').strip()
    valid_providers = {k for k, _ in EmailConfig.PROVIDERS}
    if provider not in valid_providers:
        provider = 'gmail_smtp'

    recipient_email = (request.POST.get('recipient_email') or '').strip()
    if recipient_email:
        try:
            validate_email(recipient_email)
        except ValidationError:
            messages.error(request, 'Please enter a valid recipient email address.')
            return redirect('setup_email')

    if not _parse_and_apply_digest_schedule(request, config):
        return redirect('setup_email')

    try:
        smtp_port = int(request.POST.get('smtp_port') or 587)
        if not (1 <= smtp_port <= 65535):
            raise ValueError
    except (ValueError, TypeError):
        messages.error(request, 'SMTP port must be a number between 1 and 65535.')
        return redirect('setup_email')

    config.provider = provider
    config.recipient_email = recipient_email
    config.from_email = (request.POST.get('from_email') or '').strip()
    if provider == 'gmail_smtp':
        config.smtp_host = 'smtp.gmail.com'
        config.smtp_port = 587
        config.smtp_use_tls = True
        config.smtp_use_ssl = False
    else:
        config.smtp_host = (request.POST.get('smtp_host') or '').strip() or 'smtp.gmail.com'
        config.smtp_port = smtp_port
        config.smtp_use_tls = request.POST.get('smtp_use_tls') == 'on'
        config.smtp_use_ssl = request.POST.get('smtp_use_ssl') == 'on'
    config.smtp_username = (request.POST.get('smtp_username') or '').strip()

    if request.POST.get('clear_smtp_password') == 'on':
        config.smtp_password = ''
    elif (request.POST.get('smtp_password') or '').strip():
        config.smtp_password = request.POST['smtp_password'].strip()

    config.save()
    messages.success(request, 'Email settings saved.')
    return redirect('setup_email')


@login_required
@require_POST
def setup_email_test(request):
    config = get_or_create_email_config(request.user)
    week_param = (request.POST.get('week') or '').strip() or None
    dry_run = request.POST.get('mode') == 'dry_run'

    summary = compute_weekly_executive_summary(request.user, week_param)
    report_url = build_report_url(
        request.user, summary, config=config, request=request, create_snapshot=not dry_run
    )
    snapshot = (
        create_or_refresh_snapshot(request.user, summary, report_url=report_url)
        if (config.auto_snapshot_on_send and not dry_run)
        else None
    )
    ok, detail, _ = send_email_report(
        config, summary, report_url=report_url, snapshot=snapshot, dry_run=dry_run
    )
    if dry_run:
        messages.info(request, f"Email dry run recorded for {summary['week_slug']}: {detail}")
    elif ok:
        messages.success(request, f"Test email sent for {summary['week_slug']}: {detail}")
    else:
        messages.error(request, f"Test email failed: {detail}")
    return redirect('setup_email')


@login_required
def setup_telegram_view(request):
    config = get_or_create_telegram_config(request.user)
    summary = compute_weekly_executive_summary(request.user)
    report_links = build_report_links(
        request.user, summary, config=config, request=request, create_snapshot=False
    )
    report_url = report_links['report_url']
    preview_text = format_weekly_telegram_message(summary, report_url=report_url, html_mode=False)
    t_me_url = build_telegram_share_url(preview_text, report_url=report_url)
    logs = list(ReportDeliveryLog.objects.filter(user=request.user, channel='telegram')[:12])

    ctx = {
        **_base_context('setup'),
        'setup_tab': 'telegram',
        'config': config,
        'provider_choices': TelegramConfig.PROVIDERS,
        'weekday_choices': TelegramConfig.WEEKDAYS,
        'has_bot_token': bool(config.bot_token),
        'preview_summary': summary,
        'preview_text': preview_text,
        'report_links': report_links,
        't_me_url': t_me_url,
        'logs': logs,
        'last_t_me_url': request.session.pop('setup_telegram_share_url', ''),
    }
    return render(request, 'budget/setup_telegram.html', ctx)


@login_required
@require_POST
def setup_telegram_save(request):
    config = get_or_create_telegram_config(request.user)

    provider = (request.POST.get('provider') or 'bot_api').strip()
    valid_providers = {k for k, _ in TelegramConfig.PROVIDERS}
    if provider not in valid_providers:
        provider = 'bot_api'

    if not _parse_and_apply_digest_schedule(request, config):
        return redirect('setup_telegram')

    config.provider = provider
    config.chat_id = (request.POST.get('chat_id') or '').strip()
    config.disable_notification = request.POST.get('disable_notification') == 'on'

    if request.POST.get('clear_bot_token') == 'on':
        config.bot_token = ''
    elif (request.POST.get('bot_token') or '').strip():
        config.bot_token = request.POST['bot_token'].strip()

    config.save()
    messages.success(request, 'Telegram settings saved.')
    return redirect('setup_telegram')


@login_required
@require_POST
def setup_telegram_test(request):
    config = get_or_create_telegram_config(request.user)
    week_param = (request.POST.get('week') or '').strip() or None
    dry_run = request.POST.get('mode') == 'dry_run'

    summary = compute_weekly_executive_summary(request.user, week_param)
    report_url = build_report_url(
        request.user, summary, config=config, request=request, create_snapshot=not dry_run
    )
    snapshot = (
        create_or_refresh_snapshot(request.user, summary, report_url=report_url)
        if (config.auto_snapshot_on_send and not dry_run)
        else None
    )
    ok, detail, _ = send_telegram_message(
        config, summary, report_url=report_url, snapshot=snapshot, dry_run=dry_run
    )
    if dry_run:
        messages.info(request, f"Telegram dry run recorded for {summary['week_slug']}: {detail}")
    elif ok:
        if config.provider == 'share_link':
            request.session['setup_telegram_share_url'] = detail
            messages.success(request, f"Telegram share link prepared for {summary['week_slug']}. Click 'Open Telegram Link' below.")
        else:
            messages.success(request, f"Test Telegram message sent for {summary['week_slug']}: {detail}")
    else:
        messages.error(request, f"Test Telegram send failed: {detail}")
    return redirect('setup_telegram')


# ---------------------------------------------------------------------------
# Weekly Executive Summary & Shareable Snapshot Links
# ---------------------------------------------------------------------------

@login_required
def weekly_report_view(request, week_slug=None):
    week_param = week_slug or request.GET.get('week') or request.GET.get('date')
    spec = parse_week_spec(week_param)
    canonical_slug = spec['week_slug']

    snapshot = WeeklyReportSnapshot.objects.filter(
        user=request.user, week_slug=canonical_slug
    ).first()

    view_mode = (request.GET.get('view') or '').strip().lower()
    use_snapshot = bool(snapshot and view_mode != 'live')

    if use_snapshot:
        summary = snapshot.payload
    else:
        summary = compute_weekly_executive_summary(request.user, canonical_slug)

    wa_config = get_or_create_whatsapp_config(request.user)
    email_config = get_or_create_email_config(request.user)
    telegram_config = get_or_create_telegram_config(request.user)

    direct_url = request.build_absolute_uri(
        reverse('weekly_report_detail', kwargs={'week_slug': canonical_slug})
    )
    share_url = ''
    if snapshot and snapshot.is_share_active:
        share_url = request.build_absolute_uri(
            reverse('weekly_report_shared', kwargs={'token': snapshot.share_token})
        )
    report_link = share_url or direct_url
    whatsapp_message = format_weekly_whatsapp_message(summary, report_url=report_link)
    wa_me_url = build_wa_me_url(wa_config.recipient_number, whatsapp_message)
    email_subject = format_weekly_email_subject(summary)
    email_message = format_weekly_email_text(summary, report_url=report_link)
    telegram_message = format_weekly_telegram_message(summary, report_url=report_link, html_mode=False)
    telegram_share_url = build_telegram_share_url(telegram_message, report_url=report_link)

    recent_snapshots = list(
        WeeklyReportSnapshot.objects.filter(user=request.user).order_by('-week_start')[:8]
    )

    ctx = {
        **_base_context('reports'),
        'summary': summary,
        'snapshot': snapshot,
        'is_snapshot_view': use_snapshot,
        'direct_url': direct_url,
        'share_url': share_url,
        'report_link': report_link,
        'wa_config': wa_config,
        'email_config': email_config,
        'telegram_config': telegram_config,
        'whatsapp_message': whatsapp_message,
        'email_subject': email_subject,
        'email_message': email_message,
        'telegram_message': telegram_message,
        'wa_me_url': wa_me_url,
        'telegram_share_url': telegram_share_url,
        'recent_snapshots': recent_snapshots,
        'generated_wa_me_url': request.session.pop('weekly_wa_me_url', ''),
        'generated_telegram_share_url': request.session.pop('weekly_telegram_share_url', ''),
    }
    return render(request, 'budget/weekly_report.html', ctx)


def weekly_report_shared_view(request, token):
    snapshot = WeeklyReportSnapshot.objects.filter(
        share_token=token, is_share_active=True
    ).select_related('user').first()
    if not snapshot:
        raise Http404('This weekly summary link is invalid or has been revoked.')

    ctx = {
        'currency': getattr(settings, 'CURRENCY', 'KES'),
        'summary': snapshot.payload,
        'snapshot': snapshot,
        'owner_name': snapshot.user.username,
    }
    return render(request, 'budget/weekly_report_shared.html', ctx)


@login_required
@require_POST
def weekly_report_snapshot_action(request):
    week_param = (request.POST.get('week') or '').strip()
    action = (request.POST.get('action') or 'save').strip()
    spec = parse_week_spec(week_param)
    slug = spec['week_slug']

    if action == 'save':
        summary = compute_weekly_executive_summary(request.user, slug)
        snapshot = create_or_refresh_snapshot(request.user, summary)
        share_url = request.build_absolute_uri(
            reverse('weekly_report_shared', kwargs={'token': snapshot.share_token})
        )
        snapshot.whatsapp_text = format_weekly_whatsapp_message(summary, report_url=share_url)
        snapshot.save(update_fields=['whatsapp_text', 'updated_at'])
        messages.success(request, f'Saved snapshot for {slug}.')
    elif action == 'rotate':
        snapshot = WeeklyReportSnapshot.objects.filter(user=request.user, week_slug=slug).first()
        if not snapshot:
            summary = compute_weekly_executive_summary(request.user, slug)
            snapshot = create_or_refresh_snapshot(request.user, summary)
        else:
            snapshot.rotate_token()
        messages.success(request, f'Generated a new share link for {slug}; the previous link is revoked.')
    elif action == 'toggle_share':
        snapshot = get_object_or_404(WeeklyReportSnapshot, user=request.user, week_slug=slug)
        snapshot.is_share_active = not snapshot.is_share_active
        snapshot.save(update_fields=['is_share_active', 'updated_at'])
        state = 'enabled' if snapshot.is_share_active else 'revoked'
        messages.success(request, f'Share link {state} for {slug}.')

    return redirect('weekly_report_detail', week_slug=slug)


def _prepare_report_dispatch(request, config, week_param):
    """Compute weekly summary, resolve report link, and refresh snapshot if enabled."""
    spec = parse_week_spec(week_param)
    slug = spec['week_slug']
    summary = compute_weekly_executive_summary(request.user, slug)
    report_url = build_report_url(request.user, summary, config=config, request=request)
    snapshot = (
        create_or_refresh_snapshot(request.user, summary, report_url=report_url)
        if config.auto_snapshot_on_send
        else WeeklyReportSnapshot.objects.filter(user=request.user, week_slug=slug).first()
    )
    return slug, summary, report_url, snapshot


@login_required
@require_POST
def weekly_report_send_whatsapp(request):
    config = get_or_create_whatsapp_config(request.user)
    slug, summary, report_url, snapshot = _prepare_report_dispatch(
        request, config, (request.POST.get('week') or '').strip()
    )
    message_text = format_weekly_whatsapp_message(summary, report_url=report_url)

    ok, detail, _ = send_whatsapp_message(
        config,
        message_text,
        snapshot=snapshot,
        week_slug=slug,
        report_url=report_url,
        dry_run=False,
    )
    if ok:
        if config.provider == 'wa_me':
            request.session['weekly_wa_me_url'] = detail
            messages.success(
                request,
                f"WhatsApp summary link ready for {slug}. Click 'Open in WhatsApp' to send.",
            )
        else:
            messages.success(request, f"Weekly summary for {slug} sent via WhatsApp ({config.get_provider_display()}).")
    else:
        messages.error(request, f"Failed to send WhatsApp summary: {detail}")

    return redirect('weekly_report_detail', week_slug=slug)


@login_required
@require_POST
def weekly_report_send_email(request):
    config = get_or_create_email_config(request.user)
    slug, summary, report_url, snapshot = _prepare_report_dispatch(
        request, config, (request.POST.get('week') or '').strip()
    )

    ok, detail, _ = send_email_report(
        config, summary, report_url=report_url, snapshot=snapshot, dry_run=False
    )
    if ok:
        messages.success(request, f"Weekly summary for {slug} sent via Email: {detail}")
    else:
        messages.error(request, f"Failed to send Email summary: {detail}")

    return redirect('weekly_report_detail', week_slug=slug)


@login_required
@require_POST
def weekly_report_send_telegram(request):
    config = get_or_create_telegram_config(request.user)
    slug, summary, report_url, snapshot = _prepare_report_dispatch(
        request, config, (request.POST.get('week') or '').strip()
    )

    ok, detail, _ = send_telegram_message(
        config, summary, report_url=report_url, snapshot=snapshot, dry_run=False
    )
    if ok:
        if config.provider == 'share_link':
            request.session['weekly_telegram_share_url'] = detail
            messages.success(
                request,
                f"Telegram share link ready for {slug}. Click 'Open in Telegram' to send.",
            )
        else:
            messages.success(request, f"Weekly summary for {slug} sent via Telegram: {detail}")
    else:
        messages.error(request, f"Failed to send Telegram summary: {detail}")

    return redirect('weekly_report_detail', week_slug=slug)


@login_required
def setup_categories_template(request):
    sheets = build_categories_template_sheets(request.user)
    xlsx_bytes = build_xlsx(sheets)
    response = HttpResponse(
        xlsx_bytes,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="categories_template.xlsx"'
    return response


@login_required
@require_POST
def setup_categories_upload(request):
    uploaded = request.FILES.get('excel_file')
    if not uploaded:
        messages.error(request, 'Please select an Excel (.xlsx) file to upload.')
        return redirect('setup')

    if not uploaded.name.lower().endswith('.xlsx'):
        messages.error(request, 'Only .xlsx Excel files are supported. Please download and fill the .xlsx template.')
        return redirect('setup')

    if uploaded.size > MAX_UPLOAD_BYTES:
        messages.error(request, 'Uploaded file is too large (max 5 MB).')
        return redirect('setup')

    try:
        stats, errors = import_categories_from_xlsx(request.user, uploaded)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('setup')

    if errors:
        request.session['setup_upload_errors'] = errors
        messages.error(request, f'Upload failed with {len(errors)} validation issue(s). No categories were modified.')
        return redirect('setup')

    request.session['setup_upload_result'] = stats
    messages.success(
        request,
        f"Imported {stats['rows_processed']} row(s): "
        f"{stats['groups_created']} grouping(s) created, "
        f"{stats['budget_created']} budget category(ies) created, "
        f"{stats['spent_created']} spent category(ies) created."
    )
    return redirect('setup')


# ---------------------------------------------------------------------------
# M-Pesa SMS Ingestion, Online ML Categorizer & Posting
# ---------------------------------------------------------------------------

def _extract_bearer_or_api_key(request):
    auth_header = (request.META.get('HTTP_AUTHORIZATION') or '').strip()
    if auth_header.lower().startswith('bearer '):
        return auth_header[7:].strip()
    return (request.META.get('HTTP_X_API_KEY') or '').strip()


@csrf_exempt
@require_POST
def api_mpesa_ingest(request):
    """Token-authenticated endpoint for the Android app to push single or batch M-Pesa SMS messages."""
    token = _extract_bearer_or_api_key(request)
    if not token:
        return JsonResponse({'ok': False, 'error': 'Missing API token.'}, status=401)

    config = MpesaIngestConfig.objects.select_related('user').filter(
        api_token=token, is_active=True
    ).first()
    if not config:
        return JsonResponse({'ok': False, 'error': 'Invalid or inactive API token.'}, status=401)

    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)

    raw_list = []
    if isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get('messages'), list):
            raw_list = payload['messages']
        elif payload.get('message') or payload.get('body') or payload.get('raw_message'):
            raw_list = [payload]
    else:
        return JsonResponse({'ok': False, 'error': 'Expected JSON object or list.'}, status=400)

    if not raw_list:
        return JsonResponse({'ok': False, 'error': 'No messages provided.'}, status=400)

    source_app = str(payload.get('source_app') if isinstance(payload, dict) else 'android') or 'android'
    created, skipped = ingest_mpesa_messages(config.user, raw_list, source_app=source_app)
    return JsonResponse({
        'ok': True,
        'received': len(created),
        'skipped_duplicates': skipped,
        'messages': [
            {
                'id': m.id,
                'mpesa_code': m.mpesa_code,
                'tx_type': m.tx_type,
                'amount': str(m.amount),
                'tx_cost': str(m.tx_cost),
                'entity': m.entity,
                'transaction_date': m.transaction_date.isoformat(),
                'payment_time': m.payment_time.strftime('%H:%M') if m.payment_time else None,
            }
            for m in created
        ],
    }, status=201)


@login_required
def mpesa_inbox_view(request):
    config = get_or_create_mpesa_config(request.user)
    status_filter = (request.GET.get('status') or 'all').strip().lower()
    if status_filter not in ('all', 'pending', 'processed', 'posted', 'ignored', 'hidden'):
        status_filter = 'all'

    active_mode = (request.GET.get('mode') or config.default_category_mode or 'spent').strip().lower()
    if active_mode not in ('spent', 'budget'):
        active_mode = 'spent'

    all_qs = MpesaMessage.objects.filter(user=request.user)
    counts = {
        'all': all_qs.exclude(status='ignored').filter(is_hidden=False).count(),
        'pending': all_qs.filter(status='pending', is_hidden=False).count(),
        'processed': all_qs.filter(status='processed', is_hidden=False).count(),
        'posted': all_qs.filter(status='posted', is_hidden=False).count(),
        'ignored': all_qs.filter(status='ignored').count(),
        'hidden': all_qs.filter(status='posted', is_hidden=True).count(),
    }

    msgs_qs = all_qs.select_related(
        'predicted_spent_category', 'predicted_budget_category',
        'selected_spent_category', 'selected_budget_category',
        'posted_transaction',
    )
    if status_filter == 'all':
        msgs_qs = msgs_qs.exclude(status='ignored').filter(is_hidden=False)
    elif status_filter == 'hidden':
        msgs_qs = msgs_qs.filter(status='posted', is_hidden=True)
    elif status_filter == 'ignored':
        msgs_qs = msgs_qs.filter(status='ignored')
    else:
        msgs_qs = msgs_qs.filter(status=status_filter, is_hidden=False)

    spent_categories = list(
        SpentCategory.objects.filter(user=request.user, is_active=True)
        .select_related('budget_category__grouping')
        .order_by('name')
    )
    budget_categories = list(
        BudgetCategory.objects.filter(user=request.user, is_active=True)
        .select_related('grouping')
        .order_by('grouping__priority', 'name')
    )
    accounts = list(
        Account.objects.filter(user=request.user, is_archived=False)
        .exclude(kind__in=('debtors', 'creditors'))
        .order_by('-is_default', 'name')
    )

    spent_model = MpesaCategorizerModel.objects.filter(user=request.user, category_mode='spent').first()
    budget_model = MpesaCategorizerModel.objects.filter(user=request.user, category_mode='budget').first()
    ingest_url = request.build_absolute_uri('/').rstrip('/')

    ctx = _base_context('mpesa')
    ctx.update({
        'config': config,
        'ingest_url': ingest_url,
        'status_filter': status_filter,
        'active_mode': active_mode,
        'counts': counts,
        'mpesa_messages': list(msgs_qs[:150]),
        'spent_categories': spent_categories,
        'budget_categories': budget_categories,
        'accounts': accounts,
        'spent_trained_count': spent_model.trained_examples_count if spent_model else 0,
        'budget_trained_count': budget_model.trained_examples_count if budget_model else 0,
    })
    return render(request, 'budget/mpesa.html', ctx)


@login_required
@require_POST
def mpesa_config_save(request):
    config = get_or_create_mpesa_config(request.user)
    mode = request.POST.get('default_category_mode', 'spent')
    config.default_category_mode = mode if mode in ('spent', 'budget') else 'spent'
    config.is_active = request.POST.get('is_active') == 'on'

    acct_id = (request.POST.get('default_account') or '').strip()
    config.default_account = (
        get_object_or_404(Account, pk=int(acct_id), user=request.user)
        if acct_id.isdigit() else None
    )
    fee_bcat_id = (request.POST.get('default_fee_budget_category') or '').strip()
    config.default_fee_budget_category = (
        get_object_or_404(BudgetCategory, pk=int(fee_bcat_id), user=request.user)
        if fee_bcat_id.isdigit() else None
    )
    config.save()
    messages.success(request, 'M-Pesa ingestion settings saved.')
    return redirect('mpesa_inbox')


@login_required
@require_POST
def mpesa_token_rotate(request):
    config = get_or_create_mpesa_config(request.user)
    config.rotate_token()
    messages.success(request, 'New M-Pesa API token generated. Update your Android app with the new token.')
    return redirect('mpesa_inbox')


@login_required
@require_POST
def mpesa_manual_ingest(request):
    raw_text = (request.POST.get('raw_messages') or '').strip()
    if not raw_text:
        messages.error(request, 'Paste at least one M-Pesa SMS message.')
        return redirect('mpesa_inbox')

    # Support pasting multiple SMS messages separated by blank lines or one per line
    chunks = [c.strip() for c in re_split_sms(raw_text) if c.strip()]
    created, skipped = ingest_mpesa_messages(request.user, chunks, source_app='manual')
    if created:
        messages.success(
            request,
            f'Stored {len(created)} M-Pesa message(s)' + (f' ({skipped} duplicate(s) skipped).' if skipped else '.')
        )
    else:
        messages.info(request, f'No new messages stored ({skipped} duplicate(s) skipped).')
    return redirect('mpesa_inbox')


def re_split_sms(raw_text: str):
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    return lines if len(lines) > 1 else [raw_text]


@login_required
@require_POST
def mpesa_process(request):
    category_mode = request.POST.get('category_mode', 'spent')
    if category_mode not in ('spent', 'budget'):
        category_mode = 'spent'

    config = get_or_create_mpesa_config(request.user)
    config.default_category_mode = category_mode
    config.save(update_fields=['default_category_mode', 'updated_at'])

    count = process_mpesa_messages(request.user, category_mode=category_mode)
    label = 'Spent Category' if category_mode == 'spent' else 'Budget Category'
    if count:
        messages.success(request, f'Processed {count} M-Pesa message(s) using {label} predictor.')
    else:
        messages.info(request, 'No pending or processed messages to categorize.')
    return redirect(f"{reverse('mpesa_inbox')}?mode={category_mode}")


@login_required
@require_POST
def mpesa_train_single(request, pk):
    msg = get_object_or_404(MpesaMessage, pk=pk, user=request.user)
    category_mode = request.POST.get('category_mode', msg.category_mode or 'spent')
    if category_mode not in ('spent', 'budget'):
        category_mode = 'spent'

    cat_id_raw = (request.POST.get('category_id') or '').strip()
    if not cat_id_raw.isdigit():
        messages.error(request, 'Select a category before training.')
        return _safe_redirect(request, 'mpesa_inbox')

    cat_id = int(cat_id_raw)
    if category_mode == 'spent':
        cat = get_object_or_404(SpentCategory, pk=cat_id, user=request.user)
    else:
        cat = get_object_or_404(BudgetCategory, pk=cat_id, user=request.user)

    train_single_mpesa_message(request.user, msg, cat.id, category_mode)
    messages.success(request, f'Online model trained on single example: "{msg.entity}" → "{cat.name}".')
    return _safe_redirect(request, 'mpesa_inbox')


@login_required
@require_POST
def mpesa_post_single(request, pk):
    msg = get_object_or_404(MpesaMessage, pk=pk, user=request.user)
    if msg.status == 'ignored':
        messages.error(request, 'Ignored M-Pesa messages cannot be posted. Reopen it first.')
        return _safe_redirect(request, 'mpesa_inbox')
    if msg.status == 'posted':
        messages.info(request, f'M-Pesa message {msg.mpesa_code or msg.id} is already posted.')
        return _safe_redirect(request, 'mpesa_inbox')
    category_mode = request.POST.get('category_mode', msg.category_mode or 'spent')
    cat_id_raw = (request.POST.get('category_id') or '').strip()

    # If user picked a category in the row right before clicking Post, save & train it too
    if cat_id_raw.isdigit() and msg.tx_type != 'Money Received':
        cat_id = int(cat_id_raw)
        if category_mode == 'spent':
            cat = get_object_or_404(SpentCategory, pk=cat_id, user=request.user)
        else:
            cat = get_object_or_404(BudgetCategory, pk=cat_id, user=request.user)
        current_sel = msg.selected_spent_category_id if category_mode == 'spent' else msg.selected_budget_category_id
        if current_sel != cat.id:
            train_single_mpesa_message(request.user, msg, cat.id, category_mode)
            msg.refresh_from_db()

    acct_id = (request.POST.get('account_id') or '').strip()
    account = get_object_or_404(Account, pk=int(acct_id), user=request.user) if acct_id.isdigit() else None

    result = post_mpesa_messages(request.user, [msg], account=account)
    if result['posted'] or result['merged']:
        action_word = 'merged into existing transaction' if result['merged'] else 'posted to PesaTrack'
        messages.success(request, f'M-Pesa message {msg.mpesa_code or msg.id} {action_word}.')
    else:
        messages.error(request, 'Select a category before posting to PesaTrack.')
    return _safe_redirect(request, 'mpesa_inbox')


@login_required
@require_POST
def mpesa_batch_action(request):
    action = request.POST.get('action', '')
    selected_ids = [int(i) for i in request.POST.getlist('selected_ids') if str(i).isdigit()]
    category_mode = request.POST.get('category_mode', 'spent')
    if category_mode not in ('spent', 'budget'):
        category_mode = 'spent'

    if not selected_ids:
        messages.error(request, 'Select at least one M-Pesa message.')
        return _safe_redirect(request, 'mpesa_inbox')

    msgs = list(MpesaMessage.objects.filter(user=request.user, id__in=selected_ids))

    if action == 'train_batch':
        pairs = []
        for msg in msgs:
            raw_cat = (request.POST.get(f'cat_{msg.id}') or '').strip()
            if raw_cat.isdigit():
                cat_id = int(raw_cat)
            elif category_mode == 'spent' and msg.selected_spent_category_id:
                cat_id = msg.selected_spent_category_id
            elif category_mode == 'budget' and msg.selected_budget_category_id:
                cat_id = msg.selected_budget_category_id
            else:
                continue
            if category_mode == 'spent':
                cat = get_object_or_404(SpentCategory, pk=cat_id, user=request.user)
            else:
                cat = get_object_or_404(BudgetCategory, pk=cat_id, user=request.user)
            pairs.append((msg, cat.id))

        trained = train_batch_mpesa_messages(request.user, pairs, category_mode)
        if trained:
            messages.success(request, f'Online batch training completed on {trained} example(s).')
        else:
            messages.error(request, 'No messages had a valid category selected for batch training.')
    elif action == 'post_selected':
        # Apply any inline category edits before posting
        for msg in msgs:
            if msg.status in ('posted', 'ignored'):
                continue
            raw_cat = (request.POST.get(f'cat_{msg.id}') or '').strip()
            if raw_cat.isdigit() and msg.tx_type != 'Money Received':
                cat_id = int(raw_cat)
                if category_mode == 'spent':
                    get_object_or_404(SpentCategory, pk=cat_id, user=request.user)
                    if msg.selected_spent_category_id != cat_id:
                        msg.category_mode = 'spent'
                        msg.selected_spent_category_id = cat_id
                        msg.selected_budget_category_id = None
                        msg.save(update_fields=['category_mode', 'selected_spent_category', 'selected_budget_category'])
                else:
                    get_object_or_404(BudgetCategory, pk=cat_id, user=request.user)
                    if msg.selected_budget_category_id != cat_id:
                        msg.category_mode = 'budget'
                        msg.selected_budget_category_id = cat_id
                        msg.selected_spent_category_id = None
                        msg.save(update_fields=['category_mode', 'selected_spent_category', 'selected_budget_category'])

        acct_id = (request.POST.get('account_id') or '').strip()
        account = get_object_or_404(Account, pk=int(acct_id), user=request.user) if acct_id.isdigit() else None
        res = post_mpesa_messages(request.user, msgs, account=account)
        messages.success(
            request,
            f"Posted {res['posted']} new, merged {res['merged']} same-day transaction(s)"
            + (f", skipped {res['skipped']}." if res['skipped'] else '.')
        )
    elif action == 'ignore_selected':
        updated = MpesaMessage.objects.filter(
            user=request.user, id__in=selected_ids
        ).exclude(status='posted').update(status='ignored')
        messages.info(request, f'Ignored {updated} M-Pesa message(s).')
    elif action == 'hide_selected':
        updated = MpesaMessage.objects.filter(
            user=request.user, id__in=selected_ids, status='posted', is_hidden=False
        ).update(is_hidden=True)
        if updated:
            messages.info(request, f'Hid {updated} posted M-Pesa message(s).')
        else:
            messages.info(request, 'Only posted M-Pesa messages can be hidden. Use Ignore for unposted messages.')
    elif action == 'unhide_selected':
        updated = MpesaMessage.objects.filter(
            user=request.user, id__in=selected_ids, status='posted', is_hidden=True
        ).update(is_hidden=False)
        messages.info(request, f'Unhid {updated} posted M-Pesa message(s).')
    elif action == 'delete_selected':
        qs = MpesaMessage.objects.filter(user=request.user, id__in=selected_ids)
        deleted_count = qs.count()
        qs.delete()
        messages.info(request, f'Cleared {deleted_count} M-Pesa message(s) from inbox.')
    else:
        messages.error(request, 'Unknown batch action.')

    return _safe_redirect(request, 'mpesa_inbox')


@login_required
@require_POST
def mpesa_ignore(request, pk):
    msg = get_object_or_404(MpesaMessage, pk=pk, user=request.user)
    if msg.status != 'posted':
        msg.status = 'ignored' if msg.status != 'ignored' else 'pending'
        msg.save(update_fields=['status'])
    return _safe_redirect(request, 'mpesa_inbox')


@login_required
@require_POST
def mpesa_hide(request, pk):
    msg = get_object_or_404(MpesaMessage, pk=pk, user=request.user)
    if msg.status != 'posted':
        messages.error(request, 'Only posted M-Pesa messages can be hidden. Use Ignore for unposted messages.')
        return _safe_redirect(request, 'mpesa_inbox')
    msg.is_hidden = not msg.is_hidden
    msg.save(update_fields=['is_hidden'])
    messages.info(
        request,
        f'M-Pesa message {msg.mpesa_code or msg.id} {"hidden" if msg.is_hidden else "unhidden"}.',
    )
    return _safe_redirect(request, 'mpesa_inbox')


@login_required
@require_POST
def mpesa_delete(request, pk):
    msg = get_object_or_404(MpesaMessage, pk=pk, user=request.user)
    msg.delete()
    messages.info(request, 'M-Pesa message deleted.')
    return _safe_redirect(request, 'mpesa_inbox')


@login_required
def financial_health_view(request):
    from .health_report import compute_financial_health_report

    months = request.GET.get('months', '3')
    target_amount = request.GET.get('target_amount') or None
    target_date = request.GET.get('target_date') or None
    goal_id = request.GET.get('goal') or None

    report = compute_financial_health_report(
        request.user,
        months=months,
        target_amount=target_amount,
        target_date=target_date,
        goal_id=goal_id,
    )
    savings_accounts = Account.objects.filter(
        user=request.user, is_archived=False
    ).order_by('name')

    ctx = _base_context('health_report')
    ctx.update({
        'report': report,
        'selected_months': report['months'],
        'target_amount_input': int(round(report['target']['goal_amount'])),
        'target_date_input': report['target']['goal_date'].isoformat(),
        'today_iso': timezone.localdate().isoformat(),
        'savings_accounts': savings_accounts,
    })
    return render(request, 'budget/health_report.html', ctx)


@login_required
@require_POST
def financial_health_goal_save(request):
    from datetime import date as _date
    from decimal import Decimal, InvalidOperation
    from .models import SavingsGoal

    name = (request.POST.get('name') or '').strip()
    raw_amount = (request.POST.get('target_amount') or '').strip()
    raw_begin = (request.POST.get('begin_date') or '').strip()
    raw_date = (request.POST.get('target_date') or '').strip()
    raw_starting = (request.POST.get('starting_amount') or '0').strip()
    account_id = request.POST.get('account_id') or None

    if not name:
        messages.error(request, 'Please enter a name for the savings goal.')
        return redirect('financial_health')

    try:
        amount = Decimal(raw_amount)
        if amount <= 0:
            raise InvalidOperation()
    except (InvalidOperation, ValueError):
        messages.error(request, 'Target amount must be a positive number.')
        return redirect('financial_health')

    try:
        b_date = _date.fromisoformat(raw_begin) if raw_begin else timezone.localdate()
    except ValueError:
        b_date = timezone.localdate()

    try:
        t_date = _date.fromisoformat(raw_date)
    except ValueError:
        messages.error(request, 'Please provide a valid target date.')
        return redirect('financial_health')

    try:
        starting = max(Decimal('0'), Decimal(raw_starting or '0'))
    except (InvalidOperation, ValueError):
        starting = Decimal('0')

    account = None
    if account_id:
        account = Account.objects.filter(pk=account_id, user=request.user, is_archived=False).first()

    goal = SavingsGoal.objects.create(
        user=request.user,
        name=name,
        target_amount=amount,
        begin_date=b_date,
        target_date=t_date,
        account=account,
        starting_amount=starting,
    )
    messages.success(request, f'Saved savings goal "{goal.name}".')
    return redirect(f"{reverse('financial_health')}?goal={goal.id}")


@login_required
@require_POST
def financial_health_goal_delete(request, pk):
    from .models import SavingsGoal

    goal = get_object_or_404(SavingsGoal, pk=pk, user=request.user)
    goal_name = goal.name
    goal.delete()
    messages.info(request, f'Deleted savings goal "{goal_name}".')
    return redirect('financial_health')
