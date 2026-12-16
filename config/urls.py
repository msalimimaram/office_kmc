from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path, include

from dashboard import views as dashboard_views
from accounts.forms import ThrottledAuthenticationForm
from accounts.views import RequiredPasswordChangeView
from accounts import views as account_views
from accounts import recovery as recovery_views
from accounts.admin_access import install_technical_superuser_admin_access

# Admin autodiscovery has completed before URL configuration is loaded.
install_technical_superuser_admin_access()

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/login/", auth_views.LoginView.as_view(
        template_name="registration/login.html",
        authentication_form=ThrottledAuthenticationForm,
    ), name="login"),
    path("accounts/recovery/", recovery_views.account_recovery, name="account_recovery"),
    path("accounts/recovery/verify/", recovery_views.account_recovery_verify, name="account_recovery_verify"),
    path("accounts/recovery/mobile/", recovery_views.account_recovery_mobile, name="account_recovery_mobile"),
    path("accounts/recovery/complete/", recovery_views.account_recovery_complete, name="account_recovery_complete"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("accounts/password-change/", RequiredPasswordChangeView.as_view(
        template_name="registration/password_change.html", success_url="/"
    ), name="password_change"),
    path("accounts/company-context/", account_views.select_active_company, name="select_active_company"),
    path("accounts/personnel-assignments/", account_views.personnel_assignments, name="personnel_assignments"),
    path("accounts/personnel-assignments/<int:assignment_id>/end/", account_views.personnel_assignment_end, name="personnel_assignment_end"),
    path("accounts/personnel-assignments/<int:assignment_id>/change/", account_views.personnel_assignment_change, name="personnel_assignment_change"),
    path("accounts/appointment-proposals/", account_views.appointment_proposals, name="appointment_proposals"),
    path("accounts/role-appointments/", account_views.role_appointment_proposals, name="role_appointment_proposals"),
    path("accounts/role-appointments/<int:assignment_id>/end/", account_views.role_appointment_end, name="role_appointment_end"),
    path("accounts/notifications/", account_views.notification_list, name="notification_list"),
    path("accounts/notifications/<int:pk>/read/", account_views.notification_mark_read, name="notification_mark_read"),
    path("", dashboard_views.home, name="home"),
    path("dashboard/", dashboard_views.home, name="dashboard"),
    path("organizations/", include("organizations.urls")),
    path("insurance/", include("insurance.urls")),
    path("claims/", include("claims.urls")),
    path("requests/", include("requests_portal.urls")),
    path("tasks/", include("tasks.urls")),
    path("imports/", include("imports.urls")),
    path("documents/", include("documents.urls")),
    path("assets/", include("assets.urls")),
    path("announcements/", include("announcements.urls")),
    path("correspondence/", include("correspondence.urls")),
    path("workflow/", include("workflow.urls")),
    path("reports/", include("reports.urls")),
    path("delegations/", include("delegations.urls")),
    path("reports/performance/", dashboard_views.staff_performance_report, name="staff_performance_report"),
]
