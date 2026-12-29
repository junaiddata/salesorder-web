from django.contrib import admin

from .models import Branch, Department, PurchaseRequest, PurchaseRequestItem


@admin.register(Branch, Department)
class ChoiceAdmin(admin.ModelAdmin):
    list_display = ('name', 'is_active')
    list_editable = ('is_active',)
    search_fields = ('name',)


class PurchaseRequestItemInline(admin.TabularInline):
    model = PurchaseRequestItem
    extra = 0
    raw_id_fields = ('item',)


@admin.register(PurchaseRequest)
class PurchaseRequestAdmin(admin.ModelAdmin):
    list_display = ('number', 'requested_by', 'branch', 'department', 'needed_by', 'status', 'created_at')
    list_filter = ('status', 'branch', 'department')
    search_fields = ('requested_by__username', 'lines__item_code')
    inlines = [PurchaseRequestItemInline]
    exclude = ('sap_number',)    # not used for now
