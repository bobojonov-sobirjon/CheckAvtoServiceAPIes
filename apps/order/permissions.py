from rest_framework import permissions


class IsOrderOwner(permissions.BasePermission):
    """Разрешение для владельца заказа"""
    
    def has_object_permission(self, request, view, obj):
        # Разрешаем доступ только владельцу заказа
        return obj.user == request.user


class IsMaster(permissions.BasePermission):
    """Разрешение для мастера"""
    
    def has_permission(self, request, view):
        # Проверяем, что пользователь аутентифицирован и является мастером
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.master_profiles.exists():
            return True
        return user.master_employments.exists()


class IsOrderOwnerOrMaster(permissions.BasePermission):
    """Разрешение для владельца заказа или назначенного мастера"""
    
    def has_object_permission(self, request, view, obj):
        # Разрешаем доступ владельцу заказа
        if obj.user == request.user:
            return True
        
        # Владелец мастерской, на которую записан заказ.
        if getattr(obj, "master_id", None) and obj.master.user_id == request.user.id:
            return True

        # Мастер, которому предложили заказ или который его принял.
        if obj.masters.filter(id=request.user.id).exists():
            return True

        return False


class IsOrderOwnerOrReadOnly(permissions.BasePermission):
    """Разрешение для владельца заказа или только чтение"""
    
    def has_object_permission(self, request, view, obj):
        # Разрешаем чтение всем аутентифицированным пользователям
        if request.method in permissions.SAFE_METHODS:
            return True
        
        # Разрешаем изменение только владельцу заказа
        return obj.user == request.user

