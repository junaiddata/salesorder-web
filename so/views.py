from django.shortcuts import render
import hashlib
import openpyxl
from openpyxl.styles import Font
from django.contrib.auth import logout, authenticate, login
# Create your views here .
# Upload Items file from .xlsx file which contains item_code, item_description, item_firm
from django.http import HttpResponse, Http404
import pandas as pd
from .models import Items,Customer
from django.views.decorators.csrf import csrf_exempt
from django.shortcuts import get_object_or_404, redirect
from .models import SalesOrder, OrderItem
from django.shortcuts import render, get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.http import HttpResponse
from .models import Customer, Items, SalesOrder, OrderItem,Salesman,CustomerPrice,Role
from .item_status import active_items, active_firms, alabama_brand_limit, firms_with_existing, latest_sync_run, limit_to_user_brands
import datetime
from django.contrib.auth.decorators import login_required
from functools import wraps
from django.db import IntegrityError
from django.http import HttpResponseForbidden
from django.views.decorators.http import require_POST
from .forms import CustomerForm, ItemForm
#import reverse
from django.db import transaction
from django.urls import reverse
from django.http import JsonResponse
from .utils import send_telegram_message 
from datetime import date, datetime, timedelta
from django.db.models.functions import Coalesce
from django.db.models import Sum, Value, DecimalField, Count
from django.contrib.auth.decorators import login_required

