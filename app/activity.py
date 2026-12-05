"""
Central activity / audit-trail engine.

Three sources feed the ``Activity`` table, all through :func:`log_activity`:

1. ``app.middleware.ActivityMiddleware`` - one row per API operation
   (view / list / custom actions such as ``update_status``, exports, downloads,
   failed requests ...).
2. ``app.signals`` - one row per model change (create / update /
   status_change / soft_delete / restore / delete / m2m add/remove).
3. Explicit ``log_activity(...)`` calls for things signals cannot see
   (``queryset.update()``, bulk operations, login / logout ...).

Rows produced by the same HTTP request share the same ``request_id`` so the
whole operation (request + every data change it caused) can be grouped.
"""

import contextvars
import datetime
import decimal
import re
import uuid

from django.conf import settings
from django.db import connection, transaction

# --------------------------------------------------------------------------
# Request context
# --------------------------------------------------------------------------

_context = contextvars.ContextVar("activity_context", default=None)


def start_context(request=None):
    """Begin a new activity context (called by the middleware per request)."""
    ctx = {
        "request": request,
        "user": None,  # explicit override via set_current_user()
        "request_id": uuid.uuid4().hex,
        "ip_address": get_client_ip(request) if request is not None else None,
        "path": getattr(request, "path", None),
        "method": getattr(request, "method", None),
        "model_events": 0,
        "events": 0,
    }
    return _context.set(ctx)


def end_context(token):
    try:
        _context.reset(token)
    except Exception:
        _context.set(None)


def get_context():
    return _context.get() or {}


def set_current_user(user):
    ctx = _context.get()
    if ctx is None:
        ctx = {"request": None, "request_id": None, "model_events": 0}
        _context.set(ctx)
    ctx["user"] = user


