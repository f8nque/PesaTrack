import calendar
from datetime import date
from decimal import Decimal
from django.db import models, transaction
from django.db.models import Sum
from django.utils import timezone
from .excel import parse_xlsx
from .models import (
    Account, Budget, BudgetCategory, BudgetGroupCategory, Creditor, Debt,
    RevenueSource, SpentCategory, Transaction, total
)


def parse_month(month_str=None):
    """Parse 'YYYY-MM' into (year, month, normalized_str), defaulting to current month."""
    today = timezone.localdate()
    raw = month_str or today.strftime('%Y-%m')
    try:
        y, m = map(int, raw.split('-'))
        if not (1 <= m <= 12):
            raise ValueError
        return y, m, f"{y:04d}-{m:02d}"
    except (ValueError, AttributeError):
        return today.year, today.month, today.strftime('%Y-%m')


def resolve_default_account(user):
    """Return user's active default account, first active account, or create a Cash account."""
    qs = Account.objects.filter(user=user, is_archived=False).exclude(kind__in=('debtors', 'creditors'))
    acct = qs.filter(is_default=True).first()
    if not acct:
        acct = qs.first()
    if not acct:
        acct = Account.objects.create(user=user, name='Cash', kind='cash', is_default=True)
    return acct


def compute_budget_category_actual(period_tx_qs, budget_category):
    """Sum active expenses, linked debit adjustments, savings transfers (minus reversals), and linked fees for a BudgetCategory."""
    if not budget_category:
        return Decimal('0')
    spent_ids = budget_category.spent_categories.values_list('id', flat=True)
    amount_total = period_tx_qs.filter(
        (
            models.Q(kind='expense')
            & (
                models.Q(spent_category_id__in=spent_ids)
                | models.Q(budget_category_id=budget_category.id)
                | models.Q(budget_category__isnull=True, debt__budget_category_id=budget_category.id)
            )
        )
        | models.Q(kind='adjustment', adjustment_type='debit', budget_category_id=budget_category.id)
        | (
            models.Q(kind='transfer', is_savings_reversal=False)
            & (
                models.Q(spent_category__is_savings=True, spent_category_id__in=spent_ids)
                | models.Q(budget_category_id=budget_category.id)
            )
        )
    ).aggregate(t=Sum('amount'))['t'] or Decimal('0')
    reversal_total = period_tx_qs.filter(
        kind='transfer',
        is_savings_reversal=True,
    ).filter(
        models.Q(spent_category_id__in=spent_ids)
        | models.Q(budget_category_id=budget_category.id)
    ).aggregate(t=Sum('amount'))['t'] or Decimal('0')
    fee_total = period_tx_qs.filter(
        kind__in=('expense', 'transfer'),
        fee__gt=0,
        fee_budget_category_id=budget_category.id,
    ).aggregate(t=Sum('fee'))['t'] or Decimal('0')
    return amount_total - reversal_total + fee_total


def compute_period_budget_spend(period_tx_qs, include_debt=True):
    """Compute budgeted spend: expenses + linked debit adjustments + savings transfers - savings reversals + linked fees."""
    exp_qs = period_tx_qs.filter(kind='expense')
    if not include_debt:
        exp_qs = exp_qs.filter(debt__isnull=True)
    exp_amt = exp_qs.aggregate(t=Sum('amount'))['t'] or Decimal('0')
    adj_amt = (
        period_tx_qs.filter(kind='adjustment', adjustment_type='debit', budget_category__isnull=False)
        .aggregate(t=Sum('amount'))['t'] or Decimal('0')
    )
    savings_out_amt = (
        period_tx_qs.filter(kind='transfer', is_savings_reversal=False)
        .filter(models.Q(spent_category__is_savings=True) | models.Q(budget_category__isnull=False))
        .aggregate(t=Sum('amount'))['t'] or Decimal('0')
    )
    savings_rev_amt = (
        period_tx_qs.filter(kind='transfer', is_savings_reversal=True)
        .filter(models.Q(spent_category__isnull=False) | models.Q(budget_category__isnull=False))
        .aggregate(t=Sum('amount'))['t'] or Decimal('0')
    )
    fee_amt = (
        period_tx_qs.filter(kind__in=('expense', 'transfer'), fee__gt=0, fee_budget_category__isnull=False)
        .aggregate(t=Sum('fee'))['t'] or Decimal('0')
    )
    return exp_amt + adj_amt + savings_out_amt - savings_rev_amt + fee_amt


