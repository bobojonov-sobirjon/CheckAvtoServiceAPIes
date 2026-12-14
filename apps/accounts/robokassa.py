"""Robokassa payment link and Result URL signature check.

Platform (.env) credentials: balance top-up / master wallet top-up only.
Order payments use each Master (workshop) Robokassa shop credentials.
"""
from __future__ import annotations

import hashlib
from decimal import Decimal
from urllib.parse import urlencode

from django.conf import settings

PAYMENT_URL = "https://auth.robokassa.ru/Merchant/Index.aspx"
# InvId must be unique per merchant. Order ids stay small; top-ups use offsets.
BALANCE_INV_OFFSET = 800_000_000
TOPUP_INV_OFFSET = 900_000_000


class RobokassaConfigError(Exception):
    pass


def format_out_sum(amount: Decimal) -> str:
    return f"{Decimal(amount).quantize(Decimal('0.01')):.2f}"


def _hash(value: str, alg: str | None = None) -> str:
    """Hash algorithm must match the merchant cabinet (Технические настройки)."""
    if not alg:
        alg = (getattr(settings, "ROBOKASSA_HASH_ALG", "md5") or "md5").strip().lower()
    else:
        alg = (alg or "md5").strip().lower()
    data = value.encode("utf-8")
    if alg in {"sha256", "sha-256"}:
        return hashlib.sha256(data).hexdigest()
    if alg in {"sha512", "sha-512"}:
        return hashlib.sha512(data).hexdigest()
    if alg in {"sha1", "sha-1"}:
        return hashlib.sha1(data).hexdigest()
    return hashlib.md5(data).hexdigest()


def _shp_suffix(shp: dict[str, str] | None) -> str:
    if not shp:
        return ""
    parts = [f"{key}={shp[key]}" for key in sorted(shp)]
    return ":" + ":".join(parts)


def platform_merchant() -> dict:
    login = (getattr(settings, "ROBOKASSA_MERCHANT_LOGIN", "") or "").strip()
    password1 = (getattr(settings, "ROBOKASSA_PASSWORD1", "") or "").strip()
    password2 = (getattr(settings, "ROBOKASSA_PASSWORD2", "") or "").strip()
    if not login or not password1:
        raise RobokassaConfigError("ROBOKASSA_MERCHANT_LOGIN / ROBOKASSA_PASSWORD1 не заданы")
    return {
        "login": login,
        "password1": password1,
        "password2": password2,
        "is_test": bool(getattr(settings, "ROBOKASSA_IS_TEST", False)),
        "hash_alg": (getattr(settings, "ROBOKASSA_HASH_ALG", "md5") or "md5").strip().lower(),
    }


def merchant_from_owner(owner, *, require_enabled: bool = True) -> dict:
    """Owner's single Robokassa shop — all their workshops' order payments."""
    if owner is None:
        raise RobokassaConfigError("Владелец магазина не найден")
    login = (getattr(owner, "robokassa_merchant_login", "") or "").strip()
    password1 = (getattr(owner, "robokassa_password1", "") or "").strip()
    password2 = (getattr(owner, "robokassa_password2", "") or "").strip()
    if not login or not password1 or not password2:
        raise RobokassaConfigError(
            "Владелец ещё не подключил Robokassa. Укажите MerchantLogin и пароли в «Карта мастерской»."
        )
    if require_enabled and not getattr(owner, "robokassa_enabled", False):
        raise RobokassaConfigError("Приём карты у владельца выключен")
    return {
        "login": login,
        "password1": password1,
        "password2": password2,
        "is_test": bool(getattr(owner, "robokassa_is_test", False)),
        "hash_alg": (getattr(owner, "robokassa_hash_alg", "") or "md5").strip().lower() or "md5",
    }


def merchant_from_master(master, *, require_enabled: bool = True) -> dict:
    """Resolve workshop → owner Robokassa (one merchant for all shops of that owner)."""
    if master is None:
        raise RobokassaConfigError("Мастерская не найдена")
    owner = getattr(master, "user", None)
    return merchant_from_owner(owner, require_enabled=require_enabled)


def sign_payment(
    out_sum: str,
    inv_id: int,
    shp: dict[str, str] | None = None,
    *,
    merchant: dict | None = None,
) -> str:
    m = merchant or platform_merchant()
    login = m["login"]
    password1 = m["password1"]
    raw = f"{login}:{out_sum}:{inv_id}:{password1}{_shp_suffix(shp)}"
    return _hash(raw, m.get("hash_alg"))


def sign_result(
    out_sum: str,
    inv_id: str,
    shp: dict[str, str] | None = None,
    *,
    merchant: dict | None = None,
) -> str:
    m = merchant or platform_merchant()
    password2 = (m.get("password2") or "").strip()
    if not password2:
        raise RobokassaConfigError("ROBOKASSA_PASSWORD2 не задан")
    raw = f"{out_sum}:{inv_id}:{password2}{_shp_suffix(shp)}"
    return _hash(raw, m.get("hash_alg"))


def signature_matches(expected: str, provided: str) -> bool:
    return expected.lower() == (provided or "").strip().lower()


def build_payment_url(
    *,
    out_sum: str,
    inv_id: int,
    description: str,
    shp: dict[str, str],
    merchant: dict | None = None,
) -> str:
    m = merchant or platform_merchant()
    signature = sign_payment(out_sum, inv_id, shp, merchant=m)
    params: dict[str, str] = {
        "MerchantLogin": m["login"],
        "OutSum": out_sum,
        "InvId": str(inv_id),
        "Description": description,
        "SignatureValue": signature,
        "Culture": "ru",
        "Encoding": "utf-8",
    }
    if m.get("is_test"):
        params["IsTest"] = "1"
    params.update(shp)
    return PAYMENT_URL + "?" + urlencode(params)


def is_robokassa_url(url: str | None) -> bool:
    return "robokassa.ru" in (url or "")
