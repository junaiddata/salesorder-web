from django.contrib import admin

from .models import (ApprovalAction, ApprovalLevel, Branch, Department, Purchaser, PurchaseRequest,
                     PurchaseRequestItem, SupplierContact, SupplierEmail)


@admin.register(Branch, Department)
class ChoiceAdmin(admin.ModelAdmin):
    list_display = ('name', 'is_active')
    list_editable = ('is_active',)
    search_fields = ('name',)


@admin.register(ApprovalLevel)
class ApprovalLevelAdmin(admin.ModelAdmin):
    list_display = ('number', 'name', 'approver_names')
    list_display_links = ('name',)
    readonly_fields = ('number',)
    filter_horizontal = ('approvers',)

    @admin.display(description='approvers')
    def approver_names(self, level):
        return ', '.join(level.approvers.values_list('username', flat=True)) or '-'

    # The three levels are fixed; only their names and people change.
    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Purchaser)
class PurchaserAdmin(admin.ModelAdmin):
    list_display = ('__str__', 'user_names')
    readonly_fields = ('source',)
    filter_horizontal = ('users',)    # add a second person as backup

    @admin.display(description='users')
    def user_names(self, purchaser):
        return ', '.join(purchaser.users.values_list('username', flat=True)) or '-'

    # Only Local and Import exist.
    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ApprovalActionInline(admin.TabularInline):
    model = ApprovalAction
    extra = 0
    fields = readonly_fields = ('level_name', 'user', 'approved', 'decision', 'note', 'created_at')
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


class PurchaseRequestItemInline(admin.TabularInline):
    model = PurchaseRequestItem
    extra = 0
    raw_id_fields = ('item',)


@admin.register(PurchaseRequest)
class PurchaseRequestAdmin(admin.ModelAdmin):
    list_display = ('number', 'requested_by', 'branch', 'department', 'needed_by', 'status', 'created_at')
    list_filter = ('status', 'branch', 'department')
    search_fields = ('requested_by__username', 'lines__item_code')
    inlines = [PurchaseRequestItemInline, ApprovalActionInline]
    exclude = ('sap_number',)    # not used for now


@admin.register(SupplierContact)
class SupplierContactAdmin(admin.ModelAdmin):
    list_display = ('key', 'email')
    search_fields = ('key', 'email')


@admin.register(SupplierEmail)
class SupplierEmailAdmin(admin.ModelAdmin):
    list_display = ('request', 'supplier', 'to', 'user', 'status', 'created_at')
    list_filter = ('status',)
    search_fields = ('supplier', 'to')

    # A history: it is only read.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
