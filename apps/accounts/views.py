import uuid
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiExample
from drf_spectacular.types import OpenApiTypes
from .serializers import (
    PhoneNumberSerializer,
    IdentifierSerializer,
    SMSVerificationSerializer,
    UserSerializer,
    TokenResponseSerializer,
    SMSResponseSerializer,
    UserDetailsSerializer,
    UserUpdateSerializer,
    FAQSerializer,
    TelegramChatIdSerializer,
    SbpBalanceQrSerializer,
    SbpWebhookSerializer,
    SbpConfirmByTrxSerializer,
    AlfaOrderStatusExtendedSerializer,
    OwnerTopUpMasterBalanceSerializer,
    MasterWithdrawSerializer,
)
from .services import SMSService
from .models import CustomUser, FAQ, SbpPaymentIntent, UserBalance, AlfaSbpTemplateSnapshot
from .models import PaymentTransaction, PaymentKind, PaymentStatus
from .models import UserDevice
from .models import MasterAvailableBalance, MasterWithdrawalRequest, MasterWithdrawalStatus
from apps.order.permissions import IsMaster
from .alfa_orders import post_order_status_extended, is_paid_status
from .robokassa import (
    BALANCE_INV_OFFSET,
    TOPUP_INV_OFFSET,
    RobokassaConfigError,
    build_payment_url,
    format_out_sum,
    signature_matches,
    sign_result,
)
from .alfa_sbp_templates import (
    post_template_json,
    alfa_sbp_templates_configured,
    alfa_sbp_gateway_ready,
    alfa_template_gateway_failed,
)


class HealthCheckView(APIView):
    """Test endpoint for checking CORS and server status"""
    permission_classes = [AllowAny]
    
    @extend_schema(
        summary="Health check endpoint",
        description="Simple endpoint to test CORS and server connectivity",
        tags=['System'],
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'status': {'type': 'string'},
                    'message': {'type': 'string'},
                    'cors_enabled': {'type': 'boolean'}
                }
            }
        }
    )
    def get(self, request):
        """Health check"""
        return Response({
            'status': 'ok',
            'message': 'Server is running',
            'cors_enabled': True,
            'method': 'GET'
        }, status=status.HTTP_200_OK)
    
    def post(self, request):
        """Health check POST"""
        return Response({
            'status': 'ok',
            'message': 'Server is running',
            'cors_enabled': True,
            'method': 'POST',
            'data_received': request.data
        }, status=status.HTTP_200_OK)


class LoginView(APIView):
    """
    Вход по email или номеру телефона (отправка SMS кода)
    """
    permission_classes = [AllowAny]
    
    @extend_schema(
        summary="Отправка кода подтверждения",
        description="Отправка 4-значного кода подтверждения на номер телефона (SMS) или email. Если пользователь не найден, создается новый пользователь автоматически. Параметр 'role' (Driver, Master или Owner) обязателен.",
        request=IdentifierSerializer,
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': True},
                    'message': {'type': 'string', 'example': 'Код подтверждения отправлен на email'},
                    'identifier': {'type': 'string', 'example': 'user@example.com'},
                    'identifier_type': {'type': 'string', 'example': 'email'},
                    'phone': {'type': 'string', 'example': '998901234567', 'description': 'Номер телефона (только для phone)'},
                    'email': {'type': 'string', 'example': 'user@example.com', 'description': 'Email адрес (только для email)'},
                    'user_exists': {'type': 'boolean', 'example': True},
                    'sms_code': {'type': 'string', 'example': '1234', 'description': 'SMS код подтверждения'}
                }
            },
            400: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': False},
                    'errors': {'type': 'object'}
                }
            },
            500: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': False},
                    'error': {'type': 'string'}
                }
            }
        },
        tags=['Authentication']
    )
    def post(self, request):
        """Вход - отправка кода подтверждения на телефон или email"""
        serializer = IdentifierSerializer(data=request.data, context={'request': request})
        
        if not serializer.is_valid():
            return Response({
                'success': False,
                'errors': serializer.errors
            }, status=status.HTTP_400_BAD_REQUEST)
        
        identifier_data = serializer.validated_data['identifier']
        identifier = identifier_data['value']
        identifier_type = identifier_data['type']
        role = serializer.validated_data.get('role')
        
        # Отправка кода через SMS сервис
        result = SMSService.send_sms_code(identifier, identifier_type, role)
        
        if result['success']:
            # Добавление информации о существовании пользователя
            response_data = {
                'success': True,
                'message': result['message'],
                'identifier': result['identifier'],
                'identifier_type': result['identifier_type'],
                'phone': result.get('phone'),
                'email': result.get('email'),
                'user_exists': result.get('user_exists', False),
                'sms_code': result.get('sms_code')  # Добавляем SMS код в response
            }
            return Response(response_data, status=result['status_code'])
        else:
            return Response({
                'success': False,
                'error': result['error']
            }, status=result['status_code'])


class CheckSMSCodeView(APIView):
    """
    Проверка SMS кода и выдача токена
    """
    permission_classes = [AllowAny]
    
    @extend_schema(
        summary="Проверка SMS кода",
        description="Проверка SMS кода и получение JWT токена. Параметр 'role' (Driver, Master или Owner) обязателен.",
        request=SMSVerificationSerializer,
        responses={
            200: TokenResponseSerializer,
            400: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': False},
                    'errors': {'type': 'object'},
                    'error': {'type': 'string'}
                }
            },
            500: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': False},
                    'error': {'type': 'string'}
                }
            }
        },
        tags=['Authentication']
    )
    def post(self, request):
        """Проверка SMS кода"""
        serializer = SMSVerificationSerializer(data=request.data, context={'request': request})
        
        if not serializer.is_valid():
            return Response({
                'success': False,
                'errors': serializer.errors
            }, status=status.HTTP_400_BAD_REQUEST)
        
        identifier_data = serializer.validated_data['identifier']
        identifier = identifier_data['value']
        identifier_type = identifier_data['type']
        sms_code = serializer.validated_data['sms_code']
        role = serializer.validated_data.get('role')
        
        # Проверка кода через SMS сервис
        result = SMSService.verify_sms_code(identifier, sms_code, identifier_type, role)
        
        if result['success']:
            # Сериализация данных пользователя
            user_serializer = UserSerializer(result['user'], context={'request': request})
            
            bonus = None
            try:
                from .fake_payments import grant_welcome_bonus_if_needed
                bonus = grant_welcome_bonus_if_needed(result['user'])
            except Exception:
                import logging
                logging.getLogger(__name__).exception('welcome bonus on login failed')
                bonus = None

            response_data = {
                'success': True,
                'message': result['message'],
                'user': user_serializer.data,
                'user_created': result.get('user_created', False),
                'tokens': result['tokens']
            }
            if bonus:
                response_data['welcome_bonus'] = bonus
                # Refresh serialized balance after bonus credit.
                response_data['user'] = UserSerializer(
                    result['user'], context={'request': request}
                ).data
            
            return Response(response_data, status=result['status_code'])
        else:
            return Response({
                'success': False,
                'error': result['error']
            }, status=result['status_code'])


