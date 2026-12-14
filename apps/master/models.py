from django.db import models
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from apps.categories.models import Category

User = get_user_model()


class Master(models.Model):
    """Модель мастера"""
    user = models.ForeignKey(
        User, 
        on_delete=models.CASCADE, 
        related_name='master_profiles',
        verbose_name='Пользователь'
    )
    
    name = models.CharField(
        max_length=255, 
        blank=True, 
        default='', 
        verbose_name='Название мастерской',
        help_text='Название мастерской (например: "СТО Авто-Сервис")'
    )
    
    category = models.ManyToManyField(
        Category,
        verbose_name='Категория',
        related_name='master_categories'
    )
    
    # Местоположение
    city = models.CharField(max_length=100, blank=True, default='', verbose_name='Город')
    address = models.TextField(blank=True, verbose_name='Адрес')
    latitude = models.DecimalField(
        max_digits=12, 
        decimal_places=9, 
        null=True, 
        blank=True, 
        verbose_name='Широта'
    )
    longitude = models.DecimalField(
        max_digits=12, 
        decimal_places=9, 
        null=True, 
        blank=True, 
        verbose_name='Долгота'
    )
    phone = models.CharField(max_length=20, default='', verbose_name='Телефон')
    working_time = models.CharField(max_length=100, default='', verbose_name='Рабочее время')
    
    description = models.TextField(blank=True, verbose_name='Описание', null=True)

    # Онлайн-оплата заказа: деньги на Robokassa-магазин ЭТОЙ мастерской (не CheckAuto).
    # CheckAuto .env Robokassa — только пополнение баланса мастеров/кошелька.
    robokassa_enabled = models.BooleanField(
        default=False,
        verbose_name='Приём карты включён',
        help_text='Вкл. только если у мастерской свои MerchantLogin + Пароль #1/#2.',
    )
    robokassa_merchant_login = models.CharField(
        max_length=128,
        blank=True,
        default='',
        verbose_name='Robokassa MerchantLogin',
    )
    robokassa_password1 = models.CharField(
        max_length=128,
        blank=True,
        default='',
        verbose_name='Robokassa Пароль #1',
    )
    robokassa_password2 = models.CharField(
        max_length=128,
        blank=True,
        default='',
        verbose_name='Robokassa Пароль #2',
    )
    robokassa_is_test = models.BooleanField(
        default=False,
        verbose_name='Robokassa тестовый режим',
    )
    robokassa_hash_alg = models.CharField(
        max_length=16,
        blank=True,
        default='md5',
        verbose_name='Robokassa hash (md5/sha256/...)',
    )
    
    # Временные метки
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Дата создания')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Дата обновления')
    last_activity = models.DateTimeField(null=True, blank=True, verbose_name='Последняя активность')
    promoted_until = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Продвижение до',
        help_text='До этой даты мастерская показывается выше в списке.',
    )
    
    class Meta:
        verbose_name = 'Мастер'
        verbose_name_plural = 'Мастера'
        ordering = ['-created_at']
    
    def __str__(self):
        return f"Мастер {self.user.get_full_name() or self.user.phone_number}"
    
    
    @property
    def full_name(self):
        """Полное имя мастера"""
        return self.user.get_full_name() or self.user.phone_number
    
    @property
    def phone_number(self):
        """Номер телефона мастера"""
        return self.user.phone_number
    
    
    @property
    def completion_rate(self):
        """Процент выполнения заказов"""
        return 0  # Поле удалено, всегда возвращаем 0

    def owner_robokassa_user(self):
        """Владелец магазина — одна Robokassa на все его мастерские."""
        return self.user

    def has_robokassa_credentials(self) -> bool:
        owner = self.owner_robokassa_user()
        if owner is not None and hasattr(owner, 'has_robokassa_credentials'):
            return bool(owner.has_robokassa_credentials())
        return bool(
            (self.robokassa_merchant_login or '').strip()
            and (self.robokassa_password1 or '').strip()
            and (self.robokassa_password2 or '').strip()
        )

    def accepts_card_payment(self) -> bool:
        """Карта → Robokassa владельца магазина (не CheckAuto)."""
        try:
            from apps.accounts.fake_payments import payments_are_fake
            if payments_are_fake():
                return True
        except Exception:
            pass
        owner = self.owner_robokassa_user()
        if owner is not None and hasattr(owner, 'accepts_card_payment'):
            return bool(owner.accepts_card_payment())
        return bool(self.robokassa_enabled and self.has_robokassa_credentials())

    def is_promoted(self) -> bool:
        from django.utils import timezone
        return bool(self.promoted_until and self.promoted_until > timezone.now())


class MasterImage(models.Model):
    """Изображение мастера"""
    master = models.ForeignKey(
        Master, 
        on_delete=models.CASCADE, 
        related_name='master_images',
        verbose_name='Мастер'
    )
    image = models.ImageField(upload_to='master_images/', verbose_name='Изображение')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Дата добавления')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Дата обновления')
    
    class Meta:
        verbose_name = 'Изображение мастера'
        verbose_name_plural = 'Изображения мастеров'
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.master} - {self.image.name}"


class MasterService(models.Model):
    """Услуги мастера с ценами"""
    master = models.ForeignKey(
        Master, 
        on_delete=models.CASCADE, 
        related_name='master_services',
        verbose_name='Мастер'
    )
    
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Дата добавления')
    
    class Meta:
        verbose_name = 'Услуга мастера'
        verbose_name_plural = 'Услуги мастеров'
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.master} - {self.id}"


class MasterServiceItems(models.Model):
    """Items услуги мастера"""
    master_service = models.ForeignKey(
        MasterService,
        on_delete=models.CASCADE,
        related_name='master_service_items',
        verbose_name='Услуга мастера'
    )
    name = models.CharField(max_length=200, default='', verbose_name='Название услуги')
    price_from = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        default=0.00,
        verbose_name='Цена от'
    )
    price_to = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        default=0.00,
        verbose_name='Цена до'
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        related_name='master_service_items',
        verbose_name='Категория'
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Дата добавления')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Дата обновления')
    
    class Meta:
        verbose_name = 'Услуги'
        verbose_name_plural = 'Услуги'
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.master_service} - {self.name}: {self.price_from}-{self.price_to}"


class MasterEmployee(models.Model):
    """Сотрудники мастерской"""
    master = models.ForeignKey(
        Master,
        on_delete=models.CASCADE,
        related_name='employees',
        verbose_name='Мастер'
    )
    employee = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='master_employments',
        verbose_name='Сотрудник'
    )
    added_at = models.DateTimeField(auto_now_add=True, verbose_name='Дата добавления')
    
    class Meta:
        verbose_name = 'Сотрудник мастерской'
        verbose_name_plural = 'Сотрудники мастерских'
        unique_together = ['master', 'employee']
        ordering = ['added_at']
    
    def __str__(self):
        return f"{self.master} - {self.employee.email}"


