import uuid
from django.db import transaction, IntegrityError
import random
from django.core.cache import cache
from django.core.mail import send_mail
from django.utils import timezone
from django.conf import settings
from .permissions import *
from rest_framework.exceptions import PermissionDenied
from rest_framework import status, views, generics, viewsets
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.authentication import TokenAuthentication
from rest_framework.authtoken.models import Token
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.views import APIView
from rest_framework.decorators import action
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter
from django.contrib.auth.models import update_last_login
from django.contrib.auth import authenticate
from .models import User
from .serializers import *
import ast
from rest_framework import serializers, viewsets
from django.shortcuts import get_object_or_404
from app import models
from .serializers import build_dynamic_request_serializer, build_dynamic_serializer
from django.apps import apps
from django.core.serializers import serialize
import json
from datetime import datetime, date
import inflection
from rest_framework import viewsets, mixins
from django.db.models import F
from app.mixins import TrackUserMixin
from django.http import HttpResponse
import csv
from io import StringIO
try:
    from weasyprint import HTML, CSS
except OSError:
    HTML = None
    CSS = None
import tempfile
import os,base64
from django.db.models import Count, Sum, Avg, Q, F, ExpressionWrapper, DurationField
from .filters import GenericSearchFilter, GenericAdvancedSearchFilter
from .utility import (
    create_entry_analyses,
    get_packaging_material_grammage_analysis_ids,
    update_status_with_history,
    apply_auto_fill,
    AUTO_FILL_TYPES,
)

from app.serializers import ComponentResultSerializer
from app.user_limit import check_user_limit, check_concurrent_user_limit
from django.template import Template, Context
from django.utils.text import slugify
from django.db.models.query import QuerySet
from datetime import timedelta
from django.db.models.functions import TruncMonth, Now
import calendar
from django.db import connection
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from jinja2 import Template as JinjaTemplate
from .pagination import CustomPageNumberPagination, CustomOrderingFilter
from datetime import datetime, timedelta
import qrcode
import base64
from io import BytesIO
import pyotp
import io
import base64
import logging
logger = logging.getLogger(__name__)
from django.contrib.sessions.models import Session
from django.db.utils import NotSupportedError
from app.utility import process_inspection, generate_ims_report
import time as time_module
from app.notification import create_sample_logged_notification, create_sample_completed_notification, create_out_of_specs_notification, send_sample_released_email, create_inspection_updated_notification, create_inspection_deleted_notification
from app.excel_export import ExcelExportMixin
from app.activity import log_activity
from app.query_optimizations import (
    RELEASE_REPORT_TEMPLATES_BY_PRODUCT_TYPE,
    ReadOptimizedViewSetMixin,
    analysis_prefetches,
    consumptions_prefetch,
    inspection_samples_prefetch,
    optimize_entry_queryset,
    product_sampling_grades_prefetch,
    request_field_attachments_prefetch,
    sample_component_parameters_prefetch,
    sample_form_prefetches,
    stocks_with_consumptions_prefetch,
    user_groups_with_users,
    user_trainings_prefetch,
)


def get_config(key, default=None):
    from .models import SystemConfiguration
    config = SystemConfiguration.objects.filter(key=key).first()
    return config.value if config else default

