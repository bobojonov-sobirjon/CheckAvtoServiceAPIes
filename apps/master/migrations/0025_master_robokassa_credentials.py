from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('master', '0024_master_robokassa_enabled'),
    ]

    operations = [
        migrations.AlterField(
            model_name='master',
            name='robokassa_enabled',
            field=models.BooleanField(
                default=False,
                help_text='Вкл. только если у мастерской свои MerchantLogin + Пароль #1/#2.',
                verbose_name='Приём карты включён',
            ),
        ),
        migrations.AddField(
            model_name='master',
            name='robokassa_merchant_login',
            field=models.CharField(
                blank=True,
                default='',
                max_length=128,
                verbose_name='Robokassa MerchantLogin',
            ),
        ),
        migrations.AddField(
            model_name='master',
            name='robokassa_password1',
            field=models.CharField(
                blank=True,
                default='',
                max_length=128,
                verbose_name='Robokassa Пароль #1',
            ),
        ),
        migrations.AddField(
            model_name='master',
            name='robokassa_password2',
            field=models.CharField(
                blank=True,
                default='',
                max_length=128,
                verbose_name='Robokassa Пароль #2',
            ),
        ),
        migrations.AddField(
            model_name='master',
            name='robokassa_is_test',
            field=models.BooleanField(
                default=False,
                verbose_name='Robokassa тестовый режим',
            ),
        ),
        migrations.AddField(
            model_name='master',
            name='robokassa_hash_alg',
            field=models.CharField(
                blank=True,
                default='md5',
                max_length=16,
                verbose_name='Robokassa hash (md5/sha256/...)',
            ),
        ),
    ]
