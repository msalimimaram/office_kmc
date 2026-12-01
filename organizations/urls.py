from django.urls import path
from . import views
urlpatterns = [
    path("", views.people_list, name="people_list"),
    path("leadership-titles/", views.company_leadership_titles, name="company_leadership_titles"),
    path("person-changes/", views.person_change_list, name="person_change_list"),
    path("person-changes/new/", views.person_change_create, name="person_change_create"),
    path("person-changes/<int:pk>/", views.person_change_detail, name="person_change_detail"),
    path("data-issues/", views.person_data_issue_list, name="person_data_issue_list"),
    path("data-issues/<int:pk>/assign/", views.person_data_issue_assign, name="person_data_issue_assign"),
    path("data-issues/<int:pk>/complete/", views.person_data_issue_complete, name="person_data_issue_complete"),
]
