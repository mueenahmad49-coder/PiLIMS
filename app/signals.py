"""
Model-level activity logging for EVERY model in the system.

create / update / status_change / soft_delete / restore / delete / m2m changes
are recorded automatically with a field-level diff:

    changes = {"old": {"status": "completed"}, "new": {"status": "release"}}

NOTE: ``QuerySet.update()``, ``bulk_create()`` and ``bulk_update()`` bypass
Django signals - call ``log_activity(...)`` explicitly around those.
"""

from django.conf import settings
from django.contrib.auth.signals import user_login_failed
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from django.dispatch import receiver

from app.activity import (  # re-exported for backward compatibility
    activity_table_exists,
    diff_dicts,
    get_current_user,
    log_activity,
    model_to_dict,
    set_current_user,
)

# Models never logged (the log itself, framework / auth-token tables).
IGNORED_MODELS = set(
    getattr(
        settings,
        "ACTIVITY_IGNORED_MODELS",
        ["Activity", "Session", "LogEntry", "Permission", "ContentType", "Migration", "Token", "TokenProxy"],
    )
)
IGNORED_APPS = set(
    getattr(
        settings,
        "ACTIVITY_IGNORED_APPS",
        ["sessions", "admin", "contenttypes", "authtoken", "migrations",
         "django_celery_beat", "django_celery_results"],
    )
)

# Fields whose change alone is not a user activity (e.g. last_activity is
# saved on every authenticated request by IdleTimeoutTokenAuthentication).
NOISE_FIELDS = set(
    getattr(
        settings,
        "ACTIVITY_NOISE_FIELDS",
        ["updated_at", "created_at", "last_activity", "last_login"],
    )
)

STATUS_FIELDS = set(getattr(settings, "ACTIVITY_STATUS_FIELDS", ["status"]))
SOFT_DELETE_FIELD = "is_deleted"


def _tracked(sender):
    meta = getattr(sender, "_meta", None)
    if meta is None:
        return False
    if sender.__name__ in IGNORED_MODELS or meta.app_label in IGNORED_APPS:
        return False
    if meta.auto_created:  # implicit M2M through tables
        return False
    return True


def _label(instance):
    return f"{instance.__class__.__name__} #{instance.pk}"


# -----------------------------
# STORE OLD DATA BEFORE UPDATE
# -----------------------------
@receiver(pre_save, dispatch_uid="activity_pre_save")
def store_old_data(sender, instance, raw=False, update_fields=None, **kwargs):
    instance._activity_old = None
    if raw or not _tracked(sender) or not instance.pk:
        return
    # Skip the extra query when only noise fields are being saved
    if update_fields and set(update_fields) <= NOISE_FIELDS:
        return
    try:
        old = sender._default_manager.filter(pk=instance.pk).first()
        # stored on the instance -> safe for nested / concurrent saves
        instance._activity_old = model_to_dict(old) if old else None
    except Exception:
        instance._activity_old = None


