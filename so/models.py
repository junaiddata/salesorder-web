from django.db import models
from django.db import transaction
from django.contrib.auth.models import User
from PIL import Image
from io import BytesIO
from django.core.files.base import ContentFile
import os
from django.conf import settings

class Role(models.Model):
    ROLE_CHOICES = [
        ('Admin', 'Admin'),
        ('Salesman', 'Salesman'),
    ]
    COMPANY_CHOICES = [
        ('Junaid', 'Junaid'),
        ('Alabama', 'Alabama'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    company = models.CharField(max_length=20, choices=COMPANY_CHOICES, default='Junaid')

    def __str__(self):
        return f"{self.user.username} - {self.role}"

        
# Create your models here.
class Items(models.Model):
    item_code = models.CharField(max_length=50, unique=True,db_index=True)
    item_description = models.CharField(max_length=100, db_index=True)
    item_upvc = models.CharField(max_length=50, blank=True, null=True, db_index=True)
    item_cost = models.FloatField(default=0.0)
    item_firm = models.CharField(max_length=100)

    item_price = models.FloatField(default=0.0)
    item_stock = models.IntegerField(default=0)
    total_available_stock = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="Total stock from API (total_stock)")
    dip_warehouse_stock = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="DIP warehouse stock from API (dip_stock)")
    class Meta:
        indexes = [
            models.Index(fields=['item_firm']),
        ]

    def __str__(self):
        return self.item_description

class IgnoreList(models.Model):
    item_code = models.CharField(max_length=50, unique=True)

    def __str__(self):
        return self.item_code

class Customer(models.Model):
    customer_code = models.CharField(max_length=50, unique=True)
    customer_name = models.CharField(max_length=100)
    salesman = models.ForeignKey('Salesman', on_delete=models.CASCADE, null=True, blank=True)

    phone_number = models.CharField(max_length=50, blank=True, null=True)
    address = models.TextField(blank=True, null=True, help_text="Customer address from SAP API")
    vat_number = models.CharField(max_length=100, blank=True, null=True, help_text="VAT Number - Business Partner")

    #added fields
    month_pending_1 = models.FloatField(default=0.0)
    month_pending_2 = models.FloatField(default=0.0)
    month_pending_3 = models.FloatField(default=0.0)
    month_pending_4 = models.FloatField(default=0.0)
    month_pending_5 = models.FloatField(default=0.0)
    month_pending_6 = models.FloatField(default=0.0)
    old_months_pending = models.FloatField(default=0.0, help_text="180+ days pending (6+ months)")
    very_old_months_pending = models.FloatField(default=0.0, help_text="360+ days pending (6++ months)")
    credit_limit = models.FloatField(default=0.0)
    credit_days = models.CharField(default='0',max_length=30)
    total_outstanding = models.FloatField(default=0.0)
    pdc_received = models.FloatField(default=0.0)
    total_outstanding_with_pdc = models.FloatField(default=0.0)
    internal_remarks = models.TextField(
        blank=True,
        null=True,
        help_text="Manager internal remarks for salesman (optional; shown on PDF when 'include internal remarks' is on)",
    )

    def __str__(self):
        return self.customer_name


class CustomerPendingInvoice(models.Model):
    customer = models.ForeignKey(
        'Customer',
        on_delete=models.CASCADE,
        related_name='pending_invoices',
    )
    doc_num = models.BigIntegerField()
    doc_date = models.DateField(blank=True, null=True)
    num_at_card = models.CharField(max_length=255, blank=True, null=True)
    doc_total = models.FloatField(default=0.0)
    paid_to_date = models.FloatField(default=0.0)
    balance_due = models.FloatField(default=0.0)
    slp_name = models.CharField(max_length=255, blank=True, null=True)
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['customer', 'doc_num'],
                name='unique_customer_pending_invoice_docnum',
            ),
        ]
        indexes = [
            models.Index(fields=['customer', 'doc_date']),
            models.Index(fields=['customer', 'balance_due']),
        ]

    def __str__(self):
        return f"{self.customer.customer_code} - {self.doc_num}"


class Salesman(models.Model):
    salesman_name = models.CharField(max_length=100)
    phone = models.CharField(max_length=20, blank=True, null=True)
    email = models.EmailField(max_length=254, blank=True, null=True)   # printed on the quotation PDF

    BRANCH_CHOICES = (
        ('AJMAN', 'Ajman'),
        ('DEIRA', 'Deira'),
        ('RAK1', 'Ras Al Khor-1'),
        ('RAK2', 'Ras Al Khor-2'),
        ('ABUDHABI', 'Abudhabi'),
    )
    # Leave blank for head office. A branch salesman's Junaid quotations print that branch's address (see
    # so/quotation_pdf_new.py).
    branch = models.CharField(max_length=20, choices=BRANCH_CHOICES, blank=True, null=True)

    def __str__(self):
        return self.salesman_name


class FinanceCreditEditLog(models.Model):
    customer = models.ForeignKey(
        'Customer',
        on_delete=models.CASCADE,
        related_name='finance_credit_edits'
    )
    edited_credit_limit = models.FloatField(default=0.0)
    edited_credit_days = models.CharField(max_length=30)
    edited_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='finance_credit_edits'
    )
    remarks = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['created_at']),
            models.Index(fields=['customer']),
            models.Index(fields=['edited_by']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.customer.customer_code} - {self.edited_credit_limit}"


class UnmappedSalesmanName(models.Model):
    """
    SAP 'Sales Employee' spellings seen in the finance sync with no entry in
    SALESMAN_MAPPING. Rebuilt on every sync_customer_finance run so a manager
    can see, on-screen, which customers are stuck on stale finance data instead
    of that only being logged to a file nobody watches.
    """
    sap_name = models.CharField(max_length=255, unique=True)
    customer_count = models.IntegerField(default=0)
    sample_customer_code = models.CharField(max_length=50, blank=True, null=True)
    sample_customer_name = models.CharField(max_length=100, blank=True, null=True)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-customer_count']

    def __str__(self):
        return f"{self.sap_name} ({self.customer_count} customers)"


def _link_alabama_customer(doc, save_kwargs):
    """Keep `alabama_customer` in step with `customer` for ALABAMA quotations / sales orders (matched by customer code).

    Junaid documents are never touched, and a failure here must never stop a document from saving."""
    if doc.division != 'ALABAMA' or not doc.customer_id or save_kwargs.get('update_fields') is not None:
        return
    try:
        from alabama.customer_sync import link_alabama_customer
        doc.alabama_customer = link_alabama_customer(doc.customer, doc.alabama_customer if doc.alabama_customer_id else None)
    except Exception:
        pass


