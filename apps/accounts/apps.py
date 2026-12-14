from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.accounts'
    verbose_name = 'Пользователи'

    def ready(self):
        from config.admin_reorder import patch_admin_app_list

        patch_admin_app_list()
