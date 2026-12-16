from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tienda', '0014_venta_medio_pago'),
    ]

    operations = [
        migrations.RunSQL(
            sql="ALTER TABLE cliente ADD COLUMN comuna VARCHAR(50) NULL DEFAULT NULL;",
            reverse_sql="ALTER TABLE cliente DROP COLUMN comuna;",
            state_operations=[
                migrations.AddField(
                    model_name='cliente',
                    name='comuna',
                    field=models.CharField(blank=True, max_length=50, null=True),
                ),
            ],
        ),
    ]
