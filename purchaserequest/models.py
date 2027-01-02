"""Internal purchase requests: "we need this item, this many, and the required date".

No vendor, price or tax (those are decided when the purchase is made) and no SAP connection.
The requester may note the expected payment terms (advance and/or PDC).
"""
from decimal import Decimal

from django.conf import settings
from django.db import models


class Choice(models.Model):
    """A dropdown value managed in the admin site. Untick "active" to stop offering it."""
    name = models.CharField(max_length=100, unique=True)
    is_active = models.BooleanField('active', default=True)

    class Meta:
        abstract = True
        ordering = ['name']

    def __str__(self):
        return self.name


class Branch(Choice):
    class Meta(Choice.Meta):
        verbose_name_plural = 'branches'


class Department(Choice):
    pass


class ApprovalLevel(models.Model):
    """One step of the approval chain, in order of "number". Any one of its approvers is enough."""
    number = models.PositiveSmallIntegerField('order', unique=True)
    name = models.CharField(max_length=100)
    approvers = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name='approval_levels')

    class Meta:
        ordering = ['number']

    def __str__(self):
        return self.name


class Purchaser(models.Model):
    """Who prices and confirms the Local or the Import items. Any one of the users is enough."""
    source = models.CharField('local / import', max_length=10, choices=[('local', 'Local'), ('import', 'Import')],
                              unique=True)
    users = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name='purchaser_groups')

    class Meta:
        ordering = ['-source']    # Local first

    def __str__(self):
        return f'{self.get_source_display()} purchaser'


class PurchaseRequest(models.Model):
    DRAFT = 'draft'
    PRICING = 'pricing'          # with the purchaser(s), for prices
    PRICED = 'priced'            # back with the requester
    CONFIRMING = 'confirming'    # with the purchaser(s), before the approvals
    SUBMITTED = 'submitted'
    APPROVED = 'approved'
    REJECTED = 'rejected'
    ORDERED = 'ordered'
    STATUS_CHOICES = [
        (DRAFT, 'Draft'),
        (PRICING, 'Price check'),
        (PRICED, 'Price given'),
        (CONFIRMING, 'Purchaser confirmation'),
        (SUBMITTED, 'Submitted'),
        (APPROVED, 'Approved'),
        (REJECTED, 'Rejected'),
        (ORDERED, 'Ordered'),
    ]
    # What the requester may still do. Approved and ordered requests are locked.
    PURCHASER_STATUSES = (PRICING, CONFIRMING)
    EDITABLE_STATUSES = (DRAFT, PRICING, CONFIRMING, SUBMITTED, REJECTED)
    DELETABLE_STATUSES = (DRAFT, PRICING, PRICED, CONFIRMING, SUBMITTED)

    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='purchase_requests',
                                     verbose_name='requester')
    # Empty only on requests made before these fields existed; the form requires both.
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, blank=True, null=True, related_name='+')
    department = models.ForeignKey(Department, on_delete=models.PROTECT, blank=True, null=True, related_name='+')
    needed_by = models.DateField('required date')
    remarks = models.TextField(blank=True)
    # Payment terms are optional; a ticked one always has its description.
    advance = models.BooleanField(default=False)
    advance_note = models.CharField('advance description', max_length=200, blank=True)
    pdc = models.BooleanField('PDC', default=False)
    pdc_note = models.CharField('PDC description', max_length=200, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    submitted_at = models.DateTimeField(blank=True, null=True)
    # The level a submitted request is waiting for; empty in every other status.
    level = models.ForeignKey(ApprovalLevel, on_delete=models.PROTECT, blank=True, null=True, related_name='+',
                              verbose_name='waiting for')
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, blank=True, null=True,
                                   related_name='purchase_requests_decided')
    decided_at = models.DateTimeField(blank=True, null=True)
    reject_reason = models.TextField(blank=True)
    sap_number = models.CharField('SAP number', max_length=50, blank=True)
    ordered_at = models.DateTimeField(blank=True, null=True)
    # Something happened that the requester has not opened yet (prices, sent back, approved, rejected).
    requester_notice = models.BooleanField('not yet seen by requester', default=False)

    class Meta:
        ordering = ['-id']

    def __str__(self):
        return self.number

    @property
    def number(self):
        """PR-<year>-<id>: built from the primary key, so two users can never get the same number."""
        if not self.pk:
            return 'New'
        return f'PR-{self.created_at.year}-{self.pk:04d}'

    PAYMENT_TERMS = (('advance', 'Advance'), ('pdc', 'PDC'))

    @property
    def payment_terms(self):
        """The ticked payment terms as (label, description) pairs."""
        return [(label, getattr(self, f'{name}_note')) for name, label in self.PAYMENT_TERMS if getattr(self, name)]

    @property
    def is_locked_by_approval(self):
        """Submitted and already approved at the first level."""
        if self.status != self.SUBMITTED or not self.level_id:
            return False
        return ApprovalLevel.objects.filter(number__lt=self.level.number).exists()

    @property
    def is_locked_by_purchaser(self):
        """A purchaser has already priced or confirmed what is now waiting."""
        return (self.status in (*self.PURCHASER_STATUSES, self.SUBMITTED)
                and self.lines.filter(purchaser_done=True).exists())

    @property
    def is_editable(self):
        return (self.status in self.EDITABLE_STATUSES and not self.is_locked_by_approval
                and not self.is_locked_by_purchaser)

    @property
    def is_deletable(self):
        return self.status in self.DELETABLE_STATUSES and not self.is_locked_by_approval

    @property
    def can_be_sent(self):
        """To suppliers: only once approved."""
        return self.status in (self.APPROVED, self.ORDERED)

    @property
    def status_label(self):
        if self.status == self.SUBMITTED and self.level_id:
            return f'Waiting for {self.level.name}'
        if self.status in self.PURCHASER_STATUSES:
            waiting = {line.source for line in self.lines.all() if not line.purchaser_done}
            names = ', '.join(label for value, label in PurchaseRequestItem.SOURCE_CHOICES if value in waiting)
            return f'{"Waiting for price" if self.status == self.PRICING else "Waiting for purchaser"} ({names})'
        if self.status == self.DRAFT and self.reject_reason:
            return 'Sent back'
        return self.get_status_display()

    @property
    def requester_name(self):
        return self.requested_by.get_full_name() or self.requested_by.username


