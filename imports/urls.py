from django.urls import path

from . import wizard

urlpatterns = [
    path("", wizard.import_center, name="import_center"),
    path("claims/", wizard.profile_import, {"profile": "claims"}, name="claim_import"),
    path("claims/<int:batch_id>/confirm/", wizard.profile_import_confirm, name="claim_import_confirm"),
    path("people/", wizard.profile_import, {"profile": "people_roster"}, name="people_import"),
    path("contracts/", wizard.profile_import, {"profile": "contracts"}, name="contract_import"),
    path("assets/", wizard.profile_import, {"profile": "assets"}, name="asset_import"),
    path("batches/<int:batch_id>/confirm/", wizard.profile_import_confirm, name="profile_import_confirm"),
    path("batches/<int:batch_id>/errors.xlsx", wizard.import_batch_errors_export, name="import_batch_errors_export"),
    path("batches/<int:batch_id>/discard/", wizard.discard_insured_roster_batch, name="discard_insured_roster_batch"),
    path("insured-roster/export.xlsx", wizard.insured_roster_export, name="insured_roster_export"),
    path("<slug:profile>/sample/", wizard.profile_sample, name="import_sample"),
    path("<slug:profile>/template/", wizard.download_profile_template, name="import_template"),
    path("<slug:profile>/", wizard.profile_import, name="profile_import"),
]
