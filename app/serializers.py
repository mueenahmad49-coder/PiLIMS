from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from rest_framework.authtoken.models import Token
from app import models
from app import choices
from django.contrib.auth import password_validation
from rest_framework.exceptions import ValidationError
import ast
import inflection
from django.core.files.uploadedfile import UploadedFile
from django.contrib.auth.password_validation import validate_password as dj_validate_password
import re
from django.utils import timezone
import phonenumbers
from django.apps import apps
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
import json
from .choices import ComponentTypes
from app.utility import process_inspection, apply_auto_fill, validate_auto_fill_rule, AUTO_FILL_TYPES
from datetime import datetime

from app.query_optimizations import (
    entry_analyses_queryset,
    entry_reports_queryset,
    optimize_entry_queryset,
    related_ids,
)


def get_config(key, default=None):
    from .models import SystemConfiguration
    config = SystemConfiguration.objects.filter(key=key).first()
    return config.value if config else default


_TABLE_MODEL_CACHE = {}


def _model_for_table(table_name):
    """
    Model whose db_table is `table_name` (None if no such model).
    Same lookup as looping over every app's models, but done once per table.
    """
    if table_name not in _TABLE_MODEL_CACHE:
        model = None
        for app_config in apps.get_app_configs():
            for m in app_config.get_models():
                if m._meta.db_table == table_name:
                    model = m
                    break
            if model:
                break
        _TABLE_MODEL_CACHE[table_name] = model
    return _TABLE_MODEL_CACHE[table_name]


ALLOWED_IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/gif']  # Allowed MIME types
MAX_SIZE = 5 * 1024 * 1024


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=True, validators=[validate_password])
    role = serializers.ChoiceField(choices=choices.UserRole.choices, default=choices.UserRole.USER)

    class Meta:
        model = get_user_model()
        fields = ['email', 'password', 'name', 'role']

    def create(self, validated_data):
        password = validated_data.pop('password')
        validated_data.pop('username', None)  # Avoid username conflicts if using AbstractUser

        user = get_user_model()(**validated_data)
        user.set_password(password)
        user.save()
        return user


class LoginSerializer(serializers.Serializer):
    email = serializers.CharField(
        error_messages={
            "required": "Email is required.",
            "blank": "Email is required.",
        }
    )

    password = serializers.CharField(
        write_only=True,
        allow_blank=False,
        trim_whitespace=False,
        error_messages={
            "required": "Password is required.",
            "blank": "Password is required.",
        }
    )

    def validate(self, data):
        if not data.get("email") or not data.get("password"):
            raise serializers.ValidationError("Email and password are required.")
        return data

class PermissionSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Permission
        fields = ["id", "module", "action"]

    def validate_module(self, value):
        """Check if the given module (table name) exists in DB"""
        all_tables = [m._meta.db_table for m in apps.get_models()]
        if value not in all_tables:
            raise serializers.ValidationError(f"Invalid module '{value}'. Table does not exist in DB.")
        return value


class RoleSerializer(serializers.ModelSerializer):
    permissions = PermissionSerializer(many=True)
    users = serializers.PrimaryKeyRelatedField(
        queryset=models.User.objects.all(), many=True, write_only=True
    )
    users_detail = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = models.Role
        fields = ["id", "name", "users", "users_detail", "permissions"]

    def get_users_detail(self, obj):
        return [{"id": user.id, "email": user.email} for user in obj.users.all()]

    def validate_name(self, value):
        value = value.strip()

        qs = models.Role.objects.filter(name__iexact=value)

        # Update ke waqt current role exclude karo
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)

        if qs.exists():
            raise serializers.ValidationError(
                "Role with this name already exists."
            )

        return value

    def add_dependent_permissions(self, permissions_data):
        permissions = {
            (perm["module"], perm["action"])
            for perm in permissions_data
        }

        if ("app_dynamicformentry", "create") in permissions:
            permissions.update({
                ("app_list", "view"),
                ("app_sampleform", "view"),
            })

        return [
            {"module": module, "action": action}
            for module, action in permissions
        ]

    def create(self, validated_data):
        users = validated_data.pop("users", [])
        permissions_data = validated_data.pop("permissions", [])
        permissions_data = self.add_dependent_permissions(permissions_data)
        role = models.Role.objects.create(**validated_data)
        role.users.set(users)

        for perm in permissions_data:
            models.Permission.objects.create(role=role, **perm)
        return role

    def update(self, instance, validated_data):
        users = validated_data.pop("users", [])
        permissions_data = validated_data.pop("permissions", [])
        permissions_data = self.add_dependent_permissions(permissions_data)

        instance.name = validated_data.get("name", instance.name)
        instance.save()

        instance.users.set(users)

        instance.permissions.all().delete()

        for perm in permissions_data:
            models.Permission.objects.get_or_create(role=instance, **perm)

        return instance

import uuid
class UserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(
        write_only=True,
        required=True,
        validators=[dj_validate_password]
    )

    last_login = serializers.DateTimeField(read_only=True)

    username = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True
    )

    user_groups = serializers.StringRelatedField(many=True, read_only=True)
    roles = RoleSerializer(many=True, read_only=True)

    user_group_ids = serializers.PrimaryKeyRelatedField(
        queryset=models.UserGroup.objects.all(),
        many=True,
        write_only=True,
        required=False
    )

    role_ids = serializers.PrimaryKeyRelatedField(
        queryset=models.Role.objects.all(),
        many=True,
        write_only=True,
        required=False
    )

    class Meta:
        model = models.User
        fields = '__all__'
        read_only_fields = [
            "groups",
            "user_permissions",
            "roles",
            "user_groups",
            "created_by",
            "last_login",
        ]

    def create(self, validated_data):
        validated_data["email"] = validated_data["email"].strip().lower()
        request = self.context.get('request')

        validated_data.pop("groups", None)
        validated_data.pop("user_permissions", None)

        password = validated_data.pop("password")
        user_groups = validated_data.pop("user_group_ids", [])
        roles = validated_data.pop("role_ids", [])
        
        if not validated_data.get("username"):
            validated_data["username"] = f"user_{uuid.uuid4().hex[:10]}"
        
        print("Validated Data Keys:", validated_data.keys())
        print("Validated Data:", validated_data)

        user = models.User(**validated_data)
        user.set_password(password)

        if request and hasattr(request, "user") and request.user.is_authenticated:
            user.created_by = request.user

        user.save()

        # ✅ Assign relations
        if user_groups:
            user.user_groups.set(user_groups)

        if roles:
            user.roles.set(roles)

        return user

    def update(self, instance, validated_data):
        if "email" in validated_data:
            validated_data["email"] = validated_data["email"].strip().lower()
        validated_data.pop("groups", None)
        validated_data.pop("user_permissions", None)

        password = validated_data.pop('password', None)
        user_groups = validated_data.pop("user_group_ids", None)
        roles = validated_data.pop("role_ids", None)

        username = validated_data.get("username")
        if username == "" or username is None:
            validated_data["username"] = instance.username or f"user_{uuid.uuid4().hex[:10]}"

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        if password:
            instance.set_password(password)

        instance.save()

        # ✅ Update relations (only if provided)
        if user_groups is not None:
            instance.user_groups.set(user_groups)

        if roles is not None:
            instance.roles.set(roles)

        return instance

        
    def validate_username(self, value):
        if not value:
            return value

        value = value.strip()
        qs = models.User.objects.filter(username__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)

        if qs.exists():
            raise serializers.ValidationError(
                "This username is already taken."
            )
        return value

    def validate_name(self, value):
        max_length = int(get_config("max_name_length", 70))
        if len(value) > max_length:
            raise serializers.ValidationError(
                f"Name cannot exceed {max_length} characters."
            )
        return value

    def validate_password(self, value):
        import re

        min_length = int(get_config("min_password_length", 10))

        if len(value) < min_length:
            raise serializers.ValidationError(
                f"Password must be at least {min_length} characters long."
            )

        if get_config("require_uppercase", "true") == "true":
            if not re.search(r"[A-Z]", value):
                raise serializers.ValidationError(
                    "Password must contain at least one uppercase letter."
                )

        if get_config("require_lowercase", "true") == "true":
            if not re.search(r"[a-z]", value):
                raise serializers.ValidationError(
                    "Password must contain at least one lowercase letter."
                )

        if get_config("require_number", "true") == "true":
            if not re.search(r"[0-9]", value):
                raise serializers.ValidationError(
                    "Password must contain at least one number."
                )

        if get_config("require_special_char", "true") == "true":
            if not re.search(r"[!@#$%^&*(),.?\":{}|<>_\-+=]", value):
                raise serializers.ValidationError(
                    "Password must contain at least one special character."
                )

        return value
    
    def validate_dob(self, value):
        if value and value > timezone.now().date():
            raise serializers.ValidationError("Date of Birth cannot be in the future.")
        return value

    def validate_phone_number(self, value):
        if value:
            try:
                parsed = phonenumbers.parse(value, None)
                if not phonenumbers.is_valid_number(parsed):
                    raise serializers.ValidationError("Enter a valid international phone number.")
            except phonenumbers.NumberParseException:
                raise serializers.ValidationError("Invalid phone number format.")
        return value

    def validate_email(self, value):
        value = value.strip().lower()
        qs = models.User.objects.filter(email__iexact=value)

        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)

        if qs.exists():
            raise serializers.ValidationError(
                "A user with this email already exists."
            )

        return value


class UserProfileSerializer(serializers.ModelSerializer):
    old_password = serializers.CharField(write_only=True, required=False)
    new_password = serializers.CharField(write_only=True, required=False)
    confirm_password = serializers.CharField(write_only=True, required=False)

    class Meta:
        model = get_user_model()
        exclude = ["password"]
        read_only_fields = ["email"]

    def validate(self, data):
        old_password = data.get("old_password")
        new_password = data.get("new_password")
        confirm_password = data.get("confirm_password")

        if new_password or confirm_password or old_password:
            if not old_password:
                raise ValidationError({"old_password": "Old password is required to set a new password."})
            if not new_password or not confirm_password:
                raise ValidationError({"new_password": "New password and confirmation are required."})
            if new_password != confirm_password:
                raise ValidationError({"confirm_password": "Passwords do not match."})

            user = self.instance
            if not user.check_password(old_password):
                raise ValidationError({"old_password": "Old password is incorrect."})

            # ✅ Dynamic password length check
            min_length = int(get_config("min_password_length", 8))
            if len(new_password) < min_length:
                raise ValidationError({"new_password": f"Password must be at least {min_length} characters long."})

            # ✅ Django’s default password validators
            password_validation.validate_password(new_password, user=user)

        return data

    def update(self, instance, validated_data):
        old_password = validated_data.pop("old_password", None)
        new_password = validated_data.pop("new_password", None)
        validated_data.pop("confirm_password", None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        if old_password and new_password:
            instance.set_password(new_password)

        instance.save()
        return instance

    def validate_name(self, value):
        max_length = int(get_config("max_name_length", 70))
        if len(value) > max_length:
            raise serializers.ValidationError(f"Name cannot exceed {max_length} characters (limit: {max_length}).")
        return value

    def validate_profile_picture(self, value):
        if value:
            if value.content_type not in ALLOWED_IMAGE_TYPES:
                raise ValidationError("Invalid file type. Only JPEG, PNG, or GIF images are allowed.")
            if value.size > MAX_SIZE:
                raise ValidationError("The file size is too large. Maximum allowed size is 5 MB.")
        return value


class ForgotPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        if not models.User.objects.filter(email=value).exists():
            raise serializers.ValidationError("No user is associated with this email.")
        return value
    

class ResetPasswordSerializer(serializers.Serializer):
    token = serializers.CharField()
    new_password = serializers.CharField(min_length=8)


class UserGroupSerializer(serializers.ModelSerializer):
    users = serializers.PrimaryKeyRelatedField(
        queryset=models.User.objects.all(), 
        many=True
    )
    # read-only field for user names
    names = serializers.SerializerMethodField()

    class Meta:
        model = models.UserGroup
        fields = ['id', 'name', 'users', 'names']

    def validate_name(self, value):
        value = value.strip()
        qs = models.UserGroup.objects.filter(name__iexact=value)

        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)

        if qs.exists():
            raise serializers.ValidationError(
                "User group with this name already exists."
            )

        return value


    def get_names(self, obj):
        return [user.name for user in obj.users.all()]


