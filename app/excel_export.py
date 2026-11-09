
import json
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from django.http import HttpResponse
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework import status


class ExcelExportMixin:

    export_fields = None

    @action(
        detail=False,
        methods=["POST"],
        url_path="export-excel"
    )
    def export_excel(self, request):

        selected_ids = request.data.get("ids", [])

        if not isinstance(selected_ids, list) or not selected_ids:
            return Response(
                {"error": "Please select at least one record."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Apply existing filters and permissions
        queryset = self.filter_queryset(self.get_queryset())

        queryset = queryset.filter(pk__in=selected_ids)

        if not queryset.exists():
            return Response(
                {"error": "No matching records found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = self.get_serializer(queryset, many=True)
        records = serializer.data

        # Determine export columns
        if self.export_fields:
            fields = self.export_fields
        else:
            fields = list(records[0].keys())

        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "Export"

        # Header row
        headers = [
            field.replace("_", " ").title()
            for field in fields
        ]

        worksheet.append(headers)

        # Header styling
        for cell in worksheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(
                start_color="2F5597",
                end_color="2F5597",
                fill_type="solid"
            )
            cell.alignment = Alignment(horizontal="center")

        # Data rows
        for record in records:
            row = []

            for field in fields:
                value = record.get(field, "")

                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)

                if value is None:
                    value = ""

                row.append(value)

            worksheet.append(row)

        # Adjust column widths
        for column in worksheet.columns:
            max_length = max(
                len(str(cell.value or ""))
                for cell in column
            )
            worksheet.column_dimensions[
                column[0].column_letter
            ].width = min(max_length + 3, 40)

        # Generate Excel response
        output = BytesIO()
        workbook.save(output)
        output.seek(0)

        model = self.get_queryset().model
        filename = f"{model.__name__}_export.xlsx"

        response = HttpResponse(
            output.getvalue(),
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            )
        )

        response["Content-Disposition"] = (
            f'attachment; filename="{filename}"'
        )

        return response