class SalesOrder(models.Model):
    STATUS = (
        ('Pending', 'Pending'),
        ('Hold by A/c', 'Hold by A/c'),
        ('Approved', 'Approved'),
        ('SO Created', 'SO Created'),
    )

    DIVISIONS = (
        ('JUNAID', 'Junaid'),
        ('ALABAMA', 'Alabama'),
    )

    division = models.CharField(max_length=20, choices=DIVISIONS, default='JUNAID')
    order_number = models.CharField(max_length=20, unique=True, blank=True)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE)
    # ALABAMA documents only: the customer in Alabama's own table (matched by customer code). Junaid rows leave it empty.
    alabama_customer = models.ForeignKey('alabama.AlabamaCustomer', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='+')
    salesman = models.ForeignKey(Salesman, on_delete=models.SET_NULL, null=True, blank=True)
    # contact_number = models.CharField(max_length=100, blank=True, null=True)
    # delivery_address = models.TextField(blank=True, null=True)

    order_date = models.DateField(auto_now_add=True)
    order_date_time = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    total_amount = models.FloatField(default=0.0)
    order_taken = models.BooleanField(default=False)
    order_status = models.CharField(max_length=20, choices=STATUS, default='Pending')
    remarks = models.TextField(blank=True, null=True)
    salesman_remarks = models.CharField(max_length=255, blank=True, null=True)
    tax= models.FloatField(default=5.0)
    lpo_image = models.ImageField(upload_to='lpo_uploads/', null=True, blank=True)  # <-- added
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)

    location = models.CharField(max_length=100, blank=True, null=True)  # new field

    CREATED_VIA_MANUAL = 'manual'
    CREATED_VIA_AGENT_LPO = 'agent_lpo'
    CREATED_VIA_AGENT_LPO_DIRECT = 'agent_lpo_direct'
    CREATED_VIA_CHOICES = (
        (CREATED_VIA_MANUAL, 'Manual'),
        (CREATED_VIA_AGENT_LPO, 'LPO Agent (Auto, from Quotation)'),
        (CREATED_VIA_AGENT_LPO_DIRECT, 'LPO Agent (Auto, direct from LPO)'),
    )
    created_via = models.CharField(
        max_length=20, choices=CREATED_VIA_CHOICES, default=CREATED_VIA_MANUAL,
        help_text="'agent_lpo' when emailagent.lpo_agent auto-created this order from an unambiguous "
                  "LPO-to-quotation match with no human involved. 'agent_lpo_direct' when it instead "
                  "auto-created straight from the LPO's own extracted items with NO quotation at all "
                  "(see emailagent.lpo_agent.build_sales_order_directly_from_lpo) -- worth knowing "
                  "apart from 'agent_lpo' since its items/pricing were never vetted via a quotation. "
                  "'manual' for every other path (the quotation page's Convert button, or a human "
                  "picking a candidate on the LPO review page). See "
                  "so.quotation_conversion_service.convert_quotation_to_sales_order.",
    )

    def __str__(self):
        return f"Order {self.id} - {self.customer.customer_name} " 

    @property
    def customer_base_name(self):
        """The customer's own name: Alabama's name for ALABAMA documents linked to Alabama's table, else the shared one."""
        if self.division == 'ALABAMA' and self.alabama_customer_id:
            ac = self.alabama_customer
            if ac and ac.customer_name:
                return ac.customer_name
        return self.customer.customer_name

    @property
    def customer_print_name(self):
        """Name to show/print for the customer: Alabama's own name for ALABAMA orders, otherwise the shared customer's."""
        return self.customer_base_name

    def save(self, *args, **kwargs):
        _link_alabama_customer(self, kwargs)
        # Generate order number if not exists
        if not self.order_number:
            if self.division == 'ALABAMA':
                prefix = "AL"
                # Filter specifically for Alabama orders to find the last number
                last_order = SalesOrder.objects.filter(order_number__startswith='AL').order_by('-id').first()
                start_number = 260001 # Start Alabama orders from 260001 or whatever you prefer
            else:
                prefix = "CO"
                # Filter specifically for Junaid orders
                last_order = SalesOrder.objects.filter(order_number__startswith='CO').order_by('-id').first()
                start_number = 260001

            if last_order and last_order.order_number:
                # Strip letters to get the number
                import re
                numbers = re.findall(r'\d+', last_order.order_number)
                if numbers:
                    last_number = int(numbers[0])
                    if last_number < start_number:
                        new_number = start_number
                    else:
                        new_number = last_number + 1
                else:
                    new_number = start_number
            else:
                new_number = start_number
            
            self.order_number = f"{prefix}{new_number}"

        # Process image only if it's being updated
        if self.lpo_image and hasattr(self.lpo_image, 'file'):
            from PIL import Image as PILImage
            from io import BytesIO
            import time

            try:
                # Get the original file content before Django modifies it
                original_file = self.lpo_image
                original_file.open('rb')
                file_content = original_file.read()
                original_file.close()

                with PILImage.open(BytesIO(file_content)) as img:
                    # Resize if needed
                    max_width = 1200
                    if img.width > max_width:
                        w_percent = (max_width / float(img.width))
                        h_size = int((float(img.height) * float(w_percent)))
                        img = img.resize((max_width, h_size), PILImage.Resampling.LANCZOS)

                    # Convert to buffer
                    buffer = BytesIO()
                    img_format = img.format.upper() if img.format else 'JPEG'
                    if img_format not in ['JPEG', 'PNG']:
                        img_format = 'JPEG'

                    img.save(buffer, format=img_format, quality=75, optimize=True)
                    buffer.seek(0)

                    # Generate deterministic filename
                    extension = 'jpg' if img_format == 'JPEG' else 'png'
                    file_name = f"{self.order_number}.{extension}"
                    
                    # Delete old file if exists (with retry logic)
                    if self.pk:
                        try:
                            old_obj = SalesOrder.objects.get(pk=self.pk)
                            if old_obj.lpo_image:
                                max_retries = 3
                                for i in range(max_retries):
                                    try:
                                        old_obj.lpo_image.delete(save=False)
                                        break
                                    except (PermissionError, OSError) as e:
                                        if i == max_retries - 1:
                                            raise
                                        time.sleep(0.1)  # Short delay before retry
                        except SalesOrder.DoesNotExist:
                            pass
                    
                    # Save new file with exact filename
                    self.lpo_image.save(
                        file_name, 
                        ContentFile(buffer.getvalue()), 
                        save=False
                    )
            
            except Exception as e:
                # Handle any errors during image processing
                raise ValueError(f"Error processing image: {str(e)}") from e

        # Single save operation
        super().save(*args, **kwargs)

    @property
    def status_badge(self):
        if self.order_taken:
            return '<span class="badge badge-success">Taken</span>'
        return '<span class="badge badge-warning">Pending</span>'

class CatalogItemRefMixin:
    """Lines (and customer prices) point at EITHER a Junaid item (`item`, so.Items) OR an Alabama item (`alabama_item`,
    alabama.AlabamaItem) -- never both. `catalog_item` is whichever is set; `item_ref` is the value the quotation / order
    forms post for it: the bare Items id for a Junaid item, 'a:<id>' for an Alabama item (an Alabama id can equal a
    Junaid id, so the two must never be mixed up)."""

    @property
    def catalog_item(self):
        return self.alabama_item or self.item

    @property
    def item_ref(self):
        if self.alabama_item_id:
            return f'a:{self.alabama_item_id}'
        return str(self.item_id) if self.item_id else ''


class CustomerPrice(CatalogItemRefMixin, models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE)
    item = models.ForeignKey(Items, on_delete=models.CASCADE, null=True, blank=True)
    # Alabama's own item master (alabama.AlabamaItem); set instead of `item` for prices on new Alabama quotations
    alabama_item = models.ForeignKey('alabama.AlabamaItem', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='customer_prices')
    custom_price = models.FloatField(default=0.0)

    
    class Meta:
        unique_together = [('customer', 'item'), ('customer', 'alabama_item')]
        constraints = [
            models.CheckConstraint(condition=models.Q(item__isnull=True) | models.Q(alabama_item__isnull=True),
                                   name='customerprice_not_both_items'),
        ]

    def __str__(self):
        it = self.catalog_item
        return f"{self.customer.customer_name} - {it.item_description if it else ''}: {self.custom_price}"

class OrderItem(CatalogItemRefMixin, models.Model):
    unit_choices = [
        ('pcs', 'pcs'),
        ('ctn', 'ctn')
    ]
    order = models.ForeignKey(SalesOrder, related_name='items', on_delete=models.CASCADE)
    item = models.ForeignKey(Items, on_delete=models.CASCADE, null=True, blank=True)
    # Alabama's own item master; set instead of `item` for lines created from new Alabama quotations
    alabama_item = models.ForeignKey('alabama.AlabamaItem', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='order_lines')
    quantity = models.IntegerField(default=1)
    unit = models.CharField(max_length=20, default='pcs')
    price = models.FloatField(default=0.0)
    is_custom_price = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(item__isnull=True) | models.Q(alabama_item__isnull=True),
                                   name='orderitem_not_both_items'),
        ]

    def __str__(self):
        it = self.catalog_item
        return f"{self.quantity} x {it.item_description if it else ''} for {self.order.id}"


