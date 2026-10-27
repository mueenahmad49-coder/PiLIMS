from django.urls import include, path
from rest_framework import routers
from rest_framework.authtoken.views import obtain_auth_token
# from rest_framework_nested.routers import NestedDefaultRouter

from app import views

from app import file_utility
router = routers.DefaultRouter()

router.register(r'users', views.UserViewSet, basename='user')
router.register(r'analyses', views.AnalysisViewSet, basename='analysis')
router.register(r'user-groups', views.UserGroupViewSet, basename='usergroup')
router.register(r'test-methods', views.TestMethodViewSet, basename='testmethod')
router.register(r'components', views.ComponentViewSet, basename='component')
router.register(r'attachments', views.AnalysisAttachmentViewSet, basename='attachments')
router.register(r'functions', views.CustomFunctionViewSet, basename='functions')
router.register(r'instruments', views.InstrumentViewSet, basename='instrument')
router.register(r'instrument-history', views.InstrumentHistoryViewSet, basename='instrument-history')
router.register(r'inventory', views.InventoryViewSet, basename='inventory')
router.register(r'stock', views.StockViewSet, basename='stock')
router.register(r'units', views.UnitViewSet, basename='units')
router.register(r'customer', views.CustomerViewSet, basename='customer')
router.register(r'lists', views.ListViewSet, basename='lists')
router.register(r'values', views.ValueViewSet, basename='values')
router.register(r'sample-forms', views.SampleFormViewSet, basename='sample-forms')
router.register(r"sample-entries", views.DynamicSampleFormEntryViewSet, basename='sample-entries')
router.register(r'request-forms', views.RequestFormViewSet, basename='requestform')
router.register(r"request-entries", views.DynamicRequestFormEntryViewSet, basename='request-entries')

router.register(r'products', views.ProductViewSet, basename='products')
router.register(r'sampling-points', views.SamplingPointViewSet, basename='sampling-point')
router.register(r'grades', views.GradeViewSet, basename='grade')

router.register(r'roles', views.RoleViewSet,  basename="roles")
router.register(r'modules', views.ModuleViewSet, basename="modules")
router.register(r'request-attachments', views.DynamicRequestAttachmentViewSet, basename='request-attachments')
router.register(r'sample-attachments', views.DynamicFormAttachmentViewSet, basename='sample-attachments')
router.register(r'activities', views.ActivityViewSet, basename='activity')
router.register(r'report-templates', views.QueryReportTemplateViewSet, basename='reporttemplate')
router.register(r"sample-components", views.SampleComponentViewSet, basename="sample-components")
router.register(r"generated-reports", views.GeneratedReportViewSet, basename="generatedreport")
router.register(r'investigations', views.InvestigationViewSet, basename='investigation')
router.register(r'nicotine-assay', views.PreparationViewSet, basename='nicotine-assay')
router.register(r"trainings", views.TrainingViewSet, basename="trainings")
router.register(r'inspections', views.IncomingMaterialSampleInspectionViewSet, basename='inspection')
router.register(r"instruments-integration",views.SampleAnalysisResultViewSet,basename="sample-analysis-results",)

