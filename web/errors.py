"""How a request or a job stops short; shared by the web modules."""


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class NeedsRetry(Exception):
    """A job stops and waits for the person, without the platform sign-in being dropped."""