def compute_summary(user, month_str=None):
    """Compute monthly financial state: income -> budget -> actual -> remaining."""
    today = timezone.localdate()
    y, m, month = parse_month(month_str)

    f = lambda qs: float(qs.aggregate(t=Sum('amount'))['t'] or 0)
    tx_qs = Transaction.objects.filter(user=user, is_active=True)
    inm = tx_qs.filter(transaction_date__year=y, transaction_date__month=m)
    exp = inm.filter(kind='expense')
    income = f(inm.filter(kind='income'))
    spent = float(compute_period_budget_spend(inm, include_debt=False))
    debt_paid = f(exp.filter(debt__isnull=False))

    if y == today.year and m == today.month:
        active_budget = (
            Budget.objects.filter(user=user, start_date__lte=today, end_date__gte=today)
            .order_by('-start_date', '-id')
            .first()
        )
    else:
        month_start = date(y, m, 1)
        month_end = date(y, m, calendar.monthrange(y, m)[1])
        active_budget = (
            Budget.objects.filter(user=user, start_date__lte=month_end, end_date__gte=month_start)
            .order_by('-start_date', '-id')
            .first()
        )

    budget_items = []
    allocated_amount = 0.0
    total_planned = 0.0

    if active_budget:
        allocated_amount = float(active_budget.allocated_amount)
        budget_txs = tx_qs.filter(
            transaction_date__gte=active_budget.start_date,
            transaction_date__lte=active_budget.end_date,
        )
        items = active_budget.items.select_related('budget_category__grouping').order_by(
            'budget_category__grouping__priority', 'budget_category__name'
        )
        for item in items:
            actual = float(compute_budget_category_actual(budget_txs, item.budget_category))
            planned = float(item.amount)
            budget_items.append({
                'id': item.id,
                'category_id': item.budget_category_id,
                'name': item.budget_category.name,
                'grouping': item.budget_category.grouping.name,
                'grouping_priority': item.budget_category.grouping.priority,
                'category_type': item.budget_category.category_type,
                'planned': planned,
                'actual': actual,
                'remaining': planned - actual,
                'pct': min(100, round((actual / planned) * 100)) if planned else 0,
                'is_over': actual > planned,
                'reason': item.reason,
            })
        total_planned = sum(b['planned'] for b in budget_items)

    fees = float(inm.exclude(fee=0).aggregate(t=Sum('fee'))['t'] or 0)
    left = income - spent - debt_paid
    today_qs = tx_qs.filter(transaction_date=today)
    today_exp_amt = f(today_qs.filter(kind='expense'))
    today_savings_out = f(
        today_qs.filter(kind='transfer', is_savings_reversal=False).filter(
            models.Q(spent_category__is_savings=True) | models.Q(budget_category__isnull=False)
        )
    )
    today_savings_rev = f(
        today_qs.filter(kind='transfer', is_savings_reversal=True).filter(
            models.Q(spent_category__isnull=False) | models.Q(budget_category__isnull=False)
        )
    )
    today_fee_amt = float(
        today_qs.filter(kind__in=('expense', 'transfer'), fee__gt=0)
        .aggregate(t=Sum('fee'))['t'] or 0
    )

    active_accounts = Account.objects.filter(user=user, is_archived=False).exclude(kind__in=('debtors', 'creditors'))
    liquid_balance = float(sum(a.balance for a in active_accounts.filter(is_pot=False)))
    total_balance = float(sum(a.balance for a in active_accounts))
    pots_balance = float(sum(a.balance for a in active_accounts.filter(is_pot=True)))

    return {
        'month': month,
        'income': income,
        'spent': spent,
        'debt_paid': debt_paid,
        'fees': fees,
        'left': left,
        'allocated_budget': allocated_amount,
        'planned': total_planned,
        'unallocated': allocated_amount - total_planned,
        'savings_rate': round(left / income * 100, 1) if income else 0,
        'today_spent': today_exp_amt + today_savings_out - today_savings_rev + today_fee_amt,
        'budget': budget_items,
        'budget_id': active_budget.id if active_budget else None,
        'budget_name': active_budget.name if active_budget else None,
        'budget_start': active_budget.start_date if active_budget else None,
        'budget_end': active_budget.end_date if active_budget else None,
        'total_balance': total_balance,
        'liquid_balance': liquid_balance,
        'pots_balance': pots_balance,
        'debt_balance': float(sum(d.balance for d in Debt.objects.filter(user=user))),
    }


def reconcile_account_balance(user, account, actual_balance, reconcile_date=None, notes='', budget_category=None):
    """Create a reconciliation adjustment transaction (silent unless linked to a budget_category)."""
    actual = Decimal(str(actual_balance))
    current = account.balance
    diff = actual - current
    reconcile_date = reconcile_date or timezone.localdate()

    if diff == 0:
        return None, Decimal('0'), current

    adj_type = 'credit' if diff > 0 else 'debit'
    amt = abs(diff)
    desc = notes or f"Balance Adjustment ({'+' if diff > 0 else '-'}{amt} reconciled to {actual})"
    linked_bcat = budget_category if adj_type == 'debit' else None

    tx = Transaction.objects.create(
        user=user,
        account=account,
        kind='adjustment',
        adjustment_type=adj_type,
        budget_category=linked_bcat,
        amount=amt,
        transaction_date=reconcile_date,
        description=desc,
        is_active=True,
    )
    account.refresh_from_db()
    return tx, diff, account.balance


