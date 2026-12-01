class DocumentError(Exception):
    """Only fixed messages and trusted resource/field identifiers belong here."""

    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code = code
        self.status = status
