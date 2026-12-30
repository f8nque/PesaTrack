from django.urls import path
from . import views

urlpatterns = [
    # Authentication
    path('login/', views.login_view, name='login'),
    path('register/', views.register_view, name='register'),
    path('logout/', views.logout_view, name='logout'),

    # Today's Spends (default landing page)
    path('', views.today_view, name='today'),
    path('today/save/', views.today_save, name='today_save'),

    # Categories (3-tier)
    path('categories/', views.categories_view, name='categories'),
    path('categories/save/', views.categories_save, name='categories_save'),
    path('categories/<str:tier>/<int:pk>/delete/', views.categories_delete, name='categories_delete'),
    path('categories/<str:tier>/<int:pk>/toggle/', views.categories_toggle, name='categories_toggle'),

    # Transactions
    path('transactions/', views.transactions_view, name='transactions'),
    path('transactions/add/', views.transactions_add, name='transactions_add'),
    path('transactions/<int:pk>/edit/', views.transactions_edit, name='transactions_edit'),
    path('transactions/<int:pk>/add-charge/', views.transactions_add_charge, name='transactions_add_charge'),
    path('transactions/<int:pk>/toggle/', views.transactions_toggle, name='transactions_toggle'),
    path('transactions/<int:pk>/delete/', views.transactions_delete, name='transactions_delete'),

    # Accounts
    path('accounts/', views.accounts_view, name='accounts'),
    path('accounts/save/', views.accounts_save, name='accounts_save'),
    path('accounts/transfer/', views.accounts_transfer, name='accounts_transfer'),
    path('accounts/<int:pk>/reconcile/', views.accounts_reconcile, name='accounts_reconcile'),
    path('accounts/<int:pk>/set-default/', views.accounts_set_default, name='accounts_set_default'),
    path('accounts/<int:pk>/archive/', views.accounts_archive, name='accounts_archive'),
    path('accounts/<int:pk>/unarchive/', views.accounts_unarchive, name='accounts_unarchive'),
    path('accounts/<int:pk>/delete/', views.accounts_delete, name='accounts_delete'),

    # Budget Plan
    path('budget/', views.budget_view, name='budget'),
    path('budget/save/', views.budget_save, name='budget_save'),
    path('budget/item/save/', views.budget_item_save, name='budget_item_save'),
    path('budget/item/<int:pk>/delete/', views.budget_item_delete, name='budget_item_delete'),

    # Debts
    path('debts/', views.debts_view, name='debts'),
    path('debts/payments/', views.debts_payments, name='debts_payments'),
    path('debts/analysis/', views.debts_analysis, name='debts_analysis'),
    path('debts/accounts/check/', views.debts_account_check, name='debts_account_check'),
    path('debts/accounts/register/', views.debts_account_register, name='debts_account_register'),
    path('debts/add/', views.debts_add, name='debts_add'),
    path('debts/repay/', views.debts_repay_form, name='debts_repay_form'),
    path('debts/<int:pk>/repay/', views.debts_repay, name='debts_repay'),
    path('debts/<int:pk>/delete/', views.debts_delete, name='debts_delete'),

    # Creditors (Money owed to user)
    path('creditors/', views.creditors_view, name='creditors'),
    path('creditors/payments/', views.creditors_payments, name='creditors_payments'),
    path('creditors/analysis/', views.creditors_analysis, name='creditors_analysis'),
    path('creditors/accounts/check/', views.creditors_account_check, name='creditors_account_check'),
    path('creditors/accounts/register/', views.creditors_account_register, name='creditors_account_register'),
    path('creditors/add/', views.creditors_add, name='creditors_add'),
    path('creditors/receive/', views.creditors_receive_form, name='creditors_receive_form'),
    path('creditors/<int:pk>/receive/', views.creditors_receive, name='creditors_receive'),
    path('creditors/<int:pk>/delete/', views.creditors_delete, name='creditors_delete'),

    # Revenue & Inflow (Salary, Services Rendered, Business, etc.)
    path('revenue/', views.revenue_view, name='revenue'),
    path('revenue/inflows/', views.revenue_inflows, name='revenue_inflows'),
    path('revenue/analysis/', views.revenue_analysis, name='revenue_analysis'),
    path('revenue/sources/save/', views.revenue_source_save, name='revenue_source_save'),
    path('revenue/sources/<int:pk>/toggle/', views.revenue_source_toggle, name='revenue_source_toggle'),
    path('revenue/sources/<int:pk>/delete/', views.revenue_source_delete, name='revenue_source_delete'),
    path('revenue/receive/', views.revenue_receive, name='revenue_receive'),

    # Reports (Weekly Executive Summary & Financial Health)
    path('reports/weekly/', views.weekly_report_view, name='weekly_report'),
    path('reports/health/', views.financial_health_view, name='financial_health'),
    path('reports/health/goals/save/', views.financial_health_goal_save, name='financial_health_goal_save'),
    path('reports/health/goals/<int:pk>/delete/', views.financial_health_goal_delete, name='financial_health_goal_delete'),
    path('reports/weekly/send-whatsapp/', views.weekly_report_send_whatsapp, name='weekly_report_send_whatsapp'),
    path('reports/weekly/send-email/', views.weekly_report_send_email, name='weekly_report_send_email'),
    path('reports/weekly/send-telegram/', views.weekly_report_send_telegram, name='weekly_report_send_telegram'),
    path('reports/weekly/snapshot/', views.weekly_report_snapshot_action, name='weekly_report_snapshot_action'),
    path('reports/weekly/share/<uuid:token>/', views.weekly_report_shared_view, name='weekly_report_shared'),
    path('reports/weekly/<str:week_slug>/', views.weekly_report_view, name='weekly_report_detail'),

    # Setup
    path('setup/', views.setup_view, name='setup'),
    path('setup/categories/template/', views.setup_categories_template, name='setup_categories_template'),
    path('setup/categories/upload/', views.setup_categories_upload, name='setup_categories_upload'),
    path('setup/whatsapp/', views.setup_whatsapp_view, name='setup_whatsapp'),
    path('setup/whatsapp/save/', views.setup_whatsapp_save, name='setup_whatsapp_save'),
    path('setup/whatsapp/test/', views.setup_whatsapp_test, name='setup_whatsapp_test'),
    path('setup/email/', views.setup_email_view, name='setup_email'),
    path('setup/email/save/', views.setup_email_save, name='setup_email_save'),
    path('setup/email/test/', views.setup_email_test, name='setup_email_test'),
    path('setup/telegram/', views.setup_telegram_view, name='setup_telegram'),
    path('setup/telegram/save/', views.setup_telegram_save, name='setup_telegram_save'),
    path('setup/telegram/test/', views.setup_telegram_test, name='setup_telegram_test'),

    # M-Pesa SMS Ingestion, Online Categorizer & Posting
    path('api/mpesa/ingest/', views.api_mpesa_ingest, name='api_mpesa_ingest'),
    path('mpesa/', views.mpesa_inbox_view, name='mpesa_inbox'),
    path('mpesa/config/save/', views.mpesa_config_save, name='mpesa_config_save'),
    path('mpesa/config/rotate-token/', views.mpesa_token_rotate, name='mpesa_token_rotate'),
    path('mpesa/ingest/manual/', views.mpesa_manual_ingest, name='mpesa_manual_ingest'),
    path('mpesa/process/', views.mpesa_process, name='mpesa_process'),
    path('mpesa/batch/', views.mpesa_batch_action, name='mpesa_batch_action'),
    path('mpesa/<int:pk>/train/', views.mpesa_train_single, name='mpesa_train_single'),
    path('mpesa/<int:pk>/post/', views.mpesa_post_single, name='mpesa_post_single'),
    path('mpesa/<int:pk>/ignore/', views.mpesa_ignore, name='mpesa_ignore'),
    path('mpesa/<int:pk>/hide/', views.mpesa_hide, name='mpesa_hide'),
    path('mpesa/<int:pk>/delete/', views.mpesa_delete, name='mpesa_delete'),
]