def role_required(*required_roles):  # Accept multiple roles
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped_view(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return HttpResponseForbidden("You are not authorized to view this page.")
            
            try:
                user_role = request.user.role.role  # Assuming `role` is a related object
                if user_role in required_roles:  # Check if user role is in allowed roles
                    return view_func(request, *args, **kwargs)
            except AttributeError:  # If role doesn't exist
                pass

            return HttpResponseForbidden("You are not authorized to view this page.")
        return _wrapped_view
    return decorator
    



def upload_items(request):
    if request.method == 'POST':
        file = request.FILES['file']
        df = pd.read_excel(file)
        # df['item_code'] = df['item_code'].astype(str).str.rstrip('.0')
        # df['item_upvc'] = df['item_upvc'].astype(str).str.rstrip('.0')
        df['item_code'] = df['item_code'].apply(lambda x: str(int(x)) if isinstance(x, float) and x.is_integer() else str(x))
        df['item_upvc'] = df['item_upvc'].apply(lambda x: str(int(x)) if isinstance(x, float) and x.is_integer() else str(x))

        for index, row in df.iterrows():
            item_code = row['item_code']
            item_description = row['item_description']
            item_upvc = row.get('item_upvc', '')  # Default to empty string if not provided
            item_cost = row.get('item_cost', 0.00)  # Default to 0.00 if not provided
            item_firm = row['item_firm']
            item_price = row.get('item_price', 0.00)  # Default to 0.00 if not provided  # Default to 0 if not provided
            item_stock = row.get('item_stock', 0)  # Default to 0 if not provided
            
            Items.objects.update_or_create(
                item_code=item_code,
                defaults={
                    'item_description': item_description,
                    'item_firm': item_firm,
                    'item_price': item_price,
                    'item_upvc': item_upvc,  # Save UPVC if provided
                    'item_cost': item_cost,  # Save cost if provided
                    'item_stock': item_stock  # Save stock if provided
                }
            )
        
        return HttpResponse("Items uploaded successfully.")
    
    return render(request, 'so/upload_items.html')


# In this code, we define a view `upload_items` that handles the file upload and processes the items from an Excel file.

# View for uploading customer data
def upload_customers(request):
    if request.method == 'POST':
        file = request.FILES['file']
        df = pd.read_excel(file)
        
        # Normalize column names (handle variations)
        df.columns = df.columns.str.strip()
        
        # Map possible column name variations
        code_col = None
        name_col = None
        vat_col = None
        salesman_col = None
        
        for col in df.columns:
            col_lower = col.lower()
            if 'bp code' in col_lower or 'customer_code' in col_lower or 'customer code' in col_lower:
                code_col = col
            elif 'bp name' in col_lower or 'customer_name' in col_lower or 'customer name' in col_lower:
                name_col = col
            elif 'vat' in col_lower and 'number' in col_lower:
                vat_col = col
            elif 'salesman' in col_lower:
                salesman_col = col
        
        if not code_col:
            return HttpResponse("Error: Could not find 'BP Code' or 'Customer Code' column in Excel file.", status=400)
        if not name_col:
            return HttpResponse("Error: Could not find 'BP Name' or 'Customer Name' column in Excel file.", status=400)
        
        updated_count = 0
        created_count = 0
        
        for index, row in df.iterrows():
            customer_code = str(row[code_col]).strip() if pd.notna(row[code_col]) else None
            customer_name = str(row[name_col]).strip() if pd.notna(row[name_col]) else None
            vat_number = str(row[vat_col]).strip() if vat_col and pd.notna(row.get(vat_col)) else None
            salesman_name = str(row[salesman_col]).strip() if salesman_col and pd.notna(row.get(salesman_col)) else None

            if not customer_code or not customer_name:
                continue

            # Get or create the salesman
            salesman = None
            if salesman_name:
                salesman, _ = Salesman.objects.get_or_create(salesman_name=salesman_name)

            # Update or create the customer
            customer, created = Customer.objects.update_or_create(
                customer_code=customer_code,
                defaults={
                    'customer_name': customer_name,
                    'salesman': salesman,
                    'vat_number': vat_number if vat_number else None,
                }
            )
            
            if created:
                created_count += 1
            else:
                updated_count += 1

        return HttpResponse(f"Upload successful! Created: {created_count}, Updated: {updated_count} customers.")
    
    return render(request, 'so/upload_customers.html')

from django.http import JsonResponse
from django.db.models import Q
import json

def get_unique_firms():
    return Items.objects.values_list('item_firm', flat=True).distinct()



@csrf_exempt
@transaction.atomic
def create_sales_order(request):
    if request.method == 'POST':

        division = 'JUNAID' # Default
    
    # OPTION A: Your suggested Username check (Simplest)
        if 'alabama' in request.user.username.lower():
            division = 'ALABAMA'
        from .catalog_ref import line_kwargs, own_catalog_enabled, resolve_items
        if own_catalog_enabled():
            # Same rule as the quotation page: an "alabama" username, an Alabama-role admin, or the company that
            # an so / manager admin picked on the form. The items offered on the page follow this same division.
            from .views_quotation import _quotation_creation_division
            division = _quotation_creation_division(request, request.POST.get('division'))
        try:
            customer_id = request.POST.get('customer')
            new_customer_name = request.POST.get('new_customer_name', '').strip()

            # Validate that we have either an existing customer or a new customer name
            if not customer_id and not new_customer_name:
                messages.error(request, 'Please select a customer or enter a new customer name.')
                return redirect('create_sales_order')

            # Handle customer creation/selection
            if new_customer_name:
                # Find the highest numeric suffix across all NEWCUSTOMER codes.
                # Ordering by id is unreliable because some codes have non-numeric
                # suffixes (e.g. NEWCUSTOMERSI132) that would reset the counter and
                # collide with an existing NEWCUSTOMER<n>.
                existing_codes = Customer.objects.filter(
                    customer_code__startswith='NEWCUSTOMER'
                ).values_list('customer_code', flat=True)

                last_number = 0
                for code in existing_codes:
                    suffix = code[11:]
                    if suffix.isdigit():
                        last_number = max(last_number, int(suffix))

                # Guard against any remaining collision (e.g. concurrent creation)
                new_number = last_number + 1
                while Customer.objects.filter(
                    customer_code=f'NEWCUSTOMER{new_number}'
                ).exists():
                    new_number += 1

                new_code = f'NEWCUSTOMER{new_number}'

                # Assign the selected salesman to the new customer
                salesman_id = request.POST.get('salesman')
                if not salesman_id:
                    messages.error(request, 'Salesman is required when creating a new customer.')
                    return redirect('create_sales_order')
                    
                selected_salesman = get_object_or_404(Salesman, id=salesman_id)

                customer, created = Customer.objects.get_or_create(
                    customer_name=new_customer_name,
                    defaults={
                        'customer_code': new_code,
                        'salesman': selected_salesman
                    }
                )
            else:
                customer = get_object_or_404(Customer, id=customer_id)

            salesman_id = request.POST.get('salesman')
            salesman = get_object_or_404(Salesman, id=salesman_id) if salesman_id else None
            lpo_image = request.FILES.get('lpo_image')
            location = request.POST.get('location', '').strip()
            salesman_remarks = request.POST.get('salesman_remarks', '').strip()

            # Validate items
            item_ids = request.POST.getlist('item')
            quantities = request.POST.getlist('quantity')
            prices = request.POST.getlist('price')
            units = request.POST.getlist('unit')  # Get units list
            
            if not item_ids:
                messages.error(request, 'Please add at least one item to the order.')
                return redirect('create_sales_order')
                
            if len(item_ids) != len(quantities) or len(item_ids) != len(prices) or len(item_ids) != len(units):
                messages.error(request, 'Invalid form data. Please try again.')
                return redirect('create_sales_order')

            # Create the sales order
            sales_order = SalesOrder.objects.create(
                customer=customer,
                division=division,
                salesman=salesman,
                lpo_image=lpo_image,
                location=location,
                salesman_remarks=salesman_remarks
            )

            # Process order items. A bare id is a Junaid item (as always); 'a:<id>' is an Alabama item and only an
            # Alabama order may hold one.
            order_items = []
            customer_price_updates = []
            resolved_items = resolve_items(item_ids)

            for i, (item_id, qty, price, unit) in enumerate(zip(item_ids, quantities, prices, units)):
                try:
                    entry = resolved_items.get(item_id)
                    if entry is None or (entry[0] == 'alabama' and division != 'ALABAMA'):
                        raise Items.DoesNotExist(f"Item {item_id} not found")
                    kind, item = entry
                    price_val = float(price) if price else float(item.item_price)
                    quantity_val = int(qty)
                    unit_val = unit if unit in ['pcs', 'ctn','roll'] else 'pcs'  # Validate unit
                    
                    if quantity_val <= 0:
                        messages.error(request, f'Quantity must be positive for item {i+1}.')
                        return redirect('create_sales_order')
                        
                    if price_val < 0:
                        messages.error(request, f'Price cannot be negative for item {i+1}.')
                        return redirect('create_sales_order')

                    order_items.append(OrderItem(
                        order=sales_order,
                        **line_kwargs(kind, item),
                        quantity=quantity_val,
                        price=price_val,
                        unit=unit_val,  # Add unit field
                        is_custom_price=bool(price)
                    ))

                    if price_val:
                        customer_price_updates.append((customer, kind, item, price_val))
                        
                except (ValueError, Items.DoesNotExist) as e:
                    messages.error(request, f'Invalid data for item {i+1}.')
                    return redirect('create_sales_order')

            # Bulk create order items
            OrderItem.objects.bulk_create(order_items)

            # Update customer prices
            for customer, kind, item, price in customer_price_updates:
                CustomerPrice.objects.update_or_create(
                    customer=customer,
                    **line_kwargs(kind, item),
                    defaults={'custom_price': price}
                )

            # Calculate totals
            total = sum(oi.quantity * oi.price for oi in order_items)
            tax = round(0.05 * total, 2)
            grand_total = round(total + tax, 2)

            sales_order.tax = tax
            sales_order.total_amount = total
            sales_order.save()

            # Send notification
            msg = (
                f"🆕 New Sales Order Created\n"
                f"Customer: {sales_order.customer_print_name}\n"
                f"Location: {sales_order.location}\n"
                f"Remarks: {sales_order.salesman_remarks}\n"
                f"Amount: {sales_order.total_amount}\n\n"
                f"Please review and approve."
            )
            send_telegram_message(settings.TELEGRAM_CREATE_CHAT_ID, msg)

            messages.success(request, 'Sales order created successfully!')
            return redirect('view_sales_orders')

        except Exception as e:
            messages.error(request, f'An error occurred: {str(e)}')
            return redirect('create_sales_order')

    # GET request - show form
    # -------------------------------------------------------------------------
    # GET request - show form (With Multiple Salesman Filtering Logic)
    # -------------------------------------------------------------------------
    salesmen = Salesman.objects.all()

    # Salesman-role users only see their own mapped salesman name(s) (SALES_USER_MAP).
    if (
        request.user.is_authenticated
        and hasattr(request.user, 'role')
        and request.user.role.role == 'Salesman'
    ):
        current_username = (request.user.username or '').strip().lower()
        allowed_names = SALES_USER_MAP.get(current_username)
        if allowed_names:
            salesmen = salesmen.filter(salesman_name__in=allowed_names)
        else:
            salesmen = salesmen.none()

    # -------------------------------------------------------------------------
    from .catalog_ref import own_catalog_enabled
    own = own_catalog_enabled()
    if own:
        # Same company rule as the quotation page (so / manager admins get a company dropdown).
        from .views_quotation import _is_company_chooser, _quotation_creation_division, _alabama_quotable_brands
        show_company_select = _is_company_chooser(request.user)
        default_division = _quotation_creation_division(request, request.GET.get('division'))
    else:
        show_company_select = False
        default_division = 'ALABAMA' if 'alabama' in (request.user.username or '').lower() else 'JUNAID'
    # New Alabama orders use the Alabama item master (only while the Alabama catalog is switched on).
    catalog_division = 'ALABAMA' if (own and default_division == 'ALABAMA') else ''
    if catalog_division:
        firms = _alabama_quotable_brands()
    else:
        firms = active_firms(request.user)   # inactive items (and, for Alabama, brands off its list) are not offered for a new order
    customers = Customer.objects.all()

    return render(request, 'so/create_sales_order.html', {
        'salesmen': salesmen,
        'firms': firms,
        'customers': customers,
        'catalog_division': catalog_division,
        'customer_division': 'ALABAMA' if default_division == 'ALABAMA' else '',
        'show_company_select': show_company_select,
        'default_division': default_division,
        'own_catalog_enabled': own,
    })


from django.http import JsonResponse
from django.db.models import Q

def _alabama_items_search(request, query, firms):
    """New Alabama quotations / orders: the Alabama item master (quotable brands only). Ids are 'a:<id>'."""
    from alabama.item_sync import quotable_items
    base_qs = quotable_items()
    if firms and 'All' not in firms:
        base_qs = base_qs.filter(item_firm__in=firms)
    if query:
        base_qs = base_qs.filter(
            Q(item_code__icontains=query) |
            Q(item_description__icontains=query) |
            Q(item_upvc__icontains=query)
        )
    return JsonResponse([{
        'id': f'a:{item.pk}',
        'item_code': item.item_code,
        'item_description': item.item_description,
        'item_upvc': item.item_upvc,
        'item_stock': item.item_stock,
        'item_firm': item.item_firm,
        'source': 'alabama',
        'text': f"{item.item_description}",
    } for item in base_qs[:30]], safe=False)


def items_search(request):
    query = request.GET.get('q', '')
    firms_param = request.GET.get('firms', '')
    firms = [f.strip() for f in firms_param.split(',') if f.strip()]

    from .catalog_ref import use_alabama_catalog
    if use_alabama_catalog(request):
        return _alabama_items_search(request, query, firms)

    base_qs = limit_to_user_brands(active_items(Items.objects.all()), request.user)   # inactive items / brands off Alabama's list are not offered for new lines
    if firms and 'All' not in firms:
        base_qs = base_qs.filter(item_firm__in=firms)

    if query:
        items = base_qs.filter(
            Q(item_code__icontains=query) |
            Q(item_description__icontains=query) |
            Q(item_upvc__icontains=query)
        )[:30]
    else:
        items = base_qs[:30]

    results = []
    for item in items:
        results.append({
            'id': item.id,
            'item_code': item.item_code,
            'item_description': item.item_description,
            'item_upvc': item.item_upvc,
            'item_stock': item.item_stock,
            'item_firm': item.item_firm if hasattr(item, 'item_firm') else '',
            'text': f"{item.item_description}"
        })

    return JsonResponse(results, safe=False)

def get_item_details(request):
    item_id = request.GET.get('item_id')
    if not item_id:
        return JsonResponse({'error': 'Item ID required'}, status=400)
    
    try:
        item = Items.objects.get(id=item_id)
        return JsonResponse({
            'stock': item.item_stock,
            'cost': item.item_cost if hasattr(item, 'item_cost') else 'N/A'
        })
    except Items.DoesNotExist:
        return JsonResponse({'error': 'Item not found'}, status=404)

from django.shortcuts import render, redirect, get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.db import transaction
from so.models import SalesOrder, OrderItem, Customer, Salesman, Items, CustomerPrice

@csrf_exempt
@transaction.atomic
def edit_sales_order(request, order_id):
    sales_order = get_object_or_404(SalesOrder, id=order_id)

    if request.method == 'POST':
        customer = get_object_or_404(Customer, id=request.POST.get('customer'))
        salesman = get_object_or_404(Salesman, id=request.POST.get('salesman')) if request.POST.get('salesman') else None
        lpo_image = request.FILES.get('lpo_image') or sales_order.lpo_image

        # Update order fields
        sales_order.customer = customer
        sales_order.salesman = salesman
        sales_order.lpo_image = lpo_image
        sales_order.location = request.POST.get('location', '').strip()
        sales_order.salesman_remarks = request.POST.get('salesman_remarks', '').strip()
        sales_order.save()

        # Remove old items
        sales_order.items.all().delete()

        # Re-create items
        item_ids = request.POST.getlist('item')
        quantities = request.POST.getlist('quantity')
        prices = request.POST.getlist('price')
        units = request.POST.getlist('unit') 

        # A bare id is a Junaid item (what every existing line posts back, so old lines are re-saved as they were);
        # 'a:<id>' is an Alabama item and only an Alabama order may hold one.
        from .catalog_ref import resolve_items, line_kwargs
        resolved = resolve_items(item_ids)
        order_items = []
        for item_id, qty, price, unit in zip(item_ids, quantities, prices, units):
            entry = resolved.get(item_id)
            if entry is None or (entry[0] == 'alabama' and sales_order.division != 'ALABAMA'):
                raise Http404('Item not found')
            kind, item = entry
            price = float(price) if price else float(item.item_price)
            quantity = int(qty)
            unit_val = unit if unit in ['pcs', 'ctn', 'roll'] else 'pcs'

            order_items.append(OrderItem(
                order=sales_order,
                **line_kwargs(kind, item),
                quantity=quantity,
                price=price,
                unit=unit_val,
                is_custom_price=True
            ))

        OrderItem.objects.bulk_create(order_items)

        # Recalculate totals
        total = sum(oi.quantity * oi.price for oi in order_items)
        tax = round(0.05 * total, 2)
        sales_order.total_amount = total
        sales_order.tax = tax
        sales_order.save()

        return redirect('view_sales_order_details', order_id=sales_order.id)

    # -------------------------------------------------------------------------
    # GET request → render form with existing data (With Filtering Logic)
    # -------------------------------------------------------------------------
    salesmen = Salesman.objects.all()

    # Salesman-role users only see their own mapped salesman name(s) (SALES_USER_MAP).
    if (
        request.user.is_authenticated
        and hasattr(request.user, 'role')
        and request.user.role.role == 'Salesman'
    ):
        current_username = (request.user.username or '').strip().lower()
        allowed_names = SALES_USER_MAP.get(current_username)
        if allowed_names:
            salesmen = salesmen.filter(salesman_name__in=allowed_names)
        else:
            salesmen = salesmen.none()

    # -------------------------------------------------------------------------

    # active brands, plus the brands of the lines already on this order (so an old line's brand still shows)
    existing_items = [oi.catalog_item for oi in sales_order.items.select_related('item', 'alabama_item') if oi.catalog_item]
    from .catalog_ref import own_catalog_enabled
    catalog_division = 'ALABAMA' if (own_catalog_enabled() and sales_order.division == 'ALABAMA') else ''
    if catalog_division:
        from .views_quotation import _alabama_quotable_brands
        firms = _alabama_quotable_brands()
        for it in existing_items:
            if it.item_firm is not None and it.item_firm not in firms:
                firms.append(it.item_firm)
    else:
        firms = firms_with_existing(existing_items, request.user)

    return render(request, 'so/edit_sales_order.html', {
        'sales_order': sales_order,
        'salesmen': salesmen,
        'firms': firms,
        'catalog_division': catalog_division,
        'customer_division': 'ALABAMA' if sales_order.division == 'ALABAMA' else '',
        'order_items': sales_order.items.all()
    })


@login_required
@require_POST
def delete_sales_order(request, order_id):
    """Delete a pending customer sales order (Admin/Salesman/superuser)."""
    sales_order = get_object_or_404(SalesOrder, id=order_id)

    # Restrict delete to Admin/Salesman/superuser only
    user_role = getattr(getattr(request.user, "role", None), "role", "")
    if not (request.user.is_superuser or user_role in ("Admin", "Salesman")):
        return HttpResponseForbidden("You are not authorized to delete this sales order.")

    if sales_order.order_status != "Pending":
        return HttpResponseForbidden("Only pending sales orders can be deleted.")

    sales_order.delete()
    return redirect('view_sales_orders')
# @csrf_exempt
# def create_sales_order(request):
#     if request.method == 'POST':
#         customer_id = request.POST.get('customer')
#         customer = get_object_or_404(Customer, id=customer_id)
#         salesman_id = request.POST.get('salesman')
#         salesman = get_object_or_404(Salesman, id=salesman_id) if salesman_id else None
#         lpo_image = request.FILES.get('lpo_image')

#         sales_order = SalesOrder.objects.create(
#             customer=customer,
#             salesman=salesman,
#             lpo_image=lpo_image,  # Save the uploaded LPO image
#         )

#         item_ids = request.POST.getlist('item')
#         quantities = request.POST.getlist('quantity')
#         prices = request.POST.getlist('price')  # New field for custom prices

#         for item_id, qty, price in zip(item_ids, quantities, prices):
#             item = get_object_or_404(Items, id=item_id)
#             custom_price = price if price else item.item_price

#             OrderItem.objects.create(
#                 order=sales_order,
#                 item=item,
#                 quantity=int(qty),
#                 price=custom_price,
#                 is_custom_price=bool(price)  # True if custom price was entered
#             )
#             if price:
#                 CustomerPrice.objects.update_or_create(
#                     customer=customer,
#                     item=item,
#                     defaults={'custom_price': custom_price}
#                 )

#             # IF YOU WANT THE HIGHEST CUSTOM PRICE TO BE SAVED
#             # if existing_cp:
#             #     if custom_price > existing_cp.custom_price:
#             #         existing_cp.custom_price = custom_price
#             #         existing_cp.save()
#             # else:
#             #     CustomerPrice.objects.create(
#             #         customer=customer,
#             #         item=item,
#             #         custom_price=custom_price
#             #     )

#         total = sum(oi.quantity * oi.price for oi in sales_order.items.all())
#         tax = round(0.05 * total, 2)
#         grand_total = round(total + tax,2)
#         sales_order.tax = tax
#         sales_order.total_amount = total
#         sales_order.save()

#         return redirect('view_sales_orders')

#     salesmen = Salesman.objects.all()
#     firms = Items.objects.values_list('item_firm', flat=True).distinct()

#     return render(request, 'so/create_sales_order.html', {
#         'salesmen': salesmen,
#         'firms': firms,
#     })


def get_item_price(request):
    item_id = request.GET.get('item_id')
    customer_id = request.GET.get('customer_id')

    cache_key = f'item_price_{item_id}_{customer_id}'    # the raw id: 'a:12' (Alabama) never collides with '12' (Junaid)
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    from .catalog_ref import parse_item_ref
    kind, pk = parse_item_ref(item_id)
    if kind is None:
        raise Http404('Invalid item')
    if kind == 'alabama':
        from alabama.models import AlabamaItem
        item = get_object_or_404(AlabamaItem, id=pk)
        price_lookup = {'alabama_item_id': pk}
    else:
        item = get_object_or_404(Items, id=pk)
        price_lookup = {'item_id': pk}

    # Try to get custom price if exists
    custom_price_obj = CustomerPrice.objects.filter(
        customer_id=customer_id,
        **price_lookup
    ).first()

    default_price = item.item_price
    custom_price = custom_price_obj.custom_price if custom_price_obj is not None else None

    # Decide final price: higher of custom or default
    final_price = (
        custom_price
        if custom_price is not None and custom_price > item.item_cost
        else default_price
    )

    data = {
        'default_price': float(default_price),
        # When a CustomerPrice row exists, always return custom_price (even 0); else null for UI
        'custom_price': float(custom_price_obj.custom_price) if custom_price_obj is not None else None,
        'final_price': float(final_price),
        'min_selling_price': float(item.item_price),
    }
    cache.set(cache_key, data, 60)  # 1-minute cache
    return JsonResponse(data)

from django.db.models import Case, When, Value, IntegerField

def get_customers_by_salesman(request):
    salesman_id = request.GET.get('salesman_id')
    priority_customer_name = "A NEW CUSTOMER"  # replace with your customer name

    customers = Customer.objects.filter(salesman_id=salesman_id).annotate(
        priority_order=Case(
            When(customer_name=priority_customer_name, then=Value(0)),
            default=Value(1),
            output_field=IntegerField()
        )
    ).order_by('priority_order', 'customer_name').values('id', 'customer_name', 'customer_code')

    customers = list(customers)
    # Alabama documents: same customers (same ids), shown with the name Alabama uses for the customer code.
    if (request.GET.get('division') or '').strip().upper() == 'ALABAMA':
        try:
            from alabama.models import AlabamaCustomer
            from alabama.customer_sync import PLACEHOLDER_NAMES
            names = {(c or '').strip().upper(): n.strip() for c, n in AlabamaCustomer.objects.filter(
                customer_code__in=[c['customer_code'] for c in customers if c['customer_code']]
            ).values_list('customer_code', 'customer_name') if n and n.strip() not in PLACEHOLDER_NAMES}
            for c in customers:
                c['customer_name'] = names.get((c['customer_code'] or '').strip().upper(), c['customer_name'])
            customers.sort(key=lambda c: (c['customer_name'] != priority_customer_name, (c['customer_name'] or '').lower()))
        except Exception:      # never break the dropdown over a name lookup
            pass
    for c in customers:
        c.pop('customer_code', None)

    return JsonResponse({'customers': customers})

# def get_items_by_firm(request):
#     firm = request.GET.get('firm')

#     if firm == 'All' or not firm:
#         items = Items.objects.all()
#     else:
#         items = Items.objects.filter(item_firm=firm)
    
#     items = items.values('id', 'item_description', 'item_code', 'item_firm','item_upvc')

#     # items_data = items.values('id', 'item_description')
#     return JsonResponse({'items': list(items)})
from django.views.decorators.http import require_GET
from django.core.cache import cache
from django.http import JsonResponse

@require_GET
def get_items_by_firm(request):
    # Accept comma-separated 'firms' (multi-select) or legacy single 'firm'
    firms_param = request.GET.get('firms', '') or request.GET.get('firm', '')
    firms = [f.strip() for f in firms_param.split(',') if f.strip()]

    from .catalog_ref import use_alabama_catalog
    if use_alabama_catalog(request):
        from alabama.item_sync import latest_run as alabama_latest_run, quotable_items
        a_run = alabama_latest_run()
        a_key = f'al_items_by_firms_{"_".join(sorted(f.lower() for f in firms)) or "all"}_r{int(a_run.timestamp()) if a_run else 0}'
        a_cached = cache.get(a_key)
        if a_cached is not None:
            return JsonResponse({'items': a_cached})
        a_qs = quotable_items()
        if firms and 'All' not in firms:
            a_qs = a_qs.filter(item_firm__in=firms)
        a_items = [
            {'id': f'a:{r["id"]}', 'item_description': r['item_description'], 'item_code': r['item_code'],
             'item_firm': r['item_firm'], 'item_upvc': r['item_upvc'], 'item_stock': r['item_stock']}
            for r in a_qs.values('id', 'item_description', 'item_code', 'item_firm', 'item_upvc', 'item_stock')
        ]
        cache.set(a_key, a_items, 120)
        return JsonResponse({'items': a_items})

    # the key carries the latest sync run, so a new sync is never served from a list cached before it
    run = latest_sync_run()
    limit = alabama_brand_limit(request.user)   # Alabama's brand list: part of the key so its list is never served to others
    limit_key = '_ab' + hashlib.md5('|'.join(sorted(limit)).encode()).hexdigest()[:12] if limit else ''
    cache_key = f'items_by_firms_{"_".join(sorted(f.lower() for f in firms)) or "all"}_r{int(run.timestamp()) if run else 0}{limit_key}'
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse({'items': cached})

    if not firms or 'All' in firms:
        qs = Items.objects.all()
    else:
        qs = Items.objects.filter(item_firm__in=firms)
    qs = limit_to_user_brands(active_items(qs), request.user)   # inactive items / brands off Alabama's list are not offered

    items = list(
        qs.only('id', 'item_description', 'item_code', 'item_firm', 'item_upvc', 'item_stock')
          .values('id', 'item_description', 'item_code', 'item_firm', 'item_upvc', 'item_stock')
    )

    cache.set(cache_key, items, 120)  # 2-minute cache
    return JsonResponse({'items': items})

def get_item_stock(request):
    item_id = request.GET.get('item_id')

    cache_key = f'item_stock_{item_id}'          # the raw id: 'a:12' (Alabama) can never collide with '12' (Junaid)
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    from .catalog_ref import parse_item_ref
    kind, pk = parse_item_ref(item_id)
    if kind is None:
        raise Http404('Invalid item')
    if kind == 'alabama':
        from alabama.models import AlabamaItem
        item = get_object_or_404(AlabamaItem, id=pk)
    else:
        item = get_object_or_404(Items, id=pk)
    data = {
        'stock': item.item_stock,
        'cost': float(item.item_cost),
        'min_selling_price': float(item.item_price),
    }
    cache.set(cache_key, data, 60)  # 1-minute cache
    return JsonResponse(data)


def format_whatsapp_order(sales_order, order_items, request):
    """
    Format sales order for WhatsApp with professional styling
    """
    # Calculate totals
    grand_total = sales_order.total_amount + sales_order.tax
    
    # Currency formatter
    def format_currency(amount):
        return f"{amount:,.2f} AED"
    
    # Build message sections
    sections = []
    
    # Header
    sections.append("🏢 *JUNAID GROUP*")
    sections.append("━" * 25)
    sections.append("")
    
    # Order info
    sections.append(f"📋 *CUSTOMER ORDER {sales_order.order_number}*")
    sections.append(
    f"📅 {sales_order.order_date.strftime('%d-%b-%Y') if sales_order.order_date else 'N/A'}"
)
    sections.append("")
    
    # Customer
    sections.append("👤 *Customer Details*")
    sections.append(f"Name: {sales_order.customer_print_name}")
    if hasattr(sales_order.customer, 'phone'):
        sections.append(f"Phone: {sales_order.customer.phone}")
    sections.append("")
    
    # Items
    sections.append("📦 *Order Items*")
    sections.append("─" * 25)
    
    for idx, item in enumerate(order_items, 1):
        sections.append(f"\n*{idx}. {item.catalog_item.item_description}*")
        sections.append(f"   Qty: {item.quantity} × {format_currency(item.price)}")
        sections.append(f"   Amount: *{format_currency(item.line_total)}*")
    
    sections.append("\n" + "─" * 25)
    
    # Summary
    sections.append("\n💰 *Payment Summary*")
    sections.append(f"Subtotal: {format_currency(sales_order.total_amount)}")
    sections.append(f"VAT (5%): {format_currency(sales_order.tax)}")
    sections.append("─" * 25)
    sections.append(f"*TOTAL: {format_currency(grand_total)}*")
    
    # PDF Link
    pdf_url = request.build_absolute_uri(
        reverse('export_sales_order_to_pdf', args=[sales_order.id])
    )
    sections.append(f"\n📄 *Download PDF*")
    sections.append(f"👉 {pdf_url}")
    
    # Footer
    sections.append("\n✅ Thank you for your order!")
    
    return "\n".join(sections)
# A view to view the sales order first it will list all the sales orders and then it will show the details of a specific sales order
from django.shortcuts import render
from django.db.models import Q # Import Q for complex lookups
import datetime

from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET

def view_sales_orders(request):
    status = request.GET.get('status')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    salesman_filter = request.GET.get('salesman_filter')
    division = request.GET.get('division', 'All')
    q = (request.GET.get('q') or '').strip()
    page = request.GET.get('page', 1)

    # Initial queryset - all sales orders
    sales_orders = SalesOrder.objects.all()

    if hasattr(request.user, 'role') and request.user.role.role == 'Admin':
        if request.user.username.lower() in ['so', 'manager']:
            sales_orders = SalesOrder.objects.all()
        elif getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
            sales_orders = SalesOrder.objects.filter(division='ALABAMA')
        else:
            sales_orders = SalesOrder.objects.filter(division='JUNAID')
    else:
        sales_orders = SalesOrder.objects.all()

    # Salesman restriction (source: SALES_USER_MAP by username)
    if request.user.is_authenticated and hasattr(request.user, 'role') and request.user.role.role == 'Salesman':
        current_username = (request.user.username or "").strip().lower()
        allowed_names = SALES_USER_MAP.get(current_username)
        if allowed_names:
            sales_orders = sales_orders.filter(salesman__salesman_name__in=allowed_names)
        else:
            sales_orders = sales_orders.none()
    elif salesman_filter and salesman_filter != 'All':
        # Apply salesman filter if it's not "All" and the user is not a salesman
        sales_orders = sales_orders.filter(salesman__salesman_name=salesman_filter)

    # Apply status filter
    if status and status != "All":
        sales_orders = sales_orders.filter(order_status=status)

    # Division filter (based on order_number prefix)
    if division and division != "All":
        div = (division or "").strip().upper()
        if div == "ALABAMA":
            sales_orders = sales_orders.filter(Q(order_number__istartswith="AL") | Q(division="ALABAMA"))
        elif div == "JUNAID":
            sales_orders = sales_orders.filter(Q(order_number__istartswith="CO") | Q(division="JUNAID"))

    # Search query
    if q:
        sales_orders = sales_orders.filter(
            Q(order_number__icontains=q)
            | Q(customer__customer_name__icontains=q)
            | Q(customer__customer_code__icontains=q)
            | Q(salesman__salesman_name__icontains=q)
            | Q(salesman_remarks__icontains=q)
        )

    # Apply date filters
    if start_date:
        sales_orders = sales_orders.filter(order_date__gte=start_date)
    
    if end_date:
        sales_orders = sales_orders.filter(order_date__lte=end_date)
    
    # Get all unique salesmen for the filter dropdown
    all_salesmen = Salesman.objects.all().order_by('salesman_name')

    # Pagination - 12 items per page (3x4 grid layout)
    paginator = Paginator(sales_orders.order_by('-order_date_time'), 100)
    
    try:
        sales_orders_page = paginator.page(page)
    except PageNotAnInteger:
        sales_orders_page = paginator.page(1)
    except EmptyPage:
        sales_orders_page = paginator.page(paginator.num_pages)

    # Build query string for pagination links
    query_params = []
    if status and status != "All":
        query_params.append(f"status={status}")
    if start_date:
        query_params.append(f"start_date={start_date}")
    if end_date:
        query_params.append(f"end_date={end_date}")
    if salesman_filter:
        query_params.append(f"salesman_filter={salesman_filter}")
    if division and division != "All":
        query_params.append(f"division={division}")
    if q:
        query_params.append(f"q={q}")
    
    query_string = "&".join(query_params)

    sales_orders_base = request.path.rstrip('/') or '/sales-orders'
    return render(request, 'so/view_sales_orders.html', {
        'sales_orders': sales_orders_page,
        'current_status': status or "All",
        'all_salesmen': all_salesmen,
        'selected_salesman': salesman_filter,
        'selected_division': division or "All",
        'search_query': q,
        'start_date': start_date,
        'end_date': end_date,
        'query_string': query_string,
        'sales_orders_base': sales_orders_base,
    })


@login_required
@require_GET
def view_sales_orders_ajax(request):
    """
    AJAX endpoint for backend filtering/search/pagination on Customer Order Forms dashboard.
    Supports:
    - q (search)
    - status
    - start_date / end_date
    - salesman_filter
    - division: All | ALABAMA | JUNAID (prefix filter: AL/CO)
    - page
    """
    status = request.GET.get('status')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    salesman_filter = request.GET.get('salesman_filter')
    division = request.GET.get('division', 'All')
    q = (request.GET.get('q') or '').strip()
    page = request.GET.get('page', 1)

    sales_orders = SalesOrder.objects.all()

    if hasattr(request.user, 'role') and request.user.role.role == 'Admin':
        if request.user.username.lower() in ['so', 'manager']:
            sales_orders = SalesOrder.objects.all()
        elif getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
            sales_orders = SalesOrder.objects.filter(division='ALABAMA')
        else:
            sales_orders = SalesOrder.objects.filter(division='JUNAID')
    else:
        sales_orders = SalesOrder.objects.all()

    if request.user.is_authenticated and hasattr(request.user, 'role') and request.user.role.role == 'Salesman':
        salesman_name = request.user.first_name
        sales_orders = sales_orders.filter(salesman__salesman_name=salesman_name)
    elif salesman_filter and salesman_filter != 'All':
        sales_orders = sales_orders.filter(salesman__salesman_name=salesman_filter)

    if status and status != "All":
        sales_orders = sales_orders.filter(order_status=status)

    if division and division != "All":
        div = (division or "").strip().upper()
        if div == "ALABAMA":
            sales_orders = sales_orders.filter(Q(order_number__istartswith="AL") | Q(division="ALABAMA"))
        elif div == "JUNAID":
            sales_orders = sales_orders.filter(Q(order_number__istartswith="CO") | Q(division="JUNAID"))

    if q:
        sales_orders = sales_orders.filter(
            Q(order_number__icontains=q)
            | Q(customer__customer_name__icontains=q)
            | Q(customer__customer_code__icontains=q)
            | Q(salesman__salesman_name__icontains=q)
            | Q(salesman_remarks__icontains=q)
        )

    if start_date:
        sales_orders = sales_orders.filter(order_date__gte=start_date)
    if end_date:
        sales_orders = sales_orders.filter(order_date__lte=end_date)

    paginator = Paginator(sales_orders.order_by('-order_date_time'), 12)
    try:
        sales_orders_page = paginator.page(page)
    except PageNotAnInteger:
        sales_orders_page = paginator.page(1)
    except EmptyPage:
        sales_orders_page = paginator.page(paginator.num_pages)

    query_params = []
    if status and status != "All":
        query_params.append(f"status={status}")
    if start_date:
        query_params.append(f"start_date={start_date}")
    if end_date:
        query_params.append(f"end_date={end_date}")
    if salesman_filter:
        query_params.append(f"salesman_filter={salesman_filter}")
    if division and division != "All":
        query_params.append(f"division={division}")
    if q:
        query_params.append(f"q={q}")
    query_string = "&".join(query_params)

    html = render_to_string(
        'so/_sales_orders_results.html',
        {
            'sales_orders': sales_orders_page,
            'current_status': status or "All",
            'selected_salesman': salesman_filter,
            'selected_division': division or "All",
            'start_date': start_date,
            'end_date': end_date,
            'query_string': query_string,
        },
        request=request
    )

    return JsonResponse({
        'html': html,
        'count': paginator.count,
    })

from django.http import JsonResponse

def mark_so_created(request, order_id):
    if request.method == "POST":
        sales_order = get_object_or_404(SalesOrder, id=order_id)
        sales_order.order_status = "SO Created"
        sales_order.save()
        return JsonResponse({"success": True, "new_status": "SO Created"})
    return JsonResponse({"success": False}, status=400)

def direct_mark_so_created(request, order_id):
    if request.method == "POST":
        sales_order = get_object_or_404(SalesOrder, id=order_id)
        sales_order.order_status = "Direct SO Created"
        sales_order.save()
        return JsonResponse({"success": True, "new_status": "Direct SO Created"})
    return JsonResponse({"success": False}, status=400)

from datetime import date

# def view_sales_order_details(request, order_id):
#     sales_order = get_object_or_404(SalesOrder, id=order_id)

#     if request.method == 'POST':
#         sales_order.order_taken = True
#         sales_order.save()
#         print("Marked as taken!")  # Debug
#         return redirect('view_sales_order_details', order_id=order_id)

#     grand_total = sales_order.total_amount + sales_order.tax
#     order_items = sales_order.items.all()

#     has_undercost_items = False
#     has_over_limit = False

#     for item in order_items:
#         item.line_total = item.quantity * item.price
#         item.is_undercost = item.price < item.item.item_price
#         if item.is_undercost:
#             has_undercost_items = True

#     # 🔶 Set default values in case API fails
#     payment_terms = None
#     monthly_pending_data = None
#     credit_limit = 0
#     pending_total = 0
#     current_month_receivables = 0
#     pdf_message = format_whatsapp_order(sales_order, order_items, request)  # Default message

#     # 🔶 Try fetching API data
#     try:
#         api_url = f"http://192.168.2.44:8000/api/monthly-pending/{sales_order.customer.customer_code}/?year={date.today().year}"
#         response = requests.get(api_url)
#         response.raise_for_status()

#         data = response.json()
#         payment_terms = data.get("payment_term")
#         monthly_pending_data = data.get("monthly_pending", [])
#         credit_limit = float(data.get("credit_limit", 0))
#         pending_total = float(data.get("pending_total", 0))
#         current_month_receivables = float(data.get("current_month_receivables", 0))

#         if (pending_total + grand_total) > credit_limit:
#             has_over_limit = True
#             pdf_message = format_whatsapp_order(sales_order, order_items, request)  # Only override if over limit

#     except Exception as e:
#         print("❌ API error or unreachable:", e)
#         # All values stay as safe defaults

#     return render(request, 'so/view_sales_order_details.html', {
#         'sales_order': sales_order,
#         'order_items': order_items,
#         'grand_total': grand_total,
#         'has_undercost_items': has_undercost_items,
#         'pdf_message': pdf_message,
#         'monthly_pending_data': monthly_pending_data,
#         'credit_limit': credit_limit,
#         'payment_terms': payment_terms,
#         'has_over_limit': has_over_limit,
#         'current_month_receivables': current_month_receivables,
#         'pending_total': pending_total + grand_total,
#     })

from datetime import date, timedelta
import calendar

def get_last_six_months():
    """Returns list of last 6 months (latest first), e.g. ['Jul', 'Jun', ..., 'Feb']"""
    today = date.today()
    months = []
    for i in range(6):
        month = (today.month - i - 1) % 12 + 1
        year = today.year if today.month - i > 0 else today.year - 1
        months.append((calendar.month_abbr[month], f'month_pending_{6 - i}'))  # ('Jul', 'month_pending_6')
    return list(reversed(months))  # So oldest first like Feb → Jul


def _is_manager_account(user):
    return bool(
        user
        and user.is_authenticated
        and (getattr(user, "username", None) or "").strip().lower() == "manager"
    )


def view_sales_order_details(request, order_id):
    sales_order = get_object_or_404(SalesOrder, id=order_id)
    customer = sales_order.customer

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'approve':
            sales_order.order_status = 'Approved'
            sales_order.order_taken = True
            sales_order.approved_by = request.user   # 🔹 Store approver
            sales_order.save()

            msg = (
            f"🆕 Sales Order Approved\n"
            f"Customer: {sales_order.customer_print_name}\n"
            f"Salesman: {sales_order.salesman.salesman_name if sales_order.salesman else 'N/A'}"
            f"Location: {sales_order.location}\n"
            f"Amount: {sales_order.total_amount}\n\n"
            f"Approved by: {request.user.get_full_name() or request.user.username}\n"
            f"Please proceed."
            )
                # Notify Person B
            send_telegram_message(
                settings.TELEGRAM_APPROVE_CHAT_ID,msg
            )

            return redirect('view_sales_order_details', order_id=order_id)
        elif action == 'hold':
            sales_order.order_status = 'Hold by A/c'
            sales_order.order_taken = False
            messag = "Order put on hold by A/c."
            sales_order.save()
            return redirect('view_sales_order_details', order_id=order_id)
        elif action == 'update_remarks':
            # Handle remarks update
            sales_order.remarks = request.POST.get('remarks', '')
            sales_order.save()
            
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                # For AJAX requests
                return JsonResponse({
                    'success': True,
                    'remarks': sales_order.remarks
                })
            else:
                # For regular form submissions
                messages.success(request, 'Remarks updated successfully!')
                return redirect('view_sales_order_details', order_id=order_id)
        elif action == 'manager_change_division' and _is_manager_account(request.user):
            from django.contrib import messages as django_messages
            new_div = (request.POST.get('division') or '').strip().upper()
            if new_div not in ('JUNAID', 'ALABAMA'):
                django_messages.error(request, 'Invalid division.')
            elif sales_order.division == new_div:
                django_messages.info(request, 'Division is already set to that value.')
            else:
                old = sales_order.division
                sales_order.division = new_div
                sales_order.save(update_fields=['division'])
                django_messages.success(
                    request,
                    f'Division updated to {sales_order.get_division_display()}. '
                    f'PDF exports will use that letterhead. Order number {sales_order.order_number} is unchanged.',
                )
            return redirect('view_sales_order_details', order_id=order_id)


    grand_total = sales_order.total_amount + sales_order.tax
    order_items = sales_order.items.select_related('item', 'alabama_item')

    has_undercost_items = False
    has_over_limit = False



    for item in order_items:
        item.line_total = item.quantity * item.price
        item.is_undercost = item.price < ( item.catalog_item.item_cost + (item.catalog_item.item_cost * 0.03) )  # Assuming 3% margin
        if item.is_undercost:
            has_undercost_items = True

    credit_limit = customer.credit_limit
    payment_terms = customer.credit_days
    current_month_receivables = customer.pdc_received
    pending_total = customer.total_outstanding_with_pdc
    total_with_new_order = pending_total + grand_total
    old_months = customer.old_months_pending

    if total_with_new_order > credit_limit:
        has_over_limit = True

    # if not has_over_limit and not has_undercost_items:
    #     sales_order.order_taken = True
    #     sales_order.order_status = 'Approved'
    #     messag="Order Approved Automatically as there are no undercost items and total is within credit limit."
    #     sales_order.save()


    # 🟩 Dynamically generate monthly pending data and labels
    last_six = get_last_six_months()
    monthly_pending_data = []
    for month_abbr, field in last_six:
        monthly_pending_data.append({
            'month_abbr': month_abbr,
            'pending_total': getattr(customer, field, 0.0)
        })

    # Add old months as 7th entry
    monthly_pending_data.append({
        'month_abbr': '6+ mo',
        'pending_total': customer.old_months_pending
    })

    # Fill to make 12 months if needed
    while len(monthly_pending_data) < 12:
        monthly_pending_data.append({'month_abbr': '', 'pending_total': 0.0})

    pdf_message = format_whatsapp_order(sales_order, order_items, request)

    return render(request, 'so/view_sales_order_details.html', {
        'sales_order': sales_order,
        'order_items': order_items,
        'grand_total': grand_total,
        'has_undercost_items': has_undercost_items,
        'pdf_message': pdf_message,
        'monthly_pending_data': monthly_pending_data,
        'credit_limit': credit_limit,
        'payment_terms': payment_terms,
        'has_over_limit': has_over_limit,
        'current_month_receivables': current_month_receivables,
        'pending_total': total_with_new_order,
        'old_months': old_months,
        'pending_total_without': pending_total,
        'messag': messag if 'messag' in locals() else None,
        'is_manager': _is_manager_account(request.user),
        # No need to explicitly pass remarks as it's part of sales_order
    })

def export_sales_order_to_excel(request, order_id):
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    from openpyxl.utils import get_column_letter
    
    
    sales_order = get_object_or_404(SalesOrder, id=order_id)
    order_items = sales_order.items.select_related('item', 'alabama_item')

    # Create a workbook and sheet
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Order_{sales_order.order_number}"

    # Define styles
    # Company header style
    header_font = Font(name='Arial', size=16, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="2C3E50", end_color="2C3E50", fill_type="solid")
    header_alignment = Alignment(horizontal="center", vertical="center")
    
    # Sub-header style
    subheader_font = Font(name='Arial', size=12, bold=True)
    subheader_alignment = Alignment(horizontal="left", vertical="center")
    
    # Table header style
    table_header_font = Font(name='Arial', size=11, bold=True, color="FFFFFF")
    table_header_fill = PatternFill(start_color="34495E", end_color="34495E", fill_type="solid")
    table_header_alignment = Alignment(horizontal="center", vertical="center")
    
    # Border styles
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    thick_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thick'),
        bottom=Side(style='thin')
    )
    
    # Number format for currency
    currency_format = '#,##0.00'
    
    # Start building the document
    row_num = 1
    
    # Company Header
    ws.merge_cells(f'A{row_num}:F{row_num}')
    company_cell = ws[f'A{row_num}']
    company_cell.value = "CUSTOMER ORDER FORM"
    company_cell.font = header_font
    company_cell.fill = header_fill
    company_cell.alignment = header_alignment
    ws.row_dimensions[row_num].height = 30
    row_num += 2
    
    # Order Information Section
    order_info = [
        ("Order Number:", f"{sales_order.order_number}"),
        ("Order Date:", sales_order.order_date.strftime("%d-%m-%Y")),
        ("Customer Code:", sales_order.customer.customer_code),
        ("Customer:", sales_order.customer_print_name),
        ("Salesman:", sales_order.salesman.salesman_name if sales_order.salesman else "N/A"),
    ]
    
    # Add customer details if available
    if hasattr(sales_order.customer, 'address'):
        order_info.append(("Customer Address:", getattr(sales_order.customer, 'address', 'N/A')))
    if hasattr(sales_order.customer, 'phone'):
        order_info.append(("Phone:", getattr(sales_order.customer, 'phone', 'N/A')))
    
    # Write order information
    info_start_row = row_num
    for label, value in order_info:
        ws[f'A{row_num}'] = label
        ws[f'A{row_num}'].font = Font(bold=True, size=10)
        ws[f'B{row_num}'] = value
        ws[f'B{row_num}'].font = Font(size=10)
        ws.merge_cells(f'B{row_num}:D{row_num}')
        row_num += 1
    
    row_num += 1  # Empty row
    
    # Items Table Header
    table_start_row = row_num
    headers = ['S.No', 'Item Code', 'Item Description', 'Quantity', 'unit','Unit Price', 'Total']
    col_widths = [8, 15, 35, 12, 15, 15]
    
    for col_num, (header, width) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=row_num, column=col_num, value=header)
        cell.font = table_header_font
        cell.fill = table_header_fill
        cell.alignment = table_header_alignment
        cell.border = thin_border
        
        # Set column width
        ws.column_dimensions[get_column_letter(col_num)].width = width
    
    row_num += 1
    
    # Add item rows
    subtotal = 0.00
    for idx, item in enumerate(order_items, 1):
        line_total = item.quantity * item.price
        subtotal += line_total
        
        row_data = [
            idx,
            item.catalog_item.item_code,
            item.catalog_item.item_description,
            item.quantity,
            item.unit,
            float(item.price),
            float(line_total)
        ]
        
        for col_num, value in enumerate(row_data, 1):
            cell = ws.cell(row=row_num, column=col_num, value=value)
            cell.border = thin_border
            cell.alignment = Alignment(horizontal="center" if col_num in [1, 4] else "left", 
                                     vertical="center")
            
            # Format numbers
            if col_num in [5, 6]:  # Price columns
                cell.number_format = currency_format
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif col_num == 4:  # Quantity
                cell.alignment = Alignment(horizontal="center", vertical="center")
        
        row_num += 1
    
    # Summary Section
    row_num += 1
    
    # Subtotal
    ws[f'E{row_num}'] = "Subtotal:"
    ws[f'E{row_num}'].font = Font(bold=True, size=10)
    ws[f'E{row_num}'].alignment = Alignment(horizontal="right")
    
    subtotal_cell = ws[f'F{row_num}']
    subtotal_cell.value = float(subtotal)
    subtotal_cell.number_format = currency_format
    subtotal_cell.font = Font(bold=True, size=10)
    subtotal_cell.alignment = Alignment(horizontal="right")
    subtotal_cell.border = thick_border
    row_num += 1
    
    # Tax (if applicable)
    if hasattr(sales_order, 'tax_amount') and sales_order.tax_amount:
        ws[f'E{row_num}'] = "Tax:"
        ws[f'E{row_num}'].font = Font(size=10)
        ws[f'E{row_num}'].alignment = Alignment(horizontal="right")
        
        tax_cell = ws[f'F{row_num}']
        tax_cell.value = float(sales_order.tax_amount)
        tax_cell.number_format = currency_format
        tax_cell.alignment = Alignment(horizontal="right")
        tax_cell.border = thin_border
        row_num += 1
    
    # Total
    ws[f'E{row_num}'] = "Total Amount:"
    ws[f'E{row_num}'].font = Font(bold=True, size=12)
    ws[f'E{row_num}'].alignment = Alignment(horizontal="right")
    
    total_cell = ws[f'F{row_num}']
    total_cell.value = float(sales_order.total_amount)
    total_cell.number_format = currency_format
    total_cell.font = Font(bold=True, size=12, color="2C3E50")
    total_cell.alignment = Alignment(horizontal="right")
    total_cell.fill = PatternFill(start_color="E8F5E9", end_color="E8F5E9", fill_type="solid")
    total_cell.border = thin_border
    
    # Add footer notes
    row_num += 3
    notes_row = row_num
    ws[f'A{notes_row}'] = "Notes:"
    ws[f'A{notes_row}'].font = Font(bold=True, size=10)
    row_num += 1
    
    # Add any order notes
    if hasattr(sales_order, 'notes') and sales_order.notes:
        ws[f'A{row_num}'] = sales_order.notes
        ws.merge_cells(f'A{row_num}:F{row_num + 2}')
        ws[f'A{row_num}'].alignment = Alignment(wrap_text=True, vertical="top")
        row_num += 3
    
    # # Terms and conditions
    # row_num += 1
    # ws[f'A{row_num}'] = "Terms & Conditions:"
    # ws[f'A{row_num}'].font = Font(bold=True, size=9)
    # row_num += 1
    
    # terms = [
    #     "1. Goods once sold will not be taken back.",
    #     "2. Subject to jurisdiction only.",
    #     "3. Our risk and responsibility ceases as soon as goods leave our premises."
    # ]
    
    # for term in terms:
    #     ws[f'A{row_num}'] = term
    #     ws[f'A{row_num}'].font = Font(size=8)
    #     ws.merge_cells(f'A{row_num}:F{row_num}')
    #     row_num += 1
    
    # # Signature section
    # row_num += 3
    # ws[f'A{row_num}'] = "Authorized Signature"
    # ws[f'A{row_num}'].font = Font(size=10)
    # ws[f'A{row_num}'].alignment = Alignment(horizontal="center")
    # ws.merge_cells(f'A{row_num}:B{row_num}')
    
    # ws[f'E{row_num}'] = "Customer Signature"
    # ws[f'E{row_num}'].font = Font(size=10)
    # ws[f'E{row_num}'].alignment = Alignment(horizontal="center")
    # ws.merge_cells(f'E{row_num}:F{row_num}')
    
    # # Add line above signatures
    # row_num -= 1
    # ws[f'A{row_num}'] = "_" * 25
    # ws[f'E{row_num}'] = "_" * 25
    # ws[f'A{row_num}'].alignment = Alignment(horizontal="center")
    # ws[f'E{row_num}'].alignment = Alignment(horizontal="center")
    
    # Print settings
    ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToHeight = 1
    ws.page_setup.fitToWidth = 1
    ws.page_margins.left = 0.7
    ws.page_margins.right = 0.7
    ws.page_margins.top = 0.75
    ws.page_margins.bottom = 0.75
    
    # Set print area
    ws.print_area = f'A1:F{row_num + 1}'
    
    # Prepare response
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    filename = f"CustomerOrder_{sales_order.order_number}_{sales_order.order_date.strftime('%Y%m%d')}.xlsx"
    response['Content-Disposition'] = f'attachment; filename={filename}'
    
    wb.save(response)
    return response

