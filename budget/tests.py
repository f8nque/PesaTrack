import calendar
import io
import json
from datetime import date, timedelta
from decimal import Decimal
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from .excel import build_xlsx, parse_xlsx
from .models import (
    Account, BudgetGroupCategory, BudgetCategory, SpentCategory,
    Creditor, Debt, RevenueSource, Transaction, Budget, BudgetItem
)
from .reporting import compute_weekly_executive_summary
from .services import (
    CATEGORY_TEMPLATE_HEADERS, compute_account_insights, compute_creditor_analysis,
    compute_debt_analysis, compute_revenue_analysis, compute_summary,
    reconcile_account_balance, resolve_default_account, resolve_or_create_revenue_source
)


class BudgetArchitectureTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='testuser', password='password123')
        self.client.force_login(self.user)
        self.today = timezone.localdate()

    def test_three_tier_categories(self):
        # 1. Budget Grouping Category (e.g. UPKEEP, priority 1)
        res_group = self.client.post('/categories/save/', {
            'tier': 'grouping',
            'name': 'UPKEEP',
            'priority': 1,
        })
        self.assertEqual(res_group.status_code, 302)
        group = BudgetGroupCategory.objects.get(user=self.user, name='UPKEEP')
        self.assertEqual(group.priority, 1)

        # 2. Budget Category (e.g. Shopping, type needs, linked to UPKEEP)
        res_bcat = self.client.post('/categories/save/', {
            'tier': 'budget',
            'name': 'Shopping',
            'grouping': group.id,
            'category_type': 'needs',
            'is_active': 'on',
            'is_active_submitted': '1',
        })
        self.assertEqual(res_bcat.status_code, 302)
        bcat = BudgetCategory.objects.get(user=self.user, name='Shopping')
        self.assertEqual(bcat.grouping.name, 'UPKEEP')
        self.assertEqual(bcat.category_type, 'needs')

        # 3. Spent Category (e.g. supermarket, MEAT, milk linked to Shopping)
        for cat_name in ['supermarket', 'MEAT', 'milk']:
            res_scat = self.client.post('/categories/save/', {
                'tier': 'spent',
                'name': cat_name,
                'budget_category': bcat.id,
                'is_active': 'on',
                'is_active_submitted': '1',
            })
            self.assertEqual(res_scat.status_code, 302)
            scat = SpentCategory.objects.get(user=self.user, name=cat_name)
            self.assertEqual(scat.budget_category.name, 'Shopping')
            self.assertIn('UPKEEP > Shopping', scat.full_path)

    def test_budget_creation_and_computed_values(self):
        Account.objects.create(
            user=self.user, name='Cash', kind='cash', opening_balance=Decimal('50000.00'), is_default=True
        )
        group = BudgetGroupCategory.objects.create(user=self.user, name='UPKEEP', priority=1)
        bcat = BudgetCategory.objects.create(user=self.user, grouping=group, name='Shopping', category_type='needs')
        scat = SpentCategory.objects.create(user=self.user, budget_category=bcat, name='MEAT')

        # 1. Create a Budget
        res_budget = self.client.post('/budget/save/', {
            'name': 'November 2026 Budget',
            'description': 'Family monthly living expenses',
            'start_date': str(self.today.replace(day=1)),
            'end_date': str(self.today.replace(day=28)),
            'allocated_amount': '50000.00',
        })
        self.assertEqual(res_budget.status_code, 302)
        budget = Budget.objects.get(user=self.user, name='November 2026 Budget')
        self.assertEqual(float(budget.allocated_amount), 50000.0)
        self.assertEqual(float(budget.total_item_planned), 0.0)

        # 2. Create Budget Item
        res_item = self.client.post('/budget/item/save/', {
            'budget': budget.id,
            'budget_category': bcat.id,
            'amount': '15000.00',
            'reason': 'Initial planned allocation for meat and groceries',
        })
        self.assertEqual(res_item.status_code, 302)
        item = BudgetItem.objects.get(budget=budget, budget_category=bcat)
        self.assertEqual(item.reason, 'Initial planned allocation for meat and groceries')

        # 3. Verify computed values on Budget
        self.assertEqual(float(budget.allocated_amount), 50000.0)
        self.assertEqual(float(budget.total_item_planned), 15000.0)
        self.assertEqual(float(budget.unallocated_amount), 35000.0)

        # 4. Record spend on spent category
        res_tx = self.client.post('/today/save/', {
            'amount': '2500.00',
            'category': scat.id,
            'date': str(self.today),
            'narrative': 'Butchery meat purchase',
        })
        self.assertEqual(res_tx.status_code, 302)

        # Verify summary reflects allocated budget, computed planned items, and actual spent
        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['allocated_budget'], 50000.0)
        self.assertEqual(summary['planned'], 15000.0)
        self.assertEqual(summary['budget'][0]['actual'], 2500.0)
        self.assertEqual(summary['budget'][0]['grouping_priority'], 1)

    def test_budget_plan_defaults_to_current_period_and_top_on_overlap(self):
        # Future month budget (e.g. next month) and current period budget
        next_month_start = (self.today.replace(day=1) + timedelta(days=32)).replace(day=1)
        next_month_end = (next_month_start + timedelta(days=31)).replace(day=1) - timedelta(days=1)

        cur_start = self.today.replace(day=1)
        cur_end = next_month_start - timedelta(days=1)

        Budget.objects.create(
            user=self.user,
            name='Next Month Budget',
            start_date=next_month_start,
            end_date=next_month_end,
            allocated_amount=Decimal('60000.00'),
        )
        current_b = Budget.objects.create(
            user=self.user,
            name='Current Month Budget',
            start_date=cur_start,
            end_date=cur_end,
            allocated_amount=Decimal('50000.00'),
        )

        # Even though Next Month Budget has a newer start_date, /budget/ picks Current Month Budget
        res = self.client.get('/budget/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context['current_budget'].id, current_b.id)

        # If another budget overlaps today (with later start_date or newer id), pick the top 1
        overlap_b = Budget.objects.create(
            user=self.user,
            name='Overlap Budget Top',
            start_date=self.today,
            end_date=cur_end,
            allocated_amount=Decimal('25000.00'),
        )
        res_overlap = self.client.get('/budget/')
        self.assertEqual(res_overlap.status_code, 200)
        self.assertEqual(res_overlap.context['current_budget'].id, overlap_b.id)

    def test_dashboard_picks_most_recent_budget_containing_current_date(self):
        group = BudgetGroupCategory.objects.create(user=self.user, name='UPKEEP', priority=1)
        bcat = BudgetCategory.objects.create(user=self.user, grouping=group, name='Food', category_type='needs')
        scat = SpentCategory.objects.create(user=self.user, budget_category=bcat, name='Groceries')
        cash = Account.objects.create(
            user=self.user, name='Cash', kind='cash', opening_balance=Decimal('50000.00'), is_default=True
        )

        # 1. Expired budget and future budget must be ignored
        expired_b = Budget.objects.create(
            user=self.user,
            name='Expired Budget',
            start_date=self.today - timedelta(days=20),
            end_date=self.today - timedelta(days=1),
            allocated_amount=Decimal('10000.00'),
        )
        BudgetItem.objects.create(budget=expired_b, budget_category=bcat, amount=Decimal('5000.00'))

        future_b = Budget.objects.create(
            user=self.user,
            name='Future Budget',
            start_date=self.today + timedelta(days=2),
            end_date=self.today + timedelta(days=30),
            allocated_amount=Decimal('40000.00'),
        )
        BudgetItem.objects.create(budget=future_b, budget_category=bcat, amount=Decimal('20000.00'))

        res_none = self.client.get('/dashboard/')
        self.assertEqual(res_none.status_code, 200)
        self.assertIsNone(res_none.context['s']['budget_id'])

        # 2. Cross-month budget (started last month, ends in future) IS picked
        cross_start = self.today - timedelta(days=35)
        cross_end = self.today + timedelta(days=5)
        cross_b = Budget.objects.create(
            user=self.user,
            name='Cross-Month Budget',
            start_date=cross_start,
            end_date=cross_end,
            allocated_amount=Decimal('30000.00'),
        )
        BudgetItem.objects.create(budget=cross_b, budget_category=bcat, amount=Decimal('12000.00'))
        Transaction.objects.create(
            user=self.user, kind='expense', account=cash, spent_category=scat,
            amount=Decimal('1500.00'), transaction_date=cross_start + timedelta(days=1),
            description='Last month spend in cross budget', is_active=True,
        )

        res_cross = self.client.get('/dashboard/')
        self.assertEqual(res_cross.status_code, 200)
        self.assertEqual(res_cross.context['s']['budget_id'], cross_b.id)
        self.assertEqual(res_cross.context['s']['budget'][0]['actual'], 1500.0)
        self.assertContains(res_cross, 'Cross-Month Budget')

        # 3. A more recent active budget covering today wins over the older active one
        recent_b = Budget.objects.create(
            user=self.user,
            name='Recent Active Budget',
            start_date=self.today - timedelta(days=2),
            end_date=self.today + timedelta(days=10),
            allocated_amount=Decimal('25000.00'),
        )
        BudgetItem.objects.create(budget=recent_b, budget_category=bcat, amount=Decimal('8000.00'))

        res_recent = self.client.get('/dashboard/')
        self.assertEqual(res_recent.status_code, 200)
        self.assertEqual(res_recent.context['s']['budget_id'], recent_b.id)
        self.assertEqual(res_recent.context['s']['budget'][0]['actual'], 0.0)

        # 4. Same start_date tiebreaker: newest (highest id) wins
        newer_same_start = Budget.objects.create(
            user=self.user,
            name='Newest Same-Start Budget',
            start_date=self.today - timedelta(days=2),
            end_date=self.today + timedelta(days=15),
            allocated_amount=Decimal('28000.00'),
        )
        BudgetItem.objects.create(budget=newer_same_start, budget_category=bcat, amount=Decimal('9000.00'))

        res_tie = self.client.get('/dashboard/')
        self.assertEqual(res_tie.status_code, 200)
        self.assertEqual(res_tie.context['s']['budget_id'], newer_same_start.id)

    def test_restrict_one_entry_per_category_and_date(self):
        cash = Account.objects.create(
            user=self.user, name='Cash', kind='cash', opening_balance=Decimal('10000.00'), is_default=True
        )
        mpesa = Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('10000.00')
        )
        group = BudgetGroupCategory.objects.create(user=self.user, name='UPKEEP', priority=1)
        bcat = BudgetCategory.objects.create(user=self.user, grouping=group, name='Shopping', category_type='needs')
        scat1 = SpentCategory.objects.create(user=self.user, budget_category=bcat, name='MEAT')
        scat2 = SpentCategory.objects.create(user=self.user, budget_category=bcat, name='MILK')

        # 1. Create first transaction for scat1 on self.today with Cash
        self.client.post('/today/save/', {
            'amount': '150.00',
            'account': cash.id,
            'category': scat1.id,
            'date': str(self.today),
            'narrative': 'First meat purchase',
        })
        tx1 = Transaction.objects.get(user=self.user, spent_category=scat1, transaction_date=self.today, account=cash)

        # 2. Duplicate attempt on same date, same category, and SAME account must be rejected
        res_dup = self.client.post('/today/save/', {
            'amount': '200.00',
            'account': cash.id,
            'category': scat1.id,
            'date': str(self.today),
            'narrative': 'Duplicate meat purchase',
        }, follow=True)
        self.assertContains(res_dup, 'already exists')
        self.assertEqual(
            Transaction.objects.filter(
                user=self.user, spent_category=scat1, transaction_date=self.today, account=cash, is_active=True
            ).count(),
            1
        )

        # 2b. Same category and same date on a DIFFERENT account (M-Pesa) IS allowed
        res_diff_acct = self.client.post('/today/save/', {
            'amount': '250.00',
            'account': mpesa.id,
            'category': scat1.id,
            'date': str(self.today),
            'narrative': 'Meat purchase via M-Pesa',
        }, follow=True)
        self.assertEqual(res_diff_acct.status_code, 200)
        self.assertEqual(
            Transaction.objects.filter(
                user=self.user, spent_category=scat1, transaction_date=self.today, is_active=True
            ).count(),
            2
        )

        # Verify today view recorded_map_json includes account_id
        recorded_map = json.loads(res_diff_acct.context['recorded_map_json'])
        today_entries = recorded_map.get(str(self.today), [])
        self.assertTrue(any(e['cat_id'] == scat1.id and e['account_id'] == cash.id for e in today_entries))
        self.assertTrue(any(e['cat_id'] == scat1.id and e['account_id'] == mpesa.id for e in today_entries))

        # 3. Different category on same date and same account is allowed
        self.client.post('/today/save/', {
            'amount': '80.00',
            'account': cash.id,
            'category': scat2.id,
            'date': str(self.today),
            'narrative': 'Milk purchase',
        })
        self.assertTrue(Transaction.objects.filter(user=self.user, spent_category=scat2, transaction_date=self.today).exists())

        # 4. Same category on different date is allowed
        other_date = str(self.today.replace(day=self.today.day - 1 if self.today.day > 1 else 28))
        self.client.post('/today/save/', {
            'amount': '120.00',
            'account': cash.id,
            'category': scat1.id,
            'date': other_date,
            'narrative': 'Meat purchase other date',
        })
        self.assertTrue(Transaction.objects.filter(user=self.user, spent_category=scat1, transaction_date=other_date).exists())

        # 5. Editing non-category field (amount) on tx1 succeeds without duplicate error
        self.client.post('/today/save/', {
            'id': tx1.id,
            'amount': '175.00',
            'account': cash.id,
            'category': scat1.id,
            'date': str(self.today),
            'narrative': 'First meat purchase',
            'is_active': 'on',
        })
        tx1.refresh_from_db()
        self.assertEqual(float(tx1.amount), 175.0)

        # 6. Deactivating tx1 allows a new active entry for scat1 on self.today for Cash
        self.client.post(f'/transactions/{tx1.id}/toggle/')
        tx1.refresh_from_db()
        self.assertFalse(tx1.is_active)

        self.client.post('/today/save/', {
            'amount': '220.00',
            'account': cash.id,
            'category': scat1.id,
            'date': str(self.today),
            'narrative': 'New active meat purchase after deactivating old one',
        })
        self.assertEqual(
            Transaction.objects.filter(
                user=self.user, spent_category=scat1, transaction_date=self.today, account=cash, is_active=True
            ).count(),
            1
        )

        # 7. Reactivating tx1 now fails because another active entry exists for Cash
        res_reactivate = self.client.post(f'/transactions/{tx1.id}/toggle/', follow=True)
        self.assertContains(res_reactivate, 'already exists')
        tx1.refresh_from_db()
        self.assertFalse(tx1.is_active)

    def test_add_charge_and_transactions_edit(self):
        cash = Account.objects.create(
            user=self.user, name='Cash', kind='cash', opening_balance=Decimal('1000.00'), is_default=True
        )
        mpesa = Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('500.00')
        )
        group = BudgetGroupCategory.objects.create(user=self.user, name='UPKEEP', priority=1)
        bcat = BudgetCategory.objects.create(user=self.user, grouping=group, name='Shopping', category_type='needs')
        scat_meat = SpentCategory.objects.create(user=self.user, budget_category=bcat, name='MEAT')
        scat_milk = SpentCategory.objects.create(user=self.user, budget_category=bcat, name='MILK')

        # Record initial spend of 300 on Cash for MEAT
        self.client.post('/today/save/', {
            'amount': '300.00',
            'account': cash.id,
            'category': scat_meat.id,
            'date': str(self.today),
            'narrative': 'Beef',
        })
        tx = Transaction.objects.get(user=self.user, spent_category=scat_meat, account=cash)
        self.assertEqual(float(cash.balance), 700.0)

        # Verify + Charge and Edit buttons render on Today and Transactions pages
        res_today = self.client.get('/')
        self.assertContains(res_today, '+ Charge')
        res_txs = self.client.get(f'/transactions/?date={self.today.isoformat()}')
        self.assertContains(res_txs, '+ Charge')
        self.assertContains(res_txs, 'openEditTxModal')

        # 1. Add additional charge of 150 with note -> total becomes 450, Cash balance becomes 550
        res_charge = self.client.post(f'/transactions/{tx.id}/add-charge/', {
            'amount': '150.00',
            'note': 'Bones',
            'next': '/',
        }, follow=True)
        self.assertEqual(res_charge.status_code, 200)
        tx.refresh_from_db()
        self.assertEqual(float(tx.amount), 450.0)
        self.assertEqual(tx.description, 'Beef; Bones')
        self.assertEqual(float(cash.balance), 550.0)

        # 2. Adding charge exceeding remaining balance (550) is rejected
        res_over = self.client.post(f'/transactions/{tx.id}/add-charge/', {
            'amount': '600.00',
            'next': '/transactions/',
        }, follow=True)
        self.assertContains(res_over, 'exceeds available balance')
        tx.refresh_from_db()
        self.assertEqual(float(tx.amount), 450.0)

        # 3. Edit transaction from Transactions page (change category to MILK, amount to 200, account to M-Pesa)
        month_str = self.today.strftime('%Y-%m')
        res_edit = self.client.post(f'/transactions/{tx.id}/edit/', {
            'kind': 'expense',
            'transaction_date': str(self.today),
            'account': mpesa.id,
            'category': scat_milk.id,
            'amount': '200.00',
            'fee': '10.00',
            'description': 'Fresh Milk',
            'is_active': 'on',
            'next': f'/transactions/?month={month_str}',
        }, follow=True)
        self.assertEqual(res_edit.status_code, 200)
        tx.refresh_from_db()
        self.assertEqual(tx.account_id, mpesa.id)
        self.assertEqual(tx.spent_category_id, scat_milk.id)
        self.assertEqual(float(tx.amount), 200.0)
        self.assertEqual(float(tx.fee), 10.0)
        self.assertEqual(tx.description, 'Fresh Milk')
        # Cash restored to 1000, M-Pesa deducted 210 -> 290
        self.assertEqual(float(cash.balance), 1000.0)
        self.assertEqual(float(mpesa.balance), 290.0)

        # 4. Deactivating via edit prevents add-charge
        self.client.post(f'/transactions/{tx.id}/edit/', {
            'kind': 'expense',
            'transaction_date': str(self.today),
            'account': mpesa.id,
            'category': scat_milk.id,
            'amount': '200.00',
            'fee': '10.00',
            'description': 'Fresh Milk',
            'next': f'/transactions/?month={month_str}',
        })
        tx.refresh_from_db()
        self.assertFalse(tx.is_active)
        self.assertEqual(float(mpesa.balance), 500.0)

        res_inactive_charge = self.client.post(f'/transactions/{tx.id}/add-charge/', {
            'amount': '50.00',
            'next': '/',
        }, follow=True)
        self.assertContains(res_inactive_charge, 'Cannot add charge to deactivated')

        # 5. Editing to conflict with an existing active (date, category, account) is rejected
        self.client.post('/today/save/', {
            'amount': '90.00',
            'account': mpesa.id,
            'category': scat_milk.id,
            'date': str(self.today),
            'narrative': 'Other milk',
        })
        res_edit_dup = self.client.post(f'/transactions/{tx.id}/edit/', {
            'kind': 'expense',
            'transaction_date': str(self.today),
            'account': mpesa.id,
            'category': scat_milk.id,
            'amount': '100.00',
            'is_active': 'on',
            'next': f'/transactions/?month={month_str}',
        }, follow=True)
        self.assertContains(res_edit_dup, 'already exists')
        tx.refresh_from_db()
        self.assertFalse(tx.is_active)


class BankingAccountArchitectureTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='bankuser', password='password123')
        self.client.force_login(self.user)
        self.today = timezone.localdate()

    def test_account_type_and_opening_balance_as_of_date(self):
        self.client.post('/accounts/save/', {
            'name': 'M-Pesa Wallet',
            'kind': 'mpesa',
            'opening_balance': '5000.00',
            'as_of_date': str(self.today),
        })
        acct = Account.objects.get(user=self.user, name='M-Pesa Wallet')
        self.assertEqual(acct.kind, 'mpesa')
        self.assertEqual(float(acct.balance), 5000.0)
        self.assertEqual(acct.as_of_date, self.today)

        # Verify opening balance does NOT inflate "Income" analytics for the month
        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['income'], 0.0)
        self.assertEqual(summary['total_balance'], 5000.0)

    def test_manual_balance_adjustment_reconciliation(self):
        acct = Account.objects.create(
            user=self.user,
            name='KCB Bank',
            kind='bank',
            opening_balance=Decimal('5000.00'),
        )

        # 1. Reconcile with actual balance 4,950 (deficit of 50)
        tx1, diff1, bal1 = reconcile_account_balance(
            self.user, acct, '4950.00', notes='Reconciled with KCB mobile banking SMS'
        )
        self.assertEqual(float(diff1), -50.0)
        self.assertEqual(float(bal1), 4950.0)
        self.assertEqual(tx1.kind, 'adjustment')
        self.assertEqual(tx1.adjustment_type, 'debit')

        # 2. Reconcile is silent: Does NOT inflate Income or Expense budget analytics
        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['income'], 0.0)
        self.assertEqual(summary['spent'], 0.0)

        # 3. Reconcile surplus: actual balance is 5,050 (diff: +100)
        tx2, diff2, bal2 = reconcile_account_balance(
            self.user, acct, '5050.00', notes='Unrecorded cash deposit'
        )
        self.assertEqual(float(diff2), 100.0)
        self.assertEqual(float(bal2), 5050.0)
        self.assertEqual(tx2.adjustment_type, 'credit')

        # 4. Reconcile when balances match: no new transaction created
        tx3, diff3, bal3 = reconcile_account_balance(self.user, acct, '5050.00')
        self.assertIsNone(tx3)
        self.assertEqual(diff3, 0)
        self.assertEqual(float(bal3), 5050.0)

    def test_minimum_balance_low_balance_alert(self):
        acct = Account.objects.create(
            user=self.user,
            name='M-Pesa Working Account',
            kind='mpesa',
            opening_balance=Decimal('1500.00'),
            minimum_balance=Decimal('1000.00'),
        )
        self.assertFalse(acct.is_low_balance)

        # Spend 700 -> balance becomes 800 (< 1000)
        self.client.post('/transactions/add/', {
            'account': acct.id,
            'kind': 'expense',
            'amount': '700.00',
            'transaction_date': str(self.today),
            'description': 'Supplies',
        })
        self.assertEqual(float(acct.balance), 800.0)
        self.assertTrue(acct.is_low_balance)

    def test_account_to_account_transfers_and_tariffs(self):
        bank = Account.objects.create(user=self.user, name='Bank', kind='bank', opening_balance=Decimal('10000.00'))
        mpesa = Account.objects.create(user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('2000.00'))

        # Transfer 3,000 from Bank to M-Pesa with a 25 KES tariff
        self.client.post('/accounts/transfer/', {
            'from_account': bank.id,
            'to_account': mpesa.id,
            'amount': '3000.00',
            'fee': '25.00',
            'transaction_date': str(self.today),
            'narrative': 'Move float from Bank to M-Pesa',
        })

        # Bank deducted: 3000 + 25 = 3025 -> 10000 - 3025 = 6975
        self.assertEqual(float(bank.balance), 6975.0)
        # M-Pesa credited: 3000 -> 2000 + 3000 = 5000
        self.assertEqual(float(mpesa.balance), 5000.0)

        # Transfer does NOT count as Income or Expense in budget summary
        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['income'], 0.0)
        self.assertEqual(summary['spent'], 0.0)
        self.assertEqual(summary['fees'], 25.0)

    def test_default_account_quick_select(self):
        # First account automatically becomes default
        self.client.post('/accounts/save/', {'name': 'M-Pesa', 'kind': 'mpesa'})
        a1 = Account.objects.get(user=self.user, name='M-Pesa')
        self.assertTrue(a1.is_default)

        # Second account created with is_default=on switches default
        self.client.post('/accounts/save/', {'name': 'Equity Bank', 'kind': 'bank', 'is_default': 'on'})
        a2 = Account.objects.get(user=self.user, name='Equity Bank')
        a1.refresh_from_db()
        self.assertTrue(a2.is_default)
        self.assertFalse(a1.is_default)

        # Explicit set_default action
        self.client.post(f'/accounts/{a1.id}/set-default/')
        a1.refresh_from_db()
        a2.refresh_from_db()
        self.assertTrue(a1.is_default)
        self.assertFalse(a2.is_default)

    def test_archive_and_hide_account(self):
        acct = Account.objects.create(
            user=self.user, name='Old Closed Till', kind='mpesa', opening_balance=Decimal('500.00')
        )
        self.client.post('/transactions/add/', {
            'account': acct.id,
            'kind': 'expense',
            'amount': '200.00',
            'transaction_date': str(self.today),
        })

        # Archive account
        self.client.post(f'/accounts/{acct.id}/archive/')
        acct.refresh_from_db()
        self.assertTrue(acct.is_archived)

        # Default /accounts/ hides archived accounts from active section unless ?show_archived=1
        res_list = self.client.get('/accounts/')
        self.assertNotIn(acct, res_list.context['active_accounts'])

        res_all = self.client.get('/accounts/?show_archived=1')
        self.assertIn(acct, res_all.context['archived_accounts'])

        # Historical transactions preserved
        self.assertTrue(Transaction.objects.filter(user=self.user, account=acct).exists())

        # Unarchive
        self.client.post(f'/accounts/{acct.id}/unarchive/')
        acct.refresh_from_db()
        self.assertFalse(acct.is_archived)

    def test_sub_accounts_and_pots(self):
        parent = Account.objects.create(
            user=self.user, name='M-Pesa Primary', kind='mpesa', opening_balance=Decimal('12000.00')
        )
        Account.objects.create(
            user=self.user, name='M-Shwari Lock Savings', kind='mpesa',
            parent=parent, is_pot=True, opening_balance=Decimal('30000.00')
        )
        self.assertEqual(float(parent.balance), 12000.0)
        self.assertEqual(float(parent.total_balance), 42000.0)
        self.assertEqual(parent.sub_accounts.filter(is_archived=False).count(), 1)

    def test_account_insights(self):
        acct = Account.objects.create(
            user=self.user, name='M-Pesa Wallet', kind='mpesa', opening_balance=Decimal('10000.00')
        )
        group = BudgetGroupCategory.objects.create(user=self.user, name='LIVING', priority=1)
        bcat = BudgetCategory.objects.create(user=self.user, grouping=group, name='Groceries', category_type='needs')
        scat = SpentCategory.objects.create(user=self.user, budget_category=bcat, name='Supermarket')

        Transaction.objects.create(
            user=self.user, account=acct, kind='income', amount=Decimal('25000.00'), transaction_date=self.today
        )
        Transaction.objects.create(
            user=self.user, account=acct, kind='expense', spent_category=scat,
            amount=Decimal('4500.00'), fee=Decimal('23.00'),
            transaction_date=self.today, description='Monthly groceries'
        )

        insights = compute_account_insights(acct, month_str=self.today.strftime('%Y-%m'), timeframe='month')
        self.assertEqual(insights['inflow']['income'], 25000.0)
        self.assertEqual(insights['outflow']['expenses'], 4500.0)
        self.assertEqual(insights['outflow']['fees'], 23.0)
        self.assertGreater(insights['average_daily_spend'], 0)
        self.assertEqual(len(insights['top_categories']), 1)
        self.assertEqual(insights['top_categories'][0]['name'], 'Supermarket')


class DjangoTemplateWebViewsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='webuser', password='password123')
        self.today = timezone.localdate()

    def test_auth_redirects_and_login_register(self):
        # Unauthenticated root redirects to /login/
        res = self.client.get('/')
        self.assertEqual(res.status_code, 302)
        self.assertIn('/login/', res.url)

        # Register a new user via template view
        res_reg = self.client.post('/register/', {'username': 'newuser', 'password': 'secret123'})
        self.assertRedirects(res_reg, '/')
        self.assertTrue(User.objects.filter(username='newuser').exists())

        # Logout
        res_out = self.client.post('/logout/')
        self.assertRedirects(res_out, '/login/')

        # Login with existing user
        res_in = self.client.post('/login/', {'username': 'webuser', 'password': 'password123'})
        self.assertRedirects(res_in, '/')

    def test_all_pages_render_and_workflows_work(self):
        self.client.force_login(self.user)

        # 1. Categories: create grouping -> budget category -> spent category
        self.client.post('/categories/save/', {'tier': 'grouping', 'name': 'UPKEEP', 'priority': '1'})
        grp = BudgetGroupCategory.objects.get(user=self.user, name='UPKEEP')

        self.client.post('/categories/save/', {
            'tier': 'budget',
            'name': 'Shopping',
            'grouping': grp.id,
            'category_type': 'needs',
            'is_active': 'on',
            'is_active_submitted': '1',
        })
        bcat = BudgetCategory.objects.get(user=self.user, name='Shopping')

        self.client.post('/categories/save/', {
            'tier': 'spent',
            'name': 'MEAT',
            'budget_category': bcat.id,
            'is_active': 'on',
            'is_active_submitted': '1',
        })
        scat = SpentCategory.objects.get(user=self.user, name='MEAT')

        res_cats = self.client.get('/categories/?tab=spent')
        self.assertEqual(res_cats.status_code, 200)
        self.assertContains(res_cats, 'MEAT')

        # 2. Accounts: create two accounts, transfer, reconcile, insights
        self.client.post('/accounts/save/', {
            'name': 'KCB Bank',
            'kind': 'bank',
            'opening_balance': '10000.00',
            'as_of_date': str(self.today),
        })
        self.client.post('/accounts/save/', {
            'name': 'M-Pesa',
            'kind': 'mpesa',
            'opening_balance': '2000.00',
            'as_of_date': str(self.today),
            'is_default': 'on',
        })
        bank = Account.objects.get(user=self.user, name='KCB Bank')
        mpesa = Account.objects.get(user=self.user, name='M-Pesa')
        self.assertTrue(mpesa.is_default)

        self.client.post('/accounts/transfer/', {
            'from_account': bank.id,
            'to_account': mpesa.id,
            'amount': '3000.00',
            'fee': '25.00',
            'transaction_date': str(self.today),
            'narrative': 'Top up M-Pesa',
        })
        self.assertEqual(float(bank.balance), 6975.0)
        self.assertEqual(float(mpesa.balance), 5000.0)

        self.client.post(f'/accounts/{mpesa.id}/reconcile/', {
            'actual_balance': '4950.00',
            'date': str(self.today),
            'notes': 'SMS check',
        })
        self.assertEqual(float(mpesa.balance), 4950.0)

        res_ins = self.client.get(f'/accounts/?insights={mpesa.id}&timeframe=month')
        self.assertEqual(res_ins.status_code, 200)
        self.assertContains(res_ins, 'M-Pesa Insights')

        # 3. Today's Spends: create spend and verify duplicate prevention
        self.client.post('/today/save/', {
            'date': str(self.today),
            'account': mpesa.id,
            'category': scat.id,
            'amount': '500.00',
            'narrative': 'Beef stew',
        })
        res_today = self.client.get('/')
        self.assertEqual(res_today.status_code, 200)
        self.assertContains(res_today, 'Beef stew')
        self.assertEqual(Transaction.objects.filter(user=self.user, spent_category=scat, is_active=True).count(), 1)

        # Duplicate on same date + category is rejected
        self.client.post('/today/save/', {
            'date': str(self.today),
            'account': mpesa.id,
            'category': scat.id,
            'amount': '200.00',
            'narrative': 'Duplicate beef',
        })
        self.assertEqual(Transaction.objects.filter(user=self.user, spent_category=scat, is_active=True).count(), 1)

        # 4. Transactions page
        self.client.post('/transactions/add/', {
            'kind': 'income',
            'account': bank.id,
            'amount': '25000.00',
            'transaction_date': str(self.today),
            'description': 'Salary',
        })
        res_txs = self.client.get(f'/transactions/?date={self.today.isoformat()}')
        self.assertEqual(res_txs.status_code, 200)
        self.assertContains(res_txs, 'Salary')

        # 5. Budget Plan page
        self.client.post('/budget/save/', {
            'name': 'Monthly Plan',
            'description': 'Main plan',
            'start_date': str(self.today.replace(day=1)),
            'end_date': str(self.today.replace(day=28)),
            'allocated_amount': '30000.00',
        })
        b = Budget.objects.get(user=self.user, name='Monthly Plan')
        self.client.post('/budget/item/save/', {
            'budget': b.id,
            'budget_category': bcat.id,
            'amount': '5000.00',
            'reason': 'Groceries budget',
        })
        res_budget = self.client.get(f'/budget/?budget={b.id}')
        self.assertEqual(res_budget.status_code, 200)
        self.assertContains(res_budget, 'Monthly Plan')
        self.assertContains(res_budget, 'Groceries budget')

        # 6. Dashboard page
        res_dash = self.client.get('/dashboard/')
        self.assertEqual(res_dash.status_code, 200)
        self.assertContains(res_dash, 'Shopping')

        # 7. Debts page
        self.client.post('/debts/add/', {
            'name': 'Car Loan',
            'principal': '100000.00',
            'interest_rate': '10.00',
            'min_payment': '5000.00',
        })
        debt = Debt.objects.get(user=self.user, name='Car Loan')
        self.client.post(f'/debts/{debt.id}/repay/', {
            'account': bank.id,
            'amount': '5000.00',
        })
        res_debts = self.client.get('/debts/')
        self.assertEqual(res_debts.status_code, 200)
        self.assertContains(res_debts, 'Car Loan')
        self.assertEqual(float(debt.balance), 95000.0)


class DebtSectionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='debtuser', password='password123')
        self.client.force_login(self.user)
        self.today = timezone.localdate()

    def test_transactions_and_creditors_in_navigation(self):
        res = self.client.get('/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'href="/transactions/"')
        self.assertContains(res, 'href="/creditors/"')

    def test_debtor_account_check_if_exists_otherwise_register(self):
        # Initially does not exist
        res_chk1 = self.client.get('/debts/accounts/check/?name=KCB+Loan')
        self.assertEqual(res_chk1.status_code, 200)
        self.assertFalse(res_chk1.json()['exists'])

        # Register debtor account
        self.client.post('/debts/accounts/register/', {
            'name': 'KCB Loan',
            'account_number': 'LN-9001',
        })
        self.assertEqual(Account.objects.filter(user=self.user, kind='debtors', name='KCB Loan').count(), 1)

        # Live check now detects it
        res_chk2 = self.client.get('/debts/accounts/check/?name=kcb+loan')
        self.assertTrue(res_chk2.json()['exists'])
        self.assertEqual(res_chk2.json()['account']['name'], 'KCB Loan')

        # Re-registering same name (different case) does not create duplicate
        self.client.post('/debts/accounts/register/', {'name': 'kcb loan'})
        self.assertEqual(Account.objects.filter(user=self.user, kind='debtors').count(), 1)

        # Debtor account is excluded from default payment account resolution
        default_acct = resolve_default_account(self.user)
        self.assertNotEqual(default_acct.kind, 'debtors')

    def test_credit_registration_form_and_payments_and_analysis(self):
        bank = Account.objects.create(
            user=self.user, name='Equity Bank', kind='bank', opening_balance=Decimal('100000.00')
        )

        # 1. Register credit while creating a new debtor account inline
        self.client.post('/debts/add/', {
            'debtor_account_name': 'M-Shwari Loan',
            'registration_date': '2026-01-15',
            'principal': '20000.00',
            'service_date': '2026-03-15',
            'comment': 'Working capital top-up',
        })
        debtor_acct = Account.objects.get(user=self.user, name='M-Shwari Loan', kind='debtors')
        debt1 = Debt.objects.get(user=self.user, account=debtor_acct)
        self.assertEqual(debt1.name, 'M-Shwari Loan')
        self.assertEqual(str(debt1.registration_date), '2026-01-15')
        self.assertEqual(str(debt1.service_date), '2026-03-15')
        self.assertEqual(debt1.comment, 'Working capital top-up')

        # 2. Register a second credit in 2026 linking existing debtor account by name (no duplicate account)
        self.client.post('/debts/add/', {
            'debtor_account_name': 'm-shwari loan',
            'name': 'M-Shwari Second Loan',
            'registration_date': '2026-04-10',
            'principal': '10000.00',
            'service_date': '2026-06-10',
            'comment': 'April top-up',
        })
        self.assertEqual(Account.objects.filter(user=self.user, kind='debtors').count(), 1)

        # 3. Register a 2025 credit for a second debtor to test year filtering
        self.client.post('/debts/add/', {
            'debtor_account_name': 'SACCO Emergency',
            'registration_date': '2025-11-05',
            'principal': '50000.00',
            'service_date': '2026-11-05',
            'comment': '2025 emergency loan',
        })

        # 4. Record repayment transactions on the Payments page
        self.client.post('/debts/repay/', {
            'debt': debt1.id,
            'account': bank.id,
            'amount': '7500.00',
            'transaction_date': '2026-02-20',
            'comment': 'Feb installment',
            'next': '/debts/payments/',
        })
        self.client.post('/debts/repay/', {
            'debt': debt1.id,
            'account': bank.id,
            'amount': '5000.00',
            'transaction_date': '2026-04-25',
            'comment': 'April installment',
            'next': '/debts/payments/',
        })

        res_pay = self.client.get('/debts/payments/')
        self.assertEqual(res_pay.status_code, 200)
        self.assertContains(res_pay, 'Feb installment')
        self.assertContains(res_pay, 'April installment')

        debt1.refresh_from_db()
        self.assertEqual(float(debt1.balance), 7500.0)
        self.assertEqual(float(bank.balance), 87500.0)

        # 5. Debt Analysis: Debtors vs Months filterable by year
        analysis_2026 = compute_debt_analysis(self.user, year=2026)
        self.assertEqual(analysis_2026['selected_year'], 2026)
        self.assertIn(2025, analysis_2026['available_years'])
        self.assertEqual(analysis_2026['grand_year_taken'], 30000.0)
        self.assertEqual(analysis_2026['grand_year_paid'], 12500.0)

        mshwari_row = next(r for r in analysis_2026['rows'] if r['label'] == 'M-Shwari Loan')
        # Month 1 (Jan): taken 20000; Month 2 (Feb): paid 7500; Month 4 (Apr): taken 10000, paid 5000
        self.assertEqual(mshwari_row['months'][0]['taken'], 20000.0)
        self.assertEqual(mshwari_row['months'][1]['paid'], 7500.0)
        self.assertEqual(mshwari_row['months'][3]['taken'], 10000.0)
        self.assertEqual(mshwari_row['months'][3]['paid'], 5000.0)
        self.assertEqual(mshwari_row['balance'], 17500.0)

        # Filter to 2025 via HTTP
        res_2025 = self.client.get('/debts/analysis/?year=2025')
        self.assertEqual(res_2025.status_code, 200)
        self.assertContains(res_2025, 'SACCO Emergency')
        analysis_2025 = compute_debt_analysis(self.user, year=2025)
        self.assertEqual(analysis_2025['grand_year_taken'], 50000.0)
        self.assertEqual(analysis_2025['grand_year_paid'], 0.0)

    def test_repayment_cannot_exceed_remaining_and_settled_hidden_from_payment_dropdown(self):
        bank = Account.objects.create(
            user=self.user, name='Equity Bank', kind='bank', opening_balance=Decimal('100000.00')
        )
        debt_a = Debt.objects.create(
            user=self.user, name='Settled Loan', principal=Decimal('10000.00'), registration_date=self.today
        )
        debt_b = Debt.objects.create(
            user=self.user, name='Active Loan', principal=Decimal('15000.00'), registration_date=self.today
        )

        # Partial payment of 4,000 on debt_a -> 6,000 remaining
        self.client.post(f'/debts/{debt_a.id}/repay/', {
            'account': bank.id,
            'amount': '4000.00',
            'transaction_date': str(self.today),
        })
        self.assertEqual(debt_a.balance, Decimal('6000.00'))

        # Overpayment via inline endpoint is rejected
        res_over_inline = self.client.post(f'/debts/{debt_a.id}/repay/', {
            'account': bank.id,
            'amount': '6000.01',
            'transaction_date': str(self.today),
        }, follow=True)
        self.assertContains(res_over_inline, 'cannot exceed the remaining balance')
        self.assertEqual(debt_a.balance, Decimal('6000.00'))

        # Overpayment via Payments tab endpoint is rejected
        res_over_form = self.client.post('/debts/repay/', {
            'debt': debt_a.id,
            'account': bank.id,
            'amount': '7000.00',
            'transaction_date': str(self.today),
            'next': '/debts/payments/',
        }, follow=True)
        self.assertContains(res_over_form, 'cannot exceed the remaining balance')
        self.assertEqual(debt_a.balance, Decimal('6000.00'))

        # Pay exact remaining 6,000.00 -> debt_a is now settled
        self.client.post('/debts/repay/', {
            'debt': debt_a.id,
            'account': bank.id,
            'amount': '6000.00',
            'transaction_date': str(self.today),
            'next': '/debts/payments/',
        })
        self.assertEqual(debt_a.balance, Decimal('0.00'))

        # Further payment on settled debt is rejected
        res_settled = self.client.post(f'/debts/{debt_a.id}/repay/', {
            'account': bank.id,
            'amount': '100.00',
            'transaction_date': str(self.today),
        }, follow=True)
        self.assertContains(res_settled, 'already settled')
        self.assertEqual(debt_a.balance, Decimal('0.00'))

        # Payments page dropdown (#pay-debt) excludes settled debt_a, includes active debt_b
        res_payments = self.client.get('/debts/payments/')
        self.assertEqual(res_payments.status_code, 200)
        self.assertEqual([d.id for d in res_payments.context['unpaid_debts']], [debt_b.id])
        html = res_payments.content.decode('utf-8')
        pay_select_section = html.split('id="pay-debt"')[1].split('</select>')[0]
        self.assertNotIn(f'value="{debt_a.id}"', pay_select_section)
        self.assertIn(f'value="{debt_b.id}"', pay_select_section)

        # Credits tab hides inline payment form for settled debt_a, keeps it for active debt_b
        res_credits = self.client.get('/debts/')
        self.assertEqual(res_credits.status_code, 200)
        credits_html = res_credits.content.decode('utf-8')
        self.assertNotIn(f'/debts/{debt_a.id}/repay/', credits_html)
        self.assertIn(f'/debts/{debt_b.id}/repay/', credits_html)

        # Voiding & restoring a repayment cannot overpay a debt
        tx_first = Transaction.objects.filter(debt=debt_b).first()
        self.assertIsNone(tx_first)
        self.client.post('/debts/repay/', {
            'debt': debt_b.id,
            'account': bank.id,
            'amount': '8000.00',
            'transaction_date': str(self.today),
        })
        tx_8k = Transaction.objects.get(debt=debt_b, amount=Decimal('8000.00'))
        self.client.post(f'/transactions/{tx_8k.id}/toggle/')  # void 8,000
        self.client.post('/debts/repay/', {
            'debt': debt_b.id,
            'account': bank.id,
            'amount': '10000.00',
            'transaction_date': str(self.today),
        })
        res_restore = self.client.post(f'/transactions/{tx_8k.id}/toggle/', {
            'next': '/debts/payments/',
        }, follow=True)
        self.assertContains(res_restore, 'cannot exceed the remaining balance')
        tx_8k.refresh_from_db()
        self.assertFalse(tx_8k.is_active)
        self.assertEqual(debt_b.balance, Decimal('5000.00'))

        # When all debts are settled, payment dropdown is not shown
        self.client.post('/debts/repay/', {
            'debt': debt_b.id,
            'account': bank.id,
            'amount': '5000.00',
            'transaction_date': str(self.today),
        })
        res_all_settled = self.client.get('/debts/payments/')
        self.assertContains(res_all_settled, 'All registered credits are settled')
        self.assertNotIn('id="pay-debt"', res_all_settled.content.decode('utf-8'))

    def test_add_spend_and_edit_spend_insufficient_balance_and_dropdown(self):
        empty_acct = Account.objects.create(
            user=self.user, name='Empty Wallet', kind='cash', opening_balance=Decimal('0.00')
        )
        funded_acct = Account.objects.create(
            user=self.user, name='M-Pesa Spend', kind='mpesa', opening_balance=Decimal('1000.00'), is_default=True
        )
        group = BudgetGroupCategory.objects.create(user=self.user, name='LIVING', priority=1)
        bcat = BudgetCategory.objects.create(user=self.user, grouping=group, name='Food', category_type='needs')
        scat = SpentCategory.objects.create(user=self.user, budget_category=bcat, name='Lunch')

        # 0-balance account is excluded from Add Spend dropdown (#spend-account)
        res_today = self.client.get('/')
        self.assertEqual(res_today.status_code, 200)
        today_html = res_today.content.decode('utf-8')
        spend_select = today_html.split('id="spend-account"')[1].split('</select>')[0]
        self.assertNotIn(f'value="{empty_acct.id}"', spend_select)
        self.assertIn(f'value="{funded_acct.id}"', spend_select)

        # Cannot spend from 0-balance account
        res_empty = self.client.post('/today/save/', {
            'date': str(self.today),
            'account': empty_acct.id,
            'category': scat.id,
            'amount': '50.00',
            'narrative': 'Fail empty',
        }, follow=True)
        self.assertContains(res_empty, 'Insufficient balance')
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 0)

        # Cannot spend more than available balance in funded_acct
        res_over = self.client.post('/today/save/', {
            'date': str(self.today),
            'account': funded_acct.id,
            'category': scat.id,
            'amount': '1000.01',
            'narrative': 'Fail over',
        }, follow=True)
        self.assertContains(res_over, 'exceeds available balance')
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 0)

        # Spend exact balance (1,000.00) -> succeeds, balance becomes 0
        self.client.post('/today/save/', {
            'date': str(self.today),
            'account': funded_acct.id,
            'category': scat.id,
            'amount': '1000.00',
            'narrative': 'Full lunch',
        })
        self.assertEqual(funded_acct.balance, Decimal('0.00'))
        tx = Transaction.objects.get(user=self.user, description='Full lunch')

        # Now funded_acct has 0 balance, so it is excluded from Add Spend dropdown
        res_after = self.client.get('/')
        self.assertEqual([a.id for a in res_after.context['funded_accounts']], [])

        # Editing the existing active spend on the same account to 800.00 succeeds (effective available = 0 + 1000)
        res_edit_ok = self.client.post('/today/save/', {
            'id': tx.id,
            'date': str(self.today),
            'account': funded_acct.id,
            'category': scat.id,
            'amount': '800.00',
            'narrative': 'Full lunch',
            'is_active': 'on',
        }, follow=True)
        self.assertContains(res_edit_ok, 'updated')
        self.assertEqual(funded_acct.balance, Decimal('200.00'))

        # Editing to 1200.00 fails (effective available = 200 + 800 = 1000)
        res_edit_fail = self.client.post('/today/save/', {
            'id': tx.id,
            'date': str(self.today),
            'account': funded_acct.id,
            'category': scat.id,
            'amount': '1200.00',
            'narrative': 'Full lunch',
            'is_active': 'on',
        }, follow=True)
        self.assertContains(res_edit_fail, 'exceeds available balance')
        tx.refresh_from_db()
        self.assertEqual(tx.amount, Decimal('800.00'))

        # Deactivating restores balance; spending elsewhere then reactivating fails if insufficient
        self.client.post(f'/transactions/{tx.id}/toggle/')
        self.assertEqual(funded_acct.balance, Decimal('1000.00'))
        scat2 = SpentCategory.objects.create(user=self.user, budget_category=bcat, name='Dinner')
        self.client.post('/today/save/', {
            'date': str(self.today),
            'account': funded_acct.id,
            'category': scat2.id,
            'amount': '500.00',
            'narrative': 'Dinner',
        })
        res_reactivate = self.client.post(f'/transactions/{tx.id}/toggle/', follow=True)
        self.assertContains(res_reactivate, 'exceeds available balance')
        tx.refresh_from_db()
        self.assertFalse(tx.is_active)

    def test_debt_payment_insufficient_balance_and_account_dropdown(self):
        empty_acct = Account.objects.create(
            user=self.user, name='Empty Bank', kind='bank', opening_balance=Decimal('0.00')
        )
        small_acct = Account.objects.create(
            user=self.user, name='Small Wallet', kind='mpesa', opening_balance=Decimal('3000.00')
        )
        debt = Debt.objects.create(
            user=self.user, name='Big Loan', principal=Decimal('10000.00'), registration_date=self.today
        )

        # Empty account is excluded from payment account dropdowns in both Payments and Credits tabs
        res_pay = self.client.get('/debts/payments/')
        pay_html = res_pay.content.decode('utf-8')
        acct_select = pay_html.split('id="pay-account"')[1].split('</select>')[0]
        self.assertNotIn(f'value="{empty_acct.id}"', acct_select)
        self.assertIn(f'value="{small_acct.id}"', acct_select)

        res_credits = self.client.get('/debts/')
        credits_html = res_credits.content.decode('utf-8')
        self.assertNotIn(f'Pay from {empty_acct.name}', credits_html)
        self.assertIn(f'Pay from {small_acct.name}', credits_html)

        # Cannot pay using empty account
        res_empty = self.client.post('/debts/repay/', {
            'debt': debt.id,
            'account': empty_acct.id,
            'amount': '500.00',
            'transaction_date': str(self.today),
            'next': '/debts/payments/',
        }, follow=True)
        self.assertContains(res_empty, 'Insufficient balance')
        self.assertEqual(debt.balance, Decimal('10000.00'))

        # Cannot pay more than small_acct's balance (even though debt remaining is 10,000)
        res_over = self.client.post(f'/debts/{debt.id}/repay/', {
            'account': small_acct.id,
            'amount': '4000.00',
            'transaction_date': str(self.today),
        }, follow=True)
        self.assertContains(res_over, 'exceeds available balance')
        self.assertEqual(debt.balance, Decimal('10000.00'))

        # Paying small_acct's full 3,000 succeeds and removes small_acct from payable_accounts
        self.client.post('/debts/repay/', {
            'debt': debt.id,
            'account': small_acct.id,
            'amount': '3000.00',
            'transaction_date': str(self.today),
            'next': '/debts/payments/',
        })
        self.assertEqual(small_acct.balance, Decimal('0.00'))
        self.assertEqual(debt.balance, Decimal('7000.00'))
        res_pay_after = self.client.get('/debts/payments/')
        self.assertContains(res_pay_after, 'No accounts with available balance')
        self.assertNotIn('id="pay-account"', res_pay_after.content.decode('utf-8'))

    def test_transfer_insufficient_balance_and_dropdown(self):
        empty_acct = Account.objects.create(
            user=self.user, name='Empty Savings', kind='bank', opening_balance=Decimal('0.00')
        )
        funded_acct = Account.objects.create(
            user=self.user, name='M-Pesa Main', kind='mpesa', opening_balance=Decimal('1000.00'), is_default=True
        )
        dest_acct = Account.objects.create(
            user=self.user, name='Target Pot', kind='bank', opening_balance=Decimal('0.00'), is_pot=True
        )

        # 0-balance account is excluded from Transfer From dropdown (#xfer-from),
        # while still allowed in Transfer To dropdown (#xfer-to)
        res_accts = self.client.get('/accounts/')
        self.assertEqual(res_accts.status_code, 200)
        accts_html = res_accts.content.decode('utf-8')
        xfer_from_select = accts_html.split('id="xfer-from"')[1].split('</select>')[0]
        xfer_to_select = accts_html.split('id="xfer-to"')[1].split('</select>')[0]
        self.assertNotIn(f'value="{empty_acct.id}"', xfer_from_select)
        self.assertIn(f'value="{funded_acct.id}"', xfer_from_select)
        self.assertIn(f'value="{empty_acct.id}"', xfer_to_select)
        self.assertIn(f'value="{dest_acct.id}"', xfer_to_select)

        # Cannot transfer from 0-balance account via /accounts/transfer/
        res_empty = self.client.post('/accounts/transfer/', {
            'from_account': empty_acct.id,
            'to_account': dest_acct.id,
            'amount': '100.00',
            'transaction_date': str(self.today),
        }, follow=True)
        self.assertContains(res_empty, 'Insufficient balance')
        self.assertEqual(Transaction.objects.filter(user=self.user, kind='transfer').count(), 0)

        # Cannot transfer when amount + fee exceeds available balance
        res_over_with_fee = self.client.post('/accounts/transfer/', {
            'from_account': funded_acct.id,
            'to_account': dest_acct.id,
            'amount': '990.00',
            'fee': '20.00',
            'transaction_date': str(self.today),
        }, follow=True)
        self.assertContains(res_over_with_fee, 'exceeds available balance')
        self.assertEqual(funded_acct.balance, Decimal('1000.00'))
        self.assertEqual(dest_acct.balance, Decimal('0.00'))

        # Cannot transfer over balance via /transactions/add/ with kind=transfer
        res_tx_over = self.client.post('/transactions/add/', {
            'kind': 'transfer',
            'account': funded_acct.id,
            'to_account': dest_acct.id,
            'amount': '1000.01',
            'fee': '0',
            'transaction_date': str(self.today),
        }, follow=True)
        self.assertContains(res_tx_over, 'exceeds available balance')
        self.assertEqual(Transaction.objects.filter(user=self.user, kind='transfer').count(), 0)

        # Transfer exact balance including fee (975 + 25 = 1000) succeeds
        res_ok = self.client.post('/accounts/transfer/', {
            'from_account': funded_acct.id,
            'to_account': dest_acct.id,
            'amount': '975.00',
            'fee': '25.00',
            'transaction_date': str(self.today),
            'narrative': 'Full move',
        }, follow=True)
        self.assertContains(res_ok, 'Transferred')
        self.assertEqual(funded_acct.balance, Decimal('0.00'))
        self.assertEqual(dest_acct.balance, Decimal('975.00'))

        # Deactivating the transfer restores source balance; spending elsewhere then reactivating fails
        xfer_tx = Transaction.objects.get(user=self.user, kind='transfer', description='Full move')
        self.client.post(f'/transactions/{xfer_tx.id}/toggle/')
        self.assertEqual(funded_acct.balance, Decimal('1000.00'))
        self.client.post('/transactions/add/', {
            'kind': 'expense',
            'account': funded_acct.id,
            'amount': '200.00',
            'transaction_date': str(self.today),
        })
        res_reactivate = self.client.post(f'/transactions/{xfer_tx.id}/toggle/', follow=True)
        self.assertContains(res_reactivate, 'exceeds available balance')
        xfer_tx.refresh_from_db()
        self.assertFalse(xfer_tx.is_active)

    def test_debt_repayment_linked_to_budget_category(self):
        group = BudgetGroupCategory.objects.create(user=self.user, name='OBLIGATIONS', priority=1)
        bcat = BudgetCategory.objects.create(
            user=self.user, grouping=group, name='Debt Repayments', category_type='needs'
        )
        month_first = self.today.replace(day=1)
        month_last = self.today.replace(day=28)
        budget = Budget.objects.create(
            user=self.user,
            name='Monthly Debt Budget',
            start_date=month_first,
            end_date=month_last,
            allocated_amount=Decimal('20000.00'),
        )
        BudgetItem.objects.create(budget=budget, budget_category=bcat, amount=Decimal('10000.00'))

        bank = Account.objects.create(
            user=self.user, name='Salary Bank', kind='bank', opening_balance=Decimal('25000.00')
        )

        # Register two debts linked to the same Debt Repayments BudgetCategory
        self.client.post('/debts/add/', {
            'debtor_account_name': 'KCB Loan',
            'name': 'KCB Personal Loan',
            'principal': '12000.00',
            'registration_date': str(self.today),
            'budget_category': bcat.id,
        })
        self.client.post('/debts/add/', {
            'debtor_account_name': 'M-Shwari Loan',
            'name': 'M-Shwari',
            'principal': '5000.00',
            'registration_date': str(self.today),
        })
        kcb_debt = Debt.objects.get(user=self.user, name='KCB Personal Loan')
        mshwari_debt = Debt.objects.get(user=self.user, name='M-Shwari')
        self.assertEqual(kcb_debt.budget_category_id, bcat.id)
        self.assertIsNone(mshwari_debt.budget_category_id)

        # Repay both debts on the SAME date:
        # 1) KCB inherits debt.budget_category automatically
        self.client.post(f'/debts/{kcb_debt.id}/repay/', {
            'account': bank.id,
            'amount': '4000.00',
            'transaction_date': str(self.today),
        })
        # 2) M-Shwari links to bcat explicitly via the Payments form (same date, no unique constraint conflict)
        self.client.post('/debts/repay/', {
            'debt': mshwari_debt.id,
            'account': bank.id,
            'budget_category': bcat.id,
            'amount': '2500.00',
            'transaction_date': str(self.today),
        })

        # Both repayments (4000 + 2500 = 6500) appear in Budget Plan and Dashboard Budget remaining
        res_budget = self.client.get(f'/budget/?budget={budget.id}')
        self.assertEqual(res_budget.status_code, 200)
        grouped = res_budget.context['grouped_items']
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]['items'][0]['actual_spent'], Decimal('6500.00'))
        self.assertEqual(grouped[0]['items'][0]['pct'], 65)

        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['debt_paid'], 6500.0)
        self.assertEqual(summary['spent'], 0.0)
        self.assertEqual(summary['budget'][0]['actual'], 6500.0)
        self.assertEqual(summary['budget'][0]['remaining'], 3500.0)

    def test_adjustments_and_fees_linked_to_budget_category(self):
        group = BudgetGroupCategory.objects.create(user=self.user, name='CHARGES', priority=2)
        charges_bcat = BudgetCategory.objects.create(
            user=self.user, grouping=group, name='Bank & M-Pesa Charges', category_type='needs'
        )
        month_first = self.today.replace(day=1)
        month_last = self.today.replace(day=28)
        budget = Budget.objects.create(
            user=self.user,
            name='Charges Budget',
            start_date=month_first,
            end_date=month_last,
            allocated_amount=Decimal('5000.00'),
        )
        BudgetItem.objects.create(budget=budget, budget_category=charges_bcat, amount=Decimal('1000.00'))

        bank = Account.objects.create(
            user=self.user, name='KCB', kind='bank', opening_balance=Decimal('10000.00')
        )
        mpesa = Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('1000.00')
        )

        # 1. Reconcile deficit (10000 -> 9850 = -150) linked to charges_bcat
        res_rec = self.client.post(f'/accounts/{bank.id}/reconcile/', {
            'actual_balance': '9850.00',
            'date': str(self.today),
            'notes': 'Untracked bank ledger fee',
            'budget_category': charges_bcat.id,
        }, follow=True)
        self.assertContains(res_rec, 'linked to')
        self.assertEqual(bank.balance, Decimal('9850.00'))

        # 2. Surplus reconciliation (1000 -> 1200 = +200) stays silent even if budget_category is sent
        self.client.post(f'/accounts/{mpesa.id}/reconcile/', {
            'actual_balance': '1200.00',
            'date': str(self.today),
            'budget_category': charges_bcat.id,
        })
        self.assertEqual(mpesa.balance, Decimal('1200.00'))

        # 3. Transfer 500 with 25 tariff linked to charges_bcat
        self.client.post('/accounts/transfer/', {
            'from_account': bank.id,
            'to_account': mpesa.id,
            'amount': '500.00',
            'fee': '25.00',
            'fee_budget_category': charges_bcat.id,
            'transaction_date': str(self.today),
        })
        self.assertEqual(bank.balance, Decimal('9325.00'))
        self.assertEqual(mpesa.balance, Decimal('1700.00'))

        # 4. Expense via /transactions/add/ with a 15 fee linked to charges_bcat
        self.client.post('/transactions/add/', {
            'kind': 'expense',
            'account': mpesa.id,
            'amount': '200.00',
            'fee': '15.00',
            'fee_budget_category': charges_bcat.id,
            'transaction_date': str(self.today),
            'description': 'Paybill item',
        })

        # Budget Plan & Dashboard capture: 150 (debit adj) + 25 (xfer fee) + 15 (exp fee) = 190
        # (and NOT the 500 transfer amount, NOT the 200 expense amount, NOT the +200 credit adjustment)
        res_budget = self.client.get(f'/budget/?budget={budget.id}')
        grouped = res_budget.context['grouped_items']
        self.assertEqual(grouped[0]['items'][0]['actual_spent'], Decimal('190.00'))
        # actual_spent_period = 200 (expense) + 150 (linked debit adj) + 25 + 15 (linked fees) = 390
        self.assertEqual(res_budget.context['actual_spent_period'], Decimal('390.00'))

        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['spent'], 390.0)
        self.assertEqual(summary['budget'][0]['actual'], 190.0)
        self.assertEqual(summary['budget'][0]['remaining'], 810.0)


class SetupCategoryExcelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='setupuser', password='password123')
        self.client.force_login(self.user)

    def test_setup_page_and_nav_link(self):
        res = self.client.get('/setup/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Upload Categories')
        self.assertContains(res, '/setup/categories/template/')
        self.assertContains(res, '/setup/categories/upload/')
        self.assertContains(res, 'href="/setup/"')

    def test_download_template_and_round_trip_upload(self):
        # Seed one existing hierarchy to verify template exports existing rows too
        grp = BudgetGroupCategory.objects.create(user=self.user, name='UPKEEP', priority=1)
        bcat = BudgetCategory.objects.create(
            user=self.user, grouping=grp, name='Shopping', category_type='needs', is_active=True
        )
        SpentCategory.objects.create(
            user=self.user, budget_category=bcat, name='Supermarket', is_savings=False, is_active=True
        )

        res = self.client.get('/setup/categories/template/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn('categories_template.xlsx', res['Content-Disposition'])

        sheets = dict(parse_xlsx(io.BytesIO(res.content)))
        self.assertIn('Categories', sheets)
        self.assertIn('Guide', sheets)
        self.assertEqual(sheets['Categories'][0], CATEGORY_TEMPLATE_HEADERS)
        self.assertEqual(
            sheets['Categories'][1],
            ['UPKEEP', '1', 'Shopping', 'needs', 'YES', 'Supermarket', 'NO', 'YES'],
        )

        # Fill new categories alongside existing row and upload
        upload_rows = [
            CATEGORY_TEMPLATE_HEADERS,
            ['UPKEEP', 1, 'Shopping', 'needs', 'YES', 'Supermarket', 'NO', 'YES'],
            ['UPKEEP', 1, 'Shopping', 'needs', 'YES', 'Meat', 'NO', 'YES'],
            ['HOUSING', 2, 'Utilities', 'needs', 'YES', 'Electricity', 'NO', 'YES'],
            ['SAVINGS', 3, 'Emergency Fund', 'savings', 'YES', 'MMF Deposit', 'YES', 'NO'],
            ['', '', '', '', '', 'Misc Unassigned', 'NO', 'YES'],
        ]
        xlsx_bytes = build_xlsx([('Categories', upload_rows)])
        upload_file = SimpleUploadedFile(
            'categories_filled.xlsx',
            xlsx_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        res_upload = self.client.post('/setup/categories/upload/', {'excel_file': upload_file}, follow=True)
        self.assertEqual(res_upload.status_code, 200)
        self.assertContains(res_upload, 'Category upload complete')

        self.assertEqual(BudgetGroupCategory.objects.filter(user=self.user).count(), 3)
        self.assertEqual(BudgetCategory.objects.filter(user=self.user).count(), 3)
        self.assertEqual(SpentCategory.objects.filter(user=self.user).count(), 5)

        mmf = SpentCategory.objects.get(user=self.user, name='MMF Deposit')
        self.assertTrue(mmf.is_savings)
        self.assertFalse(mmf.is_active)
        self.assertEqual(mmf.budget_category.name, 'Emergency Fund')
        self.assertEqual(mmf.budget_category.category_type, 'savings')
        self.assertEqual(mmf.budget_category.grouping.priority, 3)

        misc = SpentCategory.objects.get(user=self.user, name='Misc Unassigned')
        self.assertIsNone(misc.budget_category)

    def test_upload_validation_is_atomic_and_rejects_bad_rows(self):
        bad_rows = [
            CATEGORY_TEMPLATE_HEADERS,
            ['VALID_GROUP', 1, 'Valid Bcat', 'needs', 'YES', 'Valid Spent', 'NO', 'YES'],
            ['BAD_GROUP', 99, 'Bad Bcat', 'invalid_type', 'YES', 'Bad Spent', 'MAYBE', 'YES'],
        ]
        xlsx_bytes = build_xlsx([('Categories', bad_rows)])
        upload_file = SimpleUploadedFile(
            'bad_categories.xlsx',
            xlsx_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        res = self.client.post('/setup/categories/upload/', {'excel_file': upload_file}, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Please fix the following issues')
        self.assertContains(res, 'Row 3:')
        # Nothing should have been committed due to atomic validation
        self.assertEqual(BudgetGroupCategory.objects.filter(user=self.user).count(), 0)
        self.assertEqual(BudgetCategory.objects.filter(user=self.user).count(), 0)
        self.assertEqual(SpentCategory.objects.filter(user=self.user).count(), 0)

    def test_upload_rejects_non_xlsx_and_corrupt_files(self):
        csv_file = SimpleUploadedFile('categories.csv', b'a,b,c\n1,2,3\n', content_type='text/csv')
        res_csv = self.client.post('/setup/categories/upload/', {'excel_file': csv_file}, follow=True)
        self.assertContains(res_csv, 'Only .xlsx Excel files are supported')

        corrupt_xlsx = SimpleUploadedFile(
            'corrupt.xlsx',
            b'not-a-zip-file',
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        res_corrupt = self.client.post('/setup/categories/upload/', {'excel_file': corrupt_xlsx}, follow=True)
        self.assertContains(res_corrupt, 'Invalid Excel (.xlsx) file')


class TodayTransferFeeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='xferuser', password='password123')
        self.client.force_login(self.user)
        self.today = timezone.localdate()

    def test_transfer_fees_captured_in_todays_spends_with_narrative(self):
        bank = Account.objects.create(
            user=self.user, name='KCB Bank', kind='bank', opening_balance=Decimal('10000.00')
        )
        mpesa = Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('1000.00')
        )
        group = BudgetGroupCategory.objects.create(user=self.user, name='CHARGES', priority=1)
        charges_bcat = BudgetCategory.objects.create(
            user=self.user, grouping=group, name='Transfer Charges', category_type='needs'
        )

        # 1. Transfer with fee and custom narrative
        self.client.post('/accounts/transfer/', {
            'from_account': bank.id,
            'to_account': mpesa.id,
            'amount': '2000.00',
            'fee': '25.00',
            'fee_budget_category': charges_bcat.id,
            'transaction_date': str(self.today),
            'narrative': 'Float top-up',
        })

        # 2. Transfer with fee and blank narrative -> gets descriptive default narrative
        self.client.post('/accounts/transfer/', {
            'from_account': bank.id,
            'to_account': mpesa.id,
            'amount': '500.00',
            'fee': '13.00',
            'transaction_date': str(self.today),
        })

        # 3. Free transfer (fee=0) and income should NOT appear in Today's Spends
        self.client.post('/accounts/transfer/', {
            'from_account': bank.id,
            'to_account': mpesa.id,
            'amount': '400.00',
            'fee': '0',
            'transaction_date': str(self.today),
            'narrative': 'Zero fee transfer',
        })
        self.client.post('/transactions/add/', {
            'kind': 'income',
            'account': bank.id,
            'amount': '5000.00',
            'transaction_date': str(self.today),
            'description': 'Side income',
        })

        res = self.client.get('/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context['today_total'], Decimal('38.00'))
        self.assertEqual(res.context['stats']['active'], 2)
        self.assertContains(res, 'Transfer fee (KCB Bank → M-Pesa): Float top-up')
        self.assertContains(res, 'Transfer fee: KCB Bank → M-Pesa')
        self.assertContains(res, 'Transfer Charges')
        self.assertNotContains(res, 'Zero fee transfer')
        self.assertNotContains(res, 'Side income')

        # Dashboard today_spent also captures the 25 + 13 = 38 fees
        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['today_spent'], 38.0)


class WeeklyExecutiveSummaryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='execuser', password='password123')
        self.client.force_login(self.user)

    def test_parse_week_spec_variants(self):
        from .reporting import parse_week_spec

        ref = date(2026, 12, 2)  # Wednesday of 2026-W49
        default_spec = parse_week_spec(None, reference_date=ref)
        self.assertEqual(default_spec['week_slug'], '2026-W48')
        self.assertEqual(default_spec['week_start'], date(2026, 11, 23))
        self.assertEqual(default_spec['week_end'], date(2026, 11, 29))

        cur_spec = parse_week_spec('current', reference_date=ref)
        self.assertEqual(cur_spec['week_slug'], '2026-W49')
        self.assertTrue(cur_spec['is_current_week'])

        date_spec = parse_week_spec('2026-12-02', reference_date=ref)
        self.assertEqual(date_spec['week_slug'], '2026-W49')
        self.assertEqual(date_spec['week_start'], date(2026, 11, 30))
        self.assertEqual(date_spec['week_end'], date(2026, 12, 6))

    def test_cross_month_budget_burn_rate_spikes_and_audit(self):
        from .reporting import compute_weekly_executive_summary

        mpesa = Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa',
            opening_balance=Decimal('60000.00'), minimum_balance=Decimal('5000.00'), is_default=True,
        )
        grp1 = BudgetGroupCategory.objects.create(user=self.user, name='FAMILY & DEPENDANTS', priority=1)
        grp2 = BudgetGroupCategory.objects.create(user=self.user, name='DAILY LIVING', priority=2)
        bcat_school = BudgetCategory.objects.create(user=self.user, grouping=grp1, name='School Fees', category_type='needs')
        bcat_food = BudgetCategory.objects.create(user=self.user, grouping=grp2, name='Groceries', category_type='needs')
        scat_meat = SpentCategory.objects.create(user=self.user, budget_category=bcat_food, name='Meat')
        scat_fees = SpentCategory.objects.create(user=self.user, budget_category=bcat_school, name='Tuition')

        # Cross-month budget: Nov 27, 2026 – Dec 31, 2026 (35 days)
        budget = Budget.objects.create(
            user=self.user,
            name='Dec Cycle',
            start_date=date(2026, 11, 27),
            end_date=date(2026, 12, 31),
            allocated_amount=Decimal('70000.00'),
        )
        BudgetItem.objects.create(
            budget=budget, budget_category=bcat_school, amount=Decimal('20000.00'),
            reason='Adjusted mid-cycle for term trip',
        )
        BudgetItem.objects.create(budget=budget, budget_category=bcat_food, amount=Decimal('30000.00'))

        # Prior 4-week baseline for Meat (1000/wk avg)
        for idx in range(4):
            Transaction.objects.create(
                user=self.user, kind='expense', account=mpesa, spent_category=scat_meat,
                amount=Decimal('1000.00'), transaction_date=date(2026, 11, 2) + timedelta(days=idx * 7),
            )

        # Target week 2026-W49 (Nov 30 – Dec 6, 2026)
        Transaction.objects.create(
            user=self.user, kind='expense', account=mpesa, spent_category=scat_fees,
            amount=Decimal('17000.00'), transaction_date=date(2026, 12, 1), description='Tuition balance',
        )
        Transaction.objects.create(
            user=self.user, kind='expense', account=mpesa, spent_category=scat_meat,
            amount=Decimal('4500.00'), transaction_date=date(2026, 12, 2), description='Bulk meat',
        )
        # Uncategorised expense & adjustment in same week
        Transaction.objects.create(
            user=self.user, kind='expense', account=mpesa,
            amount=Decimal('600.00'), transaction_date=date(2026, 12, 3), description='Mystery spend',
        )
        Transaction.objects.create(
            user=self.user, kind='adjustment', adjustment_type='debit', account=mpesa,
            amount=Decimal('200.00'), transaction_date=date(2026, 12, 4), description='Reconcile',
        )

        summary = compute_weekly_executive_summary(
            self.user, '2026-W49', reference_date=date(2026, 12, 10)
        )
        self.assertEqual(summary['kpis']['week_spend'], 22100.0)
        self.assertEqual(summary['budget']['name'], 'Dec Cycle')
        self.assertEqual(summary['budget']['unallocated_amount'], 20000.0)
        self.assertEqual(summary['burn']['cycle_total_days'], 35)
        self.assertEqual(summary['burn']['elapsed_days'], 10)  # Nov 27..Dec 6
        self.assertEqual(summary['burn']['target_daily_burn'], 2000.0)
        self.assertEqual(summary['burn']['actual_daily_burn'], 2210.0)
        self.assertEqual(summary['at_risk_items'][0]['name'], 'School Fees')
        self.assertGreaterEqual(summary['at_risk_items'][0]['pct'], 85.0)
        self.assertTrue(any(c['name'] == 'Meat' and c['is_spike'] for c in summary['spike_categories']))
        self.assertEqual(summary['audit']['uncategorised_count'], 1)
        self.assertEqual(summary['audit']['adjustments_count'], 1)
        self.assertEqual(summary['audit']['budget_edits_count'], 1)

    def test_straddling_week_and_zero_spend_week(self):
        from .reporting import compute_weekly_executive_summary

        cash = Account.objects.create(
            user=self.user, name='Cash', kind='cash', opening_balance=Decimal('20000.00'), is_default=True
        )
        b_nov = Budget.objects.create(
            user=self.user, name='Nov Budget', start_date=date(2026, 11, 1), end_date=date(2026, 12, 1),
            allocated_amount=Decimal('30000.00'),
        )
        b_dec = Budget.objects.create(
            user=self.user, name='Dec Budget', start_date=date(2026, 12, 2), end_date=date(2026, 12, 31),
            allocated_amount=Decimal('40000.00'),
        )
        Transaction.objects.create(
            user=self.user, kind='expense', account=cash, amount=Decimal('1200.00'),
            transaction_date=date(2026, 11, 30), description='End of Nov',
        )
        Transaction.objects.create(
            user=self.user, kind='expense', account=cash, amount=Decimal('800.00'),
            transaction_date=date(2026, 12, 3), description='Start of Dec',
        )

        straddle = compute_weekly_executive_summary(
            self.user, '2026-W49', reference_date=date(2026, 12, 10)
        )
        self.assertEqual(len(straddle['cycle_splits']), 2)
        self.assertEqual(straddle['cycle_splits'][0]['budget_id'], b_nov.id)
        self.assertEqual(straddle['cycle_splits'][0]['week_spend'], 1200.0)
        self.assertEqual(straddle['cycle_splits'][1]['budget_id'], b_dec.id)
        self.assertEqual(straddle['cycle_splits'][1]['week_spend'], 800.0)

        zero_wk = compute_weekly_executive_summary(
            self.user, '2026-W45', reference_date=date(2026, 12, 10)
        )
        self.assertTrue(zero_wk['is_zero_spend'])
        self.assertEqual(zero_wk['kpis']['week_spend'], 0.0)

    def test_report_routes_snapshot_and_revocable_share_token(self):
        from .models import WeeklyReportSnapshot

        Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('15000.00'), is_default=True
        )
        Transaction.objects.create(
            user=self.user, kind='expense', amount=Decimal('500.00'),
            transaction_date=date(2026, 12, 2), description='Snack',
        )

        res = self.client.get('/reports/weekly/2026-W49/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Weekly Executive Summary')
        self.assertContains(res, '2026-W49')

        res_date = self.client.get('/reports/weekly/2026-12-02/')
        self.assertEqual(res_date.status_code, 200)
        self.assertContains(res_date, '2026-W49')

        # Save snapshot
        self.client.post('/reports/weekly/snapshot/', {'week': '2026-W49', 'action': 'save'})
        snap = WeeklyReportSnapshot.objects.get(user=self.user, week_slug='2026-W49')
        old_token = snap.share_token

        # Anonymous access via share token works
        self.client.logout()
        res_shared = self.client.get(f'/reports/weekly/share/{old_token}/')
        self.assertEqual(res_shared.status_code, 200)
        self.assertContains(res_shared, 'Read-Only Shared Snapshot')

        # Rotate token revokes old URL and issues new URL
        self.client.force_login(self.user)
        self.client.post('/reports/weekly/snapshot/', {'week': '2026-W49', 'action': 'rotate'})
        snap.refresh_from_db()
        self.assertNotEqual(snap.share_token, old_token)

        self.client.logout()
        self.assertEqual(self.client.get(f'/reports/weekly/share/{old_token}/').status_code, 404)
        self.assertEqual(self.client.get(f'/reports/weekly/share/{snap.share_token}/').status_code, 200)

        # Toggle share off revokes current token
        self.client.force_login(self.user)
        self.client.post('/reports/weekly/snapshot/', {'week': '2026-W49', 'action': 'toggle_share'})
        self.client.logout()
        self.assertEqual(self.client.get(f'/reports/weekly/share/{snap.share_token}/').status_code, 404)


class SetupWhatsAppAndDeliveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='wauser', password='password123')
        self.client.force_login(self.user)
        Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('25000.00'), is_default=True
        )
        Transaction.objects.create(
            user=self.user, kind='expense', amount=Decimal('1250.00'),
            transaction_date=date(2026, 11, 25), description='Transport',
        )

    def test_setup_sublink_and_whatsapp_settings_save(self):
        from .models import WhatsAppConfig

        res_setup = self.client.get('/setup/')
        self.assertEqual(res_setup.status_code, 200)
        self.assertContains(res_setup, '/setup/whatsapp/')
        self.assertContains(res_setup, '/reports/weekly/')

        res_wa = self.client.get('/setup/whatsapp/')
        self.assertEqual(res_wa.status_code, 200)
        self.assertContains(res_wa, 'Delivery Configuration')

        res_save = self.client.post('/setup/whatsapp/save/', {
            'is_enabled': 'on',
            'provider': 'meta_cloud',
            'recipient_number': '+254 712 345 678',
            'delivery_day': '6',
            'delivery_time': '19:30',
            'timezone_name': 'Africa/Nairobi',
            'include_share_link': 'on',
            'auto_snapshot_on_send': 'on',
            'base_url': 'https://budget.example.com',
            'meta_phone_number_id': '9988776655',
            'meta_access_token': 'secret-meta-token',
            'meta_template_language': 'en',
        }, follow=True)
        self.assertEqual(res_save.status_code, 200)
        cfg = WhatsAppConfig.objects.get(user=self.user)
        self.assertTrue(cfg.is_enabled)
        self.assertEqual(cfg.provider, 'meta_cloud')
        self.assertEqual(cfg.recipient_number, '+254712345678')
        self.assertEqual(cfg.meta_access_token, 'secret-meta-token')

        # Re-saving with blank secret field preserves saved token
        self.client.post('/setup/whatsapp/save/', {
            'is_enabled': 'on',
            'provider': 'meta_cloud',
            'recipient_number': '+254712345678',
            'delivery_day': '0',
            'delivery_time': '08:00',
            'timezone_name': 'Africa/Nairobi',
            'meta_phone_number_id': '9988776655',
            'meta_access_token': '',
        })
        cfg.refresh_from_db()
        self.assertEqual(cfg.meta_access_token, 'secret-meta-token')
        self.assertEqual(cfg.delivery_day, 0)

    def test_whatsapp_dispatch_providers_and_management_command(self):
        from io import StringIO
        from unittest.mock import MagicMock, patch
        from django.core.management import call_command
        from .models import WeeklyReportSnapshot, WhatsAppConfig, WhatsAppDeliveryLog

        cfg = WhatsAppConfig.objects.create(
            user=self.user,
            is_enabled=True,
            provider='webhook',
            recipient_number='+254712345678',
            webhook_url='https://hooks.example.com/wa',
            webhook_auth_token='wh-secret',
            base_url='https://pesa.example.com',
            include_share_link=True,
            auto_snapshot_on_send=True,
        )

        # Dry run via command should NOT create snapshot or perform HTTP call
        out = StringIO()
        with patch('urllib.request.urlopen') as mock_open:
            call_command('send_weekly_report', '--week', '2026-W48', '--dry-run', stdout=out)
            mock_open.assert_not_called()
        self.assertIn('Pesa Track Weekly Exec Summary', out.getvalue())
        self.assertFalse(WeeklyReportSnapshot.objects.filter(user=self.user, week_slug='2026-W48').exists())

        # Live send via webhook
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch('urllib.request.urlopen', return_value=mock_resp) as mock_open:
            call_command('send_weekly_report', '--week', '2026-W48', stdout=StringIO())
            self.assertEqual(mock_open.call_count, 1)
            req_obj = mock_open.call_args[0][0]
            self.assertEqual(req_obj.full_url, 'https://hooks.example.com/wa')
            sent_payload = json.loads(req_obj.data.decode('utf-8'))
            self.assertEqual(sent_payload['week_slug'], '2026-W48')
            self.assertIn('https://pesa.example.com/reports/weekly/share/', sent_payload['report_url'])

        self.assertEqual(
            WhatsAppDeliveryLog.objects.filter(user=self.user, week_slug='2026-W48', status='sent').count(),
            1,
        )

        # Duplicate send without --force is skipped
        with patch('urllib.request.urlopen', return_value=mock_resp) as mock_open:
            call_command('send_weekly_report', '--week', '2026-W48', stdout=StringIO())
            mock_open.assert_not_called()

        # Sending with --force sends again
        with patch('urllib.request.urlopen', return_value=mock_resp) as mock_open:
            call_command('send_weekly_report', '--week', '2026-W48', '--force', stdout=StringIO())
            self.assertEqual(mock_open.call_count, 1)

        # Button send from report page using wa_me fallback
        cfg.provider = 'wa_me'
        cfg.save(update_fields=['provider'])
        res_btn = self.client.post('/reports/weekly/send-whatsapp/', {'week': '2026-W48'}, follow=True)
        self.assertEqual(res_btn.status_code, 200)
        self.assertContains(res_btn, 'https://wa.me/254712345678?text=')


class SetupEmailAndTelegramDeliveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='notifyuser', password='password123')
        self.client.force_login(self.user)
        Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('18000.00'), is_default=True
        )
        Transaction.objects.create(
            user=self.user, kind='expense', amount=Decimal('950.00'),
            transaction_date=date(2026, 11, 25), description='Groceries',
        )

    def test_report_links_and_setup_navigation(self):
        res_setup = self.client.get('/setup/')
        self.assertEqual(res_setup.status_code, 200)
        self.assertContains(res_setup, '/setup/whatsapp/')
        self.assertContains(res_setup, '/setup/email/')
        self.assertContains(res_setup, '/setup/telegram/')
        self.assertContains(res_setup, '/reports/weekly/')

        for path in ('/setup/whatsapp/', '/setup/email/', '/setup/telegram/'):
            res = self.client.get(path)
            self.assertEqual(res.status_code, 200)
            self.assertContains(res, 'Report Link Included in Message')
            self.assertContains(res, '/reports/weekly/')

        res_rep = self.client.get('/reports/weekly/2026-W48/')
        self.assertEqual(res_rep.status_code, 200)
        self.assertContains(res_rep, 'Report Link:')
        self.assertContains(res_rep, '/reports/weekly/2026-W48/')
        self.assertContains(res_rep, 'Send via Email')
        self.assertContains(res_rep, 'Send via Telegram')

    def test_email_setup_save_and_delivery(self):
        from django.core import mail
        from django.core.management import call_command
        from io import StringIO
        from unittest.mock import patch
        from .models import EmailConfig, ReportDeliveryLog, WeeklyReportSnapshot

        # Save Gmail SMTP config
        res_save = self.client.post('/setup/email/save/', {
            'is_enabled': 'on',
            'provider': 'gmail_smtp',
            'recipient_email': 'owner@gmail.com',
            'from_email': 'Pesa Track <owner@gmail.com>',
            'delivery_day': '6',
            'delivery_time': '18:30',
            'timezone_name': 'Africa/Nairobi',
            'include_share_link': 'on',
            'auto_snapshot_on_send': 'on',
            'base_url': 'https://pesa.example.com',
            'smtp_username': 'owner@gmail.com',
            'smtp_password': 'app-password-16ch',
        }, follow=True)
        self.assertEqual(res_save.status_code, 200)

        cfg = EmailConfig.objects.get(user=self.user)
        self.assertTrue(cfg.is_enabled)
        self.assertEqual(cfg.provider, 'gmail_smtp')
        self.assertEqual(cfg.smtp_host, 'smtp.gmail.com')
        self.assertEqual(cfg.smtp_port, 587)
        self.assertTrue(cfg.smtp_use_tls)
        self.assertEqual(cfg.smtp_password, 'app-password-16ch')

        # Re-saving with blank password preserves saved password
        self.client.post('/setup/email/save/', {
            'is_enabled': 'on',
            'provider': 'gmail_smtp',
            'recipient_email': 'owner@gmail.com',
            'delivery_day': '6',
            'delivery_time': '18:30',
            'timezone_name': 'Africa/Nairobi',
            'include_share_link': 'on',
            'auto_snapshot_on_send': 'on',
            'base_url': 'https://pesa.example.com',
            'smtp_username': 'owner@gmail.com',
            'smtp_password': '',
        })
        cfg.refresh_from_db()
        self.assertEqual(cfg.smtp_password, 'app-password-16ch')

        # Gmail SMTP path passes expected host/port/credentials to get_connection
        with patch('budget.notifications.get_connection', return_value=mail.get_connection()) as mock_conn:
            res_test = self.client.post('/setup/email/test/', {
                'week': '2026-W48',
                'mode': 'send',
            }, follow=True)
            self.assertEqual(res_test.status_code, 200)
            mock_conn.assert_called_once()
            _, kwargs = mock_conn.call_args
            self.assertEqual(kwargs['host'], 'smtp.gmail.com')
            self.assertEqual(kwargs['port'], 587)
            self.assertEqual(kwargs['username'], 'owner@gmail.com')
            self.assertEqual(kwargs['password'], 'app-password-16ch')
            self.assertTrue(kwargs['use_tls'])

        self.assertEqual(len(mail.outbox), 1)
        sent_email = mail.outbox[0]
        self.assertIn('2026-W48', sent_email.subject)
        self.assertEqual(sent_email.to, ['owner@gmail.com'])
        self.assertIn('https://pesa.example.com/reports/weekly/share/', sent_email.body)
        self.assertEqual(len(sent_email.alternatives), 1)
        html_body, mime_type = sent_email.alternatives[0]
        self.assertEqual(mime_type, 'text/html')
        self.assertIn('Open Full Weekly Report', html_body)
        self.assertIn('https://pesa.example.com/reports/weekly/share/', html_body)

        self.assertEqual(
            ReportDeliveryLog.objects.filter(
                user=self.user, channel='email', week_slug='2026-W48', status='sent'
            ).count(),
            1,
        )
        self.assertTrue(WeeklyReportSnapshot.objects.filter(user=self.user, week_slug='2026-W48').exists())

        # Switch to django_default and test report button + command duplicate skipping
        cfg.provider = 'django_default'
        cfg.save(update_fields=['provider'])

        # Duplicate command without --force skips because 2026-W48 was already sent
        call_command('send_weekly_report', '--channel', 'email', '--week', '2026-W48', stdout=StringIO())
        self.assertEqual(len(mail.outbox), 1)

        # With --force it sends again
        call_command('send_weekly_report', '--channel', 'email', '--week', '2026-W48', '--force', stdout=StringIO())
        self.assertEqual(len(mail.outbox), 2)

        # Report page button works
        res_btn = self.client.post('/reports/weekly/send-email/', {'week': '2026-W47'}, follow=True)
        self.assertEqual(res_btn.status_code, 200)
        self.assertEqual(len(mail.outbox), 3)

    def test_telegram_setup_save_and_delivery(self):
        from io import StringIO
        from unittest.mock import MagicMock, patch
        from django.core.management import call_command
        from .models import ReportDeliveryLog, TelegramConfig

        res_save = self.client.post('/setup/telegram/save/', {
            'is_enabled': 'on',
            'provider': 'bot_api',
            'chat_id': '987654321',
            'bot_token': '123456:TEST_BOT_TOKEN',
            'disable_notification': 'on',
            'delivery_day': '6',
            'delivery_time': '20:00',
            'timezone_name': 'Africa/Nairobi',
            'include_share_link': 'on',
            'auto_snapshot_on_send': 'on',
            'base_url': 'https://pesa.example.com',
        }, follow=True)
        self.assertEqual(res_save.status_code, 200)

        cfg = TelegramConfig.objects.get(user=self.user)
        self.assertTrue(cfg.is_enabled)
        self.assertEqual(cfg.provider, 'bot_api')
        self.assertEqual(cfg.chat_id, '987654321')
        self.assertEqual(cfg.bot_token, '123456:TEST_BOT_TOKEN')
        self.assertTrue(cfg.disable_notification)

        # Blank bot_token preserves existing token
        self.client.post('/setup/telegram/save/', {
            'is_enabled': 'on',
            'provider': 'bot_api',
            'chat_id': '987654321',
            'bot_token': '',
            'disable_notification': 'on',
            'delivery_day': '6',
            'delivery_time': '20:00',
            'timezone_name': 'Africa/Nairobi',
            'include_share_link': 'on',
            'auto_snapshot_on_send': 'on',
            'base_url': 'https://pesa.example.com',
        })
        cfg.refresh_from_db()
        self.assertEqual(cfg.bot_token, '123456:TEST_BOT_TOKEN')

        # Dry run should not perform HTTP call
        out = StringIO()
        with patch('urllib.request.urlopen') as mock_open:
            call_command('send_weekly_report', '--channel', 'telegram', '--week', '2026-W48', '--dry-run', stdout=out)
            mock_open.assert_not_called()
        self.assertIn('Pesa Track Weekly Exec Summary', out.getvalue())

        # Live send via Bot API
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true, "result": {"message_id": 42}}'
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch('urllib.request.urlopen', return_value=mock_resp) as mock_open:
            call_command('send_weekly_report', '--channel', 'telegram', '--week', '2026-W48', stdout=StringIO())
            self.assertEqual(mock_open.call_count, 1)
            req_obj = mock_open.call_args[0][0]
            self.assertEqual(req_obj.full_url, 'https://api.telegram.org/bot123456:TEST_BOT_TOKEN/sendMessage')
            sent_payload = json.loads(req_obj.data.decode('utf-8'))
            self.assertEqual(sent_payload['chat_id'], '987654321')
            self.assertEqual(sent_payload['parse_mode'], 'HTML')
            self.assertTrue(sent_payload['disable_notification'])
            self.assertIn('https://pesa.example.com/reports/weekly/share/', sent_payload['text'])
            self.assertIn('Open Full Weekly Report', sent_payload['text'])

        self.assertEqual(
            ReportDeliveryLog.objects.filter(
                user=self.user, channel='telegram', week_slug='2026-W48', status='sent'
            ).count(),
            1,
        )

        # Share link provider from report page button
        cfg.provider = 'share_link'
        cfg.save(update_fields=['provider'])
        res_btn = self.client.post('/reports/weekly/send-telegram/', {'week': '2026-W48'}, follow=True)
        self.assertEqual(res_btn.status_code, 200)
        self.assertContains(res_btn, 'https://t.me/share/url?')


class TransactionsFilterTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='txfilteruser', password='password123')
        self.client.force_login(self.user)
        self.today = timezone.localdate()
        self.yesterday = self.today - timedelta(days=1)
        self.two_days_ago = self.today - timedelta(days=2)
        self.bank = Account.objects.create(
            user=self.user, name='Main Bank', kind='bank', opening_balance=Decimal('10000.00'), is_default=True
        )
        Transaction.objects.create(
            user=self.user, kind='income', account=self.bank, amount=Decimal('1000.00'),
            transaction_date=self.today, description='Today Income', is_active=True
        )
        Transaction.objects.create(
            user=self.user, kind='income', account=self.bank, amount=Decimal('2000.00'),
            transaction_date=self.yesterday, description='Yesterday Income', is_active=True
        )
        Transaction.objects.create(
            user=self.user, kind='income', account=self.bank, amount=Decimal('3000.00'),
            transaction_date=self.two_days_ago, description='Older Income', is_active=True
        )

    def test_default_yesterday_day_interval_and_month_filters(self):
        # Default /transactions/ shows yesterday
        res_default = self.client.get('/transactions/')
        self.assertEqual(res_default.status_code, 200)
        self.assertEqual(res_default.context['filter_mode'], 'day')
        self.assertContains(res_default, 'Yesterday Income')
        self.assertNotContains(res_default, 'Today Income')
        self.assertNotContains(res_default, 'Older Income')

        # Single day (?date=today)
        res_today = self.client.get(f'/transactions/?date={self.today.isoformat()}')
        self.assertEqual(res_today.status_code, 200)
        self.assertContains(res_today, 'Today Income')
        self.assertNotContains(res_today, 'Yesterday Income')

        # Date interval (?start_date=...&end_date=...)
        res_interval = self.client.get(
            f'/transactions/?mode=interval&start_date={self.two_days_ago.isoformat()}&end_date={self.yesterday.isoformat()}'
        )
        self.assertEqual(res_interval.status_code, 200)
        self.assertEqual(res_interval.context['filter_mode'], 'interval')
        self.assertContains(res_interval, 'Older Income')
        self.assertContains(res_interval, 'Yesterday Income')
        self.assertNotContains(res_interval, 'Today Income')

        # Month filter (?month=YYYY-MM)
        res_month = self.client.get(f'/transactions/?month={self.today.strftime("%Y-%m")}')
        self.assertEqual(res_month.status_code, 200)
        self.assertEqual(res_month.context['filter_mode'], 'month')
        self.assertContains(res_month, 'Today Income')


class CreditorSectionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='creditoruser', password='password123')
        self.client.force_login(self.user)
        self.today = timezone.localdate()

    def test_creditor_account_check_register_and_exclusion(self):
        res_chk1 = self.client.get('/creditors/accounts/check/?name=John+Doe')
        self.assertEqual(res_chk1.status_code, 200)
        self.assertFalse(res_chk1.json()['exists'])

        self.client.post('/creditors/accounts/register/', {
            'name': 'John Doe',
            'account_number': '0712000000',
        })
        self.assertEqual(Account.objects.filter(user=self.user, kind='creditors', name='John Doe').count(), 1)

        res_chk2 = self.client.get('/creditors/accounts/check/?name=john+doe')
        self.assertTrue(res_chk2.json()['exists'])
        self.assertEqual(res_chk2.json()['account']['name'], 'John Doe')

        # Case-insensitive duplicate prevention
        self.client.post('/creditors/accounts/register/', {'name': 'john doe'})
        self.assertEqual(Account.objects.filter(user=self.user, kind='creditors').count(), 1)

        # Creditors account excluded from default liquid account & net worth
        default_acct = resolve_default_account(self.user)
        self.assertNotEqual(default_acct.kind, 'creditors')
        res_accts = self.client.get('/accounts/')
        self.assertEqual(res_accts.status_code, 200)
        self.assertEqual(res_accts.context['total_net_worth'], Decimal('0'))

    def test_creditor_disbursement_payments_edits_and_analysis(self):
        mpesa = Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('20000.00'), is_default=True
        )
        bank = Account.objects.create(
            user=self.user, name='Equity Bank', kind='bank', opening_balance=Decimal('5000.00')
        )

        # 1. Cannot disburse more than source_account balance
        res_over_src = self.client.post('/creditors/add/', {
            'creditor_account_name': 'Alice',
            'source_account': bank.id,
            'registration_date': '2026-01-10',
            'principal': '6000.00',
        }, follow=True)
        self.assertContains(res_over_src, 'exceeds available balance')
        self.assertEqual(Creditor.objects.filter(user=self.user).count(), 0)

        # 2. Register creditor WITH source_account (disburses 8,000 from M-Pesa)
        self.client.post('/creditors/add/', {
            'creditor_account_name': 'Alice',
            'source_account': mpesa.id,
            'registration_date': '2026-01-10',
            'due_date': '2026-02-10',
            'principal': '8000.00',
            'comment': 'Short-term advance',
        })
        alice_acct = Account.objects.get(user=self.user, name='Alice', kind='creditors')
        c1 = Creditor.objects.get(user=self.user, account=alice_acct)
        self.assertIsNotNone(c1.disbursement_tx)
        self.assertEqual(float(mpesa.balance), 12000.0)
        self.assertEqual(float(c1.balance), 8000.0)

        # 3. Register creditor WITHOUT source_account (existing balance, no deduction)
        self.client.post('/creditors/add/', {
            'creditor_account_name': 'Bob',
            'registration_date': '2025-12-01',
            'principal': '5000.00',
            'comment': 'Prior year receivable',
        })
        c2 = Creditor.objects.get(user=self.user, name='Bob')
        self.assertIsNone(c2.disbursement_tx)
        self.assertEqual(float(mpesa.balance), 12000.0)
        self.assertEqual(float(bank.balance), 5000.0)

        # 4. Record partial payment from Alice into Equity Bank (3,000)
        self.client.post(f'/creditors/{c1.id}/receive/', {
            'to_account': bank.id,
            'amount': '3000.00',
            'transaction_date': '2026-01-20',
            'comment': 'First installment',
            'next': '/creditors/',
        })
        c1.refresh_from_db()
        self.assertEqual(float(c1.balance), 5000.0)
        self.assertEqual(float(bank.balance), 8000.0)

        # 5. Overpayment rejected
        res_overpay = self.client.post('/creditors/receive/', {
            'creditor': c1.id,
            'to_account': bank.id,
            'amount': '5000.01',
            'transaction_date': '2026-01-25',
            'next': '/creditors/payments/',
        }, follow=True)
        self.assertContains(res_overpay, 'cannot exceed the remaining balance')
        self.assertEqual(float(c1.balance), 5000.0)

        # 6. Edit creditor principal below received (3,000) rejected
        res_bad_edit = self.client.post('/creditors/add/', {
            'id': c1.id,
            'account': alice_acct.id,
            'source_account': mpesa.id,
            'registration_date': '2026-01-10',
            'principal': '2000.00',
        }, follow=True)
        self.assertContains(res_bad_edit, 'cannot be less than already received payments')

        # 7. Edit creditor disbursement tx and payment tx from /transactions/
        res_tx_list = self.client.get('/transactions/?date=2026-01-10')
        self.assertContains(res_tx_list, 'Creditor Disbursement')
        pay_tx = Transaction.objects.get(user=self.user, creditor=c1)
        self.client.post(f'/transactions/{pay_tx.id}/edit/', {
            'transaction_date': '2026-01-21',
            'to_account': mpesa.id,
            'amount': '3500.00',
            'description': 'Adjusted installment',
            'is_active': 'on',
            'next': '/creditors/payments/',
        })
        pay_tx.refresh_from_db()
        self.assertEqual(pay_tx.to_account_id, mpesa.id)
        self.assertEqual(float(pay_tx.amount), 3500.0)
        self.assertEqual(float(c1.balance), 4500.0)
        self.assertEqual(float(mpesa.balance), 15500.0)
        self.assertEqual(float(bank.balance), 5000.0)

        # 8. Receive payment with default "Existing balance (do not add to account)" option
        res_cred_page = self.client.get('/creditors/')
        self.assertContains(res_cred_page, '<option value="" selected>-- Existing balance (do not add to account) --</option>')
        res_pay_page_pre = self.client.get('/creditors/payments/')
        self.assertContains(res_pay_page_pre, '<option value="" selected>-- Existing balance (do not add to account) --</option>')

        self.client.post(f'/creditors/{c2.id}/receive/', {
            'to_account': '',
            'amount': '1000.00',
            'transaction_date': '2026-01-22',
            'comment': 'Prior balance settlement',
            'next': '/creditors/payments/',
        })
        c2_pay_tx = Transaction.objects.get(user=self.user, creditor=c2)
        self.assertIsNone(c2_pay_tx.to_account)
        self.assertEqual(float(c2.balance), 4000.0)
        self.assertEqual(float(mpesa.balance), 15500.0)
        self.assertEqual(float(bank.balance), 5000.0)

        # Editing existing-balance creditor payment in /transactions/ keeps to_account=None
        self.client.post(f'/transactions/{c2_pay_tx.id}/edit/', {
            'transaction_date': '2026-01-22',
            'to_account': '',
            'amount': '1500.00',
            'description': 'Prior balance settlement updated',
            'is_active': 'on',
            'next': '/creditors/payments/',
        })
        c2_pay_tx.refresh_from_db()
        self.assertIsNone(c2_pay_tx.to_account)
        self.assertEqual(float(c2.balance), 3500.0)
        self.assertEqual(float(mpesa.balance), 15500.0)

        # 9. Settle remaining 4,500 on c1 -> settled creditor hidden from #recv-creditor dropdown
        self.client.post('/creditors/receive/', {
            'creditor': c1.id,
            'to_account': mpesa.id,
            'amount': '4500.00',
            'transaction_date': '2026-02-05',
            'comment': 'Final settlement',
            'next': '/creditors/payments/',
        })
        self.assertEqual(float(c1.balance), 0.0)
        res_pay_page = self.client.get('/creditors/payments/')
        self.assertEqual(res_pay_page.status_code, 200)
        self.assertContains(res_pay_page, 'Existing balance')
        self.assertEqual([c.id for c in res_pay_page.context['unpaid_creditors']], [c2.id])

        # 10. Analysis matrix for 2026 & 2025
        analysis_2026 = compute_creditor_analysis(self.user, year=2026)
        self.assertEqual(analysis_2026['grand_year_given'], 8000.0)
        self.assertEqual(analysis_2026['grand_year_received'], 9500.0)
        self.assertEqual(analysis_2026['grand_balance'], 3500.0)

        res_analysis = self.client.get('/creditors/analysis/?year=2025')
        self.assertEqual(res_analysis.status_code, 200)
        self.assertContains(res_analysis, 'Bob')

        # 11. Delete creditor record
        res_del = self.client.post(f'/creditors/{c2.id}/delete/', follow=True)
        self.assertEqual(res_del.status_code, 200)
        self.assertFalse(Creditor.objects.filter(pk=c2.id).exists())

    def test_budget_deactivated_category_type_breakdown_and_burn_rate(self):
        acct = Account.objects.create(
            user=self.user, name='Cash', kind='cash', opening_balance=Decimal('100000.00'), is_default=True
        )
        grp = BudgetGroupCategory.objects.create(user=self.user, name='ESSENTIALS', priority=1)
        bcat_needs = BudgetCategory.objects.create(
            user=self.user, grouping=grp, name='Groceries', category_type='needs', is_active=True
        )
        bcat_wants = BudgetCategory.objects.create(
            user=self.user, grouping=grp, name='Dining Out', category_type='wants', is_active=True
        )
        bcat_savings = BudgetCategory.objects.create(
            user=self.user, grouping=grp, name='Emergency Fund', category_type='savings', is_active=True
        )
        bcat_inactive = BudgetCategory.objects.create(
            user=self.user, grouping=grp, name='Archived Hobby', category_type='wants', is_active=False
        )
        scat_groceries = SpentCategory.objects.create(
            user=self.user, budget_category=bcat_needs, name='Supermarket'
        )

        cur_start = self.today.replace(day=1)
        cur_end = (cur_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        budget = Budget.objects.create(
            user=self.user,
            name='Active Monthly Budget',
            description='Household 50/30/20 test plan',
            start_date=cur_start,
            end_date=cur_end,
            allocated_amount=Decimal('20000.00'),
        )
        BudgetItem.objects.create(budget=budget, budget_category=bcat_needs, amount=Decimal('10000.00'))
        BudgetItem.objects.create(budget=budget, budget_category=bcat_wants, amount=Decimal('6000.00'))
        BudgetItem.objects.create(budget=budget, budget_category=bcat_savings, amount=Decimal('4000.00'))

        # Second budget with different split and allocated_amount=0 (falls back to planned sum for burn rate)
        prev_end = cur_start - timedelta(days=1)
        prev_start = prev_end.replace(day=1)
        other_budget = Budget.objects.create(
            user=self.user,
            name='Previous Budget',
            description='Savings-heavy month',
            start_date=prev_start,
            end_date=prev_end,
            allocated_amount=Decimal('0.00'),
        )
        BudgetItem.objects.create(budget=other_budget, budget_category=bcat_needs, amount=Decimal('2000.00'))
        BudgetItem.objects.create(budget=other_budget, budget_category=bcat_savings, amount=Decimal('8000.00'))

        # Record 5,000 spend in active budget period -> 25% burn rate on 20,000 allocated
        Transaction.objects.create(
            user=self.user,
            kind='expense',
            account=acct,
            spent_category=scat_groceries,
            amount=Decimal('5000.00'),
            transaction_date=self.today,
            description='Weekly groceries',
            is_active=True,
        )

        res = self.client.get('/budget/')
        self.assertEqual(res.status_code, 200)

        # 1. Deactivated category must not show up in Add budget item linked budget category dropdown
        dropdown_ids = [c.id for c in res.context['budget_categories']]
        self.assertIn(bcat_needs.id, dropdown_ids)
        self.assertNotIn(bcat_inactive.id, dropdown_ids)
        self.assertNotContains(res, f'<option value="{bcat_inactive.id}">')

        # Server-side guard also blocks adding deactivated category
        res_post_inactive = self.client.post('/budget/item/save/', {
            'budget': budget.id,
            'budget_category': bcat_inactive.id,
            'amount': '500.00',
        })
        self.assertEqual(res_post_inactive.status_code, 302)
        self.assertFalse(BudgetItem.objects.filter(budget=budget, budget_category=bcat_inactive).exists())

        # 2. Needs / Wants / Savings percentages calculated and displayed next to Budget Description
        self.assertEqual(res.context['type_breakdown']['needs_pct'], 50.0)
        self.assertEqual(res.context['type_breakdown']['wants_pct'], 30.0)
        self.assertEqual(res.context['type_breakdown']['savings_pct'], 20.0)
        self.assertContains(res, 'Household 50/30/20 test plan')
        self.assertContains(res, 'Needs 50%')
        self.assertContains(res, 'Wants 30%')
        self.assertContains(res, 'Savings 20%')

        # 3. Burn rate percentage next to Actual Spent in Period
        self.assertEqual(res.context['burn_rate_pct'], 25.0)
        self.assertContains(res, '25% Burn Rate')

        # Verify switching to another budget computes its own percentages & fallback burn rate
        Transaction.objects.create(
            user=self.user,
            kind='expense',
            account=acct,
            spent_category=scat_groceries,
            amount=Decimal('12500.00'),
            transaction_date=prev_start,
            description='Prior month big expense',
            is_active=True,
        )
        res_other = self.client.get(f'/budget/?budget={other_budget.id}')
        self.assertEqual(res_other.status_code, 200)
        self.assertEqual(res_other.context['type_breakdown']['needs_pct'], 20.0)
        self.assertEqual(res_other.context['type_breakdown']['wants_pct'], 0.0)
        self.assertEqual(res_other.context['type_breakdown']['savings_pct'], 80.0)
        self.assertContains(res_other, 'Needs 20%')
        self.assertContains(res_other, 'Wants 0%')
        self.assertContains(res_other, 'Savings 80%')
        self.assertEqual(res_other.context['burn_rate_pct'], 125.0)
        self.assertContains(res_other, '125% Burn Rate')


class RevenueAndInflowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='revuser', password='password123')
        self.other_user = User.objects.create_user(username='otherrev', password='password123')
        self.client.force_login(self.user)
        self.today = timezone.localdate()
        self.bank = Account.objects.create(
            user=self.user, name='KCB Bank', kind='bank', opening_balance=Decimal('1000.00'), is_default=True
        )
        self.mpesa = Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('500.00')
        )
        self.creditor_acct = Account.objects.create(
            user=self.user, name='John Receivable', kind='creditors'
        )
        self.archived_acct = Account.objects.create(
            user=self.user, name='Old Bank', kind='bank', is_archived=True
        )

    def test_create_revenue_source_and_receive_salary_as_inflow(self):
        # 1. Create a Salary revenue source
        res_src = self.client.post('/revenue/sources/save/', {
            'name': 'Monthly Salary',
            'source_type': 'salary',
            'payer_name': 'Acme Corp',
            'default_account': self.bank.id,
            'description': 'Primary employment salary',
        })
        self.assertEqual(res_src.status_code, 302)
        salary = RevenueSource.objects.get(user=self.user, name='Monthly Salary')
        self.assertEqual(salary.source_type, 'salary')
        self.assertEqual(salary.payer_name, 'Acme Corp')
        self.assertEqual(salary.default_account, self.bank)

        # 2. Receive money from Salary into KCB Bank
        res_recv = self.client.post('/revenue/receive/', {
            'revenue_source': salary.id,
            'account': self.bank.id,
            'amount': '50000.00',
            'transaction_date': self.today.isoformat(),
            'description': 'December Salary',
        })
        self.assertEqual(res_recv.status_code, 302)

        tx = Transaction.objects.get(user=self.user, revenue_source=salary)
        self.assertEqual(tx.kind, 'income')
        self.assertEqual(tx.account, self.bank)
        self.assertEqual(tx.amount, Decimal('50000.00'))
        self.assertEqual(tx.description, 'December Salary')

        # Account balance increased
        self.bank.refresh_from_db()
        self.assertEqual(self.bank.balance, Decimal('51000.00'))
        self.assertEqual(salary.total_received, Decimal('50000.00'))
        self.assertEqual(salary.received_count, 1)

        # Recorded as inflow in Account Insights
        insights = compute_account_insights(
            self.bank, month_str=self.today.strftime('%Y-%m'), timeframe='month'
        )
        self.assertEqual(insights['inflow']['income'], 50000.0)
        self.assertEqual(insights['inflow']['total'], 50000.0)
        self.assertEqual(len(insights['top_revenue_sources']), 1)
        self.assertEqual(insights['top_revenue_sources'][0]['name'], 'Monthly Salary')
        self.assertEqual(insights['top_revenue_sources'][0]['total_received'], 50000.0)
        self.assertEqual(insights['top_revenue_sources'][0]['percentage'], 100.0)

        # Included in Dashboard summary & NOT in Today's Spends
        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['income'], 50000.0)
        self.assertEqual(summary['left'], 50000.0)
        res_today = self.client.get('/')
        self.assertNotContains(res_today, 'December Salary')

    def test_inline_service_source_receive_with_fee_and_accounts_redirect(self):
        # Receive payment for a service rendered directly via inline new source (e.g. from Accounts modal)
        res = self.client.post('/revenue/receive/', {
            'new_source_name': 'Plumbing Repair Service',
            'source_type': 'service',
            'payer_name': 'Jane Wanjiku',
            'account': self.mpesa.id,
            'amount': '4000.00',
            'fee': '50.00',
            'transaction_date': self.today.isoformat(),
            'next': '/accounts/',
        })
        self.assertRedirects(res, '/accounts/')

        src = RevenueSource.objects.get(user=self.user, name='Plumbing Repair Service')
        self.assertEqual(src.source_type, 'service')
        self.assertEqual(src.payer_name, 'Jane Wanjiku')
        self.assertEqual(src.default_account, self.mpesa)

        tx = Transaction.objects.get(user=self.user, revenue_source=src)
        self.assertEqual(tx.kind, 'income')
        self.assertEqual(tx.fee, Decimal('50.00'))

        # Account balance reflects net inflow (500 + 4000 - 50 = 4450)
        self.mpesa.refresh_from_db()
        self.assertEqual(self.mpesa.balance, Decimal('4450.00'))

        # Insights show gross income inflow & fee outflow -> net_flow = 3950
        insights = compute_account_insights(
            self.mpesa, month_str=self.today.strftime('%Y-%m'), timeframe='month'
        )
        self.assertEqual(insights['inflow']['income'], 4000.0)
        self.assertEqual(insights['outflow']['fees'], 50.0)
        self.assertEqual(insights['net_flow'], 3950.0)

        # Case-insensitive reuse via resolve_or_create_revenue_source
        reused, created = resolve_or_create_revenue_source(
            self.user, source_name='plumbing repair service'
        )
        self.assertFalse(created)
        self.assertEqual(reused.id, src.id)

    def test_receive_validation_rejects_party_archived_and_invalid_fee(self):
        src = RevenueSource.objects.create(user=self.user, name='Consulting', source_type='service')

        # Reject creditor/debtor non-liquid account
        self.client.post('/revenue/receive/', {
            'revenue_source': src.id,
            'account': self.creditor_acct.id,
            'amount': '1000.00',
        })
        self.assertEqual(Transaction.objects.filter(user=self.user, kind='income').count(), 0)

        # Reject archived account
        self.client.post('/revenue/receive/', {
            'revenue_source': src.id,
            'account': self.archived_acct.id,
            'amount': '1000.00',
        })
        self.assertEqual(Transaction.objects.filter(user=self.user, kind='income').count(), 0)

        # Reject fee >= amount
        self.client.post('/revenue/receive/', {
            'revenue_source': src.id,
            'account': self.bank.id,
            'amount': '500.00',
            'fee': '500.00',
        })
        self.assertEqual(Transaction.objects.filter(user=self.user, kind='income').count(), 0)

        # Reject missing source
        self.client.post('/revenue/receive/', {
            'account': self.bank.id,
            'amount': '500.00',
        })
        self.assertEqual(Transaction.objects.filter(user=self.user, kind='income').count(), 0)

    def test_revenue_pages_analysis_and_transactions_integration(self):
        salary = RevenueSource.objects.create(user=self.user, name='Salary', source_type='salary')
        service = RevenueSource.objects.create(user=self.user, name='Design Work', source_type='service')

        # Add income via /transactions/add/ linked to a revenue source
        self.client.post('/transactions/add/', {
            'kind': 'income',
            'account': self.bank.id,
            'revenue_source': salary.id,
            'amount': '30000.00',
            'transaction_date': date(self.today.year, 1, 15).isoformat(),
            'description': 'Jan Pay',
        })
        # Add income via /revenue/receive/
        self.client.post('/revenue/receive/', {
            'revenue_source': service.id,
            'account': self.mpesa.id,
            'amount': '7500.00',
            'transaction_date': date(self.today.year, 2, 10).isoformat(),
            'description': 'UI Redesign',
        })
        # Add unspecified income via /transactions/add/
        self.client.post('/transactions/add/', {
            'kind': 'income',
            'account': self.bank.id,
            'amount': '1500.00',
            'transaction_date': date(self.today.year, 2, 20).isoformat(),
            'description': 'Cashback',
        })

        # Edit Jan Pay to switch source to Design Work
        jan_tx = Transaction.objects.get(user=self.user, description='Jan Pay')
        self.client.post(f'/transactions/{jan_tx.id}/edit/', {
            'kind': 'income',
            'account': self.bank.id,
            'revenue_source': service.id,
            'amount': '30000.00',
            'transaction_date': date(self.today.year, 1, 15).isoformat(),
            'description': 'Jan Service Retainer',
            'is_active': 'on',
        })
        jan_tx.refresh_from_db()
        self.assertEqual(jan_tx.revenue_source, service)

        # Check monthly analysis matrix
        analysis = compute_revenue_analysis(self.user, year=self.today.year)
        self.assertEqual(analysis['grand_year_total'], 39000.0)
        self.assertEqual(analysis['monthly_totals'][0]['amount'], 30000.0)
        self.assertEqual(analysis['monthly_totals'][1]['amount'], 9000.0)

        # Render all three Revenue tabs + Accounts Receive modal + Insights modal
        for url in (
            '/revenue/',
            '/revenue/inflows/',
            f'/revenue/inflows/?source={service.id}',
            '/revenue/analysis/',
            f'/accounts/?insights={self.mpesa.id}',
        ):
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200)

        res_inflows = self.client.get(f'/revenue/inflows/?source={service.id}')
        self.assertContains(res_inflows, 'UI Redesign')
        self.assertContains(res_inflows, 'Jan Service Retainer')
        self.assertNotContains(res_inflows, 'Cashback')

        # Toggle & delete source
        self.client.post(f'/revenue/sources/{salary.id}/toggle/')
        salary.refresh_from_db()
        self.assertFalse(salary.is_active)

        # Cross-user isolation: other user cannot edit/toggle/delete or receive into user's source
        self.client.force_login(self.other_user)
        other_acct = Account.objects.create(user=self.other_user, name='Other Bank', kind='bank')
        res_404 = self.client.post(f'/revenue/sources/{service.id}/delete/')
        self.assertEqual(res_404.status_code, 404)
        res_404_recv = self.client.post('/revenue/receive/', {
            'revenue_source': service.id,
            'account': other_acct.id,
            'amount': '100.00',
        })
        self.assertEqual(res_404_recv.status_code, 404)
        self.assertTrue(RevenueSource.objects.filter(pk=service.id).exists())


class SavingsAccountAndReversalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='saveuser', password='password123')
        self.other_user = User.objects.create_user(username='othersave', password='password123')
        self.client.force_login(self.user)
        self.today = timezone.localdate()

        self.bank = Account.objects.create(
            user=self.user, name='Main Bank', kind='bank',
            opening_balance=Decimal('50000.00'), is_default=True,
        )
        self.mmf = Account.objects.create(
            user=self.user, name='CIC MMF', kind='mmf',
            opening_balance=Decimal('10000.00'), is_pot=True,
        )
        self.group = BudgetGroupCategory.objects.create(user=self.user, name='SAVINGS', priority=1)
        self.bcat = BudgetCategory.objects.create(
            user=self.user, grouping=self.group, name='Emergency Fund', category_type='savings', is_active=True
        )
        self.scat = SpentCategory.objects.create(
            user=self.user,
            budget_category=self.bcat,
            name='MMF Deposit',
            is_savings=True,
            savings_account=self.mmf,
            is_active=True,
        )
        month_start = self.today.replace(day=1)
        last_day = calendar.monthrange(self.today.year, self.today.month)[1]
        month_end = self.today.replace(day=last_day)
        self.budget = Budget.objects.create(
            user=self.user,
            name='Monthly Plan',
            start_date=month_start,
            end_date=month_end,
            allocated_amount=Decimal('20000.00'),
        )
        BudgetItem.objects.create(budget=self.budget, budget_category=self.bcat, amount=Decimal('10000.00'))

    def test_categories_save_links_and_clears_savings_account(self):
        # Update with is_savings=on and savings_account set
        res = self.client.post('/categories/save/', {
            'tier': 'spent',
            'id': self.scat.id,
            'name': 'MMF Deposit',
            'budget_category': self.bcat.id,
            'is_savings': 'on',
            'savings_account': self.mmf.id,
            'is_active': 'on',
            'is_active_submitted': '1',
        })
        self.assertEqual(res.status_code, 302)
        self.scat.refresh_from_db()
        self.assertTrue(self.scat.is_savings)
        self.assertEqual(self.scat.savings_account_id, self.mmf.id)

        # Unchecking is_savings clears savings_account
        self.client.post('/categories/save/', {
            'tier': 'spent',
            'id': self.scat.id,
            'name': 'MMF Deposit',
            'budget_category': self.bcat.id,
            'savings_account': self.mmf.id,
            'is_active': 'on',
            'is_active_submitted': '1',
        })
        self.scat.refresh_from_db()
        self.assertFalse(self.scat.is_savings)
        self.assertIsNone(self.scat.savings_account_id)

        # Cross-user isolation: other user cannot link self.mmf
        self.client.force_login(self.other_user)
        res_404 = self.client.post('/categories/save/', {
            'tier': 'spent',
            'name': 'Hijack Save',
            'is_savings': 'on',
            'savings_account': self.mmf.id,
            'is_active_submitted': '1',
        })
        self.assertEqual(res_404.status_code, 404)

    def test_today_savings_transfer_updates_accounts_and_budget(self):
        # Same-account transfer is rejected
        self.client.post('/today/save/', {
            'date': self.today.isoformat(),
            'account': self.mmf.id,
            'category': self.scat.id,
            'amount': '1000.00',
            'narrative': 'Self transfer',
        })
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 0)

        # Valid savings contribution from bank -> mmf
        res = self.client.post('/today/save/', {
            'date': self.today.isoformat(),
            'account': self.bank.id,
            'category': self.scat.id,
            'amount': '6000.00',
            'narrative': 'Monthly MMF save',
        })
        self.assertEqual(res.status_code, 302)
        tx = Transaction.objects.get(user=self.user)
        self.assertEqual(tx.kind, 'transfer')
        self.assertEqual(tx.account_id, self.bank.id)
        self.assertEqual(tx.to_account_id, self.mmf.id)
        self.assertEqual(tx.spent_category_id, self.scat.id)
        self.assertFalse(tx.is_savings_reversal)

        self.bank.refresh_from_db()
        self.mmf.refresh_from_db()
        self.assertEqual(self.bank.balance, Decimal('44000.00'))
        self.assertEqual(self.mmf.balance, Decimal('16000.00'))

        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['spent'], 6000.0)
        self.assertEqual(summary['today_spent'], 6000.0)
        self.assertEqual(summary['total_balance'], 60000.0)
        bitem = next(b for b in summary['budget'] if b['category_id'] == self.bcat.id)
        self.assertEqual(bitem['actual'], 6000.0)
        self.assertEqual(bitem['remaining'], 4000.0)

        # Budget view and Today view render cleanly with updated spend
        res_budget = self.client.get('/budget/')
        self.assertEqual(res_budget.status_code, 200)
        self.assertEqual(res_budget.context['actual_spent_period'], Decimal('6000.00'))
        res_today = self.client.get('/')
        self.assertEqual(res_today.status_code, 200)
        self.assertEqual(res_today.context['today_total'], Decimal('6000.00'))
        self.assertContains(res_today, 'CIC MMF')

    def test_transactions_add_and_same_period_reversal_transfer(self):
        # Record savings contribution via transactions/add as expense -> auto-converts to transfer
        self.client.post('/transactions/add/', {
            'kind': 'expense',
            'account': self.bank.id,
            'category': self.scat.id,
            'amount': '5000.00',
            'transaction_date': self.today.isoformat(),
            'description': 'Save to MMF',
        })
        deposit = Transaction.objects.get(user=self.user)
        self.assertEqual(deposit.kind, 'transfer')
        self.assertEqual(deposit.to_account_id, self.mmf.id)

        # Reversal without category is rejected
        self.client.post('/accounts/transfer/', {
            'from_account': self.mmf.id,
            'to_account': self.bank.id,
            'amount': '1000.00',
            'transaction_date': self.today.isoformat(),
            'is_savings_reversal': 'on',
        })
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 1)

        # Two same-period reversal transfers on the same day should succeed (not blocked by unique constraint)
        self.client.post('/accounts/transfer/', {
            'from_account': self.mmf.id,
            'to_account': self.bank.id,
            'spent_category': self.scat.id,
            'amount': '1500.00',
            'transaction_date': self.today.isoformat(),
            'is_savings_reversal': 'on',
            'narrative': 'Pull back part 1',
        })
        self.client.post('/transactions/add/', {
            'kind': 'transfer',
            'account': self.mmf.id,
            'to_account': self.bank.id,
            'budget_category': self.bcat.id,
            'amount': '500.00',
            'transaction_date': self.today.isoformat(),
            'is_savings_reversal': 'on',
            'description': 'Pull back part 2',
        })
        self.assertEqual(Transaction.objects.filter(user=self.user, is_savings_reversal=True).count(), 2)

        # Plain withdrawal transfer (different period / no undo flag) must stay budget-neutral
        self.client.post('/accounts/transfer/', {
            'from_account': self.mmf.id,
            'to_account': self.bank.id,
            'amount': '1000.00',
            'transaction_date': self.today.isoformat(),
            'narrative': 'Old savings withdrawal',
        })

        self.bank.refresh_from_db()
        self.mmf.refresh_from_db()
        # 50000 - 5000 + 1500 + 500 + 1000 = 48000; MMF: 10000 + 5000 - 3000 = 12000
        self.assertEqual(self.bank.balance, Decimal('48000.00'))
        self.assertEqual(self.mmf.balance, Decimal('12000.00'))

        # Budget spent = 5000 - 1500 - 500 = 3000 (the plain 1000 withdrawal does NOT affect budget or income)
        summary = compute_summary(self.user, self.today.strftime('%Y-%m'))
        self.assertEqual(summary['spent'], 3000.0)
        self.assertEqual(summary['today_spent'], 3000.0)
        self.assertEqual(summary['income'], 0.0)
        bitem = next(b for b in summary['budget'] if b['category_id'] == self.bcat.id)
        self.assertEqual(bitem['actual'], 3000.0)
        self.assertEqual(bitem['remaining'], 7000.0)

        res_budget = self.client.get('/budget/')
        self.assertEqual(res_budget.context['actual_spent_period'], Decimal('3000.00'))
        res_today = self.client.get('/')
        self.assertEqual(res_today.context['today_total'], Decimal('3000.00'))
        self.assertContains(res_today, 'Savings Undo')

        # Transactions page renders badges cleanly
        res_tx = self.client.get(f'/transactions/?date={self.today.isoformat()}')
        self.assertEqual(res_tx.status_code, 200)
        self.assertContains(res_tx, 'Undo budget spent')

        # Weekly report also reflects net savings spend (3000)
        report = compute_weekly_executive_summary(self.user, week_str=self.today.isoformat(), reference_date=self.today)
        self.assertEqual(report['kpis']['week_spend'], 3000.0)


class MpesaSmsWorkflowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='mpesa_user', password='pw')
        self.client.login(username='mpesa_user', password='pw')
        self.mpesa_acct = Account.objects.create(
            user=self.user, name='M-Pesa', kind='mpesa', opening_balance=Decimal('20000.00'), is_default=True
        )
        self.grp = BudgetGroupCategory.objects.create(user=self.user, name='UPKEEP', priority=1)
        self.bcat_food = BudgetCategory.objects.create(
            user=self.user, grouping=self.grp, name='FOOD & SHOPPING', category_type='needs'
        )
        self.bcat_elec = BudgetCategory.objects.create(
            user=self.user, grouping=self.grp, name='ELECTRICITY', category_type='needs'
        )
        self.bcat_fees = BudgetCategory.objects.create(
            user=self.user, grouping=self.grp, name='TRANSACTION FEES', category_type='wants'
        )
        self.scat_groceries = SpentCategory.objects.create(
            user=self.user, budget_category=self.bcat_food, name='Supermarket'
        )
        self.scat_kplc = SpentCategory.objects.create(
            user=self.user, budget_category=self.bcat_elec, name='KPLC Tokens'
        )

    def test_parse_mpesa_sms_extracts_fields_date_and_payment_time(self):
        from datetime import time as dt_time
        from .mpesa import parse_mpesa_sms

        sms1 = (
            "UA12BC34DE Confirmed. Ksh550.00 paid to NAIVAS SUPERMARKET. "
            "on 28/12/26 at 12:34 PM.New M-PESA balance is Ksh4,450.00. Transaction cost, Ksh0.00."
        )
        p1 = parse_mpesa_sms(sms1)
        self.assertEqual(p1['mpesa_code'], 'UA12BC34DE')
        self.assertEqual(p1['tx_type'], 'Lipa na M-Pesa')
        self.assertEqual(p1['amount'], Decimal('550.00'))
        self.assertEqual(p1['tx_cost'], Decimal('0.00'))
        self.assertEqual(p1['entity'], 'NAIVAS SUPERMARKET')
        self.assertEqual(p1['transaction_date'], date(2026, 12, 28))
        self.assertEqual(p1['payment_time'], dt_time(12, 34))

        sms2 = (
            "UA12BC34DF Confirmed. Ksh1,500.00 sent to KPLC PREPAID for account 14223344556 "
            "on 28/12/26 at 9:05 AM. New M-PESA balance is Ksh2,950.00. Transaction cost, Ksh23.00."
        )
        p2 = parse_mpesa_sms(sms2)
        self.assertEqual(p2['tx_type'], 'Paybill')
        self.assertEqual(p2['amount'], Decimal('1500.00'))
        self.assertEqual(p2['tx_cost'], Decimal('23.00'))
        self.assertEqual(p2['entity'], 'KPLC PREPAID')
        self.assertEqual(p2['paybill_account'], '14223344556')
        self.assertEqual(p2['payment_time'], dt_time(9, 5))

    def test_api_ingest_token_auth_batch_and_deduplication(self):
        from .models import MpesaMessage
        from .mpesa import get_or_create_mpesa_config

        config = get_or_create_mpesa_config(self.user)
        payload = {
            'source_app': 'my_android_app',
            'messages': [
                {'message': 'UA12BC34DE Confirmed. Ksh500.00 paid to NAIVAS. on 28/12/26 at 12:34 PM. Transaction cost, Ksh0.00.'},
                {'message': 'UA12BC34DF Confirmed. Ksh1,200.00 sent to KPLC for account 12345 on 28/12/26 at 2:10 PM. Transaction cost, Ksh23.00.'},
            ],
        }
        # Reject missing/bad token
        unauth = self.client.post('/api/mpesa/ingest/', data='{}', content_type='application/json')
        self.assertEqual(unauth.status_code, 401)

        # Accept valid Bearer token
        res = self.client.post(
            '/api/mpesa/ingest/',
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {config.api_token}',
        )
        self.assertEqual(res.status_code, 201)
        data = res.json()
        self.assertEqual(data['received'], 2)
        self.assertEqual(data['skipped_duplicates'], 0)
        self.assertEqual(MpesaMessage.objects.filter(user=self.user).count(), 2)

        # Re-sending same M-Pesa codes deduplicates
        res_dup = self.client.post(
            '/api/mpesa/ingest/',
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_X_API_KEY=config.api_token,
        )
        self.assertEqual(res_dup.status_code, 201)
        self.assertEqual(res_dup.json()['received'], 0)
        self.assertEqual(res_dup.json()['skipped_duplicates'], 2)

    def test_online_training_both_modes_and_post_updates_pesatrack(self):
        from .models import MpesaCategorizerModel, MpesaMessage
        from .mpesa import ingest_mpesa_messages

        msgs, _ = ingest_mpesa_messages(self.user, [
            'UA12BC34AA Confirmed. Ksh400.00 paid to NAIVAS. on 28/12/26 at 10:15 AM. Transaction cost, Ksh0.00.',
            'UA12BC34AB Confirmed. Ksh600.00 paid to CARREFOUR. on 28/12/26 at 4:45 PM. Transaction cost, Ksh0.00.',
            'UA12BC34AC Confirmed. Ksh1,000.00 sent to KPLC for account 998877 on 28/12/26 at 6:00 PM. Transaction cost, Ksh23.00.',
        ])
        m1, m2, m3 = msgs

        # 1. Process in Spent Category mode
        res_proc = self.client.post('/mpesa/process/', {'category_mode': 'spent'})
        self.assertEqual(res_proc.status_code, 302)
        m1.refresh_from_db()
        self.assertEqual(m1.status, 'processed')

        # 2. Online single-example training on m1 -> Supermarket
        res_train1 = self.client.post(f'/mpesa/{m1.id}/train/', {
            'category_mode': 'spent',
            'category_id': self.scat_groceries.id,
        })
        self.assertEqual(res_train1.status_code, 302)
        spent_model = MpesaCategorizerModel.objects.get(user=self.user, category_mode='spent')
        self.assertEqual(spent_model.trained_examples_count, 1)

        # Ingesting another NAIVAS SMS should now immediately predict Supermarket from memory/ML
        msgs2, _ = ingest_mpesa_messages(self.user, [
            'UA12BC34AD Confirmed. Ksh300.00 paid to NAIVAS. on 29/12/26 at 11:00 AM. Transaction cost, Ksh0.00.',
        ])
        m4 = msgs2[0]
        self.client.post('/mpesa/process/', {'category_mode': 'spent'})
        m4.refresh_from_db()
        self.assertEqual(m4.predicted_spent_category_id, self.scat_groceries.id)
        self.assertEqual(m4.prediction_source, 'memory')

        # 3. Online batch training in Budget Category mode on m2 & m3
        res_batch = self.client.post('/mpesa/batch/', {
            'action': 'train_batch',
            'category_mode': 'budget',
            'selected_ids': [m2.id, m3.id],
            f'cat_{m2.id}': self.bcat_food.id,
            f'cat_{m3.id}': self.bcat_elec.id,
        })
        self.assertEqual(res_batch.status_code, 302)
        budget_model = MpesaCategorizerModel.objects.get(user=self.user, category_mode='budget')
        self.assertEqual(budget_model.trained_examples_count, 2)

        # 4. Post m1 (Spent mode) and m2 (same day, Spent mode -> let's test same-day Spent merge!)
        self.client.post(f'/mpesa/{m2.id}/train/', {
            'category_mode': 'spent',
            'category_id': self.scat_groceries.id,
        })
        res_post = self.client.post('/mpesa/batch/', {
            'action': 'post_selected',
            'category_mode': 'spent',
            'selected_ids': [m1.id, m2.id],
            'account_id': self.mpesa_acct.id,
        })
        self.assertEqual(res_post.status_code, 302)
        m1.refresh_from_db()
        m2.refresh_from_db()
        self.assertEqual(m1.status, 'posted')
        self.assertEqual(m2.status, 'posted')
        # Both same-day, same-category, same-account messages merged into one Transaction (400 + 600 = 1000)
        self.assertEqual(m1.posted_transaction_id, m2.posted_transaction_id)
        self.assertEqual(m1.posted_transaction.amount, Decimal('1000.00'))
        self.assertIsNotNone(m1.posted_transaction.transaction_time)

        # 5. Post m3 in Budget mode (tracks fee + budget_category)
        self.client.post(f'/mpesa/{m3.id}/train/', {
            'category_mode': 'budget',
            'category_id': self.bcat_elec.id,
        })
        res_post3 = self.client.post(f'/mpesa/{m3.id}/post/', {
            'category_mode': 'budget',
            'category_id': self.bcat_elec.id,
            'account_id': self.mpesa_acct.id,
        })
        self.assertEqual(res_post3.status_code, 302)
        m3.refresh_from_db()
        self.assertEqual(m3.status, 'posted')
        self.assertEqual(m3.posted_transaction.budget_category_id, self.bcat_elec.id)
        self.assertEqual(m3.posted_transaction.fee, Decimal('23.00'))
        self.assertEqual(m3.posted_transaction.fee_budget_category_id, self.bcat_fees.id)

        # Verify inbox page renders cleanly
        res_inbox = self.client.get('/mpesa/')
        self.assertEqual(res_inbox.status_code, 200)
        self.assertContains(res_inbox, 'M-Pesa SMS Inbox')
        self.assertContains(res_inbox, 'clearMpesaSelection()')
        self.assertContains(res_inbox, 'value="delete_selected"')
        self.assertContains(res_inbox, 'openMpesaSmsModal(this)')
        self.assertContains(res_inbox, 'id="mpesa-sms-modal"')
        self.assertContains(res_inbox, 'http://testserver</code>')
        self.assertNotContains(res_inbox, '/api/mpesa/ingest/')

    def test_batch_delete_selected_clears_messages_without_posting(self):
        from .models import MpesaMessage, Transaction
        from .mpesa import ingest_mpesa_messages

        msgs, _ = ingest_mpesa_messages(self.user, [
            'UC11AA11AA Confirmed. Ksh250.00 paid to JAVA HOUSE. on 28/12/26 at 8:00 AM. Transaction cost, Ksh0.00.',
            'UC22BB22BB Confirmed. Ksh350.00 paid to ARTCAFFE. on 28/12/26 at 9:00 AM. Transaction cost, Ksh0.00.',
            'UC33CC33CC Confirmed. Ksh450.00 paid to NAIVAS. on 28/12/26 at 10:00 AM. Transaction cost, Ksh0.00.',
        ], source_app='manual')
        m1, m2, m3 = msgs

        res = self.client.post('/mpesa/batch/', {
            'action': 'delete_selected',
            'selected_ids': [m1.id, m2.id],
        })
        self.assertEqual(res.status_code, 302)
        self.assertFalse(MpesaMessage.objects.filter(id__in=[m1.id, m2.id]).exists())
        self.assertTrue(MpesaMessage.objects.filter(id=m3.id).exists())
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 0)

    def test_ignored_messages_hidden_unpostable_and_idempotent(self):
        from .models import MpesaMessage, Transaction
        from .mpesa import get_or_create_mpesa_config, ingest_mpesa_messages, post_mpesa_messages

        config = get_or_create_mpesa_config(self.user)
        sms_ignored_expense = 'UD11AA11AA Confirmed. Ksh500.00 paid to NAIVAS. on 28/12/26 at 11:00 AM. Transaction cost, Ksh0.00.'
        sms_ignored_income = 'UD22BB22BB Confirmed. You have received Ksh2,000.00 from JOHN DOE on 28/12/26 at 11:30 AM. New M-PESA balance is Ksh5,000.00.'
        sms_active = 'UD33CC33CC Confirmed. Ksh300.00 paid to CARREFOUR. on 28/12/26 at 12:00 PM. Transaction cost, Ksh0.00.'

        msgs, _ = ingest_mpesa_messages(self.user, [
            sms_ignored_expense,
            sms_ignored_income,
            sms_active,
        ])
        m_exp, m_inc, m_act = msgs

        # Ignore m_exp via single-row action and m_inc via batch action
        self.client.post(f'/mpesa/{m_exp.id}/ignore/')
        self.client.post('/mpesa/batch/', {
            'action': 'ignore_selected',
            'selected_ids': [m_inc.id],
        })
        m_exp.refresh_from_db()
        m_inc.refresh_from_db()
        self.assertEqual(m_exp.status, 'ignored')
        self.assertEqual(m_inc.status, 'ignored')

        # Default inbox ('all') hides ignored messages and counts only non-ignored
        res_inbox = self.client.get('/mpesa/')
        self.assertEqual(res_inbox.status_code, 200)
        self.assertContains(res_inbox, 'All (1)')
        self.assertContains(res_inbox, 'Ignored (2)')
        self.assertContains(res_inbox, 'UD33CC33CC')
        self.assertNotContains(res_inbox, 'UD11AA11AA')
        self.assertNotContains(res_inbox, 'UD22BB22BB')

        # Ignored tab shows ignored messages with Reopen and without Post button
        res_ignored = self.client.get('/mpesa/?status=ignored')
        self.assertEqual(res_ignored.status_code, 200)
        self.assertContains(res_ignored, 'UD11AA11AA')
        self.assertContains(res_ignored, 'UD22BB22BB')
        self.assertContains(res_ignored, 'Reopen')
        self.assertNotContains(res_ignored, 'title="Post to PesaTrack"')

        # Ignored messages are not postable (single post, batch post, and service function)
        self.client.post(f'/mpesa/{m_exp.id}/post/', {
            'category_mode': 'spent',
            'category_id': self.scat_groceries.id,
            'account_id': self.mpesa_acct.id,
        })
        self.client.post(f'/mpesa/{m_inc.id}/post/', {'account_id': self.mpesa_acct.id})
        self.client.post('/mpesa/batch/', {
            'action': 'post_selected',
            'category_mode': 'spent',
            'selected_ids': [m_exp.id, m_inc.id],
            f'cat_{m_exp.id}': self.scat_groceries.id,
            'account_id': self.mpesa_acct.id,
        })
        direct_res = post_mpesa_messages(self.user, [m_exp, m_inc], account=self.mpesa_acct)
        self.assertEqual(direct_res['posted'], 0)
        self.assertEqual(direct_res['merged'], 0)
        self.assertEqual(direct_res['skipped'], 2)
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 0)

        # Re-sending the last N SMS via API retains idempotency for ignored records
        res_reingest = self.client.post(
            '/api/mpesa/ingest/',
            data=json.dumps({
                'source_app': 'android_last_n',
                'messages': [
                    {'message': sms_ignored_expense},
                    {'message': sms_ignored_income},
                    {'message': sms_active},
                ],
            }),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {config.api_token}',
        )
        self.assertEqual(res_reingest.status_code, 201)
        self.assertEqual(res_reingest.json()['received'], 0)
        self.assertEqual(res_reingest.json()['skipped_duplicates'], 3)
        self.assertEqual(MpesaMessage.objects.filter(user=self.user).count(), 3)

        # Reopen restores message to pending and makes it visible in default inbox
        self.client.post(f'/mpesa/{m_exp.id}/ignore/')
        m_exp.refresh_from_db()
        self.assertEqual(m_exp.status, 'pending')
        res_after_reopen = self.client.get('/mpesa/')
        self.assertContains(res_after_reopen, 'All (2)')
        self.assertContains(res_after_reopen, 'UD11AA11AA')

    def test_hide_action_applies_only_to_posted_messages(self):
        from .models import MpesaMessage
        from .mpesa import get_or_create_mpesa_config, ingest_mpesa_messages

        config = get_or_create_mpesa_config(self.user)
        sms_posted_1 = 'UE11AA11AA Confirmed. Ksh400.00 paid to NAIVAS. on 28/12/26 at 10:00 AM. Transaction cost, Ksh0.00.'
        sms_posted_2 = 'UE22BB22BB Confirmed. Ksh600.00 paid to CARREFOUR. on 28/12/26 at 11:00 AM. Transaction cost, Ksh0.00.'
        sms_pending = 'UE33CC33CC Confirmed. Ksh250.00 paid to JAVA HOUSE. on 28/12/26 at 12:00 PM. Transaction cost, Ksh0.00.'

        msgs, _ = ingest_mpesa_messages(self.user, [sms_posted_1, sms_posted_2, sms_pending])
        m_post1, m_post2, m_pend = msgs

        # Post m_post1 and m_post2
        for m in (m_post1, m_post2):
            self.client.post(f'/mpesa/{m.id}/post/', {
                'category_mode': 'spent',
                'category_id': self.scat_groceries.id,
                'account_id': self.mpesa_acct.id,
            })
            m.refresh_from_db()
            self.assertEqual(m.status, 'posted')

        # Inbox shows Hide for posted messages and Post/Ignore for pending
        res_inbox = self.client.get('/mpesa/')
        self.assertContains(res_inbox, f'/mpesa/{m_post1.id}/hide/')
        self.assertNotContains(res_inbox, f'/mpesa/{m_pend.id}/hide/')
        self.assertContains(res_inbox, f'/mpesa/{m_pend.id}/ignore/')
        self.assertContains(res_inbox, 'All (3)')
        self.assertContains(res_inbox, 'Posted (2)')
        self.assertContains(res_inbox, 'Hidden (0)')

        # Attempting to hide a pending message is rejected and leaves it visible
        self.client.post(f'/mpesa/{m_pend.id}/hide/')
        m_pend.refresh_from_db()
        self.assertFalse(m_pend.is_hidden)
        self.assertEqual(m_pend.status, 'pending')

        # Single-row hide on m_post1 hides it while keeping status='posted'
        self.client.post(f'/mpesa/{m_post1.id}/hide/')
        m_post1.refresh_from_db()
        self.assertTrue(m_post1.is_hidden)
        self.assertEqual(m_post1.status, 'posted')

        res_after_hide = self.client.get('/mpesa/')
        self.assertContains(res_after_hide, 'M-Pesa message UE11AA11AA hidden.')
        self.assertContains(res_after_hide, 'All (2)')
        self.assertContains(res_after_hide, 'Posted (1)')
        self.assertContains(res_after_hide, 'Hidden (1)')
        self.assertNotContains(res_after_hide, f'/mpesa/{m_post1.id}/hide/')
        self.assertContains(res_after_hide, 'UE22BB22BB')
        self.assertContains(res_after_hide, 'UE33CC33CC')

        # Hidden tab shows hidden posted message with Unhide button
        res_hidden = self.client.get('/mpesa/?status=hidden')
        self.assertEqual(res_hidden.status_code, 200)
        self.assertContains(res_hidden, 'UE11AA11AA')
        self.assertContains(res_hidden, 'Unhide')

        # Re-ingesting hidden posted message still deduplicates
        res_reingest = self.client.post(
            '/api/mpesa/ingest/',
            data=json.dumps({'source_app': 'android', 'messages': [{'message': sms_posted_1}]}),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {config.api_token}',
        )
        self.assertEqual(res_reingest.status_code, 201)
        self.assertEqual(res_reingest.json()['received'], 0)
        self.assertEqual(res_reingest.json()['skipped_duplicates'], 1)

        # Batch hide_selected hides only posted messages (m_post2) and leaves m_pend visible
        self.client.post('/mpesa/batch/', {
            'action': 'hide_selected',
            'selected_ids': [m_post2.id, m_pend.id],
        })
        m_post2.refresh_from_db()
        m_pend.refresh_from_db()
        self.assertTrue(m_post2.is_hidden)
        self.assertFalse(m_pend.is_hidden)

        # Single-row unhide and batch unhide restore posted messages
        self.client.post(f'/mpesa/{m_post1.id}/hide/')
        m_post1.refresh_from_db()
        self.assertFalse(m_post1.is_hidden)

        self.client.post('/mpesa/batch/', {
            'action': 'unhide_selected',
            'selected_ids': [m_post2.id],
        })
        m_post2.refresh_from_db()
        self.assertFalse(m_post2.is_hidden)
        self.assertEqual(MpesaMessage.objects.filter(user=self.user, is_hidden=True).count(), 0)
