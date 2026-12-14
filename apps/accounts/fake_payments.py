"""Demo payments until YooKassa / merchant cabinets are live.

PAYMENTS_FAKE=1 (default): top-up credits immediately, order card pay
is confirmed without a real gateway. Turn off with PAYMENTS_FAKE=0.
"""
from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone


WELCOME_BONUS_RUB = Decimal('1500.00')
WELCOME_BONUS_REF = 'welcome_bonus_1500'
WELCOME_BONUS_ROLES = {'Master', 'Owner'}


def payments_are_fake() -> bool:
    raw = getattr(settings, 'PAYMENTS_FAKE', True)
    if isinstance(raw, str):
        return raw.strip().lower() in {'1', 'true', 'yes', 'on'}
    return bool(raw)


def credit_wallet_intent(intent, *, bank_reference: str = '') -> str:
    """Mark intent completed and add amount to UserBalance (top-up)."""
    from .models import PaymentStatus, PaymentTransaction, SbpPaymentIntent, UserBalance

    code, obj = SbpPaymentIntent.complete_pending(
        intent.id,
        bank_reference=bank_reference or 'fake_topup',
    )
    if obj:
        PaymentTransaction.objects.filter(intent=obj).update(status=PaymentStatus.PAID)
        UserBalance.get_or_create_balance(obj.user)
    return code


def mark_order_paid_fake(order) -> None:
    """Confirm card payment without crediting the client's wallet."""
    from .models import PaymentStatus, PaymentTransaction, SbpPaymentIntent
    from apps.order.models import OrderPaymentStatus

    intent = order.sbp_payment_intent
    if intent and intent.status != SbpPaymentIntent.STATUS_COMPLETED:
        intent.status = SbpPaymentIntent.STATUS_COMPLETED
        intent.completed_at = timezone.now()
        intent.bank_reference = f'fake_order:{order.id}'
        intent.save(update_fields=['status', 'completed_at', 'bank_reference'])
        PaymentTransaction.objects.filter(intent=intent).update(status=PaymentStatus.PAID)
    order.payment_status = OrderPaymentStatus.PAID
    order.save(update_fields=['payment_status', 'updated_at'])


def grant_welcome_bonus_if_needed(user) -> dict | None:
    """Once per Master/Owner: +1500 ₽ guarantee wallet. Idempotent."""
    if user is None or not getattr(user, 'is_authenticated', True):
        return None
    roles = set(user.groups.values_list('name', flat=True))
    if not roles.intersection(WELCOME_BONUS_ROLES):
        return None

    from .models import SbpPaymentIntent, UserBalance

    if SbpPaymentIntent.objects.filter(user=user, bank_reference=WELCOME_BONUS_REF).exists():
        return None

    with transaction.atomic():
        if SbpPaymentIntent.objects.select_for_update().filter(
            user=user, bank_reference=WELCOME_BONUS_REF
        ).exists():
            return None
        intent = SbpPaymentIntent.objects.create(
            user=user,
            amount=WELCOME_BONUS_RUB,
            status=SbpPaymentIntent.STATUS_COMPLETED,
            completed_at=timezone.now(),
            bank_reference=WELCOME_BONUS_REF,
        )
        balance = UserBalance.get_or_create_balance(user)
        balance.add_amount(WELCOME_BONUS_RUB)
        balance.refresh_from_db()
        return {
            'credited': True,
            'amount': str(WELCOME_BONUS_RUB),
            'balance': str(balance.amount),
            'intent_id': str(intent.id),
            'reason': 'welcome_bonus',
        }