#################################################  Quotation Models #################################################
class Quotation(models.Model):

    DIVISIONS = (
        ('JUNAID', 'Junaid World'),
        ('ALABAMA', 'Alabama'),
    )

    quotation_number = models.CharField(max_length=20, unique=True, blank=True)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE)
    # ALABAMA documents only: the customer in Alabama's own table (matched by customer code). Junaid rows leave it empty.
    alabama_customer = models.ForeignKey('alabama.AlabamaCustomer', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='+')
    salesman = models.ForeignKey(Salesman, on_delete=models.SET_NULL, null=True, blank=True)

    LICENSE_CHOICES = (
        ('JUNAID_SME', 'JUNAID SANITARY AND ELECTRICAL REQUISITES TRADING L.L.C - DUBAI BRANCH'),
        ('JUNAID_MAT', 'JUNAID SANITARY & ELECTRICAL MATERIALS TRADING (LLC.) (DUBAI BR)'),
    )

    division = models.CharField(max_length=20, choices=DIVISIONS, default='JUNAID')
    license_name = models.CharField(max_length=20, choices=LICENSE_CHOICES, default='JUNAID_SME', blank=True, null=True)
    quotation_date = models.DateField(auto_now_add=True)
    total_amount = models.FloatField(default=0.0)
    grand_total = models.FloatField(default=0.0)
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, default='Pending')
    remarks = models.TextField(blank=True, null=True)
    customer_display_name = models.CharField(max_length=255, blank=True, null=True,
        help_text="Optional display name for walk-in/CASH customers")
    converted_to_sales_order = models.ForeignKey('SalesOrder', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='source_quotation', help_text="Sales order created from this quotation")

    # Optional details printed in the header of the quotation PDF. Anything left blank is filled at print time from the
    # customer lists (see so/quotation_customer_details.py), so older quotations are unaffected.
    customer_contact_person = models.CharField(max_length=255, blank=True, null=True)
    customer_contact_number = models.CharField(max_length=100, blank=True, null=True)
    customer_address = models.TextField(blank=True, null=True)
    customer_trn = models.CharField(max_length=100, blank=True, null=True)
    customer_email = models.CharField(max_length=255, blank=True, null=True)
    customer_ref = models.CharField(max_length=255, blank=True, null=True)
    project_reference = models.CharField(max_length=255, blank=True, null=True)
    validity = models.CharField(max_length=255, blank=True, null=True)
    delivery_availability = models.CharField(max_length=255, blank=True, null=True)
    payment_terms = models.CharField(max_length=255, blank=True, null=True)
    payment_terms_details = models.TextField(blank=True, null=True)   # printed as the last point under Terms and Conditions

    emailed_to = models.CharField(max_length=500, blank=True, null=True,
        help_text="Comma-separated recipient address(es) the quotation PDF was last emailed to")
    emailed_at = models.DateTimeField(blank=True, null=True,
        help_text="When the quotation was last sent to the client via the Send Quotation button")
    emailed_message_id = models.CharField(max_length=255, blank=True, null=True,
        help_text="Message-ID header of the last 'Send Quotation' email. Lets a customer's reply be "
                   "matched back to this quotation (via its In-Reply-To/References headers) even when "
                   "Gmail assigns the reply a different thread_id than the original enquiry -- e.g. "
                   "because this email was sent via SMTP rather than through the watched Gmail "
                   "account, so Gmail has no record of it belonging to that thread.")

    DISCOUNT_TYPE_CHOICES = (
        ('PERCENT', 'Percentage'),
        ('AMOUNT', 'Fixed Amount'),
    )
    DISCOUNT_APPROVAL_CHOICES = (
        ('NOT_REQUIRED', 'Not Required'),
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('REJECTED', 'Rejected'),
    )

    discount_type = models.CharField(max_length=10, choices=DISCOUNT_TYPE_CHOICES, blank=True, null=True,
        help_text="Whether discount_value is a percentage or a fixed amount")
    discount_value = models.FloatField(default=0.0,
        help_text="Raw value entered by the salesman (e.g. 10 for 10%, or 500 for AED 500)")
    discount_amount = models.FloatField(default=0.0,
        help_text="Resolved currency value of the discount, computed from discount_type/discount_value against the subtotal")
    discount_approval_status = models.CharField(max_length=20, choices=DISCOUNT_APPROVAL_CHOICES, default='NOT_REQUIRED',
        help_text="Independent of `status` (which tracks undercost auto-approval). Any non-zero discount requires manager approval here.")

    def __str__(self):
        display_name = self.customer_display_name or self.customer.customer_name
        return f"Quotation {self.quotation_number} - {display_name}"

    @property
    def customer_base_name(self):
        """The customer's own name: Alabama's name for ALABAMA documents linked to Alabama's table, else the shared one."""
        if self.division == 'ALABAMA' and self.alabama_customer_id:
            ac = self.alabama_customer
            if ac and ac.customer_name:
                return ac.customer_name
        return self.customer.customer_name

    @property
    def customer_print_name(self):
        """Name to print for the customer: a typed display name first, then Alabama's own name for ALABAMA quotations,
        otherwise the shared customer's name."""
        return self.customer_display_name or self.customer_base_name

    def save(self, *args, **kwargs):
        _link_alabama_customer(self, kwargs)
        # Generate quotation number if not exists
        if not self.quotation_number:
            # Logic for different prefixes based on division
            if self.division == 'ALABAMA':
                prefix = "ALQ"
            else:
                prefix = "QTN"

            last_quotation = Quotation.objects.filter(quotation_number__startswith=prefix).order_by('-id').first()
            
            if last_quotation and last_quotation.quotation_number:
                try:
                    # Strip prefix and get number
                    import re
                    numbers = re.findall(r'\d+', last_quotation.quotation_number)
                    if numbers:
                        new_number = int(numbers[0]) + 1
                    else:
                        new_number = 1001
                except (ValueError, IndexError):
                    new_number = 1001
            else:
                new_number = 1001
            
            self.quotation_number = f"{prefix}{new_number}"
        
        super().save(*args, **kwargs)

class QuotationItem(CatalogItemRefMixin, models.Model):
    quotation = models.ForeignKey(Quotation, on_delete=models.CASCADE, related_name="items")
    item = models.ForeignKey(Items, on_delete=models.CASCADE, null=True)  # link to Items table
    # Alabama's own item master; set instead of `item` for lines added from the Alabama catalog
    alabama_item = models.ForeignKey('alabama.AlabamaItem', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='quotation_lines')
    unit = models.CharField(max_length=20, default='pcs')
    quantity = models.PositiveIntegerField()
    price = models.FloatField(default=0.0)
    line_total = models.FloatField(default=0.0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(item__isnull=True) | models.Q(alabama_item__isnull=True),
                                   name='quotationitem_not_both_items'),
        ]

    def __str__(self):
        it = self.catalog_item
        return f"{it.item_description if it else ''} ({self.quantity})"

# Quotation models
class SAPQuotation(models.Model):
    q_number = models.CharField(max_length=100, unique=True)  # Document Number
    internal_number = models.CharField(max_length=100, blank=True, null=True)
    posting_date = models.DateField(blank=True, null=True)
    customer_code = models.CharField(max_length=100, blank=True, null=True)
    customer_name = models.CharField(max_length=255)
    salesman_name = models.CharField(max_length=255, blank=True, null=True)
    brand = models.CharField(max_length=255, blank=True, null=True)
    bp_reference_no = models.CharField(max_length=255, blank=True, null=True)
    document_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    vat_sum = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="VatSum from API")
    total_discount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="TotalDiscount from API (header level)")
    rounding_diff_amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="RoundingDiffAmount from API")
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, blank=True, null=True, default=0.00, help_text="DiscountPercent from API (header level, optional)")
    status = models.CharField(max_length=50, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    remarks = models.TextField(blank=True, null=True)
    closing_remarks = models.TextField(
        blank=True,
        null=True,
        help_text="ClosingRemarks from SAP API (quotation terms: brand, stock status, validity). Read-only, overwritten by sync."
    )
    salesman_remarks = models.TextField(
        blank=True,
        null=True
    )

    sales_director_remarks = models.TextField(
        blank=True,
        null=True
    )
    bill_to = models.TextField(blank=True, null=True)  # 👈 added field
    customer_phone = models.CharField(max_length=50, blank=True, null=True)  # BusinessPartner.Phone1

    def __str__(self):
        return f"{self.q_number} - {self.customer_name}"

    class Meta:
        indexes = [
            models.Index(fields=["posting_date"]),
            models.Index(fields=["salesman_name"]),
            models.Index(fields=["customer_name"]),
            models.Index(fields=["status"]),
        ]


class SAPQuotationItem(models.Model):
    quotation = models.ForeignKey(SAPQuotation, related_name='items', on_delete=models.CASCADE)
    item_no = models.CharField(max_length=100, blank=True, null=True)
    description = models.CharField(max_length=255)
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    price = models.DecimalField(max_digits=12, decimal_places=2)
    row_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)

    def __str__(self):
        return f"{self.quotation.q_number} - {self.description}"


# SAP Salesorder models
APPROVAL_STATUS_CHOICES = [
    ('Pending', 'Pending'),
    ('Approved', 'Approved'),
    ('Rejected', 'Rejected'),
    ('Scheduled', 'Scheduled'),
    ('SO Closed/Completed', 'SO Closed/Completed'),
    ('Partial DO', 'Partial DO'),
    ('Trade License Expired', 'Trade License Expired'),
    ('MD Approval Required', 'MD Approval Required'),
]

FINANCE_STATUS_CHOICES = [
    ('Pending', 'Pending'),
    ('Approved', 'Approved'),
    ('Rejected', 'Rejected'),
]


