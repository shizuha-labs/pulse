"""Merge migration: PLAT-13827 evidence-attach leaf vs main's PLAT-10624 leaf.

Premerge run 11517 on ca248d2dd7 (combined with main afd8c8f58):
Conflicting migrations detected; multiple leaf nodes in the migration graph:
(0209_escalationreceipt_attach_provenance, 0209_merge_plat10624_with_main in tasks).
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0209_escalationreceipt_attach_provenance"),
        ("tasks", "0209_merge_plat10624_with_main"),
    ]

    operations = []
