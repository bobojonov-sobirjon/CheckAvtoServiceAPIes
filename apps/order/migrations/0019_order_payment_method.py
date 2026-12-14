from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('order', '0018_order_assigned_employee'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='payment_method',
            field=models.CharField(
                blank=True,
                choices=[('card', 'Карта (Robokassa)'), ('cash', 'Наличные')],
                default='',
                help_text='card — Robokassa на счёт магазина; cash — наличные мастеру',
                max_length=16,
                verbose_name='Способ оплаты',
            ),
        ),
        migrations.AlterField(
            model_name='order',
            name='payment_status',
            field=models.CharField(
                choices=[('none', 'Нет'), ('pending', 'Ожидает оплаты'), ('paid', 'Оплачено')],
                default='none',
                help_text='После complete: pending — ждём оплату; paid — карта (Robokassa) или мастер подтвердил наличные',
                max_length=20,
                verbose_name='Статус оплаты',
            ),
        ),
    ]