class SAPSalesorder(models.Model):
    so_number = models.CharField(max_length=100, unique=True)  # Document Number
    internal_number = models.CharField(max_length=100, blank=True, null=True)
    posting_date = models.DateField(blank=True, null=True)
    customer_code = models.CharField(max_length=100, blank=True, null=True)
    customer_name = models.CharField(max_length=255)
    salesman_name = models.CharField(max_length=255, blank=True, null=True)
    brand = models.CharField(max_length=255, blank=True, null=True)
    bp_reference_no = models.CharField(max_length=255, blank=True, null=True)
    vat_number = models.CharField(max_length=100, blank=True, null=True, help_text="VAT Number - Business Partner (from Excel upload)")
    discount_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0.00, help_text="Discount percentage for the entire sales order")
    document_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    row_total_sum = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    status = models.CharField(max_length=50, blank=True, null=True)
    is_sap_pi = models.BooleanField(default=False, help_text="True if this SO has a Proforma Invoice created in SAP (U_PROFORMAINVOICE=Y)")
    customer_address = models.TextField(blank=True, null=True, help_text="Customer address from SAP API (Address field)")
    customer_phone = models.CharField(max_length=50, blank=True, null=True, help_text="Customer phone from SAP API (BusinessPartner.Phone1)")
    closing_remarks = models.TextField(blank=True, null=True, help_text="Closing remarks from SAP API (ClosingRemarks field) - used as default remarks for SAP PIs")
    sap_remarks = models.TextField(blank=True, null=True, help_text="Comments from SAP API (Comments field) - e.g. PRICE NEED TO BE CHANGED, Based On Sales Quotations")
    nf_ref = models.CharField(max_length=500, blank=True, null=True, help_text="NFRef from TaxExtension - quotation reference")
    created_at = models.DateTimeField(auto_now_add=True)
    remarks = models.TextField(blank=True, null=True, help_text="Internal remarks (Admin only - salesman can view)")
    management_remarks = models.TextField(
        blank=True,
        null=True,
        help_text="PDF remarks: shown on exported SO PDF; visible to all on order detail.",
    )
    salesman_remarks = models.TextField(blank=True, null=True, help_text="Remarks from salesman (salesman can edit)")
    bill_to = models.TextField(blank=True, null=True)
    approval_status = models.CharField(
        max_length=30,
        choices=APPROVAL_STATUS_CHOICES,
        default='Pending',
        help_text="Approval status (Admin only)",
    )
    approval_updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sapsalesorder_approvals',
        help_text="User who last updated approval status",
    )
    approval_updated_at = models.DateTimeField(null=True, blank=True, help_text="When approval status was last updated")
    finance_status = models.CharField(
        max_length=20,
        choices=FINANCE_STATUS_CHOICES,
        default='Pending',
        help_text="Finance approval (required before manager/MD for non-cash customers when enabled)",
    )
    finance_updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sapsalesorder_finance_approvals',
    )
    finance_updated_at = models.DateTimeField(null=True, blank=True)
    finance_remarks = models.TextField(blank=True, null=True)

    def extract_quotation_number(self):
        """Extract quotation number from NFRef string.
        Example: "Based On Sales Quotations 126001023." -> "126001023"
        Returns None if no match found.
        """
        if not self.nf_ref:
            return None
        import re
        # Pattern: find number after "Quotations" or "Quotation" (case-insensitive)
        match = re.search(r'(?:Quotations?|Q)\s+(\d+)', self.nf_ref, re.IGNORECASE)
        return match.group(1) if match else None

    @property
    def related_quotation_number(self):
        """Property to get extracted quotation number for easy access."""
        return self.extract_quotation_number()

    def __str__(self):
        return f"{self.so_number} - {self.customer_name}"

    class Meta:
        indexes = [
            models.Index(fields=["posting_date"]),
            models.Index(fields=["salesman_name"]),
            models.Index(fields=["customer_name"]),
            models.Index(fields=["status"]),
            models.Index(fields=["nf_ref"]),  # For fast filtering of SOs with quotation references
        ]


class SAPSalesorderItem(models.Model):
    salesorder = models.ForeignKey(SAPSalesorder, related_name='items', on_delete=models.CASCADE)
    line_no = models.IntegerField(default=1, help_text="Line number within the sales order (1-based)")
    item_no = models.CharField(max_length=100, blank=True, null=True)
    description = models.CharField(max_length=255)
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    price = models.DecimalField(max_digits=12, decimal_places=2)
    row_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    row_status = models.CharField(max_length=50, blank=True, null=True)
    job_type = models.CharField(max_length=255, blank=True, null=True)
    manufacture = models.CharField(max_length=255, blank=True, null=True)
    remaining_open_quantity = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    pending_amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    total_available_stock = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    dip_warehouse_stock = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    revised_price = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="Optional revised unit price (salesman can edit)")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['salesorder', 'line_no'], name='unique_so_line'),
        ]
        indexes = [
            models.Index(fields=['item_no']),
            models.Index(fields=['pending_amount']),
            models.Index(fields=['row_status']),
        ]

    def __str__(self):
        return f"{self.salesorder.so_number} - {self.description}"


# SAP Purchase Order models
class SAPPurchaseOrder(models.Model):
    po_number = models.CharField(max_length=100, unique=True)  # Document Number
    internal_number = models.CharField(max_length=100, blank=True, null=True)
    posting_date = models.DateField(blank=True, null=True)
    supplier_code = models.CharField(max_length=100, blank=True, null=True)
    supplier_name = models.CharField(max_length=255)
    supplier_address = models.TextField(blank=True, null=True)
    supplier_phone = models.CharField(max_length=50, blank=True, null=True)
    vat_number = models.CharField(max_length=100, blank=True, null=True)
    bp_reference_no = models.CharField(max_length=255, blank=True, null=True)
    salesman_name = models.CharField(max_length=255, blank=True, null=True, help_text="Purchaser/salesman name")
    discount_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    document_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    row_total_sum = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    vat_sum = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    total_discount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    status = models.CharField(max_length=50, blank=True, null=True)
    closing_remarks = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.po_number} - {self.supplier_name}"

    class Meta:
        indexes = [
            models.Index(fields=["posting_date"]),
            models.Index(fields=["supplier_name"]),
            models.Index(fields=["status"]),
        ]


class SAPPurchaseOrderItem(models.Model):
    purchaseorder = models.ForeignKey(SAPPurchaseOrder, related_name='items', on_delete=models.CASCADE)
    line_no = models.IntegerField(default=1, help_text="Line number within the purchase order (1-based)")
    item_no = models.CharField(max_length=100, blank=True, null=True)
    description = models.CharField(max_length=255)
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    price = models.DecimalField(max_digits=12, decimal_places=2)
    row_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    row_status = models.CharField(max_length=50, blank=True, null=True)
    job_type = models.CharField(max_length=255, blank=True, null=True)
    manufacture = models.CharField(max_length=255, blank=True, null=True)
    remaining_open_quantity = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    pending_amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)

    class Meta:
        indexes = [
            models.Index(fields=['purchaseorder', 'line_no']),
            models.Index(fields=['item_no']),
            models.Index(fields=['row_status']),
        ]

    def __str__(self):
        return f"{self.purchaseorder.po_number} - {self.description}"


# Detailed Purchase Analysis models (open + closed POs, with warehouse).
# Separate tables from SAPPurchaseOrder so the open-only sync is never affected.
class DetailedPurchaseOrder(models.Model):
    po_number = models.CharField(max_length=100, unique=True)  # SAP DocNum
    internal_number = models.CharField(max_length=100, blank=True, null=True)
    posting_date = models.DateField(blank=True, null=True)
    supplier_code = models.CharField(max_length=100, blank=True, null=True)
    supplier_name = models.CharField(max_length=255, blank=True, default='')
    supplier_address = models.TextField(blank=True, null=True)
    supplier_phone = models.CharField(max_length=50, blank=True, null=True)
    vat_number = models.CharField(max_length=100, blank=True, null=True)
    bp_reference_no = models.CharField(max_length=255, blank=True, null=True)
    salesman_name = models.CharField(max_length=255, blank=True, null=True, help_text="Purchaser name")
    discount_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    document_total = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True, help_text="Full DocTotal from SAP")
    row_total_sum = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    vat_sum = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    total_discount = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    status = models.CharField(max_length=10, blank=True, default='C', help_text="O = Open, C = Closed")
    closing_remarks = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.po_number} - {self.supplier_name}"

    class Meta:
        indexes = [
            models.Index(fields=["posting_date"]),
            models.Index(fields=["supplier_name"]),
            models.Index(fields=["status"]),
        ]


class DetailedPurchaseOrderItem(models.Model):
    purchaseorder = models.ForeignKey(DetailedPurchaseOrder, related_name='items', on_delete=models.CASCADE)
    line_no = models.IntegerField(default=1)
    item_no = models.CharField(max_length=100, blank=True, null=True)
    description = models.CharField(max_length=255, blank=True, default='')
    warehouse_code = models.CharField(max_length=20, blank=True, default='', help_text="WarehouseCode from SAP line")
    quantity = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    row_total = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    row_status = models.CharField(max_length=10, blank=True, default='C', help_text="O = Open, C = Closed")
    remaining_open_quantity = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    pending_amount = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)

    class Meta:
        indexes = [
            models.Index(fields=['purchaseorder', 'line_no']),
            models.Index(fields=['item_no']),
            models.Index(fields=['row_status']),
            models.Index(fields=['warehouse_code']),
        ]

    def __str__(self):
        return f"{self.purchaseorder.po_number} - {self.description}"