def _no_role_home(user):
    """Purchase request approvers and purchasers may have no role, and the home page is for Admins only."""
    if not getattr(user, 'role', None) and (user.approval_levels.exists() or user.purchaser_groups.exists()):
        return 'purchaserequest:list'
    return 'home'


def login_view(request):
    if request.user.is_authenticated:
        # Redirect based on user role and company
        role = getattr(request.user, 'role', None)
        if role:
            company = getattr(role, 'company', 'Junaid')
            if role.role == 'Salesman':
                if company == 'Alabama':
                    return redirect('alabama:alabama_sales_home')
                return redirect('sales_home')
            if role.role == 'Admin':
                if company == 'Alabama':
                    return redirect('alabama:home')
                return redirect('home')
        return redirect(_no_role_home(request.user))
    
    # Your normal login logic here
    if request.method == 'POST':
        username = request.POST['username']
        password = request.POST['password']
        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            # Redirect after login based on role and company
            role = getattr(request.user, 'role', None)
            if role:
                company = getattr(role, 'company', 'Junaid')
                if role.role == 'Salesman':
                    if company == 'Alabama':
                        return redirect('alabama:alabama_sales_home')
                    return redirect('sales_home')
                if role.role == 'Admin':
                    if company == 'Alabama':
                        return redirect('alabama:home')
                    return redirect('home')
            return redirect(_no_role_home(request.user))
        else:
            # Invalid login, show error
            return render(request, 'so/login.html', {'error': 'Invalid credentials'})
    
    return render(request, 'so/login.html')



def logout_view(request):
    logout(request)
    return redirect('login')


@role_required('Admin')
@login_required
def home(request):
    import calendar

    from django.template.loader import render_to_string
    from so.sap_salesorder_views import salesman_scope_q_salesorder
    from so.models import SAPARInvoice, SAPARCreditMemo
    from django.db.models import Sum, Q
    from django.db.models.functions import Coalesce
    from decimal import Decimal
    
    today = date.today()
    current_year = today.year
    current_month = today.month
    
    # Get store filter (default to HO)
    store_filter = request.GET.get('store', 'HO').strip()

    # Calendar month selector: one or more months via repeated cal_month= (combined totals & grid)
    cal_year_raw = request.GET.get('cal_year', '').strip()
    calendar_year_min = 2024  # SAP calendar data available from this year onward
    calendar_year_max = current_year + 1
    calendar_years = list(range(calendar_year_min, calendar_year_max + 1))
    try:
        cal_year = int(cal_year_raw) if cal_year_raw else current_year
    except (ValueError, TypeError):
        cal_year = current_year
    if cal_year not in calendar_years:
        cal_year = current_year

    cal_months = []
    for raw in request.GET.getlist('cal_month'):
        try:
            m = int(str(raw).strip())
            if 1 <= m <= 12:
                cal_months.append(m)
        except (ValueError, TypeError):
            continue
    cal_months = sorted(set(cal_months))
    if not cal_months:
        cal_months = [current_month]
    cal_month = cal_months[0]
    month_names_short = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    calendar_months = [(i, month_names_short[i - 1]) for i in range(1, 13)]
    calendar_display = date(cal_year, cal_months[0], 1)
    if len(cal_months) == 1:
        calendar_period_label = calendar_display.strftime('%B %Y')
    else:
        calendar_period_label = ', '.join(calendar.month_name[m] for m in cal_months) + ' ' + str(cal_year)
    
    # Get base querysets with salesman scope (exclude Z.DUTY — duty entries with zero cost that distort GP)
    invoice_qs_base = SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user)).exclude(salesman_name__iexact='Z.DUTY')
    creditmemo_qs_base = SAPARCreditMemo.objects.filter(salesman_scope_q_salesorder(request.user)).exclude(salesman_name__iexact='Z.DUTY')
    
    # Apply store filter (if not "Total", filter by store; if "Total", show all)
    if store_filter and store_filter != 'Total':
        invoice_qs = invoice_qs_base.filter(store=store_filter)
        creditmemo_qs = creditmemo_qs_base.filter(store=store_filter)
    else:
        # "Total" means show all (HO + Others combined)
        invoice_qs = invoice_qs_base
        creditmemo_qs = creditmemo_qs_base
    
    # Check if user is admin
    is_admin = request.user.is_superuser or request.user.is_staff or (hasattr(request.user, 'role') and request.user.role.role == 'Admin')
    
    # Calculate Today's Sales and GP
    today_invoices = invoice_qs.filter(posting_date=today)
    today_creditmemos = creditmemo_qs.filter(posting_date=today)
    today_sales = (
        today_invoices.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total'] +
        today_creditmemos.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total']
    )
    today_gp = Decimal('0')
    if is_admin:
        today_gp = (
            today_invoices.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total'] +
            today_creditmemos.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total']
        )
    
    # Calculate This Month's Sales and GP
    month_invoices = invoice_qs.filter(posting_date__year=current_year, posting_date__month=current_month)
    month_creditmemos = creditmemo_qs.filter(posting_date__year=current_year, posting_date__month=current_month)
    month_sales = (
        month_invoices.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total'] +
        month_creditmemos.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total']
    )
    month_gp = Decimal('0')
    if is_admin:
        month_gp = (
            month_invoices.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total'] +
            month_creditmemos.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total']
        )
    
    # Calculate This Year's Sales and GP
    year_invoices = invoice_qs.filter(posting_date__year=current_year)
    year_creditmemos = creditmemo_qs.filter(posting_date__year=current_year)
    year_sales = (
        year_invoices.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total'] +
        year_creditmemos.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total']
    )
    year_gp = Decimal('0')
    if is_admin:
        year_gp = (
            year_invoices.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total'] +
            year_creditmemos.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total']
        )
    
    # Calculate This Week Total (from last Monday to today, or just today if today is Monday)
    today_weekday = today.weekday()  # Monday is 0, Sunday is 6
    if today_weekday == 0:  # Today is Monday
        week_start = today
    else:
        # Calculate days back to last Monday
        days_back = today_weekday
        week_start = today - timedelta(days=days_back)
    
    week_invoices = invoice_qs.filter(posting_date__gte=week_start, posting_date__lte=today)
    week_creditmemos = creditmemo_qs.filter(posting_date__gte=week_start, posting_date__lte=today)
    week_sales = (
        week_invoices.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total'] +
        week_creditmemos.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total']
    )
    week_gp = Decimal('0')
    if is_admin:
        week_gp = (
            week_invoices.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total'] +
            week_creditmemos.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total']
        )
    
    # Calendar days: for each selected month, same rules (current month → 1..today only)
    month_days = []
    weekly_totals = []
    for grid_month in cal_months:
        _, last_day_in_month = calendar.monthrange(cal_year, grid_month)
        is_grid_current_month = cal_year == current_year and grid_month == current_month
        last_calendar_day = min(today.day, last_day_in_month) if is_grid_current_month else last_day_in_month
        week_acc = None

        # Leading empty cells so the first day lines up under its weekday (Mon-start).
        for _ in range(date(cal_year, grid_month, 1).weekday()):
            month_days.append({'is_empty_cell': True})

        for day_num in range(1, last_calendar_day + 1):
            day_date = date(cal_year, grid_month, day_num)

            if store_filter and store_filter != 'Total':
                day_invoices = invoice_qs_base.filter(posting_date=day_date, store=store_filter)
                day_creditmemos = creditmemo_qs_base.filter(posting_date=day_date, store=store_filter)
            else:
                day_invoices = invoice_qs_base.filter(posting_date=day_date)
                day_creditmemos = creditmemo_qs_base.filter(posting_date=day_date)

            day_sales = (
                day_invoices.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total'] +
                day_creditmemos.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total']
            )
            day_gp = Decimal('0')
            if is_admin:
                day_gp = (
                    day_invoices.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total'] +
                    day_creditmemos.aggregate(total=Coalesce(Sum('total_gross_profit'), Decimal('0')))['total']
                )

            day_sales_val = day_sales or Decimal('0')
            day_gp_val = day_gp or Decimal('0')
            day_gp_pct = (float(day_gp_val) / float(day_sales_val) * 100) if day_sales_val else 0
            day_doc_count = day_invoices.count() + day_creditmemos.count()

            # Weekly totals (Mon-Sat), mirroring the brandwise quotation calendar.
            if day_date.weekday() == 0 or week_acc is None:
                week_acc = {
                    'label': f"Week of {day_date.strftime('%d %b')}",
                    'sales': Decimal('0'),
                    'gp': Decimal('0'),
                    'doc_count': 0,
                }
                weekly_totals.append(week_acc)
            if day_date.weekday() <= 5:
                week_acc['sales'] += day_sales_val
                week_acc['gp'] += day_gp_val
                week_acc['doc_count'] += day_doc_count

            month_days.append({
                'day': day_num,
                'date': day_date,
                'formatted_date': f"{month_names_short[grid_month - 1]} {day_num}",
                'sales': day_sales_val,
                'gp': day_gp_val,
                'doc_count': day_doc_count,
                'gp_pct': round(day_gp_pct, 1),
                'has_sales': bool(day_sales and day_sales > Decimal('0')),
            })

        # Trailing empty cells so each month ends on a complete week row.
        trailing_empty_cells = (7 - (len(month_days) % 7)) % 7
        for _ in range(trailing_empty_cells):
            month_days.append({'is_empty_cell': True})

    # Keep month summary exactly aligned with what is shown in day cards.
    day_cells = [d for d in month_days if not d.get('is_empty_cell')]
    calendar_grid_month_sales = sum((d['sales'] for d in day_cells), Decimal('0'))
    calendar_grid_month_gp = sum((d['gp'] for d in day_cells), Decimal('0'))
    calendar_grid_month_doc_count = sum((d['doc_count'] for d in day_cells))
    _cms = float(calendar_grid_month_sales)
    calendar_grid_month_gp_pct = round(float(calendar_grid_month_gp) / _cms * 100, 1) if _cms else 0

    for week in weekly_totals:
        _ws = float(week['sales'])
        week['gp_pct'] = round(float(week['gp']) / _ws * 100, 1) if _ws else 0

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.GET.get('ajax') == 'calendar':
        calendar_html = render_to_string(
            'so/_home_calendar_grid.html',
            {
                'month_days': month_days,
                'today': today,
                'is_admin': is_admin,
                'cal_months': cal_months,
                'weekly_totals': weekly_totals,
                'calendar_grid_month_sales': calendar_grid_month_sales,
                'calendar_grid_month_gp': calendar_grid_month_gp,
                'calendar_grid_month_gp_pct': calendar_grid_month_gp_pct,
                'calendar_grid_month_doc_count': calendar_grid_month_doc_count,
            },
            request=request,
        )
        return HttpResponse(calendar_html, content_type='text/html')

    def _gp_pct(gp, sales):
        s = float(sales or Decimal('0'))
        return round((float(gp or Decimal('0')) / s * 100), 1) if s else 0

    return render(request, 'so/home.html', {
        'today_sales': today_sales or Decimal('0'),
        'today_gp': today_gp or Decimal('0'),
        'today_gp_pct': _gp_pct(today_gp, today_sales),
        'month_sales': month_sales or Decimal('0'),
        'month_gp': month_gp or Decimal('0'),
        'month_gp_pct': _gp_pct(month_gp, month_sales),
        'year_sales': year_sales or Decimal('0'),
        'year_gp': year_gp or Decimal('0'),
        'year_gp_pct': _gp_pct(year_gp, year_sales),
        'week_sales': week_sales or Decimal('0'),
        'week_gp': week_gp or Decimal('0'),
        'week_gp_pct': _gp_pct(week_gp, week_sales),
        'is_admin': is_admin,
        'store_filter': store_filter,
        'month_days': month_days,
        'weekly_totals': weekly_totals,
        'current_month': current_month,
        'current_year': current_year,
        'today': today,
        'cal_year': cal_year,
        'cal_month': cal_month,
        'cal_months': cal_months,
        'calendar_years': calendar_years,
        'calendar_months': calendar_months,
        'calendar_display': calendar_display,
        'calendar_period_label': calendar_period_label,
        'calendar_grid_month_sales': calendar_grid_month_sales,
        'calendar_grid_month_gp': calendar_grid_month_gp,
        'calendar_grid_month_gp_pct': calendar_grid_month_gp_pct,
        'calendar_grid_month_doc_count': calendar_grid_month_doc_count,
    })

def sales_home(request):
    if request.user.is_authenticated:
        from so.sap_salesorder_views import salesman_scope_q_salesorder
        from so.models import SAPARInvoice, SAPARCreditMemo
        from django.db.models import Sum
        from django.db.models.functions import Coalesce
        from decimal import Decimal
        
        today = date.today()
        current_year = today.year
        current_month = today.month
        
        # Get base querysets with salesman scope (exclude Z.DUTY — duty entries with zero cost that distort GP)
        invoice_qs = SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user)).exclude(salesman_name__iexact='Z.DUTY')
        creditmemo_qs = SAPARCreditMemo.objects.filter(salesman_scope_q_salesorder(request.user)).exclude(salesman_name__iexact='Z.DUTY')
        
        # Calculate Today's Sales
        today_invoices = invoice_qs.filter(posting_date=today)
        today_creditmemos = creditmemo_qs.filter(posting_date=today)
        today_sales = (
            today_invoices.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total'] +
            today_creditmemos.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total']
        )
        
        # Calculate This Month's Sales
        month_invoices = invoice_qs.filter(posting_date__year=current_year, posting_date__month=current_month)
        month_creditmemos = creditmemo_qs.filter(posting_date__year=current_year, posting_date__month=current_month)
        month_sales = (
            month_invoices.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total'] +
            month_creditmemos.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total']
        )
        
        # Calculate This Year's Sales
        year_invoices = invoice_qs.filter(posting_date__year=current_year)
        year_creditmemos = creditmemo_qs.filter(posting_date__year=current_year)
        year_sales = (
            year_invoices.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total'] +
            year_creditmemos.aggregate(total=Coalesce(Sum('doc_total_without_vat'), Decimal('0')))['total']
        )
        
        from so.item_monthly_sales_qty import can_open_plan_tab
        return render(request, 'so/sales_home.html', {
            'show_plan_2027': can_open_plan_tab(request.user),       # not for Alabama accounts
            'today_sales': today_sales or Decimal('0'),
            'month_sales': month_sales or Decimal('0'),
            'year_sales': year_sales or Decimal('0'),
        })
    else:
        return redirect('login')

def details(request):
    return render(request, 'so/SALESORDERWEB.html')
#import messages
from django.contrib import messages
def customer_list(request):
    customers = Customer.objects.all().order_by('customer_name')
    salesmen = Salesman.objects.all().order_by('salesman_name')

    # Search / salesman filters are applied server-side so they work across
    # every page, not just the rows currently on screen.
    search_q = request.GET.get('q', '').strip()
    salesman_id = request.GET.get('salesman', '').strip()
    if search_q:
        customers = customers.filter(
            Q(customer_code__icontains=search_q) | Q(customer_name__icontains=search_q)
        )
    if salesman_id.isdigit():
        customers = customers.filter(salesman_id=int(salesman_id))

    paginator = Paginator(customers, 50)
    page_obj = paginator.get_page(request.GET.get('page'))

    params = request.GET.copy()
    params.pop('page', None)

    return render(request, 'so/customers/customer_list.html', {
        'customers': page_obj,
        'page_obj': page_obj,
        'total_customers': paginator.count,
        'page_querystring': params.urlencode(),
        'search_q': search_q,
        'selected_salesman': salesman_id,
        'form': CustomerForm(),
        'salesmen':salesmen  # Empty form for adding new customers
    })

@require_POST
def add_customer(request):
    form = CustomerForm(request.POST)
    if form.is_valid():
        form.save()
        messages.success(request, 'Customer added successfully!')
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f"{field}: {error}")
    return redirect('customer_list')

@require_POST
def delete_customer(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id)
    customer.delete()
    messages.success(request, 'Customer deleted successfully!')
    return redirect('customer_list')


#####################################  ITEM SECTION ################################################################
import re
from functools import reduce

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.db.models import Q, Case, When, Value, IntegerField

from .models import Items
from .forms import ItemForm

# Usernames that can see and edit item cost (items list + create/edit forms). Add more as needed.
ITEM_COST_VISIBLE_USERNAMES = {'manager', 'admin','adil','azaad'}


def _build_item_search_queryset(request, base_queryset=None):
    """Shared backend logic for advanced item search. Returns filtered queryset."""
    items = base_queryset if base_queryset is not None else Items.objects.all()

    # ── Firm filter ──
    firm = request.GET.get('firm', '').strip()
    if firm:
        items = items.filter(item_firm=firm)

    # ── Bulk code search (exact match, multiple codes) ──
    multi_codes = request.GET.get('multi_codes', '').strip()
    if multi_codes:
        codes = [c.strip() for c in re.split(r'[,\s\n;]+', multi_codes) if c.strip()]
        if codes:
            code_query = reduce(
                lambda a, b: a | b,
                [Q(item_code__iexact=c) for c in codes]
            )
            items = items.filter(code_query)
            # Order results by the same order as pasted codes
            ordering = Case(
                *[When(item_code__iexact=c, then=Value(i)) for i, c in enumerate(codes)],
                default=Value(len(codes)),
                output_field=IntegerField(),
            )
            items = items.order_by(ordering)

    # ── Single search query (partial / contains match) ──
    query = request.GET.get('q', '').strip()
    if query:
        search_in = request.GET.get('search_in', 'all')
        if search_in == 'code':
            items = items.filter(item_code__icontains=query)
        elif search_in == 'description':
            items = items.filter(item_description__icontains=query)
        elif search_in == 'upvc':
            items = items.filter(item_upvc__icontains=query)
        else:
            items = items.filter(
                Q(item_code__icontains=query)
                | Q(item_description__icontains=query)
                | Q(item_firm__icontains=query)
                | Q(item_upvc__icontains=query)
            )

    # ── Price range ──
    for param, lookup in [('min_price', 'item_price__gte'), ('max_price', 'item_price__lte')]:
        val = request.GET.get(param, '').strip()
        if val:
            try:
                items = items.filter(**{lookup: float(val)})
            except ValueError:
                pass

    # ── Stock range ──
    for param, lookup in [('min_stock', 'item_stock__gte'), ('max_stock', 'item_stock__lte')]:
        val = request.GET.get(param, '').strip()
        if val:
            try:
                items = items.filter(**{lookup: int(val)})
            except ValueError:
                pass

    return items


def _get_not_found_codes(request, queryset):
    """Compare searched bulk codes against found results."""
    multi_codes_raw = request.GET.get('multi_codes', '').strip()
    if not multi_codes_raw:
        return []
    searched = [c.strip() for c in re.split(r'[,\s\n;]+', multi_codes_raw) if c.strip()]
    found_lower = {
        c.lower()
        for c in queryset.values_list('item_code', flat=True).distinct()
    }
    return [c for c in searched if c.lower() not in found_lower]


# ─── List all items ───────────────────────────────────────────
def item_list(request):
    firms = (
        Items.objects.values_list('item_firm', flat=True)
        .distinct()
        .order_by('item_firm')
    )

    items_qs = _build_item_search_queryset(request)
    total_count = items_qs.count()
    not_found_codes = _get_not_found_codes(request, items_qs)
    items = items_qs[:500]
    can_see_cost = (
        request.user.is_authenticated
        and (request.user.username or '').strip().lower() in {u.lower() for u in ITEM_COST_VISIBLE_USERNAMES}
    )

    return render(request, 'so/items/item_list.html', {
        'items': items,
        'firms': firms,
        'total_count': total_count,
        'not_found_codes': not_found_codes,
        'can_see_cost': can_see_cost,
        'search_params': {
            'firm': request.GET.get('firm', ''),
            'q': request.GET.get('q', ''),
            'search_in': request.GET.get('search_in', 'all'),
            'multi_codes': request.GET.get('multi_codes', ''),
            'min_price': request.GET.get('min_price', ''),
            'max_price': request.GET.get('max_price', ''),
            'min_stock': request.GET.get('min_stock', ''),
            'max_stock': request.GET.get('max_stock', ''),
        },
    })


# ─── AJAX endpoint ────────────────────────────────────────────
def item_list_ajax(request):
    items_qs = _build_item_search_queryset(request)
    total_count = items_qs.count()
    not_found_codes = _get_not_found_codes(request, items_qs)
    items = items_qs[:500]
    can_see_cost = (
        request.user.is_authenticated
        and (request.user.username or '').strip().lower() in {u.lower() for u in ITEM_COST_VISIBLE_USERNAMES}
    )

    html = render_to_string(
        'so/items/partials/item_table.html',
        {'items': items, 'can_see_cost': can_see_cost},
        request=request,
    )
    return JsonResponse({
        'html': html,
        'total_count': total_count,
        'not_found_codes': not_found_codes,
    })


# ─── Create ───────────────────────────────────────────────────
def item_create(request):
    if request.method == 'POST':
        form = ItemForm(request.POST)
    else:
        form = ItemForm()
    if not (request.user.is_authenticated and (request.user.username or '').strip().lower() in {u.lower() for u in ITEM_COST_VISIBLE_USERNAMES}):
        form.fields.pop('item_cost', None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, "Item created successfully.")
        return redirect('item_list')
    return render(request, 'so/items/item_form.html', {
        'form': form,
        'title': 'Add Item',
    })


# ─── Edit ─────────────────────────────────────────────────────
def item_edit(request, pk):
    item = get_object_or_404(Items, pk=pk)
    if request.method == 'POST':
        form = ItemForm(request.POST, instance=item)
    else:
        form = ItemForm(instance=item)
    if not (request.user.is_authenticated and (request.user.username or '').strip().lower() in {u.lower() for u in ITEM_COST_VISIBLE_USERNAMES}):
        form.fields.pop('item_cost', None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, "Item updated successfully.")
        return redirect('item_list')
    return render(request, 'so/items/item_form.html', {
        'form': form,
        'title': 'Edit Item',
    })


# ─── Delete ───────────────────────────────────────────────────
@csrf_exempt
def item_delete(request, pk):
    item = get_object_or_404(Items, pk=pk)
    if request.method == 'POST':
        item.delete()
        messages.success(request, "Item deleted successfully.")
    return redirect('item_list')
#####################################################################################################################


############################################   REST API VIEWS   ####################################################
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, permissions
from .serializers import *
from .models import *
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from rest_framework.permissions import AllowAny
from django.contrib.auth import authenticate
from rest_framework.authtoken.models import Token


@method_decorator(csrf_exempt, name='dispatch')
class SalesOrderCreateView(APIView):
    permission_classes = [AllowAny]  # or adjust as needed

    def post(self, request):
        serializer = SalesOrderSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class CustomerBySalesmanView(APIView):
    def get(self, request):
        salesman_id = request.GET.get('salesman_id')
        customers = Customer.objects.filter(salesman_id=salesman_id)
        serializer = CustomerSerializer(customers, many=True)
        return Response(serializer.data)

# class ItemsByFirmView(APIView):
#     def get(self, request):
#         firm = request.GET.get('firm')
#         items = Items.objects.filter(item_firm=firm)
#         serializer = ItemsSerializer(items, many=True)
#         return Response(serializer.data)



class ItemPriceView(APIView):
    def get(self, request):
        item_id = request.GET.get('item_id')
        customer_id = request.GET.get('customer_id')
        item = Items.objects.get(id=item_id)
        custom_price = CustomerPrice.objects.filter(
            customer_id=customer_id,
            item_id=item_id
        ).first()
        return Response({
            "default_price": float(item.item_price),
            "custom_price": str(custom_price.custom_price) if custom_price else None
        })

class SalesmanList(APIView):
    permission_classes = [AllowAny]
    def get(self, request):
        qs = Salesman.objects.values('id', 'salesman_name')
        return Response(list(qs))

class CustomersBySalesman(APIView):
    permission_classes = [AllowAny]
    def get(self, request):
        salesman_id = request.GET.get('salesman_id')
        qs = Customer.objects.filter(salesman_id=salesman_id).values('id', 'customer_name')
        return Response(list(qs))

class UniqueFirms(APIView):
    permission_classes = [AllowAny]
    def get(self, request):
        firms = Items.objects.values_list('item_firm', flat=True).distinct()
        return Response(list(firms))