class CustomFunctionSerializer(serializers.ModelSerializer):
    # Force variables to be a list of strings
    variables = serializers.ListField(
        child=serializers.CharField(), allow_empty=False
    )

    class Meta:
        model = models.CustomFunction
        fields = ['id', 'name', 'variables', 'script']

    def validate(self, data):
        variables = data.get("variables", [])
        script = data.get("script", "")

        # 1. Syntax check
        try:
            tree = ast.parse(script)
        except SyntaxError as e:
            raise serializers.ValidationError(
                {"script": f"Invalid Python script: {e}"}
            )

        # 2. Collect variables actually used
        used_vars = {
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        }

        # Allow "result" as output
        allowed_vars = set(variables + ["result"])

        # 3. Find extra vars not in the list
        extra_vars = used_vars - allowed_vars
        if extra_vars:
            raise serializers.ValidationError(
                {"script": f"Invalid variable(s) used: {', '.join(extra_vars)}"}
            )

        return data


class TestMethodSerializer(serializers.ModelSerializer):
    user_groups = UserGroupSerializer(many=True, read_only=True)

    user_groups_ids = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=models.UserGroup.objects.all(),
        write_only=True,
        required=False
    )

    attachment = serializers.FileField(required=False, allow_null=True)

    class Meta:
        model = models.TestMethod
        fields = [
            'id',
            'name',
            'description',
            'user_groups',
            'user_groups_ids',
            'attachment'
        ]

    def create(self, validated_data):
        user_groups = validated_data.pop('user_groups_ids', [])
        attachment = validated_data.pop('attachment', None)

        test_method = models.TestMethod.objects.create(**validated_data)

        if attachment:
            test_method.attachment = attachment
            test_method.save()

        if user_groups:
            test_method.user_groups.set(user_groups)

        return test_method


    def update(self, instance, validated_data):
        user_groups = validated_data.pop('user_groups_ids', None)
        attachment = validated_data.pop('attachment', None)

        # update normal fields
        instance = super().update(instance, validated_data)

        # update attachment (replace if provided)
        if attachment is not None:
            instance.attachment = attachment
            instance.save()

        # update M2M
        if user_groups is not None:
            instance.user_groups.set(user_groups)

        return instance

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['user_groups_ids'] = related_ids(instance.user_groups)
        return data

    def validate(self, attrs):
        name = attrs.get("name")
        queryset = models.TestMethod.objects.filter(
            name__iexact=name
        )

        # Ignore current instance during update
        if self.instance:
            queryset = queryset.exclude(pk=self.instance.pk)

        if queryset.exists():
            raise serializers.ValidationError({
                "error": "A test method with this name already exists."
            })

        return attrs


class ParameterMappingSerializer(serializers.Serializer):
    parameter = serializers.CharField()
    component = serializers.IntegerField()



class ComponentSerializer(serializers.ModelSerializer):
    unit_id = serializers.PrimaryKeyRelatedField(
        queryset=models.Unit.objects.all(),
        source="unit",
        required=False
    )
    unit = serializers.StringRelatedField(read_only=True)

    list_id = serializers.PrimaryKeyRelatedField(
        queryset=models.List.objects.all(),
        source="listname",
        # write_only=True,
        required=False
    )
    listname = serializers.StringRelatedField(read_only=True)

    function_id = serializers.PrimaryKeyRelatedField(
        queryset=models.CustomFunction.objects.all(),
        source="custom_function",
        write_only=True,
        required=False
    )
    function = CustomFunctionSerializer(source="custom_function", read_only=True)

    spec_limits = serializers.ListField(
        child=serializers.CharField(),
        required=False
    )

    default_result = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True
    )

    rounding_display = serializers.CharField(source='get_rounding_display', read_only=True)
    parameters = ParameterMappingSerializer(many=True, required=False)
    acceptance_criteria = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True
    )

    class Meta:
        model = models.Component
        fields = [
            'id', 'analysis', 'name', 'type',
            'unit_id', 'unit',
            'spec_limits', 'description',
            'optional', 'calculated',
            'function_id', 'function',
            'minimum', 'maximum', 'rounding', 'rounding_display',
            'decimal_places', 'list_id', 'listname',
            'default_result',  # ✅ include here
            'parameters',
            'acceptance_criteria',
        ]

    def validate(self, attrs):
        comp_type = attrs.get("type") or getattr(self.instance, "type", None)

        if comp_type == choices.ComponentTypes.LIST:
            list_obj = attrs.get("listname") or getattr(self.instance, "listname", None)
            if not list_obj:
                raise serializers.ValidationError(
                    {"list_id": "List is required when type is 'List'."}
                )

            spec_limits = attrs.get("spec_limits")

            if spec_limits:
                allowed_values = set(list_obj.values.values_list("value", flat=True))
                invalid = [val for val in spec_limits if val not in allowed_values]

                if invalid:
                    raise serializers.ValidationError({
                        "spec_limits": f"Invalid values for list '{list_obj.name}': {', '.join(invalid)}"
                    })
        return attrs


    def create(self, validated_data):
        parameters_data = validated_data.pop("parameters", [])
        component = models.Component.objects.create(**validated_data)

        # ⚙️ handle calculated function parameters
        if component.calculated and component.custom_function:
            expected_vars = set(component.custom_function.variables)
            provided_vars = {p["parameter"] for p in parameters_data}

            missing = expected_vars - provided_vars
            if missing:
                raise serializers.ValidationError(
                    {"parameters": f"Missing mappings for variables: {', '.join(missing)}"}
                )

            extra = provided_vars - expected_vars
            if extra:
                raise serializers.ValidationError(
                    {"parameters": f"Unexpected variables: {', '.join(extra)}"}
                )

            for param in parameters_data:
                var_name = param["parameter"]
                comp_id = param["component"]

                try:
                    mapped_component = models.Component.objects.get(id=comp_id)
                except models.Component.DoesNotExist:
                    raise serializers.ValidationError(
                        {"parameters": f"Component {comp_id} not found"}
                    )

                models.ComponentFunctionParameter.objects.create(
                    component=component,
                    parameter=var_name,
                    mapped_component=mapped_component
                )

        return component

    
    def update(self, instance, validated_data):
        parameters_data = validated_data.pop("parameters", None)

        instance = super().update(instance, validated_data)

        # Add the same parameter mapping logic used in create()
        if parameters_data is not None:
            if instance.calculated and instance.custom_function:
                expected_vars = set(instance.custom_function.variables)
                provided_vars = {p["parameter"] for p in parameters_data}

                missing = expected_vars - provided_vars
                if missing:
                    raise serializers.ValidationError({
                        "parameters": f"Missing mappings for variables: {', '.join(missing)}"
                    })

                extra = provided_vars - expected_vars
                if extra:
                    raise serializers.ValidationError({
                        "parameters": f"Unexpected variables: {', '.join(extra)}"
                    })

                # Remove old mappings before saving updated ones
                instance.function_parameters.all().delete()

                for param in parameters_data:
                    var_name = param["parameter"]
                    comp_id = param["component"]

                    try:
                        mapped_component = models.Component.objects.get(id=comp_id)
                    except models.Component.DoesNotExist:
                        raise serializers.ValidationError({
                            "parameters": f"Component {comp_id} not found"
                        })

                    models.ComponentFunctionParameter.objects.create(
                        component=instance,
                        parameter=var_name,
                        mapped_component=mapped_component
                    )

        models.SampleComponent.objects.filter(component=instance).update(
            type=instance.type,
            name=instance.name,
            unit=instance.unit,
            minimum=instance.minimum,
            maximum=instance.maximum,
            decimal_places=instance.decimal_places,
            rounding=instance.rounding,
            spec_limits=instance.spec_limits,
            description=instance.description,
            optional=instance.optional,
            calculated=instance.calculated,
            custom_function=instance.custom_function,
            default_result=instance.default_result,
            acceptance_criteria=instance.acceptance_criteria,
        )

        return instance


    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.calculated and instance.custom_function:
            data["parameters"] = [
                {
                    "parameter": p.parameter,
                    "component": {
                        "id": p.mapped_component.id,
                        "name": p.mapped_component.name,
                    }
                }
                for p in instance.function_parameters.all()
            ]
        return data
    
class AnalysisAttachmentSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    class Meta:
        model = models.AnalysisAttachment
        fields = ['id', 'file', 'url']

    def get_url(self, obj):
        request = self.context.get("request")
        if obj.file and request:
            return request.build_absolute_uri(obj.file.url)
        return None


class InstrumentHistorySerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)  # Allow PATCH with ID

    class Meta:
        model = models.InstrumentHistory
        fields = [
            'id', 'created_at', 'updated_at', 'is_deleted',
            'action_type', 'start_date', 'instrument'
        ]
        extra_kwargs = {
            'instrument': {'required': False}
        }


class NullableDateField(serializers.DateField):
    def to_internal_value(self, value):
        if value in ("", None, "null"):   # handle empty, real null, and string "null"
            return None
        return super().to_internal_value(value)


