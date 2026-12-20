from django.conf import settings


def contact(request):
    return {"contact_enabled": settings.CONTACT_ENABLED}
