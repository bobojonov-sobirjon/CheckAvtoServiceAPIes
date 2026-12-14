from django.contrib import admin
from django.http import HttpResponse
from django.urls import path, include, re_path
from django.views.static import serve
from django.conf import settings
from django.conf.urls.static import static

from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView, SpectacularRedocView
from config.swagger_auth import SwaggerTokenView


def robokassa_app_return(request, outcome):
    """Browser return after Robokassa. Opens the mobile app."""
    outcome = "success" if outcome == "success" else "fail"
    app_url = f"checkauto://pay/{outcome}"
    title = "Оплата прошла" if outcome == "success" else "Оплата не завершена"
    text = (
        "Возвращаем в приложение Check Auto."
        if outcome == "success"
        else "Оплата не прошла. Возвращаем в приложение Check Auto."
    )
    html = f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title></head>
<body style="font-family:sans-serif;padding:24px">
<p>{text}</p>
<p><a href="{app_url}">Открыть приложение</a></p>
<script>location.replace("{app_url}");</script>
</body></html>"""
    return HttpResponse(html)


urlpatterns = [
    path('admin/', admin.site.urls),
]

urlpatterns += [
    path('schema/', SpectacularAPIView.as_view(), name='schema'),
    path('docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    path('redoc/', SpectacularRedocView.as_view(url_name='schema'), name='redoc'),
]

urlpatterns += [
    path('pay/<str:outcome>/', robokassa_app_return, name='robokassa_app_return'),
    path('api/auth/', include('apps.accounts.urls')),
    path('api/auth/oauth/token/', SwaggerTokenView.as_view(), name='swagger-oauth-token'),
    path('api/car/', include('apps.car.urls')),
    path('api/master/', include('apps.master.urls')),
    path('api/order/', include('apps.order.urls')),
    path('api/categories/', include('apps.categories.urls')),
    path('api/chat/', include('apps.chat.urls')),
]

urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
urlpatterns += [re_path(r"^media/(?P<path>.*)$", serve, {"document_root": settings.MEDIA_ROOT, }, ), ]