class InstrumentSerializer(serializers.ModelSerializer):
    history = InstrumentHistorySerializer(many=True, required=False)
    next_calibration_date = NullableDateField(required=False, allow_null=True)
    next_prevention_date = NullableDateField(required=False, allow_null=True)
    user_groups = UserGroupSerializer(many=True, read_only=True)
    user_groups_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=models.UserGroup.objects.all(), required=False
    )

    class Meta:
        model = models.Instrument
        fields = [
            'id', 'created_at', 'updated_at', 'is_deleted',
            'name', 'vendor', 'manufacturer', 'serial_no', 'model_no',
            'description', 'calibration_period', 'next_calibration_date',
            'prevention_period', 'next_prevention_date',
            'user_groups',
            'user_groups_ids',
            'history','status'
        ]


    def to_representation(self, instance):
        """Add user_groups_ids to GET response"""
        data = super().to_representation(instance)
        data['user_groups_ids'] = related_ids(instance.user_groups)
        return data

    def create(self, validated_data):
        history_data = validated_data.pop('history', [])
        user_groups = validated_data.pop('user_groups_ids', [])

        instrument = models.Instrument.objects.create(**validated_data)
        instrument.user_groups.set(user_groups)

        for hist in history_data:
            models.InstrumentHistory.objects.create(instrument=instrument, **hist)

        return instrument

    def update(self, instance, validated_data):
        history_data = validated_data.pop('history', None)
        user_groups = validated_data.pop('user_groups_ids', None)

        # Update instrument fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # ✅ Update M2M if provided
        if user_groups is not None:
            instance.user_groups.set(user_groups)

        # Update or create history entries
        if history_data is not None:
            existing_ids = {h.id: h for h in instance.history.all()}
            sent_ids = []

            for hist_data in history_data:
                hist_id = hist_data.pop('id', None)

                if hist_id and hist_id in existing_ids:
                    hist_obj = existing_ids[hist_id]
                    for attr, val in hist_data.items():
                        setattr(hist_obj, attr, val)
                    hist_obj.save()
                    sent_ids.append(hist_id)
                else:
                    new_hist = models.InstrumentHistory.objects.create(
                        instrument=instance, **hist_data
                    )
                    sent_ids.append(new_hist.id)

            # Optional: delete records not sent
            for hist_id, hist_obj in existing_ids.items():
                if hist_id not in sent_ids:
                    hist_obj.delete()

        return instance

class InstrumentLiteSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Instrument
        fields = ["id", "name"]

class AnalysisSerializer(serializers.ModelSerializer):

    # prep = serializers.SerializerMethodField()
    prep_flag = serializers.BooleanField(required=False)

    prep_details = serializers.PrimaryKeyRelatedField(
        many=True,
        read_only=True,
        source="prep"
    )

    attachments = AnalysisAttachmentSerializer(many=True, read_only=True)

    attachment_urls = serializers.ListField(
        child=serializers.URLField(),
        write_only=True,
        required=False
    )

    component_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True,
        required=False
    )

    components = ComponentSerializer(many=True, read_only=True)

    user_groups_ids = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=models.UserGroup.objects.all(),
        write_only=True,
        source="user_groups",
        required=True
    )

    user_groups = UserGroupSerializer(many=True, read_only=True)

    version = serializers.IntegerField(required=False, allow_null=True)

    test_method_id = serializers.PrimaryKeyRelatedField(
        queryset=models.TestMethod.objects.all(),
        source="test_method",
        write_only=True,
        required=False,
        allow_null=True
    )

    test_method = TestMethodSerializer(read_only=True)

    trainings = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=models.Training.objects.all(),
        required=False
    )

    instrument_ids = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=models.Instrument.objects.filter(
            status=models.Instrument.STATUS_IN_SERVICE 
        ),
        write_only=True,
        source="instruments",
        required=False
    )

    instruments = InstrumentLiteSerializer(many=True, read_only=True)

    class Meta:
        model = models.Analysis
        fields = [
            "id",
            "name",
            "version",
            "alias_name",
            "user_groups",
            "user_groups_ids",
            "type",
            "test_method",
            "test_method_id",
            "price",
            "description",
            "attachments",
            "attachment_urls",
            "components",
            "component_ids",
            "prep",
            "prep_flag",
            "prep_details",
            "trainings",
            "instruments",
            "instrument_ids",
        ]

    # =========================
    # GET PREP BOOLEAN
    # =========================
    def get_prep(self, obj):
        return obj.prep.count() > 0  

    def validate_name(self, value):
        qs = models.Analysis.objects.filter(name__iexact=value.strip())

        # Update case me current object ko exclude karo
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)

        if qs.exists():
            raise serializers.ValidationError(
                "Analysis with this name already exists."
            )

        return value.strip() 

    # =========================
    # CREATE
    # =========================
    def create(self, validated_data):
        prep_flag = validated_data.pop("prep_flag", None)

        attachment_urls = validated_data.pop("attachment_urls", [])
        user_groups = validated_data.pop("user_groups", [])
        component_ids = validated_data.pop("component_ids", [])
        trainings = validated_data.pop("trainings", [])
        instruments = validated_data.pop("instruments", [])

        analysis = models.Analysis.objects.create(**validated_data)

        # M2M
        analysis.user_groups.set(user_groups)

        if trainings:
            analysis.trainings.set(trainings)

        if instruments:
            analysis.instruments.set(instruments) 

        # PREP LOGIC
        if prep_flag is True:
            analysis.prep.set(models.Preparation.objects.all())
        elif prep_flag is False:
            analysis.prep.clear()

        # ATTACHMENTS
        for url in attachment_urls:
            file_path = url.split('/media/')[-1]
            try:
                attachment = models.AnalysisAttachment.objects.get(file=file_path)
            except models.AnalysisAttachment.DoesNotExist:
                raise serializers.ValidationError(
                    {"attachment_urls": f"Attachment not found for URL: {url}"}
                )
            attachment.analysis = analysis
            attachment.save()

        # COMPONENTS
        if component_ids:
            components = models.Component.objects.filter(id__in=component_ids)
            for comp in components:
                comp.analysis = analysis
                comp.save()

        analysis.refresh_from_db()
        return analysis

    # =========================
    # UPDATE
    # =========================
    def update(self, instance, validated_data):
        prep_flag = validated_data.pop("prep_flag", None)

        attachment_urls = validated_data.pop("attachment_urls", [])
        user_groups = validated_data.pop("user_groups", [])
        component_ids = validated_data.pop("component_ids", [])
        trainings = validated_data.pop("trainings", None)
        instruments = validated_data.pop("instruments", None)  # ✅ NEW

        # Update fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # M2M
        if user_groups:
            instance.user_groups.set(user_groups)

        if trainings is not None:
            instance.trainings.set(trainings)

        if instruments is not None:
            instance.instruments.set(instruments)  # ✅ NEW

        # PREP LOGIC
        if prep_flag is True:
            instance.prep.set(models.Preparation.objects.all())
        elif prep_flag is False:
            instance.prep.clear()

        # ATTACHMENTS
        if attachment_urls:
            for url in attachment_urls:
                file_path = url.split('/media/')[-1]
                try:
                    attachment = models.AnalysisAttachment.objects.get(file=file_path)
                except models.AnalysisAttachment.DoesNotExist:
                    raise serializers.ValidationError(
                        {"attachment_urls": f"Attachment not found for URL: {url}"}
                    )
                attachment.analysis = instance
                attachment.save()

        # COMPONENTS
        if component_ids:
            components = models.Component.objects.filter(id__in=component_ids)
            for comp in components:
                comp.analysis = instance
                comp.save()

        instance.refresh_from_db()
        return instance

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["prep_flag"] = instance.prep.count() > 0
        return data


class StockConsumptionSerializer(serializers.ModelSerializer):
    consumed_by_name = serializers.CharField(source="consumed_by.name", read_only=True)

    class Meta:
        model = models.StockConsumption
        fields = ["id", "stock", "consumed_quantity", "notes", "created_at", "consumed_by",
            "consumed_by_name"]


class StockSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False) 
    consumptions = StockConsumptionSerializer(
        many=True,
        read_only=True
    )

    class Meta:
        model = models.Stock
        fields = [
            'id', 'inventory', 'stock_date', 'expiration_date', 'notes', 'quantity', 'batch_no',
            'consumptions' 
        ]
        extra_kwargs = {
            'inventory': {'required': False}
        }


class InventorySerializer(serializers.ModelSerializer):
    stocks = StockSerializer(many=True)
    user_groups = UserGroupSerializer(many=True, read_only=True)
    user_groups_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=models.UserGroup.objects.all(), required=False
    )
    unit_name = serializers.SerializerMethodField()

    class Meta:
        model = models.Inventory
        fields = [
            'id', 'name', 'type',
            'user_groups',        # ✅ GET → [{id, name}]
            'user_groups_ids',    # ✅ POST/PUT → [1,2]
            'location', 'unit', 'unit_name', 'total_quantity',
            'description', 'stocks',
            'supplier_name',
            'batch_no',
        ]

    def get_unit_name(self, obj):
        return obj.unit.name if obj.unit else None

    def validate(self, attrs):
        name = attrs.get("name")
        batch_no = attrs.get("batch_no")

        queryset = models.Inventory.objects.filter(
            name__iexact=name,
            batch_no__iexact=batch_no,
        )

        if self.instance:
            queryset = queryset.exclude(pk=self.instance.pk)

        if queryset.exists():
            raise serializers.ValidationError({
                "error": "Inventory with the same name and batch number already exists."
            })

        return attrs
    

    def create(self, validated_data):
        stocks_data = validated_data.pop('stocks', [])
        user_groups = validated_data.pop('user_groups_ids', [])

        inventory = models.Inventory.objects.create(**validated_data)
        inventory.user_groups.set(user_groups)

        for stock_data in stocks_data:
            models.Stock.objects.create(inventory=inventory, **stock_data)

        return inventory

    def update(self, instance, validated_data):
        stocks_data = validated_data.pop('stocks', None)
        user_groups = validated_data.pop('user_groups_ids', None)

        # Update inventory fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # ✅ Update M2M if provided
        if user_groups is not None:
            instance.user_groups.set(user_groups)

        # ✅ Update or create stock entries
        if stocks_data is not None:
            existing_ids = {s.id: s for s in instance.stocks.all()}
            sent_ids = []

            for stock_data in stocks_data:
                stock_id = stock_data.pop('id', None)

                if stock_id and stock_id in existing_ids:
                    stock_obj = existing_ids[stock_id]
                    for attr, val in stock_data.items():
                        setattr(stock_obj, attr, val)
                    stock_obj.save()
                    sent_ids.append(stock_id)
                else:
                    new_stock = models.Stock.objects.create(
                        inventory=instance, **stock_data
                    )
                    sent_ids.append(new_stock.id)

            # Optional: delete records not sent
            for stock_id, stock_obj in existing_ids.items():
                if stock_id not in sent_ids:
                    stock_obj.delete()

        return instance
    

    def to_representation(self, instance):
        """Add user_groups_ids to GET response"""
        data = super().to_representation(instance)
        data['user_groups_ids'] = related_ids(instance.user_groups)
        return data

    

class UnitSerializer(serializers.ModelSerializer):
    # Show user group names in response
    user_group_names = serializers.SerializerMethodField(read_only=True)

    # Accept multiple IDs for assignment
    user_groups = serializers.PrimaryKeyRelatedField(
        many=True, queryset=models.UserGroup.objects.all()
    )

    class Meta:
        model = models.Unit
        fields = [
            'id', 'name', 'symbol',
            'user_groups',        # ✅ M2M IDs
            'user_group_names',   # ✅ readable names
            'description', 'created_at', 'updated_at'
        ]

    def get_user_group_names(self, obj):
        return [ug.name for ug in obj.user_groups.all()]

    def validate(self, attrs):
        name = attrs.get("name")
        queryset = models.Unit.objects.filter(
            name__iexact=name
        )

        # Ignore current instance during update
        if self.instance:
            queryset = queryset.exclude(pk=self.instance.pk)

        if queryset.exists():
            raise serializers.ValidationError({
                "error": "A unit with this name already exists."
            })

        return attrs

    def create(self, validated_data):
        # Extract and remove M2M field
        user_groups = validated_data.pop("user_groups", [])
        # Create instance without M2M
        unit = models.Unit.objects.create(**validated_data)
        # Assign M2M
        unit.user_groups.set(user_groups)
        return unit

    def update(self, instance, validated_data):
        # Handle M2M only if present
        user_groups = validated_data.pop("user_groups", None)

        # Update normal fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # Update M2M (set only if provided, supports PATCH)
        if user_groups is not None:
            instance.user_groups.set(user_groups)
        return instance


class ValueSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)

    class Meta:
        model = models.Value
        fields = ['id', 'value']


class ListSerializer(serializers.ModelSerializer):
    values = ValueSerializer(many=True)

    # ✅ Nested serializer for GET
    user_groups = UserGroupSerializer(many=True, read_only=True)

    # ✅ Accept IDs for write
    user_groups_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=models.UserGroup.objects.all(), required=False
    )

    class Meta:
        model = models.List
        fields = [
            'id', 'name', 'type',
            'user_groups',      # ✅ GET → [{id, name}]
            'user_groups_ids',  # ✅ POST/PUT/PATCH → [1,2]
            'description', 'values'
        ]

    def to_representation(self, instance):
        """Add user_groups_ids to GET response"""
        data = super().to_representation(instance)
        data['user_groups_ids'] = related_ids(instance.user_groups)
        return data

    def create(self, validated_data):
        values_data = validated_data.pop('values', [])
        user_groups = validated_data.pop('user_groups_ids', [])

        list_obj = models.List.objects.create(**validated_data)
        list_obj.user_groups.set(user_groups)

        for value_data in values_data:
            models.Value.objects.create(list=list_obj, **value_data)

        return list_obj

    def update(self, instance, validated_data):
        values_data = validated_data.pop('values', None)
        user_groups = validated_data.pop('user_groups_ids', None)

        # Update main List fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # ✅ Update M2M if provided
        if user_groups is not None:
            instance.user_groups.set(user_groups)

        # ✅ Update or create values
        if values_data is not None:
            existing_ids = {v.id: v for v in instance.values.all()}
            sent_ids = []

            for value_data in values_data:
                value_id = value_data.pop('id', None)

                if value_id and value_id in existing_ids:
                    value_obj = existing_ids[value_id]
                    for attr, val in value_data.items():
                        setattr(value_obj, attr, val)
                    value_obj.save()
                    sent_ids.append(value_id)
                else:
                    new_value = models.Value.objects.create(list=instance, **value_data)
                    sent_ids.append(new_value.id)

            # Optional: delete records not sent
            for val_id, val_obj in existing_ids.items():
                if val_id not in sent_ids:
                    val_obj.delete()

        return instance


class SampleFieldSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)

    class Meta:
        model = models.SampleField
        fields = [
            'id', 'field_name', 'field_property', 'list_ref',
            'link_to_table', 'order', 'required', 'unique', 'auto_fill'
        ]


def rename_entry_data_key(sample_form, old_name, new_name):
    """Field renamed in the builder -> move the value in existing Sample Log entries."""
    for entry in models.DynamicFormEntry.objects.filter(form=sample_form).only("id", "data"):
        data = entry.data or {}
        if old_name in data and new_name not in data:
            data[new_name] = data.pop(old_name)
            entry.data = data
            entry.save(update_fields=["data"])


class SampleFormSerializer(serializers.ModelSerializer):
    fields = SampleFieldSerializer(many=True)
    user_groups = UserGroupSerializer(many=True, read_only=True)
    group_analysis_list = AnalysisSerializer(many=True, read_only=True)

    # ✅ Write-only IDs
    user_groups_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=models.UserGroup.objects.all(), required=False
    )
    group_analysis_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=models.Analysis.objects.all(), required=False
    )

    class Meta:
        model = models.SampleForm
        fields = [
            'id', 'sample_name', 'version',
            'group_analysis_list',   # ✅ GET nested analysis objects
            'group_analysis_ids',    # ✅ POST/PUT with IDs
            'user_groups',           # ✅ GET nested user groups
            'user_groups_ids',       # ✅ POST/PUT with IDs
            'description', 'fields'
        ]

    def validate(self, attrs):
        sample_name = attrs.get("sample_name")
        version = attrs.get("version")

        queryset = models.SampleForm.objects.filter(
            sample_name__iexact=sample_name,
            version=version,
        )

        # Ignore current instance during update
        if self.instance:
            queryset = queryset.exclude(pk=self.instance.pk)

        if queryset.exists():
            raise serializers.ValidationError({
                "error": "A sample form with the same name and version already exists."
            })

        # Auto-fill rules must reference fields of this same form
        fields_data = attrs.get("fields")
        if fields_data is not None:
            form_fields = {f["field_name"]: f.get("field_property") for f in fields_data}
            for f in fields_data:
                if f.get("auto_fill"):
                    error = validate_auto_fill_rule(f["auto_fill"], f["field_name"], form_fields)
                    if error:
                        raise serializers.ValidationError({"error": f"{f['field_name']}: {error}"})

        return attrs

    def to_representation(self, instance):
        """Add *_ids fields to GET response"""
        data = super().to_representation(instance)
        data['user_groups_ids'] = related_ids(instance.user_groups)
        data['group_analysis_ids'] = related_ids(instance.group_analysis_list)
        return data

    def create(self, validated_data):
        fields_data = validated_data.pop('fields', [])
        user_groups = validated_data.pop('user_groups_ids', [])
        group_analysis = validated_data.pop('group_analysis_ids', [])

        # Create form
        sample_form = models.SampleForm.objects.create(**validated_data)

        # Set many-to-many
        sample_form.user_groups.set(user_groups)
        sample_form.group_analysis_list.set(group_analysis)

        # Create related fields
        for field_data in fields_data:
            models.SampleField.objects.create(sample_form=sample_form, **field_data)

        return sample_form

    def update(self, instance, validated_data):
        fields_data = validated_data.pop('fields', None)
        user_groups = validated_data.pop('user_groups_ids', None)
        group_analysis = validated_data.pop('group_analysis_ids', None)

        # Update basic form fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # Update M2M if provided
        if user_groups is not None:
            instance.user_groups.set(user_groups)
        if group_analysis is not None:
            instance.group_analysis_list.set(group_analysis)

        # Update / create / delete nested fields
        if fields_data is not None:
            existing_fields = {field.id: field for field in instance.fields.all()}
            sent_ids = []

            for field_data in fields_data:
                field_id = field_data.pop('id', None)

                if field_id and field_id in existing_fields:
                    # Update existing
                    field_instance = existing_fields[field_id]
                    new_name = field_data.get('field_name')
                    if new_name and new_name != field_instance.field_name:
                        rename_entry_data_key(instance, field_instance.field_name, new_name)
                    for attr, value in field_data.items():
                        setattr(field_instance, attr, value)
                    field_instance.save()
                    sent_ids.append(field_id)
                else:
                    # Create new
                    new_field = models.SampleField.objects.create(sample_form=instance, **field_data)
                    sent_ids.append(new_field.id)

            # Delete missing ones
            for field_id, field_obj in existing_fields.items():
                if field_id not in sent_ids:
                    field_obj.delete()

        return instance


class EntryAnalysisSerializer(serializers.Serializer):
    analysis_id = serializers.IntegerField()
    component_ids = serializers.ListField(
        child=serializers.IntegerField(), required=False
    )



