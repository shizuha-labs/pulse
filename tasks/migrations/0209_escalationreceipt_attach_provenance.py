from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('tasks', '0208_merge_0206_0207'),
    ]

    operations = [
        migrations.AddField(
            model_name='escalationroutingreceipt',
            name='origin',
            field=models.CharField(blank=True, default='transition', max_length=32),
        ),
        migrations.AddField(
            model_name='escalationroutingreceipt',
            name='supersedes',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='superseded_by', to='tasks.escalationroutingreceipt'),
        ),
        migrations.AddField(
            model_name='escalationroutingreceipt',
            name='superseded_hold_reason',
            field=models.CharField(blank=True, default='', max_length=200),
        ),
        migrations.AddField(
            model_name='escalationroutingreceipt',
            name='attach_resolution',
            field=models.CharField(blank=True, default='', max_length=200),
        ),
    ]
