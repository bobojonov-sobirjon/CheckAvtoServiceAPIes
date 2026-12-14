from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.pagination import PageNumberPagination
from drf_spectacular.utils import extend_schema
from .models import AppNotification


class NotificationPagination(PageNumberPagination):
    page_size = 30
    page_size_query_param = 'page_size'
    max_page_size = 100


def _serialize(item: AppNotification) -> dict:
    return {
        'id': item.id,
        'title': item.title,
        'body': item.body,
        'type': item.kind,
        'data': item.extra or {},
        'is_read': item.is_read,
        'created_at': item.created_at.isoformat() if item.created_at else None,
    }


class NotificationListView(APIView):
    permission_classes = [IsAuthenticated]
    pagination_class = NotificationPagination

    @extend_schema(summary='Список уведомлений', tags=['Notifications'])
    def get(self, request):
        qs = AppNotification.objects.filter(user=request.user)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(qs, request)
        unread = qs.filter(is_read=False).count()
        if page is not None:
            data = paginator.get_paginated_response([_serialize(item) for item in page])
            data.data['unread_count'] = unread
            return data
        items = [_serialize(item) for item in qs[:100]]
        return Response({'results': items, 'unread_count': unread, 'count': len(items)})


class NotificationUnreadCountView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Количество непрочитанных уведомлений', tags=['Notifications'])
    def get(self, request):
        count = AppNotification.objects.filter(user=request.user, is_read=False).count()
        return Response({'unread_count': count})


class NotificationMarkReadView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Отметить уведомление прочитанным', tags=['Notifications'])
    def post(self, request, notification_id):
        updated = AppNotification.objects.filter(
            id=notification_id,
            user=request.user,
            is_read=False,
        ).update(is_read=True)
        if not AppNotification.objects.filter(id=notification_id, user=request.user).exists():
            return Response({'error': 'Уведомление не найдено'}, status=status.HTTP_404_NOT_FOUND)
        unread = AppNotification.objects.filter(user=request.user, is_read=False).count()
        return Response({'ok': True, 'updated': updated, 'unread_count': unread})


def store_app_notification(*, user, title: str, body: str, data: dict | None = None) -> None:
    payload = data or {}
    kind = str(payload.get('type') or payload.get('kind') or '').strip()
    if kind == 'chat_message':
        return
    try:
        AppNotification.objects.create(
            user=user,
            title=(title or '')[:255],
            body=body or '',
            kind=kind,
            extra={k: str(v) for k, v in payload.items()},
        )
    except Exception:
        return
