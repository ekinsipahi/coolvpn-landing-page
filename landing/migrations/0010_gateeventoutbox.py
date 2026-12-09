from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("landing", "0009_archivedassistantmessage"),
    ]

    operations = [
        migrations.CreateModel(
            name="GateEventOutbox",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("event_id", models.CharField(max_length=64, unique=True)),
                ("payload", models.JSONField()),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
            ],
            options={"ordering": ("id",)},
        ),
    ]
