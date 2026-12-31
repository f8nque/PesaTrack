import datetime
import math
import re
import zlib
from decimal import Decimal
from django.db import transaction
from django.utils import timezone

from .models import (
    Account, BudgetCategory, MpesaCategorizerModel, MpesaIngestConfig,
    MpesaMessage, SpentCategory, Transaction,
)
from .services import resolve_default_account


def get_or_create_mpesa_config(user):
    config, created = MpesaIngestConfig.objects.get_or_create(user=user)
    if created and not config.default_account_id:
        mpesa_acct = Account.objects.filter(
            user=user, kind='mpesa', is_archived=False
        ).first()
        if mpesa_acct:
            config.default_account = mpesa_acct
            config.save(update_fields=['default_account', 'updated_at'])
    return config


def _parse_sms_date(raw_date: str):
    """Parse DD/MM/YY, DD/MM/YYYY, or YYYY-MM-DD from M-Pesa SMS into datetime.date."""
    cleaned = raw_date.strip()
    if '-' in cleaned:
        parts = cleaned.split('-')
        if len(parts) == 3:
            try:
                year, month, day = int(parts[0]), int(parts[1]), int(parts[2])
                return datetime.date(year, month, day)
            except ValueError:
                return timezone.localdate()
    parts = cleaned.split('/')
    if len(parts) != 3:
        return timezone.localdate()
    try:
        day, month, year = int(parts[0]), int(parts[1]), int(parts[2])
        if year < 100:
            year += 2000
        return datetime.date(year, month, day)
    except ValueError:
        return timezone.localdate()


def _parse_sms_time(raw_time: str):
    """Parse '12:34 PM', '9:05 AM', '14:22', or '18:23:25' from M-Pesa SMS into datetime.time."""
    cleaned = re.sub(r'\s+', ' ', raw_time.strip().upper())
    for fmt in ('%I:%M %p', '%I:%M%p', '%I:%M:%S %p', '%I:%M:%S%p', '%H:%M:%S', '%H:%M'):
        try:
            return datetime.datetime.strptime(cleaned, fmt).time()
        except ValueError:
            continue
    return None


