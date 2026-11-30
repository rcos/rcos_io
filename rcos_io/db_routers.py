class ReadOnlyRouter:
    """Keep Django from ever migrating or writing to the "readonly" database alias."""

    def db_for_write(self, model, **hints):
        return "default"

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if db == "readonly":
            return False
        return None
