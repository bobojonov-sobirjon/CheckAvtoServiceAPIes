from django.db import models
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone
from datetime import timedelta

from apps.accounts.models import CustomUser
from apps.car.models import Car
from apps.categories.models import Category

User = get_user_model()


class OrderStatus(models.TextChoices):
    """Статусы заказа"""
    PENDING = 'pending', 'Ожидает'
    ACCEPTED = 'accepted', 'Принят мастером'
    ON_THE_WAY = 'on_the_way', 'В пути'
    ARRIVED = 'arrived', 'Прибыл'
    IN_PROGRESS = 'in_progress', 'В работе'
    COMPLETED = 'completed', 'Завершен'
    CANCELLED = 'cancelled', 'Отменен'
    REJECTED = 'rejected', 'Отклонен'


class MasterCancelReason(models.TextChoices):
    """Причина отмены мастером после принятия (too_far запрещён в API)."""
    CUSTOMER_NO_SHOW = 'customer_no_show', 'Клиент не вышел / не на месте'
    CUSTOMER_WRONG_PLACE = 'customer_wrong_place', 'Клиент не там / неверный адрес'
    VEHICLE_NOT_READY = 'vehicle_not_ready', 'Авто не готово к работе'
    CUSTOMER_ASKED = 'customer_asked', 'Клиент попросил отменить'
    EMERGENCY = 'emergency', 'Форс-мажор'
    EQUIPMENT = 'equipment', 'Нет нужного оборудования / запчасти'
    OTHER = 'other', 'Другое'


class ClientCancelReason(models.TextChoices):
    """Причина отмены клиентом (группы как в Яндекс, для выездной помощи)."""
    # Моя инициатива
    CHANGED_MIND = 'changed_mind', 'Передумал'
    WRONG_ADDRESS = 'wrong_address', 'Неверный адрес'
    FOUND_ANOTHER = 'found_another', 'Нашёл другого исполнителя'
    # Действия мастера
    MASTER_ASKED_CANCEL = 'master_asked_cancel', 'Мастер попросил отменить'
    MASTER_LATE = 'master_late', 'Мастер опаздывает'
    MASTER_NO_RESPONSE = 'master_no_response', 'Мастер не отвечает'
    MASTER_WRONG_WAY = 'master_wrong_way', 'Мастер ехал не туда'
    MASTER_NOT_MOVING = 'master_not_moving', 'Мастер не двигался'
    MASTER_EXTRA_MONEY = 'master_extra_money', 'Мастер просил доплату'
    # Проблемы сервиса
    WAIT_TOO_LONG = 'wait_too_long', 'Долгое ожидание'
    WRONG_MASTER = 'wrong_master', 'Не тот специалист'
    MASTER_RATING = 'master_rating', 'Рейтинг мастера'
    SERVICE_PRICE = 'service_price', 'Цена услуг'
    GEO_PROBLEMS = 'geo_problems', 'Проблемы с геолокацией'
    OTHER = 'other', 'Другое'


# Эти причины считаются виной мастера — штраф с клиента не берём.
CLIENT_CANCEL_MASTER_FAULT_REASONS = {
    ClientCancelReason.MASTER_ASKED_CANCEL,
    ClientCancelReason.MASTER_LATE,
    ClientCancelReason.MASTER_NO_RESPONSE,
    ClientCancelReason.MASTER_WRONG_WAY,
    ClientCancelReason.MASTER_NOT_MOVING,
    ClientCancelReason.MASTER_EXTRA_MONEY,
    ClientCancelReason.WRONG_MASTER,
    ClientCancelReason.WAIT_TOO_LONG,
    ClientCancelReason.MASTER_RATING,
    ClientCancelReason.GEO_PROBLEMS,
}

# Группы для UI отмены (клиент).
CLIENT_CANCEL_REASON_GROUPS = (
    (
        'my_initiative',
        'Моя инициатива',
        (
            ClientCancelReason.CHANGED_MIND,
            ClientCancelReason.WRONG_ADDRESS,
            ClientCancelReason.FOUND_ANOTHER,
        ),
    ),
    (
        'master_actions',
        'Действия мастера',
        (
            ClientCancelReason.MASTER_ASKED_CANCEL,
            ClientCancelReason.MASTER_LATE,
            ClientCancelReason.MASTER_NO_RESPONSE,
            ClientCancelReason.MASTER_WRONG_WAY,
            ClientCancelReason.MASTER_NOT_MOVING,
            ClientCancelReason.MASTER_EXTRA_MONEY,
        ),
    ),
    (
        'service_issues',
        'Проблемы сервиса',
        (
            ClientCancelReason.WAIT_TOO_LONG,
            ClientCancelReason.WRONG_MASTER,
            ClientCancelReason.MASTER_RATING,
            ClientCancelReason.SERVICE_PRICE,
            ClientCancelReason.GEO_PROBLEMS,
            ClientCancelReason.OTHER,
        ),
    ),
)

