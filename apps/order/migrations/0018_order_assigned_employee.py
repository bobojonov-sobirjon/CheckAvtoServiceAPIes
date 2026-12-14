from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('order', '0017_order_work_timestamps'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='assigned_employee',
            field=models.ForeignKey(
                blank=True,
                help_text='Сотрудник, выбранный после принятия заказа перед выездом',
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='orders_as_executor',
                to=settings.AUTH_USER_MODEL,
                verbose_name='Исполнитель (сотрудник)',
            ),
        ),
    ]
