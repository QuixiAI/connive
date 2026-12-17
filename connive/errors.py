"""Only operator-safe diagnostics cross the command boundary."""


class ConniveError(Exception):
    def __init__(self, check: str, message: str):
        self.check = check
        super().__init__(message)
