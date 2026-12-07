from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0003_sede_flota_contactos'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='fact_token',
            field=models.TextField(
                blank=True,
                default='',
                help_text='Token de 4FACT. Se guarda en la empresa y no en el código.',
                verbose_name='Token de facturación',
            ),
        ),
    ]
