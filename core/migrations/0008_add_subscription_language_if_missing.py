from django.db import migrations


class EnsureLanguage(migrations.RunSQL):
    """SQLite lacks ADD COLUMN IF NOT EXISTS. Keep the existing PostgreSQL SQL."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "sqlite":
            return super().database_forwards(
                app_label, schema_editor, from_state, to_state
            )
        model = to_state.apps.get_model(app_label, "Subscription")
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        with schema_editor.connection.cursor() as cursor:
            columns = schema_editor.connection.introspection.get_table_description(
                cursor, model._meta.db_table
            )
        if not any(column.name == "language" for column in columns):
            schema_editor.add_field(model, model._meta.get_field("language"))


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0007_alter_subscription_id"),
    ]

    operations = [
        EnsureLanguage(
            sql=(
                "ALTER TABLE core_subscription "
                "ADD COLUMN IF NOT EXISTS language varchar(2) NOT NULL DEFAULT 'en';"
            ),
            reverse_sql=(
                # No-op reverse; keep the column in place
                "SELECT 1;"
            ),
        ),
    ]
