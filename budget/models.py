import datetime
import secrets
import uuid
from django.conf import settings
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models
from django.db.models import Sum
from django.utils import timezone

U = settings.AUTH_USER_MODEL
total = lambda qs, field='amount': qs.aggregate(t=Sum(field))['t'] or 0


class Account(models.Model):
    KINDS = [
        ('bank', 'Bank Account'),
        ('mpesa', 'M-Pesa'),
        ('cash', 'Cash'),
        ('sacco', 'SACCO'),
        ('mmf', 'Money Market Fund (MMF)'),
        ('investment', 'Investment'),
        ('credit_card', 'Credit Card'),
        ('debtors', 'Debtors'),
        ('creditors', 'Creditors'),
    ]
    user = models.ForeignKey(U, on_delete=models.CASCADE)
    name = models.CharField(max_length=60)
    kind = models.CharField(max_length=20, choices=KINDS, default='mpesa')
    account_number = models.CharField(max_length=50, blank=True, default='', help_text="e.g. Account number, Till, or Paybill")
    opening_balance = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    as_of_date = models.DateField(default=timezone.localdate, help_text="Opening balance as-of date")
    minimum_balance = models.DecimalField(max_digits=14, decimal_places=2, default=0, help_text="Low balance alert threshold")
    is_default = models.BooleanField(default=False, help_text="Primary quick-select default account")
    is_archived = models.BooleanField(default=False, help_text="Archived accounts are hidden from transaction entry")
    parent = models.ForeignKey(
        'self', null=True, blank=True, related_name='sub_accounts',
        on_delete=models.SET_NULL, help_text="Parent account for sub-accounts/pots"
    )
    is_pot = models.BooleanField(default=False, help_text="Whether this is a locked goal or savings pot")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('is_archived', '-is_default', 'name')

    @property
    def balance(self):
        """Liquid balance of this account taking into account income, expenses, transfers, fees, and silent adjustments."""
        t = self.transactions.filter(is_active=True)
        
        # 1. Income: money coming into this account (net of any income fee)
        inc = total(t.filter(kind='income'))
        inc_fee = total(t.filter(kind='income').exclude(fee=0), 'fee')
        
        # 2. Expenses: money spent from this account + fees
        exp = total(t.filter(kind='expense'))
        exp_fee = total(t.filter(kind='expense').exclude(fee=0), 'fee')
        
        # 3. Transfers out: money sent to another account + transfer tariff/fee
        xfer_out = total(t.filter(kind='transfer'))
        xfer_fee = total(t.filter(kind='transfer').exclude(fee=0), 'fee')
        
        # 4. Transfers in: money received from another account
        xfer_in = total(self.incoming.filter(is_active=True, kind='transfer'))
        
        # 5. Silent balance adjustments (Reconciliation):
        # credit increases balance, debit decreases balance
        adj_credit = total(t.filter(kind='adjustment', adjustment_type='credit'))
        adj_debit = total(t.filter(kind='adjustment', adjustment_type='debit'))
        
        return (
            self.opening_balance
            + (inc - inc_fee)
            - (exp + exp_fee)
            - (xfer_out + xfer_fee)
            + xfer_in
            + adj_credit - adj_debit
        )

    @property
    def total_balance(self):
        """Liquid balance of this account plus any active sub-accounts / pots."""
        sub_total = sum(sub.balance for sub in self.sub_accounts.filter(is_archived=False))
        return self.balance + sub_total

    @property
    def is_low_balance(self):
        return bool(self.minimum_balance and self.minimum_balance > 0 and self.balance < self.minimum_balance)

    def __str__(self):
        return self.name


class BudgetGroupCategory(models.Model):
    """Level 1: Budget Grouping Category (e.g. UPKEEP), with priority 1-10 for display ordering"""
    user = models.ForeignKey(U, on_delete=models.CASCADE)
    name = models.CharField(max_length=80)
    priority = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        help_text="Priority 1 to 10 for budget display section ordering"
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'budget grouping categories'
        ordering = ('priority', 'name')

    def __str__(self):
        return f"{self.name} (Priority {self.priority})"