# Группы для UI отмены (мастер).
MASTER_CANCEL_REASON_GROUPS = (
    (
        'client',
        'Клиент',
        (
            MasterCancelReason.CUSTOMER_NO_SHOW,
            MasterCancelReason.CUSTOMER_WRONG_PLACE,
            MasterCancelReason.CUSTOMER_ASKED,
            MasterCancelReason.VEHICLE_NOT_READY,
        ),
    ),
    (
        'circumstances',
        'Обстоятельства',
        (
            MasterCancelReason.EMERGENCY,
            MasterCancelReason.EQUIPMENT,
            MasterCancelReason.OTHER,
        ),
    ),
)
    

class OrderPriority(models.TextChoices):
    """Приоритеты заказа"""
    LOW = 'low', 'Низкий'
    HIGH = 'high', 'Высокий'


class OrderType(models.TextChoices):
    """Типы заказов"""
    SCHEDULED = 'scheduled', 'Запланированный (по дате)'
    SOS = 'sos', 'SOS/Экстренный'


class OrderPaymentStatus(models.TextChoices):
    """Оплата заказа (после завершения мастером)"""
    NONE = 'none', 'Нет'
    PENDING = 'pending', 'Ожидает оплаты'
    PAID = 'paid', 'Оплачено'


class OrderPaymentMethod(models.TextChoices):
    """Способ оплаты заказа"""
    CARD = 'card', 'Карта (Robokassa)'
    CASH = 'cash', 'Наличные'


