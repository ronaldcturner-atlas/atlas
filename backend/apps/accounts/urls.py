from django.urls import path

from . import api

urlpatterns = [
    path("csrf/", api.csrf_view, name="csrf"),
    path("login/", api.login_view, name="login"),
    path("logout/", api.logout_view, name="logout"),
    path("me/", api.me_view, name="me"),
    path("support/user-onboarding/", api.onboarding_context, name="onboarding_context"),
    path("support/org-setup/organizations/", api.onboarding_organization_create, name="onboarding_organization_create"),
    path("support/user-onboarding/template/<int:organization_id>/", api.onboarding_template, name="onboarding_template"),
    path("support/user-onboarding/validate/", api.onboarding_validate, name="onboarding_validate"),
    path("support/user-onboarding/<int:import_id>/apply/", api.onboarding_apply, name="onboarding_apply"),
    path("support/user-onboarding/<int:import_id>/undo/", api.onboarding_undo, name="onboarding_undo"),
    path("support/user-onboarding/<int:import_id>/results/", api.onboarding_results, name="onboarding_results"),
    path("password/change/", api.change_password, name="change_password"),
    path("development/role-test/", api.development_role_test, name="development_role_test"),
    path("user-directory/", api.user_directory, name="user_directory"),
    path("physicians/", api.physicians_list_create, name="physicians_list_create"),
    path("physicians/<int:physician_id>/", api.physician_detail, name="physician_detail"),
    path("physicians/<int:physician_id>/disable/", api.physician_disable, name="physician_disable"),
    path("physicians/<int:physician_id>/reactivate/", api.physician_reactivate, name="physician_reactivate"),
    path("physicians/<int:physician_id>/password-reset/", api.physician_reset_password, name="physician_reset_password"),
]