class BudgetCategory(models.Model):
    """Level 2: Budget Category (e.g. Shopping), linked to Budget Grouping (1-many), with Type (needs, wants, savings)"""
    KINDS = [
        ('needs', 'Needs'),
        ('wants', 'Wants'),
        ('savings', 'Savings'),
    ]
    user = models.ForeignKey(U, on_delete=models.CASCADE)
    grouping = models.ForeignKey(BudgetGroupCategory, related_name='budget_categories', on_delete=models.CASCADE)
    name = models.CharField(max_length=80)
    category_type = models.CharField(max_length=20, choices=KINDS, default='wants')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'budget categories'
        ordering = ('grouping__priority', 'name')

    def __str__(self):
        return f"{self.name} [{self.grouping.name}]"


class SpentCategory(models.Model):
    """Level 3: Spent Category (e.g. supermarket, MEAT, milk), linked to Budget Category with As Savings and Active"""
    user = models.ForeignKey(U, on_delete=models.CASCADE)
    budget_category = models.ForeignKey(
        BudgetCategory, related_name='spent_categories',
        on_delete=models.SET_NULL, null=True, blank=True
    )
    name = models.CharField(max_length=80)
    is_savings = models.BooleanField(default=False)
    savings_account = models.ForeignKey(
        Account, null=True, blank=True, related_name='savings_spent_categories',
        on_delete=models.SET_NULL,
        help_text="Optional destination account for savings contributions (records as transfer & counts in budget)"
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'spent categories'
        ordering = ('name',)

    def __str__(self):
        if self.budget_category:
            return f"{self.name} ({self.budget_category.name})"
        return self.name

    @property
    def full_path(self):
        if self.budget_category:
            return f"{self.budget_category.grouping.name} > {self.budget_category.name} > {self.name}"
        return self.name


# Legacy model alias to ensure compatibility if referenced
Category = SpentCategory


class Debt(models.Model):
    user = models.ForeignKey(U, on_delete=models.CASCADE)
    account = models.ForeignKey(
        Account, null=True, blank=True, related_name='debts',
        on_delete=models.SET_NULL, help_text="Linked debtor account (category: debtors)"
    )
    budget_category = models.ForeignKey(
        BudgetCategory, null=True, blank=True, related_name='debts',
        on_delete=models.SET_NULL, help_text="Optional budget category for tracking repayments in Budget Plan"
    )
    name = models.CharField(max_length=100)
    principal = models.DecimalField(max_digits=14, decimal_places=2)
    registration_date = models.DateField(default=timezone.localdate)
    service_date = models.DateField(null=True, blank=True)
    comment = models.TextField(blank=True, default='')
    interest_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    min_payment = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        ordering = ('-registration_date', '-id')

    @property
    def total_paid(self):
        return total(self.repayments.filter(is_active=True))

    @property
    def balance(self):
        return self.principal - self.total_paid

    def __str__(self):
        return self.name


class Creditor(models.Model):
    """Money owed to the user by someone else (receivables), linked to creditor and liquid accounts."""
    user = models.ForeignKey(U, on_delete=models.CASCADE)
    account = models.ForeignKey(
        Account, null=True, blank=True, related_name='creditors',
        on_delete=models.SET_NULL, help_text="Linked creditor account (category: creditors)"
    )
    source_account = models.ForeignKey(
        Account, null=True, blank=True, related_name='creditor_disbursements',
        on_delete=models.SET_NULL, help_text="Optional liquid account from which money was given"
    )
    disbursement_tx = models.OneToOneField(
        'Transaction', null=True, blank=True, related_name='creditor_disbursement_of',
        on_delete=models.SET_NULL, help_text="Transfer transaction deducting from source_account when money was given"
    )
    name = models.CharField(max_length=100)
    principal = models.DecimalField(max_digits=14, decimal_places=2)
    registration_date = models.DateField(default=timezone.localdate)
    due_date = models.DateField(null=True, blank=True)
    comment = models.TextField(blank=True, default='')

    class Meta:
        ordering = ('-registration_date', '-id')

    @property
    def total_received(self):
        return total(self.payments.filter(is_active=True))

    @property
    def balance(self):
        return self.principal - self.total_received

    def __str__(self):
        return self.name


class RevenueSource(models.Model):
    """Source of revenue / income (e.g. Salary, Service Rendered, Freelance) recorded as inflow."""
    SOURCE_TYPES = [
        ('salary', 'Salary / Employment'),
        ('service', 'Service Rendered'),
        ('business', 'Business / Sales'),
        ('freelance', 'Freelance / Gig'),
        ('rental', 'Rental Income'),
        ('investment', 'Dividends / Interest'),
        ('gift', 'Gift / Allowance'),
        ('other', 'Other Revenue'),
    ]
    user = models.ForeignKey(U, on_delete=models.CASCADE)
    name = models.CharField(max_length=100)
    source_type = models.CharField(max_length=25, choices=SOURCE_TYPES, default='salary')
    payer_name = models.CharField(
        max_length=120, blank=True, default='',
        help_text="Optional employer, client, or person paying you"
    )
    default_account = models.ForeignKey(
        Account, null=True, blank=True, related_name='default_revenue_sources',
        on_delete=models.SET_NULL, help_text="Optional default liquid account to receive money into"
    )
    description = models.TextField(blank=True, default='')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-is_active', 'name', 'id')

    @property
    def total_received(self):
        return total(self.transactions.filter(is_active=True, kind='income'))

    @property
    def received_count(self):
        return self.transactions.filter(is_active=True, kind='income').count()

    def __str__(self):
        return f"{self.name} ({self.get_source_type_display()})"


class Budget(models.Model):
    """Budget with Name, Description, Start Date, End Date, and Allocated Budget Amount"""
    user = models.ForeignKey(U, on_delete=models.CASCADE)
    name = models.CharField(max_length=120, default='Monthly Budget')
    description = models.TextField(blank=True)
    start_date = models.DateField(default=timezone.localdate)
    end_date = models.DateField(default=timezone.localdate)
    allocated_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=0,
        help_text="Explicit allocated budget amount, different from cumulated item allocation"
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-start_date', '-id')

    def __str__(self):
        return f"{self.name} ({self.start_date} to {self.end_date})"

    @property
    def total_item_planned(self):
        """Computed from the budget items under this budget"""
        return float(self.items.aggregate(t=Sum('amount'))['t'] or 0)

    @property
    def unallocated_amount(self):
        return float(self.allocated_amount) - self.total_item_planned


class BudgetItem(models.Model):
    """Budget Item linked to Budget and Budget Category, with amount and reason for update"""
    budget = models.ForeignKey(Budget, related_name='items', on_delete=models.CASCADE)
    budget_category = models.ForeignKey(BudgetCategory, related_name='budget_items', on_delete=models.CASCADE, null=True, blank=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    reason = models.CharField(max_length=255, blank=True, help_text="Reason for update")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('budget', 'budget_category')

    def __str__(self):
        return f"{self.budget_category.name}: {self.amount}"


class Transaction(models.Model):
    """income | expense | transfer | adjustment. Links to SpentCategory for expenses."""
    KINDS = [
        ('income', 'income'),
        ('expense', 'expense'),
        ('transfer', 'transfer'),
        ('adjustment', 'adjustment'),
    ]
    ADJUSTMENT_TYPES = [
        ('credit', 'credit'),
        ('debit', 'debit'),
    ]
    user = models.ForeignKey(U, on_delete=models.CASCADE)
    kind = models.CharField(max_length=15, choices=KINDS, default='expense')
    adjustment_type = models.CharField(max_length=10, choices=ADJUSTMENT_TYPES, null=True, blank=True)
    fee = models.DecimalField(max_digits=14, decimal_places=2, default=0, help_text="Transaction fee / tariff")
    account = models.ForeignKey(Account, null=True, blank=True, related_name='transactions', on_delete=models.CASCADE)
    to_account = models.ForeignKey(Account, null=True, blank=True, related_name='incoming', on_delete=models.CASCADE)
    spent_category = models.ForeignKey(SpentCategory, null=True, blank=True, related_name='transactions', on_delete=models.SET_NULL)
    budget_category = models.ForeignKey(
        BudgetCategory, null=True, blank=True, related_name='transactions',
        on_delete=models.SET_NULL, help_text="Optional direct budget category (e.g. for debt repayments or debit adjustments)"
    )
    fee_budget_category = models.ForeignKey(
        BudgetCategory, null=True, blank=True, related_name='fee_transactions',
        on_delete=models.SET_NULL, help_text="Optional budget category for tracking transaction fees/tariffs"
    )
    debt = models.ForeignKey(Debt, null=True, blank=True, related_name='repayments', on_delete=models.SET_NULL)
    creditor = models.ForeignKey(Creditor, null=True, blank=True, related_name='payments', on_delete=models.SET_NULL)
    revenue_source = models.ForeignKey(
        RevenueSource, null=True, blank=True, related_name='transactions',
        on_delete=models.SET_NULL, help_text="Revenue source for income/inflow transactions"
    )
    is_savings_reversal = models.BooleanField(
        default=False,
        help_text="When True on a transfer with a savings/budget category, subtracts from budget spent (same-period withdrawal)"
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    transaction_date = models.DateField(default=timezone.localdate)
    transaction_time = models.TimeField(
        null=True, blank=True,
        help_text="Optional payment time (e.g. extracted from M-Pesa SMS)"
    )
    description = models.CharField(max_length=200, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-transaction_date', '-id')
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'transaction_date', 'spent_category', 'account'],
                condition=models.Q(is_active=True, spent_category__isnull=False, is_savings_reversal=False),
                name='unique_active_transaction_per_category_date_account'
            )
        ]

    def __str__(self):
        return f"{self.kind}: {self.amount} ({self.transaction_date})"


class DigestScheduleMixin(models.Model):
    """Shared schedule, link, and delivery status fields for weekly digest channels."""
    WEEKDAYS = [
        (0, 'Monday'),
        (1, 'Tuesday'),
        (2, 'Wednesday'),
        (3, 'Thursday'),
        (4, 'Friday'),
        (5, 'Saturday'),
        (6, 'Sunday'),
    ]

    is_enabled = models.BooleanField(default=False)
    delivery_day = models.PositiveSmallIntegerField(choices=WEEKDAYS, default=6)
    delivery_time = models.TimeField(default=datetime.time(19, 0))
    timezone_name = models.CharField(max_length=64, default='Africa/Nairobi')
    include_share_link = models.BooleanField(default=True)
    auto_snapshot_on_send = models.BooleanField(default=True)
    base_url = models.URLField(
        blank=True, default='',
        help_text="Optional base URL (e.g. https://budget.example.com) used for links in scheduled digests",
    )

    last_sent_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=20, blank=True, default='')
    last_error = models.TextField(blank=True, default='')

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class WhatsAppConfig(models.Model):
    """Per-user WhatsApp integration & weekly executive summary delivery preferences."""
    PROVIDERS = [
        ('wa_me', 'WhatsApp Click-to-Chat (wa.me Link)'),
        ('meta_cloud', 'WhatsApp Cloud API (Meta)'),
        ('twilio', 'Twilio WhatsApp'),
        ('webhook', 'Custom Webhook / Bridge'),
    ]
    WEEKDAYS = [
        (0, 'Monday'),
        (1, 'Tuesday'),
        (2, 'Wednesday'),
        (3, 'Thursday'),
        (4, 'Friday'),
        (5, 'Saturday'),
        (6, 'Sunday'),
    ]

    user = models.OneToOneField(U, on_delete=models.CASCADE, related_name='whatsapp_config')
    is_enabled = models.BooleanField(default=False)
    provider = models.CharField(max_length=20, choices=PROVIDERS, default='wa_me')
    recipient_number = models.CharField(
        max_length=30, blank=True, default='',
        help_text="Recipient WhatsApp phone number in international format, e.g. +254712345678",
    )
    delivery_day = models.PositiveSmallIntegerField(choices=WEEKDAYS, default=6)
    delivery_time = models.TimeField(default=datetime.time(19, 0))
    timezone_name = models.CharField(max_length=64, default='Africa/Nairobi')
    include_share_link = models.BooleanField(default=True)
    auto_snapshot_on_send = models.BooleanField(default=True)
    base_url = models.URLField(
        blank=True, default='',
        help_text="Optional base URL (e.g. https://budget.example.com) used for links in scheduled digests",
    )

    # Meta WhatsApp Cloud API
    meta_phone_number_id = models.CharField(max_length=64, blank=True, default='')
    meta_access_token = models.TextField(blank=True, default='')
    meta_template_name = models.CharField(max_length=128, blank=True, default='')
    meta_template_language = models.CharField(max_length=16, blank=True, default='en')

    # Twilio WhatsApp
    twilio_account_sid = models.CharField(max_length=64, blank=True, default='')
    twilio_auth_token = models.CharField(max_length=128, blank=True, default='')
    twilio_from_number = models.CharField(max_length=40, blank=True, default='')

    # Custom Webhook / Bridge
    webhook_url = models.URLField(blank=True, default='')
    webhook_auth_token = models.CharField(max_length=255, blank=True, default='')

    # Last delivery status
    last_sent_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=20, blank=True, default='')
    last_error = models.TextField(blank=True, default='')

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"WhatsAppConfig({self.user}, {self.provider})"


