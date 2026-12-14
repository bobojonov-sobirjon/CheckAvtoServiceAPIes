from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.sites.models import Site
from django.utils import timezone
from django import forms
from django.db import transaction

from .models import (
    CustomUser,
    MasterCustomUser,
    CarOwner,
    Owner,
    UserBalance,
    UserSMSCode,
    FAQ,
    SbpPaymentIntent,
    UserDevice,
    PaymentTransaction,
    PaymentKind,
    PaymentStatus,
    MasterBalanceTopUp,
    OrderPayment,
    MasterAvailableBalance,
    MasterOrderEarningCredit,
    MasterWithdrawalRequest,
    MasterWithdrawalStatus,
    SupportRequest,
    AccountDeletion,
    AppNotification,
)
from apps.car.models import Car
from apps.categories.models import Category as CategoriesCategory


class UserBalanceInline(admin.StackedInline):
    """Inline для баланса пользователя"""
    model = UserBalance
    extra = 0
    readonly_fields = ('created_at', 'updated_at')
    fields = ('amount', 'created_at', 'updated_at')


class UserSMSCodeInline(admin.TabularInline):
    """Inline для SMS кодов пользователя"""
    model = UserSMSCode
    extra = 0
    readonly_fields = ('code', 'identifier', 'identifier_type', 'created_at', 'expires_at', 'is_used', 'used_at')
    fields = ('code', 'identifier', 'identifier_type', 'created_at', 'expires_at', 'is_used', 'used_at')
    can_delete = False
    max_num = 0  # Display only, no editing


class UserDeviceInline(admin.TabularInline):
    """Inline для устройств пользователя (FCM tokens)"""
    model = UserDevice
    extra = 0
    fields = ('device_type', 'device_token', 'is_active', 'created_at', 'updated_at')
    readonly_fields = ('created_at', 'updated_at')


class SbpPaymentIntentInline(admin.TabularInline):
    """Inline для СБП intent-ов пользователя"""
    model = SbpPaymentIntent
    extra = 0
    fields = ('id', 'amount', 'status', 'created_at', 'completed_at', 'bank_reference')
    readonly_fields = ('id', 'created_at', 'completed_at')


class CarInline(admin.TabularInline):
    """Inline для машин пользователя (только для Driver)"""
    model = Car
    extra = 0
    fields = ('brand', 'model', 'category', 'year', 'created_at', 'updated_at')
    readonly_fields = ('created_at', 'updated_at')
    
    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'category':
            kwargs['queryset'] = CategoriesCategory.objects.filter(type_category='by_car')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):
    """
    Базовый админ для CustomUser (скрыт из меню, но доступен для ссылок)
    """
    
    def has_module_permission(self, request):
        """Скрываем из меню админки"""
        return False
    
    list_display = ('private_id', 'email', 'username', 'first_name', 'last_name', 'created_at')
    list_filter = ('groups', 'is_verified', 'is_staff', 'is_superuser', 'is_active', 'created_at')
    search_fields = ('email', 'username', 'first_name', 'last_name', 'phone_number', 'private_id')
    ordering = ('-created_at',)
    inlines = [UserBalanceInline, UserDeviceInline, UserSMSCodeInline]
    
    fieldsets = (
        (None, {'fields': ('username', 'password')}),
        ('Личная информация', {'fields': ('private_id', 'first_name', 'last_name', 'email', 'phone_number', 'date_of_birth', 'avatar', 'description')}),
        ('Права доступа', {'fields': ('is_active', 'is_staff', 'is_superuser', 'groups')}),
        ('Важные даты', {'fields': ('last_login', 'date_joined', 'created_at', 'updated_at')}),
        ('Подтверждение', {'fields': ('is_verified',)}),
    )
    
    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('username', 'email', 'first_name', 'last_name', 'password1', 'password2'),
        }),
    )
    
    readonly_fields = ('private_id', 'created_at', 'updated_at', 'date_joined', 'last_login')


