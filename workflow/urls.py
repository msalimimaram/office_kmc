from django.urls import path

from . import views

urlpatterns = [
    path("catalog/", views.workflow_catalog, name="workflow_catalog"),
    path("governance/", views.workflow_governance, name="workflow_governance"),
    path("governance/<int:definition_pk>/steps/<int:step_pk>/sla/", views.workflow_step_sla_set, name="workflow_step_sla_set"),
    path("governance/<int:pk>/approve/", views.workflow_definition_approve, name="workflow_definition_approve"),
    path("", views.workflow_case_list, name="workflow_case_list"),
    path("<int:pk>/", views.workflow_case_detail, name="workflow_case_detail"),
    path("<int:pk>/satisfaction/", views.workflow_satisfaction_submit, name="workflow_satisfaction_submit"),
    path("<int:pk>/satisfaction/submitted/", views.workflow_satisfaction_submitted, name="workflow_satisfaction_submitted"),
]