def parse_mpesa_sms(sms: str) -> dict:
    """Layer 1: Extract structured fields, date, and payment time from an M-Pesa SMS."""
    text = (sms or '').strip()
    lower = text.lower()

    # M-Pesa receipt code (e.g. UA12BC34DE Confirmed...)
    code_match = re.match(r'^([A-Z0-9]{8,14})\s+Confirmed', text, re.IGNORECASE)
    mpesa_code = code_match.group(1).upper() if code_match else ''

    # Transaction type
    if 'paid to' in lower and 'for account' in lower:
        tx_type = 'Paybill'
    elif 'sent to' in lower and 'for account' in lower:
        tx_type = 'Paybill'
    elif 'paid to' in lower or 'till:' in lower:
        tx_type = 'Lipa na M-Pesa'
    elif 'bought' in lower and 'airtime' in lower:
        tx_type = 'Airtime'
    elif 'fuliza' in lower:
        tx_type = 'Fuliza'
    elif 'sent to' in lower and 'account safaricom' in lower:
        tx_type = 'Airtime'
    elif 'sent to' in lower:
        tx_type = 'Send Money'
    elif 'received' in lower:
        tx_type = 'Money Received'
    elif 'withdraw' in lower:
        tx_type = 'Withdraw Cash'
    else:
        tx_type = 'Other'

    # Amount & Transaction Cost
    amt_match = re.search(r'(?:Ksh|KES)\s*([\d,]+\.\d{2})', text, re.IGNORECASE)
    amount = Decimal(amt_match.group(1).replace(',', '')) if amt_match else Decimal('0.00')

    cost_match = re.search(
        r'Transaction\s+cost,?\s*(?:Ksh|KES)\s*([\d,]+\.\d{2})', text, re.IGNORECASE
    )
    tx_cost = Decimal(cost_match.group(1).replace(',', '')) if cost_match else Decimal('0.00')

    # Account number or Till number (crucial for distinguishing Paybill/Till payments)
    acc_match = re.search(r'for account\s+([A-Za-z0-9\-\s]+?)\s+on\s+\d', text, re.IGNORECASE)
    till_match = re.search(r'\bTILL:\s*([A-Za-z0-9\-]+)', text, re.IGNORECASE)
    if acc_match:
        paybill_account = acc_match.group(1).strip().upper()
    elif till_match:
        paybill_account = till_match.group(1).strip().upper()
    else:
        paybill_account = ''

    # Counterparty (merchant / person / paybill / agent)
    entity = 'UNKNOWN'
    if tx_type == 'Airtime':
        entity = 'SAFARICOM AIRTIME'
    elif tx_type == 'Fuliza':
        entity = 'FULIZA M-PESA'
    elif tx_type == 'Withdraw Cash':
        agent_match = re.search(
            r'Withdraw\s+(?:Ksh|KES)\s*[\d,]+\.\d{2}\s+from\s+([A-Za-z0-9\s\.\-\&]+?)(?:\s+New\s+M-PESA|\s+on\s+\d|\.)',
            text,
            re.IGNORECASE,
        )
        if agent_match:
            entity = agent_match.group(1).strip().upper()
    else:
        jumbe_entity_match = re.search(
            r'Paid\s+to:\s*([A-Za-z0-9\s\.\-\&]+?)(?=\s*(?:\r?\n|TILL:|PAYBILL:|Your\s+JumbeID:|Date:|$))',
            text,
            re.IGNORECASE,
        )
        if jumbe_entity_match:
            entity = re.sub(r'\s+', ' ', jumbe_entity_match.group(1)).strip(' .').upper()
        else:
            entity_match = re.search(
                r'(?:paid to|sent to|from)\s+([A-Za-z0-9\s\.\-\&]+?)(?:\s+on\s+\d|\s+for account|\.)',
                text,
                re.IGNORECASE,
            )
            if entity_match:
                entity = entity_match.group(1).strip().upper()

    # Date & M-Pesa Payment Time
    date_match = re.search(
        r'(?:\bon\s+(\d{1,2}/\d{1,2}/\d{2,4})|\bDate:\s*(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}/\d{2,4}))',
        text,
        re.IGNORECASE,
    )
    raw_date = (date_match.group(1) or date_match.group(2)) if date_match else ''
    tx_date = _parse_sms_date(raw_date) if raw_date else timezone.localdate()

    time_match = re.search(r'\bat\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)', text, re.IGNORECASE)
    payment_time = _parse_sms_time(time_match.group(1)) if time_match else None

    return {
        'mpesa_code': mpesa_code,
        'tx_type': tx_type,
        'amount': amount,
        'tx_cost': tx_cost,
        'entity': entity[:160],
        'paybill_account': paybill_account[:80],
        'transaction_date': tx_date,
        'payment_time': payment_time,
        'raw': text,
    }


def _amount_bucket(amount: float) -> str:
    if amount <= 250:
        return 'amt_tiny'
    if amount <= 1000:
        return 'amt_small'
    if amount <= 5000:
        return 'amt_medium'
    return 'amt_large'


def build_feature_text(parsed: dict) -> str:
    amount_f = float(parsed.get('amount') or 0)
    entity = str(parsed.get('entity') or 'UNKNOWN').replace(' ', '_')
    acc = str(parsed.get('paybill_account') or '').replace(' ', '_')
    tx_type = str(parsed.get('tx_type') or 'Other').replace(' ', '_')
    return f"type_{tx_type} entity_{entity} acc_{acc} {_amount_bucket(amount_f)}"