def get_current_user():
    """
    Current user for the running request.

    DRF writes the authenticated (token) user back onto the underlying Django
    request, so reading it lazily here gives the correct user for signals
    fired from inside any DRF view - no per-view mixin needed.
    """
    ctx = _context.get() or {}
    user = ctx.get("user")
    if user is None and ctx.get("request") is not None:
        user = getattr(ctx["request"], "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return user
    return None


def get_client_ip(request):
    if request is None:
        return None
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


# --------------------------------------------------------------------------
# Serialization helpers
# --------------------------------------------------------------------------

SENSITIVE_KEYS = set(
    getattr(
        settings,
        "ACTIVITY_SENSITIVE_FIELDS",
        [
            "password", "new_password", "old_password", "confirm_password",
            "password1", "password2", "token", "key", "secret",
            "otp", "otp_secret", "totp_secret", "two_fa_secret",
            "access", "refresh", "authorization",
        ],
    )
)
MASK = "******"


def _is_sensitive(key):
    k = str(key).lower()
    return k in SENSITIVE_KEYS or "password" in k or "secret" in k


def to_jsonable(value, _depth=0):
    """Convert any python / django value into something JSONField can store."""
    if _depth > 6:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return value.total_seconds()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    # FieldFile / ImageFieldFile
    if hasattr(value, "field") and hasattr(value, "storage") and hasattr(value, "name"):
        return value.name or None
    # Uploaded files
    if hasattr(value, "read") and hasattr(value, "name"):
        return f"<file: {getattr(value, 'name', '')}>"
    if isinstance(value, dict):
        return {
            str(k): (MASK if _is_sensitive(k) else to_jsonable(v, _depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(v, _depth + 1) for v in value]
    if hasattr(value, "pk"):  # model instance
        return value.pk
    return str(value)


def mask_sensitive(data):
    return to_jsonable(data)


def model_to_dict(instance, include_m2m=False):
    """Snapshot of a model instance (concrete fields, FK as id)."""
    data = {}
    for field in instance._meta.concrete_fields:
        try:
            value = getattr(instance, field.attname)  # FK -> raw id, no query
        except Exception:
            continue
        name = field.name
        data[name] = MASK if _is_sensitive(name) else to_jsonable(value)

    if include_m2m and instance.pk:
        for m2m in instance._meta.many_to_many:
            try:
                data[m2m.name] = list(
                    getattr(instance, m2m.name).values_list("pk", flat=True)
                )
            except Exception:
                pass
    return data


def diff_dicts(old, new, ignore=()):
    """Return ({field: old}, {field: new}) for changed fields only."""
    old = old or {}
    old_changed, new_changed = {}, {}
    for field, value in new.items():
        if field in ignore:
            continue
        if old.get(field) != value:
            old_changed[field] = old.get(field)
            new_changed[field] = value
    return old_changed, new_changed


# --------------------------------------------------------------------------
# Display names (activity log only - real model / endpoint names unchanged)
# --------------------------------------------------------------------------

# DynamicFormEntry / dynamic_form_entry / dynamicformentry / "Dynamic Form Entry"
_DISPLAY_NAME_PATTERNS = [
    (re.compile(r"dynamic[\s_]?form[\s_]?entry", re.IGNORECASE), "Sample"),
]


def display_name(text):
    """Replace internal model names with user-facing ones for activity rows."""
    if not text or not isinstance(text, str):
        return text
    for pattern, replacement in _DISPLAY_NAME_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# --------------------------------------------------------------------------
# Writer
# --------------------------------------------------------------------------

_table_ready = False


def activity_table_exists():
    """Cached check so we don't introspect the DB on every save."""
    global _table_ready
    if _table_ready:
        return True
    try:
        _table_ready = "app_activity" in connection.introspection.table_names()
    except Exception:
        return False
    return _table_ready


def log_activity(
    user=None,
    action="",
    model_name="",
    object_id=None,
    description=None,
    changes=None,
    extra=None,
    on_commit=False,
    status_code=None,
    path=None,
    method=None,
    count_as_model_event=False,
):
    """
    Generic activity logger - use anywhere in the system.

        log_activity(
            action="release",
            model_name="DynamicFormEntry",
            object_id=entry.id,
            description=f"Sample {entry.id} released",
            changes={"old": {"status": "completed"}, "new": {"status": "release"}},
            extra={"reason": reason},
        )

    ``user`` defaults to the current request user. Request id, IP, path and
    method are filled in automatically from the running request.
    ``on_commit=True`` defers the write until the surrounding DB transaction
    commits (so rolled-back changes are not logged).
    """
    if not activity_table_exists():
        return

    ctx = get_context()
    if user is None:
        user = get_current_user()
    elif not getattr(user, "is_authenticated", False) and not getattr(user, "pk", None):
        user = None

    if ctx:
        ctx["events"] = ctx.get("events", 0) + 1
        if count_as_model_event:
            ctx["model_events"] = ctx.get("model_events", 0) + 1

    model_name = display_name(model_name)
    description = display_name(description)

    payload = {
        "user": user,
        "model_name": (model_name or "")[:100],
        "object_id": str(object_id)[:100] if object_id not in (None, "") else "",
        "action": (action or "")[:100],
        "description": description or f"{action} {model_name}".strip(),
        "changes": to_jsonable(changes) if changes is not None else None,
        "extra": to_jsonable(extra) if extra is not None else None,
        "request_id": ctx.get("request_id"),
        "ip_address": ctx.get("ip_address"),
        "path": (path or ctx.get("path") or "")[:500] or None,
        "method": method or ctx.get("method"),
        "status_code": status_code,
    }

    def _write():
        from app.models import Activity  # local import: avoid app-loading cycles

        try:
            Activity.objects.create(**payload)
        except Exception as e:  # never break the business operation
            print(f"[Activity Logger Error] {payload.get('model_name')}: {e}")

    if on_commit:
        try:
            transaction.on_commit(_write)
            return
        except Exception:
            pass
    _write()
