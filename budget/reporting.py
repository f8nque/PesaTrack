import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Sum
from django.utils import timezone

from .models import (
    Account,
    Budget,
    BudgetCategory,
    BudgetGroupCategory,
    BudgetItem,
    Transaction,
)
from .services import compute_budget_category_actual

_ISO_WEEK_RE = re.compile(r'^(\d{4})-W(\d{1,2})$', re.IGNORECASE)
_ISO_DATE_RE = re.compile(r'^(\d{4})-(\d{2})-(\d{2})$')


def format_week_label(week_start, week_end):
    """Format a Monday–Sunday week range into a concise label, e.g. 'Nov 30–Dec 6, 2026'."""
    if week_start.year == week_end.year:
        if week_start.month == week_end.month:
            return f"{week_start.strftime('%b')} {week_start.day}–{week_end.day}, {week_end.year}"
        return (
            f"{week_start.strftime('%b')} {week_start.day}–"
            f"{week_end.strftime('%b')} {week_end.day}, {week_end.year}"
        )
    return (
        f"{week_start.strftime('%b')} {week_start.day}, {week_start.year}–"
        f"{week_end.strftime('%b')} {week_end.day}, {week_end.year}"
    )


def parse_week_spec(week_str=None, reference_date=None):
    """
    Parse a week specifier ('2026-W49', '2026-12-02', 'current', or None) into a dict:
    {
        'week_slug': '2026-W49',
        'week_start': date,
        'week_end': date,
        'week_label': str,
        'prev_week_slug': str,
        'next_week_slug': str,
        'is_current_week': bool,
        'is_future_week': bool,
    }
    Defaults to the most recent completed week (Monday–Sunday before today's week).
    """
    today = reference_date or timezone.localdate()
    current_monday = today - timedelta(days=today.weekday())
    raw = (week_str or '').strip()

    week_start = None
    if not raw:
        week_start = current_monday - timedelta(days=7)
    elif raw.lower() in ('current', 'this', 'this-week'):
        week_start = current_monday
    else:
        m_week = _ISO_WEEK_RE.match(raw)
        if m_week:
            y, w = int(m_week.group(1)), int(m_week.group(2))
            try:
                week_start = date.fromisocalendar(y, w, 1)
            except ValueError:
                week_start = None
        if week_start is None:
            m_date = _ISO_DATE_RE.match(raw)
            if m_date:
                try:
                    d = date.fromisoformat(raw)
                    week_start = d - timedelta(days=d.weekday())
                except ValueError:
                    week_start = None

    if week_start is None:
        week_start = current_monday - timedelta(days=7)

    week_end = week_start + timedelta(days=6)
    iso_y, iso_w, _ = week_start.isocalendar()
    week_slug = f"{iso_y:04d}-W{iso_w:02d}"

    prev_start = week_start - timedelta(days=7)
    next_start = week_start + timedelta(days=7)
    prev_iso = prev_start.isocalendar()
    next_iso = next_start.isocalendar()

    return {
        'week_slug': week_slug,
        'week_start': week_start,
        'week_end': week_end,
        'week_label': format_week_label(week_start, week_end),
        'prev_week_slug': f"{prev_iso[0]:04d}-W{prev_iso[1]:02d}",
        'next_week_slug': f"{next_iso[0]:04d}-W{next_iso[1]:02d}",
        'is_current_week': week_start == current_monday,
        'is_future_week': week_start > current_monday,
    }


def _period_spend_total(tx_qs):
    """Compute budgeted spend (expenses + linked debit adjustments + linked fees) matching Budget Plan."""
    exp_amt = tx_qs.filter(kind='expense').aggregate(t=Sum('amount'))['t'] or Decimal('0')
    adj_amt = (
        tx_qs.filter(kind='adjustment', adjustment_type='debit', budget_category__isnull=False)
        .aggregate(t=Sum('amount'))['t'] or Decimal('0')
    )
    fee_amt = (
        tx_qs.filter(kind__in=('expense', 'transfer'), fee__gt=0, fee_budget_category__isnull=False)
        .aggregate(t=Sum('fee'))['t'] or Decimal('0')
    )
    return exp_amt + adj_amt + fee_amt


