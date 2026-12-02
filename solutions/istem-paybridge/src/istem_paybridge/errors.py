"""Domain errors. The HTTP layer maps each one to a status code."""


class PayBridgeError(Exception):
    http_status = 500
    code = "internal_error"

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.message = message
        self.details = details


class NotFound(PayBridgeError):
    http_status = 404
    code = "not_found"


class Conflict(PayBridgeError):
    http_status = 409
    code = "conflict"


class ValidationFailed(PayBridgeError):
    http_status = 422
    code = "validation_failed"


class Unauthorised(PayBridgeError):
    http_status = 401
    code = "unauthorised"


class Forbidden(PayBridgeError):
    http_status = 403
    code = "forbidden"


class SignatureInvalid(PayBridgeError):
    http_status = 401
    code = "signature_invalid"


class MappingNotApproved(PayBridgeError):
    http_status = 422
    code = "mapping_not_approved"


class InsufficientFunds(PayBridgeError):
    http_status = 422
    code = "insufficient_funds"


class IstemUnavailable(PayBridgeError):
    """Network failure, timeout or 5xx from I-STEM. Safe to retry."""

    http_status = 502
    code = "istem_unavailable"


class IstemRejected(PayBridgeError):
    """I-STEM answered with a 4xx other than 401. Retrying will not help."""

    http_status = 502
    code = "istem_rejected"


class IstemAuthError(PayBridgeError):
    http_status = 502
    code = "istem_auth_failed"
