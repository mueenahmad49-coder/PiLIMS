from app.activity import set_current_user
from django.conf import settings
from django.http import JsonResponse

class CurrentUserMiddleware:
    """Stores the currently logged-in user for signals to use."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user and user.is_authenticated:
            print(f"✅ Middleware set_current_user: {user}")
            set_current_user(user)
        response = self.get_response(request)
        return response
    



class LicenseMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not getattr(settings, "LICENSE_VALID", False):
            return JsonResponse({
                "error": "License invalid or expired"
            }, status=403)
        return self.get_response(request)
    

import json
import time

from app.activity import end_context, get_context, log_activity, mask_sensitive, start_context


class ActivityMiddleware:
    """
    Request-level activity logging for the whole API.

    * Opens an activity context per request (request_id, IP, path, method)
      that model signals and log_activity() reuse, so every row produced by
      one request shares the same request_id.
    * Logs one "operation" row per request: views/lists, custom actions
      (update_status, review, approve, export, download ...), and failures.
    * Skips the operation row for plain successful CRUD (create / update /
      destroy) when model signals already logged the data change, to avoid
      duplicate rows.

    Must be placed AFTER AuthenticationMiddleware.
    """

    EXCLUDED_PATHS = getattr(
        settings,
        "ACTIVITY_EXCLUDED_PATHS",
        [
            "/static/",
            "/media/",
            "/favicon.ico",
            "/admin/jsi18n/",
            "/api/activities/",  # viewing the activity log itself
            "/api/notifications/",  # frequent polling
            "/api/refresh-login/",  # keep-alive
            "/api/schema",
            "/api/docs",
        ],
    )
    SKIP_METHODS = {"OPTIONS", "HEAD", "GET"}  # read operations are not logged
    LOG_READS = getattr(settings, "ACTIVITY_LOG_READS", True)
    MAX_BODY_SIZE = 50 * 1024  # don't keep huge payloads

    CRUD_ACTIONS = {
        "list": "view",
        "retrieve": "view",
        "create": "create",
        "update": "update",
        "partial_update": "update",
        "destroy": "delete",
    }
    METHOD_ACTIONS = {
        "POST": "create",
        "PUT": "update",
        "PATCH": "update",
        "DELETE": "delete",
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in self.SKIP_METHODS or any(
            request.path.startswith(p) for p in self.EXCLUDED_PATHS
        ):
            token = start_context(request)  # still give signals the user / request id
            try:
                return self.get_response(request)
            finally:
                end_context(token)

        token = start_context(request)
        started = time.monotonic()
        payload = self._read_json_body(request)
        try:
            response = self.get_response(request)
            try:
                self._log_request(request, response, payload, started)
            except Exception as e:
                print(f"[Activity Middleware Error]: {e}")
            return response
        finally:
            end_context(token)

    # ------------------------------------------------------------------
    def _read_json_body(self, request):
        """Read JSON body BEFORE the view (DRF consumes the stream later)."""
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None
        if "application/json" not in (request.content_type or ""):
            return None
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if not length or length > self.MAX_BODY_SIZE:
            return None
        try:
            # request.body caches the bytes, so DRF can still parse them
            return json.loads(request.body or b"{}")
        except Exception:
            return None

    def _form_payload(self, request):
        """multipart / form-data: DRF copies parsed data back to request.POST/FILES."""
        try:
            data = {k: v if len(v) > 1 else v[0] for k, v in request.POST.lists()}
            files = {k: [f.name for f in v] for k, v in request.FILES.lists()}
            if files:
                data["_files"] = files
            return data or None
        except Exception:
            return None

    def _resolve_view(self, request):
        """Return (view_action, model_name, view_name, object_id)."""
        match = getattr(request, "resolver_match", None)
        if match is None:
            return None, None, None, None

        func = match.func
        cls = getattr(func, "cls", None) or getattr(func, "view_class", None)
        actions = getattr(func, "actions", None) or {}
        view_action = actions.get(request.method.lower())

        model_name = None
        if cls is not None:
            queryset = getattr(cls, "queryset", None)
            serializer_class = getattr(cls, "serializer_class", None)
            model = getattr(queryset, "model", None) or getattr(
                getattr(serializer_class, "Meta", None), "model", None
            )
            if model is not None:
                model_name = model.__name__

        view_name = cls.__name__ if cls is not None else getattr(func, "__name__", None)
        kwargs = match.kwargs or {}
        object_id = kwargs.get("pk") or kwargs.get("id") or next(
            (v for k, v in kwargs.items() if k.endswith("_id") or k == "id"), None
        )
        return view_action, model_name, view_name, object_id

    def _log_request(self, request, response, payload, started):
        user = getattr(request, "user", None)  # DRF sets the token user here
        if not (user and getattr(user, "is_authenticated", False)):
            return  # anonymous (login handled by LoginView / signals)

        status_code = getattr(response, "status_code", None)
        method = request.method
        failed = status_code is not None and status_code >= 400

        if method == "GET" and not self.LOG_READS and not failed:
            return

        view_action, model_name, view_name, object_id = self._resolve_view(request)

        # Avoid duplicates: plain CRUD writes / plain APIView writes that
        # succeeded are already logged in detail (signals or explicit
        # log_activity). Custom viewset actions (update_status, review ...)
        # keep their operation row because it carries the payload / reason.
        ctx = get_context()
        is_custom_action = bool(view_action) and view_action not in self.CRUD_ACTIONS
        if (
            not failed
            and method != "GET"
            and not is_custom_action
            and ctx.get("events", 0) > 0
        ):
            return

        if payload is None and method in ("POST", "PUT", "PATCH", "DELETE"):
            payload = self._form_payload(request)

        # Action name: CRUD -> create/update/delete/view, custom -> its name.
        if view_action in self.CRUD_ACTIONS:
            action = self.CRUD_ACTIONS[view_action]
        elif view_action:
            action = view_action  # e.g. update_status, review, approve, export_to_csv
            # status endpoints: record the target status ("release", "hold", ...)
            if "status" in view_action and isinstance(payload, dict) and payload.get("status"):
                action = str(payload["status"])
        else:
            action = self.METHOD_ACTIONS.get(method, method.lower())

        # Object id for create responses
        if object_id is None and isinstance(getattr(response, "data", None), dict):
            object_id = response.data.get("id")
        if object_id is None and isinstance(payload, dict) and payload.get("ids"):
            object_id = ",".join(str(i) for i in payload.get("ids") or [])[:100]

        target = model_name or view_name or "API"
        description = f"{action} on {target}"
        if object_id:
            description += f" #{object_id}"
        if failed:
            description += f" (failed: {status_code})"

        extra = {
            "view": view_name,
            "endpoint": getattr(getattr(request, "resolver_match", None), "view_name", None),
            "query_params": {k: v if len(v) > 1 else v[0] for k, v in request.GET.lists()} or None,
            "payload": mask_sensitive(payload) if payload else None,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "user_agent": request.META.get("HTTP_USER_AGENT", "")[:255],
        }
        if failed:
            error = getattr(response, "data", None)
            extra["error"] = mask_sensitive(error) if error is not None else None

        log_activity(
            user=user,
            action=action,
            model_name=target,
            object_id=object_id,
            description=description,
            extra={k: v for k, v in extra.items() if v not in (None, "", {})},
            status_code=status_code,
        )

