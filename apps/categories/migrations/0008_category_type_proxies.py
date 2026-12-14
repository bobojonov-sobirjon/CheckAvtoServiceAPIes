from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('categories', '0007_alter_category_service_type'),
    ]

    operations = [
        migrations.CreateModel(
            name='OrderCategory',
            fields=[
            ],
            options={
                'verbose_name': 'Категория заказа',
                'verbose_name_plural': 'Категории заказов',
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('categories.category',),
        ),
        migrations.CreateModel(
            name='MasterCategory',
            fields=[
            ],
            options={
                'verbose_name': 'Категория мастера',
                'verbose_name_plural': 'Категории мастеров',
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('categories.category',),
        ),
        migrations.CreateModel(
            name='CarCategory',
            fields=[
            ],
            options={
                'verbose_name': 'Категория транспорта',
                'verbose_name_plural': 'Категории транспорта',
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('categories.category',),
        ),
    ]