class WeeklyReportSnapshot(models.Model):
    """Saved snapshot of a Weekly Executive Summary with a revocable share token."""
    user = models.ForeignKey(U, on_delete=models.CASCADE, related_name='weekly_snapshots')
    week_slug = models.CharField(max_length=16)
    week_start = models.DateField()
    week_end = models.DateField()
    share_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    is_share_active = models.BooleanField(default=True)
    payload = models.JSONField(default=dict)
    whatsapp_text = models.TextField(blank=True, default='')
    generated_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'week_slug')
        ordering = ('-week_start', '-id')

    def rotate_token(self):
        """Issue a new share token, revoking the previous link."""
        self.share_token = uuid.uuid4()
        self.is_share_active = True
        self.save(update_fields=['share_token', 'is_share_active', 'updated_at'])
        return self.share_token

    def __str__(self):
        return f"WeeklyReportSnapshot({self.user}, {self.week_slug})"


class WhatsAppDeliveryLog(models.Model):
    """Audit log for WhatsApp weekly summary sends and dry runs."""
    STATUSES = [
        ('sent', 'Sent'),
        ('failed', 'Failed'),
        ('dry_run', 'Dry Run'),
    ]

    user = models.ForeignKey(U, on_delete=models.CASCADE, related_name='whatsapp_logs')
    snapshot = models.ForeignKey(
        WeeklyReportSnapshot, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='delivery_logs',
    )
    week_slug = models.CharField(max_length=16, blank=True, default='')
    provider = models.CharField(max_length=20)
    recipient = models.CharField(max_length=30, blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUSES)
    detail = models.TextField(blank=True, default='')
    message_preview = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ('-created_at', '-id')

    def __str__(self):
        return f"WhatsAppDeliveryLog({self.week_slug}, {self.provider}, {self.status})"


