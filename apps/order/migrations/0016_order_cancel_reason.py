from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('order', '0015_order_workflow_penalties'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='cancel_reason',
            field=models.CharField(
                blank=True,
                db_index=True,
                default='',
                max_length=64,
                verbose_name='Причина отмены',
            ),
        ),
        migrations.AddField(
            model_name='order',
            name='cancelled_by',
            field=models.CharField(
                blank=True,
                default='',
                help_text='client | master | system',
                max_length=16,
                verbose_name='Кто отменил',
            ),
        ),
    ]