class ImportBrandSupplier(models.Model):
    """
    A brand + supplier pair whose purchases count as Import on the Monthly Purchase Cost
    "Import / Local" tab. Every other purchase counts as Local.
    """
    brand = models.CharField(max_length=255, help_text="Items.item_firm")
    supplier_code = models.CharField(max_length=100)
    supplier_name = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['brand', 'supplier_code'], name='uniq_import_brand_supplier'),
        ]
        ordering = ['brand', 'supplier_name']

    def __str__(self):
        return f"{self.brand} - {self.supplier_name or self.supplier_code}"


class DetailedPurchaseCancelledPO(models.Model):
    """
    PO numbers SAP marks as cancelled (it reports them with status Closed). Kept apart from
    DetailedPurchaseOrder so the existing Detailed Purchase pages are not affected.
    """
    po_number = models.CharField(max_length=100, unique=True)

    def __str__(self):
        return self.po_number


class DetailedPurchaseInvoice(models.Model):
    """
    SAP A/P invoices behind the Detailed Purchase Analysis pages. Field names (po_number, purchaseorder)
    are kept from the earlier purchase order tables so the pages work unchanged; po_number = invoice DocNum.
    """
    po_number = models.CharField(max_length=100, unique=True)  # SAP DocNum
    internal_number = models.CharField(max_length=100, blank=True, null=True)
    posting_date = models.DateField(blank=True, null=True)
    supplier_code = models.CharField(max_length=100, blank=True, null=True)
    supplier_name = models.CharField(max_length=255, blank=True, default='')
    supplier_address = models.TextField(blank=True, null=True)
    supplier_phone = models.CharField(max_length=50, blank=True, null=True)
    vat_number = models.CharField(max_length=100, blank=True, null=True)
    bp_reference_no = models.CharField(max_length=255, blank=True, null=True)
    salesman_name = models.CharField(max_length=255, blank=True, null=True, help_text="Purchaser name")
    discount_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    document_total = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True, help_text="Full DocTotal from SAP")
    row_total_sum = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    vat_sum = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    total_discount = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    status = models.CharField(max_length=10, blank=True, default='C', help_text="O = Open, C = Closed")
    closing_remarks = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.po_number} - {self.supplier_name}"

    class Meta:
        indexes = [
            models.Index(fields=["posting_date"]),
            models.Index(fields=["supplier_name"]),
            models.Index(fields=["status"]),
        ]


class DetailedPurchaseInvoiceItem(models.Model):
    purchaseorder = models.ForeignKey(DetailedPurchaseInvoice, related_name='items', on_delete=models.CASCADE)
    line_no = models.IntegerField(default=1)
    item_no = models.CharField(max_length=100, blank=True, null=True)
    description = models.CharField(max_length=255, blank=True, default='')
    warehouse_code = models.CharField(max_length=20, blank=True, default='', help_text="WarehouseCode from SAP line")
    quantity = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    row_total = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    row_status = models.CharField(max_length=10, blank=True, default='C', help_text="O = Open, C = Closed")
    remaining_open_quantity = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    pending_amount = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)

    class Meta:
        indexes = [
            models.Index(fields=['purchaseorder', 'line_no']),
            models.Index(fields=['item_no']),
            models.Index(fields=['row_status']),
            models.Index(fields=['warehouse_code']),
        ]

    def __str__(self):
        return f"{self.purchaseorder.po_number} - {self.description}"


class DetailedPurchaseCancelledInvoice(models.Model):
    """
    A/P invoice numbers that are cancelled in SAP (the cancelled invoice and its cancellation document).
    """
    po_number = models.CharField(max_length=100, unique=True)

    def __str__(self):
        return self.po_number


class POReceipt(models.Model):
    """
    Goods-received entry against a SAP PO line (one row per delivery).
    Keyed by plain po_number/line_no (no FK) because the PO sync deletes and
    recreates SAPPurchaseOrder/SAPPurchaseOrderItem rows.
    """
    po_number = models.CharField(max_length=100, db_index=True)
    line_no = models.IntegerField(default=1)
    item_no = models.CharField(max_length=100, blank=True, default='')
    qty_received = models.DecimalField(max_digits=12, decimal_places=2)
    received_date = models.DateField()
    remarks = models.TextField(blank=True, default='')
    received_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='po_receipts')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['po_number', 'line_no'])]
        ordering = ['received_date', 'id']

    def __str__(self):
        return f"{self.po_number}/{self.line_no} +{self.qty_received}"


class POLineBaseline(models.Model):
    """
    SAP 'delivered' qty (Quantity - RemainingOpenQuantity) of a PO line at the time its
    first app receipt was recorded. Lets us tell which app receipts SAP has since
    absorbed (GRPO posted) so they are not subtracted from SAP Open Qty twice.
    Also serves as the per-line row lock when saving receipts.
    """
    po_number = models.CharField(max_length=100)
    line_no = models.IntegerField(default=1)
    sap_delivered_at_start = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['po_number', 'line_no'], name='uniq_po_line_baseline')]

    def __str__(self):
        return f"{self.po_number}/{self.line_no} base={self.sap_delivered_at_start}"


class POReceiptLog(models.Model):
    """Audit trail of add / edit / delete actions on POReceipt."""
    ACTION_CHOICES = [('add', 'Added'), ('edit', 'Edited'), ('delete', 'Deleted')]
    po_number = models.CharField(max_length=100, db_index=True)
    line_no = models.IntegerField(default=1)
    receipt_id = models.IntegerField(null=True, blank=True)
    action = models.CharField(max_length=10, choices=ACTION_CHOICES)
    old_qty = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    new_qty = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    old_date = models.DateField(null=True, blank=True)
    new_date = models.DateField(null=True, blank=True)
    old_remarks = models.TextField(blank=True, default='')
    new_remarks = models.TextField(blank=True, default='')
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='po_receipt_logs')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']


# SAP Proforma Invoice (PI) Models
def cheque_upload_path(instance, filename):
    """Generate upload path for cheque attachments: cheques/PI_NUMBER/filename"""
    import os
    ext = filename.split('.')[-1]
    new_filename = f"cheque_{instance.pi_number}.{ext}"
    return os.path.join('cheques', instance.pi_number, new_filename)


class SAPProformaInvoice(models.Model):
    STATUS_CHOICES = [
        ('ACTIVE', 'Active'),
        ('CANCELLED', 'Cancelled'),
    ]

    salesorder = models.ForeignKey(SAPSalesorder, related_name='proforma_invoices', on_delete=models.CASCADE)
    pi_number = models.CharField(max_length=100, unique=True, help_text="Format: <SO_NUMBER>-P<N> for app PIs, <SO_NUMBER> for SAP PIs")
    sequence = models.IntegerField(help_text="Sequence number (1, 2, 3...) within the SO. For SAP PIs, use 0.")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ACTIVE')
    is_sap_pi = models.BooleanField(default=False, help_text="True if this PI was created in SAP (U_PROFORMAINVOICE=Y)")
    pi_date = models.DateField(blank=True, null=True, help_text="PI date - SO date for SAP PIs, creation date for app PIs")
    lpo_date = models.DateField(blank=True, null=True, help_text="LPO date for this Proforma Invoice")
    remarks = models.TextField(blank=True, null=True, help_text="Remarks/notes for the Proforma Invoice")
    
    # Cheque attachment fields
    cheque_attachment = models.FileField(upload_to=cheque_upload_path, blank=True, null=True, help_text="Cheque copy (PDF/Image)")
    cheque_received = models.BooleanField(default=False, help_text="Auto-set to Yes when cheque attachment is uploaded")
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_pis')

    class Meta:
        indexes = [
            models.Index(fields=['salesorder', 'sequence']),
            models.Index(fields=['status']),
        ]
        ordering = ['salesorder', 'sequence']

    def __str__(self):
        return f"{self.pi_number} - {self.salesorder.so_number}"


class SAPProformaInvoiceLine(models.Model):
    pi = models.ForeignKey(SAPProformaInvoice, related_name='lines', on_delete=models.CASCADE)
    so_item = models.ForeignKey(SAPSalesorderItem, on_delete=models.SET_NULL, null=True, blank=True, help_text="Direct reference to SO item (for accurate allocation)")
    so_number = models.CharField(max_length=100, help_text="SO number for re-upload safety")
    line_no = models.IntegerField(help_text="Line number from SO item")
    # Snapshot fields (for display if SO line is deleted/re-uploaded)
    item_no = models.CharField(max_length=100, blank=True, null=True)
    description = models.CharField(max_length=255)
    manufacture = models.CharField(max_length=255, blank=True, null=True)
    job_type = models.CharField(max_length=255, blank=True, null=True)
    quantity = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        indexes = [
            models.Index(fields=['pi']),
            models.Index(fields=['so_number', 'line_no']),
            models.Index(fields=['so_item']),
        ]

    def __str__(self):
        return f"{self.pi.pi_number} - Line {self.line_no}: {self.description}"