class OnlineMpesaCategorizer:
    """
    Pure-Python online text & metadata categorizer (Entity Memory + Hashed SGD Logistic Regression).
    Supports single-example online updates and mini-batch online training.
    """

    N_FEATURES = 2 ** 14  # 16,384 hash buckets

    def __init__(self, entity_memory=None, model_state=None):
        self.entity_memory = dict(entity_memory or {})
        state = model_state or {}
        self.classes = [str(c) for c in state.get('classes', [])]
        self.weights = {
            str(cls): {str(k): float(v) for k, v in w.items()}
            for cls, w in state.get('weights', {}).items()
        }
        self.bias = {str(cls): float(b) for cls, b in state.get('bias', {}).items()}

    def _hash_features(self, parsed: dict) -> dict:
        text = build_feature_text(parsed)
        tokens = text.lower().split()
        ngrams = list(tokens)
        for i in range(len(tokens) - 1):
            ngrams.append(f"{tokens[i]} {tokens[i + 1]}")

        counts = {}
        for tok in ngrams:
            bucket = str(zlib.crc32(tok.encode('utf-8')) & (self.N_FEATURES - 1))
            counts[bucket] = counts.get(bucket, 0.0) + 1.0

        # L2 normalize feature vector
        norm = math.sqrt(sum(v * v for v in counts.values())) or 1.0
        return {k: v / norm for k, v in counts.items()}

    def _ensure_class(self, cls_key: str):
        if cls_key not in self.classes:
            self.classes.append(cls_key)
            self.weights.setdefault(cls_key, {})
            self.bias.setdefault(cls_key, 0.0)

    def _predict_probs(self, x: dict) -> dict:
        if not self.classes:
            return {}
        logits = {}
        for cls in self.classes:
            w = self.weights.get(cls, {})
            score = self.bias.get(cls, 0.0)
            for bucket, val in x.items():
                score += w.get(bucket, 0.0) * val
            logits[cls] = score
        max_logit = max(logits.values())
        exps = {cls: math.exp(min(max(val - max_logit, -50.0), 50.0)) for cls, val in logits.items()}
        denom = sum(exps.values()) or 1.0
        return {cls: val / denom for cls, val in exps.items()}

    def _sgd_step(self, x: dict, target_cls: str, lr: float = 0.35, alpha: float = 1e-4):
        self._ensure_class(target_cls)
        probs = self._predict_probs(x)
        for cls in self.classes:
            target = 1.0 if cls == target_cls else 0.0
            err = probs.get(cls, 0.0) - target  # gradient of cross-entropy
            w = self.weights[cls]
            for bucket, val in x.items():
                updated = w.get(bucket, 0.0) * (1.0 - lr * alpha) - lr * err * val
                if abs(updated) > 1e-7:
                    w[bucket] = updated
                elif bucket in w:
                    del w[bucket]
            self.bias[cls] = self.bias.get(cls, 0.0) - lr * err

    @staticmethod
    def memory_key(parsed: dict) -> str:
        return f"{parsed.get('entity', 'UNKNOWN')}|{parsed.get('paybill_account', '')}"

    def partial_fit_one(self, parsed: dict, category_id: int, epochs: int = 3):
        cls_key = str(category_id)
        if parsed.get('entity') and parsed['entity'] != 'UNKNOWN':
            self.entity_memory[self.memory_key(parsed)] = int(category_id)
        x = self._hash_features(parsed)
        for _ in range(max(1, epochs)):
            self._sgd_step(x, cls_key)

    def partial_fit_batch(self, examples: list, epochs: int = 5):
        if not examples:
            return
        featurized = []
        for parsed, category_id in examples:
            if parsed.get('entity') and parsed['entity'] != 'UNKNOWN':
                self.entity_memory[self.memory_key(parsed)] = int(category_id)
            featurized.append((self._hash_features(parsed), str(category_id)))
        for _ in range(max(1, epochs)):
            for x, cls_key in featurized:
                self._sgd_step(x, cls_key)

    def suggest(self, parsed: dict, top_k: int = 3, valid_category_ids=None) -> list:
        valid_set = set(int(c) for c in valid_category_ids) if valid_category_ids is not None else None
        suggestions = []

        mem_key = self.memory_key(parsed)
        if mem_key in self.entity_memory:
            mem_cat = int(self.entity_memory[mem_key])
            if valid_set is None or mem_cat in valid_set:
                suggestions.append({
                    'category_id': mem_cat,
                    'confidence': 1.0,
                    'source': 'memory',
                })

        if self.classes:
            x = self._hash_features(parsed)
            probs = self._predict_probs(x)
            ranked = sorted(probs.items(), key=lambda kv: kv[1], reverse=True)
            for cls_str, prob in ranked:
                cat_id = int(cls_str)
                if valid_set is not None and cat_id not in valid_set:
                    continue
                if any(s['category_id'] == cat_id for s in suggestions):
                    continue
                suggestions.append({
                    'category_id': cat_id,
                    'confidence': round(float(prob), 3),
                    'source': 'ml',
                })
                if len(suggestions) >= top_k:
                    break

        return suggestions[:top_k]

    def to_state(self) -> dict:
        return {
            'classes': self.classes,
            'weights': self.weights,
            'bias': self.bias,
        }


