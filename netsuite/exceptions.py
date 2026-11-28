class NetSuiteError(Exception):
    """Raised when NetSuite returns an error or cannot be reached."""

    def __init__(self, message, status_code=None, details=None):
        super().__init__(message)
        self.status_code = status_code
        self.details = details or []


class NetSuiteAuthError(NetSuiteError):
    pass