class Order(models.Model):
    """Модель заказа"""
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='orders',
        verbose_name='Пользователь'
    )
    car = models.ManyToManyField(
        Car,
        related_name='orders',
        verbose_name='Машина'
    )
    category = models.ManyToManyField(
        Category,
        related_name='orders',
        verbose_name='Категория'
    )
    text = models.TextField(
        verbose_name='Описание заказа',
        help_text='Подробное описание проблемы или услуги'
    )
    status = models.CharField(
        max_length=20,
        choices=OrderStatus.choices,
        default=OrderStatus.PENDING,
        verbose_name='Статус заказа'
    )
    priority = models.CharField(
        max_length=20,
        choices=OrderPriority.choices,
        default=OrderPriority.LOW,
        verbose_name='Приоритет заказа'
    )
    order_type = models.CharField(
        max_length=20,
        choices=OrderType.choices,
        default=OrderType.SCHEDULED,
        verbose_name='Тип заказа',
        help_text='Scheduled - запланированный заказ по дате, SOS - экстренная помощь'
    )
    location = models.TextField(
        verbose_name='Местоположение',
        help_text='Адрес или описание места'
    )
    latitude = models.DecimalField(
        max_digits=10,
        decimal_places=7,
        null=True,
        blank=True,
        verbose_name='Широта',
        help_text='Широта местоположения'
    )
    longitude = models.DecimalField(
        max_digits=10,
        decimal_places=7,
        null=True,
        blank=True,
        verbose_name='Долгота',
        help_text='Долгота местоположения'
    )
    master = models.ForeignKey(
        'master.Master',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        verbose_name='Мастер'
    )
    masters = models.ManyToManyField(
        User,
        related_name='assigned_orders',
        blank=True,
        verbose_name='Мастера (пользователи)',
        help_text='Список пользователей-мастеров, назначенных на этот заказ'
    )
    assigned_employee = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders_as_executor',
        verbose_name='Исполнитель (сотрудник)',
        help_text='Сотрудник, выбранный после принятия заказа перед выездом',
    )

    chat_room = models.OneToOneField(
        'chat.ChatRoom',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order',
        verbose_name='Чат комната',
    )
    
    # Поля для запланированных заказов (order_type=scheduled)
    scheduled_date = models.DateField(
        null=True,
        blank=True,
        verbose_name='Запланированная дата',
        help_text='Дата визита к мастеру (только для запланированных заказов)'
    )
    scheduled_time_start = models.TimeField(
        null=True,
        blank=True,
        verbose_name='Начало визита',
        help_text='Время начала визита (например: 10:00)'
    )
    scheduled_time_end = models.TimeField(
        null=True,
        blank=True,
        verbose_name='Конец визита',
        help_text='Время окончания визита (например: 11:00)'
    )
    discount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0.00,
        verbose_name='Скидка',
        help_text='Скидка на заказ (в процентах или сумме)'
    )
    payment_method = models.CharField(
        max_length=16,
        choices=OrderPaymentMethod.choices,
        blank=True,
        default='',
        verbose_name='Способ оплаты',
        help_text='card — Robokassa на счёт магазина; cash — наличные мастеру',
    )
    payment_status = models.CharField(
        max_length=20,
        choices=OrderPaymentStatus.choices,
        default=OrderPaymentStatus.NONE,
        verbose_name='Статус оплаты',
        help_text='После complete: pending — ждём оплату; paid — карта (Robokassa) или мастер подтвердил наличные',
    )
    sbp_payment_intent = models.ForeignKey(
        'accounts.SbpPaymentIntent',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        verbose_name='СБП intent оплаты заказа',
    )
    alfa_order_id = models.CharField(
        max_length=64,
        blank=True,
        default='',
        verbose_name='Alfa orderId (dynamic)',
        help_text='orderId из payment/rest/register.do для getOrderStatusExtended',
    )
    alfa_order_number = models.CharField(
        max_length=64,
        blank=True,
        default='',
        verbose_name='Alfa orderNumber (dynamic)',
        help_text='orderNumber отправленный в register.do (обычно order_id или intent_id)',
    )
    alfa_form_url = models.TextField(
        blank=True,
        default='',
        verbose_name='Alfa formUrl (dynamic)',
        help_text='formUrl из payment/rest/register.do (ссылка для оплаты)',
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Дата создания'
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name='Дата обновления'
    )
    master_response_deadline = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Дедлайн ответа мастера',
        help_text='Если мастер не ответит до этого времени, заказ автоматически отклоняется',
        db_index=True,
    )
    expiration_time = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Время истечения',
        help_text='Время истечения заказа (1 день с момента создания)'
    )
    accepted_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Принят мастером',
    )
    on_the_way_started_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Выезд (в пути)',
    )
    arrived_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Прибытие',
    )
    work_started_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Начало работы',
    )
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Завершение работы',
    )
    completion_pin = models.CharField(
        max_length=8,
        blank=True,
        default='',
        verbose_name='PIN завершения для клиента',
        help_text='Генерируется при прибытии / начале работы; клиент видит в заказе и диктует мастеру',
    )
    cancel_reason = models.CharField(
        max_length=64,
        blank=True,
        default='',
        verbose_name='Причина отмены',
        db_index=True,
    )
    cancelled_by = models.CharField(
        max_length=16,
        blank=True,
        default='',
        verbose_name='Кто отменил',
        help_text='client | master | system',
    )

    class Meta:
        verbose_name = 'Заказ'
        verbose_name_plural = 'Заказы'
        ordering = ['-created_at']

    def __str__(self):
        order_type_display = self.get_order_type_display()
        return f"Заказ #{self.id} - {order_type_display} - {self.user.get_full_name()} ({self.get_status_display()})"

    def clean(self):
        """Валидация модели"""
        if self.latitude is not None and (self.latitude < -90 or self.latitude > 90):
            raise ValidationError({'latitude': 'Широта должна быть между -90 и 90'})
        
        if self.longitude is not None and (self.longitude < -180 or self.longitude > 180):
            raise ValidationError({'longitude': 'Долгота должна быть между -180 и 180'})

    def save(self, *args, **kwargs):
        # Автоматически устанавливаем время истечения при создании
        if not self.pk and not self.expiration_time:
            self.expiration_time = timezone.now() + timedelta(days=1)
        self.clean()
        super().save(*args, **kwargs)

    def is_expired(self):
        """
        Проверяет, истек ли заказ
        """
        if self.expiration_time:
            return timezone.now() > self.expiration_time
        return False

    def mark_as_cancelled_if_expired(self):
        """
        Отмечает заказ как отмененный, если он истек
        """
        if self.is_expired() and self.status == OrderStatus.PENDING:
            self.status = OrderStatus.CANCELLED
            self.save()
            return True
        return False