class DynamicFormEntrySerializer(serializers.ModelSerializer):
    analyses_data = serializers.JSONField(write_only=True, required=False)
    logged_by_name = serializers.SerializerMethodField()
    form_name = serializers.SerializerMethodField()
    form_id = serializers.SerializerMethodField()
    analyst_name = serializers.SerializerMethodField()
    retaining_sample_location = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    is_followup = serializers.BooleanField(read_only=True)
    parent_sample_text_id = serializers.SerializerMethodField()
    reports = serializers.SerializerMethodField()

    class Meta:
        model = models.DynamicFormEntry
        fields = [
            "id", "sample_text_id","parent_sample_text_id", "is_followup","comment","form_name", "form_id", "data",
            "status", "analyses_data", "analyst_id", "analyst_name", "created_at", "logged_by", "logged_by_name", "retaining_sample_location", "reports", "disposal",
            "atr_number", "is_oracle_sample"
        ]

    def _lookup_cache(self, name):
        """Per-request memo shared by all rows serialized with this context."""
        return self.context.setdefault(f"_entry_lookup_cache_{name}", {})

    def get_parent_sample_text_id(self, obj):
        if obj.parent_sample:
            return obj.parent_sample.sample_text_id
        return None


    def get_form_name(self, obj):
        return obj.form.sample_name if obj.form else None

    def get_form_id(self, obj):
        return obj.form.id if obj.form else None
    
    def get_logged_by_name(self, obj):
        if obj.logged_by:
            return f"{obj.logged_by.name}".strip()
        return None
    
    def get_analyst_name(self, obj):
        if obj.analyst:
            return f"{obj.analyst.name}".strip()
        return None
    
    
    def get_reports(self, obj):
        request = self.context.get("request")

        reports = getattr(obj, "_prefetched_reports", None)
        if reports is None:
            reports = entry_reports_queryset().filter(sample=obj)

        return [
            {
                "id": report.id,
                "template_name": report.template.name if report.template else None,
                "pdf_url": (
                    request.build_absolute_uri(report.pdf_url)
                    if request and report.pdf_url
                    else report.pdf_url
                ),
                "created_at": report.created_at
            }
            for report in reports
        ]

    # -------------------------
    #   Create
    # -------------------------
    def create(self, validated_data):
        analyses_data = validated_data.pop("analyses_data", [])
        entry = super().create(validated_data)
        if analyses_data:
            self._save_entry_analyses(entry, analyses_data)
        return entry

    # -------------------------
    #   Update
    # -------------------------
    def update(self, instance, validated_data):
        if instance.status == "initiated":
            raise serializers.ValidationError({
                "error": "Sample cannot be edited while its status is initiated."
            })

        request_data = self.context.get("request").data

        # ✅ 1️⃣ Handle Analyst Assignment First
        status = validated_data.get("status")
        analyst_id = validated_data.get("analyst_id")

        if status == "assign_analyst":
            if not analyst_id:
                raise serializers.ValidationError("Please provide an 'analyst_id' when assigning analyst.")

            try:
                analyst = models.User.objects.get(id=analyst_id)
            except models.User.DoesNotExist:
                raise serializers.ValidationError("Invalid 'analyst_id' provided.")

            # Prevent reassigning if already assigned
            if instance.analyst and instance.analyst.id != analyst.id:
                raise serializers.ValidationError("Analyst already assigned. Unassign before reassigning.")

            instance.analyst = analyst
            instance.status = "assign_analyst"
            instance.save(update_fields=["analyst", "status"])
            return instance

        if hasattr(request_data, "lists"):
            data_dict = {}
            for key, value in request_data.lists():
                if key.startswith("data[") and key.endswith("]"):
                    clean_key = key[5:-1]
                    data_dict[clean_key] = value if len(value) > 1 else value[0]
        else:
            data_dict = validated_data.get("data", {})

        # ✅ Merge and save data
        new_data = instance.data.copy() if instance.data else {}
        for key, value in data_dict.items():
            if hasattr(value, "read"):  # file upload
                file_name = default_storage.save(
                    f"uploads/sample/{value.name}",
                    ContentFile(value.read())
                )
                file_path = default_storage.url(file_name)
                new_data[key] = [file_path]
            else:
                new_data[key] = value

        # Apply the form's auto-fill rules (e.g. Expiry Date = Manufacturing Date + 1y)
        if instance.form_id:
            apply_auto_fill(instance.form.fields.all(), new_data, old_data=instance.data or {})

        instance.data = new_data

        # ✅ Allow explicit status update (e.g., received → in_progress etc.)
        if "status" in validated_data:
            instance.status = validated_data["status"]

        if "retaining_sample_location" in validated_data:
            instance.retaining_sample_location = validated_data["retaining_sample_location"]

        instance.save()

        # ✅ Handle analyses_data if provided
        analyses_data = request_data.get("analyses_data") or validated_data.get("analyses_data", [])
        if isinstance(analyses_data, str):
            try:
                analyses_data = json.loads(analyses_data)
            except Exception:
                analyses_data = []

        if analyses_data and isinstance(analyses_data, (list, dict)) and len(analyses_data) > 0:
            self._save_entry_analyses(instance, analyses_data)

        return instance

    # -------------------------
    #   Save Analyses
    # -------------------------
    def _save_entry_analyses(self, entry, analyses_data):
        """
        Merge analyses_data into existing DynamicFormEntryAnalyses & SampleComponents.
        Existing ones are preserved. Only new analyses/components are created.
        """
        for analysis_item in analyses_data:
            analysis_id = analysis_item["analysis_id"]
            component_ids = analysis_item.get("component_ids", [])
            analysis = models.Analysis.objects.get(id=analysis_id)

            # 1️⃣ Get or create the entry_analysis
            ea, created = models.DynamicFormEntryAnalysis.objects.get_or_create(
                entry=entry,
                analysis=analysis
            )

            # 2️⃣ Determine which components to add
            if component_ids:
                components = models.Component.objects.filter(id__in=component_ids, analysis=analysis)
            else:
                components = analysis.components.all()

            # 3️⃣ Add only missing components to ea.components
            existing_component_ids = set(ea.components.values_list("id", flat=True))
            new_components = [c for c in components if c.id not in existing_component_ids]
            if new_components:
                ea.components.add(*new_components)

            # 4️⃣ Handle SampleComponents: create only missing ones
            existing_sc_map = {sc.component.id: sc for sc in ea.sample_components.all()}
            for comp in components:
                if comp.id in existing_sc_map:
                    continue  # already exists, skip
                sc = models.SampleComponent.objects.create(
                    entry_analysis=ea,
                    component=comp,
                    name=comp.name,
                    type=comp.type,
                    unit=comp.unit,
                    minimum=comp.minimum,
                    maximum=comp.maximum,
                    decimal_places=comp.decimal_places,
                    rounding=comp.rounding,
                    spec_limits=comp.spec_limits,
                    description=comp.description,
                    optional=comp.optional,
                    calculated=comp.calculated,
                    custom_function=comp.custom_function if comp.calculated else None,
                )
                existing_sc_map[comp.id] = sc

            # 5️⃣ Handle calculated component function parameters for only newly created SampleComponents
            for comp in components:
                if not comp.calculated:
                    continue
                sc = existing_sc_map[comp.id]
                for param in comp.function_parameters.all():
                    mapped_sc = existing_sc_map.get(param.mapped_component.id)
                    if mapped_sc and not models.SampleComponentFunctionParameter.objects.filter(
                        sample_component=sc,
                        parameter=param.parameter,
                        mapped_sample_component=mapped_sc
                    ).exists():
                        models.SampleComponentFunctionParameter.objects.create(
                            sample_component=sc,
                            parameter=param.parameter,
                            mapped_sample_component=mapped_sc
                        )
                        
    # -------------------------
    #   Representation
    # -------------------------
    def to_representation(self, instance):
        from django.apps import apps
        from .models import Value  # adjust if needed

        request = self.context.get("request")
        data = super().to_representation(instance)

        formatted_data = {}

        # ----------------------------------
        #   HANDLE FORM DYNAMIC FIELDS
        # ----------------------------------
        if instance.data and instance.form:
            form_fields = instance.form.fields.all()

            for field in form_fields:
                field_name = field.field_name
                raw_value = instance.data.get(field_name)

                if raw_value is None:
                    continue

                # -------------------------
                # LIST TYPE → return value only
                # -------------------------
                if field.field_property == "list" and field.list_ref_id:
                    try:
                        # If raw_value is numeric → treat as Value ID
                        if isinstance(raw_value, int) or (isinstance(raw_value, str) and raw_value.isdigit()):
                            # Memoized per request: the same list values repeat
                            # across rows of a list response.
                            cache = self._lookup_cache("list_values")
                            key = (field.list_ref_id, int(raw_value))
                            if key not in cache:
                                value_obj = Value.objects.filter(
                                    id=key[1],
                                    list_id=key[0]
                                ).first()
                                cache[key] = (value_obj is not None, value_obj.value if value_obj else None)

                            found, cached_value = cache[key]
                            formatted_data[field_name] = cached_value if found else raw_value
                        else:
                            # Already a readable value (like "Grab")
                            formatted_data[field_name] = raw_value

                    except Exception:
                        formatted_data[field_name] = raw_value

                # -------------------------
                # LINK TO TABLE → return readable value only
                # -------------------------
                elif field.field_property == "link_to_table" and field.link_to_table:
                    try:
                        table_name = field.link_to_table.strip()
                        model = _model_for_table(table_name)

                        if not model:
                            formatted_data[field_name] = raw_value
                            continue

                        # Memoized per request (same linked rows repeat across
                        # rows of a list response).
                        cache = self._lookup_cache("linked_objects")
                        key = (table_name, raw_value)
                        if key not in cache:
                            obj = model.objects.filter(id=raw_value).first()
                            cache[key] = (obj is not None, str(obj) if obj else None)

                        found, label = cache[key]
                        formatted_data[field_name] = label if found else raw_value

                    except Exception:
                        formatted_data[field_name] = raw_value

                # -------------------------
                # FILE HANDLING
                # -------------------------
                elif isinstance(raw_value, str) and raw_value.startswith("uploads/sample/"):
                    formatted_data[field_name] = (
                        request.build_absolute_uri(raw_value)
                        if request else raw_value
                    )

                else:
                    formatted_data[field_name] = raw_value

        data["data"] = formatted_data

        # ----------------------------------
        #   ANALYSES DATA (UNCHANGED LOGIC)
        # ----------------------------------
        entry_analyses = getattr(instance, "_prefetched_entry_analyses", None)
        if entry_analyses is None:
            entry_analyses = entry_analyses_queryset().filter(entry=instance)

        analyses_data = []

        for ea in entry_analyses:
            components_data = []

            for sc in ea.sample_components.all():
                components_data.append({
                    "id": sc.component_id,
                    "sample_id": sc.id,
                    "name": sc.name,
                    "unit": sc.unit.name if sc.unit else None,
                    "minimum": sc.minimum,
                    "maximum": sc.maximum,
                    "decimal_places": sc.decimal_places,
                    "rounding": sc.rounding,
                    "spec_limits": sc.spec_limits,
                    "description": sc.description,
                    "optional": sc.optional,
                    "calculated": sc.calculated,
                })

            attachments_data = []

            if ea.analysis and ea.analysis.test_method and ea.analysis.test_method.attachment:
                attachment = ea.analysis.test_method.attachment

                attachments_data.append({
                    "id": ea.analysis.test_method.id,
                    "file": request.build_absolute_uri(attachment.url) if request else attachment.url,
                    "name": attachment.name.split('/')[-1]
                })

            analyses_data.append({
                "analysis_id": ea.analysis.id if ea.analysis else None,
                "analysis_name": ea.analysis.name if ea.analysis else None,
                "attachments": attachments_data,
                "components": components_data
            })

        data["analyses_data"] = analyses_data

        return data