class UserDeviceListCreateView(APIView):
    """
    User device tokenlar: create va shu usernikilarni list qilish.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary='User Device: список устройств',
        description='Возвращает список device-токенов текущего пользователя (для push-уведомлений).',
        tags=['User Device'],
        responses={200: {"type": "array", "items": {"type": "object"}}},
    )
    def get(self, request):
        from .serializers import UserDeviceSerializer
        qs = UserDevice.objects.filter(user=request.user).order_by('-updated_at')
        return Response(UserDeviceSerializer(qs, many=True).data)

    @extend_schema(
        summary='User Device: добавить/обновить устройство',
        description='Создаёт устройство или обновляет существующее по паре (user, device_token).',
        tags=['User Device'],
        request={"application/json": {"type": "object"}},
        responses={201: {"type": "object"}, 400: {"type": "object"}},
    )
    def post(self, request):
        from .serializers import UserDeviceSerializer
        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        # App historically sent "Android"/"iOS"; DB choices are lowercase.
        raw_type = str(data.get('device_type') or UserDevice.DEVICE_ANDROID).strip().lower()
        if raw_type in ('iphone', 'ipad'):
            raw_type = UserDevice.DEVICE_IOS
        if raw_type not in {
            UserDevice.DEVICE_ANDROID,
            UserDevice.DEVICE_IOS,
            UserDevice.DEVICE_WEB,
        }:
            raw_type = UserDevice.DEVICE_ANDROID
        data['device_type'] = raw_type
        serializer = UserDeviceSerializer(data=data, context={'request': request})
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        obj = UserDevice.objects.update_or_create(
            user=request.user,
            device_token=serializer.validated_data['device_token'],
            defaults={
                'device_type': serializer.validated_data.get('device_type') or UserDevice.DEVICE_ANDROID,
                'is_active': serializer.validated_data.get('is_active', True),
            },
        )[0]
        return Response(UserDeviceSerializer(obj).data, status=status.HTTP_201_CREATED)


class UserDeviceDetailView(APIView):
    """
    PUT update (full update) va PATCH is_active toggle.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary='User Device: to‘liq update (PUT)',
        description='device_token/device_type/is_active ni to‘liq yangilaydi (faqat o‘z device’ingiz).',
        tags=['User Device'],
        request={"application/json": {"type": "object"}},
        responses={200: {"type": "object"}, 400: {"type": "object"}, 404: {"type": "object"}},
    )
    def put(self, request, device_id: int):
        from .serializers import UserDeviceSerializer
        try:
            obj = UserDevice.objects.get(id=device_id, user=request.user)
        except UserDevice.DoesNotExist:
            return Response({'error': 'Device not found'}, status=status.HTTP_404_NOT_FOUND)

        serializer = UserDeviceSerializer(obj, data=request.data, partial=False, context={'request': request})
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        obj.device_token = serializer.validated_data['device_token']
        obj.device_type = serializer.validated_data.get('device_type') or obj.device_type
        obj.is_active = serializer.validated_data.get('is_active', obj.is_active)
        obj.save(update_fields=['device_token', 'device_type', 'is_active', 'updated_at'])
        return Response(UserDeviceSerializer(obj).data)

    @extend_schema(
        summary='User Device: faollikni o‘zgartirish (PATCH)',
        description='Faqat `is_active` maydonini true/false qilib o‘zgartiradi.',
        tags=['User Device'],
        request={"application/json": {"type": "object", "properties": {"is_active": {"type": "boolean"}}}},
        responses={200: {"type": "object"}, 400: {"type": "object"}, 404: {"type": "object"}},
    )
    def patch(self, request, device_id: int):
        try:
            obj = UserDevice.objects.get(id=device_id, user=request.user)
        except UserDevice.DoesNotExist:
            return Response({'error': 'Device not found'}, status=status.HTTP_404_NOT_FOUND)

        is_active = request.data.get('is_active')
        if is_active is None:
            return Response({'error': 'is_active is required'}, status=status.HTTP_400_BAD_REQUEST)
        if isinstance(is_active, bool):
            obj.is_active = is_active
        elif isinstance(is_active, str):
            obj.is_active = is_active.strip().lower() in ['1', 'true', 'yes', 'y', 'on']
        else:
            obj.is_active = bool(is_active)
        obj.save(update_fields=['is_active', 'updated_at'])
        from .serializers import UserDeviceSerializer
        return Response(UserDeviceSerializer(obj).data)


class SMSServiceStatusView(APIView):
    """
    Проверка статуса SMS сервиса и баланса
    """
    permission_classes = [AllowAny]
    
    @extend_schema(
        summary="Проверка статуса SMS сервиса",
        description="Проверка статуса SMS сервиса SMSC.ru и баланса",
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': True},
                    'service': {'type': 'string', 'example': 'SMSC.ru'},
                    'balance': {'type': 'number', 'example': 150.50},
                    'currency': {'type': 'string', 'example': 'RUB'},
                    'status': {'type': 'string', 'example': 'active'}
                }
            },
            400: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': False},
                    'error': {'type': 'string'}
                }
            }
        },
        tags=['SMS Service']
    )
    def get(self, request):
        """Проверка статуса SMS сервиса"""
        balance_info = SMSService.check_smsc_balance()
        
        if balance_info['success']:
            return Response({
                'success': True,
                'service': 'SMSC.ru',
                'balance': balance_info['balance'],
                'currency': balance_info['currency'],
                'status': 'active' if balance_info['balance'] > 0 else 'low_balance'
            }, status=status.HTTP_200_OK)
        else:
            return Response({
                'success': False,
                'error': balance_info['error']
            }, status=status.HTTP_400_BAD_REQUEST)