class ReviewTag(models.TextChoices):
    """Теги для отзывов о работе мастера"""
    FAST_WORK = 'fast_work', 'Оперативная работа'
    NO_OVERPAY = 'no_overpay', 'Без переплат'
    DEADLINE = 'deadline', 'Соблюдение сроков'
    ALWAYS_AVAILABLE = 'always_available', 'Всегда на связи'
    INDIVIDUAL_APPROACH = 'individual_approach', 'Индивидуальный подход'
    POLITE = 'polite', 'Вежливость'


class Rating(models.Model):
    """Модель рейтинга для мастеров"""
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='ratings',
        verbose_name='Заказ'
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='given_ratings',
        verbose_name='Пользователь (оценивающий)'
    )
    master = models.ForeignKey(
        'master.Master',
        on_delete=models.CASCADE,
        related_name='ratings',
        null=True,
        blank=True,
        verbose_name='Мастер'
    )
    rating = models.PositiveIntegerField(
        verbose_name='Рейтинг',
        help_text='Рейтинг от 1 до 5'
    )
    comment = models.TextField(
        blank=True,
        null=True,
        verbose_name='Комментарий',
        help_text='Комментарий к рейтингу'
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Дата создания'
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name='Дата обновления'
    )

    class Meta:
        verbose_name = 'Рейтинг'
        verbose_name_plural = 'Рейтинги'
        ordering = ['-created_at']
        unique_together = [
            ['order', 'user', 'master']
        ]

    def __str__(self):
        if self.master:
            return f"Рейтинг {self.rating} для мастера {self.master} от {self.user}"
        return f"Рейтинг {self.rating} от {self.user}"

    def clean(self):
        """Валидация модели"""
        if self.rating < 1 or self.rating > 5:
            raise ValidationError({'rating': 'Рейтинг должен быть от 1 до 5'})
        
        if not self.master:
            raise ValidationError('Должен быть указан мастер')

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)


class Review(models.Model):
    """
    Модель отзыва о заказе и мастере
    Связывает Order + User (reviewer) + Masters (from order)
    """
    order = models.OneToOneField(
        Order,
        on_delete=models.CASCADE,
        related_name='review',
        verbose_name='Заказ',
        help_text='Заказ, к которому относится отзыв'
    )
    reviewer = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='reviews_given',
        verbose_name='Автор отзыва',
        help_text='Пользователь, который оставил отзыв'
    )
    rating = models.PositiveIntegerField(
        verbose_name='Рейтинг',
        help_text='Рейтинг от 1 до 5'
    )
    comment = models.TextField(
        blank=True,
        null=True,
        verbose_name='Комментарий',
        help_text='Текст отзыва'
    )
    tag = models.CharField(
        max_length=50,
        choices=ReviewTag.choices,
        verbose_name='Тег отзыва',
        help_text='Что понравилось в работе мастера'
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Дата создания'
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name='Дата обновления'
    )

    class Meta:
        verbose_name = 'Отзыв'
        verbose_name_plural = 'Отзывы'
        ordering = ['-created_at']

    def __str__(self):
        return f"Отзыв для заказа #{self.order.id} от {self.reviewer.get_full_name()}"

    def clean(self):
        """Валидация модели"""
        if self.rating < 1 or self.rating > 5:
            raise ValidationError({'rating': 'Рейтинг должен быть от 1 до 5'})

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)
        
        # После сохранения отзыва обновляем рейтинг всех мастеров из заказа
        self.update_masters_rating()
    
    def update_masters_rating(self):
        """Обновляет рейтинг всех мастеров, назначенных на заказ"""
        # Обновляем рейтинг главного мастера (master field)
        if self.order.master:
            self._update_user_rating(self.order.master.user)
        
        # Обновляем рейтинг всех мастеров из masters (ManyToMany)
        for master_user in self.order.masters.all():
            self._update_user_rating(master_user)
    
    def _update_user_rating(self, user):
        """Обновляет средний рейтинг пользователя на основе всех его отзывов"""
        # Находим все заказы, где пользователь был мастером
        from django.db.models import Avg
        
        # Заказы где user - главный мастер
        orders_as_main_master = Order.objects.filter(master__user=user)
        # Заказы где user в списке masters
        orders_as_assigned_master = Order.objects.filter(masters=user)
        
        # Объединяем и получаем уникальные
        all_order_ids = set(orders_as_main_master.values_list('id', flat=True)) | \
                       set(orders_as_assigned_master.values_list('id', flat=True))
        
        # Получаем средний рейтинг по всем отзывам для этих заказов
        avg_rating = Review.objects.filter(order_id__in=all_order_ids).aggregate(Avg('rating'))['rating__avg']
        
        # Обновляем или создаем UserRating
        if avg_rating:
            UserRating.objects.update_or_create(
                user=user,
                defaults={'average_rating': round(avg_rating, 2)}
            )


