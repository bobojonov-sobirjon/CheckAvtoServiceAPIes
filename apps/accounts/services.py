"""
Бизнес-логика для SMS и пользовательских сервисов
"""
import requests
import random
import logging
from django.conf import settings
from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.mail import send_mail
from django.utils import timezone
from datetime import timedelta
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework import status
from rest_framework.response import Response
from .models import UserSMSCode

# Настройка логирования
logger = logging.getLogger(__name__)

User = get_user_model()


class SMSService:
    """Класс для SMS сервисов"""
    
    # Telegram Bot settings
    BOT_TOKEN = '8067632862:AAHWoHxOQES59J609mf9W6bY7WGFrZSGrQw'
    BOT_NAME = '@check_avto_app_bot'
    
    @staticmethod
    def send_telegram_sms(phone_number: str, message: str) -> dict:
        """
        Отправка SMS через Telegram Bot
        
        Args:
            phone_number (str): Номер телефона
            message (str): Сообщение для отправки
            
        Returns:
            dict: Результат отправки
        """
        try:
            # Форматируем сообщение для Telegram
            telegram_message = f"📱 SMS код для {phone_number}\n\n{message}"
            
            # URL для отправки сообщения в Telegram
            url = f"https://api.telegram.org/bot{SMSService.BOT_TOKEN}/sendMessage"
            
            # Отправляем SMS через Telegram Bot
            # Для простоты, отправляем админу или специальный канал
            # В реальном проекте здесь должен быть канал для SMS уведомлений
            admin_chat_id = "123456789"  # Замените на реальный admin chat_id или канал
            
            data = {
                'chat_id': admin_chat_id,
                'text': telegram_message,
                'parse_mode': 'HTML'
            }
            
            response = requests.post(url, json=data, timeout=10)
            
            if response.status_code == 200:
                logger.info(f"Telegram message sent to bot: {message} for phone {phone_number}")
                return {
                    'success': True,
                    'message': 'SMS отправлен через Telegram'
                }
            else:
                logger.error(f"Failed to send Telegram message: {response.text}")
                return {
                    'success': False,
                    'error': f'Ошибка отправки Telegram: {response.text}'
                }
                
        except Exception as e:
            logger.error(f"Error sending Telegram SMS: {str(e)}")
            return {
                'success': False,
                'error': f'Ошибка отправки Telegram: {str(e)}'
            }
    
    @staticmethod
    def format_phone_number(phone_number: str) -> str:
        """
        Форматирование номера телефона для SMSC.ru
        
        Args:
            phone_number (str): Номер телефона
            
        Returns:
            str: Отформатированный номер
        """
        # Удаляем все символы кроме цифр
        cleaned = ''.join(filter(str.isdigit, phone_number))
        
        # Если номер начинается с 8, заменяем на 7
        if cleaned.startswith('8') and len(cleaned) == 11:
            cleaned = '7' + cleaned[1:]
        
        # Если номер начинается с +7, убираем +
        if phone_number.startswith('+7'):
            cleaned = '7' + cleaned[1:]
        
        # Если номер начинается с 7 и имеет 11 цифр, оставляем как есть
        if cleaned.startswith('7') and len(cleaned) == 11:
            return cleaned
        
        # Если номер начинается с 998 (Узбекистан), оставляем как есть
        if cleaned.startswith('998') and len(cleaned) == 12:
            return cleaned
        
        # Если номер начинается с 9 и имеет 10 цифр, добавляем 7
        if cleaned.startswith('9') and len(cleaned) == 10:
            return '7' + cleaned
        
        return cleaned
    
    @staticmethod
    def send_email_code(email: str, sms_code: str) -> dict:
        """
        Отправка кода подтверждения на email
        
        Args:
            email (str): Email адрес
            sms_code (str): Код подтверждения
            
        Returns:
            dict: Результат отправки
        """
        try:
            subject = 'Код подтверждения CheckAvto'
            message = f'Ваш код подтверждения: {sms_code}'
            from_email = settings.DEFAULT_FROM_EMAIL
            recipient_list = [email]
            
            send_mail(
                subject=subject,
                message=message,
                from_email=from_email,
                recipient_list=recipient_list,
                fail_silently=False,
            )
            
            logger.info(f"Email code {sms_code} sent to {email}")
            return {
                'success': True,
                'message': 'Код подтверждения отправлен на email'
            }
            
        except Exception as e:
            logger.error(f"Failed to send email to {email}: {str(e)}")
            return {
                'success': False,
                'error': f'Ошибка отправки email: {str(e)}'
            }
    
    @staticmethod
    def check_smsc_balance() -> dict:
        """
        Проверка баланса SMSC.ru
        
        Returns:
            dict: Информация о балансе
        """
        try:
            data = {
                'login': settings.SMSC_LOGIN,
                'psw': settings.SMSC_PASSWORD,
                'fmt': 3  # JSON формат
            }
            
            response = requests.get('https://smsc.ru/sys/balance.php', params=data, timeout=10)
            result = response.json()
            
            if result.get('error'):
                return {
                    'success': False,
                    'error': f'Ошибка проверки баланса: {result.get("error")}',
                    'balance': 0
                }
            
            return {
                'success': True,
                'balance': float(result.get('balance', 0)),
                'currency': result.get('currency', 'RUB')
            }
            
        except Exception as e:
            return {
                'success': False,
                'error': f'Ошибка проверки баланса: {str(e)}',
                'balance': 0
            }
    
    @staticmethod
    def send_sms_code(identifier: str, identifier_type: str = 'phone', role: str = None) -> dict:
        """
        Отправка SMS кода на номер телефона или email
        
        Args:
            identifier (str): Номер телефона или email
            identifier_type (str): Тип идентификатора ('phone' или 'email')
            role (str): Роль пользователя ('Driver', 'Master' или 'Owner') - только для новых пользователей
            
        Returns:
            dict: Результат
        """
        try:
            # Валидация роли
            if role and role not in ['Driver', 'Master', 'Owner']:
                return {
                    'success': False,
                    'error': 'Неверная роль',
                    'status_code': status.HTTP_400_BAD_REQUEST
                }
            
            # Проверка баланса SMSC.ru перед отправкой
            balance_info = SMSService.check_smsc_balance()
            if not balance_info['success']:
                logger.warning(f"Could not check balance: {balance_info['error']}")
            else:
                logger.info(f"SMSC.ru balance: {balance_info['balance']} {balance_info['currency']}")
                if balance_info['balance'] < 1.0:  # Минимальный баланс для отправки SMS
                    # В тестовом режиме продолжаем без отправки SMS
                    logger.warning("Insufficient balance, continuing in test mode")
            
            # Проверка существования пользователя
            user_exists = False
            phone_number = None
            
            if identifier_type == 'phone':
                phone_number = identifier
                try:
                    user = User.objects.prefetch_related('groups').get(phone_number=phone_number)
                    user_exists = True
                    
                    # Проверяем соответствие роли пользователя
                    if role:
                        user_groups = user.groups.values_list('name', flat=True)
                        if user_groups and role not in user_groups:
                            user_roles_str = ', '.join(user_groups)
                            return {
                                'success': False,
                                'error': f'Роль не совпадает. У пользователя роли: {user_roles_str}. Вы указали: {role}',
                                'status_code': status.HTTP_400_BAD_REQUEST
                            }
                except User.DoesNotExist:
                    user_exists = False
            elif identifier_type == 'email':
                try:
                    user = User.objects.prefetch_related('groups').get(email=identifier)
                    user_exists = True
                    
                    # Проверяем соответствие роли пользователя
                    if role:
                        user_groups = user.groups.values_list('name', flat=True)
                        if user_groups and role not in user_groups:
                            return {
                                'success': False,
                                'error': 'Неверная роль пользователя',
                                'status_code': status.HTTP_400_BAD_REQUEST
                            }
                    
                    # Если пользователь найден по email, получаем его номер телефона
                    if user.phone_number:
                        phone_number = user.phone_number
                    else:
                        # Если у пользователя нет номера телефона, используем email для отправки SMS
                        phone_number = identifier
                except User.DoesNotExist:
                    user_exists = False
                    # Если пользователь не найден, создаем нового пользователя
                    # Для email используем сам email как "номер телефона" для отправки SMS
                    phone_number = identifier
            
            if not phone_number:
                return {
                    'success': False,
                    'error': 'Не удалось определить номер телефона для отправки SMS',
                    'status_code': status.HTTP_400_BAD_REQUEST
                }
            
            # Создание 4-значного кода
            sms_code = str(random.randint(1000, 9999))
            
            # Отправка кода в зависимости от типа идентификатора
            if identifier_type == 'email':
                # Отправка кода на email
                email_result = SMSService.send_email_code(identifier, sms_code)
                if not email_result['success']:
                    return {
                        'success': False,
                        'error': email_result['error'],
                        'status_code': status.HTTP_500_INTERNAL_SERVER_ERROR
                    }
            else:
                # Временно отключаем Telegram SMS
                # Просто логируем код
                logger.info(f"SMS code for {phone_number}: {sms_code}")
            
            # Mark old codes for this identifier as used
            UserSMSCode.objects.filter(
                identifier=identifier,
                identifier_type=identifier_type,
                is_used=False
            ).update(is_used=True, used_at=timezone.now())
            
            # Save the new SMS code to database
            expires_at = timezone.now() + timedelta(minutes=5)
            
            # Try to find the user who requested the code (for created_by tracking)
            created_by_user = None
            if user_exists:
                try:
                    if identifier_type == 'phone':
                        created_by_user = User.objects.get(phone_number=identifier)
                    else:  # email
                        created_by_user = User.objects.get(email=identifier)
                except User.DoesNotExist:
                    pass
            
            # Create new SMS code entry
            UserSMSCode.objects.create(
                code=sms_code,
                identifier=identifier,
                identifier_type=identifier_type,
                created_by=created_by_user if created_by_user else None,
                expires_at=expires_at
            )
            
            # Also keep in Redis cache for faster lookups
            cache_key = f'sms_code_{identifier_type}_{identifier}'
            cache.set(cache_key, sms_code, timeout=300)
            
            # Сохранение информации о пользователе в кэше
            cache.set(f'user_exists_{identifier_type}_{identifier}', user_exists, timeout=300)
            
            # Сохранение роли в кэше (для новых пользователей и для добавления роли существующим)
            if role:
                cache.set(f'user_role_{identifier_type}_{identifier}', role, timeout=300)
            
            # Определяем сообщение в зависимости от типа отправки
            if identifier_type == 'email':
                message = 'Код подтверждения отправлен на email'
            else:
                message = 'SMS код сгенерирован'
            
            return {
                'success': True,
                'message': message,
                'identifier': identifier,
                'identifier_type': identifier_type,
                'phone': phone_number if identifier_type == 'phone' else None,
                'email': identifier if identifier_type == 'email' else None,
                'sms_code': sms_code,  # Добавляем код для всех типов
                'user_exists': user_exists,
                'status_code': status.HTTP_200_OK
            }
            
        except requests.exceptions.Timeout:
            return {
                'success': False,
                'error': 'Время ожидания SMS сервиса истекло',
                'status_code': status.HTTP_408_REQUEST_TIMEOUT
            }
        except requests.exceptions.RequestException as e:
            return {
                'success': False,
                'error': f'Ошибка SMS сервиса: {str(e)}',
                'status_code': status.HTTP_500_INTERNAL_SERVER_ERROR
            }
        except Exception as e:
            return {
                'success': False,
                'error': f'Неожиданная ошибка: {str(e)}',
                'status_code': status.HTTP_500_INTERNAL_SERVER_ERROR
            }
    
    @staticmethod
    def verify_sms_code(identifier: str, sms_code: str, identifier_type: str = 'phone', role: str = None) -> dict:
        """
        Проверка SMS кода
        
        Args:
            identifier (str): Номер телефона или email
            sms_code (str): SMS код
            identifier_type (str): Тип идентификатора ('phone' или 'email')
            role (str): Роль пользователя ('Driver' или 'Master') - только для новых пользователей
            
        Returns:
            dict: Результат
        """
        try:
            # Валидация роли
            if role and role not in ['Driver', 'Master', 'Owner']:
                return {
                    'success': False,
                    'error': 'Неверная роль',
                    'status_code': status.HTTP_400_BAD_REQUEST
                }
            
            default_code = ''
            try:
                from django.conf import settings as dj_settings
                default_code = (getattr(dj_settings, 'SMS_DEFAULT_CODE', '') or '').strip()
            except Exception:
                default_code = ''
            used_default_code = bool(default_code and str(sms_code).strip() == default_code)

            # Get code from database (primary source)
            if not used_default_code:
                try:
                    sms_code_obj = UserSMSCode.objects.filter(
                        identifier=identifier,
                        identifier_type=identifier_type,
                        code=sms_code,
                        is_used=False
                    ).order_by('-created_at').first()

                    if not sms_code_obj:
                        # Try cache as fallback
                        cache_key = f'sms_code_{identifier_type}_{identifier}'
                        stored_code = cache.get(cache_key)

                        if not stored_code or stored_code != sms_code:
                            return {
                                'success': False,
                                'error': 'Неверный SMS код',
                                'status_code': status.HTTP_400_BAD_REQUEST
                            }
                    else:
                        # Check if code is expired
                        if sms_code_obj.is_expired():
                            return {
                                'success': False,
                                'error': 'Срок действия SMS кода истек',
                                'status_code': status.HTTP_400_BAD_REQUEST
                            }

                        # Mark code as used
                        sms_code_obj.mark_as_used()

                        # Log the verification with created_by information
                        created_by_info = f" (создан пользователем: {sms_code_obj.created_by})" if sms_code_obj.created_by else " (создан для нового пользователя)"
                        logger.info(f"SMS code verified for {identifier}{created_by_info}")

                except Exception as e:
                    logger.error(f"Error verifying SMS code: {str(e)}")
                    # Fallback to cache
                    cache_key = f'sms_code_{identifier_type}_{identifier}'
                    stored_code = cache.get(cache_key)

                    if not stored_code or stored_code != sms_code:
                        return {
                            'success': False,
                            'error': 'Неверный SMS код',
                            'status_code': status.HTTP_400_BAD_REQUEST
                        }
            
            # Если код правильный, найти или создать пользователя
            # Проверка существования пользователя из кэша
            user_exists = cache.get(f'user_exists_{identifier_type}_{identifier}', False)
            
            # Получение роли из кэша (для новых пользователей)
            cached_role = cache.get(f'user_role_{identifier_type}_{identifier}')
            if not role and cached_role:
                role = cached_role
            
            if user_exists:
                # Пользователь существует, найти его
                try:
                    if identifier_type == 'phone':
                        user = User.objects.prefetch_related('groups').get(phone_number=identifier)
                    else:  # email
                        user = User.objects.prefetch_related('groups').get(email=identifier)
                    created = False
                    
                    # Проверяем соответствие роли пользователя
                    if role:
                        user_groups = user.groups.values_list('name', flat=True)
                        
                        # Если у пользователя есть роли, проверяем соответствие
                        if user_groups:
                            # Если указанная роль не совпадает ни с одной из ролей пользователя
                            if role not in user_groups:
                                return {
                                    'success': False,
                                    'error': 'Неверная роль пользователя',
                                    'status_code': status.HTTP_400_BAD_REQUEST
                                }
                        else:
                            # Если у пользователя нет ролей, добавляем указанную роль
                            try:
                                group = Group.objects.get(name=role)
                                user.groups.add(group)
                                logger.info(f"Added role {role} to existing user {user.email}")
                            except Group.DoesNotExist:
                                logger.warning(f"Group {role} not found, skipping role assignment")
                except User.DoesNotExist:
                    # Если пользователь не найден, создать нового
                    if identifier_type == 'phone':
                        user, created = User.objects.prefetch_related('groups').get_or_create(
                            phone_number=identifier,
                            defaults={
                                'username': f'user_{identifier}',
                                'email': f'{identifier}@example.com',
                                'first_name': 'User',
                                'last_name': identifier,
                                'is_verified': True
                            }
                        )
                        
                        # Назначение роли для нового пользователя
                        if created and role:
                            try:
                                group = Group.objects.get(name=role)
                                user.groups.add(group)
                            except Group.DoesNotExist:
                                logger.warning(f"Group {role} not found, skipping role assignment")
                    else:  # email
                        user, created = User.objects.prefetch_related('groups').get_or_create(
                            email=identifier,
                            defaults={
                                'username': f'user_{identifier.split("@")[0]}',
                                'phone_number': None,
                                'first_name': 'User',
                                'last_name': identifier.split("@")[0],
                                'is_verified': True
                            }
                        )
                        
                        # Назначение роли для нового пользователя
                        if created and role:
                            try:
                                group = Group.objects.get(name=role)
                                user.groups.add(group)
                            except Group.DoesNotExist:
                                logger.warning(f"Group {role} not found, skipping role assignment")
            else:
                # Пользователь не существует, создать нового
                if identifier_type == 'phone':
                    # Определение страны номера
                    if identifier.startswith('998'):
                        country = 'UZ'
                        display_name = f'UZ_{identifier[3:]}'  # Удаление 998
                    else:
                        country = 'RU'
                        display_name = f'RU_{identifier[1:]}'  # Удаление 7
                    
                    user, created = User.objects.prefetch_related('groups').get_or_create(
                        phone_number=identifier,
                        defaults={
                            'username': f'user_{identifier}',
                            'email': f'{identifier}@example.com',
                            'first_name': f'User_{country}',
                            'last_name': display_name,
                            'is_verified': True
                        }
                    )
                    
                    # Назначение роли для нового пользователя
                    if created and role:
                        try:
                            group = Group.objects.get(name=role)
                            user.groups.add(group)
                        except Group.DoesNotExist:
                            logger.warning(f"Group {role} not found, skipping role assignment")
                else:  # email
                    user, created = User.objects.prefetch_related('groups').get_or_create(
                        email=identifier,
                        defaults={
                            'username': f'user_{identifier.split("@")[0]}',
                            'phone_number': None,
                            'first_name': 'User',
                            'last_name': identifier.split("@")[0],
                            'is_verified': True
                        }
                    )
                    
                    # Назначение роли для нового пользователя
                    if created and role:
                        try:
                            group = Group.objects.get(name=role)
                            user.groups.add(group)
                        except Group.DoesNotExist:
                            logger.warning(f"Group {role} not found, skipping role assignment")
            
            # Создание JWT токена
            refresh = RefreshToken.for_user(user)
            access_token = refresh.access_token
            
            # Clear cache for user info and role
            cache.delete(f'user_exists_{identifier_type}_{identifier}')
            cache.delete(f'user_role_{identifier_type}_{identifier}')
            # Also clear the SMS code from cache if it exists
            cache_key = f'sms_code_{identifier_type}_{identifier}'
            cache.delete(cache_key)
            
            return {
                'success': True,
                'message': 'Успешный вход',
                'user': user,
                'user_created': created,
                'tokens': {
                    'access': str(access_token),
                    'refresh': str(refresh)
                },
                'status_code': status.HTTP_200_OK
            }
            
        except Exception as e:
            return {
                'success': False,
                'error': f'Ошибка создания пользователя: {str(e)}',
                'status_code': status.HTTP_500_INTERNAL_SERVER_ERROR
            }