urlpatterns = [
    path('', include(router.urls)),
    
    path("profile/", views.UserProfileUpdateView.as_view(), name="user-profile"),
    path('forgot-password/', views.ForgotPasswordView.as_view(), name='forgot-password'),
    path('reset-password/', views.ResetPasswordView.as_view(), name='reset-password'),
    path('verify-otp/', views.VerifyOTPView.as_view(), name='verify-otp'),
    path("login/", views.LoginView.as_view(), name="login"), 
    path("logout/", views.LogoutView.as_view(), name="logout"),
    path('register/', views.RegisterView.as_view(), name='register'),
    path('refresh-login/', views.RefreshLoginView.as_view(), name='refresh-login'),

    path('sample-forms/<int:form_id>/fields/', views.SampleFormSchemaView.as_view()),
    path('sample-forms/<int:form_id>/submit/<int:repetition>/', views.SampleFormSubmitView.as_view()),

    path('request-forms/<int:form_id>/schema/', views.RequestFormSchemaView.as_view(), name='request-form-schema'),
    path('request-forms/<int:form_id>/submit/', views.RequestFormSubmitView.as_view(), name='request-form-submit'),


    path("table-data/", views.DynamicTableDataView.as_view(), name="table-data"),

    path("entries/<int:entry_id>/analyses/", views.EntryAnalysesSchemaView.as_view(), name="entry-analyses-schema"),
    path("entries/<int:entry_id>/analysis/submit/", views.AnalysisResultSubmitView.as_view(), name="analysis-submit"),
    path("entries/<int:entry_id>/analysis/<int:analysis_id>/submit/", views.AnalysisResultSubmitView.as_view(), name="analysis-single"),
    path("requests/<int:request_id>/comment/", views.AddCommentToRequest.as_view(), name="add_request_comment"),

    path("configs/", views.SystemConfigurationListCreateView.as_view(), name="config-list"),
    path("configs/<int:pk>/", views.SystemConfigurationDetailView.as_view(), name="config-detail"),
    path("configs/bulk-update/", views.BulkConfigUpdateView.as_view(), name="bulk-config-update"),
    path("dynamic-report/", views.MultiDynamicReportView.as_view(), name="dynamic-report"),
    path("dynamic-report-schema/", views.MultiDynamicReportSchemaView.as_view(), name="dynamic-report-schema"),

    path('generate-pdf/', views.HTMLToPDFView.as_view(), name='generate-pdf'),

    # path("create-template/", views.ReportTemplateCreateView.as_view(), name="create_template"),
    # path("render-report/", views.RenderReportView.as_view(), name="render_report"),
    path("render-request-report/", views.RenderRequestReportView.as_view(), name="render-request-report"),
    path('dashboard/', views.AnalyticsAPIView.as_view(), name='analytics-dashboard'),
    path("control-chart/chart/",views.ControlChartAPIView.as_view(),name="control-chart",),
    path("control-chart/products/",views.ControlChartProductsAPIView.as_view(),name="control-chart-products",),
    path("control-chart/analyses/",views.ControlChartAnalysesAPIView.as_view(),name="control-chart-analyses",),
    path("control-chart/components/", views.ControlChartComponentsAPIView.as_view(),name="control-chart-components"),


    path("reports/templates/", views.QueryReportTemplateCreateView.as_view(), name="create_template"),
    path("reports/render/", views.QueryReportRenderView.as_view(), name="reportrender"),
    
    path("db-structure/", views.DatabaseStructureView.as_view(), name="db-structure"),
    path('samples/pdf/', views.DynamicFormEntryCompactTicketPDFView.as_view(), name='sample_pdf'),
    path('samples/qc-label-pdf/', views.DynamicFormEntryQCReportPDFView.as_view(),),
    path("preparations/label-pdf/", views.PreparationLabelPDFView.as_view(), name='preparations-label-pdf'),
    path("upload-doc/", views.DocumentUploadView.as_view(), name="upload-doc"),
    path("upload-prep-file/", views.AttachmentUploadView.as_view(), name="upload-prep-file"),
    path("fetch-oracle-batch/", views.FetchBatchView.as_view(), name="fetch-oracle-batch"),

    path("upload-sample-excel/<int:form_id>/",views.ExcelSampleUploadView.as_view(),name="upload-sample-excel"),

    path("2fa/setup/", views.TwoFactorSetupView.as_view(), name="2fa-setup"),
    path("2fa/enable/",  views.TwoFactorEnableView.as_view(), name="2fa-enable"),
    path("2fa/verify/", views.TwoFactorVerifyView.as_view(), name="2fa-verify"),
    path("2fa/disable/", views.TwoFactorDisableView.as_view(), name="2fa-disable"),


    path("component-results/<int:result_id>/documents/",views.ComponentResultDocumentView.as_view(), name="component-result-documents",),
    path("component-result-documents/<int:document_id>/",views.ComponentResultDocumentDeleteView.as_view(),name="component-result-document-delete",),
    path("notifications/", views.NotificationListView.as_view(), name="notification-list",),
    path("notifications/<int:notification_id>/read/", views.MarkNotificationReadView.as_view(), name="mark-notification-read",),
    path("oracle/lot-status-update/", views.OracleLotStatusUpdateView.as_view(),name="oracle-lot-status-update",),
]
