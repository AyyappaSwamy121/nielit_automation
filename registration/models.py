from django.db import models


class ImportBatch(models.Model):
    filename = models.CharField(max_length=255)
    workbook = models.FileField(upload_to='workbooks/')
    created = models.DateTimeField(auto_now_add=True)
    sheet = models.CharField(max_length=100, blank=True)
    report = models.JSONField(default=dict)


class Applicant(models.Model):
    batch = models.ForeignKey(ImportBatch, on_delete=models.PROTECT)
    source_sheet = models.CharField(max_length=100)
    source_row = models.PositiveIntegerField()
    identity = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=250)
    college = models.CharField(max_length=300, blank=True)
    admission = models.CharField(max_length=20, default='Unknown')
    data = models.JSONField(default=dict)
    issues = models.JSONField(default=list)
    status = models.CharField(max_length=20, default='Review', db_index=True)
    application_number = models.CharField(max_length=100, blank=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'id']


class Document(models.Model):
    applicant = models.ForeignKey(Applicant, on_delete=models.CASCADE, related_name='documents')
    kind = models.CharField(max_length=30)
    file = models.FileField(upload_to='documents/')
    class Meta:
        constraints = [models.UniqueConstraint(fields=['applicant', 'kind'], name='unique_applicant_document')]


class Activity(models.Model):
    applicant = models.ForeignKey(Applicant, on_delete=models.CASCADE, related_name='activity')
    event = models.CharField(max_length=100)
    detail = models.TextField(blank=True)
    created = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ['-created']
