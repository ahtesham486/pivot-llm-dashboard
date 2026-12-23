class AppError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, **details):
        self.code, self.message, self.status, self.details = code, message, status, details


class ScrapeError(AppError):
    def __init__(self, message="Public data provider is unavailable", **details):
        super().__init__("SCRAPE_ERROR", message, 502, **details)