class SampleComponentSerializer(serializers.ModelSerializer):
    unit_id = serializers.PrimaryKeyRelatedField(
        queryset=models.Unit.objects.all(),
        source="unit",
        required=False,
        allow_null=True
    )
    unit = serializers.StringRelatedField(read_only=True)

    component_id = serializers.PrimaryKeyRelatedField(
        queryset=models.Component.objects.all(),
        source="component",
        required=False,
        allow_null=True
    )
    component_name = serializers.CharField(source="component.name", read_only=True)

    default_result = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True
    )

    type = serializers.ChoiceField(
        choices=choices.ComponentTypes.choices,
        required=False,
        allow_null=True
    )

    function_id = serializers.PrimaryKeyRelatedField(
        queryset=models.CustomFunction.objects.all(),
        source="custom_function",
        required=False,
        allow_null=True
    )
    function = CustomFunctionSerializer(source="custom_function", read_only=True)

    spec_limits = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True
    )

    rounding_display = serializers.CharField(source="get_rounding_display", read_only=True)
    parameters = serializers.SerializerMethodField()
    acceptance_criteria = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True
    )

    list_id = serializers.PrimaryKeyRelatedField(
        source="component.listname",
        read_only=True
    )

    listname = serializers.StringRelatedField(
        source="component.listname",
        read_only=True
    )

    class Meta:
        model = models.SampleComponent
        fields = [
            "id",
            "entry_analysis",
            "component_id",
            "component_name",
            "name",
            "type",
            "unit_id",
            "unit",
            "minimum",
            "maximum",
            "decimal_places",
            "rounding",
            "rounding_display",
            "spec_limits",
            "description",
            "optional",
            "calculated",
            "function_id",
            "function",
            "parameters",
            "default_result",
            "acceptance_criteria",
            "list_id",
            "listname",
        ]

    # ---------------- VALIDATION ----------------
    def validate(self, attrs):
        comp_obj = attrs.get("component") or getattr(self.instance, "component", None)

        sample_type = attrs.get("type") or getattr(self.instance, "type", None)
        comp_type = sample_type or getattr(comp_obj, "type", None)

        if comp_type == choices.ComponentTypes.LIST:
            list_obj = getattr(comp_obj, "listname", None)
            if not list_obj:
                raise serializers.ValidationError(
                    {"component_id": "Component list is required for 'List' type."}
                )

            allowed_values = set(list_obj.values.values_list("value", flat=True))
            spec_limits = attrs.get("spec_limits")

            if not spec_limits:
                attrs["spec_limits"] = list(allowed_values)
            else:
                invalid = [val for val in spec_limits if val not in allowed_values]
                if invalid:
                    raise serializers.ValidationError({
                        "spec_limits": f"Invalid values: {', '.join(invalid)}"
                    })

        return attrs

    # ---------------- CREATE ----------------
    def create(self, validated_data):
        parameters_data = self.initial_data.get("parameters", [])

        instance = models.SampleComponent.objects.create(**validated_data)

        if instance.calculated and instance.custom_function:
            self._handle_parameters(instance, parameters_data)

        return instance

    # ---------------- UPDATE ----------------
    def update(self, instance, validated_data):
        parameters_data = self.initial_data.get("parameters", [])

        instance.default_result = validated_data.get(
            "default_result",
            instance.default_result
        )

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.save()

        if instance.calculated and instance.custom_function:
            self._handle_parameters(instance, parameters_data, update=True)

        return instance

    # ---------------- CORE PARAM HANDLER ----------------
    def _handle_parameters(self, instance, parameters_data, update=False):
        existing_params = {
            p.parameter: p for p in instance.function_parameters.all()
        }

        provided_vars = {
            p.get("parameter")
            for p in parameters_data
            if p.get("parameter") is not None
        }

        # ✅ STRICT validation only on CREATE
        if not update:
            expected_vars = set(instance.custom_function.variables)

            missing = expected_vars - provided_vars
            if missing:
                raise serializers.ValidationError({
                    "parameters": f"Missing mappings: {', '.join(missing)}"
                })

            extra = provided_vars - expected_vars
            if extra:
                raise serializers.ValidationError({
                    "parameters": f"Unexpected variables: {', '.join(extra)}"
                })

        for param in parameters_data:
            var_name = param.get("parameter")

            # ✅ SUPPORT BOTH payload formats
            mapped_id = (
                param.get("mapped_sample_component")
                or param.get("component")
            )

            if not var_name:
                raise serializers.ValidationError({
                    "parameters": "Each parameter must include 'parameter'"
                })

            # ✅ PATCH flexibility
            if mapped_id is None:
                continue

            try:
                mapped_component = models.SampleComponent.objects.get(id=mapped_id)
            except models.SampleComponent.DoesNotExist:
                raise serializers.ValidationError({
                    "parameters": f"SampleComponent {mapped_id} not found"
                })

            if update and var_name in existing_params:
                fp = existing_params[var_name]
                fp.mapped_sample_component = mapped_component
                fp.save()
            else:
                models.SampleComponentFunctionParameter.objects.create(
                    sample_component=instance,
                    parameter=var_name,
                    mapped_sample_component=mapped_component
                )

        # ✅ OPTIONAL: delete removed params (sync behavior)
        if update:
            incoming_vars = set(provided_vars)
            for var in list(existing_params.keys()):
                if var not in incoming_vars:
                    existing_params[var].delete()

    # ---------------- RESPONSE ----------------
    def get_parameters(self, obj):
        if obj.calculated and obj.custom_function:
            var_order = obj.custom_function.variables
            mapping = {p.parameter: p for p in obj.function_parameters.all()}

            result = []

            for var_name in var_order:
                param_obj = mapping.get(var_name)

                if not param_obj:
                    result.append({
                        "parameter": var_name,
                        "component": None
                    })
                    continue

                mapped = param_obj.mapped_sample_component

                result.append({
                    "parameter": var_name,
                    "component": {
                        "id": mapped.id,
                        "name": mapped.name or mapped.component.name,
                    }
                })

            return result

        return []

    def to_representation(self, instance):
        data = super().to_representation(instance)

        if not data.get("default_result") and instance.component:
            data["default_result"] = instance.component.default_result

        return data

class FileOrURLField(serializers.Field):
    def to_internal_value(self, data):
        # Case 1: Actual file upload (InMemoryUploadedFile, TemporaryUploadedFile)
        if isinstance(data, UploadedFile):
            return data

        # Case 2: URL string
        if isinstance(data, str):
            return data

        raise serializers.ValidationError("This field must be a file or a URL string.")

    def to_representation(self, value):
        # If value is file (FileField or InMemoryUploadedFile)
        try:
            return value.url
        except AttributeError:
            # If already a string (URL)
            return value


def build_dynamic_serializer(fields):
    field_dict = {}
    for field in fields:
        if field.link_to_table:
            if '_' in field.link_to_table:
                app_label, model_snake = field.link_to_table.split('_', 1)
                model_name = inflection.camelize(model_snake)
            else:
                app_label = 'app'
                model_name = inflection.camelize(field.link_to_table)

            linked_model = apps.get_model(app_label, model_name)
            choices = [(obj.id, str(obj)) for obj in linked_model.objects.all()]

            field_dict[field.field_name] = serializers.ChoiceField(
                choices=choices,
                required=field.required,
                allow_null=not field.required,
            )

        elif field.field_property == "text":
            field_dict[field.field_name] = serializers.CharField(
                required=field.required,
                allow_blank=not field.required,
            )

        elif field.field_property == "date_time":
            field_dict[field.field_name] = serializers.DateTimeField(
                required=field.required,
                allow_null=not field.required,
            )

        elif field.field_property == "list" and field.list_ref:
            list_obj = field.list_ref
            choices = [(v.id, str(v)) for v in list_obj.values.all()]
            field_dict[field.field_name] = serializers.ChoiceField(
                choices=choices,
                required=field.required,
                allow_null=not field.required,
            )

        elif field.field_property == "attachment":
            # ✅ accept both file and URL
            field_dict[field.field_name] = serializers.ListField(
                child=FileOrURLField(),
                required=field.required,
                allow_empty=not field.required
            )

        else:
            # Fallback
            field_dict[field.field_name] = serializers.CharField(
                required=False,
                allow_blank=True
            )

    return type('DynamicSerializer', (serializers.Serializer,), field_dict)


class RequestFieldSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)

    class Meta:
        model = models.RequestField
        fields = [
            "id", "field_name", "field_property",
            "list_ref", "link_to_table", "order", "required"
        ]


class RequestFormSerializer(serializers.ModelSerializer):
    fields = RequestFieldSerializer(many=True)

    user_groups = UserGroupSerializer(many=True, read_only=True)

    user_groups_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=models.UserGroup.objects.all(), required=False
    )

    customer_name = serializers.PrimaryKeyRelatedField(queryset=models.Customer.objects.all())

    sample_form = SampleFormSerializer(many=True, read_only=True)

    sample_form_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=models.SampleForm.objects.all(), required=False
    )

    class Meta:
        model = models.RequestForm
        fields = [
            "id", "request_name", "version", "request_type",
            "sample_form", "sample_form_ids", "customer_name",
            "user_groups", "user_groups_ids",
            "description", "fields"
        ]

    def to_representation(self, instance):
        """Add *_ids to GET response"""
        data = super().to_representation(instance)
        data['user_groups_ids'] = related_ids(instance.user_groups)
        data['sample_form_ids'] = related_ids(instance.sample_form)
        return data

    def create(self, validated_data):
        fields_data = validated_data.pop("fields", [])
        user_groups = validated_data.pop("user_groups_ids", [])
        sample_forms = validated_data.pop("sample_form_ids", [])

        request_form = models.RequestForm.objects.create(**validated_data)
        request_form.user_groups.set(user_groups)
        request_form.sample_form.set(sample_forms)

        for field_data in fields_data:
            models.RequestField.objects.create(request_form=request_form, **field_data)

        return request_form

    def update(self, instance, validated_data):
        fields_data = validated_data.pop("fields", None)
        user_groups = validated_data.pop("user_groups_ids", None)
        sample_forms = validated_data.pop("sample_form_ids", None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if user_groups is not None:
            instance.user_groups.set(user_groups)

        if sample_forms is not None:
            instance.sample_form.set(sample_forms)

        if fields_data is not None:
            existing_fields = {field.id: field for field in instance.fields.all()}
            sent_ids = []

            for field_data in fields_data:
                field_id = field_data.pop("id", None)

                if field_id and field_id in existing_fields:
                    field_instance = existing_fields[field_id]
                    for attr, value in field_data.items():
                        setattr(field_instance, attr, value)
                    field_instance.save()
                    sent_ids.append(field_id)
                else:
                    new_field = models.RequestField.objects.create(request_form=instance, **field_data)
                    sent_ids.append(new_field.id)

            for field_id, field_obj in existing_fields.items():
                if field_id not in sent_ids:
                    field_obj.delete()

        return instance


def build_dynamic_request_serializer(fields):
    field_dict = {}
    for field in fields:
        if field.link_to_table:
            if '_' in field.link_to_table:
                app_label, model_snake = field.link_to_table.split('_', 1)
                model_name = inflection.camelize(model_snake)
            else:
                app_label = 'app'
                model_name = inflection.camelize(field.link_to_table)

            linked_model = apps.get_model(app_label, model_name)
            choices = [(obj.id, str(obj)) for obj in linked_model.objects.all()]

            field_dict[field.field_name] = serializers.ChoiceField(
                choices=choices,
                required=field.required,
                allow_null=not field.required
            )

        elif field.field_property == "text":
            field_dict[field.field_name] = serializers.CharField(required=field.required)

        elif field.field_property == "date_time":
            field_dict[field.field_name] = serializers.DateTimeField(required=field.required)

        elif field.field_property == "list" and field.list_ref:
            list_obj = field.list_ref
            valid_ids = list_obj.values.values_list("id", flat=True)

            # Custom field to validate IDs
            class ListIDField(serializers.IntegerField):
                def to_internal_value(self, data):
                    data = super().to_internal_value(data)
                    if data not in valid_ids:
                        raise serializers.ValidationError(
                            f"Invalid ID {data}. This ID does not exist in list '{list_obj.name}'."
                        )
                    return data

            field_dict[field.field_name] = serializers.ListField(
                child=ListIDField(),
                required=field.required,
                allow_empty=not field.required
            )

        elif field.field_property == "attachment":
            # ✅ Hybrid: accept either file uploads OR URLs
            field_dict[field.field_name] = serializers.ListField(
                child=serializers.CharField(),  # string for URLs
                required=field.required,
                allow_empty=not field.required
            )

        else:
            field_dict[field.field_name] = serializers.CharField(
                required=field.required, allow_blank=not field.required
            )

    return type('DynamicRequestSerializer', (serializers.Serializer,), field_dict)

# ------------------ Serializers ------------------
class DynamicFormAttachmentSerializer(serializers.ModelSerializer):
    file_url = serializers.SerializerMethodField()
    file_path = serializers.SerializerMethodField()

    class Meta:
        model = models.DynamicFormAttachment
        fields = ["id", "field", "file", "file_url", "file_path"]

    def get_file_url(self, obj):
        request = self.context.get("request")
        if request:
            return request.build_absolute_uri(obj.file.url)
        return obj.file.url

    def get_file_path(self, obj):
        return obj.file.path




class DynamicRequestAttachmentSerializer(serializers.ModelSerializer):
    file_url = serializers.SerializerMethodField()
    file_path = serializers.SerializerMethodField()

    class Meta:
        model = models.DynamicRequestAttachment
        fields = ["id", "field", "file", "file_url", "file_path"]

    def get_file_url(self, obj):
        request = self.context.get("request")
        if request:
            return request.build_absolute_uri(obj.file.url)
        return obj.file.url

    def get_file_path(self, obj):
        return obj.file.path



class DynamicRequestEntrySerializer(serializers.ModelSerializer):
    form_name = serializers.CharField(source="request_form.request_name", read_only=True)
    logged_by_name = serializers.CharField(source="logged_by.name", read_only=True)
    analyst_name = serializers.CharField(source="analyst.name", read_only=True)

    request_form_attachments = serializers.SerializerMethodField()
    sample_forms = serializers.SerializerMethodField()
    form_id = serializers.IntegerField(source="request_form.id", read_only=True)

    class Meta:
        model = models.DynamicRequestEntry
        fields = [
            "id", "form_name", "form_id", "data", "analyst_name",
            "logged_by_name", "created_at", "status",
            "request_form_attachments", "sample_forms", "comment"
        ]

    def get_request_form_attachments(self, obj):
        attachments = getattr(obj, "_prefetched_field_attachments", None)
        if attachments is None:
            attachments = obj.attachments.filter(
                entry=obj, field__field_property="attachment"
            )
        return DynamicRequestAttachmentSerializer(
            attachments, many=True, context=self.context
        ).data

    def get_sample_forms(self, obj):
        sample_list = obj.data.get("sample_forms", [])
        sample_ids = [entry.get("id") for entry in sample_list if "id" in entry]

        entries = optimize_entry_queryset(
            models.DynamicFormEntry.objects.filter(id__in=sample_ids)
        )
        return DynamicFormEntrySerializer(
            entries, many=True, context=self.context
        ).data




class CustomerSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Customer
        fields = '__all__'

    def validate_mobile(self, value):
        try:
            parsed = phonenumbers.parse(value, None)
            if not phonenumbers.is_valid_number(parsed):
                raise serializers.ValidationError("Invalid phone number format.")
        except phonenumbers.NumberParseException:
            raise serializers.ValidationError("Invalid phone number. Use format like +14155552671.")
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


class SamplingPointSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.SamplingPoint
        fields = ['id', 'name']

class GradeSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Grade
        fields = ['id', 'name']



class ProductSamplingGradeAnalysisSerializer(serializers.Serializer):
    analysis_id = serializers.IntegerField()
    display_order = serializers.IntegerField(required=False, default=0)
    component_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False
    )

