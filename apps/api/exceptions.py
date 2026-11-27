from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler

from apps.core.exceptions import BusinessError, PermissionDenied


def api_exception_handler(exc, context):
    if isinstance(exc, PermissionDenied):
        return Response({"error": {"code": exc.code, "message": exc.message}}, status=status.HTTP_403_FORBIDDEN)
    if isinstance(exc, BusinessError):
        return Response({"error": {"code": exc.code, "message": exc.message, **({"data": exc.data} if exc.data else {})}},
                        status=status.HTTP_422_UNPROCESSABLE_ENTITY)
    response = exception_handler(exc, context)
    if response is not None and isinstance(response.data, dict) and "error" not in response.data:
        detail = response.data.get("detail")
        response.data = {"error": {"code": getattr(exc, "default_code", "error"),
                                   "message": str(detail) if detail else "Validation failed",
                                   **({} if detail else {"fields": response.data})}}
    return response
