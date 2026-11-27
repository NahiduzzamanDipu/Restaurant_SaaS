class BusinessError(Exception):
    """A rule violation that should be shown to the user (never a 500)."""

    code = "business_error"

    def __init__(self, message, code=None, data=None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.data = data or {}


class PermissionDenied(BusinessError):
    code = "permission_denied"


class NotAvailable(BusinessError):
    code = "not_available"


class LimitReached(BusinessError):
    code = "plan_limit_reached"
