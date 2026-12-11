"""Who counts as an Alabama admin. Kept in one place so the extra access never reaches Junaid admins or salesmen."""


def is_alabama_admin(user):
    """The Admin role of the Alabama company (so.Role)."""
    role = getattr(user, 'role', None)   # missing for users without a role
    return bool(role and role.role == 'Admin' and role.company == 'Alabama')