@admin.register(MasterCustomUser)
class MasterCustomUserAdmin(UserAdmin):
    """
    Настройка админки для мастеров
    """
    
    def get_role_name(self, obj):
        return obj.get_role_name()
    get_role_name.short_description = 'Роль'
    
    def get_queryset(self, request):
        """Фильтруем только пользователей с группой Master"""
        qs = super().get_queryset(request)
        return qs.filter(groups__name='Master').distinct()
    
    list_display = ('private_id', 'email', 'username', 'first_name', 'last_name', 'get_role_name', 'created_at')
    list_filter = ('is_verified', 'is_staff', 'is_active', 'created_at')
    search_fields = ('email', 'username', 'first_name', 'last_name', 'phone_number')
    ordering = ('-created_at',)
    inlines = [UserDeviceInline, UserSMSCodeInline]
    
    fieldsets = (
        (None, {'fields': ('username', 'password')}),
        ('Личная информация', {'fields': ('private_id', 'first_name', 'last_name', 'email', 'phone_number', 'date_of_birth', 'avatar', 'description')}),
        ('Важные даты', {'fields': ('last_login', 'date_joined', 'created_at', 'updated_at')}),
        ('Подтверждение', {'fields': ('is_verified',)}),
    )
    
    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('username', 'email', 'first_name', 'last_name', 'password1', 'password2'),
        }),
    )
    
    readonly_fields = ('created_at', 'updated_at', 'date_joined', 'last_login')


@admin.register(CarOwner)
class CarOwnerAdmin(UserAdmin):
    """
    Настройка админки для автовладельцев
    """
    
    def get_role_name(self, obj):
        return obj.get_role_name()
    get_role_name.short_description = 'Роль'
    
    def get_queryset(self, request):
        """Фильтруем только пользователей с группой Driver"""
        qs = super().get_queryset(request)
        return qs.filter(groups__name='Driver').distinct()
    
    list_display = ('private_id', 'email', 'username', 'first_name', 'last_name', 'get_role_name', 'created_at')
    list_filter = ('is_verified', 'is_staff', 'is_active', 'created_at')
    search_fields = ('email', 'username', 'first_name', 'last_name', 'phone_number')
    ordering = ('-created_at',)
    # Driver: show cars + SBP intents inline here
    inlines = [UserDeviceInline, CarInline, SbpPaymentIntentInline, UserSMSCodeInline]
    
    fieldsets = (
        (None, {'fields': ('username', 'password')}),
        ('Личная информация', {'fields': ('first_name', 'last_name', 'email', 'phone_number', 'date_of_birth', 'avatar', 'description')}),
        ('Важные даты', {'fields': ('last_login', 'date_joined', 'created_at', 'updated_at')}),
        ('Подтверждение', {'fields': ('is_verified',)}),
    )
    
    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('username', 'email', 'first_name', 'last_name', 'password1', 'password2'),
        }),
    )
    
    readonly_fields = ('created_at', 'updated_at', 'date_joined', 'last_login')


@admin.register(Owner)
class OwnerAdmin(UserAdmin):
    """
    Настройка админки для владельцев
    """
    
    def get_role_name(self, obj):
        return obj.get_role_name()
    get_role_name.short_description = 'Роль'
    
    def get_queryset(self, request):
        """Фильтруем только пользователей с группой Owner"""
        qs = super().get_queryset(request)
        return qs.filter(groups__name='Owner').distinct()
    
    list_display = ('private_id', 'email', 'username', 'first_name', 'last_name', 'get_role_name', 'created_at')
    list_filter = ('is_verified', 'is_staff', 'is_active', 'created_at')
    search_fields = ('email', 'username', 'first_name', 'last_name', 'phone_number')
    ordering = ('-created_at',)
    # Owner: show SBP intents inline here
    inlines = [UserBalanceInline, UserDeviceInline, SbpPaymentIntentInline, UserSMSCodeInline]
    
    fieldsets = (
        (None, {'fields': ('username', 'password')}),
        ('Личная информация', {'fields': ('private_id', 'first_name', 'last_name', 'email', 'phone_number', 'date_of_birth', 'avatar', 'description')}),
        ('Важные даты', {'fields': ('last_login', 'date_joined', 'created_at', 'updated_at')}),
        ('Подтверждение', {'fields': ('is_verified',)}),
    )
    
    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('username', 'email', 'first_name', 'last_name', 'password1', 'password2'),
        }),
    )
    
    readonly_fields = ('created_at', 'updated_at', 'date_joined', 'last_login')