class ProductSamplingGradeSerializer(serializers.Serializer):
    sampling_point_id = serializers.IntegerField(required=False, allow_null=True)
    grade_id = serializers.IntegerField(required=False, allow_null=True)
    analyses = ProductSamplingGradeAnalysisSerializer(many=True, required=False)


class ProductSerializer(serializers.ModelSerializer):
    user_groups = UserGroupSerializer(many=True, read_only=True)

    user_groups_ids = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=models.UserGroup.objects.all(),
        required=False
    )

    analyses_data = ProductSamplingGradeSerializer(
        many=True,
        write_only=True,
        required=False
    )

    class Meta:
        model = models.Product
        fields = [
            "id",
            "name",
            "version",
            "description",
            "user_groups",
            "user_groups_ids",
            "document_code",
            "specification_number",
            "erp_code",
            "analyses_data",
            "product_type",
            "sample_quantity",
            "shelf_life",
        ]

    def validate_name(self, value):
        value = value.strip()
        qs = models.Product.objects.filter(name__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)

        if qs.exists():
            raise serializers.ValidationError(
                "Product with this name already exists."
            )

        return value

    # ----------------------------
    # CREATE
    # ----------------------------
    def create(self, validated_data):
        analyses_data = validated_data.pop("analyses_data", [])
        user_groups = validated_data.pop("user_groups_ids", [])

        product = models.Product.objects.create(**validated_data)
        product.user_groups.set(user_groups)

        self._save_sampling_grade_analyses(product, analyses_data)
        return product

    # ----------------------------
    # UPDATE / PATCH
    # ----------------------------
    def update(self, instance, validated_data):
        analyses_data = validated_data.pop("analyses_data", None)
        user_groups = validated_data.pop("user_groups_ids", None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.save()

        if user_groups is not None:
            instance.user_groups.set(user_groups)

        if analyses_data is not None:
            self._save_sampling_grade_analyses(instance, analyses_data)

        return instance

    # ----------------------------
    # SAVE STRUCTURE
    # ----------------------------
    def _save_sampling_grade_analyses(self, product, analyses_data):
        incoming_map = set()

        for sg in analyses_data:
            sampling_point_id = sg.get("sampling_point_id")
            grade_id = sg.get("grade_id")

            sampling_point = (
                models.SamplingPoint.objects.get(id=sampling_point_id)
                if sampling_point_id else None
            )

            grade = (
                models.Grade.objects.get(id=grade_id)
                if grade_id else None
            )

            psg, _ = models.ProductSamplingGrade.objects.get_or_create(
                product=product,
                sampling_point=sampling_point,
                grade=grade,
            )

            for analysis_item in sg.get("analyses", []):
                analysis_id = analysis_item["analysis_id"]

                incoming_map.add((psg.id, analysis_id))

                self._save_analysis(psg, analysis_item)

        for psg in product.sampling_grades.all():
            for pa in psg.analyses.all():
                key = (psg.id, pa.analysis.id)

                if key not in incoming_map:
                    pa.delete()
    # ----------------------------
    # SAVE ANALYSIS
    # ----------------------------
    def _save_analysis(self, psg, analysis_item):
        analysis = models.Analysis.objects.get(
            id=analysis_item["analysis_id"]
        )

        display_order = analysis_item.get("display_order", 0)

        pa, created = models.ProductSamplingGradeAnalysis.objects.get_or_create(
            product_sampling_grade=psg,
            analysis=analysis,
            defaults={"display_order": display_order}
        )

        if not created and pa.display_order != display_order:
            pa.display_order = display_order
            pa.save(update_fields=["display_order"])

        incoming_component_ids = list(dict.fromkeys(
            analysis_item.get("component_ids", [])
        ))

        existing_components = {
            sc.component_id: sc
            for sc in pa.sample_components.select_related("component").all()
        }

        # Remove components no longer selected
        for cid, sc in existing_components.items():
            if cid not in incoming_component_ids:
                pa.sample_components.remove(sc)
                sc.delete()

        # Create all component replicas first
        component_map = {
            cid: sc
            for cid, sc in existing_components.items()
            if cid in incoming_component_ids
        }

        for cid in incoming_component_ids:
            if cid in component_map:
                continue

            real = models.Component.objects.get(id=cid)

            replica = models.SampleComponent.objects.create(
                entry_analysis=None,
                component=real,
                name=real.name,
                unit=real.unit,
                minimum=real.minimum,
                maximum=real.maximum,
                decimal_places=real.decimal_places,
                rounding=real.rounding,
                description=real.description,
                optional=real.optional,
                calculated=real.calculated,
                spec_limits=real.spec_limits,
                custom_function=(
                    real.custom_function if real.calculated else None
                ),
                acceptance_criteria=real.acceptance_criteria,
                type="Numeric" if real.calculated else real.type,
            )

            pa.sample_components.add(replica)
            component_map[cid] = replica

        # Map function parameters only after every replica exists
        for cid in incoming_component_ids:
            real = models.Component.objects.get(id=cid)
            replica = component_map[cid]

            if not real.calculated:
                continue

            for fp in real.function_parameters.all():
                mapped_real = fp.mapped_component

                if not mapped_real:
                    continue

                mapped_replica = component_map.get(mapped_real.id)

                if not mapped_replica:
                    continue

                models.SampleComponentFunctionParameter.objects.update_or_create(
                    sample_component=replica,
                    parameter=fp.parameter,
                    defaults={
                        "mapped_sample_component": mapped_replica
                    }
                )


    def _create_sample_component_replicas(self, pa, component_ids):
        # Reuse the same implementation to avoid duplicate mapping logic
        self._save_analysis(
            pa.product_sampling_grade,
            {
                "analysis_id": pa.analysis_id,
                "display_order": pa.display_order,
                "component_ids": component_ids,
            }
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)

        data["user_groups_ids"] = list(
            related_ids(instance.user_groups)
        )

        analyses_output = []

        for psg in instance.sampling_grades.all():
            for pa in psg.analyses.all():
                analyses_output.append({
                    "sampling_point_id": psg.sampling_point.id if psg.sampling_point else None,
                    "sampling_point_name": psg.sampling_point.name if psg.sampling_point else None,

                    "grade_id": psg.grade.id if psg.grade else None,
                    "grade_name": psg.grade.name if psg.grade else None,

                    "analysis_id": pa.analysis.id,
                    "analysis_name": getattr(pa.analysis, "name", str(pa.analysis)),
                    "display_order": pa.display_order,

                    "component_ids": list(
                        [sc.component_id for sc in pa.sample_components.all()]
                    ),

                    "sample_component_ids": list(
                        related_ids(pa.sample_components)
                    )
                })

        data["analyses_data"] = analyses_output
        return data
    


class AnalysisSchemaSerializer(serializers.ModelSerializer):
    components = ComponentSerializer(many=True)

    class Meta:
        model = models.Analysis
        fields = ["id", "name", "components"]




class ComponentResultSerializer(serializers.ModelSerializer):
    sample_component_name = serializers.CharField(source="sample_component.name", read_only=True)
    component_type = serializers.CharField(source="sample_component.component.type", read_only=True)
    spec_limits = serializers.SerializerMethodField()

    class Meta:
        model = models.ComponentResult
        fields = [
            "id",
            "sample_component",
            "sample_component_name",
            "component_type",
            "value",
            "numeric_value",
            "remarks",
            "created_by",
            "spec_limits",
            "authorization_flag",
            "authorization_remark",
        ]

    def get_spec_limits(self, obj):
        if obj.sample_component.component.type == ComponentTypes.LIST:
            return obj.sample_component.spec_limits or []



class ComponentResultDocumentSerializer(serializers.ModelSerializer):
    document_url = serializers.SerializerMethodField()

    class Meta:
        model = models.ComponentResultDocument
        fields = [
            "id",
            "result",
            "document",
            "document_url",
            "note",
            "captured_by",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "result",
            "document",
            "document_url",
            "captured_by",
            "created_at",
        ]

    def get_document_url(self, obj):
        if not obj.document:
            return None

        request = self.context.get("request")
        url = obj.document.url

        return request.build_absolute_uri(url) if request else url



class SystemConfigurationSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.SystemConfiguration
        fields = ["id", "key", "value", "updated_at"]


class BulkConfigUpdateSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    value = serializers.CharField(max_length=255)


class ReportDefinitionSerializer(serializers.Serializer):
    app_label = serializers.CharField()
    model = serializers.CharField()
    date_field = serializers.CharField()
    group_by = serializers.ListField(child=serializers.CharField(), required=False)
    columns = serializers.ListField()
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)


class MultiReportSerializer(serializers.Serializer):
    reports = ReportDefinitionSerializer(many=True)


class ActivitySerializer(serializers.ModelSerializer):
    user_name = serializers.CharField(source="user.name", read_only=True)

    class Meta:
        model = models.Activity
        fields = '__all__'


class ReportTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.ReportTemplate
        fields = ["id", "name", "html_content", "css_content", "fields", "created_at"]


class QueryReportTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.QueryReportTemplate
        fields = [
            "id",
            "name",
            "raw_html_content",
            "jinja_html_content",
            "css_content",
            "sql_query",
            "parameters",
            "output_format",
            "created_at",
            "updated_at",
        ]