class RegisterView(views.APIView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = RegisterSerializer(data=request.data)
        if serializer.is_valid():
            check_user_limit()
            user = serializer.save()

            token, _ = Token.objects.get_or_create(user=user)
            user_data = UserSerializer(user, context={'request': request}).data

            return Response({
                "message": "User registered successfully.",
                "token": token.key,
                "user": user_data,
            }, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class LoginView(views.APIView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"].strip()
        password = serializer.validated_data["password"]

        # Email login is allowed for all users
        user = User.objects.filter(email__iexact=email).first()

        # Name login is allowed only for OQ team
        if user is None and email.lower() == "oq team":
            user = User.objects.filter(name__iexact="OQ team").first()

        # User not found
        if user is None:
            if "@" not in email:
                return Response(
                    {
                        "error": (
                            "Please enter a valid email address. "
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            return Response(
                {"error": "Invalid email or password."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # Check if account is active
        if not user.is_active:
            return Response(
                {
                    "error": "Your account is deactivated. Please contact admin."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        max_attempts = int(
            get_config("max_wrong_password_attempts", 5)
        )

        # Authenticate using the actual email stored in DB
        user_auth = authenticate(
            request,
            email=user.email,
            password=password,
        )

        # Successful Login
        if user_auth:
            user_auth.failed_login_attempts = 0
            user_auth.last_activity = timezone.now()
            user_auth.save(
                update_fields=[
                    "failed_login_attempts",
                    "last_activity",
                ]
            )

            # 2FA
            if user_auth.is_2fa_enabled:
                request.session["pending_2fa_user_id"] = user_auth.id
                request.session.save()

                log_activity(
                    user=user_auth,
                    action="login_2fa_pending",
                    model_name="User",
                    object_id=user_auth.id,
                    description=f"{user_auth.name} passed password check, awaiting 2FA",
                )

                return Response(
                    {
                        "message": "2FA required",
                        "requires_2fa": True,
                        "session_key": request.session.session_key,
                    },
                    status=status.HTTP_200_OK,
                )

            check_concurrent_user_limit(user_auth)

            token, _ = Token.objects.get_or_create(user=user_auth)

            update_last_login(None, user_auth)

            log_activity(
                user=user_auth,
                action="login",
                model_name="User",
                object_id=user_auth.id,
                description=f"{user_auth.name} logged in",
            )

            user_data = UserSerializer(
                user_auth,
                context={"request": request},
            ).data

            return Response(
                {
                    "token": token.key,
                    "user": user_data,
                    "requires_2fa": False,
                },
                status=status.HTTP_200_OK,
            )

        # Wrong Password
        user.failed_login_attempts += 1

        if user.failed_login_attempts >= max_attempts:
            user.is_active = False

        user.save(
            update_fields=[
                "failed_login_attempts",
                "is_active",
            ]
        )

        if not user.is_active:
            return Response(
                {
                    "error": (
                        "Your account has been locked due to too many "
                        "failed login attempts."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        remaining = max_attempts - user.failed_login_attempts

        return Response(
            {
                "error": (
                    f"Invalid email or password. "
                    f"You have {remaining} attempts left."
                )
            },
            status=status.HTTP_401_UNAUTHORIZED,
        )

class LogoutView(views.APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        # Delete the current user's authentication token
        Token.objects.filter(user=request.user).delete()

        log_activity(
            user=request.user,
            action="logout",
            model_name="User",
            object_id=request.user.id,
            description=f"{request.user} logged out",
        )

        return Response(
            {"message": "Logged out successfully."},
            status=status.HTTP_200_OK,
        )


class RefreshLoginView(views.APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        user = request.user

        if not user.is_active:
            return Response(
                {"error": "Your account is deactivated. Please contact admin."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Update activity
        user.failed_login_attempts = 0
        user.last_activity = timezone.now()
        user.save(update_fields=["failed_login_attempts", "last_activity"])

        # Existing token
        token = request.auth

        # If for some reason request.auth is None
        if token is None:
            token, _ = Token.objects.get_or_create(user=user)

        update_last_login(None, user)

        user_data = UserSerializer(
            user,
            context={"request": request},
        ).data

        return Response(
            {
                "token": token.key,
                "user": user_data,
                "requires_2fa": False,
            },
            status=status.HTTP_200_OK,
        )

class TwoFactorSetupView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user

        if user.is_2fa_enabled:
            return Response({"error": "2FA already enabled"}, status=400)

        if not user.twofa_secret:
            user.generate_2fa_secret()

        totp_uri = user.get_totp_uri()

        # QR generate
        qr = qrcode.QRCode(version=1, box_size=10, border=5)
        qr.add_data(totp_uri)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")

        buffer = io.BytesIO()
        img.save(buffer, format="PNG")
        buffer.seek(0)

        # base64 for frontend preview
        qr_code_base64 = base64.b64encode(buffer.getvalue()).decode()

        file_name = f"twofa_qr_{user.id}.png"
        file_path = os.path.join("qr_codes", file_name)

        user.profile_picture.save(file_path, ContentFile(buffer.getvalue()), save=True)

        image_url = request.build_absolute_uri(
            settings.MEDIA_URL + user.profile_picture.name
        )
        return Response(
            {
                "qr_code": qr_code_base64,
                "totp_uri": totp_uri,
                "image_url": image_url,
                "message": "Scan QR in your Authenticator app and verify OTP.",
            },
            status=200,
        )


class TwoFactorEnableView(APIView):
    """Authenticated user submits OTP to enable 2FA"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        otp = request.data.get("otp")
        if not otp:
            return Response({"error": "OTP required"}, status=400)

        user = request.user
        if not user.twofa_secret:
            return Response({"error": "2FA not initialized"}, status=400)

        totp = pyotp.TOTP(user.twofa_secret)
        if totp.verify(otp, valid_window=1):
            user.is_2fa_enabled = True
            user.save()
            return Response({"message": "✅ 2FA successfully enabled"}, status=200)
        else:
            return Response({"error": "Invalid OTP"}, status=401)

class TwoFactorVerifyView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        otp = request.data.get("otp")
        session_key = request.data.get("session_key")

        if not session_key or not otp:
            return Response({"error": "OTP and session_key are required"}, status=400)

        session = Session.objects.filter(session_key=session_key).first()
        if not session:
            return Response({"error": "Invalid session key"}, status=400)

        user_id = session.get_decoded().get("pending_2fa_user_id")
        if not user_id:
            return Response({"error": "No pending 2FA verification"}, status=400)

        user = User.objects.filter(id=user_id).first()
        if not user:
            return Response({"error": "Invalid user"}, status=400)

        totp = pyotp.TOTP(user.twofa_secret)
        if totp.verify(otp, valid_window=1):

            token, _ = Token.objects.get_or_create(user=user)
            update_last_login(None, user)
            session.delete()

            log_activity(
                user=user,
                action="login",
                model_name="User",
                object_id=user.id,
                description=f"{user} logged in (2FA verified)",
            )

            user_data = UserSerializer(user, context={"request": request}).data

            return Response(
                {
                    "message": "OTP verified successfully",
                    "token": token.key,
                    "user": user_data,
                },
                status=200,
            )

        return Response({"error": "Invalid OTP"}, status=401)



class TwoFactorDisableView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        user.is_2fa_enabled = False
        user.twofa_secret = ""
        user.save()
        return Response({"message": "2FA disabled successfully"}, status=status.HTTP_200_OK)




# class LoginView(APIView):
#     permission_classes = [AllowAny]

#     def post(self, request):
#         email = request.data.get("email")
#         password = request.data.get("password")
#         step = request.data.get("step")
#         otp = request.data.get("otp")
#         session_id = request.data.get("session_id")

#         if not email:
#             return Response({"error": "Email is required"}, status=400)

#         email = email.strip().lower()

#         try:
#             user = User.objects.get(email=email)
#         except User.DoesNotExist:
#             return Response({"error": "Invalid credentials"}, status=401)

#         if not user.is_active:
#             return Response(
#                 {"error": "Your account is deactivated. Please contact admin."},
#                 status=403,
#             )

#         max_attempts = int(get_config("max_wrong_password_attempts", 5))

#         # =====================================================
#         # ✅ STEP 1 → PASSWORD VERIFY
#         # =====================================================
#         if step == "1":
#             if not password:
#                 return Response({"error": "Password is required"}, status=400)

#             user_auth = authenticate(request, email=email, password=password)

#             # ❌ WRONG PASSWORD
#             if not user_auth:
#                 user.failed_login_attempts = F("failed_login_attempts") + 1
#                 user.save(update_fields=["failed_login_attempts"])
#                 user.refresh_from_db()

#                 if user.failed_login_attempts >= max_attempts:
#                     user.is_active = False
#                     user.save(update_fields=["is_active"])
#                     return Response(
#                         {"error": "Your account has been locked due to too many failed login attempts."},
#                         status=403,
#                     )

#                 remaining = max_attempts - user.failed_login_attempts

#                 return Response(
#                     {"error": f"Invalid credentials. You have {remaining} attempts left."},
#                     status=401,
#                 )

#             # ✅ RESET attempts
#             user.failed_login_attempts = 0
#             user.save(update_fields=["failed_login_attempts"])

#             # =====================================================
#             # 🚀 IF 2FA DISABLED → DIRECT LOGIN
#             # =====================================================
#             if not user.two_factor_enabled:
#                 user.last_activity = timezone.now()
#                 user.save(update_fields=["last_activity"])

#                 token = Token.objects.filter(user=user).first()
#                 if not token:
#                     try:
#                         token = Token.objects.create(user=user)
#                     except IntegrityError:
#                         token = Token.objects.get(user=user)

#                 update_last_login(None, user)

#                 user_data = UserSerializer(user, context={"request": request}).data

#                 return Response({
#                     "token": token.key,
#                     "user": user_data,
#                     "2fa": False
#                 }, status=200)

#             # =====================================================
#             # 🔐 IF 2FA ENABLED → SEND OTP
#             # =====================================================
#             otp_code = str(random.randint(100000, 999999))
#             session_id = str(uuid.uuid4())

#             cache.set(
#                 f"otp:{session_id}",
#                 {
#                     "otp": otp_code,
#                     "email": email
#                 },
#                 timeout=300  # 5 min
#             )

#             try:
#                 subject = "Your Login OTP"
#                 body = f"Your OTP is: {otp_code}"

#                 email_msg = EmailMessage(
#                     subject=subject,
#                     body=body,
#                     from_email=settings.DEFAULT_FROM_EMAIL,
#                     to=[email]
#                 )
#                 email_msg.send(fail_silently=False)

#             except Exception as e:
#                 return Response({"error": str(e)}, status=500)

#             return Response({
#                 "message": "OTP sent successfully",
#                 "session_id": session_id,
#                 "step": "2",
#                 "2fa": True
#             }, status=200)

#         # =====================================================
#         # ✅ STEP 2 → OTP VERIFY
#         # =====================================================
#         if step == "2":
#             if not session_id or not otp:
#                 return Response({"error": "OTP & session_id required"}, status=400)

#             cache_key = f"otp:{session_id}"
#             cached_data = cache.get(cache_key)

#             if not cached_data:
#                 return Response({"error": "OTP expired"}, status=400)

#             if str(cached_data["otp"]) != str(otp):
#                 return Response({"error": "Invalid OTP"}, status=400)

#             if cached_data["email"] != email:
#                 return Response({"error": "Session mismatch"}, status=400)

#             cache.delete(cache_key)

#             user.failed_login_attempts = 0
#             user.last_activity = timezone.now()
#             user.save(update_fields=["failed_login_attempts", "last_activity"])

#             token = Token.objects.filter(user=user).first()
#             if not token:
#                 try:
#                     token = Token.objects.create(user=user)
#                 except IntegrityError:
#                     token = Token.objects.get(user=user)

#             update_last_login(None, user)

#             user_data = UserSerializer(user, context={"request": request}).data

#             return Response({
#                 "token": token.key,
#                 "user": user_data,
#                 "2fa": True
#             }, status=200)

#         return Response({"error": "Invalid step"}, status=400)

class UserViewSet(ReadOptimizedViewSetMixin, TrackUserMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return ["groups", "user_permissions", "user_groups", "roles__permissions", "roles__users"]

    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated,HasModulePermission]
    # filter_backends = [SearchFilter, DjangoFilterBackend, GenericSearchFilter]
    # search_fields = ['email', 'name']
    # filterset_fields = ['is_active', 'role']
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        return User.objects.all()

    def perform_create(self, serializer):
        check_user_limit()
        serializer.save(created_by=self.request.user)


    @action(detail=True, methods=["post"], url_path="toggle-activation")
    def toggle_activation(self, request, pk=None):
        user = self.get_object()
        if not user.is_active:
            check_user_limit()
        user.is_active = not user.is_active
        user.save()

        return Response({
            "message": f"User {'activated' if user.is_active else 'deactivated'} successfully.",
            "user": self.get_serializer(user).data
        }, status=status.HTTP_200_OK)
    

    @action(detail=False, methods=["get"], url_path="stats")
    def stats(self, request):
        queryset = self.get_queryset()

        total_users = queryset.count() or 1  # division by zero avoid karne ke liye

        active_users = queryset.filter(is_active=True).count()
        inactive_users = queryset.filter(is_active=False).count()

        now = timezone.now()
        users_this_month = queryset.filter(
            created_at__month=now.month, created_at__year=now.year
        ).count()

        role_stats = queryset.values("role").annotate(count=Count("id")).order_by("-count")

        def percentage(count):
            return round((count / total_users) * 100, 2)

        data = {
            "total_users": total_users,
            "active_users": {
                "count": active_users,
                "percentage": percentage(active_users),
            },
            "inactive_users": {
                "count": inactive_users,
                "percentage": percentage(inactive_users),
            },
            "users_created_this_month": {
                "count": users_this_month,
                "percentage": percentage(users_this_month),
            },
            "users_by_role": [
                {
                    "role": r["role"],
                    "count": r["count"],
                    "percentage": percentage(r["count"]),
                }
                for r in role_stats
            ],
        }

        return Response(data, status=status.HTTP_200_OK)


class UserProfileUpdateView(generics.RetrieveUpdateAPIView):
    serializer_class = UserProfileSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    pagination_class = CustomPageNumberPagination

    def get_object(self):
        return self.request.user


class ForgotPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)
        if serializer.is_valid():
            email = serializer.validated_data['email']
            otp = str(random.randint(1000, 9999))
            reset_session_id = str(uuid.uuid4())
            cache.set(f"otp_{otp}", {"email": email, "session": reset_session_id}, timeout=300)

            send_mail(
                "Your OTP Code for Password Reset",
                f"Your OTP code is: {otp}",
                settings.DEFAULT_FROM_EMAIL,
                [email],
                fail_silently=False,
            )
            return Response({"detail": "OTP sent to email."}, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class VerifyOTPView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        otp = request.data.get("otp")
        data = cache.get(f"otp_{otp}")
        if not data:
            return Response({"error": "Invalid or expired OTP."}, status=status.HTTP_400_BAD_REQUEST)

        cache.set(f"reset_session_{data['session']}", data["email"], timeout=600)
        cache.delete(f"otp_{otp}")
        return Response({"reset_session_id": data["session"]}, status=status.HTTP_200_OK)


class ResetPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        reset_session_id = request.data.get("reset_session_id")
        new_password = request.data.get("new_password")
        confirm_password = request.data.get("confirm_password")

        if not reset_session_id or not new_password:
            return Response({"error": "Session ID and password are required."}, status=400)

        if new_password != confirm_password:
            return Response({"error": "Passwords do not match."}, status=400)

        email = cache.get(f"reset_session_{reset_session_id}")
        if not email:
            return Response({"error": "Invalid or expired session ID."}, status=400)

        try:
            user = User.objects.get(email=email)
            user.set_password(new_password)
            user.save()
            cache.delete(f"reset_session_{reset_session_id}")
            return Response({"detail": "Password reset successful."}, status=200)
        except User.DoesNotExist:
            return Response({"error": "User not found."}, status=400)
        

class AnalysisAttachmentViewSet(TrackUserMixin,viewsets.ModelViewSet):
    queryset = models.AnalysisAttachment.objects.all()
    serializer_class = AnalysisAttachmentSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]

    def create(self, request, *args, **kwargs):
        files = request.FILES.getlist("files")   # multiple files expected
        analysis_id = request.data.get("analysis")

        if not files:
            return Response({"error": "No files uploaded"}, status=status.HTTP_400_BAD_REQUEST)

        attachments = []
        for file in files:
            serializer = self.get_serializer(data={"analysis": analysis_id, "file": file})
            serializer.is_valid(raise_exception=True)
            serializer.save()
            attachments.append(serializer.data)

        return Response(attachments, status=status.HTTP_201_CREATED)


class AnalysisViewSet(ReadOptimizedViewSetMixin, TrackUserMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return analysis_prefetches()

    queryset = models.Analysis.objects.all()
    serializer_class = AnalysisSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user

        # Superusers OR Admins see everything
        if user.is_superuser or user.role == "Admin":
            return models.Analysis.objects.all()

        # Normal users → filter by user_groups
        return models.Analysis.objects.filter(
            user_groups__in=user.user_groups.all()
        ).distinct()

    def destroy(self, request, *args, **kwargs):
        analysis = self.get_object()

        linked_with_sample = models.DynamicFormEntryAnalysis.objects.filter(
            analysis=analysis
        ).exists()

        # Linked with any Product
        linked_with_product = models.ProductSamplingGradeAnalysis.objects.filter(
            analysis=analysis
        ).exists()

        if linked_with_sample or linked_with_product:
            return Response(
                {
                    "error": "This analysis is linked and couldn't be deleted."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        return super().destroy(request, *args, **kwargs)

class CustomFunctionViewSet(TrackUserMixin,viewsets.ModelViewSet, ExcelExportMixin):
    queryset = models.CustomFunction.objects.all()
    serializer_class = CustomFunctionSerializer
    permission_classes = [IsAuthenticated]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    # ========= 1) VALIDATE ENDPOINT ==========
    @action(detail=False, methods=["post"], url_path="validate")
    def validate_script(self, request):
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            # Mark as validated in session
            request.session["last_valid_function"] = request.data
            return Response({"valid": True, "message": "Function is valid"})
        return Response(serializer.errors, status=400)

    # ========= 2) OVERRIDE CREATE ==========
    def create(self, request, *args, **kwargs):
        # Just re-run validation on create
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)  # validation logic from serializer
        return super().create(request, *args, **kwargs)


class InstrumentViewSet(ReadOptimizedViewSetMixin, TrackUserMixin,viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return ["history", *user_groups_with_users()]

    queryset = models.Instrument.objects.all()
    serializer_class = InstrumentSerializer
    permission_classes = [IsAuthenticated,HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination


    def get_queryset(self):
        user = self.request.user

        # Superusers OR Admins → full access
        if user.is_superuser or user.role == "Admin":
            return models.Instrument.objects.all()

        # Normal users → only instruments in their user_groups
        return models.Instrument.objects.filter(
            user_groups__in=user.user_groups.all()
        ).distinct()


class InstrumentHistoryViewSet(TrackUserMixin,viewsets.ModelViewSet):
    queryset = models.InstrumentHistory.objects.all()
    serializer_class = InstrumentHistorySerializer
    permission_classes = [IsAuthenticated,HasModulePermission]
    filter_backends = [GenericSearchFilter]


class InventoryViewSet(ReadOptimizedViewSetMixin, TrackUserMixin, viewsets.ModelViewSet, ExcelExportMixin):
    read_select_related = ('unit',)
    def get_read_prefetches(self):
        return [*user_groups_with_users(), stocks_with_consumptions_prefetch()]

    queryset = models.Inventory.objects.all()
    serializer_class = InventorySerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user

        # Superadmins & Admins → full access
        if user.is_superuser or user.role == "Admin":
            return models.Inventory.objects.all()

        # Normal users → only inventories in their user_groups
        return models.Inventory.objects.filter(
            user_groups__in=user.user_groups.all()
        ).distinct()

    from django.db import transaction
    from django.db.models import Sum

    @action(detail=True,methods=["post"],permission_classes=[IsAuthenticated, HasModulePermission])
    def consume(self, request, pk=None):
        """
        Consume stock from a specific batch
        """

        stock_id = request.data.get("stock_id")
        quantity = request.data.get("quantity")
        notes = request.data.get("notes", "")

        if not stock_id or not quantity:
            return Response(
                {"error": "stock_id and quantity are required"},
                status=400
            )

        try:
            quantity = int(quantity)

            with transaction.atomic():
                stock = models.Stock.objects.select_for_update().get(
                    id=stock_id,
                    inventory_id=pk
                )

                if quantity > stock.quantity:
                    return Response(
                        {"error": "Not enough stock in this batch"},
                        status=400
                    )

                # 1. Deduct stock
                stock.quantity -= quantity
                stock.save()

                # 2. Create consumption record
                models.StockConsumption.objects.create(
                    stock=stock,
                    consumed_quantity=quantity,
                    consumed_by=request.user,
                    notes=notes
                )

                # 3. Update inventory total (SAFE & SINGLE SOURCE)
                inventory = stock.inventory
                inventory.total_quantity = inventory.stocks.aggregate(
                    total=Sum("quantity")
                )["total"] or 0
                inventory.save()

            return Response(
                {
                    "message": "Stock consumed successfully",
                    "inventory_total": inventory.total_quantity,
                    "consumed_from_batch": stock.batch_no,
                    "remaining_in_batch": stock.quantity,
                    "consumed_by": request.user.username
                },
                status=status.HTTP_200_OK
            )

        except models.Stock.DoesNotExist:
            return Response(
                {"error": "Stock (batch) not found"},
                status=404
            )
    
    @action(detail=True, methods=["get"])
    def stocks(self, request, pk=None):
        """
        Get all stocks (batches) for a specific inventory
        """
        try:
            inventory = models.Inventory.objects.get(pk=pk)
        except models.Inventory.DoesNotExist:
            return Response({"error": "Inventory not found"}, status=404)

        stocks = inventory.stocks.prefetch_related(consumptions_prefetch())  # Get all related stocks
        stock_data = StockSerializer(stocks, many=True).data

        # Optional: include consumption history for these stocks
        consumptions = models.StockConsumption.objects.filter(stock__inventory=inventory).select_related("consumed_by").order_by("-created_at")
        consumption_data = StockConsumptionSerializer(consumptions, many=True).data

        return Response({
            "inventory_id": inventory.id,
            "inventory_name": inventory.name,
            "total_quantity": inventory.total_quantity,
            "stocks": stock_data,
            "consumptions": consumption_data
        }, status=status.HTTP_200_OK)


class StockViewSet(ReadOptimizedViewSetMixin, TrackUserMixin,viewsets.ModelViewSet):
    def get_read_prefetches(self):
        return [consumptions_prefetch()]

    queryset = models.Stock.objects.all()
    serializer_class = StockSerializer
    permission_classes = [IsAuthenticated,HasModulePermission]
    filter_backends = [GenericSearchFilter]


class UnitViewSet(ReadOptimizedViewSetMixin, TrackUserMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return ["user_groups"]

    queryset = models.Unit.objects.all()
    serializer_class = UnitSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user

        # Superusers OR admin users see everything
        if user.is_superuser or user.role == "Admin":
            return models.Unit.objects.all()

        # Normal users → filter by user_groups
        return models.Unit.objects.filter(
            user_groups__in=user.user_groups.all()
        ).distinct()


class CustomerViewSet(TrackUserMixin,viewsets.ModelViewSet, ExcelExportMixin):
    queryset = models.Customer.objects.all().order_by('-created_at')
    serializer_class = CustomerSerializer
    permission_classes = [IsAuthenticated,HasModulePermission] 
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    
    @action(detail=False, methods=["get"], url_path="stats")
    def stats(self, request):
        queryset = self.get_queryset()

        total_customers = queryset.count() or 1  # zero division avoid

        total_companies = queryset.values("company_name").distinct().count()
        with_city = queryset.exclude(city__isnull=True).exclude(city__exact="").count()
        with_description = queryset.exclude(description__isnull=True).exclude(description__exact="").count()

        def percentage(count):
            return round((count / total_customers) * 100, 2)

        data = {
            "total_customers": {
                "count": total_customers,
                "percentage": 100.0,  # total is always 100%
            },
            "total_companies": {
                "count": total_companies,
                "percentage": percentage(total_companies),
            },
            "customers_with_city": {
                "count": with_city,
                "percentage": percentage(with_city),
            },
            "customers_with_description": {
                "count": with_description,
                "percentage": percentage(with_description),
            },
        }

        return Response(data, status=status.HTTP_200_OK)


class ListViewSet(ReadOptimizedViewSetMixin, TrackUserMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return ["values", *user_groups_with_users()]

    queryset = models.List.objects.all()
    serializer_class = ListSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user

        # Superusers OR admin users → see everything
        if user.is_superuser or user.role == "Admin":
            return models.List.objects.all()

        # Normal users → only lists matching their user_groups
        return models.List.objects.filter(
            user_groups__in=user.user_groups.all()
        ).distinct()


class ValueViewSet(TrackUserMixin,viewsets.ModelViewSet):
    queryset = models.Value.objects.all()
    serializer_class = ValueSerializer
    permission_classes = [IsAuthenticated,HasModulePermission]
    filter_backends = [GenericSearchFilter]


class UserGroupViewSet(ReadOptimizedViewSetMixin, TrackUserMixin,viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return ["users"]

    queryset = models.UserGroup.objects.all()
    serializer_class = UserGroupSerializer
    permission_classes = [IsAuthenticated,HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination


class TestMethodViewSet(ReadOptimizedViewSetMixin, TrackUserMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return user_groups_with_users()

    queryset = models.TestMethod.objects.all()
    serializer_class = TestMethodSerializer
    permission_classes = [IsAuthenticated,HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user

        # Superusers OR admin users see everything
        if user.is_superuser or user.role == "Admin":
            return models.TestMethod.objects.all()

        # Normal users → filter by user_groups
        return models.TestMethod.objects.filter(
            user_groups__in=user.user_groups.all()
        ).distinct()

    
class ComponentViewSet(ReadOptimizedViewSetMixin, TrackUserMixin,viewsets.ModelViewSet):
    read_select_related = ('unit', 'listname', 'custom_function')
    def get_read_prefetches(self):
        return ["function_parameters__mapped_component"]

    queryset = models.Component.objects.all()
    serializer_class = ComponentSerializer
    permission_classes = [IsAuthenticated,HasModulePermission]
    filter_backends = [GenericSearchFilter]


class SampleFormViewSet(ReadOptimizedViewSetMixin, TrackUserMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return sample_form_prefetches()

    queryset = models.SampleForm.objects.all()
    serializer_class = SampleFormSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user

        # Superadmins & Admin role → full access
        if user.is_superuser or user.role == "Admin":
            return models.SampleForm.objects.all()

        # Normal users → show only their user_group items
        return models.SampleForm.objects.filter(
            user_groups__in=user.user_groups.all()
        ).distinct()

    @action(detail=False, methods=['get'])
    def property_options(self, request):
        field_property = request.query_params.get('field_property')

        if not field_property:
            return Response({"error": "field_property query parameter is required"}, status=400)

        if field_property == 'list':
            lists = models.List.objects.all().values('id', 'name')
            return Response({"type": "list", "options": list(lists)})

        elif field_property == 'link_to_table':
            tables = [model._meta.db_table for model in apps.get_models()]
            return Response({"type": "link_to_table", "options": tables})

        return Response({"type": field_property, "options": []})

    @action(detail=False, methods=['get'], url_path='auto-fill-types')
    def auto_fill_types(self, request):
        """Rule types the form builder can offer for a field's auto_fill."""
        return Response([
            {"type": key, "label": label} for key, label in AUTO_FILL_TYPES.items()
        ])


class SampleFormSchemaView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]

    def get(self, request, form_id):
        sample_form = get_object_or_404(models.SampleForm, pk=form_id)
        fields_qs = sample_form.fields.all()

        serializer_class = build_dynamic_serializer(fields_qs)
        serializer_instance = serializer_class()

        field_meta = []
        for sample_field in fields_qs:
            field_obj = serializer_instance.get_fields().get(sample_field.field_name)

            # 🔑 Map DB field_property → API type
            mapping = {
                "text": "CharField",
                "numeric": "IntegerField",
                "date_time": "DateTimeField",
                "list": "ChoiceField",
                "link_to_table": "ChoiceField",
                "attachment": "AttachmentField",  # 👈 custom type
            }

            meta = {
                "name": sample_field.field_name,
                "type": mapping.get(sample_field.field_property, field_obj.__class__.__name__),
                "required": sample_field.required,
                "auto_fill": sample_field.auto_fill,
            }

            if sample_field.list_ref:
                meta["choices"] = list(
                    sample_field.list_ref.values.values_list("value", flat=True)
                )

            field_meta.append(meta)

        return Response({
            "form_name": sample_form.sample_name,
            "fields": field_meta
        })


def convert_datetimes_to_strings(data):
    new_data = {}
    for k, v in data.items():
        if isinstance(v, datetime):
            new_data[k] = v.isoformat()
        else:
            new_data[k] = v
    return new_data


class SampleFormSubmitView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    required_permission_module = "app_dynamicformentry"
    required_permission_action = "create"

    def post(self, request, form_id, repetition):

        sample_form = get_object_or_404(models.SampleForm, pk=form_id)

        if repetition < 1:
            return Response({"error": "Repetition must be ≥ 1"}, status=400)

        serializer_class = build_dynamic_serializer(sample_form.fields.all())
        serializer = serializer_class(data=request.data)

        if not serializer.is_valid():
            required_fields = []

            for field, messages in serializer.errors.items():
                if any("required" in str(msg).lower() for msg in messages):
                    required_fields.append(field)

            if required_fields:
                return Response(
                    {
                        "error": f"{', '.join(required_fields)} "
                                f"{'is' if len(required_fields) == 1 else 'are'} required."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            return Response(
                serializer.errors,
                status=status.HTTP_400_BAD_REQUEST
            )

        
        # ----------------------------------
        # UNIQUE FIELD VALIDATION
        # ----------------------------------
        unique_fields = list(
            sample_form.fields.filter(unique=True)
        )

        # Preserve existing Batch Number uniqueness validation
        batch_field = sample_form.fields.filter(
            field_name__iexact="Batch Number"
        ).first()

        if batch_field and batch_field not in unique_fields:
            unique_fields.append(batch_field)

        existing_entries = models.DynamicFormEntry.objects.filter(
            form=sample_form
        ).only("id", "data")

        for field in unique_fields:
            submitted_value = serializer.validated_data.get(
                field.field_name
            )

            if submitted_value is None or submitted_value == "":
                continue

            submitted_value = str(submitted_value).strip()

            if not submitted_value:
                continue

            # Check existing entries for duplicate values
            for existing_entry in existing_entries:
                existing_data = existing_entry.data or {}
                existing_value = existing_data.get(field.field_name)

                if existing_value is None:
                    continue

                if str(existing_value).strip() == submitted_value:
                    return Response(
                        {
                            "error": (
                                f"{field.field_name} '{submitted_value}' "
                                "already exists."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            # Repetition creates multiple entries with the same value
            if repetition > 1:
                return Response(
                    {
                        "error": (
                            f"{field.field_name} '{submitted_value}' "
                            "cannot be repeated when repetition is greater than 1."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )



        # ----------------------------------
        # BATCH NUMBER UNIQUENESS CHECK
        # ----------------------------------
        # batch_number = None

        # # Check whether this form has a Batch Number field
        # batch_field = sample_form.fields.filter(
        #     field_name__iexact="Batch Number"
        # ).first()

        # if batch_field:
        #     batch_number = serializer.validated_data.get(
        #         batch_field.field_name
        #     )

        #     # Only check uniqueness if Batch Number was actually provided
        #     if batch_number:
        #         batch_number = str(batch_number).strip()

        #         # Check existing entries for this same form
        #         existing_entries = models.DynamicFormEntry.objects.filter(
        #             form=sample_form
        #         ).only("id", "data")

        #         for existing_entry in existing_entries:
        #             existing_batch_number = existing_entry.data.get(
        #                 "Batch Number"
        #             )

        #             if existing_batch_number is not None:
        #                 if str(existing_batch_number).strip() == batch_number:
        #                     return Response(
        #                         {
        #                             "error": (
        #                                 f"Batch Number '{batch_number}' "
        #                                 "already exists."
        #                             )
        #                         },
        #                         status=status.HTTP_400_BAD_REQUEST,
        #                     )


        all_entries = []

        for _ in range(repetition):
            is_oracle_sample = request.data.get("is_oracle_sample", False)

            if isinstance(is_oracle_sample, str):
                is_oracle_sample = is_oracle_sample.strip().lower() in (
                    "true", "1", "yes"
                )

            entry = models.DynamicFormEntry.objects.create(
                form=sample_form,
                data={},
                logged_by=request.user,
                is_oracle_sample=is_oracle_sample
            )

            clean_data = {"form_id": sample_form.id}
            auto_analysis_ids = set() 
            product_id = None

            # ----------------------------------
            #  HANDLE FORM FIELDS
            # ----------------------------------
            form_fields = list(sample_form.fields.all())
            for field in form_fields:

                value = (
                    request.FILES.getlist(field.field_name)
                    if field.field_property == "attachment"
                    else serializer.validated_data.get(field.field_name)
                )

                # 1️⃣ ATTACHMENTS
                if field.field_property == "attachment" and value:
                    file_urls = []
                    for f in value:
                        attachment = models.DynamicFormAttachment.objects.create(
                            entry=entry,
                            field=field,
                            file=f
                        )
                        file_urls.append(attachment.file.url)
                    clean_data[field.field_name] = file_urls
                    continue

                if isinstance(value, (datetime, date)):
                    clean_data[field.field_name] = value.isoformat()
                    continue

                if (
                    field.field_property == "link_to_table"
                    and field.link_to_table == "app_product"
                    and value
                ):
                    clean_data[field.field_name] = value
                    try:
                        product = models.Product.objects.get(id=value)
                        product_id = product.id

                        product_analysis_ids = (
                            models.ProductSamplingGradeAnalysis.objects
                            .filter(product_sampling_grade__product=product)
                            .values_list("analysis_id", flat=True)
                            .distinct()
                        )

                        auto_analysis_ids.update(product_analysis_ids)

                    except models.Product.DoesNotExist:
                        pass

                    continue

                # 4️⃣ NORMAL FIELD
                clean_data[field.field_name] = value

            # Apply auto-fill rules defined on the form's fields
            apply_auto_fill(form_fields, clean_data)
            product_type = clean_data.get("Product Type")
            if product_type in (None, "") and product_id:
                product_type = (
                    models.Product.objects
                    .filter(pk=product_id)
                    .values_list("product_type", flat=True)
                    .first()
                )
            packaging_grammage_analysis_ids = (
                get_packaging_material_grammage_analysis_ids(
                    product_type,
                    product_id=product_id,
                )
            )
            auto_analysis_ids.update(packaging_grammage_analysis_ids)

            # ----------------------------------
            #  MANUAL + AUTO ANALYSES (DB ONLY)
            # ----------------------------------
            manual_analyses = request.data.get("analyses", []) 
            manual_ids = {int(x) for x in manual_analyses} if manual_analyses else set()

            final_analysis_ids = manual_ids.union(auto_analysis_ids)

            if final_analysis_ids:
                entry.analyses.set(
                    models.Analysis.objects.filter(id__in=final_analysis_ids)
                )

                create_entry_analyses(
                    entry,
                    final_analysis_ids,
                    product_id,
                    default_component_analysis_ids=packaging_grammage_analysis_ids,
                )

            # ----------------------------------
            #  SAVE ENTRY DATA (RESPONSE SAME)
            # ----------------------------------
            if manual_analyses:
                clean_data["analyses"] = list(manual_ids)

            entry.data = clean_data
            entry.save()

            create_sample_logged_notification(entry)

            all_entries.append({
                "entry_id": entry.id,
                "data": entry.data,
                "is_oracle_sample": entry.is_oracle_sample
            })

        # ----------------------------------
        #  RESPONSE (UNCHANGED)
        # ----------------------------------
        message_lines = [
            f"Sample with id {entry['entry_id']} submitted successfully"
            for entry in all_entries
        ]

        return Response({
            "messages": message_lines,
            "form_id": sample_form.id,
            "repetition": repetition,
            "entries": all_entries
        }, status=status.HTTP_201_CREATED)



from django.db.models import Q
from .utility import generate_report
class DynamicSampleFormEntryViewSet(ReadOptimizedViewSetMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def optimize_read_queryset(self, queryset):
        return optimize_entry_queryset(queryset)

    queryset = models.DynamicFormEntry.objects.all().order_by("-created_at")
    serializer_class = DynamicFormEntrySerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filter_backends = [GenericAdvancedSearchFilter, CustomOrderingFilter]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user

        # Superadmins & Admins → full access
        if user.is_superuser or user.role == "Admin":
            return models.DynamicFormEntry.objects.all().order_by("-created_at")

        # Normal users → restricted access
        return models.DynamicFormEntry.objects.filter(
            Q(user_groups__in=user.user_groups.all()) |
            Q(form__user_groups__in=user.user_groups.all())
        ).distinct().order_by("-created_at")

    
    @action(detail=False, methods=["post"], url_path="update-disposal", permission_classes=[IsAuthenticated, HasModulePermission])
    def update_disposal(self, request):
        ids = request.data.get("ids", [])
        disposal = request.data.get("disposal")

        if not ids:
            return Response(
                {"error": "ids are required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        if disposal not in ["disposed", "not_disposed"]:
            return Response(
                {
                    "error": (
                        "Invalid disposal value. "
                        "Allowed values: disposed, not_disposed"
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        entries = self.get_queryset().filter(id__in=ids)

        found_ids = set(entries.values_list("id", flat=True))
        missing_ids = set(ids) - found_ids

        if missing_ids:
            return Response(
                {
                    "error": "Some samples were not found or are not accessible.",
                    "missing_ids": list(missing_ids)
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # Only released, rejected, or cancelled samples can be disposed.
        allowed_statuses = ["release", "rejected", "cancelled"]

        invalid_entries = entries.exclude(status__in=allowed_statuses)

        if invalid_entries.exists():
            return Response(
                {
                    "error": (
                        "Disposal is only allowed for samples with status: release, rejected, or cancelled."
                    ),
                    "invalid_ids": list(
                        invalid_entries.values_list("id", flat=True)
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        old_disposals = dict(entries.values_list("id", "disposal"))
        updated_count = entries.update(disposal=disposal)

        # queryset.update() bypasses signals -> log each sample explicitly
        for entry_id, old_disposal in old_disposals.items():
            log_activity(
                action="disposal_update",
                model_name="Manage Sample",
                object_id=entry_id,
                description=f"Manage Sample #{entry_id} disposal: {old_disposal} -> {disposal}",
                changes={"old": {"disposal": old_disposal}, "new": {"disposal": disposal}},
            )

        return Response(
            {
                "message": "Disposal status updated successfully.",
                "disposal": disposal,
                "updated_count": updated_count,
                "updated_ids": ids
            },
            status=status.HTTP_200_OK
        )


    # -----------------------------
    # Update Status Endpoint
    # -----------------------------

    @staticmethod
    def _resolve_product_type_code(entry):
        """
        Normalize the entry's product type to a Product.PRODUCT_TYPE code
        (e.g. "FINISHED_GOODS"). Handles:
          - codes stored directly ("FINISHED_GOODS")
          - "Product Types" list Value ids (109 / "109")
          - display names ("Finished Goods")
          - fallback to the linked Product's product_type
        """
        data = entry.data or {}
        valid_codes = {
            code for code, _ in models.Product._meta
            .get_field("product_type").choices
        }

        def normalize(text):
            return str(text).strip().upper().replace(" ", "_")

        raw = data.get("Product Type")

        if raw not in (None, ""):
            raw_str = str(raw).strip()

            if raw_str.isdigit():
                value_obj = models.Value.objects.filter(
                    id=int(raw_str)
                ).first()
                if value_obj:
                    raw_str = value_obj.value

            code = normalize(raw_str)
            if code in valid_codes:
                return code

        # Fallback: use the linked Product's type
        product_id = data.get("Product")
        if product_id not in (None, ""):
            try:
                product = models.Product.objects.filter(
                    id=int(product_id)
                ).first()
            except (TypeError, ValueError):
                product = None
            if product and product.product_type:
                return product.product_type

        return str(raw or "")

    def update_oracle_lot_status(self, entry, new_status):
        config = settings.ORACLE_FSCM_CONFIG

        base_url = config["BASE_URL"].rstrip("/")
        auth = (config["USER"], config["PASSWORD"])

        batch_number = (entry.data or {}).get("Batch Number")

        if not batch_number:
            raise ValueError(
                f"Batch Number not found for entry {entry.id}"
            )

        # Product type from DynamicFormEntry JSON (may be a code like
        # "FINISHED_GOODS" or a "Product Types" list Value id like 109)
        product_type = self._resolve_product_type_code(entry)

        status_mapping = {
            "rejected": "QC Reject",
            "hold": "QC Hold",
            "release": {
                "FINISHED_GOODS": "QC Released-FG",
                "RAW_MATERIALS": "QC Released-RM & PM",
                "PACKAGING_MATERIALS": "QC Released-RM & PM",
                "BLEND": "QC Released-Blend",
            },
            "unhold": {
                "FINISHED_GOODS": "Qurantine-FG",
                "RAW_MATERIALS": "Qurantine-RM & PM",
                "PACKAGING_MATERIALS": "Qurantine-RM & PM",
                "BLEND": "Qurantine-Blend",
            }
        }

        if new_status in ["release", "unhold"]:
            oracle_status = status_mapping[new_status].get(product_type)

            if not oracle_status:
                raise ValueError(
                    f"Unsupported product type '{product_type}' "
                    f"for status '{new_status}' on entry {entry.id}"
                )
        else:
            oracle_status = status_mapping[new_status]

        # ---------------------------------
        # FIRST API: GET LOT DETAILS
        # ---------------------------------
        get_url = (
            f"{base_url}/fscmRestApi/resources/11.13.18.05/"
            "inventoryItemLots"
        )

        params = {
            "q": f"LotNumber={batch_number}",
            "fields": (
                "OrganizationCode,InventoryItemId,ItemNumber,"
                "ItemDescription,LotNumber,ActiveLot,StatusCode,"
                "OriginationDate,ExpirationDate"
            )
        }

        response = requests.get(
            get_url,
            params=params,
            auth=auth,
            headers={"Accept": "application/json"},
            timeout=30
        )

        response.raise_for_status()

        items = response.json().get("items", [])

        if not items:
            raise ValueError(
                f"Oracle lot not found for Batch Number: {batch_number}"
            )

        # ---------------------------------
        # SECOND API: PATCH EACH LOT
        # ---------------------------------
        for item in items:
            self_link = next(
                (
                    link.get("href")
                    for link in item.get("links", [])
                    if link.get("rel") == "self"
                ),
                None
            )

            if not self_link:
                raise ValueError(
                    f"Oracle self link not found for lot {batch_number}"
                )

            payload = {
                "OrganizationCode": item["OrganizationCode"],
                "StatusCode": oracle_status,
                "LotNumber": item["LotNumber"]
            }

            print("[ORACLE PATCH PAYLOAD]", payload)

            patch_response = requests.patch(
                self_link,
                json=payload,
                auth=auth,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json"
                },
                timeout=30
            )

            if not patch_response.ok:
                print("[ORACLE PATCH ERROR]", patch_response.text)

            patch_response.raise_for_status()

        return True


    @action(detail=False, methods=["post"])
    def update_status(self, request):
        new_status = request.data.get("status")
        ids = request.data.get("ids", [])
        analyst_id = request.data.get("analyst_id")
        reason = request.data.get("reason")
        password = request.data.get("password")

        if not new_status or not ids:
            return Response(
                {"error": "status and ids are required"},
                status=400
            )

        # -----------------------------
        # Require password & reason
        # -----------------------------
        PASSWORD_REQUIRED_STATUSES = [
            "received", "hold", "unhold",
            "release", "rejected", "reactivate"
        ]

        ORACLE_STATUSES = [
            "rejected", "release", "hold", "unhold"
        ]

        if new_status in PASSWORD_REQUIRED_STATUSES:
            if not reason or not password:
                return Response(
                    {"error": "reason and password are required for this status"},
                    status=400
                )

            if not request.user.check_password(password):
                return Response(
                    {"error": "Incorrect password"},
                    status=403
                )

        # -----------------------------
        # Permission mapping
        # -----------------------------
        status_permission_map = {
            "received": "receive",
            "in_progress": "result_entry",
            "completed": "result_entry",
            "assign_analyst": "update",
            "release": "release",
            "rejected": "release",
            "hold": "cancel_restore",
            "unhold": "cancel_restore",
            "reactivate": "reactivate",
        }

        required_permission = status_permission_map.get(new_status)
        module_name = models.DynamicFormEntry._meta.db_table

        if required_permission:
            has_permission = False

            for role in request.user.roles.all():
                if role.permissions.filter(
                    module=module_name,
                    action=required_permission
                ).exists():
                    has_permission = True
                    break

            if not has_permission and not request.user.is_superuser:
                return Response(
                    {
                        "error": (
                            f"You do not have permission to set "
                            f"status '{new_status}'."
                        )
                    },
                    status=403
                )

        # -----------------------------
        # Validate status
        # -----------------------------
        valid_statuses = dict(models.DynamicFormEntry.STATUS_CHOICES)

        if new_status not in valid_statuses and new_status not in [
            "unhold", "assign_analyst"
        ]:
            return Response(
                {"error": "Invalid status"},
                status=400
            )

        entries = list(
            models.DynamicFormEntry.objects.filter(id__in=ids)
        )

        if not entries:
            return Response(
                {"error": "No entries found"},
                status=404
            )

        user = request.user

        # -----------------------------
        # Assign analyst
        # -----------------------------
        if new_status == "assign_analyst":

            if not analyst_id:
                return Response(
                    {"error": "analyst_id is required"},
                    status=400
                )

            try:
                analyst = models.User.objects.get(id=analyst_id)
            except models.User.DoesNotExist:
                return Response(
                    {"error": "Analyst not found"},
                    status=404
                )

            for entry in entries:
                if entry.status != "received":
                    return Response(
                        {
                            "error": (
                                f"Entry {entry.id} must be "
                                "'received' first."
                            )
                        },
                        status=400
                    )

            models.DynamicFormEntry.objects.filter(
                id__in=[entry.id for entry in entries]
            ).update(analyst=analyst)

            # queryset.update() bypasses signals -> log each sample explicitly
            for entry in entries:
                log_activity(
                    action="assign_analyst",
                    model_name="Manage Sample",
                    object_id=entry.id,
                    description=f"Analyst {analyst} assigned to Manage Sample #{entry.id}",
                    changes={
                        "old": {"analyst": entry.analyst_id},
                        "new": {"analyst": analyst.id},
                    },
                )

            return Response({
                "message": "Analyst assigned",
                "updated_ids": [entry.id for entry in entries]
            })

        # -----------------------------
        # VALIDATE ALL ENTRIES FIRST
        # -----------------------------
        for entry in entries:

            if new_status in ["release", "rejected"]:
                allow = False

                if entry.status == "completed":
                    allow = True

                elif entry.status == "hold":
                    last_status = (
                        models.StatusHistory.objects
                        .filter(entry=entry, new_status="hold")
                        .order_by("-id")
                        .first()
                    )

                    previous_status = (
                        last_status.old_status if last_status else None
                    )

                    if previous_status == "completed":
                        allow = True

                if not allow:
                    return Response(
                        {
                            "error": (
                                f"Entry {entry.id} must be completed "
                                f"before {new_status}"
                            )
                        },
                        status=400
                    )

            if new_status == "hold" and entry.status == "hold":
                return Response(
                    {"error": f"Entry {entry.id} already on hold"},
                    status=400
                )

            if new_status == "unhold" and entry.status != "hold":
                return Response(
                    {"error": f"Entry {entry.id} is not on hold"},
                    status=400
                )

            if new_status == "reactivate":
                if entry.status not in ["release", "rejected"]:
                    return Response(
                        {
                            "error": (
                                f"Entry {entry.id} must be "
                                "released/rejected first"
                            )
                        },
                        status=400
                    )

        # -----------------------------
        # ORACLE THIRD-PARTY UPDATE
        # NON-BLOCKING
        # -----------------------------
        if new_status in ORACLE_STATUSES:

            for entry in entries:
                try:
                    self.update_oracle_lot_status(entry, new_status)

                    print(
                        f"[ORACLE SUCCESS] Entry {entry.id}: "
                        f"Status '{new_status}' updated successfully."
                    )

                except Exception as e:
                    print(
                        f"[ORACLE ERROR] Entry {entry.id}: "
                        f"Oracle update failed. "
                        f"Local status will still be updated. "
                        f"Error: {str(e)}"
                    )

        # -----------------------------
        # STATUS UPDATES
        # -----------------------------
        for entry in entries:

            # -----------------------------
            # HOLD
            # -----------------------------
            if new_status == "hold":

                update_status_with_history(
                    entry, "hold", user, reason=reason
                )

                continue

            # -----------------------------
            # REACTIVATE
            # -----------------------------
            if new_status == "reactivate":

                update_status_with_history(
                    entry, "completed", user, reason=reason
                )

                continue

            # -----------------------------
            # UNHOLD
            # -----------------------------
            if new_status == "unhold":

                last_status = (
                    models.StatusHistory.objects
                    .filter(entry=entry, new_status="hold")
                    .order_by("-id")
                    .first()
                )

                restored_status = (
                    last_status.old_status if last_status else "in_progress"
                )

                update_status_with_history(
                    entry,
                    restored_status,
                    user,
                    reason=reason
                )

                continue

            # -----------------------------
            # RELEASE / REPORT GENERATION
            # -----------------------------
            if new_status == "release":
                product_type = self._resolve_product_type_code(entry)
                template_names = RELEASE_REPORT_TEMPLATES_BY_PRODUCT_TYPE.get(
                    product_type,
                    RELEASE_REPORT_TEMPLATES_BY_PRODUCT_TYPE["PACKAGING_MATERIALS"],
                )
                report_templates = models.QueryReportTemplate.objects.filter(
                    name__in=template_names
                )

                template_order = {
                    name: index for index, name in enumerate(template_names)
                }

                report_templates = sorted(
                    report_templates,
                    key=lambda template: template_order.get(
                        template.name, 99
                    )
                )

                for template in report_templates:

                    exists = models.GeneratedReport.objects.filter(
                        sample=entry,
                        template=template
                    ).exclude(
                        pdf_url__isnull=True
                    ).exclude(
                        pdf_url=""
                    ).exists()

                    if exists:
                        continue

                    try:
                        generate_report(
                            template.id,
                            entry.id,
                            request
                        )

                    except Exception as e:
                        print(
                            f"Report generation failed for entry {entry.id}, "
                            f"template '{template.name}': {e}"
                        )

            # -----------------------------
            # NORMAL STATUS UPDATE
            # -----------------------------
            if new_status in PASSWORD_REQUIRED_STATUSES:
                update_status_with_history(
                    entry,
                    new_status,
                    user,
                    reason=reason
                )
            else:
                update_status_with_history(
                    entry,
                    new_status,
                    user
                )

            # EMAIL ALL USERS THE FINAL COA ON RELEASE
            if new_status == "release":
                try:
                    send_sample_released_email(entry)
                except Exception as e:
                    print(f"[RELEASE EMAIL ERROR] Entry: {entry.id}, Error: {str(e)}")

            # CREATE INVESTIGATION IF REJECTED
            if new_status == "rejected":
                try:
                    investigation, created = models.Investigation.objects.get_or_create(
                        sample_id=entry.id,
                        defaults={
                            "rejected_at": timezone.now(),
                            "rejection_reason": reason
                        }
                    )
                    print(f"[INVESTIGATION] Entry: {entry.id}, Created: {created}")

                except Exception as e:
                    print(f"[INVESTIGATION ERROR] Entry: {entry.id}, Error: {str(e)}")

        # -----------------------------
        # FINAL RESPONSE
        # -----------------------------
        return Response(
            {
                "message": f"Status updated to {new_status}",
                "updated_ids": [entry.id for entry in entries]
            },
            status=200
        )

    
    @action(detail=False, methods=["get"], url_path="stats")
    def get_stats(self, request):
        """Return total and status-wise counts for sample entries"""
        queryset = self.get_queryset()

        total_samples = queryset.count() or 1  # avoid division by zero

        received = queryset.filter(status="received").count()
        in_progress = queryset.filter(status="in_progress").count()
        completed = queryset.filter(status="completed").count()

        def percentage(count):
            return round((count / total_samples) * 100, 2)

        data = {
            "total_samples": {
                "count": total_samples,
                "percentage": 100.0,
            },
            "received": {
                "count": received,
                "percentage": percentage(received),
            },
            "in_progress": {
                "count": in_progress,
                "percentage": percentage(in_progress),
            },
            "completed": {
                "count": completed,
                "percentage": percentage(completed),
            },
        }

        return Response(data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["get"], url_path=r"check-status/(?P<sample_id>[^/.]+)")
    def check_status(self, request, sample_id):
        """
        Check whether a sample can be used for instrument upload.

        Returns:
        {
            "success": true,
            "sample_id": "...",
            "status": "completed",
            "can_upload": true
        }
        """

        try:
            entry = self.get_queryset().get(id=sample_id)
        except models.DynamicFormEntry.DoesNotExist:
            return Response(
                {
                    "success": False,
                    "message": "Sample not found."
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        allowed_statuses = {
            "completed",
            "release",
            "rejected",
        }

        return Response(
            {
                "success": True,
                "sample_id": sample_id,
                "status": entry.status,
                "can_upload": entry.status in allowed_statuses,
            },
            status=status.HTTP_200_OK,
        )



class DynamicRequestAttachmentViewSet(TrackUserMixin,viewsets.ModelViewSet):
    queryset = models.DynamicRequestAttachment.objects.all()
    serializer_class = DynamicRequestAttachmentSerializer
    permission_classes = [IsAuthenticated]
    

    def create(self, request, *args, **kwargs):
        """
        Upload multiple files and get URLs for JSON submission.
        """
        files = request.FILES.getlist("files")  # multiple files
        entry_id = request.data.get("entry_id")  # optional
        attachments = []

        entry = None
        if entry_id:
            entry = get_object_or_404(models.DynamicRequestEntry, id=entry_id)

        for f in files:
            attachment = models.DynamicRequestAttachment.objects.create(
                entry=entry,
                field=None,  # we don’t set field yet
                file=f
            )
            attachments.append({
                "id": attachment.id,
                "url": request.build_absolute_uri(attachment.file.url)
            })

        return Response(attachments, status=status.HTTP_201_CREATED)


class DynamicFormAttachmentViewSet(TrackUserMixin,viewsets.ModelViewSet):
    queryset = models.DynamicFormAttachment.objects.all()
    serializer_class = DynamicFormAttachmentSerializer
    permission_classes = [IsAuthenticated]

    def create(self, request, *args, **kwargs):
        """
        Upload multiple files and get URLs for JSON submission.
        """
        files = request.FILES.getlist("files")  # multiple files
        entry_id = request.data.get("entry_id")  # optional
        attachments = []

        entry = None
        if entry_id:
            entry = get_object_or_404(models.DynamicFormEntry, id=entry_id)

        for f in files:
            attachment = models.DynamicFormAttachment.objects.create(
                entry=entry,
                field=None,  # we don’t set field yet
                file=f
            )
            attachments.append({
                "id": attachment.id,
                "url": request.build_absolute_uri(attachment.file.url)
            })

        return Response(attachments, status=status.HTTP_201_CREATED)


class SampleComponentViewSet(ReadOptimizedViewSetMixin, viewsets.ModelViewSet):
    read_select_related = ('component__listname', 'unit', 'custom_function')
    def get_read_prefetches(self):
        return [sample_component_parameters_prefetch()]

    queryset = models.SampleComponent.objects.all()
    serializer_class = SampleComponentSerializer
    permission_classes = [IsAuthenticated]

    def partial_update(self, request, *args, **kwargs):
        """Allow updating sample-specific component only"""
        return super().partial_update(request, *args, **kwargs)


class RequestFormViewSet(ReadOptimizedViewSetMixin, TrackUserMixin,viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return ["fields", *user_groups_with_users(), "sample_form", *sample_form_prefetches("sample_form__")]

    queryset = models.RequestForm.objects.all()
    serializer_class = RequestFormSerializer
    permission_classes = [IsAuthenticated,HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user

        # Superadmins & Admin role → full access
        if user.is_superuser or user.role == "Admin":
            return models.RequestForm.objects.all()

        # Normal users → only items in their assigned user_groups
        return models.RequestForm.objects.filter(
            user_groups__in=user.user_groups.all()
        ).distinct()

    @action(detail=False, methods=['get'])
    def property_options(self, request):
        field_property = request.query_params.get('field_property')

        if not field_property:
            return Response({"error": "field_property query parameter is required"}, status=400)

        if field_property == 'list':
            lists = models.List.objects.all().values('id', 'name')
            return Response({"type": "list", "options": list(lists)})

        elif field_property == 'link_to_table':
            tables = [model._meta.db_table for model in apps.get_models()]
            return Response({"type": "link_to_table", "options": tables})

        return Response({"type": field_property, "options": []})


class RequestFormSchemaView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]

    def get(self, request, form_id):
        # Get the request form
        request_form = get_object_or_404(models.RequestForm, pk=form_id)

        # ------------------ REQUEST FORM FIELDS ------------------
        req_fields_qs = request_form.fields.all()
        req_serializer_class = build_dynamic_request_serializer(req_fields_qs)
        req_serializer_instance = req_serializer_class()

        req_field_meta = []
        for req_field in req_fields_qs:
            field_obj = req_serializer_instance.get_fields().get(req_field.field_name)

            if req_field.field_property == "attachment":
                meta = {
                    "name": req_field.field_name,
                    "type": "Attachment",
                    "required": req_field.required,
                }
            else:
                meta = {
                    "name": req_field.field_name,
                    "type": field_obj.__class__.__name__ if field_obj else None,
                    "required": req_field.required,
                }

            if req_field.list_ref:
                meta["list_ref"] = req_field.list_ref.id
                meta["choices"] = list(
                    req_field.list_ref.values.values_list("value", flat=True)
                )

            req_field_meta.append(meta)

        # ------------------ ATTACHED SAMPLE FORMS ------------------
        sample_forms_meta = []
        for sample_form in request_form.sample_form.all():  # ✅ loop ManyToMany
            sample_fields_qs = sample_form.fields.all()

            sample_serializer_class = build_dynamic_serializer(sample_fields_qs)
            sample_serializer_instance = sample_serializer_class()

            sample_field_meta = []
            for sample_field in sample_fields_qs:
                field_obj = sample_serializer_instance.get_fields().get(sample_field.field_name)

                if sample_field.field_property == "attachment":
                    s_meta = {
                        "name": sample_field.field_name,
                        "type": "Attachment",
                        "required": sample_field.required,
                    }
                else:
                    s_meta = {
                        "name": sample_field.field_name,
                        "type": field_obj.__class__.__name__ if field_obj else None,
                        "required": sample_field.required,
                    }

                if sample_field.list_ref:
                    s_meta["list_ref"] = sample_field.list_ref.id
                    s_meta["choices"] = list(
                        sample_field.list_ref.values.values_list("value", flat=True)
                    )

                sample_field_meta.append(s_meta)

            sample_forms_meta.append({
                "form_name": sample_form.sample_name,
                "fields": sample_field_meta
            })

        # ------------------ RESPONSE ------------------
        return Response({
            "form_name": request_form.request_name,
            "fields": req_field_meta,
            "sample_forms": sample_forms_meta  # ✅ return list instead of single
        })


def convert_datetimes_to_strings(data):
    new_data = {}
    for k, v in data.items():
        if isinstance(v, datetime):
            new_data[k] = v.isoformat()
        else:
            new_data[k] = v
    return new_data


class RequestFormSubmitView(TrackUserMixin,APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = (JSONParser,)  # only JSON needed now

    def post(self, request, form_id):
        request_form = get_object_or_404(models.RequestForm, pk=form_id)

        request_form_data = request.data.get("request_form", {})
        sample_forms_data = request.data.get("sample_forms", [])
        analyses_data = request.data.get("analyses", [])

        # validate request form
        req_serializer_class = build_dynamic_request_serializer(request_form.fields.all())
        req_serializer = req_serializer_class(data=request_form_data)
        req_serializer.is_valid(raise_exception=True)

        # create DynamicRequestEntry
        entry = models.DynamicRequestEntry.objects.create(
            request_form=request_form,
            data={},
            logged_by=request.user
        )

        # ------------------ REQUEST FORM FIELDS ------------------
        req_clean_data = {}
        for field in request_form.fields.all():
            if field.field_property == "attachment":
                urls = request_form_data.get(field.field_name, [])
                if not isinstance(urls, list):
                    urls = [urls]

                file_list = []
                for url in urls:
                    file_path = url.split('/media/')[-1]
                    attachment = models.DynamicRequestAttachment.objects.filter(
                        file__endswith=file_path
                    ).first()
                    if attachment:
                        attachment.field = field
                        attachment.entry = entry
                        attachment.save()

                        file_list.append({
                            "id": attachment.id,
                            "url": request.build_absolute_uri(attachment.file.url),
                            "path": attachment.file.path
                        })

                req_clean_data[field.field_name] = file_list

            else:
                value = req_serializer.validated_data.get(field.field_name)

                if field.field_property == "list":
                    try:
                        if isinstance(value, list):
                            ids_only = [int(v) for v in value]
                            req_clean_data[field.field_name] = ids_only
                        else:
                            req_clean_data[field.field_name] = int(value) if value is not None else None
                    except (ValueError, TypeError):
                        return Response(
                            {field.field_name: "Expected ID(s) as integer, got invalid value."},
                            status=status.HTTP_400_BAD_REQUEST
                        )
                else:
                    req_clean_data[field.field_name] = (
                        value.isoformat() if isinstance(value, datetime) else value
                    )


        # ------------------ HANDLE SAMPLE FORMS ------------------
        sample_clean_list = []
        if request_form.sample_form.exists() and sample_forms_data:

            sample_form = request_form.sample_form.first()
            sample_serializer_class = build_dynamic_serializer(sample_form.fields.all())

            for sample in sample_forms_data:

                # repetition per sample (default 1)
                repetition = int(sample.get("repetition", 1))
                if repetition < 1:
                    repetition = 1

                # validate once
                sample_copy = {k: v for k, v in sample.items() if k != "repetition"}
                sample_serializer = sample_serializer_class(data=sample_copy)
                sample_serializer.is_valid(raise_exception=True)

                # create multiple sample entries
                for _ in range(repetition):

                    sample_entry = models.DynamicFormEntry.objects.create(
                        form=sample_form,
                        data={},
                        logged_by=request.user
                    )

                    clean_sample = {}

                    for field in sample_form.fields.all():

                        if field.field_property == "attachment":
                            urls = sample_copy.get(field.field_name, [])
                            if not isinstance(urls, list):
                                urls = [urls]

                            file_list = []
                            for url in urls:
                                file_path = url.split('/media/')[-1]

                                # Create new DynamicFormAttachment
                                attachment = models.DynamicFormAttachment.objects.create(
                                    entry=sample_entry,
                                    field=field,
                                    file=f"uploads/sample/{file_path.split('/')[-1]}"
                                )

                                file_list.append({
                                    "id": attachment.id,
                                    "url": request.build_absolute_uri(attachment.file.url),
                                    "path": attachment.file.path
                                })

                            clean_sample[field.field_name] = file_list

                        else:
                            value = sample_serializer.validated_data.get(field.field_name)
                            clean_sample[field.field_name] = (
                                value.isoformat() if isinstance(value, datetime) else value
                            )

                    apply_auto_fill(sample_form.fields.all(), clean_sample)
                    sample_entry.data = clean_sample
                    sample_entry.save()

                    # append each repeated sample entry separately
                    sample_clean_list.append({
                        "id": sample_entry.id,
                        **clean_sample
                    })

        # ------------------ SAVE ENTRY ------------------
        entry.data = {
            "request_form": req_clean_data,
            "sample_forms": sample_clean_list
        }
        entry.save()

        if analyses_data:
            entry.analyses.set(models.Analysis.objects.filter(id__in=analyses_data))

        serializer = DynamicRequestEntrySerializer(entry, context={"request": request})
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class DynamicRequestFormEntryViewSet(ReadOptimizedViewSetMixin, TrackUserMixin,viewsets.ModelViewSet, ExcelExportMixin):
    read_select_related = ('request_form', 'logged_by', 'analyst')
    def get_read_prefetches(self):
        return [request_field_attachments_prefetch()]

    queryset = models.DynamicRequestEntry.objects.all().order_by("-created_at")
    serializer_class = DynamicRequestEntrySerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def partial_update(self, request, pk=None):
        entry = self.get_object()

        # ---------------- Parse raw data ----------------
        request_form_data_raw = request.data.get("request_form")
        sample_forms_data_raw = request.data.get("sample_forms")

        try:
            request_form_data = (
                json.loads(request_form_data_raw)
                if isinstance(request_form_data_raw, str)
                else (request_form_data_raw or {})
            )
        except Exception:
            return Response({"error": "Invalid request_form JSON"}, status=400)

        try:
            sample_forms_data = (
                json.loads(sample_forms_data_raw)
                if isinstance(sample_forms_data_raw, str)
                else (sample_forms_data_raw or [])
            )
        except Exception:
            return Response({"error": "Invalid sample_forms JSON"}, status=400)

        # ---------------- Validate request_form ----------------
        req_serializer_class = build_dynamic_request_serializer(entry.request_form.fields.all())
        req_serializer = req_serializer_class(data=request_form_data, partial=True)
        req_serializer.is_valid(raise_exception=True)

        req_clean_data = entry.data.get("request_form", {})

        for field in entry.request_form.fields.all():
            if field.field_property == "attachment":
                # Accept both uploaded files & URLs
                new_files = request.FILES.getlist(field.field_name)
                new_urls = request_form_data.get(field.field_name, [])
                if not isinstance(new_urls, list):
                    new_urls = [new_urls] if new_urls else []

                if new_files or new_urls:
                    # Replace old
                    existing_files = models.DynamicRequestAttachment.objects.filter(entry=entry, field=field)
                    for ef in existing_files:
                        ef.file.delete(save=False)
                        ef.delete()

                    file_list = []
                    for f in new_files:
                        attachment = models.DynamicRequestAttachment.objects.create(
                            entry=entry, field=field, file=f
                        )
                        file_list.append({
                            "id": attachment.id,
                            "url": attachment.file.url,
                            "path": attachment.file.path
                        })
                    for url in new_urls:
                        file_list.append({"id": None, "url": url, "path": url})

                    req_clean_data[field.field_name] = file_list
                else:
                    # Keep existing
                    existing_files = models.DynamicRequestAttachment.objects.filter(entry=entry, field=field)
                    req_clean_data[field.field_name] = [
                        {"id": f.id, "url": f.file.url, "path": f.file.path} for f in existing_files
                    ]
            else:
                value = req_serializer.validated_data.get(field.field_name, req_clean_data.get(field.field_name))
                req_clean_data[field.field_name] = (
                    value.isoformat() if isinstance(value, datetime) else value
                )

        # ---------------- Update sample forms ----------------
        sample_entry_list = []
        sample_forms = entry.request_form.sample_form.all()

        if sample_forms and sample_forms_data:
            for i, (sample_form, sample_data) in enumerate(zip(sample_forms, sample_forms_data)):
                # validate with dynamic serializer
                sample_serializer_class = build_dynamic_request_serializer(sample_form.fields.all())
                sample_serializer = sample_serializer_class(data=sample_data, partial=True)
                sample_serializer.is_valid(raise_exception=True)

                sample_id = sample_data.get("id")
                sample_entry = (
                    models.DynamicFormEntry.objects.filter(id=sample_id).first()
                    if sample_id else None
                )
                if not sample_entry:
                    sample_entry = models.DynamicFormEntry.objects.create(
                        form=sample_form, data={}, logged_by=request.user
                    )

                clean_sample = {}
                for field in sample_form.fields.all():
                    if field.field_property == "attachment":
                        file_key = f"sample_forms[{i}][{field.field_name}]"
                        new_files = request.FILES.getlist(file_key)
                        new_urls = sample_data.get(field.field_name, [])
                        if not isinstance(new_urls, list):
                            new_urls = [new_urls] if new_urls else []

                        if new_files or new_urls:
                            existing_files = models.DynamicFormAttachment.objects.filter(entry=sample_entry, field=field)
                            for ef in existing_files:
                                ef.file.delete(save=False)
                                ef.delete()

                            file_list = []
                            for f in new_files:
                                attachment = models.DynamicFormAttachment.objects.create(
                                    entry=sample_entry, field=field, file=f
                                )
                                file_list.append({
                                    "id": attachment.id,
                                    "url": attachment.file.url,
                                    "path": attachment.file.path
                                })
                            for url in new_urls:
                                file_list.append({"id": None, "url": url, "path": url})

                            clean_sample[field.field_name] = file_list
                        else:
                            existing_files = models.DynamicFormAttachment.objects.filter(entry=sample_entry, field=field)
                            clean_sample[field.field_name] = [
                                {"id": f.id, "url": f.file.url, "path": f.file.path} for f in existing_files
                            ]
                    else:
                        value = sample_serializer.validated_data.get(
                            field.field_name, sample_entry.data.get(field.field_name)
                        )
                        clean_sample[field.field_name] = (
                            value.isoformat() if isinstance(value, datetime) else value
                        )

                apply_auto_fill(sample_form.fields.all(), clean_sample, old_data=sample_entry.data or None)
                sample_entry.data = clean_sample
                sample_entry.save()
                sample_entry_list.append(sample_entry)

        # ---------------- Save entry ----------------
        entry.data = {
            "request_form": req_clean_data,
            "sample_forms": [
                {"id": e.id, **e.data} for e in sample_entry_list
            ]
        }
        entry.save()

        return Response(DynamicRequestEntrySerializer(entry, context={"request": request}).data)

    @action(detail=False, methods=["post"])
    def update_status(self, request):
        new_status = request.data.get("status")
        ids = request.data.get("ids", [])

        # ---------------------------
        # 1️⃣ Basic validation
        # ---------------------------
        if not new_status or not ids:
            return Response(
                {"error": "Both 'status' and 'ids' are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ---------------------------
        # 2️⃣ Map status → permission action (As per your pattern)
        # ---------------------------
        status_permission_map = {
            "received": "receive",
            "release": "release",
            "rejected": "release",
            "cancelled": "cancel_restore",
            "restored": "cancel_restore",
        }

        required_permission = status_permission_map.get(new_status)
        module_name = models.DynamicRequestEntry._meta.db_table

        # ---------------------------
        # 3️⃣ Check Permissions
        # ---------------------------
        if required_permission:
            has_permission = False
            for role in request.user.roles.all():
                if role.permissions.filter(module=module_name, action=required_permission).exists():
                    has_permission = True
                    break
            
            if not has_permission and not request.user.is_superuser:
                return Response(
                    {"error": f"You do not have permission to set status '{new_status}'."},
                    status=status.HTTP_403_FORBIDDEN
                )

        # ---------------------------
        # 4️⃣ Validate status is valid
        # ---------------------------
        valid_statuses = dict(models.DynamicRequestEntry.STATUS_CHOICES)
        if new_status not in valid_statuses:
            return Response(
                {"error": f"Invalid status '{new_status}'"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ---------------------------
        # 5️⃣ Allowed manual transitions
        # ---------------------------
        allowed_manual = ["received", "authorized", "rejected", "cancelled", "restored"]

        if new_status not in allowed_manual:
            return Response(
                {"error": f"Cannot manually change status to '{new_status}'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ---------------------------
        # 6️⃣ Fetch entries & Validate transition rules
        # ---------------------------
        entries = models.DynamicRequestEntry.objects.filter(id__in=ids)

        for entry in entries:
            # Rule 1: initiated can ONLY go to received
            if entry.status == "initiated" and new_status != "received":
                return Response(
                    {"error": f"Request {entry.id} is 'initiated' and can only be updated to 'received'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # ---------------------------
        # 7️⃣ Perform update (Iterative to keep History if needed)
        # ---------------------------
        # Agar aapko history track karni hai jaisa upar wale code mein tha:
        for entry in entries:
            # Optional: StatusHistory log yahan add karein agar model available hai
            entry.status = new_status
            entry.save(update_fields=["status"])

        return Response(
            {
                "message": f"Status updated to '{new_status}' for {entries.count()} request(s)",
                "updated_ids": ids,
            },
            status=status.HTTP_200_OK,
        )
        
    @action(detail=False, methods=["get"], url_path="stats")
    def get_stats(self, request):
        """Return total and status-wise counts"""
        queryset = self.get_queryset()

        total_requests = queryset.count() or 1  # avoid division by zero

        initiated = queryset.filter(status="initiated").count()
        received = queryset.filter(status="received").count()
        authorized = queryset.filter(status="release").count()

        def percentage(count):
            return round((count / total_requests) * 100, 2)

        data = {
            "total_requests": {
                "count": total_requests,
                "percentage": 100.0,
            },
            "initiated": {
                "count": initiated,
                "percentage": percentage(initiated),
            },
            "received": {
                "count": received,
                "percentage": percentage(received),
            },
            "authorized": {
                "count": authorized,
                "percentage": percentage(authorized),
            },
        }

        return Response(data, status=status.HTTP_200_OK)

class SamplingPointViewSet(viewsets.ModelViewSet):
    queryset = models.SamplingPoint.objects.all()
    serializer_class = SamplingPointSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]

class GradeViewSet(viewsets.ModelViewSet):
    queryset = models.Grade.objects.all()
    serializer_class = GradeSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]

class ProductViewSet(ReadOptimizedViewSetMixin, TrackUserMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return [*user_groups_with_users(), product_sampling_grades_prefetch()]

    queryset = models.Product.objects.all()
    serializer_class = ProductSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user
        queryset = models.Product.objects.all()

        product_type = self.request.query_params.get("product_type")

        if product_type:
            queryset = queryset.filter(product_type=product_type)

        # 🔹 Role based filtering
        if user.is_superuser or user.role == "Admin":
            return queryset

        return queryset.filter(
            user_groups__in=user.user_groups.all()
        ).distinct()

    def destroy(self, request, *args, **kwargs):
        product = self.get_object()   # URL se product mil gaya

        if models.DynamicFormEntry.objects.filter(
            data__Product=product.id
        ).exists():
            return Response(
                {
                    "error": "This product is linked to sample and couldn't be deleted."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        return super().destroy(request, *args, **kwargs)

class RoleViewSet(ReadOptimizedViewSetMixin, TrackUserMixin,viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return ["permissions", "users"]

    queryset = models.Role.objects.all()
    serializer_class = RoleSerializer
    filter_backends = [GenericSearchFilter]
    pagination_class = CustomPageNumberPagination

    def destroy(self, request, *args, **kwargs):
        role = self.get_object()

        if role.name.lower() == "admin1":
            return Response(
                {"detail": "This role cannot be deleted. (Superadmin)"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return super().destroy(request, *args, **kwargs)


class ModuleViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    Read-only endpoint to list all DB tables (modules) with CRUD actions
    """
    def list(self, request, *args, **kwargs):
        modules = []
        for model in apps.get_models():
            modules.append({
                "module": model._meta.db_table,
                "actions": ["create", "view", "update", "delete"]
            })
        return Response(modules)


class CustomJSONEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        return super().default(obj)


class DynamicTableDataView(APIView):
    permission_classes = []

    def post(self, request, *args, **kwargs):
        table_name = request.data.get("table_name")
        requested_fields = request.data.get("fields")
        computed_fields = request.data.get("computed_fields", {})
        product_id = request.data.get("product_id")

        if not table_name:
            return Response(
                {"error": "table_name is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # =========================================================
        # 🔴 SPECIAL CASE: app_grade & app_samplingpoint
        # =========================================================
        if table_name in ["app_grade", "app_samplingpoint"]:

            if not product_id:
                return Response(
                    {"error": "product_id is required for this table"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            try:
                product = models.Product.objects.get(id=product_id)
            except models.Product.DoesNotExist:
                return Response(
                    {"error": "Product not found"},
                    status=status.HTTP_404_NOT_FOUND
                )

            psg_qs = models.ProductSamplingGrade.objects.filter(
                product_id=product_id
            )

            data = []

            # ---------- GRADES ----------
            if table_name == "app_grade":
                rows = (
                    psg_qs
                    .select_related("grade")
                    .values(
                        "grade__id",
                        "grade__name"
                    )
                    .distinct()
                )

                for r in rows:
                    data.append({
                        "id": r["grade__id"],
                        "name": r["grade__name"],
                        "product": {
                            "id": product.id,
                            "name": product.name,
                            "version": product.version,
                        }
                    })

            # ---------- SAMPLING POINTS ----------
            elif table_name == "app_samplingpoint":
                rows = (
                    psg_qs
                    .select_related("sampling_point")
                    .values(
                        "sampling_point__id",
                        "sampling_point__name"
                    )
                    .distinct()
                )

                for r in rows:
                    data.append({
                        "id": r["sampling_point__id"],
                        "name": r["sampling_point__name"],
                        "product": {
                            "id": product.id,
                            "name": product.name,
                            "version": product.version,
                        }
                    })

            return Response({
                "table": table_name,
                "count": len(data),
                "data": data
            }, status=status.HTTP_200_OK)


        # =========================================================
        # 🔵 SPECIAL CASE: app_product (product_type_id instead of name)
        # =========================================================
        if table_name == "app_product":
            product_type_id = request.data.get("product_type_id")

            products = models.Product.objects.all()

            if product_type_id:
                try:
                    product_type_value = models.Value.objects.get(id=product_type_id)
                    # normalize the string
                    filter_value = product_type_value.value.upper().replace(" ", "_")
                    products = products.filter(product_type=filter_value)
                except models.Value.DoesNotExist:
                    return Response(
                        {"error": "Product type not found"},
                        status=status.HTTP_404_NOT_FOUND
                    )

            data = []
            for product in products:
                data.append({
                    "id": product.id,
                    "name": product.name,
                    "version": product.version,
                    "description": product.description,
                    "product_type": product.product_type
                })

            return Response({
                "table": table_name,
                "count": len(data),
                "data": data
            }, status=status.HTTP_200_OK)
        
        # =========================================================
        # 🟢 DEFAULT / GENERIC DYNAMIC HANDLER
        # =========================================================
        try:
            if "_" not in table_name:
                return Response(
                    {"error": f"Invalid table_name format: {table_name}"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            app_label, model_snake = table_name.split("_", 1)
            model_name = inflection.camelize(model_snake)
            model = apps.get_model(app_label, model_name)

        except LookupError:
            return Response(
                {"error": f"Model '{table_name}' not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        objects = model.objects.all()
        data = []

        all_field_names = [
            f.name for f in model._meta.get_fields()
            if not f.auto_created or f.concrete
        ]

        fields_to_use = requested_fields or all_field_names

        for obj in objects:
            row = {}

            for field_name in fields_to_use:
                try:
                    field = model._meta.get_field(field_name)
                    value = getattr(obj, field_name, None)

                    # ManyToMany
                    if field.many_to_many:
                        value = [str(v) for v in value.all()]

                    # ForeignKey / OneToOne
                    elif field.one_to_one or field.many_to_one:
                        if value:
                            for attr in ["name", "username", "email"]:
                                if hasattr(value, attr):
                                    value = getattr(value, attr)
                                    break
                            else:
                                value = str(value)
                        else:
                            value = None

                    # File / Image
                    elif isinstance(field, (models.FileField, models.ImageField)):
                        value = value.url if value else None

                    row[field_name] = value if value not in ["", None] else None

                except Exception:
                    val = getattr(obj, field_name, None)
                    row[field_name] = str(val) if val is not None else None

            # -------- Computed Fields --------
            for new_field, operation in computed_fields.items():
                try:
                    if operation["type"] == "sum":
                        row[new_field] = sum(
                            (getattr(obj, f, 0) or 0)
                            for f in operation["fields"]
                        )
                    elif operation["type"] == "concat":
                        row[new_field] = " ".join(
                            str(getattr(obj, f, "") or "")
                            for f in operation["fields"]
                        ).strip()
                except Exception:
                    row[new_field] = None

            row["id"] = obj.pk
            data.append(row)

        return Response({
            "table": table_name,
            "count": len(data),
            "data": data
        }, status=status.HTTP_200_OK)


class EntryAnalysesSchemaView(APIView):
    """
    Returns analyses and their components for a given entry,
    including analysis-level status and default_result.
    """
    def get(self, request, entry_id):
        entry = get_object_or_404(models.DynamicFormEntry, pk=entry_id)

        analyses_data = []

        entry_analyses = models.DynamicFormEntryAnalysis.objects.filter(
            entry=entry
        ).select_related("analysis").prefetch_related(
            "sample_components__component__listname__values",
            "sample_components__unit",
        )

        # All results of this entry in one query. ComponentResult has no
        # default ordering, so .first() per component meant "lowest id":
        # keep the first one per sample_component when iterating by id.
        results_by_sc = {}
        for r in models.ComponentResult.objects.filter(entry=entry).prefetch_related(
            "documents"
        ).order_by("id"):
            results_by_sc.setdefault(r.sample_component_id, r)

        for ea in entry_analyses:
            comps = []
            for sc in ea.sample_components.all():
                comp = sc.component
                if not comp:
                    continue  # skip if component is missing

                choices = None

                if comp.type and comp.type.lower() == "list" and comp.listname:
                    choices = [v.value for v in comp.listname.values.all()]

                # Get result if exists
                result = results_by_sc.get(sc.id)

                document_url = None

                if result:
                    # documents are ordered by -created_at (model Meta)
                    result_documents = result.documents.all()
                    result_document = result_documents[0] if result_documents else None

                    if result_document and result_document.document:
                        document_url = request.build_absolute_uri(
                            result_document.document.url
                        )

                default_result = sc.default_result if sc.default_result else comp.default_result

                comps.append({
                    "id": sc.id, 
                    "name": sc.name,
                    "type": comp.type,
                    "unit": {"id": sc.unit.id, "name": sc.unit.name} if sc.unit else None,
                    "minimum": sc.minimum,
                    "maximum": sc.maximum,
                    "decimal_places": sc.decimal_places,
                    "required": not sc.optional,
                    "choices": choices,
                    "specifications": sc.spec_limits,
                    "calculated": comp.calculated,
                    "default_result": default_result, 
                    "value": result.value if result else None,
                    "numeric_value": result.numeric_value if result else None,
                    "authorization_flag": result.authorization_flag if result else None,
                    "remarks": result.remarks if result else None,
                    "authorization_remark": result.authorization_remark if result else None,
                    "acceptance_criteria": sc.acceptance_criteria,
                    "document_url": document_url,
                })

            # ---------------------------
            # Compute analysis-level status
            # ---------------------------
            components = ea.sample_components.all()

            if not components.exists():
                analysis_status = "initiated"
            else:
                any_result_entered = False
                all_authorized = True
                for sc in components:
                    r = results_by_sc.get(sc.id)
                    if not r or r.value in [None, ""]:
                        all_authorized = False
                    else:
                        any_result_entered = True
                        if not r.authorization_flag:
                            all_authorized = False

                if not any_result_entered:
                    analysis_status = "initiated"
                elif all_authorized:
                    analysis_status = "authorized"
                else:
                    analysis_status = "completed"

            analyses_data.append({
                "analysis_id": ea.analysis.id,
                "analysis_name": ea.analysis.name,
                "display_order": ea.display_order,
                "components": comps,
                "analysis_status": analysis_status
            })

        return Response({
            "entry_id": entry.id,
            "comment": entry.comment,
            "analyses": analyses_data
        })




# ---------------------------
# Helper function to check expiry
# ---------------------------
def is_preparation_expired(prep):
    if not prep or not prep.expiry_date:
        return False

    today = timezone.now().date()
    return prep.expiry_date < today


# ---------------------------
# Main API View
# ---------------------------
class AnalysisResultSubmitView(TrackUserMixin, APIView):
    """
    Submit results for an analysis, automatically calculating dependent fields
    and updating entry status based on completion and spec limits.
    """
    permission_classes = [IsAuthenticated, HasModulePermission]

    def post(self, request, entry_id):
        entry = get_object_or_404(models.DynamicFormEntry, pk=entry_id)
        save_and_authorize = request.data.get("save_and_authorize", False)
        analyses_data = request.data.get("analyses", [])
        all_saved_results = []
        all_errors = []

        # ---------------------------
        # Permission Check
        # ---------------------------
        module_name = models.DynamicFormEntry._meta.db_table
        if not (request.user.is_superuser or any(
            role.permissions.filter(module=module_name, action="result_entry").exists()
            for role in request.user.roles.all()
        )):
            return Response(
                {"error": "You do not have permission to enter results for this module."},
                status=status.HTTP_403_FORBIDDEN
            )

        # ---------------------------
        # Entry Hold Check
        # ---------------------------
        if entry.status == "hold":
            return Response(
                {"error": "Entry is on hold. Results cannot be submitted."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ---------------------------
        # Released Status Check
        # ---------------------------
        if entry.status == "release":
            return Response(
                {
                    "error": "Entry has been released. Results cannot be entered or modified."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ---------------------------
        # Initiated Status Check
        # ---------------------------
        if entry.status == "initiated":
            return Response(
                {
                    "error": "Results cannot be entered while the sample status is initiated."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ---------------------------
        # Update Comment
        # ---------------------------
        comment = request.data.get("comment")
        if comment is not None:
            entry.comment = comment
            entry.save(update_fields=["comment"])

        # ---------------------------
        # Helper functions
        # ---------------------------
        def save_component_result(entry, sc, value, numeric_value, remarks, auth_flag):
            existing = models.ComponentResult.objects.filter(entry=entry, sample_component=sc).first()
            if existing:
                existing.value = value
                existing.numeric_value = numeric_value
                existing.remarks = remarks
                existing.authorization_flag = auth_flag
                existing.created_by = request.user
                existing.save()
                return existing
            return models.ComponentResult.objects.create(
                entry=entry,
                sample_component=sc,
                value=value,
                numeric_value=numeric_value,
                remarks=remarks,
                authorization_flag=auth_flag,
                created_by=request.user
            )

        def process_auto_calculated(sc, saved_results):
            param_values = {}
            for param in sc.function_parameters.all():
                mapped_result = next(
                    (r for r in saved_results if r.sample_component_id == param.mapped_sample_component.id),
                    models.ComponentResult.objects.filter(
                        entry=entry,
                        sample_component=param.mapped_sample_component
                    ).first()
                )
                if not mapped_result or mapped_result.numeric_value is None:
                    all_errors.append(f"{sc.name}: missing input for variable '{param.parameter}'")
                    return None
                param_values[param.parameter] = mapped_result.numeric_value

            try:
                numeric_value = sc.custom_function.evaluate(**param_values)
            except Exception as e:
                all_errors.append(f"{sc.name}: Error executing function: {str(e)}")
                return None

            auth_flag = save_and_authorize
            return save_component_result(entry, sc, str(numeric_value), numeric_value, "Auto-calculated", auth_flag)

        # ---------------------------
        # Training Validation (Separate Messages)
        # ---------------------------
        def get_training_issue(user, analysis):
            """
            Returns None if user has valid training.
            Otherwise, returns the reason: 'unauthorized' or 'expired'
            """
            now = timezone.now().date()
            trainings = analysis.trainings.all()
            if not trainings.exists():
                return None  # No training required

            user_trainings = models.UserTraining.objects.filter(user=user, training__in=trainings)
            if not user_trainings.exists():
                return "unauthorized" 

            # Check if any training is valid (not expired)
            if not user_trainings.filter(expiry_date__gte=now).exists():
                return "expired"

            return None  # Authorized and training valid

        # ---------------------------
        # Process Analyses
        # ---------------------------
        for analysis_item in analyses_data:
            analysis_id = analysis_item.get("analysis_id")
            results_data = analysis_item.get("results", [])
            errors = []
            saved_results = []

            if not analysis_id:
                all_errors.append("Missing analysis_id in one of the analyses.")
                continue

            entry_analysis = get_object_or_404(
                models.DynamicFormEntryAnalysis,
                entry=entry,
                analysis_id=analysis_id
            )

            # ---------------------------
            # Training Check
            # ---------------------------
            issue = get_training_issue(request.user, entry_analysis.analysis)
            if issue == "unauthorized":
                return Response(
                    {"error": f"You are not authorized to enter results for analysis '{entry_analysis.analysis.name}' because you are not trained."},
                    status=status.HTTP_403_FORBIDDEN
                )
            elif issue == "expired":
                return Response(
                    {"error": f"Your training for analysis '{entry_analysis.analysis.name}' has expired. You cannot enter results."},
                    status=status.HTTP_403_FORBIDDEN
                )

        
            # ---------------------------
            # Check expired preparation (latest nicotine assay)
            # ---------------------------
            preps = entry_analysis.analysis.prep.all()

            if preps.exists():
                today = timezone.now().date()
                valid_prep_found = False
                invalid_preps = []

                # for prep in preps:
                #     # latest report
                #     latest_report = prep.reports.order_by('-created_at').first()

                #     if not latest_report:
                #         invalid_preps.append({
                #             "prep_id": prep.prep_id,
                #             "reason": "no report"
                #         })
                #         continue

                #     if latest_report.expiry_date and latest_report.expiry_date >= today:
                #         valid_prep_found = True
                #         break
                #     else:
                #         invalid_preps.append({
                #             "prep_id": prep.prep_id,
                #             "reason": "expired"
                #         })

                #  if ALL invalid
                # if not valid_prep_found:
                #     return Response(
                #         {
                #             "error": "Cannot save results: All associated preparations are invalid.",
                #             "details": invalid_preps
                #         },
                #         status=status.HTTP_400_BAD_REQUEST
                #     )

            # ---------------------------
            #  Instrument Status Check
            # ---------------------------
            instruments = entry_analysis.analysis.instruments.all()

            out_of_service_instruments = instruments.filter(
                status=models.Instrument.STATUS_OUT_OF_SERVICE
            )

            if out_of_service_instruments.exists():
                return Response(
                    {
                        "error": f"Cannot enter results for analysis '{entry_analysis.analysis.name}' because linked instrument(s) are out of service.",
                        "instruments": list(
                            out_of_service_instruments.values("id", "name")
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )
            # ---------------------------
            # Save regular results
            # ---------------------------
            for res in results_data:
                sc_id = res.get("component_id")
                if not sc_id:
                    errors.append("Missing component_id in payload")
                    continue
                try:
                    sc = models.SampleComponent.objects.get(pk=sc_id, entry_analysis=entry_analysis)
                except models.SampleComponent.DoesNotExist:
                    errors.append(f"SampleComponent {sc_id} not found in analysis {analysis_id}")
                    continue

                numeric_value = None
                if res.get("numeric_value") not in [None, ""]:
                    try:
                        numeric_value = float(res.get("numeric_value"))
                    except ValueError:
                        errors.append(f"{sc.name}: invalid numeric value")
                        continue

                auth_flag = save_and_authorize or res.get("authorization_flag", False)

                saved_result = save_component_result(
                    entry,
                    sc,
                    res.get("value"),
                    numeric_value,
                    res.get("remarks"),
                    auth_flag
                )
                saved_results.append(saved_result)

                # Check numeric minimum/maximum
                out_of_specs = (
                    numeric_value is not None and (
                        (sc.minimum is not None and numeric_value < sc.minimum)
                        or
                        (sc.maximum is not None and numeric_value > sc.maximum)
                    )
                )

                # ---------------------------
                # Check Out of Specs
                # ---------------------------
                entered_value = res.get("value")

                # Check numeric minimum/maximum
                out_of_specs = (
                    numeric_value is not None
                    and (
                        (
                            sc.minimum is not None
                            and numeric_value < sc.minimum
                        )
                        or
                        (
                            sc.maximum is not None
                            and numeric_value > sc.maximum
                        )
                    )
                )

                # Check text/list specifications
                spec_limits = (
                    sc.spec_limits
                    or sc.component.spec_limits
                    or []
                )

                if isinstance(spec_limits, str):
                    spec_limits = [spec_limits]

                if entered_value not in [None, ""] and spec_limits:
                    allowed_values = [
                        str(value).strip().casefold()
                        for value in spec_limits
                    ]

                    if str(entered_value).strip().casefold() not in allowed_values:
                        out_of_specs = True

                # Create notification
                if out_of_specs:
                    create_out_of_specs_notification(
                        entry,
                        sc.name,
                        (
                            entered_value
                            if entered_value not in [None, ""]
                            else numeric_value
                        )
                    )


            # ---------------------------
            # Save auto-calculated components
            # ---------------------------
            calculated_components = entry_analysis.sample_components.filter(
                calculated=True,
                custom_function__isnull=False
            ).prefetch_related("function_parameters__mapped_sample_component")

            for sc in calculated_components:
                result = process_auto_calculated(sc, saved_results)
                if result:
                    saved_results.append(result)

            all_saved_results.extend(saved_results)
            all_errors.extend(errors)

        # ---------------------------
        # Update Entry Status
        # ---------------------------
        def update_entry_status(entry_obj):
            analyses = models.DynamicFormEntryAnalysis.objects.filter(entry=entry_obj)
            total, filled, authorized = 0, 0, 0

            for ea in analyses:
                for sc in ea.sample_components.all():
                    total += 1
                    result = models.ComponentResult.objects.filter(entry=entry_obj, sample_component=sc).first()
                    if result and (result.value not in [None, ""] or result.numeric_value is not None):
                        filled += 1
                        if result.authorization_flag:
                            authorized += 1

            if total == 0:
                status_ = "received"
            elif filled < total or authorized < total:
                status_ = "in_progress"
            else:
                status_ = "completed"

            update_status_with_history(entry_obj, status_, request.user)
            return status_

        final_status = update_entry_status(entry)
        if final_status == "completed":

            if not entry.atr_number:
                date_str = entry.created_at.strftime("%Y%m%d")
                entry.atr_number = f"ATR-{date_str}-{entry.id}"
                entry.save(update_fields=["atr_number"])

            create_sample_completed_notification(entry)

        # ---------------------------
        # Analysis Status
        # ---------------------------
        analysis_status_list = []
        for ea in models.DynamicFormEntryAnalysis.objects.filter(entry=entry):
            components = ea.sample_components.all()
            any_entered = any(
                models.ComponentResult.objects.filter(entry=entry, sample_component=sc).exists()
                for sc in components
            )
            analysis_status_list.append({
                "analysis_id": ea.analysis_id,
                "status": "completed" if any_entered else "initiated"
            })

        serializer = ComponentResultSerializer(all_saved_results, many=True)
        response = {
            "message": "Results saved successfully" if not all_errors else "Saved with errors",
            "entry_id": entry.id,
            "status": final_status,
            "comment": entry.comment,
            "results": serializer.data,
            "analysis_status": analysis_status_list,
            "atr_number": entry.atr_number,
        }
        if all_errors:
            response["errors"] = all_errors

        return Response(response, status=status.HTTP_200_OK)
    
    
    # ---------------------------
    # Get all results
    # ---------------------------
    def get(self, request, entry_id, analysis_id):
        entry = get_object_or_404(models.DynamicFormEntry, pk=entry_id)

        results = models.ComponentResult.objects.filter(
            entry=entry,
            sample_component__entry_analysis__analysis_id=analysis_id
        ).select_related("sample_component")

        serializer = ComponentResultSerializer(results, many=True)

        # ---------------------------
        # Analysis-level status
        # ---------------------------
        entry_analysis = get_object_or_404(
            models.DynamicFormEntryAnalysis,
            entry=entry,
            analysis_id=analysis_id
        )
        components = entry_analysis.sample_components.all()

        if not components.exists():
            analysis_status = "initiated"
        else:
            any_result_entered = False
            all_authorized = True
            for sc in components:
                result = models.ComponentResult.objects.filter(
                    entry=entry,
                    sample_component=sc
                ).first()
                if not result or result.value in [None, ""]:
                    all_authorized = False
                else:
                    any_result_entered = True
                    if not result.authorization_flag:
                        all_authorized = False

            if not any_result_entered:
                analysis_status = "initiated"
            elif all_authorized:
                analysis_status = "authorized"
            else:
                analysis_status = "completed"

        return Response({
            "message": "Results fetched successfully",
            "entry_id": entry.id,
            "analysis_id": analysis_id,
            "results": serializer.data,
            "analysis_status": analysis_status
        }, status=status.HTTP_200_OK)

    # ---------------------------
    # Update individual result remarks/authorization
    def patch(self, request, entry_id, analysis_id):
        entry = get_object_or_404(models.DynamicFormEntry, pk=entry_id)

        sc_id = request.data.get("component_id")
        if not sc_id:
            return Response({"error": "component_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        sc = get_object_or_404(
            models.SampleComponent,
            pk=sc_id,
            entry_analysis__entry=entry,
            entry_analysis__analysis_id=analysis_id
        )

        result = models.ComponentResult.objects.filter(
            entry=entry,
            sample_component=sc
        ).first()

        if not result:
            return Response({"error": f"No result found for component {sc.name}"}, status=status.HTTP_404_NOT_FOUND)

        remarks = request.data.get("remarks")
        auth_flag = request.data.get("authorization_flag")
        auth_remark = request.data.get("authorization_remark")

        if remarks is not None:
            result.remarks = remarks

        if auth_flag is not None:
            # User can authorize even without remarks
            result.authorization_flag = bool(auth_flag)

        if auth_remark is not None:
            if not result.authorization_flag:
                return Response({"error": "Enable authorization flag before adding authorization remark."}, status=status.HTTP_400_BAD_REQUEST)
            result.authorization_remark = auth_remark

        result.save()
        serializer = ComponentResultSerializer(result)

        # ---------------------------
        # Update analysis-level status after patch
        entry_analysis = get_object_or_404(
            models.DynamicFormEntryAnalysis,
            entry=entry,
            analysis_id=analysis_id
        )
        components = entry_analysis.sample_components.all()

        if not components.exists():
            analysis_status = "initiated"
        else:
            any_result_entered = False
            all_authorized = True
            for sc in components:
                r = models.ComponentResult.objects.filter(entry=entry, sample_component=sc).first()
                if not r or r.value in [None, ""]:
                    all_authorized = False
                else:
                    any_result_entered = True
                    if not r.authorization_flag:
                        all_authorized = False

            if not any_result_entered:
                analysis_status = "initiated"
            elif all_authorized:
                analysis_status = "authorized"
            else:
                analysis_status = "completed"

        return Response({
            "message": f"Result updated successfully for component {sc.name}",
            "entry_id": entry.id,
            "analysis_id": analysis_id,
            "result": serializer.data,
            "analysis_status": analysis_status
        }, status=status.HTTP_200_OK)


class SystemConfigurationListCreateView(generics.ListCreateAPIView):
    queryset = models.SystemConfiguration.objects.all()
    serializer_class = SystemConfigurationSerializer
    # permission_classes = [IsAdminUser]


class SystemConfigurationDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = models.SystemConfiguration.objects.all()
    serializer_class = SystemConfigurationSerializer
    # permission_classes = [IsAdminUser]


class BulkConfigUpdateView(TrackUserMixin,APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]

    required_permission_module = "app_systemconfiguration"
    required_permission_action = "update"
    def patch(self, request):
        
        configs_data = request.data.get("configs", [])

        if not configs_data:
            return Response({"error": "No configs provided"}, status=status.HTTP_400_BAD_REQUEST)

        updated_items = []
        errors = []

        for config_data in configs_data:
            serializer = BulkConfigUpdateSerializer(data=config_data)
            if serializer.is_valid():
                try:
                    config = models.SystemConfiguration.objects.get(id=serializer.validated_data['id'])
                    config.value = serializer.validated_data['value']
                    config.save()
                    updated_items.append(SystemConfigurationSerializer(config).data)
                except models.Config.DoesNotExist:
                    errors.append({"id": serializer.validated_data['id'], "error": "Config not found"})
            else:
                errors.append({"data": config_data, "errors": serializer.errors})

        return Response({
            "updated": updated_items,
            "errors": errors
        }, status=status.HTTP_200_OK)
    

AGGREGATION_MAP = {
    "Count": Count,
    "Sum": Sum,
    "Avg": Avg,
}

class MultiDynamicReportView(APIView):
    def post(self, request):
        reports_config = request.data.get("reports", [])
        report_results = {}

        for report_def in reports_config:
            app_label = report_def.get("app_label")
            model_name = report_def.get("model")
            group_by = report_def.get("group_by", [])
            columns = report_def.get("columns", [])
            filters = report_def.get("filters", {})

            try:
                # 🔹 Load model
                model = apps.get_model(app_label, model_name)

                normalized_columns = []
                annotations = {}

                # 🔹 Process columns
                for col in columns:
                    if isinstance(col, str):
                        normalized_columns.append(col)
                    elif isinstance(col, dict):
                        field = col.get("field")
                        func = col.get("func")
                        alias = col.get("alias", field)

                        if func in AGGREGATION_MAP:
                            annotations[alias] = AGGREGATION_MAP[func](field)
                        else:
                            annotations[alias] = Count(field)
                        normalized_columns.append(alias)
                    else:
                        raise ValueError(f"Invalid column definition: {col}")

                # 🔹 Ensure group_by fields appear in result
                for g in group_by:
                    if g not in normalized_columns:
                        normalized_columns.append(g)

                # 🔹 Apply filters dynamically
                q_filters = Q()
                for key, value in filters.items():
                    q_filters &= Q(**{key: value})

                # 🔹 Build queryset
                qs = (
                    model.objects.filter(q_filters)
                    .values(*group_by)
                    .annotate(**annotations)
                    .order_by(*group_by)
                )

                data = list(qs.values(*normalized_columns))
                report_results[model_name] = data

            except Exception as e:
                report_results[model_name] = {"error": str(e)}

        return Response({"reports": report_results})


class MultiDynamicReportSchemaView(APIView):
    """
    Returns model field structure instead of actual data.
    Same input format as MultiDynamicReportView.
    """

    def post(self, request):
        reports_config = request.data.get("reports", [])
        report_schemas = {}

        for report_def in reports_config:
            app_label = report_def.get("app_label")
            model_name = report_def.get("model")
            group_by = report_def.get("group_by", [])
            columns = report_def.get("columns", [])

            try:
                # 🔹 Load model
                model = apps.get_model(app_label, model_name)

                # 🔹 Collect all model field names (including related fields)
                model_fields = [f.name for f in model._meta.get_fields()]

                normalized_columns = []
                annotations = {}

                # 🔹 Process columns same way (but don’t run queries)
                for col in columns:
                    if isinstance(col, str):
                        normalized_columns.append(col)
                    elif isinstance(col, dict):
                        field = col.get("field")
                        func = col.get("func")
                        alias = col.get("alias", field)
                        normalized_columns.append(alias)
                    else:
                        raise ValueError(f"Invalid column definition: {col}")

                # 🔹 Ensure group_by fields appear
                for g in group_by:
                    if g not in normalized_columns:
                        normalized_columns.append(g)

                # 🔹 Return schema info only (no DB hits)
                report_schemas[model_name] = {
                    "available_fields": model_fields,
                    "requested_fields": normalized_columns,
                }

            except Exception as e:
                report_schemas[model_name] = {"error": str(e)}

        return Response({"reports": report_schemas})


class ActivityViewSet(ReadOptimizedViewSetMixin, viewsets.ModelViewSet, ExcelExportMixin):
    read_select_related = ('user',)
    queryset = models.Activity.objects.all().order_by("-created_at")
    serializer_class = ActivitySerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    pagination_class = CustomPageNumberPagination

    @action(detail=False, methods=["get"], url_path="export-csv")
    def export_to_csv(self, request):
        """Export all activity logs to a downloadable CSV file"""
        activities = self.get_queryset()

        # ✅ Create in-memory CSV file
        buffer = StringIO()
        writer = csv.writer(buffer)

        # ✅ Write header
        writer.writerow([
            "User Name", "Model Name", "Object ID", "Action", "Description",
            "Changes", "Extra", "Method", "Path", "Status Code", "IP Address",
            "Request ID", "Created At",
        ])

        # ✅ Write rows
        for activity in activities.select_related("user").iterator():
            writer.writerow([
                activity.user.name if activity.user else "Anonymous",
                activity.model_name,
                activity.object_id or "",
                activity.action,
                activity.description or "",
                json.dumps(activity.changes, default=str) if activity.changes else "",
                json.dumps(activity.extra, default=str) if activity.extra else "",
                activity.method or "",
                activity.path or "",
                activity.status_code or "",
                activity.ip_address or "",
                activity.request_id or "",
                activity.created_at.strftime("%Y-%m-%d %H:%M:%S") if activity.created_at else "",
            ])

        # ✅ Prepare downloadable response
        response = HttpResponse(buffer.getvalue(), content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="activity_logs.csv"'

        return response


class HTMLToPDFView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        html_content = request.data.get("html")

        if not html_content:
            return Response(
                {"error": "HTML content is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            # ✅ Backend CSS: No border, minimal margins
            backend_css = """
                @page {
                    size: A4;
                    margin: 5px; /* very small margin */
                }

                body {
                    margin: 0;
                    padding: 5px;
                    box-sizing: border-box;
                    height: 100%;
                }

                table {
                    width: 100%;
                    border-collapse: collapse;
                }

                th, td {
                    border: 1px solid #000;
                    padding: 6px;
                    text-align: center;
                    font-size: 12px;
                }

                th {
                    background-color: #f2f2f2;
                }
            """

            # Create temp file
            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as temp_pdf:
                temp_path = temp_pdf.name

            # Generate PDF with clean layout
            HTML(
                string=html_content,
                base_url=request.build_absolute_uri("/")
            ).write_pdf(
                target=temp_path,
                stylesheets=[CSS(string=backend_css)]
            )

            # Read PDF data
            with open(temp_path, "rb") as f:
                pdf_data = f.read()

            os.remove(temp_path)

            # Return PDF file
            response = HttpResponse(pdf_data, content_type="application/pdf")
            response["Content-Disposition"] = 'attachment; filename="generated.pdf"'
            response["Content-Length"] = len(pdf_data)
            return response

        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)



def get_nested_value(obj, attr_path):
    """
    Robust resolver for nested Django ORM paths.
    Handles:
      - dot or double-underscore paths
      - ManyToMany / reverse relations (auto .all())
      - JSONFields / dict access
    """
    if not attr_path:
        return ""

    path = attr_path.replace("__", ".")
    parts = path.split(".")
    value = obj

    for idx, part in enumerate(parts):
        if value is None:
            return ""

        # Handle dict / JSONField
        if isinstance(value, dict):
            value = value.get(part, "")
        else:
            if not hasattr(value, part):
                return ""

            value = getattr(value, part)

            # For related managers (m2m or reverse FK), call .all()
            if hasattr(value, "all") and callable(value.all):
                value = value.all()

        # Handle lists/querysets
        if isinstance(value, (QuerySet, list)):
            remaining = parts[idx + 1:]
            if not remaining:
                # Last level — convert all to strings
                return ", ".join(str(v) for v in value)

            sub_path = ".".join(remaining)
            results = [get_nested_value(v, sub_path) for v in value]
            results = [r for r in results if r]

            # Deduplicate, preserve order
            seen = set()
            ordered = []
            for r in results:
                if r not in seen:
                    seen.add(r)
                    ordered.append(r)

            return ", ".join(str(r) for r in ordered)

    if value is None:
        return ""
    if hasattr(value, "pk") and not isinstance(value, (str, int, float)):
        return str(value)
    return value


# class ReportTemplateCreateView(APIView):
#     """
#     Create a dynamic report template.
#     Accepts HTML, CSS, and nested field mappings.
#     Normalizes labels to template-safe keys.
#     """

#     def post(self, request):
#         data = request.data.copy()
#         fields = data.get("fields", [])
#         normalized_fields = []

#         for field in fields:
#             label = field.get("label", "")
#             path = field.get("path", "")
#             safe_label = (
#                 slugify(label).replace("-", "_").replace(".", "_")
#             )
#             normalized_fields.append({
#                 "label": safe_label,
#                 "path": path
#             })

#         data["fields"] = normalized_fields

#         serializer = ReportTemplateSerializer(data=data)
#         if serializer.is_valid():
#             template = serializer.save()
#             return Response({
#                 "message": "Template created successfully",
#                 "template_id": template.id,
#                 "normalized_fields": normalized_fields
#             }, status=status.HTTP_201_CREATED)

#         return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# class RenderReportView(APIView):
#     """
#     Render stored template for DynamicFormEntry sample.
#     Returns both rendered HTML and downloadable PDF file.
#     """

#     def get(self, request):
#         template_id = request.query_params.get("template_id")
#         sample_id = request.query_params.get("sample_id")
#         download = request.query_params.get("download")  # optional flag

#         if not (template_id and sample_id):
#             return Response(
#                 {"error": "template_id and sample_id required"},
#                 status=status.HTTP_400_BAD_REQUEST
#             )

#         try:
#             report_template = models.ReportTemplate.objects.get(id=template_id)
#         except models.ReportTemplate.DoesNotExist:
#             return Response({"error": "Template not found"}, status=status.HTTP_404_NOT_FOUND)

#         try:
#             entry = (
#                 models.DynamicFormEntry.objects
#                 .select_related("form", "analyst", "logged_by")
#                 .prefetch_related(
#                     "analyses",
#                     "analyses__components",
#                     "form__group_analysis_list",
#                     "form__group_analysis_list__user_groups",
#                     "form__user_groups",
#                 )
#                 .get(id=sample_id)
#             )
#         except models.DynamicFormEntry.DoesNotExist:
#             return Response({"error": "Sample not found"}, status=status.HTTP_404_NOT_FOUND)

#         # Context
#         context_data = {}
#         for field in report_template.fields:
#             label = field.get("label", "")
#             path = field.get("path", "")
#             safe_key = slugify(label).replace("-", "_").replace(".", "_")
#             value = get_nested_value(entry, path)
#             context_data[safe_key] = value

#         # Render HTML
#         html_template = Template(report_template.html_content)
#         rendered_html = html_template.render(Context(context_data))
#         if report_template.css_content:
#             rendered_html = f"<style>{report_template.css_content}</style>\n{rendered_html}"

#         # Generate PDF
#         with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as temp_pdf:
#             temp_path = temp_pdf.name

#         # Reduce default PDF margins
#         custom_css = """
#         @page {
#             size: A4;
#             margin: 10mm;
#         }
#         body {
#             margin: 0;
#             padding: 5px;
#             box-sizing: border-box;
#         }
#         table {
#             width: 100%;
#             border-collapse: collapse;
#         }
#         th, td {
#             border: 1px solid #000;
#             padding: 6px;
#             text-align: center;
#             font-size: 12px;
#         }
#         th {
#             background-color: #f2f2f2;
#         }
#         """

#         combined_css = f"{custom_css}\n{report_template.css_content or ''}"

#         HTML(string=rendered_html, base_url=request.build_absolute_uri("/")).write_pdf(
#             target=temp_path,
#             stylesheets=[CSS(string=combined_css)]
#         )


#         with open(temp_path, "rb") as f:
#             pdf_data = f.read()
#         os.remove(temp_path)

#         # ✅ If user requested ?download=true → send the actual file
#         if download:
#             response = HttpResponse(pdf_data, content_type="application/pdf")
#             response["Content-Disposition"] = f'attachment; filename="report_{sample_id}.pdf"'
#             return response

#         # ✅ Otherwise, send both HTML + PDF (embedded binary)
#         return HttpResponse(pdf_data, content_type="application/pdf")


class RenderRequestReportView(APIView):
    """
    GET /api/render-request-report/?template_id=&request_entry_id=&download=true
    → Executes SQL with request_entry_id
    → Renders SQL result in Jinja2 HTML + CSS → PDF
    """

    def get(self, request):
        template_id = request.query_params.get("template_id")
        request_entry_id = request.query_params.get("request_entry_id")
        download = request.query_params.get("download")

        if not (template_id and request_entry_id):
            return Response(
                {"error": "template_id and request_entry_id required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 1️⃣ Get template
        try:
            template_obj = models.QueryReportTemplate.objects.get(id=template_id)
        except models.QueryReportTemplate.DoesNotExist:
            return Response({"error": "Template not found"}, status=status.HTTP_404_NOT_FOUND)

        # 2️⃣ Check Request Entry exists
        try:
            entry = models.DynamicRequestEntry.objects.get(id=request_entry_id)
        except models.DynamicRequestEntry.DoesNotExist:
            return Response(
                {"error": f"DynamicRequestEntry {request_entry_id} not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        # 3️⃣ Execute SQL
        try:
            params = {"request_entry_id": int(request_entry_id)}
            result = self.execute_query(template_obj.sql_query, params)
            if not result:
                return Response({"error": "No data returned from SQL"}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return Response(
                {"error": f"SQL execution failed: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # 4️⃣ Context (IMPORTANT)
        context_data = {
            "rows": result,
            "request": entry,
            **result[0]
        }

        # 5️⃣ Render HTML
        jinja_template = JinjaTemplate(template_obj.html_content)
        rendered_html = jinja_template.render(context_data)

        # 6️⃣ CSS
        default_css = """
        @page { size: A4; margin: 10mm; }
        body { font-family: Arial, sans-serif; font-size: 12px; }
        table { width: 100%; border-collapse: collapse; }
        th, td { border: 1px solid #000; padding: 6px; text-align: center; }
        th { background-color: #f2f2f2; }
        """
        combined_css = f"{default_css}\n{template_obj.css_content or ''}"

        # 7️⃣ PDF
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as temp_pdf:
            temp_path = temp_pdf.name

        HTML(string=rendered_html, base_url=request.build_absolute_uri("/")).write_pdf(
            target=temp_path,
            stylesheets=[CSS(string=combined_css)]
        )

        with open(temp_path, "rb") as f:
            pdf_data = f.read()
        os.remove(temp_path)

        # 8️⃣ Response
        response = HttpResponse(pdf_data, content_type="application/pdf")
        filename = f"request_report_{request_entry_id}.pdf"
        response["Content-Disposition"] = (
            f'attachment; filename="{filename}"'
            if download else f'inline; filename="{filename}"'
        )
        return response

    # ---------------------------
    # SQL Executor
    # ---------------------------
    def execute_query(self, sql_query, params):
        with connection.cursor() as cursor:
            cursor.execute(sql_query, params)
            columns = [col[0] for col in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]


class QueryReportTemplateViewSet(viewsets.ModelViewSet, ExcelExportMixin):
    queryset = models.QueryReportTemplate.objects.all().order_by('-id')
    serializer_class = QueryReportTemplateSerializer
    filter_backends = [GenericSearchFilter]


STATUS_CHOICES = [
    ("initiated", "Initiated"),
    ("received", "Received"),
    ("in_progress", "In Progress"),
    ("completed", "Completed"),
    ("assign_analyst", "Assign Analyst"),
    ("release", "release"),
    ("rejected", "Rejected"),
    ("cancelled", "Cancelled"),
    ("restored", "Restored"),
]


class AnalyticsAPIView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]

    required_permission_module = "app_dynamicformentry"
    required_permission_action = "analytics"

    def get(self, request, *args, **kwargs):
        # ===================== FILTERS =====================
        start_date_str = request.query_params.get("start_date")
        end_date_str = request.query_params.get("end_date")
        product_type = request.query_params.get("product_type")
        current_month = request.query_params.get("current_month")
        current_year = request.query_params.get("current_year")

        today = timezone.now().date()

        # Default date range
        if not start_date_str or not end_date_str:
            start_date = today - timedelta(days=90)
            end_date = today
        else:
            try:
                start_date = datetime.fromisoformat(start_date_str).date()
                end_date = datetime.fromisoformat(end_date_str).date()
            except ValueError:
                return Response({"error": "Invalid date format. Use YYYY-MM-DD."}, status=400)

        # Override for current month
        if current_month == "true":
            start_date = today.replace(day=1)
            end_date = today

        # Override for current year
        if current_year == "true":
            start_date = today.replace(month=1, day=1)
            end_date = today

        if end_date < start_date:
            return Response({"error": "end_date must be greater than or equal to start_date."}, status=400)

        # ===================== 3D MONTH-REPORT-TEMPLATE =====================
        reports_qs = models.GeneratedReport.objects.filter(
            created_at__date__range=(start_date, end_date)
        )

        # If current_month filter is applied, restrict reports to current month only
        if current_month == "true":
            reports_qs = reports_qs.filter(
                created_at__year=today.year,
                created_at__month=today.month
            )

        # Annotate by month and template
        reports_by_month_template = reports_qs.annotate(
            month=TruncMonth('created_at')
        ).values(
            'month', 'template__name'
        ).annotate(
            count=Count('id')
        ).order_by('month', 'template__name')

        # Get all templates
        templates = set([r['template__name'] for r in reports_by_month_template])
        current_year_val = today.year

        # Initialize month dictionary
        monthly_report_dict = {f"{calendar.month_name[m]} {current_year_val}": [] for m in range(1, 13)}

        # Fill counts for each template per month
        for month_name in monthly_report_dict.keys():
            for t in templates:
                monthly_report_dict[month_name].append({
                    "report_template": t,
                    "count": 0
                })

        # Update actual counts from query
        for r in reports_by_month_template:
            month_name = f"{calendar.month_name[r['month'].month]} {r['month'].year}"
            template_name = r['template__name']
            for d in monthly_report_dict[month_name]:
                if d['report_template'] == template_name:
                    d['count'] = r['count']
                    break

        # Convert to list for FE
        monthly_report_chart_data = [
            {"month": month_name, "reports": reports}
            for month_name, reports in monthly_report_dict.items()
        ]

        # ===================== ENTRIES FILTER =====================
        entries_qs = models.DynamicFormEntry.objects.filter(
            created_at__date__range=(start_date, end_date)
        )

        if product_type:
            product_types = [pt.strip() for pt in product_type.split(",") if pt.strip()]
            if product_types:
                filtered_entries = []
                # Per-request memos: forms and products repeat across entries.
                link_fields_by_form = {}
                product_type_by_id = {}
                _missing = object()
                for entry in entries_qs.only("id", "form_id", "data"):
                    include_entry = False
                    if entry.form_id not in link_fields_by_form:
                        link_fields_by_form[entry.form_id] = list(
                            models.SampleField.objects.filter(
                                sample_form_id=entry.form_id,
                                field_property="link_to_table",
                            )
                        )
                    for pf in link_fields_by_form[entry.form_id]:
                        value = entry.data.get(pf.field_name)
                        if value is not None:
                            values = value if isinstance(value, list) else [value]
                            for v in values:
                                try:
                                    product_id = int(v)
                                    if product_id not in product_type_by_id:
                                        product_obj = models.Product.objects.filter(id=product_id).first()
                                        product_type_by_id[product_id] = (
                                            product_obj.product_type if product_obj else _missing
                                        )
                                    if product_type_by_id[product_id] is _missing:
                                        raise models.Product.DoesNotExist
                                    if product_type_by_id[product_id] in product_types:
                                        include_entry = True
                                        break
                                except (ValueError, models.Product.DoesNotExist):
                                    continue
                        if include_entry:
                            break
                    if include_entry:
                        filtered_entries.append(entry.id)
                entries_qs = entries_qs.filter(id__in=filtered_entries)

        # ===================== CARDS =====================
        total_users = models.User.objects.count()
        active_users = models.User.objects.filter(is_active=True).count()
        total_analyses = models.Analysis.objects.count()
        total_products = models.Product.objects.count()

        total_entries = entries_qs.count()
        completed_entries = entries_qs.filter(status="completed").count()
        pending_entries = entries_qs.exclude(status="completed").count()

        comps = models.Component.objects.values("analysis").annotate(cnt=Count("id"))
        avg_components_per_analysis = float(comps.aggregate(avg=Avg("cnt"))["avg"] or 0)

        completed_age_agg = entries_qs.filter(status="completed").annotate(
            age=ExpressionWrapper(Now() - F("created_at"), output_field=DurationField())
        ).aggregate(avg_age=Avg("age"))["avg_age"]

        avg_completion_days = round(completed_age_agg.total_seconds() / 86400, 2) if completed_age_agg else None

        # ===================== CHARTS =====================
        monthly_entries_qs = entries_qs.annotate(
            month=TruncMonth("created_at")
        ).values("month").annotate(count=Count("id")).order_by("month")

        monthly_data = {item["month"].month: item["count"] for item in monthly_entries_qs}
        monthly_entries = [
            {"month": f"{calendar.month_name[m]} {current_year_val}", "count": monthly_data.get(m, 0)}
            for m in range(1, 13)
        ]

        status_distribution_qs = entries_qs.values("status").annotate(count=Count("id"))
        actual_status_counts = {item["status"]: item["count"] for item in status_distribution_qs}
        status_distribution = {display_name: actual_status_counts.get(key, 0) for key, display_name in STATUS_CHOICES}

        top_analyses_qs = models.Analysis.objects.annotate(
            entries_count=Count("entries", filter=Q(entries__id__in=entries_qs.values_list("id", flat=True)))
        ).order_by("-entries_count")[:3]
        top_analyses = [{"analysis": a.name, "entries": a.entries_count} for a in top_analyses_qs]

        top_components_qs = models.Component.objects.annotate(
            result_count=Count("sample_overrides__results", filter=Q(sample_overrides__results__id__in=entries_qs.values_list("id", flat=True)))
        ).order_by("-result_count")[:3]
        top_components = [{"component": c.name, "analysis": c.analysis.name if c.analysis else None, "result_count": c.result_count} for c in top_components_qs]

        # ===================== ALERTS =====================
        thirty_days = today + timedelta(days=30)
        instruments_due_qs = models.Instrument.objects.filter(next_calibration_date__lte=thirty_days).order_by("next_calibration_date")[:10]
        instruments_due = [{"id": ins.id, "name": ins.name, "next_calibration_date": ins.next_calibration_date.isoformat() if ins.next_calibration_date else None} for ins in instruments_due_qs] or [{"id": None, "name": "No instruments due", "next_calibration_date": None}]

        low_stock_qs = models.Inventory.objects.filter(total_quantity__lt=10).annotate(total=F("total_quantity")).order_by("total")[:10]
        low_stock = [{"id": inv.id, "name": inv.name, "total_quantity": inv.total_quantity, "location": inv.location} for inv in low_stock_qs] or [{"id": None, "name": "No low-stock items", "total_quantity": 0, "location": None}]

        # ===================== LEADERBOARDS =====================
        top_analysts_qs = models.User.objects.annotate(
            analyzed_count=Count("analyzed_samples", filter=Q(analyzed_samples__id__in=entries_qs.values_list("id", flat=True)))
        ).order_by("-analyzed_count")[:10]
        top_analysts = [{"id": u.id, "name": getattr(u, "name", u.username), "analyzed_count": u.analyzed_count} for u in top_analysts_qs]

        product_analysis_counts = models.Product.objects.annotate(
            analysis_count=Count("sampling_grades__analyses", distinct=True)
        ).order_by("-analysis_count")[:10]
        product_analysis = [{"product": p.name, "analysis_count": p.analysis_count} for p in product_analysis_counts]

        # ===================== EXTRAS =====================
        comp_numeric_avg = models.ComponentResult.objects.filter(created_at__date__range=(start_date, end_date)).aggregate(avg_numeric=Avg("numeric_value"))["avg_numeric"]
        comp_numeric_avg = float(comp_numeric_avg) if comp_numeric_avg is not None else None

        # ===================== RESPONSE =====================
        payload = {
            "filters": {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
            "cards": {
                "total_users": total_users,
                "active_users": active_users,
                "total_analyses": total_analyses,
                "total_products": total_products,
                "total_entries": total_entries,
                "completed_entries": completed_entries,
                "pending_entries": pending_entries,
                "avg_components_per_analysis": avg_components_per_analysis,
                "avg_completion_days": avg_completion_days,
            },
            "charts": {
                "monthly_entries": monthly_entries,
                "status_distribution": status_distribution,
                "top_analyses": top_analyses,
                "top_components": top_components,
                "monthly_report_templates": monthly_report_chart_data,  # ✅ Updated chart by report template
            },
            "alerts": {"instruments_due_30_days": instruments_due, "low_stock_inventories": low_stock},
            "leaderboards": {"top_analysts": top_analysts, "product_analysis_counts": product_analysis},
            "extras": {"average_component_result_numeric_value": comp_numeric_avg},
        }

        return Response(payload)



@method_decorator(csrf_exempt, name='dispatch')
class QueryReportTemplateCreateView(APIView):

    def validate_sql_query(self, sql_query, parameters):
        """
        Validate SQL before saving template.
        Replace parameters with dummy safe values and run LIMIT 1.
        """
        try:
            test_params = {}

            # Convert parameters into dummy test values
            for key, dtype in parameters.items():
                if dtype == "int":
                    test_params[key] = 1
                else:
                    test_params[key] = "test"

            # Add LIMIT 1 to avoid heavy queries
            sql_test = f"SELECT * FROM ({sql_query}) AS t LIMIT 1"

            with connection.cursor() as cursor:
                cursor.execute(sql_test, test_params)

            return None  # No error found

        except Exception as e:
            return str(e)

    def post(self, request):
        try:
            payload = request.data if hasattr(request, "data") else json.loads(request.body)

            sql_query = payload.get("sql_query", "")
            parameters = payload.get("parameters", {})

            # 1️⃣ Validate SQL before creating template
            validation_error = self.validate_sql_query(sql_query, parameters)
            if validation_error:
                return Response(
                    {"error": f"Invalid SQL query: {validation_error}"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # 2️⃣ Save template only if SQL OK
            template = models.QueryReportTemplate.objects.create(
                name=payload.get("name"),
                raw_html_content=payload.get("raw_html_content"),
                jinja_html_content=payload.get("jinja_html_content"),
                css_content=payload.get("css_content", ""),
                sql_query=sql_query,
                fields=payload.get("fields", []),
                parameters=parameters,
                output_format=payload.get("output_format", "pdf"),
            )

            return Response({
                "message": "Template created successfully",
                "template_id": template.id
            }, status=status.HTTP_201_CREATED)

        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class QueryReportRenderView(APIView):
    """
    GET /api/reports/render/?template_id=&sample_id=&download=true
    """

    def get(self, request):
        template_id = request.query_params.get("template_id")
        sample_id = request.query_params.get("sample_id")
        download = request.query_params.get("download")

        # ---------------------------------------------------------
        # 1. Validate parameters
        # ---------------------------------------------------------
        if not (template_id and sample_id):
            return Response(
                {"error": "template_id and sample_id required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ---------------------------------------------------------
        # 2. Get report template
        # ---------------------------------------------------------
        try:
            template_obj = models.QueryReportTemplate.objects.get(
                id=template_id
            )
        except models.QueryReportTemplate.DoesNotExist:
            return Response(
                {"error": "Template not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        # ---------------------------------------------------------
        # 3. Get DynamicFormEntry
        # ---------------------------------------------------------
        try:
            entry = models.DynamicFormEntry.objects.get(
                id=sample_id
            )
        except models.DynamicFormEntry.DoesNotExist:
            return Response(
                {
                    "error": (
                        f"DynamicFormEntry {sample_id} not found"
                    )
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # ---------------------------------------------------------
        # 4. Execute SQL
        # ---------------------------------------------------------
        try:
            params = {
                "sample_id": int(sample_id)
            }

            result = self.execute_query(
                template_obj.sql_query,
                params
            )

            # -----------------------------------------------------
            # Convert signature paths to file:// URLs
            # -----------------------------------------------------
            signature_fields = [
                "analyst_sign",
                "approver_sign",
                "auth_sign",
            ]

            for row in result:
                for field in signature_fields:
                    if row.get(field):
                        row[field] = (
                            "file://"
                            + os.path.join(
                                settings.MEDIA_ROOT,
                                str(row[field])
                            )
                        )

            if not result:
                return Response(
                    {"error": "No data returned from SQL"},
                    status=status.HTTP_404_NOT_FOUND
                )

        except Exception as e:
            return Response(
                {
                    "error": (
                        f"SQL execution failed: {str(e)}"
                    )
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # ---------------------------------------------------------
        # 5. Parse JSON data
        # ---------------------------------------------------------
        parsed_data = {}

        if result and "data" in result[0]:
            raw_data = result[0].get("data")

            if raw_data:
                try:
                    if isinstance(raw_data, str):
                        parsed_data = json.loads(raw_data)
                    elif isinstance(raw_data, dict):
                        parsed_data = raw_data
                    else:
                        parsed_data = {}
                except (json.JSONDecodeError, TypeError, ValueError):
                    parsed_data = {}

        # ---------------------------------------------------------
        # 6. Create GeneratedReport
        # ---------------------------------------------------------
        report = models.GeneratedReport.objects.create(
            sample=entry,
            template=template_obj
        )

        # ---------------------------------------------------------
        # 7. Prepare Jinja context
        #
        # IMPORTANT:
        # created_at is kept as a datetime object.
        # Do NOT use strftime() here.
        #
        # This allows Jinja to safely do:
        #
        # {{ created_at.strftime("%d-%m-%Y") }}
        #
        # or:
        #
        # {{ created_at.strftime("%Y-%m-%d %H:%M:%S") }}
        # ---------------------------------------------------------
        context_data = {
            "rows": result,
            "entry": entry,
            "data": parsed_data,

            "sample_text_id": entry.sample_text_id,

            # IMPORTANT: Keep original datetime object
            "created_at": entry.created_at,

            "report": report,
            "report_number": report.id,
        }

        # ---------------------------------------------------------
        # 8. Generate QR code
        # ---------------------------------------------------------
        qr_url = (
            f"{settings.FRONTEND_BASE_URL}"
            f"/sample-details/{sample_id}"
        )

        qr = qrcode.QRCode(
            box_size=3,
            border=1
        )

        qr.add_data(qr_url)
        qr.make(fit=True)

        img = qr.make_image(
            fill_color="black",
            back_color="white"
        )

        buffer = BytesIO()

        img.save(
            buffer,
            format="PNG"
        )

        qr_base64 = base64.b64encode(
            buffer.getvalue()
        ).decode()

        buffer.close()

        context_data["qr_code"] = (
            f"data:image/png;base64,{qr_base64}"
        )

        context_data["sample_url"] = qr_url

        # ---------------------------------------------------------
        # 9. Render Jinja HTML
        # ---------------------------------------------------------
        try:
            jinja_template = JinjaTemplate(
                template_obj.jinja_html_content
            )

            rendered_html = jinja_template.render(
                context_data
            )

        except Exception as e:
            return Response(
                {
                    "error": (
                        f"Jinja template rendering failed: {str(e)}"
                    )
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # ---------------------------------------------------------
        # 10. Default CSS
        # ---------------------------------------------------------
        default_css = """
        @page {
            size: A4;
            margin: 10mm;
        }

        body {
            font-family: Arial, sans-serif;
            margin: 10px;
        }

        table {
            width: 100%;
            border-collapse: collapse;
        }

        th,
        td {
            border: 1px solid #000;
            padding: 6px;
            text-align: left;
            font-size: 12px;
        }

        th {
            background-color: #f2f2f2;
        }

        /* QR code - bottom right */
        .qr-footer {
            position: fixed;
            bottom: 0px;
            right: 0px;
        }

        .qr-footer img {
            width: 35px;
            height: 35px;
        }

        /* Report number */
        .report-number {
            position: fixed;
            top: -20px;
            left: 0px;
            font-size: 10px;
            font-weight: bold;
            padding: 6px 2px;
        }
        """

        combined_css = (
            f"{default_css}\n"
            f"{template_obj.css_content or ''}"
        )

        # ---------------------------------------------------------
        # 11. Add Report Number
        # ---------------------------------------------------------
        report_html = f"""
        <div class="report-number">
            Report No: {context_data["report_number"]}
        </div>
        """

        # ---------------------------------------------------------
        # 12. Add QR Code
        # ---------------------------------------------------------
        qr_html = f"""
        <div class="qr-footer">
            <img
                src="{context_data["qr_code"]}"
                alt="QR Code"
            >
        </div>
        """

        rendered_html = (
            rendered_html
            + report_html
            + qr_html
        )

        # ---------------------------------------------------------
        # 13. Generate PDF
        # ---------------------------------------------------------
        temp_path = None

        try:
            with tempfile.NamedTemporaryFile(
                delete=False,
                suffix=".pdf"
            ) as temp_pdf:

                temp_path = temp_pdf.name

            HTML(
                string=rendered_html,
                base_url=request.build_absolute_uri("/")
            ).write_pdf(
                target=temp_path,
                stylesheets=[
                    CSS(string=combined_css)
                ]
            )

            # -----------------------------------------------------
            # 14. Save PDF to Django storage
            # -----------------------------------------------------
            with open(temp_path, "rb") as f:
                file_content = ContentFile(
                    f.read()
                )

            pdf_filename = (
                f"report_entry_{sample_id}.pdf"
            )

            pdf_path = default_storage.save(
                f"reports/{pdf_filename}",
                file_content
            )

            pdf_url = default_storage.url(
                pdf_path
            )

        except Exception as e:
            return Response(
                {
                    "error": (
                        f"PDF generation failed: {str(e)}"
                    )
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        finally:
            # -----------------------------------------------------
            # Delete temporary PDF
            # -----------------------------------------------------
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

        # ---------------------------------------------------------
        # 15. Update GeneratedReport
        # ---------------------------------------------------------
        report.pdf_url = pdf_url

        report.save(
            update_fields=["pdf_url"]
        )

        # ---------------------------------------------------------
        # 16. Send Email
        # ---------------------------------------------------------
        if (
            entry.status == "completed"
            and entry.logged_by
            and entry.logged_by.email
        ):
            try:
                subject = (
                    f"Report for Sample "
                    f"{entry.sample_text_id}"
                )

                recipient_name = (
                    entry.logged_by.get_full_name()
                    or entry.logged_by.email
                )

                body = (
                    f"Hello {recipient_name},\n\n"
                    f"The report for your sample "
                    f"({entry.sample_text_id}) "
                    f"has been generated.\n\n"
                    f"You can download it from the "
                    f"link below:\n\n"
                    f"{request.build_absolute_uri(pdf_url)}\n\n"
                    f"Regards,\n"
                    f"Lab Team"
                )

                email = EmailMessage(
                    subject=subject,
                    body=body,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=[entry.logged_by.email],
                )

                # Attach generated PDF
                with default_storage.open(
                    pdf_path,
                    "rb"
                ) as f:

                    email.attach(
                        f"report_{entry.sample_text_id}.pdf",
                        f.read(),
                        "application/pdf"
                    )

                email.send(
                    fail_silently=False
                )

            except Exception as e:
                print(
                    f"Failed to send email: {e}"
                )

        # ---------------------------------------------------------
        # 17. Return PDF
        # ---------------------------------------------------------
        try:
            with default_storage.open(
                pdf_path,
                "rb"
            ) as f:

                pdf_bytes = f.read()

        except Exception as e:
            return Response(
                {
                    "error": (
                        f"Unable to read generated PDF: {str(e)}"
                    )
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        response = HttpResponse(
            pdf_bytes,
            content_type="application/pdf"
        )

        filename = (
            f"report_entry_{sample_id}.pdf"
        )

        if download:
            response["Content-Disposition"] = (
                f'attachment; filename="{filename}"'
            )
        else:
            response["Content-Disposition"] = (
                f'inline; filename="{filename}"'
            )

        return response

    # =============================================================
    # Helper: Execute SQL
    # =============================================================
    def execute_query(self, sql_query, params):
        with connection.cursor() as cursor:
            cursor.execute(sql_query, params)

            columns = [
                col[0]
                for col in cursor.description
            ]

            return [
                dict(zip(columns, row))
                for row in cursor.fetchall()
            ]
        
class DatabaseStructureView(APIView):
    def get(self, request):
        tables = []

        for model in apps.get_models():
            table_name = model._meta.db_table
            fields = []

            for field in model._meta.get_fields():

                # Skip reverse relations
                if not hasattr(field, "column") or field.column is None:
                    continue

                fields.append({
                    "name": field.column,
                    "type": field.get_internal_type()
                })

            tables.append({
                "table_name": table_name,
                "fields": fields
            })

        return Response({"tables": tables})


class AddCommentToRequest(APIView):

    def post(self, request, request_id):
        try:
            entry = models.DynamicRequestEntry.objects.get(id=request_id)
        except models.DynamicRequestEntry.DoesNotExist:
            return Response({"error": "Request entry not found"}, status=status.HTTP_404_NOT_FOUND)

        serializer = AddCommentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        entry.comment = serializer.validated_data["comment"]
        entry.save()

        return Response({"message": "Comment added successfully"}, status=status.HTTP_200_OK)


from io import BytesIO
from pypdf import PdfReader, PdfWriter

class DynamicFormEntryCompactTicketPDFView(APIView):
    """
    GET /api/samples/compact-ticket-pdf/?sample_id=&download=true
    """

    def get(self, request):
        sample_id = request.query_params.get("sample_id")
        download = request.query_params.get("download")

        if not sample_id:
            return Response(
                {"error": "sample_id required"},
                status=400
            )

        entry = get_object_or_404(
            models.DynamicFormEntry,
            id=sample_id
        )

        # ---------------- SERIALIZED DATA ----------------

        from .serializers import DynamicFormEntrySerializer

        serializer = DynamicFormEntrySerializer(
            entry,
            context={"request": request}
        )

        serialized_data = serializer.data
        formatted_data = serialized_data.get("data", {}) or {}

        # ---------------- LABEL FIELD DATA ----------------

        def get_field(*keys, default=""):
            for key in keys:
                value = formatted_data.get(key)
                if value not in (None, ""):
                    return value
            return default

        product_name = (
            get_field("Product", "product", "Product Name", "product_name")
        )

        batch_number = get_field(
            "Batch Number",
            "batch_number",
            "Batch"
        )

        product_type = get_field(
            "Product Type",
            "product_type"
        )

        expiration_date = get_field(
            "Expiration Date",
            "Expiry Date",
            "exp_date",
            "expiration_date"
        )

        manufacturing_date = get_field(
            "Manufacturing Date",
            "Mfg Date",
            "mfg_date",
            "manufacturing_date"
        )

        sampled_by = get_field(
            "Sampled By",
            "Sampled by",
            "sampled_by",
            "Sample By"
        )

        # ---------------- QR CODE ----------------

        qr_url = (
            f"{settings.FRONTEND_BASE_URL}/sample-details/{entry.id}"
        )

        qr = qrcode.QRCode(
            box_size=3,
            border=1
        )

        qr.add_data(qr_url)
        qr.make(fit=True)

        img = qr.make_image(
            fill_color="black",
            back_color="white"
        )

        buffer = BytesIO()
        img.save(buffer, format="PNG")

        qr_base64 = base64.b64encode(
            buffer.getvalue()
        ).decode()

        buffer.close()

        # ---------------- COMMON LABEL HTML ----------------

        def generate_label(label_title):

            return f"""
            <div class="label">

                <div class="qr">

                    <img
                        src="data:image/png;base64,{qr_base64}"
                        width="28mm"
                        height="28mm"
                    >

                    <div class="label-title">
                        {label_title}
                    </div>

                </div>

                <div class="details">

                    <!-- 1. PRODUCT NAME -->

                    <strong>
                        {product_name}
                    </strong>

                    <!-- 2. ID -->

                    <div>
                        ID: {entry.sample_text_id}
                    </div>

                    <!-- 3. BATCH NUMBER -->

                    <div>
                        Batch Number: {batch_number}
                    </div>

                    <!-- 4. PRODUCT TYPE -->

                    <div>
                        Product Type: {product_type}
                    </div>

                    <!-- 5. EXPIRATION + MANUFACTURING DATE -->

                    <div class="date-row">
                        Expiration Date: {expiration_date}
                        &nbsp; | &nbsp;
                        Manufacturing Date: {manufacturing_date}
                    </div>

                    <!-- 6. SAMPLED BY -->

                    <div>
                        Sampled By: {sampled_by}
                    </div>

                </div>

            </div>
            """

        # ---------------- HTML ----------------

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>

        <style>

        @page {{
            size: 100mm 37.5mm;
            margin: 0;
        }}

        html,
        body {{
            width: 100mm;
            height: 37.5mm;
            margin: 0;
            padding: 0;
            font-family: Arial, sans-serif;
        }}

        body {{
            font-size: 10px;
        }}

        .label {{
            width: 100mm;
            height: 37.5mm;
            box-sizing: border-box;

            display: flex;
            flex-direction: row;

            margin: 0;
            padding: 1.5mm;

            gap: 1mm;

            overflow: hidden;
        }}

        /* ---------------- QR SECTION ---------------- */

        .qr {{
            width: 30%;
            height: 34.5mm;

            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;

            flex-shrink: 0;
        }}

        .qr img {{
            width: 28mm;
            height: 28mm;
            display: block;
        }}

        .label-title {{
            margin-top: 1mm;

            font-weight: bold;
            font-size: 10px;

            line-height: 1;
            text-align: center;
        }}

        /* ---------------- DETAILS SECTION ---------------- */

        .details {{
            flex: 1;
            height: 34.5mm;
            box-sizing: border-box;
            padding: 1mm 0 1mm 1mm;

            display: flex;
            flex-direction: column;
            justify-content: space-between;

            font-size: 10px;
            line-height: 1.3;

            overflow: hidden;
            overflow-wrap: break-word;
        }}

        .details strong {{
            display: block;
            font-size: 13px;
            font-weight: bold;
            line-height: 1.15;
        }}

        .details div {{
            font-size: 10px;
            line-height: 1.3;
        }}

        .date-row {{
            font-size: 8px !important;
            white-space: normal;
            overflow-wrap: anywhere;
        }}

        </style>

        </head>

        <body>

            <!-- LAB SAMPLE LABEL -->

            {generate_label("Lab Sample Label")}

            <!-- RETAINING LABEL -->

            {generate_label("Retaining Label")}

        </body>
        </html>
        """

        # ---------------- PDF GENERATE ----------------

        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=".pdf"
        ) as temp:

            temp_path = temp.name

        try:

            HTML(
                string=html_content,
                base_url=settings.BASE_DIR
            ).write_pdf(
                temp_path,
                stylesheets=[
                    CSS(
                        string="""
                        @page {
                            size: 100mm 37.5mm;
                            margin: 0;
                        }
                        """
                    )
                ]
            )

            # ---------------- ROTATE PDF ----------------

            reader = PdfReader(temp_path)
            writer = PdfWriter()

            for page in reader.pages:

                page.rotate(90)
                writer.add_page(page)

            output = BytesIO()

            writer.write(output)
            output.seek(0)

        finally:

            if os.path.exists(temp_path):
                os.remove(temp_path)

        # ---------------- RESPONSE ----------------

        response = HttpResponse(
            output.read(),
            content_type="application/pdf"
        )

        filename = f"sample_{entry.id}_ticket.pdf"

        response["Content-Disposition"] = (
            f'attachment; filename="{filename}"'
            if download == "true"
            else f'inline; filename="{filename}"'
        )

        return response


from .models import DynamicFormEntry, Product 
class DynamicFormEntryQCReportPDFView(APIView):

    def get_template_config(self, status):
        configs = {
            "initiated": {
                "title": "Sample Label Template",
                "doc_no": "BC-GRC-IMS-SOP-25-F-01",
                "color": "transparent",
            },
            "release": {
                "title": "Released Label Template",
                "doc_no": "BC-GRC-IMS-SOP-25-F-02",
                "color": "transparent",
            },
            "rejected": {
                "title": "Rejected Label Template",
                "doc_no": "BC-GRC-IMS-SOP-25-F-03",
                "color": "transparent",
            },
            "hold": {
                "title": "Hold Label Template",
                "doc_no": "BC-GRC-IMS-SOP-25-F-04",
                "color": "transparent",
            },
            "in_progress": {
                "title": "Sampled Label Template",
                "doc_no": "BC-GRC-IMS-SOP-25-F-07",
                "color": "transparent",
            },
        }

        return configs.get(
            status,
            {
                "title": "Sample Label Template",
                "doc_no": "BC-GRC-IMS-SOP-25-F-05",
                "color": "transparent",
            },
        )

    def get(self, request):
        sample_id = request.query_params.get("sample_id")
        status_param = request.query_params.get("status")
        quantity = request.query_params.get("quantity") 

        if not sample_id:
            return Response({"error": "sample_id required"}, status=400)

        entry = get_object_or_404(DynamicFormEntry, id=sample_id)

        current_status = status_param if status_param else entry.status
        config = self.get_template_config(current_status)

        # Get user and timestamp for the sample's actual current status
        history = (
            models.StatusHistory.objects
            .filter(
                entry=entry,
                new_status=entry.status
            )
            .select_related("updated_by")
            .order_by("-updated_at")
            .first()
        )

        if history:
            user = history.updated_by

            changed_by = (
                user.name
                if user else "---"
            )

            changed_at = timezone.localtime(
                history.updated_at
            ).strftime("%d-%m-%Y %I:%M %p")

            sign_by_date = f"{changed_by} / {changed_at}"
        else:
            sign_by_date = "---"

        
        if current_status in ["rejected", "hold"]:
            page_width = "10.1cm"
            page_height = "10.1cm"
        else:
            page_width = "15.2cm"
            page_height = "15.2cm"

        data = entry.data or {}

        product_display_name = "---"
        sample_quantity = "---"
        product_id = data.get("Product")
        if product_id:
            try:
                product = Product.objects.get(id=product_id)

                product_display_name = product.name
                sample_quantity = product.sample_quantity or "---"

            except (Product.DoesNotExist, ValueError):
                product_display_name = getattr(
                    getattr(entry, "form", None),
                    "sample_name",
                    "---"
                )

        mfg_date = (data.get("Manufacturing Date") or "---").split("T")[0]
        exp_date = (data.get("Expiry Date") or "---").split("T")[0]

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">

            <style>

                @page {{
                    size: {page_width} {page_height};
                    margin: 0;
                }}

                html {{
                    width: {page_width};
                    height: {page_height};
                    margin: 0;
                    padding: 0;
                }}

                body {{
                    width: {page_width};
                    height: {page_height};
                    margin: 0;
                    padding: 0;
                    font-family: Arial, sans-serif;
                }}

                .label-outer-box {{
                    width: 100%;
                    height: 100%;
                    box-sizing: border-box;

                    border: 2px solid #5599FF;
                    border-radius: 18px;

                    background-color: {config["color"]};
                    color: black;

                    padding: 12mm;

                    display: flex;
                    flex-direction: column;
                    justify-content: space-between;
                }}

                .label-title {{
                    text-align: center;
                    font-size: 18px;
                    font-weight: bold;
                    text-decoration: underline;
                    margin-bottom: 20px;
                }}

                .data-row {{
                    display: flex;
                    align-items: baseline;
                    margin-bottom: 14px;
                    font-size: 13px;
                }}

                .data-label {{
                    width: 120px;
                    font-weight: bold;
                    flex-shrink: 0;
                }}

                .data-value {{
                    flex: 1;
                    border-bottom: 1px solid black;
                    min-height: 18px;
                    padding-left: 8px;
                    word-break: break-word;
                }}

                .footer {{
                    text-align: right;
                    font-size: 10px;
                    font-weight: bold;
                    margin-top: 10px;
                }}

            </style>
        </head>

        <body>

            <div class="label-outer-box">

                <div>

                    <div class="label-title">
                        {config["title"].replace(" Template", "")}
                    </div>

                    <div class="data-row">
                        <span class="data-label">Product name:</span>
                        <span class="data-value">{product_display_name}</span>
                    </div>

                    <div class="data-row">
                        <span class="data-label">Batch number:</span>
                        <span class="data-value">{data.get("Batch Number") or "---"}</span>
                    </div>

                    <div class="data-row">
                        <span class="data-label">Mfg. Date:</span>
                        <span class="data-value">{mfg_date}</span>
                    </div>

                    <div class="data-row">
                        <span class="data-label">Exp. Date:</span>
                        <span class="data-value">{exp_date}</span>
                    </div>

                    <div class="data-row">
                        <span class="data-label">Sample Quantity:</span>
                        <span class="data-value">{sample_quantity}</span>
                    </div>

                    <div class="data-row" style="margin-top:30px;">
                        <span class="data-label">Sign by/date:</span>
                        <span class="data-value">{sign_by_date}</span>
                    </div>

                </div>

                <div class="footer">
                    {config["doc_no"]}
                </div>

            </div>

        </body>
        </html>
        """

        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as temp:
            temp_path = temp.name

        HTML(string=html_content).write_pdf(temp_path)

        with open(temp_path, "rb") as f:
            pdf = f.read()

        os.remove(temp_path)

        response = HttpResponse(pdf, content_type="application/pdf")
        filename = f'QC_Report_{entry.sample_text_id}.pdf'
        response["Content-Disposition"] = f'inline; filename="{filename}"'

        return response

        
class GeneratedReportViewSet(ReadOptimizedViewSetMixin, viewsets.ModelViewSet, ExcelExportMixin):
    read_select_related = ('sample', 'template')
    """
    API endpoint to view or edit generated reports
    """
    queryset = models.GeneratedReport.objects.all().order_by("-created_at")
    serializer_class = GeneratedReportSerializer
    pagination_class = CustomPageNumberPagination
    filter_backends = [GenericSearchFilter]

class InvestigationViewSet(viewsets.ModelViewSet, ExcelExportMixin):
    queryset = models.Investigation.objects.all().order_by("-rejected_at")
    serializer_class = InvestigationSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    pagination_class = CustomPageNumberPagination
    

    def get_queryset(self):
        """
        Optionally filter by sample_id using query param:
        /api/investigations/?sample_id=1
        """
        qs = super().get_queryset()
        sample_id = self.request.query_params.get("sample_id")
        if sample_id:
            qs = qs.filter(sample_id=sample_id)
        return qs

    # -----------------------------
    # Accept / Not Accept Investigation
    # -----------------------------
    @action(detail=True, methods=["post"])
    def accept(self, request, pk=None):
        """
        POST /api/investigations/{id}/accept/
        Body: {"is_accepted": true|false, "remarks": "optional"}
        Records whether the investigation was accepted, by whom and when.
        """
        investigation = self.get_object()

        is_accepted = request.data.get("is_accepted")
        if isinstance(is_accepted, str):
            is_accepted = {"true": True, "false": False}.get(is_accepted.lower())
        if not isinstance(is_accepted, bool):
            return Response({"error": "is_accepted must be true or false"}, status=status.HTTP_400_BAD_REQUEST)

        investigation.acceptance_status = "accepted" if is_accepted else "not_accepted"
        investigation.accepted_by = request.user
        investigation.accepted_at = timezone.now()
        investigation.acceptance_remarks = request.data.get("remarks")
        investigation.save(update_fields=["acceptance_status", "accepted_by", "accepted_at", "acceptance_remarks"])

        return Response(self.get_serializer(investigation).data)

    # -----------------------------
    # Generate Follow-up Sample
    # -----------------------------
    @action(detail=True, methods=["post"])
    def generate_followup_sample(self, request, pk=None):
        """
        Create a follow-up sample from this investigation.
        Copies sample info from original sample, no analyses added.
        """
        try:
            investigation = self.get_object()
        except models.Investigation.DoesNotExist:
            return Response({"error": "Investigation not found"}, status=status.HTTP_404_NOT_FOUND)

        original_sample = investigation.sample

        # Create follow-up sample
        followup_sample = DynamicFormEntry.objects.create(
            form=original_sample.form,
            data=original_sample.data,
            status="initiated",
            logged_by=request.user,
            is_followup=True,
            parent_sample=original_sample
        )

        # Copy user_groups from original sample
        followup_sample.user_groups.set(original_sample.user_groups.all())
        followup_sample.save()

        return Response({
            "message": "Follow-up sample created successfully",
            "followup_sample_id": followup_sample.id,
            "sample_text_id": followup_sample.sample_text_id,
            "parent_sample_id": original_sample.id
        })



class PreparationViewSet(ReadOptimizedViewSetMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return ["reports", "attachments"]

    queryset = models.Preparation.objects.all().order_by("-created_at")
    serializer_class = PreparationSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    pagination_class = CustomPageNumberPagination

    def get_serializer_context(self):
        return {"request": self.request}

    from rest_framework.exceptions import ValidationError

    @action(detail=True, methods=["post"])
    def add_nicotine(self, request, pk=None):
        preparation = self.get_object()

        incoming_type = request.data.get("prep_type")

        existing_report = preparation.reports.first()

        if existing_report:
            if existing_report.prep_type != incoming_type:
                raise ValidationError({
                    "prep_type": f"It must be '{existing_report.get_prep_type_display()}'"
                })

        serializer = NicotineAssayReportSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(preparation=preparation)

        return Response({
            "message": "New nicotine added. Old automatically expired."
        })

    @action(detail=False, methods=["get"])
    def prep_type_choices(self, request):
        values = Value.objects.filter(
            list__name="MAIN_PREPARATION_CHOICES"
        ).values_list("value", flat=True)

        return Response(list(values))


class PreparationLabelPDFView(APIView):
    """
    GET /api/preparations/label-pdf/?prep_id=&download=true
    """

    def get(self, request):
        prep_id = request.query_params.get("prep_id")
        download = request.query_params.get("download")

        if not prep_id:
            return Response({"error": "prep_id required"}, status=400)

        # ✅ Get parent preparation
        prep = get_object_or_404(models.Preparation, prep_id=prep_id)

        # ✅ Get latest nicotine assay
        latest_nicotine = prep.reports.order_by("-created_at").first()

        if not latest_nicotine:
            return Response(
                {"error": "No nicotine assay found for this preparation"},
                status=404
            )

        # ---------------- QR CODE ----------------
        qr_url = f"{settings.FRONTEND_BASE_URL}/preparations/{prep.id}/edit"

        qr = qrcode.QRCode(box_size=3, border=1)
        qr.add_data(qr_url)
        qr.make(fit=True)

        img = qr.make_image(fill_color="black", back_color="white")

        buffer = BytesIO()
        img.save(buffer, format="PNG")
        qr_base64 = base64.b64encode(buffer.getvalue()).decode()
        buffer.close()

        # ---------------- DATA ----------------
        dop = latest_nicotine.created_at.strftime("%d-%m-%Y") if latest_nicotine.created_at else "-"
        doe = latest_nicotine.expiry_date.strftime("%d-%m-%Y") if latest_nicotine.expiry_date else "-"
        prepared_by = prep.prepared_by.name if prep.prepared_by else "N/A"

        # ---------------- HTML ----------------
        html_content = f"""
        <html>
        <head>
        <style>
        @page {{
            size: 100mm 37.5mm;
            margin: 0;
        }}

        body {{
            font-family: Arial;
            font-size:8px;
            margin:0;
            padding:0;
        }}

        .label {{
            width: 100mm;
            height: 37.5mm;
            box-sizing: border-box;

            display: flex;
            flex-direction: row;
            align-items: stretch;

            margin: 0;
            padding: 1.5mm;
            gap: 2mm;

            overflow: hidden;
        }}

        .qr {
            width: 30%;
            height: 34.5mm;

            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;

            flex-shrink: 0;
        }

        .details {
            width: 50%;
            line-height: 1.15;
            font-size: 10px;
            overflow: hidden;
        }

        .label-title {
            font-weight: bold;
            font-size: 9px;
        }

        .details strong {
            font-size: 12px !important;
        }
        </style>
        </head>

        <body>

        <div class="label">

        <div class="qr">
            <img src="data:image/png;base64,{qr_base64}" width="40" height="40"><br>
            <div class="label-title">Preparation Label</div>
        </div>

        <div class="details">
            <strong style="font-size:9px;">Preparation</strong><br/>
            <span>ID: {latest_nicotine.prep_id}</span><br/>
            <span>DOP: {dop}</span><br/>
            <span>DOE: {doe}</span><br/>
            <span>Prepared By: {prepared_by}</span><br/>
        </div>

        </div>

        </body>
        </html>
        """

        # ---------------- PDF ----------------
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as temp:
            temp_path = temp.name

        HTML(string=html_content).write_pdf(
            temp_path,
            stylesheets=[CSS(string="@page { size: 100mm 37.5mm; margin:0; }")]
        )

        with open(temp_path, "rb") as f:
            pdf = f.read()

        os.remove(temp_path)

        response = HttpResponse(pdf, content_type="application/pdf")

        filename = f"preparation_{latest_nicotine.prep_id}.pdf"

        response["Content-Disposition"] = (
            f'attachment; filename="{filename}"'
            if download
            else f'inline; filename="{filename}"'
        )

        return response

class TrainingViewSet(ReadOptimizedViewSetMixin, viewsets.ModelViewSet, ExcelExportMixin):
    def get_read_prefetches(self):
        return ["analyses", user_trainings_prefetch()]

    queryset = models.Training.objects.all()
    serializer_class = TrainingSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    pagination_class = CustomPageNumberPagination

    def get_queryset(self):
        user = self.request.user

        # Superadmin / Admin → full access
        if user.is_superuser or getattr(user, "role", None) == "Admin":
            return models.Training.objects.all()

        return models.Training.objects.filter(users=user).distinct()


class DocumentUploadView(APIView):
    parser_classes = [MultiPartParser]  # Accept file uploads

    def post(self, request):
        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response({"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST)

        # Save the file
        path = default_storage.save(f"training_attachments/{file_obj.name}", ContentFile(file_obj.read()))
        
        # Return relative path only
        return Response({"attachment": path}, status=status.HTTP_201_CREATED)


import traceback
class IncomingMaterialSampleInspectionViewSet(ReadOptimizedViewSetMixin, viewsets.ModelViewSet, ExcelExportMixin):
    read_select_related = ('material',)
    def get_read_prefetches(self):
        return [inspection_samples_prefetch()]

    queryset = models.IncomingMaterialSampleInspection.objects.all()
    serializer_class = IncomingMaterialSampleInspectionSerializer
    pagination_class = CustomPageNumberPagination
    permission_classes = [IsAuthenticated, HasModulePermission]

    def perform_create(self, serializer):
        inspection = serializer.save(
            checked_by=self.request.user.name,
            checked_sign_date=timezone.now().date(),
        )
        

        process_inspection(
            inspection,
            self.request
        )

    def perform_update(self, serializer):
        inspection = serializer.save()

        process_inspection(
            inspection,
            self.request
        )
        create_inspection_updated_notification(inspection, self.request.user)

    def perform_destroy(self, instance):
        create_inspection_deleted_notification(instance, self.request.user)
        instance.delete()


    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        try:
            instance = self.get_object()

            if instance.approval_status == "approved":
                return Response(
                    {"error": "Inspection is already approved."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Only accepted/partial inspections can be approved
            if instance.decision not in ["accepted", "partial"]:
                return Response(
                    {
                        "error": "Inspection must be accepted completely or partially before approval."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            instance.approval_status = "approved"
            instance.approved_by = (
                request.user.name
            )
            instance.approved_sign_date = timezone.now().date()

            instance.save(update_fields=[
                "approval_status",
                "approved_by",
                "approved_sign_date",
            ])

            # Get sample created during create/update
            sample = models.DynamicFormEntry.objects.filter(
                inspection=instance
            ).first()

            if not sample:
                return Response(
                    {
                        "error": "No sample found for this inspection."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            report = generate_ims_report(request, sample.id)

            if report:
                instance.generated_report_url = report.pdf_url
                instance.save(update_fields=["generated_report_url"])

            return Response({
                "message": "Inspection approved successfully.",
                "inspection_sheet_no": instance.inspection_sheet_no,
                "decision": instance.decision,
                "approval_status": instance.approval_status,
                "approved_by": instance.approved_by,
                "approved_sign_date": instance.approved_sign_date,
                "generated_report_url": instance.generated_report_url,
            })

        except Exception:
            traceback.print_exc()
            raise

from django.db.models import Q
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from django.db.models import Q, Avg, Count, Min, Max
from datetime import datetime,time

class ControlChartAPIView(APIView):

    def get(self, request):

        # ==========================================================
        # QUERY PARAMETERS
        # ==========================================================

        product_id = request.GET.get("product_id")
        analysis_id = request.GET.get("analysis_id")
        sample_component_id = request.GET.get("sample_component_id")

        # OPTIONAL
        start_date = request.GET.get("start_date")
        end_date = request.GET.get("end_date")

        # ==========================================================
        # REQUIRED PARAMETER VALIDATION
        # ==========================================================

        if not product_id:
            return Response(
                {"detail": "product_id is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not analysis_id:
            return Response(
                {"detail": "analysis_id is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not sample_component_id:
            return Response(
                {"detail": "sample_component_id is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ==========================================================
        # OPTIONAL DATE VALIDATION
        #
        # Expected format:
        # YYYY-MM-DD
        #
        # Examples:
        #
        # No dates:
        # ?product_id=297&analysis_id=380&sample_component_id=46884
        #
        # Both:
        # &start_date=2026-08-03&end_date=2026-08-03
        #
        # Only start:
        # &start_date=2026-08-03
        #
        # Only end:
        # &end_date=2026-08-03
        # ==========================================================

        start_datetime = None
        end_datetime = None

        # ----------------------------------------------------------
        # START DATE
        # ----------------------------------------------------------

        if start_date:

            try:
                start_datetime = datetime.strptime(
                    start_date,
                    "%Y-%m-%d"
                )

            except ValueError:
                return Response(
                    {
                        "detail": (
                            "Invalid start_date format. "
                            "Use YYYY-MM-DD."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

        # ----------------------------------------------------------
        # END DATE
        # ----------------------------------------------------------

        if end_date:

            try:
                end_datetime = datetime.combine(
                    datetime.strptime(
                        end_date,
                        "%Y-%m-%d"
                    ).date(),
                    time(
                        23,
                        59,
                        59,
                        999999
                    )
                )

            except ValueError:
                return Response(
                    {
                        "detail": (
                            "Invalid end_date format. "
                            "Use YYYY-MM-DD."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

        # ==========================================================
        # DATE RANGE VALIDATION
        #
        # Only validate if BOTH dates are provided.
        # ==========================================================

        if (
            start_datetime is not None
            and end_datetime is not None
            and start_datetime > end_datetime
        ):
            return Response(
                {
                    "detail": (
                        "start_date cannot be greater than end_date."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ==========================================================
        # PRODUCT
        # ==========================================================

        product = (
            models.Product.objects
            .filter(id=product_id)
            .first()
        )

        if not product:
            return Response(
                {"detail": "Product not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        # ==========================================================
        # ANALYSIS
        # ==========================================================

        analysis = (
            models.Analysis.objects
            .filter(id=analysis_id)
            .first()
        )

        if not analysis:
            return Response(
                {"detail": "Analysis not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        # ==========================================================
        # SELECTED SAMPLE COMPONENT
        #
        # Used to get:
        #
        # - component
        # - unit
        # - minimum
        # - maximum
        #
        # Historical results are NOT restricted to this exact
        # sample_component_id.
        #
        # Every entry can have its own SampleComponent record.
        # ==========================================================

        sample_component = (
            models.SampleComponent.objects
            .select_related(
                "component",
                "unit",
            )
            .filter(
                id=sample_component_id
            )
            .first()
        )

        if not sample_component:
            return Response(
                {"detail": "Sample Component not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        # ==========================================================
        # COMPONENT
        # ==========================================================

        component_id = sample_component.component_id

        if not component_id:
            return Response(
                {
                    "detail": (
                        "Selected Sample Component has no component."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        component = sample_component.component

        # ==========================================================
        # MINIMUM / MAXIMUM
        #
        # Prefer SampleComponent override.
        # Otherwise use Component specification.
        # ==========================================================

        minimum = (
            sample_component.minimum
            if sample_component.minimum is not None
            else (
                component.minimum
                if component
                else None
            )
        )

        maximum = (
            sample_component.maximum
            if sample_component.maximum is not None
            else (
                component.maximum
                if component
                else None
            )
        )

        # ==========================================================
        # HISTORICAL RESULTS QUERY
        #
        # Match:
        #
        # Same Product
        # +
        # Same Analysis
        # +
        # Same Component
        #
        # Date filter is applied ONLY when provided.
        #
        # IMPORTANT:
        # We do NOT filter using selected sample_component_id.
        # ==========================================================

        results_query = (
            models.ComponentResult.objects
            .filter(
                numeric_value__isnull=False,

                # Same component
                sample_component__component_id=component_id,

                # Same analysis
                sample_component__entry_analysis__analysis_id=analysis_id,
            )
            .filter(

                # --------------------------------------------------
                # PRODUCT JSON VALUE TYPE SAFETY
                # --------------------------------------------------

                Q(entry__data__Product=product.id)
                |
                Q(entry__data__Product=str(product.id))

                |

                Q(entry__data__product=product.id)
                |
                Q(entry__data__product=str(product.id))

                |

                Q(entry__data__US_Product=product.id)
                |
                Q(entry__data__US_Product=str(product.id))

                |

                Q(entry__data__USProduct=product.id)
                |
                Q(entry__data__USProduct=str(product.id))
            )
        )

        # ==========================================================
        # OPTIONAL START DATE FILTER
        # ==========================================================

        if start_datetime is not None:

            results_query = results_query.filter(
                created_at__gte=start_datetime
            )

        # ==========================================================
        # OPTIONAL END DATE FILTER
        # ==========================================================

        if end_datetime is not None:

            results_query = results_query.filter(
                created_at__lte=end_datetime
            )

        # ==========================================================
        # ORDER RESULTS
        # ==========================================================

        results = (
            results_query
            .select_related(
                "entry",
                "sample_component",
                "sample_component__component",
                "sample_component__unit",
                "sample_component__entry_analysis",
                "sample_component__entry_analysis__analysis",
            )
            .order_by("created_at")
        )

        # ==========================================================
        # CHART DATA
        # ==========================================================

        labels = []
        values = []
        min_line = []
        max_line = []

        for result in results:

            labels.append(
                result.created_at.strftime(
                    "%Y-%m-%d %H:%M"
                )
            )

            values.append(
                result.numeric_value
            )

            min_line.append(
                minimum
            )

            max_line.append(
                maximum
            )

        # ==========================================================
        # AGGREGATES
        # ==========================================================

        aggregate_data = results_query.aggregate(
            average=Avg("numeric_value"),
            count=Count("id"),
            minimum_value=Min("numeric_value"),
            maximum_value=Max("numeric_value"),
        )

        average = aggregate_data["average"]

        # ==========================================================
        # COMPONENT NAME
        # ==========================================================

        component_name = (
            sample_component.name
            or component.name
            if component
            else sample_component.name
        )

        # ==========================================================
        # UNIT
        # ==========================================================

        unit_data = None

        if sample_component.unit:

            unit_data = {
                "id": sample_component.unit.id,
                "name": sample_component.unit.name,
                "symbol": sample_component.unit.symbol,
            }

        elif component and component.unit:

            unit_data = {
                "id": component.unit.id,
                "name": component.unit.name,
                "symbol": component.unit.symbol,
            }

        # ==========================================================
        # RESPONSE
        # ==========================================================

        return Response({

            # ======================================================
            # PRODUCT
            # ======================================================

            "product": {
                "id": product.id,
                "name": product.name,
            },

            # ======================================================
            # ANALYSIS
            # ======================================================

            "analysis": {
                "id": analysis.id,
                "name": analysis.name,
                "alias_name": analysis.alias_name,
            },

            # ======================================================
            # DATE RANGE
            #
            # These remain null when not supplied.
            # ======================================================

            "date_range": {
                "start_date": start_date,
                "end_date": end_date,
            },

            # ======================================================
            # COMPONENT
            # ======================================================

            "sample_component_id": sample_component.id,

            "component_id": component_id,

            "component_name": component_name,

            # ======================================================
            # UNIT
            # ======================================================

            "unit": unit_data,

            # ======================================================
            # SPECIFICATION LIMITS
            # ======================================================

            "minimum": minimum,

            "maximum": maximum,

            # ======================================================
            # AGGREGATE INFORMATION
            # ======================================================

            "aggregate": {

                "count": aggregate_data["count"],

                "average": (
                    round(average, 2)
                    if average is not None
                    else None
                ),

                "minimum_value": (
                    aggregate_data["minimum_value"]
                ),

                "maximum_value": (
                    aggregate_data["maximum_value"]
                ),
            },

            # ======================================================
            # CHART
            # ======================================================

            "labels": labels,

            "values": values,

            "min_line": min_line,

            "max_line": max_line,
        })


class ControlChartProductsAPIView(APIView):

    def get(self, request):

        product_type = request.GET.get("product_type")

        if not product_type:
            return Response(
                {"detail": "product_type is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        products = (
            models.Product.objects
            .filter(
                product_type=product_type,
                is_deleted=False,
            )
            .order_by("name")
        )

        return Response({
            "product_type": product_type,
            "products": [
                {
                    "id": product.id,
                    "name": product.name,
                }
                for product in products
            ]
        })

class ControlChartAnalysesAPIView(APIView):

    def get(self, request):

        product_id = request.GET.get("product_id")

        if not product_id:
            return Response(
                {"detail": "product_id is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        product = (
            models.Product.objects
            .filter(
                id=product_id,
                is_deleted=False,
            )
            .first()
        )

        if not product:
            return Response(
                {"detail": "Product not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        analyses = (
            models.Analysis.objects
            .filter(
                id__in=(
                    models.ProductSamplingGradeAnalysis.objects
                    .filter(
                        product_sampling_grade__product_id=product_id
                    )
                    .values_list("analysis_id", flat=True)
                ),
                is_deleted=False,
            )
            .distinct()
            .order_by("name")
        )

        return Response({

            "product": {
                "id": product.id,
                "name": product.name,
            },

            "analyses": [
                {
                    "id": analysis.id,
                    "name": analysis.name,
                    "alias_name": analysis.alias_name,
                }
                for analysis in analyses
            ]
        })

class ControlChartComponentsAPIView(APIView):

    def get(self, request):

        product_id = request.GET.get("product_id")
        analysis_id = request.GET.get("analysis_id")

        if not product_id:
            return Response(
                {"detail": "product_id is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not analysis_id:
            return Response(
                {"detail": "analysis_id is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ==========================================================
        # PRODUCT
        # ==========================================================

        product = (
            models.Product.objects
            .filter(
                id=product_id,
                is_deleted=False,
            )
            .first()
        )

        if not product:
            return Response(
                {"detail": "Product not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        # ==========================================================
        # ANALYSIS
        # ==========================================================

        analysis = (
            models.Analysis.objects
            .filter(
                id=analysis_id,
                is_deleted=False,
            )
            .first()
        )

        if not analysis:
            return Response(
                {"detail": "Analysis not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        # ==========================================================
        # PRODUCT + ANALYSIS
        # ==========================================================

        psga = (
            models.ProductSamplingGradeAnalysis.objects
            .filter(
                product_sampling_grade__product_id=product_id,
                analysis_id=analysis_id,
            )
            .prefetch_related(
                "sample_components",
                "sample_components__component",
                "sample_components__unit",
            )
            .first()
        )

        if not psga:
            return Response({
                "product": {
                    "id": product.id,
                    "name": product.name,
                },

                "analysis": {
                    "id": analysis.id,
                    "name": analysis.name,
                },

                "components": [],
            })

        components = []

        for sc in psga.sample_components.all():

            component = sc.component

            minimum = (
                sc.minimum
                if sc.minimum is not None
                else (
                    component.minimum
                    if component
                    else None
                )
            )

            maximum = (
                sc.maximum
                if sc.maximum is not None
                else (
                    component.maximum
                    if component
                    else None
                )
            )

            components.append({

                "sample_component_id": sc.id,

                "component_id": (
                    component.id
                    if component
                    else None
                ),

                "component_name": (
                    sc.name
                    or (
                        component.name
                        if component
                        else None
                    )
                ),

                "type": (
                    sc.type
                    or (
                        component.type
                        if component
                        else None
                    )
                ),

                "unit": (
                    {
                        "id": sc.unit.id,
                        "name": sc.unit.name,
                        "symbol": sc.unit.symbol,
                    }
                    if sc.unit
                    else (
                        {
                            "id": component.unit.id,
                            "name": component.unit.name,
                            "symbol": component.unit.symbol,
                        }
                        if component and component.unit
                        else None
                    )
                ),

                "minimum": minimum,

                "maximum": maximum,

                "decimal_places": (
                    sc.decimal_places
                    if sc.decimal_places is not None
                    else (
                        component.decimal_places
                        if component
                        else None
                    )
                ),

                "acceptance_criteria": (
                    sc.acceptance_criteria
                    or (
                        component.acceptance_criteria
                        if component
                        else None
                    )
                ),
            })

        return Response({

            "product": {
                "id": product.id,
                "name": product.name,
            },

            "analysis": {
                "id": analysis.id,
                "name": analysis.name,
                "alias_name": analysis.alias_name,
            },

            "components": components,
        }) 

class AttachmentUploadView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        file = request.FILES.get("file")

        if not file:
            return Response({"error": "file required"}, status=400)

        attachment = models.PreparationAttachment.objects.create(
            file=file
        )

        return Response({
            "id": attachment.id,
            "path": attachment.file.name 
        })



import re
import base64
import requests
import xml.etree.ElementTree as ET

import requests

from django.conf import settings
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

class FetchBatchView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    required_permission_module = "app_dynamicformentry"
    required_permission_action = "fetch_batch"

    def get(self, request):
        batch_number = request.GET.get("batchNumber", "").strip()

        if not batch_number:
            return Response(
                {
                    "success": False,
                    "message": "batchNumber parameter is required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        config = settings.ORACLE_FSCM_CONFIG

        url = (
            f"{config['BASE_URL']}"
            "/fscmRestApi/resources/11.13.18.05/inventoryItemLots"
        )

        params = {
            "q": f"LotNumber={batch_number}",
            "onlyData": "true",
            "fields": (
                "OrganizationCode,"
                "InventoryItemId,"
                "ItemNumber,"
                "ItemDescription,"
                "LotNumber,"
                "ActiveLot,"
                "StatusCode,"
                "OriginationDate,"
                "ExpirationDate"
            ),
        }

        try:
            response = requests.get(
                url,
                params=params,
                auth=(config["USER"], config["PASSWORD"]),
                timeout=30,
            )

            if response.status_code != 200:
                return Response(
                    {
                        "success": False,
                        "message": "Oracle API request failed.",
                        "oracle_status": response.status_code,
                        "oracle_response": response.text,
                    },
                    status=status.HTTP_502_BAD_GATEWAY,
                )

            oracle_data = response.json()
            items = oracle_data.get("items", [])

            if not items:
                return Response(
                    {
                        "success": False,
                        "message": "Batch not found.",
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )

            # ---------------------------------------------------------
            # Get all Oracle ItemNumbers
            # ---------------------------------------------------------
            item_numbers = {
                item.get("ItemNumber")
                for item in items
                if item.get("ItemNumber")
            }

            # ---------------------------------------------------------
            # Match Oracle ItemNumber with LIMS Product.erp_code
            # ---------------------------------------------------------
            products = models.Product.objects.filter(
                erp_code__in=item_numbers
            )

            # ERP Code -> Product
            product_map = {
                product.erp_code: product
                for product in products
            }

            # ---------------------------------------------------------
            # Get "Product Types" List
            # ---------------------------------------------------------
            product_type_list = models.List.objects.filter(
                name="Product Types"
            ).first()

            # Value.value -> Value.id
            product_type_map = {}

            if product_type_list:
                product_type_map = {
                    value.value: value.id
                    for value in product_type_list.values.all()
                }

            # ---------------------------------------------------------
            # Use only the first Oracle instance
            # ---------------------------------------------------------
            item = items[0]

            item_number = item.get("ItemNumber")

            product = product_map.get(item_number)

            # Product choice display name
            product_type_name = (
                product.get_product_type_display()
                if product
                else ""
            )

            # Find matching Value.id from Product Types list
            product_type_id = product_type_map.get(
                product_type_name
            )

            # ---------------------------------------------------------
            # Final Response Data
            # ---------------------------------------------------------
            data = {
                "batch_number": item.get("LotNumber"),
                "item_number": item_number,

                "item_description": (
                    product.name
                    if product
                    else ""
                ),

                "product_id": (
                    product.id
                    if product
                    else None
                ),

                "product_type_id": product_type_id,

                "product_type_name": product_type_name,

                "origination_date": item.get("OriginationDate"),
                "expiry_date": item.get("ExpirationDate"),
            }

            return Response(
                {
                    "success": True,
                    "data": data,
                },
                status=status.HTTP_200_OK,
            )

        except requests.exceptions.Timeout:
            return Response(
                {
                    "success": False,
                    "message": "Oracle service timed out.",
                },
                status=status.HTTP_504_GATEWAY_TIMEOUT,
            )

        except requests.exceptions.RequestException as exc:
            return Response(
                {
                    "success": False,
                    "message": f"Oracle connection error: {str(exc)}",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        except ValueError:
            return Response(
                {
                    "success": False,
                    "message": "Invalid response received from Oracle.",
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        except Exception as exc:
            return Response(
                {
                    "success": False,
                    "message": f"Internal Server Error: {str(exc)}",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        
               
import pandas as pd
from django.http import JsonResponse
from app.utility import process_excel_file
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt


@method_decorator(csrf_exempt, name="dispatch")
class ExcelSampleUploadView(APIView):

    def post(self, request, form_id):

        file = request.FILES.get("file")

        if not file:
            return JsonResponse({"error": "Excel file is required"}, status=400)

        sample_form = get_object_or_404(models.SampleForm, id=form_id)

        try:
            with transaction.atomic():
                result = process_excel_file(file, request.user, sample_form)

            return JsonResponse({
                "message": "File processed successfully",
                "data": result
            }, status=201)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)


def normalize(value):
    if not value:
        return ""

    value = value.lower().strip()

    return re.sub(r"[^a-z0-9]", "", value)

class SampleAnalysisResultViewSet(viewsets.ModelViewSet):
    queryset = models.SampleAnalysisResult.objects.all().order_by("-created_at")
    serializer_class = SampleAnalysisResultSerializer
    permission_classes = [IsAuthenticated, HasModulePermission]
    pagination_class = CustomPageNumberPagination

    @staticmethod
    def _log_review(results, new_status, user):
        """queryset.update() bypasses signals -> log each result explicitly."""
        for result_id, old_status in results.values_list("id", "status"):
            log_activity(
                user=user,
                action="status_change",
                model_name="SampleAnalysisResult",
                object_id=result_id,
                description=(
                    f"SampleAnalysisResult #{result_id} status changed: "
                    f"{old_status} -> {new_status}"
                ),
                changes={
                    "old": {"status": old_status},
                    "new": {"status": new_status},
                },
                extra={"reviewed_by": user.id},
                on_commit=True,
            )

    @action(detail=True, methods=["post"], url_path="review")
    def review(self, request, pk=None):

        serializer = SampleApprovalSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        action = serializer.validated_data["action"]

        try:
            record = models.SampleAnalysisResult.objects.get(pk=pk)
        except models.SampleAnalysisResult.DoesNotExist:
            return Response(
                {"detail": "SampleAnalysisResult not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Instrument Sample ID / Batch Number
        sample_id = str(record.sample_id)

        # All analyses of this sample
        sample_results = models.SampleAnalysisResult.objects.filter(
            sample_id=sample_id
        )

        # -------------------------
        # Reject
        # -------------------------
        if action == "reject":

            self._log_review(sample_results, "rejected", request.user)
            sample_results.update(
                status="rejected",
                reviewed_by=request.user,
            )

            return Response(
                {
                    "message": "Sample rejected successfully.",
                    "sample_id": sample_id,
                    "total_results": sample_results.count(),
                }
            )

        # -------------------------
        # Approve
        # -------------------------

        entry = None

        # First try PostgreSQL JSON lookup
        try:
            entry = DynamicFormEntry.objects.get(
                data__contains={
                    "Batch Number": sample_id,
                }
            )

        except NotSupportedError:
            for obj in DynamicFormEntry.objects.all():
                if (
                    isinstance(obj.data, dict)
                    and str(obj.data.get("Batch Number")) == sample_id
                ):
                    entry = obj
                    break

        except DynamicFormEntry.DoesNotExist:
            pass

        except DynamicFormEntry.MultipleObjectsReturned:
            return Response(
                {
                    "detail": (
                        f"Multiple DynamicFormEntry records found "
                        f"for Batch Number '{sample_id}'."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if entry is None:
            return Response(
                {
                    "detail": (
                        f"DynamicFormEntry not found for "
                        f"Batch Number '{sample_id}'."
                    )
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        component_results = (
            models.ComponentResult.objects.filter(entry=entry)
            .select_related("sample_component")
        )

        component_map = {}

        for component in component_results:
            component_name = normalize(component.sample_component.name)
            component_map[component_name] = component

        updated = 0

        with transaction.atomic():

            for instrument in sample_results:

                analysis_name = normalize(instrument.analysis_name)

                component = component_map.get(analysis_name)

                if not component:
                    continue

                component.value = instrument.result

                try:
                    component.numeric_value = float(instrument.result)
                except (ValueError, TypeError):
                    component.numeric_value = None

                component.save(
                    update_fields=[
                        "value",
                        "numeric_value",
                    ]
                )

                updated += 1

            self._log_review(sample_results, "approved", request.user)
            sample_results.update(
                status="approved",
                reviewed_by=request.user,
            )

        return Response(
            {
                "message": "Sample approved successfully.",
                "sample_id": sample_id,
                "matched_components": updated,
                "total_results": sample_results.count(),
            },
            status=status.HTTP_200_OK,
        )

    

class ComponentResultDocumentView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    parser_classes = [MultiPartParser, FormParser]

    MAX_FILE_SIZE = 15 * 1024 * 1024
    ALLOWED_TYPES = {
        "image/jpeg",
        "image/png",
        "application/pdf",
        "text/plain",
    }

    def get(self, request, result_id):
        result = get_object_or_404(
            models.ComponentResult,
            pk=result_id
        )

        documents = result.documents.all()

        serializer = ComponentResultDocumentSerializer(
            documents,
            many=True,
            context={"request": request}
        )

        return Response({
            "result_id": result.id,
            "documents": serializer.data
        })

    
    import logging
    import time

    logger = logging.getLogger(__name__)

    def post(self, request, result_id):
        start = time_module.time()
        logger.warning("DOCUMENT UPLOAD: Request received")

        result = get_object_or_404(
            models.ComponentResult,
            pk=result_id
        )
        logger.warning("DOCUMENT UPLOAD: Result fetched in %.2fs", time_module.time() - start)

        image = request.FILES.get("document")

        if not image:
            return Response(
                {"error": "document is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        logger.warning(
            "DOCUMENT UPLOAD: File received: %s, size=%s",
            image.name, image.size
        )

        if image.size > self.MAX_FILE_SIZE:
            return Response(
                {"error": "Maximum file size is 15 MB"},
                status=status.HTTP_400_BAD_REQUEST
            )

        if image.content_type not in self.ALLOWED_TYPES:
            return Response(
                {"error": "Only JPEG, PNG, PDF, and TXT files are allowed"},
                status=status.HTTP_400_BAD_REQUEST
            )

        logger.warning("DOCUMENT UPLOAD: Before database/storage save")

        instance = models.ComponentResultDocument.objects.create(
            result=result,
            document=image,
            note=request.data.get("note", ""),
            captured_by=request.user
        )

        logger.warning(
            "DOCUMENT UPLOAD: Save completed in %.2fs",
            time_module.time() - start
        )

        serializer = ComponentResultDocumentSerializer(
            instance,
            context={"request": request}
        )

        logger.warning("DOCUMENT UPLOAD: Before response serialization")
        data = serializer.data
        logger.warning("DOCUMENT UPLOAD: Serialization completed")

        return Response(
            {
                "message": "Document saved successfully",
                "document": data
            },
            status=status.HTTP_201_CREATED
        )


class ComponentResultDocumentDeleteView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]

    def delete(self, request, document_id):
        document = get_object_or_404(
            models.ComponentResultDocument,
            pk=document_id
        )

        # Add your result-level access and delete permission checks here.
        document.delete()

        return Response(
            {"message": "Document deleted successfully"},
            status=status.HTTP_200_OK
        )



from django.db.models import Q, Exists, OuterRef
from app.models import Notification, NotificationRead, Permission


class NotificationListView(generics.ListAPIView):
    serializer_class = NotificationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user

        # Permissions from all roles assigned to this user.
        user_permissions = Permission.objects.filter(
            role__users=user
        ).values_list("module", "action").distinct()

        # Match exact module/action pairs to avoid accidental
        # cross-matching of different permissions.
        permission_filter = Q(pk__in=[])

        for module, action in user_permissions:
            permission_filter |= Q(
                required_module=module,
                required_action=action,
            )

        queryset = Notification.objects.filter(
            Q(audience="all")
            | Q(
                Q(audience="permission")
                & permission_filter
            )
        )

        # Per-user read status without creating one notification
        # row for every recipient.
        read_records = NotificationRead.objects.filter(
            notification_id=OuterRef("pk"),
            user=user,
        )

        queryset = queryset.annotate(
            is_read=Exists(read_records)
        )

        notification_type = self.request.query_params.get("type")
        is_read = self.request.query_params.get("is_read")

        if notification_type:
            queryset = queryset.filter(
                notification_type=notification_type
            )

        if is_read is not None:
            if is_read.lower() in ("true", "1"):
                queryset = queryset.filter(is_read=True)
            elif is_read.lower() in ("false", "0"):
                queryset = queryset.filter(is_read=False)

        return queryset.select_related("sample")


class MarkNotificationReadView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, notification_id):
        # Get notification
        notification = get_object_or_404(
            Notification,
            id=notification_id
        )

        # Check whether notification is visible to this user
        if notification.audience == "permission":
            has_permission = request.user.is_superuser or request.user.roles.filter(
                permissions__module=notification.required_module,
                permissions__action=notification.required_action,
            ).exists()

            if not has_permission:
                return Response(
                    {"error": "You do not have permission to access this notification."},
                    status=status.HTTP_403_FORBIDDEN
                )

        elif notification.audience != "all":
            return Response(
                {"error": "This notification is not available."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Create read record only if it does not already exist
        read_record, created = NotificationRead.objects.get_or_create(
            notification=notification,
            user=request.user,
        )

        return Response(
            {
                "message": (
                    "Notification marked as read."
                    if created
                    else "Notification is already marked as read."
                ),
                "notification_id": notification.id,
                "is_read": True,
                "read_at": read_record.read_at,
            },
            status=status.HTTP_200_OK
        )



