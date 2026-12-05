import os
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from django.core.exceptions import ObjectDoesNotExist
from ai.services.ocr_review import (
    approve_and_commit_ocr_draft,
    review_ocr_extraction_draft,
)
from ai.models import CAPAAnalysisDraft, CertificateDocument, OCRExtractionDraft
from ai.serializers import CAPAAnalysisDraftSerializer, CertificateDocumentSerializer
from ai.services.capa_suggestions import (
    apply_fishbone_review,
    approve_capa_draft,
    generate_advisory_suggestions,
)
from ai.services.field_parser import extract_structured_fields
from ai.services.fishbone_analyzer import generate_fishbone_6m
from ai.services.five_whys_generator import generate_five_whys_draft
from ai.services.five_whys_workflow import initialize_five_whys_workflow
from ai.services.nc_classifier import classify_nonconformity
from ai.services.ocr_engine import detect_and_recognize_text
from app.models import Investigation
from app.permissions import HasModulePermission

from ai.services.similar_case_retriever import retrieve_similar_nonconformities


class CertificateUploadView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [MultiPartParser, FormParser]
    required_permission_module = "ai_certificatedocument"
    required_permission_action = "create"

    def get(self, request):
        queryset = CertificateDocument.objects.filter(is_deleted=False).select_related("ocr_draft")
        serializer = CertificateDocumentSerializer(
            queryset, many=True, context={"request": request}
        )
        return Response(serializer.data)

    def post(self, request):
        serializer = CertificateDocumentSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)

        uploaded_file = serializer.validated_data["file"]
        ext = os.path.splitext(uploaded_file.name)[1].lower()
        checksum = CertificateDocument.compute_sha256(uploaded_file)

        doc = serializer.save(
            original_filename=uploaded_file.name,
            file_extension=ext,
            file_size_bytes=uploaded_file.size,
            sha256_checksum=checksum,
            uploaded_by=request.user,
            status="processing",
        )

        try:
            ocr_result = detect_and_recognize_text(doc.file.path, doc.file_extension)
            parsed = extract_structured_fields(
                ocr_result["raw_ocr_blocks"],
                ocr_result["full_extracted_text"],
                document_type=doc.document_type,
            )
            OCRExtractionDraft.objects.update_or_create(
                document=doc,
                defaults={
                    "engine_used": ocr_result["engine_used"],
                    "raw_ocr_blocks": ocr_result["raw_ocr_blocks"],
                    "full_extracted_text": ocr_result["full_extracted_text"],
                    "extracted_fields": parsed["extracted_fields"],
                    "field_confidences": parsed["field_confidences"],
                    "low_confidence_flags": parsed["low_confidence_flags"],
                    "validation_warnings": parsed["validation_warnings"],
                    "overall_confidence": ocr_result["overall_confidence"],
                },
            )
            doc.status = "ready_for_review"
            doc.save(update_fields=["status", "updated_at"])
        except Exception as exc:
            doc.status = "failed"
            doc.save(update_fields=["status", "updated_at"])
            return Response(
                {"detail": f"OCR processing failed: {str(exc)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        doc.refresh_from_db()
        return Response(
            CertificateDocumentSerializer(doc, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class CertificateOCRExtractView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    required_permission_module = "ai_certificatedocument"
    required_permission_action = "view"

    def post(self, request, document_id):
        doc = get_object_or_404(CertificateDocument, id=document_id, is_deleted=False)
        ocr_result = detect_and_recognize_text(doc.file.path, doc.file_extension)
        parsed = extract_structured_fields(
            ocr_result["raw_ocr_blocks"],
            ocr_result["full_extracted_text"],
            document_type=doc.document_type,
        )
        OCRExtractionDraft.objects.update_or_create(
            document=doc,
            defaults={
                "engine_used": ocr_result["engine_used"],
                "raw_ocr_blocks": ocr_result["raw_ocr_blocks"],
                "full_extracted_text": ocr_result["full_extracted_text"],
                "extracted_fields": parsed["extracted_fields"],
                "field_confidences": parsed["field_confidences"],
                "low_confidence_flags": parsed["low_confidence_flags"],
                "validation_warnings": parsed["validation_warnings"],
                "overall_confidence": ocr_result["overall_confidence"],
            },
        )
        doc.status = "ready_for_review"
        doc.save(update_fields=["status", "updated_at"])
        return Response(CertificateDocumentSerializer(doc, context={"request": request}).data)


class CAPAClassifyView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_capaanalysisdraft"
    required_permission_action = "create"

    def post(self, request):
        investigation_id = request.data.get("investigation_id")
        description = (request.data.get("incident_description") or "").strip()
        lab_section = (request.data.get("lab_section") or "").strip()

        investigation = None
        if investigation_id:
            investigation = get_object_or_404(Investigation, id=investigation_id)
            if not description:
                description = investigation.rejection_reason

        if not description:
            return Response(
                {"detail": "Provide 'incident_description' or a valid 'investigation_id'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        prediction = classify_nonconformity(description, lab_section=lab_section)

        draft = CAPAAnalysisDraft.objects.create(
            investigation=investigation,
            incident_description=description,
            lab_section=lab_section,
            predicted_category=prediction["predicted_category"],
            predicted_scenario_code=prediction["predicted_scenario_code"],
            iso17025_clause=prediction["iso17025_clause"],
            clause_title=prediction["clause_title"],
            predicted_severity=prediction["predicted_severity"],
            classification_confidence=prediction["classification_confidence"],
            classification_explanation=prediction["classification_explanation"],
            final_category=prediction["predicted_category"],
            final_severity=prediction["predicted_severity"],
            is_ai_generated=True,
            created_by=request.user,
        )

        payload = CAPAAnalysisDraftSerializer(draft).data
        payload["top_reference_cases"] = prediction["top_reference_cases"]
        return Response(payload, status=status.HTTP_201_CREATED)

#  when form React UI edit category/severity save into database 
class CAPADraftDetailView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_capaanalysisdraft"
    required_permission_action = "view"

    def get(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        return Response(CAPAAnalysisDraftSerializer(draft).data, status=status.HTTP_200_OK)

    def patch(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        if draft.approval_status == "approved":
            return Response(
                {"detail": "Approved CAPA drafts cannot be modified."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        updated_fields = ["updated_at"]
        for field in ("final_category", "final_severity", "reviewer_notes"):
            if field in request.data and request.data[field] is not None:
                setattr(draft, field, str(request.data[field]).strip())
                updated_fields.append(field)

        draft.save(update_fields=updated_fields)
        return Response(CAPAAnalysisDraftSerializer(draft).data, status=status.HTTP_200_OK)


class CAPAFiveWhysWorkflowView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    required_permission_module = "ai_capaanalysisdraft"
    required_permission_action = "view"

    def get(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        workflow_payload = initialize_five_whys_workflow(draft)
        return Response(workflow_payload, status=status.HTTP_200_OK)


class CAPAFiveWhysGenerateView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_capaanalysisdraft"
    required_permission_action = "update"

    def post(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        result = generate_five_whys_draft(draft)
        return Response(result, status=status.HTTP_200_OK)

    def patch(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        updated_steps = request.data.get("five_whys_chain")
        if not isinstance(updated_steps, list) or len(updated_steps) != 5:
            return Response(
                {"detail": "Provide 'five_whys_chain' as a list of exactly 5 step objects."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing_by_step = {
            item.get("step"): item.get("cause", "") for item in (draft.five_whys_chain or [])
        }
        normalized_chain = []
        for idx, item in enumerate(updated_steps, start=1):
            new_cause = (item.get("cause") or "").strip()
            was_edited = new_cause != existing_by_step.get(idx, "")
            normalized_chain.append({
                "step": idx,
                "why_question": item.get("why_question") or f"Why #{idx}",
                "cause": new_cause,
                "is_ai_generated": item.get("is_ai_generated", True),
                "is_edited_by_user": bool(item.get("is_edited_by_user") or was_edited),
            })

        draft.five_whys_chain = normalized_chain
        draft.five_whys_workflow_state = "reviewed"
        draft.save(update_fields=["five_whys_chain", "five_whys_workflow_state", "updated_at"])

        return Response(
            {
                "analysis_id": str(draft.id),
                "workflow_state": draft.five_whys_workflow_state,
                "root_cause_summary": normalized_chain[-1]["cause"],
                "five_whys_chain": normalized_chain,
            },
            status=status.HTTP_200_OK,
        )


class CAPAFishboneGenerateView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_capaanalysisdraft"
    required_permission_action = "update"

    def post(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        result = generate_fishbone_6m(draft)
        return Response(result, status=status.HTTP_200_OK)


class CAPAFishboneReviewView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_capaanalysisdraft"
    required_permission_action = "update"

    def patch(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        try:
            updated_draft = apply_fishbone_review(draft, request.data)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(CAPAAnalysisDraftSerializer(updated_draft).data, status=status.HTTP_200_OK)


class CAPASuggestionsView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_capaanalysisdraft"
    required_permission_action = "update"

    def post(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        suggestions = generate_advisory_suggestions(draft)
        return Response(
            {
                "analysis_id": str(draft.id),
                "approval_status": draft.approval_status,
                "fishbone_suggestions": suggestions,
            },
            status=status.HTTP_200_OK,
        )

    def patch(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        if draft.approval_status == "approved":
            return Response(
                {"detail": "Cannot modify suggestions on an already approved CAPA draft."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        suggestions = draft.fishbone_suggestions or generate_advisory_suggestions(draft)
        incoming_plan = request.data.get("capa_action_plan")
        if isinstance(incoming_plan, dict):
            plan = suggestions.get("capa_action_plan", {})
            for key in ("immediate_correction", "corrective_action", "preventive_action", "effectiveness_check"):
                if key in incoming_plan and incoming_plan[key] is not None:
                    plan[key] = str(incoming_plan[key]).strip()
            plan["is_edited_by_user"] = True
            suggestions["capa_action_plan"] = plan

        if "recommended_owner_role" in request.data and request.data["recommended_owner_role"]:
            suggestions["recommended_owner_role"] = str(request.data["recommended_owner_role"]).strip()

        draft.fishbone_suggestions = suggestions
        draft.save(update_fields=["fishbone_suggestions", "updated_at"])
        return Response(
            {
                "analysis_id": str(draft.id),
                "approval_status": draft.approval_status,
                "fishbone_suggestions": draft.fishbone_suggestions,
            },
            status=status.HTTP_200_OK,
        )


class CAPADraftApproveView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_capaanalysisdraft"
    required_permission_action = "update"

    def post(self, request, analysis_id):
        draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
        reviewer_notes = request.data.get("reviewer_notes", "")
        try:
            approved_draft = approve_capa_draft(
                draft=draft,
                user=request.user,
                reviewer_notes=reviewer_notes,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(CAPAAnalysisDraftSerializer(approved_draft).data, status=status.HTTP_200_OK)
    
    
    
    
class CertificateDetailView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    required_permission_module = "ai_certificatedocument"
    required_permission_action = "view"

    def get(self, request, document_id):
        doc = get_object_or_404(
            CertificateDocument.objects.select_related("ocr_draft"),
            id=document_id,
            is_deleted=False,
        )
        return Response(
            CertificateDocumentSerializer(doc, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class CertificateOCRReviewView(APIView):
    """S1-12: Human-in-the-loop review and correction of extracted OCR fields."""

    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_certificatedocument"
    required_permission_action = "update"

    def patch(self, request, document_id):
        doc = get_object_or_404(CertificateDocument, id=document_id, is_deleted=False)
        corrected_fields = request.data.get("extracted_fields")
        reviewer_notes = request.data.get("reviewer_notes")
        dismissed_warnings = request.data.get("dismissed_warnings")

        try:
            updated_doc = review_ocr_extraction_draft(
                doc=doc,
                user=request.user,
                corrected_fields=corrected_fields,
                reviewer_notes=reviewer_notes,
                dismissed_warnings=dismissed_warnings,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            CertificateDocumentSerializer(updated_doc, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class CertificateOCRApproveView(APIView):
    """S1-13: Approve verified OCR draft and commit data into piLIMS records."""

    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_certificatedocument"
    required_permission_action = "update"

    def post(self, request, document_id):
        doc = get_object_or_404(CertificateDocument, id=document_id, is_deleted=False)
        try:
            approved_doc = approve_and_commit_ocr_draft(
                doc=doc,
                user=request.user,
                instrument_id=request.data.get("instrument_id"),
                inspection_id=request.data.get("inspection_id"),
                reviewer_notes=request.data.get("reviewer_notes", ""),
                acknowledge_warnings=bool(request.data.get("acknowledge_warnings", False)),
            )
        except ObjectDoesNotExist as exc:
            return Response(
                {"detail": f"Linked LIMS record not found: {str(exc)}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            CertificateDocumentSerializer(approved_doc, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


    # Retrieve similar past nonconformities with permission checks & no-match handling.
class CAPASimilarCasesView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [JSONParser]
    required_permission_module = "ai_capaanalysisdraft"
    required_permission_action = "view"

    def post(self, request):
        description = (request.data.get("incident_description") or "").strip()
        lab_section = (request.data.get("lab_section") or "").strip()
        analysis_id = request.data.get("analysis_id")
        top_k = int(request.data.get("top_k", 5))

        if analysis_id and not description:
            draft = get_object_or_404(CAPAAnalysisDraft, id=analysis_id)
            description = draft.incident_description
            lab_section = lab_section or draft.lab_section

        if not description:
            return Response(
                {"detail": "Provide 'incident_description' or a valid 'analysis_id'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = retrieve_similar_nonconformities(
            query_description=description,
            user=request.user,
            lab_section=lab_section,
            top_k=min(max(top_k, 1), 10),
        )
        return Response(result, status=status.HTTP_200_OK)