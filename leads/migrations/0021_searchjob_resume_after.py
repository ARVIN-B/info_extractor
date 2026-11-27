from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("leads", "0020_searchjob_heartbeat")]

    operations = [
        migrations.AddField(
            model_name="searchjob",
            name="resume_after",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
