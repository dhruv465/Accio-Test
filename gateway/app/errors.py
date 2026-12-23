"""Errors in the shape the OpenAI SDK expects: {"error": {message, type, code}}."""


class GatewayError(Exception):
    def __init__(self, status: int, message: str, type_: str, code: str):
        super().__init__(message)
        self.status = status
        self.headers: dict[str, str] = {}
        self.body = {"error": {"message": message, "type": type_, "param": None, "code": code}}


def bad_request(message: str, code: str = "invalid_request") -> GatewayError:
    return GatewayError(400, message, "invalid_request_error", code)


def invalid_key() -> GatewayError:
    return GatewayError(
        401, "Missing or invalid API key.", "authentication_error", "invalid_api_key"
    )


def all_providers_failed() -> GatewayError:
    return GatewayError(
        502, "Every available provider failed.", "upstream_error", "all_providers_failed"
    )
