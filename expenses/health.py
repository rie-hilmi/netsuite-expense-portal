from django.db import connection
from django.http import JsonResponse


def healthz(request):
    """Liveness/readiness check for the hosting platform: the app runs and the database answers."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:  # noqa: BLE001
        return JsonResponse({"status": "error", "database": "unreachable"}, status=503)
    return JsonResponse({"status": "ok"})
