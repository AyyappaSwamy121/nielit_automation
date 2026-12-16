from django.urls import path
from . import views
urlpatterns = [
    path('', views.dashboard, name='dashboard'),
    path('upload/', views.upload, name='upload'),
    path('import/<int:pk>/', views.configure, name='configure'),
    path('applicant/<int:pk>/', views.detail, name='detail'),
    path('applicant/<int:pk>/attach/', views.attach, name='attach'),
    path('candidate/<int:pk>/sync-drive/', views.sync_drive_documents, name='sync_drive'),
    path('applicant/<int:pk>/portal/', views.launch, name='launch'),
    path('candidate/<int:pk>/automate/', views.trigger_candidate_automation, name='trigger_automation'),
    path('candidate/<int:pk>/portal/fill-now/', views.save_and_fill_portal, name='save_and_fill_portal'),
    path('candidate/<int:pk>/fill-now/', views.trigger_fill_now, name='fill_now'),
    path('candidate/<int:pk>/extension-payload/', views.extension_payload, name='extension_payload'),
    path('candidate/<int:pk>/extension-complete/', views.extension_complete, name='extension_complete'),
    path('candidate/<int:pk>/status/', views.candidate_automation_status, name='automation_status'),
    path('applicant/<int:pk>/reconcile/', views.reconcile, name='reconcile'),
    path('document/<int:pk>/', views.document, name='document'),
    path('extension/download/', views.download_extension, name='download_extension'),
    path('export/', views.export, name='export'),
]