# class ItemsByFirm(APIView):
#     permission_classes = [AllowAny]
#     def get(self, request):
#         firm = request.GET.get('firm')
#         qs = Items.objects.filter(item_firm=firm).values('id', 'item_description')
#         return Response({'items': list(qs)})
@method_decorator(csrf_exempt, name='dispatch')
class ItemsByFirm(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        firm = request.GET.get('firm')
        
        if firm == 'All':
            # Return all items with firm information
            qs = Items.objects.all().values('id', 'item_description', 'item_firm')
            items = [
                {
                    'id': item['id'],
                    'item_description': item['item_description'],
                    'firm': item['item_firm']  # Include firm info
                }
                for item in qs
            ]
        else:
            # Return items for specific firm
            qs = Items.objects.filter(item_firm=firm).values('id', 'item_description')
            items = [
                {
                    'id': item['id'],
                    'item_description': item['item_description'],
                    'firm': firm  # Include the firm
                }
                for item in qs
            ]
        
        return Response({'items': items})
class ItemPriceView(APIView):
    permission_classes = [AllowAny]
    def get(self, request):
        item_id = request.GET.get('item_id')
        customer_id = request.GET.get('customer_id')
        item = Items.objects.get(id=item_id)
        custom = CustomerPrice.objects.filter(customer_id=customer_id, item_id=item_id).first()
        return Response({
            'default_price': float(item.item_price),
            'custom_price': str(custom.custom_price) if custom else None
        })



from rest_framework.authentication import TokenAuthentication
from rest_framework.permissions import IsAuthenticated

class SalesOrderListAPI(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        filter_status = request.GET.get("status")
        salesman_name = request.user.first_name

        qs = SalesOrder.objects.filter(salesman__salesman_name=salesman_name)

        if filter_status == "taken":
            qs = qs.filter(order_taken=True)
        elif filter_status == "pending":
            qs = qs.filter(order_taken=False)

        qs = qs.order_by('-order_date')
        from .serializers import SalesOrderListSerializer
        serializer = SalesOrderListSerializer(qs, many=True)
        return Response(serializer.data)

class SalesOrderDetailAPI(APIView):
    permission_classes = [AllowAny]
    def get(self, request, pk):
        from .serializers import SalesOrderDetailSerializer
        so = SalesOrder.objects.get(pk=pk)
        serializer = SalesOrderDetailSerializer(so)
        return Response(serializer.data)
    
    def post(self, request, pk):
        # This endpoint POST is for marking order as taken, just like your old logic
        so = SalesOrder.objects.get(pk=pk)
        mark = request.data.get("mark_taken")
        if mark:
            so.order_taken = True
            so.save()
        from .serializers import SalesOrderDetailSerializer

        serializer = SalesOrderDetailSerializer(so)
        return Response(serializer.data)


class LoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        username = request.data.get("username")
        password = request.data.get("password")

        user = authenticate(username=username, password=password)
        if user:
            token, _ = Token.objects.get_or_create(user=user)
            return Response({
                "token": token.key,
                "username": user.username,
                "first_name": user.first_name,
            })
        return Response({"error": "Invalid credentials"}, status=401)


###################### CUSTOMER CRED ##############
class CreateCustomerView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]
    
    def post(self, request):
        """Create a new customer"""
        try:
            # Extract data from request
            customer_code = request.data.get('customer_code', '').strip()
            customer_name = request.data.get('customer_name', '').strip()
            salesman_id = request.data.get('salesman')
            
            # Validate required fields
            if not customer_code:
                return Response(
                    {'error': 'Customer code is required'}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            if not customer_name:
                return Response(
                    {'error': 'Customer name is required'}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Check if customer code already exists
            if Customer.objects.filter(customer_code=customer_code).exists():
                return Response(
                    {'error': 'Customer with this code already exists'}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Validate salesman if provided
            salesman = None
            if salesman_id:
                try:
                    salesman = Salesman.objects.get(id=salesman_id)
                except Salesman.DoesNotExist:
                    return Response(
                        {'error': 'Invalid salesman selected'}, 
                        status=status.HTTP_400_BAD_REQUEST
                    )
            
            # Create customer
            customer = Customer.objects.create(
                customer_code=customer_code,
                customer_name=customer_name,
                salesman=salesman
            )
            
            # Serialize and return response
            serializer = CustomerSerializer(customer)
            return Response(
                {
                    'message': 'Customer created successfully',
                    'customer': serializer.data
                }, 
                status=status.HTTP_201_CREATED
            )
            
        except Exception as e:
            return Response(
                {'error': f'An error occurred: {str(e)}'}, 
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class CustomerListView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]
    
    def get(self, request):
        """Get all customers with optional filtering"""
        try:
            # Get query parameters for filtering
            salesman_id = request.query_params.get('salesman_id')
            search = request.query_params.get('search', '').strip()
            
            # Base queryset
            queryset = Customer.objects.select_related('salesman').all()
            
            # Apply filters
            if salesman_id:
                queryset = queryset.filter(salesman_id=salesman_id)
            
            if search:
                queryset = queryset.filter(
                    models.Q(customer_name__icontains=search) |
                    models.Q(customer_code__icontains=search)
                )
            
            # Order by name
            queryset = queryset.order_by('customer_name')
            
            # Serialize
            serializer = CustomerSerializer(queryset, many=True)
            return Response(serializer.data)
            
        except Exception as e:
            return Response(
                {'error': f'An error occurred: {str(e)}'}, 
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class CustomerDetailView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]
    
    def get(self, request, pk):
        """Get customer details"""
        try:
            customer = Customer.objects.select_related('salesman').get(pk=pk)
            serializer = CustomerSerializer(customer)
            return Response(serializer.data)
        except Customer.DoesNotExist:
            return Response(
                {'error': 'Customer not found'}, 
                status=status.HTTP_404_NOT_FOUND
            )
    
    def put(self, request, pk):
        """Update customer"""
        try:
            customer = Customer.objects.get(pk=pk)
            
            # Update fields if provided
            if 'customer_name' in request.data:
                customer.customer_name = request.data['customer_name'].strip()
            
            if 'customer_code' in request.data:
                new_code = request.data['customer_code'].strip()
                # Check if new code already exists (excluding current customer)
                if Customer.objects.exclude(pk=pk).filter(customer_code=new_code).exists():
                    return Response(
                        {'error': 'Customer with this code already exists'}, 
                        status=status.HTTP_400_BAD_REQUEST
                    )
                customer.customer_code = new_code
            
            if 'salesman' in request.data:
                salesman_id = request.data['salesman']
                if salesman_id:
                    try:
                        customer.salesman = Salesman.objects.get(id=salesman_id)
                    except Salesman.DoesNotExist:
                        return Response(
                            {'error': 'Invalid salesman selected'}, 
                            status=status.HTTP_400_BAD_REQUEST
                        )
                else:
                    customer.salesman = None
            
            customer.save()
            
            serializer = CustomerSerializer(customer)
            return Response({
                'message': 'Customer updated successfully',
                'customer': serializer.data
            })
            
        except Customer.DoesNotExist:
            return Response(
                {'error': 'Customer not found'}, 
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {'error': f'An error occurred: {str(e)}'}, 
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
    
    def delete(self, request, pk):
        """Delete customer"""
        try:
            customer = Customer.objects.get(pk=pk)
            customer.delete()
            return Response(
                {'message': 'Customer deleted successfully'}, 
                status=status.HTTP_204_NO_CONTENT
            )
        except Customer.DoesNotExist:
            return Response(
                {'error': 'Customer not found'}, 
                status=status.HTTP_404_NOT_FOUND
            )




##########################  PDF  #######################
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image, PageBreak
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch, mm
from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT, TA_JUSTIFY
from reportlab.pdfgen import canvas
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from io import BytesIO
import requests

from django.conf import settings
import os
import logging
from PyPDF2 import PdfReader, PdfWriter

logger = logging.getLogger(__name__)


class NumberedCanvas(canvas.Canvas):
    def __init__(self, *args, **kwargs):
        canvas.Canvas.__init__(self, *args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        """add page info to each page (page x of y)"""
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_number(num_pages)
            canvas.Canvas.showPage(self)
        canvas.Canvas.save(self)

    def draw_page_number(self, page_count):
        self.setFont("Helvetica", 9)
        self.setFillColor(colors.grey)
        self.drawRightString(
            letter[0] - 0.5*inch,
            0.5*inch,
            f"Page {self._pageNumber} of {page_count}"
        )
        # Add generation timestamp
        self.drawString(
            0.5*inch,
            0.5*inch,
            f"Generated on: {datetime.now().strftime('%d-%m-%Y %H:%M')}"
        )
#import response
from django.http import HttpResponse



"""
Sales Order PDF Export — Junaid & Alabama Divisions
Refactored for enterprise-grade visual output using ReportLab only.
"""
import os
from io import BytesIO
from datetime import datetime

import requests
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404

from reportlab.lib import colors
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import inch, mm
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_LEFT, TA_RIGHT, TA_CENTER
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle, Paragraph,
    Spacer, Image, KeepTogether,
)

from so.models import SalesOrder


# ─────────────────────────────────────────────────────────────────────────────
# THEME DEFINITIONS — each division gets a complete color palette
# ─────────────────────────────────────────────────────────────────────────────

THEMES = {
    'junaid': {
        'name': 'JUNAID',
        'primary': HexColor('#1B2A4A'),          # Deep navy
        'primary_light': HexColor('#2C4A7C'),     # Medium navy
        'accent': HexColor('#D4912A'),            # Warm gold
        'accent_light': HexColor('#F5E6CC'),      # Pale gold tint
        'header_bg': HexColor('#1B2A4A'),         # Table headers
        'row_alt': HexColor('#F7F9FC'),           # Zebra stripe
        'row_white': colors.white,
        'total_bg': HexColor('#EBF0F7'),          # Totals row
        'grand_total_bg': HexColor('#E8F0E8'),    # Grand total highlight
        'border': HexColor('#D1D5DB'),            # Grid lines
        'border_heavy': HexColor('#9CA3AF'),      # Outer box
        'text': HexColor('#1F2937'),              # Body text
        'text_muted': HexColor('#6B7280'),        # Labels
        'text_white': colors.white,
        'logo_urls': [
            'https://junaidworld.com/wp-content/uploads/2023/09/footer-logo.png.webp',
        ],
        'logo_local': [
            'media/footer-logo1.png',
            'static/images/footer-logo.png',
        ],
        'ramdan_local': 'media/ramdan.png',
        'terms_prefix': 'Junaid Trading',
    },
    'alabama': {
        'name': 'ALABAMA',
        'primary': HexColor('#1A1A1A'),           # Rich black
        'primary_light': HexColor('#3D3D3D'),     # Charcoal
        'accent': HexColor('#C0392B'),            # Signature red
        'accent_light': HexColor('#FDECEA'),      # Pale red tint
        'header_bg': HexColor('#1A1A1A'),         # Table headers
        'row_alt': HexColor('#FAFAFA'),           # Zebra stripe
        'row_white': colors.white,
        'total_bg': HexColor('#F5F5F5'),          # Totals row
        'grand_total_bg': HexColor('#FDECEA'),    # Grand total highlight
        'border': HexColor('#D1D5DB'),
        'border_heavy': HexColor('#9CA3AF'),
        'text': HexColor('#1A1A1A'),
        'text_muted': HexColor('#6B7280'),
        'text_white': colors.white,
        'logo_urls': [
            'https://alabamauae.com/alabama4.png',
        ],
        'logo_local': [
            'media/alabama.jpeg',
            'static/images/alabama-logo.png',
            'media/alabama-logo.png',
        ],
        'ramdan_local': 'media/ramdan.png',
        'terms_prefix': 'Alabama Systems',
    },
}


# ─────────────────────────────────────────────────────────────────────────────
# TYPOGRAPHY & SPACING CONSTANTS
# ─────────────────────────────────────────────────────────────────────────────

FONT_TITLE = 16
FONT_SUBTITLE = 8
FONT_SECTION = 10
FONT_BODY = 8.5
FONT_BODY_SM = 7.5
FONT_TABLE_HDR = 8
FONT_TABLE_BODY = 7.5
FONT_FOOTER = 6
FONT_TERMS = 7
FONT_NOTES = 7.5
FONT_GRAND_TOTAL = 11

LOGO_WIDTH = 2.5 * inch
LOGO_HEIGHT = 0.95 * inch

PAGE_MARGIN_H = 0.5 * inch
PAGE_MARGIN_TOP = 0.5 * inch
PAGE_MARGIN_BOT = 0.5 * inch

SP_SECTION = 6
SP_INNER = 3
SP_AFTER_TABLE = 4


# ─────────────────────────────────────────────────────────────────────────────
# STYLE FACTORY — builds themed ParagraphStyles
# ─────────────────────────────────────────────────────────────────────────────

def _build_styles(theme):
    """Build a dict of ParagraphStyles bound to the given theme palette."""
    base = getSampleStyleSheet()['Normal']
    return {
        'title': ParagraphStyle(
            'SOTitle', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_TITLE,
            textColor=theme['primary'], leading=FONT_TITLE + 4,
            alignment=TA_CENTER,
        ),
        'subtitle': ParagraphStyle(
            'SOSubtitle', parent=base,
            fontName='Helvetica', fontSize=FONT_SUBTITLE,
            textColor=theme['text_muted'], leading=FONT_SUBTITLE + 3,
            alignment=TA_CENTER,
        ),
        'section': ParagraphStyle(
            'SOSection', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_SECTION,
            textColor=theme['text_white'], leading=FONT_SECTION + 2,
        ),
        'label': ParagraphStyle(
            'SOLabel', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_BODY_SM,
            textColor=theme['text_muted'], leading=FONT_BODY_SM + 2,
        ),
        'value': ParagraphStyle(
            'SOValue', parent=base,
            fontName='Helvetica', fontSize=FONT_BODY,
            textColor=theme['text'], leading=FONT_BODY + 2,
        ),
        'value_bold': ParagraphStyle(
            'SOValueBold', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_BODY,
            textColor=theme['text'], leading=FONT_BODY + 2,
        ),
        'th': ParagraphStyle(
            'SOTH', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_TABLE_HDR,
            textColor=theme['text_white'], leading=FONT_TABLE_HDR + 2,
        ),
        'th_r': ParagraphStyle(
            'SOTHRight', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_TABLE_HDR,
            textColor=theme['text_white'], leading=FONT_TABLE_HDR + 2,
            alignment=TA_RIGHT,
        ),
        'th_c': ParagraphStyle(
            'SOTHCenter', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_TABLE_HDR,
            textColor=theme['text_white'], leading=FONT_TABLE_HDR + 2,
            alignment=TA_CENTER,
        ),
        'td': ParagraphStyle(
            'SOTD', parent=base,
            fontName='Helvetica', fontSize=FONT_TABLE_BODY,
            textColor=theme['text'], leading=FONT_TABLE_BODY + 2,
        ),
        'td_c': ParagraphStyle(
            'SOTDCenter', parent=base,
            fontName='Helvetica', fontSize=FONT_TABLE_BODY,
            textColor=theme['text'], leading=FONT_TABLE_BODY + 2,
            alignment=TA_CENTER,
        ),
        'td_r': ParagraphStyle(
            'SOTDRight', parent=base,
            fontName='Helvetica', fontSize=FONT_TABLE_BODY,
            textColor=theme['text'], leading=FONT_TABLE_BODY + 2,
            alignment=TA_RIGHT,
        ),
        'td_bold': ParagraphStyle(
            'SOTDBold', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_TABLE_BODY,
            textColor=theme['text'], leading=FONT_TABLE_BODY + 2,
        ),
        'td_bold_r': ParagraphStyle(
            'SOTDBoldR', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_TABLE_BODY,
            textColor=theme['text'], leading=FONT_TABLE_BODY + 2,
            alignment=TA_RIGHT,
        ),
        'summary_label': ParagraphStyle(
            'SOSumLabel', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_BODY,
            textColor=theme['text'], leading=FONT_BODY + 3,
            alignment=TA_RIGHT,
        ),
        'summary_value': ParagraphStyle(
            'SOSumValue', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_BODY,
            textColor=theme['text'], leading=FONT_BODY + 3,
            alignment=TA_RIGHT,
        ),
        'grand_label': ParagraphStyle(
            'SOGrandLabel', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_GRAND_TOTAL,
            textColor=theme['primary'], leading=FONT_GRAND_TOTAL + 4,
            alignment=TA_RIGHT,
        ),
        'grand_value': ParagraphStyle(
            'SOGrandValue', parent=base,
            fontName='Helvetica-Bold', fontSize=FONT_GRAND_TOTAL,
            textColor=theme['primary'], leading=FONT_GRAND_TOTAL + 4,
            alignment=TA_RIGHT,
        ),
        'notes': ParagraphStyle(
            'SONotes', parent=base,
            fontName='Helvetica', fontSize=FONT_NOTES,
            textColor=theme['text_muted'], leading=FONT_NOTES + 3,
        ),
        'terms': ParagraphStyle(
            'SOTerms', parent=base,
            fontName='Helvetica', fontSize=FONT_TERMS,
            textColor=theme['text_muted'], leading=FONT_TERMS + 3,
        ),
        'footer': ParagraphStyle(
            'SOFooter', parent=base,
            fontName='Helvetica', fontSize=FONT_FOOTER,
            textColor=theme['text_muted'], leading=FONT_FOOTER + 2,
            alignment=TA_CENTER,
        ),
    }


# ─────────────────────────────────────────────────────────────────────────────
# SHARED HELPER FUNCTIONS
# ─────────────────────────────────────────────────────────────────────────────

def _get_ramdan_logo_path(theme=None):
    """Return absolute path to media/ramdan.png — same path as division logos."""
    # Use theme's ramdan_local (identical to logo_local path style) for Junaid and Alabama
    if theme and theme.get('ramdan_local'):
        full_path = os.path.join(settings.BASE_DIR, theme['ramdan_local'])
        full_path = os.path.normpath(os.path.abspath(full_path))
        if os.path.isfile(full_path):
            return full_path
    # Fallback: same construction as _load_logo
    base = str(getattr(settings, 'BASE_DIR', ''))
    full_path = os.path.abspath(os.path.join(base, 'media', 'ramdan.png'))
    if os.path.isfile(full_path):
        return full_path
    media_dir = os.path.join(base, 'media')
    if os.path.isdir(media_dir):
        for f in os.listdir(media_dir):
            if f.lower() == 'ramdan.png':
                return os.path.abspath(os.path.join(media_dir, f))
    return None


def _load_logo(theme):
    """
    Try local files first (faster, no network dependency), then URL fallback.
    Returns a ReportLab Image or None.
    """
    # Local candidates
    for rel_path in theme['logo_local']:
        full_path = os.path.join(settings.BASE_DIR, rel_path)
        if os.path.exists(full_path):
            try:
                return Image(full_path, width=LOGO_WIDTH, height=LOGO_HEIGHT)
            except Exception:
                continue

    # URL fallback
    for url in theme['logo_urls']:
        try:
            resp = requests.get(url, timeout=5)
            if resp.status_code == 200:
                return Image(BytesIO(resp.content), width=LOGO_WIDTH, height=LOGO_HEIGHT)
        except Exception:
            continue

    return None


def _fmt(num):
    """Format number: integers without decimals, floats with 2 decimal places."""
    if num is None:
        return "0.00"
    try:
        v = float(num)
        return f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _build_header(theme, styles, usable_width):
    """
    Build the document header block:
    Division logo and Ramdan logo on same row → Title → Accent line → Subtitle with date.
    """
    elements = []
    logo = _load_logo(theme)
    ramdan_img = None
    ramdan_path = _get_ramdan_logo_path(theme)
    if ramdan_path:
        try:
            ramdan_img = Image(str(ramdan_path), width=RAMDAN_LOGO_WIDTH, height=RAMDAN_LOGO_HEIGHT)
        except Exception as e:
            logger.warning("Ramdan logo could not be added to PDF: %s (path: %s)", e, ramdan_path)

    if logo and ramdan_img:
        # Same row: division logo centered on page, Ramdan at right; minimal spacing
        side_w = (usable_width - LOGO_WIDTH) / 2
        logo_row = Table(
            [['', logo, ramdan_img]],
            colWidths=[side_w, LOGO_WIDTH, side_w],
        )
        logo_row.setStyle(TableStyle([
            ('ALIGN', (0, 0), (0, 0), 'LEFT'),
            ('ALIGN', (1, 0), (1, 0), 'CENTER'),
            ('ALIGN', (2, 0), (2, 0), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ]))
        elements.append(logo_row)
        elements.append(Spacer(1, 2))
    elif logo:
        logo.hAlign = 'CENTER'
        elements.append(logo)
        elements.append(Spacer(1, 4))
    elif ramdan_img:
        ramdan_img.hAlign = 'RIGHT'
        elements.append(ramdan_img)
        elements.append(Spacer(1, 4))

    # Title
    elements.append(Paragraph('CUSTOMER ORDER FORM', styles['title']))
    elements.append(Spacer(1, 1))

    # Accent divider line
    line_data = [['']]
    line_tbl = Table(line_data, colWidths=[usable_width * 0.4])
    line_tbl.setStyle(TableStyle([
        ('LINEBELOW', (0, 0), (-1, -1), 2, theme['accent']),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
    ]))
    # Center the short accent line
    wrapper = Table([[line_tbl]], colWidths=[usable_width])
    wrapper.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(wrapper)
    elements.append(Spacer(1, 2))

    # Date subtitle
    elements.append(Paragraph(
        f"Generated on {datetime.now().strftime('%d %B %Y at %H:%M')}",
        styles['subtitle'],
    ))
    elements.append(Spacer(1, SP_SECTION))

    return elements


def _build_section_bar(title, theme, styles, usable_width):
    """
    Full-width section header bar with accent left-strip.
    Returns a single Table flowable.
    """
    accent_w = 4
    content_w = usable_width - accent_w

    tbl = Table(
        [['', Paragraph(title, styles['section'])]],
        colWidths=[accent_w, content_w],
    )
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, 0), theme['accent']),
        ('BACKGROUND', (1, 0), (1, 0), theme['header_bg']),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('LEFTPADDING', (1, 0), (1, 0), 8),
    ]))
    return tbl


def _build_info_table(rows, theme, styles, usable_width):
    """
    Build a two-column key:value information grid.
    rows: list of (label, value) tuples.
    """
    label_w = 1.6 * inch
    value_w = usable_width / 2 - label_w
    col_widths = [label_w, value_w, label_w, value_w]

    # Pair rows into two-column layout
    table_data = []
    paired = []
    for i in range(0, len(rows), 2):
        left = rows[i]
        right = rows[i + 1] if i + 1 < len(rows) else ('', '')
        paired.append((left, right))

    for (l_label, l_val), (r_label, r_val) in paired:
        table_data.append([
            Paragraph(l_label, styles['label']),
            Paragraph(str(l_val), styles['value_bold']),
            Paragraph(r_label, styles['label']),
            Paragraph(str(r_val), styles['value_bold']),
        ])

    tbl = Table(table_data, colWidths=col_widths)
    tbl.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        # Subtle row separators
        ('LINEBELOW', (0, 0), (-1, -2), 0.25, theme['border']),
        # Light background on label columns
        ('BACKGROUND', (0, 0), (0, -1), HexColor('#F9FAFB')),
        ('BACKGROUND', (2, 0), (2, -1), HexColor('#F9FAFB')),
    ]))
    return tbl


def _build_items_table(order_items, theme, styles, usable_width):
    """
    Build the line-items table with header, data rows, and zebra striping.
    Returns (table, subtotal).
    """
    # Column proportions tuned for A4 portrait with side margins
    col_widths = [
        0.40 * inch,   # S.No
        1.00 * inch,   # Item Code
        2.90 * inch,   # Description (widest)
        0.65 * inch,   # Qty
        0.90 * inch,   # Unit Price
        0.95 * inch,   # Total
    ]
    # Absorb remainder into description column
    allocated = sum(col_widths)
    col_widths[2] += max(0, usable_width - allocated)

    # Header row
    hdr = [
        Paragraph('#', styles['th_c']),
        Paragraph('Item Code', styles['th_c']),
        Paragraph('Description', styles['th']),
        Paragraph('Qty', styles['th_c']),
        Paragraph('Unit Price', styles['th_r']),
        Paragraph('Total', styles['th_r']),
    ]
    table_data = [hdr]

    subtotal = 0.0
    for idx, item in enumerate(order_items, 1):
        line_total = item.quantity * item.price
        subtotal += line_total

        # Truncate long descriptions gracefully
        desc = item.catalog_item.item_description or ''
        if len(desc) > 55:
            desc = desc[:55] + '…'

        table_data.append([
            Paragraph(str(idx), styles['td_c']),
            Paragraph(item.catalog_item.item_code, styles['td_c']),
            Paragraph(desc, styles['td_bold']),
            Paragraph(f"{item.quantity} {item.unit}", styles['td_c']),
            Paragraph(f"{item.price:,.2f}", styles['td_r']),
            Paragraph(f"{line_total:,.2f}", styles['td_r']),
        ])

    num_rows = len(table_data)
    tbl = Table(table_data, colWidths=col_widths, repeatRows=1)

    # Build style commands
    cmds = [
        # Header
        ('BACKGROUND', (0, 0), (-1, 0), theme['header_bg']),
        ('TEXTCOLOR', (0, 0), (-1, 0), theme['text_white']),

        # Outer box
        ('BOX', (0, 0), (-1, -1), 0.75, theme['border_heavy']),
        ('LINEBELOW', (0, 0), (-1, 0), 1, theme['border_heavy']),

        # Cell padding (compact for more rows per page)
        ('TOPPADDING', (0, 0), (-1, 0), 5),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 5),
        ('TOPPADDING', (0, 1), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 3),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),

        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]

    # Zebra striping
    for i in range(1, num_rows):
        bg = theme['row_alt'] if i % 2 == 0 else theme['row_white']
        cmds.append(('BACKGROUND', (0, i), (-1, i), bg))
        # Subtle inner line
        if i < num_rows - 1:
            cmds.append(('LINEBELOW', (0, i), (-1, i), 0.25, theme['border']))

    tbl.setStyle(TableStyle(cmds))
    return tbl, subtotal


