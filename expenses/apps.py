from django.apps import AppConfig


class ExpensesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "expenses"

    def ready(self):
        from . import employee_context  # noqa: F401  (registers the login signal)
        from .local_formats import install

        install()   # date and amount formats per subsidiary