class EmailConfig(DigestScheduleMixin):
    """Per-user Email (Gmail / SMTP / Default Mailer) weekly executive summary configuration."""
    PROVIDERS = [
        ('gmail_smtp', 'Gmail SMTP (Free • App Password)'),
        ('custom_smtp', 'Custom SMTP Server'),
        ('django_default', 'App Default Mailer (Console / Server)'),
    ]

    user = models.OneToOneField(U, on_delete=models.CASCADE, related_name='email_config')
    provider = models.CharField(max_length=20, choices=PROVIDERS, default='gmail_smtp')
    recipient_email = models.EmailField(blank=True, default='')
    from_email = models.CharField(max_length=255, blank=True, default='')

    # SMTP credentials (Gmail defaults to smtp.gmail.com:587 TLS)
    smtp_host = models.CharField(max_length=255, blank=True, default='smtp.gmail.com')
    smtp_port = models.PositiveIntegerField(default=587)
    smtp_username = models.CharField(max_length=255, blank=True, default='')
    smtp_password = models.CharField(max_length=255, blank=True, default='')
    smtp_use_tls = models.BooleanField(default=True)
    smtp_use_ssl = models.BooleanField(default=False)

    def __str__(self):
        return f"EmailConfig({self.user}, {self.provider})"


class TelegramConfig(DigestScheduleMixin):
    """Per-user Telegram Bot API / Quick Share weekly executive summary configuration."""
    PROVIDERS = [
        ('bot_api', 'Telegram Bot API (Free • Automated)'),
        ('share_link', 'Telegram Quick Share Link (t.me/share)'),
    ]

    user = models.OneToOneField(U, on_delete=models.CASCADE, related_name='telegram_config')
    provider = models.CharField(max_length=20, choices=PROVIDERS, default='bot_api')
    bot_token = models.CharField(max_length=255, blank=True, default='')
    chat_id = models.CharField(max_length=64, blank=True, default='')
    disable_notification = models.BooleanField(default=False)

    def __str__(self):
        return f"TelegramConfig({self.user}, {self.provider})"