def _build_summary_block(sales_order, subtotal, theme, styles, usable_width):
    """
    Build the financial summary (subtotal, tax, discount, grand total).
    Right-aligned block that visually anchors below the items table.
    """
    label_w = 1.6 * inch
    value_w = 1.3 * inch
    spacer_w = usable_width - label_w - value_w

    rows = []

    # Subtotal
    rows.append([
        '', '',
        Paragraph('Subtotal:', styles['summary_label']),
        Paragraph(f"{subtotal:,.2f} AED", styles['summary_value']),
    ])

    # Tax
    tax_amount = 0.0
    if hasattr(sales_order, 'tax') and sales_order.tax:
        tax_amount = float(sales_order.tax)
        rows.append([
            '', '',
            Paragraph('VAT (5%):', styles['summary_label']),
            Paragraph(f"{tax_amount:,.2f} AED", styles['summary_value']),
        ])

    # Discount
    if hasattr(sales_order, 'discount_amount') and sales_order.discount_amount:
        rows.append([
            '', '',
            Paragraph('Discount:', styles['summary_label']),
            Paragraph(f"−{float(sales_order.discount_amount):,.2f} AED", styles['summary_value']),
        ])

    # Grand total
    total_amount = float(sales_order.total_amount)
    grand_total = round(total_amount + tax_amount, 2)

    rows.append([
        '', '',
        Paragraph('Total Amount:', styles['grand_label']),
        Paragraph(f"{grand_total:,.2f} AED", styles['grand_value']),
    ])

    # Column widths: empty spacer | empty spacer | label | value
    half_spacer = spacer_w / 2
    col_widths = [half_spacer, half_spacer, label_w, value_w]

    tbl = Table(rows, colWidths=col_widths)

    num_rows = len(rows)
    cmds = [
        ('ALIGN', (2, 0), (2, -1), 'RIGHT'),
        ('ALIGN', (3, 0), (3, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -2), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -2), 2),

        # Grand total row emphasis
        ('TOPPADDING', (0, -1), (-1, -1), 6),
        ('BOTTOMPADDING', (0, -1), (-1, -1), 6),
        ('LINEABOVE', (2, -1), (3, -1), 1.5, theme['primary']),
        ('BACKGROUND', (2, -1), (3, -1), theme['grand_total_bg']),

        # Subtle line above subtotal row if multiple summary rows
        ('LINEABOVE', (2, 0), (3, 0), 0.5, theme['border']),
    ]

    tbl.setStyle(TableStyle(cmds))
    return tbl


def _build_notes_block(sales_order, theme, styles, usable_width):
    """Build notes section if notes exist. Returns list of flowables."""
    elements = []
    if not (hasattr(sales_order, 'notes') and sales_order.notes):
        return elements

    # Notes container with left border accent
    note_text = Paragraph(sales_order.notes, styles['notes'])
    note_tbl = Table(
        [['', note_text]],
        colWidths=[3, usable_width - 3],
    )
    note_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, 0), theme['accent']),
        ('BACKGROUND', (1, 0), (1, 0), theme['accent_light']),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (1, 0), (1, 0), 8),
        ('RIGHTPADDING', (1, 0), (1, 0), 8),
    ]))

    elements.append(Paragraph(
        '<b>Notes</b>', ParagraphStyle(
            'NotesHeading', parent=styles['label'],
            fontSize=FONT_BODY, textColor=theme['text'],
        )
    ))
    elements.append(Spacer(1, 2))
    elements.append(note_tbl)
    return elements


def _build_terms_block(theme, styles):
    """Build terms & conditions section. Returns list of flowables."""
    elements = []

    elements.append(Spacer(1, SP_SECTION))

    # Thin divider
    elements.append(Spacer(1, 1))

    heading_style = ParagraphStyle(
        'TermsHeading', parent=styles['label'],
        fontSize=FONT_BODY_SM, textColor=theme['text_muted'],
        fontName='Helvetica-Bold',
    )
    elements.append(Paragraph('Terms & Conditions', heading_style))
    elements.append(Spacer(1, 2))

    terms = [
        f"1. This document is system-generated by {theme['terms_prefix']} and does not require a physical signature.",
        "2. All disputes are subject to the jurisdiction of UAE courts.",
        "3. Payment is due as per the agreed customer account terms.",
        "4. Goods once sold will not be taken back or exchanged.",
    ]
    for term in terms:
        elements.append(Paragraph(term, styles['terms']))
        elements.append(Spacer(1, 1))

    return elements


RAMDAN_LOGO_WIDTH = 1.0 * inch
RAMDAN_LOGO_HEIGHT = 0.6 * inch


def _page_footer_factory(theme):
    """
    Return an onPage callback that draws a branded footer and ramdan logo on every page.
    """
    def _draw_footer(canvas, doc):
        canvas.saveState()
        page_w, page_h = doc.pagesize

        # Accent line
        y_line = PAGE_MARGIN_BOT - 12
        canvas.setStrokeColor(theme['accent'])
        canvas.setLineWidth(0.75)
        canvas.line(PAGE_MARGIN_H, y_line, page_w - PAGE_MARGIN_H, y_line)

        # Footer text
        canvas.setFont('Helvetica', 6)
        canvas.setFillColor(theme['text_muted'])
        footer_text = (
            f"Page {doc.page}  ·  {theme['name']}  ·  "
            f"Generated {datetime.now().strftime('%d %b %Y %H:%M')}  ·  "
            f"Confidential"
        )
        canvas.drawCentredString(page_w / 2, y_line - 10, footer_text)
        canvas.restoreState()

    return _draw_footer


# ─────────────────────────────────────────────────────────────────────────────
# CORE PDF ENGINE — shared generator that both themes call
# ─────────────────────────────────────────────────────────────────────────────

def _generate_order_pdf(buffer, sales_order, theme_key):
    """
    Core engine: builds a complete sales order PDF using the specified theme.
    This eliminates all duplication between Junaid and Alabama generators.
    """
    theme = THEMES[theme_key]
    order_items = sales_order.items.select_related('item', 'alabama_item')

    # ── Document setup ──
    page_w, page_h = A4
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=PAGE_MARGIN_H,
        leftMargin=PAGE_MARGIN_H,
        topMargin=PAGE_MARGIN_TOP,
        bottomMargin=PAGE_MARGIN_BOT,
    )
    usable_width = page_w - 2 * PAGE_MARGIN_H
    styles = _build_styles(theme)
    elements = []

    # ── 1. Header (logo + title + accent line + date) ──
    elements.extend(_build_header(theme, styles, usable_width))

    # ── 2. Order Information ──
    elements.append(_build_section_bar('ORDER INFORMATION', theme, styles, usable_width))
    elements.append(Spacer(1, SP_INNER))

    order_info_rows = [
        ('Order Number', sales_order.order_number),
        ('Order Date', sales_order.order_date.strftime('%d %B %Y')),
        ('Location', getattr(sales_order, 'location', 'Not Specified')),
        ('Division', getattr(sales_order, 'division', '—')),
    ]
    elements.append(_build_info_table(order_info_rows, theme, styles, usable_width))
    elements.append(Spacer(1, SP_SECTION))

    # ── 3. Customer Information ──
    elements.append(_build_section_bar('CUSTOMER INFORMATION', theme, styles, usable_width))
    elements.append(Spacer(1, SP_INNER))

    customer_info_rows = [
        ('Customer Name', sales_order.customer_print_name),
        ('Customer Code', sales_order.customer.customer_code),
    ]
    if sales_order.salesman:
        customer_info_rows.append(('Salesman', sales_order.salesman.salesman_name))
        # Add an empty pair to balance the two-column layout
        if len(customer_info_rows) % 2 != 0:
            customer_info_rows.append(('', ''))

    elements.append(_build_info_table(customer_info_rows, theme, styles, usable_width))
    elements.append(Spacer(1, SP_SECTION))

    # ── 4. Line Items ──
    elements.append(_build_section_bar('ORDER ITEMS', theme, styles, usable_width))
    elements.append(Spacer(1, SP_INNER))

    items_table, subtotal = _build_items_table(order_items, theme, styles, usable_width)
    elements.append(items_table)
    elements.append(Spacer(1, SP_AFTER_TABLE))

    # ── 5. Summary ──
    summary_block = _build_summary_block(sales_order, subtotal, theme, styles, usable_width)
    elements.append(summary_block)
    elements.append(Spacer(1, SP_SECTION))

    # ── 6. Notes (if any) ──
    notes_elements = _build_notes_block(sales_order, theme, styles, usable_width)
    if notes_elements:
        elements.extend(notes_elements)
        elements.append(Spacer(1, SP_INNER))

    # ── 7. Terms & Conditions ──
    elements.extend(_build_terms_block(theme, styles))

    # ── Build with page footer ──
    footer_fn = _page_footer_factory(theme)
    doc.build(elements, onFirstPage=footer_fn, onLaterPages=footer_fn)


# ─────────────────────────────────────────────────────────────────────────────
# PUBLIC API — function signatures are UNCHANGED
# ─────────────────────────────────────────────────────────────────────────────

def generate_junaid(buffer, sales_order):
    """Generate Junaid-branded sales order PDF into the given buffer."""
    _generate_order_pdf(buffer, sales_order, theme_key='junaid')


def generate_alabama_pdf(buffer, sales_order):
    """Generate Alabama-branded sales order PDF into the given buffer."""
    _generate_order_pdf(buffer, sales_order, theme_key='alabama')