def compute_account_insights(account, month_str=None, timeframe='month'):
    """Compute inflow, outflow, net flow, daily average, top categories, pots, and recent txs for an account."""
    today = timezone.localdate()
    y, m, month = parse_month(month_str)

    tx_out = account.transactions.filter(is_active=True)
    tx_in = account.incoming.filter(is_active=True, kind='transfer')

    if timeframe == 'month':
        tx_out_period = tx_out.filter(transaction_date__year=y, transaction_date__month=m)
        tx_in_period = tx_in.filter(transaction_date__year=y, transaction_date__month=m)
    else:
        tx_out_period = tx_out
        tx_in_period = tx_in

    f = lambda qs, field='amount': float(qs.aggregate(t=Sum(field))['t'] or 0)

    income_amt = f(tx_out_period.filter(kind='income'))
    transfers_in_amt = f(tx_in_period)
    adj_credit_amt = f(tx_out_period.filter(kind='adjustment', adjustment_type='credit'))
    total_inflow = income_amt + transfers_in_amt + adj_credit_amt

    expenses_amt = f(tx_out_period.filter(kind='expense'))
    transfers_out_amt = f(tx_out_period.filter(kind='transfer'))
    fees_amt = f(tx_out_period.exclude(fee=0), 'fee')
    adj_debit_amt = f(tx_out_period.filter(kind='adjustment', adjustment_type='debit'))
    total_outflow = expenses_amt + transfers_out_amt + fees_amt + adj_debit_amt

    net_flow = total_inflow - total_outflow

    if timeframe == 'month':
        days_count = max(today.day, 1) if (y == today.year and m == today.month) else calendar.monthrange(y, m)[1]
    else:
        first_tx = tx_out.order_by('transaction_date').first()
        days_count = max((today - first_tx.transaction_date).days, 1) if first_tx else 1

    avg_daily_spend = round((expenses_amt + fees_amt) / days_count, 2)

    cat_expenses = (
        tx_out_period.filter(kind='expense', spent_category__isnull=False)
        .values('spent_category__id', 'spent_category__name', 'spent_category__budget_category__name')
        .annotate(total_spent=Sum('amount'))
        .order_by('-total_spent')[:8]
    )
    total_cat_spent = expenses_amt or 1.0
    top_categories = []
    for c in cat_expenses:
        amt = float(c['total_spent'] or 0)
        pct = round((amt / total_cat_spent) * 100, 1)
        top_categories.append({
            'category_id': c['spent_category__id'],
            'name': c['spent_category__name'],
            'budget_category': c['spent_category__budget_category__name'],
            'total_spent': amt,
            'percentage': pct,
        })

    recent_qs = Transaction.objects.filter(
        models.Q(account=account) | models.Q(to_account=account),
        is_active=True
    ).select_related('account', 'to_account', 'spent_category', 'revenue_source').order_by('-transaction_date', '-id')[:15]

    rev_sources = (
        tx_out_period.filter(kind='income')
        .values('revenue_source__id', 'revenue_source__name', 'revenue_source__source_type')
        .annotate(total_received=Sum('amount'))
        .order_by('-total_received')[:8]
    )
    total_income_for_pct = income_amt or 1.0
    top_revenue_sources = []
    for r in rev_sources:
        amt = float(r['total_received'] or 0)
        if amt <= 0:
            continue
        top_revenue_sources.append({
            'source_id': r['revenue_source__id'],
            'name': r['revenue_source__name'] or 'General Income',
            'source_type': r['revenue_source__source_type'] or 'other',
            'total_received': amt,
            'percentage': round((amt / total_income_for_pct) * 100, 1),
        })

    pots = [
        {
            'id': pot.id,
            'name': pot.name,
            'kind': pot.kind,
            'balance': float(pot.balance),
            'is_pot': pot.is_pot,
        }
        for pot in account.sub_accounts.filter(is_archived=False)
    ]

    flow_total = (total_inflow + total_outflow) or 1.0
    return {
        'timeframe': timeframe,
        'month': month,
        'inflow': {
            'income': income_amt,
            'transfers_in': transfers_in_amt,
            'adjustments_credit': adj_credit_amt,
            'total': total_inflow,
            'pct': round((total_inflow / flow_total) * 100, 1),
        },
        'outflow': {
            'expenses': expenses_amt,
            'transfers_out': transfers_out_amt,
            'fees': fees_amt,
            'adjustments_debit': adj_debit_amt,
            'total': total_outflow,
            'pct': round((total_outflow / flow_total) * 100, 1),
        },
        'net_flow': net_flow,
        'average_daily_spend': avg_daily_spend,
        'top_categories': top_categories,
        'top_revenue_sources': top_revenue_sources,
        'recent_qs': recent_qs,
        'pots': pots,
    }


