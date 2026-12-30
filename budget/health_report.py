import math
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from .models import (
    Account,
    Budget,
    Creditor,
    Debt,
    MpesaMessage,
    SavingsGoal,
    Transaction,
)
from .services import compute_budget_category_actual


def _shift_month_start(d, delta_months):
    """Return the first day of the month shifted by delta_months from date d."""
    y = d.year + (d.month - 1 + delta_months) // 12
    m = (d.month - 1 + delta_months) % 12 + 1
    return date(y, m, 1)


def _to_float(val):
    if val is None:
        return 0.0
    if isinstance(val, Decimal):
        return float(val)
    return float(val)


def _sum_amount(qs, field='amount'):
    return _to_float(qs.aggregate(t=Sum(field))['t'] or 0)


def compute_financial_health_report(
    user,
    months=3,
    target_amount=None,
    target_date=None,
    goal_id=None,
    reference_date=None,
):
    """
    Compute a comprehensive Financial Health, Behaviour, Trajectory ("Doom"),
    and Savings Target Gap report for the given user.
    """
    today = reference_date or timezone.localdate()
    currency = getattr(settings, 'CURRENCY', 'KES')

    try:
        months = int(months)
    except (TypeError, ValueError):
        months = 3
    if months not in (3, 6, 12):
        months = 3

    window_start = _shift_month_start(today, -(months - 1))
    window_days = max(1, (today - window_start).days + 1)
    effective_months = max(1.0, window_days / 30.4375)

    # ------------------------------------------------------------------
    # 1. Account Balances & Net Worth Snapshot
    # ------------------------------------------------------------------
    active_accounts = list(Account.objects.filter(user=user, is_archived=False))
    liquid_kinds = {'bank', 'mpesa', 'cash'}
    savings_kinds = {'sacco', 'mmf', 'investment'}

    liquid_balance = 0.0
    savings_balance = 0.0
    total_min_balance = 0.0

    for acc in active_accounts:
        bal = _to_float(acc.balance)
        if acc.is_pot or acc.kind in savings_kinds:
            savings_balance += bal
        elif acc.kind in liquid_kinds:
            liquid_balance += bal
            total_min_balance += _to_float(acc.minimum_balance)

    active_debts = [d for d in Debt.objects.filter(user=user) if _to_float(d.balance) > 0]
    total_debt = sum(_to_float(d.balance) for d in active_debts)

    active_creditors = [c for c in Creditor.objects.filter(user=user) if _to_float(c.balance) > 0]
    total_receivables = sum(_to_float(c.balance) for c in active_creditors)

    net_worth = liquid_balance + savings_balance + total_receivables - total_debt

    # ------------------------------------------------------------------
    # 2. Cashflow in Lookback Window
    # ------------------------------------------------------------------
    window_tx = Transaction.objects.filter(
        user=user,
        is_active=True,
        transaction_date__gte=window_start,
        transaction_date__lte=today,
    ).select_related(
        'spent_category',
        'spent_category__budget_category',
        'budget_category',
        'revenue_source',
        'debt',
    )

    tx_list = list(window_tx)

    total_income = 0.0
    total_expenses = 0.0
    total_debt_repayments = 0.0
    total_fees = 0.0
    savings_transfers_in = 0.0
    savings_reversals = 0.0

    monthly_income_map = defaultdict(float)
    monthly_outflow_map = defaultdict(float)
    revenue_by_type = defaultdict(float)

    type_totals = defaultdict(float)  # needs, wants, savings, uncategorized
    category_totals = defaultdict(lambda: {'name': '', 'type': 'uncategorized', 'amount': 0.0, 'count': 0})
    weekday_totals = [0.0] * 7
    weekday_counts = [0] * 7
    categorized_expense_count = 0
    expense_count = 0

    time_buckets = {
        'morning': {'label': 'Morning (05–12)', 'amount': 0.0, 'count': 0},
        'afternoon': {'label': 'Afternoon (12–17)', 'amount': 0.0, 'count': 0},
        'evening': {'label': 'Evening (17–22)', 'amount': 0.0, 'count': 0},
        'late_night': {'label': 'Late Night (22–05)', 'amount': 0.0, 'count': 0},
    }
    timed_expense_count = 0
    timed_expense_total = 0.0
    expense_records = []
    income_records = []
    daily_outflow_map = defaultdict(float)

    for tx in tx_list:
        amt = _to_float(tx.amount)
        fee = _to_float(tx.fee)
        ym = tx.transaction_date.strftime('%Y-%m')
        total_fees += fee

        if tx.kind == 'income':
            total_income += amt
            monthly_income_map[ym] += amt
            src_type = tx.revenue_source.get_source_type_display() if tx.revenue_source else 'Untagged Income'
            revenue_by_type[src_type] += amt
            if amt > 0:
                income_records.append({'date': tx.transaction_date, 'amount': amt})

        elif tx.kind == 'expense':
            expense_count += 1
            total_expenses += amt
            monthly_outflow_map[ym] += amt + fee
            daily_outflow_map[tx.transaction_date] += amt + fee
            if tx.debt_id:
                total_debt_repayments += amt

            wd = tx.transaction_date.weekday()
            weekday_totals[wd] += amt
            weekday_counts[wd] += 1

            if tx.transaction_time is not None:
                timed_expense_count += 1
                timed_expense_total += amt
                hr = tx.transaction_time.hour
                if 5 <= hr < 12:
                    tkey = 'morning'
                elif 12 <= hr < 17:
                    tkey = 'afternoon'
                elif 17 <= hr < 22:
                    tkey = 'evening'
                else:
                    tkey = 'late_night'
                time_buckets[tkey]['amount'] += amt
                time_buckets[tkey]['count'] += 1

            bcat = None
            if tx.spent_category and tx.spent_category.budget_category:
                bcat = tx.spent_category.budget_category
            elif tx.budget_category:
                bcat = tx.budget_category

            if tx.spent_category_id or tx.budget_category_id:
                categorized_expense_count += 1

            if bcat:
                ctype = bcat.category_type or 'uncategorized'
                cname = bcat.name
                ckey = f"bcat:{bcat.id}"
            elif tx.spent_category:
                ctype = 'savings' if tx.spent_category.is_savings else 'uncategorized'
                cname = tx.spent_category.name
                ckey = f"scat:{tx.spent_category.id}"
            else:
                ctype = 'uncategorized'
                cname = 'Uncategorized'
                ckey = 'uncat'

            type_totals[ctype] += amt
            category_totals[ckey]['name'] = cname
            category_totals[ckey]['type'] = ctype
            category_totals[ckey]['amount'] += amt
            category_totals[ckey]['count'] += 1
            expense_records.append({
                'date': tx.transaction_date,
                'amount': amt,
                'category': cname,
                'description': tx.description or cname,
            })

        elif tx.kind == 'transfer':
            monthly_outflow_map[ym] += fee
            if tx.spent_category and tx.spent_category.is_savings:
                if tx.is_savings_reversal:
                    savings_reversals += amt
                    type_totals['savings'] -= amt
                else:
                    savings_transfers_in += amt
                    type_totals['savings'] += amt

        elif tx.kind == 'adjustment' and tx.adjustment_type == 'debit' and tx.budget_category:
            total_expenses += amt
            monthly_outflow_map[ym] += amt + fee
            ctype = tx.budget_category.category_type or 'uncategorized'
            type_totals[ctype] += amt

    net_savings_transfers = max(0.0, savings_transfers_in - savings_reversals)
    total_outflow = total_expenses + total_fees
    net_cashflow = total_income - total_outflow

    monthly_income = total_income / effective_months
    monthly_outflow = total_outflow / effective_months
    monthly_surplus = net_cashflow / effective_months
    monthly_debt_payment = total_debt_repayments / effective_months
    monthly_fees = total_fees / effective_months

    retention_rate_pct = (net_cashflow / total_income * 100.0) if total_income > 0 else 0.0
    dedicated_savings_rate_pct = (net_savings_transfers / total_income * 100.0) if total_income > 0 else 0.0

    # ------------------------------------------------------------------
    # 3. Behavioural Insights
    # ------------------------------------------------------------------
    # 3a. Needs / Wants / Savings split
    total_classified_flow = sum(max(0.0, v) for v in type_totals.values())
    split_base = total_income if total_income > 0 else (total_classified_flow or 1.0)
    behavior_split = []
    split_meta = [
        ('needs', 'Needs', '50% target', 'bg-sky-500'),
        ('wants', 'Wants', '30% target', 'bg-amber-500'),
        ('savings', 'Savings', '20% target', 'bg-emerald-500'),
        ('uncategorized', 'Uncategorized', '0% target', 'bg-slate-400'),
    ]
    for key, label, target_hint, bar_cls in split_meta:
        val = max(0.0, type_totals.get(key, 0.0))
        pct_of_income = (val / split_base * 100.0) if split_base > 0 else 0.0
        pct_of_spend = (val / total_classified_flow * 100.0) if total_classified_flow > 0 else 0.0
        behavior_split.append({
            'key': key,
            'label': label,
            'target_hint': target_hint,
            'bar_class': bar_cls,
            'total': round(val, 2),
            'monthly_avg': round(val / effective_months, 2),
            'pct_of_income': round(pct_of_income, 1),
            'pct_of_spend': round(pct_of_spend, 1),
        })

    # 3b. Day-of-week spending
    day_names = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    max_wd = max(weekday_totals) if any(weekday_totals) else 1.0
    weekday_rows = []
    peak_day_idx = 0
    for i, name in enumerate(day_names):
        if weekday_totals[i] > weekday_totals[peak_day_idx]:
            peak_day_idx = i
        weekday_rows.append({
            'day': name,
            'total': round(weekday_totals[i], 2),
            'count': weekday_counts[i],
            'pct_of_max': round((weekday_totals[i] / max_wd * 100.0) if max_wd > 0 else 0.0, 1),
        })
    weekend_spend = weekday_totals[5] + weekday_totals[6]
    weekend_share_pct = (weekend_spend / total_expenses * 100.0) if total_expenses > 0 else 0.0

    # 3c. Top spending categories & Fee drag
    top_categories = sorted(
        [
            {
                'name': v['name'],
                'type': v['type'],
                'total': round(v['amount'], 2),
                'monthly_avg': round(v['amount'] / effective_months, 2),
                'count': v['count'],
                'share_pct': round((v['amount'] / total_expenses * 100.0) if total_expenses > 0 else 0.0, 1),
            }
            for v in category_totals.values()
        ],
        key=lambda x: x['total'],
        reverse=True,
    )[:6]

    fee_pct_of_spend = (total_fees / total_outflow * 100.0) if total_outflow > 0 else 0.0

    # 3d. Income stability & monthly series
    month_buckets = []
    for offset in range(months):
        m_start = _shift_month_start(window_start, offset)
        ym = m_start.strftime('%Y-%m')
        inc = monthly_income_map.get(ym, 0.0)
        out = monthly_outflow_map.get(ym, 0.0)
        month_buckets.append({
            'ym': ym,
            'label': m_start.strftime('%b %Y'),
            'income': round(inc, 2),
            'outflow': round(out, 2),
            'net': round(inc - out, 2),
        })

    inc_series = [b['income'] for b in month_buckets]
    mean_inc = sum(inc_series) / len(inc_series) if inc_series else 0.0
    if mean_inc > 0 and len(inc_series) > 1:
        variance = sum((x - mean_inc) ** 2 for x in inc_series) / len(inc_series)
        cv = math.sqrt(variance) / mean_inc
        if cv < 0.15:
            income_stability = 'Steady'
        elif cv < 0.35:
            income_stability = 'Moderate'
        else:
            income_stability = 'Volatile'
    elif mean_inc > 0:
        income_stability = 'Steady'
    else:
        income_stability = 'No Income Recorded'

    revenue_breakdown = sorted(
        [
            {
                'source_type': k,
                'total': round(v, 2),
                'share_pct': round((v / total_income * 100.0) if total_income > 0 else 0.0, 1),
            }
            for k, v in revenue_by_type.items()
        ],
        key=lambda x: x['total'],
        reverse=True,
    )

    # 3e. Budget adherence (latest / overlapping budgets)
    over_budget_items = []
    recent_budget = Budget.objects.filter(
        user=user,
        start_date__lte=today,
        end_date__gte=window_start,
    ).order_by('-start_date', '-id').first()

    if recent_budget:
        b_tx = Transaction.objects.filter(
            user=user,
            is_active=True,
            transaction_date__gte=recent_budget.start_date,
            transaction_date__lte=recent_budget.end_date,
        )
        for item in recent_budget.items.select_related('budget_category').all():
            if not item.budget_category:
                continue
            planned = _to_float(item.amount)
            actual = _to_float(compute_budget_category_actual(b_tx, item.budget_category))
            if planned > 0 and actual > planned:
                over_budget_items.append({
                    'category': item.budget_category.name,
                    'type': item.budget_category.category_type,
                    'planned': round(planned, 2),
                    'actual': round(actual, 2),
                    'over_by': round(actual - planned, 2),
                    'pct_used': round(actual / planned * 100.0, 1),
                })
        over_budget_items.sort(key=lambda x: x['over_by'], reverse=True)

    # 3f. Time-of-day spending (from transaction_time)
    time_of_day_rows = []
    peak_time_label = None
    peak_time_amt = -1.0
    for key in ('morning', 'afternoon', 'evening', 'late_night'):
        b = time_buckets[key]
        pct = (b['amount'] / timed_expense_total * 100.0) if timed_expense_total > 0 else 0.0
        if b['amount'] > peak_time_amt and b['count'] > 0:
            peak_time_amt = b['amount']
            peak_time_label = b['label']
        time_of_day_rows.append({
            'key': key,
            'label': b['label'],
            'amount': round(b['amount'], 2),
            'count': b['count'],
            'pct': round(pct, 1),
        })
    time_of_day = {
        'timed_count': timed_expense_count,
        'timed_pct_of_expenses': round((timed_expense_count / expense_count * 100.0) if expense_count > 0 else 0.0, 1),
        'peak_window': peak_time_label,
        'rows': time_of_day_rows,
    }

    # 3g. Post-inflow drawdown (Payday-to-broke velocity)
    inflow_pcts = {3: [], 7: [], 14: []}
    if income_records:
        inc_amounts = sorted(r['amount'] for r in income_records)
        median_inc = inc_amounts[len(inc_amounts) // 2]
        major_inflows = [r for r in income_records if r['amount'] >= max(1000.0, median_inc * 0.25)]
        if not major_inflows:
            major_inflows = income_records
        for inc_rec in major_inflows:
            d0 = inc_rec['date']
            inc_amt = inc_rec['amount']
            if inc_amt <= 0:
                continue
            for horizon in (3, 7, 14):
                if d0 + timedelta(days=horizon) <= today:
                    spent_h = sum(
                        daily_outflow_map.get(d0 + timedelta(days=offset), 0.0)
                        for offset in range(horizon + 1)
                    )
                    inflow_pcts[horizon].append(min(200.0, spent_h / inc_amt * 100.0))

    post_inflow_drawdown = {
        'inflows_analyzed': len(inflow_pcts[7]) or len(inflow_pcts[3]),
        'pct_3d': round(sum(inflow_pcts[3]) / len(inflow_pcts[3]), 1) if inflow_pcts[3] else None,
        'pct_7d': round(sum(inflow_pcts[7]) / len(inflow_pcts[7]), 1) if inflow_pcts[7] else None,
        'pct_14d': round(sum(inflow_pcts[14]) / len(inflow_pcts[14]), 1) if inflow_pcts[14] else None,
    }

    # 3h. One-off spikes vs recurring small leaks
    exp_amounts = sorted(r['amount'] for r in expense_records if r['amount'] > 0)
    median_expense = exp_amounts[len(exp_amounts) // 2] if exp_amounts else 0.0
    spike_threshold = max(median_expense * 3.0, monthly_outflow * 0.25) if exp_amounts else 0.0
    one_off_spikes = sorted(
        [r for r in expense_records if spike_threshold > 0 and r['amount'] >= spike_threshold],
        key=lambda x: x['amount'],
        reverse=True,
    )[:5]
    total_spike_amount = sum(s['amount'] for s in one_off_spikes)
    normalized_monthly_outflow = max(0.0, (total_outflow - total_spike_amount) / effective_months)
    normalized_monthly_surplus = monthly_income - normalized_monthly_outflow

    small_leak_cap = max(2500.0, median_expense * 1.5) if median_expense > 0 else 2500.0
    recurring_leaks = sorted(
        [
            {
                'name': v['name'],
                'count': v['count'],
                'total': round(v['amount'], 2),
                'avg_tx': round(v['amount'] / v['count'], 2),
                'monthly_avg': round(v['amount'] / effective_months, 2),
            }
            for v in category_totals.values()
            if v['count'] >= 4 and (v['amount'] / v['count']) <= small_leak_cap
        ],
        key=lambda x: x['total'],
        reverse=True,
    )[:5]

    spikes_and_leaks = {
        'median_expense': round(median_expense, 2),
        'one_off_spikes': [
            {
                'date': s['date'].isoformat(),
                'category': s['category'],
                'description': s['description'],
                'amount': round(s['amount'], 2),
            }
            for s in one_off_spikes
        ],
        'total_spike_amount': round(total_spike_amount, 2),
        'normalized_monthly_outflow': round(normalized_monthly_outflow, 2),
        'normalized_monthly_surplus': round(normalized_monthly_surplus, 2),
        'recurring_leaks': recurring_leaks,
    }

    # ------------------------------------------------------------------
    # 4. Trajectory & "Doom-o-Meter"
    # ------------------------------------------------------------------
    if monthly_surplus < 0:
        monthly_burn = abs(monthly_surplus)
        runway_months = (liquid_balance / monthly_burn) if liquid_balance > 0 else 0.0
        zero_cash_date = today + timedelta(days=int(round(runway_months * 30.4375)))
        if total_min_balance > 0 and liquid_balance > total_min_balance:
            min_breach_months = (liquid_balance - total_min_balance) / monthly_burn
            min_breach_date = today + timedelta(days=int(round(min_breach_months * 30.4375)))
        else:
            min_breach_date = None
    else:
        monthly_burn = 0.0
        runway_months = (liquid_balance / monthly_outflow) if monthly_outflow > 0 else None
        zero_cash_date = None
        min_breach_date = None

    # Debt trajectory (accounting for annual interest_rate)
    monthly_debt_interest = sum(
        _to_float(d.balance) * (_to_float(d.interest_rate) / 100.0 / 12.0)
        for d in active_debts
    )
    net_monthly_debt_reduction = monthly_debt_payment - monthly_debt_interest
    if total_debt > 0 and net_monthly_debt_reduction > 0:
        debt_free_months = total_debt / net_monthly_debt_reduction
        debt_free_date = today + timedelta(days=int(round(debt_free_months * 30.4375)))
        debt_trend = 'Shrinking'
    elif total_debt > 0:
        debt_free_months = None
        debt_free_date = None
        debt_trend = 'Growing / Stalled'
    else:
        debt_free_months = 0.0
        debt_free_date = None
        debt_trend = 'Debt-Free'

    # Health status tier
    if monthly_surplus < 0:
        if runway_months is not None and runway_months < 3:
            health_status = {'key': 'critical', 'label': 'Critical Burn', 'tone': 'red'}
        else:
            health_status = {'key': 'burning', 'label': 'Burning Runway', 'tone': 'amber'}
    elif total_income == 0 and total_outflow == 0:
        health_status = {'key': 'nodata', 'label': 'No Activity Yet', 'tone': 'slate'}
    elif retention_rate_pct < 10.0:
        health_status = {'key': 'tight', 'label': 'Tight Margin', 'tone': 'amber'}
    elif retention_rate_pct < 25.0:
        health_status = {'key': 'healthy', 'label': 'Healthy', 'tone': 'emerald'}
    else:
        health_status = {'key': 'compounding', 'label': 'Compounding', 'tone': 'emerald'}

    # 12-month projection checkpoints
    projection_points = []
    for m_ahead in (0, 3, 6, 12):
        proj_liquid = liquid_balance + monthly_surplus * m_ahead
        if total_debt > 0:
            proj_debt = max(0.0, total_debt - net_monthly_debt_reduction * m_ahead)
        else:
            proj_debt = 0.0
        proj_net = proj_liquid + savings_balance + total_receivables - proj_debt
        projection_points.append({
            'months_ahead': m_ahead,
            'label': 'Today' if m_ahead == 0 else f'+{m_ahead} mo',
            'date': (today + timedelta(days=int(round(m_ahead * 30.4375)))).isoformat(),
            'liquid': round(proj_liquid, 2),
            'debt': round(proj_debt, 2),
            'net_worth': round(proj_net, 2),
        })

    # ------------------------------------------------------------------
    # 5. Saved Savings Goals (Actual Unredeemed Savings) & Action Plan
    # ------------------------------------------------------------------
    saved_goals_qs = list(SavingsGoal.objects.filter(user=user, is_active=True).select_related('account'))
    active_goal = None
    if goal_id is not None:
        try:
            gid = int(goal_id)
            active_goal = next((g for g in saved_goals_qs if g.id == gid), None)
        except (TypeError, ValueError):
            active_goal = None

    # Pre-fetch savings transfers for unlinked goals (actual unredeemed savings)
    unlinked_goals = [g for g in saved_goals_qs if not g.account_id]
    savings_xfer_rows = []
    if unlinked_goals:
        earliest_begin = min(g.begin_date for g in unlinked_goals)
        savings_xfer_rows = list(
            Transaction.objects.filter(
                user=user,
                is_active=True,
                kind='transfer',
                spent_category__is_savings=True,
                transaction_date__gte=earliest_begin,
                transaction_date__lte=today,
            ).values('transaction_date', 'amount', 'is_savings_reversal')
        )

    saved_goals = []
    active_goal_dict = None
    for g in saved_goals_qs:
        g_target = _to_float(g.target_amount)
        if g.account_id and g.account:
            unredeemed_saved = max(0.0, _to_float(g.account.balance))
        else:
            net_since = 0.0
            for row in savings_xfer_rows:
                if row['transaction_date'] >= g.begin_date:
                    amt = _to_float(row['amount'])
                    net_since += (-amt if row['is_savings_reversal'] else amt)
            unredeemed_saved = max(0.0, _to_float(g.starting_amount) + net_since)

        g_remaining = max(0.0, g_target - unredeemed_saved)
        g_progress = round(min(100.0, (unredeemed_saved / g_target) * 100.0), 1) if g_target > 0 else 100.0

        total_days = max(1, (g.target_date - g.begin_date).days)
        elapsed_days = max(0, min(total_days, (today - g.begin_date).days))
        expected_pct = round((elapsed_days / total_days) * 100.0, 1)
        pace_diff = round(g_progress - expected_pct, 1)
        if g_progress >= 100.0:
            pace_status = 'Achieved'
        elif pace_diff >= 2.0:
            pace_status = 'Ahead'
        elif pace_diff <= -5.0:
            pace_status = 'Behind'
        else:
            pace_status = 'On Pace'

        is_sel = bool(active_goal and active_goal.id == g.id)
        g_dict = {
            'id': g.id,
            'name': g.name,
            'target_amount': round(g_target, 2),
            'begin_date': g.begin_date,
            'target_date': g.target_date,
            'account_name': g.account.name if g.account else None,
            'current_saved': round(unredeemed_saved, 2),
            'remaining_amount': round(g_remaining, 2),
            'progress_pct': g_progress,
            'expected_pct': expected_pct,
            'pace_status': pace_status,
            'is_selected': is_sel,
        }
        saved_goals.append(g_dict)
        if is_sel:
            active_goal_dict = g_dict

    default_target = round(max(50000.0, monthly_outflow * 3.0), -3) if monthly_outflow > 0 else 50000.0
    if target_amount is not None:
        try:
            goal_amount = max(0.0, float(target_amount))
        except (TypeError, ValueError):
            goal_amount = default_target
    elif active_goal_dict is not None:
        goal_amount = active_goal_dict['remaining_amount']
    else:
        goal_amount = default_target

    if target_date is not None:
        if isinstance(target_date, str):
            try:
                goal_date = date.fromisoformat(target_date)
            except ValueError:
                goal_date = today + timedelta(days=180)
        else:
            goal_date = target_date
    elif active_goal is not None:
        goal_date = active_goal.target_date
    else:
        goal_date = today + timedelta(days=180)

    if goal_date <= today:
        goal_date = today + timedelta(days=30)

    months_to_goal = max(1.0, (goal_date - today).days / 30.4375)
    required_monthly_savings = goal_amount / months_to_goal
    monthly_gap = max(0.0, required_monthly_savings - monthly_surplus)
    is_on_track = monthly_gap <= 0.01

    extra_revenue_pct = (monthly_gap / monthly_income * 100.0) if (monthly_gap > 0 and monthly_income > 0) else None
    spending_cut_pct = (monthly_gap / monthly_outflow * 100.0) if (monthly_gap > 0 and monthly_outflow > 0) else None
    months_at_current_pace = (goal_amount / monthly_surplus) if monthly_surplus > 0 else None

    # Concrete cut suggestions from Wants, Over-Budget, and Fees
    cut_suggestions = []
    wants_monthly = max(0.0, type_totals.get('wants', 0.0) / effective_months)
    if wants_monthly > 0:
        suggested_wants_cut = min(wants_monthly * 0.5, monthly_gap if monthly_gap > 0 else wants_monthly * 0.2)
        if suggested_wants_cut > 0:
            cut_suggestions.append({
                'label': 'Trim "Wants" spending',
                'potential_monthly': round(suggested_wants_cut, 2),
                'detail': f"{round(suggested_wants_cut / wants_monthly * 100, 0):.0f}% of your {currency} {wants_monthly:,.0f}/mo Wants spend",
            })
    for ob in over_budget_items[:2]:
        cut_suggestions.append({
            'label': f"Cap {ob['category']} to budget",
            'potential_monthly': round(ob['over_by'], 2),
            'detail': f"Currently {ob['pct_used']:.0f}% of planned budget",
        })
    if monthly_fees > 0:
        cut_suggestions.append({
            'label': 'Reduce transaction fees/tariffs',
            'potential_monthly': round(monthly_fees * 0.5, 2),
            'detail': f"Averaging {currency} {monthly_fees:,.0f}/mo in fees",
        })

    # ------------------------------------------------------------------
    # 6. Data Completeness / Trust Guardrail
    # ------------------------------------------------------------------
    categorized_pct = (categorized_expense_count / expense_count * 100.0) if expense_count > 0 else 100.0
    pending_mpesa_count = MpesaMessage.objects.filter(user=user, status='pending', is_hidden=False).count()

    return {
        'currency': currency,
        'months': months,
        'window_start': window_start,
        'window_end': today,
        'effective_months': round(effective_months, 2),
        'snapshot': {
            'liquid_balance': round(liquid_balance, 2),
            'savings_balance': round(savings_balance, 2),
            'total_receivables': round(total_receivables, 2),
            'total_debt': round(total_debt, 2),
            'net_worth': round(net_worth, 2),
            'total_min_balance': round(total_min_balance, 2),
            'monthly_income': round(monthly_income, 2),
            'monthly_outflow': round(monthly_outflow, 2),
            'monthly_surplus': round(monthly_surplus, 2),
            'monthly_debt_payment': round(monthly_debt_payment, 2),
            'monthly_fees': round(monthly_fees, 2),
            'retention_rate_pct': round(retention_rate_pct, 1),
            'dedicated_savings_rate_pct': round(dedicated_savings_rate_pct, 1),
        },
        'behaviour': {
            'split': behavior_split,
            'weekday_rows': weekday_rows,
            'peak_day': day_names[peak_day_idx],
            'weekend_share_pct': round(weekend_share_pct, 1),
            'top_categories': top_categories,
            'total_fees': round(total_fees, 2),
            'fee_pct_of_spend': round(fee_pct_of_spend, 1),
            'income_stability': income_stability,
            'revenue_breakdown': revenue_breakdown,
            'month_buckets': month_buckets,
            'over_budget_items': over_budget_items,
            'recent_budget_name': recent_budget.name if recent_budget else None,
            'time_of_day': time_of_day,
            'post_inflow_drawdown': post_inflow_drawdown,
            'spikes_and_leaks': spikes_and_leaks,
        },
        'trajectory': {
            'status': health_status,
            'monthly_burn': round(monthly_burn, 2),
            'runway_months': round(runway_months, 1) if runway_months is not None else None,
            'zero_cash_date': zero_cash_date,
            'min_breach_date': min_breach_date,
            'debt_trend': debt_trend,
            'monthly_debt_interest': round(monthly_debt_interest, 2),
            'net_monthly_debt_reduction': round(net_monthly_debt_reduction, 2),
            'debt_free_months': round(debt_free_months, 1) if debt_free_months is not None else None,
            'debt_free_date': debt_free_date,
            'projection_points': projection_points,
        },
        'target': {
            'goal_amount': round(goal_amount, 2),
            'goal_date': goal_date,
            'months_to_goal': round(months_to_goal, 1),
            'required_monthly_savings': round(required_monthly_savings, 2),
            'monthly_gap': round(monthly_gap, 2),
            'is_on_track': is_on_track,
            'extra_revenue_needed': round(monthly_gap, 2),
            'extra_revenue_pct': round(extra_revenue_pct, 1) if extra_revenue_pct is not None else None,
            'spending_cut_needed': round(monthly_gap, 2),
            'spending_cut_pct': round(spending_cut_pct, 1) if spending_cut_pct is not None else None,
            'months_at_current_pace': round(months_at_current_pace, 1) if months_at_current_pace is not None else None,
            'cut_suggestions': cut_suggestions,
            'saved_goals': saved_goals,
            'active_goal_id': active_goal.id if active_goal else None,
        },
        'data_quality': {
            'expense_count': expense_count,
            'categorized_pct': round(categorized_pct, 1),
            'pending_mpesa_count': pending_mpesa_count,
        },
    }
