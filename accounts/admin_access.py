"""Broaden the Django admin for the technical superuser only.

Business-role users continue to use their scoped portal/admin permissions. Immutable
audit trails and workflow authorization records remain protected even from the
technical admin; corrections must be recorded through their governed workflows.
"""
from types import MethodType

from django.apps import apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.models import Session


PROJECT_APP_LABELS = {
    "accounts", "organizations", "insurance", "claims", "requests_portal",
    "tasks", "documents", "imports", "auditlog", "dashboard", "assets",
    "announcements", "correspondence", "workflow", "delegations", "reports",
}
READ_ONLY_MODEL_NAMES = {
    ("auditlog", "auditevent"),
    ("insurance", "contractrevision"),
    ("documents", "documentversion"),
    ("documents", "documentaccessevent"),
    ("correspondence", "correspondenceevent"),
    ("correspondence", "correspondencelink"),
    ("correspondence", "correspondencesequence"),
    ("workflow", "workflowevent"),
    ("imports", "importbatch"),
    ("imports", "insuredrosterrecord"),
    ("accounts", "roleassignment"),
    ("accounts", "positionassignment"),
    ("accounts", "appointmentproposal"),
    ("requests_portal", "servicerequest"),
    ("organizations", "personchangerequest"),
    ("organizations", "personrelationship"),
    ("admin", "logentry"),
    ("auth", "permission"),
    ("contenttypes", "contenttype"),
    ("sessions", "session"),
}


class TechnicalUserCreationForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "first_name", "last_name", "email", "mobile", "national_id")


def _technical_user(request):
    return bool(
        getattr(request, "user", None)
        and request.user.is_authenticated
        and request.user.is_active
        and request.user.is_superuser
    )


def _register_unlisted_project_models():
    for model in (LogEntry, Permission, ContentType, Session):
        if model not in admin.site._registry:
            admin.site.register(model, admin.ModelAdmin)
    for app_config in apps.get_app_configs():
        if app_config.label not in PROJECT_APP_LABELS:
            continue
        for model in app_config.get_models():
            if model in admin.site._registry:
                continue
            search_fields = tuple(
                field.name for field in model._meta.fields
                if getattr(field, "get_internal_type", lambda: "")() in {
                    "CharField", "TextField", "EmailField", "SlugField",
                }
            )[:6]
            options = {"search_fields": search_fields} if search_fields else {}
            admin.site.register(model, type(
                f"{model.__name__}TechnicalAdmin",
                (admin.ModelAdmin,),
                options,
            ))


def install_technical_superuser_admin_access():
    """Patch the fully discovered default admin registry once per process."""
    _register_unlisted_project_models()
    for model, model_admin in tuple(admin.site._registry.items()):
        if getattr(model_admin, "_technical_access_installed", False):
            continue
        protected = (model._meta.app_label, model._meta.model_name) in READ_ONLY_MODEL_NAMES

        for method_name in (
            "has_module_permission", "has_view_permission", "has_add_permission",
            "has_change_permission", "has_delete_permission",
        ):
            original = getattr(model_admin, method_name)

            def permission(self, request, *args, __original=original, __name=method_name, __protected=protected, __model=model, **kwargs):
                if _technical_user(request):
                    if __name in {"has_module_permission", "has_view_permission"}:
                        return True
                    if __name == "has_delete_permission":
                        return False
                    if __protected and __model._meta.label_lower == "accounts.roleassignment" and __name == "has_add_permission":
                        from accounts.models import RoleAssignment
                        return not RoleAssignment.objects.filter(
                            role=RoleAssignment.Role.SYSTEM_ADMIN
                        ).exists()
                    return not __protected
                return __original(request, *args, **kwargs)

            setattr(model_admin, method_name, MethodType(permission, model_admin))

        original_queryset = model_admin.get_queryset

        def queryset(self, request, __original=original_queryset, __model=model):
            if _technical_user(request):
                return __model._default_manager.all()
            return __original(request)

        model_admin.get_queryset = MethodType(queryset, model_admin)

        original_readonly = model_admin.get_readonly_fields

        def readonly_fields(self, request, obj=None, __original=original_readonly, __protected=protected, __model=model):
            if _technical_user(request):
                if __protected:
                    return tuple(field.name for field in __model._meta.fields)
                if __model._meta.label_lower == "accounts.user":
                    return ("last_login", "date_joined")
                return ()
            return __original(request, obj)

        model_admin.get_readonly_fields = MethodType(readonly_fields, model_admin)

        if model._meta.label_lower == "accounts.user":
            original_fieldsets = model_admin.get_fieldsets
            technical_add_fieldsets = (
                (None, {"classes": ("wide",), "fields": (
                    "username", "first_name", "last_name", "email", "mobile",
                    "national_id", "password1", "password2",
                )}),
            )
            technical_fieldsets = (
                (None, {"fields": ("username", "password")}),
                ("اطلاعات شخصی", {"fields": ("first_name", "last_name", "email", "mobile", "national_id")}),
                ("دسترسی فنی Django", {"fields": (
                    "is_active", "is_staff", "is_superuser", "groups", "user_permissions",
                    "must_change_password", "mfa_enabled",
                )}),
                ("اطلاعات سازگاری", {"fields": ("role", "company", "insurer")}),
                ("تاریخ‌ها", {"fields": ("last_login", "date_joined")}),
            )

            def user_fieldsets(self, request, obj=None, __original=original_fieldsets):
                if _technical_user(request):
                    return technical_add_fieldsets if obj is None else technical_fieldsets
                return __original(request, obj)

            model_admin.get_fieldsets = MethodType(user_fieldsets, model_admin)

            original_form = model_admin.get_form

            def user_form(self, request, obj=None, **kwargs):
                if _technical_user(request) and obj is None:
                    kwargs["form"] = TechnicalUserCreationForm
                return original_form(request, obj, **kwargs)

            model_admin.get_form = MethodType(user_form, model_admin)

        model_admin._technical_access_installed = True