def _load_user_categorizer(user, category_mode: str):
    record, _ = MpesaCategorizerModel.objects.get_or_create(
        user=user, category_mode=category_mode
    )
    categorizer = OnlineMpesaCategorizer(
        entity_memory=record.entity_memory,
        model_state=record.model_state,
    )
    return record, categorizer


def _save_user_categorizer(record: MpesaCategorizerModel, categorizer: OnlineMpesaCategorizer, delta_examples: int = 0):
    record.entity_memory = categorizer.entity_memory
    record.model_state = categorizer.to_state()
    record.trained_examples_count += delta_examples
    record.save(update_fields=['entity_memory', 'model_state', 'trained_examples_count', 'updated_at'])


def ingest_mpesa_messages(user, raw_messages: list, source_app: str = 'android'):
    """Parse and store incoming M-Pesa SMS messages, deduplicating by mpesa_code when present."""
    config = get_or_create_mpesa_config(user)
    created_msgs = []
    skipped_duplicates = 0

    existing_codes = set(
        MpesaMessage.objects.filter(user=user)
        .exclude(mpesa_code='')
        .values_list('mpesa_code', flat=True)
    )
    existing_raws = set(
        MpesaMessage.objects.filter(user=user, mpesa_code='')
        .values_list('raw_message', flat=True)
    )

    for item in raw_messages:
        if isinstance(item, dict):
            raw_text = (item.get('message') or item.get('body') or item.get('raw_message') or '').strip()
        else:
            raw_text = str(item or '').strip()
        if not raw_text:
            continue

        parsed = parse_mpesa_sms(raw_text)
        code = parsed['mpesa_code']
        if code and code in existing_codes:
            skipped_duplicates += 1
            continue
        if not code and parsed['raw'] in existing_raws:
            skipped_duplicates += 1
            continue
        if code:
            existing_codes.add(code)
        else:
            existing_raws.add(parsed['raw'])

        msg = MpesaMessage.objects.create(
            user=user,
            raw_message=parsed['raw'],
            mpesa_code=code,
            tx_type=parsed['tx_type'],
            amount=parsed['amount'],
            tx_cost=parsed['tx_cost'],
            entity=parsed['entity'],
            paybill_account=parsed['paybill_account'],
            transaction_date=parsed['transaction_date'],
            payment_time=parsed['payment_time'],
            status='pending',
            category_mode=config.default_category_mode,
            source_app=source_app[:60],
        )
        created_msgs.append(msg)

    return created_msgs, skipped_duplicates


def _parsed_from_message(msg: MpesaMessage) -> dict:
    return {
        'mpesa_code': msg.mpesa_code,
        'tx_type': msg.tx_type,
        'amount': msg.amount,
        'tx_cost': msg.tx_cost,
        'entity': msg.entity,
        'paybill_account': msg.paybill_account,
        'transaction_date': msg.transaction_date,
        'payment_time': msg.payment_time,
        'raw': msg.raw_message,
    }