@login_required
def export_sales_order_to_pdf(request, order_id):
    """Export a sales order to a professionally formatted PDF."""
    sales_order = get_object_or_404(SalesOrder, id=order_id)

    # 1. Setup HTTP Response
    response = HttpResponse(content_type='application/pdf')
    filename = (
        f"Order_{sales_order.order_number}_"
        f"{sales_order.order_date.strftime('%Y%m%d')}.pdf"
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'

    # 2. Create Buffer
    buffer = BytesIO()

    # 3. Dispatch to correct theme
    if sales_order.division == 'ALABAMA':
        generate_alabama_pdf(buffer, sales_order)
    else:
        generate_junaid(buffer, sales_order)

    # 4. Finalize and Return
    pdf_value = buffer.getvalue()
    buffer.close()
    response.write(pdf_value)
    return response



import pandas as pd
from django.shortcuts import render, redirect
from django.contrib import messages
from .models import Customer
from django.views.decorators.csrf import csrf_exempt

@csrf_exempt
def upload_customer_credit_excel(request):
    if request.method == 'POST' and request.FILES.get('excel_file'):
        excel_file = request.FILES['excel_file']
        try:
            df = pd.read_excel(excel_file , sheet_name = 'CREDIT')

            updated = 0
            for _, row in df.iterrows():
                code = str(row.get('Customer Code')).strip()
                if not code:
                    continue

                try:
                    customer = Customer.objects.get(customer_code=code)

                    # Clean and convert values
                    def safe_float(val):
                        try: return float(str(val).replace(",", "").strip())
                        except: return 0.0

                    customer.credit_days = row.get('CREDIT DAYS')
                    customer.credit_limit = safe_float(row.get('CREDIT LIMIT'))
                    customer.total_outstanding_with_pdc = safe_float(row.get('BALANCE'))
                    customer.pdc_received = safe_float(row.get('PDC RECEIVED'))
                    customer.total_outstanding = safe_float(row.get('TOTAL BALANCE'))
                    customer.month_pending_1 = safe_float(row.get('Month1'))
                    customer.month_pending_2 = safe_float(row.get('Month2'))
                    customer.month_pending_3 = safe_float(row.get('Month3'))
                    customer.month_pending_4 = safe_float(row.get('Month4'))
                    customer.month_pending_5 = safe_float(row.get('Month5'))
                    customer.month_pending_6 = safe_float(row.get('Month6'))
                    customer.old_months_pending = safe_float(row.get('6 + MONTHS '))

                    customer.save()
                    updated += 1
                except Customer.DoesNotExist:
                    print(f"Customer with code {code} not found.")
                    continue

            messages.success(request, f"Successfully updated {updated} customers.")
        except Exception as e:
            messages.error(request, f"Error: {str(e)}")

        return redirect('upload_customer_credit_excel')

    return render(request, 'so/upload_credit_excel.html')


from django.db.models import Sum
from .models import Customer
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework.permissions import AllowAny

@api_view(['GET'])
@permission_classes([AllowAny])
def total_outstanding_sum(request):
    total = Customer.objects.aggregate(total_outstanding_sum=Sum('total_outstanding'))['total_outstanding_sum'] or 0.0
    return Response({'total_outstanding': round(total, 2)})


from django.http import JsonResponse
from django.db.models import Q
from so.models import Items, SAPQuotation, SAPQuotationItem


from django.http import JsonResponse

def get_last_location(request, customer_id):
    last_order = SalesOrder.objects.filter(customer_id=customer_id).order_by('-id').first()
    return JsonResponse({
        'location': last_order.location if last_order else ''
    })


from datetime import datetime
from datetime import timedelta
from decimal import Decimal

# =====================
# Quotation: Upload/List/Detail
# =====================
from django.db.models import Q
from django.http import Http404

# Map usernames -> the exact salesman_name values they are allowed to see.
# Use lowercase keys for usernames.
SALES_USER_MAP = {
    "muzain": ["B.MR.MUZAIN", "MUZAIN"],
    "dip": ["D.RETAIL CUST DIP", "DIP"],
    "abubaqar": ["B. MR.RAFIQ ABU- PROJ","A.MR.RAFIQ ABU-TRD", "A. RAFIQ ABU - RASHID", "ABU BAQAR"],
    "rashid": ["A.MR.RASHID", "A.MR.RASHID CONT"],
    "parthiban": ["B.MR.PARTHIBAN", "PARTHIBAN"],
    "siyab": ["A.MR.SIYAB", "A.MR.SIYAB CONT", "SIYAB", "R.ABUDHABI","ABUL"],
    "mr. nasheer": ["B.MR.NASHEER AHMAD", "NASHEER SIR"],
    "abul": ["ABUL","A. ABUL"],
    "deira 2 store": ["R.DEIRA 2"],
    "rafiq": ["A.MR.RAFIQ","A. RAFIQ SHABBIR - RASHID", "RAFIQ","ABU BAQAR","A. RAFIQ ABU - RASHID","RASHID"],
    "krishnan": ["I.KRISHNAN", "A.KRISHNAN"],  # combined both
    "alabama": ["D. ALABAMA", "ALABAMA"],     # both entries for Meraj
    "anish": ["ANISH DIP","ANISH", "B.ANISH DIP","A.ANISH - ABUBACKER","A. ANISH - ABUBACKER"],
    "musharaf": ["A.MUSHARAF", "MUSHARAF"],
    "ibrahim": ["A.IBRAHIM"],
    "adil": ["A.DIP ADIL", "ADIL"],
    "kadar": ["A.DIP KADAR", "KADAR"],
    "arwa": ["D.RETAIL CUST DIP", "A.DIP ADIL", "DIP", "A.DIP STORE","ARWA", "ANISH DIP","ANISH", "B.ANISH DIP","A.ANISH - ABUBACKER","A. ANISH - ABUBACKER"],

    
    "stephy": ["A.DIP STEFFY", "STEPHY"],
    "muzammil1": ["A.DIP MUZAMMIL" ,"A.DIP STEFFY","A.DIP KADAR", "MUZAMMIL"],
    "retail": ["R.NAH","R.ABUDHABI" ,"R.AJMAN","R.QUSAIS","R.STORES","E.DEIRA 1","R.DEIRA 2"],
    "retailabudhabi": ["R.ABUDHABI","ABUL","A. ABUL"],
    "retailajman": ["R.AJMAN"],
    "retailqusais": ["R.QUSAIS"],
    "retailstores": ["R.STORES"],
    "exportdeira1": ["E.DEIRA 1"],
    "retaildeira2": ["R.DEIRA 2"],
    "retailnah": ["R.NAH"],
    "alabamaadmin": ["KADER","MUSHARAF","AIJAZ","CASH"],
    "alabamaaijaz": ["AIJAZ"],
    "alabamasreejith": ["SREEJITH","A.SREEJITH", "A. SREEJITH"],
    "alabamaaziz": ["AZIZ"],
    "alabamamuzammil":["MUZAMMIL"],
    "alabamaashika":["ASHIKA"],
    "alabamaakhil": ["AKHIL"],
    "alabamakadhar": ["KADER", "A.KADER", "A. KADER"],
    "alabamakadar": ["KADER", "A.KADER", "A. KADER"],
    "alabamamusharaf": ["MUSHARAF", "A.MUSHARAF", "A. MUSHARAF"],
    "aflah":["AFLAH"]
    
}

def salesman_scope_q(user: "User") -> Q:
    """Return a Q filter limiting SAPQuotation by salesman_name for non-staff users."""
    # Optimized: check role without triggering extra query if already loaded
    try:
        if user.is_superuser or (hasattr(user, 'role') and user.role.role == "Admin"):
            return Q()  # no restriction
    except AttributeError:
        # Role not loaded, check via query (fallback)
        from so.models import Role
        try:
            role = Role.objects.get(user=user)
            if role.role == "Admin":
                return Q()
        except Role.DoesNotExist:
            pass

    uname = (user.username or "").strip().lower()
    names = SALES_USER_MAP.get(uname)
    if names:
        q = Q()  # cleaner: start empty
        for n in names:
            q |= Q(salesman_name__iexact=n)
        return q

    # Sensible fallback if no explicit mapping:
    # match username token inside salesman_name (case-insensitive)
    token = uname.replace(".", " ").strip()
    if token:
        return Q(salesman_name__icontains=token)
    # If nothing to match, return an always-false Q to avoid leaking data
    return Q(pk__in=[])

@login_required
def upload_quotations(request):
    messages_list = []
    if request.method == 'POST':
        excel_file = request.FILES.get('excel_file')
        if not excel_file:
            messages_list.append('Please upload an Excel file.')
        else:
            try:
                df = pd.read_excel(excel_file)

                # Ensure expected columns exist
                required_cols = [
                    'Document Internal ID', 'Document Number', 'Posting Date',
                    'Customer/Supplier No.', 'Customer/Supplier Name', 'Sales Employee Name',
                    'Manufacturer Name', 'BP Reference No.', 'Item No.', 'Item/Service Description',
                    'Quantity', 'Price', 'Row Total', 'Document Total', 'Status','Bill To'
                ]
                missing = [c for c in required_cols if c not in df.columns]
                if missing:
                    messages_list.append(f"Missing columns: {', '.join(missing)}")
                else:
                    # Normalize numeric/text columns
                    def as_str(x):
                        try:
                            # preserve as string (e.g., to keep leading zeros)
                            return str(x).strip()
                        except Exception:
                            return ''

                    def to_decimal(x):
                        if pd.isna(x):
                            return None
                        try:
                            return Decimal(str(x).replace(',', '').strip())
                        except Exception:
                            return None

                    # Convert posting date
                    def parse_date(val):
                        if pd.isna(val):
                            return None
                        if isinstance(val, datetime):
                            return val.date()
                        s = str(val).strip()
                        for fmt in ["%d.%m.%y", "%d.%m.%Y", "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y"]:
                            try:
                                return datetime.strptime(s, fmt).date()
                            except ValueError:
                                continue
                        return None

                    # Group by Document Number to create header + items
                    for doc_no, grp in df.groupby('Document Number'):
                        q_number = as_str(doc_no)
                        first = grp.iloc[0]

                        # Get existing quotation to check current status
                        existing_quotation = SAPQuotation.objects.filter(q_number=q_number).first()
                        current_status = existing_quotation.status if existing_quotation else None
                        
                        # Prepare defaults - preserve "Closed" status if manually set
                        defaults = {
                            'internal_number': as_str(first['Document Internal ID']),
                            'posting_date': parse_date(first['Posting Date']),
                            'customer_code': as_str(first['Customer/Supplier No.']),
                            'customer_name': as_str(first['Customer/Supplier Name']),
                            'salesman_name': as_str(first['Sales Employee Name']),
                            'brand': as_str(first['Manufacturer Name']),
                            'bp_reference_no': as_str(first['BP Reference No.']),
                            'document_total': to_decimal(first['Document Total']),
                            'bill_to': as_str(first['Bill To']),
                        }
                        
                        # Status handling: preserve "Closed" if manually set, otherwise update from API
                        api_status = as_str(first['Status'])
                        if current_status and current_status.upper() in ('CLOSED', 'C'):
                            # Don't change manually closed quotations back to Open
                            defaults['status'] = current_status
                        else:
                            # Update status from API (Open can become Closed, but Closed won't become Open)
                            defaults['status'] = api_status
                        
                        quotation, _ = SAPQuotation.objects.update_or_create(
                            q_number=q_number,
                            defaults=defaults
                        )

                        # Refresh items: remove old, add new
                        quotation.items.all().delete()
                        items_to_create = []
                        for _, row in grp.iterrows():
                            items_to_create.append(SAPQuotationItem(
                                quotation=quotation,
                                item_no=as_str(row['Item No.']),
                                description=as_str(row['Item/Service Description']),
                                quantity=to_decimal(row['Quantity']) or Decimal('0'),
                                price=to_decimal(row['Price']) or Decimal('0'),
                                row_total=to_decimal(row['Row Total'])
                            ))
                        if items_to_create:
                            SAPQuotationItem.objects.bulk_create(items_to_create)

                    return redirect('quotation_list')

            except Exception as e:
                messages_list.append(f"Error processing Excel file: {str(e)}")

    return render(request, 'quotes/upload_quotations.html', {
        'messages': messages_list
    })


# =====================
# Quotation: List
# =====================
def _sap_quotation_firm_filter_q(firm_filter_list):
    """
    OR across selected firm strings: header brand, line description, or line item_no
    whose Items master row matches item_firm (substring).
    """
    if not firm_filter_list:
        return None
    q_firm = Q()
    for f in firm_filter_list:
        q_firm |= Q(brand__icontains=f) | Q(items__description__icontains=f)
        q_firm |= Q(
            items__item_no__in=Items.objects.filter(item_firm__icontains=f).values('item_code')
        )
    return q_firm


def _sap_quotation_list_apply_request_filters(base_qs, request, *, apply_posting_date_range=False):
    """
    Apply quotation list GET filters (salesman multiselect, total band, remarks, q, status).
    If apply_posting_date_range is False, start/end list dates are not applied so the calendar
    month matches the selected grid month (same idea as home calendar using store filter only).
    """
    from datetime import datetime as _dt

    qs = base_qs

    salesmen_filter = request.GET.getlist('salesman')
    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            qs = qs.filter(salesman_name__in=clean_salesmen)

    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    status = request.GET.get('status', '').strip()
    total_range = request.GET.get('total', '').strip()
    remarks_filter = request.GET.get('remarks', '').strip()
    q = request.GET.get('q', '').strip()
    firm_filter_list = [f.strip() for f in request.GET.getlist('firm') if f.strip()]

    if firm_filter_list:
        q_firm = _sap_quotation_firm_filter_q(firm_filter_list)
        if q_firm is not None:
            qs = qs.filter(q_firm).distinct()

    customer_filter = request.GET.get('customer', '').strip()
    if customer_filter:
        qs = qs.filter(
            Q(customer_name__icontains=customer_filter)
            | Q(customer_code__icontains=customer_filter)
        )

    if total_range:
        if total_range == "0-5000":
            qs = qs.filter(document_total__gte=0, document_total__lte=5000)
        elif total_range == "5001-10000":
            qs = qs.filter(document_total__gte=5001, document_total__lte=10000)
        elif total_range == "10001-25000":
            qs = qs.filter(document_total__gte=10001, document_total__lte=25000)
        elif total_range == "25001-50000":
            qs = qs.filter(document_total__gte=25001, document_total__lte=50000)
        elif total_range == "50001-100000":
            qs = qs.filter(document_total__gte=50001, document_total__lte=100000)
        elif total_range == "100000+":
            qs = qs.filter(document_total__gt=100000)

    if remarks_filter == "YES":
        qs = qs.filter(remarks__isnull=False).exclude(remarks__exact="")
    elif remarks_filter == "NO":
        qs = qs.filter(Q(remarks__isnull=True) | Q(remarks__exact=""))

    if q:
        if q.isdigit():
            qs = qs.filter(q_number__istartswith=q)
        elif len(q) < 3:
            qs = qs.filter(
                Q(customer_name__istartswith=q) |
                Q(salesman_name__istartswith=q)
            )
        else:
            qs = qs.filter(
                Q(q_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(salesman_name__icontains=q)
            )

    if status:
        status_normalized = status.upper()
        if status_normalized in ['O', 'OPEN']:
            qs = qs.filter(status__in=['O', 'OPEN', 'Open', 'open'])
        elif status_normalized in ['C', 'CLOSED']:
            qs = qs.filter(status__in=['C', 'CLOSED', 'Closed', 'closed'])
        else:
            qs = qs.filter(status__iexact=status)

    if apply_posting_date_range:
        def _parse_date(s):
            if not s:
                return None
            try:
                if len(s) == 7:
                    return _dt.strptime(s + '-01', '%Y-%m-%d').date()
                return _dt.strptime(s, '%Y-%m-%d').date()
            except ValueError:
                return None

        start_date = _parse_date(start)
        end_date = _parse_date(end)
        if start_date:
            qs = qs.filter(posting_date__gte=start_date)
        if end_date:
            qs = qs.filter(posting_date__lte=end_date)

        # Optional month filter driven by the calendar's year/month chips
        # (only when the page explicitly asks for it via by_month=1).
        if request.GET.get('by_month') == '1':
            try:
                m_year = int(request.GET.get('qcal_year', '').strip())
            except (ValueError, TypeError):
                m_year = None
            m_months = []
            for raw in request.GET.getlist('qcal_month'):
                try:
                    m = int(str(raw).strip())
                    if 1 <= m <= 12:
                        m_months.append(m)
                except (ValueError, TypeError):
                    continue
            if m_year and m_months:
                qs = qs.filter(posting_date__year=m_year, posting_date__month__in=m_months)

    return qs


@login_required
def quotation_list(request):
    import calendar
    from django.template.loader import render_to_string
    from decimal import Decimal

    quotation_scope_qs = SAPQuotation.objects.all().filter(salesman_scope_q(request.user))
    quotation_calendar_qs = _sap_quotation_list_apply_request_filters(
        quotation_scope_qs, request, apply_posting_date_range=False
    )

    # --- Quotation calendar: same list filters as the table (except list start/end dates) ---
    today = date.today()
    current_year = today.year
    current_month = today.month
    qcal_year_raw = request.GET.get('qcal_year', '').strip()
    calendar_year_min = 2024
    calendar_year_max = current_year + 1
    calendar_years = list(range(calendar_year_min, calendar_year_max + 1))
    try:
        qcal_year = int(qcal_year_raw) if qcal_year_raw else current_year
    except (ValueError, TypeError):
        qcal_year = current_year
    if qcal_year not in calendar_years:
        qcal_year = current_year

    qcal_months = []
    for raw in request.GET.getlist('qcal_month'):
        try:
            m = int(str(raw).strip())
            if 1 <= m <= 12:
                qcal_months.append(m)
        except (ValueError, TypeError):
            continue
    qcal_months = sorted(set(qcal_months))
    if not qcal_months:
        qcal_months = [current_month]
    qcal_month = qcal_months[0]

    month_names_short = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    calendar_months = [(i, month_names_short[i - 1]) for i in range(1, 13)]
    calendar_display = date(qcal_year, qcal_months[0], 1)
    if len(qcal_months) == 1:
        calendar_period_label = calendar_display.strftime('%B %Y')
    else:
        calendar_period_label = ', '.join(calendar.month_name[m] for m in qcal_months) + ' ' + str(qcal_year)

    quotation_month_days = []

    # Load quotations with items
    calendar_quotes = quotation_calendar_qs.prefetch_related('items')

    # Get all item codes
    all_item_codes = set()

    for q in calendar_quotes:
        for item in q.items.all():
            if item.item_no:
                all_item_codes.add(
                    str(item.item_no).strip()
                )

    # Build cost lookup
    cost_map = dict(
        Items.objects.filter(
            item_code__in=all_item_codes
        ).values_list(
            'item_code',
            'item_cost'
        )
    )

    # GP lookup
    gp_lookup = {}

    for q in calendar_quotes:

        estimated_cost = 0

        for item in q.items.all():

            code = str(item.item_no).strip() if item.item_no else ''

            cost = float(
                cost_map.get(code, 0) or 0
            )

            qty = float(item.quantity or 0)

            estimated_cost += (cost * qty)

        gp_lookup[q.id] = (
            float(q.document_total or 0)
            - estimated_cost
        )

    for grid_month in qcal_months:

        _, last_day_in_month = calendar.monthrange(
            qcal_year,
            grid_month
        )

        is_calendar_current_month = (
            qcal_year == current_year
            and grid_month == current_month
        )

        last_calendar_day = (
            min(today.day, last_day_in_month)
            if is_calendar_current_month
            else last_day_in_month
        )

        for day_num in range(
            1,
            last_calendar_day + 1
        ):

            day_date = date(
                qcal_year,
                grid_month,
                day_num
            )

            day_qs = calendar_quotes.filter(
                posting_date=day_date
            )

            agg = day_qs.aggregate(
                total=Coalesce(
                    Sum('document_total'),
                    Value(
                        0,
                        output_field=DecimalField()
                    )
                ),
                cnt=Count('id')
            )

            total_gp = 0

            for q in day_qs:
                total_gp += gp_lookup.get(
                    q.id,
                    0
                )

            quotation_month_days.append({
                'date': day_date,
                'formatted_date': f"{month_names_short[grid_month-1]} {day_num}",
                'total_value': agg['total'] or Decimal('0'),
                'quotation_count': agg['cnt'] or 0,
                'gp': total_gp,
                'has_quotations': (agg['cnt'] or 0) > 0,
            })


    quotation_month_total_value = sum(
        d['total_value']
        for d in quotation_month_days
    )

    quotation_month_quotation_count = sum(
        d['quotation_count']
        for d in quotation_month_days
    )

    quotation_month_total_gp = sum(
        d['gp']
        for d in quotation_month_days
    )

    quotation_month_gp_pct = (
        round(float(quotation_month_total_gp) / float(quotation_month_total_value) * 100, 1)
        if quotation_month_total_value else 0
    )

    if request.GET.get('ajax') == 'quotation_calendar' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        calendar_html = render_to_string(
            'quotes/_quotation_calendar_body.html',
            {
                'month_days': quotation_month_days,
                'today': today,
                'qcal_months': qcal_months,
                'quotation_month_total_value': quotation_month_total_value,
                'quotation_month_quotation_count': quotation_month_quotation_count,
                'quotation_month_total_gp': quotation_month_total_gp,
                'quotation_month_gp_pct': quotation_month_gp_pct,
            },
            request=request,
        )
        return HttpResponse(calendar_html, content_type='text/html')

    qs_for_years = quotation_calendar_qs
    qs = _sap_quotation_list_apply_request_filters(
        quotation_scope_qs, request, apply_posting_date_range=True
    )

    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    status = request.GET.get('status', '').strip()
    total_range = request.GET.get('total', '').strip()
    remarks_filter = request.GET.get('remarks', '').strip()

    # ---------------------------------------------------------
    # 6. CALCULATIONS
    # ---------------------------------------------------------
    
    # A. Calculate Grand Total from 'qs' (Respects Date + All Filters)
    grand_total_agg = qs.aggregate(
        total=Coalesce(Sum('document_total'), Value(0, output_field=DecimalField()))
    )
    total_value = grand_total_agg['total']

    # B. Calculate Years from 'qs_for_years' (Respects Salesman/Status, IGNORES Date)
    yearly_agg = qs_for_years.aggregate(
        total_2025=Coalesce(Sum('document_total', filter=Q(posting_date__year=2025)), Value(0, output_field=DecimalField())),
        total_2026=Coalesce(Sum('document_total', filter=Q(posting_date__year=2026)), Value(0, output_field=DecimalField())),
    )
    total_2025 = yearly_agg['total_2025']
    total_2026 = yearly_agg['total_2026']



    qs = qs.order_by('-posting_date', '-created_at')

    # Pagination
    try:
        page_size = int(request.GET.get('page_size', 100))
    except ValueError:
        page_size = 20
    page_size = max(5, min(page_size, 100))
    paginator = Paginator(qs, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # Distinct salesmen list (restricted to the same scope)
    salesmen = (
        SAPQuotation.objects.filter(salesman_scope_q(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )

    # Header brand is often empty; line item_no → Items.item_firm lists real firms.
    firm_chunks = []
    firm_chunks.extend(
        quotation_scope_qs.exclude(brand__isnull=True)
        .exclude(brand='')
        .values_list('brand', flat=True)
    )
    line_qs = SAPQuotationItem.objects.filter(quotation__in=quotation_scope_qs)
    item_codes = (
        line_qs.exclude(item_no__isnull=True)
        .exclude(item_no='')
        .values_list('item_no', flat=True)
        .distinct()
    )
    firm_chunks.extend(
        Items.objects.filter(item_code__in=item_codes)
        .exclude(item_firm__isnull=True)
        .exclude(item_firm='')
        .values_list('item_firm', flat=True)
        .distinct()
    )
    firm_choices = sorted(
        {str(x).strip() for x in firm_chunks if x and str(x).strip()},
        key=str.lower,
    )

    try:
        customer_choices = sorted(
            {
                (n or '').strip()
                for n in quotation_scope_qs.order_by()
                .values_list('customer_name', flat=True).distinct()
                if n and n.strip()
            },
            key=str.lower,
        )
    except Exception:
        customer_choices = []

    return render(request, 'quotes/quotation_list.html', {
        'customer_choices': customer_choices,
        'page_obj': page_obj,
        'total_count': paginator.count,
        'total_2025': total_2025,      # ✅ send to template
        'total_2026': total_2026,      # ✅ send to template
        'salesmen': salesmen,
        'total_value': total_value,      # ✅ send to template
        'qcal_year': qcal_year,
        'qcal_month': qcal_month,
        'qcal_months': qcal_months,
        'calendar_years': calendar_years,
        'calendar_months': calendar_months,
        'calendar_display': calendar_display,
        'calendar_period_label': calendar_period_label,
        'quotation_month_days': quotation_month_days,
        'quotation_month_total_value': quotation_month_total_value,
        'quotation_month_quotation_count': quotation_month_quotation_count,
        'quotation_month_total_gp': quotation_month_total_gp,
        'quotation_month_gp_pct': quotation_month_gp_pct,
        'today': today,
        'firm_choices': firm_choices,
        'filters': {
            'q': q,
            'salesmen_filter': salesmen_filter,  # ✅ for multi-select
            'status': status,  # ✅ added back
            'start': start,
            'end': end,
            'page_size': page_size,
            'total': total_range,      # ✅ for keeping dropdown selected
            'remarks': remarks_filter, # ✅ for keeping dropdown selected
            'firm_selected': request.GET.getlist('firm'),
            'customer_selected': request.GET.get('customer', '').strip(),
        }
    })


@login_required
def brandwise_quotation_analysis(request):
    import calendar
    from collections import defaultdict
    from decimal import Decimal

    today = date.today()
    current_year = today.year
    current_month = today.month

    year_raw = request.GET.get('year', '').strip()
    try:
        selected_year = int(year_raw) if year_raw else current_year
    except (ValueError, TypeError):
        selected_year = current_year

    calendar_years = list(range(2024, current_year + 2))
    if selected_year not in calendar_years:
        selected_year = current_year

    selected_months = []
    for raw in request.GET.getlist('month'):
        try:
            month_num = int(str(raw).strip())
            if 1 <= month_num <= 12:
                selected_months.append(month_num)
        except (ValueError, TypeError):
            continue
    selected_months = sorted(set(selected_months))
    if not selected_months:
        selected_months = [current_month]

    selected_brands = [b.strip() for b in request.GET.getlist('brand') if b.strip()]
    selected_salesmen = [s.strip() for s in request.GET.getlist('salesman') if s.strip()]
    selected_dates = []
    selected_date_values = request.GET.getlist('selected_date')
    if len(selected_date_values) == 1 and ',' in selected_date_values[0]:
        selected_date_values = selected_date_values[0].split(',')
    for raw in selected_date_values:
        raw = str(raw).strip()
        if not raw:
            continue
        try:
            parsed_date = datetime.strptime(raw, '%Y-%m-%d').date()
            if parsed_date.year == selected_year and parsed_date.month in selected_months:
                selected_dates.append(parsed_date)
        except (ValueError, TypeError):
            continue
    selected_dates = sorted(set(selected_dates))
    selected_date_set = set(selected_dates)
    selected_date = selected_dates[0] if len(selected_dates) == 1 else None
    selected_date_raw = ','.join(d.isoformat() for d in selected_dates)

    scope_qs = SAPQuotation.objects.filter(salesman_scope_q(request.user))
    qs = scope_qs.filter(posting_date__year=selected_year, posting_date__month__in=selected_months)
    if selected_salesmen:
        qs = qs.filter(salesman_name__in=selected_salesmen)
    if selected_brands:
        q_brand = _sap_quotation_firm_filter_q(selected_brands)
        if q_brand is not None:
            qs = qs.filter(q_brand).distinct()

    calendar_quotes = qs.prefetch_related('items')
    all_item_codes = {
        str(item.item_no).strip()
        for quote in calendar_quotes
        for item in quote.items.all()
        if item.item_no and str(item.item_no).strip()
    }
    item_lookup = {
        row['item_code']: row
        for row in Items.objects.filter(item_code__in=all_item_codes).values('item_code', 'item_cost', 'item_firm')
    }

    selected_brand_set = {b.lower() for b in selected_brands}
    daily = defaultdict(lambda: {'total_value': Decimal('0'), 'quotation_count': 0, 'gp': Decimal('0')})
    for quote in calendar_quotes:
        if not quote.posting_date:
            continue
        quote_line_value = Decimal('0')
        quote_line_gp = Decimal('0')

        for item in quote.items.all():
            code = str(item.item_no).strip() if item.item_no else ''
            item_master = item_lookup.get(code) or {}
            item_brand = str(item_master.get('item_firm') or quote.brand or '').strip()
            if selected_brand_set and item_brand.lower() not in selected_brand_set:
                continue

            qty = Decimal(str(item.quantity or 0))
            row_total = item.row_total if item.row_total is not None else (qty * Decimal(str(item.price or 0)))
            item_cost = Decimal(str(item_master.get('item_cost') or 0))
            quote_line_value += row_total
            quote_line_gp += row_total - (item_cost * qty)

        if quote_line_value:
            daily[quote.posting_date]['total_value'] += quote_line_value
            daily[quote.posting_date]['quotation_count'] += 1
            daily[quote.posting_date]['gp'] += quote_line_gp

    month_names_short = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

    month_days = []
    weekly_totals = []

    for selected_month in selected_months:
        _, last_day = calendar.monthrange(selected_year, selected_month)
        last_calendar_day = (
            min(today.day, last_day)
            if selected_year == current_year and selected_month == current_month
            else last_day
        )
        week_acc = None

        for _ in range(date(selected_year, selected_month, 1).weekday()):
            month_days.append({
                'is_empty_cell': True,
            })

        for day_num in range(1, last_calendar_day + 1):
            day_date = date(selected_year, selected_month, day_num)
            day_stats = daily[day_date]
            if day_date.weekday() == 0 or week_acc is None:
                week_acc = {
                    'label': f"Week of {day_date.strftime('%d %b')}",
                    'total_value': Decimal('0'),
                    'quotation_count': 0,
                    'gp': Decimal('0'),
                }
                weekly_totals.append(week_acc)
            if day_date.weekday() <= 5:
                week_acc['total_value'] += day_stats['total_value']
                week_acc['quotation_count'] += day_stats['quotation_count']
                week_acc['gp'] += day_stats['gp']

            month_days.append({
                'date': day_date,
                'iso_date': day_date.isoformat(),
                'formatted_date': f"{month_names_short[selected_month - 1]} {day_num}",
                'weekday': day_date.strftime('%a'),
                'total_value': day_stats['total_value'],
                'quotation_count': day_stats['quotation_count'],
                'gp': day_stats['gp'],
                'has_quotations': day_stats['quotation_count'] > 0,
                'is_selected': day_date in selected_date_set,
            })

        trailing_empty_cells = (7 - (len(month_days) % 7)) % 7
        for _ in range(trailing_empty_cells):
            month_days.append({
                'is_empty_cell': True,
            })

    calendar_day_rows = [d for d in month_days if not d.get('is_empty_cell')]
    month_total_value = sum((d['total_value'] for d in calendar_day_rows), Decimal('0'))
    month_quotation_count = sum(d['quotation_count'] for d in calendar_day_rows)
    month_total_gp = sum((d['gp'] for d in calendar_day_rows), Decimal('0'))

    if selected_dates:
        month_total_value = sum((daily[d]['total_value'] for d in selected_dates), Decimal('0'))
        month_quotation_count = sum(daily[d]['quotation_count'] for d in selected_dates)
        month_total_gp = sum((daily[d]['gp'] for d in selected_dates), Decimal('0'))

    item_quote_qs = calendar_quotes
    if selected_dates:
        item_quote_qs = [quote for quote in calendar_quotes if quote.posting_date in selected_date_set]

    item_rows_map = {}
    for quote in item_quote_qs:
        for item in quote.items.all():
            code = str(item.item_no).strip() if item.item_no else ''
            item_master = item_lookup.get(code) or {}
            item_brand = str(item_master.get('item_firm') or quote.brand or '').strip()
            if selected_brand_set and item_brand.lower() not in selected_brand_set:
                continue

            qty = Decimal(str(item.quantity or 0))
            row_total = item.row_total if item.row_total is not None else (qty * Decimal(str(item.price or 0)))
            item_cost = Decimal(str(item_master.get('item_cost') or 0))
            item_gp = row_total - (item_cost * qty)
            key = (code, item.description or '', item_brand)
            if key not in item_rows_map:
                item_rows_map[key] = {
                    'item_no': code,
                    'description': item.description or '',
                    'brand': item_brand,
                    'quantity': Decimal('0'),
                    'quoted_value': Decimal('0'),
                    'gp': Decimal('0'),
                    'quotation_numbers': set(),
                }
            row = item_rows_map[key]
            row['quantity'] += qty
            row['quoted_value'] += row_total
            row['gp'] += item_gp
            row['quotation_numbers'].add(quote.q_number)

    item_rows = sorted(
        item_rows_map.values(),
        key=lambda row: (row['brand'].lower(), -row['quoted_value'], row['item_no'])
    )
    for row in item_rows:
        row['quotation_count'] = len(row['quotation_numbers'])

    salesmen = (
        SAPQuotation.objects.filter(salesman_scope_q(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )

    brand_chunks = []
    brand_chunks.extend(
        scope_qs.exclude(brand__isnull=True).exclude(brand='').values_list('brand', flat=True)
    )
    item_codes = (
        SAPQuotationItem.objects.filter(quotation__in=scope_qs)
        .exclude(item_no__isnull=True)
        .exclude(item_no='')
        .values_list('item_no', flat=True)
        .distinct()
    )
    brand_chunks.extend(
        Items.objects.filter(item_code__in=item_codes)
        .exclude(item_firm__isnull=True)
        .exclude(item_firm='')
        .values_list('item_firm', flat=True)
        .distinct()
    )
    brand_choices = sorted(
        {str(x).strip() for x in brand_chunks if x and str(x).strip()},
        key=str.lower,
    )
    calendar_period_label = (
        date(selected_year, selected_months[0], 1).strftime('%B %Y')
        if len(selected_months) == 1
        else ', '.join(calendar.month_name[m] for m in selected_months) + f' {selected_year}'
    )

    context = {
        'month_days': month_days,
        'weekly_totals': weekly_totals,
        'item_rows': item_rows,
        'month_total_value': month_total_value,
        'month_quotation_count': month_quotation_count,
        'month_total_gp': month_total_gp,
        'today': today,
        'selected_year': selected_year,
        'selected_months': selected_months,
        'selected_date': selected_date,
        'selected_dates': selected_dates,
        'selected_date_raw': selected_date_raw,
        'calendar_years': calendar_years,
        'calendar_months': [(i, month_names_short[i - 1]) for i in range(1, 13)],
        'calendar_period_label': calendar_period_label,
        'brand_choices': brand_choices,
        'salesmen': salesmen,
        'filters': {
            'brand_selected': selected_brands,
            'salesmen_selected': selected_salesmen,
        },
    }

    if request.GET.get('ajax') == '1' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({
            'analysis_html': render_to_string(
                'salesorders/_brandwise_quotation_analysis_calendar.html',
                context,
                request=request,
            ),
            'table_html': render_to_string(
                'salesorders/_brandwise_quotation_analysis_table.html',
                context,
                request=request,
            ),
            'calendar_period_label': calendar_period_label,
            'selected_dates': [d.isoformat() for d in selected_dates],
        })

    return render(request, 'salesorders/brandwise_quotation_analysis.html', context)

from django.db.models import Sum, Value, Q, DecimalField
from django.db.models.functions import Coalesce
from datetime import datetime
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_RIGHT

@login_required
def export_quotation_list_pdf(request):
    """
    Exports the filtered list of quotations to a PDF report.
    Respects: q, salesman, start/end date, status, total range, remarks.
    """
    # 1. APPLY FILTERS (Exact copy from quotation_list)
    qs = SAPQuotation.objects.all().filter(salesman_scope_q(request.user))
    
    q = request.GET.get('q', '').strip()
    salesman = request.GET.get('salesman', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    status = request.GET.get('status', '').strip()
    total_range = request.GET.get('total', '').strip()
    remarks_filter = request.GET.get('remarks', '').strip()
    firm_filter_list = [f.strip() for f in request.GET.getlist('firm') if f.strip()]
    if firm_filter_list:
        q_firm = _sap_quotation_firm_filter_q(firm_filter_list)
        if q_firm is not None:
            qs = qs.filter(q_firm).distinct()

    customer_filter = request.GET.get('customer', '').strip()
    if customer_filter:
        qs = qs.filter(Q(customer_name__icontains=customer_filter) | Q(customer_code__icontains=customer_filter))

    # Apply Total Range Filter
    if total_range:
        if total_range == "0-5000": qs = qs.filter(document_total__gte=0, document_total__lte=5000)
        elif total_range == "5001-10000": qs = qs.filter(document_total__gte=5001, document_total__lte=10000)
        elif total_range == "10001-25000": qs = qs.filter(document_total__gte=10001, document_total__lte=25000)
        elif total_range == "25001-50000": qs = qs.filter(document_total__gte=25001, document_total__lte=50000)
        elif total_range == "50001-100000": qs = qs.filter(document_total__gte=50001, document_total__lte=100000)
        elif total_range == "100000+": qs = qs.filter(document_total__gt=100000)

    # Apply Remarks Filter
    if remarks_filter == "YES":
        qs = qs.filter(remarks__isnull=False).exclude(remarks__exact="")
    elif remarks_filter == "NO":
        qs = qs.filter(Q(remarks__isnull=True) | Q(remarks__exact=""))

    # Apply Search (q)
    if q:
        if q.isdigit():
            qs = qs.filter(q_number__istartswith=q)
        elif len(q) < 3:
            qs = qs.filter(Q(customer_name__istartswith=q) | Q(salesman_name__istartswith=q))
        else:
            qs = qs.filter(Q(q_number__icontains=q) | Q(customer_name__icontains=q) | Q(salesman_name__icontains=q))

    if salesman:
        qs = qs.filter(salesman_name__iexact=salesman)
    if status:
        # Normalize status values for filtering
        status_normalized = status.upper()
        if status_normalized in ['O', 'OPEN']:
            qs = qs.filter(status__in=['O', 'OPEN', 'Open', 'open'])
        elif status_normalized in ['C', 'CLOSED']:
            qs = qs.filter(status__in=['C', 'CLOSED', 'Closed', 'closed'])
        else:
            qs = qs.filter(status__iexact=status)

    # Apply Dates
    def parse_date(s):
        if not s: return None
        try:
            if len(s) == 7: return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError: return None

    start_date = parse_date(start)
    end_date = parse_date(end)
    if start_date: qs = qs.filter(posting_date__gte=start_date)
    if end_date: qs = qs.filter(posting_date__lte=end_date)

    # Ordering
    qs = qs.order_by('-posting_date', '-created_at')

    # Calculate Total Value of Report
    total_value = qs.aggregate(
        total=Coalesce(Sum('document_total'), Value(0, output_field=DecimalField()))
    )['total']

    # --- 2. GENERATE PDF ---
    response = HttpResponse(content_type='application/pdf')
    filename = f"Quotation_Report_{datetime.now().strftime('%Y%m%d')}.pdf"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'

    # Landscape A4 because lists are wide
    doc = SimpleDocTemplate(response, pagesize=landscape(A4), rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=30)
    elements = []
    styles = getSampleStyleSheet()

    # Title
    title_text = "Quotation Sales Report"
    if start and end:
        title_text += f" ({start} to {end})"
    elements.append(Paragraph(title_text, styles['Title']))
    elements.append(Spacer(1, 20))

    # Table Header
    headers = ['Date', 'Quote #', 'Customer Name', 'Salesman', 'Status', 'Total (AED)']
    data = [headers]

    # Table Rows
    for item in qs:
        doc_total = item.document_total if item.document_total else 0
        date_str = item.posting_date.strftime('%Y-%m-%d') if item.posting_date else "-"
        
        row = [
            date_str,
            item.q_number,
            Paragraph(item.customer_name[:35] + '...' if len(item.customer_name or '') > 35 else (item.customer_name or ''), styles['Normal']),
            Paragraph(item.salesman_name or '-', styles['Normal']),
            item.status or '-',
            f"{doc_total:,.2f}"
        ]
        data.append(row)

    # Grand Total Row
    data.append(['', '', '', '', 'GRAND TOTAL:', f"{total_value:,.2f}"])

    # Table Styling
    # Calculate column widths (Landscape A4 width approx 840 points)
    col_widths = [70, 70, 280, 150, 80, 80]
    
    table = Table(data, colWidths=col_widths, repeatRows=1)
    
    style = TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2C5530')), # Header Color
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 10),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
        
        # Data Rows
        ('GRID', (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (-1, 1), (-1, -1), 'RIGHT'), # Right align totals
        
        # Grand Total Row styling
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.lightgrey),
        ('TEXTCOLOR', (0, -1), (-1, -1), colors.black),
    ])
    
    table.setStyle(style)
    elements.append(table)

    # Footer/Summary
    elements.append(Spacer(1, 20))
    elements.append(Paragraph(f"Total Records: {qs.count()}", styles['Normal']))

    doc.build(elements)
    return response

# =====================
# Quotation: Detail
# =====================
import requests
from django.core.cache import cache  # For caching API response
from decimal import Decimal
from django.shortcuts import render, get_object_or_404
from django.db.models import Q
# Import your models here

def get_stock_costs():
    """
    Fetches stock data from API and returns a dictionary: 
    {'item_code': cost_price_float}
    Cached for 1 hour to improve performance.
    """
    # Try to get data from cache first
    stock_data = cache.get('junaid_stock_data')
    
    if stock_data is None:
        try:
            url = "https://stock.junaidworld.com/api/stock"
            response = requests.get(url, timeout=5)
            response.raise_for_status()
            data = response.json()
            
            # Convert list to a dictionary for fast lookup: {'100003': 12.50}
            stock_data = {}
            for item in data:
                try:
                    # Key is item_code, Value is cost_price (converted to float)
                    code = str(item.get('item_code', '')).strip()
                    cost = float(item.get('cost_price', 0.0))
                    stock_data[code] = cost
                except (ValueError, TypeError):
                    continue
            
            # Save to cache for 60 minutes (3600 seconds)
            cache.set('junaid_stock_data', stock_data, 3600)
            
        except requests.RequestException:
            # If API fails, return empty dict so the page doesn't crash
            return {}
            
    return stock_data

@login_required
def quotation_detail(request, q_number):
    quotation = get_object_or_404(SAPQuotation, q_number=q_number)

    # Enforce scope for non-staff users - optimized: check quotation directly instead of extra query
    if not (request.user.is_superuser or request.user.is_staff):
        # Check if quotation matches user's salesman scope
        scope_q = salesman_scope_q(request.user)
        # Apply scope filter directly to the quotation object
        if not SAPQuotation.objects.filter(pk=quotation.pk).filter(scope_q).exists():
            raise Http404("Quotation not found")

    # Get items - optimized query (convert to list to avoid multiple DB hits)
    items = list(quotation.items.all().order_by('id'))

    # --- Batch load live stock from Items model (Stock, DIP) ---
    item_codes = [str(it.item_no).strip() for it in items if it.item_no]
    stock_lookup = {}
    if item_codes:
        for item in Items.objects.filter(item_code__in=item_codes).only(
            'item_code', 'total_available_stock', 'dip_warehouse_stock'
        ):
            stock_lookup[item.item_code] = {
                'total_available_stock': item.total_available_stock or 0,
                'dip_warehouse_stock': item.dip_warehouse_stock or 0,
            }
    for it in items:
        item_code = str(it.item_no).strip() if it.item_no else ''
        stock_data = stock_lookup.get(item_code, {})
        it.total_available_stock = stock_data.get('total_available_stock', 0)
        it.dip_warehouse_stock = stock_data.get('dip_warehouse_stock', 0)

    # --- Cost Price per item + Total Est. Cost (from Items model) - Admin only ---
    total_estimated_cost = 0.0
    is_admin = hasattr(request.user, 'role') and request.user.role.role == 'Admin'
    
    if is_admin:
        item_codes = [str(item.item_no).strip() for item in items if item.item_no]
        if item_codes:
            cost_map = dict(
                Items.objects.filter(item_code__in=item_codes)
                .values_list('item_code', 'item_cost')
            )
            for item in items:
                item_code = str(item.item_no).strip() if item.item_no else ''
                unit_cost = cost_map.get(item_code, 0.0)
                qty = float(item.quantity)
                total_estimated_cost += unit_cost * qty
                item.unit_cost = unit_cost
        else:
            for item in items:
                item.unit_cost = 0.0
    else:
        for item in items:
            item.unit_cost = None

    doc_total = float(quotation.document_total or 0)
    total_profit = doc_total - total_estimated_cost
    margin_percent = (total_profit / doc_total * 100) if doc_total and doc_total != 0 else 0.0
    from_old_pi = request.GET.get('from') == 'old_pi'
    from_combined = request.GET.get('from') == 'combined'

    from django.utils.http import url_has_allowed_host_and_scheme
    back_url = request.GET.get('back', '')
    if not url_has_allowed_host_and_scheme(back_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        back_url = ''

    # If any item has cost 0.0, don't show Est. Cost / Margin / % — show warning instead
    has_zero_cost_items = is_admin and any(
        (getattr(it, 'unit_cost') or 0) == 0 for it in items
    )

    followups = list(quotation.followups.select_related('created_by'))
    for _fu in followups:
        _fu.can_delete = _fu.can_be_deleted_by(request.user)

    context = {
        'quotation': quotation,
        'items': items,
        'total_cost': total_estimated_cost,
        'total_profit': total_profit,
        'margin_percent': margin_percent,
        'from_old_pi': from_old_pi,
        'from_combined': from_combined,
        'back_url': back_url,
        'is_admin': is_admin,
        'has_zero_cost_items': has_zero_cost_items,
        'followups': followups,
        'followup_outcomes': SAPQuotationFollowUp.OUTCOME_CHOICES,
    }

    return render(request, 'quotes/quotation_detail.html', context)


@login_required
def export_sap_quotation_excel(request, q_number):
    """Admin-only Excel export of a SAP quotation with all header + line fields (incl. cost/margin)."""
    if not (hasattr(request.user, 'role') and request.user.role.role == 'Admin'):
        return HttpResponseForbidden("Admin access required")

    quotation = get_object_or_404(SAPQuotation, q_number=q_number)
    items = list(quotation.items.all().order_by('id'))

    codes = [str(i.item_no).strip() for i in items if i.item_no]
    item_map = {}
    if codes:
        for it in Items.objects.filter(item_code__in=codes).only(
            'item_code', 'item_cost', 'total_available_stock', 'dip_warehouse_stock'
        ):
            item_map[it.item_code] = it

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Quotation"
    bold = Font(bold=True)

    cols = ["#", "Item No", "Description", "Quantity", "Unit Price", "Row Total",
            "Unit Cost", "Total Cost", "Profit", "Margin %", "Total Available Stock", "DIP Warehouse Stock"]
    ws.append(cols)
    for c in range(1, len(cols) + 1):
        ws.cell(row=ws.max_row, column=c).font = bold

    for n, it in enumerate(items, 1):
        code = str(it.item_no).strip() if it.item_no else ''
        master = item_map.get(code)
        qty = float(it.quantity or 0)
        price = float(it.price or 0)
        row_total = float(it.row_total) if it.row_total is not None else qty * price
        unit_cost = float(master.item_cost or 0) if master else 0.0
        total_cost = unit_cost * qty
        profit = row_total - total_cost
        margin = (profit / row_total * 100) if row_total else 0.0
        ws.append([n, it.item_no, it.description, qty, price, row_total, unit_cost, total_cost,
                   profit, round(margin, 2),
                   (master.total_available_stock or 0) if master else 0,
                   (master.dip_warehouse_stock or 0) if master else 0])

    for col, width in zip("ABCDEFGHIJKL", (24, 18, 50, 12, 12, 14, 12, 14, 14, 10, 20, 20)):
        ws.column_dimensions[col].width = width

    date_str = quotation.posting_date.strftime('%Y%m%d') if quotation.posting_date else 'NA'
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="SAP_Quotation_{quotation.q_number}_{date_str}.xlsx"'
    wb.save(response)
    return response

# =====================
# Quotation: AJAX Search (rows + pagination HTML)
# =====================
@login_required
def quotation_search(request):
    qs = SAPQuotation.objects.all().filter(salesman_scope_q(request.user))
    qs = _sap_quotation_list_apply_request_filters(qs, request, apply_posting_date_range=True)

    # --- ✅ TOTAL VALUE (sum of document_total on FILTERED qs) ---
    total_value = qs.aggregate(
        total=Coalesce(Sum('document_total'), Value(0, output_field=DecimalField()))
    )['total']

    # Order + Pagination (unchanged)
    qs = qs.order_by('-posting_date', '-created_at')

    try:
        page_size = int(request.GET.get('page_size', 20))
    except ValueError:
        page_size = 20
    page_size = max(5, min(page_size, 100))
    paginator = Paginator(qs, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    rows_html = render_to_string('quotes/_quotation_rows.html', {
        'page_obj': page_obj
    }, request=request)

    pagination_html = render_to_string('quotes/_pagination.html', {
        'page_obj': page_obj
    }, request=request)

    return JsonResponse({
        'rows_html': rows_html,
        'pagination_html': pagination_html,
        'count': paginator.count,
        'total_value': float(total_value or 0),   # ✅ send to frontend
    })



# views.py
from io import BytesIO
from decimal import Decimal
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.contrib.auth.decorators import login_required

# If you used the scoped access earlier, optionally re-check permission here too
from django.db.models import Q

# --- reportlab imports (same as in your other app) ---
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import inch
from reportlab.lib.colors import HexColor, white
from reportlab.platypus import Table, TableStyle, Paragraph, Spacer, KeepTogether

# Reuse your template & styles (make sure these are importable)
# from .pdf import QuotationPDFTemplate, styles   # <-- adjust to your actual module
# If they're in the other app, import from there instead:
from .views_quotation import QuotationPDFTemplate, styles  # <- update path

from .models import SAPQuotation, SAPQuotationItem  # adjust if your items model path differs


@login_required
def export_sap_quotation_pdf(request, q_number):
    """
    Generate a PDF for SAPQuotation using the new Dynamic Template.
    """
    # Fetch quotation
    quotation = get_object_or_404(SAPQuotation, q_number=q_number)
    items_qs = quotation.items.all().order_by('id')

    # Prepare HTTP response
    response = HttpResponse(content_type='application/pdf')
    date_str = quotation.posting_date.strftime('%Y%m%d') if quotation.posting_date else 'NA'
    filename = f"SAP_Quotation_{quotation.q_number}_{date_str}.pdf"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'

    # New letterhead design; on any failure fall through to the old layout below so the export never breaks.
    try:
        from .quotation_pdf_new import build_sap_quotation_pdf
        response.write(build_sap_quotation_pdf(quotation))
        return response
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            'New SAP quotation PDF failed for %s; using the old layout', quotation.q_number)
        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

    buffer = BytesIO()

    # --- 1. DEFINE DEFAULT CONFIG (Junaid Settings) ---
    company_config = {
        'name': "Junaid Sanitary & Electrical Trading LLC",
        'address': "Dubai Investment Parks 2, Dubai, UAE",
        'contact': "Email: sales@junaid.ae | Phone: +97142367723",
        'logo_url': "https://junaidworld.com/wp-content/uploads/2023/09/footer-logo.png.webp",
        'local_logo_path': os.path.join(settings.BASE_DIR, 'static', 'images', 'footer-logo.png.webp')
    }
    
    # Default Green Theme
    theme_config = {'primary': HexColor('#2C5530')}

    # --- 2. INITIALIZE TEMPLATE WITH CONFIG ---
    doc = QuotationPDFTemplate(
        buffer,
        company_config=company_config,  # <--- Passed here
        theme_config=theme_config,      # <--- Passed here
        pagesize=A4,
        rightMargin=0.5*inch,
        leftMargin=0.5*inch,
        topMargin=0.5*inch,
        bottomMargin=1.0*inch
    )

    elements = []

    # --- Title ---
    elements.append(Spacer(1, -1.3*inch))

    title_table = Table(
        [[Paragraph('QUOTATION', styles['MainTitle'])]],
        colWidths=[7.5*inch]
    )
    title_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        # Set text color to Theme Primary
        ('TEXTCOLOR', (0, 0), (-1, -1), theme_config['primary']), 
    ]))
    elements.append(title_table)
    elements.append(Spacer(1, 0.1*inch))

    # --- Two-column info (Quotation / Customer) ---
    main_table_width = 7.2 * inch # Updated width to match new template logic

    quotation_data = [
        [Paragraph('Quotation Details', styles['SectionHeader'])],
        [Paragraph(f"<b>Number:</b> {quotation.q_number}", styles['Normal'])],
        [Paragraph(f"<b>Date:</b> {quotation.posting_date or '-'}", styles['Normal'])],
        [Paragraph(f"<b>BP Ref No:</b> {quotation.bp_reference_no or '—'}", styles['Normal'])],
    ]
    
    # Use theme color for background
    bg_color = theme_config['primary']
    
    quotation_info_table = Table(quotation_data, colWidths=[main_table_width / 2])
    quotation_info_table.setStyle(TableStyle([
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 1), (-1, -1), 2),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('BACKGROUND', (0, 0), (0, 0), bg_color), # Theme BG
        ('TEXTCOLOR', (0, 0), (0, 0), white),     # White text on header
    ]))

    customer_data = [
        [Paragraph('Customer Information', styles['SectionHeader'])],
        [Paragraph(f"<b>Name:</b> {quotation.customer_name or '—'}", styles['Normal'])],
        [Paragraph(f"<b>Code:</b> {quotation.customer_code or '—'}", styles['Normal'])],
        [Paragraph(f"<b>Salesman:</b> {quotation.salesman_name or '—'}", styles['Normal'])],
    ]
    
    customer_info_table = Table(customer_data, colWidths=[main_table_width / 2])
    customer_info_table.setStyle(TableStyle([
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 1), (-1, -1), 2),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('BACKGROUND', (0, 0), (0, 0), bg_color), # Theme BG
        ('TEXTCOLOR', (0, 0), (0, 0), white),     # White text on header
    ]))

    info_table = Table([[quotation_info_table, customer_info_table]],
                       colWidths=[main_table_width / 2, main_table_width / 2])
    info_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(info_table)
    elements.append(Spacer(1, 0.2 * inch))

    # --- Items table ---
    items_header = ['#', 'Item No.', 'Description', 'Qty', 'Unit Price', 'Total']
    items_data = [items_header]

    def _to_decimal(x):
        from decimal import Decimal
        if x is None: return Decimal('0')
        if isinstance(x, Decimal): return x
        try: return Decimal(str(x))
        except Exception: return Decimal('0')

    subtotal = Decimal('0')
    for idx, it in enumerate(items_qs, 1):
        qty = _to_decimal(it.quantity)
        price = _to_decimal(it.price)
        row_total = _to_decimal(it.row_total) if it.row_total is not None else (qty * price)
        subtotal += row_total

        # Use ItemDescription style
        desc_para = Paragraph(it.description or '—', styles['ItemDescription'])

        items_data.append([
            str(idx),
            it.item_no or '—',
            desc_para,
            f"{qty.normalize():f}".rstrip('0').rstrip('.') if qty else "0",
            f"AED {price:,.2f}",
            f"AED {row_total:,.2f}",
        ])

    items_table = Table(
        items_data,
        colWidths=[
            main_table_width * 0.05,   # #
            main_table_width * 0.15,   # Item No.
            main_table_width * 0.43,   # Description
            main_table_width * 0.07,   # Qty
            main_table_width * 0.15,   # Unit Price
            main_table_width * 0.15    # Total
        ],
        repeatRows=1
    )
    items_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), bg_color), # Theme BG
        ('TEXTCOLOR', (0, 0), (-1, 0), white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 10),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [HexColor('#F0F7F4'), white]),
        ('ALIGN', (0, 1), (1, -1), 'CENTER'),
        ('ALIGN', (3, 1), (3, -1), 'CENTER'),
        ('ALIGN', (4, 1), (-1, -1), 'RIGHT'),
    ]))
    
    elements.append(items_table)
    elements.append(Spacer(1, 0.1 * inch))

    # --- Summary (VAT 5%) ---
    tax_rate = Decimal('0.05')
    tax_amount = (subtotal * tax_rate).quantize(Decimal('0.01'))
    doc_total = _to_decimal(quotation.document_total)
    grand_total = doc_total if doc_total else (subtotal + tax_amount)

    summary_data = [
        ['Subtotal:', f"AED {subtotal:,.2f}"],
        [f'VAT ({(tax_rate*100):.0f}%):', f"AED {tax_amount:,.2f}"],
        ['Grand Total:', f"AED {grand_total:,.2f}"],
    ]
    summary_table = Table(summary_data, colWidths=[main_table_width * 0.5, main_table_width * 0.5])
    summary_table.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 10),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('FONTNAME', (0, 2), (-1, 2), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 2), (-1, 2), 12),
        ('BACKGROUND', (0, 2), (-1, 2), bg_color), # Theme BG for Total
        ('TEXTCOLOR', (0, 2), (-1, 2), white),
    ]))
    
    summary_wrapper = Table([[summary_table]], colWidths=[main_table_width])
    summary_wrapper.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(KeepTogether(summary_wrapper))
    elements.append(Spacer(1, 0.3 * inch))

    # --- Optional: remarks / terms ---
    if getattr(quotation, 'remarks', None):
        elements.extend([
            Paragraph("Remarks:", styles['h3']),
            Paragraph(quotation.remarks, styles['Normal']),
            Spacer(1, 0.2 * inch)
        ])
        
    elements.extend([
        Paragraph("Terms & Conditions:", styles['h3']),
        Paragraph("1. This quotation is valid for 7 days from the date of issue.", styles['Normal']),
        Paragraph("2. Prices are subject to change after the validity period.", styles['Normal']),
        Paragraph("3. Delivery timelines to be confirmed upon order confirmation.", styles['Normal']),
        Paragraph("4. System-generated document.", styles['Normal']),
    ])

    # Build + return
    doc.multiBuild(elements)
    pdf = buffer.getvalue()
    buffer.close()
    response.write(pdf)
    return response



