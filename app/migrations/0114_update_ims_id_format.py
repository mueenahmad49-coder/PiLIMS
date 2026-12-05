
import re
from django.db import migrations, transaction


def update_ims_ids(apps, schema_editor):
    Inspection = apps.get_model(
        'app',
        'IncomingMaterialSampleInspection'
    )

    DynamicFormEntry = apps.get_model(
        'app',
        'DynamicFormEntry'
    )

    db = schema_editor.connection.alias

    with transaction.atomic(using=db):
        connection = schema_editor.connection

        with connection.cursor() as cursor:
            cursor.execute("SET FOREIGN_KEY_CHECKS = 0")

            try:
                records = list(
                    Inspection.objects.using(db).values_list(
                        'inspection_sheet_no',
                        flat=True
                    )
                )

                for old_id in records:
                    match = re.match(
                        r'^IMS-(\d{8})\d{6}-(\d+)$',
                        old_id
                    )

                    if not match:
                        continue

                    date_part = match.group(1)
                    number = match.group(2)

                    new_id = f"IMS-{date_part}-{number}"

                    # Prevent duplicate primary keys
                    if Inspection.objects.using(db).filter(
                        inspection_sheet_no=new_id
                    ).exists():
                        raise Exception(
                            f"Duplicate IMS ID: {new_id}"
                        )

                    # Update child Foreign Key first
                    DynamicFormEntry.objects.using(db).filter(
                        inspection_id=old_id
                    ).update(
                        inspection_id=new_id
                    )

                    # Update parent Primary Key
                    Inspection.objects.using(db).filter(
                        inspection_sheet_no=old_id
                    ).update(
                        inspection_sheet_no=new_id
                    )

            finally:
                cursor.execute("SET FOREIGN_KEY_CHECKS = 1")


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('app', '0113_alter_permission_action'),
    ]

    operations = [
        migrations.RunPython(
            update_ims_ids,
            migrations.RunPython.noop
        ),
    ]
