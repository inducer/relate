import django.db.models.deletion
from django.db import migrations, models


def backfill_facility(apps, schema_editor):
    MostRecentDenyEvent = apps.get_model("prairietest", "MostRecentDenyEvent")
    DenyEvent = apps.get_model("prairietest", "DenyEvent")
    db_alias = schema_editor.connection.alias
    MostRecentDenyEvent.objects.using(db_alias).update(
        facility_id=models.Subquery(
            DenyEvent.objects.using(db_alias).filter(
                pk=models.OuterRef("event_id")
            ).values("facility_id")[:1]
        )
    )


class Migration(migrations.Migration):

    dependencies = [
        ("prairietest", "0003_rename_test_facility_allowevent_facility_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="mostrecentdenyevent",
            name="facility",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                to="prairietest.facility",
                null=True,
            ),
        ),
        migrations.RunPython(backfill_facility, reverse_code=migrations.RunPython.noop),
        migrations.AlterField(
            model_name="mostrecentdenyevent",
            name="facility",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                to="prairietest.facility",
            ),
        ),
        migrations.AlterField(
            model_name="mostrecentdenyevent",
            name="deny_uuid",
            field=models.UUIDField(),
        ),
        migrations.AddConstraint(
            model_name="mostrecentdenyevent",
            constraint=models.UniqueConstraint(
                fields=["deny_uuid", "facility"],
                name="prairietest_mostrecentdenyevent_deny_uuid_facility",
            ),
        ),
    ]