def resolve_or_register_party_account(user, kind, account_id=None, party_name='', account_number=''):
    """Find an existing debtor/creditor account (by id or case-insensitive name) or register a new one."""
    clean_name = (party_name or '').strip()
    clean_num = (account_number or '').strip()

    if clean_name:
        existing = Account.objects.filter(
            user=user, kind=kind, name__iexact=clean_name
        ).first()
        if existing:
            if existing.is_archived:
                existing.is_archived = False
                existing.save(update_fields=['is_archived'])
            return existing, False
        created = Account.objects.create(
            user=user,
            name=clean_name,
            kind=kind,
            account_number=clean_num,
        )
        return created, True

    if account_id:
        existing = Account.objects.filter(user=user, pk=account_id).first()
        if existing:
            return existing, False

    return None, False


def resolve_or_register_debtor_account(user, account_id=None, debtor_name='', account_number=''):
    """Find an existing debtor account (by id or case-insensitive name) or register a new one."""
    return resolve_or_register_party_account(
        user, 'debtors', account_id=account_id, party_name=debtor_name, account_number=account_number
    )


def resolve_or_register_creditor_account(user, account_id=None, creditor_name='', account_number=''):
    """Find an existing creditor account (by id or case-insensitive name) or register a new one."""
    return resolve_or_register_party_account(
        user, 'creditors', account_id=account_id, party_name=creditor_name, account_number=account_number
    )


def _compute_party_monthly_analysis(
    user,
    account_kind,
    record_model,
    tx_fk_name,
    in_key,
    out_key,
    total_in_key,
    total_out_key,
    year=None,
):
    """Build a Party vs Months (Jan-Dec) matrix of principal registered and payments settled for a given year."""
    today = timezone.localdate()
    try:
        selected_year = int(year) if year is not None and str(year).strip() else today.year
        if not (1900 <= selected_year <= 2100):
            selected_year = today.year
    except (ValueError, TypeError):
        selected_year = today.year

    tx_filter = {f'{tx_fk_name}__isnull': False}
    rec_years = {d.year for d in record_model.objects.filter(user=user).dates('registration_date', 'year')}
    pay_years = {
        d.year for d in Transaction.objects.filter(
            user=user, is_active=True, **tx_filter
        ).dates('transaction_date', 'year')
    }
    available_years = sorted(rec_years | pay_years | {today.year, selected_year}, reverse=True)

    months_meta = [
        {'num': m, 'short': calendar.month_abbr[m], 'full': calendar.month_name[m]}
        for m in range(1, 13)
    ]

    party_accounts = list(
        Account.objects.filter(user=user, kind=account_kind, is_archived=False).order_by('name')
    )
    records = list(
        record_model.objects.filter(user=user).select_related('account').order_by('name', 'id')
    )
    txs = list(
        Transaction.objects.filter(
            user=user, is_active=True, **tx_filter
        ).select_related(f'{tx_fk_name}__account')
    )

    rows_map = {}

    def _ensure_row(key, label, acct_id=None):
        if key not in rows_map:
            rows_map[key] = {
                'key': key,
                'label': label,
                'account_id': acct_id,
                'months': {m: {in_key: Decimal('0'), out_key: Decimal('0')} for m in range(1, 13)},
                'total_in': Decimal('0'),
                'total_out': Decimal('0'),
            }
        return rows_map[key]

    for acct in party_accounts:
        _ensure_row(('acct', acct.id), acct.name, acct.id)

    record_row_key = {}
    for rec in records:
        if rec.account_id:
            key = ('acct', rec.account_id)
            label = rec.account.name
            acct_id = rec.account_id
        else:
            key = ('legacy', rec.name.strip().lower() or f'rec-{rec.id}')
            label = rec.name
            acct_id = None
        row = _ensure_row(key, label, acct_id)
        record_row_key[rec.id] = key
        row['total_in'] += rec.principal
        if rec.registration_date and rec.registration_date.year == selected_year:
            row['months'][rec.registration_date.month][in_key] += rec.principal

    tx_fk_id_attr = f'{tx_fk_name}_id'
    for tx in txs:
        key = record_row_key.get(getattr(tx, tx_fk_id_attr))
        if not key:
            continue
        row = rows_map[key]
        row['total_out'] += tx.amount
        if tx.transaction_date and tx.transaction_date.year == selected_year:
            row['months'][tx.transaction_date.month][out_key] += tx.amount

    monthly_totals = [{'month': m, in_key: Decimal('0'), out_key: Decimal('0')} for m in range(1, 13)]
    rows = []
    grand_year_in = Decimal('0')
    grand_year_out = Decimal('0')
    grand_balance = Decimal('0')

    for entry in sorted(rows_map.values(), key=lambda r: r['label'].lower()):
        month_cells = []
        year_in = Decimal('0')
        year_out = Decimal('0')
        for idx in range(12):
            m = idx + 1
            in_amt = entry['months'][m][in_key]
            out_amt = entry['months'][m][out_key]
            year_in += in_amt
            year_out += out_amt
            monthly_totals[idx][in_key] += in_amt
            monthly_totals[idx][out_key] += out_amt
            month_cells.append({
                'month': m,
                in_key: float(in_amt),
                out_key: float(out_amt),
            })

        bal = entry['total_in'] - entry['total_out']
        grand_year_in += year_in
        grand_year_out += year_out
        grand_balance += bal

        rows.append({
            'label': entry['label'],
            'account_id': entry['account_id'],
            'months': month_cells,
            f'year_{in_key}': float(year_in),
            f'year_{out_key}': float(year_out),
            total_in_key: float(entry['total_in']),
            total_out_key: float(entry['total_out']),
            'balance': float(bal),
        })

    return {
        'selected_year': selected_year,
        'available_years': available_years,
        'months': months_meta,
        'rows': rows,
        'monthly_totals': [
            {
                'month': mt['month'],
                in_key: float(mt[in_key]),
                out_key: float(mt[out_key]),
            }
            for mt in monthly_totals
        ],
        f'grand_year_{in_key}': float(grand_year_in),
        f'grand_year_{out_key}': float(grand_year_out),
        'grand_net_change': float(grand_year_in - grand_year_out),
        'grand_balance': float(grand_balance),
    }


