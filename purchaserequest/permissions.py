def is_approver(user):
    """Admins: the same rule the other modules use (superuser, staff or the Admin role)."""
    if not user.is_authenticated:
        return False
    if user.is_superuser or user.is_staff:
        return True
    role = getattr(user, 'role', None)
    return role is not None and role.role == 'Admin'