from django.views.decorators.http import require_POST
from django.contrib import messages
from django.shortcuts import redirect, get_object_or_404
from django.db.models import Q

@login_required
@require_POST
def quotation_update_remarks(request, q_number):
    quotation = get_object_or_404(
        SAPQuotation,
        q_number=q_number
    )

    # Enforce same scope rules as detail view
    if not (request.user.is_superuser or request.user.is_staff):

        allowed = SAPQuotation.objects.filter(
            Q(pk=quotation.pk)
            & salesman_scope_q(request.user)
        ).exists()

        if not allowed:
            raise Http404("Quotation not found")

    # Update all remarks fields
    quotation.remarks = (
        request.POST.get("remarks") or ""
    ).strip()

    quotation.salesman_remarks = (
        request.POST.get("salesman_remarks") or ""
    ).strip()

    quotation.sales_director_remarks = (
        request.POST.get("sales_director_remarks") or ""
    ).strip()

    quotation.save(
        update_fields=[
            "remarks",
            "salesman_remarks",
            "sales_director_remarks",
        ]
    )

    messages.success(
        request,
        "Remarks updated."
    )

    return redirect(
        "quotation_detail",
        q_number=quotation.q_number
    )


@login_required
@require_POST
def quotation_add_followup(request, q_number):
    """Add an internal follow-up note to a SAP quotation (never printed on PDFs)."""
    from datetime import datetime as _dt
    from django.utils import timezone as _tz

    quotation = get_object_or_404(SAPQuotation, q_number=q_number)

    # Same scope rules as the detail view
    if not (request.user.is_superuser or request.user.is_staff):
        if not SAPQuotation.objects.filter(pk=quotation.pk).filter(salesman_scope_q(request.user)).exists():
            raise Http404("Quotation not found")

    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    note = (request.POST.get('note') or '').strip()
    outcome = (request.POST.get('outcome') or '').strip()
    next_raw = (request.POST.get('next_followup_date') or '').strip()
    from .followup_reminders import parse_remind_at, remind_at_display
    remind_at, remind_error = parse_remind_at(request.POST.get('remind_at'))
    error = ''
    next_date = None
    if remind_error:
        error = remind_error
    elif not note:
        error = 'Please enter a follow-up note.'
    elif outcome and outcome not in dict(SAPQuotationFollowUp.OUTCOME_CHOICES):
        error = 'Invalid outcome.'
    elif next_raw:
        try:
            next_date = _dt.strptime(next_raw, '%Y-%m-%d').date()
        except ValueError:
            error = 'Invalid next follow-up date.'

    if error:
        if is_ajax:
            return JsonResponse({'success': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect("quotation_detail", q_number=quotation.q_number)

    fu = SAPQuotationFollowUp.objects.create(
        quotation=quotation, note=note, outcome=outcome, next_followup_date=next_date,
        created_by=request.user, remind_at=remind_at,
    )
    if is_ajax:
        return JsonResponse({
            'success': True,
            'followup': {
                'id': fu.id,
                'can_delete': fu.can_be_deleted_by(request.user),
                'note': fu.note,
                'outcome': fu.get_outcome_display(),
                'next_followup_date': fu.next_followup_date.strftime('%d %b %Y') if fu.next_followup_date else '',
                'remind_at': remind_at_display(fu.remind_at),
                'created_by': (fu.created_by.get_full_name() or fu.created_by.get_username()) if fu.created_by else '',
                'created_at': _tz.localtime(fu.created_at).strftime('%d %b %Y, %I:%M %p'),
            },
        })
    messages.success(request, 'Follow-up added.')
    return redirect("quotation_detail", q_number=quotation.q_number)


@login_required
@require_POST
def quotation_delete_followup(request, q_number, followup_id):
    """Delete one internal follow-up on a SAP quotation (author or staff only)."""
    quotation = get_object_or_404(SAPQuotation, q_number=q_number)

    # Same scope rules as the detail view
    if not (request.user.is_superuser or request.user.is_staff):
        if not SAPQuotation.objects.filter(pk=quotation.pk).filter(salesman_scope_q(request.user)).exists():
            raise Http404("Quotation not found")

    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    # Looked up through the quotation so an id from another quotation can never be deleted here.
    fu = quotation.followups.select_related('created_by').filter(pk=followup_id).first()

    if fu is None:
        if is_ajax:
            return JsonResponse({'success': False, 'error': 'Follow-up not found.'}, status=404)
        messages.error(request, 'Follow-up not found.')
    elif not fu.can_be_deleted_by(request.user):
        if is_ajax:
            return JsonResponse({'success': False, 'error': 'You are not allowed to delete this follow-up.'}, status=403)
        messages.error(request, 'You are not allowed to delete this follow-up.')
    else:
        fu.delete()
        if is_ajax:
            return JsonResponse({'success': True})
        messages.success(request, 'Follow-up deleted.')
    return redirect("quotation_detail", q_number=quotation.q_number)


@login_required
@require_POST
def quotation_close(request, q_number):
    """
    Manually close a quotation (old PI).
    Once closed, sync/upload will not change it back to Open.
    """
    quotation = get_object_or_404(SAPQuotation, q_number=q_number)

    # Enforce the same scope rules as detail view
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPQuotation.objects.filter(
            Q(pk=quotation.pk) & salesman_scope_q(request.user)
        ).exists()
        if not allowed:
            raise Http404("Quotation not found")

    quotation.status = 'Closed'
    quotation.save(update_fields=['status'])

    messages.success(request, f"Quotation {q_number} has been closed.")
    
    # Redirect back to old PI list if came from there
    from_old_pi = request.GET.get('from') == 'old_pi'
    if from_old_pi:
        return redirect('old_pi_list')
    return redirect('quotation_detail', q_number=q_number)




from django.http import JsonResponse
from django.db.models import Q

def items_search_api(request):
    """
    API endpoint for searching items with server-side processing for Select2.
    """
    search_term = request.GET.get('q', '')
    firm_filter = request.GET.get('firm', '') # Filter by brand/firm

    # Only start searching after a few characters are typed
    if len(search_term) < 2:
        return JsonResponse([], safe=False)

    # Base queryset (inactive items are not offered for new lines)
    items = limit_to_user_brands(active_items(Items.objects.all()), request.user)

    # 1. Apply the firm filter if one is provided
    if firm_filter and firm_filter.lower() != 'all':
        items = items.filter(item_firm=firm_filter)

    # 2. Apply the search term across multiple relevant fields
    query = (
        Q(item_code__icontains=search_term) |
        Q(item_description__icontains=search_term)
    )
    items = items.filter(query)

    # 3. Limit the results to prevent sending too much data
    items = items[:50] # Return only the top 50 matches

    # 4. Format the data into the structure Select2 expects
    results = [
        {
            "id": item.id,
            "text": f"{item.item_description} ({item.item_code} - Stock: {item.item_stock})",
            # You can pass other data here if needed
            "stock": item.item_stock,
            "price": item.item_price 
        }
        for item in items
    ]

    return JsonResponse(results, safe=False)





# so/views.py

from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.http import JsonResponse
from .models import Device
from .utils import get_client_ip

@login_required
@require_POST
def update_device_location(request):
    lat = request.POST.get("lat")
    lng = request.POST.get("lng")

    try:
        lat_val = float(lat)
        lng_val = float(lng)
    except (TypeError, ValueError):
        return JsonResponse({"status": "bad-coords"}, status=400)

    device = getattr(request, "device_obj", None)
    if not device:
        # fallback: try last device for this user
        device = Device.objects.filter(user=request.user).order_by('-last_seen').first()

    if not device:
        return JsonResponse({"status": "no-device"}, status=400)

    device.last_lat = lat_val
    device.last_lng = lng_val
    device.save(update_fields=["last_lat", "last_lng"])

    return JsonResponse({"status": "ok"})



import pandas as pd
from datetime import datetime
from django.shortcuts import render, redirect
from django.contrib import messages
from django.db import transaction
from .models import OpenSalesOrder
from .forms import UploadFileForm

def upload_so_data(request):
    if request.method == 'POST':
        form = UploadFileForm(request.POST, request.FILES)
        if form.is_valid():
            excel_file = request.FILES['file']
            
            try:
                # 1. Read Excel using Pandas
                # dtype=str ensures Item Numbers like "00123" don't become 123
                df = pd.read_excel(excel_file, dtype={'Item No.': str, 'Document': str})
                
                # 2. Prepare objects list
                new_orders = []
                
                for _, row in df.iterrows():
                    # Date Parsing Logic (Handle DD.MM.YY)
                    p_date = None
                    raw_date = str(row.get('Posting Date', '')).strip()
                    if raw_date and raw_date != 'nan':
                        try:
                            # Try DD.MM.YY format first (as per your image)
                            p_date = datetime.strptime(raw_date, '%d.%m.%y').date()
                        except ValueError:
                            try:
                                # Fallback for standard Excel date format
                                p_date = pd.to_datetime(raw_date).date()
                            except:
                                p_date = None

                    # Create model instance
                    new_orders.append(OpenSalesOrder(
                        document_no=str(row.get('Document Number', '')),
                        posting_date=p_date,
                        bp_reference=str(row.get('BP Reference No.', '')),
                        customer_code=str(row.get('Customer/Supplier No.', '')),
                        customer_name=str(row.get('Customer/Supplier Name', '')),
                        item_no=str(row.get('Item No.', '')),
                        description=str(row.get('Item/Service Description', '')),
                        manufacturer=str(row.get('Manufacture', '')),
                        quantity=float(row.get('Quantity', 0) or 0),
                        row_total=float(row.get('Row Total', 0) or 0),
                        open_qty=float(row.get('Remaining Open Quantity', 0) or 0),
                        total_available=float(row.get('Total available Stock', 0) or 0),
                        salesman_name=str(row.get('Sales Employee', '')),
                        dip_stock=float(row.get('Dip warehouse stock', 0) or 0), 
                    ))

                # 3. Database Operation (Atomic Transaction)
                with transaction.atomic():
                    # Delete ALL existing records
                    OpenSalesOrder.objects.all().delete()
                    
                    # Insert NEW records
                    OpenSalesOrder.objects.bulk_create(new_orders)

                messages.success(request, f"Successfully imported {len(new_orders)} records.")
                return redirect('open_so_dashboard') # Redirect back to your dashboard

            except Exception as e:
                messages.error(request, f"Error importing file: {str(e)}")
                return redirect('upload_so_data')

    else:
        form = UploadFileForm()

    return render(request, 'so/upload_so.html', {'form': form})
from django.shortcuts import render
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from .models import OpenSalesOrder

# ReportLab Imports for PDF
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image
from reportlab.lib.styles import getSampleStyleSheet
from io import BytesIO

# --- 2. HELPER FUNCTION (Filters Logic) ---
def _get_filtered_queryset(request):
    """
    Applies all filters (Permissions, HO/Others, Dropdowns, Months)
    and returns the QuerySet. Used by both Dashboard and PDF.
    """
    qs = OpenSalesOrder.objects.all().order_by('-posting_date')

    # A. PERMISSION CHECK
    try:
        user_role = request.user.role.role 
    except AttributeError:
        user_role = 'Salesman' 

    if user_role == 'Salesman':
        current_username = request.user.username.lower()
        if current_username in SALES_USER_MAP:
            allowed_names = SALES_USER_MAP[current_username]
            qs = qs.filter(salesman_name__in=allowed_names)
        else:
            qs = qs.none()

    # B. HO vs Others Logic
    show_ho_param = request.GET.get('show_ho')
    show_others_param = request.GET.get('show_others')
    
    show_ho = True if show_ho_param is None else (show_ho_param == 'true')
    show_others = True if show_others_param is None else (show_others_param == 'true')

    if show_ho and not show_others:
        qs = qs.filter(document_no__startswith='1')
    elif show_others and not show_ho:
        qs = qs.exclude(document_no__startswith='1')
    elif not show_ho and not show_others:
        qs = qs.none()

    # C. Multi-Select Filters
    salesmen = request.GET.getlist('salesman') 
    if salesmen:
        qs = qs.filter(salesman_name__in=salesmen)

    manufacturers = request.GET.getlist('manufacturer')
    if manufacturers:
        qs = qs.filter(manufacturer__in=manufacturers)

    items = request.GET.getlist('item')
    if items:
        qs = qs.filter(description__in=items)

    # --- ADD THIS BLOCK HERE ---
    customers = request.GET.getlist('customer')
    if customers:
        qs = qs.filter(customer_name__in=customers)
    # ---------------------------

    # D. Month Filter
    months = request.GET.getlist('month')
    if months:
        qs = qs.filter(posting_date__month__in=months)

    return qs

# --- 3. DASHBOARD VIEW ---
@login_required
def open_so_dashboard(request):
    # Call the helper
    qs = _get_filtered_queryset(request)

    # AJAX Response
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return render(request, 'so/partials/so_table_body.html', {'orders': qs})

    # Prepare Dropdowns (From the filtered QS as per your requirement)
    salesmen_list = qs.values_list('salesman_name', flat=True).distinct().order_by('salesman_name')
    manufacturers_list = qs.values_list('manufacturer', flat=True).distinct().order_by('manufacturer')
    items_list = qs.values_list('description', flat=True).distinct().order_by('description')
    customer_list = qs.values_list('customer_name', flat=True).distinct().order_by('customer_name')

    context = {
        'orders': qs,
        'salesmen': salesmen_list,
        'manufacturers': manufacturers_list,
        'items': items_list,
        'customers': customer_list,
    }
    return render(request, 'so/open_so_dashboard.html', context)

# --- 4. PDF EXPORT VIEW (ReportLab) ---
# --- 4. PDF EXPORT VIEW (ReportLab) ---
@login_required
def export_so_pdf(request):
    orders = _get_filtered_queryset(request)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=20, leftMargin=20, topMargin=30, bottomMargin=18)
    elements = []
    styles = getSampleStyleSheet()

    # --- LOGO & HEADER ---
    logo_url = "https://junaidworld.com/wp-content/uploads/2023/09/footer-logo.png.webp"
    try:
        logo = Image(logo_url, width=150, height=50)
        logo.hAlign = 'LEFT'
        elements.append(logo)
        elements.append(Spacer(1, 10))
    except Exception:
        pass

    header_text = f"Open Sales Orders - {request.user.username}"
    elements.append(Paragraph(header_text, styles['Heading2']))
    elements.append(Spacer(1, 12))

    # --- TABLE HEADERS ---
    # 10 Columns total
    # 0:Date, 1:Doc, 2:LPO, 3:Cust, 4:Item, 5:Desc, 6:Qty, 7:Open, 8:Avail, 9:DIP
    data = [['Date', 'Doc No.', 'LPO', 'Customer', 'Item No', 'Description', 'Total SO', 'Open', 'Avail', 'DIP']]
    
    total_qty = 0
    total_open = 0
    
    normal_style = styles['Normal']
    normal_style.fontSize = 8 

    for obj in orders:
        p_date = obj.posting_date.strftime("%d/%m/%Y") if obj.posting_date else ""
        
        # --- FIX: WRAP TEXT FOR COLUMNS ---
        cust_cell = Paragraph(obj.customer_name[:35], normal_style)
        desc_cell = Paragraph(obj.description[:45], normal_style)
        
        # 1. Get string, 2. Wrap in Paragraph so it stays inside width 80
        lpo_text = obj.bp_reference if obj.bp_reference else "-"
        lpo_cell = Paragraph(lpo_text, normal_style) 
        
        qty = obj.quantity
        opn = obj.open_qty
        avl = obj.total_available
        dip = obj.dip_stock
        
        total_qty += qty
        total_open += opn
        
        data.append([
            p_date, 
            obj.document_no, 
            lpo_cell,       # <--- Insert the Paragraph object here
            cust_cell, 
            obj.item_no, 
            desc_cell, 
            f"{qty:,.0f}", 
            f"{opn:,.0f}",
            f"{avl:,.0f}",
            f"{dip:,.0f}"
        ])

    # --- FOOTER ROW ---
    # You added a column, so we need to add an extra empty string to keep alignment
    # Old logic: 'TOTALS:' was at index 4. Now it should be at index 5.
    data.append(['', '', '', '', '', 'TOTALS:', f"{total_qty:,.0f}", f"{total_open:,.0f}", '', ''])

    # --- COLUMN WIDTHS ---
    # Total Columns: 10
    col_widths = [60, 70, 80, 140, 65, 180, 50, 50, 50, 50] 
    
    t = Table(data, colWidths=col_widths, repeatRows=1)

    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),       
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),  
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),               
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 9),                   
        
        ('GRID', (0, 0), (-1, -1), 0.5, colors.black),      
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),                
        
        # --- ALIGNMENT UPDATES ---
        # Since we added LPO at index 2, the numbers shifted.
        # Numbers are now in columns 6 (Total SO), 7 (Open), 8 (Avail), 9 (DIP)
        ('ALIGN', (6, 1), (9, -1), 'RIGHT'),                
        
        # Footer Styling
        ('BACKGROUND', (0, -1), (-1, -1), colors.lightgrey),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        # Align 'TOTALS:' text to the right
        ('ALIGN', (5, -1), (5, -1), 'RIGHT'), 
    ]))

    elements.append(t)
    doc.build(elements)
    buffer.seek(0)
    
    unique_id = str(uuid.uuid4())[:4] 
    filename = f"sales_orders_{unique_id}.pdf"

    response = HttpResponse(buffer, content_type='application/pdf')
    # Using inline to open in new tab (as requested previously)
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response







