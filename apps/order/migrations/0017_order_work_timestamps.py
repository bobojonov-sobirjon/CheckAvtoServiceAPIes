from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('order', '0016_order_cancel_reason'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='work_started_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Начало работы'),
        ),
        migrations.AddField(
            model_name='order',
            name='completed_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Завершение работы'),
        ),
    ]
