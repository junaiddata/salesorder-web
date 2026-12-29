"""Internal purchase requests: "we need this item, this many, and the required date".

No vendor, price or tax (those are decided when the purchase is made) and no SAP connection.
"""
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


class PurchaseRequest(models.Model):
    DRAFT = 'draft'
    SUBMITTED = 'submitted'
    APPROVED = 'approved'
    REJECTED = 'rejected'
    ORDERED = 'ordered'
    STATUS_CHOICES = [
        (DRAFT, 'Draft'),
        (SUBMITTED, 'Submitted'),
        (APPROVED, 'Approved'),
        (REJECTED, 'Rejected'),
        (ORDERED, 'Ordered'),
    ]
    EDITABLE_STATUSES = (DRAFT, REJECTED)

    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='purchase_requests',
                                     verbose_name='requester')
    # Empty only on requests made before these fields existed; the form requires both.
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, blank=True, null=True, related_name='+')
    department = models.ForeignKey(Department, on_delete=models.PROTECT, blank=True, null=True, related_name='+')
    needed_by = models.DateField('required date')
    remarks = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    submitted_at = models.DateTimeField(blank=True, null=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, blank=True, null=True,
                                   related_name='purchase_requests_decided')
    decided_at = models.DateTimeField(blank=True, null=True)
    reject_reason = models.TextField(blank=True)
    sap_number = models.CharField('SAP number', max_length=50, blank=True)
    ordered_at = models.DateTimeField(blank=True, null=True)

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

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f'{self.label} x {self.quantity}'

    @property
    def label(self):
        """How the line is named in messages: a new item has no code."""
        return self.item_code or self.description

    @property
    def details(self):
        """Brand and model of a new item, as one line of text."""
        parts = [('Brand', self.brand), ('Model', self.model_number)]
        return ', '.join(f'{name}: {value}' for name, value in parts if value)
