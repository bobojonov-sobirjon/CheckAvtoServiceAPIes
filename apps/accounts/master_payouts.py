"""
Раньше: автозачисление мастеру после оплаты заказа.
Сейчас по договорённости: деньги только на счёт магазина (Robokassa),
мастер и владелец разбирают оплату устно. Здесь — no-op (аналитика по заказам).
"""
from __future__ import annotations


def credit_master_when_order_paid(intent) -> None:
    return
