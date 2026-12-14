from rest_framework import status, filters
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.pagination import PageNumberPagination
from django_filters.rest_framework import DjangoFilterBackend
from django.db.models import Q
from django.contrib.auth import get_user_model

from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiExample
from drf_spectacular.types import OpenApiTypes

from decimal import Decimal, ROUND_HALF_UP

from .models import (
    Order,
    OrderStatus,
    OrderType,
    OrderPaymentStatus,
    OrderPaymentMethod,
    Rating,
    OrderService,
    Review,
    ReviewTag,
    MasterCancelReason,
    MasterOrderCancellation,
    OrderWorkCompletionImage,
    ClientCancelReason,
    CLIENT_CANCEL_MASTER_FAULT_REASONS,
    CLIENT_CANCEL_REASON_GROUPS,
    MASTER_CANCEL_REASON_GROUPS,
)
from .workflow import (
    assert_booking_date_allowed_for_master,
    client_cancel_penalty_percent,
    generate_completion_pin,
    order_amount_for_penalty,
    workflow_transition_allowed,
)
from .serializers import (
    OrderSerializer, OrderCreateSerializer, OrderUpdateSerializer,
    AddServicesToOrderSerializer, OrderServiceSerializer, AddMastersToOrderSerializer,
    ReviewSerializer, ReviewCreateSerializer
)
from .permissions import IsOrderOwnerOrMaster, IsOrderOwner, IsMaster
from .sbp_payment import compute_order_services_total, effective_sbp_amount
from apps.accounts.robokassa import (
    RobokassaConfigError,
    build_payment_url,
    format_out_sum,
    is_robokassa_url,
    merchant_from_master,
)
from apps.master.models import Master, MasterEmployee
from apps.master.serializers import MasterSerializer
from apps.accounts.models import UserBalance, SbpPaymentIntent
from apps.accounts.models import PaymentTransaction, PaymentKind, PaymentStatus
from apps.accounts.push import send_push_to_user
from apps.chat.models import ChatRoom
from django.utils import timezone
from django.conf import settings as dj_settings
from .tasks import schedule_offer_deadline_tasks
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from math import radians, sin, cos, sqrt, atan2

from apps.order.api.ws_serializers import order_to_ws_dict, order_to_ws_response
from apps.categories.models import Category


def apply_order_category_filter(orders, category_id):
    """Заказ SOS хранит by_order, фильтр сервиса приходит с by_master. Связь — service_type и имя."""
    try:
        category = Category.objects.get(id=int(category_id))
    except (Category.DoesNotExist, ValueError, TypeError):
        return orders

    if category.type_category in ('by_order', 'by_master'):
        conditions = Q()
        if category.service_type:
            conditions |= Q(category__service_type__icontains=category.service_type)
        if category.name:
            conditions |= Q(category__name__icontains=category.name)
        if conditions:
            return orders.filter(conditions).distinct()
        return orders

    return orders.filter(category__id=category.id).distinct()

User = get_user_model()


def _safe_push(user, *, title: str, body: str, data: dict[str, str] | None = None) -> None:
    """
    Best-effort push. Never breaks API flow.
    """
    try:
        send_push_to_user(user=user, title=title, body=body, data=data)
    except Exception:
        return


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    lat1_rad = radians(lat1)
    lon1_rad = radians(lon1)
    lat2_rad = radians(lat2)
    lon2_rad = radians(lon2)
    dlat = lat2_rad - lat1_rad
    dlon = lon2_rad - lon1_rad
    a = sin(dlat / 2) ** 2 + cos(lat1_rad) * cos(lat2_rad) * sin(dlon / 2) ** 2
    c = 2 * atan2(sqrt(a), sqrt(1 - a))
    return radius * c


def _user_is_workshop_staff(user, workshop) -> bool:
    """Владелец мастерской или нанятый мастер этой же мастерской."""
    if not user or not workshop:
        return False
    if workshop.user_id == user.id:
        return True
    return MasterEmployee.objects.filter(master=workshop, employee=user).exists()


def _staff_users(workshops) -> list:
    """Владелец и все нанятые мастера. Владелец может не открывать приложение."""
    users = []
    seen = set()
    for workshop in workshops:
        candidates = []
        owner = getattr(workshop, "user", None)
        if owner is not None:
            candidates.append(owner)
        for link in workshop.employees.all():
            if link.employee_id and link.employee is not None:
                candidates.append(link.employee)
        for staff_user in candidates:
            if staff_user.id in seen:
                continue
            seen.add(staff_user.id)
            users.append(staff_user)
    return users


def _offer_order_to_users(order, users, *, title: str, body: str, push_type: str) -> None:
    users = [user for user in users if user is not None]
    if not users:
        return
    order.masters.add(*users)
    channel_layer = get_channel_layer()
    ws_event = {"type": "sos_order", "data": order_to_ws_response(order)}
    payload = {
        "type": push_type,
        "order_id": str(order.id),
        "order_type": str(order.order_type),
    }
    for staff_user in users:
        try:
            if channel_layer is not None:
                async_to_sync(channel_layer.group_send)(f"sos_orders_{staff_user.id}", ws_event)
        except Exception:
            pass
        _safe_push(staff_user, title=title, body=body, data=payload)


def _matching_sos_workshops(order):
    try:
        order_lat = float(order.latitude) if order.latitude is not None else None
        order_lon = float(order.longitude) if order.longitude is not None else None
    except Exception:
        return []
    if order_lat is None or order_lon is None:
        return []

    # by_order (SOS) и by_master — разные ID. Связываем через service_type / имя.
    order_categories = list(order.category.all())
    category_ids = [c.id for c in order_categories]
    category_q = Q(category__id__in=category_ids) | Q(
        master_services__master_service_items__category_id__in=category_ids
    )
    for category in order_categories:
        if category.service_type:
            category_q |= Q(category__service_type__icontains=category.service_type)
            category_q |= Q(
                master_services__master_service_items__category__service_type__icontains=category.service_type
            )
        if category.name:
            category_q |= Q(category__name__icontains=category.name)
            category_q |= Q(
                master_services__master_service_items__category__name__icontains=category.name
            )
            category_q |= Q(master_services__master_service_items__name__icontains=category.name)

    radius_km = float(getattr(dj_settings, "SOS_BROADCAST_RADIUS_KM", 50))
    masters = (
        Master.objects.exclude(latitude__isnull=True)
        .exclude(longitude__isnull=True)
        .filter(category_q)
        .distinct()
        .select_related("user")
        .prefetch_related("employees__employee")
    )
    matched = []
    for workshop in masters:
        try:
            distance = _haversine_km(order_lat, order_lon, float(workshop.latitude), float(workshop.longitude))
        except Exception:
            continue
        if distance <= radius_km:
            matched.append((distance, workshop))

    # Если в радиусе нет мастерских нужной категории — предлагаем любым ближайшим в радиусе.
    if not matched:
        nearby = (
            Master.objects.exclude(latitude__isnull=True)
            .exclude(longitude__isnull=True)
            .select_related("user")
            .prefetch_related("employees__employee")
        )
        for workshop in nearby:
            try:
                distance = _haversine_km(
                    order_lat, order_lon, float(workshop.latitude), float(workshop.longitude)
                )
            except Exception:
                continue
            if distance <= radius_km:
                matched.append((distance, workshop))

    matched.sort(key=lambda item: item[0])
    return [workshop for _distance, workshop in matched]


def _workshops_for_user(user) -> list:
    """Все мастерские, где пользователь владелец или нанятый мастер."""
    workshops = list(user.master_profiles.all())
    workshops.extend(Master.objects.filter(employees__employee=user).distinct())
    seen = set()
    unique = []
    for workshop in workshops:
        if workshop.id in seen:
            continue
        seen.add(workshop.id)
        unique.append(workshop)
    return unique


def _resolve_accept_workshop(user, order):
    """
    Заказ всегда пишется на мастерскую.
    Принять может владелец или нанятый мастер этой мастерской.
    """
    if order.master_id:
        if _user_is_workshop_staff(user, order.master):
            return order.master
        return None

    offered = order.masters.filter(id=user.id).exists()
    matching = _matching_sos_workshops(order)
    mine = [workshop for workshop in matching if _user_is_workshop_staff(user, workshop)]
    all_mine = _workshops_for_user(user)

    if offered:
        # В очереди предложения — берём подходящую мастерскую, иначе любую свою.
        if mine:
            return mine[0]
        return all_mine[0] if all_mine else None

    # SOS из «available»: рядом подходящая мастерская, даже если broadcast ещё не добавил в masters.
    if order.order_type == OrderType.SOS and mine:
        return mine[0]
    return None


def _user_operates_order(user, order) -> bool:
    """Дальше ведёт тот, кто принял, либо владелец мастерской, на которую записан заказ."""
    if not order.master_id:
        return False
    if order.master.user_id == user.id:
        return True
    return order.masters.filter(id=user.id).exists()


class OrderPagination(PageNumberPagination):
    """Пагинация для заказов"""
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100


