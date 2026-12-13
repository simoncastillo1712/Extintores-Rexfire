"""Cliente mínimo de la API de Flow (https://www.flow.cl/docs/api.html).

Cada petición se firma con HMAC-SHA256: se ordenan los parámetros por nombre,
se concatenan como nombre+valor y se firma con la secret key (parámetro `s`).
"""
import hashlib
import hmac

import requests
from django.conf import settings

TIMEOUT = 20

# Estados de pago que devuelve Flow en payment/getStatus
PENDIENTE, PAGADO, RECHAZADO, ANULADO = 1, 2, 3, 4


class FlowError(Exception):
    pass


def habilitado():
    return bool(settings.FLOW_API_KEY and settings.FLOW_SECRET_KEY)


def _firmar(params):
    cadena = ''.join(f'{k}{params[k]}' for k in sorted(params))
    return hmac.new(
        settings.FLOW_SECRET_KEY.encode('utf-8'), cadena.encode('utf-8'), hashlib.sha256
    ).hexdigest()


def _llamar(metodo, ruta, params):
    params = {**params, 'apiKey': settings.FLOW_API_KEY}
    params['s'] = _firmar(params)
    url = f'{settings.FLOW_BASE_URL}{ruta}'
    try:
        if metodo == 'GET':
            resp = requests.get(url, params=params, timeout=TIMEOUT)
        else:
            resp = requests.post(url, data=params, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise FlowError(f'No se pudo contactar a Flow: {exc}') from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code != 200:
        raise FlowError(f"Flow respondió {resp.status_code}: {data.get('message', resp.text[:200])}")
    return data


def crear_pago(*, orden, asunto, monto, email, url_confirmacion, url_retorno):
    """Crea la orden de pago y devuelve (url_de_pago, token, flow_order)."""
    data = _llamar('POST', '/payment/create', {
        'commerceOrder': orden,
        'subject': asunto,
        'currency': 'CLP',
        'amount': int(monto),
        'email': email,
        'urlConfirmation': url_confirmacion,
        'urlReturn': url_retorno,
    })
    try:
        return f"{data['url']}?token={data['token']}", data['token'], data.get('flowOrder')
    except KeyError as exc:
        raise FlowError(f'Respuesta inesperada de Flow: {data}') from exc


def estado_pago(token):
    """Consulta a Flow el estado real de un pago (nunca confiar en lo que llega al navegador)."""
    return _llamar('GET', '/payment/getStatus', {'token': token})