class UserRating(models.Model):
    """
    Модель для хранения среднего рейтинга пользователя (мастера)
    """
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='rating_profile',
        verbose_name='Пользователь'
    )
    average_rating = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.00,
        verbose_name='Средний рейтинг',
        help_text='Средний рейтинг на основе всех отзывов'
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name='Дата обновления'
    )

    class Meta:
        verbose_name = 'Рейтинг пользователя'
        verbose_name_plural = 'Рейтинги пользователей'
        ordering = ['-average_rating']

    def __str__(self):
        return f"{self.user.get_full_name()} - {self.average_rating} ⭐"


class OrderService(models.Model):
    """
    Модель связи заказа с услугами мастера
    Хранит выбранные услуги для конкретного заказа
    """
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='order_services',
        verbose_name='Заказ'
    )
    master_service_item = models.ForeignKey(
        'master.MasterServiceItems',
        on_delete=models.CASCADE,
        related_name='order_services',
        verbose_name='Услуга мастера'
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Дата добавления'
    )

    class Meta:
        verbose_name = 'Услуга в заказе'
        verbose_name_plural = 'Услуги в заказах'
        ordering = ['-created_at']
        unique_together = ['order', 'master_service_item']

    def __str__(self):
        return f"Заказ #{self.order.id} - {self.master_service_item.name}"


class ScheduledOrderManager(models.Manager):
    """Manager для запланированных заказов"""
    def get_queryset(self):
        return super().get_queryset().filter(order_type=OrderType.SCHEDULED)


class ScheduledOrder(Order):
    """
    Proxy модель для запланированных заказов (Order by Date)
    Заказы, которые клиент делает заранее с выбором мастера, даты и времени
    """
    objects = ScheduledOrderManager()
    
    class Meta:
        proxy = True
        verbose_name = 'Запланированный заказ'
        verbose_name_plural = 'Запланированные заказы (по дате)'
        ordering = ['scheduled_date', 'scheduled_time_start']
    
    def save(self, *args, **kwargs):
        if not self.order_type:
            self.order_type = OrderType.SCHEDULED
        super().save(*args, **kwargs)


class SOSOrderManager(models.Manager):
    """Manager для SOS заказов"""
    def get_queryset(self):
        return super().get_queryset().filter(order_type=OrderType.SOS)


class SOSOrder(Order):
    """
    Proxy модель для SOS заказов (экстренная помощь)
    Заказы, которые клиент делает срочно с текущей геолокацией
    """
    objects = SOSOrderManager()
    
    class Meta:
        proxy = True
        verbose_name = 'SOS заказ'
        verbose_name_plural = 'SOS заказы (экстренная помощь)'
        ordering = ['-created_at']
    
    def save(self, *args, **kwargs):
        if not self.order_type:
            self.order_type = OrderType.SOS
        # SOS заказы всегда имеют высокий приоритет
        self.priority = OrderPriority.HIGH
        super().save(*args, **kwargs)


class MasterOrderCancellation(models.Model):
    """Отмена заказа мастером после принятия (для лимита горизонта записи)."""
    master_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='master_order_cancellations',
        verbose_name='Мастер (пользователь)',
    )
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='master_cancellations',
        verbose_name='Заказ',
    )
    reason = models.CharField(
        max_length=32,
        choices=MasterCancelReason.choices,
        verbose_name='Причина',
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Дата')

    class Meta:
        verbose_name = 'Отмена заказа мастером'
        verbose_name_plural = 'Отмены заказов мастерами'
        ordering = ['-created_at']

    def __str__(self):
        return f"#{self.order_id} by master user {self.master_user_id}"


class OrderWorkCompletionImage(models.Model):
    """Фото выполненной работы перед complete."""
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='work_completion_images',
        verbose_name='Заказ',
    )
    image = models.ImageField(upload_to='order_work_completion/', verbose_name='Фото')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Фото завершения работы'
        verbose_name_plural = 'Фото завершения работы'
        ordering = ['created_at']

    def __str__(self):
        return f"Order #{self.order_id} image {self.pk}"
