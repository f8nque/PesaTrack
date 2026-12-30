from datetime import date, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .health_report import compute_financial_health_report
from .models import (
    Account,
    BudgetCategory,
    BudgetGroupCategory,
    Debt,
    SavingsGoal,
    SpentCategory,
    Transaction,
)

User = get_user_model()


class FinancialHealthReportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='health_tester', password='pw')
        self.mpesa = Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('60000.00')
        )
        self.sacco = Account.objects.create(
            user=self.user, name='SACCO', kind='sacco', opening_balance=Decimal('40000.00')
        )
        self.grp = BudgetGroupCategory.objects.create(user=self.user, name='Living', priority=1)
        self.b_needs = BudgetCategory.objects.create(
            user=self.user, grouping=self.grp, name='Groceries', category_type='needs'
        )
        self.b_wants = BudgetCategory.objects.create(
            user=self.user, grouping=self.grp, name='Dining Out', category_type='wants'
        )
        self.s_needs = SpentCategory.objects.create(
            user=self.user, budget_category=self.b_needs, name='Supermarket'
        )
        self.s_wants = SpentCategory.objects.create(
            user=self.user, budget_category=self.b_wants, name='Restaurants'
        )

    def test_empty_user_edge_case(self):
        empty_user = User.objects.create_user(username='empty_tester', password='pw')
        report = compute_financial_health_report(empty_user, months=3, reference_date=date(2026, 12, 30))
        self.assertEqual(report['trajectory']['status']['key'], 'nodata')
        self.assertEqual(report['snapshot']['net_worth'], 0.0)
        self.assertEqual(report['data_quality']['categorized_pct'], 100.0)

    def test_burning_runway_doom_scenario(self):
        ref = date(2026, 12, 30)
        # 3 months (Oct, Nov, Dec): income 20k/mo, expenses 40k/mo -> burning ~20k/mo
        for m in (10, 11, 12):
            Transaction.objects.create(
                user=self.user, kind='income', account=self.mpesa,
                amount=Decimal('20000.00'), transaction_date=date(2026, m, 5),
            )
            Transaction.objects.create(
                user=self.user, kind='expense', account=self.mpesa,
                spent_category=self.s_wants, amount=Decimal('40000.00'),
                transaction_date=date(2026, m, 15),
            )

        report = compute_financial_health_report(self.user, months=3, reference_date=ref)
        self.assertLess(report['snapshot']['monthly_surplus'], 0)
        self.assertGreater(report['trajectory']['monthly_burn'], 0)
        self.assertIsNotNone(report['trajectory']['zero_cash_date'])
        self.assertIn(report['trajectory']['status']['key'], ('burning', 'critical'))
        self.assertIsNone(report['target']['months_at_current_pace'])

    def test_surplus_and_savings_target_gap_solver(self):
        ref = date(2026, 12, 30)
        for m in (10, 11, 12):
            Transaction.objects.create(
                user=self.user, kind='income', account=self.mpesa,
                amount=Decimal('100000.00'), transaction_date=date(2026, m, 1),
            )
            Transaction.objects.create(
                user=self.user, kind='expense', account=self.mpesa,
                spent_category=self.s_needs, amount=Decimal('50000.00'),
                transaction_date=date(2026, m, 10),
            )
            Transaction.objects.create(
                user=self.user, kind='expense', account=self.mpesa,
                spent_category=self.s_wants, amount=Decimal('20000.00'),
                fee=Decimal('100.00'), transaction_date=date(2026, m, 20),
            )

        Debt.objects.create(
            user=self.user, name='Loan', principal=Decimal('50000.00'), interest_rate=Decimal('12.00')
        )

        target_date = ref + timedelta(days=182)
        report = compute_financial_health_report(
            self.user,
            months=3,
            target_amount=300000,
            target_date=target_date,
            reference_date=ref,
        )
        self.assertGreater(report['snapshot']['monthly_surplus'], 0)
        self.assertIsNone(report['trajectory']['zero_cash_date'])
        self.assertGreater(report['target']['monthly_gap'], 0)
        self.assertEqual(
            report['target']['extra_revenue_needed'],
            report['target']['spending_cut_needed'],
        )
        self.assertIsNotNone(report['target']['months_at_current_pace'])

        split_keys = {row['key']: row for row in report['behaviour']['split']}
        self.assertGreater(split_keys['needs']['total'], 0)
        self.assertGreater(split_keys['wants']['total'], 0)

    def test_health_report_view_renders_with_version(self):
        self.client.force_login(self.user)
        url = reverse('financial_health')
        res = self.client.get(url, {'months': '6', 'target_amount': '150000', 'target_date': '2027-06-30'})
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Financial Health')
        self.assertContains(res, 'Budget Management v2.1')
        self.assertContains(res, '150,000')
        # Grouped sidebar sections & dashboard removal
        self.assertContains(res, 'Daily')
        self.assertContains(res, 'Accounts')
        self.assertContains(res, 'Reports')
        self.assertContains(res, 'Setup')
        self.assertEqual(self.client.get('/dashboard/').status_code, 404)

    def test_saved_savings_goal_crud_and_linked_account_progress(self):
        self.client.force_login(self.user)
        save_url = reverse('financial_health_goal_save')
        res = self.client.post(save_url, {
            'name': 'Emergency Buffer',
            'target_amount': '100000',
            'target_date': '2027-06-30',
            'account_id': str(self.sacco.id),  # opening_balance = 40,000
        })
        self.assertEqual(res.status_code, 302)
        goal = SavingsGoal.objects.get(user=self.user, name='Emergency Buffer')
        self.assertEqual(goal.current_saved, 40000.0)
        self.assertEqual(goal.remaining_amount, 60000.0)

        report = compute_financial_health_report(
            self.user, months=3, goal_id=goal.id, reference_date=date(2026, 12, 30)
        )
        self.assertEqual(report['target']['active_goal_id'], goal.id)
        self.assertEqual(report['target']['goal_amount'], 60000.0)

        del_url = reverse('financial_health_goal_delete', args=[goal.id])
        res_del = self.client.post(del_url)
        self.assertEqual(res_del.status_code, 302)
        self.assertFalse(SavingsGoal.objects.filter(pk=goal.id).exists())

    def test_unlinked_goal_tracks_unredeemed_savings_since_begin_date_and_pace(self):
        ref = date(2026, 12, 30)
        b_sav = BudgetCategory.objects.create(
            user=self.user, grouping=self.grp, name='Savings', category_type='savings'
        )
        s_sav = SpentCategory.objects.create(
            user=self.user, budget_category=b_sav, name='MMF Deposit', is_savings=True
        )
        # Goal started Oct 1, 2026 -> target Mar 31, 2027 (~50% elapsed on Dec 30)
        goal = SavingsGoal.objects.create(
            user=self.user,
            name='Car Fund',
            target_amount=Decimal('100000.00'),
            begin_date=date(2026, 10, 1),
            target_date=date(2027, 3, 31),
            starting_amount=Decimal('10000.00'),
        )
        # Transfer before begin_date (should be ignored)
        Transaction.objects.create(
            user=self.user, kind='transfer', account=self.mpesa, to_account=self.sacco,
            spent_category=s_sav, amount=Decimal('50000.00'), transaction_date=date(2026, 9, 15),
        )
        # Transfer after begin_date: +60,000, reversal: -15,000 -> net +45,000 + 10,000 starting = 55,000
        Transaction.objects.create(
            user=self.user, kind='transfer', account=self.mpesa, to_account=self.sacco,
            spent_category=s_sav, amount=Decimal('60000.00'), transaction_date=date(2026, 11, 1),
        )
        Transaction.objects.create(
            user=self.user, kind='transfer', account=self.sacco, to_account=self.mpesa,
            spent_category=s_sav, amount=Decimal('15000.00'), transaction_date=date(2026, 12, 5),
            is_savings_reversal=True,
        )

        report = compute_financial_health_report(
            self.user, months=3, goal_id=goal.id, reference_date=ref
        )
        g_data = report['target']['saved_goals'][0]
        self.assertEqual(g_data['current_saved'], 55000.0)
        self.assertEqual(g_data['remaining_amount'], 45000.0)
        self.assertEqual(g_data['pace_status'], 'Ahead')
        self.assertEqual(report['target']['goal_amount'], 45000.0)

    def test_deeper_behavioural_signals(self):
        ref = date(2026, 12, 30)
        # Income on Dec 1 (100,000)
        Transaction.objects.create(
            user=self.user, kind='income', account=self.mpesa,
            amount=Decimal('100000.00'), transaction_date=date(2026, 12, 1),
        )
        # 5 small recurring wants expenses in evening (4x 1,000) + 1 within 3 days of payday
        for day_offset, t_time, amt in (
            (1, time(19, 30), '1000.00'),
            (2, time(20, 0), '1000.00'),
            (8, time(20, 15), '1000.00'),
            (10, time(21, 0), '1000.00'),
            (12, time(10, 0), '500.00'),
        ):
            Transaction.objects.create(
                user=self.user, kind='expense', account=self.mpesa,
                spent_category=self.s_wants, amount=Decimal(amt),
                transaction_date=date(2026, 12, 1 + day_offset),
                transaction_time=t_time,
            )
        # 1 huge one-off spike on Dec 20
        Transaction.objects.create(
            user=self.user, kind='expense', account=self.mpesa,
            spent_category=self.s_needs, amount=Decimal('45000.00'),
            transaction_date=date(2026, 12, 20),
            transaction_time=time(14, 0),
        )

        report = compute_financial_health_report(self.user, months=3, reference_date=ref)
        tod = report['behaviour']['time_of_day']
        self.assertEqual(tod['timed_count'], 6)
        self.assertEqual(tod['timed_pct_of_expenses'], 100.0)

        drawdown = report['behaviour']['post_inflow_drawdown']
        self.assertEqual(drawdown['inflows_analyzed'], 1)
        self.assertEqual(drawdown['pct_3d'], 2.0)  # 2,000 / 100,000 = 2.0%

        sl = report['behaviour']['spikes_and_leaks']
        self.assertEqual(len(sl['one_off_spikes']), 1)
        self.assertEqual(sl['one_off_spikes'][0]['amount'], 45000.0)
        self.assertGreater(sl['normalized_monthly_surplus'], report['snapshot']['monthly_surplus'])
        self.assertTrue(any(lk['name'] == 'Dining Out' for lk in sl['recurring_leaks']))