def compute_debt_analysis(user, year=None):
    """Build a Debtors vs Months (Jan-Dec) matrix of loans taken and repayments for a given year."""
    return _compute_party_monthly_analysis(
        user,
        account_kind='debtors',
        record_model=Debt,
        tx_fk_name='debt',
        in_key='taken',
        out_key='paid',
        total_in_key='total_borrowed',
        total_out_key='total_paid',
        year=year,
    )


def compute_creditor_analysis(user, year=None):
    """Build a Creditors vs Months (Jan-Dec) matrix of money given and payments received for a given year."""
    return _compute_party_monthly_analysis(
        user,
        account_kind='creditors',
        record_model=Creditor,
        tx_fk_name='creditor',
        in_key='given',
        out_key='received',
        total_in_key='total_given',
        total_out_key='total_received',
        year=year,
    )


def resolve_or_create_revenue_source(
    user,
    source_id=None,
    source_name='',
    source_type='other',
    payer_name='',
    default_account=None,
):
    """Find an existing RevenueSource (by id or case-insensitive name) or create a new one."""
    valid_types = {code for code, _ in RevenueSource.SOURCE_TYPES}
    clean_type = source_type if source_type in valid_types else 'other'
    clean_name = (source_name or '').strip()
    clean_payer = (payer_name or '').strip()

    if source_id:
        existing = RevenueSource.objects.filter(user=user, pk=source_id).first()
        if existing:
            return existing, False

    if clean_name:
        existing = RevenueSource.objects.filter(user=user, name__iexact=clean_name).first()
        if existing:
            if not existing.is_active:
                existing.is_active = True
                existing.save(update_fields=['is_active', 'updated_at'])
            return existing, False
        created = RevenueSource.objects.create(
            user=user,
            name=clean_name[:100],
            source_type=clean_type,
            payer_name=clean_payer[:120],
            default_account=default_account,
            is_active=True,
        )
        return created, True

    return None, False


def compute_revenue_analysis(user, year=None):
    """Build a Revenue Source vs Months (Jan-Dec) matrix of inflow received for a given year."""
    today = timezone.localdate()
    try:
        selected_year = int(year) if year is not None and str(year).strip() else today.year
        if not (1900 <= selected_year <= 2100):
            selected_year = today.year
    except (ValueError, TypeError):
        selected_year = today.year

    income_qs = Transaction.objects.filter(user=user, is_active=True, kind='income')
    tx_years = {d.year for d in income_qs.dates('transaction_date', 'year')}
    available_years = sorted(tx_years | {today.year, selected_year}, reverse=True)

    months_meta = [
        {'num': m, 'short': calendar.month_abbr[m], 'full': calendar.month_name[m]}
        for m in range(1, 13)
    ]

    sources = list(RevenueSource.objects.filter(user=user).order_by('-is_active', 'name', 'id'))
    rows_map = {}

    def _ensure_row(key, label, source_id=None, source_type='other', payer_name='', is_active=True):
        if key not in rows_map:
            rows_map[key] = {
                'key': key,
                'label': label,
                'source_id': source_id,
                'source_type': source_type,
                'payer_name': payer_name,
                'is_active': is_active,
                'months': {m: Decimal('0') for m in range(1, 13)},
                'all_time_total': Decimal('0'),
            }
        return rows_map[key]

    for src in sources:
        if src.is_active:
            _ensure_row(
                ('src', src.id),
                src.name,
                source_id=src.id,
                source_type=src.source_type,
                payer_name=src.payer_name,
                is_active=src.is_active,
            )

    for tx in income_qs.select_related('revenue_source'):
        if tx.revenue_source_id:
            src = tx.revenue_source
            key = ('src', src.id)
            row = _ensure_row(
                key,
                src.name,
                source_id=src.id,
                source_type=src.source_type,
                payer_name=src.payer_name,
                is_active=src.is_active,
            )
        else:
            row = _ensure_row(
                ('general', 0),
                'General / Unspecified Income',
                source_id=None,
                source_type='other',
                payer_name='',
                is_active=True,
            )
        amt = Decimal(tx.amount or 0)
        row['all_time_total'] += amt
        if tx.transaction_date and tx.transaction_date.year == selected_year:
            row['months'][tx.transaction_date.month] += amt

    monthly_totals = [{'month': m, 'amount': Decimal('0')} for m in range(1, 13)]
    rows = []
    grand_year_total = Decimal('0')
    grand_all_time_total = Decimal('0')

    for entry in sorted(rows_map.values(), key=lambda r: (r['source_id'] is None, r['label'].lower())):
        month_cells = []
        year_total = Decimal('0')
        for idx in range(12):
            m = idx + 1
            amt = entry['months'][m]
            year_total += amt
            monthly_totals[idx]['amount'] += amt
            month_cells.append({'month': m, 'amount': float(amt)})

        grand_year_total += year_total
        grand_all_time_total += entry['all_time_total']
        rows.append({
            'label': entry['label'],
            'source_id': entry['source_id'],
            'source_type': entry['source_type'],
            'payer_name': entry['payer_name'],
            'is_active': entry['is_active'],
            'months': month_cells,
            'year_total': float(year_total),
            'all_time_total': float(entry['all_time_total']),
        })

    return {
        'selected_year': selected_year,
        'available_years': available_years,
        'months': months_meta,
        'rows': rows,
        'monthly_totals': [
            {'month': mt['month'], 'amount': float(mt['amount'])}
            for mt in monthly_totals
        ],
        'grand_year_total': float(grand_year_total),
        'grand_all_time_total': float(grand_all_time_total),
    }


