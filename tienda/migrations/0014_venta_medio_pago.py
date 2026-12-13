from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tienda', '0013_flowpago'),
    ]

    operations = [
        migrations.RunSQL(
            sql="ALTER TABLE venta ADD COLUMN medio_pago VARCHAR(15) NULL DEFAULT NULL;",
            reverse_sql="ALTER TABLE venta DROP COLUMN medio_pago;",
            state_operations=[
                migrations.AddField(
                    model_name='venta',
                    name='medio_pago',
                    field=models.CharField(
                        blank=True, null=True, max_length=15,
                        choices=[('efectivo', 'Efectivo'), ('tarjeta', 'Tarjeta'), ('transferencia', 'Transferencia')],
                    ),
                ),
            ],
        ),
    ]
