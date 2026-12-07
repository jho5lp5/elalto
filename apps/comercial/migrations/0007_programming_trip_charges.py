from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('comercial', '0006_seatlayout_columns'),
    ]

    operations = [
        migrations.AddField(
            model_name='programming',
            name='daily_quota',
            field=models.DecimalField(
                decimal_places=2, default=30, max_digits=10, verbose_name='Cuota diaria',
            ),
        ),
        migrations.AddField(
            model_name='programming',
            name='manifest_amount',
            field=models.DecimalField(
                decimal_places=2, default=0, max_digits=10, verbose_name='Monto de manifiesto',
            ),
        ),
    ]