@admin.register(UserBalance)
class UserBalanceAdmin(admin.ModelAdmin):
    """Админка для балансов пользователей"""
    list_display = ('user', 'amount', 'created_at', 'updated_at')
    list_filter = ('created_at', 'updated_at')
    search_fields = ('user__email', 'user__username', 'user__first_name', 'user__last_name')
    ordering = ('-updated_at',)
    readonly_fields = ('created_at', 'updated_at')
    
    fieldsets = (
        (None, {'fields': ('user', 'amount')}),
        ('Даты', {'fields': ('created_at', 'updated_at')}),
    )


@admin.register(MasterAvailableBalance)
class MasterAvailableBalanceAdmin(admin.ModelAdmin):
    list_display = ('user', 'amount', 'updated_at')
    search_fields = ('user__email', 'user__first_name', 'user__last_name')
    readonly_fields = ('updated_at',)


@admin.register(MasterOrderEarningCredit)
class MasterOrderEarningCreditAdmin(admin.ModelAdmin):
    list_display = ('id', 'order', 'master_user', 'amount', 'created_at')
    list_filter = ('created_at',)
    search_fields = ('order__id', 'master_user__email')
    readonly_fields = ('order', 'master_user', 'amount', 'created_at')


@admin.register(MasterWithdrawalRequest)
class MasterWithdrawalRequestAdmin(admin.ModelAdmin):
    """Заявки на вывод: при статусе «Отклонено» сумма возвращается на доступный баланс (один раз)."""

    list_display = ('id', 'master_user', 'amount', 'status', 'refunded_at', 'completed_at', 'created_at')
    list_filter = ('status', 'created_at')
    search_fields = ('master_user__email', 'id')
    readonly_fields = ('created_at', 'updated_at')

    fieldsets = (
        (None, {'fields': ('master_user', 'amount', 'status', 'admin_note')}),
        ('Итог', {'fields': ('refunded_at', 'completed_at', 'created_at', 'updated_at')}),
    )

    def get_readonly_fields(self, request, obj=None):
        ro = ['created_at', 'updated_at', 'refunded_at', 'completed_at']
        if not obj:
            return ro
        if obj.status == MasterWithdrawalStatus.COMPLETED or obj.refunded_at:
            ro.extend(['master_user', 'amount', 'status'])
        return ro

    def save_model(self, request, obj, form, change):
        if change and obj.pk:
            prev = MasterWithdrawalRequest.objects.filter(pk=obj.pk).first()
            if prev:
                old = prev.status
                if old != obj.status:
                    if obj.status == MasterWithdrawalStatus.REJECTED and not prev.refunded_at:
                        MasterAvailableBalance.add_amount(obj.master_user, obj.amount)
                        obj.refunded_at = timezone.now()
                    elif obj.status == MasterWithdrawalStatus.COMPLETED and not prev.completed_at:
                        obj.completed_at = timezone.now()
        super().save_model(request, obj, form, change)


# @admin.register(UserSMSCode)
class UserSMSCodeAdmin(admin.ModelAdmin):
    """Админка для SMS кодов"""
    list_display = ('code', 'identifier', 'identifier_type', 'created_by', 'is_used', 'created_at', 'expires_at')
    list_filter = ('identifier_type', 'is_used', 'created_at', 'expires_at')
    search_fields = ('code', 'identifier', 'created_by__email', 'created_by__username')
    ordering = ('-created_at',)
    readonly_fields = ('created_at', 'expires_at', 'used_at')
    
    fieldsets = (
        (None, {'fields': ('code', 'identifier', 'identifier_type')}),
        ('Пользователь', {'fields': ('created_by', 'is_used', 'used_at')}),
        ('Даты', {'fields': ('created_at', 'expires_at')}),
    )


@admin.register(SbpPaymentIntent)
class SbpPaymentIntentAdmin(admin.ModelAdmin):
    """Намерения СБП: подтверждение оплаты и зачисление вручную."""

    list_display = ('id', 'user', 'amount', 'status', 'created_at', 'completed_at', 'bank_reference_short')
    list_filter = ('status', 'created_at')
    search_fields = ('id', 'user__email', 'user__username', 'bank_reference')
    readonly_fields = ('id', 'created_at', 'completed_at')
    actions = ('action_mark_paid',)
    
    def has_module_permission(self, request):
        """Скрываем из меню (нужно только inline в Driver/Owner)."""
        return False

    @admin.display(description='Реф. банка')
    def bank_reference_short(self, obj):
        t = (obj.bank_reference or '')[:40]
        return f'{t}…' if len(obj.bank_reference or '') > 40 else t

    @admin.action(description='Зачислить на баланс (оплачено)')
    def action_mark_paid(self, request, queryset):
        done = 0
        skipped = 0
        for obj in queryset:
            code, _ = SbpPaymentIntent.complete_pending(
                obj.pk,
                bank_reference=f'admin:{request.user.pk}',
            )
            if code == 'ok':
                done += 1
            elif code == 'already_completed':
                skipped += 1
            else:
                skipped += 1
        self.message_user(
            request,
            f'Зачислено: {done}, пропущено (не pending / ошибка): {skipped}',
            level=messages.INFO if done else messages.WARNING,
        )


