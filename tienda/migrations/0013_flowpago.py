import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tienda', '0012_vendedor_user'),
    ]

    operations = [
        migrations.CreateModel(
            name='FlowPago',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('commerce_order', models.CharField(max_length=40, unique=True)),
                ('token', models.CharField(blank=True, db_index=True, default='', max_length=64)),
                ('flow_order', models.BigIntegerField(blank=True, null=True)),
                ('monto', models.IntegerField()),
                ('neto', models.IntegerField()),
                ('estado', models.CharField(
                    choices=[('pendiente', 'Pendiente'), ('pagado', 'Pagado'),
                             ('rechazado', 'Rechazado'), ('anulado', 'Anulado')],
                    default='pendiente', max_length=10)),
                ('creado', models.DateTimeField(auto_now_add=True)),
                ('actualizado', models.DateTimeField(auto_now=True)),
                ('venta', models.ForeignKey(
                    db_column='id_venta', db_constraint=False,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='pagos_flow', to='tienda.venta')),
            ],
            options={'db_table': 'flow_pago'},
        ),
    ]