def process_mpesa_messages(user, message_ids=None, category_mode: str = 'spent'):
    """Run ML + entity-memory prediction on pending/processed M-Pesa messages."""
    if category_mode not in ('spent', 'budget'):
        category_mode = 'spent'

    qs = MpesaMessage.objects.filter(user=user, status__in=('pending', 'processed'))
    if message_ids:
        qs = qs.filter(id__in=message_ids)

    msgs = list(qs)
    if not msgs:
        return 0

    if category_mode == 'spent':
        valid_ids = list(
            SpentCategory.objects.filter(user=user, is_active=True).values_list('id', flat=True)
        )
    else:
        valid_ids = list(
            BudgetCategory.objects.filter(user=user, is_active=True).values_list('id', flat=True)
        )

    _, categorizer = _load_user_categorizer(user, category_mode)
    now = timezone.now()

    for msg in msgs:
        parsed = _parsed_from_message(msg)
        suggestions = categorizer.suggest(parsed, top_k=3, valid_category_ids=valid_ids)
        msg.category_mode = category_mode
        msg.suggestions_json = suggestions
        msg.processed_at = now
        msg.status = 'processed'

        if suggestions:
            top = suggestions[0]
            cat_id = top['category_id']
            msg.prediction_confidence = top['confidence']
            msg.prediction_source = top['source']
            if category_mode == 'spent':
                msg.predicted_spent_category_id = cat_id
                msg.predicted_budget_category_id = None
                if not msg.was_corrected or msg.selected_spent_category_id is None:
                    msg.selected_spent_category_id = cat_id
                    msg.selected_budget_category_id = None
            else:
                msg.predicted_budget_category_id = cat_id
                msg.predicted_spent_category_id = None
                if not msg.was_corrected or msg.selected_budget_category_id is None:
                    msg.selected_budget_category_id = cat_id
                    msg.selected_spent_category_id = None
        else:
            msg.prediction_confidence = 0.0
            msg.prediction_source = 'none'
            msg.predicted_spent_category_id = None
            msg.predicted_budget_category_id = None

        msg.save()

    return len(msgs)


def _apply_category_selection(msg: MpesaMessage, category_id: int, category_mode: str, trained_at):
    msg.category_mode = category_mode
    if category_mode == 'spent':
        msg.was_corrected = (
            msg.predicted_spent_category_id is not None
            and msg.predicted_spent_category_id != category_id
        )
        msg.selected_spent_category_id = category_id
        msg.selected_budget_category_id = None
    else:
        msg.was_corrected = (
            msg.predicted_budget_category_id is not None
            and msg.predicted_budget_category_id != category_id
        )
        msg.selected_budget_category_id = category_id
        msg.selected_spent_category_id = None
    if msg.status == 'pending':
        msg.status = 'processed'
        msg.processed_at = trained_at
    msg.trained_at = trained_at
    msg.save()


def train_single_mpesa_message(user, msg: MpesaMessage, category_id: int, category_mode: str):
    """Online single-example training for one M-Pesa message."""
    now = timezone.now()
    _apply_category_selection(msg, category_id, category_mode, now)

    record, categorizer = _load_user_categorizer(user, category_mode)
    categorizer.partial_fit_one(_parsed_from_message(msg), category_id, epochs=3)
    _save_user_categorizer(record, categorizer, delta_examples=1)
    return record


def train_batch_mpesa_messages(user, msg_category_pairs: list, category_mode: str):
    """Online batch-examples training for multiple M-Pesa messages."""
    if not msg_category_pairs:
        return 0
    now = timezone.now()
    examples = []
    for msg, category_id in msg_category_pairs:
        _apply_category_selection(msg, category_id, category_mode, now)
        examples.append((_parsed_from_message(msg), category_id))

    record, categorizer = _load_user_categorizer(user, category_mode)
    categorizer.partial_fit_batch(examples, epochs=5)
    _save_user_categorizer(record, categorizer, delta_examples=len(examples))
    return len(examples)


def _format_mpesa_narrative(msg: MpesaMessage) -> str:
    parts = []
    if msg.payment_time:
        parts.append(msg.payment_time.strftime('%I:%M %p').lstrip('0'))
    if msg.entity and msg.entity != 'UNKNOWN':
        parts.append(msg.entity)
    if msg.paybill_account:
        parts.append(f"Acc:{msg.paybill_account}")
    if msg.mpesa_code:
        parts.append(f"({msg.mpesa_code})")
    return ' '.join(parts)[:200]


