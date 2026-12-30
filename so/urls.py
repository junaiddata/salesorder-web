from django.urls import path
from . import views
from so.views import *
from . import views_quotation
from . import followup_reminders
from . import item_catalog_views
from . import item_catalog_export
from . import sap_salesorder_views
from . import sap_purchaseorder_views
from . import sap_purchaseorder_pdf_export
from . import detailed_purchase_analysis_views
from . import detailed_purchase_cost_views
from . import purchase_import_local_views
from . import item_monthly_sales_views
from . import item_average_sales_views
from . import item_monthly_sales_budget
from . import item_monthly_sales_qty
from . import item_monthly_sales_customers
from . import po_receiving_views
from . import po_updates_export
from . import finance_statement_views
from . import finance_statement_pdf_export
from . import customer_analysis_views
from . import credit_memo_analysis_views
from . import purchase_stock_requirement_views
from . import quotation_item_analysis_views
from . import item_quoted_analysis_pdf_export
from . import item_sold_analysis_views
from . import item_sold_analysis_pdf_export
from . import historical_sales_views
from . import historical_sales_export
from . import accounts_recording_views
from . import brandwise_sales_analysis_views
from . import brandwise_quotation_matrix_views
from . import supplier_brandwise_item_analysis_views
from . import api_item_quotation_totals_views
from . import customer_quotation_conversion_views
from . import customer_item_monthwise_analysis_views
from . import customer_item_yearwise_analysis_views

