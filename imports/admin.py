from django.contrib import admin

from .models import ImportBatch, InsuredRosterRecord


@admin.register(ImportBatch)
class ImportBatchAdmin(admin.ModelAdmin):
    list_display = ("batch_number", "source_type", "uploaded_by", "status", "total_rows", "valid_rows", "invalid_rows", "reviewed_by", "reviewed_at", "created_at")
    list_filter = ("status", "source_type", "created_at")
    search_fields = ("batch_number", "uploaded_by__username", "reviewed_by__username")
    readonly_fields = tuple(field.name for field in ImportBatch._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(InsuredRosterRecord)
class InsuredRosterRecordAdmin(admin.ModelAdmin):
    list_display = (
        "person", "company", "policy_number", "endorsement_number",
        "version", "source_row", "approved_by", "created_at",
    )
    list_filter = ("company", "created_at")
    search_fields = (
        "person__national_id", "person__first_name", "person__last_name",
        "policy_number", "member_code", "batch__batch_number",
    )
    readonly_fields = tuple(field.name for field in InsuredRosterRecord._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
