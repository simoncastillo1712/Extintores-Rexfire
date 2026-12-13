"""Backend de correo de Django que envía por la API HTTPS de Resend.

Railway bloquea SMTP (587/465) en planes sin Pro, así que no se puede usar Gmail.
Configuración (variables de entorno): RESEND_API_KEY y DEFAULT_FROM_EMAIL
(el remitente debe pertenecer a un dominio verificado en Resend).
"""
import requests
from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

RESEND_URL = 'https://api.resend.com/emails'


class ResendEmailBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        enviados = 0
        for msg in email_messages:
            payload = {
                'from': msg.from_email or settings.DEFAULT_FROM_EMAIL,
                'to': list(msg.to),
                'subject': msg.subject,
                'text': msg.body,
            }
            # Versión HTML (EmailMultiAlternatives); el texto plano va como respaldo
            for contenido, mimetype in getattr(msg, 'alternatives', []):
                if mimetype == 'text/html':
                    payload['html'] = contenido
            if msg.cc:
                payload['cc'] = list(msg.cc)
            if msg.bcc:
                payload['bcc'] = list(msg.bcc)
            try:
                r = requests.post(
                    RESEND_URL,
                    json=payload,
                    headers={'Authorization': f'Bearer {settings.RESEND_API_KEY}'},
                    timeout=10,
                )
                r.raise_for_status()
                enviados += 1
            except requests.RequestException:
                if not self.fail_silently:
                    raise
        return enviados