def _sum_field(qs, field='amount'):
    return float(qs.aggregate(t=Sum(field))['t'] or 0)


def compute_weekly_executive_summary(user, week_str=None, reference_date=None):
    """
    Build a JSON-serializable Weekly Executive Summary payload for a user and week.
    Handles budgets spanning month boundaries, straddling weeks, and zero-spend weeks.
    """
    today = reference_date or timezone.localdate()
    currency = getattr(settings, 'CURRENCY', 'KES')
    spec = parse_week_spec(week_str, reference_date=today)
    week_start = spec['week_start']
    week_end = spec['week_end']

    all_tx_qs = Transaction.objects.filter(user=user)
    active_tx_qs = all_tx_qs.filter(is_active=True)
    week_tx_qs = active_tx_qs.filter(transaction_date__gte=week_start, transaction_date__lte=week_end)

    # Week headline cashflows
    week_spend = float(_period_spend_total(week_tx_qs))
    week_income = _sum_field(week_tx_qs.filter(kind='income'))
    week_transfers = _sum_field(week_tx_qs.filter(kind='transfer'))
    week_debt_repayments = _sum_field(week_tx_qs.filter(kind='expense', debt__isnull=False))
    week_all_fees = _sum_field(week_tx_qs.exclude(fee=0), 'fee')
    week_tx_count = week_tx_qs.count()
    week_expense_count = week_tx_qs.filter(kind='expense').count()

    if week_start <= today <= week_end:
        week_active_days = max(1, (today - week_start).days + 1)
    elif today < week_start:
        week_active_days = 7
    else:
        week_active_days = 7

    week_daily_avg = round(week_spend / week_active_days, 2) if week_active_days > 0 else 0.0
    is_zero_spend = week_spend == 0 and week_expense_count == 0

    # Resolve overlapping budget cycles (supports cross-month budgets like Nov 27–Dec 31)
    overlapping_budgets = list(
        Budget.objects.filter(user=user, start_date__lte=week_end, end_date__gte=week_start)
        .order_by('-start_date', '-id')
    )
    primary_budget = overlapping_budgets[0] if overlapping_budgets else None

    cycle_splits = []
    if overlapping_budgets:
        ordered_for_split = sorted(overlapping_budgets, key=lambda b: (b.start_date, b.id))
        if len(ordered_for_split) > 1 or (
            primary_budget.start_date > week_start or primary_budget.end_date < week_end
        ):
            for b in ordered_for_split:
                seg_start = max(week_start, b.start_date)
                seg_end = min(week_end, b.end_date)
                seg_days = (seg_end - seg_start).days + 1
                seg_spend = float(
                    _period_spend_total(
                        week_tx_qs.filter(transaction_date__gte=seg_start, transaction_date__lte=seg_end)
                    )
                )
                cycle_splits.append({
                    'budget_id': b.id,
                    'budget_name': b.name,
                    'budget_start': b.start_date.isoformat(),
                    'budget_end': b.end_date.isoformat(),
                    'overlap_start': seg_start.isoformat(),
                    'overlap_end': seg_end.isoformat(),
                    'overlap_days': seg_days,
                    'week_spend': seg_spend,
                })

    # Budget cycle KPIs, burn rate, and time pace
    budget_info = None
    burn_info = {
        'has_budget': False,
        'pace_status': 'unbudgeted',
        'pace_label': 'No Active Budget',
        'cycle_total_days': 0,
        'elapsed_days': 0,
        'remaining_days': 0,
        'time_elapsed_pct': 0.0,
        'budget_used_pct': 0.0,
        'pace_diff_pct': 0.0,
        'target_daily_burn': 0.0,
        'target_weekly_burn': 0.0,
        'actual_daily_burn': 0.0,
        'actual_weekly_burn': 0.0,
        'week_daily_avg': week_daily_avg,
        'projected_total': 0.0,
        'projected_variance': 0.0,
        'safe_daily_remaining': 0.0,
    }

    grouping_blocks = []
    at_risk_items = []
    budget_edits = []

    if primary_budget:
        b = primary_budget
        cycle_total_days = max(1, (b.end_date - b.start_date).days + 1)

        # Effective cutoff within the cycle for this weekly report
        raw_as_of = today if (week_start <= today <= week_end) else week_end
        if raw_as_of < b.start_date:
            effective_as_of = b.start_date
            elapsed_days = 0
        else:
            effective_as_of = min(raw_as_of, b.end_date)
            elapsed_days = (effective_as_of - b.start_date).days + 1

        remaining_days = max(0, (b.end_date - effective_as_of).days)

        cycle_tx_qs = active_tx_qs.filter(
            transaction_date__gte=b.start_date,
            transaction_date__lte=effective_as_of,
        )
        cycle_spent = float(_period_spend_total(cycle_tx_qs))
        cycle_income = _sum_field(cycle_tx_qs.filter(kind='income'))

        allocated = float(b.allocated_amount)
        planned = float(b.total_item_planned)
        unallocated = round(allocated - planned, 2)
        budget_cap = allocated if allocated > 0 else planned
        remaining_budget = round(budget_cap - cycle_spent, 2)

        target_daily_burn = round(budget_cap / cycle_total_days, 2) if budget_cap > 0 else 0.0
        target_weekly_burn = round(target_daily_burn * 7, 2)
        actual_daily_burn = round(cycle_spent / elapsed_days, 2) if elapsed_days > 0 else 0.0
        actual_weekly_burn = round(actual_daily_burn * 7, 2)
        projected_total = round(actual_daily_burn * cycle_total_days, 2)
        projected_variance = round(budget_cap - projected_total, 2)
        safe_daily_remaining = (
            round(max(0.0, remaining_budget) / remaining_days, 2)
            if remaining_days > 0
            else 0.0
        )

        time_elapsed_pct = round((elapsed_days / cycle_total_days) * 100, 1)
        budget_used_pct = round((cycle_spent / budget_cap) * 100, 1) if budget_cap > 0 else 0.0
        pace_diff_pct = round(budget_used_pct - time_elapsed_pct, 1)

        if budget_cap <= 0:
            pace_status, pace_label = 'unbudgeted', 'No Budget Cap'
        elif cycle_spent > budget_cap:
            pace_status, pace_label = 'over_budget', 'Over Budget'
        elif pace_diff_pct <= -5.0:
            pace_status, pace_label = 'ahead', 'Ahead of Pace'
        elif pace_diff_pct <= 5.0:
            pace_status, pace_label = 'on_track', 'On Track'
        else:
            pace_status, pace_label = 'behind', 'Behind Pace'

        budget_info = {
            'id': b.id,
            'name': b.name,
            'description': b.description,
            'start_date': b.start_date.isoformat(),
            'end_date': b.end_date.isoformat(),
            'period_label': format_week_label(b.start_date, b.end_date),
            'allocated_amount': allocated,
            'planned_amount': planned,
            'unallocated_amount': unallocated,
            'budget_cap': budget_cap,
            'cycle_spent': cycle_spent,
            'cycle_income': cycle_income,
            'remaining_budget': remaining_budget,
            'as_of_date': effective_as_of.isoformat(),
        }

        burn_info = {
            'has_budget': True,
            'pace_status': pace_status,
            'pace_label': pace_label,
            'cycle_total_days': cycle_total_days,
            'elapsed_days': elapsed_days,
            'remaining_days': remaining_days,
            'time_elapsed_pct': time_elapsed_pct,
            'budget_used_pct': budget_used_pct,
            'pace_diff_pct': pace_diff_pct,
            'target_daily_burn': target_daily_burn,
            'target_weekly_burn': target_weekly_burn,
            'actual_daily_burn': actual_daily_burn,
            'actual_weekly_burn': actual_weekly_burn,
            'week_daily_avg': week_daily_avg,
            'projected_total': projected_total,
            'projected_variance': projected_variance,
            'safe_daily_remaining': safe_daily_remaining,
        }

        # Grouping & BudgetItem breakdown
        group_cats = list(
            BudgetGroupCategory.objects.filter(user=user).order_by('priority', 'name')
        )
        groups_map = {
            g.id: {
                'id': g.id,
                'name': g.name,
                'priority': g.priority,
                'planned': 0.0,
                'cycle_actual': 0.0,
                'week_actual': 0.0,
                'remaining': 0.0,
                'pct': 0,
                'is_over': False,
                'items': [],
            }
            for g in group_cats
        }

        items = list(
            b.items.select_related('budget_category__grouping').order_by(
                'budget_category__grouping__priority', 'budget_category__name'
            )
        )
        for item in items:
            planned_amt = float(item.amount or 0)
            if item.budget_category:
                c_actual = float(compute_budget_category_actual(cycle_tx_qs, item.budget_category))
                w_actual = float(compute_budget_category_actual(week_tx_qs, item.budget_category))
                grp_id = item.budget_category.grouping_id
                cat_name = item.budget_category.name
                cat_type = item.budget_category.category_type
                grp_name = item.budget_category.grouping.name
            else:
                c_actual = 0.0
                w_actual = 0.0
                grp_id = None
                cat_name = 'Unassigned'
                cat_type = 'needs'
                grp_name = 'General'

            pct = round((c_actual / planned_amt) * 100, 1) if planned_amt > 0 else (100.0 if c_actual > 0 else 0.0)
            is_over = c_actual > planned_amt
            rem = round(planned_amt - c_actual, 2)

            item_entry = {
                'id': item.id,
                'budget_category_id': item.budget_category_id,
                'name': cat_name,
                'grouping': grp_name,
                'category_type': cat_type,
                'planned': planned_amt,
                'cycle_actual': c_actual,
                'week_actual': w_actual,
                'remaining': rem,
                'pct': pct,
                'bar_pct': min(100, round(pct)),
                'is_over': is_over,
                'reason': item.reason,
            }

            bucket = groups_map.get(grp_id)
            if bucket is None:
                bucket = groups_map.setdefault('other', {
                    'id': 'other',
                    'name': 'General Expenses',
                    'priority': 99,
                    'planned': 0.0,
                    'cycle_actual': 0.0,
                    'week_actual': 0.0,
                    'remaining': 0.0,
                    'pct': 0,
                    'is_over': False,
                    'items': [],
                })
            bucket['items'].append(item_entry)
            bucket['planned'] = round(bucket['planned'] + planned_amt, 2)
            bucket['cycle_actual'] = round(bucket['cycle_actual'] + c_actual, 2)
            bucket['week_actual'] = round(bucket['week_actual'] + w_actual, 2)

            if pct >= 80.0 or is_over:
                at_risk_items.append(item_entry)

            # Mid-cycle budget edits: explicit reason or modified after creation during this week
            updated_local_date = timezone.localtime(item.updated_at).date() if item.updated_at else None
            was_edited_after_creation = bool(
                item.updated_at and item.created_at and (item.updated_at - item.created_at) > timedelta(minutes=1)
            )
            if (item.reason and item.reason.strip()) or (
                was_edited_after_creation and updated_local_date and week_start <= updated_local_date <= week_end
            ):
                budget_edits.append({
                    'category_name': cat_name,
                    'grouping': grp_name,
                    'amount': planned_amt,
                    'reason': (item.reason or '').strip() or 'Updated during report week',
                    'updated_date': updated_local_date.isoformat() if updated_local_date else '',
                })

        for blk in groups_map.values():
            if not blk['items']:
                continue
            blk['remaining'] = round(blk['planned'] - blk['cycle_actual'], 2)
            blk['pct'] = round((blk['cycle_actual'] / blk['planned']) * 100, 1) if blk['planned'] > 0 else 0.0
            blk['bar_pct'] = min(100, round(blk['pct']))
            blk['is_over'] = blk['cycle_actual'] > blk['planned']
            grouping_blocks.append(blk)

        at_risk_items.sort(key=lambda x: (not x['is_over'], -x['pct'], -x['cycle_actual']))

    # Granular SpentCategory highlights & spike detection vs prior 4 weeks
    prior_start = week_start - timedelta(days=28)
    prior_end = week_start - timedelta(days=1)
    prior_cat_totals = {
        row['spent_category_id']: float(row['t'] or 0)
        for row in active_tx_qs.filter(
            kind='expense',
            spent_category__isnull=False,
            transaction_date__gte=prior_start,
            transaction_date__lte=prior_end,
        )
        .values('spent_category_id')
        .annotate(t=Sum('amount'))
    }

    week_spent_cats_raw = list(
        week_tx_qs.filter(kind='expense', spent_category__isnull=False)
        .values(
            'spent_category_id',
            'spent_category__name',
            'spent_category__budget_category__name',
            'spent_category__budget_category__grouping__name',
        )
        .annotate(t=Sum('amount'), tx_count=models.Count('id'))
        .order_by('-t')
    )

    top_spent_categories = []
    spike_categories = []
    for row in week_spent_cats_raw:
        amt = float(row['t'] or 0)
        sid = row['spent_category_id']
        prior_avg = round(prior_cat_totals.get(sid, 0.0) / 4.0, 2)
        spike_ratio = round(amt / prior_avg, 2) if prior_avg > 0 else None
        is_spike = bool(
            prior_avg > 0 and amt >= prior_avg * 1.5 and (amt - prior_avg) >= 500
        )
        share_pct = round((amt / week_spend) * 100, 1) if week_spend > 0 else 0.0
        entry = {
            'spent_category_id': sid,
            'name': row['spent_category__name'],
            'budget_category': row['spent_category__budget_category__name'] or 'Unassigned',
            'grouping': row['spent_category__budget_category__grouping__name'] or '',
            'amount': amt,
            'tx_count': row['tx_count'],
            'share_pct': share_pct,
            'prior_weekly_avg': prior_avg,
            'spike_ratio': spike_ratio,
            'is_spike': is_spike,
        }
        top_spent_categories.append(entry)
        if is_spike:
            spike_categories.append(entry)

    # Payer Account Snapshot
    active_accounts = list(
        Account.objects.filter(user=user, is_archived=False)
        .exclude(kind__in=('debtors', 'creditors'))
        .order_by('is_pot', '-is_default', 'name')
    )
    account_snapshots = []
    total_liquid_balance = 0.0
    total_pots_balance = 0.0
    low_balance_accounts = []

    for acct in active_accounts:
        bal = float(acct.balance or 0)
        if acct.is_pot:
            total_pots_balance += bal
        else:
            total_liquid_balance += bal

        acct_out_qs = week_tx_qs.filter(account=acct)
        acct_in_qs = week_tx_qs.filter(to_account=acct, kind='transfer')

        w_exp = _sum_field(acct_out_qs.filter(kind='expense'))
        w_fees = _sum_field(acct_out_qs.exclude(fee=0), 'fee')
        w_xfer_out = _sum_field(acct_out_qs.filter(kind='transfer'))
        w_adj_debit = _sum_field(acct_out_qs.filter(kind='adjustment', adjustment_type='debit'))
        w_outflow = round(w_exp + w_fees + w_xfer_out + w_adj_debit, 2)

        w_inc = _sum_field(acct_out_qs.filter(kind='income'))
        w_xfer_in = _sum_field(acct_in_qs)
        w_adj_credit = _sum_field(acct_out_qs.filter(kind='adjustment', adjustment_type='credit'))
        w_inflow = round(w_inc + w_xfer_in + w_adj_credit, 2)

        snap = {
            'id': acct.id,
            'name': acct.name,
            'kind': acct.kind,
            'is_default': acct.is_default,
            'is_pot': acct.is_pot,
            'balance': round(bal, 2),
            'minimum_balance': float(acct.minimum_balance or 0),
            'is_low_balance': acct.is_low_balance,
            'week_outflow': w_outflow,
            'week_expenses': round(w_exp + w_fees, 2),
            'week_inflow': w_inflow,
        }
        account_snapshots.append(snap)
        if acct.is_low_balance:
            low_balance_accounts.append(snap)

    account_snapshots.sort(
        key=lambda a: (a['is_pot'], -a['week_outflow'], -a['balance'], a['name'].lower())
    )
    total_net_balance = round(total_liquid_balance + total_pots_balance, 2)

    # Audit & Exception Callouts
    uncategorised_qs = week_tx_qs.filter(
        kind='expense',
        spent_category__isnull=True,
        budget_category__isnull=True,
        debt__isnull=True,
    ).select_related('account')
    uncategorised_items = [
        {
            'id': tx.id,
            'date': tx.transaction_date.isoformat(),
            'amount': float(tx.amount),
            'account': tx.account.name if tx.account else 'No Account',
            'description': tx.description or 'Uncategorised expense',
        }
        for tx in uncategorised_qs
    ]
    uncategorised_total = round(sum(i['amount'] for i in uncategorised_items), 2)

    adjustments_qs = week_tx_qs.filter(kind='adjustment').select_related('account', 'budget_category')
    adjustment_items = [
        {
            'id': tx.id,
            'date': tx.transaction_date.isoformat(),
            'adjustment_type': tx.adjustment_type or 'debit',
            'amount': float(tx.amount),
            'account': tx.account.name if tx.account else 'No Account',
            'budget_category': tx.budget_category.name if tx.budget_category else 'Silent (unlinked)',
            'description': tx.description or 'Balance adjustment',
        }
        for tx in adjustments_qs
    ]
    adjustments_total = round(sum(i['amount'] for i in adjustment_items), 2)

    unlinked_fee_qs = week_tx_qs.filter(fee__gt=0, fee_budget_category__isnull=True)
    unlinked_fees_count = unlinked_fee_qs.count()
    unlinked_fees_total = _sum_field(unlinked_fee_qs, 'fee')

    deactivated_count = all_tx_qs.filter(
        is_active=False, transaction_date__gte=week_start, transaction_date__lte=week_end
    ).count()

    audit_callouts = []
    if uncategorised_items:
        audit_callouts.append(
            f"{len(uncategorised_items)} uncategorised expense(s) totaling {currency} {uncategorised_total:,.2f}"
        )
    if adjustment_items:
        audit_callouts.append(
            f"{len(adjustment_items)} balance adjustment(s) totaling {currency} {adjustments_total:,.2f}"
        )
    if unlinked_fees_count:
        audit_callouts.append(
            f"{unlinked_fees_count} transaction fee(s) ({currency} {unlinked_fees_total:,.2f}) not linked to a budget category"
        )
    if budget_edits:
        audit_callouts.append(
            f"{len(budget_edits)} budget item update(s) / reason note(s) recorded"
        )
    if low_balance_accounts:
        names = ', '.join(a['name'] for a in low_balance_accounts[:3])
        audit_callouts.append(f"Low balance alert on: {names}")

    return {
        'currency': currency,
        'week_slug': spec['week_slug'],
        'week_start': week_start.isoformat(),
        'week_end': week_end.isoformat(),
        'week_label': spec['week_label'],
        'prev_week_slug': spec['prev_week_slug'],
        'next_week_slug': spec['next_week_slug'],
        'is_current_week': spec['is_current_week'],
        'is_future_week': spec['is_future_week'],
        'generated_at': timezone.now().isoformat(),
        'is_zero_spend': is_zero_spend,
        'kpis': {
            'week_spend': round(week_spend, 2),
            'week_income': round(week_income, 2),
            'week_transfers': round(week_transfers, 2),
            'week_debt_repayments': round(week_debt_repayments, 2),
            'week_all_fees': round(week_all_fees, 2),
            'week_tx_count': week_tx_count,
            'week_expense_count': week_expense_count,
            'week_active_days': week_active_days,
            'week_daily_avg': week_daily_avg,
        },
        'budget': budget_info,
        'burn': burn_info,
        'cycle_splits': cycle_splits,
        'grouping_blocks': grouping_blocks,
        'at_risk_items': at_risk_items[:8],
        'top_spent_categories': top_spent_categories[:10],
        'spike_categories': spike_categories[:5],
        'accounts': account_snapshots,
        'accounts_summary': {
            'liquid_balance': round(total_liquid_balance, 2),
            'pots_balance': round(total_pots_balance, 2),
            'total_balance': total_net_balance,
            'low_balance_count': len(low_balance_accounts),
        },
        'audit': {
            'uncategorised_count': len(uncategorised_items),
            'uncategorised_total': uncategorised_total,
            'uncategorised_items': uncategorised_items[:10],
            'adjustments_count': len(adjustment_items),
            'adjustments_total': adjustments_total,
            'adjustment_items': adjustment_items[:10],
            'unlinked_fees_count': unlinked_fees_count,
            'unlinked_fees_total': round(unlinked_fees_total, 2),
            'deactivated_count': deactivated_count,
            'budget_edits_count': len(budget_edits),
            'budget_edits': budget_edits[:10],
            'callouts': audit_callouts,
        },
    }