# -----------------------------
# CREATE + UPDATE LOGGING
# -----------------------------
@receiver(post_save, dispatch_uid="activity_post_save")
def log_create_update(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw or not _tracked(sender):
        return

    try:
        # Noise-only saves (e.g. last_activity on every authenticated request)
        # are never logged: return before snapshotting the instance.
        if (
            not created
            and getattr(instance, "_activity_old", None) is None
            and update_fields
            and set(update_fields) <= NOISE_FIELDS
        ):
            return

        name = sender.__name__
        new = model_to_dict(instance)

        if created:
            log_activity(
                action="create",
                model_name=name,
                object_id=instance.pk,
                description=f"Created {_label(instance)}",
                changes={"old": None, "new": new},
                on_commit=True,
                count_as_model_event=True,
            )
            return

        old = getattr(instance, "_activity_old", None)
        if old is None:
            # Old state unknown (e.g. only noise fields saved) -> nothing to diff
            if update_fields and set(update_fields) <= NOISE_FIELDS:
                return
            old_changed, new_changed = {}, {
                k: v for k, v in new.items()
                if k not in NOISE_FIELDS and (not update_fields or k in update_fields)
            }
        else:
            old_changed, new_changed = diff_dicts(old, new, ignore=NOISE_FIELDS)
            if not new_changed:
                return  # saved without any real change

        action = "update"
        description = f"Updated {_label(instance)}: {', '.join(new_changed.keys())}"

        status_field = next((f for f in STATUS_FIELDS if f in new_changed), None)
        if SOFT_DELETE_FIELD in new_changed:
            if new_changed[SOFT_DELETE_FIELD]:
                action, description = "soft_delete", f"Soft deleted {_label(instance)}"
            else:
                action, description = "restore", f"Restored {_label(instance)}"
        elif status_field:
            action = "status_change"
            description = (
                f"{_label(instance)} {status_field} changed: "
                f"{old_changed.get(status_field)} -> {new_changed[status_field]}"
            )

        log_activity(
            action=action,
            model_name=name,
            object_id=instance.pk,
            description=description,
            changes={"old": old_changed, "new": new_changed},
            on_commit=True,
            count_as_model_event=True,
        )
    except Exception as e:
        print(f"[Activity Signal Error] {sender.__name__}: {e}")
    finally:
        instance._activity_old = None


# -----------------------------
# DELETE LOGGING
# -----------------------------
@receiver(post_delete, dispatch_uid="activity_post_delete")
def log_delete(sender, instance, **kwargs):
    if not _tracked(sender):
        return
    try:
        log_activity(
            action="delete",
            model_name=sender.__name__,
            object_id=instance.pk,
            description=f"Deleted {_label(instance)}",
            changes={"old": model_to_dict(instance), "new": None},
            on_commit=True,
            count_as_model_event=True,
        )
    except Exception as e:
        print(f"[Activity Delete Signal Error] {sender.__name__}: {e}")


# -----------------------------
# MANY-TO-MANY LOGGING (roles, user_groups, ...)
# -----------------------------
@receiver(m2m_changed, dispatch_uid="activity_m2m_changed")
def log_m2m(sender, instance, action, reverse, model, pk_set, **kwargs):
    if action not in ("post_add", "post_remove", "post_clear"):
        return
    if not _tracked(instance.__class__):
        return
    if action != "post_clear" and not pk_set:
        return
    try:
        # Find the field name on the instance for this through table
        field_name = model.__name__
        for f in instance._meta.many_to_many:
            if f.remote_field.through is sender:
                field_name = f.name
                break

        ids = sorted(pk_set or [])
        verb = {"post_add": "m2m_add", "post_remove": "m2m_remove", "post_clear": "m2m_clear"}[action]
        text = {"post_add": "added to", "post_remove": "removed from", "post_clear": "cleared"}[action]

        log_activity(
            action=verb,
            model_name=instance.__class__.__name__,
            object_id=instance.pk,
            description=(
                f"{_label(instance)} {field_name} cleared" if verb == "m2m_clear"
                else f"{model.__name__} {ids} {text} {_label(instance)}.{field_name}"
            ),
            changes={"field": field_name, "related_model": model.__name__, "ids": ids},
            on_commit=True,
            count_as_model_event=True,
        )
    except Exception as e:
        print(f"[Activity M2M Signal Error] {instance.__class__.__name__}: {e}")


# -----------------------------
# FAILED LOGIN (fired by django.contrib.auth.authenticate)
# -----------------------------
@receiver(user_login_failed, dispatch_uid="activity_login_failed")
def log_login_failed(sender, credentials, request=None, **kwargs):
    try:
        identifier = credentials.get("email") or credentials.get("username")
        log_activity(
            user=None,
            action="login_failed",
            model_name="User",
            description=f"Failed login attempt for {identifier}",
            extra={"identifier": identifier},
        )
    except Exception as e:
        print(f"[Activity Login Signal Error]: {e}")