urlpatterns = [
    path('upload-items/', views.upload_items, name='upload_items'),
    path('upload-customers/', views.upload_customers, name='upload_customers'),
    # path('create-sales-order/', views.create_sales_order, name='create_sales_order'),
    path('create/', views.create_sales_order, name='create_sales_order'),
    path('get_items_by_firm/', views.get_items_by_firm, name='get_items_by_firm'),
    path('get_item_stock/', views.get_item_stock, name='get_item_stock'),
    path('sales-orders/', views.view_sales_orders, name='view_sales_orders'),
    path('sales-orders/ajax/', views.view_sales_orders_ajax, name='view_sales_orders_ajax'),
    path('sales-order-details/<int:order_id>/', views.view_sales_order_details, name='view_sales_order_details'),
    path('get_customers_by_salesman/', views.get_customers_by_salesman, name='get_customers_by_salesman'),
    path('get_item_price/', views.get_item_price, name='get_item_price'),
    path('', views.login_view, name='login'),
    path('home/', views.home, name='home'),
    path('logout/', views.logout_view, name='logout'),
    path('orders/<int:order_id>/export/', views.export_sales_order_to_excel, name='export_sales_order_to_excel'),
    path('orders/<int:order_id>/export_pdf/', views.export_sales_order_to_pdf, name='export_sales_order_to_pdf'),
    path('sales_home/', views.sales_home, name='sales_home'),

    ############### CUSTOMER MANAGEMENT ##################
    path('customers/', views.customer_list, name='customer_list'),
    path('customers/add/', views.add_customer, name='add_customer'),
    path('customers/delete/<int:customer_id>/', views.delete_customer, name='delete_customer'),
    path('customers/sync-finance/', views.sync_customer_finance_summary, name='sync_customer_finance_summary'),
    path('customers/sync-finance-form/', views.sync_customer_finance_form, name='sync_customer_finance_form'),
    path('customers/sync-payment-details-form/', views.sync_payment_details_form, name='sync_payment_details_form'),
    path('customers/sync-finance-api-receive/', views.sync_customer_finance_api_receive, name='sync_customer_finance_api_receive'),
    path('customers/sync-payment-details-api-receive/', views.sync_payment_details_api_receive, name='sync_payment_details_api_receive'),

    path('settings/', views.sync_settings, name='sync_settings'),
    path('settings/sync/', views.sync_settings_form, name='sync_settings_form'),
    path('settings/sync-all/', views.sync_all_sales_data_form, name='sync_all_sales_data'),
    path('settings/sync-cancellation-invoices/', views.sync_cancellation_invoices_form, name='sync_cancellation_invoices_form'),
    path('settings/check-margins/', views.check_salesorder_margins_form, name='check_salesorder_margins_form'),

    ############### FINANCE STATEMENT ##################
    path('finance-statement/', finance_statement_views.finance_statement_list, name='finance_statement_list'),
    path('finance-statement/<int:customer_id>/', finance_statement_views.finance_statement_detail, name='finance_statement_detail'),
    path('finance-statement/<int:customer_id>/save-credit-edit/', finance_statement_views.save_finance_credit_edit, name='save_finance_credit_edit'),
    path('finance-statement/<int:customer_id>/save-internal-remarks/', finance_statement_views.save_finance_internal_remarks, name='save_finance_internal_remarks'),
    path('finance-statement/credit-edits/', finance_statement_views.finance_credit_edit_list, name='finance_credit_edit_list'),
    path('finance-statement/unmapped-salesmen/', finance_statement_views.finance_unmapped_salesman_list, name='finance_unmapped_salesman_list'),
    path('finance-statement/export/', finance_statement_views.export_finance_statement_list_excel, name='export_finance_statement_list_excel'),
    path('finance-statement/export-pdf/', finance_statement_pdf_export.export_finance_statement_list_pdf, name='export_finance_statement_list_pdf'),
    path('finance-statement/<int:customer_id>/export/', finance_statement_views.export_finance_statement_detail_excel, name='export_finance_statement_detail_excel'),
    path('finance-statement/<int:customer_id>/export-pdf/', finance_statement_pdf_export.export_finance_statement_detail_pdf, name='export_finance_statement_detail_pdf'),
    path('finance-statement/<int:customer_id>/export-customer-statement-pdf/', finance_statement_pdf_export.export_customer_statement_pdf, name='export_customer_statement_pdf'),
    path('finance-statement/credit-edits/export-pdf/', finance_statement_pdf_export.export_finance_credit_edit_list_pdf, name='export_finance_credit_edit_list_pdf'),

    ################ ITEM MANAGEMENT ##################
    path('items/', views.item_list, name='item_list'),
    path('items/catalog/', item_catalog_views.item_catalog, name='item_catalog'),
    path('items/catalog/a/<int:pk>/photo/', item_catalog_views.item_catalog_a_photo, name='item_catalog_a_photo'),
    path('items/catalog/a/<int:pk>/datasheet/', item_catalog_views.item_catalog_a_datasheet, name='item_catalog_a_datasheet'),
    path('items/catalog/a/<int:pk>/upload/', item_catalog_views.item_catalog_a_upload, name='item_catalog_a_upload'),
    path('items/catalog/a/<int:pk>/remove/', item_catalog_views.item_catalog_a_remove, name='item_catalog_a_remove'),
    path('items/catalog/<int:pk>/photo/', item_catalog_views.item_catalog_photo, name='item_catalog_photo'),
    path('items/catalog/<int:pk>/datasheet/', item_catalog_views.item_catalog_datasheet, name='item_catalog_datasheet'),
    path('items/catalog/<int:pk>/upload/', item_catalog_views.item_catalog_upload, name='item_catalog_upload'),
    path('items/catalog/<int:pk>/remove/', item_catalog_views.item_catalog_remove, name='item_catalog_remove'),
    path('items/catalog/<int:pk>/edit/', item_catalog_views.item_catalog_edit, name='item_catalog_edit'),
    path('items/catalog/<int:pk>/delete/', item_catalog_views.item_catalog_delete, name='item_catalog_delete'),
    path('items/catalog/export/excel/', item_catalog_export.item_catalog_export_excel, name='item_catalog_export_excel'),
    path('items/catalog/export/pdf/', item_catalog_export.item_catalog_export_pdf, name='item_catalog_export_pdf'),
    path('items/add/', views.item_create, name='item_create'),
    path('items/edit/<int:pk>/', views.item_edit, name='item_edit'),
    path('items/delete/<int:pk>/', views.item_delete, name='item_delete'),
    path('ajax/item-list/', views.item_list_ajax, name='item_list_ajax'),


    path('detail6145/', views.details, name='detail6145'),



    #######REST API ENDPOINTS########
    path('api/salesorder/', SalesOrderCreateView.as_view()),
    path('api/customers_by_salesman/', CustomerBySalesmanView.as_view()),
    path('api/items_by_firm/', ItemsByFirm.as_view()),
    path('api/get_item_price/', ItemPriceView.as_view()),
    path('api/firms/', UniqueFirms.as_view()),
    path('api/salesmen/', SalesmanList.as_view()),
    path('api/salesorders/', SalesOrderListAPI.as_view()),
    path('api/salesorders/<int:pk>/', SalesOrderDetailAPI.as_view()),
    path('api/login/', LoginView.as_view(), name='api-login'),


    path('api/customers/', CustomerListView.as_view(), name='customer-list'),
    path('api/customers/create/', CreateCustomerView.as_view(), name='customer-create'),
    path('api/customers/<int:pk>/', CustomerDetailView.as_view(), name='customer-detail'),


    path('upload/credit/', views.upload_customer_credit_excel, name='upload_customer_credit_excel'),
    path('api/total-outstanding/', total_outstanding_sum, name='total_outstanding_api'),
    path("api/items-search/", views.items_search, name="items_search"),
    path('sales-order/<int:order_id>/edit/', views.edit_sales_order, name='edit_sales_order'),
    path('sales-order/<int:order_id>/delete/', views.delete_sales_order, name='delete_sales_order'),

    path('api/get-last-location/<int:customer_id>/', get_last_location, name='get_last_location'),
    path('sales-orders/<int:order_id>/so-created/', views.mark_so_created, name='mark_so_created'),
    path('sales-orders/<int:order_id>/direct-so-created/', views.direct_mark_so_created, name='direct_mark_so_created'),
    

    path('api/items-search/', views.items_search, name='items_search'),
    path('api/get-item-details/', views.get_item_details, name='get_item_details'),

    # Quotation URLs
    path('quotations/', views_quotation.view_quotations, name='view_quotations'),
    path('quotations/combined/', views_quotation.combined_quotations_list, name='combined_quotations_list'),
    path('quotations/combined/export-consolidated-excel/', views_quotation.export_combined_quotations_consolidated_excel, name='export_combined_quotations_consolidated_excel'),
    path('quotations/combined/export-items-excel/', views_quotation.export_combined_quotations_items_excel, name='export_combined_quotations_items_excel'),
    path('quotations/combined/export-consolidated-pdf/', views_quotation.export_combined_quotations_consolidated_pdf, name='export_combined_quotations_consolidated_pdf'),
    path('quotations/combined/export-items-pdf/', views_quotation.export_combined_quotations_items_pdf, name='export_combined_quotations_items_pdf'),
    path('quotations/ajax/', views_quotation.view_quotations_ajax, name='view_quotations_ajax'),
    path('quotations/export-consolidated-excel/', views_quotation.export_inapp_quotations_consolidated_excel, name='export_inapp_quotations_consolidated_excel'),
    path('quotations/export-items-excel/', views_quotation.export_inapp_quotations_items_excel, name='export_inapp_quotations_items_excel'),
    path('quotations/create/', views_quotation.create_quotation, name='create_quotation'),
    path('quotations/customer-details/', views_quotation.quotation_customer_details, name='quotation_customer_details'),
    path('quotations/<int:quotation_id>/details/', views_quotation.view_quotation_details, name='view_quotation_details'),
    path('quotations/<int:quotation_id>/edit/', views_quotation.edit_quotation, name='edit_quotation'),
    path('quotations/<int:quotation_id>/export/', views_quotation.export_quotation_to_pdf, name='export_quotation_to_pdf'),
    path('quotations/<int:quotation_id>/export-excel/', views_quotation.export_quotation_to_excel, name='export_quotation_to_excel'),
    path('quotations/<int:quotation_id>/send-email/', views_quotation.send_quotation_email, name='send_quotation_email'),
    path('quotations/<int:quotation_id>/convert-to-so/', views_quotation.convert_quotation_to_sales_order, name='convert_quotation_to_sales_order'),

]

