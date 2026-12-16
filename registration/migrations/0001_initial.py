from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(name='ImportBatch', fields=[('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')), ('filename', models.CharField(max_length=255)), ('workbook', models.FileField(upload_to='workbooks/')), ('created', models.DateTimeField(auto_now_add=True)), ('sheet', models.CharField(blank=True,max_length=100)), ('report', models.JSONField(default=dict))]),
        migrations.CreateModel(name='Applicant', fields=[('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')), ('source_sheet', models.CharField(max_length=100)), ('source_row', models.PositiveIntegerField()), ('identity', models.CharField(max_length=64,unique=True)), ('name', models.CharField(max_length=250)), ('college', models.CharField(blank=True,max_length=300)), ('admission', models.CharField(default='Unknown',max_length=20)), ('data', models.JSONField(default=dict)), ('issues', models.JSONField(default=list)), ('status', models.CharField(db_index=True,default='Review',max_length=20)), ('application_number', models.CharField(blank=True,max_length=100)), ('updated', models.DateTimeField(auto_now=True)), ('batch', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,to='registration.importbatch'))], options={'ordering':['name','id']}),
        migrations.CreateModel(name='Document', fields=[('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')), ('kind', models.CharField(max_length=30)), ('file', models.FileField(upload_to='documents/')), ('applicant', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,related_name='documents',to='registration.applicant'))], options={'constraints':[models.UniqueConstraint(fields=('applicant','kind'),name='unique_applicant_document')]}),
        migrations.CreateModel(name='Activity', fields=[('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')), ('event', models.CharField(max_length=100)), ('detail', models.TextField(blank=True)), ('created', models.DateTimeField(auto_now_add=True)), ('applicant', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,related_name='activity',to='registration.applicant'))], options={'ordering':['-created']})
    ]
