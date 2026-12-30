from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, Http404, JsonResponse
from django.db.models import Q, Sum, Value, DecimalField, Exists, OuterRef, Case, When, CharField, F, Max
from django.db.models.functions import Coalesce
from django.core.paginator import Paginator
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.db import transaction
from django.template.loader import render_to_string
from datetime import datetime, date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from html import escape as html_escape
import pandas as pd
import os
import itertools

# PDF imports
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.units import inch
from reportlab.lib import colors
from reportlab.lib.colors import HexColor, white
from reportlab.platypus import Table, TableStyle, Paragraph, Spacer, KeepTogether, SimpleDocTemplate, Image, BaseDocTemplate, Frame, PageTemplate
from reportlab.graphics.shapes import Drawing, Line
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from django.conf import settings
import requests
import logging
import json

logger = logging.getLogger(__name__)


def _ar_detail_list_back_context(request, *, default_list_url_name, list_back_label):
    """When opened from Accounts Recording (?from=accounts-recording), back leads there (admins only)."""
    if request.GET.get("from") == "accounts-recording":
        u = request.user
        if u.is_superuser or u.is_staff or (
            hasattr(u, "role") and u.role and getattr(u.role, "role", None) == "Admin"
        ):
            return {
                "list_back_url": reverse("accounts_recording_list"),
                "list_back_label": "Back to Accounts Recording",
                "detail_nav_query": "?from=accounts-recording",
            }
    return {
        "list_back_url": reverse(default_list_url_name),
        "list_back_label": list_back_label,
        "detail_nav_query": "",
    }


# Import models
from .models import SAPSalesorder, SAPSalesorderItem, SAPProformaInvoice, SAPProformaInvoiceLine, ProformaInvoiceLog, SAPQuotation, SAPQuotationItem, Customer, SAPARInvoice, SAPARInvoiceItem, SAPARCreditMemo, SAPARCreditMemoItem, Items, IgnoreList, APPROVAL_STATUS_CHOICES, FINANCE_STATUS_CHOICES,AccountsRecordingEntry

# Import shared utilities
from .views import get_stock_costs, SALES_USER_MAP, salesman_scope_q, get_last_six_months
from .sap_salesorder_pdf import (
    generate_sap_ar_creditmemo_pdf_bytes,
    generate_sap_ar_invoice_pdf_bytes,
    generate_sap_salesorder_pdf_bytes,
)
from .telegram_remarks import can_send_remarks_telegram, send_remarks_to_salesman_telegram, send_remarks_with_pdf_to_salesman_telegram, send_approval_status_change_telegram, send_finance_status_change_telegram
from .finance_approval import finance_block_message, finance_gate_applies, is_finance_approver, GATED_STATUSES as FINANCE_GATED_STATUSES
from .utils import get_client_ip, label_network, parse_device_info
from .api_client import SAPAPIClient
from .combined_ar_query import (
    get_combined_ar_filtered_querysets,
    combined_ar_totals,
    combined_ar_summary_metrics,
    combined_ar_salesmen_list,
)
from .sync_services import (
    sync_salesorders_core,
    sync_arinvoices_core,
    sync_arcreditmemos_core,
    upsert_salesorder_items,
)


def normalize_salesman_name(name):
    """Normalize salesman name for comparison (similar to PowerBI NormalizeName)"""
    if not name:
        return ""
    import re
    # Convert to uppercase, strip
    normalized = str(name).upper().strip()
    # Normalize dots with spaces FIRST: "B. MR" -> "B.MR", "A. MR" -> "A.MR", etc.
    # This handles cases where database has "B. MR" but list has "B.MR"
    normalized = re.sub(r'\.\s+', '.', normalized)  # Remove space after dot: "B. MR" -> "B.MR"
    normalized = re.sub(r'\s+\.', '.', normalized)  # Remove space before dot: "MR ." -> "MR."
    # Replace multiple spaces with single space
    normalized = re.sub(r'\s+', ' ', normalized)
    return normalized


def get_business_category(salesman_name):
    """Get business category based on salesman name"""
    if not salesman_name:
        return "Others"
    
    nm = normalize_salesman_name(salesman_name)
    
    # Project names list (will be normalized for comparison)
    project_names_raw = [
        "B.MR.NASHEER AHMAD",
        "D.RETAIL CUST DIP",
        "B.MR.MUZAIN",
        "A.MR.SIYAB CONT",
        "B.MR.WASEEM",
        "B.MR.RAFIQ ABU- PROJ",
        "A.KRISHNAN",
        "A.MR.RASHID CONT",
        "B.MR.PARTHIBAN",
        "A.DIP STEFFY",
        "ANISH DIP",
        "B.ANISH DIP",
        "A.DIP ADIL",
        "A.DIP MUZAMMIL",
        "A.DIP KADAR",
        "B.MR.JAFAR",
        "A.MR.RASHID -2",
        "B.MR.JUNAID",

    ]
    
    # Trading names list (will be normalized for comparison)
    trading_names_raw = [
        "A.MR.RAFIQ",
        "D. ALABAMA",
        "A.MR.SIYAB",
        "A.MR.RAFIQ ABU-TRD",
        "A.MR.RASHID",
        "A.MR.RAFIQ AD",
        "A. RAFIQ SHABBIR - RASHID",
        "A. RAFIQ ABU - RASHID",
    ]
    
    # Retail names without the "R." prefix (will be normalized for comparison)
    retail_names_raw = [
        "ABUL",
    ]

    # Normalize all names in lists for comparison
    project_names = [normalize_salesman_name(name) for name in project_names_raw]
    trading_names = [normalize_salesman_name(name) for name in trading_names_raw]
    retail_names = [normalize_salesman_name(name) for name in retail_names_raw]

    # Check categories
    if nm.startswith("E."):
        return "Export"
    elif nm.startswith("R.") or nm in retail_names:
        return "Retail"
    elif nm in project_names:
        return "Project"
    elif nm in trading_names:
        return "Trading"
    else:
        return "Others"


def get_salesmen_by_category(category, queryset):
    """Get salesman names filtered by business category"""
    if category == "All":
        return queryset.values_list('salesman_name', flat=True).distinct()
    
    # Get all unique salesman names from queryset
    all_salesmen = queryset.exclude(salesman_name__isnull=True).exclude(salesman_name='').values_list('salesman_name', flat=True).distinct()
    
    # Filter by category
    filtered_salesmen = []
    for salesman in all_salesmen:
        if get_business_category(salesman) == category:
            filtered_salesmen.append(salesman)
    
    return filtered_salesmen


# Map usernames -> the exact salesman_name values they are allowed to see.
# Use lowercase keys for usernames.
# This is the same map used for quotations
SALES_USER_MAP_SO = SALES_USER_MAP


def salesman_scope_q_salesorder(user: "User") -> Q:
    """Return a Q filter limiting SAPSalesorder by salesman_name for non-staff users."""
    # Never use hasattr(user, 'role') and user.role — reverse OneToOne can raise
    # RelatedObjectDoesNotExist when no Role row exists; hasattr is still True.
    role_obj = None
    try:
        role_obj = user.role
    except Exception:
        pass
    if user.is_superuser or (role_obj is not None and getattr(role_obj, "role", None) == "Admin"):
        return Q()  # no restriction

    uname = (user.username or "").strip().lower()
    names = SALES_USER_MAP_SO.get(uname)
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


def _open_row_status_q(prefix: str = "") -> Q:
    """
    Return a Q object matching "open" line statuses.
    Accepts both SAP styles: "Open" and "O" (case-insensitive).
    """
    field = f"{prefix}row_status"
    return (
        Q(**{f"{field}__iexact": "open"})
        | Q(**{f"{field}__iexact": "o"})
        | Q(**{f"{field}__iexact": "OPEN"})
        | Q(**{f"{field}__iexact": "O"})
    )


@login_required
def export_sap_salesorder_open_items_pdf(request, so_number):
    """
    Customer-ready PDF: export ONLY OPEN line items for a single SAP Salesorder.
    LPO is BP Reference No.
    Columns: Date, Doc No., LPO, Customer, Item No, Description, Total SO, Open, Avail, DIP
    """
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)

    # Enforce same scope rules as detail view
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")

    items_qs = (
        salesorder.items.all()
        .filter(_open_row_status_q())
        .order_by("id")
    )

    response = HttpResponse(content_type="application/pdf")
    date_str = salesorder.posting_date.strftime("%Y%m%d") if salesorder.posting_date else "NA"
    filename = f"Open_SalesOrder_{salesorder.so_number}_{date_str}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'

    # Use stable margins + scale column widths to available width
    doc = SimpleDocTemplate(
        response,
        pagesize=landscape(A4),
        rightMargin=20,
        leftMargin=20,
        topMargin=24,
        bottomMargin=18,
    )

    styles_local = getSampleStyleSheet()
    normal_style = styles_local["Normal"]
    normal_style.fontSize = 8
    elements = []

    # Header: logo + title
    logo_url = "https://junaidworld.com/wp-content/uploads/2023/09/footer-logo.png.webp"
    logo_flowable = None
    try:
        r = requests.get(logo_url, timeout=6)
        r.raise_for_status()
        logo_flowable = Image(BytesIO(r.content), width=120, height=38)
    except Exception:
        logo_flowable = None

    title = Paragraph("Open Sales Orders - so", styles_local["Title"])
    header_tbl = Table(
        [[logo_flowable or "", title]],
        colWidths=[140, None],
    )
    header_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, 0), "LEFT"),
        ("ALIGN", (1, 0), (1, 0), "LEFT"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]))
    elements.append(header_tbl)
    elements.append(Spacer(1, 10))

    # Build table rows
    headers = ["Date", "Doc No.", "LPO", "Customer", "Item No", "Description", "Total SO", "Open", "Avail", "DIP"]
    data = [headers]

    def _fmt_date(d):
        return d.strftime("%d/%m/%Y") if d else "-"

    def _d(x):
        if x is None:
            return Decimal("0")
        if isinstance(x, Decimal):
            return x
        try:
            return Decimal(str(x))
        except Exception:
            return Decimal("0")

    total_qty = Decimal("0")
    total_open = Decimal("0")
    total_avail = Decimal("0")
    total_dip = Decimal("0")

    for it in items_qs:
        qty = _d(it.quantity)
        open_qty = _d(it.remaining_open_quantity)
        avail = _d(it.total_available_stock)
        dip = _d(it.dip_warehouse_stock)

        total_qty += qty
        total_open += open_qty
        total_avail += avail
        total_dip += dip

        cust_cell = Paragraph((salesorder.customer_name or "-")[:45], normal_style)
        desc_cell = Paragraph((it.description or "-")[:55], normal_style)
        lpo_cell = Paragraph((salesorder.bp_reference_no or "-")[:25], normal_style)

        data.append([
            _fmt_date(salesorder.posting_date),
            salesorder.so_number,
            lpo_cell,
            cust_cell,
            it.item_no or "-",
            desc_cell,
            f"{qty:,.0f}",
            f"{open_qty:,.0f}",
            f"{avail:,.0f}",
            f"{dip:,.0f}",
        ])

    # Totals row (matches sample screenshot style)
    data.append(["", "", "", "", "", "TOTALS:", f"{total_qty:,.0f}", f"{total_open:,.0f}", f"{total_avail:,.0f}", f"{total_dip:,.0f}"])

    # Column widths based on the old working PDF, scaled to the available page width.
    base_widths = [60, 70, 80, 140, 65, 180, 70, 70, 60, 60]  # give numeric cols extra space
    page_w, _page_h = landscape(A4)
    avail_w = page_w - doc.leftMargin - doc.rightMargin
    scale = avail_w / float(sum(base_widths))
    col_widths = [w * scale for w in base_widths]
    # Guard against float rounding overflow
    col_widths[-1] = avail_w - sum(col_widths[:-1])

    table = Table(data, colWidths=col_widths, repeatRows=1)
    table.hAlign = "LEFT"

    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.grey),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 9),
        ("ALIGN", (0, 0), (-1, 0), "CENTER"),

        ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("FONTSIZE", (0, 1), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),

        ("ALIGN", (6, 1), (-1, -1), "RIGHT"),

        # Totals row
        ("BACKGROUND", (0, -1), (-1, -1), colors.lightgrey),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("ALIGN", (5, -1), (5, -1), "RIGHT"),
    ]))

    elements.append(table)
    doc.build(elements)
    return response


@login_required
def upload_salesorders(request):
    messages_list = []
    if request.method == 'POST':
        excel_file = request.FILES.get('excel_file')
        if not excel_file:
            messages_list.append('Please upload a file.')
        else:
            try:
                # Ensure expected columns exist
                required_cols = [
                    'Document Number', 'Posting Date', 'BP Reference No.',
                    'Customer/Supplier No.', 'Customer/Supplier Name',
                    'Row Status', 'Job Type',
                    'Item No.', 'Item/Service Description', 'Manufacture',
                    'Quantity', 'Row Total',
                    'Remaining Open Quantity', 'Pending Amount',
                    'Sales Employee',
                    'Total available Stock', 'Dip warehouse stock',
                ]
                
                # Discount is optional
                optional_cols = ['Discount']

                # Excel upload only (as requested)
                df = pd.read_excel(excel_file)

                # Filter to only process HO and SD customers (customer code starts with "HO" or "SD")
                if 'Customer/Supplier No.' in df.columns:
                    df['Customer/Supplier No.'] = df['Customer/Supplier No.'].astype(str).str.strip().str.upper()
                    df = df[df['Customer/Supplier No.'].str.startswith(('HO', 'SD'), na=False)].reset_index(drop=True)

                    if len(df) == 0:
                        messages_list.append("No sales orders found with customer codes starting with 'HO' or 'SD'.")
                        return render(request, 'salesorders/upload_salesorders.html', {
                            'messages': messages_list
                        })

                missing = [c for c in required_cols if c not in df.columns]
                if missing:
                    messages_list.append(f"Missing columns: {', '.join(missing)}")
                else:
                    # Keep required cols + optional Discount and VAT Number columns if they exist
                    cols_to_keep = required_cols.copy()
                    if "Discount" in df.columns:
                        cols_to_keep.append("Discount")
                    if "VAT Number" in df.columns:
                        cols_to_keep.append("VAT Number")
                    df = df[cols_to_keep].copy()

                    # Normalize strings
                    def _clean_str_series(s: pd.Series) -> pd.Series:
                        s = s.astype("string")
                        s = s.fillna("")
                        s = s.str.strip()
                        # common Excel artifact when numeric IDs become floats
                        s = s.str.replace(r"\.0$", "", regex=True)
                        return s

                    df["so_number"] = _clean_str_series(df["Document Number"])
                    df["customer_code"] = _clean_str_series(df["Customer/Supplier No."])
                    df["customer_name"] = _clean_str_series(df["Customer/Supplier Name"])
                    df["bp_reference_no"] = _clean_str_series(df["BP Reference No."])
                    df["salesman_name"] = _clean_str_series(df["Sales Employee"])
                    df["row_status_norm"] = _clean_str_series(df["Row Status"]).str.upper()
                    df["item_no"] = _clean_str_series(df["Item No."])
                    df["description"] = _clean_str_series(df["Item/Service Description"])
                    df["job_type"] = _clean_str_series(df["Job Type"])
                    df["manufacture"] = _clean_str_series(df["Manufacture"])

                    # Dates
                    df["posting_date"] = pd.to_datetime(df["Posting Date"], errors="coerce", dayfirst=True).dt.date

                    # Numerics
                    def _num(col: str) -> pd.Series:
                        return pd.to_numeric(df[col], errors="coerce")

                    df["quantity_n"] = _num("Quantity").fillna(0)
                    df["row_total_n"] = _num("Row Total").fillna(0)
                    df["remaining_open_quantity_n"] = _num("Remaining Open Quantity")
                    df["pending_amount_n"] = _num("Pending Amount")
                    df["total_available_stock_n"] = _num("Total available Stock")
                    df["dip_warehouse_stock_n"] = _num("Dip warehouse stock")
                    
                    # Discount (optional column) - create before aggregation
                    if "Discount" in df.columns:
                        df["discount_n"] = _num("Discount").fillna(0)
                    else:
                        df["discount_n"] = pd.Series([0] * len(df), dtype=float)  # Create proper Series with zeros

                    df["is_open_line"] = df["row_status_norm"].isin(["OPEN", "O"])

                    # Assign line_no within each SO (1-based, stable order)
                    df["line_no"] = df.groupby("so_number", sort=False).cumcount() + 1

                    # Header aggregation
                    agg_dict = {
                        "posting_date": ("posting_date", "first"),
                        "customer_code": ("customer_code", "first"),
                        "customer_name": ("customer_name", "first"),
                        "bp_reference_no": ("bp_reference_no", "first"),
                        "salesman_name": ("salesman_name", "first"),
                        "discount_percentage": ("discount_n", "first"),  # Get discount from first row (same for all items in SO)
                        "pending_total": ("pending_amount_n", "sum"),
                        "row_total_sum": ("row_total_n", "sum"),
                        "has_open": ("is_open_line", "any"),
                    }
                    
                    # Add VAT Number if it exists in the Excel
                    if "VAT Number" in df.columns:
                        # Normalize VAT Number column (clean strings, handle NaN, remove .0 suffix)
                        df["vat_number_clean"] = _clean_str_series(df["VAT Number"])
                        agg_dict["vat_number"] = ("vat_number_clean", "first")
                    
                    header_df = (
                        df.groupby("so_number", dropna=False)
                        .agg(**agg_dict)
                        .reset_index()
                    )

                    # Convert to Decimal safely
                    def _dec2(x) -> Decimal:
                        try:
                            if x is None or (isinstance(x, float) and pd.isna(x)):
                                return Decimal("0.00")
                            return Decimal(str(x)).quantize(Decimal("0.01"))
                        except Exception:
                            return Decimal("0.00")

                    so_numbers = header_df["so_number"].tolist()

                    with transaction.atomic():
                        # Fetch existing orders by so_number
                        try:
                            existing_map = SAPSalesorder.objects.in_bulk(so_numbers, field_name="so_number")
                        except TypeError:
                            existing_map = {o.so_number: o for o in SAPSalesorder.objects.filter(so_number__in=so_numbers)}

                        to_create = []
                        to_update = []

                        for row in header_df.itertuples(index=False):
                            so_no = row.so_number
                            status_val = "O" if bool(row.has_open) else "C"
                            defaults = {
                                "posting_date": row.posting_date,
                                "customer_code": row.customer_code or "",
                                "customer_name": row.customer_name or "",
                                "bp_reference_no": row.bp_reference_no or "",
                                "salesman_name": row.salesman_name or "",
                                "discount_percentage": _dec2(row.discount_percentage),
                                "document_total": _dec2(row.pending_total),
                                "row_total_sum": _dec2(row.row_total_sum),
                                "status": status_val,
                            }
                            if status_val == "C":
                                defaults["approval_status"] = "SO Closed/Completed"
                            
                            # Add VAT Number if it exists in the row
                            if hasattr(row, 'vat_number') and row.vat_number:
                                vat_str = str(row.vat_number).strip()
                                # Remove "nan" string and empty values
                                if vat_str.lower() in ('nan', 'none', ''):
                                    defaults["vat_number"] = ""
                                else:
                                    # Remove .0 suffix if present
                                    if vat_str.endswith('.0'):
                                        vat_str = vat_str[:-2]
                                    defaults["vat_number"] = vat_str
                            else:
                                defaults["vat_number"] = ""

                            obj = existing_map.get(so_no)
                            if obj is None:
                                to_create.append(SAPSalesorder(so_number=so_no, **defaults))
                            else:
                                for k, v in defaults.items():
                                    setattr(obj, k, v)
                                to_update.append(obj)

                        if to_create:
                            SAPSalesorder.objects.bulk_create(to_create, batch_size=2000)
                        if to_update:
                            update_fields = [
                                "posting_date",
                                "customer_code",
                                "customer_name",
                                "bp_reference_no",
                                "salesman_name",
                                "discount_percentage",
                                "document_total",
                                "row_total_sum",
                                "status",
                                "approval_status",
                            ]
                            # Add vat_number if it exists in the Excel
                            if "VAT Number" in df.columns:
                                update_fields.append("vat_number")
                            
                            SAPSalesorder.objects.bulk_update(
                                to_update,
                                fields=update_fields,
                                batch_size=2000,
                            )

                        # Re-fetch ids for FK mapping (covers bulk_create id assignment variations)
                        order_id_map = dict(
                            SAPSalesorder.objects.filter(so_number__in=so_numbers).values_list("so_number", "id")
                        )

                        from collections import defaultdict
                        items_by_so = defaultdict(list)
                        for r in df.itertuples(index=False):
                            items_by_so[r.so_number].append({
                                'line_no': int(getattr(r, 'line_no', 1)),
                                'item_no': r.item_no or '',
                                'description': r.description or '',
                                'quantity': r.quantity_n,
                                'price': 0,
                                'row_total': r.row_total_n,
                                'row_status': r.row_status_norm or '',
                                'job_type': r.job_type or '',
                                'manufacture': r.manufacture or '',
                                'remaining_open_quantity': r.remaining_open_quantity_n,
                                'pending_amount': r.pending_amount_n,
                                'total_available_stock': r.total_available_stock_n,
                                'dip_warehouse_stock': r.dip_warehouse_stock_n,
                            })
                        upsert_salesorder_items(order_id_map, dict(items_by_so))

                    messages.success(
                        request,
                        f"Imported {len(so_numbers)} sales orders and {len(df)} lines successfully."
                    )
                    return redirect('salesorder_list')

            except Exception as e:
                messages_list.append(f"Error processing Excel file: {str(e)}")

    return render(request, 'salesorders/upload_salesorders.html', {
        'messages': messages_list
    })


# =====================
# Salesorder: API Sync
# =====================
@login_required
def sync_salesorders_from_api(request):
    """Sync sales orders from SAP API"""
    messages_list = []
    sync_stats = {
        'created': 0,
        'updated': 0,
        'closed': 0,
        'total_orders': 0,
        'total_items': 0,
        'api_calls': 0,
        'errors': []
    }

    if request.method == 'POST':
        days_back = int(request.POST.get('days_back', getattr(settings, 'SAP_SYNC_DAYS_BACK', 3)))
        specific_date = request.POST.get('specific_date', '').strip() or None
        docnum = request.POST.get('docnum', '').strip() or None

        sync_stats = sync_salesorders_core(days_back=days_back, specific_date=specific_date, docnum=docnum)

        if sync_stats['errors']:
            messages.error(request, f"Error syncing from API: {sync_stats['errors'][-1]}")
        elif sync_stats['total_orders'] == 0:
            messages.warning(request, "No sales orders found.")
        else:
            messages.success(
                request,
                f"Synced {sync_stats['total_orders']} sales orders: "
                f"{sync_stats['created']} created, {sync_stats['updated']} updated, "
                f"{sync_stats['closed']} closed. Total items: {sync_stats['total_items']}."
            )
            return redirect('salesorder_list')

    return render(request, 'salesorders/upload_salesorders.html', {
        'messages': messages_list,
        'sync_stats': sync_stats
    })


# =====================
# Salesorder: Upload NFRef Excel (one-time update)
# =====================
@login_required
def upload_nfref_excel(request):
    """Upload Excel file to bulk-update NFRef on existing sales orders."""
    if request.method != 'POST':
        return render(request, 'salesorders/upload_nfref_excel.html', {})
    
    excel_file = request.FILES.get('file')
    if not excel_file:
        messages.error(request, 'Please select an Excel file.')
        return redirect('upload_nfref_excel')
    
    if not excel_file.name.lower().endswith(('.xlsx', '.xls')):
        messages.error(request, 'File must be Excel (.xlsx or .xls).')
        return redirect('upload_nfref_excel')
    
    try:
        df = pd.read_excel(excel_file, header=0)
    except Exception as e:
        messages.error(request, f'Could not read Excel file: {str(e)}')
        return redirect('upload_nfref_excel')
    
    # Auto-detect columns
    so_column = None
    for col in ['so_number', 'so number', 'so', 'document number', 'docnum']:
        if col in [c.lower() for c in df.columns]:
            so_column = [c for c in df.columns if c.lower() == col][0]
            break
    if not so_column:
        so_column = df.columns[0]
    
    nfref_column = None
    for col in ['nfref', 'nf_ref', 'nf ref', 'quotation reference']:
        if col in [c.lower() for c in df.columns]:
            nfref_column = [c for c in df.columns if c.lower() == col][0]
            break
    if not nfref_column and len(df.columns) > 1:
        nfref_column = df.columns[1]
    
    if not nfref_column:
        messages.error(request, 'Could not find NFRef column. Use headers: SO number, NFRef')
        return redirect('upload_nfref_excel')
    
    updates = []
    not_found = []
    for idx, row in df.iterrows():
        so_number = str(row[so_column]).strip() if pd.notna(row[so_column]) else None
        nf_ref = str(row[nfref_column]).strip() if pd.notna(row[nfref_column]) else None
        if not so_number or so_number.lower() in ['nan', 'none', '']:
            continue
        if not nf_ref or nf_ref.lower() in ['nan', 'none', '']:
            continue
        try:
            so = SAPSalesorder.objects.get(so_number=so_number)
            updates.append({'so': so, 'nf_ref': nf_ref})
        except SAPSalesorder.DoesNotExist:
            not_found.append(so_number)
        except SAPSalesorder.MultipleObjectsReturned:
            not_found.append(so_number)
    
    updated_count = 0
    if updates:
        with transaction.atomic():
            for u in updates:
                u['so'].nf_ref = u['nf_ref']
                u['so'].save(update_fields=['nf_ref'])
                updated_count += 1
    
    messages.success(
        request,
        f'Updated NFRef for {updated_count} sales order(s). '
        + (f'{len(not_found)} SO number(s) not found in database.' if not_found else '')
    )
    return redirect('upload_nfref_excel')


# =====================
# Salesorder: API Sync Receive (from PC script)
# =====================
from django.views.decorators.csrf import csrf_exempt

@csrf_exempt
@require_POST
def sync_salesorders_api_receive(request):
    """
    Receive sales orders data from PC script via HTTP API
    This endpoint is called by the PC sync script
    """
    from django.http import JsonResponse
    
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
        
        orders = data.get('orders', [])
        api_so_numbers = data.get('api_so_numbers', [])
        
        if not orders:
            return JsonResponse({
                'success': False,
                'error': 'No orders provided'
            })
        
        # Process orders (reuse existing sync logic)
        stats = {
            'created': 0,
            'updated': 0,
            'closed': 0,
            'total_items': 0
        }
        
        so_numbers = [m['so_number'] for m in orders if m.get('so_number')]
        api_so_numbers_set = set(api_so_numbers)
        
        with transaction.atomic():
            # Fetch existing orders
            try:
                existing_map = {o.so_number: o for o in SAPSalesorder.objects.filter(so_number__in=so_numbers)}
            except Exception:
                existing_map = {}
            
            to_create = []
            to_update = []
            
            def _dec2(x) -> Decimal:
                try:
                    if x is None or (isinstance(x, float) and pd.isna(x)):
                        return Decimal("0.00")
                    return Decimal(str(x)).quantize(Decimal("0.01"))
                except Exception:
                    return Decimal("0.00")
            
            # Process each mapped order
            for mapped in orders:
                so_no = mapped.get('so_number')
                if not so_no:
                    continue
                
                # Parse posting_date if it's a string
                posting_date = mapped.get('posting_date')
                if isinstance(posting_date, str):
                    try:
                        posting_date = datetime.strptime(posting_date, '%Y-%m-%d').date()
                    except (ValueError, TypeError):
                        posting_date = None
                elif posting_date and hasattr(posting_date, 'date'):
                    posting_date = posting_date.date() if hasattr(posting_date, 'date') else posting_date

                # Parse SAP PI LPO date (U_Lpdate) if it's a string
                sap_pi_lpo_date = mapped.get('sap_pi_lpo_date')
                if isinstance(sap_pi_lpo_date, str):
                    try:
                        sap_pi_lpo_date = datetime.strptime(sap_pi_lpo_date, '%Y-%m-%d').date()
                    except (ValueError, TypeError):
                        sap_pi_lpo_date = None
                elif sap_pi_lpo_date and hasattr(sap_pi_lpo_date, 'date'):
                    sap_pi_lpo_date = sap_pi_lpo_date.date() if hasattr(sap_pi_lpo_date, 'date') else sap_pi_lpo_date
                
                status_val = mapped.get('status', 'C')
                defaults = {
                    "posting_date": posting_date,
                    "customer_code": mapped.get('customer_code', ''),
                    "customer_name": mapped.get('customer_name', ''),
                    "bp_reference_no": mapped.get('bp_reference_no', ''),
                    "salesman_name": mapped.get('salesman_name', ''),
                    "discount_percentage": _dec2(mapped.get('discount_percentage', 0)),  # Exact value from API
                    "document_total": _dec2(mapped.get('document_total', 0)),
                    "row_total_sum": _dec2(mapped.get('row_total_sum', 0)),
                    "status": status_val,
                    "vat_number": mapped.get('vat_number', '') or '',  # VAT Number from BusinessPartner.FederalTaxID
                    "customer_address": mapped.get('customer_address', '') or '',  # Address from main API response
                    "customer_phone": mapped.get('customer_phone', '') or '',  # Phone1 from BusinessPartner
                    "closing_remarks": mapped.get('closing_remarks', '') or '',  # ClosingRemarks from API
                    "sap_remarks": mapped.get('sap_remarks', '') or '',  # Comments from API (SAP Remarks)
                    "is_sap_pi": mapped.get('is_sap_pi', False),  # True if U_PROFORMAINVOICE=Y
                    "nf_ref": mapped.get('nf_ref', '') or '',  # NFRef from TaxExtension
                }
                
                # Add last_synced_at only if field exists in model (after migration)
                if 'last_synced_at' in [f.name for f in SAPSalesorder._meta.get_fields()]:
                    defaults["last_synced_at"] = datetime.now()
                # When status is Closed, set approval_status to SO Closed/Completed
                if status_val in ('C', 'CLOSED'):
                    defaults["approval_status"] = 'SO Closed/Completed'
                
                if mapped.get('internal_number'):
                    defaults["internal_number"] = mapped.get('internal_number')
                
                obj = existing_map.get(so_no)
                if obj is None:
                    to_create.append(SAPSalesorder(so_number=so_no, **defaults))
                    stats['created'] += 1
                else:
                    for k, v in defaults.items():
                        setattr(obj, k, v)
                    to_update.append(obj)
                    stats['updated'] += 1
            
            # Bulk create/update (optimized batch sizes for better performance)
            if to_create:
                SAPSalesorder.objects.bulk_create(to_create, batch_size=5000)
            
            if to_update:
                update_fields = [
                    "posting_date", "customer_code", "customer_name", "bp_reference_no",
                    "salesman_name", "discount_percentage", "document_total", "row_total_sum",
                    "status", "vat_number", "customer_address", "customer_phone", "closing_remarks", "sap_remarks", "internal_number", "is_sap_pi", "nf_ref", "approval_status"
                ]
                # Add last_synced_at only if field exists in model (after migration)
                if 'last_synced_at' in [f.name for f in SAPSalesorder._meta.get_fields()]:
                    update_fields.append("last_synced_at")
                    # Update last_synced_at for all objects being updated
                    for obj in to_update:
                        obj.last_synced_at = datetime.now()
                
                SAPSalesorder.objects.bulk_update(to_update, fields=update_fields, batch_size=5000)
            
            # Re-fetch ids for FK mapping
            order_id_map = dict(
                SAPSalesorder.objects.filter(so_number__in=so_numbers).values_list("so_number", "id")
            )
            
            items_by_so = {}
            for mapped in orders:
                so_no = mapped.get('so_number')
                if so_no:
                    items_by_so[so_no] = mapped.get('items', [])
            upsert_salesorder_items(order_id_map, items_by_so)
            
            stats['total_items'] = sum(len(m.get('items', [])) for m in orders)
            
            # Close missing orders
            previously_open_orders = SAPSalesorder.objects.filter(
                status__in=['O', 'OPEN'],
                so_number__isnull=False
            ).exclude(so_number__in=api_so_numbers_set)
            
            closed_count = 0
            for order in previously_open_orders:
                order.status = 'C'
                order.approval_status = 'SO Closed/Completed'
                order.save(update_fields=['status', 'approval_status'])
                
                SAPSalesorderItem.objects.filter(salesorder=order).update(
                    row_status='C',
                    remaining_open_quantity=Decimal('0'),
                    pending_amount=Decimal('0')
                )
                closed_count += 1
            
            stats['closed'] = closed_count
            
            # Create/Update SAP PIs for orders where is_sap_pi=True
            from so.models import SAPProformaInvoice, SAPProformaInvoiceLine
            stats['sap_pis_created'] = 0
            stats['sap_pis_updated'] = 0
            
            for mapped in orders:
                so_no = mapped.get('so_number')
                is_sap_pi = mapped.get('is_sap_pi', False)
                sap_pi_lpo_date = mapped.get('sap_pi_lpo_date')
                
                if not is_sap_pi or not so_no:
                    continue
                
                try:
                    salesorder = SAPSalesorder.objects.get(so_number=so_no)
                    
                    # SAP PI numbering requirement: use the SAME number as the Sales Order.
                    # Backwards-compat: if an old "-SAP" PI exists, rename it to the SO number.
                    desired_pi_number = f"{so_no}"
                    legacy_pi_number = f"{so_no}-SAP"
                    
                    # Check if SAP PI already exists (new or legacy number)
                    sap_pi = SAPProformaInvoice.objects.filter(pi_number=desired_pi_number).first()
                    created = False
                    if sap_pi is None:
                        sap_pi = SAPProformaInvoice.objects.filter(pi_number=legacy_pi_number).first()
                        if sap_pi is not None:
                            if not SAPProformaInvoice.objects.filter(pi_number=desired_pi_number).exists():
                                sap_pi.pi_number = desired_pi_number
                                sap_pi.save(update_fields=["pi_number"])
                    if sap_pi is None:
                        # Use closing_remarks from salesorder if available
                        remarks = salesorder.closing_remarks if salesorder.closing_remarks else ''
                        sap_pi = SAPProformaInvoice.objects.create(
                            pi_number=desired_pi_number,
                            salesorder=salesorder,
                            sequence=0,  # SAP PIs use sequence 0
                            status='ACTIVE',  # Keep PI status as ACTIVE (SO status shown in UI)
                            is_sap_pi=True,
                            pi_date=salesorder.posting_date,  # Use SO date for SAP PI
                            lpo_date=sap_pi_lpo_date,
                            remarks=remarks,  # Use closing_remarks from salesorder
                        )
                        created = True
                        stats['sap_pis_created'] += 1
                    
                    if not created:
                        # Update existing SAP PI (don't change status - SO status shown in UI)
                        sap_pi.salesorder = salesorder
                        sap_pi.is_sap_pi = True
                        sap_pi.pi_date = salesorder.posting_date  # Always sync PI date with SO date
                        if sap_pi_lpo_date:
                            sap_pi.lpo_date = sap_pi_lpo_date
                        # Update remarks from salesorder closing_remarks if available
                        if salesorder.closing_remarks:
                            sap_pi.remarks = salesorder.closing_remarks
                        sap_pi.save()
                        stats['sap_pis_updated'] += 1
                    
                    # Delete existing lines and recreate from SO items
                    sap_pi.lines.all().delete()
                    
                    # Create PI lines from all SO items
                    so_items = salesorder.items.all().order_by('line_no')
                    pi_lines_to_create = []
                    
                    for so_item in so_items:
                        pi_lines_to_create.append(
                            SAPProformaInvoiceLine(
                                pi=sap_pi,
                                so_item=so_item,
                                so_number=so_no,
                                line_no=so_item.line_no,
                                item_no=so_item.item_no or '',
                                description=so_item.description or '',
                                manufacture=so_item.manufacture or '',
                                job_type=so_item.job_type or '',
                                quantity=so_item.quantity or Decimal('0'),
                            )
                        )
                    
                    if pi_lines_to_create:
                        SAPProformaInvoiceLine.objects.bulk_create(pi_lines_to_create, batch_size=1000)
                    
                except SAPSalesorder.DoesNotExist:
                    logger.warning(f"Salesorder {so_no} not found when creating SAP PI")
                    continue
                except Exception as e:
                    logger.error(f"Error creating SAP PI for {so_no}: {e}")
                    continue
        
        # Update Customer model with address and phone from API (outside atomic block to avoid transaction issues)
        from so.models import Customer
        for mapped in orders:
            customer_code = mapped.get('customer_code', '').strip()
            customer_address = mapped.get('customer_address', '').strip()
            customer_phone = mapped.get('customer_phone', '').strip()
            
            if customer_code:
                try:
                    # Truncate phone to max 50 chars (safety check - until migration is run, also check for old 15 char limit)
                    if customer_phone:
                        # Check current field max_length from database
                        max_phone_len = Customer._meta.get_field('phone_number').max_length
                        if len(customer_phone) > max_phone_len:
                            customer_phone = customer_phone[:max_phone_len]
                            logger.warning(f"Truncated phone number for customer {customer_code} to {max_phone_len} chars")
                    
                    customer, created = Customer.objects.get_or_create(
                        customer_code=customer_code,
                        defaults={'customer_name': mapped.get('customer_name', '').strip() or customer_code}
                    )
                    # Update address and phone if provided
                    if customer_address:
                        customer.address = customer_address
                    if customer_phone:
                        customer.phone_number = customer_phone
                    # Update VAT number if provided
                    vat_num = mapped.get('vat_number', '').strip()
                    if vat_num:
                        customer.vat_number = vat_num
                    customer.save()
                except Exception as e:
                    logger.warning(f"Error updating Customer {customer_code}: {e}")
        
        return JsonResponse({
            'success': True,
            'stats': stats,
            'message': f'Synced {len(orders)} orders successfully'
        })
        
    except Exception as e:
        logger.exception('Error in sync_salesorders_api_receive')
        import traceback
        error_details = traceback.format_exc()
        logger.error(f"Full error traceback: {error_details}")
        return JsonResponse({
            'success': False,
            'error': str(e),
            'error_type': type(e).__name__
        }, status=500)


# =====================
# Salesorder: List
# =====================
def _salesorder_list_parse_date(s):
    if not s:
        return None
    try:
        if len(s) == 7:
            return datetime.strptime(s + '-01', '%Y-%m-%d').date()
        return datetime.strptime(s, '%Y-%m-%d').date()
    except ValueError:
        return None


def _salesorder_store_others_q() -> Q:
    """Retail/export salesmen → Others store (same rule as SAP AR invoices)."""
    return Q(salesman_name__istartswith='R.') | Q(salesman_name__istartswith='E.')


def _apply_salesorder_store_filter(qs, store_filter: str):
    sf = (store_filter or '').strip()
    if sf == 'Others':
        return qs.filter(_salesorder_store_others_q())
    if sf == 'HO':
        return qs.exclude(_salesorder_store_others_q())
    return qs


def _salesorder_list_filtered_qs(request, *, include_pending_annotation=True):
    """
    Shared filters for sales order list + AJAX search + deferred stats.
    When include_pending_annotation is False (stats endpoint), skip per-row Sum(items)
    so global aggregates stay a single clean Sum join.
    """
    store_filter = request.GET.get('store', '').strip()
    qs = SAPSalesorder.objects.all().filter(salesman_scope_q_salesorder(request.user))
    qs = _apply_salesorder_store_filter(qs, store_filter)
    open_items_sq = SAPSalesorderItem.objects.filter(salesorder=OuterRef("pk")).filter(_open_row_status_q())
    ann = dict(
        has_open=Exists(open_items_sq),
        display_status=Case(
            When(has_open=True, then=Value("O")),
            default=Value("C"),
            output_field=CharField(),
        ),
    )
    if include_pending_annotation:
        ann['pending_total'] = Coalesce(
            Sum('items__pending_amount'),
            Value(0, output_field=DecimalField()),
        )
    qs = qs.annotate(**ann)

    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    status = request.GET.get('status', '').strip()
    total_range = request.GET.get('total', '').strip()
    remarks_filter = request.GET.get('remarks', '').strip()
    approval_status_filter = request.GET.get('approval_status', '').strip()

    is_admin = hasattr(request.user, 'role') and request.user.role and getattr(request.user.role, 'role', None) == 'Admin'
    valid_approval_statuses = [c[0] for c in APPROVAL_STATUS_CHOICES]
    if approval_status_filter in valid_approval_statuses:
        qs = qs.filter(approval_status=approval_status_filter)

    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            qs = qs.filter(salesman_name__in=clean_salesmen)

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

    firm_filter_list = [f.strip() for f in request.GET.getlist('firm') if f.strip()]
    if firm_filter_list:
        q_firm = Q()
        for f in firm_filter_list:
            q_firm |= (
                Q(brand__icontains=f)
                | Q(items__description__icontains=f)
                | Q(items__manufacture__icontains=f)
            )
        qs = qs.filter(q_firm).distinct()

    if q:
        if q.isdigit():
            qs = qs.filter(
                Q(so_number__istartswith=q) |
                Q(bp_reference_no__icontains=q)
            )
        elif len(q) < 3:
            qs = qs.filter(
                Q(customer_name__istartswith=q) |
                Q(salesman_name__istartswith=q) |
                Q(bp_reference_no__istartswith=q)
            )
        else:
            qs = qs.filter(
                Q(so_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(salesman_name__icontains=q) |
                Q(bp_reference_no__icontains=q)
            )

    if status:
        s = status.strip().upper()
        if s in ("OPEN", "O"):
            qs = qs.filter(has_open=True)
        elif s in ("CLOSED", "C"):
            qs = qs.filter(has_open=False)
        else:
            qs = qs.filter(status__iexact=status)

    qs_for_years = qs.all()
    start_date = _salesorder_list_parse_date(start)
    end_date = _salesorder_list_parse_date(end)
    if start_date:
        qs = qs.filter(posting_date__gte=start_date)
    if end_date:
        qs = qs.filter(posting_date__lte=end_date)

    meta = {
        'q': q,
        'salesmen_filter': salesmen_filter,
        'start': start,
        'end': end,
        'status': status,
        'total_range': total_range,
        'remarks_filter': remarks_filter,
        'approval_status_filter': approval_status_filter,
        'store_filter': store_filter,
        'is_admin': is_admin,
        'firm_selected': request.GET.getlist('firm'),
    }
    return qs, qs_for_years, meta


@login_required
def salesorder_list_stats(request):
    """Deferred pending-total aggregates for the list stats bar (same filters as list)."""
    qs, qs_for_years, _meta = _salesorder_list_filtered_qs(request, include_pending_annotation=False)
    grand_total_agg = qs.aggregate(
        total=Coalesce(Sum('items__pending_amount'), Value(0, output_field=DecimalField())),
    )
    yearly_agg = qs_for_years.aggregate(
        total_2025=Coalesce(Sum('items__pending_amount', filter=Q(posting_date__year=2025)), Value(0, output_field=DecimalField())),
        total_2026=Coalesce(Sum('items__pending_amount', filter=Q(posting_date__year=2026)), Value(0, output_field=DecimalField())),
    )
    return JsonResponse({
        'total_value': float(grand_total_agg['total'] or 0),
        'total_2025': float(yearly_agg['total_2025'] or 0),
        'total_2026': float(yearly_agg['total_2026'] or 0),
    })


@login_required
def salesorder_list(request):
    qs, _qs_for_years, meta = _salesorder_list_filtered_qs(request, include_pending_annotation=True)

    qs = qs.order_by('-posting_date', '-so_number')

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
        SAPSalesorder.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )

    so_scope = SAPSalesorder.objects.filter(salesman_scope_q_salesorder(request.user))
    # Header `brand` is often empty; line `manufacture` and Items.item_firm (via item_no) carry firms.
    firm_chunks = []
    firm_chunks.extend(
        so_scope.exclude(brand__isnull=True)
        .exclude(brand='')
        .values_list('brand', flat=True)
    )
    line_qs = SAPSalesorderItem.objects.filter(salesorder__in=so_scope)
    firm_chunks.extend(
        line_qs.exclude(manufacture__isnull=True)
        .exclude(manufacture='')
        .values_list('manufacture', flat=True)
        .distinct()
    )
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

    return render(request, 'salesorders/salesorder_list.html', {
        'page_obj': page_obj,
        'total_count': paginator.count,
        'salesmen': salesmen,
        'firm_choices': firm_choices,
        'filters': {
            'q': meta['q'],
            'salesmen_filter': meta['salesmen_filter'],
            'status': meta['status'],
            'start': meta['start'],
            'end': meta['end'],
            'page_size': page_size,
            'total': meta['total_range'],
            'remarks': meta['remarks_filter'],
            'approval_status': meta['approval_status_filter'],
            'firm_selected': meta['firm_selected'],
            'store': meta['store_filter'],
        },
        'is_admin': meta['is_admin'],
    })


def _compute_revised_margin_from_items(items, discount_percentage_exact, total_cost):
    """Document-level revised margin: effective unit = revised_price or line unit_price; same header discount % as order."""
    discount_percentage_exact = discount_percentage_exact or Decimal("0.00")
    has_any_revised_price = any(it.revised_price is not None for it in items)
    revised_subtotal = Decimal("0.00")
    for it in items:
        if it.revised_price is not None:
            eff = (it.revised_price or Decimal("0")).quantize(Decimal("0.01"))
        else:
            eff = it.unit_price or Decimal("0")
        qty_val = it.quantity or Decimal("0")
        revised_subtotal += (eff * qty_val).quantize(Decimal("0.01"))
    revised_discount_amount = (
        (revised_subtotal * discount_percentage_exact / 100).quantize(Decimal("0.01"))
        if revised_subtotal
        else Decimal("0.00")
    )
    revised_total_before_tax = (revised_subtotal - revised_discount_amount).quantize(Decimal("0.01"))
    total_revised_margin = (revised_total_before_tax - total_cost).quantize(Decimal("0.01"))
    revised_margin_percent = (
        (total_revised_margin / revised_total_before_tax * 100).quantize(Decimal("0.01"))
        if revised_total_before_tax and revised_total_before_tax > 0
        else Decimal("0.00")
    )
    return has_any_revised_price, total_revised_margin, revised_margin_percent


def _items_fresh_with_unit_price_and_cost_for_margin(salesorder):
    """Reload SO lines from DB and attach unit_price + item_cost (for AJAX margin refresh)."""
    from so.models import Items

    items = list(
        SAPSalesorderItem.objects.filter(salesorder=salesorder).order_by("line_no", "id")
    )
    item_codes = [it.item_no for it in items if it.item_no]
    stock_lookup = {}
    if item_codes:
        for row in Items.objects.filter(item_code__in=item_codes).only("item_code", "item_cost"):
            stock_lookup[row.item_code] = Decimal(str(row.item_cost or 0))
    for it in items:
        qty = it.quantity or Decimal("0")
        row_total = it.row_total or Decimal("0")
        if qty and qty != 0:
            it.unit_price = (row_total / qty).quantize(Decimal("0.01"))
        else:
            it.unit_price = Decimal("0.00")
        it.item_cost = stock_lookup.get(it.item_no, Decimal("0")) if it.item_no else Decimal("0")
    return items


@login_required
def salesorder_detail(request, so_number):
    salesorder = get_object_or_404(
        SAPSalesorder.objects.select_related('approval_updated_by'),
        so_number=so_number
    )

    # Enforce scope for non-staff users; manager username can view any SO
    if not (request.user.is_superuser or request.user.is_staff or (request.user.username or '').strip().lower() == 'manager'):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")

    # Get items
    items = salesorder.items.all().order_by('line_no', 'id')

    # Get PI allocations
    allocated = _get_allocated_quantities(so_number)

    # Get existing PIs
    pis = salesorder.proforma_invoices.all().order_by('-sequence')

    # Derive header status from line Row Status (Open if any Open/O).
    # Also auto-correct stored header status if it's out of sync.
    any_open = items.filter(_open_row_status_q()).exists()
    derived_status = "O" if any_open else "C"
    if (salesorder.status or "").strip().upper() not in (derived_status, "OPEN", "CLOSED"):
        salesorder.status = derived_status
        salesorder.save(update_fields=["status"])

    # Normalize status label for UI
    status_raw = (salesorder.status or "").strip()
    status_key = status_raw.upper()
    if status_key in ("O", "OPEN"):
        status_label = "Open"
    elif status_key in ("C", "CLOSED"):
        status_label = "Closed"
    else:
        status_label = status_raw or "—"

    # Totals
    # Pending Total = Sum of OpenAmount (pending_amount) from all items
    pending_total = items.aggregate(
        total=Coalesce(Sum("pending_amount"), Value(0, output_field=DecimalField()))
    )["total"] or Decimal("0.00")
    
    row_total_sum = getattr(salesorder, "row_total_sum", None)
    row_total_calc_sum = Decimal("0")

    # Batch load live stock and cost from Items model (for all item_no values)
    from so.models import Items
    item_codes = [it.item_no for it in items if it.item_no]
    stock_lookup = {}
    if item_codes:
        for item in Items.objects.filter(item_code__in=item_codes).only(
            'item_code', 'total_available_stock', 'dip_warehouse_stock', 'item_cost', 'item_price', 'item_firm'
        ):
            stock_lookup[item.item_code] = {
                'total_available_stock': item.total_available_stock or Decimal("0"),
                'dip_warehouse_stock': item.dip_warehouse_stock or Decimal("0"),
                'item_cost': Decimal(str(item.item_cost or 0)),
                'item_price': Decimal(str(item.item_price or 0)),
                'item_firm': item.item_firm or '',
            }

    # Attach derived unit price, live stock, cost, margin, and PI allocation info for templates
    for it in items:
        qty = it.quantity or Decimal("0")
        row_total = it.row_total or Decimal("0")
        if qty and qty != 0:
            it.unit_price = (row_total / qty).quantize(Decimal("0.01"))
        else:
            it.unit_price = Decimal("0.00")

        row_total_calc_sum += row_total
        
        # Live stock from Items model (overrides stored values)
        stock_data = stock_lookup.get(it.item_no, {})
        it.total_available_stock = stock_data.get('total_available_stock', Decimal("0"))
        it.dip_warehouse_stock = stock_data.get('dip_warehouse_stock', Decimal("0"))
        # Item master list / min selling price (Items.item_price)
        it.min_selling_price = stock_data.get("item_price")

        # Cost and margin from ItemMaster (for Admin)
        it.item_cost = stock_data.get('item_cost', Decimal("0"))
        unit_price_val = it.unit_price or Decimal("0")
        if unit_price_val and unit_price_val > 0:
            cost_val = it.item_cost or Decimal("0")
            it.margin_pct = ((unit_price_val - cost_val) / unit_price_val * 100).quantize(Decimal("0.01"))
        else:
            it.margin_pct = Decimal("0.00")

        # Effective unit for revised-margin totals: explicit revised_price else SAP line unit
        if it.revised_price is not None:
            it.effective_unit_for_margin = (it.revised_price or Decimal("0")).quantize(Decimal("0.01"))
        else:
            it.effective_unit_for_margin = unit_price_val

        # Attach PI allocation info (using item ID for accurate matching)
        it.pi_allocated_qty = allocated.get(it.id, Decimal("0"))
        it.pi_remaining_qty = max(Decimal("0"), qty - it.pi_allocated_qty)

    # Fetch brand margins and set req_margin per item (Admin column)
    try:
        from so.brand_margins_service import fetch_brand_margins, _get_required_margin
        brand_margins = fetch_brand_margins()
        if brand_margins:
            for it in items:
                stock_data = stock_lookup.get(it.item_no, {})
                manufacture = (it.manufacture or '').strip() or stock_data.get('item_firm', '')
                it.req_margin = Decimal(str(_get_required_margin(manufacture, brand_margins)))
                cost_val = getattr(it, 'item_cost', None) or Decimal("0")
                eff = getattr(it, 'effective_unit_for_margin', None) or (it.unit_price or Decimal("0"))
                margin_pct_for_req = (
                    ((eff - cost_val) / eff * 100).quantize(Decimal("0.01"))
                    if eff and eff > 0
                    else Decimal("0.00")
                )
                it.margin_below_req = it.req_margin is not None and margin_pct_for_req < it.req_margin
        else:
            for it in items:
                it.req_margin = None
                it.margin_below_req = False
    except Exception:
        for it in items:
            it.req_margin = None
            it.margin_below_req = False

    if row_total_sum is None:
        row_total_sum = row_total_calc_sum

    # Use values from API if available, otherwise calculate
    # Subtotal = row_total_sum (sum of all line totals)
    subtotal = row_total_sum or Decimal("0.00")
    
    # Discount: Use from API if available, otherwise calculate
    # For API data: discount_percentage is exact value, but we display rounded to 1 decimal
    discount_percentage_exact = salesorder.discount_percentage or Decimal("0.00")
    discount_percentage_display = round(float(discount_percentage_exact), 1)  # Round to 1 decimal for display
    
    # Use TotalDiscount from API directly (if we had it stored), otherwise calculate from percentage
    # For now, calculate from percentage (we'll store TotalDiscount from API in future if needed)
    discount_amount = (subtotal * discount_percentage_exact / 100).quantize(Decimal("0.01")) if subtotal is not None else Decimal("0.00")
    total_before_tax = (subtotal - discount_amount).quantize(Decimal("0.01")) if subtotal is not None else Decimal("0.00")
    
    # VAT: Use VatSum from API directly (if we had it stored), otherwise calculate at 5%
    # For now, calculate at 5% (we'll store VatSum from API in future if needed)
    vat_rate = Decimal("0.05")
    vat_amount = (total_before_tax * vat_rate).quantize(Decimal("0.01")) if total_before_tax is not None else Decimal("0.00")
    
    # Grand Total calculation: Subtotal - TotalDiscount + VatSum
    # Formula: Grand Total = Subtotal - Discount + VAT
    grand_total = (subtotal - discount_amount + vat_amount).quantize(Decimal("0.01"))
    
    # Pending Total = sum of OpenAmount (already stored in document_total from API sync)
    # This represents the open/pending amount, not the full document total
    
    # Calculate Total PI Amount (sum of all active PI line totals)
    total_pi_amount = Decimal("0.00")
    if pis.exists():
        for pi in pis.filter(status='ACTIVE'):
            for pi_line in pi.lines.all():
                so_item = pi_line.so_item
                if so_item:
                    # Calculate unit price from SO item
                    qty_so = so_item.quantity or Decimal("0")
                    row_total_so = so_item.row_total or Decimal("0")
                    if qty_so and qty_so != 0:
                        unit_price_pi = (row_total_so / qty_so).quantize(Decimal("0.01"))
                    else:
                        unit_price_pi = Decimal("0.00")
                    # PI line total = unit_price * PI quantity
                    pi_line_total = (unit_price_pi * pi_line.quantity).quantize(Decimal("0.01"))
                    total_pi_amount += pi_line_total
    
    # Balance Amount = Row Total Sum - Total PI Amount
    balance_amount = (row_total_sum - total_pi_amount).quantize(Decimal("0.01")) if row_total_sum is not None else Decimal("0.00")

    # Admin-only: Customer Finance Summary and approval status
    # Manager username sees everything Admin sees (cost, margin, remarks, Send buttons, etc.)
    _is_manager = (request.user.username or '').strip().lower() == 'manager'
    is_admin = _is_manager or (hasattr(request.user, 'role') and request.user.role and getattr(request.user.role, 'role', None) == 'Admin')
    is_salesman = hasattr(request.user, 'role') and request.user.role and getattr(request.user.role, 'role', None) == 'Salesman'
    can_edit_remarks = is_admin

    # Admin-only: Total cost, total margin, margin % (like SAP Quotation)
    total_cost = Decimal("0.00")
    total_margin = Decimal("0.00")
    margin_percent = Decimal("0.00")
    has_zero_cost_items = False
    if is_admin and items:
        for it in items:
            cost_val = getattr(it, 'item_cost', None) or Decimal("0")
            qty_val = it.quantity or Decimal("0")
            total_cost += (cost_val * qty_val).quantize(Decimal("0.01"))
            if cost_val == 0:
                has_zero_cost_items = True
        total_sales = total_before_tax or Decimal("0.00")
        total_margin = (total_sales - total_cost).quantize(Decimal("0.01"))
        margin_percent = (total_margin / total_sales * 100).quantize(Decimal("0.01")) if total_sales and total_sales > 0 else Decimal("0.00")

        has_any_revised_price, total_revised_margin, revised_margin_percent = _compute_revised_margin_from_items(
            items, discount_percentage_exact, total_cost
        )
    else:
        has_any_revised_price = False
        total_revised_margin = Decimal("0.00")
        revised_margin_percent = Decimal("0.00")
    # Approved and Rejected are only for username 'manager'; others see all except those two
    MANAGER_ONLY_STATUSES = ('Approved', 'Rejected')
    if request.user.username == 'manager':
        approval_status_choices = APPROVAL_STATUS_CHOICES
    else:
        approval_status_choices = [c for c in APPROVAL_STATUS_CHOICES if c[0] not in MANAGER_ONLY_STATUSES]
        if salesorder.approval_status in MANAGER_ONLY_STATUSES:
            approval_status_choices = [(salesorder.approval_status, salesorder.approval_status)] + approval_status_choices
    # Finance gate: options manager/MD cannot pick until finance approves (server also enforces)
    finance_gate_active = finance_gate_applies(salesorder)
    finance_blocked_statuses = (
        [s for s in FINANCE_GATED_STATUSES if s != salesorder.approval_status]
        if finance_gate_active and salesorder.finance_status != 'Approved' else []
    )
    monthly_pending_data = []
    credit_limit = Decimal("0")
    payment_terms = ""
    has_over_limit = False
    current_month_receivables = Decimal("0")
    balance_outstanding = Decimal("0")
    pending_total_without = Decimal("0")
    old_months = Decimal("0")
    pending_total_with_order = grand_total

    if (is_admin or is_salesman) and salesorder.customer_code:
        customer = Customer.objects.filter(customer_code=salesorder.customer_code).first()
        if customer:
            credit_limit = Decimal(str(customer.credit_limit or 0))
            payment_terms = customer.credit_days or ""
            current_month_receivables = Decimal(str(customer.pdc_received or 0))
            balance_outstanding = Decimal(str(customer.total_outstanding or 0))
            pending_total_without = Decimal(str(customer.total_outstanding_with_pdc or 0))
            old_months = Decimal(str(customer.old_months_pending or 0))
            pending_total_with_order = (pending_total_without + grand_total).quantize(Decimal("0.01"))
            has_over_limit = credit_limit > 0 and pending_total_with_order > credit_limit

            last_six = get_last_six_months()
            for month_abbr, field in last_six:
                monthly_pending_data.append({
                    'month_abbr': month_abbr,
                    'pending_total': getattr(customer, field, 0.0),
                })
            monthly_pending_data.append({'month_abbr': '6+ mo', 'pending_total': float(old_months)})
            while len(monthly_pending_data) < 12:
                monthly_pending_data.append({'month_abbr': '', 'pending_total': 0.0})

    context = {
        'salesorder': salesorder,
        'items': items,
        'pis': pis,
        'status_label': status_label,
        'pending_total': pending_total,
        'row_total_sum': row_total_sum,
        'subtotal': subtotal,
        'discount_percentage': discount_percentage_display,  # Display rounded to 1 decimal
        'discount_percentage_exact': discount_percentage_exact,  # Exact value for calculations
        'discount_amount': discount_amount,
        'total_before_tax': total_before_tax,
        'vat_amount': vat_amount,
        'grand_total': grand_total,
        'total_pi_amount': total_pi_amount,
        'balance_amount': balance_amount,
        'is_admin': is_admin,
        'is_salesman': is_salesman,
        'approval_status_choices': approval_status_choices,
        'finance_gate_active': finance_gate_active,
        'finance_blocked_statuses': finance_blocked_statuses,
        'finance_status_choices': FINANCE_STATUS_CHOICES,
        'is_finance_approver': is_finance_approver(request.user),
        'monthly_pending_data': monthly_pending_data,
        'credit_limit': credit_limit,
        'payment_terms': payment_terms,
        'has_over_limit': has_over_limit,
        'current_month_receivables': current_month_receivables,
        'balance_outstanding': balance_outstanding,
        'pending_total_without': pending_total_without,
        'old_months': old_months,
        'pending_total_with_order': pending_total_with_order,
        'total_cost': total_cost,
        'total_margin': total_margin,
        'margin_percent': margin_percent,
        'has_any_revised_price': has_any_revised_price if is_admin else False,
        'total_revised_margin': total_revised_margin if is_admin else Decimal("0.00"),
        'revised_margin_percent': revised_margin_percent if is_admin else Decimal("0.00"),
        'has_zero_cost_items': has_zero_cost_items,
        'can_edit_remarks': can_edit_remarks,
        'can_send_telegram': can_send_remarks_telegram(salesorder),
    }

    return render(request, 'salesorders/salesorder_detail.html', context)


# =====================
# Salesorder: AJAX Search (rows + pagination HTML)
# =====================
@login_required
def salesorder_search(request):
    qs, _qs_for_years, meta = _salesorder_list_filtered_qs(request, include_pending_annotation=True)
    is_admin_search = meta['is_admin']

    # Order + Pagination
    qs = qs.order_by('-posting_date', '-so_number')

    try:
        page_size = int(request.GET.get('page_size', 20))
    except ValueError:
        page_size = 20
    page_size = max(5, min(page_size, 100))
    paginator = Paginator(qs, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    rows_html = render_to_string('salesorders/_salesorder_rows.html', {
        'page_obj': page_obj,
        'is_admin': is_admin_search,
    }, request=request)

    pagination_html = render_to_string('salesorders/_pagination.html', {
        'page_obj': page_obj
    }, request=request)

    return JsonResponse({
        'rows_html': rows_html,
        'pagination_html': pagination_html,
        'count': paginator.count,
    })


def _generate_sap_salesorder_pdf_bytes(
    salesorder, include_stock_columns=False, open_items_only=False
):
    """Generate SAP Sales Order PDF bytes using Customer Order design."""
    return generate_sap_salesorder_pdf_bytes(
        salesorder,
        include_stock_columns=include_stock_columns,
        open_items_only=open_items_only,
    )


def _sap_salesorder_pdf_include_stock(request):
    """True when export/view PDF should include Stock, DIP, and Open Qty columns."""
    return request.GET.get('stock', '').lower() in ('1', 'true', 'yes', 'on')


def _sap_salesorder_pdf_open_items_only(request):
    """True when export/view PDF should include only open (O / Open) line items."""
    return request.GET.get('open', '').lower() in ('1', 'true', 'yes', 'on')


@login_required
def sap_salesorder_view_pdf(request, so_number):
    """
    View SAP Sales Order PDF in the browser (inline display).
    """
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")

    open_only = _sap_salesorder_pdf_open_items_only(request)
    pdf_bytes = _generate_sap_salesorder_pdf_bytes(
        salesorder,
        include_stock_columns=_sap_salesorder_pdf_include_stock(request),
        open_items_only=open_only,
    )
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    date_str = salesorder.posting_date.strftime('%Y%m%d') if salesorder.posting_date else 'NA'
    suffix = '_OpenLines' if open_only else ''
    filename = f"SAP_Salesorder_{salesorder.so_number}{suffix}_{date_str}.pdf"
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    return response


@login_required
def export_sap_salesorder_pdf(request, so_number):
    """
    Download SAP Sales Order as PDF (attachment).
    """
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")

    open_only = _sap_salesorder_pdf_open_items_only(request)
    pdf_bytes = _generate_sap_salesorder_pdf_bytes(
        salesorder,
        include_stock_columns=_sap_salesorder_pdf_include_stock(request),
        open_items_only=open_only,
    )
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    date_str = salesorder.posting_date.strftime('%Y%m%d') if salesorder.posting_date else 'NA'
    suffix = '_OpenLines' if open_only else ''
    filename = f"SAP_Salesorder_{salesorder.so_number}{suffix}_{date_str}.pdf"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def export_salesorder_list_pdf(request):
    """
    Exports the filtered list of salesorders to a PDF report.
    Visual theme matches Proforma Invoices list PDF (logo, header, table style).
    Respects: q, salesman, start/end date, status, total range, remarks, approval_status.
    """
    # 1. APPLY FILTERS (Exact copy from salesorder_list)
    qs = SAPSalesorder.objects.all().filter(salesman_scope_q_salesorder(request.user))

    # Derive header status from items (Open if ANY line is open)
    open_items_sq = SAPSalesorderItem.objects.filter(salesorder=OuterRef("pk")).filter(_open_row_status_q())
    qs = qs.annotate(
        has_open=Exists(open_items_sq),
        display_status=Case(
            When(has_open=True, then=Value("O")),
            default=Value("C"),
            output_field=CharField(),
        ),
        # Calculate pending_total = sum of pending_amount from all items
        pending_total=Coalesce(
            Sum('items__pending_amount'),
            Value(0, output_field=DecimalField())
        ),
    )

    q = request.GET.get('q', '').strip()
    salesman = request.GET.get('salesman', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    status = request.GET.get('status', '').strip()
    total_range = request.GET.get('total', '').strip()
    remarks_filter = request.GET.get('remarks', '').strip()
    approval_status_filter = request.GET.get('approval_status', '').strip()

    valid_approval_statuses = [c[0] for c in APPROVAL_STATUS_CHOICES]
    if approval_status_filter in valid_approval_statuses:
        qs = qs.filter(approval_status=approval_status_filter)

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
            qs = qs.filter(so_number__istartswith=q)
        elif len(q) < 3:
            qs = qs.filter(Q(customer_name__istartswith=q) | Q(salesman_name__istartswith=q))
        else:
            qs = qs.filter(Q(so_number__icontains=q) | Q(customer_name__icontains=q) | Q(salesman_name__icontains=q))

    if salesman:
        qs = qs.filter(salesman_name__iexact=salesman)
    # Status filter (based on derived status)
    if status:
        s = status.strip().upper()
        if s in ("OPEN", "O"):
            qs = qs.filter(has_open=True)
        elif s in ("CLOSED", "C"):
            qs = qs.filter(has_open=False)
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

    # --- 2. GENERATE PDF (same theme as export_pi_list_pdf) ---
    MAX_ROWS = 2500
    total_matching = qs.count()
    orders_list = list(qs[: MAX_ROWS + 1])
    truncated = len(orders_list) > MAX_ROWS
    if truncated:
        orders_list = orders_list[:MAX_ROWS]

    DARK_BLUE = HexColor('#1E3A5F')
    ORANGE = HexColor('#f0ab00')
    LIGHT_GRAY = HexColor('#F5F5F5')
    GRAY_TEXT = HexColor('#808080')
    LIGHT_BLUE_LINE = HexColor('#4A90D9')

    margin_x = 0.4 * inch
    margin_y = 0.45 * inch
    pagesize = landscape(A4)
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=pagesize,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=margin_y,
        bottomMargin=margin_y,
    )
    available_width = pagesize[0] - 2 * margin_x

    pdf_styles = getSampleStyleSheet()
    company_style = ParagraphStyle(
        'SOListCompany',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        textColor=DARK_BLUE,
        leading=11,
    )
    address_style = ParagraphStyle(
        'SOListAddress',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=colors.black,
        leading=9,
    )
    title_style = ParagraphStyle(
        'SOListTitle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=10,
        textColor=DARK_BLUE,
    )
    gray_label = ParagraphStyle(
        'SOListGray',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=GRAY_TEXT,
    )
    bold_style = ParagraphStyle(
        'SOListBold',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,
        textColor=colors.black,
    )
    cell_style = ParagraphStyle(
        'SOListCell',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=colors.black,
        leading=9,
    )
    cell_right = ParagraphStyle(
        'SOListCellRight',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=colors.black,
        alignment=TA_RIGHT,
        leading=9,
    )
    cell_center = ParagraphStyle(
        'SOListCellCenter',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=colors.black,
        alignment=TA_CENTER,
        leading=9,
    )

    generated = datetime.now().strftime('%d.%m.%y %H:%M')

    def on_page(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(GRAY_TEXT)
        num = canvas.getPageNumber()
        canvas.drawRightString(pagesize[0] - margin_x, margin_y * 0.5, f'Page {num}')
        if num > 1:
            canvas.setFont('Helvetica-Bold', 9)
            canvas.setFillColor(DARK_BLUE)
            canvas.drawString(margin_x, pagesize[1] - 0.32 * inch, 'Junaid Sanitary & Electrical — Sales Orders List')
            canvas.setStrokeColor(LIGHT_BLUE_LINE)
            canvas.setLineWidth(1)
            canvas.line(margin_x, pagesize[1] - 0.38 * inch, pagesize[0] - margin_x, pagesize[1] - 0.38 * inch)
        canvas.restoreState()

    elements = []

    logo_path = os.path.join(settings.BASE_DIR, 'media', 'footer-logo1.png')
    logo_img = None
    if os.path.exists(logo_path):
        try:
            logo_img = Image(logo_path, width=2.0 * inch, height=0.78 * inch)
        except Exception:
            logo_img = None

    left_block = []
    if logo_img:
        left_block.append([logo_img])
    else:
        left_block.append([Paragraph('<b>JUNAID</b>', company_style)])
    left_block.append([Spacer(1, 0.06 * inch)])
    left_block.append([Paragraph(
        '<b>Junaid Sanitary & Electrical Materials Trading (L.L.C)</b>',
        company_style,
    )])
    left_block.append([Paragraph('Dubai Investment Park-2, Dubai', address_style)])
    left_block.append([Paragraph('04-2367723', address_style)])
    left_block.append([Paragraph('100225006400003', address_style)])

    left_table = Table(left_block, colWidths=[3.2 * inch])
    left_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]))

    title_with_bar = Table(
        [['', Paragraph('<b>SALES ORDERS — LIST</b>', title_style)]],
        colWidths=[0.1 * inch, 4.2 * inch],
    )
    title_with_bar.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, 0), ORANGE),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (0, 0), 0),
        ('RIGHTPADDING', (0, 0), (0, 0), 0),
        ('LEFTPADDING', (1, 0), (1, 0), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))

    meta_row = Table(
        [
            [
                Paragraph('Generated', gray_label),
                Paragraph(f'<b>{html_escape(generated)}</b>', bold_style),
                Paragraph('Rows in this PDF', gray_label),
                Paragraph(f'<b>{len(orders_list)}</b>', bold_style),
                Paragraph('Total matching filters', gray_label),
                Paragraph(f'<b>{total_matching}</b>', bold_style),
            ]
        ],
        colWidths=[0.75 * inch, 1.15 * inch, 1.05 * inch, 0.65 * inch, 1.35 * inch, 0.75 * inch],
    )
    meta_row.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))

    header_top = Table(
        [[left_table, title_with_bar]],
        colWidths=[3.4 * inch, available_width - 3.4 * inch],
    )
    header_top.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(header_top)
    elements.append(meta_row)
    if start and end:
        elements.append(Paragraph(
            f'<font color="#555555">Date filter: <b>{html_escape(start)}</b> to <b>{html_escape(end)}</b></font>',
            cell_style,
        ))
    if truncated:
        elements.append(Paragraph(
            f'<font color="#C0392B"><b>Note:</b> Export limited to {MAX_ROWS} rows; refine filters to narrow results.</font>',
            cell_style,
        ))
    elements.append(Spacer(1, 0.12 * inch))

    hdr = [
        Paragraph('<b>Date</b>', bold_style),
        Paragraph('<b>SO #</b>', bold_style),
        Paragraph('<b>Customer</b>', bold_style),
        Paragraph('<b>Salesman</b>', bold_style),
        Paragraph('<b>Approval</b>', bold_style),
        Paragraph('<b>Total excl. VAT (AED)</b>', bold_style),
    ]
    table_rows = [hdr]
    sum_totals = Decimal('0')

    for item in orders_list:
        # Subtotal from lines (row_total_sum), not document_total
        row_sum = item.row_total_sum if item.row_total_sum is not None else Decimal('0')
        sum_totals += row_sum
        d = item.posting_date
        date_s = d.strftime('%d/%m/%Y') if d else '—'
        approval_raw = (getattr(item, 'approval_status', None) or '').strip()
        if approval_raw:
            if approval_raw in ('SO Closed/Completed', 'Partial DO', 'Trade License Expired'):
                status_label = f'Approved + {approval_raw}'
            else:
                status_label = approval_raw
        else:
            status_label = '—'
        table_rows.append([
            Paragraph(html_escape(date_s), cell_style),
            Paragraph(html_escape(str(item.so_number or '—')), cell_style),
            Paragraph(html_escape(item.customer_name or '—'), cell_style),
            Paragraph(html_escape(item.salesman_name or '—'), cell_style),
            Paragraph(html_escape(status_label), cell_center),
            Paragraph(f'{row_sum:,.2f}', cell_right),
        ])

    col_widths = [
        0.72 * inch,
        0.95 * inch,
        2.85 * inch,
        1.25 * inch,
        0.62 * inch,
        0.9 * inch,
    ]
    scale = available_width / sum(col_widths)
    col_widths = [w * scale for w in col_widths]

    data_table = Table(table_rows, colWidths=col_widths, repeatRows=1)
    data_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), LIGHT_GRAY),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.black),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 7),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LINEBELOW', (0, 0), (-1, 0), 1, HexColor('#CCCCCC')),
        ('LINEBELOW', (0, 1), (-1, -1), 0.5, HexColor('#EEEEEE')),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(data_table)
    elements.append(Spacer(1, 0.14 * inch))
    sum_table = Table(
        [[
            Paragraph('<b>Grand total excl. VAT (AED)</b>', bold_style),
            Paragraph(
                f'<b>{sum_totals:,.2f}</b>',
                ParagraphStyle('SOListSumRight', parent=bold_style, alignment=TA_RIGHT),
            ),
        ]],
        colWidths=[available_width - 1.2 * inch, 1.2 * inch],
    )
    sum_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LINEABOVE', (0, 0), (-1, -1), 1, HexColor('#CCCCCC')),
    ]))
    elements.append(sum_table)

    doc.build(elements, onFirstPage=on_page, onLaterPages=on_page)

    pdf_bytes = buffer.getvalue()
    buffer.close()
    fname = f'sales_orders_list_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf'
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{fname}"'
    return response


@login_required
def export_sap_salesorder_excel(request, so_number):
    """Admin-only: export one sales order's line items to Excel with all detail-page columns."""
    _is_manager = (request.user.username or '').strip().lower() == 'manager'
    is_admin = _is_manager or (
        hasattr(request.user, 'role') and request.user.role
        and getattr(request.user.role, 'role', None) == 'Admin'
    )
    if not is_admin:
        raise Http404("Not found")

    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)
    items = list(salesorder.items.all().order_by('line_no', 'id'))

    item_codes = [it.item_no for it in items if it.item_no]
    stock_lookup = {}
    if item_codes:
        for row in Items.objects.filter(item_code__in=item_codes).only(
            'item_code', 'total_available_stock', 'dip_warehouse_stock', 'item_cost', 'item_price', 'item_firm'
        ):
            stock_lookup[row.item_code] = row

    try:
        from so.brand_margins_service import fetch_brand_margins, _get_required_margin
        brand_margins = fetch_brand_margins()
    except Exception:
        brand_margins, _get_required_margin = None, None

    zero = Decimal("0")
    data = []
    for idx, it in enumerate(items, start=1):
        qty = it.quantity or zero
        row_total = it.row_total or zero
        unit_price = (row_total / qty).quantize(Decimal("0.01")) if qty else zero
        live = stock_lookup.get(it.item_no)
        cost = Decimal(str(live.item_cost or 0)) if live else zero
        margin_pct = ((unit_price - cost) / unit_price * 100).quantize(Decimal("0.01")) if unit_price > 0 else zero

        revised = it.revised_price
        manufacture = (it.manufacture or '').strip()
        req_margin = None
        if brand_margins:
            req_margin = float(
                Decimal(str(_get_required_margin(manufacture or (live.item_firm if live and live.item_firm else ''), brand_margins)))
                .quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )

        is_open = (it.row_status or '').strip().upper() in ('O', 'OPEN')
        data.append({
            '#': idx,
            'Item No': it.item_no or '',
            'Description': it.description or '',
            'Mfr': manufacture,
            'St': 'O' if is_open else 'C',
            'Qty': float(qty),
            'Price': float(unit_price),
            'Min Sell': float(live.item_price) if live and live.item_price is not None else None,
            'Rev. Price': float(revised) if revised is not None else None,
            'Cost': float(cost),
            'Mgn %': float(margin_pct.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)),
            'Req %': req_margin,
            'Rev. Total': float(row_total),
            'Open': float(it.remaining_open_quantity or zero),
            'Pending': float(it.pending_amount or zero),
            'Tot. Stock': float(live.total_available_stock or zero) if live else 0.0,
            'DIP': float(live.dip_warehouse_stock or zero) if live else 0.0,
        })

    df = pd.DataFrame(data)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Items', index=False)
        worksheet = writer.sheets['Items']
        from openpyxl.styles import Font, PatternFill, Alignment
        header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF", size=11)
        for cell in worksheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for column in worksheet.columns:
            max_length = max((len(str(c.value)) for c in column if c.value is not None), default=0)
            worksheet.column_dimensions[column[0].column_letter].width = min(max_length + 2, 50)
        worksheet.freeze_panes = 'A2'

    output.seek(0)
    date_str = salesorder.posting_date.strftime('%Y%m%d') if salesorder.posting_date else 'NA'
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="SAP_Salesorder_{salesorder.so_number}_{date_str}.xlsx"'
    return response


@login_required
def export_salesorder_list_excel(request):
    """
    Exports the filtered list of salesorders to an Excel file.
    Respects: q, salesman, start/end date, status, total range, remarks, approval_status.
    """
    qs = SAPSalesorder.objects.all().filter(salesman_scope_q_salesorder(request.user))
    open_items_sq = SAPSalesorderItem.objects.filter(salesorder=OuterRef("pk")).filter(_open_row_status_q())
    qs = qs.annotate(
        has_open=Exists(open_items_sq),
        display_status=Case(
            When(has_open=True, then=Value("O")),
            default=Value("C"),
            output_field=CharField(),
        ),
        pending_total=Coalesce(
            Sum('items__pending_amount'),
            Value(0, output_field=DecimalField())
        ),
    )

    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    status = request.GET.get('status', '').strip()
    total_range = request.GET.get('total', '').strip()
    remarks_filter = request.GET.get('remarks', '').strip()
    approval_status_filter = request.GET.get('approval_status', '').strip()

    valid_approval_statuses = [c[0] for c in APPROVAL_STATUS_CHOICES]
    if approval_status_filter in valid_approval_statuses:
        qs = qs.filter(approval_status=approval_status_filter)

    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            qs = qs.filter(salesman_name__in=clean_salesmen)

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
            qs = qs.filter(so_number__istartswith=q)
        elif len(q) < 3:
            qs = qs.filter(
                Q(customer_name__istartswith=q) |
                Q(salesman_name__istartswith=q) |
                Q(bp_reference_no__istartswith=q)
            )
        else:
            qs = qs.filter(
                Q(so_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(salesman_name__icontains=q) |
                Q(bp_reference_no__icontains=q)
            )

    if status:
        s = status.strip().upper()
        if s in ("OPEN", "O"):
            qs = qs.filter(has_open=True)
        elif s in ("CLOSED", "C"):
            qs = qs.filter(has_open=False)
        else:
            qs = qs.filter(status__iexact=status)

    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    start_date = parse_date(start)
    end_date = parse_date(end)
    if start_date:
        qs = qs.filter(posting_date__gte=start_date)
    if end_date:
        qs = qs.filter(posting_date__lte=end_date)

    qs = qs.order_by('-posting_date', '-so_number')

    data = []
    for so in qs:
        status_display = "Open" if so.display_status == 'O' else "Closed"
        approval_display = getattr(so, 'approval_status', None) or ''
        if approval_display in ('SO Closed/Completed', 'Partial DO', 'Trade License Expired'):
            approval_display = f"Approved + {approval_display}"

        row_data = {
            'Date': so.posting_date.strftime('%Y-%m-%d') if so.posting_date else '',
            'SO Number': so.so_number,
            'Customer': so.customer_name or '',
            'Salesman': so.salesman_name or '',
            'LPO Reference': so.bp_reference_no or '',
            'Pending Total': float(so.pending_total) if so.pending_total is not None else 0.0,
            'Document Total': float(so.document_total) if so.document_total is not None else 0.0,
            'Status': status_display,
            'Approval Status': approval_display,
        }
        data.append(row_data)

    df = pd.DataFrame(data)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Sales Orders', index=False)
        worksheet = writer.sheets['Sales Orders']
        from openpyxl.styles import Font, PatternFill, Alignment
        header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF", size=11)
        for cell in worksheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for column in worksheet.columns:
            max_length = 0
            column_letter = column[0].column_letter
            for cell in column:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except Exception:
                    pass
            adjusted_width = min(max_length + 2, 50)
            worksheet.column_dimensions[column_letter].width = adjusted_width
        worksheet.row_dimensions[1].height = 20

    output.seek(0)
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    filename = f"Sales_Orders_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
@require_POST
def salesorder_send_remarks_telegram(request, so_number):
    """Send Management Remarks to salesman's Telegram group. Returns JSON."""
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)
    if not (request.user.is_superuser or request.user.is_staff or (request.user.username or '').strip().lower() == 'manager'):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            return JsonResponse({'success': False, 'error': 'Not found'}, status=404)

    remark_text = (request.POST.get('remarks') or '').strip() or (salesorder.remarks or '')
    # Save remarks before sending
    salesorder.remarks = remark_text
    salesorder.save(update_fields=["remarks"])

    ok, err = send_remarks_to_salesman_telegram(salesorder, remark_text)
    if ok:
        return JsonResponse({'success': True})
    return JsonResponse({'success': False, 'error': err or 'Unknown error'}, status=400)


@login_required
@require_POST
def salesorder_send_remarks_telegram_pdf(request, so_number):
    """Send Management Remarks + SO PDF to salesman's Telegram group. Returns JSON."""
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)
    if not (request.user.is_superuser or request.user.is_staff or (request.user.username or '').strip().lower() == 'manager'):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            return JsonResponse({'success': False, 'error': 'Not found'}, status=404)

    remark_text = (request.POST.get('remarks') or '').strip() or (salesorder.remarks or '')
    salesorder.remarks = remark_text
    salesorder.save(update_fields=["remarks"])

    ok, err = send_remarks_with_pdf_to_salesman_telegram(salesorder, remark_text)
    if ok:
        return JsonResponse({'success': True})
    return JsonResponse({'success': False, 'error': err or 'Unknown error'}, status=400)


@login_required
@require_POST
def salesorder_update_remarks(request, so_number):
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)

    # Enforce the same scope rules as detail view; manager username can also update
    if not (request.user.is_superuser or request.user.is_staff or (request.user.username or '').strip().lower() == 'manager'):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")

    # Update remarks
    new_remarks = (request.POST.get("remarks") or "").strip()
    salesorder.remarks = new_remarks
    salesorder.save(update_fields=["remarks"])

    messages.success(request, "Remarks updated.")
    return redirect("salesorder_detail", so_number=salesorder.so_number)


@login_required
@require_POST
def salesorder_update_management_remarks(request, so_number):
    """Update PDF remarks (management_remarks field). Admin/Manager only."""
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)

    if not (request.user.is_superuser or request.user.is_staff or (request.user.username or '').strip().lower() == 'manager'):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")

    _is_manager = (request.user.username or '').strip().lower() == 'manager'
    _is_admin = _is_manager or (
        hasattr(request.user, 'role')
        and request.user.role
        and getattr(request.user.role, 'role', None) == 'Admin'
    )
    if not (request.user.is_superuser or request.user.is_staff or _is_admin):
        messages.error(request, "Only administrators can update PDF remarks.")
        return redirect("salesorder_detail", so_number=salesorder.so_number)

    new_text = (request.POST.get('management_remarks') or '').strip()
    salesorder.management_remarks = new_text if new_text else None
    salesorder.save(update_fields=['management_remarks'])
    messages.success(request, 'PDF remarks updated.')
    return redirect('salesorder_detail', so_number=salesorder.so_number)


@login_required
@require_POST
def salesorder_update_salesman_remarks(request, so_number):
    """Update salesman remarks. Salesman and Admin can edit."""
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)

    if not (
        request.user.is_superuser
        or request.user.is_staff
        or (request.user.username or '').strip().lower() == 'manager'
    ):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")

    new_remarks = (request.POST.get("salesman_remarks") or "").strip()
    salesorder.salesman_remarks = new_remarks
    salesorder.save(update_fields=["salesman_remarks"])

    messages.success(request, "Salesman remarks updated.")
    return redirect("salesorder_detail", so_number=salesorder.so_number)


@login_required
@require_POST
def salesorder_item_save_revised_price(request):
    """AJAX: Save revised price for an SO line item. Salesman and Admin can edit.
    Accepts (so_id + line_no) for stable addressing, with item_id fallback."""
    try:
        data = json.loads(request.body) if request.body else {}
        so_id = data.get('so_id')
        line_no = data.get('line_no')
        item_id = data.get('item_id')
        revised_price = data.get('revised_price')

        if so_id and line_no is not None:
            so_item = get_object_or_404(SAPSalesorderItem, salesorder_id=so_id, line_no=int(line_no))
        elif item_id:
            so_item = get_object_or_404(SAPSalesorderItem, pk=item_id)
        else:
            return JsonResponse({'success': False, 'error': 'so_id+line_no or item_id required'}, status=400)

        if not (
            request.user.is_superuser
            or request.user.is_staff
            or (request.user.username or '').strip().lower() == 'manager'
        ):
            allowed = SAPSalesorder.objects.filter(
                Q(pk=so_item.salesorder_id) & salesman_scope_q_salesorder(request.user)
            ).exists()
            if not allowed:
                return JsonResponse({'success': False, 'error': 'Not allowed'}, status=403)

        try:
            if revised_price is None or revised_price == '':
                so_item.revised_price = None
            else:
                val = Decimal(str(revised_price))
                if val < 0:
                    val = Decimal('0')
                so_item.revised_price = val.quantize(Decimal('0.01'))
        except (ValueError, InvalidOperation):
            so_item.revised_price = None

        so_item.save(update_fields=['revised_price'])
        return JsonResponse({
            'success': True,
            'so_id': so_item.salesorder_id,
            'line_no': so_item.line_no,
            'revised_price': float(so_item.revised_price) if so_item.revised_price else None,
        })
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        logger.exception('Error saving revised price')
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required
def salesorder_revised_margin_json(request, so_number):
    """JSON: revised margin totals after saving revised prices (same logic as order detail). Admin/manager only."""
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)
    if not (request.user.is_superuser or request.user.is_staff or (request.user.username or '').strip().lower() == 'manager'):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")
    _is_manager = (request.user.username or '').strip().lower() == 'manager'
    is_admin = _is_manager or (
        hasattr(request.user, 'role')
        and request.user.role
        and getattr(request.user.role, 'role', None) == 'Admin'
    )
    if not is_admin:
        return JsonResponse({'success': False, 'error': 'Not allowed'}, status=403)

    items = _items_fresh_with_unit_price_and_cost_for_margin(salesorder)
    if not items:
        return JsonResponse({
            'success': True,
            'has_any_revised_price': False,
            'total_revised_margin': 0.0,
            'revised_margin_percent': 0.0,
        })
    total_cost = Decimal("0.00")
    for it in items:
        cost_val = getattr(it, 'item_cost', None) or Decimal("0")
        qty_val = it.quantity or Decimal("0")
        total_cost += (cost_val * qty_val).quantize(Decimal("0.01"))
    discount_pct = salesorder.discount_percentage or Decimal("0.00")
    has_any, total_rev, rev_pct = _compute_revised_margin_from_items(items, discount_pct, total_cost)
    return JsonResponse({
        'success': True,
        'has_any_revised_price': has_any,
        'total_revised_margin': float(total_rev),
        'revised_margin_percent': float(rev_pct),
    })


@login_required
@require_POST
def salesorder_update_approval(request, so_number):
    """Update approval status (Admin only). Accepts approval_status in POST."""
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)

    # Admin role required
    if not getattr(request.user, 'role', None) or getattr(request.user.role, 'role', None) != 'Admin':
        messages.error(request, "Only Admin users can change approval status.")
        return redirect("salesorder_detail", so_number=so_number)

    # Enforce scope for non-staff users
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")

    valid_statuses = [c[0] for c in APPROVAL_STATUS_CHOICES]
    new_status = (request.POST.get("approval_status") or "").strip()
    if new_status not in valid_statuses:
        messages.error(request, f"Invalid approval status. Must be one of: {', '.join(valid_statuses)}")
        return redirect("salesorder_detail", so_number=so_number)

    # Approved and Rejected can only be set by username 'manager' (except no-change when already set)
    MANAGER_ONLY_STATUSES = ('Approved', 'Rejected')
    if new_status in MANAGER_ONLY_STATUSES and request.user.username != 'manager':
        if new_status != salesorder.approval_status:
            messages.error(request, "Only the manager can set Approved or Rejected status.")
            return redirect("salesorder_detail", so_number=salesorder.so_number)

    # Finance gate (non-cash customers, only when FINANCE_APPROVAL_REQUIRED is on)
    block_msg = finance_block_message(salesorder, new_status)
    if block_msg:
        messages.error(request, block_msg)
        return redirect("salesorder_detail", so_number=salesorder.so_number)

    from django.utils import timezone
    old_status = salesorder.approval_status or ""

    # Optional: save management remarks from same POST (synced from remarks textarea in template)
    update_fields = ["approval_status", "approval_updated_by", "approval_updated_at"]
    if "remarks" in request.POST:
        remarks_text = (request.POST.get("remarks") or "").strip()
        salesorder.remarks = remarks_text if remarks_text else None
        update_fields.append("remarks")

    salesorder.approval_status = new_status
    salesorder.approval_updated_by = request.user
    salesorder.approval_updated_at = timezone.now()
    salesorder.save(update_fields=update_fields)

    if old_status != new_status:
        ok, err = send_approval_status_change_telegram(salesorder, old_status, new_status, changed_by=request.user)
        if not ok:
            logger.warning("Approval status Telegram notification failed for SO %s: %s", salesorder.so_number, err)

    messages.success(request, f"Approval status updated to {new_status}.")
    return redirect("salesorder_detail", so_number=salesorder.so_number)


@login_required
@require_POST
def salesorder_update_finance_approval(request, so_number):
    """Set finance approval status (finance approvers only). Finance can change its decision at any time."""
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)

    if not is_finance_approver(request.user):
        messages.error(request, "Only Finance users can change finance approval.")
        return redirect("salesorder_detail", so_number=so_number)

    valid_statuses = [c[0] for c in FINANCE_STATUS_CHOICES]
    new_status = (request.POST.get("finance_status") or "").strip()
    if new_status not in valid_statuses:
        messages.error(request, "Invalid finance status.")
        return redirect("salesorder_detail", so_number=so_number)

    from django.utils import timezone
    old_status = salesorder.finance_status or ""
    salesorder.finance_status = new_status
    salesorder.finance_updated_by = request.user
    salesorder.finance_updated_at = timezone.now()
    update_fields = ["finance_status", "finance_updated_by", "finance_updated_at"]
    if "finance_remarks" in request.POST:
        text = (request.POST.get("finance_remarks") or "").strip()
        salesorder.finance_remarks = text or None
        update_fields.append("finance_remarks")
    salesorder.save(update_fields=update_fields)

    if old_status != new_status:
        ok, err = send_finance_status_change_telegram(salesorder, old_status, new_status, changed_by=request.user)
        if not ok:
            logger.warning("Finance status Telegram notification failed for SO %s: %s", salesorder.so_number, err)

    messages.success(request, f"Finance approval updated to {new_status}.")
    return redirect("salesorder_detail", so_number=salesorder.so_number)


# =====================
# Proforma Invoice (PI) Views
# =====================

def _get_allocated_quantities(so_number):
    """
    Returns a dict mapping item_id -> allocated quantity (from ACTIVE PIs only).
    Uses item_id for accurate per-item allocation tracking.
    """
    from django.db.models import Sum
    from collections import defaultdict
    
    allocated = defaultdict(lambda: Decimal("0"))
    
    # First, try to get allocations by item_id (most accurate)
    pi_lines_by_item = SAPProformaInvoiceLine.objects.filter(
        so_number=so_number,
        pi__status='ACTIVE',
        so_item__isnull=False
    ).values('so_item_id').annotate(
        total_qty=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField()))
    )
    
    for line in pi_lines_by_item:
        item_id = line['so_item_id']
        allocated[item_id] = Decimal(str(line['total_qty']))
    
    # Fallback: for PI lines without item_id (old data), try to match by item_no/description
    # This handles PIs created before we added the so_item field
    salesorder = SAPSalesorder.objects.filter(so_number=so_number).first()
    if salesorder:
        pi_lines_old = SAPProformaInvoiceLine.objects.filter(
            so_number=so_number,
            pi__status='ACTIVE',
            so_item__isnull=True
        ).select_related('pi')
        
        # Create a map of item_no -> item_id for quick lookup
        item_no_map = {}
        description_map = {}
        for item in salesorder.items.all():
            if item.item_no:
                if item.item_no not in item_no_map:
                    item_no_map[item.item_no] = []
                item_no_map[item.item_no].append(item.id)
            # Also index by description (first 50 chars for matching)
            desc_key = (item.description or "")[:50].strip().upper()
            if desc_key:
                if desc_key not in description_map:
                    description_map[desc_key] = []
                description_map[desc_key].append(item.id)
        
        # Try to match old PI lines to items
        for pi_line in pi_lines_old:
            matched_item_ids = []
            
            # Try matching by item_no first
            if pi_line.item_no:
                matched_item_ids = item_no_map.get(pi_line.item_no.strip(), [])
            
            # If no match, try by description
            if not matched_item_ids and pi_line.description:
                desc_key = pi_line.description[:50].strip().upper()
                matched_item_ids = description_map.get(desc_key, [])
            
            # If we found matches, allocate the quantity to the first match
            # (or distribute if multiple matches - but usually should be one)
            if matched_item_ids:
                qty = pi_line.quantity or Decimal("0")
                # For multiple matches, distribute evenly (shouldn't happen often)
                qty_per_item = qty / len(matched_item_ids) if matched_item_ids else Decimal("0")
                for item_id in matched_item_ids:
                    if item_id not in allocated:  # Only add if not already allocated by item_id method
                        allocated[item_id] = allocated.get(item_id, Decimal("0")) + qty_per_item
    
    return allocated


@login_required
def create_pi(request, so_number):
    """
    Create a Proforma Invoice from a Sales Order.
    GET: Show form with selectable items and remaining quantities.
    POST: Create PI with selected items and quantities.
    """
    salesorder = get_object_or_404(SAPSalesorder, so_number=so_number)
    
    # Enforce scope
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Salesorder not found")
    
    items = salesorder.items.all().order_by('line_no', 'id')
    
    # Calculate allocated and remaining quantities per line
    allocated = _get_allocated_quantities(so_number)
    
    # Prepare items with remaining quantities
    items_with_remaining = []
    for item in items:
        allocated_qty = allocated.get(item.id, Decimal("0"))
        remaining_qty = max(Decimal("0"), item.quantity - allocated_qty)
        
        # Derive unit price from row_total / quantity
        qty = item.quantity or Decimal("0")
        row_total = item.row_total or Decimal("0")
        unit_price = (row_total / qty).quantize(Decimal("0.01")) if qty and qty != 0 else Decimal("0.00")
        
        open_qty = item.remaining_open_quantity or Decimal("0")
        items_with_remaining.append({
            'item': item,
            'allocated_qty': allocated_qty,
            'remaining_qty': remaining_qty,
            'open_qty': open_qty,
            'unit_price': unit_price,
            'is_closed': item.row_status == 'C',
        })

    if request.method == 'POST':
        # Validate and create PI (use line_no instead of item.id so form survives API sync during edit)
        selected_lines = request.POST.getlist('line_ids')
        quantities = {}
        
        errors = []
        
        for line_no_str in selected_lines:
            qty_str = request.POST.get(f'qty_{line_no_str}', '0').strip()
            try:
                qty = Decimal(qty_str)
                if qty <= 0:
                    continue
                line_no = int(line_no_str)
                quantities[line_no] = qty
            except (ValueError, TypeError):
                errors.append(f"Invalid quantity for line {line_no_str}")
        
        if errors:
            messages.error(request, "; ".join(errors))
            return render(request, 'salesorders/pi_create.html', {
                'salesorder': salesorder,
                'items_with_remaining': items_with_remaining,
            })
        
        # Get next sequence number for PI numbering and validate quantities after locking
        with transaction.atomic():
            # Lock the SO to prevent race conditions
            salesorder = SAPSalesorder.objects.select_for_update().get(so_number=so_number)
            
            # Recalculate allocated quantities after locking (to avoid race conditions)
            allocated = _get_allocated_quantities(so_number)
            
            # Validate quantities don't exceed remaining (use line_no - stable across sync)
            items_map = {item.line_no: item for item in salesorder.items.all()}
            for line_no, qty in quantities.items():
                item = items_map.get(line_no)
                if not item:
                    errors.append(f"Line {line_no} not found")
                    continue
                if item.row_status == 'C':
                    errors.append(f"Line {item.line_no} is closed and cannot be added to a Proforma Invoice")
                    continue
                allocated_qty = allocated.get(item.id, Decimal("0"))
                remaining_qty = max(Decimal("0"), item.quantity - allocated_qty)
                if qty > remaining_qty:
                    errors.append(f"Quantity {qty} exceeds remaining {remaining_qty} for line {item.line_no}")
            
            if errors:
                # Recalculate items_with_remaining for error display
                items = salesorder.items.all().order_by('line_no', 'id')
                items_with_remaining = []
                for item in items:
                    allocated_qty = allocated.get(item.id, Decimal("0"))
                    remaining_qty = max(Decimal("0"), item.quantity - allocated_qty)
                    qty = item.quantity or Decimal("0")
                    row_total = item.row_total or Decimal("0")
                    unit_price = (row_total / qty).quantize(Decimal("0.01")) if qty and qty != 0 else Decimal("0.00")
                    open_qty = item.remaining_open_quantity or Decimal("0")
                    items_with_remaining.append({
                        'item': item,
                        'allocated_qty': allocated_qty,
                        'remaining_qty': remaining_qty,
                        'open_qty': open_qty,
                        'unit_price': unit_price,
                        'is_closed': item.row_status == 'C',
                    })
                messages.error(request, "; ".join(errors))
                return render(request, 'salesorders/pi_create.html', {
                    'salesorder': salesorder,
                    'items_with_remaining': items_with_remaining,
                })
            
            # Get next sequence number (check all PIs to avoid reusing numbers)
            last_pi = SAPProformaInvoice.objects.filter(
                salesorder=salesorder
            ).order_by('-sequence').first()
            
            next_seq = last_pi.sequence + 1 if last_pi else 1
            
            pi_number = f"{so_number}-P{next_seq}"
            
            # Get remarks (with default standard format)
            remarks = request.POST.get('remarks', '').strip()
            if not remarks:
                # Default standard format
                remarks = "Note: Cheque to be prepared in favor of: \n1) JUNAID SANITARY & ELECTRICAL MAT. TRDG. LLC \nTax Registration Number 100225006400003\n2) PAYMENT : CDC Against Delivery\n3)  DELIVERY: Ex-Stock Subject to Receipt of cheque copy against this Proforma Invoice within 4 working days"
            
            # Get LPO Date
            lpo_date_str = request.POST.get('lpo_date', '').strip()
            lpo_date = None
            if lpo_date_str:
                try:
                    from datetime import datetime
                    lpo_date = datetime.strptime(lpo_date_str, '%Y-%m-%d').date()
                except (ValueError, TypeError):
                    lpo_date = None
            
            # Create PI
            from datetime import date
            pi = SAPProformaInvoice.objects.create(
                salesorder=salesorder,
                pi_number=pi_number,
                sequence=next_seq,
                status='ACTIVE',
                remarks=remarks,
                pi_date=date.today(),  # App PIs use today's date
                lpo_date=lpo_date,
                created_by=request.user if request.user.is_authenticated else None,
            )
            
            # Create log entry for PI creation
            ip = get_client_ip(request)
            network_label = label_network(ip)
            ua_string = request.META.get('HTTP_USER_AGENT', '')[:500]
            device_type, device_os, device_browser = parse_device_info(ua_string)
            
            try:
                lat = request.POST.get("location_lat")
                lng = request.POST.get("location_lng")
                lat_val = float(lat) if lat not in (None, "",) else None
                lng_val = float(lng) if lng not in (None, "",) else None
            except (ValueError, TypeError):
                lat_val = None
                lng_val = None
            
            ProformaInvoiceLog.objects.create(
                pi=pi,
                user=request.user if request.user.is_authenticated else None,
                ip_address=ip,
                user_agent=ua_string,
                device_type=device_type,
                device_os=device_os,
                device_browser=device_browser,
                location_lat=lat_val,
                location_lng=lng_val,
                network_label=network_label,
                device=getattr(request, 'device_obj', None),
                action="created",
            )
            
            # Create PI lines (look up by line_no - stable when sync replaces items)
            pi_lines = []
            for line_no, qty in quantities.items():
                item = SAPSalesorderItem.objects.filter(salesorder=salesorder, line_no=line_no).first()
                if not item:
                    continue  # Skip if line removed during sync (rare)
                pi_lines.append(
                    SAPProformaInvoiceLine(
                        pi=pi,
                        so_item=item,  # Direct reference for accurate allocation
                        so_number=so_number,
                        line_no=item.line_no,
                        item_no=item.item_no or "",
                        description=item.description,
                        manufacture=item.manufacture or "",
                        job_type=item.job_type or "",
                        quantity=qty,
                    )
                )
            
            SAPProformaInvoiceLine.objects.bulk_create(pi_lines)
        
        messages.success(request, f"Proforma Invoice {pi_number} created successfully.")
        return redirect("salesorder_detail", so_number=so_number)
    
    # GET: Show form
    return render(request, 'salesorders/pi_create.html', {
        'salesorder': salesorder,
        'items_with_remaining': items_with_remaining,
    })


import os
from io import BytesIO
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponse, Http404
from django.shortcuts import get_object_or_404

from reportlab.lib import colors
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.lib.enums import TA_LEFT, TA_RIGHT, TA_CENTER
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image,
    PageBreak, BaseDocTemplate, PageTemplate, Frame
)
from reportlab.platypus.flowables import Flowable


class HeaderFooterCanvas:
    """Helper class to draw headers and footers on each page"""
    
    def __init__(self, pi_number, posting_date, total_pages):
        self.pi_number = pi_number
        self.posting_date = posting_date
        self.total_pages = total_pages
        self.page_count = 0
        
        # Colors
        self.DARK_BLUE = HexColor('#1E3A5F')
        self.GRAY_TEXT = HexColor('#808080')
        self.LIGHT_BLUE_LINE = HexColor('#4A90D9')
    
    def __call__(self, canvas, doc):
        self.page_count += 1
        canvas.saveState()
        
        # Only draw continuation header on pages after the first
        if self.page_count > 1:
            self._draw_continuation_header(canvas, doc)
        
        canvas.restoreState()
    
    def _draw_continuation_header(self, canvas, doc):
        """Draw the simplified header for continuation pages"""
        page_width = A4[0]
        top_margin = A4[1] - 0.3*inch
        
        # Left side - Company name
        canvas.setFont('Helvetica-Bold', 11)
        canvas.setFillColor(self.DARK_BLUE)
        canvas.drawString(0.3*inch, top_margin, "Junaid Sanitary & Electrical")
        canvas.drawString(0.3*inch, top_margin - 14, "Materials Trading (L.L.C)")
        
        # Address below company name
        canvas.setFont('Helvetica', 9)
        canvas.setFillColor(colors.black)
        canvas.drawString(0.3*inch, top_margin - 32, "Dubai Investment Park-2, Dubai")
        
        # Right side - "Original" text
        canvas.setFont('Helvetica-Bold', 14)
        canvas.setFillColor(colors.black)
        canvas.drawString(4.5*inch, top_margin, "Original")
        
        # Document info labels (gray)
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(self.GRAY_TEXT)
        canvas.drawString(4*inch, top_margin - 25, "Document Number")
        canvas.drawString(5.5*inch, top_margin - 25, "Document Date")
        canvas.drawString(7*inch, top_margin - 25, "Page")
        
        # Document info values (bold black)
        canvas.setFont('Helvetica-Bold', 9)
        canvas.setFillColor(colors.black)
        canvas.drawString(4*inch, top_margin - 38, self.pi_number)
        canvas.drawString(5.5*inch, top_margin - 38, self.posting_date)
        canvas.drawString(7*inch, top_margin - 38, f"{self.page_count}/{self.total_pages}")
        
        # Blue horizontal line below header
        canvas.setStrokeColor(self.LIGHT_BLUE_LINE)
        canvas.setLineWidth(1)
        canvas.line(0.3*inch, top_margin - 50, page_width - 0.3*inch, top_margin - 50)


@login_required
def export_pi_pdf(request, pi_number):
    """
    Export Proforma Invoice as PDF matching the exact SAP format.
    Uses live pricing: unit_price = row_total / quantity from SO item.
    """
    pi = get_object_or_404(SAPProformaInvoice, pi_number=pi_number)
    
    # Enforce scope
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=pi.salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Proforma Invoice not found")
    
    salesorder = pi.salesorder
    pi_lines = pi.lines.all().order_by('line_no')
    
    # Build items list with live pricing
    items_data = []
    subtotal = Decimal("0")
    line_counter = 1
    
    for pi_line in pi_lines:
        so_item = pi_line.so_item
        if not so_item:
            # Filter by salesorder (ForeignKey) and line_no, not so_number
            so_item = SAPSalesorderItem.objects.filter(
                salesorder=salesorder,
                line_no=pi_line.line_no
            ).first()
        
        if so_item:
            qty = so_item.quantity or Decimal("0")
            row_total = so_item.row_total or Decimal("0")
            # Always calculate from row_total/qty for accuracy (price field may not be reliable)
            # This matches how it's calculated in salesorder_detail view
            if qty and qty != 0 and row_total:
                unit_price = (row_total / qty).quantize(Decimal("0.01"))
            else:
                unit_price = Decimal("0.00")
        else:
            # If so_item not found, try to get it again with more specific matching
            so_item = SAPSalesorderItem.objects.filter(
                salesorder=salesorder,
                item_no=pi_line.item_no,
                line_no=pi_line.line_no
            ).first()
            if so_item:
                qty = so_item.quantity or Decimal("0")
                row_total = so_item.row_total or Decimal("0")
                if qty and qty != 0 and row_total:
                    unit_price = (row_total / qty).quantize(Decimal("0.01"))
                else:
                    unit_price = Decimal("0.00")
            else:
                unit_price = Decimal("0.00")
        
        line_total = (unit_price * pi_line.quantity).quantize(Decimal("0.01"))
        subtotal += line_total
        
        items_data.append({
            'line_num': f"{line_counter:03d}",
            'item_no': pi_line.item_no or "-",
            'description': pi_line.description,
            'quantity': pi_line.quantity,
            'uom': 'PCS',
            'unit_price': unit_price,
            'tax_rate': Decimal("5.00"),
            'line_total': line_total,
        })
        line_counter += 1
    
    # Calculate totals - get discount from salesorder
    discount_percent = salesorder.discount_percentage or Decimal("0.00")
    discount_amount = (subtotal * discount_percent / 100).quantize(Decimal("0.01"))
    total_before_tax = (subtotal - discount_amount).quantize(Decimal("0.01"))
    vat_rate = Decimal("5.00")
    vat_amount = (total_before_tax * vat_rate / 100).quantize(Decimal("0.01"))
    grand_total = (total_before_tax + vat_amount).quantize(Decimal("0.01"))
    
    # Colors matching the image
    DARK_BLUE = HexColor('#1E3A5F')
    ORANGE = HexColor('#f0ab00')
    LIGHT_GRAY = HexColor('#F5F5F5')
    GRAY_TEXT = HexColor('#808080')
    BLUE_TEXT = HexColor('#2E5090')
    RED_TEXT = HexColor('#C0392B')
    GOLD_BG = HexColor('#FEF3C7')
    BLUE_BAR = HexColor('#4A90D9')
    LIGHT_BLUE = HexColor('#4A90D9')  # For dotted separator lines
    
    # Get data
    customer_name = salesorder.customer_name or ""
    customer_code = salesorder.customer_code or ""
    # Get bp_reference_no - ensure we get the actual value
    bp_reference = str(salesorder.bp_reference_no).strip() if salesorder.bp_reference_no else ""
    posting_date = salesorder.posting_date.strftime('%d.%m.%y') if salesorder.posting_date else ''
    # Get LPO Date from PI (format: DD.MM.YY)
    lpo_date = pi.lpo_date.strftime('%d.%m.%y') if pi.lpo_date else ""
    salesman = salesorder.salesman_name or ""
    
    # Get VAT Number from salesorder (from Excel upload)
    vat_number = ""
    if salesorder.vat_number:
        vat_str = str(salesorder.vat_number).strip()
        # Remove "nan" string and .0 suffix
        if vat_str.lower() not in ('nan', 'none', ''):
            # Remove .0 suffix if present
            if vat_str.endswith('.0'):
                vat_str = vat_str[:-2]
            vat_number = vat_str
    
    # Get customer address and phone from SAPSalesorder (from API)
    customer_address = salesorder.customer_address or ""
    customer_tel = salesorder.customer_phone or ""
    
    # Also try to get from Customer model as fallback
    customer_email = ""
    customer_po_box = ""
    customer_fax = ""
    if customer_code:
        try:
            from .models import Customer
            customer = Customer.objects.filter(customer_code=customer_code).first()
            if customer:
                # Use Customer model data if not available in SAPSalesorder
                if not customer_address and customer.address:
                    customer_address = customer.address
                if not customer_tel and customer.phone_number:
                    customer_tel = customer.phone_number
                # These fields may not exist in Customer model, but check anyway
                customer_email = getattr(customer, 'email', '') or ""
                customer_po_box = getattr(customer, 'po_box', '') or ""
                customer_fax = getattr(customer, 'fax', '') or ""
        except Exception:
            pass
    
    # Estimate total pages (rough calculation)
    items_per_first_page = 10
    items_per_continuation_page = 20
    total_items = len(items_data)
    
    if total_items <= items_per_first_page:
        total_pages = 1
    else:
        remaining_items = total_items - items_per_first_page
        additional_pages = (remaining_items + items_per_continuation_page - 1) // items_per_continuation_page
        total_pages = 1 + additional_pages
    
    # Generate PDF
    response = HttpResponse(content_type="application/pdf")
    response['Content-Disposition'] = f'attachment; filename="PI_{pi_number}.pdf"'
    
    buffer = BytesIO()
    
    # Create custom document with page templates
    # A4 size: 8.27 x 11.69 inches
    # Use consistent margins for proper alignment
    margin = 0.3*inch
    doc = BaseDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
    )
    
    # Calculate available width for content (A4 width - left margin - right margin)
    available_width = A4[0] - (2 * margin)  # 8.27 - 0.6 = 7.67 inches
    
    # Define frames for first page and subsequent pages
    first_page_frame = Frame(
        doc.leftMargin,
        doc.bottomMargin,
        doc.width,
        doc.height,
        id='first_page_frame'
    )
    
    # Subsequent pages have smaller content area due to header
    later_page_frame = Frame(
        doc.leftMargin,
        doc.bottomMargin,
        doc.width,
        doc.height - 0.8*inch,  # Reduced height for continuation header
        id='later_page_frame',
        topPadding=0.8*inch  # Add padding at top for header
    )
    
    # Create header/footer handler
    header_handler = HeaderFooterCanvas(pi_number, posting_date, total_pages)
    
    # Create page templates
    first_page_template = PageTemplate(
        id='first_page',
        frames=[first_page_frame],
        onPage=lambda canvas, doc: None  # No header on first page
    )
    
    later_page_template = PageTemplate(
        id='later_pages',
        frames=[later_page_frame],
        onPage=header_handler
    )
    
    doc.addPageTemplates([first_page_template, later_page_template])
    
    elements = []
    pdf_styles = getSampleStyleSheet()
    
    # Custom styles - All font sizes reduced to match items table
    company_style = ParagraphStyle(
        'CompanyName',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,  # Reduced from 11
        textColor=DARK_BLUE,
        leading=11,
    )
    
    address_style = ParagraphStyle(
        'Address',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,  # Reduced from 9
        textColor=colors.black,
        leading=9,
    )
    
    normal_style = ParagraphStyle(
        'NormalPI',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=8,  # Reduced from 9
        textColor=colors.black,
    )
    
    bold_style = ParagraphStyle(
        'BoldPI',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,  # Reduced from 9
        textColor=colors.black,
    )
    
    small_style = ParagraphStyle(
        'SmallPI',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=8,
        textColor=colors.black,
    )
    
    gray_label = ParagraphStyle(
        'GrayLabel',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,  # Reduced from 8
        textColor=GRAY_TEXT,
    )
    
    title_style = ParagraphStyle(
        'PITitle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=10,  # Reduced from 14
        textColor=DARK_BLUE,
    )
    
    customer_bold = ParagraphStyle(
        'CustomerBold',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,  # Reduced from 10
        textColor=colors.black,
    )
    
    email_style = ParagraphStyle(
        'EmailStyle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,  # Reduced from 8
        textColor=HexColor('#0066CC'),
    )
    
    # ============ HELPER FUNCTION FOR SECTION HEADERS WITH LEFT BAR ============
    def create_section_header(text, bar_color=ORANGE, width=3*inch):
        """Creates a header with colored vertical bar on the left"""
        header_table = Table([
            ["", Paragraph(f"<b>{text}</b>", bold_style)]
        ], colWidths=[0.08*inch, width - 0.08*inch])
        header_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (0, 0), bar_color),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (0, 0), 0),
            ('RIGHTPADDING', (0, 0), (0, 0), 0),
            ('LEFTPADDING', (1, 0), (1, 0), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        return header_table
    
    # ============ LOAD LOGO ============
    logo_path = os.path.join(settings.BASE_DIR, 'media', 'footer-logo1.png')
    logo_img = None
    if os.path.exists(logo_path):
        try:
            # Bigger logo as per template
            logo_img = Image(logo_path, width=2.3*inch, height=0.9*inch)
        except Exception:
            logo_img = None
    
    # ============ FIRST PAGE HEADER SECTION ============
    # Left side - Logo and company info
    left_elements = []
    
    if logo_img:
        left_elements.append([logo_img])
    else:
        left_elements.append([Paragraph("<b>JUNAID</b>", company_style)])
    
    left_elements.append([Spacer(1, 0.1*inch)])
    left_elements.append([Paragraph("<b>Junaid Sanitary & Electrical Materials Trading (L.L.C)</b>", company_style)])
    left_elements.append([Spacer(1, 0.05*inch)])
    left_elements.append([Paragraph("Dubai Investment Park-2, Dubai", address_style)])
    left_elements.append([Paragraph("04-2367723", address_style)])
    left_elements.append([Paragraph("100225006400003", address_style)])
    
    left_table = Table(left_elements, colWidths=[3*inch])
    left_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]))
    
    # Right side - Title with orange bar on left
    title_with_bar = Table([
        ["", Paragraph("<b>PROFORMA INVOICE</b>", title_style)]
    ], colWidths=[0.1*inch, 3.9*inch])
    title_with_bar.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, 0), ORANGE),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (0, 0), 0),
        ('RIGHTPADDING', (0, 0), (0, 0), 0),
        ('LEFTPADDING', (1, 0), (1, 0), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    
    # Document info rows
    doc_info_header = Table([
        [Paragraph("Document Number", gray_label), 
         Paragraph("Document Date", gray_label), 
         Paragraph("Page", gray_label)],
    ], colWidths=[1.5*inch, 1.3*inch, 0.7*inch])
    
    doc_info_values = Table([
        [Paragraph(f"<b>{pi_number}</b>", bold_style), 
         Paragraph(f"<b>{posting_date}</b>", bold_style), 
         Paragraph(f"<b>1/{total_pages}</b>", bold_style)],
    ], colWidths=[1.5*inch, 1.3*inch, 0.7*inch])
    
    # Customer No & VAT Number row
    cust_vat_header = Table([
        [Paragraph("Customer No.", gray_label), 
         Paragraph("VAT Number - Business Partner", gray_label)],
    ], colWidths=[1.3*inch, 2.2*inch])
    
    vat_box_style = ParagraphStyle(
        'VATBox',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,  # Reduced from 9
        textColor=BLUE_TEXT,
    )
    
    arrow_cell = Table([
        [Paragraph("<font color='#E67E22'>➡</font>", ParagraphStyle('Arrow', fontSize=8)),  # Reduced from 10
         Paragraph(f"<b>{customer_code}</b>", bold_style)]
    ], colWidths=[0.2*inch, 1*inch])
    arrow_cell.setStyle(TableStyle([
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    
    vat_box = Table([
        [Paragraph(f"<b>{vat_number}</b>", vat_box_style)]
    ], colWidths=[2*inch])
    vat_box.setStyle(TableStyle([
        ('BOX', (0, 0), (0, 0), 1, BLUE_TEXT),
        ('LEFTPADDING', (0, 0), (0, 0), 3),
        ('TOPPADDING', (0, 0), (0, 0), 2),
        ('BOTTOMPADDING', (0, 0), (0, 0), 2),
    ]))
    
    cust_vat_values = Table([
        [arrow_cell, vat_box],
    ], colWidths=[1.3*inch, 2.2*inch])
    cust_vat_values.setStyle(TableStyle([
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    
    # LPO Date and LPO Ref row (removed Your Reference)
    ref_header = Table([
        [Paragraph("LPO DATE", gray_label), 
         Paragraph("LPO Ref", gray_label)],
    ], colWidths=[1.5*inch, 2.5*inch])
    
    ref_values = Table([
        [Paragraph(f"<b>{lpo_date}</b>", bold_style), 
         Paragraph(f"<b>{bp_reference}</b>", bold_style)],  # BP Reference in LPO Ref
    ], colWidths=[1.5*inch, 2.5*inch])
    
    # Your Contact row
    contact_header = Table([
        [Paragraph("Your Contact", gray_label)],
    ], colWidths=[3.5*inch])
    
    contact_values = Table([
        [Paragraph(f"<b>{salesman}</b>", bold_style)],
    ], colWidths=[3.5*inch])
    
    # Combine right column
    right_elements = [
        [title_with_bar],
        [Spacer(1, 0.05*inch)],
        [doc_info_header],
        [doc_info_values],
        [Spacer(1, 0.1*inch)],
        [cust_vat_header],
        [cust_vat_values],
        [Spacer(1, 0.1*inch)],
        [ref_header],
        [ref_values],
        [Spacer(1, 0.1*inch)],
        [contact_header],
        [contact_values],
    ]
    
    right_table = Table(right_elements, colWidths=[4*inch])
    right_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    # Combine header - use available width for proper alignment
    header_row = Table([[left_table, right_table]], colWidths=[3.2*inch, available_width - 3.2*inch])
    header_row.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    elements.append(header_row)
    elements.append(Spacer(1, 0.05*inch))  # Reduced from 0.1
    
    # ============ BLUE DOTTED SEPARATOR LINE ============
    # Create a blue dotted horizontal line matching available width
    separator_line = Drawing(available_width, 2)
    separator_line.add(Line(0, 1, available_width, 1, strokeColor=LIGHT_BLUE, strokeWidth=1, strokeDashArray=[2, 2]))
    elements.append(separator_line)
    elements.append(Spacer(1, 0.05*inch))  # Reduced from 0.1
    
    # ============ CUSTOMER DETAILS SECTION ============
    cust_left = []
    cust_left.append([Paragraph(f"<b>{customer_name}</b>", customer_bold)])
    cust_left.append([Spacer(1, 0.05*inch)])
    # Add address if available (from API)
    if customer_address:
        cust_left.append([Paragraph(f"{customer_address}", address_style)])
        cust_left.append([Spacer(1, 0.05*inch)])
    # Add PO BOX if available
    if customer_po_box:
        cust_left.append([Paragraph(f"PO BOX {customer_po_box}", address_style)])
        cust_left.append([Spacer(1, 0.05*inch)])
    # Add TEL if available (from API)
    if customer_tel:
        cust_left.append([Paragraph(f"TEL: {customer_tel}", address_style)])
    # Add FAX if available
    if customer_fax:
        cust_left.append([Paragraph(f"FAX: {customer_fax}", address_style)])
    # Add email if available
    if customer_email:
        cust_left.append([Spacer(1, 0.05*inch)])
        cust_left.append([Paragraph(f"{customer_email}", email_style)])
    
    cust_left_table = Table(cust_left, colWidths=[3.2*inch])
    cust_left_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]))
    
    cust_right = []
    cust_right.append([Paragraph("Delivery Address", gray_label)])
    cust_right.append([Spacer(1, 0.05*inch)])
    cust_right.append([Paragraph(f"<b>{customer_name}</b>", customer_bold)])
    
    cust_right_table = Table(cust_right, colWidths=[4*inch])
    cust_right_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]))
    
    cust_row = Table([[cust_left_table, cust_right_table]], colWidths=[3.2*inch, available_width - 3.2*inch])
    cust_row.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    elements.append(cust_row)
    elements.append(Spacer(1, 0.08*inch))  # Reduced from 0.15
    
    # ============ BLUE DOTTED SEPARATOR LINE ============
    separator_line2 = Drawing(available_width, 2)
    separator_line2.add(Line(0, 1, available_width, 1, strokeColor=LIGHT_BLUE, strokeWidth=1, strokeDashArray=[2, 2]))
    elements.append(separator_line2)
    elements.append(Spacer(1, 0.05*inch))  # Reduced from 0.1
    
    # ============ CURRENCY LABEL ============
    currency_style_right = ParagraphStyle('Currency', fontSize=8, alignment=TA_RIGHT)  # Reduced from 9
    currency_label = Table([
        ["", Paragraph("<b>Currency:</b>AED", currency_style_right)]
    ], colWidths=[available_width - 1.5*inch, 1.5*inch])
    currency_label.setStyle(TableStyle([
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(currency_label)
    elements.append(Spacer(1, 0.05*inch))
    
    # ============ LINE ITEMS TABLE ============
    table_header_style = ParagraphStyle(
        'TableHeader',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=7,  # Reduced from 8
        textColor=colors.black,
        alignment=TA_CENTER,
    )
    
    arrow_style = ParagraphStyle(
        'ArrowStyle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,  # Reduced from 9
        textColor=ORANGE,
    )
    
    red_style = ParagraphStyle(
        'RedStyle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,  # Reduced from 8 to match items table
        textColor=RED_TEXT,
        alignment=TA_CENTER,
    )
    
    line_num_style = ParagraphStyle(
        'LineNumStyle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        textColor=ORANGE,
        alignment=TA_CENTER,
    )
    
    # Build table data
    table_data = [[
        "",
        Paragraph("<b>Description</b>", table_header_style),
        Paragraph("<b>Item Code</b>", table_header_style),
        Paragraph("<b>Quantity</b>", table_header_style),
        Paragraph("<b>UoM</b>", table_header_style),
        Paragraph("<b>Price</b>", table_header_style),
        Paragraph("<b>Tax %</b>", table_header_style),
        Paragraph("<b>Total</b>", table_header_style),
    ]]
    
    for item in items_data:
        arrow_code = Table([
            [Paragraph("➡", arrow_style), Paragraph(item['item_no'], small_style)]
        ], colWidths=[0.15*inch, 0.65*inch])
        arrow_code.setStyle(TableStyle([
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        
        table_data.append([
            Paragraph(f"<b>{item['line_num']}</b>", line_num_style),
            Paragraph(item['description'], small_style),
            arrow_code,
            Paragraph(f"{item['quantity']:,.0f}", ParagraphStyle('Qty', fontSize=7, alignment=TA_CENTER)),  # Reduced from 8
            Paragraph(item['uom'], ParagraphStyle('UoM', fontSize=7, alignment=TA_CENTER)),  # Reduced from 8
            Paragraph(f"{item['unit_price']:,.2f}", ParagraphStyle('Price', fontSize=7, alignment=TA_RIGHT)),  # Reduced from 8
            Paragraph(f"{item['tax_rate']:.2f}", red_style),
            Paragraph(f"{item['line_total']:,.2f}", ParagraphStyle('Total', fontSize=7, alignment=TA_RIGHT)),  # Reduced from 8
        ])
    
    # Calculate column widths to fit available width
    # Line, Description, Item Code, Quantity, UoM, Price, Tax %, Total
    # Reduced Tax % and Total widths, increased Description width
    base_widths = [0.35*inch, 2.65*inch, 0.85*inch, 0.7*inch, 0.5*inch, 0.7*inch, 0.4*inch, 0.85*inch]
    total_base_width = sum(base_widths)
    if total_base_width > available_width:
        # Scale down proportionally if needed
        scale = available_width / total_base_width
        col_widths = [w * scale for w in base_widths]
    else:
        # Adjust last column to fill remaining space
        col_widths = base_widths.copy()
        col_widths[-1] = available_width - sum(col_widths[:-1])
    
    items_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    items_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), LIGHT_GRAY),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 7),  # Reduced from 8 to fit more items
        ("ALIGN", (0, 0), (-1, 0), "CENTER"),
        ("LINEBELOW", (0, 0), (-1, 0), 1, HexColor('#CCCCCC')),
        ("LINEBELOW", (0, 1), (-1, -1), 0.5, HexColor('#EEEEEE')),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("FONTSIZE", (0, 1), (-1, -1), 7),  # Reduced from 8 to fit more items
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),  # Reduced from 3
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),  # Reduced from 3
        ("TOPPADDING", (0, 0), (-1, -1), 3),  # Reduced from 6 to fit more rows
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),  # Reduced from 6 to fit more rows
        ("ALIGN", (0, 1), (0, -1), "CENTER"),
        ("ALIGN", (3, 1), (3, -1), "CENTER"),
        ("ALIGN", (4, 1), (4, -1), "CENTER"),
        ("ALIGN", (5, 1), (5, -1), "RIGHT"),
        ("ALIGN", (6, 1), (6, -1), "CENTER"),
        ("ALIGN", (7, 1), (7, -1), "RIGHT"),
    ]))
    
    elements.append(items_table)
    elements.append(Spacer(1, 0.1*inch))  # Reduced spacing from 0.2
    
    # ============ TAX DETAILS & TOTALS SECTION ============
    # Tax Details header with left bar
    tax_header = create_section_header("Tax Details", ORANGE, 1.5*inch)
    
    # Tax Details table with borders
    tax_table_header = [
        Paragraph("<b>Tax %</b>", ParagraphStyle('TaxTH', fontSize=7, alignment=TA_CENTER)),  # Reduced from 8
        Paragraph("<b>Base Amount</b>", ParagraphStyle('TaxTH', fontSize=7, alignment=TA_CENTER)),  # Reduced from 8
        Paragraph("<b>Tax</b>", ParagraphStyle('TaxTH', fontSize=7, alignment=TA_CENTER)),  # Reduced from 8
        Paragraph("<b>Gross</b>", ParagraphStyle('TaxTH', fontSize=7, alignment=TA_CENTER)),  # Reduced from 8
    ]
    tax_table_values = [
        f"{vat_rate:.2f}",
        f"{total_before_tax:,.2f}",
        f"{vat_amount:,.2f}",
        f"{grand_total:,.2f}",
    ]
    
    tax_table = Table([tax_table_header, tax_table_values], colWidths=[0.6*inch, 1.2*inch, 0.9*inch, 1.1*inch])
    tax_table.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 7),  # Reduced from 8
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("BOX", (0, 0), (-1, -1), 1, HexColor('#CCCCCC')),  # Outer border
        ("LINEBELOW", (0, 0), (-1, 0), 1, HexColor('#CCCCCC')),  # Line below header
        ("LINEBEFORE", (1, 0), (1, -1), 0.5, HexColor('#CCCCCC')),  # Vertical lines
        ("LINEBEFORE", (2, 0), (2, -1), 0.5, HexColor('#CCCCCC')),
        ("LINEBEFORE", (3, 0), (3, -1), 0.5, HexColor('#CCCCCC')),
        ("BACKGROUND", (0, 0), (-1, 0), LIGHT_GRAY),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    
    # Totals on right side with blue dotted lines
    totals_label_style = ParagraphStyle('TotalsLabel', fontSize=8, fontName='Helvetica-Bold', textColor=HexColor('#333333'))  # Reduced from 9
    totals_value_style = ParagraphStyle('TotalsValue', fontSize=8, fontName='Helvetica-Bold', alignment=TA_RIGHT, textColor=HexColor('#1E3A5F'))  # Reduced from 9
    
    # Create totals with dotted line separators between label and value
    # Show discount percentage if discount exists (positive or negative)
    if discount_percent != 0:
        discount_label = f"<b>Discount Subtotal:</b> {discount_percent:.2f}%"
    else:
        discount_label = "<b>Discount Subtotal:</b>"
    
    # Format discount amount with proper sign (negative discounts will show as negative)
    discount_display = f"<b>AED {discount_amount:,.2f}</b>"
    
    totals_data = [
        [Paragraph("<b>Order Subtotal:</b>", totals_label_style), Paragraph(f"<b>AED {subtotal:,.2f}</b>", totals_value_style)],
        [Paragraph(discount_label, totals_label_style), Paragraph(discount_display, totals_value_style)],
        [Paragraph("<b>Total Before Tax:</b>", totals_label_style), Paragraph(f"<b>AED {total_before_tax:,.2f}</b>", totals_value_style)],
        [Paragraph("<b>Total Tax Amount:</b>", totals_label_style), Paragraph(f"<b>AED {vat_amount:,.2f}</b>", totals_value_style)],
        [Paragraph("<b>Total Amount:</b>", totals_label_style), Paragraph(f"<b>AED {grand_total:,.2f}</b>", totals_value_style)],
    ]
    
    totals_table = Table(totals_data, colWidths=[1.5*inch, 1.5*inch])
    totals_table.setStyle(TableStyle([
        ("ALIGN", (0, 0), (0, -1), "LEFT"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),  # Reduced from 9
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        # Blue dotted lines between rows
        ("LINEBELOW", (0, 0), (-1, 0), 1, LIGHT_BLUE, 1, (2, 2)),  # dotted line
        ("LINEBELOW", (0, 1), (-1, 1), 1, LIGHT_BLUE, 1, (2, 2)),
        ("LINEBELOW", (0, 2), (-1, 2), 1, LIGHT_BLUE, 1, (2, 2)),
        ("LINEBELOW", (0, 3), (-1, 3), 1, LIGHT_BLUE, 1, (2, 2)),
        # Yellow/gold background for Total Amount row
        ("BACKGROUND", (0, -1), (-1, -1), GOLD_BG),
    ]))
    
    # Combine tax section
    left_section = Table([
        [tax_header],
        [Spacer(1, 0.08*inch)],
        [tax_table]
    ], colWidths=[3.8*inch])
    left_section.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    # Adjust summary row to use available width with proper spacing
    left_section_width = available_width * 0.55  # 55% for tax details
    right_section_width = available_width * 0.45  # 45% for totals
    summary_row = Table([[left_section, totals_table]], colWidths=[left_section_width, right_section_width])
    summary_row.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),  # Align totals to right
    ]))
    elements.append(summary_row)
    elements.append(Spacer(1, 0.2*inch))
    
    # ============ ADDITIONAL EXPENSES ============
    exp_header = create_section_header("Additional Expenses", ORANGE, 1.8*inch)
    
    # Additional expenses row with proper spacing
    shipping_label = Table([
        [exp_header, "", Paragraph("<b>Shipping Type:</b>", bold_style), ""]
    ], colWidths=[2*inch, available_width - 4.5*inch, 1.2*inch, 1.3*inch])
    shipping_label.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('ALIGN', (2, 0), (2, 0), 'RIGHT'),
    ]))
    elements.append(shipping_label)
    elements.append(Spacer(1, 0.15*inch))
    
    # ============ TERMS & CONDITIONS ============
    terms_text = pi.remarks if pi.remarks else ""
    
    # Terms header with left bar (blue) - use available width
    terms_header = Table([
        ["", Paragraph("<b>TERMS & CONDITIONS:-</b>", bold_style)]
    ], colWidths=[0.08*inch, available_width - 0.08*inch])
    terms_header.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, 0), BLUE_BAR),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (0, 0), 0),
        ('RIGHTPADDING', (0, 0), (0, 0), 0),
        ('LEFTPADDING', (1, 0), (1, 0), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(terms_header)
    
    if terms_text:
        # Split text by newlines and format each line separately
        lines = terms_text.split('\n')
        terms_rows = []
        for line in lines:
            line = line.strip()
            if line:  # Only add non-empty lines
                terms_rows.append([Paragraph(line, normal_style)])
            else:
                # Add empty row for spacing
                terms_rows.append([Paragraph("&nbsp;", normal_style)])
        
        if terms_rows:
            terms_content = Table(terms_rows, colWidths=[available_width])
            terms_content.setStyle(TableStyle([
                ('LEFTPADDING', (0, 0), (-1, -1), 5),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ]))
            elements.append(terms_content)
    
    elements.append(Spacer(1, 0.3*inch))
    
    # ============ FOOTER ============
    footer_text = Table([
        [Paragraph("<i>With Best Regards,</i>", normal_style)],
        [Spacer(1, 0.15*inch)],
        [Paragraph("Prepared By <b>ANISH/ADIL</b>- sales support email <b>sales@junaid.ae</b>", normal_style)],
    ], colWidths=[available_width])
    footer_text.setStyle(TableStyle([
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(footer_text)
    
    # Build PDF with page template switching
    def on_first_page(canvas, doc):
        pass  # No special header on first page
    
    def on_later_pages(canvas, doc):
        header_handler(canvas, doc)
    
    # Use multiBuild to handle page template switching
    from reportlab.platypus.doctemplate import NextPageTemplate
    
    # Insert template switch after first page worth of content
    # This is a simplified approach - the actual page break will be handled automatically
    
    doc.build(elements)
    
    pdf_content = buffer.getvalue()
    buffer.close()
    response.write(pdf_content)
    return response


@login_required
def export_old_pi_pdf(request, q_number):
    """
    Export Old PI (SAPQuotation) as PDF using the PI format.
    This is for quotations where salesman_name='PI' and status='Open'.
    """
    quotation = get_object_or_404(SAPQuotation, q_number=q_number)
    
    # Enforce scope - check if user has access to this quotation
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPQuotation.objects.filter(
            Q(pk=quotation.pk) & salesman_scope_q(request.user)
        ).exists()
        if not allowed:
            raise Http404("Quotation not found")
    
    quotation_items = quotation.items.all().order_by('id')
    
    # Build items list from quotation items
    items_data = []
    subtotal = Decimal("0")
    line_counter = 1
    
    for item in quotation_items:
        qty = item.quantity or Decimal("0")
        # Use row_total if available, otherwise calculate from price * quantity
        if item.row_total:
            row_total = item.row_total
        else:
            row_total = (item.price * qty).quantize(Decimal("0.01"))
        
        # Calculate unit price
        if qty and qty != 0:
            unit_price = (row_total / qty).quantize(Decimal("0.01"))
        else:
            unit_price = Decimal("0.00")
        
        line_total = row_total.quantize(Decimal("0.01"))
        subtotal += line_total
        
        items_data.append({
            'line_num': f"{line_counter:03d}",
            'item_no': item.item_no or "-",
            'description': item.description,
            'quantity': qty,
            'uom': 'PCS',
            'unit_price': unit_price,
            'tax_rate': Decimal("5.00"),
            'line_total': line_total,
        })
        line_counter += 1
    
    # Calculate totals - assume no discount for old PIs
    discount_percent = Decimal("0.00")
    discount_amount = Decimal("0.00")
    total_before_tax = subtotal.quantize(Decimal("0.01"))
    vat_rate = Decimal("5.00")
    vat_amount = (total_before_tax * vat_rate / 100).quantize(Decimal("0.01"))
    grand_total = (total_before_tax + vat_amount).quantize(Decimal("0.01"))
    
    # Colors matching the PI format
    DARK_BLUE = HexColor('#1E3A5F')
    ORANGE = HexColor('#f0ab00')
    LIGHT_GRAY = HexColor('#F5F5F5')
    GRAY_TEXT = HexColor('#808080')
    BLUE_TEXT = HexColor('#2E5090')
    RED_TEXT = HexColor('#C0392B')
    GOLD_BG = HexColor('#FEF3C7')
    BLUE_BAR = HexColor('#4A90D9')
    LIGHT_BLUE = HexColor('#4A90D9')
    
    # Get data from quotation
    customer_name = quotation.customer_name or ""
    customer_code = quotation.customer_code or ""
    bp_reference = str(quotation.bp_reference_no).strip() if quotation.bp_reference_no else ""
    posting_date = quotation.posting_date.strftime('%d.%m.%y') if quotation.posting_date else ''
    salesman = 'PI'  # Default
    
    # Get customer data and salesman name from Customer model
    customer_address = ""
    customer_tel = ""
    customer_email = ""
    customer_po_box = ""
    customer_fax = ""
    
    if customer_code:
        try:
            customer = Customer.objects.filter(customer_code=customer_code).first()
            if customer:
                customer_address = customer.address or ""
                customer_tel = customer.phone_number or ""
                customer_email = getattr(customer, 'email', '') or ""
                customer_po_box = getattr(customer, 'po_box', '') or ""
                customer_fax = getattr(customer, 'fax', '') or ""
                # Get salesman name from customer
                if customer.salesman:
                    salesman = customer.salesman.salesman_name
        except Exception:
            pass
    
    # If salesman not found by code, try by customer name (case-insensitive)
    if salesman == 'PI' and customer_name:
        try:
            customer = Customer.objects.filter(customer_name__iexact=customer_name).first()
            if customer and customer.salesman:
                salesman = customer.salesman.salesman_name
        except Exception:
            pass
    
    # Check if customer name is 'DEBIT CUSTOMER ( CASH )' - keep as PI
    if customer_name and 'DEBIT CUSTOMER ( CASH )' in customer_name.upper():
        salesman = 'PI'
    
    # Estimate total pages
    items_per_first_page = 10
    items_per_continuation_page = 20
    total_items = len(items_data)
    
    if total_items <= items_per_first_page:
        total_pages = 1
    else:
        remaining_items = total_items - items_per_first_page
        additional_pages = (remaining_items + items_per_continuation_page - 1) // items_per_continuation_page
        total_pages = 1 + additional_pages
    
    # Generate PDF
    response = HttpResponse(content_type="application/pdf")
    response['Content-Disposition'] = f'attachment; filename="PI_{q_number}.pdf"'
    
    buffer = BytesIO()
    
    # Create custom document with page templates (same structure as PI)
    margin = 0.3*inch
    doc = BaseDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
    )
    
    available_width = A4[0] - (2 * margin)
    
    # Define frames
    first_page_frame = Frame(
        doc.leftMargin,
        doc.bottomMargin,
        doc.width,
        doc.height,
        id='first_page_frame'
    )
    
    later_page_frame = Frame(
        doc.leftMargin,
        doc.bottomMargin,
        doc.width,
        doc.height - 0.8*inch,
        id='later_page_frame',
        topPadding=0.8*inch
    )
    
    # Create header/footer handler
    header_handler = HeaderFooterCanvas(q_number, posting_date, total_pages)
    
    first_page_template = PageTemplate(
        id='first_page',
        frames=[first_page_frame],
        onPage=lambda canvas, doc: None
    )
    
    later_page_template = PageTemplate(
        id='later_pages',
        frames=[later_page_frame],
        onPage=header_handler
    )
    
    doc.addPageTemplates([first_page_template, later_page_template])
    
    elements = []
    pdf_styles = getSampleStyleSheet()
    
    # Import TA_RIGHT, TA_CENTER for alignment
    from reportlab.lib.enums import TA_RIGHT, TA_CENTER
    
    # Custom styles (same as PI format)
    company_style = ParagraphStyle(
        'CompanyName',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        textColor=DARK_BLUE,
        leading=11,
    )
    
    address_style = ParagraphStyle(
        'Address',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=colors.black,
        leading=9,
    )
    
    normal_style = ParagraphStyle(
        'NormalPI',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=8,
        textColor=colors.black,
    )
    
    bold_style = ParagraphStyle(
        'BoldPI',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,
        textColor=colors.black,
    )
    
    small_style = ParagraphStyle(
        'SmallPI',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=8,
        textColor=colors.black,
    )
    
    gray_label = ParagraphStyle(
        'GrayLabel',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=GRAY_TEXT,
    )
    
    title_style = ParagraphStyle(
        'PITitle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=10,
        textColor=DARK_BLUE,
    )
    
    customer_bold = ParagraphStyle(
        'CustomerBold',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,
        textColor=colors.black,
    )
    
    email_style = ParagraphStyle(
        'EmailStyle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=HexColor('#0066CC'),
    )
    
    # Helper function for section headers
    def create_section_header(text, bar_color=ORANGE, width=3*inch):
        header_table = Table([
            ["", Paragraph(f"<b>{text}</b>", bold_style)]
        ], colWidths=[0.08*inch, width - 0.08*inch])
        header_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (0, 0), bar_color),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (0, 0), 0),
            ('RIGHTPADDING', (0, 0), (0, 0), 0),
            ('LEFTPADDING', (1, 0), (1, 0), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        return header_table
    
    # Load logo
    logo_path = os.path.join(settings.BASE_DIR, 'media', 'footer-logo1.png')
    logo_img = None
    if os.path.exists(logo_path):
        try:
            logo_img = Image(logo_path, width=2.3*inch, height=0.9*inch)
        except Exception:
            logo_img = None
    
    # First page header section (same structure as export_pi_pdf)
    left_elements = []
    if logo_img:
        left_elements.append([logo_img])
    else:
        left_elements.append([Paragraph("<b>JUNAID</b>", company_style)])
    
    left_elements.append([Spacer(1, 0.1*inch)])
    left_elements.append([Paragraph("<b>Junaid Sanitary & Electrical Materials Trading (L.L.C)</b>", company_style)])
    left_elements.append([Spacer(1, 0.05*inch)])
    left_elements.append([Paragraph("Dubai Investment Park-2, Dubai", address_style)])
    left_elements.append([Paragraph("04-2367723", address_style)])
    left_elements.append([Paragraph("100225006400003", address_style)])
    
    left_table = Table(left_elements, colWidths=[3*inch])
    left_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]))
    
    # Right side - Title with orange bar
    title_with_bar = Table([
        ["", Paragraph("<b>PROFORMA INVOICE</b>", title_style)]
    ], colWidths=[0.1*inch, 3.9*inch])
    title_with_bar.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, 0), ORANGE),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (0, 0), 0),
        ('RIGHTPADDING', (0, 0), (0, 0), 0),
        ('LEFTPADDING', (1, 0), (1, 0), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    
    # Document info rows
    doc_info_header = Table([
        [Paragraph("Document Number", gray_label), 
         Paragraph("Document Date", gray_label), 
         Paragraph("Page", gray_label)],
    ], colWidths=[1.5*inch, 1.3*inch, 0.7*inch])
    
    doc_info_values = Table([
        [Paragraph(f"<b>{q_number}</b>", bold_style), 
         Paragraph(f"<b>{posting_date}</b>", bold_style), 
         Paragraph(f"<b>1/{total_pages}</b>", bold_style)],
    ], colWidths=[1.5*inch, 1.3*inch, 0.7*inch])
    
    # Customer No row (removed VAT Number)
    cust_header = Table([
        [Paragraph("Customer No.", gray_label)],
    ], colWidths=[3.5*inch])
    
    arrow_cell = Table([
        [Paragraph("<font color='#E67E22'>➡</font>", ParagraphStyle('Arrow', fontSize=8)),
         Paragraph(f"<b>{customer_code}</b>", bold_style)]
    ], colWidths=[0.2*inch, 3.3*inch])
    arrow_cell.setStyle(TableStyle([
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    
    cust_values = Table([
        [arrow_cell],
    ], colWidths=[3.5*inch])
    cust_values.setStyle(TableStyle([
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    
    # LPO Ref row (removed LPO Date)
    ref_header = Table([
        [Paragraph("LPO Ref", gray_label)],
    ], colWidths=[3.5*inch])
    
    ref_values = Table([
        [Paragraph(f"<b>{bp_reference}</b>", bold_style)],
    ], colWidths=[3.5*inch])
    
    # Your Contact row
    contact_header = Table([
        [Paragraph("Your Contact", gray_label)],
    ], colWidths=[3.5*inch])
    
    contact_values = Table([
        [Paragraph(f"<b>{salesman}</b>", bold_style)],
    ], colWidths=[3.5*inch])
    
    # Combine right column
    right_elements = [
        [title_with_bar],
        [Spacer(1, 0.05*inch)],
        [doc_info_header],
        [doc_info_values],
        [Spacer(1, 0.1*inch)],
        [cust_header],
        [cust_values],
        [Spacer(1, 0.1*inch)],
        [ref_header],
        [ref_values],
        [Spacer(1, 0.1*inch)],
        [contact_header],
        [contact_values],
    ]
    
    right_table = Table(right_elements, colWidths=[4*inch])
    right_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    # Combine header
    header_row = Table([[left_table, right_table]], colWidths=[3.2*inch, available_width - 3.2*inch])
    header_row.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    elements.append(header_row)
    elements.append(Spacer(1, 0.05*inch))
    
    # Blue dotted separator line
    separator_line = Drawing(available_width, 2)
    separator_line.add(Line(0, 1, available_width, 1, strokeColor=LIGHT_BLUE, strokeWidth=1, strokeDashArray=[2, 2]))
    elements.append(separator_line)
    elements.append(Spacer(1, 0.05*inch))
    
    # Customer details section
    cust_left = []
    cust_left.append([Paragraph(f"<b>{customer_name}</b>", customer_bold)])
    cust_left.append([Spacer(1, 0.05*inch)])
    if customer_address:
        cust_left.append([Paragraph(f"{customer_address}", address_style)])
        cust_left.append([Spacer(1, 0.05*inch)])
    if customer_po_box:
        cust_left.append([Paragraph(f"PO BOX {customer_po_box}", address_style)])
        cust_left.append([Spacer(1, 0.05*inch)])
    if customer_tel:
        cust_left.append([Paragraph(f"TEL: {customer_tel}", address_style)])
    if customer_fax:
        cust_left.append([Paragraph(f"FAX: {customer_fax}", address_style)])
    if customer_email:
        cust_left.append([Spacer(1, 0.05*inch)])
        cust_left.append([Paragraph(f"{customer_email}", email_style)])
    
    cust_left_table = Table(cust_left, colWidths=[3.2*inch])
    cust_left_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]))
    
    cust_right = []
    cust_right.append([Paragraph("Delivery Address", gray_label)])
    cust_right.append([Spacer(1, 0.05*inch)])
    cust_right.append([Paragraph(f"<b>{customer_name}</b>", customer_bold)])
    
    cust_right_table = Table(cust_right, colWidths=[4*inch])
    cust_right_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]))
    
    cust_row = Table([[cust_left_table, cust_right_table]], colWidths=[3.2*inch, available_width - 3.2*inch])
    cust_row.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    elements.append(cust_row)
    elements.append(Spacer(1, 0.08*inch))
    
    # Blue dotted separator line
    separator_line2 = Drawing(available_width, 2)
    separator_line2.add(Line(0, 1, available_width, 1, strokeColor=LIGHT_BLUE, strokeWidth=1, strokeDashArray=[2, 2]))
    elements.append(separator_line2)
    elements.append(Spacer(1, 0.05*inch))
    
    # Currency label
    currency_style_right = ParagraphStyle('Currency', fontSize=8, alignment=TA_RIGHT)
    currency_label = Table([
        ["", Paragraph("<b>Currency:</b>AED", currency_style_right)]
    ], colWidths=[available_width - 1.5*inch, 1.5*inch])
    currency_label.setStyle(TableStyle([
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(currency_label)
    elements.append(Spacer(1, 0.05*inch))
    
    # Line items table
    table_header_style = ParagraphStyle(
        'TableHeader',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=7,
        textColor=colors.black,
        alignment=TA_CENTER,
    )
    
    arrow_style = ParagraphStyle(
        'ArrowStyle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=ORANGE,
    )
    
    red_style = ParagraphStyle(
        'RedStyle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=RED_TEXT,
        alignment=TA_CENTER,
    )
    
    line_num_style = ParagraphStyle(
        'LineNumStyle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        textColor=ORANGE,
        alignment=TA_CENTER,
    )
    
    # Build table data
    table_data = [[
        "",
        Paragraph("<b>Description</b>", table_header_style),
        Paragraph("<b>Item Code</b>", table_header_style),
        Paragraph("<b>Quantity</b>", table_header_style),
        Paragraph("<b>UoM</b>", table_header_style),
        Paragraph("<b>Price</b>", table_header_style),
        Paragraph("<b>Tax %</b>", table_header_style),
        Paragraph("<b>Total</b>", table_header_style),
    ]]
    
    for item in items_data:
        arrow_code = Table([
            [Paragraph("➡", arrow_style), Paragraph(item['item_no'], small_style)]
        ], colWidths=[0.15*inch, 0.65*inch])
        arrow_code.setStyle(TableStyle([
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        
        table_data.append([
            Paragraph(f"<b>{item['line_num']}</b>", line_num_style),
            Paragraph(item['description'], small_style),
            arrow_code,
            Paragraph(f"{item['quantity']:,.0f}", ParagraphStyle('Qty', fontSize=7, alignment=TA_CENTER)),
            Paragraph(item['uom'], ParagraphStyle('UoM', fontSize=7, alignment=TA_CENTER)),
            Paragraph(f"{item['unit_price']:,.2f}", ParagraphStyle('Price', fontSize=7, alignment=TA_RIGHT)),
            Paragraph(f"{item['tax_rate']:.2f}", red_style),
            Paragraph(f"{item['line_total']:,.2f}", ParagraphStyle('Total', fontSize=7, alignment=TA_RIGHT)),
        ])
    
    # Column widths
    base_widths = [0.35*inch, 2.65*inch, 0.85*inch, 0.7*inch, 0.5*inch, 0.7*inch, 0.4*inch, 0.85*inch]
    total_base_width = sum(base_widths)
    if total_base_width > available_width:
        scale = available_width / total_base_width
        col_widths = [w * scale for w in base_widths]
    else:
        col_widths = base_widths.copy()
        col_widths[-1] = available_width - sum(col_widths[:-1])
    
    items_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    items_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), LIGHT_GRAY),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 7),
        ("ALIGN", (0, 0), (-1, 0), "CENTER"),
        ("LINEBELOW", (0, 0), (-1, 0), 1, HexColor('#CCCCCC')),
        ("LINEBELOW", (0, 1), (-1, -1), 0.5, HexColor('#EEEEEE')),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("FONTSIZE", (0, 1), (-1, -1), 7),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("ALIGN", (0, 1), (0, -1), "CENTER"),
        ("ALIGN", (3, 1), (3, -1), "CENTER"),
        ("ALIGN", (4, 1), (4, -1), "CENTER"),
        ("ALIGN", (5, 1), (5, -1), "RIGHT"),
        ("ALIGN", (6, 1), (6, -1), "CENTER"),
        ("ALIGN", (7, 1), (7, -1), "RIGHT"),
    ]))
    
    elements.append(items_table)
    elements.append(Spacer(1, 0.1*inch))
    
    # Tax details & totals section
    tax_header = create_section_header("Tax Details", ORANGE, 1.5*inch)
    
    tax_table_header = [
        Paragraph("<b>Tax %</b>", ParagraphStyle('TaxTH', fontSize=7, alignment=TA_CENTER)),
        Paragraph("<b>Base Amount</b>", ParagraphStyle('TaxTH', fontSize=7, alignment=TA_CENTER)),
        Paragraph("<b>Tax</b>", ParagraphStyle('TaxTH', fontSize=7, alignment=TA_CENTER)),
        Paragraph("<b>Gross</b>", ParagraphStyle('TaxTH', fontSize=7, alignment=TA_CENTER)),
    ]
    tax_table_values = [
        f"{vat_rate:.2f}",
        f"{total_before_tax:,.2f}",
        f"{vat_amount:,.2f}",
        f"{grand_total:,.2f}",
    ]
    
    tax_table = Table([tax_table_header, tax_table_values], colWidths=[0.6*inch, 1.2*inch, 0.9*inch, 1.1*inch])
    tax_table.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("BOX", (0, 0), (-1, -1), 1, HexColor('#CCCCCC')),
        ("LINEBELOW", (0, 0), (-1, 0), 1, HexColor('#CCCCCC')),
        ("LINEBEFORE", (1, 0), (1, -1), 0.5, HexColor('#CCCCCC')),
        ("LINEBEFORE", (2, 0), (2, -1), 0.5, HexColor('#CCCCCC')),
        ("LINEBEFORE", (3, 0), (3, -1), 0.5, HexColor('#CCCCCC')),
        ("BACKGROUND", (0, 0), (-1, 0), LIGHT_GRAY),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    
    # Totals on right side
    totals_label_style = ParagraphStyle('TotalsLabel', fontSize=8, fontName='Helvetica-Bold', textColor=HexColor('#333333'))
    totals_value_style = ParagraphStyle('TotalsValue', fontSize=8, fontName='Helvetica-Bold', alignment=TA_RIGHT, textColor=HexColor('#1E3A5F'))
    
    discount_label = "<b>Discount Subtotal:</b>"
    discount_display = f"<b>AED {discount_amount:,.2f}</b>"
    
    totals_data = [
        [Paragraph("<b>Order Subtotal:</b>", totals_label_style), Paragraph(f"<b>AED {subtotal:,.2f}</b>", totals_value_style)],
        [Paragraph(discount_label, totals_label_style), Paragraph(discount_display, totals_value_style)],
        [Paragraph("<b>Total Before Tax:</b>", totals_label_style), Paragraph(f"<b>AED {total_before_tax:,.2f}</b>", totals_value_style)],
        [Paragraph("<b>Total Tax Amount:</b>", totals_label_style), Paragraph(f"<b>AED {vat_amount:,.2f}</b>", totals_value_style)],
        [Paragraph("<b>Total Amount:</b>", totals_label_style), Paragraph(f"<b>AED {grand_total:,.2f}</b>", totals_value_style)],
    ]
    
    totals_table = Table(totals_data, colWidths=[1.5*inch, 1.5*inch])
    totals_table.setStyle(TableStyle([
        ("ALIGN", (0, 0), (0, -1), "LEFT"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LINEBELOW", (0, 0), (-1, 0), 1, LIGHT_BLUE, 1, (2, 2)),
        ("LINEBELOW", (0, 1), (-1, 1), 1, LIGHT_BLUE, 1, (2, 2)),
        ("LINEBELOW", (0, 2), (-1, 2), 1, LIGHT_BLUE, 1, (2, 2)),
        ("LINEBELOW", (0, 3), (-1, 3), 1, LIGHT_BLUE, 1, (2, 2)),
        ("BACKGROUND", (0, -1), (-1, -1), GOLD_BG),
    ]))
    
    # Combine tax section
    left_section = Table([
        [tax_header],
        [Spacer(1, 0.08*inch)],
        [tax_table]
    ], colWidths=[3.8*inch])
    left_section.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    left_section_width = available_width * 0.55
    right_section_width = available_width * 0.45
    summary_row = Table([[left_section, totals_table]], colWidths=[left_section_width, right_section_width])
    summary_row.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
    ]))
    elements.append(summary_row)
    elements.append(Spacer(1, 0.2*inch))
    
    # Additional expenses
    exp_header = create_section_header("Additional Expenses", ORANGE, 1.8*inch)
    shipping_label = Table([
        [exp_header, "", Paragraph("<b>Shipping Type:</b>", bold_style), ""]
    ], colWidths=[2*inch, available_width - 4.5*inch, 1.2*inch, 1.3*inch])
    shipping_label.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('ALIGN', (2, 0), (2, 0), 'RIGHT'),
    ]))
    elements.append(shipping_label)
    elements.append(Spacer(1, 0.15*inch))
    
    # Terms & conditions - use default text
    default_terms = """Note: Cheque to be prepared in favor of: 
1) JUNAID SANITARY & ELECTRICAL MAT. TRDG. LLC 
Tax Registration Number 100225006400003
2) PAYMENT : As per credit terms
3)  DELIVERY: Ex-Stock Subject to Receipt of cheque copy against this Proforma Invoice within 4 working days"""
    
    terms_text = quotation.remarks if quotation.remarks else default_terms
    
    terms_header = Table([
        ["", Paragraph("<b>TERMS & CONDITIONS:-</b>", bold_style)]
    ], colWidths=[0.08*inch, available_width - 0.08*inch])
    terms_header.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, 0), BLUE_BAR),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (0, 0), 0),
        ('RIGHTPADDING', (0, 0), (0, 0), 0),
        ('LEFTPADDING', (1, 0), (1, 0), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(terms_header)
    
    if terms_text:
        lines = terms_text.split('\n')
        terms_rows = []
        for line in lines:
            line = line.strip()
            if line:
                terms_rows.append([Paragraph(f"• {line}", normal_style)])
        if terms_rows:
            terms_table = Table(terms_rows, colWidths=[available_width])
            terms_table.setStyle(TableStyle([
                ('LEFTPADDING', (0, 0), (-1, -1), 5),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ]))
            elements.append(terms_table)
    
    elements.append(Spacer(1, 0.3*inch))
    
    # Footer
    footer_text = Table([
        [Paragraph("<i>With Best Regards,</i>", normal_style)],
        [Spacer(1, 0.15*inch)],
        [Paragraph("Prepared By <b>ANISH/ADIL</b>- sales support email <b>sales@junaid.ae</b>", normal_style)],
    ], colWidths=[available_width])
    footer_text.setStyle(TableStyle([
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(footer_text)
    
    # Build PDF
    doc.build(elements)
    
    pdf_content = buffer.getvalue()
    buffer.close()
    response.write(pdf_content)
    return response


def calculate_pi_grand_total(pi):
    """
    Calculate grand total (including VAT) for a Proforma Invoice.
    Returns Decimal grand total.
    """
    subtotal = Decimal("0")
    
    # Get PI lines with calculated unit prices
    for line in pi.lines.all().order_by('line_no', 'id'):
        so_item = line.so_item
        if not so_item:
            # Fallback: try to find by salesorder and line_no
            so_item = SAPSalesorderItem.objects.filter(
                salesorder=pi.salesorder,
                line_no=line.line_no
            ).first()
        
        if not so_item:
            # Second fallback: try by item_no and line_no
            so_item = SAPSalesorderItem.objects.filter(
                salesorder=pi.salesorder,
                item_no=line.item_no,
                line_no=line.line_no
            ).first()
        
        if so_item:
            qty = so_item.quantity or Decimal("0")
            row_total = so_item.row_total or Decimal("0")
            # Calculate unit price from row_total/qty
            if qty and qty != 0 and row_total:
                unit_price = (row_total / qty).quantize(Decimal("0.01"))
            else:
                unit_price = Decimal("0.00")
        else:
            unit_price = Decimal("0.00")
        
        line_total = (unit_price * line.quantity).quantize(Decimal("0.01"))
        subtotal += line_total
    
    # Apply discount
    discount_percentage = pi.salesorder.discount_percentage or Decimal("0.00")
    discount_amount = (subtotal * discount_percentage / 100).quantize(Decimal("0.01"))
    total_before_tax = (subtotal - discount_amount).quantize(Decimal("0.01"))
    
    # Calculate VAT (5%)
    vat_rate = Decimal("0.05")
    vat_amount = (total_before_tax * vat_rate).quantize(Decimal("0.01"))
    
    # Grand total
    grand_total = (total_before_tax + vat_amount).quantize(Decimal("0.01"))
    
    return grand_total


def _pi_list_filtered_queryset(request):
    """
    Proforma invoice list filters (same as pi_list). Returns ordered QuerySet, not paginated.
    """
    qs = SAPProformaInvoice.objects.filter(
        salesorder__in=SAPSalesorder.objects.filter(salesman_scope_q_salesorder(request.user))
    ).select_related('salesorder').prefetch_related('lines', 'lines__so_item', 'salesorder__items')

    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    so_number_filter = request.GET.get('so_number', '').strip()
    salesman_filter = request.GET.getlist('salesman')
    pi_type_filter = request.GET.get('pi_type', '').strip()
    cheque_filter = request.GET.get('cheque', '').strip()

    if cheque_filter:
        if cheque_filter.lower() == 'yes':
            qs = qs.filter(cheque_received=True)
        elif cheque_filter.lower() == 'no':
            qs = qs.filter(cheque_received=False)

    if pi_type_filter:
        if pi_type_filter.upper() == 'SAP':
            qs = qs.filter(is_sap_pi=True)
        elif pi_type_filter.upper() == 'INAPP':
            qs = qs.filter(is_sap_pi=False)

    if salesman_filter:
        clean_salesmen = [s for s in salesman_filter if s.strip()]
        if clean_salesmen:
            qs = qs.filter(salesorder__salesman_name__in=clean_salesmen)

    if q:
        if q.isdigit():
            qs = qs.filter(
                Q(pi_number__icontains=q) |
                Q(salesorder__so_number__icontains=q)
            )
        elif len(q) < 3:
            qs = qs.filter(
                Q(salesorder__customer_name__istartswith=q) |
                Q(salesorder__salesman_name__istartswith=q)
            )
        else:
            qs = qs.filter(
                Q(pi_number__icontains=q) |
                Q(salesorder__so_number__icontains=q) |
                Q(salesorder__customer_name__icontains=q) |
                Q(salesorder__salesman_name__icontains=q)
            )

    if status:
        s = status.strip().upper()
        if s in ("OPEN", "O"):
            qs = qs.filter(salesorder__status__in=['O', 'OPEN'])
        elif s in ("CLOSED", "C"):
            qs = qs.filter(salesorder__status__in=['C', 'CLOSED'])
        else:
            qs = qs.filter(salesorder__status__iexact=status)

    if so_number_filter:
        qs = qs.filter(salesorder__so_number__icontains=so_number_filter)

    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    start_date = parse_date(start)
    end_date = parse_date(end)
    if start_date:
        qs = qs.filter(pi_date__gte=start_date)
    if end_date:
        qs = qs.filter(pi_date__lte=end_date)

    return qs.order_by('-pi_date', '-created_at', '-sequence')


@login_required
def pi_list(request):
    """
    List all Proforma Invoices with filtering and search capabilities.
    """
    qs = _pi_list_filtered_queryset(request)

    # Pagination
    try:
        page_size = int(request.GET.get('page_size', 100))
    except ValueError:
        page_size = 20
    page_size = max(5, min(page_size, 100))
    paginator = Paginator(qs, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # Calculate total count
    total_count = paginator.count
    
    # Calculate grand totals for each PI in the current page (for display)
    pis_with_totals = []
    for pi in page_obj:
        try:
            grand_total = calculate_pi_grand_total(pi)
            pis_with_totals.append({
                'pi': pi,
                'grand_total': grand_total,
            })
        except Exception as e:
            logger.warning(f"Error calculating grand total for PI {pi.pi_number} in list: {e}")
            # Still add PI with 0 total so it shows up
            pis_with_totals.append({
                'pi': pi,
                'grand_total': Decimal("0.00"),
            })

    # Distinct salesmen list (restricted to the same scope)
    salesmen = (
        SAPSalesorder.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )

    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    so_number_filter = request.GET.get('so_number', '').strip()
    salesman_filter = request.GET.getlist('salesman')
    pi_type_filter = request.GET.get('pi_type', '').strip()
    cheque_filter = request.GET.get('cheque', '').strip()

    export_qd = request.GET.copy()
    export_qd.pop('page', None)
    export_pi_list_query = export_qd.urlencode()

    return render(request, 'salesorders/pi_list.html', {
        'page_obj': page_obj,
        'pis_with_totals': pis_with_totals,  # Dict mapping pi -> grand_total for display
        'total_count': total_count,
        'salesmen': salesmen,
        'export_pi_list_query': export_pi_list_query,
        'filters': {
            'q': q,
            'status': status,
            'start': start,
            'end': end,
            'so_number': so_number_filter,
            'salesman': salesman_filter,
            'pi_type': pi_type_filter,
            'cheque': cheque_filter,
            'page_size': page_size,
        }
    })


@login_required
def export_pi_list_pdf(request):
    """
    Export the filtered Proforma Invoices list as PDF using the same visual theme as PI detail PDF.
    Respects the same GET filters as the list page (pagination params are ignored).
    """
    from reportlab.lib.enums import TA_RIGHT, TA_CENTER

    MAX_ROWS = 2500
    qs = _pi_list_filtered_queryset(request)
    total_matching = qs.count()
    pis = list(qs[: MAX_ROWS + 1])
    truncated = len(pis) > MAX_ROWS
    if truncated:
        pis = pis[:MAX_ROWS]

    # Theme aligned with export_pi_pdf
    DARK_BLUE = HexColor('#1E3A5F')
    ORANGE = HexColor('#f0ab00')
    LIGHT_GRAY = HexColor('#F5F5F5')
    GRAY_TEXT = HexColor('#808080')
    LIGHT_BLUE_LINE = HexColor('#4A90D9')

    margin_x = 0.4 * inch
    margin_y = 0.45 * inch
    pagesize = landscape(A4)
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=pagesize,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=margin_y,
        bottomMargin=margin_y,
    )
    available_width = pagesize[0] - 2 * margin_x

    pdf_styles = getSampleStyleSheet()
    company_style = ParagraphStyle(
        'ListCompany',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        textColor=DARK_BLUE,
        leading=11,
    )
    address_style = ParagraphStyle(
        'ListAddress',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=colors.black,
        leading=9,
    )
    title_style = ParagraphStyle(
        'ListTitle',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=10,
        textColor=DARK_BLUE,
    )
    gray_label = ParagraphStyle(
        'ListGray',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=GRAY_TEXT,
    )
    bold_style = ParagraphStyle(
        'ListBold',
        parent=pdf_styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8,
        textColor=colors.black,
    )
    cell_style = ParagraphStyle(
        'ListCell',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=colors.black,
        leading=9,
    )
    cell_right = ParagraphStyle(
        'ListCellRight',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=colors.black,
        alignment=TA_RIGHT,
        leading=9,
    )
    cell_center = ParagraphStyle(
        'ListCellCenter',
        parent=pdf_styles['Normal'],
        fontName='Helvetica',
        fontSize=7,
        textColor=colors.black,
        alignment=TA_CENTER,
        leading=9,
    )

    generated = datetime.now().strftime('%d.%m.%y %H:%M')

    def on_page(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(GRAY_TEXT)
        num = canvas.getPageNumber()
        canvas.drawRightString(pagesize[0] - margin_x, margin_y * 0.5, f'Page {num}')
        if num > 1:
            canvas.setFont('Helvetica-Bold', 9)
            canvas.setFillColor(DARK_BLUE)
            canvas.drawString(margin_x, pagesize[1] - 0.32 * inch, 'Junaid Sanitary & Electrical — Proforma Invoices List')
            canvas.setStrokeColor(LIGHT_BLUE_LINE)
            canvas.setLineWidth(1)
            canvas.line(margin_x, pagesize[1] - 0.38 * inch, pagesize[0] - margin_x, pagesize[1] - 0.38 * inch)
        canvas.restoreState()

    elements = []

    logo_path = os.path.join(settings.BASE_DIR, 'media', 'footer-logo1.png')
    logo_img = None
    if os.path.exists(logo_path):
        try:
            logo_img = Image(logo_path, width=2.0 * inch, height=0.78 * inch)
        except Exception:
            logo_img = None

    left_block = []
    if logo_img:
        left_block.append([logo_img])
    else:
        left_block.append([Paragraph('<b>JUNAID</b>', company_style)])
    left_block.append([Spacer(1, 0.06 * inch)])
    left_block.append([Paragraph(
        '<b>Junaid Sanitary & Electrical Materials Trading (L.L.C)</b>',
        company_style,
    )])
    left_block.append([Paragraph('Dubai Investment Park-2, Dubai', address_style)])
    left_block.append([Paragraph('04-2367723', address_style)])
    left_block.append([Paragraph('100225006400003', address_style)])

    left_table = Table(left_block, colWidths=[3.2 * inch])
    left_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]))

    title_with_bar = Table(
        [['', Paragraph('<b>PROFORMA INVOICES — LIST</b>', title_style)]],
        colWidths=[0.1 * inch, 4.2 * inch],
    )
    title_with_bar.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, 0), ORANGE),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (0, 0), 0),
        ('RIGHTPADDING', (0, 0), (0, 0), 0),
        ('LEFTPADDING', (1, 0), (1, 0), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))

    meta_row = Table(
        [
            [
                Paragraph('Generated', gray_label),
                Paragraph(f'<b>{html_escape(generated)}</b>', bold_style),
                Paragraph('Rows in this PDF', gray_label),
                Paragraph(f'<b>{len(pis)}</b>', bold_style),
                Paragraph('Total matching filters', gray_label),
                Paragraph(f'<b>{total_matching}</b>', bold_style),
            ]
        ],
        colWidths=[0.75 * inch, 1.15 * inch, 1.05 * inch, 0.65 * inch, 1.35 * inch, 0.75 * inch],
    )
    meta_row.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))

    header_top = Table(
        [[left_table, title_with_bar]],
        colWidths=[3.4 * inch, available_width - 3.4 * inch],
    )
    header_top.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(header_top)
    elements.append(meta_row)
    if truncated:
        elements.append(Paragraph(
            f'<font color="#C0392B"><b>Note:</b> Export limited to {MAX_ROWS} rows; refine filters to narrow results.</font>',
            cell_style,
        ))
    elements.append(Spacer(1, 0.12 * inch))

    hdr = [
        Paragraph('<b>Date</b>', bold_style),
        Paragraph('<b>PI Number</b>', bold_style),
        Paragraph('<b>Customer</b>', bold_style),
        Paragraph('<b>Salesman</b>', bold_style),
        Paragraph('<b>Status</b>', bold_style),
        Paragraph('<b>Total (AED)</b>', bold_style),
        Paragraph('<b>Cheque</b>', bold_style),
    ]
    table_rows = [hdr]
    sum_totals = Decimal('0')
    for pi in pis:
        so = pi.salesorder
        d = pi.pi_date or (pi.created_at.date() if pi.created_at else None)
        date_s = d.strftime('%d/%m/%Y') if d else '—'
        st = (so.status or '').strip().upper()
        if st in ('O', 'OPEN'):
            status_label = 'Open'
        elif st in ('C', 'CLOSED'):
            status_label = 'Closed'
        else:
            status_label = so.status or '—'
        try:
            grand_total = calculate_pi_grand_total(pi)
        except Exception:
            grand_total = Decimal('0')
        sum_totals += grand_total
        pi_display = html_escape(str(pi.pi_number))
        if pi.is_sap_pi:
            pi_cell = Paragraph(
                f'{pi_display}<br/><font backColor="#4A90D9" color="white"> SAP </font>',
                cell_style,
            )
        else:
            pi_cell = Paragraph(pi_display, cell_style)
        cheque_cell = Paragraph('Yes' if pi.cheque_received else '—', cell_center)
        table_rows.append([
            Paragraph(html_escape(date_s), cell_style),
            pi_cell,
            Paragraph(html_escape(so.customer_name or '—'), cell_style),
            Paragraph(html_escape(so.salesman_name or '—'), cell_style),
            Paragraph(html_escape(status_label), cell_center),
            Paragraph(f'{grand_total:,.2f}', cell_right),
            cheque_cell,
        ])

    col_widths = [
        0.72 * inch,
        1.2 * inch,
        2.55 * inch,
        1.2 * inch,
        0.62 * inch,
        0.9 * inch,
        0.5 * inch,
    ]
    scale = available_width / sum(col_widths)
    col_widths = [w * scale for w in col_widths]

    data_table = Table(table_rows, colWidths=col_widths, repeatRows=1)
    data_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), LIGHT_GRAY),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.black),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 7),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LINEBELOW', (0, 0), (-1, 0), 1, HexColor('#CCCCCC')),
        ('LINEBELOW', (0, 1), (-1, -1), 0.5, HexColor('#EEEEEE')),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(data_table)
    elements.append(Spacer(1, 0.14 * inch))
    sum_table = Table(
        [[
            Paragraph('<b>Grand total (AED)</b>', bold_style),
            Paragraph(
                f'<b>{sum_totals:,.2f}</b>',
                ParagraphStyle('PiListSumRight', parent=bold_style, alignment=TA_RIGHT),
            ),
        ]],
        colWidths=[available_width - 1.2 * inch, 1.2 * inch],
    )
    sum_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LINEABOVE', (0, 0), (-1, -1), 1, HexColor('#CCCCCC')),
    ]))
    elements.append(sum_table)

    doc.build(elements, onFirstPage=on_page, onLaterPages=on_page)

    pdf_bytes = buffer.getvalue()
    buffer.close()
    fname = f'proforma_invoices_list_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf'
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{fname}"'
    return response


@login_required
def old_pi_list(request):
    """
    List old PIs - SAP Quotations where salesman_name='PI' and status='Open'.
    These are the old PIs that were previously done in quotations.
    """
    # Scope by logged-in user - filter quotations by salesman scope
    # Filter by salesman_name='PI' and status='Open' (but also show Closed if manually closed)
    qs = SAPQuotation.objects.filter(
        salesman_scope_q(request.user)
    ).filter(
        salesman_name__iexact='PI'
    ).select_related()
    
    # Filter by status - show Open by default, but allow filtering Closed
    status_filter = request.GET.get('status', '').strip()
    if status_filter:
        if status_filter.upper() in ('CLOSED', 'C'):
            qs = qs.filter(status__iexact='Closed')
        elif status_filter.upper() in ('OPEN', 'O'):
            qs = qs.filter(status__iexact='Open')
    else:
        # Default: show only Open (old behavior)
        qs = qs.filter(status__iexact='Open')

    # Filters
    q = request.GET.get('q', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    salesmen_filter = request.GET.getlist('salesman')  # Gets ['Name1', 'Name2']

    # Search filter
    if q:
        if q.isdigit():
            # Search by quotation number
            qs = qs.filter(q_number__icontains=q)
        elif len(q) < 3:
            qs = qs.filter(customer_name__istartswith=q)
        else:
            qs = qs.filter(
                Q(q_number__icontains=q) |
                Q(customer_name__icontains=q)
            )

    # Date filters
    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:  # YYYY-MM
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    start_date = parse_date(start)
    end_date = parse_date(end)
    if start_date:
        qs = qs.filter(posting_date__gte=start_date)
    if end_date:
        qs = qs.filter(posting_date__lte=end_date)

    # Order by most recent first
    qs = qs.order_by('-posting_date', '-created_at')

    # Get all quotations first (before pagination) to calculate salesman names
    all_quotations = list(qs)

    # Prepare quotations with salesman names from Customer model
    quotations_with_salesman = []
    for quotation in all_quotations:
        salesman_name = 'PI'  # Default
        
        # Check if customer name is 'DEBIT CUSTOMER ( CASH )'
        if quotation.customer_name and 'DEBIT CUSTOMER ( CASH )' in quotation.customer_name.upper():
            salesman_name = 'PI'
        else:
            # Try to find customer by customer_code first, then by customer_name
            customer = None
            if quotation.customer_code:
                try:
                    customer = Customer.objects.get(customer_code=quotation.customer_code)
                except Customer.DoesNotExist:
                    pass
            
            # If not found by code, try by name (case-insensitive)
            if not customer and quotation.customer_name:
                try:
                    customer = Customer.objects.get(customer_name__iexact=quotation.customer_name)
                except (Customer.DoesNotExist, Customer.MultipleObjectsReturned):
                    pass
            
            # Get salesman from customer if found
            if customer and customer.salesman:
                salesman_name = customer.salesman.salesman_name
        
        quotations_with_salesman.append({
            'quotation': quotation,
            'salesman_name': salesman_name
        })

    # Apply salesman filter
    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            quotations_with_salesman = [
                item for item in quotations_with_salesman
                if item['salesman_name'] in clean_salesmen
            ]

    # Get distinct salesman names for filter dropdown (from all quotations, before filtering)
    all_salesmen_set = set(item['salesman_name'] for item in quotations_with_salesman)
    all_salesmen = sorted(all_salesmen_set)

    # Pagination (after filtering)
    try:
        page_size = int(request.GET.get('page_size', 100))
    except ValueError:
        page_size = 20
    page_size = max(5, min(page_size, 100))
    
    from django.core.paginator import Paginator
    paginator = Paginator(quotations_with_salesman, page_size)
    page_number = request.GET.get('page', 1)
    try:
        page_obj = paginator.get_page(page_number)
    except:
        page_obj = paginator.get_page(1)

    return render(request, 'salesorders/old_pi_list.html', {
        'quotations_with_salesman': list(page_obj),
        'page_obj': page_obj,
        'total_count': paginator.count,
        'salesmen': all_salesmen,
        'filters': {
            'q': q,
            'start': start,
            'end': end,
            'status': status_filter,
            'page_size': page_size,
            'salesman': salesmen_filter,
        }
    })


@login_required
def pi_detail(request, pi_number):
    """
    View Proforma Invoice details (read-only).
    """
    pi = get_object_or_404(SAPProformaInvoice, pi_number=pi_number)
    
    # Enforce scope
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=pi.salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Proforma Invoice not found")
    
    salesorder = pi.salesorder
    
    # Get PI lines with calculated unit prices
    pi_lines = []
    for line in pi.lines.all().order_by('line_no', 'id'):
        so_item = line.so_item
        if not so_item:
            # Fallback for old PIs: try to find by salesorder and line_no
            so_item = SAPSalesorderItem.objects.filter(
                salesorder=salesorder,
                line_no=line.line_no
            ).first()
        
        if not so_item:
            # Second fallback: try by item_no and line_no
            so_item = SAPSalesorderItem.objects.filter(
                salesorder=salesorder,
                item_no=line.item_no,
                line_no=line.line_no
            ).first()
        
        if so_item:
            qty = so_item.quantity or Decimal("0")
            row_total = so_item.row_total or Decimal("0")
            # Always calculate from row_total/qty for accuracy (price field may not be reliable)
            if qty and qty != 0 and row_total:
                unit_price = (row_total / qty).quantize(Decimal("0.01"))
            else:
                unit_price = Decimal("0.00")
            # Get remaining open quantity from SO item
            remaining_open_qty = so_item.remaining_open_quantity or Decimal("0")
        else:
            unit_price = Decimal("0.00")
            remaining_open_qty = Decimal("0")
        
        line_total = (unit_price * line.quantity).quantize(Decimal("0.01"))
        pi_lines.append({
            'line': line,
            'unit_price': unit_price,
            'line_total': line_total,
            'remaining_open_qty': remaining_open_qty,
        })
    
    # Calculate totals (keep same logic for PI)
    subtotal = sum(item['line_total'] for item in pi_lines)
    # Use exact discount_percentage for calculations (from API)
    discount_percentage_exact = salesorder.discount_percentage or Decimal("0.00")
    discount_percentage_display = round(float(discount_percentage_exact), 1)  # Round to 1 decimal for display
    discount_amount = (subtotal * discount_percentage_exact / 100).quantize(Decimal("0.01"))
    total_before_tax = (subtotal - discount_amount).quantize(Decimal("0.01"))
    vat_rate = Decimal("0.05")
    vat_amount = (total_before_tax * vat_rate).quantize(Decimal("0.01"))
    grand_total = (total_before_tax + vat_amount).quantize(Decimal("0.01"))
    
    # Check if user came from PI list
    from_pi_list = request.GET.get('from') == 'pi_list'
    
    # Check if SO is Open (for showing open quantity column)
    so_status_raw = (salesorder.status or "").strip().upper()
    is_so_open = so_status_raw in ("O", "OPEN")
    
    # Check if PI is complete (for SAP PIs: all SO items included with complete quantities)
    is_pi_complete = False
    if pi.is_sap_pi:
        # For SAP PIs, check if all SO items are included and quantities match
        so_items = salesorder.items.all().order_by('line_no')
        pi_line_count = len(pi_lines)
        so_item_count = so_items.count()
        
        if pi_line_count == so_item_count:
            # Check if all quantities match
            quantities_match = True
            pi_lines_by_line_no = {item['line'].line_no: item['line'] for item in pi_lines}
            for so_item in so_items:
                pi_line = pi_lines_by_line_no.get(so_item.line_no)
                if not pi_line:
                    quantities_match = False
                    break
                so_qty = so_item.quantity or Decimal("0")
                pi_qty = pi_line.quantity or Decimal("0")
                if abs(so_qty - pi_qty) > Decimal("0.01"):  # Allow small rounding differences
                    quantities_match = False
                    break
            is_pi_complete = quantities_match
    else:
        # For app PIs, check if all SO items are included with complete quantities
        so_items = salesorder.items.all().order_by('line_no')
        pi_line_count = len(pi_lines)
        so_item_count = so_items.count()
        
        if pi_line_count == so_item_count:
            # Check if all quantities match
            quantities_match = True
            pi_lines_by_line_no = {item['line'].line_no: item['line'] for item in pi_lines}
            for so_item in so_items:
                pi_line = pi_lines_by_line_no.get(so_item.line_no)
                if not pi_line:
                    quantities_match = False
                    break
                so_qty = so_item.quantity or Decimal("0")
                pi_qty = pi_line.quantity or Decimal("0")
                if abs(so_qty - pi_qty) > Decimal("0.01"):  # Allow small rounding differences
                    quantities_match = False
                    break
            is_pi_complete = quantities_match
    
    # Show open quantity column if SO is Open AND (PI is SAP PI OR PI is complete)
    show_open_qty = is_so_open and (pi.is_sap_pi or is_pi_complete)
    
    return render(request, 'salesorders/pi_detail.html', {
        'pi': pi,
        'salesorder': salesorder,
        'pi_lines': pi_lines,
        'subtotal': subtotal,
        'discount_percentage': discount_percentage_display,  # Display rounded to 1 decimal
        'discount_percentage_exact': discount_percentage_exact,  # Exact value for calculations
        'discount_amount': discount_amount,
        'total_before_tax': total_before_tax,
        'vat_amount': vat_amount,
        'grand_total': grand_total,
        'from_pi_list': from_pi_list,
        'is_so_open': is_so_open,
        'show_open_qty': show_open_qty,
    })


@login_required
@require_POST
def cancel_pi(request, pi_number):
    """
    Cancel a Proforma Invoice (mark as CANCELLED).
    This releases the allocated quantities back to available balance.
    """
    pi = get_object_or_404(SAPProformaInvoice, pi_number=pi_number)
    
    # Enforce scope
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=pi.salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Proforma Invoice not found")
    
    if pi.status == 'CANCELLED':
        messages.warning(request, f"PI {pi_number} is already cancelled.")
    else:
        pi.status = 'CANCELLED'
        pi.save(update_fields=['status'])
        
        # Create log entry for cancellation
        ip = get_client_ip(request)
        network_label = label_network(ip)
        ua_string = request.META.get('HTTP_USER_AGENT', '')[:500]
        device_type, device_os, device_browser = parse_device_info(ua_string)
        
        try:
            lat = request.POST.get("location_lat")
            lng = request.POST.get("location_lng")
            lat_val = float(lat) if lat not in (None, "",) else None
            lng_val = float(lng) if lng not in (None, "",) else None
        except (ValueError, TypeError):
            lat_val = None
            lng_val = None
        
        ProformaInvoiceLog.objects.create(
            pi=pi,
            user=request.user if request.user.is_authenticated else None,
            ip_address=ip,
            user_agent=ua_string,
            device_type=device_type,
            device_os=device_os,
            device_browser=device_browser,
            location_lat=lat_val,
            location_lng=lng_val,
            network_label=network_label,
            device=getattr(request, 'device_obj', None),
            action="cancelled",
        )
        
        messages.success(request, f"PI {pi_number} has been cancelled. Quantities are now available.")
    
    return redirect("salesorder_detail", so_number=pi.salesorder.so_number)


@login_required
@require_POST
def upload_cheque(request, pi_number):
    """
    Upload cheque copy attachment for a Proforma Invoice.
    Automatically sets cheque_received to True when attachment is uploaded.
    Images are compressed to save space (max 1200px width, 75% quality).
    PDFs are stored as-is.
    """
    from PIL import Image as PILImage
    from django.core.files.base import ContentFile
    
    pi = get_object_or_404(SAPProformaInvoice, pi_number=pi_number)
    
    # Enforce scope
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=pi.salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Proforma Invoice not found")
    
    cheque_file = request.FILES.get('cheque_file')
    
    if cheque_file:
        # Delete old file if exists
        if pi.cheque_attachment:
            pi.cheque_attachment.delete(save=False)
        
        # Get file extension
        file_name = cheque_file.name.lower()
        is_image = any(file_name.endswith(ext) for ext in ['.jpg', '.jpeg', '.png', '.gif', '.webp'])
        
        if is_image:
            # Compress image to save space
            try:
                file_content = cheque_file.read()
                img = PILImage.open(BytesIO(file_content))
                
                # Convert RGBA to RGB for JPEG (if needed)
                if img.mode in ('RGBA', 'P'):
                    img = img.convert('RGB')
                
                # Resize if width > 1200px
                max_width = 1200
                if img.width > max_width:
                    ratio = max_width / float(img.width)
                    new_height = int(float(img.height) * ratio)
                    img = img.resize((max_width, new_height), PILImage.Resampling.LANCZOS)
                
                # Save compressed
                buffer = BytesIO()
                img_format = 'JPEG'  # Always save as JPEG for better compression
                img.save(buffer, format=img_format, quality=75, optimize=True)
                buffer.seek(0)
                
                # Generate filename
                new_filename = f"cheque_{pi_number}.jpg"
                pi.cheque_attachment.save(new_filename, ContentFile(buffer.getvalue()), save=False)
                
                # Log compression savings
                original_size = len(file_content) / 1024  # KB
                compressed_size = buffer.tell() / 1024  # KB
                logger.info(f"Cheque image compressed: {original_size:.1f}KB -> {compressed_size:.1f}KB ({pi_number})")
                
            except Exception as e:
                logger.error(f"Error compressing cheque image for {pi_number}: {e}")
                # Fallback: save original file
                cheque_file.seek(0)
                pi.cheque_attachment = cheque_file
        else:
            # For PDFs and other files, save as-is
            pi.cheque_attachment = cheque_file
        
        pi.cheque_received = True
        pi.save(update_fields=['cheque_attachment', 'cheque_received'])
        messages.success(request, f"Cheque copy uploaded successfully for PI {pi_number}.")
    else:
        messages.error(request, "No file selected.")
    
    # Preserve the 'from' parameter if present
    from_param = request.GET.get('from', '')
    redirect_url = reverse("pi_detail", args=[pi_number])
    if from_param:
        redirect_url += f"?from={from_param}"
    return redirect(redirect_url)


@login_required
@require_POST
def remove_cheque(request, pi_number):
    """
    Remove cheque copy attachment from a Proforma Invoice.
    Automatically sets cheque_received to False when attachment is removed.
    """
    pi = get_object_or_404(SAPProformaInvoice, pi_number=pi_number)
    
    # Enforce scope
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=pi.salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Proforma Invoice not found")
    
    if pi.cheque_attachment:
        pi.cheque_attachment.delete(save=False)
        pi.cheque_received = False
        pi.save(update_fields=['cheque_attachment', 'cheque_received'])
        messages.success(request, f"Cheque copy removed from PI {pi_number}.")
    else:
        messages.warning(request, "No cheque attachment to remove.")
    
    # Preserve the 'from' parameter if present
    from_param = request.GET.get('from', '')
    redirect_url = reverse("pi_detail", args=[pi_number])
    if from_param:
        redirect_url += f"?from={from_param}"
    return redirect(redirect_url)


@login_required
def edit_pi(request, pi_number):
    """
    Edit a Proforma Invoice.
    GET: Show edit form with current PI data.
    POST: Update PI (items, quantities, remarks) and create log entry.
    """
    pi = get_object_or_404(SAPProformaInvoice, pi_number=pi_number)
    
    # Enforce scope
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPSalesorder.objects.filter(
            Q(pk=pi.salesorder.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("Proforma Invoice not found")
    
    # Only allow editing PIs for OPEN Sales Orders (use SO status)
    so_status = (pi.salesorder.status or '').strip().upper()
    if so_status not in ('O', 'OPEN'):
        messages.error(request, f"Cannot edit {pi_number} - Sales Order is Closed.")
        return redirect("salesorder_detail", so_number=pi.salesorder.so_number)
    
    salesorder = pi.salesorder
    items = salesorder.items.all().order_by('line_no', 'id')
    
    # Get current PI lines keyed by line_no (stable across API sync; so_item_id can become null)
    current_pi_lines = {line.line_no: line for line in pi.lines.all()}
    
    # Calculate allocated and remaining quantities per line (excluding current PI)
    allocated = _get_allocated_quantities(salesorder.so_number)
    # Subtract current PI quantities from allocated to show what's available for editing
    for line in pi.lines.all():
        if line.so_item_id:
            item_id = line.so_item_id
            if item_id in allocated:
                allocated[item_id] = max(Decimal("0"), allocated[item_id] - line.quantity)
    
    # Prepare items with remaining quantities and current PI quantities
    items_with_data = []
    for item in items:
        allocated_qty = allocated.get(item.id, Decimal("0"))
        # Remaining after OTHER PIs (excluding current PI)
        remaining_qty = max(Decimal("0"), item.quantity - allocated_qty)
        
        # Get current PI quantity for this item (match by line_no)
        current_pi_line = current_pi_lines.get(item.line_no)
        current_pi_qty = current_pi_line.quantity if current_pi_line else Decimal("0")
        
        # Available for editing = SO Qty - (allocated from other PIs)
        # This is the maximum we can set, including the current PI qty
        # So if SO=12, other PIs=0, we can set up to 12 (including current PI's 1)
        available_for_edit = item.quantity - allocated_qty
        
        # Derive unit price
        qty = item.quantity or Decimal("0")
        row_total = item.row_total or Decimal("0")
        unit_price = (row_total / qty).quantize(Decimal("0.01")) if qty and qty != 0 else Decimal("0.00")
        
        items_with_data.append({
            'item': item,
            'allocated_qty': allocated_qty,
            'remaining_qty': remaining_qty,
            'current_pi_qty': current_pi_qty,
            'available_for_edit': available_for_edit,
            'unit_price': unit_price,
            'is_in_pi': current_pi_line is not None,
        })
    
    if request.method == 'POST':
        # Validate and update PI (use line_no instead of item.id so form survives API sync during edit)
        selected_lines = request.POST.getlist('line_ids')
        quantities = {}
        
        errors = []
        
        for line_no_str in selected_lines:
            qty_str = request.POST.get(f'qty_{line_no_str}', '0').strip()
            try:
                qty = Decimal(qty_str)
                if qty <= 0:
                    continue
                line_no = int(line_no_str)
                quantities[line_no] = qty
            except (ValueError, TypeError):
                errors.append(f"Invalid quantity for line {line_no_str}")
        
        if errors:
            messages.error(request, "; ".join(errors))
            return render(request, 'salesorders/pi_edit.html', {
                'pi': pi,
                'salesorder': salesorder,
                'items_with_data': items_with_data,
            })
        
        # Get remarks
        remarks = request.POST.get('remarks', '').strip()
        if not remarks:
            remarks = "Note: Cheque to be prepared in favor of: \n1) JUNAID SANITARY & ELECTRICAL MAT. TRDG. LLC \nTax Registration Number 100225006400003\n2) PAYMENT : CDC Against Delivery\n3)  DELIVERY: Ex-Stock Subject to Receipt of cheque copy against this Proforma Invoice within 4 working days"
        
        # Validate quantities don't exceed available
        with transaction.atomic():
            # Lock the SO to prevent race conditions
            salesorder = SAPSalesorder.objects.select_for_update().get(so_number=salesorder.so_number)
            
            # Recalculate allocated quantities after locking
            allocated = _get_allocated_quantities(salesorder.so_number)
            # Subtract current PI quantities (so_item_id can be null after sync; fall back to line_no lookup)
            so_items_by_line = {item.line_no: item for item in salesorder.items.all()}
            for line in pi.lines.all():
                item_id = line.so_item_id
                if not item_id:
                    item = so_items_by_line.get(line.line_no)
                    item_id = item.id if item else None
                if item_id and item_id in allocated:
                    allocated[item_id] = max(Decimal("0"), allocated[item_id] - line.quantity)
            
            items_map = {item.line_no: item for item in salesorder.items.all()}
            for line_no, qty in quantities.items():
                item = items_map.get(line_no)
                if not item:
                    errors.append(f"Line {line_no} not found")
                    continue
                # allocated already excludes current PI, so this is the max we can allocate
                allocated_qty = allocated.get(item.id, Decimal("0"))
                max_available = item.quantity - allocated_qty
                if qty > max_available:
                    errors.append(f"Quantity {qty} exceeds maximum available {max_available} for line {item.line_no} (SO Qty: {item.quantity}, Other PIs: {allocated_qty})")
            
            if errors:
                messages.error(request, "; ".join(errors))
                return render(request, 'salesorders/pi_edit.html', {
                    'pi': pi,
                    'salesorder': salesorder,
                    'items_with_data': items_with_data,
                })
            
            # Get LPO Date
            lpo_date_str = request.POST.get('lpo_date', '').strip()
            lpo_date = None
            if lpo_date_str:
                try:
                    from datetime import datetime
                    lpo_date = datetime.strptime(lpo_date_str, '%Y-%m-%d').date()
                except (ValueError, TypeError):
                    lpo_date = None
            
            # Update PI remarks and lpo_date
            pi.remarks = remarks
            pi.lpo_date = lpo_date
            pi.save(update_fields=['remarks', 'lpo_date'])
            
            # Delete existing PI lines
            pi.lines.all().delete()
            
            # Create new PI lines (look up by line_no - stable when sync replaces items)
            pi_lines = []
            for line_no, qty in quantities.items():
                item = SAPSalesorderItem.objects.filter(salesorder=salesorder, line_no=line_no).first()
                if not item:
                    continue  # Skip if line removed during sync (rare)
                pi_lines.append(
                    SAPProformaInvoiceLine(
                        pi=pi,
                        so_item=item,
                        so_number=salesorder.so_number,
                        line_no=item.line_no,
                        item_no=item.item_no or "",
                        description=item.description,
                        manufacture=item.manufacture or "",
                        job_type=item.job_type or "",
                        quantity=qty,
                    )
                )
            
            SAPProformaInvoiceLine.objects.bulk_create(pi_lines)
            
            # Create log entry for update
            ip = get_client_ip(request)
            network_label = label_network(ip)
            ua_string = request.META.get('HTTP_USER_AGENT', '')[:500]
            device_type, device_os, device_browser = parse_device_info(ua_string)
            
            try:
                lat = request.POST.get("location_lat")
                lng = request.POST.get("location_lng")
                lat_val = float(lat) if lat not in (None, "",) else None
                lng_val = float(lng) if lng not in (None, "",) else None
            except (ValueError, TypeError):
                lat_val = None
                lng_val = None
            
            ProformaInvoiceLog.objects.create(
                pi=pi,
                user=request.user if request.user.is_authenticated else None,
                ip_address=ip,
                user_agent=ua_string,
                device_type=device_type,
                device_os=device_os,
                device_browser=device_browser,
                location_lat=lat_val,
                location_lng=lng_val,
                network_label=network_label,
                device=getattr(request, 'device_obj', None),
                action="updated",
            )
        
        messages.success(request, f"Proforma Invoice {pi_number} updated successfully.")
        return redirect("salesorder_detail", so_number=salesorder.so_number)
    
    # GET: Show edit form
    # Normalize remarks: replace old default with new default if it matches
    old_default = "Thank you for your order. Please find the Proforma Invoice attached."
    old_default2 = "Note: Cheque to be prepared in favor of: \n1) JUNAID SANITARY & ELECTRICAL MAT. TRDG. LLC \nTax Registration Number 100225006400003\n2) PAYMENT : cash/CDC Against Delivery"
    new_default = "Note: Cheque to be prepared in favor of: \n1) JUNAID SANITARY & ELECTRICAL MAT. TRDG. LLC \nTax Registration Number 100225006400003\n2) PAYMENT : CDC Against Delivery\n3)  DELIVERY: Ex-Stock Subject to Receipt of cheque copy against this Proforma Invoice within 4 working days"
    
    if pi.remarks and (pi.remarks.strip() == old_default or pi.remarks.strip() == old_default2):
        # Replace old default with new default for display (not saved yet)
        pi.remarks = new_default
    
    return render(request, 'salesorders/pi_edit.html', {
        'pi': pi,
        'salesorder': salesorder,
        'items_with_data': items_with_data,
    })

# =====================
# AR Invoice: API Sync
# =====================
@login_required
def sync_arinvoices_from_api(request):
    """Sync AR Invoices from SAP API"""
    messages_list = []
    sync_stats = {
        'created': 0,
        'updated': 0,
        'total_invoices': 0,
        'total_items': 0,
        'api_calls': 0,
        'errors': []
    }

    if request.method == 'POST':
        days_back = int(request.POST.get('days_back', getattr(settings, 'SAP_SYNC_DAYS_BACK', 3)))
        specific_date = request.POST.get('specific_date', '').strip() or None
        docnum = request.POST.get('docnum', '').strip() or None

        sync_stats = sync_arinvoices_core(days_back=days_back, specific_date=specific_date, docnum=docnum)

        if sync_stats['errors']:
            messages.error(request, f"Error syncing AR invoices: {sync_stats['errors'][-1]}")
        elif sync_stats['total_invoices'] == 0:
            messages.warning(request, "No AR invoices found.")
        else:
            messages.success(request, f"Synced {sync_stats['total_invoices']} AR invoices successfully.")

    return render(request, 'salesorders/upload_salesorders.html', {
        'messages': messages_list,
        'sync_stats': sync_stats
    })


@csrf_exempt
@require_POST
def sync_arinvoices_api_receive(request):
    """
    Receive AR invoices data from PC script via HTTP API
    This endpoint is called by the PC sync script
    """
    from django.http import JsonResponse
    
    try:
        # Get data from request (JSON)
        if request.content_type and 'application/json' in request.content_type:
            data = json.loads(request.body)
        else:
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
        
        invoices = data.get('invoices', [])
        api_invoice_numbers = data.get('api_invoice_numbers', [])
        
        if not invoices:
            return JsonResponse({
                'success': False,
                'error': 'No invoices provided'
            })
        
        # Process invoices
        stats = {
            'created': 0,
            'updated': 0,
            'total_items': 0
        }
        
        invoice_numbers = [m['invoice_number'] for m in invoices if m.get('invoice_number')]
        api_invoice_numbers_set = set(api_invoice_numbers)
        
        with transaction.atomic():
            # Fetch existing invoices
            try:
                existing_map = {o.invoice_number: o for o in SAPARInvoice.objects.filter(invoice_number__in=invoice_numbers)}
            except Exception:
                existing_map = {}
            
            to_create = []
            to_update = []
            
            def _dec2(x) -> Decimal:
                try:
                    if x is None or (isinstance(x, float) and pd.isna(x)):
                        return Decimal("0.00")
                    return Decimal(str(x)).quantize(Decimal("0.01"))
                except Exception:
                    return Decimal("0.00")
            
            # Process each mapped invoice
            for mapped in invoices:
                invoice_no = mapped.get('invoice_number')
                if not invoice_no:
                    continue
                
                # Parse dates if strings
                posting_date = mapped.get('posting_date')
                if isinstance(posting_date, str):
                    try:
                        posting_date = datetime.strptime(posting_date, '%Y-%m-%d').date()
                    except (ValueError, TypeError):
                        posting_date = None
                elif posting_date and hasattr(posting_date, 'date'):
                    posting_date = posting_date.date() if hasattr(posting_date, 'date') else posting_date
                
                doc_due_date = mapped.get('doc_due_date')
                if isinstance(doc_due_date, str):
                    try:
                        doc_due_date = datetime.strptime(doc_due_date, '%Y-%m-%d').date()
                    except (ValueError, TypeError):
                        doc_due_date = None
                elif doc_due_date and hasattr(doc_due_date, 'date'):
                    doc_due_date = doc_due_date.date() if hasattr(doc_due_date, 'date') else doc_due_date
                
                defaults = {
                    "internal_number": mapped.get('internal_number'),
                    "posting_date": posting_date,
                    "doc_due_date": doc_due_date,
                    "customer_code": mapped.get('customer_code', ''),
                    "customer_name": mapped.get('customer_name', ''),
                    "customer_address": mapped.get('customer_address', ''),
                    "salesman_name": mapped.get('salesman_name', ''),
                    "salesman_code": mapped.get('salesman_code'),
                    "store": mapped.get('store', 'HO'),
                    "bp_reference_no": mapped.get('bp_reference_no', ''),
                    "doc_total": _dec2(mapped.get('doc_total', 0)),
                    "doc_total_without_vat": _dec2(mapped.get('doc_total_without_vat', 0)),
                    "subtotal_before_discount": _dec2(mapped.get('subtotal_before_discount', 0)),
                    "vat_sum": _dec2(mapped.get('vat_sum', 0)),
                    "rounding_diff_amount": _dec2(mapped.get('rounding_diff_amount', 0)),
                    "total_gross_profit": _dec2(mapped.get('total_gross_profit', 0)),
                    "discount_percent": _dec2(mapped.get('discount_percent', 0)),
                    "cancel_status": mapped.get('cancel_status', ''),
                    "document_status": mapped.get('document_status', ''),
                    "vat_number": mapped.get('vat_number', ''),
                    "comments": mapped.get('comments', ''),
                }
                
                obj = existing_map.get(invoice_no)
                if obj is None:
                    to_create.append(SAPARInvoice(invoice_number=invoice_no, **defaults))
                    stats['created'] += 1
                else:
                    for k, v in defaults.items():
                        setattr(obj, k, v)
                    to_update.append(obj)
                    stats['updated'] += 1
            
            # Bulk create/update
            if to_create:
                SAPARInvoice.objects.bulk_create(to_create, batch_size=5000)
            
            if to_update:
                update_fields = [
                    "internal_number", "posting_date", "doc_due_date", "customer_code", "customer_name",
                    "customer_address", "salesman_name", "salesman_code", "store", "bp_reference_no",
                    "doc_total", "doc_total_without_vat", "subtotal_before_discount", "vat_sum", "rounding_diff_amount", "total_gross_profit", "discount_percent",
                    "cancel_status", "document_status", "vat_number", "comments"
                ]
                SAPARInvoice.objects.bulk_update(to_update, fields=update_fields, batch_size=5000)
            
            # Re-fetch ids for FK mapping
            invoice_id_map = dict(
                SAPARInvoice.objects.filter(invoice_number__in=invoice_numbers).values_list("invoice_number", "id")
            )
            
            # Delete existing items for these invoices
            SAPARInvoiceItem.objects.filter(invoice__invoice_number__in=invoice_numbers).delete()
            
            # Helper function to ensure item exists (similar to _ensure_item_exists in api_client)
            def _ensure_item_exists_vps(item_code: str, item_description: str, upc_code: str = None):
                """Ensure an item exists in Items table on VPS. If not, create it and remove from IgnoreList."""
                if not item_code:
                    return None
                
                try:
                    # Try to get existing item
                    item = Items.objects.get(item_code=item_code)
                    return item
                except Items.DoesNotExist:
                    # Create new item
                    try:
                        item = Items.objects.create(
                            item_code=item_code,
                            item_description=item_description[:100] if len(item_description) > 100 else item_description,
                            item_upvc=upc_code or '',
                            item_cost=0.0,
                            item_firm='',
                            item_price=0.0,
                            item_stock=0,
                            total_available_stock=None,
                            dip_warehouse_stock=None
                        )
                        logger.info(f"Auto-created Items record on VPS for item_code: {item_code}")
                        
                        # Remove from IgnoreList if exists
                        try:
                            IgnoreList.objects.filter(item_code=item_code).delete()
                            logger.info(f"Removed item_code {item_code} from IgnoreList on VPS")
                        except Exception as e:
                            logger.warning(f"Error removing {item_code} from IgnoreList on VPS: {e}")
                        
                        return item
                    except Exception as e:
                        logger.error(f"Error creating Items record on VPS for {item_code}: {e}")
                        return None
            
            # Build items list + bulk insert
            items_to_create = []
            
            def _dec_any(x) -> Decimal:
                try:
                    if x is None or (isinstance(x, float) and pd.isna(x)):
                        return Decimal("0")
                    return Decimal(str(x))
                except Exception:
                    return Decimal("0")
            
            for mapped in invoices:
                invoice_no = mapped.get('invoice_number')
                invoice_id = invoice_id_map.get(invoice_no)
                if not invoice_id:
                    continue
                
                for item_data in mapped.get('items', []):
                    # Ensure item exists on VPS before creating invoice item
                    item_code = item_data.get('item_code', '')
                    item_description = item_data.get('item_description', '')
                    upc_code = item_data.get('upc_code', '')
                    
                    # Get or create item on VPS
                    item_obj = _ensure_item_exists_vps(item_code, item_description, upc_code)
                    item_id = item_obj.id if item_obj else None
                    
                    items_to_create.append(
                        SAPARInvoiceItem(
                            invoice_id=invoice_id,
                            item_id=item_id,  # ForeignKey to Items (created/retrieved on VPS)
                            line_no=item_data.get('line_no', 1),
                            item_code=item_code,
                            item_description=item_description,
                            quantity=_dec_any(item_data.get('quantity', 0)),
                            price=_dec_any(item_data.get('price', 0)),
                            price_after_vat=_dec_any(item_data.get('price_after_vat', 0)),
                            discount_percent=_dec_any(item_data.get('discount_percent', 0)),
                            line_total=_dec_any(item_data.get('line_total', 0)),
                            cost_price=_dec_any(item_data.get('cost_price', 0)),
                            gross_profit=_dec_any(item_data.get('gross_profit', 0)),
                            tax_percentage=_dec_any(item_data.get('tax_percentage', 0)),
                            tax_total=_dec_any(item_data.get('tax_total', 0)),
                            upc_code=upc_code,
                        )
                    )
                    
                    if len(items_to_create) >= 20000:
                        SAPARInvoiceItem.objects.bulk_create(items_to_create, batch_size=20000)
                        items_to_create = []
            
            if items_to_create:
                SAPARInvoiceItem.objects.bulk_create(items_to_create, batch_size=20000)
            
            stats['total_items'] = sum(len(m.get('items', [])) for m in invoices)
        
        return JsonResponse({
            'success': True,
            'stats': stats
        })
        
    except Exception as e:
        logger.exception("Error receiving AR invoices")
        return JsonResponse({
            'success': False,
            'error': str(e),
            'error_type': type(e).__name__
        }, status=500)


# =====================
# AR Credit Memo: API Sync
# =====================
@login_required
def sync_arcreditmemos_from_api(request):
    """Sync AR Credit Memos from SAP API"""
    messages_list = []
    sync_stats = {
        'created': 0,
        'updated': 0,
        'total_creditmemos': 0,
        'total_items': 0,
        'api_calls': 0,
        'errors': []
    }

    if request.method == 'POST':
        days_back = int(request.POST.get('days_back', getattr(settings, 'SAP_SYNC_DAYS_BACK', 3)))
        specific_date = request.POST.get('specific_date', '').strip() or None
        docnum = request.POST.get('docnum', '').strip() or None

        sync_stats = sync_arcreditmemos_core(days_back=days_back, specific_date=specific_date, docnum=docnum)

        if sync_stats['errors']:
            messages.error(request, f"Error syncing AR credit memos: {sync_stats['errors'][-1]}")
        elif sync_stats['total_creditmemos'] == 0:
            messages.warning(request, "No AR credit memos found.")
        else:
            messages.success(request, f"Synced {sync_stats['total_creditmemos']} AR credit memos successfully.")

    return render(request, 'salesorders/upload_salesorders.html', {
        'messages': messages_list,
        'sync_stats': sync_stats
    })


@csrf_exempt
@require_POST
def sync_arcreditmemos_api_receive(request):
    """
    Receive AR credit memos data from PC script via HTTP API
    This endpoint is called by the PC sync script
    """
    from django.http import JsonResponse
    
    try:
        # Get data from request (JSON)
        if request.content_type and 'application/json' in request.content_type:
            data = json.loads(request.body)
        else:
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
        
        creditmemos = data.get('creditmemos', [])
        api_creditmemo_numbers = data.get('api_creditmemo_numbers', [])
        
        if not creditmemos:
            return JsonResponse({
                'success': False,
                'error': 'No credit memos provided'
            })
        
        # Process credit memos
        stats = {
            'created': 0,
            'updated': 0,
            'total_items': 0
        }
        
        creditmemo_numbers = [m['credit_memo_number'] for m in creditmemos if m.get('credit_memo_number')]
        api_creditmemo_numbers_set = set(api_creditmemo_numbers)
        
        with transaction.atomic():
            # Fetch existing credit memos
            try:
                existing_map = {o.credit_memo_number: o for o in SAPARCreditMemo.objects.filter(credit_memo_number__in=creditmemo_numbers)}
            except Exception:
                existing_map = {}
            
            to_create = []
            to_update = []
            
            def _dec2(x) -> Decimal:
                try:
                    if x is None or (isinstance(x, float) and pd.isna(x)):
                        return Decimal("0.00")
                    return Decimal(str(x)).quantize(Decimal("0.01"))
                except Exception:
                    return Decimal("0.00")
            
            # Process each mapped credit memo
            for mapped in creditmemos:
                creditmemo_no = mapped.get('credit_memo_number')
                if not creditmemo_no:
                    continue
                
                # Parse dates if strings
                posting_date = mapped.get('posting_date')
                if isinstance(posting_date, str):
                    try:
                        posting_date = datetime.strptime(posting_date, '%Y-%m-%d').date()
                    except (ValueError, TypeError):
                        posting_date = None
                elif posting_date and hasattr(posting_date, 'date'):
                    posting_date = posting_date.date() if hasattr(posting_date, 'date') else posting_date
                
                doc_due_date = mapped.get('doc_due_date')
                if isinstance(doc_due_date, str):
                    try:
                        doc_due_date = datetime.strptime(doc_due_date, '%Y-%m-%d').date()
                    except (ValueError, TypeError):
                        doc_due_date = None
                elif doc_due_date and hasattr(doc_due_date, 'date'):
                    doc_due_date = doc_due_date.date() if hasattr(doc_due_date, 'date') else doc_due_date
                
                defaults = {
                    "internal_number": mapped.get('internal_number'),
                    "posting_date": posting_date,
                    "doc_due_date": doc_due_date,
                    "customer_code": mapped.get('customer_code', ''),
                    "customer_name": mapped.get('customer_name', ''),
                    "customer_address": mapped.get('customer_address', ''),
                    "salesman_name": mapped.get('salesman_name', ''),
                    "salesman_code": mapped.get('salesman_code'),
                    "store": mapped.get('store', 'HO'),
                    "bp_reference_no": mapped.get('bp_reference_no', ''),
                    "doc_total": _dec2(mapped.get('doc_total', 0)),
                    "doc_total_without_vat": _dec2(mapped.get('doc_total_without_vat', 0)),
                    "subtotal_before_discount": _dec2(mapped.get('subtotal_before_discount', 0)),
                    "vat_sum": _dec2(mapped.get('vat_sum', 0)),
                    "rounding_diff_amount": _dec2(mapped.get('rounding_diff_amount', 0)),
                    "total_gross_profit": _dec2(mapped.get('total_gross_profit', 0)),
                    "discount_percent": _dec2(mapped.get('discount_percent', 0)),
                    "cancel_status": mapped.get('cancel_status', ''),
                    "document_status": mapped.get('document_status', ''),
                    "vat_number": mapped.get('vat_number', ''),
                    "comments": mapped.get('comments', ''),
                }
                
                obj = existing_map.get(creditmemo_no)
                if obj is None:
                    to_create.append(SAPARCreditMemo(credit_memo_number=creditmemo_no, **defaults))
                    stats['created'] += 1
                else:
                    for k, v in defaults.items():
                        setattr(obj, k, v)
                    to_update.append(obj)
                    stats['updated'] += 1
            
            # Bulk create/update
            if to_create:
                SAPARCreditMemo.objects.bulk_create(to_create, batch_size=5000)
            
            if to_update:
                update_fields = [
                    "internal_number", "posting_date", "doc_due_date", "customer_code", "customer_name",
                    "customer_address", "salesman_name", "salesman_code", "store", "bp_reference_no",
                    "doc_total", "doc_total_without_vat", "subtotal_before_discount", "vat_sum", "rounding_diff_amount", "total_gross_profit", "discount_percent",
                    "cancel_status", "document_status", "vat_number", "comments"
                ]
                SAPARCreditMemo.objects.bulk_update(to_update, fields=update_fields, batch_size=5000)
            
            # Re-fetch ids for FK mapping
            creditmemo_id_map = dict(
                SAPARCreditMemo.objects.filter(credit_memo_number__in=creditmemo_numbers).values_list("credit_memo_number", "id")
            )
            
            # Delete existing items for these credit memos
            SAPARCreditMemoItem.objects.filter(credit_memo__credit_memo_number__in=creditmemo_numbers).delete()
            
            # Helper function to ensure item exists (similar to _ensure_item_exists in api_client)
            def _ensure_item_exists_vps(item_code: str, item_description: str, upc_code: str = None):
                """Ensure an item exists in Items table on VPS. If not, create it and remove from IgnoreList."""
                if not item_code:
                    return None
                
                try:
                    # Try to get existing item
                    item = Items.objects.get(item_code=item_code)
                    return item
                except Items.DoesNotExist:
                    # Create new item
                    try:
                        item = Items.objects.create(
                            item_code=item_code,
                            item_description=item_description[:100] if len(item_description) > 100 else item_description,
                            item_upvc=upc_code or '',
                            item_cost=0.0,
                            item_firm='',
                            item_price=0.0,
                            item_stock=0,
                            total_available_stock=None,
                            dip_warehouse_stock=None
                        )
                        logger.info(f"Auto-created Items record on VPS for item_code: {item_code}")
                        
                        # Remove from IgnoreList if exists
                        try:
                            IgnoreList.objects.filter(item_code=item_code).delete()
                            logger.info(f"Removed item_code {item_code} from IgnoreList on VPS")
                        except Exception as e:
                            logger.warning(f"Error removing {item_code} from IgnoreList on VPS: {e}")
                        
                        return item
                    except Exception as e:
                        logger.error(f"Error creating Items record on VPS for {item_code}: {e}")
                        return None
            
            # Build items list + bulk insert
            items_to_create = []
            
            def _dec_any(x) -> Decimal:
                try:
                    if x is None or (isinstance(x, float) and pd.isna(x)):
                        return Decimal("0")
                    return Decimal(str(x))
                except Exception:
                    return Decimal("0")
            
            for mapped in creditmemos:
                creditmemo_no = mapped.get('credit_memo_number')
                creditmemo_id = creditmemo_id_map.get(creditmemo_no)
                if not creditmemo_id:
                    continue
                
                for item_data in mapped.get('items', []):
                    # Ensure item exists on VPS before creating credit memo item
                    item_code = item_data.get('item_code', '')
                    item_description = item_data.get('item_description', '')
                    upc_code = item_data.get('upc_code', '')
                    
                    # Get or create item on VPS
                    item_obj = _ensure_item_exists_vps(item_code, item_description, upc_code)
                    item_id = item_obj.id if item_obj else None
                    
                    items_to_create.append(
                        SAPARCreditMemoItem(
                            credit_memo_id=creditmemo_id,
                            item_id=item_id,  # ForeignKey to Items (created/retrieved on VPS)
                            line_no=item_data.get('line_no', 1),
                            item_code=item_code,
                            item_description=item_description,
                            quantity=_dec_any(item_data.get('quantity', 0)),
                            price=_dec_any(item_data.get('price', 0)),
                            price_after_vat=_dec_any(item_data.get('price_after_vat', 0)),
                            discount_percent=_dec_any(item_data.get('discount_percent', 0)),
                            line_total=_dec_any(item_data.get('line_total', 0)),
                            cost_price=_dec_any(item_data.get('cost_price', 0)),
                            gross_profit=_dec_any(item_data.get('gross_profit', 0)),
                            tax_percentage=_dec_any(item_data.get('tax_percentage', 0)),
                            tax_total=_dec_any(item_data.get('tax_total', 0)),
                            upc_code=upc_code,
                        )
                    )
                    
                    if len(items_to_create) >= 20000:
                        SAPARCreditMemoItem.objects.bulk_create(items_to_create, batch_size=20000)
                        items_to_create = []
            
            if items_to_create:
                SAPARCreditMemoItem.objects.bulk_create(items_to_create, batch_size=20000)
            
            stats['total_items'] = sum(len(m.get('items', [])) for m in creditmemos)
        
        return JsonResponse({
            'success': True,
            'stats': stats
        })
        
    except Exception as e:
        logger.exception("Error receiving AR credit memos")
        return JsonResponse({
            'success': False,
            'error': str(e),
            'error_type': type(e).__name__
        }, status=500)

# =====================
# AR Invoice: List
# =====================
def _arinvoice_customer_filter(qs, request):
    """Optional customer filter (customer_code list). Returns (qs, selected_codes)."""
    codes = [c.strip() for c in request.GET.getlist('customer') if c and c.strip()]
    if codes:
        qs = qs.filter(customer_code__in=codes)
    return qs, codes


def _arinvoice_month_range(month_str):
    """'YYYY-MM' -> (first_day, last_day) or None if invalid."""
    import calendar
    try:
        first = datetime.strptime((month_str or '').strip() + '-01', '%Y-%m-%d').date()
    except ValueError:
        return None
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    return first, last


def _arinvoice_apply_month(qs, request):
    """Optional Year / Month multi-filters. When any is chosen it takes the place
    of start/end dates. `year` = 4-digit years, `month` = month numbers 1-12.
    Years and months combine (e.g. years 2025+2026 and months 1+2 -> Jan & Feb of both).
    Returns (qs, {'years': [...], 'months': [...]}, applied)."""
    years, months = [], []
    for y in request.GET.getlist('year'):
        y = (y or '').strip()
        if y.isdigit() and 1900 <= int(y) <= 2200 and y not in years:
            years.append(y)
    for m in request.GET.getlist('month'):
        m = (m or '').strip()
        if m.isdigit() and 1 <= int(m) <= 12 and str(int(m)) not in months:
            months.append(str(int(m)))
    if years:
        qs = qs.filter(posting_date__year__in=[int(y) for y in years])
    if months:
        qs = qs.filter(posting_date__month__in=[int(m) for m in months])
    return qs, {'years': years, 'months': months}, bool(years or months)


@login_required
def arinvoice_list(request):
    # Scope by logged-in user (similar to salesorder)
    qs = SAPARInvoice.objects.all()
    
    # Apply salesman scope if user is not staff
    if not (request.user.is_superuser or request.user.is_staff):
        qs = qs.filter(salesman_scope_q_salesorder(request.user))
    
    # Filters
    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    cancel_status_filter = request.GET.get('cancel_status', '').strip()
    store_filter = request.GET.get('store', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    total_range = request.GET.get('total', '').strip()
    
    # Apply Store Filter
    if store_filter:
        qs = qs.filter(store=store_filter)

    # Apply List Filter
    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            qs = qs.filter(salesman_name__in=clean_salesmen)

    # Customer filter (optional)
    qs, customers_filter = _arinvoice_customer_filter(qs, request)

    # Cancel status filter
    if cancel_status_filter:
        if cancel_status_filter == 'csNo':
            qs = qs.filter(cancel_status='csNo')
        elif cancel_status_filter == 'csYes':
            qs = qs.filter(cancel_status='csYes')
        elif cancel_status_filter == 'csCancellation':
            qs = qs.filter(cancel_status='csCancellation')
        elif cancel_status_filter == 'All':
            pass  # Show all
        else:
            qs = qs.filter(cancel_status=cancel_status_filter)

    # Snapshot used for the "current month" summary: same scope/customer/store/
    # salesman/cancel filters, but independent of date/month/amount/search filters.
    summary_base_qs = qs

    if total_range:
        if total_range == "0-5000":
            qs = qs.filter(doc_total__gte=0, doc_total__lte=5000)
        elif total_range == "5001-10000":
            qs = qs.filter(doc_total__gte=5001, doc_total__lte=10000)
        elif total_range == "10001-25000":
            qs = qs.filter(doc_total__gte=10001, doc_total__lte=25000)
        elif total_range == "25001-50000":
            qs = qs.filter(doc_total__gte=25001, doc_total__lte=50000)
        elif total_range == "50001-100000":
            qs = qs.filter(doc_total__gte=50001, doc_total__lte=100000)
        elif total_range == "100000+":
            qs = qs.filter(doc_total__gt=100000)

    if q:
        if q.isdigit():
            qs = qs.filter(invoice_number__istartswith=q)
        elif len(q) < 3:
            qs = qs.filter(
                Q(customer_name__istartswith=q) |
                Q(salesman_name__istartswith=q) |
                Q(bp_reference_no__istartswith=q)
            )
        else:
            qs = qs.filter(
                Q(invoice_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(salesman_name__icontains=q) |
                Q(bp_reference_no__icontains=q) |
                Q(customer_code__icontains=q)
            )

    # Parse dates (YYYY-MM or YYYY-MM-DD)
    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:  # YYYY-MM
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    # Month filter (optional): when a valid month is chosen it replaces start/end
    qs, month_filter, month_applied = _arinvoice_apply_month(qs, request)
    if not month_applied:
        start_date = parse_date(start)
        end_date = parse_date(end)
        if start_date:
            qs = qs.filter(posting_date__gte=start_date)
        if end_date:
            qs = qs.filter(posting_date__lte=end_date)

    # Calculate totals
    grand_total_agg = qs.aggregate(
        total=Coalesce(Sum('doc_total'), Value(0, output_field=DecimalField())),
        total_without_vat=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField())),
        vat_total=Coalesce(Sum('vat_sum'), Value(0, output_field=DecimalField())),
        total_gross_profit=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField()))
    )
    total_value = grand_total_agg['total']
    total_without_vat_value = grand_total_agg['total_without_vat']
    vat_total_value = grand_total_agg['vat_total']
    total_gross_profit_value = grand_total_agg['total_gross_profit']
    gp_percent_value = (
        float(total_gross_profit_value) / float(total_without_vat_value) * 100
        if total_without_vat_value else 0
    )

    qs = qs.order_by('-posting_date', '-invoice_number')

    # Customer/salesman summary (only when a customer or salesman is selected):
    # current month + month-wise, including distinct customer count
    current_month_summary = None
    monthly_rows = []
    monthly_totals = None
    salesmen_active = any((s or '').strip() for s in salesmen_filter)
    show_summary = bool(customers_filter) or salesmen_active
    show_customer_count = len(customers_filter) != 1
    if show_summary:
        from django.db.models import Count
        from django.db.models.functions import TruncMonth
        today = date.today()
        cm_first, cm_last = _arinvoice_month_range(today.strftime('%Y-%m'))
        zero = lambda: Value(0, output_field=DecimalField())
        agg_fields = dict(
            count=Count('id'),
            total=Coalesce(Sum('doc_total'), zero()),
            without_vat=Coalesce(Sum('doc_total_without_vat'), zero()),
            vat=Coalesce(Sum('vat_sum'), zero()),
            gp=Coalesce(Sum('total_gross_profit'), zero()),
            customers=Count('customer_code', distinct=True, filter=~Q(customer_code='')),
        )

        def _with_gp_pct(d):
            d['gp_pct'] = (float(d['gp']) / float(d['without_vat']) * 100) if d['without_vat'] else 0
            return d

        current_month_summary = _with_gp_pct(
            summary_base_qs.filter(posting_date__gte=cm_first, posting_date__lte=cm_last)
            .aggregate(**agg_fields)
        )
        current_month_summary['label'] = cm_first.strftime('%B %Y')

        monthly_rows = [
            _with_gp_pct(r) for r in
            qs.exclude(posting_date__isnull=True)
            .annotate(m=TruncMonth('posting_date'))
            .values('m')
            .annotate(**agg_fields)
            .order_by('-m')
        ]
        monthly_totals = _with_gp_pct({
            # distinct across all months (a customer in two months counts once)
            'customers': qs.exclude(posting_date__isnull=True).aggregate(
                c=Count('customer_code', distinct=True, filter=~Q(customer_code=''))
            )['c'],
            'count': sum(r['count'] for r in monthly_rows),
            'total': sum(r['total'] for r in monthly_rows),
            'without_vat': sum(r['without_vat'] for r in monthly_rows),
            'vat': sum(r['vat'] for r in monthly_rows),
            'gp': sum(r['gp'] for r in monthly_rows),
        })

    # Pagination (cap is lifted so all invoices of a selected customer can be shown)
    max_page_size = 1000 if customers_filter else 100
    default_page_size = 1000 if customers_filter else 100
    try:
        page_size = int(request.GET.get('page_size', default_page_size))
    except ValueError:
        page_size = 20
    page_size = max(5, min(page_size, max_page_size))
    paginator = Paginator(qs, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # Distinct salesmen list
    salesmen = (
        SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )

    # Distinct customers list (same scope as the invoices the user may see)
    customers_scope_qs = SAPARInvoice.objects.all()
    if not (request.user.is_superuser or request.user.is_staff):
        customers_scope_qs = customers_scope_qs.filter(salesman_scope_q_salesorder(request.user))
    customers = list(
        customers_scope_qs
        .exclude(customer_code__isnull=True).exclude(customer_code='')
        .values('customer_code')
        .annotate(name=Max('customer_name'))
        .order_by('name')
    )
    # Salesmen each customer has invoices with (used to narrow the customer dropdown in the UI)
    _cust_salesmen = {}
    for _row in (
        customers_scope_qs
        .exclude(customer_code__isnull=True).exclude(customer_code='')
        .exclude(salesman_name__isnull=True).exclude(salesman_name='')
        .values('customer_code', 'salesman_name').distinct()
    ):
        _cust_salesmen.setdefault(_row['customer_code'], set()).add(_row['salesman_name'])
    for _c in customers:
        _c['salesmen'] = '|'.join(sorted(_cust_salesmen.get(_c['customer_code'], ())))

    # Year options: earliest invoice year (or 2 years back) .. latest of this year / latest invoice year
    from django.db.models.functions import ExtractYear as _ExtractYear
    data_years = [
        r['y'] for r in customers_scope_qs.exclude(posting_date__isnull=True)
        .annotate(y=_ExtractYear('posting_date')).values('y').distinct()
    ]
    _cy = date.today().year
    _y_first = min(data_years + [_cy - 2])
    _y_last = max(data_years + [_cy])
    year_options = [str(y) for y in range(_y_last, _y_first - 1, -1)]
    import calendar as _cal
    month_options = [{'value': str(n), 'label': _cal.month_name[n]} for n in range(1, 13)]

    return render(request, 'salesorders/arinvoice_list.html', {
        'month_options': month_options,
        'year_options': year_options,
        'customers': customers,
        'current_month_summary': current_month_summary,
        'show_customer_count': show_customer_count,
        'monthly_rows': monthly_rows,
        'monthly_totals': monthly_totals,
        'page_obj': page_obj,
        'total_count': paginator.count,
        'total_value': total_value,
        'total_without_vat_value': total_without_vat_value,
        'vat_total_value': vat_total_value,
        'total_gross_profit_value': total_gross_profit_value,
        'gp_percent_value': gp_percent_value,
        'salesmen': salesmen,
        'filters': {
            'q': q,
            'salesmen_filter': salesmen_filter,
            'customers_filter': customers_filter,
            'month': month_filter['months'],
            'year': month_filter['years'],
            'cancel_status': cancel_status_filter or 'All',
            'store': store_filter,
            'start': start,
            'end': end,
            'page_size': page_size,
            'total': total_range,
        }
    })


def _excel_safe(value):
    """Strip control characters (present in some SAP text) that openpyxl rejects."""
    if isinstance(value, str):
        return ILLEGAL_CHARACTERS_RE.sub('', value)
    return value


@login_required
def export_arinvoice_list_excel(request):
    """
    Exports the filtered list of AR invoices to an Excel file.
    Respects all filters: q, salesman, start/end date, cancel_status, total range.
    """
    from django.http import HttpResponse
    from io import BytesIO

    # 1. APPLY FILTERS (Exact copy from arinvoice_list)
    qs = SAPARInvoice.objects.all()
    
    # Apply salesman scope if user is not staff
    if not (request.user.is_superuser or request.user.is_staff):
        qs = qs.filter(salesman_scope_q_salesorder(request.user))
    
    # Filters
    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    cancel_status_filter = request.GET.get('cancel_status', '').strip()
    store_filter = request.GET.get('store', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    total_range = request.GET.get('total', '').strip()
    
    # Apply Store Filter
    if store_filter:
        qs = qs.filter(store=store_filter)
    
    # Apply List Filter
    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            qs = qs.filter(salesman_name__in=clean_salesmen)

    # Customer filter (optional)
    qs, _customers_filter = _arinvoice_customer_filter(qs, request)

    # Cancel status filter
    if cancel_status_filter:
        if cancel_status_filter == 'csNo':
            qs = qs.filter(cancel_status='csNo')
        elif cancel_status_filter == 'csYes':
            qs = qs.filter(cancel_status='csYes')
        elif cancel_status_filter == 'csCancellation':
            qs = qs.filter(cancel_status='csCancellation')
        elif cancel_status_filter == 'All':
            pass  # Show all
        else:
            qs = qs.filter(cancel_status=cancel_status_filter)

    if total_range:
        if total_range == "0-5000":
            qs = qs.filter(doc_total__gte=0, doc_total__lte=5000)
        elif total_range == "5001-10000":
            qs = qs.filter(doc_total__gte=5001, doc_total__lte=10000)
        elif total_range == "10001-25000":
            qs = qs.filter(doc_total__gte=10001, doc_total__lte=25000)
        elif total_range == "25001-50000":
            qs = qs.filter(doc_total__gte=25001, doc_total__lte=50000)
        elif total_range == "50001-100000":
            qs = qs.filter(doc_total__gte=50001, doc_total__lte=100000)
        elif total_range == "100000+":
            qs = qs.filter(doc_total__gt=100000)

    if q:
        if q.isdigit():
            qs = qs.filter(invoice_number__istartswith=q)
        elif len(q) < 3:
            qs = qs.filter(
                Q(customer_name__istartswith=q) |
                Q(salesman_name__istartswith=q) |
                Q(bp_reference_no__istartswith=q)
            )
        else:
            qs = qs.filter(
                Q(invoice_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(salesman_name__icontains=q) |
                Q(bp_reference_no__icontains=q) |
                Q(customer_code__icontains=q)
            )

    # Parse dates (YYYY-MM or YYYY-MM-DD)
    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:  # YYYY-MM
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    # Month filter (optional): replaces start/end when valid
    qs, _month_filter, _month_applied = _arinvoice_apply_month(qs, request)
    if not _month_applied:
        start_date = parse_date(start)
        end_date = parse_date(end)
        if start_date:
            qs = qs.filter(posting_date__gte=start_date)
        if end_date:
            qs = qs.filter(posting_date__lte=end_date)

    # Ordering
    qs = qs.order_by('-posting_date', '-invoice_number')

    # 2. PREPARE DATA FOR EXCEL
    data = []
    for invoice in qs:
        # Format cancel status for display
        cancel_status_display = {
            'csNo': 'Active',
            'csYes': 'Cancelled',
            'csCancellation': 'Cancellation'
        }.get(invoice.cancel_status, invoice.cancel_status or '')
        
        row_data = {
            'Date': invoice.posting_date.strftime('%Y-%m-%d') if invoice.posting_date else '',
            'Invoice Number': invoice.invoice_number,
            'Customer': invoice.customer_name or '',
            'Customer Code': invoice.customer_code or '',
            'Salesman': invoice.salesman_name or '',
            'BP Reference': invoice.bp_reference_no or '',
            'Doc Total (with VAT)': float(invoice.doc_total) if invoice.doc_total else 0.0,
            'Total (without VAT)': float(invoice.doc_total_without_vat) if invoice.doc_total_without_vat else 0.0,
            'VAT Amount': float(invoice.vat_sum) if invoice.vat_sum else 0.0,
            'Cancel Status': cancel_status_display,
            'VAT Number': invoice.vat_number or '',
            'Due Date': invoice.doc_due_date.strftime('%Y-%m-%d') if invoice.doc_due_date else '',
        }
        # Only include Total GP and GP% for admin users
        if request.user.is_superuser or request.user.is_staff or (hasattr(request.user, 'role') and request.user.role.role == 'Admin'):
            total_gp = float(invoice.total_gross_profit) if invoice.total_gross_profit else 0.0
            total_without_vat = float(invoice.doc_total_without_vat) if invoice.doc_total_without_vat else 0.0
            row_data['Total GP'] = total_gp
            row_data['GP%'] = round((total_gp / total_without_vat * 100), 2) if total_without_vat else 0.0
        data.append({key: _excel_safe(value) for key, value in row_data.items()})

    # 3. CREATE EXCEL FILE
    df = pd.DataFrame(data)

    # Create Excel writer
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='AR Invoices', index=False)
        
        # Get the worksheet
        worksheet = writer.sheets['AR Invoices']
        
        # Format header row
        from openpyxl.styles import Font, PatternFill, Alignment
        header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF", size=11)
        
        for cell in worksheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        
        # Auto-adjust column widths
        for column in worksheet.columns:
            max_length = 0
            column_letter = column[0].column_letter
            for cell in column:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except:
                    pass
            adjusted_width = min(max_length + 2, 50)
            worksheet.column_dimensions[column_letter].width = adjusted_width
        
        # Set row height for header
        worksheet.row_dimensions[1].height = 20
    
    # 4. PREPARE HTTP RESPONSE
    output.seek(0)
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    filename = f"AR_Invoices_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'

    return response


@login_required
def export_arinvoice_list_pdf(request):
    """
    Exports the filtered list of AR invoices to PDF.
    Same GET filters as arinvoice_list / export_arinvoice_list_excel.
    """
    MAX_ROWS = 2500

    qs = SAPARInvoice.objects.all()
    if not (request.user.is_superuser or request.user.is_staff):
        qs = qs.filter(salesman_scope_q_salesorder(request.user))

    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    cancel_status_filter = request.GET.get('cancel_status', '').strip()
    store_filter = request.GET.get('store', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    total_range = request.GET.get('total', '').strip()

    if store_filter:
        qs = qs.filter(store=store_filter)

    clean_salesmen = [s for s in salesmen_filter if s.strip()]
    if clean_salesmen:
        qs = qs.filter(salesman_name__in=clean_salesmen)

    qs, _customers_filter = _arinvoice_customer_filter(qs, request)

    if cancel_status_filter and cancel_status_filter != 'All':
        qs = qs.filter(cancel_status=cancel_status_filter)

    total_bounds = {
        "0-5000": {'doc_total__gte': 0, 'doc_total__lte': 5000},
        "5001-10000": {'doc_total__gte': 5001, 'doc_total__lte': 10000},
        "10001-25000": {'doc_total__gte': 10001, 'doc_total__lte': 25000},
        "25001-50000": {'doc_total__gte': 25001, 'doc_total__lte': 50000},
        "50001-100000": {'doc_total__gte': 50001, 'doc_total__lte': 100000},
        "100000+": {'doc_total__gt': 100000},
    }
    if total_range in total_bounds:
        qs = qs.filter(**total_bounds[total_range])

    if q:
        if q.isdigit():
            qs = qs.filter(invoice_number__istartswith=q)
        elif len(q) < 3:
            qs = qs.filter(
                Q(customer_name__istartswith=q) |
                Q(salesman_name__istartswith=q) |
                Q(bp_reference_no__istartswith=q)
            )
        else:
            qs = qs.filter(
                Q(invoice_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(salesman_name__icontains=q) |
                Q(bp_reference_no__icontains=q) |
                Q(customer_code__icontains=q)
            )

    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:  # YYYY-MM
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    qs, _month_filter, _month_applied = _arinvoice_apply_month(qs, request)
    if not _month_applied:
        start_date = parse_date(start)
        end_date = parse_date(end)
        if start_date:
            qs = qs.filter(posting_date__gte=start_date)
        if end_date:
            qs = qs.filter(posting_date__lte=end_date)

    qs = qs.order_by('-posting_date', '-invoice_number')

    total_matching = qs.count()
    truncated = total_matching > MAX_ROWS
    rows = list(qs[:MAX_ROWS])

    # Same GP visibility rule as export_arinvoice_list_excel
    show_gp = request.user.is_superuser or request.user.is_staff or (
        hasattr(request.user, 'role') and request.user.role.role == 'Admin'
    )

    status_labels = {'csNo': 'Active', 'csYes': 'Cancelled', 'csCancellation': 'Cancellation'}

    DARK_BLUE = HexColor("#1E3A5F")
    ORANGE = HexColor("#f0ab00")
    LIGHT_GRAY = HexColor("#F5F5F5")
    GRAY_TEXT = HexColor("#808080")
    LIGHT_BLUE_LINE = HexColor("#4A90D9")

    margin_x = 0.4 * inch
    margin_y = 0.45 * inch
    pagesize = landscape(A4)
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=pagesize,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=margin_y,
        bottomMargin=margin_y,
    )
    available_width = pagesize[0] - 2 * margin_x

    pdf_styles = getSampleStyleSheet()
    company_style = ParagraphStyle(
        "ArListCompany", parent=pdf_styles["Normal"], fontName="Helvetica-Bold",
        fontSize=9, textColor=DARK_BLUE, leading=11,
    )
    address_style = ParagraphStyle(
        "ArListAddress", parent=pdf_styles["Normal"], fontName="Helvetica",
        fontSize=7, textColor=colors.black, leading=9,
    )
    title_style = ParagraphStyle(
        "ArListTitle", parent=pdf_styles["Normal"], fontName="Helvetica-Bold",
        fontSize=10, textColor=DARK_BLUE,
    )
    gray_label = ParagraphStyle(
        "ArListGray", parent=pdf_styles["Normal"], fontName="Helvetica",
        fontSize=7, textColor=GRAY_TEXT,
    )
    bold_style = ParagraphStyle(
        "ArListBold", parent=pdf_styles["Normal"], fontName="Helvetica-Bold",
        fontSize=8, textColor=colors.black,
    )
    cell_style = ParagraphStyle(
        "ArListCell", parent=pdf_styles["Normal"], fontName="Helvetica",
        fontSize=6, textColor=colors.black, leading=8,
    )
    cell_right = ParagraphStyle(
        "ArListCellRight", parent=pdf_styles["Normal"], fontName="Helvetica",
        fontSize=6, textColor=colors.black, alignment=TA_RIGHT, leading=8,
    )
    cell_center = ParagraphStyle(
        "ArListCellCenter", parent=pdf_styles["Normal"], fontName="Helvetica",
        fontSize=6, textColor=colors.black, alignment=TA_CENTER, leading=8,
    )

    generated = datetime.now().strftime("%d.%m.%y %H:%M")

    def on_page(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(GRAY_TEXT)
        num = canvas.getPageNumber()
        canvas.drawRightString(pagesize[0] - margin_x, margin_y * 0.5, f"Page {num}")
        if num > 1:
            canvas.setFont("Helvetica-Bold", 9)
            canvas.setFillColor(DARK_BLUE)
            canvas.drawString(
                margin_x, pagesize[1] - 0.32 * inch,
                "Junaid Sanitary & Electrical — AR Invoices Report",
            )
            canvas.setStrokeColor(LIGHT_BLUE_LINE)
            canvas.setLineWidth(1)
            canvas.line(
                margin_x, pagesize[1] - 0.38 * inch,
                pagesize[0] - margin_x, pagesize[1] - 0.38 * inch,
            )
        canvas.restoreState()

    elements = []

    logo_path = os.path.join(settings.BASE_DIR, "media", "footer-logo1.png")
    logo_img = None
    if os.path.exists(logo_path):
        try:
            logo_img = Image(logo_path, width=2.0 * inch, height=0.78 * inch)
        except Exception:
            logo_img = None

    left_block = []
    if logo_img:
        left_block.append([logo_img])
    else:
        left_block.append([Paragraph("<b>JUNAID</b>", company_style)])
    left_block.append([Spacer(1, 0.06 * inch)])
    left_block.append(
        [Paragraph("<b>Junaid Sanitary & Electrical Materials Trading (L.L.C)</b>", company_style)]
    )
    left_block.append([Paragraph("Dubai Investment Park-2, Dubai", address_style)])
    left_block.append([Paragraph("04-2367723", address_style)])
    left_block.append([Paragraph("100225006400003", address_style)])

    left_table = Table(left_block, colWidths=[3.2 * inch])
    left_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
    ]))

    title_with_bar = Table(
        [["", Paragraph("<b>AR INVOICES</b>", title_style)]],
        colWidths=[0.1 * inch, 4.4 * inch],
    )
    title_with_bar.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), ORANGE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (0, 0), 0),
        ("RIGHTPADDING", (0, 0), (0, 0), 0),
        ("LEFTPADDING", (1, 0), (1, 0), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))

    meta_row = Table(
        [[
            Paragraph("Generated", gray_label),
            Paragraph(f"<b>{html_escape(generated)}</b>", bold_style),
            Paragraph("Rows in this PDF", gray_label),
            Paragraph(f"<b>{len(rows)}</b>", bold_style),
            Paragraph("Total matching filters", gray_label),
            Paragraph(f"<b>{total_matching}</b>", bold_style),
        ]],
        colWidths=[0.75 * inch, 1.15 * inch, 1.05 * inch, 0.65 * inch, 1.35 * inch, 0.75 * inch],
    )
    meta_row.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))

    header_top = Table(
        [[left_table, title_with_bar]],
        colWidths=[3.4 * inch, available_width - 3.4 * inch],
    )
    header_top.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]))
    elements.append(header_top)
    elements.append(meta_row)
    if truncated:
        elements.append(
            Paragraph(
                f'<font color="#C0392B"><b>Note:</b> Export limited to {MAX_ROWS} rows; refine filters to narrow results.</font>',
                cell_style,
            )
        )
    elements.append(Spacer(1, 0.12 * inch))

    hdr = [
        Paragraph("<b>Date</b>", bold_style),
        Paragraph("<b>Invoice</b>", bold_style),
        Paragraph("<b>Customer</b>", bold_style),
        Paragraph("<b>Salesman</b>", bold_style),
        Paragraph("<b>BP Ref.</b>", bold_style),
        Paragraph("<b>Status</b>", bold_style),
        Paragraph("<b>Total incl VAT</b>", bold_style),
        Paragraph("<b>Total w/o VAT</b>", bold_style),
        Paragraph("<b>VAT</b>", bold_style),
    ]
    if show_gp:
        hdr.append(Paragraph("<b>Total GP</b>", bold_style))

    table_rows = [hdr]
    sum_total = Decimal("0")
    sum_wo = Decimal("0")
    sum_vat = Decimal("0")
    sum_gp = Decimal("0")

    for inv in rows:
        date_s = inv.posting_date.strftime("%d/%m/%Y") if inv.posting_date else "—"
        total = inv.doc_total or Decimal("0")
        wov = inv.doc_total_without_vat or Decimal("0")
        vat = inv.vat_sum or Decimal("0")
        gp = inv.total_gross_profit or Decimal("0")
        sum_total += total
        sum_wo += wov
        sum_vat += vat
        sum_gp += gp
        status = status_labels.get(inv.cancel_status, inv.cancel_status or "—")

        row_cells = [
            Paragraph(html_escape(date_s), cell_style),
            Paragraph(html_escape(str(inv.invoice_number or "—")), cell_style),
            Paragraph(html_escape(str(inv.customer_name or "—")), cell_style),
            Paragraph(html_escape(str(inv.salesman_name or "—")), cell_style),
            Paragraph(html_escape(str(inv.bp_reference_no or "—")), cell_style),
            Paragraph(html_escape(status), cell_center),
            Paragraph(f"{float(total):,.2f}", cell_right),
            Paragraph(f"{float(wov):,.2f}", cell_right),
            Paragraph(f"{float(vat):,.2f}", cell_right),
        ]
        if show_gp:
            row_cells.append(Paragraph(f"{float(gp):,.2f}", cell_right))
        table_rows.append(row_cells)

    base_widths = [0.62, 0.78, 2.0, 1.0, 0.75, 0.62, 0.78, 0.78, 0.6]
    if show_gp:
        base_widths.append(0.65)
    base_widths = [w * inch for w in base_widths]
    scale = available_width / sum(base_widths)
    col_widths = [w * scale for w in base_widths]

    data_table = Table(table_rows, colWidths=col_widths, repeatRows=1)
    data_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), LIGHT_GRAY),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 7),
        ("ALIGN", (0, 0), (-1, 0), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, 0), 1, HexColor("#CCCCCC")),
        ("LINEBELOW", (0, 1), (-1, -1), 0.5, HexColor("#EEEEEE")),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    elements.append(data_table)
    elements.append(Spacer(1, 0.14 * inch))

    footer_parts = [Paragraph("<b>Totals (this PDF)</b>", bold_style)]
    footer_parts += [Paragraph("", cell_style) for _ in range(5)]
    footer_parts += [
        Paragraph(f"<b>{float(sum_total):,.2f}</b>", cell_right),
        Paragraph(f"<b>{float(sum_wo):,.2f}</b>", cell_right),
        Paragraph(f"<b>{float(sum_vat):,.2f}</b>", cell_right),
    ]
    if show_gp:
        footer_parts.append(Paragraph(f"<b>{float(sum_gp):,.2f}</b>", cell_right))

    sum_table = Table([footer_parts], colWidths=col_widths)
    sum_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LINEABOVE", (0, 0), (-1, -1), 1, HexColor("#CCCCCC")),
    ]))
    elements.append(sum_table)

    doc.build(elements, onFirstPage=on_page, onLaterPages=on_page)

    pdf_bytes = buffer.getvalue()
    buffer.close()
    fname = f'ar_invoices_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf'
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response


@login_required
def arinvoice_detail(request, invoice_number):
    invoice = get_object_or_404(SAPARInvoice, invoice_number=invoice_number)
    
    # Enforce scope for non-staff users
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPARInvoice.objects.filter(
            Q(pk=invoice.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("AR Invoice not found")
    
    # Get items
    items = invoice.items.all().order_by('line_no', 'id')
    
    # Calculate totals
    # IMPORTANT: keep subtotal exactly as stored (DocTotal - VATSum - RoundingDiffAmount).
    subtotal = invoice.doc_total_without_vat or Decimal("0.00")
    vat_amount = invoice.vat_sum or Decimal("0.00")
    grand_total = invoice.doc_total or Decimal("0.00")

    # Discount is shown for reference only; it should NOT change the subtotal display.
    # Also keep it non-negative for display to avoid "--" in templates.
    subtotal_before_discount = invoice.subtotal_before_discount or Decimal("0.00")
    discount_amount = Decimal("0.00")
    if invoice.discount_percent and invoice.discount_percent > 0:
        discount_amount = (subtotal_before_discount - subtotal).copy_abs().quantize(Decimal("0.01"))
    
    # Cancel status label
    cancel_status_label = {
        'csNo': 'Not Cancelled',
        'csYes': 'Cancelled',
        'csCancellation': 'Cancellation Invoice'
    }.get(invoice.cancel_status, invoice.cancel_status or '—')
    
    # Check for related cancellation invoice if this is cancelled
    related_cancellation = None
    if invoice.cancel_status == 'csYes':
        # Try to find the cancellation invoice (csCancellation) with same customer and similar date
        related_cancellation = SAPARInvoice.objects.filter(
            customer_code=invoice.customer_code,
            cancel_status='csCancellation',
            posting_date__gte=invoice.posting_date if invoice.posting_date else None
        ).first()
    
    ctx = {
        'invoice': invoice,
        'items': items,
        'subtotal': subtotal,
        'subtotal_before_discount': subtotal_before_discount,
        'discount_amount': discount_amount,
        'vat_amount': vat_amount,
        'grand_total': grand_total,
        'total_gross_profit': invoice.total_gross_profit or Decimal("0.00"),
        'cancel_status_label': cancel_status_label,
        'related_cancellation': related_cancellation,
        'rounding_diff_amount': invoice.rounding_diff_amount or Decimal("0.00"),
    }
    acc_row = AccountsRecordingEntry.objects.filter(
        document_kind=AccountsRecordingEntry.DocumentKind.INVOICE,
        document_number=invoice.invoice_number,
    ).first()
    ctx['accounts_internal_remark'] = (acc_row.accounts_internal_remark or '') if acc_row else ''
    ctx.update(_ar_detail_list_back_context(
        request,
        default_list_url_name='arinvoice_list',
        list_back_label='Back to AR Invoices',
    ))
    return render(request, 'salesorders/arinvoice_detail.html', ctx)


# =====================
# AR Credit Memo: List
# =====================
def _arcreditmemo_filtered_qs(request):
    """
    Credit memos the user may see, with the list page's GET filters applied.
    Shared by the list and its Excel / PDF exports so they cannot drift apart.
    """
    # Scope by logged-in user
    qs = SAPARCreditMemo.objects.all()
    
    # Apply salesman scope if user is not staff
    if not (request.user.is_superuser or request.user.is_staff):
        qs = qs.filter(salesman_scope_q_salesorder(request.user))
    
    # Filters
    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    cancel_status_filter = request.GET.get('cancel_status', '').strip()
    store_filter = request.GET.get('store', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    total_range = request.GET.get('total', '').strip()
    
    # Apply Store Filter
    if store_filter:
        qs = qs.filter(store=store_filter)
    
    # Apply List Filter
    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            qs = qs.filter(salesman_name__in=clean_salesmen)
    
    # Cancel status filter
    if cancel_status_filter:
        if cancel_status_filter == 'csNo':
            qs = qs.filter(cancel_status='csNo')
        elif cancel_status_filter == 'csYes':
            qs = qs.filter(cancel_status='csYes')
        elif cancel_status_filter == 'csCancellation':
            qs = qs.filter(cancel_status='csCancellation')
        elif cancel_status_filter == 'All':
            pass  # Show all
        else:
            qs = qs.filter(cancel_status=cancel_status_filter)
    
    if total_range:
        if total_range == "0-5000":
            qs = qs.filter(doc_total__gte=0, doc_total__lte=5000)
        elif total_range == "5001-10000":
            qs = qs.filter(doc_total__gte=5001, doc_total__lte=10000)
        elif total_range == "10001-25000":
            qs = qs.filter(doc_total__gte=10001, doc_total__lte=25000)
        elif total_range == "25001-50000":
            qs = qs.filter(doc_total__gte=25001, doc_total__lte=50000)
        elif total_range == "50001-100000":
            qs = qs.filter(doc_total__gte=50001, doc_total__lte=100000)
        elif total_range == "100000+":
            qs = qs.filter(doc_total__gt=100000)
    
    if q:
        if q.isdigit():
            qs = qs.filter(credit_memo_number__istartswith=q)
        elif len(q) < 3:
            qs = qs.filter(
                Q(customer_name__istartswith=q) |
                Q(salesman_name__istartswith=q) |
                Q(bp_reference_no__istartswith=q)
            )
        else:
            qs = qs.filter(
                Q(credit_memo_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(salesman_name__icontains=q) |
                Q(bp_reference_no__icontains=q) |
                Q(customer_code__icontains=q)
            )
    
    # Parse dates
    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:  # YYYY-MM
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None
    
    start_date = parse_date(start)
    end_date = parse_date(end)
    if start_date:
        qs = qs.filter(posting_date__gte=start_date)
    if end_date:
        qs = qs.filter(posting_date__lte=end_date)

    return qs


@login_required
def arcreditmemo_list(request):
    qs = _arcreditmemo_filtered_qs(request)

    # Echoed back into the filter form
    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    cancel_status_filter = request.GET.get('cancel_status', '').strip()
    store_filter = request.GET.get('store', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    total_range = request.GET.get('total', '').strip()

    # Calculate totals
    grand_total_agg = qs.aggregate(
        total=Coalesce(Sum('doc_total'), Value(0, output_field=DecimalField())),
        total_without_vat=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField())),
        vat_total=Coalesce(Sum('vat_sum'), Value(0, output_field=DecimalField()))
    )
    total_value = grand_total_agg['total']
    total_without_vat_value = grand_total_agg['total_without_vat']
    vat_total_value = grand_total_agg['vat_total']
    
    qs = qs.order_by('-posting_date', '-credit_memo_number')
    
    # Pagination
    try:
        page_size = int(request.GET.get('page_size', 100))
    except ValueError:
        page_size = 20
    page_size = max(5, min(page_size, 100))
    paginator = Paginator(qs, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Distinct salesmen list
    salesmen = (
        SAPARCreditMemo.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )
    
    return render(request, 'salesorders/arcreditmemo_list.html', {
        'page_obj': page_obj,
        'total_count': paginator.count,
        'total_value': total_value,
        'total_without_vat_value': total_without_vat_value,
        'vat_total_value': vat_total_value,
        'salesmen': salesmen,
        'filters': {
            'q': q,
            'salesmen_filter': salesmen_filter,
            'cancel_status': cancel_status_filter or 'All',
            'store': store_filter,
            'start': start,
            'end': end,
            'page_size': page_size,
            'total': total_range,
        }
    })


_CREDIT_MEMO_STATUS_LABELS = {'csNo': 'Active', 'csYes': 'Cancelled', 'csCancellation': 'Cancellation'}


@login_required
def export_arcreditmemo_list_excel(request):
    """Excel export of the filtered AR credit memo list (same GET filters as the page)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    qs = _arcreditmemo_filtered_qs(request).order_by('-posting_date', '-credit_memo_number')

    columns = [
        ('Date', 12), ('Credit Memo Number', 20), ('Customer', 45), ('Customer Code', 16),
        ('Salesman', 28), ('BP Reference', 24), ('Total (with VAT)', 18),
        ('Total (without VAT)', 20), ('VAT Amount', 14), ('Cancel Status', 15),
        ('VAT Number', 20), ('Due Date', 12),
    ]

    wb = Workbook()
    ws = wb.active
    ws.title = 'AR Credit Memos'
    ws.append([name for name, _width in columns])

    for cm in qs.iterator():
        ws.append([_excel_safe(value) for value in (
            cm.posting_date,
            cm.credit_memo_number,
            cm.customer_name or '',
            cm.customer_code or '',
            cm.salesman_name or '',
            cm.bp_reference_no or '',
            float(cm.doc_total or 0),
            float(cm.doc_total_without_vat or 0),
            float(cm.vat_sum or 0),
            _CREDIT_MEMO_STATUS_LABELS.get(cm.cancel_status, cm.cancel_status or ''),
            cm.vat_number or '',
            cm.doc_due_date,
        )])
        for cell in ws[ws.max_row]:
            if cell.data_type == 'f':
                cell.data_type = 's'  # SAP text starting with "=" must never run as a formula
        for index in (1, 12):
            ws.cell(ws.max_row, index).number_format = 'yyyy-mm-dd'
        for index in (7, 8, 9):
            ws.cell(ws.max_row, index).number_format = '#,##0.00'

    header_fill = PatternFill(start_color='366092', end_color='366092', fill_type='solid')
    for cell, (_name, width) in zip(ws[1], columns):
        cell.fill = header_fill
        cell.font = Font(bold=True, color='FFFFFF', size=11)
        cell.alignment = Alignment(horizontal='center', vertical='center')
        ws.column_dimensions[cell.column_letter].width = width
    ws.row_dimensions[1].height = 20
    ws.freeze_panes = 'A2'

    output = BytesIO()
    wb.save(output)
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    filename = f"AR_Credit_Memos_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def export_arcreditmemo_list_pdf(request):
    """PDF export of the filtered AR credit memo list (same GET filters as the page)."""
    MAX_ROWS = 2500

    qs = _arcreditmemo_filtered_qs(request).order_by('-posting_date', '-credit_memo_number')
    total_matching = qs.count()
    rows = list(qs[:MAX_ROWS])

    dark_blue = HexColor("#1E3A5F")
    base = getSampleStyleSheet()["Normal"]
    company_style = ParagraphStyle("CmCompany", parent=base, fontName="Helvetica-Bold", fontSize=9, textColor=dark_blue, leading=11)
    title_style = ParagraphStyle("CmTitle", parent=base, fontName="Helvetica-Bold", fontSize=12, textColor=dark_blue, alignment=TA_RIGHT, leading=15)
    cell_style = ParagraphStyle("CmCell", parent=base, fontName="Helvetica", fontSize=7, leading=9)
    cell_right = ParagraphStyle("CmCellRight", parent=cell_style, alignment=TA_RIGHT)
    head_style = ParagraphStyle("CmHead", parent=cell_style, fontName="Helvetica-Bold")
    head_right = ParagraphStyle("CmHeadRight", parent=head_style, alignment=TA_RIGHT)

    pagesize = landscape(A4)
    margin = 0.4 * inch
    available_width = pagesize[0] - 2 * margin
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=pagesize, title="AR Credit Memos",
        leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=0.5 * inch,
    )

    def on_page(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(HexColor("#808080"))
        canvas.drawRightString(pagesize[0] - margin, 0.25 * inch, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    header = Table(
        [[
            Paragraph("Junaid Sanitary &amp; Electrical Materials Trading (L.L.C)", company_style),
            Paragraph("AR CREDIT MEMOS", title_style),
        ]],
        colWidths=[available_width * 0.6, available_width * 0.4],
    )
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("LINEBELOW", (0, 0), (-1, -1), 1, dark_blue),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))

    info = f"Generated {datetime.now().strftime('%d/%m/%Y %H:%M')} &nbsp;|&nbsp; Credit memos: {len(rows)} of {total_matching}"
    if total_matching > MAX_ROWS:
        info += f' &nbsp;|&nbsp; <font color="#C0392B"><b>Limited to {MAX_ROWS} rows; narrow the filters to see the rest.</b></font>'
    elements = [header, Spacer(1, 0.08 * inch), Paragraph(info, cell_style), Spacer(1, 0.1 * inch)]

    headings = ["Date", "Credit Memo", "Customer", "Salesman", "BP Ref.", "Status"]
    amount_headings = ["Total incl VAT", "Total w/o VAT", "VAT"]
    table_rows = [
        [Paragraph(h, head_style) for h in headings] + [Paragraph(h, head_right) for h in amount_headings]
    ]

    sums = [Decimal("0"), Decimal("0"), Decimal("0")]
    for cm in rows:
        amounts = [cm.doc_total or Decimal("0"), cm.doc_total_without_vat or Decimal("0"), cm.vat_sum or Decimal("0")]
        sums = [total + amount for total, amount in zip(sums, amounts)]
        texts = [
            cm.posting_date.strftime("%d/%m/%Y") if cm.posting_date else "-",
            cm.credit_memo_number,
            cm.customer_name or "-",
            cm.salesman_name or "-",
            cm.bp_reference_no or "-",
            _CREDIT_MEMO_STATUS_LABELS.get(cm.cancel_status, cm.cancel_status or "-"),
        ]
        table_rows.append(
            [Paragraph(html_escape(str(t)), cell_style) for t in texts]
            + [Paragraph(f"{a:,.2f}", cell_right) for a in amounts]
        )

    table_rows.append(
        [Paragraph("Totals (this PDF)", head_style)] + [""] * 5
        + [Paragraph(f"{total:,.2f}", head_right) for total in sums]
    )

    widths = [0.65, 0.8, 2.2, 1.3, 0.95, 0.75, 0.9, 0.9, 0.7]
    scale = available_width / (sum(widths) * inch)
    table = Table(table_rows, colWidths=[w * inch * scale for w in widths], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), HexColor("#F5F5F5")),
        ("BACKGROUND", (0, -1), (-1, -1), HexColor("#F5F5F5")),
        ("SPAN", (0, -1), (5, -1)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, 0), 1, HexColor("#CCCCCC")),
        ("LINEBELOW", (0, 1), (-1, -1), 0.5, HexColor("#EEEEEE")),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
    ]))
    elements.append(table)

    doc.build(elements, onFirstPage=on_page, onLaterPages=on_page)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    filename = f"AR_Credit_Memos_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def export_combined_sales_invoices_excel(request):
    """
    Exports the filtered combined list of AR invoices and credit memos to an Excel file.
    Respects all filters: q, salesman, start/end date, cancel_status, total range.
    """
    from django.http import HttpResponse
    
    # Use the same filter logic as combined_sales_invoices_list
    invoice_qs = SAPARInvoice.objects.all()
    creditmemo_qs = SAPARCreditMemo.objects.all()
    
    # Apply salesman scope if user is not staff
    if not (request.user.is_superuser or request.user.is_staff):
        invoice_qs = invoice_qs.filter(salesman_scope_q_salesorder(request.user))
        creditmemo_qs = creditmemo_qs.filter(salesman_scope_q_salesorder(request.user))
    
    # Filters
    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    cancel_status_filter = request.GET.get('cancel_status', '').strip()
    store_filter = request.GET.get('store', '').strip()
    document_type_filter = request.GET.get('document_type', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    total_range = request.GET.get('total', '').strip()
    
    # Helper function to apply filters (same as in combined_sales_invoices_list)
    def apply_filters(qs, is_invoice=True):
        if store_filter:
            qs = qs.filter(store=store_filter)
        if salesmen_filter:
            clean_salesmen = [s for s in salesmen_filter if s.strip()]
            if clean_salesmen:
                qs = qs.filter(salesman_name__in=clean_salesmen)
        if cancel_status_filter:
            if cancel_status_filter == 'csNo':
                qs = qs.filter(cancel_status='csNo')
            elif cancel_status_filter == 'csYes':
                qs = qs.filter(cancel_status='csYes')
            elif cancel_status_filter == 'csCancellation':
                qs = qs.filter(cancel_status='csCancellation')
            elif cancel_status_filter == 'All':
                pass
            else:
                qs = qs.filter(cancel_status=cancel_status_filter)
        if total_range:
            if total_range == "0-5000":
                qs = qs.filter(doc_total__gte=0, doc_total__lte=5000)
            elif total_range == "5001-10000":
                qs = qs.filter(doc_total__gte=5001, doc_total__lte=10000)
            elif total_range == "10001-25000":
                qs = qs.filter(doc_total__gte=10001, doc_total__lte=25000)
            elif total_range == "25001-50000":
                qs = qs.filter(doc_total__gte=25001, doc_total__lte=50000)
            elif total_range == "50001-100000":
                qs = qs.filter(doc_total__gte=50001, doc_total__lte=100000)
            elif total_range == "100000+":
                qs = qs.filter(doc_total__gt=100000)
        if q:
            if is_invoice:
                if q.isdigit():
                    qs = qs.filter(invoice_number__istartswith=q)
                elif len(q) < 3:
                    qs = qs.filter(
                        Q(customer_name__istartswith=q) |
                        Q(salesman_name__istartswith=q) |
                        Q(bp_reference_no__istartswith=q)
                    )
                else:
                    qs = qs.filter(
                        Q(invoice_number__icontains=q) |
                        Q(customer_name__icontains=q) |
                        Q(salesman_name__icontains=q) |
                        Q(bp_reference_no__icontains=q) |
                        Q(customer_code__icontains=q)
                    )
            else:
                if q.isdigit():
                    qs = qs.filter(credit_memo_number__istartswith=q)
                elif len(q) < 3:
                    qs = qs.filter(
                        Q(customer_name__istartswith=q) |
                        Q(salesman_name__istartswith=q) |
                        Q(bp_reference_no__istartswith=q)
                    )
                else:
                    qs = qs.filter(
                        Q(credit_memo_number__icontains=q) |
                        Q(customer_name__icontains=q) |
                        Q(salesman_name__icontains=q) |
                        Q(bp_reference_no__icontains=q) |
                        Q(customer_code__icontains=q)
                    )
        def parse_date(s):
            if not s:
                return None
            try:
                if len(s) == 7:
                    return datetime.strptime(s + '-01', '%Y-%m-%d').date()
                return datetime.strptime(s, '%Y-%m-%d').date()
            except ValueError:
                return None
        start_date = parse_date(start)
        end_date = parse_date(end)
        if start_date:
            qs = qs.filter(posting_date__gte=start_date)
        if end_date:
            qs = qs.filter(posting_date__lte=end_date)
        return qs
    
    invoice_qs = apply_filters(invoice_qs, is_invoice=True)
    creditmemo_qs = apply_filters(creditmemo_qs, is_invoice=False)
    
    # Apply document type filter - if specified, only include that type
    if document_type_filter == 'Invoice':
        creditmemo_qs = creditmemo_qs.none()  # Exclude credit memos
    elif document_type_filter == 'Credit Memo':
        invoice_qs = invoice_qs.none()  # Exclude invoices
    # If document_type_filter is empty or 'All', include both (no change)
    
    invoice_qs = invoice_qs.order_by('-posting_date', '-invoice_number')
    creditmemo_qs = creditmemo_qs.order_by('-posting_date', '-credit_memo_number')
    
    # Prepare data for export
    data = []
    
    # Check if user is admin
    is_admin = request.user.is_superuser or request.user.is_staff or (hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Admin')
    
    # Add invoices
    for inv in invoice_qs:
        row_data = {
            'Document Type': 'A/R Invoice',
            'Document Number': inv.invoice_number,
            'Posting Date': inv.posting_date.strftime('%Y-%m-%d') if inv.posting_date else '',
            'Customer Code': inv.customer_code or '',
            'Customer Name': inv.customer_name,
            'Salesman': inv.salesman_name or '',
            'BP Reference': inv.bp_reference_no or '',
            'Total (with VAT)': float(inv.doc_total or 0),
            'Total (without VAT)': float(inv.doc_total_without_vat or 0),
            'Cancel Status': inv.cancel_status or '',
        }
        # Only include Total GP for admin users
        if is_admin:
            row_data['Total GP'] = float(inv.total_gross_profit or 0)
        data.append(row_data)
    
    # Add credit memos
    for cm in creditmemo_qs:
        row_data = {
            'Document Type': 'A/R Credit Memo',
            'Document Number': cm.credit_memo_number,
            'Posting Date': cm.posting_date.strftime('%Y-%m-%d') if cm.posting_date else '',
            'Customer Code': cm.customer_code or '',
            'Customer Name': cm.customer_name,
            'Salesman': cm.salesman_name or '',
            'BP Reference': cm.bp_reference_no or '',
            'Total (with VAT)': float(cm.doc_total or 0),
            'Total (without VAT)': float(cm.doc_total_without_vat or 0),
            'Cancel Status': cm.cancel_status or '',
        }
        # Only include Total GP for admin users
        if is_admin:
            row_data['Total GP'] = float(cm.total_gross_profit or 0)
        data.append(row_data)
    
    # Sort by posting date descending, then document number
    data.sort(key=lambda x: (x['Posting Date'], x['Document Number']), reverse=True)
    
    # Create DataFrame
    df = pd.DataFrame([{key: _excel_safe(value) for key, value in row.items()} for row in data])
    
    # Create Excel file
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Combined Sales Invoices')
        
        # Get the worksheet
        worksheet = writer.sheets['Combined Sales Invoices']
        
        # Auto-adjust column widths
        for idx, col in enumerate(df.columns, 1):
            max_length = max(
                df[col].astype(str).map(len).max(),
                len(str(col))
            )
            worksheet.column_dimensions[chr(64 + idx)].width = min(max_length + 2, 50)
    
    output.seek(0)
    
    # Create response
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    filename = f'combined_sales_invoices_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    
    return response


@login_required
def export_combined_sales_invoices_pdf(request):
    """
    Export the filtered Combined Sales (AR Invoices + Credit Memos) list as PDF.
    Same GET filters as combined_sales_invoices_list; same visual theme as export_pi_list_pdf.
    """
    MAX_ROWS = 2500

    invoice_qs, creditmemo_qs, _ = get_combined_ar_filtered_querysets(
        request, request.user, salesman_scope_q_salesorder
    )
    invoice_qs = invoice_qs.order_by("-posting_date", "-invoice_number")
    creditmemo_qs = creditmemo_qs.order_by("-posting_date", "-credit_memo_number")

    invoice_list = list(invoice_qs)
    creditmemo_list = list(creditmemo_qs)
    for inv in invoice_list:
        setattr(inv, "document_type", "Invoice")
        setattr(inv, "document_number", inv.invoice_number)
    for cm in creditmemo_list:
        setattr(cm, "document_type", "Credit Memo")
        setattr(cm, "document_number", cm.credit_memo_number)

    combined_list = invoice_list + creditmemo_list
    combined_list.sort(
        key=lambda x: (
            x.posting_date if x.posting_date else datetime.min.date(),
            x.document_number if x.document_number else "",
        ),
        reverse=True,
    )

    total_matching = len(combined_list)
    truncated = total_matching > MAX_ROWS
    rows = combined_list[:MAX_ROWS] if truncated else combined_list

    show_gp = request.user.is_superuser or request.user.is_staff

    DARK_BLUE = HexColor("#1E3A5F")
    ORANGE = HexColor("#f0ab00")
    LIGHT_GRAY = HexColor("#F5F5F5")
    GRAY_TEXT = HexColor("#808080")
    LIGHT_BLUE_LINE = HexColor("#4A90D9")

    margin_x = 0.4 * inch
    margin_y = 0.45 * inch
    pagesize = landscape(A4)
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=pagesize,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=margin_y,
        bottomMargin=margin_y,
    )
    available_width = pagesize[0] - 2 * margin_x

    pdf_styles = getSampleStyleSheet()
    company_style = ParagraphStyle(
        "CsListCompany",
        parent=pdf_styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=9,
        textColor=DARK_BLUE,
        leading=11,
    )
    address_style = ParagraphStyle(
        "CsListAddress",
        parent=pdf_styles["Normal"],
        fontName="Helvetica",
        fontSize=7,
        textColor=colors.black,
        leading=9,
    )
    title_style = ParagraphStyle(
        "CsListTitle",
        parent=pdf_styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=10,
        textColor=DARK_BLUE,
    )
    gray_label = ParagraphStyle(
        "CsListGray",
        parent=pdf_styles["Normal"],
        fontName="Helvetica",
        fontSize=7,
        textColor=GRAY_TEXT,
    )
    bold_style = ParagraphStyle(
        "CsListBold",
        parent=pdf_styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8,
        textColor=colors.black,
    )
    cell_style = ParagraphStyle(
        "CsListCell",
        parent=pdf_styles["Normal"],
        fontName="Helvetica",
        fontSize=6,
        textColor=colors.black,
        leading=8,
    )
    cell_right = ParagraphStyle(
        "CsListCellRight",
        parent=pdf_styles["Normal"],
        fontName="Helvetica",
        fontSize=6,
        textColor=colors.black,
        alignment=TA_RIGHT,
        leading=8,
    )
    cell_center = ParagraphStyle(
        "CsListCellCenter",
        parent=pdf_styles["Normal"],
        fontName="Helvetica",
        fontSize=6,
        textColor=colors.black,
        alignment=TA_CENTER,
        leading=8,
    )

    generated = datetime.now().strftime("%d.%m.%y %H:%M")

    def on_page(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(GRAY_TEXT)
        num = canvas.getPageNumber()
        canvas.drawRightString(pagesize[0] - margin_x, margin_y * 0.5, f"Page {num}")
        if num > 1:
            canvas.setFont("Helvetica-Bold", 9)
            canvas.setFillColor(DARK_BLUE)
            canvas.drawString(
                margin_x,
                pagesize[1] - 0.32 * inch,
                "Junaid Sanitary & Electrical — Combined Sales Report",
            )
            canvas.setStrokeColor(LIGHT_BLUE_LINE)
            canvas.setLineWidth(1)
            canvas.line(
                margin_x,
                pagesize[1] - 0.38 * inch,
                pagesize[0] - margin_x,
                pagesize[1] - 0.38 * inch,
            )
        canvas.restoreState()

    elements = []

    logo_path = os.path.join(settings.BASE_DIR, "media", "footer-logo1.png")
    logo_img = None
    if os.path.exists(logo_path):
        try:
            logo_img = Image(logo_path, width=2.0 * inch, height=0.78 * inch)
        except Exception:
            logo_img = None

    left_block = []
    if logo_img:
        left_block.append([logo_img])
    else:
        left_block.append([Paragraph("<b>JUNAID</b>", company_style)])
    left_block.append([Spacer(1, 0.06 * inch)])
    left_block.append(
        [Paragraph("<b>Junaid Sanitary & Electrical Materials Trading (L.L.C)</b>", company_style)]
    )
    left_block.append([Paragraph("Dubai Investment Park-2, Dubai", address_style)])
    left_block.append([Paragraph("04-2367723", address_style)])
    left_block.append([Paragraph("100225006400003", address_style)])

    left_table = Table(left_block, colWidths=[3.2 * inch])
    left_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
        )
    )

    title_with_bar = Table(
        [["", Paragraph("<b>COMBINED SALES — INVOICES & CREDIT MEMOS</b>", title_style)]],
        colWidths=[0.1 * inch, 4.4 * inch],
    )
    title_with_bar.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, 0), ORANGE),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (0, 0), 0),
                ("RIGHTPADDING", (0, 0), (0, 0), 0),
                ("LEFTPADDING", (1, 0), (1, 0), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )

    meta_row = Table(
        [
            [
                Paragraph("Generated", gray_label),
                Paragraph(f"<b>{html_escape(generated)}</b>", bold_style),
                Paragraph("Rows in this PDF", gray_label),
                Paragraph(f"<b>{len(rows)}</b>", bold_style),
                Paragraph("Total matching filters", gray_label),
                Paragraph(f"<b>{total_matching}</b>", bold_style),
            ]
        ],
        colWidths=[0.75 * inch, 1.15 * inch, 1.05 * inch, 0.65 * inch, 1.35 * inch, 0.75 * inch],
    )
    meta_row.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))

    header_top = Table(
        [[left_table, title_with_bar]],
        colWidths=[3.4 * inch, available_width - 3.4 * inch],
    )
    header_top.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    elements.append(header_top)
    elements.append(meta_row)
    if truncated:
        elements.append(
            Paragraph(
                f'<font color="#C0392B"><b>Note:</b> Export limited to {MAX_ROWS} rows; refine filters to narrow results.</font>',
                cell_style,
            )
        )
    elements.append(Spacer(1, 0.12 * inch))

    hdr = [
        Paragraph("<b>Type</b>", bold_style),
        Paragraph("<b>Date</b>", bold_style),
        Paragraph("<b>Document</b>", bold_style),
        Paragraph("<b>Customer</b>", bold_style),
        Paragraph("<b>Salesman</b>", bold_style),
        Paragraph("<b>BP Ref.</b>", bold_style),
        Paragraph("<b>Total incl VAT</b>", bold_style),
        Paragraph("<b>Total w/o VAT</b>", bold_style),
    ]
    if show_gp:
        hdr.append(Paragraph("<b>Total GP</b>", bold_style))

    table_rows = [hdr]
    sum_vat = Decimal("0")
    sum_wo = Decimal("0")
    sum_gp = Decimal("0")

    for doc_row in rows:
        d = doc_row.posting_date
        date_s = d.strftime("%d/%m/%Y") if d else "—"
        dt = doc_row.document_type or "—"
        doc_no = html_escape(str(doc_row.document_number or "—"))
        cust = html_escape(str(doc_row.customer_name or "—"))
        sm = html_escape(str(doc_row.salesman_name or "—"))
        bp = html_escape(str(doc_row.bp_reference_no or "—"))
        vat = doc_row.doc_total or Decimal("0")
        wov = doc_row.doc_total_without_vat or Decimal("0")
        gp = doc_row.total_gross_profit or Decimal("0")
        sum_vat += vat
        sum_wo += wov
        sum_gp += gp

        row_cells = [
            Paragraph(html_escape(dt), cell_center),
            Paragraph(html_escape(date_s), cell_style),
            Paragraph(doc_no, cell_style),
            Paragraph(cust, cell_style),
            Paragraph(sm, cell_style),
            Paragraph(bp, cell_style),
            Paragraph(f"{float(vat):,.2f}", cell_right),
            Paragraph(f"{float(wov):,.2f}", cell_right),
        ]
        if show_gp:
            row_cells.append(Paragraph(f"{float(gp):,.2f}", cell_right))
        table_rows.append(row_cells)

    base_widths = [
        0.52 * inch,
        0.58 * inch,
        0.78 * inch,
        1.85 * inch,
        0.95 * inch,
        0.62 * inch,
        0.62 * inch,
        0.68 * inch,
    ]
    if show_gp:
        base_widths.append(0.58 * inch)

    scale = available_width / sum(base_widths)
    col_widths = [w * scale for w in base_widths]

    data_table = Table(table_rows, colWidths=col_widths, repeatRows=1)
    data_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), LIGHT_GRAY),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 7),
                ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LINEBELOW", (0, 0), (-1, 0), 1, HexColor("#CCCCCC")),
                ("LINEBELOW", (0, 1), (-1, -1), 0.5, HexColor("#EEEEEE")),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    elements.append(data_table)
    elements.append(Spacer(1, 0.14 * inch))

    footer_parts = [
        Paragraph("<b>Totals (this PDF)</b>", bold_style),
        Paragraph("", cell_style),
        Paragraph("", cell_style),
        Paragraph("", cell_style),
        Paragraph("", cell_style),
        Paragraph("", cell_style),
        Paragraph(f"<b>{float(sum_vat):,.2f}</b>", cell_right),
        Paragraph(f"<b>{float(sum_wo):,.2f}</b>", cell_right),
    ]
    if show_gp:
        footer_parts.append(Paragraph(f"<b>{float(sum_gp):,.2f}</b>", cell_right))

    sum_table = Table([footer_parts], colWidths=col_widths)
    sum_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LINEABOVE", (0, 0), (-1, -1), 1, HexColor("#CCCCCC")),
            ]
        )
    )
    elements.append(sum_table)

    doc.build(elements, onFirstPage=on_page, onLaterPages=on_page)

    pdf_bytes = buffer.getvalue()
    buffer.close()
    fname = f'combined_sales_invoices_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf'
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response


@login_required
def export_combined_itemwise_excel(request):
    """
    Export Combined Report as item-wise line items with Line Total and GP.
    One row per line item (invoice line or credit memo line).
    Respects same filters as combined_sales_invoices_list.
    """
    from django.http import HttpResponse
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from so.models import SAPARInvoiceItem, SAPARCreditMemoItem, Items

    invoice_qs = SAPARInvoice.objects.all()
    creditmemo_qs = SAPARCreditMemo.objects.all()

    if not (request.user.is_superuser or request.user.is_staff):
        invoice_qs = invoice_qs.filter(salesman_scope_q_salesorder(request.user))
        creditmemo_qs = creditmemo_qs.filter(salesman_scope_q_salesorder(request.user))

    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    cancel_status_filter = request.GET.get('cancel_status', '').strip()
    store_filter = request.GET.get('store', '').strip()
    document_type_filter = request.GET.get('document_type', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    total_range = request.GET.get('total', '').strip()

    def apply_filters(qs, is_invoice=True):
        if store_filter:
            qs = qs.filter(store=store_filter)
        if salesmen_filter:
            clean_salesmen = [s for s in salesmen_filter if s.strip()]
            if clean_salesmen:
                qs = qs.filter(salesman_name__in=clean_salesmen)
        if cancel_status_filter:
            if cancel_status_filter == 'csNo':
                qs = qs.filter(cancel_status='csNo')
            elif cancel_status_filter == 'csYes':
                qs = qs.filter(cancel_status='csYes')
            elif cancel_status_filter == 'csCancellation':
                qs = qs.filter(cancel_status='csCancellation')
            elif cancel_status_filter != 'All':
                qs = qs.filter(cancel_status=cancel_status_filter)
        if total_range:
            if total_range == "0-5000":
                qs = qs.filter(doc_total__gte=0, doc_total__lte=5000)
            elif total_range == "5001-10000":
                qs = qs.filter(doc_total__gte=5001, doc_total__lte=10000)
            elif total_range == "10001-25000":
                qs = qs.filter(doc_total__gte=10001, doc_total__lte=25000)
            elif total_range == "25001-50000":
                qs = qs.filter(doc_total__gte=25001, doc_total__lte=50000)
            elif total_range == "50001-100000":
                qs = qs.filter(doc_total__gte=50001, doc_total__lte=100000)
            elif total_range == "100000+":
                qs = qs.filter(doc_total__gt=100000)
        if q:
            if is_invoice:
                if q.isdigit():
                    qs = qs.filter(invoice_number__istartswith=q)
                elif len(q) < 3:
                    qs = qs.filter(
                        Q(customer_name__istartswith=q) |
                        Q(salesman_name__istartswith=q) |
                        Q(bp_reference_no__istartswith=q)
                    )
                else:
                    qs = qs.filter(
                        Q(invoice_number__icontains=q) |
                        Q(customer_name__icontains=q) |
                        Q(salesman_name__icontains=q) |
                        Q(bp_reference_no__icontains=q) |
                        Q(customer_code__icontains=q)
                    )
            else:
                if q.isdigit():
                    qs = qs.filter(credit_memo_number__istartswith=q)
                elif len(q) < 3:
                    qs = qs.filter(
                        Q(customer_name__istartswith=q) |
                        Q(salesman_name__istartswith=q) |
                        Q(bp_reference_no__istartswith=q)
                    )
                else:
                    qs = qs.filter(
                        Q(credit_memo_number__icontains=q) |
                        Q(customer_name__icontains=q) |
                        Q(salesman_name__icontains=q) |
                        Q(bp_reference_no__icontains=q) |
                        Q(customer_code__icontains=q)
                    )
        def parse_date(s):
            if not s:
                return None
            try:
                if len(s) == 7:
                    return datetime.strptime(s + '-01', '%Y-%m-%d').date()
                return datetime.strptime(s, '%Y-%m-%d').date()
            except ValueError:
                return None
        start_date = parse_date(start)
        end_date = parse_date(end)
        if start_date:
            qs = qs.filter(posting_date__gte=start_date)
        if end_date:
            qs = qs.filter(posting_date__lte=end_date)
        return qs

    invoice_qs = apply_filters(invoice_qs, is_invoice=True)
    creditmemo_qs = apply_filters(creditmemo_qs, is_invoice=False)

    if document_type_filter == 'Invoice':
        creditmemo_qs = creditmemo_qs.none()
    elif document_type_filter == 'Credit Memo':
        invoice_qs = invoice_qs.none()

    invoice_qs = invoice_qs.order_by('-posting_date', '-invoice_number')
    creditmemo_qs = creditmemo_qs.order_by('-posting_date', '-credit_memo_number')

    is_admin = request.user.is_superuser or request.user.is_staff or (
        hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Admin'
    )

    data = []

    invoice_items = SAPARInvoiceItem.objects.filter(
        invoice__in=invoice_qs
    ).select_related('invoice').order_by('-invoice__posting_date', '-invoice__invoice_number', 'line_no')
    item_codes = list(invoice_items.exclude(item_code__isnull=True).exclude(item_code='').values_list('item_code', flat=True).distinct())
    item_firm_map = dict(
        Items.objects.filter(item_code__in=item_codes).values_list('item_code', 'item_firm')
    ) if item_codes else {}

    for inv_item in invoice_items:
        inv = inv_item.invoice
        line_total = inv_item.line_total_after_discount if (
            inv_item.line_total_after_discount and inv_item.line_total_after_discount != 0
        ) else inv_item.line_total
        manufacturer = item_firm_map.get(inv_item.item_code or '', '') or ''
        row = {
            '_sort_date': inv.posting_date or datetime.min.date(),
            'Document Type': 'A/R Invoice',
            'Document Number': inv.invoice_number or '',
            'Posting Date': inv.posting_date.strftime('%d/%m/%Y') if inv.posting_date else '',
            'Customer Code': inv.customer_code or '',
            'Customer Name': inv.customer_name or '',
            'Sales Employee': inv.salesman_name or '',
            'Item Code': inv_item.item_code or '',
            'Item Description': inv_item.item_description or '',
            'Item Manufacturer': manufacturer,
            'Quantity': float(inv_item.quantity or 0),
            'Net Sale': float(line_total or 0),
        }
        if is_admin:
            row['Gross Profit'] = float(inv_item.gross_profit or 0)
        data.append(row)

    cm_item_codes = list(
        SAPARCreditMemoItem.objects.filter(credit_memo__in=creditmemo_qs)
        .exclude(item_code__isnull=True).exclude(item_code='')
        .values_list('item_code', flat=True).distinct()
    )
    cm_item_firm_map = dict(
        Items.objects.filter(item_code__in=cm_item_codes).values_list('item_code', 'item_firm')
    ) if cm_item_codes else {}

    creditmemo_items = SAPARCreditMemoItem.objects.filter(
        credit_memo__in=creditmemo_qs
    ).select_related('credit_memo').order_by('-credit_memo__posting_date', '-credit_memo__credit_memo_number', 'line_no')

    for cm_item in creditmemo_items:
        cm = cm_item.credit_memo
        line_total = cm_item.line_total_after_discount if (
            cm_item.line_total_after_discount and cm_item.line_total_after_discount != 0
        ) else cm_item.line_total
        manufacturer = cm_item_firm_map.get(cm_item.item_code or '', '') or ''
        row = {
            '_sort_date': cm.posting_date or datetime.min.date(),
            'Document Type': 'A/R Credit Memo',
            'Document Number': cm.credit_memo_number or '',
            'Posting Date': cm.posting_date.strftime('%d/%m/%Y') if cm.posting_date else '',
            'Customer Code': cm.customer_code or '',
            'Customer Name': cm.customer_name or '',
            'Sales Employee': cm.salesman_name or '',
            'Item Code': cm_item.item_code or '',
            'Item Description': cm_item.item_description or '',
            'Item Manufacturer': manufacturer,
            'Quantity': float(cm_item.quantity or 0),
            'Net Sale': float(line_total or 0),
        }
        if is_admin:
            row['Gross Profit'] = float(cm_item.gross_profit or 0)
        data.append(row)

    data.sort(key=lambda x: (x['_sort_date'], x['Document Number']), reverse=True)
    for i, row in enumerate(data, 1):
        row['#'] = i
        del row['_sort_date']

    wb = Workbook()
    ws = wb.active
    ws.title = 'Combined Itemwise'

    headers = ['#', 'Document Type', 'Document Number', 'Posting Date', 'Customer Code', 'Customer Name',
              'Sales Employee', 'Item Code', 'Item Description', 'Item Manufacturer', 'Quantity', 'Net Sale']
    if is_admin:
        headers.append('Gross Profit')

    header_fill = PatternFill(start_color='366092', end_color='366092', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF', size=11)
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin'),
    )

    for col, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=col, value=h)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        c.border = thin_border

    for row_idx, row_data in enumerate(data, 2):
        for col_idx, h in enumerate(headers, 1):
            val = _excel_safe(row_data.get(h, ''))
            c = ws.cell(row=row_idx, column=col_idx, value=val)
            c.border = thin_border
            if h in ('Quantity', 'Net Sale', 'Gross Profit'):
                c.alignment = Alignment(horizontal='right', vertical='center')
                if isinstance(val, (int, float)):
                    c.number_format = '#,##0.00'
            elif h == '#':
                c.alignment = Alignment(horizontal='center', vertical='center')
            else:
                c.alignment = Alignment(horizontal='left', vertical='center')

    col_widths = [6, 18, 16, 12, 14, 40, 18, 12, 45, 25, 12, 14]
    if is_admin:
        col_widths.append(14)
    for col, w in enumerate(col_widths, 1):
        if col <= len(headers):
            ws.column_dimensions[get_column_letter(col)].width = min(w, 50)
    ws.row_dimensions[1].height = 22
    ws.freeze_panes = 'B2'

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    filename = f'combined_itemwise_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def combined_sales_invoices_list(request):
    """
    Combined view that merges AR Invoices and AR Credit Memos into a single list.
    Shows header-level totals with Document Type column to distinguish between invoices and credit memos.
    """
    invoice_qs, creditmemo_qs, p = get_combined_ar_filtered_querysets(
        request, request.user, salesman_scope_q_salesorder
    )
    store_filter = p["store_filter"]
    salesmen_filter = p["salesmen_filter"]
    cancel_status_filter = p["cancel_status_filter"]
    document_type_filter = p["document_type_filter"]
    q = p["q"]
    start = p["start"]
    end = p["end"]
    total_range = p["total_range"]

    combined_total_without_vat, combined_total_gp = combined_ar_totals(invoice_qs, creditmemo_qs)
    combined_gp_percent = (
        float(combined_total_gp) / float(combined_total_without_vat) * 100
        if combined_total_without_vat else 0
    )
    summary = combined_ar_summary_metrics(
        request.user, salesman_scope_q_salesorder, store_filter, salesmen_filter
    )
    today_sales = summary["today_sales"]
    today_gp = summary["today_gp"]
    month_sales = summary["month_sales"]
    month_gp = summary["month_gp"]
    year_sales = summary["year_sales"]
    year_gp = summary["year_gp"]
    
    # Order both querysets
    invoice_qs = invoice_qs.order_by('-posting_date', '-invoice_number')
    creditmemo_qs = creditmemo_qs.order_by('-posting_date', '-credit_memo_number')
    
    # Convert to lists and add document_type attribute
    invoice_list = list(invoice_qs)
    creditmemo_list = list(creditmemo_qs)
    
    # Debug logging
    logger.info(f"Combined view - Invoices found: {len(invoice_list)}, Credit Memos found: {len(creditmemo_list)}")
    
    # Add document_type and document_number attributes to each object
    # Use setattr to ensure attributes are properly set
    for inv in invoice_list:
        setattr(inv, 'document_type', 'Invoice')
        setattr(inv, 'document_number', inv.invoice_number)
    
    for cm in creditmemo_list:
        setattr(cm, 'document_type', 'Credit Memo')
        setattr(cm, 'document_number', cm.credit_memo_number)
    
    # Combine lists
    combined_list = invoice_list + creditmemo_list
    logger.info(f"Combined view - Invoices: {len(invoice_list)}, Credit Memos: {len(creditmemo_list)}, Total combined: {len(combined_list)}")
    
    # Sort combined list by posting_date descending, then document_number descending
    # Handle None posting_date by using a very old date
    combined_list.sort(key=lambda x: (
        x.posting_date if x.posting_date else datetime.min.date(),
        x.document_number if x.document_number else ''
    ), reverse=True)
    
    # Pagination
    try:
        page_size = int(request.GET.get('page_size', 100))
    except ValueError:
        page_size = 20
    page_size = max(5, min(page_size, 100))
    
    paginator = Paginator(combined_list, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    all_salesmen = combined_ar_salesmen_list(request.user, salesman_scope_q_salesorder)
    
    # Check if user is admin
    is_admin = request.user.is_superuser or request.user.is_staff or (hasattr(request.user, 'role') and request.user.role.role == 'Admin')
    
    return render(request, 'salesorders/combined_sales_invoices_list.html', {
        'page_obj': page_obj,
        'total_count': paginator.count,
        'total_without_vat_value': combined_total_without_vat,
        'total_gross_profit_value': combined_total_gp,
        'gp_percent_value': combined_gp_percent,
        'salesmen': all_salesmen,
        'today_sales': today_sales,
        'today_gp': today_gp,
        'month_sales': month_sales,
        'month_gp': month_gp,
        'year_sales': year_sales,
        'year_gp': year_gp,
        'is_admin': is_admin,
        'filters': {
            'q': q,
            'salesmen_filter': salesmen_filter,
            'cancel_status': cancel_status_filter or 'All',
            'store': store_filter,
            'start': start,
            'end': end,
            'page_size': page_size,
            'total': total_range,
            'document_type': document_type_filter or 'All',
        }
    })


@login_required
def arcreditmemo_detail(request, credit_memo_number):
    creditmemo = get_object_or_404(SAPARCreditMemo, credit_memo_number=credit_memo_number)
    
    # Enforce scope for non-staff users
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPARCreditMemo.objects.filter(
            Q(pk=creditmemo.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404("AR Credit Memo not found")
    
    # Get items
    items = creditmemo.items.all().order_by('line_no', 'id')
    
    # Calculate totals
    # IMPORTANT: keep subtotal exactly as stored (DocTotal - VATSum - RoundingDiffAmount).
    subtotal = creditmemo.doc_total_without_vat or Decimal("0.00")
    vat_amount = creditmemo.vat_sum or Decimal("0.00")
    grand_total = creditmemo.doc_total or Decimal("0.00")

    # Discount is shown for reference only; it should NOT change the subtotal display.
    # Also keep it non-negative for display to avoid "--" in templates.
    subtotal_before_discount = creditmemo.subtotal_before_discount or Decimal("0.00")
    discount_amount = Decimal("0.00")
    if creditmemo.discount_percent and creditmemo.discount_percent > 0:
        discount_amount = (subtotal_before_discount - subtotal).copy_abs().quantize(Decimal("0.01"))
    
    # Cancel status label
    cancel_status_label = {
        'csNo': 'Not Cancelled',
        'csYes': 'Cancelled',
        'csCancellation': 'Cancellation Credit Memo'
    }.get(creditmemo.cancel_status, creditmemo.cancel_status or '—')
    
    # Check for related cancellation credit memo if this is cancelled
    related_cancellation = None
    if creditmemo.cancel_status == 'csYes':
        # Try to find the cancellation credit memo (csCancellation) with same customer and similar date
        related_cancellation = SAPARCreditMemo.objects.filter(
            customer_code=creditmemo.customer_code,
            cancel_status='csCancellation',
            posting_date__gte=creditmemo.posting_date if creditmemo.posting_date else None
        ).first()
    
    ctx = {
        'creditmemo': creditmemo,
        'items': items,
        'subtotal': subtotal,
        'subtotal_before_discount': subtotal_before_discount,
        'discount_amount': discount_amount,
        'vat_amount': vat_amount,
        'grand_total': grand_total,
        'total_gross_profit': creditmemo.total_gross_profit or Decimal("0.00"),
        'cancel_status_label': cancel_status_label,
        'related_cancellation': related_cancellation,
        'rounding_diff_amount': creditmemo.rounding_diff_amount or Decimal("0.00"),
    }
    acc_row = AccountsRecordingEntry.objects.filter(
        document_kind=AccountsRecordingEntry.DocumentKind.CREDIT_MEMO,
        document_number=creditmemo.credit_memo_number,
    ).first()
    ctx['accounts_internal_remark'] = (acc_row.accounts_internal_remark or '') if acc_row else ''
    ctx.update(_ar_detail_list_back_context(
        request,
        default_list_url_name='arcreditmemo_list',
        list_back_label='Back to AR Credit Memos',
    ))
    return render(request, 'salesorders/arcreditmemo_detail.html', ctx)


@login_required
def export_sap_ar_invoice_pdf(request, invoice_number):
    """Download SAP AR Invoice as PDF (Junaid theme; same access rules as detail)."""
    invoice = get_object_or_404(SAPARInvoice, invoice_number=invoice_number)
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPARInvoice.objects.filter(
            Q(pk=invoice.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404('AR Invoice not found')

    pdf_bytes = generate_sap_ar_invoice_pdf_bytes(invoice)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    date_str = invoice.posting_date.strftime('%Y%m%d') if invoice.posting_date else 'NA'
    filename = f'SAP_AR_Invoice_{invoice.invoice_number}_{date_str}.pdf'
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def export_sap_ar_creditmemo_pdf(request, credit_memo_number):
    """Download SAP AR Credit Memo as PDF (Junaid theme; same access rules as detail)."""
    creditmemo = get_object_or_404(SAPARCreditMemo, credit_memo_number=credit_memo_number)
    if not (request.user.is_superuser or request.user.is_staff):
        allowed = SAPARCreditMemo.objects.filter(
            Q(pk=creditmemo.pk) & salesman_scope_q_salesorder(request.user)
        ).exists()
        if not allowed:
            raise Http404('AR Credit Memo not found')

    pdf_bytes = generate_sap_ar_creditmemo_pdf_bytes(creditmemo)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    date_str = creditmemo.posting_date.strftime('%Y%m%d') if creditmemo.posting_date else 'NA'
    filename = f'SAP_AR_CreditMemo_{creditmemo.credit_memo_number}_{date_str}.pdf'
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def sales_analysis_dashboard(request):
    """
    Sales Analysis Dashboard with Today/Month/Year metrics and Top 5 Customers.
    Supports AJAX requests for real-time updates.
    """
    from django.db.models import Count
    
    today = date.today()
    current_year = today.year
    current_month = today.month
    
    # Get base querysets
    invoice_qs = SAPARInvoice.objects.all()
    creditmemo_qs = SAPARCreditMemo.objects.all()
    
    # Apply salesman scope if user is not admin/staff
    is_admin = request.user.is_superuser or request.user.is_staff or (hasattr(request.user, 'role') and request.user.role.role == 'Admin')
    if not is_admin:
        invoice_qs = invoice_qs.filter(salesman_scope_q_salesorder(request.user))
        creditmemo_qs = creditmemo_qs.filter(salesman_scope_q_salesorder(request.user))
    
    # Get filters from request
    store_filter = request.GET.get('store', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    month_filter = request.GET.getlist('month')  # List of month numbers (1-12)
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    period = request.GET.get('period', '').strip()  # 'today', 'month', 'year', 'all'
    year_filter = request.GET.get('year', '2026').strip()  # Year filter: '2024', '2025', '2026', or 'Total'
    category_filter = request.GET.get('category', 'All').strip()  # Business category: 'Project', 'Trading', 'Export', 'Retail', 'Others', 'All'
    
    # Helper function to apply filters
    def apply_filters(qs):
        if store_filter:
            qs = qs.filter(store=store_filter)
        
        # Category filter (applies before salesman filter)
        if category_filter and category_filter != 'All':
            category_salesmen = get_salesmen_by_category(category_filter, qs)
            if category_salesmen:
                qs = qs.filter(salesman_name__in=category_salesmen)
            else:
                # No salesmen in this category, return empty queryset
                qs = qs.none()
        
        if salesmen_filter:
            clean_salesmen = [s for s in salesmen_filter if s.strip()]
            if clean_salesmen:
                qs = qs.filter(salesman_name__in=clean_salesmen)
        
        # Month filter
        if month_filter:
            try:
                month_nums = [int(m) for m in month_filter if m.strip()]
                if month_nums:
                    qs = qs.filter(posting_date__month__in=month_nums)
            except (ValueError, TypeError):
                pass
        
        # Date range filter
        def parse_date(s):
            if not s:
                return None
            try:
                if len(s) == 7:  # YYYY-MM
                    return datetime.strptime(s + '-01', '%Y-%m-%d').date()
                return datetime.strptime(s, '%Y-%m-%d').date()
            except ValueError:
                return None
        
        start_date = parse_date(start)
        end_date = parse_date(end)
        
        # Period filter first (if specified, it overrides year filter)
        if period == 'today':
            qs = qs.filter(posting_date=today)
        elif period == 'month':
            qs = qs.filter(posting_date__year=current_year, posting_date__month=current_month)
        elif period == 'year':
            qs = qs.filter(posting_date__year=current_year)
        elif period == 'all' or not period:
            # If period is 'all' or not specified, apply year filter if set
            if year_filter and year_filter != 'Total':
                try:
                    year_num = int(year_filter)
                    qs = qs.filter(posting_date__year=year_num)
                except (ValueError, TypeError):
                    pass
            # Also apply date range if specified
            if start_date:
                qs = qs.filter(posting_date__gte=start_date)
            if end_date:
                qs = qs.filter(posting_date__lte=end_date)
        else:
            # Use date range if period not recognized (year filter already applied above)
            if start_date:
                qs = qs.filter(posting_date__gte=start_date)
            if end_date:
                qs = qs.filter(posting_date__lte=end_date)
        
        return qs
    
    # Apply filters to both querysets
    invoice_qs_filtered = apply_filters(invoice_qs)
    creditmemo_qs_filtered = apply_filters(creditmemo_qs)
    
    # Helper function to parse date
    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:  # YYYY-MM
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None
    
    start_date = parse_date(start)
    end_date = parse_date(end)
    
    # Helper function to apply common filters (store, salesman, month, date range, category) to a queryset
    def apply_common_filters(qs):
        if store_filter:
            qs = qs.filter(store=store_filter)
        
        # Category filter (applies before salesman filter)
        if category_filter and category_filter != 'All':
            category_salesmen = get_salesmen_by_category(category_filter, qs)
            if category_salesmen:
                qs = qs.filter(salesman_name__in=category_salesmen)
            else:
                # No salesmen in this category, return empty queryset
                qs = qs.none()
        
        if salesmen_filter:
            clean_salesmen = [s for s in salesmen_filter if s.strip()]
            if clean_salesmen:
                qs = qs.filter(salesman_name__in=clean_salesmen)
        if month_filter:
            try:
                month_nums = [int(m) for m in month_filter if m.strip()]
                if month_nums:
                    qs = qs.filter(posting_date__month__in=month_nums)
            except (ValueError, TypeError):
                pass
        # Apply date range filters
        if start_date:
            qs = qs.filter(posting_date__gte=start_date)
        if end_date:
            qs = qs.filter(posting_date__lte=end_date)
        return qs
    
    # Calculate Today metrics (apply all filters: store, salesman, month)
    today_invoices = invoice_qs.filter(posting_date=today)
    today_creditmemos = creditmemo_qs.filter(posting_date=today)
    today_invoices = apply_common_filters(today_invoices)
    today_creditmemos = apply_common_filters(today_creditmemos)
    
    today_sales_agg = today_invoices.aggregate(
        total=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField()))
    )
    today_sales_cm_agg = today_creditmemos.aggregate(
        total=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField()))
    )
    today_sales = today_sales_agg['total'] + today_sales_cm_agg['total']
    
    today_gp_agg = today_invoices.aggregate(
        total=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField()))
    )
    today_gp_cm_agg = today_creditmemos.aggregate(
        total=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField()))
    )
    today_gp = today_gp_agg['total'] + today_gp_cm_agg['total']
    
    # Calculate Current Month metrics (apply all filters: store, salesman, month)
    month_invoices = invoice_qs.filter(posting_date__year=current_year, posting_date__month=current_month)
    month_creditmemos = creditmemo_qs.filter(posting_date__year=current_year, posting_date__month=current_month)
    month_invoices = apply_common_filters(month_invoices)
    month_creditmemos = apply_common_filters(month_creditmemos)
    
    month_sales_agg = month_invoices.aggregate(
        total=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField()))
    )
    month_sales_cm_agg = month_creditmemos.aggregate(
        total=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField()))
    )
    month_sales = month_sales_agg['total'] + month_sales_cm_agg['total']
    
    month_gp_agg = month_invoices.aggregate(
        total=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField()))
    )
    month_gp_cm_agg = month_creditmemos.aggregate(
        total=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField()))
    )
    month_gp = month_gp_agg['total'] + month_gp_cm_agg['total']
    
    # Calculate Current Year metrics (apply all filters: store, salesman, month)
    year_invoices = invoice_qs.filter(posting_date__year=current_year)
    year_creditmemos = creditmemo_qs.filter(posting_date__year=current_year)
    year_invoices = apply_common_filters(year_invoices)
    year_creditmemos = apply_common_filters(year_creditmemos)
    
    year_sales_agg = year_invoices.aggregate(
        total=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField()))
    )
    year_sales_cm_agg = year_creditmemos.aggregate(
        total=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField()))
    )
    year_sales = year_sales_agg['total'] + year_sales_cm_agg['total']
    
    year_gp_agg = year_invoices.aggregate(
        total=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField()))
    )
    year_gp_cm_agg = year_creditmemos.aggregate(
        total=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField()))
    )
    year_gp = year_gp_agg['total'] + year_gp_cm_agg['total']
    
    # Calculate Total Sales and GP (based on all filters applied)
    total_invoices = apply_filters(invoice_qs)
    total_creditmemos = apply_filters(creditmemo_qs)
    
    total_sales_agg = total_invoices.aggregate(
        total=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField()))
    )
    total_sales_cm_agg = total_creditmemos.aggregate(
        total=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField()))
    )
    total_sales = total_sales_agg['total'] + total_sales_cm_agg['total']
    
    total_gp_agg = total_invoices.aggregate(
        total=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField()))
    )
    total_gp_cm_agg = total_creditmemos.aggregate(
        total=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField()))
    )
    total_gp = total_gp_agg['total'] + total_gp_cm_agg['total']
    
    # Top 5 Customers calculation
    # Use the same filters as the main filters (store, salesman, month, date range)
    top_invoices = invoice_qs
    top_creditmemos = creditmemo_qs
    
    # Apply common filters (store, salesman, month, date range)
    top_invoices = apply_common_filters(top_invoices)
    top_creditmemos = apply_common_filters(top_creditmemos)
    
    # Apply period filter if specified (same as main period filter)
    if period == 'today':
        top_invoices = top_invoices.filter(posting_date=today)
        top_creditmemos = top_creditmemos.filter(posting_date=today)
    elif period == 'month':
        top_invoices = top_invoices.filter(posting_date__year=current_year, posting_date__month=current_month)
        top_creditmemos = top_creditmemos.filter(posting_date__year=current_year, posting_date__month=current_month)
    elif period == 'year':
        top_invoices = top_invoices.filter(posting_date__year=current_year)
        top_creditmemos = top_creditmemos.filter(posting_date__year=current_year)
    else:
        # 'all' or no period means use year filter and date range filters
        # Apply year filter if specified (not 'Total')
        if year_filter and year_filter != 'Total':
            try:
                year_num = int(year_filter)
                top_invoices = top_invoices.filter(posting_date__year=year_num)
                top_creditmemos = top_creditmemos.filter(posting_date__year=year_num)
            except (ValueError, TypeError):
                pass
        # Date range filters already applied in apply_common_filters
    
    # Aggregate by customer_code only (not name) to combine customers with same code but different names
    from django.db.models import Max
    invoice_customers = top_invoices.values('customer_code').annotate(
        total_sales=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField())),
        total_gp=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField())),
        document_count=Count('id'),
        latest_posting_date=Max('posting_date')
    ).order_by('-total_sales')
    
    # Aggregate by customer_code only (not name) to combine customers with same code but different names
    creditmemo_customers = top_creditmemos.values('customer_code').annotate(
        total_sales=Coalesce(Sum('doc_total_without_vat'), Value(0, output_field=DecimalField())),
        total_gp=Coalesce(Sum('total_gross_profit'), Value(0, output_field=DecimalField())),
        document_count=Count('id'),
        latest_posting_date=Max('posting_date')
    ).order_by('-total_sales')
    
    # Get latest customer names and salesman names per customer_code (one query for all)
    invoice_customer_codes = [item['customer_code'] for item in invoice_customers if item.get('customer_code')]
    creditmemo_customer_codes = [item['customer_code'] for item in creditmemo_customers if item.get('customer_code')]
    all_customer_codes = list(set(invoice_customer_codes + creditmemo_customer_codes))
    
    customer_name_map = {}
    customer_salesman_map = {}
    if all_customer_codes:
        # Get latest customer names and salesman names from invoices
        latest_invoice_customers = SAPARInvoice.objects.filter(
            customer_code__in=all_customer_codes
        ).exclude(customer_code__isnull=True).exclude(customer_code='').values(
            'customer_code', 'customer_name', 'salesman_name', 'posting_date'
        ).order_by('customer_code', '-posting_date', '-id')
        
        for cust in latest_invoice_customers:
            code = cust['customer_code']
            if code and code not in customer_name_map:
                customer_name_map[code] = cust['customer_name'] or 'Unknown'
                customer_salesman_map[code] = cust.get('salesman_name') or ''
        
        # Get latest customer names and salesman names from credit memos (update if newer)
        latest_creditmemo_customers = SAPARCreditMemo.objects.filter(
            customer_code__in=all_customer_codes
        ).exclude(customer_code__isnull=True).exclude(customer_code='').values(
            'customer_code', 'customer_name', 'salesman_name', 'posting_date'
        ).order_by('customer_code', '-posting_date', '-id')
        
        for cust in latest_creditmemo_customers:
            code = cust['customer_code']
            if code:
                # Update if this is a new customer or if we don't have a name yet
                if code not in customer_name_map:
                    customer_name_map[code] = cust['customer_name'] or 'Unknown'
                    customer_salesman_map[code] = cust.get('salesman_name') or ''
                # Update salesman if this posting_date is newer (check if we have a date)
                elif code in customer_salesman_map:
                    # We'll update salesman based on latest posting_date in the aggregation below
                    pass
    
    # Get latest salesman names per customer_code based on latest posting_date
    # Get salesman from invoices with latest posting_date per customer (one query)
    customer_salesman_final_map = {}
    if all_customer_codes:
        # Get latest salesman from invoices per customer_code
        latest_invoice_salesmen = top_invoices.filter(
            customer_code__in=all_customer_codes
        ).exclude(customer_code__isnull=True).exclude(customer_code='').values(
            'customer_code', 'salesman_name', 'posting_date'
        ).order_by('customer_code', '-posting_date', '-id')
        
        for inv in latest_invoice_salesmen:
            code = inv['customer_code']
            if code and code not in customer_salesman_final_map:
                customer_salesman_final_map[code] = inv.get('salesman_name') or ''
        
        # Get latest salesman from credit memos per customer_code (update if newer)
        latest_creditmemo_salesmen = top_creditmemos.filter(
            customer_code__in=all_customer_codes
        ).exclude(customer_code__isnull=True).exclude(customer_code='').values(
            'customer_code', 'salesman_name', 'posting_date'
        ).order_by('customer_code', '-posting_date', '-id')
        
        for cm in latest_creditmemo_salesmen:
            code = cm['customer_code']
            if code and code not in customer_salesman_final_map:
                customer_salesman_final_map[code] = cm.get('salesman_name') or ''
        
        # Fill in any missing salesman names from the initial map
        for code in all_customer_codes:
            if code not in customer_salesman_final_map:
                customer_salesman_final_map[code] = customer_salesman_map.get(code, '')
    
    # Combine and aggregate customers by customer_code only
    customer_dict = {}
    for item in invoice_customers:
        code = item['customer_code'] or ''
        if not code:
            continue
        name = customer_name_map.get(code, 'Unknown')
        salesman = customer_salesman_final_map.get(code, '')
        latest_date = item.get('latest_posting_date')
        key = code  # Use customer_code only as key
        
        if key not in customer_dict:
            customer_dict[key] = {
                'customer_code': code,
                'customer_name': name,
                'salesman_name': salesman,
                'latest_posting_date': latest_date,
                'total_sales': Decimal('0'),
                'total_gp': Decimal('0'),
                'document_count': 0
            }
        else:
            # Update name and salesman if this posting_date is newer
            if latest_date and customer_dict[key].get('latest_posting_date'):
                if latest_date > customer_dict[key]['latest_posting_date']:
                    customer_dict[key]['customer_name'] = name
                    customer_dict[key]['salesman_name'] = salesman
                    customer_dict[key]['latest_posting_date'] = latest_date
            elif latest_date:
                customer_dict[key]['customer_name'] = name
                customer_dict[key]['salesman_name'] = salesman
                customer_dict[key]['latest_posting_date'] = latest_date
        
        customer_dict[key]['total_sales'] += item['total_sales'] or Decimal('0')
        customer_dict[key]['total_gp'] += item['total_gp'] or Decimal('0')
        customer_dict[key]['document_count'] += item['document_count']
    
    for item in creditmemo_customers:
        code = item['customer_code'] or ''
        if not code:
            continue
        name = customer_name_map.get(code, 'Unknown')
        salesman = customer_salesman_final_map.get(code, '')
        latest_date = item.get('latest_posting_date')
        key = code  # Use customer_code only as key
        
        if key not in customer_dict:
            customer_dict[key] = {
                'customer_code': code,
                'customer_name': name,
                'salesman_name': salesman,
                'latest_posting_date': latest_date,
                'total_sales': Decimal('0'),
                'total_gp': Decimal('0'),
                'document_count': 0
            }
        else:
            # Update name and salesman if this posting_date is newer
            if latest_date and customer_dict[key].get('latest_posting_date'):
                if latest_date > customer_dict[key]['latest_posting_date']:
                    customer_dict[key]['customer_name'] = name
                    customer_dict[key]['salesman_name'] = salesman
                    customer_dict[key]['latest_posting_date'] = latest_date
            elif latest_date:
                customer_dict[key]['customer_name'] = name
                customer_dict[key]['salesman_name'] = salesman
                customer_dict[key]['latest_posting_date'] = latest_date
        
        customer_dict[key]['total_sales'] += item['total_sales'] or Decimal('0')
        customer_dict[key]['total_gp'] += item['total_gp'] or Decimal('0')
        customer_dict[key]['document_count'] += item['document_count']
    
    # Sort by total_sales descending and take top 5
    top_customers = sorted(customer_dict.values(), key=lambda x: x['total_sales'], reverse=True)[:5]
    
    # Top 5 Items calculation
    # Use the same filters as the main filters (store, salesman, month, date range)
    from so.models import SAPARInvoiceItem, SAPARCreditMemoItem
    
    # Get base querysets for top items (apply common filters first)
    top_items_invoices = invoice_qs
    top_items_creditmemos = creditmemo_qs
    top_items_invoices = apply_common_filters(top_items_invoices)
    top_items_creditmemos = apply_common_filters(top_items_creditmemos)
    
    # Apply period filter if specified (same as main period filter)
    if period == 'today':
        top_items_invoices = top_items_invoices.filter(posting_date=today)
        top_items_creditmemos = top_items_creditmemos.filter(posting_date=today)
    elif period == 'month':
        top_items_invoices = top_items_invoices.filter(posting_date__year=current_year, posting_date__month=current_month)
        top_items_creditmemos = top_items_creditmemos.filter(posting_date__year=current_year, posting_date__month=current_month)
    elif period == 'year':
        top_items_invoices = top_items_invoices.filter(posting_date__year=current_year)
        top_items_creditmemos = top_items_creditmemos.filter(posting_date__year=current_year)
    else:
        # 'all' or no period means use year filter and date range filters
        # Apply year filter if specified (not 'Total')
        if year_filter and year_filter != 'Total':
            try:
                year_num = int(year_filter)
                top_items_invoices = top_items_invoices.filter(posting_date__year=year_num)
                top_items_creditmemos = top_items_creditmemos.filter(posting_date__year=year_num)
            except (ValueError, TypeError):
                pass
        # Date range filters already applied in apply_common_filters
    
    # Aggregate invoice items by item_code only (not description) to combine items with same code but different names
    # Use line_total_after_discount if available and not zero, otherwise fall back to line_total
    from django.db.models import Case, When, F, Q, Max
    invoice_items_agg = SAPARInvoiceItem.objects.filter(
        invoice__in=top_items_invoices
    ).exclude(item_code__isnull=True).exclude(item_code='').values('item_code').annotate(
        total_sales=Sum(
            Case(
                When(
                    Q(line_total_after_discount__isnull=False) & ~Q(line_total_after_discount=0),
                    then=F('line_total_after_discount')
                ),
                default=F('line_total')
            )
        ),
        total_gp=Coalesce(Sum('gross_profit'), Value(0, output_field=DecimalField())),
        total_quantity=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())),
        latest_posting_date=Max('invoice__posting_date')
    )
    
    # Aggregate credit memo items by item_code only (not description) to combine items with same code but different names
    # Use line_total_after_discount if available and not zero, otherwise fall back to line_total
    creditmemo_items_agg = SAPARCreditMemoItem.objects.filter(
        credit_memo__in=top_items_creditmemos
    ).exclude(item_code__isnull=True).exclude(item_code='').values('item_code').annotate(
        total_sales=Sum(
            Case(
                When(
                    Q(line_total_after_discount__isnull=False) & ~Q(line_total_after_discount=0),
                    then=F('line_total_after_discount')
                ),
                default=F('line_total')
            )
        ),
        total_gp=Coalesce(Sum('gross_profit'), Value(0, output_field=DecimalField())),
        total_quantity=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())),
        latest_posting_date=Max('credit_memo__posting_date')
    )
    
    # Get latest item descriptions per item_code (one query for all)
    invoice_item_codes = [item['item_code'] for item in invoice_items_agg if item.get('item_code')]
    creditmemo_item_codes = [item['item_code'] for item in creditmemo_items_agg if item.get('item_code')]
    all_item_codes = list(set(invoice_item_codes + creditmemo_item_codes))
    
    item_desc_map = {}
    if all_item_codes:
        # Get latest descriptions from invoice items
        latest_invoice_items = SAPARInvoiceItem.objects.filter(
            invoice__in=top_items_invoices,
            item_code__in=all_item_codes
        ).exclude(item_code__isnull=True).exclude(item_code='').values(
            'item_code', 'item_description', 'invoice__posting_date'
        ).order_by('item_code', '-invoice__posting_date', '-id')
        
        for item in latest_invoice_items:
            code = item['item_code']
            if code and code not in item_desc_map:
                item_desc_map[code] = item['item_description'] or 'Unknown'
        
        # Get latest descriptions from credit memo items (update if newer)
        latest_creditmemo_items = SAPARCreditMemoItem.objects.filter(
            credit_memo__in=top_items_creditmemos,
            item_code__in=all_item_codes
        ).exclude(item_code__isnull=True).exclude(item_code='').values(
            'item_code', 'item_description', 'credit_memo__posting_date'
        ).order_by('item_code', '-credit_memo__posting_date', '-id')
        
        for item in latest_creditmemo_items:
            code = item['item_code']
            if code and code not in item_desc_map:
                item_desc_map[code] = item['item_description'] or 'Unknown'
    
    # Combine and aggregate items by item_code only
    item_dict = {}
    for item in invoice_items_agg:
        code = item['item_code'] or ''
        if not code:
            continue
        desc = item_desc_map.get(code, 'Unknown')
        latest_date = item.get('latest_posting_date')
        key = code  # Use item_code only as key
        
        if key not in item_dict:
            item_dict[key] = {
                'item_code': code,
                'item_description': desc,
                'latest_posting_date': latest_date,
                'total_sales': Decimal('0'),
                'total_gp': Decimal('0'),
                'total_quantity': Decimal('0')
            }
        else:
            # Update description if this posting_date is newer
            if latest_date and item_dict[key].get('latest_posting_date'):
                if latest_date > item_dict[key]['latest_posting_date']:
                    item_dict[key]['item_description'] = desc
                    item_dict[key]['latest_posting_date'] = latest_date
            elif latest_date:
                item_dict[key]['item_description'] = desc
                item_dict[key]['latest_posting_date'] = latest_date
        
        item_dict[key]['total_sales'] += item['total_sales'] or Decimal('0')
        item_dict[key]['total_gp'] += item['total_gp'] or Decimal('0')
        item_dict[key]['total_quantity'] += item['total_quantity'] or Decimal('0')
    
    for item in creditmemo_items_agg:
        code = item['item_code'] or ''
        if not code:
            continue
        desc = item_desc_map.get(code, 'Unknown')
        latest_date = item.get('latest_posting_date')
        key = code  # Use item_code only as key
        
        if key not in item_dict:
            item_dict[key] = {
                'item_code': code,
                'item_description': desc,
                'latest_posting_date': latest_date,
                'total_sales': Decimal('0'),
                'total_gp': Decimal('0'),
                'total_quantity': Decimal('0')
            }
        else:
            # Update description if this posting_date is newer
            if latest_date and item_dict[key].get('latest_posting_date'):
                if latest_date > item_dict[key]['latest_posting_date']:
                    item_dict[key]['item_description'] = desc
                    item_dict[key]['latest_posting_date'] = latest_date
            elif latest_date:
                item_dict[key]['item_description'] = desc
                item_dict[key]['latest_posting_date'] = latest_date
        
        item_dict[key]['total_sales'] += item['total_sales'] or Decimal('0')
        item_dict[key]['total_gp'] += item['total_gp'] or Decimal('0')
        item_dict[key]['total_quantity'] += item['total_quantity'] or Decimal('0')
    
    # Sort by total_sales descending and take top 5
    top_items = sorted(item_dict.values(), key=lambda x: x['total_sales'], reverse=True)[:5]
    
    # Get distinct salesmen for filter dropdown
    invoice_salesmen = (
        SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )
    creditmemo_salesmen = (
        SAPARCreditMemo.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )
    all_salesmen = sorted(set(list(invoice_salesmen) + list(creditmemo_salesmen)))
    
    # is_admin already defined above
    
    # Prepare context
    context = {
        'today_sales': today_sales,
        'today_gp': today_gp,
        'month_sales': month_sales,
        'month_gp': month_gp,
        'year_sales': year_sales,
        'year_gp': year_gp,
        'total_sales': total_sales,
        'total_gp': total_gp,
        'top_customers': top_customers,
        'top_items': top_items,
        'salesmen': all_salesmen,
        'is_admin': is_admin,
        'filters': {
            'store': store_filter,
            'salesmen_filter': salesmen_filter,
            'month': month_filter,
            'start': start,
            'end': end,
            'period': period,
            'year': year_filter,
            'category': category_filter,
        },
        'current_year': current_year,
        'current_month': current_month,
        'today': today,
    }
    
    # Handle AJAX requests
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        # Serialize top_customers for JSON response
        top_customers_serialized = []
        for customer in top_customers:
            top_customers_serialized.append({
                'customer_code': customer['customer_code'] or '',
                'customer_name': customer['customer_name'] or 'Unknown',
                'total_sales': float(customer['total_sales'] or 0),
                'total_gp': float(customer['total_gp'] or 0),
                'document_count': customer['document_count']
            })
        
        # Serialize top_items for JSON response
        top_items_serialized = []
        for item in top_items:
            top_items_serialized.append({
                'item_code': item['item_code'] or '',
                'item_description': item['item_description'] or 'Unknown',
                'total_sales': float(item['total_sales'] or 0),
                'total_gp': float(item['total_gp'] or 0),
                'total_quantity': float(item['total_quantity'] or 0)
            })
        
        return JsonResponse({
            'metrics': {
                'today_sales': float(today_sales),
                'today_gp': float(today_gp),
                'month_sales': float(month_sales),
                'month_gp': float(month_gp),
                'year_sales': float(year_sales),
                'year_gp': float(year_gp),
                'total_sales': float(total_sales),
                'total_gp': float(total_gp),
            },
            'top_customers': top_customers_serialized,
            'top_items': top_items_serialized,
        })
    
    return render(request, 'salesorders/sales_analysis_dashboard.html', context)


@login_required
def item_analysis(request):
    """
    Item Analysis Matrix View
    Shows items with columns for Total Sales, GP, GP% by year (2024, 2025, 2026) and Average Rate
    """
    from so.models import SAPARInvoiceItem, SAPARCreditMemoItem, Items
    from django.db.models import Avg, Case, When, F, Q
    
    # Get current year
    current_year = datetime.now().year
    
    # Years to analyze (2026 first, then 2025, 2024)
    years = [2026, 2025, 2024]
    
    # Get filters from request
    search_query = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')  # Multi-select
    firm_filter = request.GET.getlist('firm')  # Multi-select
    exclude_firm_filter = request.GET.getlist('exclude_firm')  # Multi-select - exclude these firms
    store_filter = request.GET.get('store', '').strip()
    month_filter = request.GET.getlist('month')  # Multi-select
    start_date = request.GET.get('start', '').strip()
    end_date = request.GET.get('end', '').strip()
    category_filter = request.GET.get('category', 'All').strip()  # Business category filter
    hide_zero_sales = request.GET.get('hide_zero') == '1'  # Exclude items with 0 total sales

    # Get base querysets with salesman scope
    invoice_qs = SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user))
    creditmemo_qs = SAPARCreditMemo.objects.filter(salesman_scope_q_salesorder(request.user))

    # Apply category filter (applies before salesman filter)
    category_salesmen_for_tiles = []  # Salesmen in selected category - for Power BI-style tiles (only when category != All)
    if category_filter and category_filter != 'All':
        category_salesmen = get_salesmen_by_category(category_filter, invoice_qs)
        if category_salesmen:
            category_salesmen_for_tiles = list(category_salesmen)
            invoice_qs = invoice_qs.filter(salesman_name__in=category_salesmen)
            creditmemo_qs = creditmemo_qs.filter(salesman_name__in=category_salesmen)
        else:
            # No salesmen in this category, return empty querysets
            invoice_qs = invoice_qs.none()
            creditmemo_qs = creditmemo_qs.none()
    
    # Apply salesman filter
    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            invoice_qs = invoice_qs.filter(salesman_name__in=clean_salesmen)
            creditmemo_qs = creditmemo_qs.filter(salesman_name__in=clean_salesmen)
    
    # Customer filter (applied on top of the salesman scope)
    from .item_analysis_customer_filter import apply_customer_filter
    invoice_qs, creditmemo_qs = apply_customer_filter(request, invoice_qs, creditmemo_qs)

    # Apply store filter
    if store_filter:
        invoice_qs = invoice_qs.filter(store=store_filter)
        creditmemo_qs = creditmemo_qs.filter(store=store_filter)
    
    # Apply month filter
    if month_filter:
        try:
            month_nums = [int(m) for m in month_filter if m.strip()]
            if month_nums:
                invoice_qs = invoice_qs.filter(posting_date__month__in=month_nums)
                creditmemo_qs = creditmemo_qs.filter(posting_date__month__in=month_nums)
        except (ValueError, TypeError):
            pass
    
    # Apply date range filter
    def parse_date(s):
        if not s:
            return None
        try:
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None
    
    start_date_parsed = parse_date(start_date)
    end_date_parsed = parse_date(end_date)
    
    if start_date_parsed:
        invoice_qs = invoice_qs.filter(posting_date__gte=start_date_parsed)
        creditmemo_qs = creditmemo_qs.filter(posting_date__gte=start_date_parsed)
    
    if end_date_parsed:
        invoice_qs = invoice_qs.filter(posting_date__lte=end_date_parsed)
        creditmemo_qs = creditmemo_qs.filter(posting_date__lte=end_date_parsed)
    
    # Check if user is admin
    is_admin = request.user.is_superuser or request.user.is_staff or (hasattr(request.user, 'role') and request.user.role.role == 'Admin')
    
    # Get distinct salesmen for filter dropdown
    invoice_salesmen = (
        SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )
    creditmemo_salesmen = (
        SAPARCreditMemo.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )
    all_salesmen = sorted(set(list(invoice_salesmen) + list(creditmemo_salesmen)))
    
    # Get distinct firms for filter dropdown (from Items model using item_firm)
    all_firms = Items.objects.exclude(item_firm__isnull=True).exclude(item_firm='').values_list('item_firm', flat=True).distinct().order_by('item_firm')
    
    # Build item analysis data
    item_data = {}
    
    # Process each year
    for year in years:
        # Filter invoices and credit memos for this year
        year_invoices = invoice_qs.filter(posting_date__year=year)
        year_creditmemos = creditmemo_qs.filter(posting_date__year=year)
        
        # Get invoice items for this year - EXCLUDE items without item_code
        # Group by item_code only (not description) to combine items with same code but different names
        # Use line_total_after_discount if available and not zero, otherwise fall back to line_total
        from django.db.models import Max
        invoice_items = SAPARInvoiceItem.objects.filter(
            invoice__in=year_invoices
        ).exclude(item_code__isnull=True).exclude(item_code='').values('item_code', 'upc_code').annotate(
            total_sales=Sum(
                Case(
                    When(
                        Q(line_total_after_discount__isnull=False) & ~Q(line_total_after_discount=0),
                        then=F('line_total_after_discount')
                    ),
                    default=F('line_total')
                )
            ),
            total_gp=Coalesce(Sum('gross_profit'), Value(0, output_field=DecimalField())),
            total_quantity=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())),
            avg_rate=Coalesce(Avg('price'), Value(0, output_field=DecimalField())),
            # Get latest description based on latest posting_date
            latest_description=Max('item_description'),
            latest_posting_date=Max('invoice__posting_date')
        )
        
        # Get credit memo items for this year - EXCLUDE items without item_code
        # Group by item_code only (not description) to combine items with same code but different names
        # Use line_total_after_discount if available and not zero, otherwise fall back to line_total
        creditmemo_items = SAPARCreditMemoItem.objects.filter(
            credit_memo__in=year_creditmemos
        ).exclude(item_code__isnull=True).exclude(item_code='').values('item_code', 'upc_code').annotate(
            total_sales=Sum(
                Case(
                    When(
                        Q(line_total_after_discount__isnull=False) & ~Q(line_total_after_discount=0),
                        then=F('line_total_after_discount')
                    ),
                    default=F('line_total')
                )
            ),
            total_gp=Coalesce(Sum('gross_profit'), Value(0, output_field=DecimalField())),
            total_quantity=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())),
            avg_rate=Coalesce(Avg('price'), Value(0, output_field=DecimalField())),
            # Get latest description based on latest posting_date
            latest_description=Max('item_description'),
            latest_posting_date=Max('credit_memo__posting_date')
        )
        
        # Apply firm filter if provided (filter by item_code matching firm items)
        if firm_filter:
            clean_firms = [f for f in firm_filter if f.strip()]
            if clean_firms:
                firm_item_codes = Items.objects.filter(item_firm__in=clean_firms).values_list('item_code', flat=True)
                if firm_item_codes:
                    invoice_items = invoice_items.filter(item_code__in=firm_item_codes)
                    creditmemo_items = creditmemo_items.filter(item_code__in=firm_item_codes)

        # Apply exclude firm filter if provided (exclude items belonging to these firms)
        if exclude_firm_filter:
            clean_exclude_firms = [f for f in exclude_firm_filter if f.strip()]
            if clean_exclude_firms:
                exclude_firm_item_codes = list(
                    Items.objects.filter(item_firm__in=clean_exclude_firms).values_list('item_code', flat=True)
                )
                if exclude_firm_item_codes:
                    invoice_items = invoice_items.exclude(item_code__in=exclude_firm_item_codes)
                    creditmemo_items = creditmemo_items.exclude(item_code__in=exclude_firm_item_codes)

        # Apply search filter if provided (search by item_code, item_description, or upc_code)
        if search_query:
            invoice_items = invoice_items.filter(
                Q(item_code__icontains=search_query) | 
                Q(item_description__icontains=search_query) |
                Q(upc_code__icontains=search_query)
            )
            creditmemo_items = creditmemo_items.filter(
                Q(item_code__icontains=search_query) | 
                Q(item_description__icontains=search_query) |
                Q(upc_code__icontains=search_query)
            )
        
        # Convert querysets to lists to avoid multiple evaluations
        invoice_items_list = list(invoice_items)
        creditmemo_items_list = list(creditmemo_items)
        
        # Get latest descriptions per item_code for invoices (one query for all)
        invoice_item_codes = [item['item_code'] for item in invoice_items_list if item.get('item_code')]
        invoice_desc_map = {}
        if invoice_item_codes:
            latest_invoice_descs = SAPARInvoiceItem.objects.filter(
                invoice__in=year_invoices,
                item_code__in=invoice_item_codes
            ).exclude(item_code__isnull=True).exclude(item_code='').values(
                'item_code', 'item_description', 'invoice__posting_date'
            ).order_by('item_code', '-invoice__posting_date', '-id')
            
            # Group by item_code and take the first (latest) description
            for desc_item in latest_invoice_descs:
                code = desc_item['item_code']
                if code and code not in invoice_desc_map:
                    invoice_desc_map[code] = desc_item['item_description'] or 'Unknown'
        
        # Combine invoice and credit memo items
        # Group by item_code only (not description) to combine items with same code but different names
        for item in invoice_items_list:
            code = item['item_code'] or ''
            upc = item.get('upc_code') or ''
            latest_date = item.get('latest_posting_date')
            desc = invoice_desc_map.get(code, 'Unknown')
            # Skip if no item code
            if not code:
                continue
            
            # Use item_code as key (not description) to combine items with same code
            key = code
            
            if key not in item_data:
                item_data[key] = {
                    'item_code': code,
                    'item_description': desc,
                    'upc_code': upc,
                    'latest_posting_date': latest_date,
                    'years': {}
                }
            else:
                # Update description if this posting_date is newer
                if latest_date and item_data[key].get('latest_posting_date'):
                    if latest_date > item_data[key]['latest_posting_date']:
                        item_data[key]['item_description'] = desc
                        item_data[key]['latest_posting_date'] = latest_date
                elif latest_date:
                    # If we don't have a date yet, use this one
                    item_data[key]['item_description'] = desc
                    item_data[key]['latest_posting_date'] = latest_date
            # Update UPC code if we have one and it's not already set
            if upc and not item_data[key].get('upc_code'):
                item_data[key]['upc_code'] = upc
            
            if year not in item_data[key]['years']:
                item_data[key]['years'][year] = {
                    'total_sales': Decimal('0'),
                    'total_gp': Decimal('0'),
                    'total_quantity': Decimal('0'),
                    'avg_rate': Decimal('0'),
                    'rate_count': 0,
                    'rate_sum': Decimal('0')
                }
            
            item_data[key]['years'][year]['total_sales'] += item['total_sales'] or Decimal('0')
            item_data[key]['years'][year]['total_gp'] += item['total_gp'] or Decimal('0')
            item_data[key]['years'][year]['total_quantity'] += item['total_quantity'] or Decimal('0')
            if item['avg_rate']:
                item_data[key]['years'][year]['rate_sum'] += (item['avg_rate'] or Decimal('0')) * (item['total_quantity'] or Decimal('1'))
                item_data[key]['years'][year]['rate_count'] += 1
        
        # Get latest descriptions per item_code for credit memos (one query for all)
        creditmemo_item_codes = [item['item_code'] for item in creditmemo_items_list if item.get('item_code')]
        creditmemo_desc_map = {}
        if creditmemo_item_codes:
            latest_creditmemo_descs = SAPARCreditMemoItem.objects.filter(
                credit_memo__in=year_creditmemos,
                item_code__in=creditmemo_item_codes
            ).exclude(item_code__isnull=True).exclude(item_code='').values(
                'item_code', 'item_description', 'credit_memo__posting_date'
            ).order_by('item_code', '-credit_memo__posting_date', '-id')
            
            # Group by item_code and take the first (latest) description
            for desc_item in latest_creditmemo_descs:
                code = desc_item['item_code']
                if code and code not in creditmemo_desc_map:
                    creditmemo_desc_map[code] = desc_item['item_description'] or 'Unknown'
        
        for item in creditmemo_items_list:
            code = item['item_code'] or ''
            upc = item.get('upc_code') or ''
            latest_date = item.get('latest_posting_date')
            desc = creditmemo_desc_map.get(code, 'Unknown')
            # Skip if no item code
            if not code:
                continue
            
            # Use item_code as key (not description) to combine items with same code
            key = code
            
            if key not in item_data:
                item_data[key] = {
                    'item_code': code,
                    'item_description': desc,
                    'upc_code': upc,
                    'latest_posting_date': latest_date,
                    'years': {}
                }
            else:
                # Update description if this posting_date is newer
                if latest_date and item_data[key].get('latest_posting_date'):
                    if latest_date > item_data[key]['latest_posting_date']:
                        item_data[key]['item_description'] = desc
                        item_data[key]['latest_posting_date'] = latest_date
                elif latest_date:
                    # If we don't have a date yet, use this one
                    item_data[key]['item_description'] = desc
                    item_data[key]['latest_posting_date'] = latest_date
            # Update UPC code if we have one and it's not already set
            if upc and not item_data[key].get('upc_code'):
                item_data[key]['upc_code'] = upc
            
            if year not in item_data[key]['years']:
                item_data[key]['years'][year] = {
                    'total_sales': Decimal('0'),
                    'total_gp': Decimal('0'),
                    'total_quantity': Decimal('0'),
                    'avg_rate': Decimal('0'),
                    'rate_count': 0,
                    'rate_sum': Decimal('0')
                }
            
            item_data[key]['years'][year]['total_sales'] += item['total_sales'] or Decimal('0')
            item_data[key]['years'][year]['total_gp'] += item['total_gp'] or Decimal('0')
            item_data[key]['years'][year]['total_quantity'] += item['total_quantity'] or Decimal('0')
            if item['avg_rate']:
                item_data[key]['years'][year]['rate_sum'] += (item['avg_rate'] or Decimal('0')) * (item['total_quantity'] or Decimal('1'))
                item_data[key]['years'][year]['rate_count'] += 1
    
    # Calculate GP% and average rate for each year
    items_list = []
    for key, data in item_data.items():
        item_row = {
            'item_code': data['item_code'],
            'item_description': data['item_description'],
            'upc_code': data.get('upc_code', ''),
            'years_data': {}
        }
        
        for year in years:
            if year in data['years']:
                year_data = data['years'][year]
                total_sales = year_data['total_sales']
                total_gp = year_data['total_gp']
                total_quantity = year_data['total_quantity']
                
                # Calculate GP%
                gp_percent = Decimal('0')
                if total_sales and total_sales != 0:
                    gp_percent = (total_gp / total_sales) * 100
                
                # Calculate average rate (weighted by quantity)
                avg_rate = Decimal('0')
                if total_quantity and total_quantity != 0:
                    avg_rate = total_sales / total_quantity
                
                item_row['years_data'][year] = {
                    'total_sales': total_sales,
                    'total_gp': total_gp,
                    'gp_percent': gp_percent,
                    'avg_rate': avg_rate,
                    'total_quantity': total_quantity
                }
            else:
                item_row['years_data'][year] = {
                    'total_sales': Decimal('0'),
                    'total_gp': Decimal('0'),
                    'gp_percent': Decimal('0'),
                    'avg_rate': Decimal('0'),
                    'total_quantity': Decimal('0')
                }
        
        items_list.append(item_row)
    
    # Filter out items without item_code (double check)
    items_list = [item for item in items_list if item['item_code'] and item['item_code'].strip()]

    # Optional: hide items whose total sales (all years shown) is 0
    if hide_zero_sales:
        items_list = [
            item for item in items_list
            if sum(y['total_sales'] for y in item['years_data'].values()) != 0
        ]

    # Sort by total sales across all years (descending)
    items_list.sort(key=lambda x: sum(y['total_sales'] for y in x['years_data'].values()), reverse=True)

    # Calculate totals for each year BEFORE pagination (from all items)
    year_totals = {}
    for year in years:
        year_totals[year] = {
            'total_sales': Decimal('0'),
            'total_gp': Decimal('0'),
            'total_quantity': Decimal('0'),
            'total_avg_rate': Decimal('0'),
            'total_gp_percent': Decimal('0')
        }

        # Sum up all items for this year
        for item in items_list:
            if year in item['years_data']:
                year_data = item['years_data'][year]
                year_totals[year]['total_sales'] += year_data['total_sales']
                year_totals[year]['total_gp'] += year_data['total_gp']
                year_totals[year]['total_quantity'] += year_data['total_quantity']

        # Calculate average rate (total sales / total quantity)
        if year_totals[year]['total_quantity'] and year_totals[year]['total_quantity'] != 0:
            year_totals[year]['total_avg_rate'] = year_totals[year]['total_sales'] / year_totals[year]['total_quantity']

        # Calculate GP% (total GP / total sales * 100)
        if year_totals[year]['total_sales'] and year_totals[year]['total_sales'] != 0:
            year_totals[year]['total_gp_percent'] = (year_totals[year]['total_gp'] / year_totals[year]['total_sales']) * 100

    # Create totals list in year order
    totals_list = []
    for year in years:
        totals_list.append(year_totals[year])

    # Restructure data for easier template access - convert years_data to list of tuples
    for item in items_list:
        # Create a list with year data in order
        item['year_list'] = []
        for year in years:
            if year in item['years_data']:
                item['year_list'].append(item['years_data'][year])
            else:
                item['year_list'].append({
                    'total_sales': Decimal('0'),
                    'total_gp': Decimal('0'),
                    'gp_percent': Decimal('0'),
                    'avg_rate': Decimal('0'),
                    'total_quantity': Decimal('0')
                })

    # Live stock & item master price from Items (Admin only; same pattern as salesorder_detail)
    # stock_total/item_price_total are grand totals across ALL filtered items
    # (before pagination, same as year_totals above) -- shown in the totals
    # row's Tot. Stock / Item price cells instead of a plain "—".
    stock_total = Decimal('0')
    item_price_total = Decimal('0')
    if is_admin and items_list:
        master_codes = [item['item_code'] for item in items_list if item.get('item_code')]
        master_lookup = {}
        if master_codes:
            for row in Items.objects.filter(item_code__in=master_codes).only(
                'item_code', 'total_available_stock', 'item_price'
            ):
                master_lookup[row.item_code] = {
                    'total_available_stock': row.total_available_stock or Decimal('0'),
                    'item_price': Decimal(str(row.item_price or 0)),
                }
        for item in items_list:
            code = item.get('item_code') or ''
            m = master_lookup.get(code)
            if m:
                item['total_available_stock'] = m['total_available_stock']
                item['item_price'] = m['item_price']
            else:
                item['total_available_stock'] = Decimal('0')
                item['item_price'] = None
            stock_total += item['total_available_stock']
            if item['item_price'] is not None:
                item_price_total += item['item_price']

    # Paginate items - show 1000 items per page
    page_size = 1000
    paginator = Paginator(items_list, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Total count for display
    total_count = len(items_list)
    
    # Check if this is an AJAX request
    is_ajax = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest' or
        request.GET.get('ajax') == '1'
    )
    
    if is_ajax:
        # Return JSON response for AJAX requests
        try:
            from django.template.loader import render_to_string
            # Render table rows (including totals row)
            table_html = render_to_string('salesorders/_item_analysis_table.html', {
                'items': page_obj,
                'years': years,
                'is_admin': is_admin,
                'totals_list': totals_list,
                'stock_total': stock_total,
                'item_price_total': item_price_total,
            }, request=request)

            # Render pagination HTML if needed
            pagination_html = ''
            if paginator.num_pages > 1:
                try:
                    pagination_html = render_to_string('salesorders/_pagination.html', {
                        'page_obj': page_obj,
                    }, request=request)
                except Exception as e:
                    logger.warning(f"Could not render pagination: {e}")
            
            # Render filter display HTML
            filter_display_html = ''
            from .item_analysis_customer_filter import customer_labels, selected_customer_codes
            selected_customers = selected_customer_codes(request)
            if salesmen_filter or firm_filter or exclude_firm_filter or selected_customers:
                filter_display_html = render_to_string('salesorders/_item_analysis_filter_display.html', {
                    'filters': {
                        'salesman': salesmen_filter,
                        'firm': firm_filter,
                        'exclude_firm': exclude_firm_filter,
                    },
                    'customer_labels': customer_labels(selected_customers, salesman_scope_q_salesorder(request.user)),
                }, request=request)
            
            return JsonResponse({
                'success': True,
                'table_html': table_html,
                'pagination_html': pagination_html,
                'filter_display_html': filter_display_html,
                'total_count': total_count,
                'page_number': page_obj.number,
                'num_pages': paginator.num_pages,
                'has_previous': page_obj.has_previous(),
                'has_next': page_obj.has_next(),
                'items_count': len(page_obj),
            })
        except Exception as e:
            logger.error(f"Error rendering AJAX response: {e}")
            return JsonResponse({
                'success': False,
                'error': str(e)
            }, status=500)
    
    from .item_analysis_customer_filter import customer_choices, customer_labels, selected_customer_codes
    selected_customers = selected_customer_codes(request)
    customer_scope_q = salesman_scope_q_salesorder(request.user)

    context = {
        'customers': customer_choices(customer_scope_q),
        'customer_labels': customer_labels(selected_customers, customer_scope_q),
        'items': page_obj,  # Pass paginated items
        'page_obj': page_obj,  # Also pass as page_obj for pagination template
        'total_count': total_count,  # Total count for display
        'years': years,
        'is_admin': is_admin,
        'current_year': current_year,
        'salesmen': all_salesmen,
        'firms': all_firms,
        'totals_list': totals_list,
        'stock_total': stock_total,
        'item_price_total': item_price_total,
        'category_salesmen': category_salesmen_for_tiles,  # For Power BI-style salesman tiles when category selected
        'filters': {
            'q': search_query,
            'salesman': salesmen_filter,
            'customer': selected_customers,
            'firm': firm_filter,
            'exclude_firm': exclude_firm_filter,
            'store': store_filter,
            'month': month_filter,
            'start': start_date,
            'end': end_date,
            'category': category_filter,
            'hide_zero': hide_zero_sales,
        },
    }

    return render(request, 'salesorders/item_analysis.html', context)


@login_required
def quotation_conversion_analysis(request):
    """
    Item Conversion Analysis: Qty Quoted vs Qty Sold
    - Qty Quoted: from SAP Quotations (SAPQuotationItem)
    - Qty Sold: from SAP Sales Orders (SAPSalesorderItem)
    - Conversion Rate: (Qty Sold / Qty Quoted) * 100
    """
    from django.db.models import Sum

    # Get filters from request
    search_query = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    firm_filter = request.GET.getlist('firm')
    start_date = request.GET.get('start', '').strip()
    end_date = request.GET.get('end', '').strip()

    def parse_date(s):
        if not s:
            return None
        try:
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    # Base querysets with salesman scope
    quotation_qs = SAPQuotation.objects.filter(salesman_scope_q(request.user))
    salesorder_qs = SAPSalesorder.objects.filter(salesman_scope_q_salesorder(request.user))

    # Apply date range filter
    start_date_parsed = parse_date(start_date)
    end_date_parsed = parse_date(end_date)
    if start_date_parsed:
        quotation_qs = quotation_qs.filter(posting_date__gte=start_date_parsed)
        salesorder_qs = salesorder_qs.filter(posting_date__gte=start_date_parsed)
    if end_date_parsed:
        quotation_qs = quotation_qs.filter(posting_date__lte=end_date_parsed)
        salesorder_qs = salesorder_qs.filter(posting_date__lte=end_date_parsed)

    # Apply salesman filter
    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            quotation_qs = quotation_qs.filter(salesman_name__in=clean_salesmen)
            salesorder_qs = salesorder_qs.filter(salesman_name__in=clean_salesmen)

    # Aggregate qty quoted by item_no
    quoted_agg = list(
        SAPQuotationItem.objects.filter(quotation__in=quotation_qs)
        .exclude(item_no__isnull=True).exclude(item_no='')
        .values('item_no')
        .annotate(qty_quoted=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())))
    )
    quoted_by_item = {r['item_no']: {'qty': r['qty_quoted'], 'description': None} for r in quoted_agg}

    # Get one description per item_no from quotation items (latest by posting_date)
    for qi in SAPQuotationItem.objects.filter(
        quotation__in=quotation_qs, item_no__in=list(quoted_by_item.keys())
    ).exclude(item_no__isnull=True).exclude(item_no='').order_by('item_no', '-quotation__posting_date'):
        if qi.item_no and quoted_by_item.get(qi.item_no) and quoted_by_item[qi.item_no]['description'] is None:
            quoted_by_item[qi.item_no]['description'] = qi.description or '—'

    for k in quoted_by_item:
        if quoted_by_item[k]['description'] is None:
            quoted_by_item[k]['description'] = '—'

    # Aggregate qty sold by item_no
    sold_agg = list(
        SAPSalesorderItem.objects.filter(salesorder__in=salesorder_qs)
        .exclude(item_no__isnull=True).exclude(item_no='')
        .values('item_no')
        .annotate(qty_sold=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())))
    )
    sold_by_item = {r['item_no']: {'qty': r['qty_sold'], 'description': None} for r in sold_agg}

    for si in SAPSalesorderItem.objects.filter(
        salesorder__in=salesorder_qs, item_no__in=list(sold_by_item.keys())
    ).exclude(item_no__isnull=True).exclude(item_no='').order_by('item_no', '-salesorder__posting_date'):
        if si.item_no and sold_by_item.get(si.item_no) and sold_by_item[si.item_no]['description'] is None:
            sold_by_item[si.item_no]['description'] = si.description or '—'

    for k in sold_by_item:
        if sold_by_item[k]['description'] is None:
            sold_by_item[k]['description'] = '—'

    # Build combined item data (items that appear in either quoted or sold)
    all_item_nos = set(quoted_by_item.keys()) | set(sold_by_item.keys())
    item_data = []
    for item_no in all_item_nos:
        qty_quoted = quoted_by_item.get(item_no, {}).get('qty', Decimal('0')) or Decimal('0')
        qty_sold = sold_by_item.get(item_no, {}).get('qty', Decimal('0')) or Decimal('0')
        desc = (quoted_by_item.get(item_no, {}).get('description') or
                sold_by_item.get(item_no, {}).get('description') or '—')
        conversion_rate = None
        if qty_quoted and qty_quoted > 0:
            try:
                conversion_rate = float(qty_sold) / float(qty_quoted) * 100
            except (ZeroDivisionError, TypeError, InvalidOperation):
                pass
        item_data.append({
            'item_no': item_no or '—',
            'description': desc,
            'qty_quoted': qty_quoted,
            'qty_sold': qty_sold,
            'conversion_rate': conversion_rate,
        })

    # Apply firm filter (via Items model)
    if firm_filter:
        clean_firms = [f for f in firm_filter if f.strip()]
        if clean_firms:
            firm_item_codes = set(
                Items.objects.filter(item_firm__in=clean_firms).values_list('item_code', flat=True)
            )
            item_data = [i for i in item_data if (i['item_no'] or '') in firm_item_codes]

    # Apply search filter
    if search_query:
        q = search_query.lower()
        item_data = [
            i for i in item_data
            if q in (i['item_no'] or '').lower() or q in (i['description'] or '').lower()
        ]

    # Sort by qty_quoted descending (most quoted first)
    item_data.sort(key=lambda x: (x['qty_quoted'] or 0), reverse=True)

    # Totals
    total_quoted = sum(i['qty_quoted'] or Decimal('0') for i in item_data)
    total_sold = sum(i['qty_sold'] or Decimal('0') for i in item_data)
    overall_conversion = None
    if total_quoted and total_quoted > 0:
        try:
            overall_conversion = float(total_sold) / float(total_quoted) * 100
        except (ZeroDivisionError, TypeError, InvalidOperation):
            pass

    # Get distinct salesmen for filter dropdown (from both quotations and sales orders)
    quotation_salesmen = list(
        SAPQuotation.objects.filter(salesman_scope_q(request.user))
        .exclude(salesman_name__isnull=True).exclude(salesman_name='')
        .values_list('salesman_name', flat=True).distinct().order_by('salesman_name')
    )
    so_salesmen = list(
        SAPSalesorder.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True).exclude(salesman_name='')
        .values_list('salesman_name', flat=True).distinct().order_by('salesman_name')
    )
    all_salesmen = sorted(set(quotation_salesmen + so_salesmen))

    all_firms = list(
        Items.objects.exclude(item_firm__isnull=True).exclude(item_firm='')
        .values_list('item_firm', flat=True).distinct().order_by('item_firm')
    )

    # Paginate
    page_size = 500
    paginator = Paginator(item_data, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    total_count = len(item_data)

    context = {
        'items': page_obj,
        'page_obj': page_obj,
        'total_count': total_count,
        'total_quoted': total_quoted,
        'total_sold': total_sold,
        'overall_conversion': overall_conversion,
        'salesmen': all_salesmen,
        'firms': all_firms,
        'filters': {
            'q': search_query,
            'salesman': salesmen_filter,
            'firm': firm_filter,
            'start': start_date,
            'end': end_date,
        },
    }
    return render(request, 'salesorders/quotation_conversion_analysis.html', context)


@login_required
def export_item_analysis_pdf(request):
    """
    Export Item Analysis to PDF with all current filters applied
    Reuses the same logic as item_analysis view
    """
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT
    from django.http import HttpResponse
    from so.models import SAPARInvoiceItem, SAPARCreditMemoItem, Items
    from django.db.models import Avg, Case, When, F, Q, Max
    
    # Get current year
    current_year = datetime.now().year
    years = [2026, 2025, 2024]
    
    # Get filters (same as item_analysis)
    search_query = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    firm_filter = request.GET.getlist('firm')
    exclude_firm_filter = request.GET.getlist('exclude_firm')
    store_filter = request.GET.get('store', '').strip()
    month_filter = request.GET.getlist('month')
    start_date = request.GET.get('start', '').strip()
    end_date = request.GET.get('end', '').strip()
    category_filter = request.GET.get('category', 'All').strip()

    # Get base querysets
    invoice_qs = SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user))
    creditmemo_qs = SAPARCreditMemo.objects.filter(salesman_scope_q_salesorder(request.user))
    
    # Apply filters (same logic as item_analysis)
    if category_filter and category_filter != 'All':
        category_salesmen = get_salesmen_by_category(category_filter, invoice_qs)
        if category_salesmen:
            invoice_qs = invoice_qs.filter(salesman_name__in=category_salesmen)
            creditmemo_qs = creditmemo_qs.filter(salesman_name__in=category_salesmen)
        else:
            invoice_qs = invoice_qs.none()
            creditmemo_qs = creditmemo_qs.none()
    
    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            invoice_qs = invoice_qs.filter(salesman_name__in=clean_salesmen)
            creditmemo_qs = creditmemo_qs.filter(salesman_name__in=clean_salesmen)
    
    # Customer filter (applied on top of the salesman scope)
    from .item_analysis_customer_filter import apply_customer_filter
    invoice_qs, creditmemo_qs = apply_customer_filter(request, invoice_qs, creditmemo_qs)

    if store_filter:
        invoice_qs = invoice_qs.filter(store=store_filter)
        creditmemo_qs = creditmemo_qs.filter(store=store_filter)
    
    if month_filter:
        try:
            month_nums = [int(m) for m in month_filter if m.strip()]
            if month_nums:
                invoice_qs = invoice_qs.filter(posting_date__month__in=month_nums)
                creditmemo_qs = creditmemo_qs.filter(posting_date__month__in=month_nums)
        except (ValueError, TypeError):
            pass
    
    def parse_date(s):
        if not s:
            return None
        try:
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None
    
    start_date_parsed = parse_date(start_date)
    end_date_parsed = parse_date(end_date)
    
    if start_date_parsed:
        invoice_qs = invoice_qs.filter(posting_date__gte=start_date_parsed)
        creditmemo_qs = creditmemo_qs.filter(posting_date__gte=start_date_parsed)
    
    if end_date_parsed:
        invoice_qs = invoice_qs.filter(posting_date__lte=end_date_parsed)
        creditmemo_qs = creditmemo_qs.filter(posting_date__lte=end_date_parsed)
    
    # Firm filter is applied at item level inside the year loop (same as item_analysis view)
    firm_item_codes = None
    if firm_filter:
        clean_firms = [f for f in firm_filter if f.strip()]
        if clean_firms:
            firm_item_codes = list(Items.objects.filter(item_firm__in=clean_firms).values_list('item_code', flat=True))
    
    # Build item data (simplified version)
    item_data = {}
    is_admin = request.user.is_superuser or request.user.is_staff or (hasattr(request.user, 'role') and request.user.role.role == 'Admin')
    
    for year in years:
        year_invoices = invoice_qs.filter(posting_date__year=year)
        year_creditmemos = creditmemo_qs.filter(posting_date__year=year)
        
        invoice_items = SAPARInvoiceItem.objects.filter(
            invoice__in=year_invoices
        ).exclude(item_code__isnull=True).exclude(item_code='').values('item_code', 'upc_code').annotate(
            total_sales=Sum(
                Case(
                    When(
                        Q(line_total_after_discount__isnull=False) & ~Q(line_total_after_discount=0),
                        then=F('line_total_after_discount')
                    ),
                    default=F('line_total')
                )
            ),
            total_gp=Coalesce(Sum('gross_profit'), Value(0, output_field=DecimalField())),
            total_quantity=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())),
            avg_rate=Coalesce(Avg('price'), Value(0, output_field=DecimalField())),
            latest_description=Max('item_description'),
            latest_posting_date=Max('invoice__posting_date')
        )
        
        creditmemo_items = SAPARCreditMemoItem.objects.filter(
            credit_memo__in=year_creditmemos
        ).exclude(item_code__isnull=True).exclude(item_code='').values('item_code', 'upc_code').annotate(
            total_sales=Sum(
                Case(
                    When(
                        Q(line_total_after_discount__isnull=False) & ~Q(line_total_after_discount=0),
                        then=F('line_total_after_discount')
                    ),
                    default=F('line_total')
                )
            ),
            total_gp=Coalesce(Sum('gross_profit'), Value(0, output_field=DecimalField())),
            total_quantity=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())),
            avg_rate=Coalesce(Avg('price'), Value(0, output_field=DecimalField())),
            latest_description=Max('item_description'),
            latest_posting_date=Max('credit_memo__posting_date')
        )
        
        # Apply firm filter at item level (same as item_analysis view)
        if firm_item_codes is not None:
            if firm_item_codes:
                invoice_items = invoice_items.filter(item_code__in=firm_item_codes)
                creditmemo_items = creditmemo_items.filter(item_code__in=firm_item_codes)
            else:
                invoice_items = invoice_items.none()
                creditmemo_items = creditmemo_items.none()

        # Apply exclude firm filter at item level (same as item_analysis view)
        if exclude_firm_filter:
            clean_exclude_firms = [f for f in exclude_firm_filter if f.strip()]
            if clean_exclude_firms:
                exclude_firm_item_codes = list(
                    Items.objects.filter(item_firm__in=clean_exclude_firms).values_list('item_code', flat=True)
                )
                if exclude_firm_item_codes:
                    invoice_items = invoice_items.exclude(item_code__in=exclude_firm_item_codes)
                    creditmemo_items = creditmemo_items.exclude(item_code__in=exclude_firm_item_codes)

        if search_query:
            search_item_codes = Items.objects.filter(
                Q(item_code__icontains=search_query) | 
                Q(item_description__icontains=search_query) |
                Q(upc_code__icontains=search_query)
            ).values_list('item_code', flat=True)
            
            if search_item_codes:
                invoice_items = invoice_items.filter(item_code__in=search_item_codes)
                creditmemo_items = creditmemo_items.filter(item_code__in=search_item_codes)
            else:
                invoice_items = invoice_items.none()
                creditmemo_items = creditmemo_items.none()
        
        invoice_items_list = list(invoice_items)
        creditmemo_items_list = list(creditmemo_items)
        
        invoice_item_codes = [item['item_code'] for item in invoice_items_list if item.get('item_code')]
        creditmemo_item_codes = [item['item_code'] for item in creditmemo_items_list if item.get('item_code')]
        all_item_codes = list(set(invoice_item_codes + creditmemo_item_codes))
        
        item_desc_map = {}
        item_upc_map = {}
        if all_item_codes:
            latest_invoice_items = SAPARInvoiceItem.objects.filter(
                item_code__in=all_item_codes
            ).exclude(item_code__isnull=True).exclude(item_code='').values(
                'item_code', 'item_description', 'upc_code', 'invoice__posting_date'
            ).order_by('item_code', '-invoice__posting_date', '-id')
            
            for item in latest_invoice_items:
                code = item['item_code']
                if code and code not in item_desc_map:
                    item_desc_map[code] = item.get('item_description') or 'Unknown'
                    item_upc_map[code] = item.get('upc_code') or ''
        
        for item in invoice_items_list:
            code = item['item_code'] or ''
            if not code:
                continue
            desc = item_desc_map.get(code, item.get('latest_description', 'Unknown'))
            upc = item_upc_map.get(code, item.get('upc_code', ''))
            latest_date = item.get('latest_posting_date')
            key = code
            
            if key not in item_data:
                item_data[key] = {
                    'item_code': code,
                    'item_description': desc,
                    'upc_code': upc,
                    'latest_posting_date': latest_date,
                    'years': {}
                }
            else:
                if latest_date and item_data[key].get('latest_posting_date'):
                    if latest_date > item_data[key]['latest_posting_date']:
                        item_data[key]['item_description'] = desc
                        item_data[key]['upc_code'] = upc
                        item_data[key]['latest_posting_date'] = latest_date
                elif latest_date:
                    item_data[key]['item_description'] = desc
                    item_data[key]['upc_code'] = upc
                    item_data[key]['latest_posting_date'] = latest_date
            
            if year not in item_data[key]['years']:
                item_data[key]['years'][year] = {
                    'total_sales': Decimal('0'),
                    'total_gp': Decimal('0'),
                    'total_quantity': Decimal('0'),
                    'avg_rate': Decimal('0'),
                }
            
            item_data[key]['years'][year]['total_sales'] += item.get('total_sales', Decimal('0'))
            item_data[key]['years'][year]['total_gp'] += item.get('total_gp', Decimal('0'))
            item_data[key]['years'][year]['total_quantity'] += item.get('total_quantity', Decimal('0'))
        
        for item in creditmemo_items_list:
            code = item['item_code'] or ''
            if not code:
                continue
            desc = item_desc_map.get(code, item.get('latest_description', 'Unknown'))
            upc = item_upc_map.get(code, item.get('upc_code', ''))
            latest_date = item.get('latest_posting_date')
            key = code
            
            if key not in item_data:
                item_data[key] = {
                    'item_code': code,
                    'item_description': desc,
                    'upc_code': upc,
                    'latest_posting_date': latest_date,
                    'years': {}
                }
            else:
                if latest_date and item_data[key].get('latest_posting_date'):
                    if latest_date > item_data[key]['latest_posting_date']:
                        item_data[key]['item_description'] = desc
                        item_data[key]['upc_code'] = upc
                        item_data[key]['latest_posting_date'] = latest_date
                elif latest_date:
                    item_data[key]['item_description'] = desc
                    item_data[key]['upc_code'] = upc
                    item_data[key]['latest_posting_date'] = latest_date
            
            if year not in item_data[key]['years']:
                item_data[key]['years'][year] = {
                    'total_sales': Decimal('0'),
                    'total_gp': Decimal('0'),
                    'total_quantity': Decimal('0'),
                    'avg_rate': Decimal('0'),
                }
            
            item_data[key]['years'][year]['total_sales'] += item.get('total_sales', Decimal('0'))
            item_data[key]['years'][year]['total_gp'] += item.get('total_gp', Decimal('0'))
            item_data[key]['years'][year]['total_quantity'] += item.get('total_quantity', Decimal('0'))
    
    # Calculate avg_rate = total_sales / total_quantity (same as app - avoids negative from creditmemo Avg(price))
    for data in item_data.values():
        for year, year_data in data['years'].items():
            ts = year_data.get('total_sales', Decimal('0'))
            tq = year_data.get('total_quantity', Decimal('0'))
            year_data['avg_rate'] = (ts / tq) if tq and tq != 0 else Decimal('0')
    
    # Convert to sorted list
    items_list = sorted(
        item_data.values(),
        key=lambda x: sum(y.get('total_sales', Decimal('0')) for y in x['years'].values()),
        reverse=True
    )

    if is_admin and items_list:
        pdf_master_codes = [item['item_code'] for item in items_list if item.get('item_code')]
        pdf_master_lookup = {}
        if pdf_master_codes:
            for row in Items.objects.filter(item_code__in=pdf_master_codes).only(
                'item_code', 'total_available_stock', 'item_price'
            ):
                pdf_master_lookup[row.item_code] = {
                    'total_available_stock': row.total_available_stock or Decimal('0'),
                    'item_price': Decimal(str(row.item_price or 0)),
                }
        for item in items_list:
            code = item.get('item_code') or ''
            m = pdf_master_lookup.get(code)
            if m:
                item['total_available_stock'] = m['total_available_stock']
                item['item_price'] = m['item_price']
            else:
                item['total_available_stock'] = Decimal('0')
                item['item_price'] = None

    # Create PDF
    response = HttpResponse(content_type='application/pdf')
    filename = f"Item_Analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=0.5*inch,
        leftMargin=0.5*inch,
        topMargin=0.75*inch,
        bottomMargin=0.5*inch
    )
    
    elements = []
    styles = getSampleStyleSheet()
    
    # Logo: read from the local media folder (no network call). Skipped if the file is missing or unreadable.
    import os
    from django.conf import settings
    from reportlab.lib.utils import ImageReader
    logo_path = os.path.join(settings.BASE_DIR, 'media', 'footer-logo1.png')
    try:
        ImageReader(logo_path).getSize()  # Image() loads lazily, so check here where a failure can be caught
        logo = Image(logo_path, width=2*inch, height=0.7*inch)
        elements.append(logo)
        elements.append(Spacer(1, 0.2*inch))
    except Exception:
        pass

    # Title
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=20,
        textColor=colors.HexColor('#2C3E50'),
        spaceAfter=12,
        alignment=TA_CENTER
    )
    elements.append(Paragraph("Item Performance Analysis", title_style))
    elements.append(Spacer(1, 0.1*inch))
    
    # Filter info
    filter_info = []
    if store_filter:
        filter_info.append(f"Store: {store_filter}")
    if category_filter != 'All':
        filter_info.append(f"Category: {category_filter}")
    if salesmen_filter:
        filter_info.append(f"Salesmen: {', '.join(salesmen_filter)}")
    from xml.sax.saxutils import escape
    from .item_analysis_customer_filter import customer_labels, selected_customer_codes
    pdf_customers = customer_labels(selected_customer_codes(request), salesman_scope_q_salesorder(request.user))
    if pdf_customers:
        more = f' (+{len(pdf_customers) - 3} more)' if len(pdf_customers) > 3 else ''
        filter_info.append(f"Customers: {escape(', '.join(pdf_customers[:3]))}{more}")
    if firm_filter:
        filter_info.append(f"Firms: {', '.join(firm_filter[:2])}{'...' if len(firm_filter) > 2 else ''}")
    if month_filter:
        filter_info.append(f"Months: {', '.join(month_filter)}")
    if start_date or end_date:
        filter_info.append(f"Date Range: {start_date or 'Start'} to {end_date or 'End'}")
    if search_query:
        filter_info.append(f"Search: {search_query}")
    
    if filter_info:
        filter_style = ParagraphStyle(
            'FilterStyle',
            parent=styles['Normal'],
            fontSize=9,
            textColor=colors.HexColor('#666666'),
            alignment=TA_LEFT
        )
        elements.append(Paragraph("Filters: " + " | ".join(filter_info), filter_style))
        elements.append(Spacer(1, 0.15*inch))
    
    # Table headers with Paragraph for proper rendering
    header_style = ParagraphStyle(
        'HeaderStyle',
        parent=styles['Normal'],
        fontSize=7,
        textColor=colors.whitesmoke,
        alignment=TA_CENTER,
        fontName='Helvetica-Bold'
    )
    
    header_row = [
        Paragraph('Item Code', header_style),
        Paragraph('Description', header_style),
    ]
    if is_admin:
        header_row.extend([
            Paragraph('Tot. Stock', header_style),
            Paragraph('Item price', header_style),
        ])
    header_row.append(Paragraph('UPC', header_style))
    header_data = [header_row]
    for year in years:
        if is_admin:
            header_data[0].extend([
                Paragraph(f'{year} Sales', header_style),
                Paragraph(f'{year} GP', header_style),
                Paragraph(f'{year} GP%', header_style),
                Paragraph(f'{year} Qty', header_style),
                Paragraph(f'{year} Avg Rate', header_style)
            ])
        else:
            header_data[0].extend([
                Paragraph(f'{year} Sales', header_style),
                Paragraph(f'{year} Qty', header_style),
                Paragraph(f'{year} Avg Rate', header_style)
            ])
    
    # Table data with wrapped text
    table_data = [header_data[0]]
    
    # Create a style for wrapping text
    wrap_style = ParagraphStyle(
        'WrapStyle',
        parent=styles['Normal'],
        fontSize=6.5,
        leading=8,
        alignment=TA_LEFT
    )
    
    for item in items_list:
        # Use Paragraph for text wrapping
        item_code_para = Paragraph(item['item_code'], wrap_style)
        item_desc_para = Paragraph(item['item_description'] or '', wrap_style)
        row = [item_code_para, item_desc_para]
        if is_admin:
            ts = item.get('total_available_stock', Decimal('0'))
            ip = item.get('item_price')
            row.append(Paragraph(f"{ts:,.0f}", wrap_style))
            row.append(Paragraph(f"{ip:,.2f}" if ip is not None else "—", wrap_style))
        item_upc_para = Paragraph(item['upc_code'] or '', wrap_style)
        row.append(item_upc_para)

        for year in years:
            year_data = item['years'].get(year, {})
            sales = year_data.get('total_sales', Decimal('0'))
            gp = year_data.get('total_gp', Decimal('0'))
            qty = year_data.get('total_quantity', Decimal('0'))
            avg_rate = year_data.get('avg_rate', Decimal('0'))
            
            row.append(Paragraph(f"{sales:,.2f}", wrap_style))
            if is_admin:
                row.append(Paragraph(f"{gp:,.2f}", wrap_style))
                gp_percent = (gp / sales * 100) if sales > 0 else Decimal('0')
                row.append(Paragraph(f"{gp_percent:.2f}%", wrap_style))
            row.append(Paragraph(f"{qty:,.0f}", wrap_style))
            row.append(Paragraph(f"{avg_rate:,.2f}", wrap_style))
        
        table_data.append(row)
    
    # Create table with adjusted column widths to fit landscape A4
    # Landscape A4: 11.69 x 8.27 inches, minus margins (0.5*2 = 1 inch each side) = 10.69 inches available
    col_widths = [0.75*inch, 1.5*inch]
    if is_admin:
        col_widths.extend([0.55*inch, 0.6*inch])
    col_widths.append(0.7*inch)  # UPC
    for year in years:
        col_widths.append(0.75*inch)  # Sales
        if is_admin:
            col_widths.append(0.65*inch)  # GP
            col_widths.append(0.6*inch)  # GP%
        col_widths.append(0.6*inch)  # Qty
        col_widths.append(0.7*inch)  # Avg Rate
    
    # Adjust if total width exceeds available space
    total_width = sum(col_widths)
    available_width = 10.69*inch
    if total_width > available_width:
        scale_factor = available_width / total_width
        col_widths = [w * scale_factor for w in col_widths]
    
    table = Table(table_data, colWidths=col_widths, repeatRows=1)

    pdf_first_numeric_col = 3 + (2 if is_admin else 0)
    
    # Table style with smaller fonts and proper wrapping
    table_style = TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#3b82f6')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('ALIGN', (pdf_first_numeric_col, 0), (-1, -1), 'RIGHT'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 7),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
        ('TOPPADDING', (0, 0), (-1, 0), 8),
        ('BACKGROUND', (0, 1), (-1, -1), colors.white),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8f9fa')]),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 1), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
    ])
    
    table.setStyle(table_style)
    elements.append(table)
    
    # Build PDF
    doc.build(elements)
    pdf_value = buffer.getvalue()
    buffer.close()
    response.write(pdf_value)
    
    return response


@login_required
def export_item_analysis_excel(request):
    """
    Export Item Analysis to Excel with all current filters applied.
    Produces a well-formatted Excel file with headers, totals row, number formatting, and auto column widths.
    """
    from django.http import HttpResponse
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from so.models import SAPARInvoiceItem, SAPARCreditMemoItem, Items
    from django.db.models import Avg, Case, When, F, Q, Max

    current_year = datetime.now().year
    years = [2026, 2025, 2024]

    # Get filters (same as item_analysis)
    search_query = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    firm_filter = request.GET.getlist('firm')
    exclude_firm_filter = request.GET.getlist('exclude_firm')
    store_filter = request.GET.get('store', '').strip()
    month_filter = request.GET.getlist('month')
    start_date = request.GET.get('start', '').strip()
    end_date = request.GET.get('end', '').strip()
    category_filter = request.GET.get('category', 'All').strip()

    invoice_qs = SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user))
    creditmemo_qs = SAPARCreditMemo.objects.filter(salesman_scope_q_salesorder(request.user))

    if category_filter and category_filter != 'All':
        category_salesmen = get_salesmen_by_category(category_filter, invoice_qs)
        if category_salesmen:
            invoice_qs = invoice_qs.filter(salesman_name__in=category_salesmen)
            creditmemo_qs = creditmemo_qs.filter(salesman_name__in=category_salesmen)
        else:
            invoice_qs = invoice_qs.none()
            creditmemo_qs = creditmemo_qs.none()

    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            invoice_qs = invoice_qs.filter(salesman_name__in=clean_salesmen)
            creditmemo_qs = creditmemo_qs.filter(salesman_name__in=clean_salesmen)

    # Customer filter (applied on top of the salesman scope)
    from .item_analysis_customer_filter import apply_customer_filter
    invoice_qs, creditmemo_qs = apply_customer_filter(request, invoice_qs, creditmemo_qs)

    if store_filter:
        invoice_qs = invoice_qs.filter(store=store_filter)
        creditmemo_qs = creditmemo_qs.filter(store=store_filter)

    if month_filter:
        try:
            month_nums = [int(m) for m in month_filter if m.strip()]
            if month_nums:
                invoice_qs = invoice_qs.filter(posting_date__month__in=month_nums)
                creditmemo_qs = creditmemo_qs.filter(posting_date__month__in=month_nums)
        except (ValueError, TypeError):
            pass

    def parse_date(s):
        if not s:
            return None
        try:
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    start_date_parsed = parse_date(start_date)
    end_date_parsed = parse_date(end_date)
    if start_date_parsed:
        invoice_qs = invoice_qs.filter(posting_date__gte=start_date_parsed)
        creditmemo_qs = creditmemo_qs.filter(posting_date__gte=start_date_parsed)
    if end_date_parsed:
        invoice_qs = invoice_qs.filter(posting_date__lte=end_date_parsed)
        creditmemo_qs = creditmemo_qs.filter(posting_date__lte=end_date_parsed)

    item_data = {}
    is_admin = request.user.is_superuser or request.user.is_staff or (hasattr(request.user, 'role') and request.user.role.role == 'Admin')

    for year in years:
        year_invoices = invoice_qs.filter(posting_date__year=year)
        year_creditmemos = creditmemo_qs.filter(posting_date__year=year)

        invoice_items = SAPARInvoiceItem.objects.filter(
            invoice__in=year_invoices
        ).exclude(item_code__isnull=True).exclude(item_code='').values('item_code', 'upc_code').annotate(
            total_sales=Sum(
                Case(
                    When(
                        Q(line_total_after_discount__isnull=False) & ~Q(line_total_after_discount=0),
                        then=F('line_total_after_discount')
                    ),
                    default=F('line_total')
                )
            ),
            total_gp=Coalesce(Sum('gross_profit'), Value(0, output_field=DecimalField())),
            total_quantity=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())),
            avg_rate=Coalesce(Avg('price'), Value(0, output_field=DecimalField())),
            latest_description=Max('item_description'),
            latest_posting_date=Max('invoice__posting_date')
        )
        creditmemo_items = SAPARCreditMemoItem.objects.filter(
            credit_memo__in=year_creditmemos
        ).exclude(item_code__isnull=True).exclude(item_code='').values('item_code', 'upc_code').annotate(
            total_sales=Sum(
                Case(
                    When(
                        Q(line_total_after_discount__isnull=False) & ~Q(line_total_after_discount=0),
                        then=F('line_total_after_discount')
                    ),
                    default=F('line_total')
                )
            ),
            total_gp=Coalesce(Sum('gross_profit'), Value(0, output_field=DecimalField())),
            total_quantity=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField())),
            avg_rate=Coalesce(Avg('price'), Value(0, output_field=DecimalField())),
            latest_description=Max('item_description'),
            latest_posting_date=Max('credit_memo__posting_date')
        )

        if search_query:
            search_item_codes = Items.objects.filter(
                Q(item_code__icontains=search_query) |
                Q(item_description__icontains=search_query) |
                Q(upc_code__icontains=search_query)
            ).values_list('item_code', flat=True)
            if search_item_codes:
                invoice_items = invoice_items.filter(item_code__in=search_item_codes)
                creditmemo_items = creditmemo_items.filter(item_code__in=search_item_codes)
            else:
                invoice_items = invoice_items.none()
                creditmemo_items = creditmemo_items.none()

        if firm_filter:
            clean_firms = [f for f in firm_filter if f.strip()]
            if clean_firms:
                firm_item_codes = Items.objects.filter(item_firm__in=clean_firms).values_list('item_code', flat=True)
                if firm_item_codes:
                    invoice_items = invoice_items.filter(item_code__in=firm_item_codes)
                    creditmemo_items = creditmemo_items.filter(item_code__in=firm_item_codes)

        if exclude_firm_filter:
            clean_exclude_firms = [f for f in exclude_firm_filter if f.strip()]
            if clean_exclude_firms:
                exclude_firm_item_codes = list(
                    Items.objects.filter(item_firm__in=clean_exclude_firms).values_list('item_code', flat=True)
                )
                if exclude_firm_item_codes:
                    invoice_items = invoice_items.exclude(item_code__in=exclude_firm_item_codes)
                    creditmemo_items = creditmemo_items.exclude(item_code__in=exclude_firm_item_codes)

        invoice_items_list = list(invoice_items)
        creditmemo_items_list = list(creditmemo_items)
        all_item_codes = list(set(
            [i['item_code'] for i in invoice_items_list + creditmemo_items_list if i.get('item_code')]
        ))
        item_desc_map = {}
        item_upc_map = {}
        if all_item_codes:
            latest_items = SAPARInvoiceItem.objects.filter(
                item_code__in=all_item_codes
            ).exclude(item_code__isnull=True).exclude(item_code='').values(
                'item_code', 'item_description', 'upc_code', 'invoice__posting_date'
            ).order_by('item_code', '-invoice__posting_date', '-id')
            for it in latest_items:
                c = it['item_code']
                if c and c not in item_desc_map:
                    item_desc_map[c] = it.get('item_description') or 'Unknown'
                    item_upc_map[c] = it.get('upc_code') or ''

        for item in invoice_items_list + creditmemo_items_list:
            code = item['item_code'] or ''
            if not code:
                continue
            desc = item_desc_map.get(code, item.get('latest_description', 'Unknown'))
            upc = item_upc_map.get(code, item.get('upc_code', ''))
            key = code
            if key not in item_data:
                item_data[key] = {
                    'item_code': code,
                    'item_description': desc,
                    'upc_code': upc,
                    'years': {}
                }
            if year not in item_data[key]['years']:
                item_data[key]['years'][year] = {
                    'total_sales': Decimal('0'),
                    'total_gp': Decimal('0'),
                    'total_quantity': Decimal('0'),
                }
            item_data[key]['years'][year]['total_sales'] += item.get('total_sales', Decimal('0'))
            item_data[key]['years'][year]['total_gp'] += item.get('total_gp', Decimal('0'))
            item_data[key]['years'][year]['total_quantity'] += item.get('total_quantity', Decimal('0'))

    items_list = []
    for key, data in item_data.items():
        row = {
            'item_code': data['item_code'],
            'item_description': data['item_description'],
            'upc_code': data.get('upc_code', ''),
            'years_data': {}
        }
        for year in years:
            yd = data['years'].get(year, {})
            ts = yd.get('total_sales', Decimal('0'))
            tg = yd.get('total_gp', Decimal('0'))
            tq = yd.get('total_quantity', Decimal('0'))
            gp_pct = (tg / ts * 100) if ts and ts != 0 else Decimal('0')
            avg_rate = (ts / tq) if tq and tq != 0 else Decimal('0')
            row['years_data'][year] = {
                'total_sales': ts,
                'total_gp': tg,
                'gp_percent': gp_pct,
                'avg_rate': avg_rate,
                'total_quantity': tq,
            }
        items_list.append(row)
    items_list = [i for i in items_list if i['item_code'] and i['item_code'].strip()]
    items_list.sort(key=lambda x: sum(y['total_sales'] for y in x['years_data'].values()), reverse=True)

    if is_admin and items_list:
        xl_master_codes = [item['item_code'] for item in items_list if item.get('item_code')]
        xl_master_lookup = {}
        if xl_master_codes:
            for row in Items.objects.filter(item_code__in=xl_master_codes).only(
                'item_code', 'total_available_stock', 'item_price'
            ):
                xl_master_lookup[row.item_code] = {
                    'total_available_stock': row.total_available_stock or Decimal('0'),
                    'item_price': Decimal(str(row.item_price or 0)),
                }
        for item in items_list:
            code = item.get('item_code') or ''
            m = xl_master_lookup.get(code)
            if m:
                item['total_available_stock'] = m['total_available_stock']
                item['item_price'] = m['item_price']
            else:
                item['total_available_stock'] = Decimal('0')
                item['item_price'] = None

    year_totals = {}
    for year in years:
        year_totals[year] = {
            'total_sales': sum(i['years_data'][year]['total_sales'] for i in items_list),
            'total_gp': sum(i['years_data'][year]['total_gp'] for i in items_list),
            'total_quantity': sum(i['years_data'][year]['total_quantity'] for i in items_list),
        }
        tq = year_totals[year]['total_quantity']
        ts = year_totals[year]['total_sales']
        year_totals[year]['total_avg_rate'] = (ts / tq) if tq and tq != 0 else Decimal('0')
        year_totals[year]['total_gp_percent'] = (year_totals[year]['total_gp'] / ts * 100) if ts and ts != 0 else Decimal('0')

    wb = Workbook()
    ws = wb.active
    ws.title = 'Item Analysis'

    filter_parts = []
    if store_filter:
        filter_parts.append(f'Store: {store_filter}')
    if category_filter != 'All':
        filter_parts.append(f'Category: {category_filter}')
    from .item_analysis_customer_filter import customer_labels, selected_customer_codes
    xl_customers = customer_labels(selected_customer_codes(request), salesman_scope_q_salesorder(request.user))
    if xl_customers:
        filter_parts.append(f'Customers: {", ".join(xl_customers[:3])}{"..." if len(xl_customers) > 3 else ""}')
    if salesmen_filter:
        filter_parts.append(f'Salesmen: {", ".join(salesmen_filter[:3])}{"..." if len(salesmen_filter) > 3 else ""}')
    if firm_filter:
        filter_parts.append(f'Firms: {", ".join(firm_filter[:3])}{"..." if len(firm_filter) > 3 else ""}')
    if month_filter:
        filter_parts.append(f'Months: {", ".join(month_filter)}')
    if start_date or end_date:
        filter_parts.append(f'Date: {start_date or "Start"} to {end_date or "End"}')
    if search_query:
        filter_parts.append(f'Search: {search_query}')
    filter_text = ' | '.join(filter_parts) if filter_parts else 'All filters (no restrictions)'
    ws.cell(row=1, column=1, value=f'Item Analysis - Exported {datetime.now().strftime("%Y-%m-%d %H:%M")}')
    ws.cell(row=2, column=1, value=filter_text)
    ws.cell(row=1, column=1).font = Font(bold=True, size=12)
    ws.cell(row=2, column=1).font = Font(size=9, color='666666')
    start_data_row = 4

    header_fill = PatternFill(start_color='366092', end_color='366092', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF', size=11)
    totals_fill = PatternFill(start_color='E8F4FD', end_color='E8F4FD', fill_type='solid')
    totals_font = Font(bold=True, size=10)
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin'),
    )

    headers = ['Item Code', 'Description']
    if is_admin:
        headers.extend(['Tot. Stock', 'Item price'])
    headers.append('UPC')
    for year in years:
        headers.append(f'{year} Sales')
        if is_admin:
            headers.append(f'{year} GP')
            headers.append(f'{year} GP%')
        headers.append(f'{year} Qty')
        headers.append(f'{year} Avg Rate')

    base_text_cols = len(headers) - (5 * len(years) if is_admin else 3 * len(years))

    for col, h in enumerate(headers, 1):
        c = ws.cell(row=start_data_row, column=col, value=h)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        c.border = thin_border

    totals_row = ['TOTAL', '']
    if is_admin:
        totals_row.extend(['—', '—'])
    totals_row.append('')
    for year in years:
        t = year_totals[year]
        totals_row.append(float(t['total_sales']))
        if is_admin:
            totals_row.append(float(t['total_gp']))
            totals_row.append(float(t['total_gp_percent']))
        totals_row.append(float(t['total_quantity']))
        totals_row.append(float(t['total_avg_rate']))
    for col, val in enumerate(totals_row, 1):
        c = ws.cell(row=start_data_row + 1, column=col, value=val)
        c.fill = totals_fill
        c.font = totals_font
        c.alignment = Alignment(horizontal='right' if col > base_text_cols else 'left', vertical='center')
        c.border = thin_border
        if isinstance(val, (int, float)) and col > base_text_cols and col <= len(headers):
            h = headers[col - 1]
            if 'GP%' in h:
                c.number_format = '0.00"%"'
            elif 'Qty' in h or 'Stock' in h:
                c.number_format = '#,##0'
            else:
                c.number_format = '#,##0.00'

    for row_idx, item in enumerate(items_list, start_data_row + 2):
        row_vals = [
            item['item_code'],
            item['item_description'] or 'Unknown',
        ]
        if is_admin:
            row_vals.append(float(item.get('total_available_stock', Decimal('0'))))
            ip = item.get('item_price')
            row_vals.append(float(ip) if ip is not None else None)
        row_vals.append(item.get('upc_code', '') or '')
        for year in years:
            yd = item['years_data'][year]
            row_vals.append(float(yd['total_sales']))
            if is_admin:
                row_vals.append(float(yd['total_gp']))
                row_vals.append(float(yd['gp_percent']))
            row_vals.append(float(yd['total_quantity']))
            row_vals.append(float(yd['avg_rate']))
        for col, val in enumerate(row_vals, 1):
            c = ws.cell(row=row_idx, column=col, value=val)
            c.border = thin_border
            c.alignment = Alignment(horizontal='right' if col > base_text_cols else 'left', vertical='center')
            if isinstance(val, (int, float)) and col > base_text_cols:
                col_header = headers[col - 1] if col <= len(headers) else ''
                if 'GP%' in col_header:
                    c.number_format = '0.00"%"'
                elif 'Qty' in col_header or 'Stock' in col_header:
                    c.number_format = '#,##0'
                else:
                    c.number_format = '#,##0.00'

    col_widths = [14, 35]
    if is_admin:
        col_widths.extend([11, 12])
    col_widths.append(14)
    for _ in years:
        col_widths.append(14)
        if is_admin:
            col_widths.extend([12, 10, 10, 12])
        else:
            col_widths.extend([10, 12])
    for col, w in enumerate(col_widths, 1):
        if col <= len(headers):
            ws.column_dimensions[get_column_letter(col)].width = min(w, 50)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(headers))
    ws.row_dimensions[start_data_row].height = 22
    ws.freeze_panes = f'{get_column_letter(base_text_cols + 1)}{start_data_row + 1}'

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    filename = f"Item_Analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def item_classification_summary(request):
    """
    Item Classification Summary View
    Shows items with Last Sale Date (excluding today), Second Last Sale Date, Days Between Sales,
    Total Sales quantities by year (2025, 2026), Current Stock, Total Open PO quantity, and Total Open SO quantity.
    """
    from so.models import SAPPurchaseOrderItem, SAPSalesorderItem
    from so.sap_purchaseorder_views import _open_row_status_q_po
    
    today = date.today()
    
    # Get base querysets with salesman scope
    invoice_qs = SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user))
    creditmemo_qs = SAPARCreditMemo.objects.filter(salesman_scope_q_salesorder(request.user))
    
    # Filter to exclude today's sales for last sale date calculation
    invoices_before_today = invoice_qs.filter(posting_date__lt=today)
    creditmemos_before_today = creditmemo_qs.filter(posting_date__lt=today)
    
    # Get search filter
    search_query = request.GET.get('q', '').strip()
    
    # Get all invoice items (excluding today for date calculation, but include today for sales totals)
    invoice_items_all = SAPARInvoiceItem.objects.filter(
        invoice__in=invoice_qs
    ).exclude(item_code__isnull=True).exclude(item_code='').select_related('invoice')
    
    creditmemo_items_all = SAPARCreditMemoItem.objects.filter(
        credit_memo__in=creditmemo_qs
    ).exclude(item_code__isnull=True).exclude(item_code='').select_related('credit_memo')
    
    # Apply search filter
    if search_query:
        invoice_items_all = invoice_items_all.filter(
            Q(item_code__icontains=search_query) | 
            Q(item_description__icontains=search_query)
        )
        creditmemo_items_all = creditmemo_items_all.filter(
            Q(item_code__icontains=search_query) | 
            Q(item_description__icontains=search_query)
        )
    
    # Get invoice items for date calculation (excluding today)
    invoice_items_for_dates = SAPARInvoiceItem.objects.filter(
        invoice__in=invoices_before_today
    ).exclude(item_code__isnull=True).exclude(item_code='').select_related('invoice')
    
    creditmemo_items_for_dates = SAPARCreditMemoItem.objects.filter(
        credit_memo__in=creditmemos_before_today
    ).exclude(item_code__isnull=True).exclude(item_code='').select_related('credit_memo')
    
    # Apply search filter to date items too
    if search_query:
        invoice_items_for_dates = invoice_items_for_dates.filter(
            Q(item_code__icontains=search_query) | 
            Q(item_description__icontains=search_query)
        )
        creditmemo_items_for_dates = creditmemo_items_for_dates.filter(
            Q(item_code__icontains=search_query) | 
            Q(item_description__icontains=search_query)
        )
    
    # Build item data dictionary
    item_data = {}
    
    # Process invoice items for dates
    for item in invoice_items_for_dates:
        item_code = item.item_code
        posting_date = item.invoice.posting_date
        
        if item_code not in item_data:
            item_data[item_code] = {
                'item_code': item_code,
                'item_description': item.item_description,
                'sale_dates': [],
            }
        
        if posting_date:
            item_data[item_code]['sale_dates'].append(posting_date)
    
    # Process credit memo items for dates
    for item in creditmemo_items_for_dates:
        item_code = item.item_code
        posting_date = item.credit_memo.posting_date
        
        if item_code not in item_data:
            item_data[item_code] = {
                'item_code': item_code,
                'item_description': item.item_description,
                'sale_dates': [],
            }
        
        if posting_date:
            item_data[item_code]['sale_dates'].append(posting_date)
    
    # Calculate last and second last sale dates
    for item_code, data in item_data.items():
        # Get unique dates, sorted descending
        unique_dates = sorted(set(data['sale_dates']), reverse=True)
        
        if len(unique_dates) >= 1:
            data['last_sale_date'] = unique_dates[0]
        else:
            data['last_sale_date'] = None
        
        if len(unique_dates) >= 2:
            data['second_last_sale_date'] = unique_dates[1]
            # Calculate days between
            data['days_between'] = (unique_dates[0] - unique_dates[1]).days
        else:
            data['second_last_sale_date'] = None
            data['days_between'] = None
    
    # Aggregate sales quantities by year (2025, 2026) - include today's sales
    sales_2025_invoice = invoice_items_all.filter(
        invoice__posting_date__year=2025
    ).values('item_code').annotate(
        total_qty=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField()))
    )
    
    sales_2026_invoice = invoice_items_all.filter(
        invoice__posting_date__year=2026
    ).values('item_code').annotate(
        total_qty=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField()))
    )
    
    sales_2025_credit = creditmemo_items_all.filter(
        credit_memo__posting_date__year=2025
    ).values('item_code').annotate(
        total_qty=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField()))
    )
    
    sales_2026_credit = creditmemo_items_all.filter(
        credit_memo__posting_date__year=2026
    ).values('item_code').annotate(
        total_qty=Coalesce(Sum('quantity'), Value(0, output_field=DecimalField()))
    )
    
    # Combine invoice and credit memo quantities (subtract credit memos)
    sales_2025_dict = {}
    for row in sales_2025_invoice:
        item_code = row['item_code']
        sales_2025_dict[item_code] = float(row['total_qty'] or 0)
    
    for row in sales_2025_credit:
        item_code = row['item_code']
        if item_code in sales_2025_dict:
            sales_2025_dict[item_code] -= float(row['total_qty'] or 0)
        else:
            sales_2025_dict[item_code] = -float(row['total_qty'] or 0)
    
    sales_2026_dict = {}
    for row in sales_2026_invoice:
        item_code = row['item_code']
        sales_2026_dict[item_code] = float(row['total_qty'] or 0)
    
    for row in sales_2026_credit:
        item_code = row['item_code']
        if item_code in sales_2026_dict:
            sales_2026_dict[item_code] -= float(row['total_qty'] or 0)
        else:
            sales_2026_dict[item_code] = -float(row['total_qty'] or 0)
    
    # Get stock data from Items table
    all_item_codes = set(item_data.keys())
    if all_item_codes:
        items_stock = Items.objects.filter(item_code__in=all_item_codes).values('item_code', 'item_description', 'total_available_stock')
        stock_dict = {item['item_code']: float(item['total_available_stock'] or 0) for item in items_stock}
        # Update descriptions from Items table if available
        for item in items_stock:
            item_code = item['item_code']
            if item_code in item_data and item.get('item_description'):
                item_data[item_code]['item_description'] = item['item_description']
    else:
        stock_dict = {}
    
    # Get open PO quantities
    open_po_qty = SAPPurchaseOrderItem.objects.filter(
        _open_row_status_q_po()
    ).exclude(item_no__isnull=True).exclude(item_no='').values('item_no').annotate(
        total_qty=Sum(Coalesce(F('remaining_open_quantity'), F('quantity'), Value(0, output_field=DecimalField())))
    )
    open_po_dict = {row['item_no']: float(row['total_qty'] or 0) for row in open_po_qty}
    
    # Get open SO quantities
    open_so_qty = SAPSalesorderItem.objects.filter(
        _open_row_status_q()
    ).exclude(item_no__isnull=True).exclude(item_no='').values('item_no').annotate(
        total_qty=Sum(Coalesce(F('remaining_open_quantity'), F('quantity'), Value(0, output_field=DecimalField())))
    )
    open_so_dict = {row['item_no']: float(row['total_qty'] or 0) for row in open_so_qty}
    
    # Combine all data
    items_list = []
    for item_code, data in item_data.items():
        items_list.append({
            'item_code': item_code,
            'item_description': data.get('item_description', ''),
            'last_sale_date': data.get('last_sale_date'),
            'second_last_sale_date': data.get('second_last_sale_date'),
            'days_between': data.get('days_between'),
            'total_sales_2025': sales_2025_dict.get(item_code, 0),
            'total_sales_2026': sales_2026_dict.get(item_code, 0),
            'current_stock': stock_dict.get(item_code, 0),
            'total_open_po': open_po_dict.get(item_code, 0),
            'total_open_so': open_so_dict.get(item_code, 0),
        })
    
    # Get sort parameters
    sort_by = request.GET.get('sort', 'total_sales_2025')
    sort_order = request.GET.get('order', 'desc')
    
    # Define sort key function
    def get_sort_key(x):
        value = x.get(sort_by)
        # Handle None values - always put them at the end
        if value is None:
            # Use tuple with priority 1 so None always sorts after priority 0 values
            # Secondary value ensures consistent ordering among None values
            if sort_by in ['last_sale_date', 'second_last_sale_date']:
                return (1, date.min)  # Dates: None goes last regardless of order
            elif sort_by in ['total_sales_2025', 'total_sales_2026', 'current_stock', 'total_open_po', 'total_open_so', 'days_between']:
                return (1, float('-inf'))  # Numbers: None goes last regardless of order
            else:
                return (1, '')  # Strings: None goes last
        
        # Return value with priority 0 (sorts before None values)
        if isinstance(value, date):
            return (0, value)
        elif isinstance(value, (int, float)):
            return (0, value)
        else:
            return (0, str(value).lower())
    
    # Sort items
    items_list.sort(key=get_sort_key, reverse=(sort_order == 'desc'))
    
    # Get distinct salesmen for filter dropdown (if needed in future)
    invoice_salesmen = (
        SAPARInvoice.objects.filter(salesman_scope_q_salesorder(request.user))
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )
    
    context = {
        'items': items_list,
        'search_query': search_query,
        'all_salesmen': list(invoice_salesmen),
        'total_items': len(items_list),
        'sort_by': sort_by,
        'sort_order': sort_order,
    }
    
    return render(request, 'salesorders/item_classification.html', context)