# Quotation URLs (order matters: ajax BEFORE detail)
from . import sap_quotation_views

urlpatterns += [
    path('sapquotations/upload/', views.upload_quotations, name='upload_quotations'),
    path('sapquotations/sync-api/', sap_quotation_views.sync_quotations_from_api, name='sync_quotations_api'),
    path('sapquotations/sync-api-receive/', sap_quotation_views.sync_quotations_api_receive, name='sync_quotations_api_receive'),
    path('sapquotations/', views.quotation_list, name='quotation_list'),
    path('sapquotations/ajax/', views.quotation_search, name='quotation_search'),
    path('sapquotations/<str:q_number>/', views.quotation_detail, name='quotation_detail'),
    path('sapquotations/<str:q_number>/export/', views.export_sap_quotation_pdf, name='export_sap_quotation_pdf'),
    path('sapquotations/<str:q_number>/export-excel/', views.export_sap_quotation_excel, name='export_sap_quotation_excel'),
    path('old-pi/<str:q_number>/export/', sap_salesorder_views.export_old_pi_pdf, name='export_old_pi_pdf'),
    path("sapquotations/<str:q_number>/remarks/", views.quotation_update_remarks, name="quotation_update_remarks"),
    path("sapquotations/<str:q_number>/followup/", views.quotation_add_followup, name="quotation_add_followup"),
    path("sapquotations/<str:q_number>/followup/<int:followup_id>/delete/", views.quotation_delete_followup, name="quotation_delete_followup"),
    path("sapquotations/<str:q_number>/close/", views.quotation_close, name="quotation_close"),
    path('followup-reminders/due/', followup_reminders.due, name='followup_reminders_due'),
    path('followup-reminders/act/', followup_reminders.act, name='followup_reminders_act'),
    path('followup-reminders/widget.js', followup_reminders.widget_js, name='followup_reminders_js'),
    path('update-device-location/', update_device_location, name='update_device_location'),
        # 1. Export the List (Summary)
    path('quotations/export-list/', views.export_quotation_list_pdf, name='export_quotation_list_pdf'),

    # SAP Salesorder URLs
    path('sapsalesorders/upload/', sap_salesorder_views.upload_salesorders, name='upload_salesorders'),
    path('sapsalesorders/upload-nfref/', sap_salesorder_views.upload_nfref_excel, name='upload_nfref_excel'),
    path('sapsalesorders/sync-api/', sap_salesorder_views.sync_salesorders_from_api, name='sync_salesorders_api'),
    path('sapsalesorders/sync-api-receive/', sap_salesorder_views.sync_salesorders_api_receive, name='sync_salesorders_api_receive'),
    # Detailed Purchase Analysis (open + closed POs, with warehouse) - separate from sappurchaseorders/
    path('detailed-purchase-analysis/sync-receive-invoices/', detailed_purchase_analysis_views.detailed_purchase_analysis_receive, name='detailed_purchase_analysis_receive'),
    path('detailed-purchase-analysis/', detailed_purchase_analysis_views.detailed_purchase_analysis_list, name='detailed_purchase_analysis_list'),
    path('detailed-purchase-analysis/export-pdf/', detailed_purchase_analysis_views.detailed_purchase_analysis_export_pdf, name='detailed_purchase_analysis_export_pdf'),
    path('detailed-purchase-analysis/monthly-cost/', detailed_purchase_cost_views.detailed_purchase_monthly_cost, name='detailed_purchase_monthly_cost'),
    path('detailed-purchase-analysis/monthly-cost/import-local/', purchase_import_local_views.import_local_report, name='purchase_import_local'),
    path('detailed-purchase-analysis/monthly-cost/import-local/settings/', purchase_import_local_views.import_settings, name='purchase_import_settings'),
    path('detailed-purchase-analysis/<str:po_number>/',detailed_purchase_analysis_views.detailed_purchase_analysis_detail, name='detailed_purchase_analysis_detail'),
    path('sappurchaseorders/sync-api/', sap_purchaseorder_views.sync_purchaseorders_from_api, name='sync_purchaseorders_api'),
    path('sappurchaseorders/sync-api-receive/', sap_purchaseorder_views.sync_purchaseorders_api_receive, name='sync_purchaseorders_api_receive'),
    path('sappurchaseorders/api/item-totals/', sap_purchaseorder_views.api_open_purchaseorder_item_totals, name='api_open_purchaseorder_item_totals'),
    path('sappurchaseorders/', sap_purchaseorder_views.purchaseorder_list, name='purchaseorder_list'),
    path('sappurchaseorders/ajax/', sap_purchaseorder_views.purchaseorder_search, name='purchaseorder_search'),
    path('sappurchaseorders/export-excel/', sap_purchaseorder_views.export_purchaseorder_list_excel, name='export_purchaseorder_list_excel'),
    path('sappurchaseorders/export-pdf/', sap_purchaseorder_pdf_export.export_purchaseorder_list_pdf, name='export_purchaseorder_list_pdf'),
    path('po-updates/', po_receiving_views.po_receiving_list, name='po_receiving_list'),
    path('po-updates/ajax/', po_receiving_views.po_receiving_search, name='po_receiving_search'),
    path('po-updates/export-excel/', po_updates_export.export_po_updates_excel, name='export_po_updates_excel'),
    path('po-updates/export-pdf/', po_updates_export.export_po_updates_pdf, name='export_po_updates_pdf'),
    path('po-updates/<str:po_number>/', po_receiving_views.po_receiving_detail, name='po_receiving_detail'),
    path('po-updates/<str:po_number>/add/', po_receiving_views.po_receiving_add, name='po_receiving_add'),
    path('po-updates/<str:po_number>/<int:receipt_id>/edit/', po_receiving_views.po_receiving_edit, name='po_receiving_edit'),
    path('po-updates/<str:po_number>/<int:receipt_id>/delete/', po_receiving_views.po_receiving_delete, name='po_receiving_delete'),
    path('sappurchaseorders/<str:po_number>/', sap_purchaseorder_views.purchaseorder_detail, name='purchaseorder_detail'),
    path('sappurchaseorders/<str:po_number>/export/', sap_purchaseorder_views.export_sap_purchaseorder_pdf, name='export_sap_purchaseorder_pdf'),
    path('sappurchaseorders/<str:po_number>/export-open/', sap_purchaseorder_views.export_sap_purchaseorder_open_items_pdf, name='export_sap_purchaseorder_open_items_pdf'),
    path('sapsalesorders/', sap_salesorder_views.salesorder_list, name='salesorder_list'),
    path('sapsalesorders/stats/', sap_salesorder_views.salesorder_list_stats, name='salesorder_list_stats'),
    path('sapsalesorders/ajax/', sap_salesorder_views.salesorder_search, name='salesorder_search'),
    # Static paths must come before <so_number> or "export-list" is treated as an SO number (404).
    path('sapsalesorders/export-list/', sap_salesorder_views.export_salesorder_list_pdf, name='export_salesorder_list_pdf'),
    path('sapsalesorders/export-excel/', sap_salesorder_views.export_salesorder_list_excel, name='export_salesorder_list_excel'),
    path('sapsalesorders/<str:so_number>/', sap_salesorder_views.salesorder_detail, name='salesorder_detail'),
    path('sapsalesorders/<str:so_number>/view-pdf/', sap_salesorder_views.sap_salesorder_view_pdf, name='sap_salesorder_view_pdf'),
    path('sapsalesorders/<str:so_number>/export/', sap_salesorder_views.export_sap_salesorder_pdf, name='export_sap_salesorder_pdf'),
    path('sapsalesorders/<str:so_number>/export-excel/', sap_salesorder_views.export_sap_salesorder_excel, name='export_sap_salesorder_excel'),
    path('sapsalesorders/<str:so_number>/export-open/', sap_salesorder_views.export_sap_salesorder_open_items_pdf, name='export_sap_salesorder_open_items_pdf'),
    path('sapsalesorders/<str:so_number>/remarks/', sap_salesorder_views.salesorder_update_remarks, name='salesorder_update_remarks'),
    path('sapsalesorders/<str:so_number>/management-remarks/', sap_salesorder_views.salesorder_update_management_remarks, name='salesorder_update_management_remarks'),
    path('sapsalesorders/<str:so_number>/send-remarks-telegram/', sap_salesorder_views.salesorder_send_remarks_telegram, name='salesorder_send_remarks_telegram'),
    path('sapsalesorders/<str:so_number>/send-remarks-telegram-pdf/', sap_salesorder_views.salesorder_send_remarks_telegram_pdf, name='salesorder_send_remarks_telegram_pdf'),
    path('sapsalesorders/<str:so_number>/salesman-remarks/', sap_salesorder_views.salesorder_update_salesman_remarks, name='salesorder_update_salesman_remarks'),
    path('sapsalesorders/item/revised-price/', sap_salesorder_views.salesorder_item_save_revised_price, name='salesorder_item_save_revised_price'),
    path('sapsalesorders/<str:so_number>/revised-margin.json', sap_salesorder_views.salesorder_revised_margin_json, name='salesorder_revised_margin_json'),
    path('sapsalesorders/<str:so_number>/approval/', sap_salesorder_views.salesorder_update_approval, name='salesorder_update_approval'),
    path('sapsalesorders/<str:so_number>/finance-approval/', sap_salesorder_views.salesorder_update_finance_approval, name='salesorder_update_finance_approval'),
    
    # SAP AR Invoice URLs
    path('saparinvoices/sync-api/', sap_salesorder_views.sync_arinvoices_from_api, name='sync_arinvoices_api'),
    path('saparinvoices/sync-api-receive/', sap_salesorder_views.sync_arinvoices_api_receive, name='sync_arinvoices_api_receive'),
    path('saparinvoices/export-excel/', sap_salesorder_views.export_arinvoice_list_excel, name='export_arinvoice_list_excel'),
    path('saparinvoices/export-pdf/', sap_salesorder_views.export_arinvoice_list_pdf, name='export_arinvoice_list_pdf'),
    # Combined Sales Invoices URLs (must come before detail route)
    path('saparinvoices/analysis/', sap_salesorder_views.sales_analysis_dashboard, name='sales_analysis_dashboard'),
    path('saparinvoices/item-analysis/', sap_salesorder_views.item_analysis, name='item_analysis'),
    path('saparinvoices/item-classification/', sap_salesorder_views.item_classification_summary, name='item_classification_summary'),
    path('saparinvoices/purchase-stock-requirement/', purchase_stock_requirement_views.purchase_stock_requirement, name='purchase_stock_requirement'),
    path('saparinvoices/purchase-stock-requirement/export-excel/', purchase_stock_requirement_views.export_purchase_stock_requirement_excel, name='export_purchase_stock_requirement_excel'),
    path('api/item-analysis-totals/', purchase_stock_requirement_views.api_item_analysis_totals, name='api_item_analysis_totals'),
    path('api/item-quotation-totals/', api_item_quotation_totals_views.api_item_quotation_totals, name='api_item_quotation_totals'),
    path('saparinvoices/quotation-conversion/', sap_salesorder_views.quotation_conversion_analysis, name='quotation_conversion_analysis'),
    path('saparinvoices/customer-quotation-conversion/', customer_quotation_conversion_views.customer_quotation_conversion, name='customer_quotation_conversion'),
    path('saparinvoices/item-analysis/export-pdf/', sap_salesorder_views.export_item_analysis_pdf, name='export_item_analysis_pdf'),
    path('saparinvoices/item-analysis/export-excel/', sap_salesorder_views.export_item_analysis_excel, name='export_item_analysis_excel'),
    path('saparinvoices/customer-analysis/', customer_analysis_views.customer_analysis, name='customer_analysis'),
    path('saparinvoices/customer-analysis/export-pdf/', customer_analysis_views.export_customer_analysis_pdf, name='export_customer_analysis_pdf'),
    path('saparinvoices/credit-memo-analysis/', credit_memo_analysis_views.itemwise_credit_memo_analysis, name='credit_memo_analysis'),
    path('saparinvoices/item-quoted-analysis/', quotation_item_analysis_views.item_quoted_analysis, name='item_quoted_analysis'),
    path('saparinvoices/brandwise-quotation-analysis/', views.brandwise_quotation_analysis, name='brandwise_quotation_analysis'),
    path('saparinvoices/brandwise-quotation-matrix/', brandwise_quotation_matrix_views.brandwise_quotation_matrix, name='brandwise_quotation_matrix'),
    path('saparinvoices/supplier-brandwise-item-analysis/', supplier_brandwise_item_analysis_views.supplier_brandwise_item_analysis, name='supplier_brandwise_item_analysis'),
    path('saparinvoices/supplier-brandwise-item-analysis/export-excel/', supplier_brandwise_item_analysis_views.export_supplier_brandwise_item_analysis_excel, name='export_supplier_brandwise_item_analysis_excel'),
    path('saparinvoices/supplier-brandwise-item-analysis/export-pdf/', supplier_brandwise_item_analysis_views.export_supplier_brandwise_item_analysis_pdf, name='export_supplier_brandwise_item_analysis_pdf'),
    path('saparinvoices/brandwise-sales-analysis/', brandwise_sales_analysis_views.brandwise_sales_analysis, name='brandwise_sales_analysis'),
    path('saparinvoices/brandwise-sales-analysis/export-excel/', brandwise_sales_analysis_views.export_brandwise_sales_analysis_excel, name='export_brandwise_sales_analysis_excel'),
    path('saparinvoices/brandwise-sales-analysis/export-pdf/', brandwise_sales_analysis_views.export_brandwise_sales_analysis_pdf, name='export_brandwise_sales_analysis_pdf'),
    path('item-monthly-sales/', item_monthly_sales_views.item_monthly_sales, name='item_monthly_sales'),
    path('item-monthly-sales/lines/', item_monthly_sales_views.item_monthly_sales_lines, name='item_monthly_sales_lines'),
    path('item-monthly-sales/budget/', item_monthly_sales_budget.save_item_budget, name='item_monthly_sales_budget'),
    path('item-monthly-sales/price/', item_monthly_sales_qty.save_plan_price, name='item_monthly_sales_price'),
    path('item-monthly-sales/percent/', item_monthly_sales_qty.save_plan_percent, name='item_monthly_sales_percent'),
    path('item-monthly-sales/closing-stock/', item_monthly_sales_qty.save_closing_stock, name='item_monthly_sales_closing_stock'),
    path('item-monthly-sales/customers/', item_monthly_sales_customers.item_monthly_sales_customers, name='item_monthly_sales_customers'),
    path('item-monthly-sales/customers/items/', item_monthly_sales_customers.item_monthly_sales_customer_items, name='item_monthly_sales_customer_items'),
    path('item-average-sales/', item_average_sales_views.item_average_sales, name='item_average_sales'),
    path('item-average-sales/price/', item_average_sales_views.save_item_average_price, name='item_average_sales_price'),
    path('item-average-sales/cost/', item_average_sales_views.save_item_average_cost, name='item_average_sales_cost'),
    path('item-average-sales/qty/', item_average_sales_views.save_item_average_qty, name='item_average_sales_qty'),
    path('saparinvoices/customer-item-monthwise-analysis/', customer_item_monthwise_analysis_views.customer_item_monthwise_analysis, name='customer_item_monthwise_analysis'),
    path('saparinvoices/customer-item-monthwise-analysis/export-pdf/', customer_item_monthwise_analysis_views.export_customer_item_monthwise_analysis_pdf, name='export_customer_item_monthwise_analysis_pdf'),
    path('saparinvoices/customer-item-yearwise-analysis/', customer_item_yearwise_analysis_views.customer_item_yearwise_analysis, name='customer_item_yearwise_analysis'),
    path('saparinvoices/customer-item-yearwise-analysis/export-pdf/', customer_item_yearwise_analysis_views.export_customer_item_yearwise_analysis_pdf, name='export_customer_item_yearwise_analysis_pdf'),
    path('saparinvoices/item-quoted-analysis/export-pdf/', item_quoted_analysis_pdf_export.export_item_quoted_analysis_pdf, name='export_item_quoted_analysis_pdf'),
    path('saparinvoices/item-quoted-analysis/save-proposed-qty/', quotation_item_analysis_views.save_proposed_quantity, name='save_proposed_quantity'),
    path('saparinvoices/item-quoted-analysis/reset-proposed-qty/', quotation_item_analysis_views.reset_proposed_quantities, name='reset_proposed_quantities'),
    path('saparinvoices/item-sold-analysis/', item_sold_analysis_views.item_sold_analysis, name='item_sold_analysis'),
    path('saparinvoices/item-sold-analysis/export-pdf/', item_sold_analysis_pdf_export.export_item_sold_analysis_pdf, name='export_item_sold_analysis_pdf'),
    path('saparinvoices/combined/export-excel/', sap_salesorder_views.export_combined_sales_invoices_excel, name='export_combined_sales_invoices_excel'),
    path('saparinvoices/combined/export-pdf/', sap_salesorder_views.export_combined_sales_invoices_pdf, name='export_combined_sales_invoices_pdf'),
    path('saparinvoices/combined/export-itemwise-excel/', sap_salesorder_views.export_combined_itemwise_excel, name='export_combined_itemwise_excel'),
    path('saparinvoices/combined/', sap_salesorder_views.combined_sales_invoices_list, name='combined_sales_invoices_list'),
    path(
        'saparinvoices/accounts-recording/with-me/',
        accounts_recording_views.accounts_recording_with_me,
        name='accounts_recording_with_me',
    ),
    path('saparinvoices/accounts-recording/activity/', accounts_recording_views.accounts_recording_activity_log, name='accounts_recording_activity_log'),
    path('saparinvoices/accounts-recording/save/', accounts_recording_views.accounts_recording_save, name='accounts_recording_save'),
    path('saparinvoices/accounts-recording/export-excel/', accounts_recording_views.export_accounts_recording_excel, name='export_accounts_recording_excel'),
    path('saparinvoices/accounts-recording/export-pdf/', accounts_recording_views.export_accounts_recording_pdf, name='export_accounts_recording_pdf'),
    path('saparinvoices/accounts-recording/', accounts_recording_views.accounts_recording_list, name='accounts_recording_list'),
    path('saparinvoices/', sap_salesorder_views.arinvoice_list, name='arinvoice_list'),
    path('saparinvoices/<str:invoice_number>/export/', sap_salesorder_views.export_sap_ar_invoice_pdf, name='export_sap_ar_invoice_pdf'),
    path('saparinvoices/<str:invoice_number>/', sap_salesorder_views.arinvoice_detail, name='arinvoice_detail'),
    
    # SAP AR Credit Memo URLs
    path('saparcreditmemos/sync-api/', sap_salesorder_views.sync_arcreditmemos_from_api, name='sync_arcreditmemos_api'),
    path('saparcreditmemos/sync-api-receive/', sap_salesorder_views.sync_arcreditmemos_api_receive, name='sync_arcreditmemos_api_receive'),
    path('saparcreditmemos/', sap_salesorder_views.arcreditmemo_list, name='arcreditmemo_list'),
    path('saparcreditmemos/export-excel/', sap_salesorder_views.export_arcreditmemo_list_excel, name='export_arcreditmemo_list_excel'),
    path('saparcreditmemos/export-pdf/', sap_salesorder_views.export_arcreditmemo_list_pdf, name='export_arcreditmemo_list_pdf'),
    path('saparcreditmemos/<str:credit_memo_number>/export/', sap_salesorder_views.export_sap_ar_creditmemo_pdf, name='export_sap_ar_creditmemo_pdf'),
    path('saparcreditmemos/<str:credit_memo_number>/', sap_salesorder_views.arcreditmemo_detail, name='arcreditmemo_detail'),
    
    # Proforma Invoice (PI) URLs
    path('proformainvoices/export-pdf/', sap_salesorder_views.export_pi_list_pdf, name='export_pi_list_pdf'),
    path('proformainvoices/', sap_salesorder_views.pi_list, name='pi_list'),
    path('proformainvoices/old/', sap_salesorder_views.old_pi_list, name='old_pi_list'),
    path('sapsalesorders/<str:so_number>/pi/create/', sap_salesorder_views.create_pi, name='create_pi'),
    # More specific routes first
    path('pi/<str:pi_number>/edit/', sap_salesorder_views.edit_pi, name='edit_pi'),
    path('pi/<str:pi_number>/export/', sap_salesorder_views.export_pi_pdf, name='export_pi_pdf'),
    path('pi/<str:pi_number>/cancel/', sap_salesorder_views.cancel_pi, name='cancel_pi'),
    path('pi/<str:pi_number>/upload-cheque/', sap_salesorder_views.upload_cheque, name='upload_cheque'),
    path('pi/<str:pi_number>/remove-cheque/', sap_salesorder_views.remove_cheque, name='remove_cheque'),
    path('pi/<str:pi_number>/', sap_salesorder_views.pi_detail, name='pi_detail'),



    ## API endpoint for fast search items 
    path('api/items-search/', items_search_api, name='api_items_search'),



    # Historical Sales (2020-2023)
    path('historical-sales/clear/', historical_sales_views.historical_sales_clear_all, name='historical_sales_clear_all'),
    path('historical-sales/upload/', historical_sales_views.historical_sales_upload, name='historical_sales_upload'),
    path('historical-sales/analysis/', historical_sales_views.historical_sales_analysis_dashboard, name='historical_sales_analysis'),
    path('historical-sales/analysis/export-pdf/', historical_sales_export.export_historical_sales_analysis_pdf, name='historical_sales_analysis_export_pdf'),
    path('historical-sales/analysis/export-excel/', historical_sales_export.export_historical_sales_analysis_excel, name='historical_sales_analysis_export_excel'),
    path('historical-sales/item-analysis/', historical_sales_views.historical_item_analysis, name='historical_sales_item_analysis'),
    path('historical-sales/customer-analysis/', historical_sales_views.historical_customer_analysis, name='historical_sales_customer_analysis'),
    path('historical-sales/item-analysis/export-pdf/', historical_sales_views.export_historical_item_analysis_pdf, name='historical_sales_item_analysis_export_pdf'),
    path('historical-sales/customer-analysis/export-pdf/', historical_sales_views.export_historical_customer_analysis_pdf, name='historical_sales_customer_analysis_export_pdf'),

    path('dashboard/open-so/', views.open_so_dashboard, name='open_so_dashboard'),
    path('dashboard/upload-so/', views.upload_so_data, name='upload_so_data'), # New path
    path('dashboard/open-so/pdf/', views.export_so_pdf, name='export_so_pdf'), # Add this


    path('register-device/', views.register_device, name='register_device'),
    path('approve-device/', views.approve_device, name='approve_device'),
    path('device-pending/', views.device_pending, name='device_pending'),
    
]