@admin.register(FAQ)
class FAQAdmin(admin.ModelAdmin):
    """Админка для FAQ"""
    list_display = ('question_short', 'order', 'is_active', 'created_at', 'updated_at')
    list_filter = ('is_active', 'created_at', 'updated_at')
    search_fields = ('question', 'answer')
    ordering = ('order', '-created_at')
    list_editable = ('order', 'is_active')
    
    fieldsets = (
        (None, {'fields': ('question', 'answer', 'order', 'is_active')}),
        ('Даты', {'fields': ('created_at', 'updated_at')}),
    )
    
    readonly_fields = ('created_at', 'updated_at')
    
    def question_short(self, obj):
        """Короткая версия вопроса для отображения в списке"""
        return obj.question[:100] + '...' if len(obj.question) > 100 else obj.question
    question_short.short_description = 'Вопрос'


admin.site.unregister(Site)


class MasterBalanceTopUpForm(forms.ModelForm):
    """Форма ручного пополнения: только нужные поля (без «Получатель» / заказа)."""

    class Meta:
        model = MasterBalanceTopUp
        fields = ('master', 'amount', 'status', 'initiated_by')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['master'].required = True
        self.fields['master'].label = 'Мастерская / мастер'
        self.fields['master'].help_text = 'Баланс будет зачислен пользователю этой мастерской.'
        self.fields['amount'].required = True
        self.fields['status'].initial = PaymentStatus.PAID
        self.fields['initiated_by'].required = False
        self.fields['initiated_by'].help_text = 'Если пусто — текущий администратор.'

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount is None or amount <= 0:
            raise forms.ValidationError('Укажите сумму больше 0.')
        return amount

    def clean_master(self):
        master = self.cleaned_data.get('master')
        if master is None:
            raise forms.ValidationError('Выберите мастерскую.')
        if not getattr(master, 'user_id', None):
            raise forms.ValidationError('У мастерской нет пользователя для зачисления.')
        return master


