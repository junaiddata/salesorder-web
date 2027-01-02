from django.urls import path

from . import purchase_views, send_views, views

app_name = 'purchaserequest'

urlpatterns = [
    path('', views.request_list, name='list'),
    path('new/', views.request_form, name='new'),
    path('items/', views.item_search, name='item_search'),
    path('brands/', views.brand_list, name='brands'),
    path('brands/items/', views.brand_items, name='brand_items'),
    path('<int:pk>/', views.request_detail, name='detail'),
    path('<int:pk>/edit/', views.request_form, name='edit'),
    path('<int:pk>/decide/', views.request_decide, name='decide'),
    path('<int:pk>/purchase/', purchase_views.request_purchase, name='purchase'),
    path('<int:pk>/price-answer/', purchase_views.request_price_answer, name='price_answer'),
    path('<int:pk>/ordered/', views.request_ordered, name='ordered'),
    path('<int:pk>/send/', send_views.request_send, name='send'),
    path('<int:pk>/delete/', views.request_delete, name='delete'),
    path('<int:pk>/export/pdf/', views.request_export, {'fmt': 'pdf'}, name='export_pdf'),
    path('<int:pk>/export/excel/', views.request_export, {'fmt': 'excel'}, name='export_excel'),
]