class ReportDeliveryLog(models.Model):
    """Audit log for Email and Telegram weekly summary sends and dry runs."""
    CHANNELS = [
        ('email', 'Email'),
        ('telegram', 'Telegram'),
    ]
    STATUSES = [
        ('sent', 'Sent'),
        ('failed', 'Failed'),
        ('dry_run', 'Dry Run'),
    ]

    user = models.ForeignKey(U, on_delete=models.CASCADE, related_name='report_delivery_logs')
    channel = models.CharField(max_length=20, choices=CHANNELS)
    snapshot = models.ForeignKey(
        WeeklyReportSnapshot, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='channel_delivery_logs',
    )
    week_slug = models.CharField(max_length=16, blank=True, default='')
    provider = models.CharField(max_length=20)
    recipient = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUSES)
    detail = models.TextField(blank=True, default='')
    message_preview = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ('-created_at', '-id')

    def __str__(self):
        return f"ReportDeliveryLog({self.channel}, {self.week_slug}, {self.provider}, {self.status})"


def _default_mpesa_token():
    return secrets.token_urlsafe(32)


class MpesaIngestConfig(models.Model):
    """Per-user API token & defaults for Android M-Pesa SMS ingestion."""
    CATEGORY_MODES = [
        ('spent', 'Spent Category'),
        ('budget', 'Budget Category'),
    ]

    user = models.OneToOneField(U, on_delete=models.CASCADE, related_name='mpesa_config')
    api_token = models.CharField(max_length=128, unique=True, default=_default_mpesa_token)
    is_active = models.BooleanField(default=True)
    default_account = models.ForeignKey(
        Account, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='mpesa_default_configs',
        help_text="Default PesaTrack account (typically M-Pesa) for posted SMS transactions"
    )
    default_fee_budget_category = models.ForeignKey(
        BudgetCategory, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='mpesa_fee_configs',
        help_text="Optional budget category for M-Pesa transaction costs/tariffs"
    )
    default_category_mode = models.CharField(
        max_length=10, choices=CATEGORY_MODES, default='spent',
        help_text="Whether M-Pesa categorizer predicts Spent Category or Budget Category"
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def rotate_token(self):
        self.api_token = _default_mpesa_token()
        self.save(update_fields=['api_token', 'updated_at'])
        return self.api_token

    def __str__(self):
        return f"MpesaIngestConfig({self.user}, mode={self.default_category_mode})"


class MpesaCategorizerModel(models.Model):
    """Persisted online ML model & entity memory per user and category mode."""
    CATEGORY_MODES = [
        ('spent', 'Spent Category'),
        ('budget', 'Budget Category'),
    ]

    user = models.ForeignKey(U, on_delete=models.CASCADE, related_name='mpesa_models')
    category_mode = models.CharField(max_length=10, choices=CATEGORY_MODES, default='spent')
    entity_memory = models.JSONField(default=dict, blank=True)
    model_state = models.JSONField(default=dict, blank=True)
    trained_examples_count = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'category_mode')

    def __str__(self):
        return f"MpesaCategorizerModel({self.user}, {self.category_mode}, n={self.trained_examples_count})"