def post_mpesa_messages(user, messages_list, account=None, fee_budget_category=None):
    """
    Post processed M-Pesa messages into PesaTrack Transactions.
    Handles:
      - Money Received -> income
      - Savings SpentCategory with savings_account -> transfer
      - Same-day + same SpentCategory + same Account -> merges into existing Transaction
        to respect PesaTrack's unique_active_transaction_per_category_date_account constraint.
      - Budget Category mode -> direct Transaction.budget_category
      - Transaction cost (tx_cost) -> Transaction.fee + fee_budget_category
    """
    config = get_or_create_mpesa_config(user)
    target_account = account or config.default_account or resolve_default_account(user)
    target_fee_bcat = fee_budget_category or config.default_fee_budget_category
    if not target_fee_bcat:
        target_fee_bcat = BudgetCategory.objects.filter(
            user=user, name__icontains='FEE', is_active=True
        ).first()

    posted_count = 0
    merged_count = 0
    skipped_count = 0
    now = timezone.now()

    with transaction.atomic():
        for msg in messages_list:
            if msg.status in ('posted', 'ignored'):
                skipped_count += 1
                continue

            if msg.amount <= 0:
                skipped_count += 1
                continue

            narrative = _format_mpesa_narrative(msg)

            if msg.tx_type == 'Money Received':
                tx = Transaction.objects.create(
                    user=user,
                    kind='income',
                    account=target_account,
                    amount=msg.amount,
                    fee=Decimal('0.00'),
                    transaction_date=msg.transaction_date,
                    transaction_time=msg.payment_time,
                    description=narrative,
                    is_active=True,
                )
                msg.posted_transaction = tx
                msg.status = 'posted'
                msg.posted_at = now
                msg.save(update_fields=['posted_transaction', 'status', 'posted_at'])
                posted_count += 1
                continue

            spent_cat = msg.selected_spent_category if msg.category_mode == 'spent' else None
            budget_cat = msg.selected_budget_category if msg.category_mode == 'budget' else None

            if not spent_cat and not budget_cat:
                skipped_count += 1
                continue

            tx_kind = 'expense'
            to_account = None
            if spent_cat and spent_cat.is_savings and spent_cat.savings_account_id:
                if spent_cat.savings_account_id != target_account.id:
                    tx_kind = 'transfer'
                    to_account = spent_cat.savings_account

            fee_val = msg.tx_cost or Decimal('0.00')
            fee_bcat = target_fee_bcat if fee_val > 0 else None

            # Check existing active transaction for same (user, date, spent_category, account)
            existing_tx = None
            if spent_cat:
                existing_tx = Transaction.objects.filter(
                    user=user,
                    transaction_date=msg.transaction_date,
                    spent_category=spent_cat,
                    account=target_account,
                    is_active=True,
                    is_savings_reversal=False,
                ).first()

            if existing_tx:
                existing_tx.amount += msg.amount
                existing_tx.fee += fee_val
                if fee_bcat and not existing_tx.fee_budget_category_id:
                    existing_tx.fee_budget_category = fee_bcat
                if msg.payment_time and not existing_tx.transaction_time:
                    existing_tx.transaction_time = msg.payment_time
                combined_desc = f"{existing_tx.description}; {narrative}" if existing_tx.description else narrative
                existing_tx.description = combined_desc[:200]
                existing_tx.save()
                tx = existing_tx
                merged_count += 1
            else:
                tx = Transaction.objects.create(
                    user=user,
                    kind=tx_kind,
                    account=target_account,
                    to_account=to_account,
                    spent_category=spent_cat,
                    budget_category=budget_cat,
                    fee=fee_val,
                    fee_budget_category=fee_bcat,
                    amount=msg.amount,
                    transaction_date=msg.transaction_date,
                    transaction_time=msg.payment_time,
                    description=narrative,
                    is_active=True,
                )
                posted_count += 1

            msg.posted_transaction = tx
            msg.status = 'posted'
            msg.posted_at = now
            msg.save(update_fields=['posted_transaction', 'status', 'posted_at'])

    return {
        'posted': posted_count,
        'merged': merged_count,
        'skipped': skipped_count,
    }
