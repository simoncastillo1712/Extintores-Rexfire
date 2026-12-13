"""Acceso de clientes a "Mis pedidos" mediante un enlace enviado a su correo.

No hay contraseñas: comprar no requiere identificarse, y para ver el historial
o editar datos el cliente demuestra que controla el correo registrado.
El RUT por sí solo ya NO da acceso a nada (solo sirve para ubicar la cuenta).
"""
import logging
import re

from django.contrib import messages
from django.core import signing
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.db.models import Q
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse

from .models import Cliente

logger = logging.getLogger(__name__)

SALT = 'rexfire.cliente.acceso'
VIGENCIA_ENLACE = 3600        # el enlace del correo vale 1 hora
DURACION_SESION = 4 * 3600    # la sesión del cliente dura 4 horas (equipos compartidos)
MAX_POR_IDENTIFICADOR = 3     # solicitudes por RUT/correo cada 15 minutos
MAX_GLOBAL_POR_HORA = 30      # tope de correos de acceso por hora (protege la cuota de envío)


# ─── RUT ─────────────────────────────────────────────────────────────────────
def rut_limpio(rut):
    return re.sub(r'[^0-9kK]', '', rut or '').upper()


def rut_valido(rut):
    """Valida largo y dígito verificador (módulo 11)."""
    limpio = rut_limpio(rut)
    if len(limpio) < 8 or not limpio[:-1].isdigit():
        return False
    suma, factor = 0, 2
    for d in reversed(limpio[:-1]):
        suma += int(d) * factor
        factor = 2 if factor == 7 else factor + 1
    resto = 11 - (suma % 11)
    dv = '0' if resto == 11 else 'K' if resto == 10 else str(resto)
    return limpio[-1] == dv


def rut_formateado(rut):
    limpio = rut_limpio(rut)
    cuerpo, dv = limpio[:-1], limpio[-1]
    return f"{int(cuerpo):,}".replace(',', '.') + f"-{dv}"


def rut_variantes(rut):
    """Formas en que puede estar guardado el mismo RUT (con/sin puntos, k/K)."""
    limpio = rut_limpio(rut)
    if len(limpio) < 2:
        return [rut]
    cuerpo, dv = limpio[:-1], limpio[-1]
    con_puntos = rut_formateado(limpio).rsplit('-', 1)[0]
    variantes = set()
    for d in {dv, dv.lower()}:
        variantes.update({f'{cuerpo}-{d}', f'{con_puntos}-{d}', f'{cuerpo}{d}'})
    variantes.add((rut or '').strip())
    return list(variantes)


def buscar_cliente_por_rut(rut):
    return Cliente.objects.filter(rut_cliente__in=rut_variantes(rut)).first()


# ─── Límite de intentos ──────────────────────────────────────────────────────
def _contar(clave, ventana):
    cache.add(clave, 0, ventana)
    try:
        return cache.incr(clave)
    except ValueError:
        cache.set(clave, 1, ventana)
        return 1


# ─── Enlace firmado ──────────────────────────────────────────────────────────
def generar_token(cliente):
    return signing.dumps({'c': cliente.id_cliente}, salt=SALT)


def cliente_desde_token(token):
    try:
        datos = signing.loads(token, salt=SALT, max_age=VIGENCIA_ENLACE)
    except signing.BadSignature:  # incluye enlace vencido
        return None
    return Cliente.objects.filter(pk=datos.get('c')).first()


def enviar_enlace(request, cliente):
    protocolo = 'https' if request.is_secure() else 'http'
    dominio = request.get_host()
    enlace = f"{protocolo}://{dominio}{reverse('cliente_entrar', args=[generar_token(cliente)])}"
    ctx = {
        'nombre': cliente.razon_social,
        'enlace': enlace,
        'protocol': protocolo,
        'domain': dominio,
        'titulo': 'Accede a tus pedidos',
        'mensaje': 'Pulsa el botón para entrar a tu historial de compras y a tus datos en Extintores REXFIRE.',
        'boton': 'Ver mis pedidos',
        'aviso': 'Si no pediste este acceso, ignora este correo: nadie puede entrar sin este enlace.',
    }
    msg = EmailMultiAlternatives(
        'Tu acceso a Extintores REXFIRE',
        render_to_string('auth/password_reset_email.txt', ctx),
        None,
        [cliente.email],
    )
    msg.attach_alternative(render_to_string('auth/password_reset_email.html', ctx), 'text/html')
    try:
        msg.send()
    except Exception:
        # No se le muestra al visitante (no revelar si la cuenta existe); queda en los logs
        logger.exception('No se pudo enviar el enlace de acceso al cliente %s', cliente.id_cliente)


# ─── Vistas ──────────────────────────────────────────────────────────────────
def cliente_login(request):
    """"Mis pedidos": pide correo o RUT y envía el enlace. Responde siempre igual."""
    if request.method == 'POST':
        ident = request.POST.get('identificador', '').strip()
        if ident:
            clave = f'acceso-cliente:{ident.lower()}'
            if (_contar(clave, 900) <= MAX_POR_IDENTIFICADOR
                    and _contar('acceso-cliente:global', 3600) <= MAX_GLOBAL_POR_HORA):
                coincidencias = Cliente.objects.filter(
                    Q(email__iexact=ident) | Q(rut_cliente__in=rut_variantes(ident))
                )[:5]
                for cliente in coincidencias:
                    if cliente.email:
                        enviar_enlace(request, cliente)
        return redirect('cliente_acceso_enviado')
    return render(request, 'clientes/cliente_login.html')


def cliente_acceso_enviado(request):
    return render(request, 'clientes/acceso_enviado.html')


def cliente_entrar(request, token):
    cliente = cliente_desde_token(token)
    if cliente is None:
        messages.error(request, 'El enlace no es válido o ya venció. Solicita uno nuevo.')
        return redirect('cliente_login')
    request.session.cycle_key()
    request.session['cliente_id'] = cliente.id_cliente
    request.session['cliente_nombre'] = cliente.razon_social
    request.session.set_expiry(DURACION_SESION)
    return redirect('historial_compras')
