def is_admin(user):
    """Admins: the same rule the other modules use (superuser, staff or the Admin role)."""
    if not user.is_authenticated:
        return False
    if user.is_superuser or user.is_staff:
        return True
    role = getattr(user, 'role', None)
    return role is not None and role.role == 'Admin'


def approval_level_ids(user):
    """The approval levels this user is listed on (set in the admin site, whatever the user's role)."""
    return set(user.approval_levels.values_list('pk', flat=True))


def purchaser_sources(user):
    """'local' and/or 'import': what this user is the purchaser of (set in the admin site)."""
    return set(user.purchaser_groups.values_list('source', flat=True))