class UserDetailsView(APIView):
    """
    Получение и обновление информации о текущем пользователе
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]
    
    @extend_schema(
        summary="Получение информации о пользователе",
        description="Получение детальной информации о текущем авторизованном пользователе",
        responses={
            200: UserDetailsSerializer,
            401: {
                'type': 'object',
                'properties': {
                    'detail': {'type': 'string', 'example': 'Authentication credentials were not provided.'}
                }
            }
        },
        tags=['User Profile']
    )
    def get(self, request):
        """Получение информации о текущем пользователе"""
        user = request.user
        try:
            from .fake_payments import grant_welcome_bonus_if_needed
            grant_welcome_bonus_if_needed(user)
        except Exception:
            import logging
            logging.getLogger(__name__).exception('welcome bonus on profile failed')
        serializer = UserDetailsSerializer(user, context={'request': request})
        return Response({
            'success': True,
            'user': serializer.data
        }, status=status.HTTP_200_OK)
    
    @extend_schema(
        summary="Обновление информации о пользователе",
        description="Обновление информации о текущем пользователе. Поддерживает обновление всех полей, включая avatar (файл) и роль (группу).",
        request=UserUpdateSerializer,
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': True},
                    'message': {'type': 'string', 'example': 'Информация о пользователе успешно обновлена'},
                    'user': {'type': 'object'}
                }
            },
            400: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': False},
                    'errors': {'type': 'object'}
                }
            },
            401: {
                'type': 'object',
                'properties': {
                    'detail': {'type': 'string', 'example': 'Authentication credentials were not provided.'}
                }
            }
        },
        tags=['User Profile']
    )
    def put(self, request):
        """Полное обновление информации о пользователе"""
        user = request.user
        serializer = UserUpdateSerializer(user, data=request.data, partial=False, context={'request': request})
        
        if serializer.is_valid():
            serializer.save()
            # Возвращаем обновленные данные через UserDetailsSerializer
            detail_serializer = UserDetailsSerializer(user, context={'request': request})
            return Response({
                'success': True,
                'message': 'Информация о пользователе успешно обновлена',
                'user': detail_serializer.data
            }, status=status.HTTP_200_OK)
        
        return Response({
            'success': False,
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)
    
    @extend_schema(
        summary="Частичное обновление информации о пользователе",
        description="Частичное обновление информации о текущем пользователе. Можно обновить только нужные поля. Поддерживает avatar (файл) и роль (группу).",
        request=UserUpdateSerializer,
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': True},
                    'message': {'type': 'string', 'example': 'Информация о пользователе успешно обновлена'},
                    'user': {'type': 'object'}
                }
            },
            400: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': False},
                    'errors': {'type': 'object'}
                }
            },
            401: {
                'type': 'object',
                'properties': {
                    'detail': {'type': 'string', 'example': 'Authentication credentials were not provided.'}
                }
            }
        },
        tags=['User Profile']
    )
    def patch(self, request):
        """Частичное обновление информации о пользователе"""
        user = request.user
        serializer = UserUpdateSerializer(user, data=request.data, partial=True, context={'request': request})
        
        if serializer.is_valid():
            serializer.save()
            # Возвращаем обновленные данные через UserDetailsSerializer
            detail_serializer = UserDetailsSerializer(user, context={'request': request})
            return Response({
                'success': True,
                'message': 'Информация о пользователе успешно обновлена',
                'user': detail_serializer.data
            }, status=status.HTTP_200_OK)
        
        return Response({
            'success': False,
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


class FAQListView(APIView):
    """
    Получение списка всех FAQ (часто задаваемых вопросов)
    """
    permission_classes = [AllowAny]
    
    @extend_schema(
        summary="Получение списка FAQ",
        description="Получение списка всех активных FAQ. Доступно без авторизации.",
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': True},
                    'count': {'type': 'integer', 'example': 5},
                    'faqs': {
                        'type': 'array',
                        'items': {
                            'type': 'object',
                            'properties': {
                                'id': {'type': 'integer', 'example': 1},
                                'question': {'type': 'string', 'example': 'Как зарегистрироваться в системе?'},
                                'answer': {'type': 'string', 'example': 'Для регистрации...'},
                                'order': {'type': 'integer', 'example': 1},
                                'created_at': {'type': 'string', 'format': 'date-time'},
                                'updated_at': {'type': 'string', 'format': 'date-time'}
                            }
                        }
                    }
                }
            }
        },
        tags=['FAQ']
    )
    def get(self, request):
        """Получение всех активных FAQ"""
        faqs = FAQ.objects.filter(is_active=True)
        serializer = FAQSerializer(faqs, many=True, context={'request': request})
        
        return Response({
            'success': True,
            'count': faqs.count(),
            'faqs': serializer.data
        }, status=status.HTTP_200_OK)



class UpdateTelegramChatIdView(APIView):
    """
    API для обновления Telegram Chat ID пользователя
    """
    permission_classes = [IsAuthenticated]
    
    @extend_schema(
        summary="Обновить Telegram Chat ID",
        description="Обновляет Telegram Chat ID текущего пользователя для получения SMS",
        request=TelegramChatIdSerializer,
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': True},
                    'message': {'type': 'string', 'example': 'Telegram Chat ID успешно обновлен'}
                }
            },
            400: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': False},
                    'errors': {'type': 'object'}
                }
            },
            401: {'type': 'object', 'properties': {'detail': {'type': 'string'}}}
        },
        tags=['User Profile']
    )
    def post(self, request):
        """Обновление Telegram Chat ID"""
        serializer = TelegramChatIdSerializer(data=request.data, context={'request': request})
        
        if not serializer.is_valid():
            return Response({
                'success': False,
                'errors': serializer.errors
            }, status=status.HTTP_400_BAD_REQUEST)
        
        chat_id = serializer.validated_data['chat_id']
        
        # Обновляем Chat ID пользователя
        request.user.telegram_chat_id = chat_id
        request.user.save()
        
        return Response({
            'success': True,
            'message': 'Telegram Chat ID успешно обновлен'
        }, status=status.HTTP_200_OK)


class UserDetailsByIdView(APIView):
    """
    Получение информации о пользователе по ID
    """
    permission_classes = [AllowAny]
    
    @extend_schema(
        summary="Получить информацию о пользователе по ID",
        description="""
## Получить детальную информацию о пользователе

Возвращает полную информацию о пользователе по его ID.
Этот endpoint может использоваться для:
- Просмотра профиля мастера
- Получения информации о водителе
- Просмотра рейтинга и отзывов пользователя

## Response включает:
- Основную информацию (имя, email, телефон)
- Роли пользователя (Driver, Master)
- Баланс (если есть)
- Рейтинг и отзывы (для мастеров)
- Статистику (количество заказов, рекомендации)

## Примеры использования:

**Просмотр мастера:**
```
GET /api/auth/user/5/
```

