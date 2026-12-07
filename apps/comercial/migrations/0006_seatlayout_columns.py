from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('comercial', '0005_sede_flota_contactos'),
    ]

    operations = [
        migrations.AddField(
            model_name='seatlayout',
            name='columns',
            field=models.PositiveSmallIntegerField(default=4, verbose_name='Columnas'),
        ),
        migrations.AlterField(
            model_name='seatlayout',
            name='rows',
            field=models.PositiveSmallIntegerField(default=6, verbose_name='Filas'),
        ),
    ]
