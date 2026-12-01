# Pesa Track

A personal budgeting, expense-tracking, and debt-management web app built with **Django** and **SQLite**.

---

## How the System Works

Pesa Track separates **where your money lives** (Accounts), **what you spend on** (3-Tier Categories), **what actually happened** (Transactions), and **what you planned** (Budgets & Debts). All data is scoped per authenticated user.

```mermaid
flowchart LR
    Acc["Accounts & Pots"] -->|funded by| Tx["Transactions"]
    Cat["3-Tier Categories"] -->|classifies| Tx
    Debt["Debts & Credits"] -->|repaid via| Tx
    Tx -->|actuals| Budget["Budget Plan"]
    Tx -->|cashflow & balances| Dash["Dashboard"]
    Budget -->|plan vs actual| Dash
```

### 1. Accounts & Sub-Accounts (Pots)
- **Account Types**: Supports Bank Account, M-Pesa, Cash, SACCO, Money Market Fund (MMF), Investment, Credit Card, and Debtors (`Account` in `budget/models.py`).
- **Pots / Sub-Accounts**: Any account can be nested under a `parent` account with `is_pot = True` to separate locked savings goals from liquid balances (`liquid_balance` vs. `pots_balance`).
- **Live Balance Formula**: Every account balance is computed dynamically from its ledger:
  ```text
  balance = opening_balance
          + (income - income_fees)
          - (expenses + expense_fees)
          - (transfers_out + transfer_fees)
          + transfers_in
          + credit_adjustments
          - debit_adjustments
  ```
- **Reconciliation**: Comparing an account's tracked balance against its real-world balance creates an `adjustment` transaction (`credit` or `debit`). Adjustments stay silent in budget reports unless a debit adjustment is explicitly linked to a Budget Category.
- **Safety Controls**: Accounts support a `minimum_balance` low-balance threshold, default quick-select flagging (`is_default`), and archiving (`is_archived`).

### 2. 3-Tier Category Hierarchy
Spending is organized from broad planning sections down to specific daily items:

1. **Budget Grouping (`BudgetGroupCategory`)** — Top-level section (e.g., `UPKEEP`, `HOUSING`, `SAVINGS`) with a display priority (`1–10`).
2. **Budget Category (`BudgetCategory`)** — Mid-level planning bucket linked to a grouping, tagged as `needs`, `wants`, or `savings`. Monthly budget targets are set here.
3. **Spent Category (`SpentCategory`)** — Granular daily spend tag (e.g., `Supermarket`, `Meat`, `Milk`) linked to a Budget Category, with optional `is_savings` and `is_active` flags.

**Bulk Excel Setup (`/setup/`)**: You can download a pre-formatted `.xlsx` template (`categories_template.xlsx` with `Categories` and `Guide` sheets), edit your 3-tier hierarchy in a spreadsheet, and upload it (`.xlsx`, max 5 MB) for validated, atomic import.

### 3. Transactions & Today's Spends
Every financial movement is recorded in a single `Transaction` model with `transaction_date`, `amount`, optional `fee`, and an `is_active` toggle:

- **Expense**: Deducts `amount + fee` from an account and maps to a `SpentCategory` (or directly to a `BudgetCategory` / `Debt`).
- **Income**: Adds `amount - fee` to an account.
- **Transfer**: Moves `amount` from `account` to `to_account` (deducting `amount + fee` from the source). **Transfers are never counted as expenses.**
- **Adjustment**: Balance reconciliation (`credit` or `debit`).

**Fees & Tariffs**: Expenses and transfers can record a `fee` and optionally link it to a `fee_budget_category` so transaction costs are tracked in daily spending and budget actuals.

**Today's Spends (`/` — Default Landing Page)**:
- Shows today's active expenses, adjustments, and fees.
- Enforces **sufficient account balance** before saving or activating expenses/transfers.
- Enforces **one active entry per `(user, date, spent_category, account)`**; if you spend again in the same category and account on the same day, use **Add Charge** to increment the existing transaction cleanly.
- The full **Transactions Ledger (`/transactions/`)** lets you browse by month, add income/expenses/transfers, edit records, add charges, toggle active/inactive status, or delete entries.

### 4. Budgets: Plan vs. Actual (`/budget/`)
- A **Budget** defines a date window (`start_date` to `end_date`) and an overall `allocated_amount`.
- **Budget Items** assign planned amounts to individual `BudgetCategory` rows, grouped by `BudgetGroupCategory` priority.
- `unallocated_amount = allocated_amount - sum(planned items)`.
- **Actuals** for each Budget Category are computed automatically from active expenses whose `SpentCategory` maps to it (or transactions/debts/debit adjustments/fees linked directly to it) within the budget period.

### 5. Dashboard (`/dashboard/`)
Provides a month-selectable (`?month=YYYY-MM`) snapshot:
- **Left this month**: `income - spent - debt_paid`
- **Key Metrics**: Income, Spent, Debt repaid, Savings rate (`left / income`), Spent today, Unallocated budget, All accounts balance, and Total debt owed.
- **Budget Remaining**: Progress bars per budgeted category showing remaining vs. planned amounts and highlighting overspending.

### 6. Debts & Credits (`/debts/`)
- **Credits**: Register loans/credits (`Debt`) linked to a `debtors` account, optional `BudgetCategory`, principal, registration date, service/due date, interest rate, and minimum payment.
- **Payments**: Record repayments as `expense` transactions linked to the debt. Validates both available payment account balance and that the repayment does not exceed the remaining debt balance.
- **Analysis**: Annual **Debtors × Months (Jan–Dec)** matrix showing amounts borrowed, repaid, net change, and outstanding balance.

---

## Screenshots

Add your screenshots to a folder such as `docs/screenshots/` and replace or uncomment the image links below:

<!--
Save images in docs/screenshots/ and remove the comment markers around the sections you want to display.
-->

### Today's Spends
_Daily expense entry, quick Add Charge, and active spend summary._
<!-- ![Today's Spends](docs/screenshots/today.png) -->

### Dashboard
_Monthly overview: left this month, savings rate, account totals, and budget progress._
<!-- ![Dashboard](docs/screenshots/dashboard.png) -->

### Accounts & Transfers
_Account balances, sub-account pots, transfers, reconciliation, and insights._
<!-- ![Accounts](docs/screenshots/accounts.png) -->

### Budget Plan
_Allocated budget vs. grouped category plans and actual spend progress._
<!-- ![Budget Plan](docs/screenshots/budget.png) -->

### Categories & Excel Setup
_3-tier category hierarchy and bulk `.xlsx` template upload._
<!-- ![Categories](docs/screenshots/categories.png) -->
<!-- ![Setup](docs/screenshots/setup.png) -->

### Transactions & Debts
_Monthly transaction ledger, debt registration, repayments, and yearly debt analysis._
<!-- ![Transactions](docs/screenshots/transactions.png) -->
<!-- ![Debts](docs/screenshots/debts.png) -->

---

## Running the App

```bash
python -m venv env && source env/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver        # http://localhost:8000/
```

Change the default currency in `config/settings.py` (`CURRENCY = 'KES'`).

## Working in Versions

Each roadmap step is developed on a feature branch (e.g., `v2-recurring`), merged to `main`, and tagged (e.g., `v2.0.0`) with an entry in [CHANGELOG.md](CHANGELOG.md).

Upgrading from `v0.1`: delete `db.sqlite3` and run `python manage.py migrate`.