# SAP AR Invoice Models
class SAPARInvoice(models.Model):
    invoice_number = models.CharField(max_length=100, unique=True, help_text="DocNum from API")
    internal_number = models.CharField(max_length=100, blank=True, null=True, help_text="DocEntry from API")
    posting_date = models.DateField(blank=True, null=True, help_text="DocDate from API")
    doc_due_date = models.DateField(blank=True, null=True, help_text="DocDueDate from API")
    customer_code = models.CharField(max_length=100, blank=True, null=True, help_text="CardCode from API")
    customer_name = models.CharField(max_length=255, help_text="CardName from API")
    customer_address = models.TextField(blank=True, null=True, help_text="Address from API")
    salesman_name = models.CharField(max_length=255, blank=True, null=True, help_text="SalesPerson.SalesEmployeeName from API")
    salesman_code = models.IntegerField(blank=True, null=True, help_text="SalesPerson.SalesEmployeeCode from API")
    store = models.CharField(max_length=50, blank=True, null=True, help_text="Store: 'HO' or 'Others' (based on salesman_name: 'R.' or 'E.' prefix = 'Others', else 'HO')")
    bp_reference_no = models.CharField(max_length=255, blank=True, null=True, help_text="NumAtCard from API")
    doc_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="DocTotal from API (with VAT)")
    doc_total_without_vat = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="DocTotal - VatSum - RoundingDiffAmount (if negative like -10.4, subtracting it gives actual subtotal)")
    subtotal_before_discount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="Subtotal before discount = doc_total_without_vat + TotalDiscount")
    vat_sum = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="VatSum from API")
    rounding_diff_amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="RoundingDiffAmount from API (added to doc_total_without_vat, not to doc_total)")
    total_gross_profit = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="Total Gross Profit = sum of all item gross_profit (calculated)")
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0.00, help_text="DiscountPercent from API")
    cancel_status = models.CharField(max_length=50, blank=True, null=True, help_text="CancelStatus: csNo, csYes, csCancellation")
    document_status = models.CharField(max_length=50, blank=True, null=True, help_text="DocumentStatus from API")
    vat_number = models.CharField(max_length=100, blank=True, null=True, help_text="FederalTaxID from API (VAT number)")
    comments = models.TextField(blank=True, null=True, help_text="Comments from API")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.invoice_number} - {self.customer_name}"

    class Meta:
        indexes = [
            models.Index(fields=["posting_date"]),
            models.Index(fields=["customer_code"]),
            models.Index(fields=["cancel_status"]),
            models.Index(fields=["customer_name"]),
        ]


class SAPARInvoiceItem(models.Model):
    invoice = models.ForeignKey(SAPARInvoice, related_name='items', on_delete=models.CASCADE)
    item = models.ForeignKey('Items', on_delete=models.SET_NULL, null=True, blank=True, help_text="Link to Items table for analytics")
    line_no = models.IntegerField(default=1, help_text="LineNum from API (0-based, converted to 1-based)")
    item_code = models.CharField(max_length=100, blank=True, null=True, help_text="ItemCode from API")
    item_description = models.CharField(max_length=255, help_text="ItemDescription from API")
    quantity = models.DecimalField(max_digits=12, decimal_places=2, help_text="Quantity from API")
    price = models.DecimalField(max_digits=12, decimal_places=2, help_text="Price from API")
    price_after_vat = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="PriceAfterVAT from API")
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0.00, help_text="DiscountPercent from API")
    line_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="LineTotal from API")
    line_total_after_discount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="LineTotal after applying header discount (for display)")
    cost_price = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="GrossProfitTotalBasePrice from API (total cost price for this line)")
    gross_profit = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="Gross Profit = LineTotal after discount - cost_price (calculated)")
    tax_percentage = models.DecimalField(max_digits=5, decimal_places=2, blank=True, null=True, help_text="TaxPercentagePerRow from API")
    tax_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="TaxTotal from API")
    upc_code = models.CharField(max_length=100, blank=True, null=True, help_text="U_UPCCODE from API")

    class Meta:
        indexes = [
            models.Index(fields=['invoice', 'line_no']),
            models.Index(fields=['item_code']),
            models.Index(fields=['item']),
        ]

    def __str__(self):
        return f"{self.invoice.invoice_number} - {self.item_description}"


# SAP AR Credit Memo Models
class SAPARCreditMemo(models.Model):
    credit_memo_number = models.CharField(max_length=100, unique=True, help_text="DocNum from API")
    internal_number = models.CharField(max_length=100, blank=True, null=True, help_text="DocEntry from API")
    posting_date = models.DateField(blank=True, null=True, help_text="DocDate from API")
    doc_due_date = models.DateField(blank=True, null=True, help_text="DocDueDate from API")
    customer_code = models.CharField(max_length=100, blank=True, null=True, help_text="CardCode from API")
    customer_name = models.CharField(max_length=255, help_text="CardName from API")
    customer_address = models.TextField(blank=True, null=True, help_text="Address from API")
    salesman_name = models.CharField(max_length=255, blank=True, null=True, help_text="SalesPerson.SalesEmployeeName from API")
    salesman_code = models.IntegerField(blank=True, null=True, help_text="SalesPerson.SalesEmployeeCode from API")
    store = models.CharField(max_length=50, blank=True, null=True, help_text="Store: 'HO' or 'Others' (based on salesman_name: 'R.' or 'E.' prefix = 'Others', else 'HO')")
    bp_reference_no = models.CharField(max_length=255, blank=True, null=True, help_text="NumAtCard from API")
    doc_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="DocTotal from API (with VAT)")
    doc_total_without_vat = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="DocTotal - VatSum - RoundingDiffAmount (if negative like -10.4, subtracting it gives actual subtotal)")
    subtotal_before_discount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="Subtotal before discount = doc_total_without_vat + TotalDiscount")
    vat_sum = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="VatSum from API")
    rounding_diff_amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="RoundingDiffAmount from API (subtracted from doc_total_without_vat, not from doc_total)")
    total_gross_profit = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="Total Gross Profit = sum of all item gross_profit (calculated)")
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0.00, help_text="DiscountPercent from API")
    cancel_status = models.CharField(max_length=50, blank=True, null=True, help_text="CancelStatus: csNo, csYes, csCancellation")
    document_status = models.CharField(max_length=50, blank=True, null=True, help_text="DocumentStatus from API")
    vat_number = models.CharField(max_length=100, blank=True, null=True, help_text="FederalTaxID from API (VAT number)")
    comments = models.TextField(blank=True, null=True, help_text="Comments from API")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.credit_memo_number} - {self.customer_name}"

    class Meta:
        indexes = [
            models.Index(fields=["posting_date"]),
            models.Index(fields=["customer_code"]),
            models.Index(fields=["cancel_status"]),
            models.Index(fields=["customer_name"]),
            models.Index(fields=["store"]),
        ]


class SAPARCreditMemoItem(models.Model):
    credit_memo = models.ForeignKey(SAPARCreditMemo, related_name='items', on_delete=models.CASCADE)
    item = models.ForeignKey('Items', on_delete=models.SET_NULL, null=True, blank=True, help_text="Link to Items table for analytics")
    line_no = models.IntegerField(default=1, help_text="LineNum from API (0-based, converted to 1-based)")
    item_code = models.CharField(max_length=100, blank=True, null=True, help_text="ItemCode from API")
    item_description = models.CharField(max_length=255, help_text="ItemDescription from API")
    quantity = models.DecimalField(max_digits=12, decimal_places=2, help_text="Quantity from API")
    price = models.DecimalField(max_digits=12, decimal_places=2, help_text="Price from API")
    price_after_vat = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="PriceAfterVAT from API")
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0.00, help_text="DiscountPercent from API")
    line_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="LineTotal from API")
    line_total_after_discount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="LineTotal after applying header discount (for display)")
    cost_price = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="GrossProfitTotalBasePrice from API (total cost price for this line)")
    gross_profit = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="Gross Profit = LineTotal after discount - cost_price (calculated)")
    tax_percentage = models.DecimalField(max_digits=5, decimal_places=2, blank=True, null=True, help_text="TaxPercentagePerRow from API")
    tax_total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, help_text="TaxTotal from API")
    upc_code = models.CharField(max_length=100, blank=True, null=True, help_text="U_UPCCODE from API")

    class Meta:
        indexes = [
            models.Index(fields=['credit_memo', 'line_no']),
            models.Index(fields=['item_code']),
            models.Index(fields=['item']),
            # Composite index for customer aggregation queries (item_code + customer_code via credit_memo)
            models.Index(fields=['item_code', 'credit_memo']),
        ]

    def __str__(self):
        return f"{self.credit_memo.credit_memo_number} - {self.item_description}"