class AddCommentSerializer(serializers.Serializer):
    comment = serializers.CharField(required=True)


class GeneratedReportSerializer(serializers.ModelSerializer):
    sample_id = serializers.IntegerField(source="sample.id", read_only=True)
    sample_text_id = serializers.CharField(source="sample.sample_text_id", read_only=True)
    atr_number = serializers.CharField(source="sample.atr_number", read_only=True)

    template_id = serializers.IntegerField(source="template.id", read_only=True)
    template_name = serializers.CharField(source="template.name", read_only=True)
    pdf_url = serializers.SerializerMethodField()

    class Meta:
        model = models.GeneratedReport
        fields = [
            "id",
            "sample_id",
            "sample_text_id",
            "atr_number",
            "template_id",
            "template_name",
            "pdf_url",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "sample_id",
            "sample_text_id",
            "atr_number",
            "template_id",
            "template_name",
            "created_at",
        ]

    def get_pdf_url(self, obj):
        request = self.context.get("request")

        if not obj.pdf_url:
            return None

        if request:
            return request.build_absolute_uri(obj.pdf_url)

        return obj.pdf_url


class InvestigationSerializer(serializers.ModelSerializer):
    rejected_at = serializers.DateTimeField(
        format="%d-%m-%Y"
        # read_only=True
    )
    accepted_by_name = serializers.CharField(source="accepted_by.name", read_only=True)

    class Meta:
        model = models.Investigation
        fields = "__all__"
        # Set only through the /accept/ endpoint so the record can't be faked via a normal update
        read_only_fields = ["acceptance_status", "accepted_by", "accepted_at", "acceptance_remarks"]


from rest_framework.exceptions import ValidationError
from .models import Value, NicotineAssayReport


class NicotineAssayReportSerializer(serializers.ModelSerializer):
    class Meta:
        model = NicotineAssayReport
        exclude = ["preparation"]

    def validate(self, data):
        prep_type = data.get("prep_type")

        valid_values = Value.objects.filter(
            list__name="MAIN_PREPARATION_CHOICES"
        ).values_list("value", flat=True)

        if prep_type not in valid_values:
            raise serializers.ValidationError({
                "prep_type": "Invalid type. Must come from MAIN_PREPARATION_CHOICES list."
            })

        # ❌ REMOVE ALL DUPLICATE CHECKS
        # (you want multiple same type allowed)

        return data



class PreparationSerializer(serializers.ModelSerializer):
    reports = NicotineAssayReportSerializer(many=True, required=False)

    attachment_paths = serializers.SerializerMethodField()

    class Meta:
        model = models.Preparation
        fields = ["id", "prep_id", "details", "reports", "attachment_paths"]
        read_only_fields = ["prep_id"]

    def get_attachment_paths(self, instance):
        return [
            obj.file.name
            for obj in instance.attachments.all()
            if obj.file
        ]

    # -------------------------
    # CREATE
    # -------------------------
    def create(self, validated_data):
        reports_data = validated_data.pop("reports", [])
        attachments = self.initial_data.get("attachments", [])

        preparation = models.Preparation.objects.create(
            prepared_by=self.context["request"].user,
            details=validated_data.get("details")
        )

        # create ALL reports
        for report in reports_data:
            NicotineAssayReport.objects.create(
                preparation=preparation,
                **report
            )

        # attachments
        for att in attachments:
            models.PreparationAttachment.objects.create(
                preparation=preparation,
                file=att
            )

        return preparation

    # -------------------------
    # UPDATE (IMPORTANT: ADD ONLY)
    # -------------------------
    def update(self, instance, validated_data):
        reports_data = validated_data.pop("reports", [])
        attachments = self.initial_data.get("attachments", None)

        instance.details = validated_data.get("details", instance.details)
        instance.save()

        for report in reports_data:
            NicotineAssayReport.objects.create(
                preparation=instance,
                **report
            )

        # attachments (optional replace behavior)
        if attachments is not None:
            instance.attachments.all().delete()

            for att in attachments:
                models.PreparationAttachment.objects.create(
                    preparation=instance,
                    file=att
                )

        return instance
    

class UserTrainingSerializer(serializers.ModelSerializer):
    user = serializers.StringRelatedField(read_only=True)
    user_id = serializers.IntegerField(write_only=True, required=True)

    class Meta:
        model = models.UserTraining
        fields = ["id", "user", "user_id", "training_date", "expiry_date"]

class TrainingSerializer(serializers.ModelSerializer):
    user_trainings = UserTrainingSerializer(many=True, required=False)
    analyses = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=models.Analysis.objects.all(),
        required=False
    )

    attachment = serializers.CharField(required=False, allow_blank=True)
    class Meta:
        model = models.Training
        fields = [
            "id",
            "training_id",
            "description",
            "attachment",
            "mode",
            "analyses",
            "user_trainings",
        ]

    def create(self, validated_data):
        user_trainings_data = validated_data.pop("user_trainings", [])
        analyses = validated_data.pop("analyses", [])

        training = models.Training.objects.create(**validated_data)
        training.analyses.set(analyses)

        for ut in user_trainings_data:
            user_id = ut.pop("user_id")
            models.UserTraining.objects.create(
                training=training,
                user_id=user_id,
                **ut
            )

        return training

 
    def update(self, instance, validated_data):
        user_trainings_data = validated_data.pop("user_trainings", None)
        analyses = validated_data.pop("analyses", None)

        # Update training fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # Update analyses
        if analyses is not None:
            instance.analyses.set(analyses)

        if user_trainings_data is not None:
            existing = {ut.id: ut for ut in instance.usertraining_set.all()}
            sent_ids = []

            for ut_data in user_trainings_data:
                ut_id = ut_data.get("id")
                user_id = ut_data.pop("user_id")

                # Check if the user exists
                from app.models import User
                user_obj = User.objects.filter(id=user_id).first()
                if not user_obj:
                    raise serializers.ValidationError({
                        "user_id": f"User with id {user_id} does not exist."
                    })

                if ut_id and ut_id in existing:
                    # Update existing UserTraining
                    ut_obj = existing[ut_id]
                    ut_obj.user = user_obj
                    for attr, val in ut_data.items():
                        setattr(ut_obj, attr, val)
                    ut_obj.save()
                    sent_ids.append(ut_id)
                else:
                    # Check if a record exists for this user in this training
                    ut_obj = models.UserTraining.objects.filter(
                        training=instance, user=user_obj
                    ).first()
                    if ut_obj:
                        for attr, val in ut_data.items():
                            setattr(ut_obj, attr, val)
                        ut_obj.save()
                        sent_ids.append(ut_obj.id)
                    else:
                        # Create new UserTraining
                        new_ut = models.UserTraining.objects.create(
                            training=instance,
                            user=user_obj,
                            **ut_data
                        )
                        sent_ids.append(new_ut.id)

            # Delete removed ones
            for ut_id, ut_obj in existing.items():
                if ut_id not in sent_ids:
                    ut_obj.delete()

        return instance
    

    def to_representation(self, instance):
        """Return full URL with base (scheme + host) + path only"""
        data = super().to_representation(instance)
        request = self.context.get("request")
        
        if data.get("attachment") and request:
            # Only base URL + attachment path
            base_url = f"{request.scheme}://{request.get_host()}"
            data["attachment"] = f"{base_url}/media/{data['attachment']}"
        
        # Serialize user_trainings
        data["user_trainings"] = UserTrainingSerializer(
            instance.usertraining_set.all(),
            many=True,
            context=self.context
        ).data

        return data
    

class IncomingMaterialSampleInspectionSerializer(serializers.ModelSerializer):
    accepted_quantity = serializers.IntegerField(
        required=False,
        allow_null=True
    )

    material_name = serializers.CharField(
        source="material.name",
        read_only=True
    )

    inspection_id = serializers.CharField(
        source="inspection_sheet_no",
        read_only=True
    )

    generated_report_url = serializers.SerializerMethodField()
    qc_label_url = serializers.SerializerMethodField()
    received_total_unit_name = serializers.SerializerMethodField()
    sample_created = serializers.SerializerMethodField()
    sample_id = serializers.SerializerMethodField()

    class Meta:
        model = models.IncomingMaterialSampleInspection
        fields = "__all__"
        read_only_fields = [
            "created_at",
            "updated_at",
        ]


    def to_internal_value(self, data):
        data = data.copy()

        if data.get("accepted_quantity") == "":
            data["accepted_quantity"] = None

        date_fields = [
            "checked_sign_date",
            "manufacturing_actual_date",
            "expiry_actual_date",
        ]

        date_formats = [
            "%Y-%m-%d",
            "%d-%m-%Y",
            "%d/%m/%Y",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
        ]

        for field in date_fields:
            date_value = data.get(field)

            if not date_value or not isinstance(date_value, str):
                continue

            for fmt in date_formats:
                try:
                    data[field] = datetime.strptime(
                        date_value, fmt
                    ).strftime("%Y-%m-%d")
                    break
                except ValueError:
                    continue

        return super().to_internal_value(data)
    
    def get_received_total_unit_name(self, obj):
        unit_value = obj.received_total_unit

        if not unit_value:
            return None

        # Memoized per request: list responses repeat the same few units.
        cache = self.context.setdefault("_inspection_unit_name_cache", {})
        if unit_value not in cache:
            unit = models.Unit.objects.filter(name__iexact=unit_value).first()
            cache[unit_value] = unit.name if unit else unit_value
        return cache[unit_value]


    def get_generated_report_url(self, obj):
        request = self.context.get("request")

        if not obj.generated_report_url:
            return None

        if request:
            return request.build_absolute_uri(obj.generated_report_url)

        return obj.generated_report_url

    def get_qc_label_url(self, obj):
        request = self.context.get("request")

        if not obj.qc_label_url:
            return None

        if request:
            return request.build_absolute_uri(obj.qc_label_url)

        return obj.qc_label_url

    def get_sample_created(self, obj):
        prefetched = getattr(obj, "_prefetched_sample_ids", None)
        if prefetched is not None:
            return bool(prefetched)
        return models.DynamicFormEntry.objects.filter(
            inspection=obj
        ).exists()

    def get_sample_id(self, obj):
        prefetched = getattr(obj, "_prefetched_sample_ids", None)
        if prefetched is not None:
            # Same ordering as DynamicFormEntry's default (-id) -> .first()
            return prefetched[0].id if prefetched else None

        sample = models.DynamicFormEntry.objects.filter(
            inspection=obj
        ).first()

        return sample.id if sample else None

    
class SampleAnalysisResultSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.SampleAnalysisResult
        fields = "__all__"


class SampleApprovalSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=["approve", "reject"]
    )


from rest_framework import serializers
from app.models import Notification


class NotificationSerializer(serializers.ModelSerializer):
    sample_text_id = serializers.CharField(source="sample.sample_text_id", read_only=True, allow_null=True,)
    is_read = serializers.BooleanField(read_only=True)

    class Meta:
        model = Notification
        fields = ["id", "notification_type", "title", "message", "sample", "sample_text_id", "is_read", "created_at",]