CATEGORY_TEMPLATE_HEADERS = [
    'Budget Grouping',
    'Grouping Priority (1-10)',
    'Budget Category',
    'Category Type (needs/wants/savings)',
    'Budget Active (YES/NO)',
    'Spent Category',
    'As Savings (YES/NO)',
    'Spent Active (YES/NO)',
]

_HEADER_ALIASES = {
    'budget grouping': 'grouping',
    'grouping': 'grouping',
    'grouping name': 'grouping',
    'budget grouping category': 'grouping',
    'grouping priority (1-10)': 'priority',
    'grouping priority': 'priority',
    'priority': 'priority',
    'priority (1-10)': 'priority',
    'budget category': 'budget_category',
    'category type (needs/wants/savings)': 'category_type',
    'category type': 'category_type',
    'type': 'category_type',
    'budget active (yes/no)': 'budget_active',
    'budget active': 'budget_active',
    'spent category': 'spent_category',
    'as savings (yes/no)': 'is_savings',
    'as savings': 'is_savings',
    'spent active (yes/no)': 'spent_active',
    'spent active': 'spent_active',
}

_TRUE_VALS = {'yes', 'y', 'true', '1', 'active'}
_FALSE_VALS = {'no', 'n', 'false', '0', 'inactive'}


def _parse_bool_cell(raw, default, field_label, row_num, errors):
    val = str(raw or '').strip().lower()
    if not val:
        return default, False
    if val in _TRUE_VALS:
        return True, True
    if val in _FALSE_VALS:
        return False, True
    errors.append(f'Row {row_num}: "{raw}" is not a valid {field_label} value (use YES or NO).')
    return default, False


def build_categories_template_sheets(user):
    """Build workbook sheets [(sheet_name, rows), ...] for the category Excel template."""
    data_rows = [list(CATEGORY_TEMPLATE_HEADERS)]

    groups = (
        BudgetGroupCategory.objects.filter(user=user)
        .prefetch_related('budget_categories__spent_categories')
        .order_by('priority', 'name')
    )
    for grp in groups:
        bcats = list(grp.budget_categories.all().order_by('name'))
        if not bcats:
            data_rows.append([grp.name, grp.priority, '', '', '', '', '', ''])
            continue
        for bcat in bcats:
            bcat_active = 'YES' if bcat.is_active else 'NO'
            scats = list(bcat.spent_categories.all().order_by('name'))
            if not scats:
                data_rows.append([
                    grp.name, grp.priority, bcat.name, bcat.category_type, bcat_active, '', '', ''
                ])
                continue
            for scat in scats:
                data_rows.append([
                    grp.name,
                    grp.priority,
                    bcat.name,
                    bcat.category_type,
                    bcat_active,
                    scat.name,
                    'YES' if scat.is_savings else 'NO',
                    'YES' if scat.is_active else 'NO',
                ])

    unassigned = SpentCategory.objects.filter(user=user, budget_category__isnull=True).order_by('name')
    for scat in unassigned:
        data_rows.append([
            '', '', '', '', '',
            scat.name,
            'YES' if scat.is_savings else 'NO',
            'YES' if scat.is_active else 'NO',
        ])

    guide_rows = [
        ['Column', 'Required', 'Allowed Values / Format', 'Example'],
        ['Budget Grouping', 'Yes (for Budget Categories)', 'Text up to 80 chars (Level 1 grouping)', 'UPKEEP'],
        ['Grouping Priority (1-10)', 'No (defaults to 1)', 'Integer from 1 (highest) to 10 (lowest)', 1],
        ['Budget Category', 'No (optional if only adding groupings)', 'Text up to 80 chars (Level 2 category)', 'Shopping'],
        ['Category Type (needs/wants/savings)', 'No (defaults to wants)', 'needs, wants, or savings', 'needs'],
        ['Budget Active (YES/NO)', 'No (defaults to YES)', 'YES or NO', 'YES'],
        ['Spent Category', 'No (optional)', 'Text up to 80 chars (Level 3 spent item)', 'Supermarket'],
        ['As Savings (YES/NO)', 'No (defaults to NO)', 'YES or NO', 'NO'],
        ['Spent Active (YES/NO)', 'No (defaults to YES)', 'YES or NO', 'YES'],
        [],
        ['Sample Rows (copy format into the Categories sheet):'],
        list(CATEGORY_TEMPLATE_HEADERS),
        ['UPKEEP', 1, 'Shopping', 'needs', 'YES', 'Supermarket', 'NO', 'YES'],
        ['UPKEEP', 1, 'Shopping', 'needs', 'YES', 'Meat', 'NO', 'YES'],
        ['HOUSING', 2, 'Rent & Utilities', 'needs', 'YES', 'Electricity', 'NO', 'YES'],
        ['SAVINGS', 3, 'Emergency Fund', 'savings', 'YES', 'MMF Deposit', 'YES', 'YES'],
    ]

    return [
        ('Categories', data_rows),
        ('Guide', guide_rows),
    ]


