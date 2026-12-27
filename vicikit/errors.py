"""Exception hierarchy shared by every backend."""


class VicidialError(Exception):
    """Base class for all framework errors."""


class ConfigError(VicidialError):
    """Bad or missing configuration (including missing credential env vars)."""


class PrivateFileError(VicidialError):
    """A file that must be readable by its owner only could not be made so."""


class NotSupported(VicidialError):
    """The selected backend cannot perform this operation.

    Raised instead of guessing, e.g. pausing an agent through the admin UI.
    """

    def __init__(self, backend: str, operation: str, hint: str = ""):
        self.backend = backend
        self.operation = operation
        msg = f"{backend} backend does not support '{operation}'"
        if hint:
            msg += f": {hint}"
        super().__init__(msg)


class ApiError(VicidialError):
    """VICIdial answered with an ``ERROR:`` line.

    Attributes mirror the documented response shape
    ``ERROR: <function> <MESSAGE> - <detail|detail>``.
    """

    def __init__(self, function: str, message: str, details=None, raw: str = ""):
        self.function = function
        self.message = message
        self.details = details or []
        self.raw = raw
        super().__init__(f"{function}: {message}" + (f" ({'|'.join(self.details)})" if self.details else ""))

    @property
    def is_permission_error(self) -> bool:
        return "PERMISSION" in self.message or "API ACCESS" in self.message

    @property
    def is_not_found(self) -> bool:
        return any(k in self.message for k in ("NOT FOUND", "NO MATCHES", "DOES NOT EXIST", "NO RECORDS", "NO RECORDINGS", "NO LEADS", "NO LOGGED IN",
                                                "NOT LOGGED IN", "NO VIEWABLE"))


class TransportError(VicidialError):
    """Network/HTTP failure talking to the server."""


class WriteOutcomeUnknown(TransportError):
    """A write request may have reached the server, but no answer came back
    (read timeout, connection dropped mid-request). It was NOT retried, because
    a replay could apply it twice (a second lead, a second dial). Check the
    dialer state before trying again."""

    def __init__(self, function: str, msg: str):
        self.function = function
        super().__init__(msg)


class UiError(VicidialError):
    """Selenium flow failed (element missing, unexpected page, etc.).

    ``artifacts`` lists screenshot / HTML dump paths captured at failure time.
    ``repeatable`` is False when the step must not be run again, because it may already have gone through.
    """

    def __init__(self, message: str, artifacts=None, repeatable: bool = True):
        self.artifacts = artifacts or []
        self.repeatable = repeatable
        if self.artifacts:
            message += " [artifacts: " + ", ".join(self.artifacts) + "]"
        super().__init__(message)


class LoginPermissionError(VicidialError):
    """The VICIdial login chosen for a target cannot act on it.

    Raised when no configured login covers a campaign (or user group), or when
    VICIdial refuses the login. Note that VICIdial usually reports campaigns
    outside a login's user group as "DOES NOT EXIST" rather than as a
    permission error, so the router translates that for scoped logins.
    """

    def __init__(self, message: str, *, login: str = "", target: str = "", operation: str = ""):
        self.login, self.target, self.operation = login, target, operation
        super().__init__(message)