import uuid
from .models import TrustedDevice

# 1. View to show the warning page
# so/views.py
from django.shortcuts import render, redirect
from django.conf import settings
from .models import TrustedDevice
from .utils import send_telegram_message # Assuming you have this from your other code
import uuid

# 1. Register Page (Same as before)
@login_required
def register_device(request):
    user_agent = request.META.get('HTTP_USER_AGENT', 'Unknown')
    return render(request, 'so/register_device.html', {'user_agent': user_agent})

# 2. Logic to Request Approval (Modified)
@login_required
@require_POST
def approve_device(request):
    device_name = request.POST.get('device_name', 'Unknown Device')
    user_agent = request.META.get('HTTP_USER_AGENT', '')
    ip_address = request.META.get('REMOTE_ADDR', '')
    new_token = str(uuid.uuid4())

    # Create the device, but is_approved=False by default (from model)
    TrustedDevice.objects.create(
        user=request.user,
        device_token=new_token,
        device_name=device_name,
        user_agent=user_agent,
        ip_address=ip_address,
        is_approved=False  # 🔒 Explicitly pending
    )

    # 🔔 Notify Admin via Telegram (Optional but recommended)
    try:
        msg = (
            f"⚠️ <b>New Device Request</b>\n"
            f"👤 User: {request.user.username}\n"
            f"💻 Device: {device_name}\n"
            f"🌐 IP: {ip_address}\n"
            f"Please check Django Admin to approve."
        )
        send_telegram_message(settings.TELEGRAM_CREATE_CHAT_ID, msg)
    except:
        pass

    # Set cookie so middleware knows this browser has *requested* access
    response = redirect('device_pending')
    response.set_cookie('trusted_device_token', new_token, max_age=315360000, httponly=True)
    
    return response

# 3. New "Waiting" Page
@login_required
def device_pending(request):
    # 1. Check the cookie
    token = request.COOKIES.get('trusted_device_token')
    
    if token:
        try:
            # 2. Check the Database Status
            device = TrustedDevice.objects.get(user=request.user, device_token=token)
            
            # 3. If Admin has approved it, redirect to Home immediately
            if device.is_approved:
                role = getattr(request.user, 'role', None)
                if role:
                    company = getattr(role, 'company', 'Junaid')
                    if role.role == 'Salesman':
                        if company == 'Alabama':
                            return redirect('alabama:alabama_sales_home')
                        return redirect('sales_home')
                    if role.role == 'Admin':
                        if company == 'Alabama':
                            return redirect('alabama:home')
                        return redirect('home')
                return redirect('home')
                    
        except TrustedDevice.DoesNotExist:
            # If token exists in cookie but not in DB, force them to register again
            return redirect('register_device')

    # 4. If still not approved, show the pending page
    return render(request, 'so/device_pending.html')


@login_required
def sync_settings(request):
    """
    Settings page with manual sync buttons for all SAP entities.
    Requires SSH tunnel (SAP_API_BASE_HOST=http://localhost:8443) when running on VPS.
    """
    return render(request, 'so/sync_settings.html')


@login_required
@require_POST
def sync_settings_form(request):
    """
    Form POST for manual sync from Settings: dropdown + date or days back.
    Calls core functions directly (fast) - logs written to logs/sync_*.log from sync_services.
    Excludes Customer Finance. For non-tech users.
    """
    from django.contrib import messages
    from so.sync_services import (
        sync_salesorders_core,
        sync_quotations_core,
        sync_arinvoices_core,
        sync_arcreditmemos_core,
        sync_purchaseorders_core,
    )

    sync_type = request.POST.get('sync_type', '').strip()
    sync_date = request.POST.get('sync_date', '').strip()
    from_date = request.POST.get('from_date', '').strip()
    to_date = request.POST.get('to_date', '').strip()
    days_back = request.POST.get('days_back', '3').strip()
    days_back = int(days_back) if days_back.isdigit() else 3

    sync_map = {
        'salesorders': ('Sales Orders', sync_salesorders_core, True),
        'quotations': ('Quotations', sync_quotations_core, True),
        'arinvoices': ('AR Invoices', sync_arinvoices_core, True),
        'arcreditmemos': ('AR Credit Memos', sync_arcreditmemos_core, True),
        'purchaseorders': ('Purchase Orders', sync_purchaseorders_core, False),
    }

    if sync_type not in sync_map:
        messages.error(request, 'Invalid sync type selected.')
        return redirect('sync_settings')

    label, sync_func, uses_date = sync_map[sync_type]

    try:
        if sync_type == 'purchaseorders':
            stats = sync_func(from_date=from_date or None, to_date=to_date or None)
        elif from_date and to_date:
            if sync_type == 'salesorders':
                stats = sync_func(days_back=3, specific_date=None, docnum=None, from_date=from_date, to_date=to_date)
            elif sync_type == 'quotations':
                stats = sync_func(days_back=3, specific_date=None, from_date=from_date, to_date=to_date)
            else:
                stats = sync_func(days_back=3, specific_date=None, docnum=None, from_date=from_date, to_date=to_date)
        elif sync_date:
            if sync_type == 'salesorders':
                stats = sync_func(days_back=3, specific_date=sync_date, docnum=None)
            elif sync_type == 'quotations':
                stats = sync_func(days_back=3, specific_date=sync_date)
            else:
                stats = sync_func(days_back=3, specific_date=sync_date, docnum=None)
        else:
            if sync_type == 'salesorders':
                stats = sync_func(days_back=days_back, specific_date=None, docnum=None)
            elif sync_type == 'quotations':
                stats = sync_func(days_back=days_back, specific_date=None)
            else:
                stats = sync_func(days_back=days_back, specific_date=None, docnum=None)

        if stats.get('errors'):
            messages.error(request, f'{label} sync completed with errors: {stats["errors"][-1]}')
        else:
            if sync_type == 'purchaseorders':
                msg = f'{label}: {stats.get("replaced", 0)} replaced, {stats.get("total_items", 0)} items'
            elif sync_type == 'salesorders':
                msg = f'{label}: {stats.get("created", 0)} created, {stats.get("updated", 0)} updated, {stats.get("closed", 0)} closed'
            elif sync_type == 'quotations':
                msg = f'{label}: {stats.get("created", 0)} created, {stats.get("updated", 0)} updated, {stats.get("closed", 0)} closed'
            else:
                msg = f'{label}: {stats.get("created", 0)} created, {stats.get("updated", 0)} updated'
            messages.success(request, msg)
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception(f'Error syncing {label}')
        messages.error(request, f'Error: {str(e)}')
    return redirect('sync_settings')


@login_required
@require_POST
def check_salesorder_margins_form(request):
    """
    Form POST endpoint for manually running the check_salesorder_margins management command.
    Checks Open + Pending SOs against brand margins, flags low-margin SOs, sends Telegram notifications.
    """
    from django.contrib import messages
    from django.core.management import call_command
    from io import StringIO

    check_all = bool(request.POST.get('check_all'))

    try:
        out = StringIO()
        call_command('check_salesorder_margins', all=check_all, stdout=out)
        output = out.getvalue().strip()
        if output:
            # Show last 2 lines as summary (e.g. "Checked: X | Newly flagged: Y | Notifications sent: Z")
            lines = [l for l in output.split('\n') if l.strip()]
            summary = lines[-1] if lines else 'Done.'
        else:
            summary = 'Done.'
        mode = 'all Open SOs' if check_all else 'Pending SOs only'
        messages.success(request, f'Check Sales Order Margins completed ({mode}). {summary}')
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception('Error running check_salesorder_margins')
        messages.error(request, f'Error: {str(e)}')
    return redirect('sync_settings')


@login_required
@require_POST
def sync_cancellation_invoices_form(request):
    """
    Sync only AR Invoices with CancelStatus='csCancellation' from SAP API.
    Accepts a page range so historical pages can be targeted.
    """
    from django.contrib import messages
    from so.sync_services import sync_cancellation_invoices_core

    from_page_raw = request.POST.get('cancel_from_page', '1').strip()
    from_page = int(from_page_raw) if from_page_raw.isdigit() and int(from_page_raw) >= 1 else 1
    to_page_raw = request.POST.get('cancel_to_page', '').strip()
    to_page = int(to_page_raw) if to_page_raw.isdigit() and int(to_page_raw) >= 1 else None
    update_only = bool(request.POST.get('cancel_update_only'))

    if to_page is not None and to_page < from_page:
        messages.error(request, "To page must be greater than or equal to From page.")
        return redirect('sync_settings')

    try:
        stats = sync_cancellation_invoices_core(from_page=from_page, to_page=to_page, update_existing_only=update_only)
        if stats.get('errors'):
            messages.error(request, f"Cancellation sync errors: {stats['errors'][-1]}")
        else:
            messages.success(
                request,
                f"Cancellation invoices synced (pages {from_page}{f' to {to_page}' if to_page else ' to last'}"
                f"{' - update existing only' if update_only else ''}): "
                f"{stats['created']} created, {stats['updated']} updated, "
                f"{stats['total_invoices']} invoices, {stats['total_items']} items."
            )
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception('Error syncing cancellation invoices')
        messages.error(request, f'Error: {str(e)}')
    return redirect('sync_settings')


@login_required
@require_POST
def sync_all_sales_data_form(request):
    """
    Form POST endpoint for syncing AR Invoices and AR Credit Memos from Settings page.
    Same as local sync_all_sales_data. Redirects back to Settings with message.
    """
    from django.contrib import messages
    from django.core.management import call_command

    days_back = int(request.POST.get('days_back', 3))

    commands = [
        ('sync_arinvoices_vps', {'days_back': days_back}, 'AR Invoices'),
        ('sync_arcreditmemos_vps', {'days_back': days_back}, 'AR Credit Memos'),
    ]

    errors = []
    for cmd_name, cmd_kwargs, label in commands:
        try:
            call_command(cmd_name, **cmd_kwargs)
        except Exception as e:
            errors.append(f'{label}: {str(e)}')

    if errors:
        messages.error(request, 'Sync completed with errors: ' + '; '.join(errors))
    else:
        messages.success(request, 'AR Invoices and AR Credit Memos sync completed.')
    return redirect('sync_settings')


@login_required
def sync_customer_finance_summary(request):
    """
    View endpoint to sync customer finance summary from FinanceSummary API
    Returns JSON response with sync statistics
    """
    from so.management.commands.sync_customer_finance import sync_customer_finance_summary as sync_function

    try:
        stats = sync_function()

        return JsonResponse({
            'success': True,
            'stats': stats,
            'message': f'Sync completed: {stats["created"]} created, {stats["updated"]} updated'
        })
    except Exception as e:
        import logging
        logger = logging.getLogger(__name__)
        logger.exception("Error syncing customer finance summary")
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)


@login_required
@require_POST
def sync_customer_finance_form(request):
    """
    Form POST endpoint for syncing customer finance from Settings page.
    Runs sync and redirects back to Settings with message.
    """
    from so.management.commands.sync_customer_finance import sync_customer_finance_summary as sync_function
    from django.contrib import messages

    try:
        stats = sync_function()
        messages.success(
            request,
            f'Customer finance sync completed: {stats["created"]} created, {stats["updated"]} updated'
        )
    except Exception as e:
        import logging
        logger = logging.getLogger(__name__)
        logger.exception("Error syncing customer finance summary")
        messages.error(request, f"Error syncing customer finance: {str(e)}")
    return redirect('sync_settings')


@login_required
@require_POST
def sync_payment_details_form(request):
    """
    Form POST endpoint for syncing pending invoices (GetPaymentDetails) from Settings page.
    Runs sync and redirects back to Settings with message.
    """
    from so.management.commands.sync_payment_details import sync_payment_details as sync_function
    from django.contrib import messages

    try:
        stats = sync_function()
        messages.success(
            request,
            (
                f'Pending invoices sync completed: {stats.get("created", 0)} rows stored '
                f'(skipped no customer: {stats.get("skipped_no_customer", 0)}, '
                f'non-pending: {stats.get("skipped_non_pending", 0)})'
            ),
        )
    except Exception as e:
        import logging
        logger = logging.getLogger(__name__)
        logger.exception("Error syncing payment details")
        messages.error(request, f"Error syncing pending invoices: {str(e)}")
    return redirect('sync_settings')


@csrf_exempt
@require_POST
def sync_customer_finance_api_receive(request):
    """
    Receive customer finance summary data from PC script via HTTP API
    This endpoint is called by the PC sync script
    """
    from so.management.commands.sync_customer_finance import sync_customer_finance_summary as sync_function
    from django.conf import settings
    import json
    
    try:
        # Get data from request (JSON)
        if request.content_type and 'application/json' in request.content_type:
            data = json.loads(request.body)
        else:
            # Try to parse as JSON anyway
            try:
                data = json.loads(request.body)
            except:
                data = request.POST.dict()
        
        # Verify API key
        api_key = data.get('api_key')
        expected_key = getattr(settings, 'VPS_API_KEY', 'your-secret-api-key')
        
        if not api_key or api_key != expected_key:
            return JsonResponse({
                'success': False,
                'error': 'Invalid API key'
            }, status=401)
        
        finance_data = data.get('finance_data', [])
        
        if not finance_data:
            return JsonResponse({
                'success': False,
                'error': 'No finance data provided'
            })
        
        # Process finance data using the sync function
        # We need to modify the sync function to accept data directly
        # For now, let's use the existing sync function which fetches from API
        # We'll need to create a version that accepts data directly
        
        # Call sync function (it will fetch from API, but we can override this)
        # Actually, we need to create a version that processes the provided data
        stats = process_finance_data(finance_data)
        
        return JsonResponse({
            'success': True,
            'stats': stats,
            'message': f'Synced {len(finance_data)} customer finance records successfully'
        })
        
    except Exception as e:
        import logging
        logger = logging.getLogger(__name__)
        logger.exception("Error receiving customer finance data")
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)


def process_finance_data(finance_data):
    """
    Process customer finance data and sync to Customer model
    Similar to sync_customer_finance_summary but accepts data directly instead of fetching
    """
    from so.models import Customer, Salesman
    from so.salesman_mapping import map_salesman_name
    from django.db import transaction
    import logging
    
    logger = logging.getLogger(__name__)
    
    stats = {
        'created': 0,
        'updated': 0,
        'errors': []
    }
    
    # Helper function to safely convert to float
    def safe_float(value, default=0.0):
        """Safely convert value to float"""
        if value is None:
            return default
        try:
            if isinstance(value, str) and value.strip() == '':
                return default
            return float(value)
        except (ValueError, TypeError):
            return default
    
    # Helper function to safely convert to string
    def safe_str(value, default='0', max_length=None):
        """Safely convert value to string"""
        if value is None:
            return default
        try:
            result = str(value).strip()
            if result == '' or result.lower() == 'null' or result == '-Null-':
                return default
            if max_length and len(result) > max_length:
                return result[:max_length]
            return result
        except Exception:
            return default
    
    try:
        with transaction.atomic():
            # Get all customer codes from API data
            customer_codes = [record.get('CardCode') for record in finance_data if record.get('CardCode')]
            
            # Fetch existing customers in bulk
            existing_customers = Customer.objects.filter(customer_code__in=customer_codes)
            existing_map = {c.customer_code: c for c in existing_customers}
            
            # Get all unique salesman names and map them
            # Only include customers with valid mappings
            salesman_names = set()
            salesman_name_mapping = {}  # Maps SAP name to mapped name
            skipped_count = 0
            
            for record in finance_data:
                sap_salesman_name = record.get('Sales Employee', '').strip()
                if sap_salesman_name:
                    # Map the SAP name to simplified name (strict mode - returns None if no mapping)
                    mapped_name = map_salesman_name(sap_salesman_name, strict=True)
                    if mapped_name:
                        salesman_names.add(mapped_name)
                        salesman_name_mapping[sap_salesman_name] = mapped_name
                    else:
                        # No mapping found - will skip this customer
                        skipped_count += 1
                else:
                    # Empty salesman name - will skip this customer
                    skipped_count += 1
            
            if skipped_count > 0:
                logger.info(f"Skipping {skipped_count} customers without valid salesman mapping")
            
            # Get or create salesmen in bulk (using mapped names)
            salesman_map = {}
            for mapped_name in salesman_names:
                salesman, _ = Salesman.objects.get_or_create(salesman_name=mapped_name)
                salesman_map[mapped_name] = salesman
            
            to_create = []
            to_update = []
            
            for record in finance_data:
                try:
                    card_code = record.get('CardCode', '').strip()
                    if not card_code:
                        stats['errors'].append("Record missing CardCode, skipping")
                        continue
                    
                    card_name = record.get('CardName', '').strip() or card_code
                    sap_salesman_name = record.get('Sales Employee', '').strip()
                    
                    # Handle salesman - map SAP name to simplified name
                    # Skip customers without valid mapping
                    salesman = None
                    if sap_salesman_name:
                        mapped_name = map_salesman_name(sap_salesman_name, strict=True)
                        if mapped_name:
                            salesman = salesman_map.get(mapped_name)
                        else:
                            # No mapping found - skip this customer
                            stats['errors'].append(f"Customer {card_code}: No mapping for salesman '{sap_salesman_name}', skipping")
                            continue
                    else:
                        # Empty salesman name - skip this customer
                        stats['errors'].append(f"Customer {card_code}: Empty salesman name, skipping")
                        continue
                    
                    # Map finance fields (reversed mapping)
                    credit_limit = safe_float(record.get('CreditLimit', 0))
                    credit_days = safe_str(record.get('CreditDays', '0'), default='0', max_length=30)
                    # Reverse mapping: API "1" → month_pending_6, API "2" → month_pending_5, etc.
                    month_pending_1 = safe_float(record.get('6', 0))  # API "6" → month_pending_1
                    month_pending_2 = safe_float(record.get('5', 0))  # API "5" → month_pending_2
                    month_pending_3 = safe_float(record.get('4', 0))  # API "4" → month_pending_3
                    month_pending_4 = safe_float(record.get('3', 0))  # API "3" → month_pending_4
                    month_pending_5 = safe_float(record.get('2', 0))  # API "2" → month_pending_5
                    month_pending_6 = safe_float(record.get('1', 0))  # API "1" → month_pending_6
                    old_months_pending = safe_float(record.get('6+', 0))  # 180+ days (6+ months)
                    very_old_months_pending = safe_float(record.get('6++', 0))  # 360+ days (6++ months)
                    total_outstanding = safe_float(record.get('BalanceDue', 0))
                    pdc_received = safe_float(record.get('ChecksBal', 0))
                    total_outstanding_with_pdc = total_outstanding + pdc_received
                    
                    # Check if customer exists
                    customer = existing_map.get(card_code)
                    
                    if customer is None:
                        # Create new customer
                        customer = Customer(
                            customer_code=card_code,
                            customer_name=card_name,
                            salesman=salesman,
                            credit_limit=credit_limit,
                            credit_days=credit_days,
                            month_pending_1=month_pending_1,
                            month_pending_2=month_pending_2,
                            month_pending_3=month_pending_3,
                            month_pending_4=month_pending_4,
                            month_pending_5=month_pending_5,
                            month_pending_6=month_pending_6,
                            old_months_pending=old_months_pending,
                            very_old_months_pending=very_old_months_pending,
                            total_outstanding=total_outstanding,
                            pdc_received=pdc_received,
                            total_outstanding_with_pdc=total_outstanding_with_pdc
                        )
                        to_create.append(customer)
                        stats['created'] += 1
                    else:
                        # Update existing customer
                        customer.customer_name = card_name
                        customer.salesman = salesman
                        customer.credit_limit = credit_limit
                        customer.credit_days = credit_days
                        customer.month_pending_1 = month_pending_1
                        customer.month_pending_2 = month_pending_2
                        customer.month_pending_3 = month_pending_3
                        customer.month_pending_4 = month_pending_4
                        customer.month_pending_5 = month_pending_5
                        customer.month_pending_6 = month_pending_6
                        customer.old_months_pending = old_months_pending
                        customer.very_old_months_pending = very_old_months_pending
                        customer.total_outstanding = total_outstanding
                        customer.pdc_received = pdc_received
                        customer.total_outstanding_with_pdc = total_outstanding_with_pdc
                        to_update.append(customer)
                        stats['updated'] += 1
                        
                except Exception as e:
                    error_msg = f"Error processing record {record.get('CardCode', 'UNKNOWN')}: {str(e)}"
                    logger.error(error_msg)
                    logger.exception(f"Error processing finance record")
                    stats['errors'].append(error_msg)
                    continue
            
            # Bulk create/update
            if to_create:
                Customer.objects.bulk_create(to_create, batch_size=1000)
                logger.info(f"Created {len(to_create)} customers")
            
            if to_update:
                update_fields = [
                    'customer_name', 'salesman', 'credit_limit', 'credit_days',
                    'month_pending_1', 'month_pending_2', 'month_pending_3',
                    'month_pending_4', 'month_pending_5', 'month_pending_6',
                    'old_months_pending', 'very_old_months_pending', 'total_outstanding', 'pdc_received',
                    'total_outstanding_with_pdc'
                ]
                Customer.objects.bulk_update(to_update, fields=update_fields, batch_size=1000)
                logger.info(f"Updated {len(to_update)} customers")
            
            logger.info(f"Sync completed: {stats['created']} created, {stats['updated']} updated, {len(stats['errors'])} errors")
            
    except Exception as e:
        error_msg = f"Error during sync transaction: {str(e)}"
        logger.error(error_msg)
        logger.exception("Error during sync transaction")
        stats['errors'].append(error_msg)
        raise
    
    return stats


@csrf_exempt
@require_POST
def sync_payment_details_api_receive(request):
    """
    Receive payment details data from PC script via HTTP API.
    This endpoint is called by the payment-details PC sync script.
    """
    from django.conf import settings
    import json
    import logging
    from so.management.commands.sync_payment_details import process_payment_details_data

    logger = logging.getLogger(__name__)

    try:
        if request.content_type and 'application/json' in request.content_type:
            data = json.loads(request.body)
        else:
            try:
                data = json.loads(request.body)
            except Exception:
                data = request.POST.dict()

        api_key = data.get('api_key')
        expected_key = getattr(settings, 'VPS_API_KEY', 'your-secret-api-key')
        if not api_key or api_key != expected_key:
            return JsonResponse({
                'success': False,
                'error': 'Invalid API key',
            }, status=401)

        payment_details_data = data.get('payment_details_data', [])
        if not payment_details_data:
            return JsonResponse({
                'success': False,
                'error': 'No payment details data provided',
            })

        stats = process_payment_details_data(payment_details_data, full_refresh=True)
        return JsonResponse({
            'success': True,
            'stats': stats,
            'message': (
                f"Synced {stats.get('created', 0)} pending invoices "
                f"(skipped no-customer: {stats.get('skipped_no_customer', 0)})"
            ),
        })
    except Exception as e:
        logger.exception("Error receiving payment details data")
        return JsonResponse({
            'success': False,
            'error': str(e),
        }, status=500)
