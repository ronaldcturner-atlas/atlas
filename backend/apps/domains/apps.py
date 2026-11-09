from django.apps import AppConfig


class DomainsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.domains"

    def ready(self):
        # Register domain lifecycle cleanup without importing scheduling models
        # while Django is still loading applications.
        from . import signals  # noqa: F401
