from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('master', '0025_master_robokassa_credentials'),
    ]

    operations = [
        migrations.AddField(
            model_name='master',
            name='promoted_until',
            field=models.DateTimeField(
                blank=True,
                help_text='До этой даты мастерская показывается выше в списке.',
                null=True,
                verbose_name='Продвижение до',
            ),
        ),
    ]
