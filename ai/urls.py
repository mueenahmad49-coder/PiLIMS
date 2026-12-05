from django.urls import path
from ai.views import (
    CAPAClassifyView,
    CAPADraftApproveView,
    CAPADraftDetailView,
    CAPAFishboneGenerateView,
    CAPAFishboneReviewView,
    CAPAFiveWhysGenerateView,
    CAPAFiveWhysWorkflowView,
    CAPASimilarCasesView,
    CAPASuggestionsView,
    CertificateDetailView,
    CertificateOCRApproveView,
    CertificateOCRExtractView,
    CertificateOCRReviewView,
    CertificateUploadView,
)

urlpatterns = [
    path("ocr/certificates/", CertificateUploadView.as_view(), name="ai-ocr-certificates"),
    path("ocr/certificates/<uuid:document_id>/", CertificateDetailView.as_view(), name="ai-ocr-detail"),
    path("ocr/certificates/<uuid:document_id>/extract/", CertificateOCRExtractView.as_view(), name="ai-ocr-extract"),
    path("ocr/certificates/<uuid:document_id>/review/", CertificateOCRReviewView.as_view(), name="ai-ocr-review"),
    path("ocr/certificates/<uuid:document_id>/approve/", CertificateOCRApproveView.as_view(), name="ai-ocr-approve"),
    path("capa/classify/", CAPAClassifyView.as_view(), name="ai-capa-classify"),
    path("capa/similar-cases/", CAPASimilarCasesView.as_view(), name="ai-capa-similar-cases"),
    path("capa/drafts/<uuid:analysis_id>/", CAPADraftDetailView.as_view(), name="ai-capa-draft-detail"),
    path("capa/drafts/<uuid:analysis_id>/five-whys/workflow/", CAPAFiveWhysWorkflowView.as_view(), name="ai-capa-5whys-workflow"),
    path("capa/drafts/<uuid:analysis_id>/five-whys/generate/", CAPAFiveWhysGenerateView.as_view(), name="ai-capa-5whys-generate"),
    path("capa/drafts/<uuid:analysis_id>/fishbone/generate/", CAPAFishboneGenerateView.as_view(), name="ai-capa-fishbone-generate"),
    path("capa/drafts/<uuid:analysis_id>/fishbone/review/", CAPAFishboneReviewView.as_view(), name="ai-capa-fishbone-review"),
    path("capa/drafts/<uuid:analysis_id>/suggestions/", CAPASuggestionsView.as_view(), name="ai-capa-suggestions"),
    path("capa/drafts/<uuid:analysis_id>/approve/", CAPADraftApproveView.as_view(), name="ai-capa-approve"),
]