class AccountsRecordingEntry(models.Model):
    """Per-document tracking for Accounts Recording list (invoices + credit memos)."""

    class DocumentKind(models.TextChoices):
        INVOICE = "invoice", "Invoice"
        CREDIT_MEMO = "credit_memo", "Credit Memo"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        WITH_SALESMAN = "with_salesman", "With Salesman"
        IN_STORE = "in_store", "In Store"
        RECEIVED_BY_AC = "received_by_ac", "Received by A/c"

    document_kind = models.CharField(max_length=20, choices=DocumentKind.choices)
    document_number = models.CharField(max_length=100, db_index=True)
    ctrl_number = models.CharField(max_length=100, blank=True, null=True)
    handed_to_salesman = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Empty = same as document salesman",
    )
    handed_over_date = models.DateField(blank=True, null=True)
    received_back = models.BooleanField(default=False)
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING,
    )
    accounts_internal_remark = models.TextField(
        blank=True,
        null=True,
        help_text="Accounts-only internal note; shown on Accounts Recording list and detail.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["document_kind", "document_number"],
                name="unique_accounts_recording_document",
            ),
        ]
        indexes = [
            models.Index(fields=["document_kind", "document_number"]),
        ]

    def __str__(self):
        return f"{self.document_kind} {self.document_number}"


class AccountsRecordingChangeLog(models.Model):
    """Audit trail: who changed which Accounts Recording fields on which document."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="accounts_recording_change_logs",
    )
    username = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    document_kind = models.CharField(max_length=20)
    document_number = models.CharField(max_length=100, db_index=True)
    changes = models.JSONField(
        default=dict,
        help_text='Map of field key to {"old": "...", "new": "..."}',
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["document_kind", "document_number", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.username} @ {self.created_at} {self.document_kind} {self.document_number}"


################ LOGS #######################
from django.conf import settings
from django.db import models


import uuid
from django.conf import settings
from django.db import models

class Device(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='devices',
    )
    device_label = models.CharField(max_length=100, blank=True)  # "Rashad Laptop", “Office PC” (optional)
    user_agent = models.TextField(blank=True)
    device_type = models.CharField(max_length=20, blank=True)    # "PC", "Mobile", etc.
    device_os = models.CharField(max_length=100, blank=True)
    device_browser = models.CharField(max_length=100, blank=True)

    first_ip = models.GenericIPAddressField(null=True, blank=True)
    last_ip = models.GenericIPAddressField(null=True, blank=True)
    last_seen = models.DateTimeField(auto_now=True)

    last_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    last_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.device_label or f"{self.user} - {self.device_type} - {self.device_browser}"

class QuotationLog(models.Model):
    ACTION_CHOICES = (
        ("created", "Created"),
        ("updated", "Updated"),
        ("deleted", "Deleted"),
        ("discount_approved", "Discount Approved"),
        ("discount_rejected", "Discount Rejected"),
    )

    quotation = models.ForeignKey(
        'Quotation', related_name='logs', on_delete=models.CASCADE
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='quotation_logs',
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)

        # 🔽 NEW FIELDS
    location_lat = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True
    )
    location_lng = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True
    )
    network_label = models.CharField(
        max_length=100, blank=True
    )  # e.g. "DIP Office", "Home", "RAS Office"
        # 🔹 NEW: snapshot of device info at the time of action
    device_type = models.CharField(max_length=20, blank=True)      # "PC", "Mobile", "Tablet", ...
    device_os = models.CharField(max_length=100, blank=True)       # "Windows 10", "Android 14", ...
    device_browser = models.CharField(max_length=100, blank=True)  # "Chrome 125", "Edge 123", ...

    device = models.ForeignKey(
        Device,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='quotation_logs',
    )

    action = models.CharField(max_length=20, choices=ACTION_CHOICES, default="created")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.quotation.id} - {self.action} by {self.user or 'Anonymous'}"


class QuotationFollowUp(models.Model):
    """Internal follow-up history for a quotation. Never printed on the PDF or emailed (the PDF reads Quotation.remarks only)."""
    OUTCOME_CHOICES = (
        ('PENDING', 'Pending'),
        ('WAITING', 'Waiting for customer'),
        ('NEGOTIATING', 'Negotiating'),
        ('WON', 'Won'),
        ('LOST', 'Lost'),
    )

    quotation = models.ForeignKey('Quotation', related_name='followups', on_delete=models.CASCADE)
    note = models.TextField()
    outcome = models.CharField(max_length=20, choices=OUTCOME_CHOICES, blank=True, default='')
    next_followup_date = models.DateField(null=True, blank=True)
    # In-app reminder for the author: shown once remind_at has passed, until dismissed (see so/followup_reminders.py).
    remind_at = models.DateTimeField(null=True, blank=True, db_index=True)
    reminder_dismissed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='quotation_followups',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def can_be_deleted_by(self, user):
        """Author, or staff/superuser. Entries with no author can only be removed by staff."""
        if not getattr(user, 'is_authenticated', False):
            return False
        if user.is_superuser or user.is_staff:
            return True
        return self.created_by_id is not None and self.created_by_id == user.pk

    def __str__(self):
        return f"Follow-up on quotation {self.quotation_id} at {self.created_at:%Y-%m-%d %H:%M}"


class SAPQuotationFollowUp(models.Model):
    """Internal follow-up history for a SAP quotation. Separate table so SAP syncs never overwrite it."""
    OUTCOME_CHOICES = QuotationFollowUp.OUTCOME_CHOICES

    quotation = models.ForeignKey('SAPQuotation', related_name='followups', on_delete=models.CASCADE)
    note = models.TextField()
    outcome = models.CharField(max_length=20, choices=OUTCOME_CHOICES, blank=True, default='')
    next_followup_date = models.DateField(null=True, blank=True)
    # In-app reminder for the author: shown once remind_at has passed, until dismissed (see so/followup_reminders.py).
    remind_at = models.DateTimeField(null=True, blank=True, db_index=True)
    reminder_dismissed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='sap_quotation_followups',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def can_be_deleted_by(self, user):
        """Author, or staff/superuser. Entries with no author can only be removed by staff."""
        if not getattr(user, 'is_authenticated', False):
            return False
        if user.is_superuser or user.is_staff:
            return True
        return self.created_by_id is not None and self.created_by_id == user.pk

    def __str__(self):
        return f"Follow-up on SAP quotation {self.quotation_id} at {self.created_at:%Y-%m-%d %H:%M}"



class ProformaInvoiceLog(models.Model):
    ACTION_CHOICES = (
        ("created", "Created"),
        ("updated", "Updated"),
        ("cancelled", "Cancelled"),
    )

    pi = models.ForeignKey(
        'SAPProformaInvoice', related_name='logs', on_delete=models.CASCADE
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='pi_logs',
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)

    location_lat = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True
    )
    location_lng = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True
    )
    network_label = models.CharField(
        max_length=100, blank=True
    )
    device_type = models.CharField(max_length=20, blank=True)
    device_os = models.CharField(max_length=100, blank=True)
    device_browser = models.CharField(max_length=100, blank=True)

    device = models.ForeignKey(
        Device,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='pi_logs',
    )

    action = models.CharField(max_length=20, choices=ACTION_CHOICES, default="created")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.pi.pi_number} - {self.action} by {self.user or 'Anonymous'}"


class OpenSalesOrder(models.Model):
    # Mapping to Excel Columns
    document_no = models.CharField(max_length=50)               # "Document"
    posting_date = models.DateField(null=True, blank=True)      # "Posting Date"
    bp_reference = models.CharField(max_length=100, blank=True, null=True) # "BP Reference"
    customer_code = models.CharField(max_length=50, blank=True, null=True) # "Customer/Supplier Code"
    customer_name = models.CharField(max_length=255)            # "Customer/Supplier Name"
    item_no = models.CharField(max_length=50)                   # "Item No."
    description = models.CharField(max_length=255)              # "Item/Service Description"
    manufacturer = models.CharField(max_length=100, blank=True, null=True) # "Manufacturer"
    
    # Numeric Data
    quantity = models.FloatField(default=0.0)                   # "Quantity" (Total SO)
    row_total = models.FloatField(default=0.0)                  # "Row Total"
    open_qty = models.FloatField(default=0.0)                   # "Remaining" (Open Qty)
    total_available = models.FloatField(default=0.0)            # "Total avail"
    
    dip_stock = models.FloatField(default=0.0) 
    
    salesman_name = models.CharField(max_length=100, blank=True, null=True) # "Sales Employee"
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.document_no} - {self.customer_name}"

    class Meta:
        indexes = [
            models.Index(fields=['posting_date']),
            models.Index(fields=['salesman_name']),
            models.Index(fields=['manufacturer']),
        ]


from django.db import models
from django.contrib.auth.models import User
import uuid

class TrustedDevice(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    device_token = models.CharField(max_length=64, unique=True)
    device_name = models.CharField(max_length=100)
    user_agent = models.TextField(blank=True, null=True)
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    # ✅ Add this field
    is_approved = models.BooleanField(default=False) 

    def __str__(self):
        status = "✅" if self.is_approved else "⏳"
        return f"{status} {self.user.username} - {self.device_name}"


class ProposedQuantity(models.Model):
    """Store proposed quantities for purchase stock requirement planning."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='proposed_quantities')
    item_code = models.CharField(max_length=50, db_index=True)
    proposed_qty = models.DecimalField(max_digits=12, decimal_places=2, default=0.0)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        unique_together = [['user', 'item_code']]
        indexes = [
            models.Index(fields=['user', 'item_code']),
        ]
    
    def __str__(self):
        return f"{self.user.username} - {self.item_code}: {self.proposed_qty}"