class MpesaMessage(models.Model):
    """Stored M-Pesa SMS message received from Android app, ready for ML processing and posting."""
    STATUSES = [
        ('pending', 'Pending'),
        ('processed', 'Processed'),
        ('posted', 'Posted'),
        ('ignored', 'Ignored'),
    ]
    CATEGORY_MODES = [
        ('spent', 'Spent Category'),
        ('budget', 'Budget Category'),
    ]

    user = models.ForeignKey(U, on_delete=models.CASCADE, related_name='mpesa_messages')
    raw_message = models.TextField()
    mpesa_code = models.CharField(max_length=32, blank=True, default='', db_index=True)
    tx_type = models.CharField(max_length=40, blank=True, default='Other')
    amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tx_cost = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    entity = models.CharField(max_length=160, blank=True, default='UNKNOWN')
    paybill_account = models.CharField(max_length=80, blank=True, default='')
    transaction_date = models.DateField(default=timezone.localdate)
    payment_time = models.TimeField(null=True, blank=True)

    status = models.CharField(max_length=16, choices=STATUSES, default='pending', db_index=True)
    category_mode = models.CharField(max_length=10, choices=CATEGORY_MODES, default='spent')
    predicted_spent_category = models.ForeignKey(
        SpentCategory, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='mpesa_predicted_messages'
    )
    predicted_budget_category = models.ForeignKey(
        BudgetCategory, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='mpesa_predicted_messages'
    )
    selected_spent_category = models.ForeignKey(
        SpentCategory, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='mpesa_selected_messages'
    )
    selected_budget_category = models.ForeignKey(
        BudgetCategory, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='mpesa_selected_messages'
    )
    prediction_confidence = models.FloatField(default=0.0)
    prediction_source = models.CharField(max_length=20, blank=True, default='none')
    suggestions_json = models.JSONField(default=list, blank=True)
    was_corrected = models.BooleanField(default=False)
    trained_at = models.DateTimeField(null=True, blank=True)

    posted_transaction = models.ForeignKey(
        Transaction, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='mpesa_source_messages'
    )
    is_hidden = models.BooleanField(default=False, db_index=True)
    source_app = models.CharField(max_length=60, blank=True, default='android')
    received_at = models.DateTimeField(default=timezone.now)
    processed_at = models.DateTimeField(null=True, blank=True)
    posted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-transaction_date', '-payment_time', '-id')

    def __str__(self):
        return f"MpesaMessage({self.mpesa_code or self.id}, {self.amount}, {self.status})"


class SavingsGoal(models.Model):
    """Persisted savings target with optional linked account for progress tracking."""
    user = models.ForeignKey(U, on_delete=models.CASCADE, related_name='savings_goals')
    name = models.CharField(max_length=100)
    target_amount = models.DecimalField(max_digits=14, decimal_places=2)
    begin_date = models.DateField(default=timezone.localdate)
    target_date = models.DateField()
    account = models.ForeignKey(
        Account, null=True, blank=True, related_name='savings_goals',
        on_delete=models.SET_NULL,
        help_text="Optional linked savings or pot account whose balance tracks progress"
    )
    starting_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=0,
        help_text="Manual saved amount if no account is linked"
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-is_active', 'target_date', 'id')

    @property
    def current_saved(self):
        if self.account_id and self.account:
            return max(0.0, float(self.account.balance))
        return max(0.0, float(self.starting_amount or 0))

    @property
    def remaining_amount(self):
        return max(0.0, float(self.target_amount) - self.current_saved)

    @property
    def progress_pct(self):
        target = float(self.target_amount or 0)
        if target <= 0:
            return 100.0
        return round(min(100.0, (self.current_saved / target) * 100.0), 1)

    def __str__(self):
        return f"{self.name} ({self.target_amount} by {self.target_date})"
