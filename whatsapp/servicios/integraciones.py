"""Qué integraciones corren de verdad y cuáles están simuladas.

INTEGRATIONS_MOCK=true simula WhatsApp y Google Maps. Si es false, cada servicio se activa solo
cuando tiene sus claves; si faltan, ese servicio sigue simulado y el panel lo muestra.

El asistente IA es la excepción: usa el LLM real siempre que haya GEMINI_API_KEY u OPENAI_API_KEY,
aunque INTEGRATIONS_MOCK=true, para que el simulador del panel converse con un LLM de verdad.
Con IA_MOCK=true se fuerza el asistente por reglas.
"""

from django.conf import settings

CLAVES = {
    'whatsapp': ('WHATSAPP_TOKEN', 'WHATSAPP_PHONE_NUMBER_ID', 'WHATSAPP_VERIFY_TOKEN', 'WHATSAPP_APP_SECRET'),
    'ia': ('GEMINI_API_KEY', 'OPENAI_API_KEY'),  # Basta con una de las dos.
    'google_maps': ('GOOGLE_MAPS_API_KEY',),
}


def claves_faltantes(servicio):
    faltan = [name for name in CLAVES[servicio] if not getattr(settings, name, '')]
    if servicio == 'ia':
        return faltan[:1] if len(faltan) == len(CLAVES['ia']) else []
    return faltan


def simulado(servicio):
    if servicio == 'ia':
        return settings.IA_MOCK or bool(claves_faltantes(servicio))
    return settings.INTEGRATIONS_MOCK or bool(claves_faltantes(servicio))


def estado():
    return {
        'modo_global_simulado': settings.INTEGRATIONS_MOCK,
        'servicios': {
            servicio: {'simulado': simulado(servicio), 'claves_faltantes': claves_faltantes(servicio)}
            for servicio in CLAVES
        },
    }