class HistoricalSalesLine(models.Model):
    """Historical sales data (2020-2023) from Excel/CSV upload."""
    DOC_TYPE_CHOICES = [
        ('Invoice', 'Invoice'),
        ('Credit Memo', 'Credit Memo'),
    ]

    document_type = models.CharField(max_length=20, choices=DOC_TYPE_CHOICES)
    document_type_code = models.CharField(max_length=20, blank=True, null=True)
    document_number = models.CharField(max_length=100, db_index=True)
    posting_date = models.DateField(db_index=True)

    customer = models.ForeignKey(
        'Customer',
        on_delete=models.CASCADE,
        related_name='historical_sales_lines',
    )
    customer_code = models.CharField(max_length=100, blank=True, null=True)
    customer_name = models.CharField(max_length=255, blank=True, null=True)

    sales_employee = models.CharField(max_length=255, blank=True, null=True)

    item = models.ForeignKey(
        'Items',
        on_delete=models.CASCADE,
        related_name='historical_sales_lines',
    )
    item_code = models.CharField(max_length=100, blank=True, null=True)
    item_description = models.CharField(max_length=500, blank=True, null=True)
    item_manufacturer = models.CharField(max_length=255, blank=True, null=True)

    quantity = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    net_sales = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    gross_profit = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['document_type', 'document_number']),
            models.Index(fields=['posting_date']),
            models.Index(fields=['sales_employee']),
        ]

    def __str__(self):
        return f"{self.document_type} {self.document_number} - {self.customer_name or self.customer.customer_name}"

# ---------------------------------------------------------------------------
# Item catalog media: one photo + one datasheet per stock item, kept in their own table so the shared Items table
# (rewritten by the stock sync) is never touched.
# ---------------------------------------------------------------------------
import secrets as _secrets
from .item_media_storage import get_item_media_storage


def item_photo_upload_to(instance, filename):
    return f'photos/{_secrets.token_hex(8)}.jpg'


def item_datasheet_upload_to(instance, filename):
    return f'datasheets/{_secrets.token_hex(8)}.jpg'


class ItemMedia(models.Model):
    item = models.OneToOneField(Items, on_delete=models.CASCADE, related_name='media')
    photo = models.ImageField(upload_to=item_photo_upload_to, storage=get_item_media_storage, blank=True, null=True)
    datasheet = models.FileField(upload_to=item_datasheet_upload_to, storage=get_item_media_storage, blank=True, null=True)   # always a JPEG
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Media for {self.item.item_code}'


class ItemSyncStatus(models.Model):
    """When the stock sync (import_items2) last saw this item in the stock app's API.

    Kept in its own table so the shared Items table is untouched. Every item the API lists in a run gets that run's
    timestamp; an item missing from the latest run (or never listed, e.g. created by an upload) is shown as Inactive.
    Nothing is deleted: the item and all its history stay, and it turns Active again when the stock app lists it again.
    """
    item = models.OneToOneField(Items, on_delete=models.CASCADE, related_name='sync_status')
    last_seen_at = models.DateTimeField(db_index=True)

    def __str__(self):
        return f'{self.item.item_code} seen {self.last_seen_at:%Y-%m-%d %H:%M}'


class AlabamaCatalogBrand(models.Model):
    """A brand shown to Alabama users on the Item Catalog (/items/catalog/). Managed in the admin site.

    While no active row exists Alabama falls back to settings.ALABAMA_CATALOG_BRANDS (empty = every brand). Only the
    catalog reads this table; quotation / sales-order brand lists are not affected.
    """
    brand = models.CharField(max_length=100, unique=True, help_text='Must match the item brand exactly (pick it from the list).')
    is_active = models.BooleanField(default=True, help_text='Untick to hide the brand from Alabama without deleting it.')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['brand']
        verbose_name = 'Alabama catalog brand'
        verbose_name_plural = 'Alabama catalog brands'

    def __str__(self):
        return self.brand


class ItemBudget(models.Model):
    """Proposed budgets of one item for one year (Item Monthly Sales, edited by admins): quantity, sales amount
    and average unit selling price. Each is optional and edited on its own tab.

    Stored by item code in its own table, so syncing items or invoices never touches it.
    """
    item_code = models.CharField(max_length=100)
    year = models.PositiveSmallIntegerField()
    qty = models.PositiveIntegerField(null=True, blank=True)
    amount = models.PositiveBigIntegerField(null=True, blank=True)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['item_code', 'year'], name='uniq_item_budget_item_year')]

    def __str__(self):
        return f'{self.item_code} {self.year}: qty {self.qty}, amount {self.amount}, price {self.unit_price}'


class ItemAveragePrice(models.Model):
    """Budget selling price typed by an admin on the Item Average Sales page. Without a row the page uses the
    current year's average selling price. Separate from ItemBudget: Item Monthly Sales is not affected.
    """
    item_code = models.CharField(max_length=100)
    year = models.PositiveSmallIntegerField()
    price = models.DecimalField(max_digits=12, decimal_places=2)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['item_code', 'year'], name='uniq_item_avg_price_item_year')]

    def __str__(self):
        return f'{self.item_code} {self.year}: {self.price}'


class ItemAverageCost(models.Model):
    """Budget purchase cost typed by an admin on the Item Average Sales page. Without a row the page uses the
    current Item Master cost. SAP data and the Item Master are not changed.
    """
    item_code = models.CharField(max_length=100)
    year = models.PositiveSmallIntegerField()
    cost = models.DecimalField(max_digits=12, decimal_places=2)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['item_code', 'year'], name='uniq_item_avg_cost_item_year')]

    def __str__(self):
        return f'{self.item_code} {self.year}: {self.cost}'


class ItemAverageQty(models.Model):
    """Avg Qty typed by an admin on the Item Average Sales page, used for the budget year. Without a row the
    pages use the 3-year average sold qty. A company-wide figure: it is not applied to filtered sales.
    """
    item_code = models.CharField(max_length=100)
    year = models.PositiveSmallIntegerField()
    qty = models.DecimalField(max_digits=14, decimal_places=2)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['item_code', 'year'], name='uniq_item_avg_qty_item_year')]

    def __str__(self):
        return f'{self.item_code} {self.year}: {self.qty}'


class ItemPlanPercent(models.Model):
    """A percentage an admin added, on the 2027 tab of Item Monthly Sales, to the Last Month Avg Selling Price of
    an item. Used by that tab only (its price, sales budgets and downloads); no other page reads it.
    """
    item_code = models.CharField(max_length=100)
    year = models.PositiveSmallIntegerField()
    percent = models.DecimalField(max_digits=12, decimal_places=6)   # 6: two percentages combined stay exact
    # what the percentage is added to: 'cost' = Purchase Cost of the year; 'price' = the selling price (older rows)
    basis = models.CharField(max_length=5, default='price')
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['item_code', 'year'], name='uniq_item_plan_percent_item_year')]

    def __str__(self):
        return f'{self.item_code} {self.year}: {self.percent}%'


class ItemPlanPercentLog(models.Model):
    """What each Apply / Reset on the 2027 tab changed, one row per item, so the last change can be undone.
    A row is closed (undone) when it was undone, or when a price was typed for the item afterwards.
    """
    batch = models.CharField(max_length=32)
    item_code = models.CharField(max_length=100)
    year = models.PositiveSmallIntegerField()
    old_percent = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    new_percent = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    old_basis = models.CharField(max_length=5, default='price')
    new_basis = models.CharField(max_length=5, default='price')
    action = models.CharField(max_length=60)
    undone = models.BooleanField(default=False)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['year', 'item_code'], name='plan_pct_log_year_item')]

    def __str__(self):
        return f'{self.item_code} {self.year}: {self.action}'


class ItemClosingStock(models.Model):
    """Closing stock of an item at the end of a year, typed by an admin on the 2027 tab of Item Monthly Sales.
    Without a row nothing was entered. A company-wide figure: the store / salesman filters do not change it.
    """
    item_code = models.CharField(max_length=100)
    year = models.PositiveSmallIntegerField()
    qty = models.DecimalField(max_digits=14, decimal_places=2)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['item_code', 'year'], name='uniq_item_closing_stock_item_year')]

    def __str__(self):
        return f'{self.item_code} {self.year}: {self.qty}'