def import_categories_from_xlsx(user, file_obj):
    """Parse and atomically import 3-tier categories from an uploaded .xlsx file."""
    sheets = parse_xlsx(file_obj)
    target_rows = None
    for name, rows in sheets:
        if name.strip().lower() == 'categories':
            target_rows = rows
            break
    if target_rows is None:
        target_rows = sheets[0][1]

    if not target_rows:
        return None, ['The uploaded worksheet is empty. Download the template and add your categories.']

    header_row = [str(c).strip() for c in target_rows[0]]
    col_map = {}
    for idx, h in enumerate(header_row):
        canonical = _HEADER_ALIASES.get(h.lower())
        if canonical and canonical not in col_map:
            col_map[canonical] = idx

    if not any(k in col_map for k in ('grouping', 'budget_category', 'spent_category')):
        return None, [
            'Unrecognized header row. Please use the downloaded Excel template columns '
            '(Budget Grouping, Grouping Priority (1-10), Budget Category, Category Type, Budget Active, '
            'Spent Category, As Savings, Spent Active).'
        ]

    def cell(row, key):
        idx = col_map.get(key)
        if idx is None or idx >= len(row):
            return ''
        return str(row[idx] or '').strip()

    errors = []
    parsed_entries = []
    known_bcat_names = set(
        b.lower() for b in BudgetCategory.objects.filter(user=user).values_list('name', flat=True)
    )

    for row_num, row in enumerate(target_rows[1:], start=2):
        if not any(str(c).strip() for c in row):
            continue

        grp_name = cell(row, 'grouping')
        priority_raw = cell(row, 'priority')
        bcat_name = cell(row, 'budget_category')
        cat_type_raw = cell(row, 'category_type')
        bcat_active_raw = cell(row, 'budget_active')
        scat_name = cell(row, 'spent_category')
        is_savings_raw = cell(row, 'is_savings')
        spent_active_raw = cell(row, 'spent_active')

        if not grp_name and not bcat_name and not scat_name:
            continue

        for label, val in (
            ('Budget Grouping', grp_name),
            ('Budget Category', bcat_name),
            ('Spent Category', scat_name),
        ):
            if len(val) > 80:
                errors.append(f'Row {row_num}: {label} "{val[:20]}..." exceeds 80 characters.')

        priority = 1
        priority_provided = False
        if priority_raw:
            try:
                p_num = int(float(priority_raw))
                if not (1 <= p_num <= 10) or float(priority_raw) != p_num:
                    raise ValueError
                priority = p_num
                priority_provided = True
            except ValueError:
                errors.append(f'Row {row_num}: Grouping Priority "{priority_raw}" must be an integer between 1 and 10.')

        cat_type = 'wants'
        cat_type_provided = False
        if cat_type_raw:
            normalized_type = cat_type_raw.lower()
            if normalized_type not in ('needs', 'wants', 'savings'):
                errors.append(
                    f'Row {row_num}: Category Type "{cat_type_raw}" must be needs, wants, or savings.'
                )
            else:
                cat_type = normalized_type
                cat_type_provided = True

        bcat_active, bcat_active_provided = _parse_bool_cell(
            bcat_active_raw, True, 'Budget Active', row_num, errors
        )
        is_savings, is_savings_provided = _parse_bool_cell(
            is_savings_raw, False, 'As Savings', row_num, errors
        )
        spent_active, spent_active_provided = _parse_bool_cell(
            spent_active_raw, True, 'Spent Active', row_num, errors
        )

        if bcat_name:
            if grp_name:
                known_bcat_names.add(bcat_name.lower())
            elif bcat_name.lower() not in known_bcat_names:
                errors.append(
                    f'Row {row_num}: Budget Grouping is required for new Budget Category "{bcat_name}".'
                )

        parsed_entries.append({
            'row_num': row_num,
            'grp_name': grp_name,
            'priority': priority,
            'priority_provided': priority_provided,
            'bcat_name': bcat_name,
            'cat_type': cat_type,
            'cat_type_provided': cat_type_provided,
            'bcat_active': bcat_active,
            'bcat_active_provided': bcat_active_provided,
            'scat_name': scat_name,
            'is_savings': is_savings,
            'is_savings_provided': is_savings_provided,
            'spent_active': spent_active,
            'spent_active_provided': spent_active_provided,
        })

    if not parsed_entries and not errors:
        return None, ['No category rows found in the uploaded file. Fill in at least one row below the header.']

    if errors:
        return None, errors

    stats = {
        'rows_processed': len(parsed_entries),
        'groups_created': 0,
        'groups_updated': 0,
        'budget_created': 0,
        'budget_updated': 0,
        'spent_created': 0,
        'spent_updated': 0,
    }

    with transaction.atomic():
        groups_by_key = {
            g.name.lower(): g for g in BudgetGroupCategory.objects.filter(user=user)
        }
        bcats_by_key = {
            (b.grouping_id, b.name.lower()): b for b in BudgetCategory.objects.filter(user=user)
        }
        bcats_by_name = {}
        for b in bcats_by_key.values():
            bcats_by_name.setdefault(b.name.lower(), b)
        scats_by_key = {
            s.name.lower(): s for s in SpentCategory.objects.filter(user=user)
        }

        updated_group_ids = set()
        updated_bcat_ids = set()
        updated_scat_ids = set()

        for entry in parsed_entries:
            grp = None
            if entry['grp_name']:
                g_key = entry['grp_name'].lower()
                grp = groups_by_key.get(g_key)
                if grp is None:
                    grp = BudgetGroupCategory.objects.create(
                        user=user,
                        name=entry['grp_name'],
                        priority=entry['priority'],
                    )
                    groups_by_key[g_key] = grp
                    stats['groups_created'] += 1
                elif entry['priority_provided'] and grp.priority != entry['priority']:
                    grp.priority = entry['priority']
                    grp.save(update_fields=['priority', 'updated_at'])
                    if grp.id not in updated_group_ids:
                        updated_group_ids.add(grp.id)
                        stats['groups_updated'] += 1

            bcat = None
            if entry['bcat_name']:
                b_name_key = entry['bcat_name'].lower()
                if grp is not None:
                    bcat = bcats_by_key.get((grp.id, b_name_key))
                else:
                    bcat = bcats_by_name.get(b_name_key)

                if bcat is None:
                    bcat = BudgetCategory.objects.create(
                        user=user,
                        grouping=grp,
                        name=entry['bcat_name'],
                        category_type=entry['cat_type'],
                        is_active=entry['bcat_active'],
                    )
                    bcats_by_key[(grp.id, b_name_key)] = bcat
                    bcats_by_name.setdefault(b_name_key, bcat)
                    stats['budget_created'] += 1
                else:
                    changed_fields = []
                    if entry['cat_type_provided'] and bcat.category_type != entry['cat_type']:
                        bcat.category_type = entry['cat_type']
                        changed_fields.append('category_type')
                    if entry['bcat_active_provided'] and bcat.is_active != entry['bcat_active']:
                        bcat.is_active = entry['bcat_active']
                        changed_fields.append('is_active')
                    if changed_fields:
                        changed_fields.append('updated_at')
                        bcat.save(update_fields=changed_fields)
                        if bcat.id not in updated_bcat_ids:
                            updated_bcat_ids.add(bcat.id)
                            stats['budget_updated'] += 1

            if entry['scat_name']:
                s_key = entry['scat_name'].lower()
                scat = scats_by_key.get(s_key)
                if scat is None:
                    scat = SpentCategory.objects.create(
                        user=user,
                        budget_category=bcat,
                        name=entry['scat_name'],
                        is_savings=entry['is_savings'],
                        is_active=entry['spent_active'],
                    )
                    scats_by_key[s_key] = scat
                    stats['spent_created'] += 1
                else:
                    changed_fields = []
                    if bcat is not None and scat.budget_category_id != bcat.id:
                        scat.budget_category = bcat
                        changed_fields.append('budget_category')
                    if entry['is_savings_provided'] and scat.is_savings != entry['is_savings']:
                        scat.is_savings = entry['is_savings']
                        changed_fields.append('is_savings')
                    if entry['spent_active_provided'] and scat.is_active != entry['spent_active']:
                        scat.is_active = entry['spent_active']
                        changed_fields.append('is_active')
                    if changed_fields:
                        changed_fields.append('updated_at')
                        scat.save(update_fields=changed_fields)
                        if scat.id not in updated_scat_ids:
                            updated_scat_ids.add(scat.id)
                            stats['spent_updated'] += 1

    return stats, []
