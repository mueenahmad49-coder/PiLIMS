import logging
import threading
from urllib.parse import unquote

from django.conf import settings
from django.core.files.storage import default_storage
from django.core.mail import EmailMultiAlternatives
from django.db import transaction

from app.models import Notification, User

logger = logging.getLogger(__name__)


# Must match the module value stored in your Permission table.
SAMPLE_MODULE = "app_dynamicformentry"


# -----------------------------------------------------------------
# Generic email sender – call from anywhere.
# -----------------------------------------------------------------
def send_email(subject, message, recipients, html_message=None, attachments=None):
    """
    Send an email in a background thread after the current DB transaction
    commits, so it never blocks or breaks the request.
    `recipients` can be a single address or an iterable of addresses.
    `attachments` is an optional list of (filename, content_bytes, mimetype).
    """
    if isinstance(recipients, str):
        recipients = [recipients]
    recipients = sorted({r for r in (recipients or []) if r})
    if not recipients:
        logger.warning("Email '%s' skipped: no recipients with an email address", subject)
        return

    def _send():
        logger.info(
            "Sending email '%s' from %s via %s:%s to %s",
            subject, settings.DEFAULT_FROM_EMAIL,
            settings.EMAIL_HOST, settings.EMAIL_PORT, recipients,
        )
        try:
            email = EmailMultiAlternatives(
                subject, message, settings.DEFAULT_FROM_EMAIL, recipients,
            )
            if html_message:
                email.attach_alternative(html_message, "text/html")
            for filename, content, mimetype in attachments or []:
                email.attach(filename, content, mimetype)
            sent = email.send(fail_silently=False)
            if sent:
                logger.info("Email SENT '%s' to %s", subject, recipients)
            else:
                logger.warning("Email NOT sent '%s' to %s (server accepted 0 messages)", subject, recipients)
        except Exception:
            logger.exception("Email FAILED '%s' to %s", subject, recipients)

    transaction.on_commit(
        lambda: threading.Thread(target=_send, daemon=True).start()
    )


def get_notification_recipients(notification):
    """Emails of users who can see this notification (same rules as NotificationListView)."""
    users = User.objects.filter(is_active=True).exclude(email__isnull=True).exclude(email="")

    if notification.audience == "permission":
        users = users.filter(
            roles__permissions__module=notification.required_module,
            roles__permissions__action=notification.required_action,
        )

    return list(users.values_list("email", flat=True).distinct())


def notify(**fields):
    """Create an in-app notification and email it to its audience."""
    notification = Notification.objects.create(**fields)
    send_email(
        subject=f"[LIMS] {notification.title}",
        message=notification.message,
        recipients=get_notification_recipients(notification),
    )
    return notification


def create_sample_logged_notification(sample):
    return notify(
        notification_type="sample_logged",
        audience="all",
        title="Sample Logged",
        message=f"Sample {sample.sample_text_id} has been logged.",
        sample=sample,
    )


def create_sample_completed_notification(sample):
    return notify(
        notification_type="sample_completed",
        audience="permission",
        required_module=SAMPLE_MODULE,
        required_action="release",
        title="Sample Completed",
        message=f"Sample {sample.sample_text_id} has been completed.",
        sample=sample,
    )


def create_out_of_specs_notification(
    sample,
    component_name,
    result_value,
):
    return notify(
        notification_type="out_of_specs",
        audience="permission",
        required_module=SAMPLE_MODULE,
        required_action="release",
        title="Results Out of Specs",
        message=(
            f"Sample {sample.sample_text_id}: "
            f"{component_name} result ({result_value}) "
            "is out of specs."
        ),
        sample=sample,
    )


# Must match the module value stored in your Permission table.
INSPECTION_MODULE = "incoming_material_sample_inspection"


def _inspection_label(inspection):
    material = getattr(inspection, "material", None)
    return f"{inspection.inspection_sheet_no}" + (f" ({material})" if material else "")


def create_inspection_updated_notification(inspection, user):
    return notify(
        notification_type="inspection_updated",
        audience="permission",
        required_module=INSPECTION_MODULE,
        required_action="view",
        title="Inspection Updated",
        message=f"Incoming material inspection {_inspection_label(inspection)} was edited by {user.name}.",
    )


def create_inspection_deleted_notification(inspection, user):
    return notify(
        notification_type="inspection_deleted",
        audience="permission",
        required_module=INSPECTION_MODULE,
        required_action="view",
        title="Inspection Deleted",
        message=f"Incoming material inspection {_inspection_label(inspection)} was deleted by {user.name}.",
    )


# Name of the QueryReportTemplate used for the final COA.
COA_TEMPLATE_NAME = "COA New"


def _read_report_pdf(report):
    """Return the PDF bytes for a GeneratedReport, or None if missing."""
    path = unquote(report.pdf_url or "")
    if path.startswith(settings.MEDIA_URL):
        path = path[len(settings.MEDIA_URL):]
    try:
        with default_storage.open(path, "rb") as f:
            return f.read()
    except Exception:
        logger.exception("Could not read COA PDF '%s' for sample %s", report.pdf_url, report.sample_id)
        return None


def send_sample_released_email(sample):
    """Email every active LIMS user that the sample is released, with the final COA attached."""
    report = (
        sample.generated_reports
        .filter(template__name=COA_TEMPLATE_NAME)
        .exclude(pdf_url="")
        .order_by("-created_at")
        .first()
    )

    attachments = []
    if report:
        content = _read_report_pdf(report)
        if content:
            attachments.append((f"COA_{sample.sample_text_id}.pdf", content, "application/pdf"))
    if not attachments:
        logger.warning("Sample %s released but no COA PDF found to attach", sample.sample_text_id)

    recipients = (
        User.objects.filter(is_active=True)
        .exclude(email__isnull=True).exclude(email="")
        .values_list("email", flat=True)
    )

    send_email(
        subject=f"[LIMS] Sample {sample.sample_text_id} Released",
        message=(
            f"Sample {sample.sample_text_id} has been released.\n\n"
            + ("Please find the final COA report attached."
               if attachments else "The final COA report could not be attached.")
        ),
        recipients=list(recipients),
        attachments=attachments,
    )
