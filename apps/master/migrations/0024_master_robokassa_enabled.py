from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('master', '0023_workshop_hours_district_promotion'),
    ]

    operations = [
        migrations.AddField(
            model_name='master',
            name='robokassa_enabled',
            field=models.BooleanField(
                default=True,
                help_text='Если выключено, клиент может оплатить заказ только наличными мастеру.',
                verbose_name='Robokassa (карта) подключена',
            ),
        ),
    ]