**Просмотр водителя:**
```
GET /api/auth/user/10/
```
        """,
        parameters=[
            OpenApiParameter(
                name='user_id',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                description='ID пользователя',
                required=True
            )
        ],
        responses={
            200: UserDetailsSerializer,
            404: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean', 'example': False},
                    'error': {'type': 'string', 'example': 'Пользователь не найден'}
                }
            }
        },
        tags=['User Profile']
    )
    def get(self, request, user_id):
        """Получение информации о пользователе по ID"""
        try:
            user = CustomUser.objects.get(id=user_id)
        except CustomUser.DoesNotExist:
            return Response({
                'success': False,
                'error': 'Пользователь не найден'
            }, status=status.HTTP_404_NOT_FOUND)
        
        serializer = UserDetailsSerializer(user, context={'request': request})
        return Response({
            'success': True,
            'user': serializer.data
        }, status=status.HTTP_200_OK)


class SbpBalanceQrView(APIView):
    """
    POST: тело `{ "price": "1000.00" }` — пополнение кошелька через Robokassa.
    Ответ: form_url / pay_url (одна и та же ссылка) + intent_id для polling.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary='Пополнение баланса (Robokassa)',
        description=(
            'Минимум 1000 ₽. Создаётся Robokassa form_url. '
            'После оплаты Result URL зачисляет UserBalance; статус: GET .../sbp-intent/{id}/.'
        ),
        request=SbpBalanceQrSerializer,
        tags=['Payments'],
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean'},
                    'price': {'type': 'string'},
                    'pay_url': {'type': 'string'},
                    'form_url': {'type': 'string'},
                    'intent_id': {'type': 'string', 'format': 'uuid'},
                    'note': {'type': 'string'},
                },
            },
            400: {'type': 'object'},
            503: {'type': 'object'},
        },
    )
    def post(self, request):
        ser = SbpBalanceQrSerializer(data=request.data)
        if not ser.is_valid():
            return Response({'success': False, 'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)

        price = ser.validated_data['price']
        intent = SbpPaymentIntent.objects.create(
            user=request.user,
            amount=price,
            status=SbpPaymentIntent.STATUS_PENDING,
        )
        tx = PaymentTransaction.objects.create(
            kind=PaymentKind.BALANCE_TOPUP,
            status=PaymentStatus.PENDING,
            initiated_by=request.user,
            beneficiary=request.user,
            amount=price,
            intent=intent,
        )
        from .fake_payments import credit_wallet_intent, payments_are_fake
        if payments_are_fake():
            credit_wallet_intent(intent, bank_reference=f'fake_topup:{tx.id}')
            bal = UserBalance.get_or_create_balance(request.user)
            return Response(
                {
                    'success': True,
                    'fake': True,
                    'paid': True,
                    'status': 'completed',
                    'intent_id': str(intent.id),
                    'price': str(price),
                    'balance': str(bal.amount),
                    'pay_url': '',
                    'form_url': '',
                    'note': 'Демо-режим: сумма сразу зачислена на баланс.',
                },
                status=status.HTTP_200_OK,
            )
        inv_id = BALANCE_INV_OFFSET + int(tx.id)
        out_sum = format_out_sum(price)
        try:
            form_url = build_payment_url(
                out_sum=out_sum,
                inv_id=inv_id,
                description=f'Пополнение баланса CheckAvto #{request.user.id}',
                shp={'Shp_wallet': str(tx.id)},
            )
        except RobokassaConfigError as exc:
            tx.delete()
            intent.delete()
            return Response({'success': False, 'error': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        tx.alfa_order_number = str(inv_id)
        tx.form_url = form_url
        tx.save(update_fields=['alfa_order_number', 'form_url', 'updated_at'])

        return Response(
            {
                'success': True,
                'intent_id': str(intent.id),
                'price': str(price),
                'pay_url': form_url,
                'form_url': form_url,
                'alfa_order_number': str(inv_id),
                'note': 'Оплата через Robokassa. Откройте form_url / pay_url.',
            },
            status=status.HTTP_200_OK,
        )


def _sync_order_payment_paid(intent) -> None:
    """Если intent привязан к заказу — помечаем оплату заказа как paid."""
    if not intent:
        return
    from django.apps import apps

    Order = apps.get_model('order', 'Order')
    orders = list(Order.objects.filter(sbp_payment_intent_id=intent.pk).select_related('master'))
    Order.objects.filter(id__in=[o.id for o in orders]).update(payment_status='paid')

    try:
        from apps.accounts.master_payouts import credit_master_when_order_paid

        credit_master_when_order_paid(intent)
    except Exception:
        pass

    # push -> order owner and master
    try:
        from apps.accounts.push import send_push_to_user
    except Exception:
        send_push_to_user = None

    if send_push_to_user:
        for order in orders:
            try:
                send_push_to_user(
                    user=order.user,
                    title='Оплата прошла успешно',
                    body=f'Заказ №{order.id}: оплата подтверждена. Спасибо!',
                    data={'type': 'order_payment_paid', 'order_id': str(order.id)},
                )
            except Exception:
                pass
            try:
                if order.master and getattr(order.master, 'user', None):
                    send_push_to_user(
                        user=order.master.user,
                        title='Оплата подтверждена',
                        body=f'Заказ №{order.id}: клиент оплатил заказ. Оплата подтверждена.',
                        data={'type': 'order_payment_paid', 'order_id': str(order.id)},
                    )
            except Exception:
                pass


def _sbp_webhook_secret(request) -> str:
    h = request.headers.get('X-Sbp-Webhook-Secret') or request.headers.get('X-Webhook-Secret')
    if h:
        return h.strip()
    auth = request.headers.get('Authorization') or ''
    if auth.startswith('Bearer '):
        return auth[7:].strip()
    return ''


class OwnerRobokassaView(APIView):
    """
    Одна Robokassa на владельца магазина (все его мастерские).
    GET — статус без секретов; PATCH — сохранить MerchantLogin / пароли.
    """

    permission_classes = [IsAuthenticated]

    def _owner_or_403(self, request):
        if not request.user.groups.filter(name='Owner').exists():
            return Response(
                {'error': 'Только владелец магазина (Owner) может подключать Robokassa'},
                status=status.HTTP_403_FORBIDDEN,
            )
        return None

    def _payload(self, user):
        login = (user.robokassa_merchant_login or '').strip()
        if not login:
            masked = ''
        elif len(login) <= 4:
            masked = '*' * len(login)
        else:
            masked = login[:2] + '*' * (len(login) - 4) + login[-2:]
        from .fake_payments import payments_are_fake
        fake = payments_are_fake()
        return {
            'payments_fake': fake,
            'robokassa_enabled': True if fake else bool(user.robokassa_enabled),
            'robokassa_connected': True if fake else bool(user.has_robokassa_credentials()),
            'robokassa_merchant_login_masked': masked or ('demo' if fake else ''),
            'robokassa_is_test': bool(user.robokassa_is_test),
            'robokassa_hash_alg': (user.robokassa_hash_alg or 'md5'),
            'result_url': 'https://admin.checkauto1986.ru/api/auth/balance/robokassa/result/',
            'note': (
                'Демо-режим: онлайн-оплата пока учебная. Кассу подключите позже.'
                if fake
                else (
                    'Деньги с оплаты заказов клиентами идут на ваш магазин Robokassa. '
                    'Пополнение баланса мастеров — отдельно, на CheckAuto.'
                )
            ),
        }

    def get(self, request):
        denied = self._owner_or_403(request)
        if denied:
            return denied
        return Response(self._payload(request.user), status=status.HTTP_200_OK)

    def patch(self, request):
        denied = self._owner_or_403(request)
        if denied:
            return denied
        user = request.user
        data = request.data if hasattr(request, 'data') else {}

        login = data.get('robokassa_merchant_login', None)
        if login is not None and str(login).strip():
            user.robokassa_merchant_login = str(login).strip()

        p1 = data.get('robokassa_password1', None)
        if p1 is not None and str(p1).strip():
            user.robokassa_password1 = str(p1).strip()

        p2 = data.get('robokassa_password2', None)
        if p2 is not None and str(p2).strip():
            user.robokassa_password2 = str(p2).strip()

        if 'robokassa_is_test' in data:
            user.robokassa_is_test = bool(data.get('robokassa_is_test'))
        if 'robokassa_hash_alg' in data and data.get('robokassa_hash_alg'):
            user.robokassa_hash_alg = str(data.get('robokassa_hash_alg')).strip().lower()

        enabled = data.get('robokassa_enabled', None)
        if enabled is not None:
            enabled = bool(enabled)
            from .fake_payments import payments_are_fake
            if enabled and not payments_are_fake() and not (
                (user.robokassa_merchant_login or '').strip()
                and (user.robokassa_password1 or '').strip()
                and (user.robokassa_password2 or '').strip()
            ):
                return Response(
                    {
                        'error': (
                            'Сначала укажите MerchantLogin, Пароль #1 и Пароль #2 '
                            'из кабинета Robokassa.'
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            user.robokassa_enabled = enabled

        user.save()
        # Mirror enabled flag onto owner's workshops for old clients reading master.robokassa_enabled
        try:
            from apps.master.models import Master
            Master.objects.filter(user=user).update(robokassa_enabled=user.robokassa_enabled)
        except Exception:
            pass

        return Response(
            {
                'success': True,
                'message': 'Robokassa владельца сохранена',
                **self._payload(user),
            },
            status=status.HTTP_200_OK,
        )

    def delete(self, request):
        """Отключить и удалить Robokassa владельца."""
        denied = self._owner_or_403(request)
        if denied:
            return denied
        user = request.user
        user.robokassa_enabled = False
        user.robokassa_merchant_login = ''
        user.robokassa_password1 = ''
        user.robokassa_password2 = ''
        user.robokassa_is_test = False
        user.robokassa_hash_alg = 'md5'
        user.save(update_fields=[
            'robokassa_enabled',
            'robokassa_merchant_login',
            'robokassa_password1',
            'robokassa_password2',
            'robokassa_is_test',
            'robokassa_hash_alg',
        ])
        try:
            from apps.master.models import Master
            Master.objects.filter(user=user).update(robokassa_enabled=False)
        except Exception:
            pass
        return Response(
            {
                'success': True,
                'message': 'Robokassa отключена и удалена',
                **self._payload(user),
            },
            status=status.HTTP_200_OK,
        )


class RobokassaResultView(APIView):
    """
    Robokassa Result URL. Javob aynan OK{InvId} bo'lishi kerak.
    Imzo Password #2 bilan tekshiriladi.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return self._handle(request)

    def post(self, request):
        return self._handle(request)

    def _handle(self, request):
        params = {}
        params.update(request.GET)
        params.update(request.POST)
        out_sum = (params.get("OutSum") or "").strip()
        inv_id = (params.get("InvId") or "").strip()
        signature = (params.get("SignatureValue") or "").strip()
        shp = {key: params.get(key) for key in params if str(key).startswith("Shp_")}

        if not out_sum or not inv_id or not signature:
            return HttpResponse("bad request", status=400, content_type="text/plain")

        # Order payments are signed with the workshop's Password#2; wallet/topup — platform.
        merchant = None
        order_for_sign = None
        if shp.get("Shp_order"):
            from django.apps import apps
            from apps.accounts.robokassa import merchant_from_master

            Order = apps.get_model("order", "Order")
            order_for_sign = (
                Order.objects.filter(pk=shp["Shp_order"])
                .select_related("master", "master__user", "sbp_payment_intent")
                .first()
            )
            if not order_for_sign or not order_for_sign.master_id:
                return HttpResponse("bad invoice", status=400, content_type="text/plain")
            try:
                merchant = merchant_from_master(
                    order_for_sign.master, require_enabled=False
                )
            except RobokassaConfigError as exc:
                return HttpResponse(str(exc), status=503, content_type="text/plain")

        try:
            expected = sign_result(out_sum, inv_id, shp, merchant=merchant)
        except RobokassaConfigError as exc:
            return HttpResponse(str(exc), status=503, content_type="text/plain")

        if not signature_matches(expected, signature):
            return HttpResponse("bad sign", status=400, content_type="text/plain")

        try:
            paid_amount = Decimal(out_sum.replace(",", ".")).quantize(Decimal("0.01"))
        except Exception:
            return HttpResponse("bad sum", status=400, content_type="text/plain")

        if shp.get("Shp_wallet"):
            return self._confirm_wallet(shp["Shp_wallet"], inv_id, paid_amount)
        if shp.get("Shp_topup"):
            return self._confirm_topup(shp["Shp_topup"], inv_id, paid_amount)
        if shp.get("Shp_order"):
            return self._confirm_order(
                shp["Shp_order"], inv_id, paid_amount, order=order_for_sign
            )
        return HttpResponse("bad invoice", status=400, content_type="text/plain")

    def _confirm_order(self, order_id, inv_id, paid_amount, order=None):
        """Оплата заказа: деньги на Robokassa мастерской, баланс клиента не трогаем."""
        from django.apps import apps

        if order is None:
            Order = apps.get_model("order", "Order")
            order = (
                Order.objects.filter(pk=order_id)
                .select_related("sbp_payment_intent")
                .first()
            )
        if not order or str(order.id) != str(inv_id):
            return HttpResponse("bad invoice", status=400, content_type="text/plain")
        intent = order.sbp_payment_intent
        if not intent or intent.amount.quantize(Decimal("0.01")) != paid_amount:
            return HttpResponse("bad sum", status=400, content_type="text/plain")

        if intent.status != SbpPaymentIntent.STATUS_COMPLETED:
            intent.status = SbpPaymentIntent.STATUS_COMPLETED
            intent.completed_at = timezone.now()
            intent.bank_reference = f"robokassa:{inv_id}"
            intent.save(update_fields=["status", "completed_at", "bank_reference"])
        PaymentTransaction.objects.filter(intent=intent, status=PaymentStatus.PENDING).update(
            status=PaymentStatus.PAID
        )
        _sync_order_payment_paid(intent)
        return HttpResponse(f"OK{inv_id}", content_type="text/plain")

    def _confirm_wallet(self, tx_id, inv_id, paid_amount):
        tx = PaymentTransaction.objects.filter(pk=tx_id, kind=PaymentKind.BALANCE_TOPUP).select_related("intent").first()
        if not tx or str(BALANCE_INV_OFFSET + int(tx.id)) != str(inv_id):
            return HttpResponse("bad invoice", status=400, content_type="text/plain")
        if tx.amount.quantize(Decimal("0.01")) != paid_amount:
            return HttpResponse("bad sum", status=400, content_type="text/plain")
        self._complete(tx.intent, paid_amount, f"robokassa:{inv_id}")
        return HttpResponse(f"OK{inv_id}", content_type="text/plain")

    def _confirm_topup(self, tx_id, inv_id, paid_amount):
        tx = PaymentTransaction.objects.filter(pk=tx_id, kind=PaymentKind.MASTER_TOPUP).select_related("intent").first()
        if not tx or str(TOPUP_INV_OFFSET + int(tx.id)) != str(inv_id):
            return HttpResponse("bad invoice", status=400, content_type="text/plain")
        if tx.amount.quantize(Decimal("0.01")) != paid_amount:
            return HttpResponse("bad sum", status=400, content_type="text/plain")
        self._complete(tx.intent, paid_amount, f"robokassa:{inv_id}")
        return HttpResponse(f"OK{inv_id}", content_type="text/plain")

    def _complete(self, intent, paid_amount, reference):
        if not intent:
            return
        code, obj = SbpPaymentIntent.complete_pending(
            intent.id,
            bank_reference=reference,
            expected_amount=paid_amount,
        )
        if code == "not_pending" and obj and obj.status == SbpPaymentIntent.STATUS_EXPIRED:
            SbpPaymentIntent.objects.filter(pk=obj.pk).update(status=SbpPaymentIntent.STATUS_PENDING)
            code, obj = SbpPaymentIntent.complete_pending(
                intent.id,
                bank_reference=reference,
                expected_amount=paid_amount,
            )
        if code in ("ok", "already_completed") and obj:
            PaymentTransaction.objects.filter(intent=obj, status=PaymentStatus.PENDING).update(
                status=PaymentStatus.PAID
            )
            _sync_order_payment_paid(obj)


class SbpIntentStatusView(APIView):
    """Статус намерения СБП (pending / completed) и баланс после оплаты."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary='Статус СБП-пополнения',
        tags=['Payments'],
        responses={
            200: {'type': 'object'},
            404: {'type': 'object'},
        },
    )
    def get(self, request, intent_id):
        intent = SbpPaymentIntent.objects.filter(pk=intent_id).first()
        if not intent:
            return Response(
                {'success': False, 'error': 'Намерение не найдено.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Доступ:
        # - владелец intent
        # - или любой пользователь, связанный с заказом, к которому привязан intent:
        #   driver (order.user), главный мастер (order.master.user), или мастер из списка order.masters
        allowed = intent.user_id == request.user.id
        order_id = None
        if not allowed:
            from django.apps import apps

            Order = apps.get_model('order', 'Order')
            order = (
                Order.objects.filter(sbp_payment_intent_id=intent.pk)
                .select_related('master', 'master__user')
                .first()
            )
            if order:
                order_id = order.id
                if order.user_id == request.user.id:
                    allowed = True
                elif order.master_id and getattr(order.master, 'user_id', None) == request.user.id:
                    allowed = True
                elif order.masters.filter(id=request.user.id).exists():
                    allowed = True

        if not allowed:
            return Response(
                {'success': False, 'error': 'Намерение не найдено.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        data = {
            'success': True,
            'intent_id': str(intent.id),
            'status': intent.status,
            'price': str(intent.amount),
            'created_at': intent.created_at.isoformat(),
        }
        if order_id is not None:
            data['order_id'] = order_id
        if intent.completed_at:
            data['completed_at'] = intent.completed_at.isoformat()
        # Баланс показываем только владельцу intent (Driver),
        # чтобы мастер не видел баланс пользователя.
        if intent.status == SbpPaymentIntent.STATUS_COMPLETED and intent.user_id == request.user.id:
            data['balance'] = str(UserBalance.get_or_create_balance(request.user).amount)
        return Response(data, status=status.HTTP_200_OK)


class SbpWebhookView(APIView):
    """
    Сервер-сервер: после фактической оплаты (или интеграции банка) зачислить баланс.
    Заголовок: X-Sbp-Webhook-Secret: <SBP_WEBHOOK_SECRET из .env>
    Тело JSON: { \"intent_id\": \"uuid\", \"amount\": \"1000.00\" (опционально), \"bank_reference\": \"\" }
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary='Webhook: подтвердить СБП-оплату',
        description='Не для Swagger: передавайте секрет в заголовке X-Sbp-Webhook-Secret.',
        request=SbpWebhookSerializer,
        tags=['Payments'],
        responses={200: {'type': 'object'}, 400: {'type': 'object'}, 403: {'type': 'object'}, 503: {'type': 'object'}},
    )
    def post(self, request):
        expected = getattr(settings, 'SBP_WEBHOOK_SECRET', '').strip()
        if not expected:
            return Response(
                {'success': False, 'error': 'SBP_WEBHOOK_SECRET не задан в настройках.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if _sbp_webhook_secret(request) != expected:
            return Response({'success': False, 'error': 'Неверный секрет.'}, status=status.HTTP_403_FORBIDDEN)

        ser = SbpWebhookSerializer(data=request.data)
        if not ser.is_valid():
            return Response({'success': False, 'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)

        vid = ser.validated_data['intent_id']
        amt = ser.validated_data.get('amount')
        ref = ser.validated_data.get('bank_reference') or ''

        code, obj = SbpPaymentIntent.complete_pending(
            vid,
            bank_reference=ref,
            expected_amount=amt,
        )

        if code == 'not_found':
            return Response({'success': False, 'error': 'intent_id не найден'}, status=status.HTTP_404_NOT_FOUND)
        if code == 'amount_mismatch':
            return Response({'success': False, 'error': 'Сумма не совпадает с намерением'}, status=status.HTTP_400_BAD_REQUEST)
        if code == 'not_pending':
            return Response(
                {'success': False, 'error': 'Намерение не в статусе pending', 'status': obj.status if obj else None},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if code == 'already_completed':
            bal = UserBalance.get_or_create_balance(obj.user) if obj else None
            _sync_order_payment_paid(obj)
            return Response(
                {
                    'success': True,
                    'result': 'already_completed',
                    'intent_id': str(obj.id),
                    'balance': str(bal.amount) if bal else None,
                },
                status=status.HTTP_200_OK,
            )

        bal = UserBalance.get_or_create_balance(obj.user)
        _sync_order_payment_paid(obj)
        return Response(
            {
                'success': True,
                'result': 'completed',
                'intent_id': str(obj.id),
                'balance': str(bal.amount),
            },
            status=status.HTTP_200_OK,
        )


class SbpConfirmByTrxView(APIView):
    """
    Резервный API: подтвердить оплату по trx_id (из админки банка),
    когда банк не присылает наш intent_id.

    Это ручная привязка (через API):
    - ищем самый свежий pending intent по сумме (если amount передан)
    - иначе самый свежий pending intent вообще
    и помечаем completed с bank_reference=trx_id.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary='Confirm: СБП по TRX_ID (manual)',
        description='Ручное подтверждение по trx_id. Требует X-Sbp-Webhook-Secret как у webhook.',
        request=SbpConfirmByTrxSerializer,
        tags=['Payments'],
        responses={200: {'type': 'object'}, 400: {'type': 'object'}, 403: {'type': 'object'}, 404: {'type': 'object'}, 503: {'type': 'object'}},
    )
    def post(self, request):
        expected = getattr(settings, 'SBP_WEBHOOK_SECRET', '').strip()
        if not expected:
            return Response(
                {'success': False, 'error': 'SBP_WEBHOOK_SECRET не задан в настройках.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if _sbp_webhook_secret(request) != expected:
            return Response({'success': False, 'error': 'Неверный секрет.'}, status=status.HTTP_403_FORBIDDEN)

        ser = SbpConfirmByTrxSerializer(data=request.data)
        if not ser.is_valid():
            return Response({'success': False, 'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)

        trx_id = (ser.validated_data['trx_id'] or '').strip()
        amt = ser.validated_data.get('amount')

        qs = SbpPaymentIntent.objects.filter(status=SbpPaymentIntent.STATUS_PENDING).order_by('-created_at')
        if amt is not None:
            qs = qs.filter(amount=amt)

        intent = qs.first()
        if not intent:
            return Response(
                {'success': False, 'error': 'Подходящий pending intent не найден.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        code, obj = SbpPaymentIntent.complete_pending(
            intent.id,
            bank_reference=trx_id,
            expected_amount=amt,
        )
        if code == 'amount_mismatch':
            return Response({'success': False, 'error': 'Сумма не совпадает с намерением'}, status=status.HTTP_400_BAD_REQUEST)
        if code == 'not_pending':
            return Response({'success': False, 'error': 'Намерение не в статусе pending'}, status=status.HTTP_400_BAD_REQUEST)
        if code == 'not_found':
            return Response({'success': False, 'error': 'intent не найден'}, status=status.HTTP_404_NOT_FOUND)

        bal = UserBalance.get_or_create_balance(obj.user) if obj else None
        _sync_order_payment_paid(obj)
        return Response(
            {
                'success': True,
                'result': 'completed',
                'intent_id': str(obj.id),
                'trx_id': trx_id,
                'balance': str(bal.amount) if bal else None,
            },
            status=status.HTTP_200_OK,
        )


class AlfaGetOrderStatusExtendedView(APIView):
    """
    API: проверить оплату через Alfa acquiring метод getOrderStatusExtended.

    Если в запросе передан `intent_id`, и шлюз говорит что заказ оплачен,
    мы помечаем intent как completed (и order.payment_status=paid через _sync_order_payment_paid).
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary='Alfa: getOrderStatusExtended (check paid)',
        tags=['Payments'],
        request=AlfaOrderStatusExtendedSerializer,
        responses={200: {'type': 'object'}, 400: {'type': 'object'}, 502: {'type': 'object'}, 503: {'type': 'object'}},
    )
    def post(self, request):
        ser = AlfaOrderStatusExtendedSerializer(data=request.data)
        if not ser.is_valid():
            return Response({'success': False, 'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)

        alfa_order_id = ser.validated_data.get('alfa_order_id') or None
        alfa_order_number = ser.validated_data.get('alfa_order_number') or None
        intent_id = ser.validated_data.get('intent_id')
        amt = ser.validated_data.get('amount')

        gw = post_order_status_extended(order_id=alfa_order_id, order_number=alfa_order_number)
        if gw.get('error'):
            return Response({'success': False, 'gateway': gw}, status=status.HTTP_502_BAD_GATEWAY)

        paid = is_paid_status(gw)
        result: dict = {'success': True, 'paid': paid, 'gateway': gw}

        if paid and intent_id:
            code, obj = SbpPaymentIntent.complete_pending(
                intent_id,
                bank_reference=alfa_order_id or alfa_order_number or '',
                expected_amount=amt,
            )
            result['intent_update'] = {'code': code}
            if obj:
                result['intent_update']['intent_id'] = str(obj.id)
                result['intent_update']['status'] = obj.status
            if code in ('ok', 'already_completed'):
                _sync_order_payment_paid(obj)
                # If Owner is checking a master top-up — notify owner too (best-effort).
                try:
                    if request.user and request.user.is_authenticated and request.user.groups.filter(name='Owner').exists():
                        if obj and obj.user_id != request.user.id:
                            from apps.accounts.push import send_push_to_user
                            send_push_to_user(
                                user=request.user,
                                title='Пополнение выполнено',
                                body='Оплата прошла успешно. Баланс мастера пополнен.',
                                data={'type': 'master_balance_topup_paid', 'intent_id': str(obj.id)},
                            )
                except Exception:
                    pass

        return Response(result, status=status.HTTP_200_OK)


class OwnerTopUpMasterBalanceView(APIView):
    """
    Owner: открыть оплату (Robokassa form_url) для пополнения баланса мастера.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary='Owner: пополнить баланс мастера (Robokassa)',
        tags=['Owner Balance Top Up'],
        request=OwnerTopUpMasterBalanceSerializer,
        responses={200: {'type': 'object'}, 400: {'type': 'object'}, 403: {'type': 'object'}, 404: {'type': 'object'}},
    )
    def post(self, request):
        # Only Owner
        if not request.user.groups.filter(name='Owner').exists():
            return Response({'success': False, 'error': 'Доступно только для роли Owner.'}, status=status.HTTP_403_FORBIDDEN)

        ser = OwnerTopUpMasterBalanceSerializer(data=request.data)
        if not ser.is_valid():
            return Response({'success': False, 'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)

        master_id = ser.validated_data['master_id']
        price = ser.validated_data['price']

        from apps.master.models import Master
        try:
            master = Master.objects.select_related('user').get(id=master_id)
        except Master.DoesNotExist:
            return Response({'success': False, 'error': 'Мастер не найден.'}, status=status.HTTP_404_NOT_FOUND)

        # Create intent for master user (balance will be topped up for master)
        intent = SbpPaymentIntent.objects.create(
            user=master.user,
            amount=price,
            status=SbpPaymentIntent.STATUS_PENDING,
        )

        tx = PaymentTransaction.objects.create(
            kind=PaymentKind.MASTER_TOPUP,
            status=PaymentStatus.PENDING,
            initiated_by=request.user,
            beneficiary=master.user,
            amount=price,
            intent=intent,
            master=master,
        )
        from .fake_payments import credit_wallet_intent, payments_are_fake
        if payments_are_fake():
            credit_wallet_intent(intent, bank_reference=f'fake_master_topup:{tx.id}')
            bal = UserBalance.get_or_create_balance(master.user)
            return Response(
                {
                    'success': True,
                    'fake': True,
                    'paid': True,
                    'message': 'Демо-режим: баланс мастерской пополнен.',
                    'master_id': master.id,
                    'intent_id': str(intent.id),
                    'amount': str(price),
                    'balance': str(bal.amount),
                    'alfa_order_id': '',
                    'alfa_order_number': '',
                    'form_url': '',
                },
                status=status.HTTP_200_OK,
            )

        inv_id = TOPUP_INV_OFFSET + int(tx.id)
        out_sum = format_out_sum(price)
        try:
            form_url = build_payment_url(
                out_sum=out_sum,
                inv_id=inv_id,
                description=f'Пополнение баланса мастера #{master.id}',
                shp={'Shp_topup': str(tx.id)},
            )
        except RobokassaConfigError as exc:
            tx.delete()
            intent.delete()
            return Response({'success': False, 'error': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        tx.alfa_order_number = str(inv_id)
        tx.form_url = form_url
        tx.save(update_fields=['alfa_order_number', 'form_url', 'updated_at'])

        return Response(
            {
                'success': True,
                'message': 'Оплата создана. Перейдите по ссылке form_url и оплатите.',
                'master_id': master.id,
                'intent_id': str(intent.id),
                'amount': str(price),
                'alfa_order_id': '',
                'alfa_order_number': str(inv_id),
                'form_url': form_url,
            },
            status=status.HTTP_200_OK,
        )


class MasterAvailableBalanceView(APIView):
    """
    Доступный баланс мастера: суммы с оплаченных заказов (отдельно от UserBalance).
    """

    permission_classes = [IsAuthenticated, IsMaster]

    @extend_schema(
        summary='Master: доступный баланс (вывод)',
        description='Накопления после оплаты заказов клиентом. Заявки на вывод сразу уменьшают эту сумму.',
        tags=['Master Payouts'],
        responses={200: {'type': 'object', 'properties': {'available_amount': {'type': 'string'}}}},
    )
    def get(self, request):
        bal = MasterAvailableBalance.get_or_create_for(request.user)
        return Response({'available_amount': str(bal.amount)})


class MasterWithdrawalCreateView(APIView):
    """Мастер: создать заявку на вывод (сумма `price` сразу резервируется)."""

    permission_classes = [IsAuthenticated, IsMaster]

    @extend_schema(
        summary='Master: заявка на вывод средств',
        description=(
            'Передайте `price`. Сумма списывается с доступного баланса сразу. '
            'Админ в панели меняет статус: на рассмотрении → выплачено / отклонено. '
            'При отклонении сумма возвращается на доступный баланс.'
        ),
        tags=['Master Payouts'],
        request=MasterWithdrawSerializer,
        responses={201: {'type': 'object'}, 400: {'type': 'object'}, 403: {'type': 'object'}},
    )
    def post(self, request):
        ser = MasterWithdrawSerializer(data=request.data)
        if not ser.is_valid():
            return Response({'success': False, 'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)

        price = ser.validated_data['price']
        try:
            with transaction.atomic():
                ok, err = MasterAvailableBalance.try_reserve_for_withdrawal(request.user, price)
                if not ok:
                    return Response({'success': False, 'error': err}, status=status.HTTP_400_BAD_REQUEST)
                w = MasterWithdrawalRequest.objects.create(
                    master_user=request.user,
                    amount=price,
                    status=MasterWithdrawalStatus.PENDING,
                )
        except Exception:
            return Response(
                {'success': False, 'error': 'Не удалось создать заявку. Попробуйте позже.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        bal = MasterAvailableBalance.get_or_create_for(request.user)
        return Response(
            {
                'success': True,
                'id': w.id,
                'amount': str(w.amount),
                'status': w.status,
                'status_display': w.get_status_display(),
                'available_amount': str(bal.amount),
            },
            status=status.HTTP_201_CREATED,
        )


class MasterWithdrawalListView(APIView):
    """Мастер: список своих заявок на вывод."""

    permission_classes = [IsAuthenticated, IsMaster]

    @extend_schema(
        summary='Master: мои заявки на вывод',
        tags=['Master Payouts'],
        responses={200: {'type': 'object'}},
    )
    def get(self, request):
        qs = MasterWithdrawalRequest.objects.filter(master_user=request.user).order_by('-created_at')[:100]
        results = [
            {
                'id': w.id,
                'amount': str(w.amount),
                'status': w.status,
                'status_display': w.get_status_display(),
                'created_at': w.created_at,
                'updated_at': w.updated_at,
            }
            for w in qs
        ]
        return Response({'results': results})


def _payment_history_item_from_tx(tx, *, user_id: int) -> dict:
    intent = tx.intent
    return {
        'record_type': 'payment_transaction',
        'transaction_id': tx.id,
        'kind': tx.kind,
        'status': tx.status,
        'intent_status': intent.status if intent else None,
        'amount': str(tx.amount),
        'intent_id': str(tx.intent_id),
        'order_id': tx.order_id,
        'master_id': tx.master_id,
        'alfa_order_id': tx.alfa_order_id or '',
        'alfa_order_number': tx.alfa_order_number or '',
        'form_url': tx.form_url or '',
        'initiated_by_me': tx.initiated_by_id == user_id,
        'beneficiary_me': tx.beneficiary_id == user_id,
        'created_at': intent.created_at.isoformat() if intent else tx.created_at.isoformat(),
        'completed_at': intent.completed_at.isoformat() if intent and intent.completed_at else None,
        'updated_at': tx.updated_at.isoformat(),
    }


def _payment_history_item_from_intent(intent) -> dict:
    return {
        'record_type': 'balance_topup',
        'transaction_id': None,
        'kind': 'balance_topup',
        'status': intent.status,
        'intent_status': intent.status,
        'amount': str(intent.amount),
        'intent_id': str(intent.id),
        'order_id': None,
        'master_id': None,
        'alfa_order_id': '',
        'alfa_order_number': '',
        'form_url': '',
        'initiated_by_me': True,
        'beneficiary_me': True,
        'bank_reference': intent.bank_reference or '',
        'created_at': intent.created_at.isoformat(),
        'completed_at': intent.completed_at.isoformat() if intent.completed_at else None,
        'updated_at': None,
    }


class PaymentHistoryView(APIView):
    """
    История платежей текущего пользователя: пополнения баланса (СБП intent),
    оплаты заказов и пополнения мастера (Owner), где пользователь — получатель или инициатор.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary='История платежей (мобильное приложение)',
        description=(
            'Объединяет `PaymentTransaction` (заказы, Alfa master-topup) и `SbpPaymentIntent` '
            'без транзакции (пополнение гарантийного баланса через POST .../sbp-qr/). '
            'Списания с баланса (комиссия accept, штраф cancel) здесь **не** отображаются.'
        ),
        tags=['Payments'],
        parameters=[
            OpenApiParameter(
                name='kind',
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description='balance_topup | order | master_topup',
                required=False,
            ),
            OpenApiParameter(
                name='status',
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description='pending | paid | failed | completed | expired (фильтр по status записи)',
                required=False,
            ),
            OpenApiParameter(
                name='limit',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='Макс. записей после объединения (по умолчанию 50, макс. 100)',
                required=False,
            ),
        ],
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean'},
                    'count': {'type': 'integer'},
                    'balance': {
                        'type': 'object',
                        'properties': {
                            'amount': {'type': 'string'},
                            'updated_at': {'type': 'string', 'format': 'date-time'},
                        },
                    },
                    'results': {'type': 'array', 'items': {'type': 'object'}},
                },
            },
        },
    )
    def get(self, request):
        user = request.user
        kind_filter = (request.query_params.get('kind') or '').strip().lower()
        status_filter = (request.query_params.get('status') or '').strip().lower()
        try:
            limit = min(max(int(request.query_params.get('limit', 50)), 1), 100)
        except (TypeError, ValueError):
            limit = 50

        tx_qs = (
            PaymentTransaction.objects.filter(Q(beneficiary=user) | Q(initiated_by=user))
            .select_related('intent', 'order', 'master')
            .order_by('-created_at')
        )
        if kind_filter in ('order', 'master_topup'):
            tx_qs = tx_qs.filter(kind=kind_filter)
        elif kind_filter == 'balance_topup':
            tx_qs = tx_qs.none()

        if status_filter in ('pending', 'paid', 'failed'):
            tx_qs = tx_qs.filter(status=status_filter)
        elif status_filter in ('completed', 'expired'):
            tx_qs = tx_qs.none()

        tx_list = list(tx_qs[:limit])
        intent_ids_with_tx = {tx.intent_id for tx in tx_list}

        intent_qs = SbpPaymentIntent.objects.filter(user=user).order_by('-created_at')
        if kind_filter and kind_filter != 'balance_topup':
            intent_qs = intent_qs.none()
        if status_filter in ('pending', 'completed', 'expired'):
            intent_qs = intent_qs.filter(status=status_filter)
        elif status_filter in ('paid', 'failed'):
            intent_qs = intent_qs.none()

        intent_list = [
            i for i in intent_qs[: limit * 2]
            if i.pk not in intent_ids_with_tx
        ]

        items = [_payment_history_item_from_tx(tx, user_id=user.id) for tx in tx_list]
        items.extend(_payment_history_item_from_intent(i) for i in intent_list)
        items.sort(key=lambda x: x['created_at'], reverse=True)
        items = items[:limit]

        ub = UserBalance.get_or_create_balance(user)
        return Response(
            {
                'success': True,
                'count': len(items),
                'balance': {
                    'amount': str(ub.amount),
                    'updated_at': ub.updated_at.isoformat(),
                },
                'results': items,
            },
            status=status.HTTP_200_OK,
        )


def _save_alfa_sbp_template_snapshot(user, gw: dict, generated: dict | None = None) -> None:
    tid = gw.get('templateId')
    if not tid:
        return
    AlfaSbpTemplateSnapshot.objects.update_or_create(
        user=user,
        template_id=str(tid)[:40],
        defaults={'gateway_response': gw, 'generated_meta': generated},
    )


def _alfa_sbp_quick_create_body(price: Decimal) -> dict:
    """Поля createTemplate.do без кредов: имя, даты, сумма, PNG QR — статично/авто."""
    tz_name = getattr(settings, 'TIME_ZONE', 'Europe/Moscow')
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo('Europe/Moscow')
    now = timezone.now().astimezone(tz).replace(microsecond=0)
    years = max(1, min(30, getattr(settings, 'SBP_GATEWAY_TEMPLATE_VALID_YEARS', 10)))
    end = now + timedelta(days=365 * years)

    def _fmt(dt):
        return dt.strftime('%Y-%m-%dT%H:%M:%S')

    kopecks = int((price * Decimal('100')).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    prefix = (getattr(settings, 'SBP_GATEWAY_TEMPLATE_NAME_PREFIX', 'CheckAvto') or 'CheckAvto')[:80]
    name = f'{prefix}-{uuid.uuid4().hex[:10]}'[:140]
    channel = (getattr(settings, 'SBP_GATEWAY_TEMPLATE_DIST_CHANNEL', 'CheckAvto') or 'CheckAvto')[:256]
    purpose = f'CheckAvto {price} RUB'[:140]
    w = max(10, min(1000, getattr(settings, 'SBP_GATEWAY_TEMPLATE_QR_WIDTH', 300)))
    h = max(10, min(1000, getattr(settings, 'SBP_GATEWAY_TEMPLATE_QR_HEIGHT', 300)))

    return {
        'name': name,
        'type': 'SBP_QR',
        'startDate': _fmt(now),
        'endDate': _fmt(end),
        'amount': kopecks,
        'currency': '810',
        'distributionChannel': channel,
        'qrTemplate': {
            'qrWidth': int(w),
            'qrHeight': int(h),
            'paymentPurpose': purpose,
        },
    }


def _alfa_sbp_create_body(vd: dict) -> dict:
    body: dict = {
        'name': vd['name'],
        'type': vd.get('template_type') or 'SBP_QR',
    }
    sd = (vd.get('start_date') or '').strip()
    if sd:
        body['startDate'] = sd
    ed = (vd.get('end_date') or '').strip()
    if ed:
        body['endDate'] = ed
    if vd.get('amount_kopecks') is not None:
        body['amount'] = vd['amount_kopecks']
    cur = (vd.get('currency') or '810').strip()
    if cur:
        body['currency'] = cur
    dc = (vd.get('distribution_channel') or '').strip()
    if dc:
        body['distributionChannel'] = dc
    qt: dict = {}
    if vd.get('qr_height') is not None and vd.get('qr_width') is not None:
        qt['qrHeight'] = int(vd['qr_height'])
        qt['qrWidth'] = int(vd['qr_width'])
    pp = (vd.get('payment_purpose') or '').strip()
    if pp:
        qt['paymentPurpose'] = pp[:140]
    qid = (vd.get('qrc_id') or '').strip()
    if qid:
        qt['qrcId'] = qid[:32]
    if qt:
        body['qrTemplate'] = qt
    return body


def _alfa_sbp_update_body(vd: dict) -> dict:
    body: dict = {'templateId': vd['template_id']}
    if vd.get('status'):
        body['status'] = vd['status']
    n = (vd.get('name') or '').strip()
    if n:
        body['name'] = n
    sd = (vd.get('start_date') or '').strip()
    if sd:
        body['startDate'] = sd
    ed = (vd.get('end_date') or '').strip()
    if ed:
        body['endDate'] = ed
    return body


#
# Alfa SBP gateway views were removed from public API for this project.
#
