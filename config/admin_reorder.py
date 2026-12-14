"""
Логическая структура бокового меню админки (Jazzmin / Django admin).
Модели остаются в своих приложениях; здесь только порядок и группировка.
"""

from __future__ import annotations

from copy import deepcopy

from django.contrib import admin


# (synthetic_or_real_app_label, заголовок раздела, [model_name в порядке])
SIDEBAR_SECTIONS = [
    (
        "accounts",
        "Пользователи",
        [
            "carowner",
            "owner",
            "mastercustomuser",
            "faq",
            "masteravailablebalance",
            "masterorderearningcredit",
            "masterwithdrawalrequest",
            "supportrequest",
            "accountdeletion",
        ],
    ),
    (
        "payments",
        "Платежи",
        [
            "masterbalancetopup",
            "orderpayment",
        ],
    ),
    (
        "categories",
        "Категории",
        [
            "ordercategory",
            "mastercategory",
            "carcategory",
        ],
    ),
    (
        "master",
        "Управление мастерами",
        [
            # Услуги/сотрудники скрыты из меню (inline внутри мастерской).
            "master",
        ],
    ),
    (
        "order",
        "Заказы",
        [
            "scheduledorder",
            "sosorder",
            "userrating",
            "masterordercancellation",
            "orderworkcompletionimage",
        ],
    ),
    (
        "chat",
        "Чат",
        [
            "chatroom",
        ],
    ),
    (
        "auth",
        "Пользователи и группы",
        [
            "group",
        ],
    ),
]

# model_name -> иконка (для синтетического раздела Платежи)
SECTION_ICONS = {
    "payments": "fas fa-money-bill-wave",
    "accounts": "fas fa-users",
    "categories": "fas fa-layer-group",
    "master": "fas fa-tools",
    "order": "fas fa-clipboard-list",
    "chat": "fas fa-comments",
    "auth": "fas fa-users-cog",
}


def _index_models(app_list: list) -> dict[str, dict]:
    """model_name -> model dict (берём первый, если дубли)."""
    found: dict[str, dict] = {}
    for app in app_list:
        for model in app.get("models", []):
            # object_name is CamelCase; Jazzmin uses model._meta.model_name via admin
            obj_name = (model.get("object_name") or "").lower()
            # Prefer URL name: /admin/app/model/
            admin_url = model.get("admin_url") or model.get("add_url") or ""
            model_key = None
            if admin_url:
                parts = [p for p in admin_url.strip("/").split("/") if p]
                # ['admin', 'accounts', 'carowner']
                if len(parts) >= 3 and parts[0] == "admin":
                    model_key = parts[2]
            if not model_key:
                model_key = obj_name
            if model_key and model_key not in found:
                found[model_key] = model
    return found


def build_ordered_app_list(app_list: list) -> list:
    by_model = _index_models(app_list)
    apps_by_label = {a.get("app_label"): a for a in app_list}
    result = []

    for app_label, name, model_names in SIDEBAR_SECTIONS:
        models = []
        for model_name in model_names:
            item = by_model.get(model_name)
            if item:
                models.append(deepcopy(item))
        if not models:
            continue
        base = apps_by_label.get(app_label)
        app_dict = {
            "name": name,
            "app_label": app_label,
            "app_url": (base or {}).get("app_url") or f"/admin/{app_label}/",
            "has_module_perms": True,
            "models": models,
        }
        if "payments" == app_label:
            # синтетический раздел — URL первого пункта
            first_url = models[0].get("admin_url") or "/admin/"
            app_dict["app_url"] = first_url
        result.append(app_dict)

    return result


_patched = False


def patch_admin_app_list() -> None:
    global _patched
    if _patched:
        return
    _patched = True

    original = admin.AdminSite.get_app_list

    def get_app_list(self, request, app_label=None):
        app_list = original(self, request, app_label)
        if app_label:
            # точечный запрос приложения — не ломаем
            return app_list
        try:
            return build_ordered_app_list(app_list)
        except Exception:
            return app_list

    admin.AdminSite.get_app_list = get_app_list
