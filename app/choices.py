from django.db import models

class UserRole(models.TextChoices):
    ADMIN = "Admin", "Admin"
    USER = "User", "User"


class ComponentTypes(models.TextChoices):
    TEXT = "Text", "Text"
    NUMBERIC = "Numeric", "Numeric"
    LIST = "List", "List"


class ActionType(models.TextChoices):
    CALIBRATION = 'Calibration', 'Calibration'
    PREVENTION = 'Prevention', 'Prevention'

class ListType(models.TextChoices):
    ANALYSESLIST ='analyses_list', 'Analyses List'
    SAMPLEFORMFIELD = 'sample_form_field', 'Sample Form Field',
    COMPONENT = 'component', 'Component',
    REQUESTFORMFIELD = 'request_form_field', 'Request Form Field',
    MAILLIST = 'mail_list', 'Mail List',
    

class RoundingChoices(models.IntegerChoices):
    HALF_UP = 1, "Decimal Places W/0.5 Up"
    HALF_ODD_UP = 2, "Decimal Places W/0.5 Odd Up"

# Nonconformity 

class NonconformityCategory(models.TextChoices):
    TESTING_ANALYTICAL = "TESTING_ANALYTICAL", "Testing & Analytical Error"
    EQUIPMENT_CALIBRATION = "EQUIPMENT_CALIBRATION", "Equipment & Calibration"
    SAMPLE_HANDLING = "SAMPLE_HANDLING", "Sample Handling & Integrity"
    DOCUMENT_RECORD = "DOCUMENT_RECORD", "Documentation & Records"
    SUPPLIER_REAGENT = "SUPPLIER_REAGENT", "Supplier, Reagent & Consumables"
    AUDIT_COMPLAINT = "AUDIT_COMPLAINT", "Internal Audit & Customer Complaint"


class SeverityLevel(models.TextChoices):
    LOW = "LOW", "Low (Observation)"
    MINOR = "MINOR", "Minor"
    MAJOR = "MAJOR", "Major"
    CRITICAL = "CRITICAL", "Critical"


SEVERITY_GUIDELINES = {
    SeverityLevel.LOW: {
        "label": "Low (Observation)",
        "requires_hold": False,
        "sla_days": 14,
        "description": "Minor administrative or clerical issue with zero impact on test result validity."
    },
    SeverityLevel.MINOR: {
        "label": "Minor",
        "requires_hold": False,
        "sla_days": 7,
        "description": "Isolated procedural deviation; test results remain scientifically valid after correction."
    },
    SeverityLevel.MAJOR: {
        "label": "Major",
        "requires_hold": True,
        "sla_days": 3,
        "description": "Directly affects result reliability (e.g., calibration/QC failure). Requires immediate sample/report hold."
    },
    SeverityLevel.CRITICAL: {
        "label": "Critical",
        "requires_hold": True,
        "sla_days": 1,
        "description": "Severe ISO 17025 breach or invalid report already released to client. Requires recall and urgent CAPA."
    }
}