class PurchaseRequestItem(models.Model):
    request = models.ForeignKey(PurchaseRequest, on_delete=models.CASCADE, related_name='lines')
    item = models.ForeignKey('so.Items', on_delete=models.SET_NULL, blank=True, null=True, related_name='+')
    # Copied from the item, so an old request still reads correctly if the item list changes.
    item_code = models.CharField(max_length=50, blank=True)    # empty for a new item
    description = models.CharField(max_length=100)
    upc = models.CharField(max_length=50, blank=True)
    # An item that is not in the item list yet: typed by the requester, never added to so.Items.
    is_new = models.BooleanField('new item', default=False)
    brand = models.CharField(max_length=100, blank=True)
    model_number = models.CharField('model / part number', max_length=100, blank=True)
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    requested_quantity = models.DecimalField(max_digits=12, decimal_places=2, help_text="What the requester asked for")

    REGULAR = 'regular'
    SPECIAL = 'special'
    ITEM_TYPE_CHOICES = [(REGULAR, 'Regular'), (SPECIAL, 'Special')]
    # Empty only on lines saved before this field existed; the form requires it.
    item_type = models.CharField(max_length=10, choices=ITEM_TYPE_CHOICES, blank=True)

    LOCAL = 'local'
    IMPORT = 'import'
    SOURCE_CHOICES = [(LOCAL, 'Local'), (IMPORT, 'Import')]
    # Empty only on lines saved before this field existed; the form requires it. Internal: not on the supplier PDF.
    source = models.CharField('local / import', max_length=10, choices=SOURCE_CHOICES, blank=True)

    # Optional note about this item, by the requester. Internal: not on the supplier PDF.
    remarks = models.CharField('item remarks', max_length=255, blank=True)

    # Set by the purchaser, in AED.
    unit_price = models.DecimalField('unit price (AED)', max_digits=12, decimal_places=2, blank=True, null=True)
    # The purchaser of this line has done the current step (price or confirmation).
    purchaser_done = models.BooleanField(default=False)

    # Optional. Picked from the SAP purchase order suppliers, or typed.
    supplier = models.CharField('supplier name', max_length=255, blank=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f'{self.label} x {self.quantity}'

    @property
    def total(self):
        return None if self.unit_price is None else (self.quantity * self.unit_price).quantize(Decimal('0.01'))

    @property
    def label(self):
        """How the line is named in messages: a new item has no code."""
        return self.item_code or self.description

    @property
    def details(self):
        """Brand and model of a new item, as one line of text."""
        parts = [('Brand', self.brand), ('Model', self.model_number)]
        return ', '.join(f'{name}: {value}' for name, value in parts if value)


class ApprovalAction(models.Model):
    """History: who approved or rejected at which level."""
    request = models.ForeignKey(PurchaseRequest, on_delete=models.CASCADE, related_name='actions')
    level_name = models.CharField('level', max_length=100)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    approved = models.BooleanField()
    # Empty for an approval level; "Priced", "Confirmed" or "Sent back" for a purchaser step.
    decision = models.CharField(max_length=20, blank=True)
    note = models.TextField(blank=True)    # reason for rejecting, or what was changed
    created_at = models.DateTimeField('date', auto_now_add=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f'{self.level_name}: {self.label.lower()}'

    @property
    def label(self):
        return self.decision or ('Approved' if self.approved else 'Rejected')

    @property
    def user_name(self):
        return self.user.get_full_name() or self.user.username


class SupplierContact(models.Model):
    """The email last used for a supplier, to fill it in next time."""
    key = models.CharField('supplier', max_length=255, unique=True)    # name in lower case
    email = models.CharField(max_length=500)

    def __str__(self):
        return self.key


class SupplierEmail(models.Model):
    """History of a request mailed to a supplier."""
    SENDING = 'sending'
    SENT = 'sent'
    FAILED = 'failed'
    STATUS_CHOICES = [(SENDING, 'Sending'), (SENT, 'Sent'), (FAILED, 'Failed')]

    request = models.ForeignKey(PurchaseRequest, on_delete=models.CASCADE, related_name='emails')
    group = models.CharField(max_length=255, blank=True)    # which lines: their supplier in lower case, or empty
    supplier = models.CharField(max_length=255)
    to = models.CharField(max_length=500)
    cc = models.CharField(max_length=500, blank=True)
    subject = models.CharField(max_length=200)
    message = models.TextField()
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=SENDING)
    error = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField('date', auto_now_add=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f'{self.supplier}: {self.to}'