class ScheduledOrderCreateView(APIView):
    """Создание запланированного заказа (Order by Date)"""
    permission_classes = [IsAuthenticated]
    
    @extend_schema(
        summary="Driver: создать запланированный заказ (Scheduled)",
        description="""
# 📅 Запланированный заказ (Order by Date)

Этот endpoint используется для создания **запланированного заказа**, когда клиент:
- Заранее выбирает мастера/мастерскую
- Выбирает конкретную дату визита
- Выбирает временной слот (например: 10:00-11:00)
- Указывает услуги, которые нужны

## 🎯 Когда использовать этот endpoint?

✅ Клиент планирует **плановое ТО** (замена масла, шиномонтаж, диагностика)
✅ Клиент хочет **записаться на конкретное время**
✅ Клиент **выбрал мастерскую** из списка

❌ НЕ используйте для **экстренных случаев** (используйте `/api/order/sos/`)

## 📋 Обязательные поля:

### Основные:
- **order_type**: всегда "scheduled"
- **text**: описание услуги (например: "Замена масла и фильтров")
- **car_list**: список ID машин клиента [1, 2]
- **category_list**: список ID категорий услуг [1, 2]

### Выбор мастера:
- **master_id**: ID выбранной мастерской/мастера

### Дата и время:
- **scheduled_date**: дата визита (формат: YYYY-MM-DD, например: 2026-01-30)
- **scheduled_time_start**: время начала (формат: HH:MM, например: 14:00)
- **scheduled_time_end**: время окончания (формат: HH:MM, например: 15:00)

### Местоположение:
- **location**: адрес мастерской (строка)
- **latitude**: широта мастерской (от -90 до 90)
- **longitude**: долгота мастерской (от -180 до 180)

## ⚠️ Важные проверки:

1. **Дата не может быть в прошлом** - система проверит, что дата визита >= сегодня
2. **Время начала < времени окончания** - система проверит логику времени
3. **Расстояние до мастера <= 50 км** - система проверит, что клиент не слишком далеко от мастера
4. **Временной слот должен быть свободен** - мастер не должен быть занят в это время

## 📝 Примеры использования:

### Пример 1: Замена масла
```json
{
  "order_type": "scheduled",
  "master_id": 5,
  "scheduled_date": "2026-01-30",
  "scheduled_time_start": "14:00",
  "scheduled_time_end": "15:00",
  "text": "Замена масла и масляного фильтра",
  "location": "СТО 'Автосервис', ул. Навои, д. 15",
  "latitude": 41.3111,
  "longitude": 69.2797,
  "car_list": [2],
  "category_list": [1]
}
```

### Пример 2: Шиномонтаж
```json
{
  "order_type": "scheduled",
  "master_id": 8,
  "scheduled_date": "2026-02-01",
  "scheduled_time_start": "10:00",
  "scheduled_time_end": "11:00",
  "text": "Замена резины на летнюю",
  "location": "Шиномонтаж 'Колесо', пр. Амира Темура, 45",
  "latitude": 41.3150,
  "longitude": 69.2800,
  "car_list": [3],
  "category_list": [2, 5]
}
```

## 🎯 Workflow:

1. Клиент выбирает мастера в приложении
2. Клиент выбирает дату (календарь)
3. Клиент выбирает свободный временной слот
4. Клиент заполняет описание и отправляет заказ
5. ✅ Мастер получает уведомление о новом заказе
6. Мастер подтверждает или отклоняет заказ
        """,
        tags=['Orders (Driver) · SOS & scheduled'],
        request={
            'application/json': {
                'type': 'object',
                'required': ['order_type', 'master_id', 'scheduled_date', 'scheduled_time_start', 'scheduled_time_end', 'text', 'location', 'latitude', 'longitude', 'car_list', 'category_list'],
                'properties': {
                    'order_type': {'type': 'string', 'enum': ['scheduled'], 'description': 'Тип заказа (всегда "scheduled")', 'example': 'scheduled'},
                    'master_id': {'type': 'integer', 'description': 'ID мастера/мастерской (обязательно)', 'example': 5},
                    'scheduled_date': {'type': 'string', 'format': 'date', 'description': 'Дата визита (YYYY-MM-DD)', 'example': '2026-01-30'},
                    'scheduled_time_start': {'type': 'string', 'format': 'time', 'description': 'Время начала (HH:MM)', 'example': '14:00'},
                    'scheduled_time_end': {'type': 'string', 'format': 'time', 'description': 'Время окончания (HH:MM)', 'example': '15:00'},
                    'text': {'type': 'string', 'description': 'Описание услуги', 'example': 'Замена масла и масляного фильтра'},
                    'location': {'type': 'string', 'description': 'Адрес мастерской', 'example': 'СТО Автосервис, ул. Навои, д. 15'},
                    'latitude': {'type': 'number', 'description': 'Широта мастерской', 'example': 41.3111},
                    'longitude': {'type': 'number', 'description': 'Долгота мастерской', 'example': 69.2797},
                    'car_list': {'type': 'array', 'items': {'type': 'integer'}, 'description': 'Список ID машин', 'example': [2]},
                    'category_list': {'type': 'array', 'items': {'type': 'integer'}, 'description': 'Список ID категорий услуг', 'example': [1]}
                }
            }
        },
        responses={
            201: {
                'description': 'Заказ успешно создан',
                'content': {
                    'application/json': {
                        'example': {
                            'message': 'Ваш заказ успешно создан и отправлен мастеру',
                            'order': {
                                'id': 123,
                                'order_type': 'scheduled',
                                'status': 'pending',
                                'scheduled_date': '2026-01-30',
                                'scheduled_time_start': '14:00',
                                'scheduled_time_end': '15:00',
                                'master': {'id': 5, 'name': 'СТО Автосервис'},
                                'text': 'Замена масла и масляного фильтра'
                            }
                        }
                    }
                }
            },
            400: {
                'description': 'Ошибка валидации',
                'content': {
                    'application/json': {
                        'examples': {
                            'missing_master': {
                                'summary': 'Не указан мастер',
                                'value': {'master_id': ['Для запланированного заказа необходимо указать мастера']}
                            },
                            'missing_date': {
                                'summary': 'Не указана дата',
                                'value': {'scheduled_date': ['Для запланированного заказа необходимо указать дату визита']}
                            },
                            'past_date': {
                                'summary': 'Дата в прошлом',
                                'value': {'scheduled_date': ['Дата визита не может быть в прошлом']}
                            },
                            'distance_error': {
                                'summary': 'Мастер слишком далеко',
                                'value': {'master_id': ['Выбранный мастер находится слишком далеко (150.5 км). Максимальное расстояние: 50 км.']}
                            }
                        }
                    }
                }
            },
            401: {'description': 'Не авторизован'}
        }
    )
    def post(self, request):
        """Создать запланированный заказ"""
        # Принудительно устанавливаем order_type
        data = request.data.copy()
        data['order_type'] = OrderType.SCHEDULED
        
        serializer = OrderCreateSerializer(data=data)
        if serializer.is_valid():
            order = serializer.save(user=request.user)
            # offer deadline
            try:
                minutes = int(getattr(dj_settings, 'MASTER_OFFER_RESPONSE_MINUTES', 15))
                deadline = timezone.now() + timezone.timedelta(minutes=minutes)
                order.master_response_deadline = deadline
                order.save(update_fields=['master_response_deadline', 'updated_at'])
                schedule_offer_deadline_tasks(order_id=order.id, deadline=deadline)
            except Exception:
                pass
            # Владелец и нанятые мастера выбранной мастерской.
            if order.master_id:
                workshop = Master.objects.select_related('user').prefetch_related('employees__employee').get(id=order.master_id)
                _offer_order_to_users(
                    order,
                    _staff_users([workshop]),
                    title='Новый заказ',
                    body=f'Заказ №{order.id}: требуется ваш ответ. Примите или отклоните в течение ограниченного времени.',
                    push_type='order_created',
                )
            order_serializer = OrderSerializer(order, context={'request': request})
            return Response({
                'message': 'Ваш заказ успешно создан и отправлен мастеру',
                'order': order_serializer.data
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class SOSOrderCreateView(APIView):
    """Создание SOS заказа (экстренная помощь)"""
    permission_classes = [IsAuthenticated]
    
    @extend_schema(
        summary="Driver: создать SOS заказ (экстренная помощь)",
        description="""
# 🚨 SOS заказ (Экстренная помощь)

Этот endpoint используется для создания **экстренного заказа**, когда клиент:
- Находится в **аварийной ситуации** (машина сломалась, колесо пробито и т.д.)
- Нужна **немедленная помощь**
- Отправляет свою **текущую GPS-локацию**
- Система автоматически находит **ближайших свободных мастеров** в радиусе

## 🎯 Когда использовать этот endpoint?

✅ Машина **сломалась на дороге**
✅ **Пробито колесо** посреди трассы
✅ **Не заводится двигатель** на парковке
✅ Любая **экстренная ситуация**, требующая немедленной помощи

❌ НЕ используйте для **плановых работ** (используйте `/api/order/scheduled/`)

## 📋 Обязательные поля:

### Основные:
- **order_type**: всегда "sos"
- **text**: описание проблемы (например: "Пробито колесо, не могу ехать дальше")
- **priority**: приоритет заказа - "low" (низкий) или "high" (высокий)
- **car_list**: список ID машин клиента [1, 2]
- **category_list**: список ID категорий проблем [1, 2]

### Текущее местоположение (GPS):
- **location**: описание текущего места (например: "Трасса М39, около заправки Shell")
- **latitude**: текущая широта клиента (от -90 до 90)
- **longitude**: текущая долгота клиента (от -180 до 180)

## ⚠️ Важные проверки:

1. **Приоритет устанавливается клиентом** - клиент выбирает "Низкий" или "Высокий" приоритет
2. **Мастер выбирается системой** — сервер рассылает заказ ближайшим подходящим мастерам (по радиусу и категориям/услугам)
3. **Расстояние до мастера <= 50 км** - система проверит, что мастер находится в пределах радиуса от клиента
4. **Уведомление мастерам** - всем подходящим мастерам отправляется push/WS offer

## 📝 Примеры использования:

### Пример 1: Пробито колесо на трассе (высокий приоритет)
```json
{
  "order_type": "sos",
  "priority": "high",
  "text": "Пробито переднее правое колесо на трассе. Нужна срочная замена.",
  "location": "Трасса M39, км 45, около заправки Shell",
  "latitude": 41.2548,
  "longitude": 69.2107,
  "car_list": [2],
  "category_list": [1]
}
```

### Пример 2: Не заводится машина (низкий приоритет)
```json
{
  "order_type": "sos",
  "priority": "low",
  "text": "Машина не заводится, аккумулятор сел. Нужна помощь с прикуриванием.",
  "location": "Торговый центр Mega Planet, подземная парковка -1 этаж",
  "latitude": 41.3250,
  "longitude": 69.2890,
  "car_list": [3],
  "category_list": [4]
}
```


## 🎯 Workflow:

1. Клиент нажимает кнопку "SOS" в приложении
2. Приложение автоматически получает GPS-координаты
3. Клиент описывает проблему и выбирает приоритет
4. ✅ Система рассылает SOS ближайшим подходящим мастерам
5. Первый мастер, который примет заказ, становится исполнителем
6. Клиент видит информацию о мастере и может с ним связаться
        """,
        tags=['Orders (Driver) · SOS & scheduled'],
        request={
            'application/json': {
                'type': 'object',
                'required': ['order_type', 'priority', 'text', 'location', 'latitude', 'longitude', 'car_list', 'category_list'],
                'properties': {
                    'order_type': {'type': 'string', 'enum': ['sos'], 'description': 'Тип заказа (всегда "sos")', 'example': 'sos'},
                    'priority': {'type': 'string', 'enum': ['low', 'high'], 'description': 'Приоритет заказа: low (низкий) или high (высокий)', 'example': 'high'},
                    'text': {'type': 'string', 'description': 'Описание проблемы', 'example': 'Пробито переднее правое колесо на трассе'},
                    'location': {'type': 'string', 'description': 'Описание текущего места', 'example': 'Трасса M39, км 45, около заправки Shell'},
                    'latitude': {'type': 'number', 'description': 'Текущая широта (GPS)', 'example': 41.2548},
                    'longitude': {'type': 'number', 'description': 'Текущая долгота (GPS)', 'example': 69.2107},
                    'car_list': {'type': 'array', 'items': {'type': 'integer'}, 'description': 'Список ID машин', 'example': [2]},
                    'category_list': {'type': 'array', 'items': {'type': 'integer'}, 'description': 'Список ID категорий проблем', 'example': [1]}
                }
            }
        },
        responses={
            201: {
                'description': 'SOS заказ успешно создан',
                'content': {
                    'application/json': {
                        'example': {
                            'message': 'Ваш экстренный заказ отправлен мастеру!',
                            'order': {
                                'id': 456,
                                'order_type': 'sos',
                                'status': 'pending',
                                'priority': 'high',
                                'master': {'id': 5, 'name': 'СТО Автосервис'},
                                'location': 'Трасса M39, км 45',
                                'latitude': 41.2548,
                                'longitude': 69.2107,
                                'text': 'Пробито переднее правое колесо'
                            }
                        }
                    }
                }
            },
            400: {
                'description': 'Ошибка валидации',
                'content': {
                    'application/json': {
                        'examples': {
                            'missing_master': {
                                'summary': 'Не указан мастер',
                                'value': {'master_id': ['Для SOS заказа необходимо указать мастера']}
                            },
                            'missing_location': {
                                'summary': 'Не указано местоположение',
                                'value': {'latitude': ['Это поле обязательно'], 'longitude': ['Это поле обязательно']}
                            },
                            'distance_error': {
                                'summary': 'Мастер слишком далеко',
                                'value': {'master_id': ['Выбранный мастер находится слишком далеко (150.5 км). Максимальное расстояние: 50 км.']}
                            }
                        }
                    }
                }
            },
            401: {'description': 'Не авторизован'}
        }
    )
    def post(self, request):
        """Создать SOS заказ"""
        # Принудительно устанавливаем order_type
        data = request.data.copy()
        data['order_type'] = OrderType.SOS
        # SOS broadcast: client must NOT pick master_id.
        # Even if provided, ignore to ensure nearest-eligible broadcast logic.
        data.pop('master_id', None)
        
        serializer = OrderCreateSerializer(data=data)
        if serializer.is_valid():
            order = serializer.save(user=request.user)
            print(f"[SOS][CREATE] order_id={order.id} driver_user_id={request.user.id} lat={order.latitude} lon={order.longitude}")
            # Deadline for SOS broadcast offers (default 15 minutes)
            try:
                minutes = int(getattr(dj_settings, 'MASTER_OFFER_RESPONSE_MINUTES', 15))
                deadline = timezone.now() + timezone.timedelta(minutes=minutes)
                order.master_response_deadline = deadline
                order.save(update_fields=['master_response_deadline', 'updated_at'])
                schedule_offer_deadline_tasks(order_id=order.id, deadline=deadline)
            except Exception:
                deadline = None
            print(f"[SOS][DEADLINE] order_id={order.id} deadline={order.master_response_deadline}")

            # Broadcast to the workshop owner and hired masters within radius.
            radius_km = float(getattr(dj_settings, 'SOS_BROADCAST_RADIUS_KM', 50))
            print(f"[SOS][BROADCAST] order_id={order.id} radius_km={radius_km} direct_master=no")

            order_category_ids = list(order.category.values_list("id", flat=True))
            print(f"[SOS][CATEGORIES] order_id={order.id} category_ids={order_category_ids}")

            matched = _matching_sos_workshops(order)
            if order.latitude is None or order.longitude is None:
                print(f"[SOS][CREATE_ERR] order_id={order.id} missing lat/lon -> cannot broadcast")
            else:
                selected_users = _staff_users(matched)
                print(f"[SOS][ELIGIBLE] order_id={order.id} workshop_ids={[m.id for m in matched]} master_user_ids={[u.id for u in selected_users]}")
                _offer_order_to_users(
                    order,
                    selected_users,
                    title="Срочный заказ (SOS)",
                    body=f"Новый SOS заказ №{order.id}. Откройте приложение, чтобы принять или отклонить.",
                    push_type="sos_offer",
                )

            order_serializer = OrderSerializer(order, context={'request': request})
            return Response({
                'message': 'Ваш экстренный заказ успешно создан и отправлен мастерам поблизости',
                'order': order_serializer.data
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AvailableTimeSlotsView(APIView):
    """Получение доступных временных слотов для мастера на конкретную дату"""
    permission_classes = [IsAuthenticated]
    
    @extend_schema(
        summary="Получить доступные временные слоты для записи",
        description="""
# 🕐 Доступные временные слоты

Этот endpoint возвращает список временных слотов (каждые 2 часа) для записи к мастеру на конкретную дату.

## 🎯 Когда использовать?

✅ Клиент выбирает **дату визита** в календаре
✅ Нужно показать **доступные** и **занятые** временные слоты
✅ Клиент записывается на **конкретное время** (например: 11:00-13:00)

## 📋 Обязательные параметры:

- **master_id** (query) - ID мастера/мастерской
- **date** (query) - Дата в формате YYYY-MM-DD (например: 2026-01-30)

## 📊 Формат ответа:

Каждый временной слот - это отдельный объект со следующими полями:
- **start** - время начала слота (HH:MM)
- **end** - время окончания слота (HH:MM)
- **available** - доступен ли слот (true/false)
- **order_id** - ID заказа (если слот занят)

## ⏰ Логика работы:

1. Берется **рабочее время мастера** (например: 09:00-18:00)
2. Делится на слоты **по 2 часа**: 09:00-11:00, 11:00-13:00, 13:00-15:00, 15:00-17:00, 17:00-19:00
3. Проверяются **существующие заказы** на эту дату
4. Возвращается список слотов с пометкой **available/unavailable**

## 📝 Пример ответа:

```json
{
  "date": "2026-01-30",
  "master_id": 5,
  "master_name": "СТО Автосервис",
  "working_hours": "09:00-18:00",
  "slots": [
    {
      "start": "09:00",
      "end": "11:00",
      "available": true
    },
    {
      "start": "11:00",
      "end": "13:00",
      "available": false,
      "order_id": 123
    },
    {
      "start": "13:00",
      "end": "15:00",
      "available": true
    },
    {
      "start": "15:00",
      "end": "17:00",
      "available": true
    },
    {
      "start": "17:00",
      "end": "19:00",
      "available": false,
      "order_id": 456
    }
  ]
}
```
        """,
        tags=['Orders (Driver) · Time slots'],
        parameters=[
            OpenApiParameter(
                name='master_id',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='ID мастера (обязательно). Пример: 5',
                required=True
            ),
            OpenApiParameter(
                name='date',
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description='Дата для проверки слотов (формат: YYYY-MM-DD). Пример: 2026-01-30',
                required=True
            ),
        ],
        responses={
            200: {
                'description': 'Список доступных временных слотов',
                'content': {
                    'application/json': {
                        'example': {
                            'date': '2026-01-30',
                            'master_id': 5,
                            'master_name': 'СТО Автосервис',
                            'working_hours': '09:00-18:00',
                            'slots': [
                                {
                                    'start': '09:00',
                                    'end': '11:00',
                                    'available': True
                                },
                                {
                                    'start': '11:00',
                                    'end': '13:00',
                                    'available': False,
                                    'order_id': 123
                                },
                                {
                                    'start': '13:00',
                                    'end': '15:00',
                                    'available': True
                                }
                            ]
                        }
                    }
                }
            },
            400: {
                'description': 'Ошибка валидации',
                'content': {
                    'application/json': {
                        'examples': {
                            'missing_params': {
                                'summary': 'Отсутствуют параметры',
                                'value': {'error': 'master_id и date обязательны'}
                            },
                            'invalid_date': {
                                'summary': 'Неверный формат даты',
                                'value': {'error': 'Неверный формат даты. Используйте YYYY-MM-DD'}
                            }
                        }
                    }
                }
            },
            404: {
                'description': 'Мастер не найден',
                'content': {
                    'application/json': {
                        'example': {'error': 'Мастер не найден'}
                    }
                }
            }
        }
    )
    def get(self, request):
        """Получить доступные временные слоты"""
        from datetime import datetime, timedelta, time
        
        # Получаем параметры
        master_id = request.query_params.get('master_id')
        date_str = request.query_params.get('date')
        
        # Валидация параметров
        if not master_id or not date_str:
            return Response(
                {'error': 'master_id и date обязательны'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Валидация даты
        try:
            check_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return Response(
                {'error': 'Неверный формат даты. Используйте YYYY-MM-DD (например: 2026-01-30)'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Получаем мастера
        try:
            master = Master.objects.get(id=master_id)
        except Master.DoesNotExist:
            return Response(
                {'error': 'Мастер не найден'},
                status=status.HTTP_404_NOT_FOUND
            )

        ok, err_msg = assert_booking_date_allowed_for_master(
            master_user_id=master.user_id,
            booking_date=check_date,
        )
        if not ok:
            return Response({'error': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        from .slot_utils import build_slots_for_master_on_date

        working_time = master.working_time or '09:00-18:00'
        slots = build_slots_for_master_on_date(master, check_date)
        return Response({
            'date': date_str,
            'master_id': master.id,
            'master_name': master.name or master.user.get_full_name(),
            'working_hours': working_time,
            'slots': slots,
        })


class IncomingOrdersSyncView(APIView):
    """
    Master app sync endpoint for "incoming / not finished" orders.
    This is a fallback for WS/push delivery issues.
    """

    permission_classes = [IsAuthenticated, IsMaster]

    def get(self, request):
        user = request.user
        active_statuses = [
            OrderStatus.PENDING,
            OrderStatus.ACCEPTED,
            OrderStatus.ON_THE_WAY,
            OrderStatus.ARRIVED,
            OrderStatus.IN_PROGRESS,
        ]
        qs = (
            Order.objects.filter(status__in=active_statuses)
            .filter(Q(masters=user) | Q(master__user=user))
            .distinct()
            .order_by("-created_at")
        )
        serializer = OrderSerializer(qs, many=True, context={"request": request})
        return Response({"results": serializer.data})


class OrderListCreateView(APIView):
    """Список заказов"""
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['status', 'priority', 'master']
    search_fields = ['text', 'location', 'user__first_name', 'user__last_name', 'user__email']
    ordering_fields = ['created_at', 'updated_at', 'status', 'priority']
    ordering = ['-created_at']

    def get_queryset(self):
        user = self.request.user
        
        # Мастерская владельца и мастерские, где пользователь нанят.
        workshop_ids = set(user.master_profiles.values_list('id', flat=True))
        workshop_ids.update(user.master_employments.values_list('master_id', flat=True))
        if workshop_ids:
            return Order.objects.filter(master_id__in=workshop_ids)
        
        # Если обычный пользователь, показываем только его заказы
        return Order.objects.filter(user=user)

    @extend_schema(
        summary="Получить список заказов",
        description="Возвращает список заказов с возможностью фильтрации, поиска и сортировки",
        tags=['Orders (Driver) · CRUD & list'],
        parameters=[
            {'name': 'status', 'in': 'query', 'description': 'Фильтр по статусу заказа', 'type': 'string', 'enum': [choice[0] for choice in OrderStatus.choices]},
            {'name': 'priority', 'in': 'query', 'description': 'Фильтр по приоритету заказа', 'type': 'string', 'enum': ['low', 'high']},
            {'name': 'master', 'in': 'query', 'description': 'Фильтр по мастеру (ID мастера)', 'type': 'integer'},
            {'name': 'search', 'in': 'query', 'description': 'Поиск по тексту заказа, местоположению или имени пользователя', 'type': 'string'},
            {'name': 'ordering', 'in': 'query', 'description': 'Сортировка по полю (created_at, updated_at, status, priority)', 'type': 'string', 'enum': ['created_at', '-created_at', 'updated_at', '-updated_at', 'status', '-status', 'priority', '-priority']},
        ],
        responses={
            200: OrderSerializer(many=True),
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def get(self, request):
        """Получить список заказов"""
        queryset = self.get_queryset()
        
        # Применяем фильтры
        queryset = self.apply_filters(queryset, request)
        
        serializer = OrderSerializer(queryset, many=True, context={'request': request})
        return Response(serializer.data)

    def apply_filters(self, queryset, request):
        """Применить фильтры к queryset"""
        # Фильтрация по статусу
        if 'status' in request.query_params:
            queryset = queryset.filter(status=request.query_params['status'])
        
        # Фильтрация по приоритету
        if 'priority' in request.query_params:
            queryset = queryset.filter(priority=request.query_params['priority'])
        
        # Фильтрация по мастеру
        if 'master' in request.query_params:
            queryset = queryset.filter(master=request.query_params['master'])
        
        # Поиск
        if 'search' in request.query_params:
            search_term = request.query_params['search']
            queryset = queryset.filter(
                Q(text__icontains=search_term) |
                Q(location__icontains=search_term) |
                Q(user__first_name__icontains=search_term) |
                Q(user__last_name__icontains=search_term) |
                Q(user__email__icontains=search_term)
            )
        
        # Сортировка
        ordering = request.query_params.get('ordering', '-created_at')
        if ordering in self.ordering_fields:
            queryset = queryset.order_by(ordering)
        else:
            queryset = queryset.order_by(*self.ordering)
        
        return queryset


class OrderDetailView(APIView):
    """Детали заказа, обновление и удаление"""
    permission_classes = [IsAuthenticated, IsOrderOwnerOrMaster]

    def get_object(self, order_id):
        """Получить объект заказа"""
        try:
            order = Order.objects.get(id=order_id)
            # Проверяем права доступа
            self.check_object_permissions(self.request, order)
            return order
        except Order.DoesNotExist:
            return None

    @extend_schema(
        summary="Получить детали заказа",
        description="Возвращает детальную информацию о конкретном заказе",
        tags=['Orders (Driver) · CRUD & list'],
        parameters=[
            {'name': 'id', 'in': 'path', 'description': 'ID заказа', 'type': 'integer', 'required': True},
        ],
        responses={
            200: OrderSerializer,
            404: {'type': 'object', 'properties': {'error': {'type': 'string'}}},
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            403: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def get(self, request, id):
        """Получить детали заказа"""
        order = self.get_object(id)
        if not order:
            return Response(
                {'error': 'Заказ не найден'}, 
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = OrderSerializer(order, context={'request': request})
        return Response(serializer.data)

    @extend_schema(
        summary="Полное обновление заказа",
        description="Полностью обновляет все поля заказа. "
                  "Поля: text - описание заказа, location - адрес или описание места, "
                  "priority - приоритет заказа (low - низкий, high - высокий), "
                  "status - статус заказа (pending - ожидает, in_progress - в работе, completed - завершен, cancelled - отменен, rejected - отклонен), "
                  "latitude - широта местоположения (от -90 до 90), "
                  "longitude - долгота местоположения (от -180 до 180), "
                  "master - ID мастера.",
        tags=['Orders (Driver) · CRUD & list'],
        parameters=[
            {'name': 'id', 'in': 'path', 'description': 'ID заказа', 'type': 'integer', 'required': True},
        ],
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'text': {'type': 'string', 'description': 'Описание заказа', 'example': 'Нужна помощь с заменой колеса'},
                    'status': {'type': 'string', 'enum': ['pending', 'in_progress', 'completed', 'cancelled', 'rejected'], 'description': 'Статус заказа', 'example': 'in_progress'},
                    'priority': {'type': 'string', 'enum': ['low', 'high'], 'description': 'Приоритет заказа', 'example': 'high'},
                    'location': {'type': 'string', 'description': 'Адрес или описание места', 'example': 'ул. Навои, д. 15, Ташкент'},
                    'latitude': {'type': 'number', 'description': 'Широта местоположения (от -90 до 90)', 'example': 41.3111},
                    'longitude': {'type': 'number', 'description': 'Долгота местоположения (от -180 до 180)', 'example': 69.2797},
                    'master': {'type': 'integer', 'description': 'ID мастера', 'example': 1}
                }
            }
        },
        responses={
            200: OrderSerializer,
            400: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            404: {'type': 'object', 'properties': {'error': {'type': 'string'}}},
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            403: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def put(self, request, id):
        """Полное обновление заказа"""
        order = self.get_object(id)
        if not order:
            return Response(
                {'error': 'Заказ не найден'}, 
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = OrderUpdateSerializer(order, data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="Частичное обновление заказа",
        description="Частично обновляет поля заказа. Можно указать только те поля, которые нужно обновить. "
                  "Поля: text - описание заказа, location - адрес или описание места, "
                  "priority - приоритет заказа (low - низкий, high - высокий), "
                  "status - статус заказа (pending - ожидает, in_progress - в работе, completed - завершен, cancelled - отменен, rejected - отклонен), "
                  "latitude - широта местоположения (от -90 до 90), "
                  "longitude - долгота местоположения (от -180 до 180), "
                  "master - ID мастера.",
        tags=['Orders (Driver) · CRUD & list'],
        parameters=[
            {'name': 'id', 'in': 'path', 'description': 'ID заказа', 'type': 'integer', 'required': True},
        ],
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'text': {'type': 'string', 'description': 'Описание заказа', 'example': 'Нужна помощь с заменой колеса'},
                    'status': {'type': 'string', 'enum': ['pending', 'in_progress', 'completed', 'cancelled', 'rejected'], 'description': 'Статус заказа', 'example': 'in_progress'},
                    'priority': {'type': 'string', 'enum': ['low', 'high'], 'description': 'Приоритет заказа', 'example': 'high'},
                    'location': {'type': 'string', 'description': 'Адрес или описание места', 'example': 'ул. Навои, д. 15, Ташкент'},
                    'latitude': {'type': 'number', 'description': 'Широта местоположения (от -90 до 90)', 'example': 41.3111},
                    'longitude': {'type': 'number', 'description': 'Долгота местоположения (от -180 до 180)', 'example': 69.2797},
                    'master': {'type': 'integer', 'description': 'ID мастера', 'example': 1}
                }
            }
        },
        responses={
            200: OrderSerializer,
            400: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            404: {'type': 'object', 'properties': {'error': {'type': 'string'}}},
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            403: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def patch(self, request, id):
        """Частичное обновление заказа"""
        order = self.get_object(id)
        if not order:
            return Response(
                {'error': 'Заказ не найден'}, 
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = OrderUpdateSerializer(order, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="Удалить заказ",
        description="Удаляет заказ из системы",
        tags=['Orders (Driver) · CRUD & list'],
        parameters=[
            {'name': 'id', 'in': 'path', 'description': 'ID заказа', 'type': 'integer', 'required': True},
        ],
        responses={
            204: {'description': 'Заказ успешно удален'},
            404: {'type': 'object', 'properties': {'error': {'type': 'string'}}},
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            403: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def delete(self, request, id):
        """Удалить заказ"""
        order = self.get_object(id)
        if not order:
            return Response(
                {'error': 'Заказ не найден'}, 
                status=status.HTTP_404_NOT_FOUND
            )
        
        order.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class OrdersByUserView(APIView):
    """
    API для получения заказов текущего пользователя
    """
    permission_classes = [IsAuthenticated]
    pagination_class = OrderPagination
    
    @extend_schema(
        summary="Получить заказы текущего пользователя",
        description="""
## Описание
Возвращает все заказы текущего авторизованного пользователя (user берется из header/token).

## Фильтры (все необязательные)

### 1. Статус заказа (status)
- Значения: pending, in_progress, completed, cancelled, rejected
- Пример: `status=in_progress`

### 2. Приоритет (priority)
- Значения: low (низкий), high (высокий)
- Пример: `priority=high`

### 3. Тип проблемы (category)
- ID категории типа **by_order**
- Использует **smart filter** через service_type
- Пример: `category=1` (где 1 - это "Пробито колесо", service_type="Шиномонтаж")
- Найдёт все заказы с похожим service_type или именем категории

### 4. Район (location)
- Поиск по адресу заказа
- Пример: `location=Ташкент` или `location=Навои`
- Поиск нечувствителен к регистру

### 5. Тип ТС (car_category)
- ID категории машины типа **by_car**
- Прямой фильтр по ID
- Пример: `car_category=3` (где 3 - это "Легковой")

### 6. Тип заказа (order_type)
- Фильтр по типу заказа
- Значения: `scheduled` (запланированный) или `sos` (экстренный)
- Пример: `order_type=scheduled` - показывает только запланированные заказы
- Пример: `order_type=sos` - показывает только SOS заказы

### 7. Имя мастера (name)
- Поиск по имени мастера
- Пример: `name=Алексей`

## Pagination
- По умолчанию 10 заказов на страницу
- Можно изменить через `page_size` (макс. 100)

## Примеры запросов

**Базовый:**
```
GET /api/order/by-user/
```

**С фильтром по статусу:**
```
GET /api/order/by-user/?status=in_progress
```

**С фильтром по проблеме (smart filter):**
```
GET /api/order/by-user/?category=1
```

**С несколькими фильтрами:**
```
GET /api/order/by-user/?status=pending&priority=high&category=1&location=Ташкент
```

**Только запланированные заказы (Order by Date):**
```
GET /api/order/by-user/?order_type=scheduled
```

**Только SOS заказы (экстренные):**
```
GET /api/order/by-user/?order_type=sos
```

**Запланированные заказы со статусом pending:**
```
GET /api/order/by-user/?order_type=scheduled&status=pending
```
        """,
        tags=['Orders (Driver) · My orders'],
        parameters=[
            OpenApiParameter(name='status', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, description='Фильтр по статусу заказа', required=False, enum=[choice[0] for choice in OrderStatus.choices]),
            OpenApiParameter(name='priority', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, description='Фильтр по приоритету (low, high)', required=False, enum=['low', 'high']),
            OpenApiParameter(name='category', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY, description='Фильтр по типу проблемы. ID категории типа by_order. Использует smart filter через service_type.', required=False),
            OpenApiParameter(name='location', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, description='Фильтр по району (поиск по адресу заказа)', required=False),
            OpenApiParameter(name='car_category', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY, description='Фильтр по типу ТС (ID категории машины типа by_car)', required=False),
            OpenApiParameter(name='order_type', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, description='Фильтр по типу заказа (scheduled - запланированные, sos - экстренные)', required=False, enum=['scheduled', 'sos']),
            OpenApiParameter(name='name', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, description='Поиск по имени мастера', required=False),
            OpenApiParameter(name='page', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY, description='Номер страницы для пагинации', required=False),
            OpenApiParameter(name='page_size', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY, description='Количество заказов на странице (макс. 100)', required=False),
        ],
        responses={
            200: OrderSerializer(many=True),
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def get(self, request):
        """Получить заказы текущего пользователя"""
        orders = Order.objects.filter(user=request.user)
        
        # Фильтр по статусу
        status_filter = request.query_params.get('status')
        if status_filter:
            orders = orders.filter(status=status_filter)
        
        # Фильтр по приоритету
        priority_filter = request.query_params.get('priority')
        if priority_filter:
            orders = orders.filter(priority=priority_filter)
        
        # Фильтр по типу заказа (scheduled или sos)
        order_type_filter = request.query_params.get('order_type')
        if order_type_filter:
            if order_type_filter in ['scheduled', 'sos']:
                orders = orders.filter(order_type=order_type_filter)
        
        # Smart фильтр по категории проблемы (Тип проблемы)
        category_filter = request.query_params.get('category')
        if category_filter:
            try:
                from apps.categories.models import Category
                category_id = int(category_filter)
                category = Category.objects.get(id=category_id)
                
                orders = apply_order_category_filter(orders, category_id)
                    
            except Category.DoesNotExist:
                pass
            except (ValueError, TypeError):
                pass
        
        # Фильтр по району/местоположению (Районы)
        location_filter = request.query_params.get('location')
        if location_filter:
            orders = orders.filter(location__icontains=location_filter)
        
        # Фильтр по типу ТС (категория машины)
        car_category_filter = request.query_params.get('car_category')
        if car_category_filter:
            try:
                car_category_id = int(car_category_filter)
                orders = orders.filter(car__category__id=car_category_id)
            except (ValueError, TypeError):
                pass
        
        # Фильтр по имени мастера
        name = request.query_params.get('name')
        if name:
            orders = orders.filter(
                Q(master__user__first_name__icontains=name) |
                Q(master__user__last_name__icontains=name) |
                Q(master__user__get_full_name__icontains=name)
            )
        
        # Убираем дубликаты и сортируем
        orders = orders.distinct().order_by('-created_at')
        
        # Применяем пагинацию
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(orders, request)
        if page is not None:
            serializer = OrderSerializer(page, many=True, context={'request': request})
            return paginator.get_paginated_response(serializer.data)
        
        serializer = OrderSerializer(orders, many=True, context={'request': request})
        return Response(serializer.data)


class OrdersByMasterView(APIView):
    """
    API для получения заказов текущего мастера
    """
    permission_classes = [IsAuthenticated]
    pagination_class = OrderPagination
    
    @extend_schema(
        summary="Получить заказы текущего мастера",
        description="""
## Описание
Возвращает список заказов, назначенных текущему мастеру (master берется из header/token).

## Фильтры (все необязательные)

### 1. Статус заказа (status)
- Значения: pending, in_progress, completed, cancelled, rejected
- Пример: `status=in_progress`

### 2. Приоритет (priority)
- Значения: low (низкий), high (высокий)
- Пример: `priority=high`

### 3. Тип проблемы (category)
- ID категории типа **by_order**
- Использует **smart filter** через service_type
- Пример: `category=1` (где 1 - это "Пробито колесо", service_type="Шиномонтаж")
- Найдёт все заказы с похожим service_type или именем категории

### 4. Район (location)
- Поиск по адресу заказа
- Пример: `location=Ташкент` или `location=Навои`
- Поиск нечувствителен к регистру

### 5. Тип ТС (car_category)
- ID категории машины типа **by_car**
- Прямой фильтр по ID
- Пример: `car_category=3` (где 3 - это "Легковой")

### 6. Географическая область (4 точки)
- Фильтр по координатам (полигон)
- Требуется указать все 4 точки
- Пример: `point1_lat=41.3&point1_lon=69.2&point2_lat=...`

### 7. Новые заказы (is_new)
- Фильтр для отображения новых заказов
- Значение: `true` или `false`
- Показывает заказы где master=null И masters пустой
- Пример: `is_new=true`

### 8. В работе (is_work)
- Фильтр для заказов в работе
- Значение: `true` или `false`
- Показывает заказы текущего мастера со статусом IN_PROGRESS
- Пример: `is_work=true`

### 9. Архив (is_archive)
- Фильтр для завершенных заказов
- Значение: `true` или `false`
- Показывает заказы текущего мастера со статусом COMPLETED
- Пример: `is_archive=true`

### 10. Тип заказа (order_type)
- Фильтр по типу заказа
- Значения: `scheduled` (запланированный) или `sos` (экстренный)
- Пример: `order_type=scheduled` - показывает только запланированные заказы
- Пример: `order_type=sos` - показывает только SOS заказы

## Pagination
- По умолчанию 10 заказов на страницу
- Можно изменить через `page_size` (макс. 100)

## Примеры запросов

**Базовый:**
```
GET /api/order/by-master/
```

**Новые заказы:**
```
GET /api/order/by-master/?is_new=true
```

**Заказы в работе:**
```
GET /api/order/by-master/?is_work=true
```

**Завершенные заказы (архив):**
```
GET /api/order/by-master/?is_archive=true
```

**С фильтром по статусу:**
```
GET /api/order/by-master/?status=in_progress
```

**С фильтром по проблеме (smart filter):**
```
GET /api/order/by-master/?category=1
```

**С несколькими фильтрами:**
```
GET /api/order/by-master/?status=pending&priority=high&category=1&location=Ташкент
```

**Только запланированные заказы (Order by Date):**
```
GET /api/order/by-master/?order_type=scheduled
```

**Только SOS заказы (экстренные):**
```
GET /api/order/by-master/?order_type=sos
```

**Запланированные заказы со статусом pending:**
```
GET /api/order/by-master/?order_type=scheduled&status=pending
```
        """,
        tags=['Orders (Master) · My orders'],
        parameters=[
            OpenApiParameter(name='status', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, description='Фильтр по статусу заказа', required=False, enum=[choice[0] for choice in OrderStatus.choices]),
            OpenApiParameter(name='priority', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, description='Фильтр по приоритету (low, high)', required=False, enum=['low', 'high']),
            OpenApiParameter(name='category', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY, description='Фильтр по типу проблемы. ID категории типа by_order. Использует smart filter через service_type.', required=False),
            OpenApiParameter(name='location', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, description='Фильтр по району (поиск по адресу заказа)', required=False),
            OpenApiParameter(name='car_category', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY, description='Фильтр по типу ТС (ID категории машины типа by_car)', required=False),
            # Координаты полигона (4 точки)
            OpenApiParameter(name='point1_lat', type=OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY, description='Широта точки 1 (для географического фильтра)', required=False),
            OpenApiParameter(name='point1_lon', type=OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY, description='Долгота точки 1', required=False),
            OpenApiParameter(name='point2_lat', type=OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY, description='Широта точки 2', required=False),
            OpenApiParameter(name='point2_lon', type=OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY, description='Долгота точки 2', required=False),
            OpenApiParameter(name='point3_lat', type=OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY, description='Широта точки 3', required=False),
            OpenApiParameter(name='point3_lon', type=OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY, description='Долгота точки 3', required=False),
            OpenApiParameter(name='point4_lat', type=OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY, description='Широта точки 4', required=False),
            OpenApiParameter(name='point4_lon', type=OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY, description='Долгота точки 4', required=False),
            OpenApiParameter(name='is_new', type=OpenApiTypes.BOOL, location=OpenApiParameter.QUERY, description='Новые заказы (master=null и masters пустой)', required=False),
            OpenApiParameter(name='is_work', type=OpenApiTypes.BOOL, location=OpenApiParameter.QUERY, description='Заказы в работе (status=IN_PROGRESS)', required=False),
            OpenApiParameter(name='is_archive', type=OpenApiTypes.BOOL, location=OpenApiParameter.QUERY, description='Завершенные заказы (status=COMPLETED)', required=False),
            OpenApiParameter(name='order_type', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, description='Фильтр по типу заказа (scheduled - запланированные, sos - экстренные)', required=False, enum=['scheduled', 'sos']),
            OpenApiParameter(name='page', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY, description='Номер страницы для пагинации', required=False),
            OpenApiParameter(name='page_size', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY, description='Количество заказов на странице (макс. 100)', required=False),
        ],
        responses={
            200: OrderSerializer(many=True),
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            403: {'type': 'object', 'properties': {'error': {'type': 'string'}}},
        }
    )
    def get(self, request):
        """Получить заказы текущего мастера в области"""
        workshop_ids = set(request.user.master_profiles.values_list('id', flat=True))
        workshop_ids.update(request.user.master_employments.values_list('master_id', flat=True))
        if not workshop_ids:
            return Response(
                {'error': 'Пользователь не является мастером'},
                status=status.HTTP_403_FORBIDDEN
            )

        # История мастерской: заказ записан на мастерскую, не на личный профиль мастера.
        orders = Order.objects.filter(master_id__in=workshop_ids)
        
        # Фильтр is_new — предложения, ещё не принятые (пользователь в очереди masters).
        is_new = request.query_params.get('is_new', '').lower() == 'true'
        if is_new:
            orders = Order.objects.filter(
                master__isnull=True,
                status=OrderStatus.PENDING,
                masters=request.user,
            )
        
        # Фильтр is_work — активные после принятия (в пути / прибыл / в работе)
        is_work = request.query_params.get('is_work', '').lower() == 'true'
        if is_work:
            orders = Order.objects.filter(
                master_id__in=workshop_ids,
                status__in=[
                    OrderStatus.ACCEPTED,
                    OrderStatus.ON_THE_WAY,
                    OrderStatus.ARRIVED,
                    OrderStatus.IN_PROGRESS,
                ],
            ).filter(Q(masters=request.user) | Q(master__user=request.user))
        
        # Фильтр is_archive - завершенные заказы (COMPLETED)
        is_archive = request.query_params.get('is_archive', '').lower() == 'true'
        if is_archive:
            orders = Order.objects.filter(master_id__in=workshop_ids, status=OrderStatus.COMPLETED)
        
        # Фильтр по статусу
        status_filter = request.query_params.get('status')
        if status_filter:
            orders = orders.filter(status=status_filter)
        
        # Фильтр по приоритету
        priority_filter = request.query_params.get('priority')
        if priority_filter:
            orders = orders.filter(priority=priority_filter)
        
        # Фильтр по типу заказа (scheduled или sos)
        order_type_filter = request.query_params.get('order_type')
        if order_type_filter:
            if order_type_filter in ['scheduled', 'sos']:
                orders = orders.filter(order_type=order_type_filter)
        
        # Smart фильтр по категории проблемы (Тип проблемы)
        category_filter = request.query_params.get('category')
        if category_filter:
            try:
                from apps.categories.models import Category
                category_id = int(category_filter)
                category = Category.objects.get(id=category_id)
                
                orders = apply_order_category_filter(orders, category_id)
                    
            except Category.DoesNotExist:
                pass
            except (ValueError, TypeError):
                pass
        
        # Фильтр по району/местоположению (Районы)
        location_filter = request.query_params.get('location')
        if location_filter:
            orders = orders.filter(location__icontains=location_filter)
        
        # Фильтр по типу ТС (категория машины)
        car_category_filter = request.query_params.get('car_category')
        if car_category_filter:
            try:
                car_category_id = int(car_category_filter)
                orders = orders.filter(car__category__id=car_category_id)
            except (ValueError, TypeError):
                pass
        
        # Фильтр по локации: 4 точки полигона (bounding box)
        area_filter = _get_area_filter_for_orders(request)
        if area_filter:
            # Faqat koordinatalari bo'lgan orderlarni filter qilamiz
            orders = orders.filter(
                latitude__isnull=False,
                longitude__isnull=False,
                **area_filter
            )
        
        # Убираем дубликаты и сортируем
        orders = orders.distinct().order_by('-created_at')
        
        # Применяем пагинацию
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(orders, request)
        if page is not None:
            serializer = OrderSerializer(page, many=True, context={'request': request})
            return paginator.get_paginated_response(serializer.data)
        
        serializer = OrderSerializer(orders, many=True, context={'request': request})
        return Response(serializer.data)


class UpdateOrderStatusView(APIView):
    """
    API для обновления статуса заказа
    """
    permission_classes = [IsAuthenticated, IsOrderOwnerOrMaster]
    
    @extend_schema(
        summary="Master: изменить статус заказа",
        description="Обновляет статус заказа на новый. "
                  "Статусы: pending - ожидает, in_progress - в работе, completed - завершен, cancelled - отменен, rejected - отклонен. "
                  "Доступно только владельцу заказа или мастеру.",
        tags=['Orders (Master) · Workflow'],
        parameters=[
            {'name': 'order_id', 'in': 'path', 'description': 'ID заказа', 'type': 'integer', 'required': True},
        ],
        request={
            'application/json': {
                'type': 'object',
                'required': ['status'],
                'properties': {
                    'status': {
                        'type': 'string',
                        'enum': ['pending', 'in_progress', 'completed', 'cancelled', 'rejected'],
                        'description': 'Статус заказа: pending (Ожидает), in_progress (В работе), completed (Завершен), cancelled (Отменен), rejected (Отклонен)',
                        'example': 'in_progress'
                    }
                }
            }
        },
        responses={
            200: OrderSerializer,
            400: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            404: {'type': 'object', 'properties': {'error': {'type': 'string'}}},
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            403: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def post(self, request, order_id):
        """Обновить статус заказа"""
        try:
            order = Order.objects.get(id=order_id)
            new_status = request.data.get('status')
            
            if not new_status:
                return Response(
                    {'error': 'Статус обязателен'}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            if new_status not in [choice[0] for choice in OrderStatus.choices]:
                return Response(
                    {'error': 'Недопустимый статус'}, 
                    status=status.HTTP_400_BAD_REQUEST
                )

            if new_status == OrderStatus.COMPLETED:
                return Response(
                    {
                        'error': 'Завершение только через POST .../complete/ с PIN клиента и фото работы.',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if new_status in (
                OrderStatus.ACCEPTED,
                OrderStatus.ON_THE_WAY,
                OrderStatus.ARRIVED,
                OrderStatus.IN_PROGRESS,
            ):
                return Response(
                    {
                        'error': 'Эти статусы задаются через POST .../accept/ и POST .../workflow/.',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            order.status = new_status
            order.save()

            # push -> order owner
            _safe_push(
                order.user,
                title='Статус заказа изменён',
                body=f'Заказ №{order.id}: новый статус — {order.get_status_display()}.',
                data={'type': 'order_status', 'order_id': str(order.id), 'status': str(order.status)},
            )
            
            serializer = OrderSerializer(order, context={'request': request})
            return Response(serializer.data)
        
        except Order.DoesNotExist:
            return Response(
                {'error': 'Заказ не найден'}, 
                status=status.HTTP_404_NOT_FOUND
            )


class DeclineOrderView(APIView):
    """
    Master: decline (отклонить) заказ.
    """
    permission_classes = [IsAuthenticated, IsMaster]

    def post(self, request, order_id):
        try:
            order = Order.objects.get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if order.status != OrderStatus.PENDING:
            return Response({'error': 'Заказ уже недоступен для отклонения'}, status=status.HTTP_400_BAD_REQUEST)

        offered = order.masters.filter(id=request.user.id).exists()
        staff = bool(order.master_id and _user_is_workshop_staff(request.user, order.master))
        if not offered and not staff:
            return Response({'error': 'Заказ уже назначен другому мастеру'}, status=status.HTTP_400_BAD_REQUEST)

        # Один мастер отказался — остальные мастера этой мастерской ещё могут взять заказ.
        if offered:
            order.masters.remove(request.user)
        if order.masters.exists():
            return Response({'message': 'Вы отклонили заказ. Он остаётся другим мастерам мастерской.', 'order_id': order.id}, status=status.HTTP_200_OK)

        order.status = OrderStatus.REJECTED
        order.master_response_deadline = None
        order.save(update_fields=['status', 'master_response_deadline', 'updated_at'])

        _safe_push(
            order.user,
            title='Заказ отклонён',
            body=f'Заказ №{order.id}: мастера отклонили заявку. Вы можете выбрать другую мастерскую или создать новый заказ.',
            data={'type': 'order_declined', 'order_id': str(order.id)},
        )

        serializer = OrderSerializer(order, context={'request': request})
        return Response({'message': 'Заказ отклонен', 'order': serializer.data}, status=status.HTTP_200_OK)


class AcceptOrderView(APIView):
    """
    API для принятия заказа в работу
    """
    permission_classes = [IsAuthenticated, IsMaster]
    
    @extend_schema(
        summary="Master: принять заказ в работу",
        description="""
Принимает заказ в работу с проверкой минимального баланса **мастера** (1000 ₽) и списанием 200 ₽ за каждый заказ.

## Проверки баланса мастера:
1. **Минимальный баланс**: У мастера на балансе должно быть минимум 1000 ₽
2. **Списание за заказ**: С баланса мастера спишется 200 ₽ при принятии заказа

## Response при ошибке баланса:
```json
{
  "error": "Описание ошибки",
  "current_balance": 500.00,
  "required_balance": 1000
}
```

**Важно:** Проверяется баланс **мастера**, который принимает заказ, а не клиента!
        """,
        tags=['Orders (Master) · Workflow'],
        parameters=[
            {'name': 'order_id', 'in': 'path', 'description': 'ID заказа', 'type': 'integer', 'required': True},
        ],
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'message': {'type': 'string'},
                    'order': {'type': 'object'},
                    'balance_after': {'type': 'number'}
                }
            },
            400: {
                'type': 'object',
                'properties': {
                    'error': {'type': 'string'},
                    'current_balance': {'type': 'number'},
                    'required_balance': {'type': 'number'},
                    'required_amount': {'type': 'number'}
                }
            },
            404: {'type': 'object', 'properties': {'error': {'type': 'string'}}},
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
            403: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def post(self, request, order_id):
        """Принять заказ в работу"""
        try:
            order = Order.objects.get(id=order_id)

            # Order must still be pending to accept
            if order.status != OrderStatus.PENDING:
                return Response(
                    {
                        "error": "Заказ уже недоступен для принятия",
                        "status": str(order.status),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # If offer deadline passed — do not allow accept (safety; celery should reject too)
            if order.master_response_deadline and timezone.now() > order.master_response_deadline:
                return Response(
                    {"error": "Время предложения истекло"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            workshop = _resolve_accept_workshop(request.user, order)
            if workshop is None:
                if order.order_type == OrderType.SOS and not order.master_id:
                    return Response({'error': 'Вы не в очереди предложений по этому SOS заказу'}, status=status.HTTP_400_BAD_REQUEST)
                return Response(
                    {'error': 'Заказ уже назначен другому мастеру'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Проверяем, что заказ не истек
            if order.is_expired():
                order.mark_as_cancelled_if_expired()
                return Response(
                    {'error': 'Заказ истек и был отменен'}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Баланс мастерской (владельца). Нанятый мастер берёт заказ, платит магазин.
            payer = workshop.user
            user_balance = UserBalance.get_or_create_balance(payer)
            if not user_balance.has_minimum_balance(1000):
                return Response({
                    'error': 'На балансе мастерской должно быть минимум 1000 ₽, чтобы брать заказы в работу',
                    'current_balance': float(user_balance.amount),
                    'required_balance': 1000
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if not user_balance.can_afford_order(200):
                return Response({
                    'error': 'Недостаточно средств на балансе мастерской. Требуется 200 ₽',
                    'current_balance': float(user_balance.amount),
                    'required_amount': 200
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if user_balance.deduct_amount(200):
                # Заказ пишется на мастерскую. Принявший мастер остаётся в masters.
                order.master = workshop
                order.status = OrderStatus.ACCEPTED
                order.accepted_at = timezone.now()
                order.master_response_deadline = None
                # SOS: если у мастерской нет своей Robokassa — только наличные
                if not workshop.accepts_card_payment():
                    order.payment_method = OrderPaymentMethod.CASH
                    order.save(update_fields=[
                        'master', 'status', 'accepted_at', 'master_response_deadline',
                        'payment_method', 'updated_at',
                    ])
                else:
                    order.save(update_fields=['master', 'status', 'accepted_at', 'master_response_deadline', 'updated_at'])

                try:
                    other_ids = list(order.masters.exclude(id=request.user.id).values_list("id", flat=True))
                    order.masters.clear()
                    order.masters.add(request.user)

                    channel_layer = get_channel_layer()
                    evt = {"type": "sos_order_taken", "order_id": order.id, "master_user_id": request.user.id}
                    for uid in other_ids:
                        try:
                            async_to_sync(channel_layer.group_send)(f"sos_orders_{uid}", {"type": "sos_order_taken", **evt})
                        except Exception:
                            continue
                except Exception:
                    pass

                # Чат с принявшим мастером (владелец может не открывать приложение).
                try:
                    existing_room = ChatRoom.objects.filter(participants=request.user).filter(participants=order.user).first()
                    if existing_room:
                        room = existing_room
                    else:
                        room = ChatRoom.objects.create(initiator=request.user)
                        room.participants.add(request.user, order.user)
                    if hasattr(order, 'chat_room_id'):
                        order.chat_room = room
                        order.save(update_fields=['chat_room', 'updated_at'])
                except Exception:
                    room = None

                _safe_push(
                    order.user,
                    title='Заказ принят мастером',
                    body=f'Заказ №{order.id}: мастер принял заказ. Ожидайте выезд / статус в приложении.',
                    data={'type': 'order_accepted', 'order_id': str(order.id), 'room_id': str(room.id) if room else ''},
                )
                
                user_balance.refresh_from_db()
                
                serializer = OrderSerializer(order, context={'request': request})
                return Response({
                    'message': 'Заказ принят. 200 ₽ списаны с баланса мастерской. Дальше переводите статусы через /workflow/.',
                    'order': serializer.data,
                    'balance_after': float(user_balance.amount)
                })
            else:
                return Response({
                    'error': 'Ошибка при списании средств с баланса мастерской',
                    'current_balance': float(user_balance.amount)
                }, status=status.HTTP_400_BAD_REQUEST)
        
        except Order.DoesNotExist:
            return Response(
                {'error': 'Заказ не найден'}, 
                status=status.HTTP_404_NOT_FOUND
            )


class CompleteOrderView(APIView):
    """
    API для завершения заказа (отметка как выполненного)
    """
    permission_classes = [IsAuthenticated, IsMaster]

    @extend_schema(
        summary="Master: завершить заказ (Completed)",
        description="""
## Описание
Завершает заказ (**COMPLETED**). Сумма берётся из услуг заказа (`OrderService` / цены услуг мастера), без тела запроса.
Создаётся оплата СБП как у **POST /api/auth/balance/sbp-qr/** (тот же `intent_id`, QR, `pay_url`) для **клиента** (водителя).

## Условия
- Заказ в статусе **in_progress** (цепочка `POST .../workflow/`).
- Тело JSON: **`completion_pin`** — PIN, который клиент видит в заказе после перехода в «в работе».
- Загружено минимум одно фото: **`POST .../work-completion-images/`** (multipart `images`).
- В заказе должны быть добавлены услуги (`add-services/`), сумма после скидки > 0.
- В `.env` должен быть `SBP_QR_PAY_URL`.
- Только назначенный мастер заказа.

## Статусы оплаты заказа (`order.payment`)
- `none` → после `complete`: `pending`, пока клиент не оплатит
- `paid` — после webhook **POST /api/auth/balance/sbp-webhook/** по этому `intent_id`

## Пример запроса:
```json
POST /api/order/5/complete/
{"completion_pin": "4821"}
```
        """,
        tags=['Orders (Master) · Workflow'],
        parameters=[
            {'name': 'order_id', 'in': 'path', 'description': 'ID заказа', 'type': 'integer', 'required': True},
        ],
        request={
            'application/json': {
                'type': 'object',
                'required': ['completion_pin'],
                'properties': {
                    'completion_pin': {'type': 'string', 'description': 'PIN из приложения клиента', 'example': '4821'},
                },
            }
        },
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'message': {'type': 'string', 'example': 'Заказ успешно завершен'},
                    'order': {'$ref': '#/components/schemas/Order'},
                    'payment': {
                        'type': 'object',
                        'properties': {
                            'intent_id': {'type': 'string'},
                            'price': {'type': 'string'},
                            'pay_url': {'type': 'string'},
                            'qr_image_base64': {'type': 'string'},
                        },
                    },
                }
            },
            400: {'type': 'object', 'properties': {'error': {'type': 'string'}}},
            404: {
                'type': 'object',
                'properties': {'error': {'type': 'string', 'example': 'Заказ не найден'}}
            },
            401: {
                'type': 'object',
                'properties': {'detail': {'type': 'string', 'example': 'Authentication credentials were not provided.'}}
            },
            503: {'type': 'object', 'properties': {'error': {'type': 'string'}}},
        }
    )
    def post(self, request, order_id):
        """Завершить заказ: COMPLETED + СБП intent для клиента (как balance/sbp-qr)."""
        try:
            order = Order.objects.prefetch_related(
                'order_services__master_service_item'
            ).get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if not _user_operates_order(request.user, order):
            return Response(
                {'error': 'Этот заказ назначен другому мастеру'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if order.status == OrderStatus.COMPLETED and order.payment_status == OrderPaymentStatus.PAID:
            serializer = OrderSerializer(order, context={'request': request})
            return Response(
                {
                    'message': 'Заказ уже завершён и оплачен',
                    'order': serializer.data,
                },
                status=status.HTTP_200_OK,
            )

        if order.status == OrderStatus.COMPLETED and order.payment_status == OrderPaymentStatus.PENDING:
            if order.sbp_payment_intent_id:
                intent = order.sbp_payment_intent
                serializer = OrderSerializer(order, context={'request': request})
                method = order.payment_method or (
                    'card' if is_robokassa_url(order.alfa_form_url) else 'cash'
                )
                return Response(
                    {
                        'message': 'Заказ уже завершён, ожидается оплата',
                        'order': serializer.data,
                        'payment': {
                            'method': method,
                            'intent_id': str(intent.id),
                            'price': str(intent.amount),
                            'alfa_order_id': '',
                            'alfa_order_number': str(order.id) if method == 'card' else '',
                            'form_url': order.alfa_form_url or None,
                            'note': (
                                'Клиент оплачивает по form_url (Robokassa).'
                                if method == 'card'
                                else 'Оплата наличными. Мастер: POST .../payment/confirm-cash/.'
                            ),
                        },
                    },
                    status=status.HTTP_200_OK,
                )

        if order.status == OrderStatus.COMPLETED:
            serializer = OrderSerializer(order, context={'request': request})
            return Response(
                {
                    'message': 'Заказ уже завершён',
                    'order': serializer.data,
                },
                status=status.HTTP_200_OK,
            )

        if order.status != OrderStatus.IN_PROGRESS:
            return Response(
                {
                    'error': 'Завершить можно только заказ в статусе «в работе». Используйте цепочку /workflow/.',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        pin = (request.data.get('completion_pin') or '').strip()
        if not order.completion_pin or pin != str(order.completion_pin).strip():
            return Response({'error': 'Неверный или пустой PIN завершения'}, status=status.HTTP_400_BAD_REQUEST)

        if not order.work_completion_images.exists():
            return Response(
                {'error': 'Нужно минимум одно фото выполненной работы (POST .../work-completion-images/).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not order.order_services.exists():
            return Response(
                {'error': 'Добавьте услуги к заказу (POST /api/order/add-services/) перед завершением'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_total = compute_order_services_total(order)
        if raw_total <= 0:
            breakdown = []
            try:
                for os in order.order_services.select_related('master_service_item'):
                    msi = os.master_service_item
                    if not msi:
                        continue
                    breakdown.append(
                        {
                            'order_service_id': os.id,
                            'service_item_id': msi.id,
                            'name': msi.name,
                            'price_from': str(msi.price_from),
                            'price_to': str(msi.price_to),
                        }
                    )
            except Exception:
                breakdown = []
            return Response(
                {
                    'error': 'Сумма заказа по услугам должна быть больше 0 (проверьте услуги и скидку)',
                    'debug': {
                        'order_id': order.id,
                        'discount': str(order.discount),
                        'services': breakdown,
                        'calculated_total': str(raw_total),
                    },
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        amount = effective_sbp_amount(raw_total)
        shop = order.master
        accepts_card = bool(shop and shop.accepts_card_payment())
        method = (order.payment_method or '').strip()
        if not method:
            method = OrderPaymentMethod.CARD if accepts_card else OrderPaymentMethod.CASH
        if method == OrderPaymentMethod.CARD and not accepts_card:
            return Response(
                {
                    'error': 'У мастерской не подключена своя Robokassa. Доступны только наличные.',
                    'payment_options': [{'id': 'cash', 'title': 'Наличные'}],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if method not in (OrderPaymentMethod.CARD, OrderPaymentMethod.CASH):
            return Response({'error': 'Укажите способ оплаты: card или cash'}, status=status.HTTP_400_BAD_REQUEST)

        order.payment_method = method

        # --- Наличные: счёт без Robokassa, мастер подтвердит получение ---
        if method == OrderPaymentMethod.CASH:
            intent = SbpPaymentIntent.objects.create(
                user=order.user,
                amount=amount,
                status=SbpPaymentIntent.STATUS_PENDING,
            )
            order.status = OrderStatus.COMPLETED
            order.completed_at = timezone.now()
            order.payment_status = OrderPaymentStatus.PENDING
            order.sbp_payment_intent = intent
            order.alfa_order_id = ''
            order.alfa_order_number = ''
            order.alfa_form_url = ''
            order.save(update_fields=[
                'status', 'completed_at', 'payment_status', 'payment_method',
                'sbp_payment_intent', 'alfa_order_id', 'alfa_order_number',
                'alfa_form_url', 'updated_at',
            ])
            try:
                PaymentTransaction.objects.update_or_create(
                    intent=intent,
                    defaults={
                        'kind': PaymentKind.ORDER,
                        'status': PaymentStatus.PENDING,
                        'initiated_by': order.user,
                        'beneficiary': order.user,
                        'amount': amount,
                        'order': order,
                        'master': order.master,
                        'alfa_order_id': '',
                        'alfa_order_number': '',
                        'form_url': '',
                    },
                )
            except Exception:
                pass

            _safe_push(
                order.user,
                title='Заказ завершён',
                body=f'Заказ №{order.id}: оплатите наличными мастеру.',
                data={
                    'type': 'order_completed_payment',
                    'order_id': str(order.id),
                    'payment_status': str(order.payment_status),
                    'payment_method': 'cash',
                },
            )
            serializer = OrderSerializer(order, context={'request': request})
            return Response(
                {
                    'message': 'Работа завершена. Ожидается оплата наличными.',
                    'order': serializer.data,
                    'payment': {
                        'method': 'cash',
                        'intent_id': str(intent.id),
                        'price': str(amount),
                        'calculated_total': str(raw_total),
                        'form_url': None,
                        'note': 'Клиент платит наличными. Мастер подтверждает получение: POST .../payment/confirm-cash/.',
                    },
                },
                status=status.HTTP_200_OK,
            )

        # --- Карта: Robokassa на счёт ЭТОЙ мастерской ---
        from apps.accounts.fake_payments import payments_are_fake
        fake = payments_are_fake()
        out_sum = format_out_sum(amount)
        inv_id = int(order.id)
        intent = SbpPaymentIntent.objects.create(
            user=order.user,
            amount=amount,
            status=SbpPaymentIntent.STATUS_PENDING,
        )
        form_url = ''
        if not fake:
            try:
                form_url = build_payment_url(
                    out_sum=out_sum,
                    inv_id=inv_id,
                    description=f'CheckAvto заказ #{order.id}',
                    shp={'Shp_order': str(order.id)},
                    merchant=merchant_from_master(shop),
                )
            except RobokassaConfigError as exc:
                intent.delete()
                return Response({'error': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        order.status = OrderStatus.COMPLETED
        order.completed_at = timezone.now()
        order.payment_status = OrderPaymentStatus.PENDING
        order.sbp_payment_intent = intent
        order.alfa_order_id = ''
        order.alfa_order_number = str(inv_id)
        order.alfa_form_url = form_url
        order.save(update_fields=[
            'status', 'completed_at', 'payment_status', 'payment_method',
            'sbp_payment_intent', 'alfa_order_id', 'alfa_order_number',
            'alfa_form_url', 'updated_at',
        ])

        try:
            PaymentTransaction.objects.update_or_create(
                intent=intent,
                defaults={
                    'kind': PaymentKind.ORDER,
                    'status': PaymentStatus.PENDING,
                    'initiated_by': order.user,
                    'beneficiary': order.user,
                    'amount': amount,
                    'order': order,
                    'master': order.master,
                    'alfa_order_id': '',
                    'alfa_order_number': str(inv_id),
                    'form_url': form_url,
                },
            )
        except Exception:
            pass

        _safe_push(
            order.user,
            title='Заказ завершён',
            body=(
                f'Заказ №{order.id}: оплатите картой (демо-режим, деньги не списываются).'
                if fake
                else f'Заказ №{order.id}: оплатите картой через Robokassa.'
            ),
            data={
                'type': 'order_completed_payment',
                'order_id': str(order.id),
                'payment_status': str(order.payment_status),
                'payment_method': 'card',
            },
        )

        serializer = OrderSerializer(order, context={'request': request})
        return Response(
            {
                'message': (
                    'Заказ завершён. Демо-оплата картой: откройте счёт и нажмите «Оплатить».'
                    if fake
                    else 'Заказ завершен. Оплата картой: Robokassa.'
                ),
                'order': serializer.data,
                'payment': {
                    'method': 'card',
                    'fake': fake,
                    'intent_id': str(intent.id),
                    'price': str(amount),
                    'calculated_total': str(raw_total),
                    'alfa_order_id': '',
                    'alfa_order_number': str(inv_id),
                    'form_url': form_url or None,
                    'note': (
                        'Демо-режим: клиент подтверждает оплату в приложении, реальные деньги не списываются.'
                        if fake
                        else 'Клиент оплачивает по form_url (Robokassa). Деньги на счёт магазина.'
                    ),
                },
            },
            status=status.HTTP_200_OK,
        )


class AdvanceOrderWorkflowView(APIView):
    """Мастер: accepted → on_the_way → arrived → in_progress (PIN клиенту при in_progress)."""

    permission_classes = [IsAuthenticated, IsMaster]

    def post(self, request, order_id):
        try:
            order = Order.objects.get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if not _user_operates_order(request.user, order):
            return Response({'error': 'Этот заказ назначен другому мастеру'}, status=status.HTTP_403_FORBIDDEN)

        new_status = (request.data.get('status') or '').strip()
        if new_status not in (OrderStatus.ON_THE_WAY, OrderStatus.ARRIVED, OrderStatus.IN_PROGRESS):
            return Response(
                {'error': 'Укажите JSON поле status: on_the_way | arrived | in_progress'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        ok, err = workflow_transition_allowed(order, new_status)
        if not ok:
            return Response({'error': err}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        if new_status == OrderStatus.ON_THE_WAY:
            if not order.assigned_employee_id:
                return Response(
                    {
                        'error': 'Сначала выберите мастера-исполнителя (раздел «Мастера»).',
                        'code': 'executor_required',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            order.status = new_status
            order.on_the_way_started_at = now
            order.save(update_fields=['status', 'on_the_way_started_at', 'updated_at'])
            push_title = 'Мастер выехал'
            push_body = f'Заказ №{order.id}: мастер выехал к вам.'
        elif new_status == OrderStatus.ARRIVED:
            # «Я на месте» только если мастер в радиусе 500 м от клиента.
            try:
                master_lat = float(request.data.get('latitude'))
                master_lon = float(request.data.get('longitude'))
            except (TypeError, ValueError):
                return Response(
                    {
                        'error': 'Для статуса arrived передайте latitude и longitude текущего местоположения.',
                        'code': 'location_required',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if order.latitude is None or order.longitude is None:
                return Response(
                    {'error': 'У заказа нет координат клиента', 'code': 'order_location_missing'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            distance_m = _haversine_km(
                master_lat,
                master_lon,
                float(order.latitude),
                float(order.longitude),
            ) * 1000.0
            if distance_m > 500:
                return Response(
                    {
                        'error': (
                            f'Вы слишком далеко от клиента ({int(distance_m)} м). '
                            'Подойдите ближе (до 500 м), чтобы отметить прибытие.'
                        ),
                        'code': 'too_far',
                        'distance_m': round(distance_m, 1),
                        'max_distance_m': 500,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            order.status = new_status
            order.arrived_at = now
            # PIN заранее — клиент видит в заказе до начала работ.
            if not order.completion_pin:
                order.completion_pin = generate_completion_pin()
            order.save(update_fields=['status', 'arrived_at', 'completion_pin', 'updated_at'])
            push_title = 'Мастер на месте'
            push_body = (
                f'Заказ №{order.id}: мастер прибыл. '
                f'Ваш PIN для завершения: {order.completion_pin}'
            )
        else:
            order.status = OrderStatus.IN_PROGRESS
            order.work_started_at = now
            if not order.completion_pin:
                order.completion_pin = generate_completion_pin()
            order.save(update_fields=['status', 'work_started_at', 'completion_pin', 'updated_at'])
            push_title = 'Работа начата'
            push_body = (
                f'Заказ №{order.id}: мастер начал работу. '
                f'PIN для завершения: {order.completion_pin}'
            )

        push_data = {
            'type': 'order_status',
            'order_id': str(order.id),
            'status': str(order.status),
        }
        if order.completion_pin and new_status in (OrderStatus.ARRIVED, OrderStatus.IN_PROGRESS):
            push_data['completion_pin'] = str(order.completion_pin)

        _safe_push(
            order.user,
            title=push_title,
            body=push_body,
            data=push_data,
        )

        # Realtime hint for open driver apps (best-effort).
        try:
            channel_layer = get_channel_layer()
            if channel_layer is not None:
                async_to_sync(channel_layer.group_send)(
                    f'user_{order.user_id}',
                    {
                        'type': 'order.status',
                        'data': {
                            'order_id': order.id,
                            'status': str(order.status),
                            'completion_pin': order.completion_pin,
                        },
                    },
                )
        except Exception:
            pass

        serializer = OrderSerializer(order, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)


class OrderWorkCompletionImagesView(APIView):
    """Мастер: загрузить фото выполненной работы (multipart, поле images)."""

    permission_classes = [IsAuthenticated, IsMaster]

    @extend_schema(
        summary='Мастер: загрузить фото выполненной работы',
        description="""
Загрузка фото выполненной работы перед завершением заказа (**POST .../complete/**).

**Формат:** `multipart/form-data`
- **`images`** — один или несколько файлов (повторите поле `images` для каждого файла), максимум **15** за запрос.
- Форматы: JPG, PNG, GIF, WEBP.

**Пример (curl):**
```bash
curl -X POST "https://api.example.com/api/order/5/work-completion-images/" \\
  -H "Authorization: Bearer TOKEN" \\
  -F "images=@photo1.jpg" \\
  -F "images=@photo2.jpg"
```
        """,
        tags=['Orders (Master) · Workflow'],
        parameters=[
            OpenApiParameter(
                name='order_id',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                description='ID заказа',
                required=True,
            ),
        ],
        request={
            'multipart/form-data': {
                'type': 'object',
                'properties': {
                    'images': {
                        'type': 'array',
                        'items': {'type': 'string', 'format': 'binary'},
                        'description': 'Фото выполненной работы (1–15 файлов)',
                    },
                },
                'required': ['images'],
            },
        },
        responses={
            201: {
                'description': 'Фото сохранены',
                'content': {
                    'application/json': {
                        'example': {
                            'message': 'Фото сохранены',
                            'image_ids': [1, 2, 3],
                        },
                    },
                },
            },
            400: {
                'description': 'Нет файлов или больше 15',
                'content': {
                    'application/json': {
                        'examples': {
                            'no_files': {
                                'value': {'error': 'Передайте файлы в поле images (multipart)'},
                            },
                            'too_many': {
                                'value': {'error': 'Не более 15 файлов за один запрос'},
                            },
                        },
                    },
                },
            },
            403: {
                'description': 'Не мастер или заказ другому мастеру',
                'content': {
                    'application/json': {
                        'example': {'error': 'Этот заказ назначен другому мастеру'},
                    },
                },
            },
            404: {
                'description': 'Заказ не найден',
                'content': {
                    'application/json': {
                        'example': {'error': 'Заказ не найден'},
                    },
                },
            },
        },
    )
    def post(self, request, order_id):
        try:
            order = Order.objects.get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if not _user_operates_order(request.user, order):
            return Response({'error': 'Этот заказ назначен другому мастеру'}, status=status.HTTP_403_FORBIDDEN)

        files = request.FILES.getlist('images')
        if not files:
            return Response({'error': 'Передайте файлы в поле images (multipart)'}, status=status.HTTP_400_BAD_REQUEST)

        existing_count = order.work_completion_images.count()
        max_total = 4
        if existing_count >= max_total:
            return Response(
                {'error': f'Уже загружено максимум {max_total} фото'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if existing_count + len(files) > max_total:
            return Response(
                {
                    'error': f'Можно загрузить ещё {max_total - existing_count} фото (максимум {max_total})',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        created = []
        for f in files:
            img = OrderWorkCompletionImage.objects.create(order=order, image=f)
            created.append(img.id)

        _safe_push(
            order.user,
            title='Фото работы',
            body=f'Заказ №{order.id}: мастер добавил фото выполненной работы.',
            data={'type': 'order_photos', 'order_id': str(order.id)},
        )

        return Response(
            {
                'message': 'Фото сохранены',
                'image_ids': created,
                'total_images': order.work_completion_images.count(),
                'max_images': max_total,
            },
            status=status.HTTP_201_CREATED,
        )


class CancelReasonsView(APIView):
    """Список причин отмены (клиент / мастер), как выбор в Яндекс."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        role = (request.query_params.get('role') or 'client').strip().lower()
        if role in ('master', 'owner', 'staff'):
            groups = []
            flat = []
            labels = dict(MasterCancelReason.choices)
            for group_id, group_title, codes in MASTER_CANCEL_REASON_GROUPS:
                items = []
                for code in codes:
                    item = {
                        'code': code,
                        'label': labels.get(code, code),
                        'master_fault': False,
                        'group': group_id,
                        'group_title': group_title,
                    }
                    items.append(item)
                    flat.append(item)
                groups.append({'id': group_id, 'title': group_title, 'items': items})
        else:
            groups = []
            flat = []
            labels = dict(ClientCancelReason.choices)
            for group_id, group_title, codes in CLIENT_CANCEL_REASON_GROUPS:
                items = []
                for code in codes:
                    item = {
                        'code': code,
                        'label': labels.get(code, code),
                        'master_fault': code in CLIENT_CANCEL_MASTER_FAULT_REASONS,
                        'group': group_id,
                        'group_title': group_title,
                    }
                    items.append(item)
                    flat.append(item)
                groups.append({'id': group_id, 'title': group_title, 'items': items})
        return Response({'results': flat, 'groups': groups})


class ClientCancelOrderView(APIView):
    """Клиент: отмена заказа с причиной и удержанием штрафа по правилам workflow."""

    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):
        try:
            order = Order.objects.get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if order.user_id != request.user.id:
            return Response({'error': 'Доступно только владельцу заказа'}, status=status.HTTP_403_FORBIDDEN)

        reason = (request.data.get('cancel_reason') or request.data.get('reason') or '').strip()
        allowed_reasons = {m.value for m in ClientCancelReason}
        if reason not in allowed_reasons:
            return Response(
                {
                    'error': f'Укажите cancel_reason. Допустимо: {", ".join(sorted(allowed_reasons))}',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed, pct, err_msg = client_cancel_penalty_percent(order)
        if not allowed:
            return Response({'error': err_msg or 'Отмена невозможна'}, status=status.HTTP_400_BAD_REQUEST)

        master_fault = reason in CLIENT_CANCEL_MASTER_FAULT_REASONS
        if master_fault:
            # Вина мастера — клиент не платит штраф.
            pct = Decimal('0')

        base = order_amount_for_penalty(order)
        penalty_amt = (base * pct / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        if penalty_amt > 0:
            ub = UserBalance.get_or_create_balance(request.user)
            if ub.amount < penalty_amt:
                return Response(
                    {
                        'error': 'Недостаточно средств на балансе для удержания штрафа',
                        'penalty_amount': str(penalty_amt),
                        'balance': str(ub.amount),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not ub.deduct_amount(penalty_amt):
                return Response(
                    {'error': 'Не удалось удержать штраф с баланса'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        reason_label = dict(ClientCancelReason.choices).get(reason, reason)
        order.status = OrderStatus.CANCELLED
        order.cancel_reason = reason
        order.cancelled_by = 'client'
        order.save(update_fields=['status', 'cancel_reason', 'cancelled_by', 'updated_at'])

        cancel_payload = {
            'type': 'order_cancelled',
            'order_id': str(order.id),
            'reason': reason,
            'cancelled_by': 'client',
        }
        body = f'Заказ №{order.id} отменён клиентом: {reason_label}.'
        notified = set()
        if order.master and getattr(order.master, 'user', None):
            _safe_push(
                order.master.user,
                title='Заказ отменён клиентом',
                body=body,
                data=cancel_payload,
            )
            notified.add(order.master.user_id)
        for staff_user in order.masters.all():
            if staff_user.id in notified:
                continue
            notified.add(staff_user.id)
            _safe_push(
                staff_user,
                title='Заказ отменён клиентом',
                body=body,
                data=cancel_payload,
            )

        serializer = OrderSerializer(order, context={'request': request})
        return Response(
            {
                'message': 'Заказ отменён',
                'cancel_reason': reason,
                'master_fault': master_fault,
                'penalty_percent': str(pct),
                'penalty_amount': str(penalty_amt),
                'order': serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class MasterCancelAfterAcceptView(APIView):
    """Мастер: отмена после принятия (логируется; причина too_far запрещена)."""

    permission_classes = [IsAuthenticated, IsMaster]

    def post(self, request, order_id):
        try:
            order = Order.objects.get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if not _user_operates_order(request.user, order):
            return Response({'error': 'Этот заказ назначен другому мастеру'}, status=status.HTTP_403_FORBIDDEN)

        reason = (request.data.get('cancel_reason') or '').strip()
        if reason == 'too_far':
            return Response({'error': 'Причина too_far не используется'}, status=status.HTTP_400_BAD_REQUEST)

        allowed_reasons = {m.value for m in MasterCancelReason}
        if reason not in allowed_reasons:
            return Response(
                {'error': f'Некорректная cancel_reason. Допустимо: {", ".join(sorted(allowed_reasons))}'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if order.status not in (
            OrderStatus.ACCEPTED,
            OrderStatus.ON_THE_WAY,
            OrderStatus.ARRIVED,
        ):
            return Response(
                {
                    'error': (
                        'После начала работы отмена мастером недоступна.'
                        if order.status == OrderStatus.IN_PROGRESS
                        else 'Отмена мастером в этом статусе недоступна (используйте decline для pending).'
                    ),
                    'code': 'cancel_not_allowed',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        MasterOrderCancellation.objects.create(
            master_user=request.user,
            order=order,
            reason=reason,
        )
        reason_label = dict(MasterCancelReason.choices).get(reason, reason)
        order.status = OrderStatus.CANCELLED
        order.cancel_reason = reason
        order.cancelled_by = 'master'
        order.save(update_fields=['status', 'cancel_reason', 'cancelled_by', 'updated_at'])

        _safe_push(
            order.user,
            title='Заказ отменён мастером',
            body=f'Заказ №{order.id} отменён мастером: {reason_label}.',
            data={
                'type': 'order_cancelled',
                'order_id': str(order.id),
                'reason': reason,
                'cancelled_by': 'master',
            },
        )

        serializer = OrderSerializer(order, context={'request': request})
        return Response({'message': 'Заказ отменён', 'order': serializer.data}, status=status.HTTP_200_OK)


class SetOrderPaymentMethodView(APIView):
    """Клиент: выбрать способ оплаты card|cash (до или после complete, пока не paid)."""

    permission_classes = [IsAuthenticated, IsOrderOwner]

    def post(self, request, order_id):
        try:
            order = Order.objects.select_related('master').get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if order.user_id != request.user.id:
            return Response({'error': 'Нет доступа'}, status=status.HTTP_403_FORBIDDEN)

        if order.payment_status == OrderPaymentStatus.PAID:
            return Response({'error': 'Заказ уже оплачен'}, status=status.HTTP_400_BAD_REQUEST)

        method = (request.data.get('payment_method') or '').strip()
        accept_cash_only = bool(request.data.get('accept_cash_only'))
        shop = order.master
        accepts_card = bool(shop and shop.accepts_card_payment())

        if not accepts_card:
            if method and method != OrderPaymentMethod.CASH:
                return Response(
                    {
                        'error': 'У мастерской не подключена своя Robokassa. Только наличные.',
                        'payment_options': [{'id': 'cash', 'title': 'Наличные'}],
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not accept_cash_only and method != OrderPaymentMethod.CASH:
                return Response(
                    {
                        'error': 'Подтвердите оплату наличными (accept_cash_only=true).',
                        'requires_cash_only_consent': True,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            method = OrderPaymentMethod.CASH
        elif method not in (OrderPaymentMethod.CARD, OrderPaymentMethod.CASH):
            return Response(
                {
                    'error': 'Укажите payment_method: card или cash',
                    'payment_options': [
                        {'id': 'card', 'title': 'Карта (Robokassa)'},
                        {'id': 'cash', 'title': 'Наличные'},
                    ],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        order.payment_method = method
        # Если уже выставлен счёт картой, а клиент сменил на cash — сбрасываем form_url
        if method == OrderPaymentMethod.CASH and order.alfa_form_url:
            order.alfa_form_url = ''
            order.alfa_order_number = ''
            order.save(update_fields=['payment_method', 'alfa_form_url', 'alfa_order_number', 'updated_at'])
        else:
            order.save(update_fields=['payment_method', 'updated_at'])

        serializer = OrderSerializer(order, context={'request': request})
        return Response(
            {
                'success': True,
                'message': 'Способ оплаты обновлён',
                'order': serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class ConfirmCashPaymentView(APIView):
    """Мастер: получил наличные — заказ оплачен (paid)."""

    permission_classes = [IsAuthenticated, IsMaster]

    def post(self, request, order_id):
        try:
            order = Order.objects.select_related('sbp_payment_intent', 'master', 'user').get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if not _user_operates_order(request.user, order):
            return Response({'error': 'Этот заказ назначен другому мастеру'}, status=status.HTTP_403_FORBIDDEN)

        if order.status != OrderStatus.COMPLETED:
            return Response({'error': 'Сначала завершите работу (complete).'}, status=status.HTTP_400_BAD_REQUEST)

        if order.payment_method != OrderPaymentMethod.CASH:
            return Response(
                {'error': 'Подтверждение наличных доступно только для payment_method=cash'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if order.payment_status == OrderPaymentStatus.PAID:
            serializer = OrderSerializer(order, context={'request': request})
            return Response({'message': 'Уже оплачено', 'order': serializer.data}, status=status.HTTP_200_OK)

        # Не вызываем SbpPaymentIntent.complete_pending — он зачисляет UserBalance клиента.
        intent = order.sbp_payment_intent
        if intent and intent.status != SbpPaymentIntent.STATUS_COMPLETED:
            intent.status = SbpPaymentIntent.STATUS_COMPLETED
            intent.completed_at = timezone.now()
            intent.bank_reference = f'cash:{order.id}'
            intent.save(update_fields=['status', 'completed_at', 'bank_reference'])
            PaymentTransaction.objects.filter(intent=intent, status=PaymentStatus.PENDING).update(
                status=PaymentStatus.PAID
            )
        order.payment_status = OrderPaymentStatus.PAID
        order.save(update_fields=['payment_status', 'updated_at'])

        _safe_push(
            order.user,
            title='Оплата подтверждена',
            body=f'Заказ №{order.id}: мастер подтвердил получение наличных.',
            data={'type': 'order_payment_paid', 'order_id': str(order.id), 'payment_method': 'cash'},
        )

        serializer = OrderSerializer(order, context={'request': request})
        return Response(
            {
                'success': True,
                'message': 'Наличные получены. Заказ оплачен.',
                'order': serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class ResendOrderPaymentView(APIView):
    """
    Повторно открыть оплату (новый formUrl/orderId) если клиент не успел оплатить.
    """

    permission_classes = [IsAuthenticated, IsMaster]

    @extend_schema(
        summary="Master: resend payment (новый formUrl)",
        description=(
            "Если клиент не успел оплатить (сессия истекла), создаём новый dynamic order в Альфа (register.do) "
            "с новым уникальным orderNumber, чтобы не было ошибки «заказ с таким номером уже обработан»."
        ),
        tags=['Orders (Master) · Payment'],
        responses={200: {"type": "object"}, 400: {"type": "object"}, 403: {"type": "object"}, 404: {"type": "object"}, 502: {"type": "object"}},
    )
    def post(self, request, order_id):
        try:
            order = Order.objects.prefetch_related('order_services__master_service_item').get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if not _user_operates_order(request.user, order):
            return Response({'error': 'Этот заказ назначен другому мастеру'}, status=status.HTTP_403_FORBIDDEN)

        if order.status != OrderStatus.COMPLETED:
            return Response({'error': 'Resend доступен только после завершения заказа (completed).'}, status=status.HTTP_400_BAD_REQUEST)

        if order.payment_status == OrderPaymentStatus.PAID:
            serializer = OrderSerializer(order, context={'request': request})
            return Response({'message': 'Заказ уже оплачен', 'order': serializer.data}, status=status.HTTP_200_OK)

        if (order.payment_method or '') == OrderPaymentMethod.CASH:
            return Response(
                {'error': 'Для наличных resend не нужен. Мастер подтверждает: POST .../payment/confirm-cash/.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        shop = order.master
        if not (shop and shop.accepts_card_payment()):
            return Response(
                {'error': 'У мастерской не подключена своя Robokassa. Только наличные.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not order.order_services.exists():
            return Response({'error': 'Добавьте услуги к заказу перед оплатой'}, status=status.HTTP_400_BAD_REQUEST)

        raw_total = compute_order_services_total(order)
        if raw_total <= 0:
            return Response({'error': 'Сумма заказа по услугам должна быть больше 0'}, status=status.HTTP_400_BAD_REQUEST)

        amount = effective_sbp_amount(raw_total)
        from apps.accounts.fake_payments import payments_are_fake
        fake = payments_are_fake()
        out_sum = format_out_sum(amount)
        inv_id = int(order.id)
        order.payment_method = OrderPaymentMethod.CARD

        intent = SbpPaymentIntent.objects.create(
            user=order.user,
            amount=amount,
            status=SbpPaymentIntent.STATUS_PENDING,
        )
        form_url = ''
        if not fake:
            try:
                form_url = build_payment_url(
                    out_sum=out_sum,
                    inv_id=inv_id,
                    description=f'CheckAvto заказ #{order.id}',
                    shp={'Shp_order': str(order.id)},
                    merchant=merchant_from_master(shop),
                )
            except RobokassaConfigError as exc:
                intent.delete()
                return Response({'error': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        order.payment_status = OrderPaymentStatus.PENDING
        order.sbp_payment_intent = intent
        order.alfa_order_id = ''
        order.alfa_order_number = str(inv_id)
        order.alfa_form_url = form_url
        order.save(update_fields=[
            'payment_status', 'payment_method', 'sbp_payment_intent',
            'alfa_order_id', 'alfa_order_number', 'alfa_form_url', 'updated_at',
        ])

        try:
            PaymentTransaction.objects.update_or_create(
                intent=intent,
                defaults={
                    'kind': PaymentKind.ORDER,
                    'status': PaymentStatus.PENDING,
                    'initiated_by': order.user,
                    'beneficiary': order.user,
                    'amount': amount,
                    'order': order,
                    'master': order.master,
                    'alfa_order_id': '',
                    'alfa_order_number': str(inv_id),
                    'form_url': form_url,
                },
            )
        except Exception:
            pass

        serializer = OrderSerializer(order, context={'request': request})
        return Response(
            {
                'success': True,
                'message': 'Новая оплата создана (resend, Robokassa).',
                'order': serializer.data,
                'payment': {
                    'method': 'card',
                    'fake': fake,
                    'intent_id': str(intent.id),
                    'price': str(amount),
                    'calculated_total': str(raw_total),
                    'alfa_order_id': '',
                    'alfa_order_number': str(inv_id),
                    'form_url': form_url or None,
                },
            },
            status=status.HTTP_200_OK,
        )


class FakePayOrderView(APIView):
    """Клиент: демо-оплата картой без реального шлюза (PAYMENTS_FAKE)."""

    permission_classes = [IsAuthenticated, IsOrderOwner]

    def post(self, request, order_id):
        from apps.accounts.fake_payments import mark_order_paid_fake, payments_are_fake

        if not payments_are_fake():
            return Response(
                {'error': 'Демо-оплата выключена'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            order = Order.objects.select_related('sbp_payment_intent', 'master', 'user').get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Заказ не найден'}, status=status.HTTP_404_NOT_FOUND)

        if order.user_id != request.user.id:
            return Response({'error': 'Нет доступа'}, status=status.HTTP_403_FORBIDDEN)

        if order.status != OrderStatus.COMPLETED:
            return Response(
                {'error': 'Оплатить можно только завершённый заказ'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if order.payment_status == OrderPaymentStatus.PAID:
            serializer = OrderSerializer(order, context={'request': request})
            return Response({'success': True, 'message': 'Уже оплачено', 'order': serializer.data})

        if (order.payment_method or OrderPaymentMethod.CARD) == OrderPaymentMethod.CASH:
            return Response(
                {'error': 'Для наличных мастер подтверждает получение сам'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        mark_order_paid_fake(order)
        _safe_push(
            order.user,
            title='Оплата прошла успешно',
            body=f'Заказ №{order.id}: демо-оплата подтверждена.',
            data={'type': 'order_payment_paid', 'order_id': str(order.id)},
        )
        serializer = OrderSerializer(order, context={'request': request})
        return Response(
            {
                'success': True,
                'fake': True,
                'message': 'Демо-оплата прошла. Реальные деньги не списывались.',
                'order': serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class CreateReviewView(APIView):
    """
    API для создания отзыва о заказе и мастерах
    """
    permission_classes = [IsAuthenticated]
    
    @extend_schema(
        summary="Создать отзыв о заказе",
        description="""
## Описание
Создает отзыв о выполненном заказе. Рейтинг автоматически применяется ко всем мастерам, 
назначенным на заказ (главный мастер и все мастера из списка).

## 🎯 Когда использовать?
- ✅ После завершения заказа (status = COMPLETED)
- ✅ Клиент хочет оценить работу мастера
- ✅ Один раз на заказ (повторные отзывы запрещены)

## Request Body
- `order_id`: ID завершенного заказа (обязательно)
- `rating`: Рейтинг от 1 до 5 (обязательно)
- `comment`: Текст отзыва (необязательно)
- `tag`: Что понравилось в работе мастера - выберите ОДНО (обязательно):
  - `fast_work` - Оперативная работа
  - `no_overpay` - Без переплат
  - `deadline` - Соблюдение сроков
  - `always_available` - Всегда на связи
  - `individual_approach` - Индивидуальный подход
  - `polite` - Вежливость

## Пример запроса:
```json
{
  "order_id": 5,
  "rating": 5,
  "comment": "Отличная работа! Быстро и качественно.",
  "tag": "fast_work"
}
```

## Response:
```json
{
  "message": "Отзыв успешно создан. Рейтинг применен к мастерам.",
  "review": {
    "id": 1,
    "order": 5,
    "rating": 5,
    "comment": "Отличная работа!",
    "tag": "fast_work",
    "tag_display": "Оперативная работа",
    "created_at": "2026-01-31T10:00:00Z"
  }
}
```

## Что происходит автоматически:
1. ✅ Отзыв сохраняется в БД
2. ✅ Рейтинг применяется ко ВСЕМ мастерам из заказа:
   - Главный мастер (order.master)
   - Все мастера из списка (order.masters)
3. ✅ Обновляется средний рейтинг каждого мастера
4. ✅ Рейтинг появляется в профиле мастера
        """,
        tags=['Orders (Driver) · Reviews'],
        request=ReviewCreateSerializer,
        responses={
            201: ReviewSerializer,
            400: {
                'type': 'object',
                'properties': {'error': {'type': 'string'}},
                'examples': {
                    'not_completed': {'value': {'error': 'Отзыв можно оставить только для завершенного заказа'}},
                    'already_exists': {'value': {'error': 'Отзыв для этого заказа уже оставлен'}}
                }
            },
            404: {
                'type': 'object',
                'properties': {'error': {'type': 'string'}},
                'example': {'error': 'Заказ не найден'}
            },
            401: {
                'type': 'object',
                'properties': {'detail': {'type': 'string'}}
            },
        }
    )
    def post(self, request):
        """Создать отзыв о заказе"""
        serializer = ReviewCreateSerializer(data=request.data)
        
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        order_id = serializer.validated_data['order_id']
        rating = serializer.validated_data['rating']
        comment = serializer.validated_data.get('comment', '')
        tag = serializer.validated_data['tag']
        
        try:
            order = Order.objects.get(id=order_id)
            
            # Создаем отзыв
            review = Review.objects.create(
                order=order,
                reviewer=request.user,
                rating=rating,
                comment=comment,
                tag=tag
            )
            
            # Рейтинг автоматически применится ко всем мастерам через save() метод

            # push -> masters attached to order
            recipients = []
            try:
                if order.master and getattr(order.master, 'user', None):
                    recipients.append(order.master.user)
            except Exception:
                pass
            try:
                recipients.extend(list(order.masters.all()))
            except Exception:
                pass
            for u in {r.id: r for r in recipients}.values():
                _safe_push(
                    u,
                    title='Новый отзыв',
                    body=f'По заказу №{order.id} оставлен отзыв. Откройте карточку заказа для деталей.',
                    data={'type': 'order_review', 'order_id': str(order.id)},
                )
            
            result_serializer = ReviewSerializer(review)
            return Response({
                'message': 'Отзыв успешно создан. Рейтинг применен к мастерам.',
                'review': result_serializer.data
            }, status=status.HTTP_201_CREATED)
        
        except Order.DoesNotExist:
            return Response(
                {'error': 'Заказ не найден'},
                status=status.HTTP_404_NOT_FOUND
            )


def _get_area_filter_for_orders(request):
    """Получение фильтра по прямоугольной области для orders_by_master - Order model ichidagi lat/long bilan"""
    # Получаем параметры точек
    point_params = {
        'point1': (request.query_params.get('point1_lat'), request.query_params.get('point1_lon')),
        'point2': (request.query_params.get('point2_lat'), request.query_params.get('point2_lon')),
        'point3': (request.query_params.get('point3_lat'), request.query_params.get('point3_lon')),
        'point4': (request.query_params.get('point4_lat'), request.query_params.get('point4_lon'))
    }
    
    # Проверяем, что все параметры переданы
    all_params = [param for point in point_params.values() for param in point]
    
    # Agar heч qanday parametr berilmagan bo'lsa, None qaytar
    if not any(all_params):
        return None
    
    # Agar ba'zi parametrlar berilgan bo'lsa, lekin barchasi emas bo'lsa, None qaytar
    if not all(all_params):
        return None
    
    # Валидируем и преобразуем координаты
    points = []
    for point_name, (lat_str, lon_str) in point_params.items():
        try:
            lat = float(lat_str)
            lon = float(lon_str)
            # Order model uchun coordinate validation
            if not (-90 <= lat <= 90):
                return None
            if not (-180 <= lon <= 180):
                return None
            points.append((lat, lon))
        except (ValueError, TypeError):
            return None
    
    # Вычисляем границы прямоугольника
    lats = [point[0] for point in points]
    lons = [point[1] for point in points]
    
    min_lat = min(lats)
    max_lat = max(lats)
    min_lon = min(lons)
    max_lon = max(lons)
    
    # Order model ichidagi latitude va longitude bilan filter qilamiz
    return {
        'latitude__gte': min_lat,
        'latitude__lte': max_lat,
        'longitude__gte': min_lon,
        'longitude__lte': max_lon
    }


class AvailableOrdersForMasterView(APIView):
    """
    API для получения доступных заказов для мастера
    Показывает заказы без назначенного мастера в радиусе от мастера
    """
    permission_classes = [IsAuthenticated]
    pagination_class = OrderPagination
    
    def calculate_distance(self, lat1, lon1, lat2, lon2):
        """
        Вычисление расстояния между двумя точками по формуле Haversine
        Возвращает расстояние в километрах
        """
        from math import radians, sin, cos, sqrt, atan2
        
        # Радиус Земли в километрах
        R = 6371.0
        
        # Конвертируем градусы в радианы
        lat1_rad = radians(lat1)
        lon1_rad = radians(lon1)
        lat2_rad = radians(lat2)
        lon2_rad = radians(lon2)
        
        # Разница координат
        dlat = lat2_rad - lat1_rad
        dlon = lon2_rad - lon1_rad
        
        # Формула Haversine
        a = sin(dlat / 2)**2 + cos(lat1_rad) * cos(lat2_rad) * sin(dlon / 2)**2
        c = 2 * atan2(sqrt(a), sqrt(1 - a))
        
        distance = R * c
        return distance
    
    @extend_schema(
        summary="Получить доступные заказы для мастера",
        description="""
## Описание
Возвращает список доступных заказов (без назначенного мастера) в радиусе от местоположения мастера.

## Обязательные параметры
- **master_id** - ID мастера (координаты берутся из профиля мастера)

## Необязательные параметры
- **radius** - Радиус поиска в километрах (по умолчанию 10 км, можно увеличить до 50+ км)

## Фильтры (все необязательные)

### 1. Тип проблемы (category)
- ID категории типа **by_order**
- Использует **smart filter** через service_type
- Пример: `category=1` (где 1 - это "Пробито колесо", service_type="Шиномонтаж")
- Найдёт все заказы с похожим service_type или именем категории

### 2. Район (location)
- Поиск по адресу заказа
- Пример: `location=Ташкент` или `location=Навои`
- Поиск нечувствителен к регистру (case-insensitive)

### 3. Тип ТС (car_category)
- ID категории машины типа **by_car**
- Прямой фильтр по ID
- Пример: `car_category=3` (где 3 - это "Легковой")

### 4. Приоритет (priority)
- Уровень приоритета заказа
- Значения: `low` (низкий) или `high` (высокий)
- Пример: `priority=high`

## Логика работы
1. Берутся координаты мастера из его профиля (Master.latitude, Master.longitude)
2. Фильтруются заказы где master=null И masters пустой список
3. Применяются дополнительные фильтры (category, location, car_category, priority)
4. Вычисляется расстояние от мастера до каждого заказа (Haversine formula)
5. Фильтруются заказы в пределах указанного радиуса
6. Сортировка по расстоянию (ближайшие сначала)

## Pagination
- По умолчанию 10 заказов на страницу
- Можно изменить через `page_size` (макс. 100)
- Навигация через `page` (номер страницы)

## Примеры запросов

**Базовый (только обязательные параметры):**
```
GET /api/order/available/?master_id=5
```

**С радиусом:**
```
GET /api/order/available/?master_id=5&radius=20
```

**С фильтром по проблеме:**
```
GET /api/order/available/?master_id=5&radius=15&category=1
```

**С несколькими фильтрами:**
```
GET /api/order/available/?master_id=5&radius=15&category=1&location=Ташкент&car_category=3&priority=high
```

**С пагинацией:**
```
GET /api/order/available/?master_id=5&radius=10&page=2&page_size=20
```
        """,
        tags=['Orders (Master) · Available'],
        parameters=[
            OpenApiParameter(
                name='master_id',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='ID мастера (обязательно). Координаты берутся из профиля мастера.',
                required=True
            ),
            OpenApiParameter(
                name='radius',
                type=OpenApiTypes.FLOAT,
                location=OpenApiParameter.QUERY,
                description='Радиус поиска в километрах. По умолчанию 10 км. Можно указать от 1 до 100 км.',
                required=False
            ),
            OpenApiParameter(
                name='category',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='Фильтр по типу проблемы. ID категории типа by_order. Использует smart filter через service_type (например: 1 для "Пробито колесо").',
                required=False
            ),
            OpenApiParameter(
                name='location',
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description='Фильтр по району. Поиск по адресу заказа (например: "Ташкент", "Навои", "ул. Амира Темура").',
                required=False
            ),
            OpenApiParameter(
                name='car_category',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='Фильтр по типу ТС. ID категории машины типа by_car (например: 3 для "Легковой").',
                required=False
            ),
            OpenApiParameter(
                name='priority',
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description='Фильтр по приоритету. Допустимые значения: "low" (низкий) или "high" (высокий).',
                required=False
            ),
            OpenApiParameter(
                name='page',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='Номер страницы для пагинации. Начинается с 1.',
                required=False
            ),
            OpenApiParameter(
                name='page_size',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='Количество заказов на странице. По умолчанию 10, максимум 100.',
                required=False
            ),
        ],
        responses={
            200: {
                'description': 'Успешный ответ с пагинацией',
                'content': {
                    'application/json': {
                        'example': {
                            'count': 5,
                            'next': 'http://localhost:8000/api/order/available/?master_id=5&page=2',
                            'previous': None,
                            'results': [
                                {
                                    'id': 10,
                                    'user': {
                                        'id': 4,
                                        'private_id': '829137',
                                        'full_name': 'Иван Иванов',
                                        'phone_number': '998914495644',
                                        'email': 'ivan@example.com',
                                        'avatar': 'http://localhost:8000/media/avatars/avatar.jpg'
                                    },
                                    'car_data': [
                                        {
                                            'id': 2,
                                            'brand': 'Toyota',
                                            'model': 'Camry',
                                            'year': 2020,
                                            'category': {'id': 3, 'name': 'Легковой', 'type_category': 'by_car'}
                                        }
                                    ],
                                    'category_data': [
                                        {
                                            'id': 1,
                                            'name': 'Пробито колесо',
                                            'type_category': 'by_order',
                                            'service_type': 'Шиномонтаж'
                                        }
                                    ],
                                    'text': 'Нужна помощь с заменой колеса',
                                    'status': 'pending',
                                    'priority': 'high',
                                    'location': 'ул. Навои, д. 15, Ташкент',
                                    'latitude': '41.3111000',
                                    'longitude': '69.2797000',
                                    'master': None,
                                    'masters': [],
                                    'distance': 2.35,
                                    'created_at': '2026-01-21T12:00:00Z',
                                    'updated_at': '2026-01-21T12:00:00Z'
                                }
                            ]
                        }
                    }
                }
            },
            400: {
                'description': 'Ошибка валидации параметров',
                'content': {
                    'application/json': {
                        'examples': {
                            'missing_master_id': {
                                'summary': 'Не указан master_id',
                                'value': {'error': 'Параметр master_id обязателен'}
                            },
                            'invalid_format': {
                                'summary': 'Неверный формат параметров',
                                'value': {'error': 'Неверный формат параметров'}
                            },
                            'no_coordinates': {
                                'summary': 'У мастера нет координат',
                                'value': {'error': 'У мастера не указаны координаты'}
                            }
                        }
                    }
                }
            },
            401: {
                'description': 'Не авторизован',
                'content': {
                    'application/json': {
                        'example': {'detail': 'Authentication credentials were not provided.'}
                    }
                }
            },
            404: {
                'description': 'Мастер не найден',
                'content': {
                    'application/json': {
                        'example': {'error': 'Мастер не найден'}
                    }
                }
            },
        }
    )
    def get(self, request):
        """Получить доступные заказы для мастера"""
        # Получаем параметры
        master_id = request.query_params.get('master_id')
        radius = request.query_params.get('radius', 10)  # По умолчанию 10 км
        
        # Валидация обязательных параметров
        if not master_id:
            return Response(
                {'error': 'Параметр master_id обязателен'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            master_id = int(master_id)
            radius = float(radius)
        except (ValueError, TypeError):
            return Response(
                {'error': 'Неверный формат параметров'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Проверяем существование мастера
        try:
            master = Master.objects.get(id=master_id)
        except Master.DoesNotExist:
            return Response(
                {'error': 'Мастер не найден'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Получаем координаты мастера
        if not master.latitude or not master.longitude:
            return Response(
                {'error': 'У мастера не указаны координаты'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        master_lat = float(master.latitude)
        master_long = float(master.longitude)
        
        # Получаем заказы без назначенного мастера
        # master=null И masters пустой (ManyToMany)
        from django.db.models import Count
        
        orders = Order.objects.annotate(
            masters_count=Count('masters')
        ).filter(
            master__isnull=True,
            masters_count=0,
            latitude__isnull=False,
            longitude__isnull=False
        )
        
        # Применяем дополнительные фильтры
        category_filter = request.query_params.get('category')
        location_filter = request.query_params.get('location')
        car_category_filter = request.query_params.get('car_category')
        priority_filter = request.query_params.get('priority')
        
        # Smart фильтр по категории проблемы (Тип проблемы)
        if category_filter:
            try:
                from apps.categories.models import Category
                category_id = int(category_filter)
                category = Category.objects.get(id=category_id)
                
                orders = apply_order_category_filter(orders, category_id)
                    
            except Category.DoesNotExist:
                pass
            except (ValueError, TypeError):
                pass
        
        # Фильтр по району (location)
        if location_filter:
            orders = orders.filter(location__icontains=location_filter)
        
        # Smart фильтр по типу ТС (car_category)
        if car_category_filter:
            try:
                from apps.categories.models import Category
                car_cat_id = int(car_category_filter)
                car_category = Category.objects.get(id=car_cat_id)
                
                # Прямой фильтр по ID категории машины
                orders = orders.filter(car__category__id=car_cat_id)
                
            except Category.DoesNotExist:
                pass
            except (ValueError, TypeError):
                pass
        
        # Фильтр по приоритету
        if priority_filter:
            orders = orders.filter(priority=priority_filter)
        
        # Убираем дубликаты после фильтров
        orders = orders.distinct()
        
        # Вычисляем расстояние и фильтруем по радиусу
        filtered_orders = []
        for order in orders:
            distance = self.calculate_distance(
                master_lat, master_long,
                float(order.latitude), float(order.longitude)
            )
            
            if distance <= radius:
                # Добавляем расстояние как атрибут
                order.distance = round(distance, 2)
                filtered_orders.append(order)
        
        # Сортируем по расстоянию (ближайшие сначала)
        filtered_orders.sort(key=lambda x: x.distance)
        
        # Применяем пагинацию
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(filtered_orders, request)
        if page is not None:
            serializer = OrderSerializer(page, many=True, context={'request': request})
            return paginator.get_paginated_response(serializer.data)
        
        serializer = OrderSerializer(filtered_orders, many=True, context={'request': request})
        return Response(serializer.data)


class AddServicesToOrderView(APIView):
    """
    API для добавления услуг к заказу
    """
    permission_classes = [IsAuthenticated]
    
    @extend_schema(
        summary="Добавить услуги к заказу",
        description="""
## Описание
Добавляет выбранные услуги мастера к заказу.

## Request Body
- `order_id`: ID заказа
- `services_list`: Список ID услуг мастера (MasterServiceItems)
- `discount`: Скидка на заказ (необязательно, по умолчанию 0.00)

## Пример запроса:
```json
{
  "order_id": 5,
  "services_list": [1, 2, 3, 4, 5],
  "discount": 150.00
}
```

## Response
Возвращает список добавленных услуг с полной информацией о каждой услуге.
        """,
        tags=['Orders (Driver) · Services'],
        request=AddServicesToOrderSerializer,
        responses={
            201: OrderServiceSerializer(many=True),
            400: {
                'type': 'object',
                'properties': {
                    'error': {'type': 'string'}
                },
                'examples': {
                    'application/json': {
                        'example': {'error': 'Заказ с ID 999 не найден'}
                    }
                }
            },
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def post(self, request):
        """Добавить услуги к заказу"""
        serializer = AddServicesToOrderSerializer(data=request.data)
        
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        order_id = serializer.validated_data['order_id']
        services_list = serializer.validated_data['services_list']
        discount = serializer.validated_data.get('discount', 0.00)
        replace = bool(request.data.get('replace') or request.data.get('replace_services'))
        
        # Получаем заказ
        try:
            order = Order.objects.get(id=order_id)
        except Order.DoesNotExist:
            return Response(
                {'error': f'Заказ с ID {order_id} не найден'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Обновляем скидку в заказе
        order.discount = discount
        order.save(update_fields=['discount', 'updated_at'])

        if replace:
            OrderService.objects.filter(order=order).delete()
        
        # Создаем связи OrderService
        from apps.master.models import MasterServiceItems
        created_services = []
        
        for service_id in services_list:
            try:
                service_item = MasterServiceItems.objects.get(id=service_id)
                # Используем get_or_create чтобы избежать дубликатов
                order_service, created = OrderService.objects.get_or_create(
                    order=order,
                    master_service_item=service_item
                )
                created_services.append(order_service)
            except MasterServiceItems.DoesNotExist:
                continue
        
        # Сериализуем результат
        result_serializer = OrderServiceSerializer(created_services, many=True)
        total = None
        try:
            total = str(compute_order_services_total(order))
        except Exception:
            total = None

        # push -> order owner
        _safe_push(
            order.user,
            title='Услуги обновлены' if replace else 'Услуги добавлены',
            body=(
                f'Заказ №{order.id}: состав услуг обновлён.'
                + (f' Итого: {total} ₽.' if total else ' Проверьте итоговую стоимость.')
            ),
            data={
                'type': 'order_services_added',
                'order_id': str(order.id),
                'total': total or '',
            },
        )
        return Response(
            {
                'services': result_serializer.data,
                'total': total,
                'replaced': replace,
            },
            status=status.HTTP_201_CREATED,
        )


class MasterServicesListView(APIView):
    """
    API для получения услуг мастера
    """
    permission_classes = [IsAuthenticated]
    
    @extend_schema(
        summary="Получить услуги мастера",
        description="""
## Описание
Возвращает список всех услуг (MasterServiceItems) для указанного мастера.
Формат ответа аналогичен формату в detail мастера.

## Параметры
- `master_id`: ID мастера (обязательный)

## Пример запроса:
```
GET /api/order/services-list/?master_id=5
```

## Response
Возвращает список услуг мастера с полной информацией:
- ID услуги
- Название
- Цена (от - до)
- Категория
- Мастер
        """,
        tags=['Orders (Driver) · Services'],
        parameters=[
            OpenApiParameter(
                name='master_id',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='ID мастера',
                required=True
            ),
        ],
        responses={
            200: {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {
                        'id': {'type': 'integer'},
                        'name': {'type': 'string'},
                        'price_from': {'type': 'number'},
                        'price_to': {'type': 'number'},
                        'category': {'type': 'object'},
                        'master_service': {'type': 'integer'},
                    }
                },
                'example': [
                    {
                        'id': 1,
                        'name': 'Замена масла',
                        'price_from': 1000.0,
                        'price_to': 2000.0,
                        'category': {
                            'id': 1,
                            'name': 'Ремонт двигателя'
                        },
                        'master_service': 5
                    }
                ]
            },
            400: {
                'type': 'object',
                'properties': {'error': {'type': 'string'}},
                'example': {'error': 'Параметр master_id обязателен'}
            },
            404: {
                'type': 'object',
                'properties': {'error': {'type': 'string'}},
                'example': {'error': 'Мастер не найден'}
            },
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def get(self, request):
        """Получить услуги мастера"""
        master_id = request.query_params.get('master_id')
        
        if not master_id:
            return Response(
                {'error': 'Параметр master_id обязателен'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            master_id = int(master_id)
        except ValueError:
            return Response(
                {'error': 'Неверный формат master_id'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Проверяем существование мастера
        try:
            master = Master.objects.get(id=master_id)
        except Master.DoesNotExist:
            return Response(
                {'error': 'Мастер не найден'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Получаем все MasterServiceItems для этого мастера
        from apps.master.models import MasterServiceItems, MasterService
        from apps.master.serializers import MasterServiceItemsSerializer
        
        # Находим все MasterService для этого мастера
        master_services = MasterService.objects.filter(master=master)
        
        # Получаем все items этих services
        service_items = MasterServiceItems.objects.filter(
            master_service__in=master_services
        ).select_related('category', 'master_service')
        
        # Сериализуем
        serializer = MasterServiceItemsSerializer(service_items, many=True)
        return Response(serializer.data)


class AddMastersToOrderView(APIView):
    """
    API для добавления мастеров к заказу
    """
    permission_classes = [IsAuthenticated]
    
    @extend_schema(
        summary="Добавить мастеров к заказу",
        description="""
## Описание
Добавляет выбранных пользователей-мастеров к заказу.
Эти мастера будут назначены на заказ и получат уведомление.

## Request Body
- `order_id`: ID заказа (обязательно)
- `master_ids`: Список ID пользователей-мастеров [1, 2, 3, ...] (обязательно)

## Пример запроса:
```json
{
  "order_id": 5,
  "master_ids": [1, 2, 3]
}
```

## Response
Возвращает обновленный заказ со списком назначенных мастеров.

## 🎯 Когда использовать?
- Когда нужно назначить несколько мастеров на один заказ
- Когда мастер хочет делегировать заказ своим сотрудникам
- Для командной работы над сложным заказом
        """,
        tags=['Orders (Master) · Team'],
        request=AddMastersToOrderSerializer,
        responses={
            200: OrderSerializer,
            400: {
                'type': 'object',
                'properties': {'error': {'type': 'string'}},
                'example': {'error': 'Заказ с ID 999 не найден'}
            },
            404: {
                'type': 'object',
                'properties': {'error': {'type': 'string'}},
                'example': {'error': 'Заказ не найден'}
            },
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        }
    )
    def post(self, request):
        """Добавить мастеров к заказу"""
        serializer = AddMastersToOrderSerializer(data=request.data)
        
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        order_id = serializer.validated_data['order_id']
        master_ids = serializer.validated_data['master_ids']
        set_executor = bool(
            request.data.get('set_executor')
            or request.data.get('as_executor')
            or request.query_params.get('set_executor')
        )
        
        # Получаем заказ
        try:
            order = Order.objects.get(id=order_id)
        except Order.DoesNotExist:
            return Response(
                {'error': f'Заказ с ID {order_id} не найден'},
                status=status.HTTP_404_NOT_FOUND
            )

        if not _user_operates_order(request.user, order):
            return Response(
                {'error': 'Этот заказ назначен другому мастеру'},
                status=status.HTTP_403_FORBIDDEN,
            )
        
        # Добавляем мастеров к заказу (ManyToMany)
        for master_id in master_ids:
            try:
                user = User.objects.get(id=master_id)
                order.masters.add(user)
                _safe_push(
                    user,
                    title='Назначение на заказ',
                    body=f'Вы назначены исполнителем по заказу №{order.id}. Откройте заказ для деталей.',
                    data={'type': 'order_master_added', 'order_id': str(order.id)},
                )
            except User.DoesNotExist:
                continue

        if set_executor and master_ids:
            executor_id = master_ids[0]
            try:
                executor = User.objects.get(id=executor_id)
            except User.DoesNotExist:
                return Response(
                    {'error': 'Исполнитель не найден'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            order.assigned_employee = executor
            order.masters.add(executor)
            order.save(update_fields=['assigned_employee', 'updated_at'])
        
        # Возвращаем обновленный заказ
        order.refresh_from_db()
        result_serializer = OrderSerializer(order, context={'request': request})
        return Response(result_serializer.data, status=status.HTTP_200_OK)