@admin.register(MasterBalanceTopUp)
class MasterBalanceTopUpAdmin(admin.ModelAdmin):
    """Пополнение баланса — можно создавать вручную из админки."""

    form = MasterBalanceTopUpForm
    list_display = ('id', 'master', 'beneficiary', 'amount', 'status', 'created_at')
    list_filter = ('status', 'created_at')
    search_fields = (
        'id',
        'master__user__first_name',
        'master__user__last_name',
        'master__user__phone_number',
        'beneficiary__email',
        'beneficiary__phone_number',
    )
    ordering = ('-created_at',)
    autocomplete_fields = ('master', 'initiated_by')
    readonly_fields = ('beneficiary', 'created_at', 'updated_at', 'intent_id_text')

    fieldsets = (
        ('Пополнение баланса', {
            'fields': ('master', 'amount', 'status', 'initiated_by'),
            'description': (
                'Выберите мастерскую и сумму. Получатель подставится автоматически. '
                'Статус «Оплачено» сразу зачисляет средства на баланс.'
            ),
        }),
        ('Служебное', {
            'fields': ('beneficiary', 'intent_id_text', 'created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    @admin.display(description='Intent ID')
    def intent_id_text(self, obj):
        return str(obj.intent_id) if obj.intent_id else '—'

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(kind=PaymentKind.MASTER_TOPUP)
            .select_related('master', 'beneficiary', 'initiated_by')
        )

    def save_model(self, request, obj, form, change):
        old_status = None
        if change and obj.pk:
            old_status = (
                PaymentTransaction.objects.filter(pk=obj.pk)
                .values_list('status', flat=True)
                .first()
            )

        obj.kind = PaymentKind.MASTER_TOPUP
        if obj.master_id:
            obj.beneficiary = obj.master.user
        if not obj.initiated_by_id:
            obj.initiated_by = request.user

        creating = not bool(obj.pk)
        with transaction.atomic():
            if creating or not obj.intent_id:
                intent = SbpPaymentIntent.objects.create(
                    user=obj.beneficiary,
                    amount=obj.amount,
                    status=SbpPaymentIntent.STATUS_PENDING,
                    bank_reference=f'admin:{request.user.pk}',
                )
                obj.intent = intent
            super().save_model(request, obj, form, change)

            should_credit = obj.status == PaymentStatus.PAID and (
                creating or old_status != PaymentStatus.PAID
            )
            if should_credit:
                code, _ = SbpPaymentIntent.complete_pending(
                    obj.intent_id,
                    bank_reference=f'admin:{request.user.pk}',
                    expected_amount=obj.amount,
                )
                if code == 'ok':
                    self.message_user(
                        request,
                        f'Баланс пополнен на {obj.amount} ₽.',
                        level=messages.SUCCESS,
                    )
                elif code == 'already_completed':
                    self.message_user(
                        request,
                        'Платёж уже был зачислен ранее.',
                        level=messages.WARNING,
                    )
                else:
                    self.message_user(
                        request,
                        f'Не удалось зачислить баланс (код: {code}).',
                        level=messages.ERROR,
                    )


@admin.register(OrderPayment)
class OrderPaymentAdmin(admin.ModelAdmin):
    """Оплаты заказов — только просмотр и фильтры, без ручного добавления."""

    list_display = (
        'id',
        'order',
        'amount',
        'status',
        'beneficiary',
        'master',
        'created_at',
        'last_checked_at',
    )
    list_filter = ('status', 'created_at')
    search_fields = (
        'id',
        'order__id',
        'alfa_order_id',
        'alfa_order_number',
        'beneficiary__email',
        'beneficiary__phone_number',
        'beneficiary__first_name',
        'beneficiary__last_name',
    )
    ordering = ('-created_at',)
    readonly_fields = (
        'kind',
        'status',
        'amount',
        'initiated_by',
        'beneficiary',
        'master',
        'order',
        'alfa_order_id',
        'alfa_order_number',
        'form_url',
        'intent',
        'intent_id_text',
        'gateway_last_response',
        'last_checked_at',
        'created_at',
        'updated_at',
    )

    fieldsets = (
        ('Оплата заказа', {
            'fields': ('order', 'amount', 'status', 'beneficiary', 'master', 'initiated_by'),
        }),
        ('Шлюз', {
            'fields': ('alfa_order_id', 'alfa_order_number', 'form_url', 'intent_id_text', 'intent'),
            'classes': ('collapse',),
        }),
        ('Диагностика', {
            'fields': ('gateway_last_response', 'last_checked_at', 'created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    @admin.display(description='Intent ID')
    def intent_id_text(self, obj):
        return str(obj.intent_id) if obj.intent_id else '—'

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(kind=PaymentKind.ORDER)
            .select_related('order', 'beneficiary', 'master', 'initiated_by')
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_staff  # просмотр формы

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(SupportRequest)
class SupportRequestAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'message_short', 'created_at')
    search_fields = ('message', 'user__phone_number', 'user__email')
    readonly_fields = ('user', 'message', 'created_at')
    ordering = ('-created_at',)

    @admin.display(description='Сообщение')
    def message_short(self, obj):
        text = obj.message or ''
        return text[:80] + ('…' if len(text) > 80 else '')


@admin.register(AccountDeletion)
class AccountDeletionAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'reason_short', 'created_at')
    search_fields = ('reason', 'user__phone_number', 'user__email')
    readonly_fields = ('user', 'reason', 'created_at')
    ordering = ('-created_at',)

    @admin.display(description='Причина')
    def reason_short(self, obj):
        text = obj.reason or ''
        return text[:80] + ('…' if len(text) > 80 else '')


@admin.register(AppNotification)
class AppNotificationAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'title', 'kind', 'is_read', 'created_at')
    list_filter = ('is_read', 'kind')
    search_fields = ('title', 'body', 'user__phone_number', 'user__email')
    readonly_fields = ('user', 'title', 'body', 'kind', 'extra', 'created_at')
    ordering = ('-created_at',)
