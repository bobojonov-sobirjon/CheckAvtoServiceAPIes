from django.contrib import admin
from django.utils.html import mark_safe

from apps.categories.models import Category, OrderCategory, MasterCategory, CarCategory


class BaseCategoryAdmin(admin.ModelAdmin):
    def get_icon(self, obj):
        if obj.icon:
            return mark_safe(f'<img src="{obj.icon.url}" width="50" height="50" />')
        return '-'

    get_icon.short_description = 'Иконка'

    list_display = ['get_icon', 'name', 'type_category', 'service_type', 'created_at']
    list_filter = ['type_category', 'service_type', 'created_at']
    search_fields = ['name', 'service_type']
    ordering = ['-created_at']

    fieldsets = (
        ('Основная информация', {
            'fields': ('name', 'type_category', 'icon')
        }),
        ('Связь между категориями', {
            'fields': ('service_type',),
            'description': mark_safe(
                'Поле <b>«Тип услуги»</b> помогает группировать похожие категории и связывать категории '
                'для <b>заказов</b> (by_order) с категориями для <b>мастеров</b> (by_master).<br><br>'
                '<b>Как заполнять:</b> укажите короткое название услуги в одном стиле (лучше по‑русски).<br>'
                '<b>Примеры:</b> «Ремонт», «Диагностика», «Замена масла», «Шиномонтаж», «Электрика».<br><br>'
                'Если связь не нужна — оставьте поле пустым.'
            )
        }),
    )


class TypedCategoryAdmin(BaseCategoryAdmin):
    type_value = None
    type_locked = True

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if self.type_value:
            return qs.filter(type_category=self.type_value)
        return qs

    def get_changeform_initial_data(self, request):
        data = super().get_changeform_initial_data(request)
        if self.type_value:
            data['type_category'] = self.type_value
        return data

    def get_readonly_fields(self, request, obj=None):
        ro = list(super().get_readonly_fields(request, obj))
        if self.type_locked and self.type_value:
            ro.append('type_category')
        return ro

    def save_model(self, request, obj, form, change):
        if self.type_value:
            obj.type_category = self.type_value
        super().save_model(request, obj, form, change)


@admin.register(OrderCategory)
class OrderCategoryAdmin(TypedCategoryAdmin):
    type_value = Category.TypeCategory.BY_ORDER


@admin.register(MasterCategory)
class MasterCategoryAdmin(TypedCategoryAdmin):
    type_value = Category.TypeCategory.BY_MASTER


@admin.register(CarCategory)
class CarCategoryAdmin(TypedCategoryAdmin):
    type_value = Category.TypeCategory.BY_CAR
