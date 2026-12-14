from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0019_notifications_support_deletion'),
    ]

    operations = [
        migrations.AlterField(
            model_name='paymenttransaction',
            name='status',
            field=models.CharField(
                choices=[('pending', 'Ожидает оплаты'), ('paid', 'Оплачено'), ('failed', 'Ошибка')],
                db_index=True,
                default='pending',
                max_length=20,
                verbose_name='Статус',
            ),
        ),
        migrations.CreateModel(
            name='MasterBalanceTopUp',
            fields=[
            ],
            options={
                'verbose_name': 'Пополнение баланса',
                'verbose_name_plural': 'Пополнение баланса',
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('accounts.paymenttransaction',),
        ),
        migrations.CreateModel(
            name='OrderPayment',
            fields=[
            ],
            options={
                'verbose_name': 'Оплата заказа',
                'verbose_name_plural': 'Оплаты заказов',
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('accounts.paymenttransaction',),
        ),
    ]
