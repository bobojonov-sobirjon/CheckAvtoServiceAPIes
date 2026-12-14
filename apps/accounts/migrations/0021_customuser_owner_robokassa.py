from django.db import migrations, models


def copy_master_creds_to_owner(apps, schema_editor):
    Master = apps.get_model('master', 'Master')
    for m in Master.objects.exclude(robokassa_merchant_login='').select_related('user'):
        u = m.user
        if not u:
            continue
        if (u.robokassa_merchant_login or '').strip():
            continue
        u.robokassa_merchant_login = m.robokassa_merchant_login or ''
        u.robokassa_password1 = m.robokassa_password1 or ''
        u.robokassa_password2 = m.robokassa_password2 or ''
        u.robokassa_is_test = bool(getattr(m, 'robokassa_is_test', False))
        u.robokassa_hash_alg = getattr(m, 'robokassa_hash_alg', None) or 'md5'
        u.robokassa_enabled = bool(getattr(m, 'robokassa_enabled', False)) and bool(
            (m.robokassa_merchant_login or '').strip()
            and (m.robokassa_password1 or '').strip()
            and (m.robokassa_password2 or '').strip()
        )
        u.save(update_fields=[
            'robokassa_merchant_login', 'robokassa_password1', 'robokassa_password2',
            'robokassa_is_test', 'robokassa_hash_alg', 'robokassa_enabled',
        ])


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0020_payment_proxies_and_status_label'),
        ('master', '0025_master_robokassa_credentials'),
    ]

    operations = [
        migrations.AddField(
            model_name='customuser',
            name='robokassa_enabled',
            field=models.BooleanField(default=False, verbose_name='Приём карты (Robokassa) включён'),
        ),
        migrations.AddField(
            model_name='customuser',
            name='robokassa_merchant_login',
            field=models.CharField(blank=True, default='', max_length=128, verbose_name='Robokassa MerchantLogin'),
        ),
        migrations.AddField(
            model_name='customuser',
            name='robokassa_password1',
            field=models.CharField(blank=True, default='', max_length=128, verbose_name='Robokassa Пароль #1'),
        ),
        migrations.AddField(
            model_name='customuser',
            name='robokassa_password2',
            field=models.CharField(blank=True, default='', max_length=128, verbose_name='Robokassa Пароль #2'),
        ),
        migrations.AddField(
            model_name='customuser',
            name='robokassa_is_test',
            field=models.BooleanField(default=False, verbose_name='Robokassa тестовый режим'),
        ),
        migrations.AddField(
            model_name='customuser',
            name='robokassa_hash_alg',
            field=models.CharField(blank=True, default='md5', max_length=16, verbose_name='Robokassa hash'),
        ),
        migrations.RunPython(copy_master_creds_to_owner, migrations.RunPython.noop),
    ]
