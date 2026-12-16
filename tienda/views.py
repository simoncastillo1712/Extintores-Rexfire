from functools import wraps
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.utils import timezone
from django.db.models import Q, Max
from django.core.paginator import Paginator
from django.http import JsonResponse, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.db.models.deletion import RestrictedError
from django.db import IntegrityError
from django.conf import settings
from urllib.parse import urlencode
from datetime import timedelta
import json
import re


def admin_required(view_func):
    """Como login_required, pero ademas bloquea las cuentas de vendedor:
    esas solo pueden ver su propio perfil (Mi Perfil), no el resto del panel."""
    @wraps(view_func)
    @login_required
    def wrapped(request, *args, **kwargs):
        if hasattr(request.user, 'vendedor_perfil'):
            messages.info(request, 'Tu cuenta solo tiene acceso a tu perfil de vendedor.')
            return redirect('mi_perfil_vendedor')
        return view_func(request, *args, **kwargs)
    return wrapped


def _productos_venta_ordenados():
    """Productos para el selector de Nueva Venta, ordenados por categoría y luego por peso numérico."""
    def sort_key(p):
        cat = p.id_categoria.nombre if p.id_categoria else 'zzz'
        # Extrae el primer número del nombre (ej. "Extintor 10KG" → 10, "Recarga 1KG" → 1)
        m = re.search(r'(\d+)', p.nombre)
        peso = int(m.group(1)) if m else 9999
        return (cat, peso, p.nombre)

    qs = Producto.objects.select_related('id_categoria').exclude(nombre=DESPACHO_NOMBRE)
    return sorted(qs, key=sort_key)


# El despacho de una venta directa se guarda como una línea más (producto técnico),
# no como producto vendible: queda fuera del selector y de la base de comisión.
DESPACHO_NOMBRE = 'Despacho en Santiago'
DESPACHO_PRECIO_NETO = 6800
DESPACHO_GRATIS_DESDE = 300000


def _separar_despacho(detalles):
    """Devuelve (detalles sin despacho, detalle de despacho o None)."""
    items, despacho = [], None
    for d in detalles:
        if d.id_producto.nombre == DESPACHO_NOMBRE:
            despacho = d
        else:
            items.append(d)
    return items, despacho


def _calcular_despacho(venta, despacho_det, neto):
    """(despacho_neto, tipo). Ventas directas: lo que se agregó como línea.
    Web/chatbot (histórico): se calcula según el monto neto."""
    if venta.origen == 'directo':
        if despacho_det is None:
            return None, 'ninguno'
        if despacho_det.subtotal == 0:
            return 0, 'gratis'
        return despacho_det.subtotal, 'cobro'
    if neto >= DESPACHO_GRATIS_DESDE:
        return 0, 'gratis'
    if neto >= 50000:
        return DESPACHO_PRECIO_NETO, 'cobro'
    return None, 'sin_despacho'

from .models import FlowPago, Categoria, Producto, Cliente, Proveedor, Venta, DetalleVenta, Boleta, Factura, Vendedor, VentaVendedor, ConversacionWhatsapp, ConversacionEstado, EtiquetaProducto, ConfiguracionEtiqueta, SeguimientoCliente
from .comunas import COMUNAS_RM
from .forms import CategoriaForm, ProductoForm, ClienteForm, ProveedorForm, VendedorForm, ClientePerfilForm, CompraRapidaForm
from .acceso_cliente import buscar_cliente_por_rut, rut_formateado
from . import flow
from django.db import transaction


def _confirmar_venta(venta, cliente, vendedor_obj, neto):
    """Cierra una venta: genera boleta/factura y registra la comisión del vendedor.
    Se usa tanto para ventas directas (cierre inmediato) como para confirmar
    una cotización pendiente que el cliente aceptó."""
    if venta.tipo_documento.lower() == 'boleta':
        ultimo = Boleta.objects.aggregate(m=Max('numero_boleta'))['m'] or 0
        Boleta(id_venta=venta, numero_boleta=ultimo + 1, fecha_emision=timezone.now()).save()
    else:
        ultimo = Factura.objects.aggregate(m=Max('numero_factura'))['m'] or 0
        Factura(
            id_venta=venta,
            numero_factura=ultimo + 1,
            fecha_emision=timezone.now(),
            id_cliente=cliente,
        ).save()

    comision = round(neto * 0.20)
    VentaVendedor(
        id_venta=venta,
        id_vendedor=vendedor_obj,
        id_cliente=cliente.id_cliente if cliente else None,
        nombre_cliente=cliente.razon_social if cliente else None,
        neto=neto,
        comision=comision,
    ).save()

    if venta.estado != 'confirmada':
        venta.estado = 'confirmada'
        venta.save(update_fields=['estado'])


#####################################
# VISTAS PUBLICAS
#####################################

def inicio(request):
    CATS_EXCLUIDAS = ['Servicios', 'Accesorios']
    productos_destacados = Producto.objects.exclude(
        id_categoria__nombre__in=CATS_EXCLUIDAS
    )[:4]
    cat_q = request.GET.get('cat_q', '').strip()

    categorias_qs = Categoria.objects.all()
    if cat_q:
        categorias_qs = categorias_qs.filter(nombre__icontains=cat_q)

    categorias = categorias_qs[:10]

    contexto = {
        'productos_destacados': productos_destacados,
        'categorias': categorias,
        'cat_q': cat_q,
    }
    return render(request, 'inicio.html', contexto)

def listar_servicios(request):
    q = request.GET.get('q', '')
    servicios = Producto.objects.select_related('id_categoria').filter(
        id_categoria__nombre__in=['Servicios', 'Recargas', 'Recambios']
    ).filter(
        Q(nombre__icontains='Recarga') |
        Q(nombre__icontains='Recambio') |
        Q(nombre__icontains='Colectivero')
    )
    if q:
        servicios = servicios.filter(nombre__icontains=q)

    carrito = request.session.get('carrito', {})
    carrito_total_items = sum(int(v) for v in carrito.values())

    return render(request, 'servicios/listar.html', {
        'servicios': servicios,
        'carrito_total_items': carrito_total_items,
        'q': q,
    })


def listar_productos(request):
    q = request.GET.get('q', '')
    CATS_EXCLUIDAS = ['Servicios', 'Accesorios']
    productos = Producto.objects.select_related('id_categoria').exclude(
        id_categoria__nombre__in=CATS_EXCLUIDAS
    )
    if q:
        productos = productos.filter(
            Q(nombre__icontains=q) | Q(id_categoria__nombre__icontains=q)
        )

    carrito = request.session.get('carrito', {})
    carrito_total_items = sum(int(cantidad) for cantidad in carrito.values())

    contexto = {
        'productos': productos,
        'carrito_total_items': carrito_total_items,
        'q': q,
    }
    return render(request, 'productos/listar.html', contexto)

CATS_EXTINTORES = ['PQS (Polvo Químico Seco)', 'CO2 (Dióxido de Carbono)']
NOMBRES_SERVICIOS_REGALO = ['Instalación de extintores', 'Capacitación uso de extintores']


def _lineas_carrito(request):
    """Líneas del carrito con su precio real. Devuelve (lineas, neto, extintores_nuevos).

    Los servicios de regalo (guardados en session['carrito_regalos']) valen $0 sin importar
    el precio del catálogo, y solo mientras haya algún extintor nuevo en el carrito.
    Si el cliente agregó además el mismo servicio por su cuenta, esa unidad se cobra.
    """
    carrito = request.session.get('carrito', {})
    regalos = request.session.get('carrito_regalos', {})

    filas = []
    for pid, cantidad in carrito.items():
        try:
            producto = Producto.objects.select_related('id_categoria').get(id_producto=int(pid))
            filas.append((str(pid), producto, int(cantidad)))
        except (Producto.DoesNotExist, ValueError):
            continue

    extintores_nuevos = sum(
        cant for _, p, cant in filas
        if p.id_categoria and p.id_categoria.nombre in CATS_EXTINTORES
    )

    lineas, neto = [], 0
    for pid, producto, cant in filas:
        gratis = min(cant, int(regalos.get(pid, 0))) if extintores_nuevos > 0 else 0
        pagadas = cant - gratis
        if pagadas:
            sub = producto.precio * pagadas
            neto += sub
            lineas.append({'producto': producto, 'cantidad': pagadas, 'precio_unit': producto.precio,
                           'subtotal': sub, 'gratis': producto.precio == 0})
        if gratis:
            lineas.append({'producto': producto, 'cantidad': gratis, 'precio_unit': 0,
                           'subtotal': 0, 'gratis': True})
    return lineas, neto, extintores_nuevos


def ver_carrito(request):
    carrito = request.session.get('carrito', {})
    items, neto, _ = _lineas_carrito(request)

    iva = round(neto * 0.19)
    total_con_iva = neto + iva
    carrito_total_items = sum(int(cantidad) for cantidad in carrito.values())

    contexto = {
        'items': items,
        'total': neto,
        'iva': iva,
        'total_con_iva': total_con_iva,
        'carrito_total_items': carrito_total_items,
    }
    return render(request, 'carrito/ver.html', contexto)

@require_POST
def agregar_al_carrito(request):
    try:
        data = json.loads(request.body)
        producto_id = str(data.get('producto_id'))
        cantidad = int(data.get('cantidad', 1))
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({'ok': False, 'mensaje': 'Datos inválidos.'}, status=400)

    if cantidad < 1:
        return JsonResponse({'ok': False, 'mensaje': 'Cantidad inválida.'}, status=400)

    producto = get_object_or_404(Producto, id_producto=producto_id)

    carrito = request.session.get('carrito', {})
    cantidad_actual = int(carrito.get(producto_id, 0))
    nueva_cantidad = cantidad_actual + cantidad

    carrito[producto_id] = nueva_cantidad
    request.session['carrito'] = carrito
    request.session.modified = True

    total_items_carrito = sum(int(cantidad) for cantidad in carrito.values())

    return JsonResponse({
        'ok': True,
        'mensaje': f'{producto.nombre} agregado al carrito.',
        'cantidad_en_carrito': nueva_cantidad,
        'total_items_carrito': total_items_carrito,
    })

@require_POST
def agregar_regalos(request):
    """Concede los servicios de regalo (instalación y capacitación) por comprar extintores nuevos.

    Se valida en el servidor: solo si hay extintores nuevos en el carrito y una sola vez.
    El precio $0 lo aplica _lineas_carrito, no depende del precio del catálogo.
    """
    _, _, extintores_nuevos = _lineas_carrito(request)
    if extintores_nuevos <= 0:
        return JsonResponse({'ok': False, 'mensaje': 'No hay extintores nuevos en el carrito.'}, status=400)

    carrito = request.session.get('carrito', {})
    regalos = request.session.get('carrito_regalos', {})
    agregados = []
    for nombre in NOMBRES_SERVICIOS_REGALO:
        producto = Producto.objects.filter(nombre=nombre).first()
        if producto is None:
            continue
        pid = str(producto.id_producto)
        if int(regalos.get(pid, 0)) >= 1:
            continue  # ya concedido
        regalos[pid] = 1
        carrito[pid] = int(carrito.get(pid, 0)) + 1
        agregados.append(nombre)
    request.session['carrito'] = carrito
    request.session['carrito_regalos'] = regalos
    request.session.modified = True
    return JsonResponse({'ok': True, 'agregados': agregados})

@require_POST
def eliminar_del_carrito(request, id):
    carrito = request.session.get('carrito', {})
    producto_id = str(id)

    if producto_id in carrito:
        del carrito[producto_id]
        request.session['carrito'] = carrito
        request.session.get('carrito_regalos', {}).pop(producto_id, None)
        request.session.modified = True

    return redirect('ver_carrito')

@require_POST
def vaciar_carrito(request):
    request.session['carrito'] = {}
    request.session['carrito_regalos'] = {}
    request.session.modified = True
    return redirect('ver_carrito')


#####################################
# AUTENTICACION
#####################################

def login_view(request):
    
    if request.method == 'POST':
        username = request.POST.get('username')
        password = request.POST.get('password')
        user = authenticate(request, username=username, password=password)
        
        if user is not None:
            login(request,user)
            return redirect('inicio')
        
    return render(request, 'auth/login.html')

def logout_view(request):
    logout(request)
    return redirect('inicio')

#####################################
#  GESTION DE LAS CATEGORIAS
#####################################

@admin_required
def listar_categorias(request):
    q = request.GET.get('q', '')
    if q:
        categorias = Categoria.objects.filter(
            Q(nombre__icontains=q) | Q(descripcion__icontains=q)
        )
    else:
        categorias = Categoria.objects.all()
    contexto = {
        'categorias': categorias,
        'q': q
    }
    return render(request, 'categorias/listar.html', contexto)

@admin_required
def crear_categoria(request):
    if request.method == 'POST':
        form = CategoriaForm(request.POST)
        
        if form.is_valid():
            categoria = form.save()
            messages.success(request, f'Categoría "{categoria.nombre}" creada correctamente.')
            return redirect('listar_categorias')
    else:
        form = CategoriaForm()
    
    contexto = {
        'form':form
    }
    
    return render(request, 'categorias/form.html', contexto)

@admin_required
def editar_categoria(request, id):
    categoria = get_object_or_404(Categoria, id_categoria=id)
    
    if request.method == 'POST':
        form = CategoriaForm(request.POST, instance=categoria)
        
        if form.is_valid():
            categoria = form.save()
            messages.success(request, f'Categoría "{categoria.nombre}" actualizada correctamente.')
            return redirect('listar_categorias')
    else:
        form = CategoriaForm(instance=categoria)
    
    contexto = {
        'form':form
    }
    
    return render(request, 'categorias/form.html', contexto)
    
    
@admin_required
@require_POST
def eliminar_categoria(request, id):
    categoria = get_object_or_404(Categoria, id_categoria=id)
    try:
        categoria.delete()
        messages.success(request, f'Categoría "{categoria.nombre}" eliminada correctamente.')
    except IntegrityError:
        messages.error(
            request,
            f'No se puede eliminar la categoría "{categoria.nombre}" porque tiene productos asociados.'
        )
    except Exception:
        messages.error(request, 'Ocurrió un error inesperado al intentar eliminar la categoría.')
    return redirect('listar_categorias')
  
#####################################
#  GESTION DE PRODUCTOS
#####################################

@admin_required
def listar_productos_admin(request):
    q = request.GET.get('q', '')
    productos = Producto.objects.select_related('id_categoria')
    if q:
        productos = productos.filter(
            Q(nombre__icontains=q) | Q(id_categoria__nombre__icontains=q)
        )
    else:
        productos = productos.all()
    contexto = {
        'productos': productos,
        'q': q
    }
    return render(request, 'productos/listar_admin.html', contexto)

@admin_required
def crear_producto(request):
    if request.method == 'POST':
        form = ProductoForm(request.POST, request.FILES)
        if form.is_valid():
            producto = form.save()
            messages.success(request, f'Producto "{producto.nombre}" creado correctamente.')
            return redirect('listar_productos_admin')
    else:
        form = ProductoForm()
    return render(request, 'productos/form.html', {'form': form})


@admin_required
def editar_producto(request, id):
    producto = get_object_or_404(Producto, id_producto=id)
    if request.method == 'POST':
        form = ProductoForm(request.POST, request.FILES, instance=producto)
        if form.is_valid():
            producto = form.save()
            messages.success(request, f'Producto "{producto.nombre}" actualizado correctamente.')
            return redirect('listar_productos_admin')
    else:
        form = ProductoForm(instance=producto)
    return render(request, 'productos/form.html', {'form': form, 'producto': producto})


@admin_required
@require_POST
def eliminar_producto(request, id):
    producto = get_object_or_404(Producto, id_producto=id)
    try:
        producto.delete()
        messages.success(request, f'Producto "{producto.nombre}" eliminado correctamente.')
    except RestrictedError:
        messages.error(
            request,
            f'No se puede eliminar el producto "{producto.nombre}" porque tiene registros asociados en ventas o compras.'
        )
    except IntegrityError:
        messages.error(
            request,
            f'No se puede eliminar el producto "{producto.nombre}" porque tiene dependencias relacionadas.'
        )
    except Exception:
        messages.error(
            request,
            'Ocurrió un error inesperado al intentar eliminar el producto.'
        )
    return redirect('listar_productos_admin')

#####################################
#  GESTION DE CLIENTES
#####################################

@admin_required
def listar_clientes(request):
    q = request.GET.get('q', '')
    if q:
        clientes = Cliente.objects.filter(
            Q(razon_social__icontains=q) | Q(rut_cliente__icontains=q)
        )
    else:
        clientes = Cliente.objects.all()

    # Aquí va paginación que se explicará abajo

    contexto = {
        'clientes': clientes,
        'q': q,
        # 'page_obj': page_obj, si usas paginación
    }
    return render(request, 'clientes/listar.html', contexto)

@admin_required
def crear_cliente(request):
    if request.method == 'POST':
        form = ClienteForm(request.POST)
        
        if form.is_valid():
            cliente = form.save(commit=False)
            if not cliente.fecha_registro:
                cliente.fecha_registro = timezone.now()
            cliente.save()
            messages.success(request, f'Cliente "{cliente.razon_social}" creado correctamente.')
            return redirect('listar_clientes')
    else:
        form = ClienteForm()
    
    contexto = {
        'form':form
    }
    
    return render(request, 'clientes/form.html', contexto)

@admin_required
def editar_cliente(request, id):
    cliente = get_object_or_404(Cliente, id_cliente=id)
    
    if request.method == 'POST':
        form = ClienteForm(request.POST, instance=cliente)
        
        if form.is_valid():
            cliente = form.save(commit=False)
            if not cliente.fecha_registro:
                cliente.fecha_registro = timezone.now()
            cliente.save()
            messages.success(request, f'Cliente "{cliente.razon_social}" actualizado correctamente.')
            return redirect('listar_clientes')
    else:
        form = ClienteForm(instance=cliente)
    
    contexto = {
        'form':form
    }
    
    return render(request, 'clientes/form.html', contexto)


@admin_required
@require_POST
def eliminar_cliente(request, id):
    cliente = get_object_or_404(Cliente, id_cliente=id)
    try:
        cliente.delete()
        messages.success(request, f'Cliente "{cliente.razon_social}" eliminado correctamente.')
    except IntegrityError:
        messages.error(
            request,
            f'No se puede eliminar el cliente "{cliente.razon_social}" porque tiene documentos asociados.'
        )
    except Exception:
        messages.error(request, 'Ocurrió un error inesperado al intentar eliminar el cliente.')
    return redirect('listar_clientes')


#####################################
#  SEGUIMIENTO: PRÓXIMAS MANTENCIONES Y RECARGAS
#####################################

ANTICIPACION_SEGUIMIENTO_DIAS = 30


@admin_required
def proximas_recargas(request):
    """Clientes próximos (o atrasados) a cumplir 6 meses (mantención gratuita)
    o 12 meses (recarga anual) desde su último trabajo, con su gestión de contacto."""
    hoy = timezone.now().date()
    limite = hoy + timedelta(days=ANTICIPACION_SEGUIMIENTO_DIAS)

    clientes = Cliente.objects.exclude(fecha_ultimo_trabajo__isnull=True)
    etiquetas_estado = dict(SeguimientoCliente.ESTADOS)

    def _armar_lista(tipo, atributo_fecha):
        items = []
        for c in clientes:
            fecha = getattr(c, atributo_fecha)
            if fecha and fecha <= limite:
                seg = SeguimientoCliente.objects.filter(
                    cliente=c, tipo=tipo, fecha_referencia=c.fecha_ultimo_trabajo,
                ).first()
                dias = (fecha - hoy).days
                estado = seg.estado if seg else 'pendiente'
                items.append({
                    'cliente': c,
                    'fecha': fecha,
                    'dias': dias,
                    'dias_abs': abs(dias),
                    'tipo': tipo,
                    'estado': estado,
                    'estado_display': etiquetas_estado.get(estado, estado),
                    'comentario': seg.comentario if seg else '',
                    'gestionado': estado != 'pendiente',
                    'gestionado_en': seg.updated_at if seg else None,
                })
        # Las gestionadas van primero (más recién gestionadas arriba);
        # las pendientes quedan después, ordenadas por urgencia.
        gestionadas = [i for i in items if i['gestionado']]
        pendientes = [i for i in items if not i['gestionado']]
        gestionadas.sort(key=lambda x: x['gestionado_en'], reverse=True)
        pendientes.sort(key=lambda x: x['dias'])
        return gestionadas + pendientes

    contexto = {
        'mantenciones': _armar_lista('mantencion', 'proxima_mantencion'),
        'recargas': _armar_lista('recarga', 'proxima_recarga'),
        'estados': SeguimientoCliente.ESTADOS,
        'anticipacion_dias': ANTICIPACION_SEGUIMIENTO_DIAS,
    }
    return render(request, 'clientes/proximas_recargas.html', contexto)


@admin_required
@require_POST
def actualizar_seguimiento(request, cliente_id):
    cliente = get_object_or_404(Cliente, id_cliente=cliente_id)
    tipo = request.POST.get('tipo')
    estado = request.POST.get('estado', 'pendiente')
    comentario = request.POST.get('comentario', '')

    if tipo not in dict(SeguimientoCliente.TIPOS) or estado not in dict(SeguimientoCliente.ESTADOS):
        messages.error(request, 'Datos de seguimiento no válidos.')
        return redirect('proximas_recargas')

    if not cliente.fecha_ultimo_trabajo:
        messages.error(request, 'Este cliente no tiene fecha de último trabajo registrada.')
        return redirect('proximas_recargas')

    SeguimientoCliente.objects.update_or_create(
        cliente=cliente, tipo=tipo, fecha_referencia=cliente.fecha_ultimo_trabajo,
        defaults={
            'estado': estado,
            'comentario': comentario,
            'actualizado_por': request.user.get_full_name() or request.user.username,
        },
    )
    messages.success(request, f'Seguimiento de "{cliente.razon_social}" actualizado.')
    return redirect('proximas_recargas')


#####################################
#  GESTION DE PROVEEDORES
#####################################

@admin_required
def listar_proveedores(request):
    q = request.GET.get('q', '')
    if q:
        proveedores = Proveedor.objects.filter(
            Q(nombre_proveedor__icontains=q) | Q(rut_proveedor__icontains=q)
        )
    else:
        proveedores = Proveedor.objects.all()
    contexto = {
        'proveedores': proveedores,
        'q': q
    }
    return render(request, 'proveedores/listar.html', contexto)

@admin_required
def crear_proveedor(request):
    if request.method == 'POST':
        form = ProveedorForm(request.POST)
        
        if form.is_valid():
            proveedor = form.save()
            messages.success(request, f'Proveedor "{proveedor.nombre_proveedor}" creado correctamente.')
            return redirect('listar_proveedores')
    else:
        form = ProveedorForm()
    
    contexto = {
        'form':form
    }
    
    return render(request, 'proveedores/form.html', contexto)

@admin_required
def editar_proveedor(request, id):
    proveedor = get_object_or_404(Proveedor, id_proveedor=id)
    
    if request.method == 'POST':
        form = ProveedorForm(request.POST, instance=proveedor)
        
        if form.is_valid():
            proveedor = form.save()
            messages.success(request, f'Proveedor "{proveedor.nombre_proveedor}" actualizado correctamente.')
            return redirect('listar_proveedores')
    else:
        form = ProveedorForm(instance=proveedor)
    
    contexto = {
        'form':form
    }
    
    return render(request, 'proveedores/form.html', contexto)


@admin_required
@require_POST
def eliminar_proveedor(request, id):
    proveedor = get_object_or_404(Proveedor, id_proveedor=id)
    try:
        proveedor.delete()
        messages.success(request, f'Proveedor "{proveedor.nombre_proveedor}" eliminado correctamente.')
    except IntegrityError:
        messages.error(
            request,
            f'No se puede eliminar el proveedor "{proveedor.nombre_proveedor}" porque tiene compras asociadas.'
        )
    except Exception:
        messages.error(request, 'Ocurrió un error inesperado al intentar eliminar el proveedor.')
    return redirect('listar_proveedores')


#####################################
#  VENTAS Y COTIZACIONES
#####################################

@admin_required
def nueva_venta(request):
    if request.method == 'POST':
        tipo_documento = request.POST.get('tipo_documento', 'boleta')
        cliente_mode = request.POST.get('cliente_mode', 'new')
        modo = request.POST.get('modo', 'cotizacion')
        if modo not in ('cotizacion', 'directa'):
            modo = 'cotizacion'
        medios_validos = [m for m, _ in Venta.MEDIOS_PAGO]
        medio_pago = request.POST.get('medio_pago', '').strip()
        if modo == 'directa' and medio_pago not in medios_validos:
            messages.error(request, 'Indica el medio de pago: Efectivo, Tarjeta o Transferencia.')
            return render(request, 'ventas/nueva.html', {
                'clientes': Cliente.objects.all().order_by('razon_social'),
                'comunas': COMUNAS_RM,
                'productos': _productos_venta_ordenados(),
                'vendedores': Vendedor.objects.filter(activo=True).order_by('nombre'),
            })

        # Obtener o crear cliente
        cliente = None
        if cliente_mode == 'existing':
            cliente_id = request.POST.get('cliente_id', '').strip()
            if cliente_id:
                cliente = get_object_or_404(Cliente, id_cliente=cliente_id)
        else:
            rut = request.POST.get('nuevo_rut', '').strip()
            nombre = request.POST.get('nuevo_nombre', '').strip()
            if rut and nombre:
                cliente, _ = Cliente.objects.get_or_create(
                    rut_cliente=rut,
                    defaults={
                        'razon_social': nombre,
                        'direccion': request.POST.get('nuevo_direccion', '').strip() or None,
                        'comuna': request.POST.get('nuevo_comuna', '').strip() or None,
                        'telefono': request.POST.get('nuevo_telefono', '').strip() or None,
                        'email': request.POST.get('nuevo_email', '').strip() or None,
                        'fecha_registro': timezone.now(),
                    }
                )

        # Vendedor responsable (se guarda igual para cotizaciones, se usa recién al confirmar)
        vendedor_id = request.POST.get('vendedor_id', '').strip()
        vendedor_obj = None
        if vendedor_id:
            try:
                vendedor_obj = Vendedor.objects.get(id_vendedor=int(vendedor_id))
            except (Vendedor.DoesNotExist, ValueError):
                pass

        # Procesar líneas de productos y servicios
        producto_ids = request.POST.getlist('producto_id[]')
        cantidades = request.POST.getlist('cantidad[]')
        precios_form = request.POST.getlist('precio_unitario[]')

        if not any(producto_ids):
            messages.error(request, 'Debe agregar al menos un producto o servicio.')
            return render(request, 'ventas/nueva.html', {
                'clientes': Cliente.objects.all().order_by('razon_social'),
                'comunas': COMUNAS_RM,
                'productos': _productos_venta_ordenados(),
            })

        neto = 0
        lineas = []
        for i, pid in enumerate(producto_ids):
            if not pid:
                continue
            try:
                producto = Producto.objects.get(id_producto=int(pid))
                cantidad = max(1, int(cantidades[i]) if i < len(cantidades) else 1)
                # Usar precio del formulario (permite override del precio de BD)
                precio_raw = precios_form[i] if i < len(precios_form) else '0'
                precio_unit = max(0, int(float(precio_raw or 0)))
                subtotal = precio_unit * cantidad
                neto += subtotal
                lineas.append((producto, cantidad, precio_unit, subtotal))
            except (Producto.DoesNotExist, ValueError, TypeError):
                continue

        if not lineas:
            messages.error(request, 'No se encontraron productos válidos.')
            return render(request, 'ventas/nueva.html', {
                'clientes': Cliente.objects.all().order_by('razon_social'),
                'comunas': COMUNAS_RM,
                'productos': _productos_venta_ordenados(),
            })

        # Despacho opcional: gratis desde $300.000 neto, si no $6.800 neto
        if request.POST.get('incluir_despacho'):
            desp_cat, _ = Categoria.objects.get_or_create(
                nombre='Servicios',
                defaults={'descripcion': 'Servicios de recarga, recambio, capacitación e instalación de extintores'},
            )
            desp_prod, _ = Producto.objects.get_or_create(
                nombre=DESPACHO_NOMBRE,
                defaults={'precio': DESPACHO_PRECIO_NETO, 'stock': 999, 'id_categoria': desp_cat,
                          'descripcion': 'Despacho en Santiago.'},
            )
            desp_monto = 0 if neto >= DESPACHO_GRATIS_DESDE else DESPACHO_PRECIO_NETO
            lineas.append((desp_prod, 1, desp_monto, desp_monto))
            neto_total = neto + desp_monto
        else:
            neto_total = neto

        iva = round(neto_total * 0.19)
        total = neto_total + iva

        # Crear Venta
        venta = Venta(
            fecha=timezone.now(), total=total, tipo_documento=tipo_documento, origen='directo',
            estado='confirmada' if modo == 'directa' else 'cotizacion',
            medio_pago=medio_pago if modo == 'directa' else None,
            id_cliente=cliente, id_vendedor=vendedor_obj,
        )
        venta.save()

        # Crear DetalleVenta (se guardan siempre, sean cotización o venta directa)
        for producto, cantidad, precio_unit, subtotal in lineas:
            DetalleVenta(
                id_venta=venta,
                id_producto=producto,
                cantidad=cantidad,
                precio_unitario=precio_unit,
                subtotal=subtotal,
            ).save()

        if modo == 'directa':
            # Venta ya cerrada: se genera boleta/factura y comisión de inmediato
            _confirmar_venta(venta, cliente, vendedor_obj, neto)
            messages.success(request, 'Venta registrada exitosamente.')
        else:
            # Cotización pendiente: no se emite boleta/factura ni comisión hasta que se confirme
            messages.success(
                request,
                f'Cotización generada. Válida por {Venta.VALIDEZ_COTIZACION_DIAS} días; '
                'aún no queda registrada como venta cerrada.',
            )

        return redirect(reverse('ver_cotizacion', args=[venta.id_venta]))

    # GET
    return render(request, 'ventas/nueva.html', {
        'clientes': Cliente.objects.all().order_by('razon_social'),
        'comunas': COMUNAS_RM,
        'productos': _productos_venta_ordenados(),
        'vendedores': Vendedor.objects.filter(activo=True).order_by('nombre'),
    })


def _puede_ver_venta(request, venta):
    """Personal con sesión, quien acaba de comprar (misma sesión) o el cliente dueño que entró por su enlace."""
    if request.user.is_authenticated:
        return True
    if venta.id_venta in request.session.get('ventas_autorizadas', []):
        return True
    cliente_id = request.session.get('cliente_id')
    return bool(cliente_id and VentaVendedor.objects.filter(id_venta=venta, id_cliente=cliente_id).exists())


def ver_cotizacion(request, venta_id):
    venta = get_object_or_404(Venta, id_venta=venta_id)
    if not _puede_ver_venta(request, venta):
        messages.info(request, 'Para ver una boleta o cotización, pide tu enlace de acceso con tu correo o RUT.')
        return redirect('cliente_login')
    detalles, despacho_det = _separar_despacho(
        DetalleVenta.objects.filter(id_venta=venta).select_related('id_producto'))

    neto = sum(d.subtotal for d in detalles)
    iva = round(neto * 0.19)
    total = neto + iva

    try:
        boleta = venta.boleta
    except Boleta.DoesNotExist:
        boleta = None

    try:
        factura = venta.factura
    except Factura.DoesNotExist:
        factura = None

    numero_documento = None
    if boleta:
        numero_documento = boleta.numero_boleta
    elif factura:
        numero_documento = factura.numero_factura
    else:
        numero_documento = venta.id_venta

    cliente = None
    if factura and factura.id_cliente:
        cliente = factura.id_cliente
    elif venta.id_cliente:
        cliente = venta.id_cliente
    else:
        vv = VentaVendedor.objects.filter(id_venta=venta).first()
        if vv and vv.id_cliente:
            cliente = Cliente.objects.filter(id_cliente=vv.id_cliente).first()

    despacho_neto, despacho_tipo = _calcular_despacho(venta, despacho_det, neto)

    despacho_iva = round(despacho_neto * 0.19) if despacho_neto else 0
    despacho_total = (despacho_neto or 0) + despacho_iva

    total_con_despacho_neto = neto + (despacho_neto or 0)
    total_con_despacho_iva = round(total_con_despacho_neto * 0.19)
    total_con_despacho = total_con_despacho_neto + total_con_despacho_iva

    return render(request, 'ventas/cotizacion.html', {
        'venta': venta,
        'detalles': detalles,
        'neto': neto,
        'iva': iva,
        'total': total,
        'numero_documento': numero_documento,
        'cliente': cliente,
        'boleta': boleta,
        'factura': factura,
        'despacho_neto': despacho_neto,
        'despacho_iva': despacho_iva,
        'despacho_total': despacho_total,
        'despacho_tipo': despacho_tipo,
        'total_con_despacho_neto': total_con_despacho_neto,
        'total_con_despacho_iva': total_con_despacho_iva,
        'total_con_despacho': total_con_despacho,
        'medio_pago': venta.get_medio_pago_display() if venta.medio_pago else None,
        'es_cotizacion_pendiente': venta.es_cotizacion_pendiente,
        'cotizacion_vencida': venta.cotizacion_vencida,
        'fecha_vencimiento_cotizacion': venta.fecha_vencimiento_cotizacion,
    })


@admin_required
@require_POST
def confirmar_venta(request, venta_id):
    """El cliente aceptó la cotización: recién ahora se emite boleta/factura y se registra la comisión."""
    venta = get_object_or_404(Venta, id_venta=venta_id)

    if venta.estado == 'confirmada':
        messages.info(request, 'Esta venta ya estaba confirmada.')
        return redirect('ver_cotizacion', venta_id=venta.id_venta)

    medio_pago = request.POST.get('medio_pago', '').strip()
    if medio_pago not in [m for m, _ in Venta.MEDIOS_PAGO]:
        messages.error(request, 'Indica el medio de pago para confirmar la venta.')
        return redirect('ver_cotizacion', venta_id=venta.id_venta)
    venta.medio_pago = medio_pago
    venta.save(update_fields=['medio_pago'])

    detalles, _ = _separar_despacho(
        DetalleVenta.objects.filter(id_venta=venta).select_related('id_producto'))
    neto = sum(d.subtotal for d in detalles)

    _confirmar_venta(venta, venta.id_cliente, venta.id_vendedor, neto)

    messages.success(request, 'Venta confirmada: se generó la boleta/factura y se registró la comisión.')
    return redirect('ver_cotizacion', venta_id=venta.id_venta)


#####################################
#  AUTENTICACIÓN Y COMPRA DE CLIENTES
#####################################

@require_POST
def cliente_logout_view(request):
    request.session.pop('cliente_id', None)
    request.session.pop('cliente_nombre', None)
    return redirect('inicio')


def checkout(request):
    """Compra rápida: no exige cuenta. Se piden los datos mínimos en el mismo formulario."""
    carrito = request.session.get('carrito', {})

    if not carrito:
        messages.warning(request, 'Tu carrito está vacío.')
        return redirect('ver_carrito')

    items, neto, extintores_nuevos = _lineas_carrito(request)

    # IDs de accesorios y servicios regalo para los modales
    gancho_id = senialetica_id = instalacion_id = capacitacion_id = None
    if extintores_nuevos > 0:
        try:
            gancho_id = Producto.objects.get(nombre='Gancho extintor').id_producto
            senialetica_id = Producto.objects.get(nombre='Señalética extintor').id_producto
        except Producto.DoesNotExist:
            pass
        try:
            instalacion_id = Producto.objects.get(nombre='Instalación de extintores').id_producto
        except Producto.DoesNotExist:
            pass
        try:
            capacitacion_id = Producto.objects.get(nombre='Capacitación uso de extintores').id_producto
        except Producto.DoesNotExist:
            pass

    iva = round(neto * 0.19)
    total = neto + iva

    # Si el cliente entró con su enlace, se precargan sus datos
    cliente_sesion = None
    if request.session.get('cliente_id'):
        cliente_sesion = Cliente.objects.filter(id_cliente=request.session['cliente_id']).first()
    if request.method == 'POST':
        form = CompraRapidaForm(request.POST)
    elif cliente_sesion:
        form = CompraRapidaForm(initial={
            'razon_social': cliente_sesion.razon_social, 'rut_cliente': cliente_sesion.rut_cliente,
            'email': cliente_sesion.email, 'telefono': cliente_sesion.telefono,
            'direccion': cliente_sesion.direccion,
        })
    else:
        form = CompraRapidaForm()

    if request.method == 'POST' and form.is_valid():
        if not items:
            messages.error(request, 'No hay productos válidos en el carrito.')
            return redirect('ver_carrito')

        datos = form.cleaned_data
        # Si el RUT ya existe se usa ese cliente SIN modificar sus datos guardados
        # (así nadie puede cambiar el correo de una cuenta ajena escribiendo su RUT).
        cliente = buscar_cliente_por_rut(datos['rut_cliente'])
        if cliente is None:
            try:
                cliente = Cliente.objects.create(
                    rut_cliente=rut_formateado(datos['rut_cliente']),
                    razon_social=datos['razon_social'],
                    email=datos['email'],
                    telefono=datos['telefono'],
                    direccion=datos['direccion'] or None,
                    fecha_registro=timezone.now(),
                )
            except IntegrityError:  # dos compras simultáneas con el mismo RUT nuevo
                cliente = buscar_cliente_por_rut(datos['rut_cliente'])

        if flow.habilitado():
            return _checkout_con_flow(request, cliente, items, neto, total)

        origen = request.session.pop('carrito_origen', 'web')
        venta = Venta(fecha=timezone.now(), total=total, tipo_documento='boleta', origen=origen)
        venta.save()

        for item in items:
            DetalleVenta(
                id_venta=venta,
                id_producto=item['producto'],
                cantidad=item['cantidad'],
                precio_unitario=item['precio_unit'],
                subtotal=item['subtotal'],
            ).save()

        ultimo = Boleta.objects.aggregate(m=Max('numero_boleta'))['m'] or 0
        Boleta(id_venta=venta, numero_boleta=ultimo + 1, fecha_emision=timezone.now()).save()

        VentaVendedor(
            id_venta=venta,
            id_vendedor=None,
            id_cliente=cliente.id_cliente,
            nombre_cliente=cliente.razon_social,
            neto=neto,
            comision=0,
        ).save()

        request.session['carrito'] = {}
        request.session['carrito_regalos'] = {}
        # Quien compró puede ver su boleta durante esta sesión, sin cuenta
        autorizadas = request.session.get('ventas_autorizadas', [])
        request.session['ventas_autorizadas'] = (autorizadas + [venta.id_venta])[-20:]
        request.session.modified = True

        messages.success(request, '¡Compra confirmada! Aquí está tu boleta.')
        return redirect('ver_cotizacion', venta_id=venta.id_venta)

    return render(request, 'carrito/checkout.html', {
        'form': form,
        'items': items,
        'neto': neto,
        'iva': iva,
        'total': total,
        'extintores_nuevos': extintores_nuevos,
        'gancho_id': gancho_id,
        'senialetica_id': senialetica_id,
        'instalacion_id': instalacion_id,
        'capacitacion_id': capacitacion_id,
    })


#####################################
#  PAGO EN LÍNEA (FLOW)
#####################################

def _checkout_con_flow(request, cliente, items, neto, total):
    """Crea la venta como 'por_pagar' y redirige al cliente a pagar en Flow.
    La venta se confirma (boleta + comisión) solo cuando Flow avisa el pago."""
    origen = request.session.get('carrito_origen', 'web')
    try:
        with transaction.atomic():
            venta = Venta(fecha=timezone.now(), total=total, tipo_documento='boleta',
                          origen=origen, estado='por_pagar', id_cliente=cliente)
            venta.save()
            for item in items:
                DetalleVenta(
                    id_venta=venta, id_producto=item['producto'], cantidad=item['cantidad'],
                    precio_unitario=item['precio_unit'], subtotal=item['subtotal'],
                ).save()
            pago = FlowPago.objects.create(
                venta=venta, commerce_order=f'REX-{venta.id_venta}', monto=total, neto=neto,
            )
            url_pago, token, flow_order = flow.crear_pago(
                orden=pago.commerce_order,
                asunto=f'Compra REXFIRE #{venta.id_venta}',
                monto=total,
                email=cliente.email,
                url_confirmacion=f'{settings.SITE_URL}{reverse("flow_confirmacion")}',
                url_retorno=f'{settings.SITE_URL}{reverse("flow_retorno")}',
            )
            pago.token, pago.flow_order = token, flow_order
            pago.save(update_fields=['token', 'flow_order', 'actualizado'])
    except flow.FlowError:
        import logging
        logging.getLogger(__name__).exception('Error al crear el pago en Flow')
        messages.error(request, 'No pudimos iniciar el pago en línea. Intenta nuevamente en unos minutos.')
        return redirect('checkout')
    return redirect(url_pago)


def _procesar_pago_flow(pago):
    """Consulta a Flow el estado real del pago y, si está pagado, cierra la venta.
    Es idempotente: Flow puede avisar varias veces y el cliente puede recargar la página."""
    datos = flow.estado_pago(pago.token)
    estado_flow = int(datos.get('status', 0))
    with transaction.atomic():
        pago = FlowPago.objects.select_for_update().select_related('venta').get(pk=pago.pk)
        if estado_flow == flow.PAGADO:
            if int(float(datos.get('amount', 0))) != pago.monto:
                raise flow.FlowError(f'Monto inconsistente en {pago.commerce_order}')
            if pago.estado != 'pagado':
                pago.estado = 'pagado'
                pago.flow_order = datos.get('flowOrder') or pago.flow_order
                pago.save(update_fields=['estado', 'flow_order', 'actualizado'])
                venta = pago.venta
                if venta.estado != 'confirmada':
                    ultimo = Boleta.objects.aggregate(m=Max('numero_boleta'))['m'] or 0
                    Boleta(id_venta=venta, numero_boleta=ultimo + 1, fecha_emision=timezone.now()).save()
                    cliente = venta.id_cliente
                    VentaVendedor(
                        id_venta=venta, id_vendedor=None,
                        id_cliente=cliente.id_cliente if cliente else None,
                        nombre_cliente=cliente.razon_social if cliente else None,
                        neto=pago.neto, comision=0,
                    ).save()
                    venta.estado = 'confirmada'
                    venta.save(update_fields=['estado'])
        elif estado_flow in (flow.RECHAZADO, flow.ANULADO) and pago.estado == 'pendiente':
            pago.estado = 'rechazado' if estado_flow == flow.RECHAZADO else 'anulado'
            pago.save(update_fields=['estado', 'actualizado'])
    return pago


@csrf_exempt
@require_POST
def flow_confirmacion(request):
    """Webhook servidor-a-servidor: Flow envía el token del pago por POST."""
    token = request.POST.get('token', '')
    pago = FlowPago.objects.filter(token=token).first() if token else None
    if pago is None:
        return HttpResponse(status=404)
    try:
        _procesar_pago_flow(pago)
    except flow.FlowError:
        import logging
        logging.getLogger(__name__).exception('Error al procesar confirmación de Flow')
        return HttpResponse(status=500)  # Flow reintentará
    return HttpResponse('OK')


@csrf_exempt
def flow_retorno(request):
    """A donde vuelve el cliente tras pagar. Flow llega por POST (sin cookie de sesión),
    así que se redirige a un GET para recuperar la sesión y mostrar el resultado."""
    token = request.POST.get('token') or request.GET.get('token', '')
    if request.method == 'POST':
        return redirect(f'{reverse("flow_retorno")}?{urlencode({"token": token})}')

    pago = FlowPago.objects.select_related('venta').filter(token=token).first() if token else None
    if pago is None:
        messages.error(request, 'No encontramos ese pago.')
        return redirect('ver_carrito')
    try:
        pago = _procesar_pago_flow(pago)
    except flow.FlowError:
        messages.warning(request, 'Estamos verificando tu pago. Si ya se descontó, recibirás tu boleta en breve.')
        return redirect('inicio')

    if pago.estado == 'pagado':
        request.session['carrito'] = {}
        request.session['carrito_regalos'] = {}
        autorizadas = request.session.get('ventas_autorizadas', [])
        request.session['ventas_autorizadas'] = (autorizadas + [pago.venta_id])[-20:]
        request.session.modified = True
        messages.success(request, '¡Pago recibido! Aquí está tu boleta.')
        return redirect('ver_cotizacion', venta_id=pago.venta_id)
    if pago.estado == 'pendiente':
        messages.info(request, 'Tu pago aún está pendiente de confirmación.')
        return redirect('inicio')
    messages.error(request, 'El pago no se completó. Tu carrito sigue guardado, puedes intentarlo de nuevo.')
    return redirect('checkout')


#####################################
#  VENTAS — LISTADO Y DETALLE
#####################################

def _build_venta_row(v):
    """Construye un dict con todos los datos de una venta."""
    try:
        boleta = v.boleta
    except Boleta.DoesNotExist:
        boleta = None

    try:
        factura = v.factura
    except Factura.DoesNotExist:
        factura = None

    try:
        info = v.info_vendedor
    except VentaVendedor.DoesNotExist:
        info = None

    tipo = 'Boleta' if boleta else ('Factura' if factura else '—')
    numero = boleta.numero_boleta if boleta else (factura.numero_factura if factura else '—')

    cliente_obj = None
    if factura and factura.id_cliente:
        cliente_obj = factura.id_cliente
    elif info and info.id_cliente:
        try:
            cliente_obj = Cliente.objects.get(id_cliente=info.id_cliente)
        except Cliente.DoesNotExist:
            pass
    elif v.id_cliente:
        cliente_obj = v.id_cliente

    vendedor_obj = info.id_vendedor if info else v.id_vendedor

    # Neto: desde VentaVendedor si está disponible, sino derivado del total
    if info and info.neto:
        neto = info.neto
    else:
        neto = round(v.total / 1.19)

    return {
        'venta': v,
        'tipo': tipo,
        'numero': numero,
        'boleta': boleta,
        'factura': factura,
        'info': info,
        'cliente': cliente_obj,
        'nombre_cliente': info.nombre_cliente if info else (cliente_obj.razon_social if cliente_obj else None),
        'vendedor': vendedor_obj,
        'neto': neto,
        'es_cotizacion_pendiente': v.es_cotizacion_pendiente,
        'cotizacion_vencida': v.cotizacion_vencida,
    }


#####################################
#  PERFIL E HISTORIAL DEL CLIENTE
#####################################

def _cliente_requerido(request, next_url=None):
    """Redirige al login de cliente si no hay sesión activa."""
    if not next_url:
        next_url = request.path
    if not request.session.get('cliente_id'):
        return redirect(f"{reverse('cliente_login')}?next={next_url}")
    return None


def editar_perfil_cliente(request):
    redir = _cliente_requerido(request)
    if redir:
        return redir

    cliente = get_object_or_404(Cliente, id_cliente=request.session['cliente_id'])

    if request.method == 'POST':
        form = ClientePerfilForm(request.POST, instance=cliente)
        if form.is_valid():
            cliente = form.save()
            request.session['cliente_nombre'] = cliente.razon_social
            messages.success(request, 'Tus datos fueron actualizados correctamente.')
            return redirect('editar_perfil_cliente')
    else:
        form = ClientePerfilForm(instance=cliente)

    return render(request, 'clientes/perfil.html', {'form': form, 'cliente': cliente})


def historial_compras(request):
    redir = _cliente_requerido(request)
    if redir:
        return redir

    cliente = get_object_or_404(Cliente, id_cliente=request.session['cliente_id'])

    ventas_info = (VentaVendedor.objects
                   .filter(id_cliente=cliente.id_cliente)
                   .select_related('id_venta')
                   .order_by('-id_venta__fecha'))

    compras = []
    for vv in ventas_info:
        v = vv.id_venta
        try:
            boleta = v.boleta
        except Boleta.DoesNotExist:
            boleta = None
        try:
            factura = v.factura
        except Factura.DoesNotExist:
            factura = None

        tipo = 'Boleta' if boleta else ('Factura' if factura else '—')
        numero = (boleta.numero_boleta if boleta else
                  factura.numero_factura if factura else '—')

        detalles = DetalleVenta.objects.filter(id_venta=v).select_related('id_producto')
        compras.append({
            'venta': v,
            'tipo': tipo,
            'numero': numero,
            'neto': vv.neto,
            'total': v.total,
            'detalles': detalles,
        })

    return render(request, 'clientes/historial.html', {
        'cliente': cliente,
        'compras': compras,
    })


@admin_required
def listar_ventas(request):
    ventas = Venta.objects.all().order_by('-fecha')
    rows = [_build_venta_row(v) for v in ventas]
    return render(request, 'ventas/listar_ventas.html', {'rows': rows})


@admin_required
def cotizaciones_pendientes(request):
    """Todas las cotizaciones pendientes de confirmación, de cualquier vendedor."""
    ventas = Venta.objects.filter(estado='cotizacion').order_by('fecha')
    rows = [_build_venta_row(v) for v in ventas]
    return render(request, 'ventas/cotizaciones_pendientes.html', {'rows': rows})


@admin_required
def detalle_venta(request, venta_id):
    venta = get_object_or_404(Venta, id_venta=venta_id)
    detalles, despacho_det = _separar_despacho(
        DetalleVenta.objects.filter(id_venta=venta).select_related('id_producto'))
    row = _build_venta_row(venta)

    neto = sum(d.subtotal for d in detalles)
    despacho_neto, despacho_tipo = _calcular_despacho(venta, despacho_det, neto)

    despacho_iva = round((despacho_neto or 0) * 0.19)
    total_neto = neto + (despacho_neto or 0)
    iva = round(total_neto * 0.19)
    total_final = total_neto + iva

    return render(request, 'ventas/detalle_venta.html', {
        **row,
        'detalles': detalles,
        'neto': neto,
        'iva': iva,
        'despacho_neto': despacho_neto,
        'despacho_tipo': despacho_tipo,
        'despacho_iva': despacho_iva,
        'total_neto': total_neto,
        'total_final': total_final,
        'vendedores_disponibles': Vendedor.objects.filter(activo=True).order_by('nombre'),
    })


@admin_required
@require_POST
def asignar_vendedor(request, venta_id):
    venta = get_object_or_404(Venta, id_venta=venta_id)
    vendedor_id = request.POST.get('vendedor_id', '').strip()
    vendedor = get_object_or_404(Vendedor, id_vendedor=int(vendedor_id))

    if venta.es_cotizacion_pendiente:
        # Aún no hay VentaVendedor (se crea recién al confirmar); solo se guarda en la Venta.
        venta.id_vendedor = vendedor
        venta.save(update_fields=['id_vendedor'])
        messages.success(request, f'Vendedor "{vendedor.nombre}" asignado a la cotización.')
        return redirect('detalle_venta', venta_id=venta_id)

    try:
        vv = venta.info_vendedor
    except VentaVendedor.DoesNotExist:
        vv = None

    if vv:
        vv.id_vendedor = vendedor
        vv.comision = round(vv.neto * 0.20)
        vv.save()
    else:
        detalles, _ = _separar_despacho(
            DetalleVenta.objects.filter(id_venta=venta).select_related('id_producto'))
        neto = sum(d.subtotal for d in detalles)
        VentaVendedor(
            id_venta=venta,
            id_vendedor=vendedor,
            neto=neto,
            comision=round(neto * 0.20),
        ).save()

    messages.success(request, f'Vendedor "{vendedor.nombre}" asignado correctamente.')
    return redirect('detalle_venta', venta_id=venta_id)


#####################################
#  VENDEDORES — CRUD + COMISIONES
#####################################

@admin_required
def listar_vendedores(request):
    vendedores = Vendedor.objects.all().order_by('nombre')
    data = []
    for v in vendedores:
        vv = VentaVendedor.objects.filter(id_vendedor=v)
        data.append({
            'vendedor': v,
            'num_ventas': vv.count(),
            'total_neto': sum(x.neto for x in vv),
            'total_comision': sum(x.comision for x in vv),
        })
    return render(request, 'vendedores/listar.html', {'data': data})


@admin_required
def crear_vendedor(request):
    if request.method == 'POST':
        form = VendedorForm(request.POST)
        if form.is_valid():
            vendedor = form.save(commit=False)
            username = form.cleaned_data.get('username')
            password = form.cleaned_data.get('password')
            if username:
                user = User.objects.create_user(username=username, password=password)
                vendedor.user = user
            vendedor.save()
            messages.success(request, f'Vendedor "{vendedor.nombre}" creado correctamente.')
            return redirect('listar_vendedores')
    else:
        form = VendedorForm()
    return render(request, 'vendedores/form.html', {'form': form})


@admin_required
def editar_vendedor(request, id):
    vendedor = get_object_or_404(Vendedor, id_vendedor=id)
    if request.method == 'POST':
        form = VendedorForm(request.POST, instance=vendedor)
        if form.is_valid():
            vendedor = form.save(commit=False)
            username = form.cleaned_data.get('username')
            password = form.cleaned_data.get('password')
            if username:
                if vendedor.user_id:
                    user = vendedor.user
                    user.username = username
                    if password:
                        user.set_password(password)
                    user.save()
                else:
                    user = User.objects.create_user(username=username, password=password)
                    vendedor.user = user
            vendedor.save()
            messages.success(request, f'Vendedor "{vendedor.nombre}" actualizado.')
            return redirect('listar_vendedores')
    else:
        form = VendedorForm(instance=vendedor)
    return render(request, 'vendedores/form.html', {'form': form, 'vendedor': vendedor})


@admin_required
@require_POST
def eliminar_vendedor(request, id):
    vendedor = get_object_or_404(Vendedor, id_vendedor=id)
    nombre = vendedor.nombre
    user = vendedor.user
    vendedor.delete()
    if user:
        user.delete()
    messages.success(request, f'Vendedor "{nombre}" eliminado.')
    return redirect('listar_vendedores')


@admin_required
def comisiones_vendedor(request, id):
    vendedor = get_object_or_404(Vendedor, id_vendedor=id)
    ventas = (VentaVendedor.objects
              .filter(id_vendedor=vendedor)
              .select_related('id_venta')
              .order_by('-id_venta__fecha'))
    total_neto = sum(v.neto for v in ventas)
    total_comision = sum(v.comision for v in ventas)
    return render(request, 'vendedores/comisiones.html', {
        'vendedor': vendedor,
        'ventas': ventas,
        'total_neto': total_neto,
        'total_comision': total_comision,
    })


@login_required
def mi_perfil_vendedor(request):
    """Perfil del vendedor logueado: sus propias cotizaciones pendientes,
    ventas confirmadas y comisiones. No ve nada del resto del panel."""
    vendedor = getattr(request.user, 'vendedor_perfil', None)
    if not vendedor:
        messages.error(request, 'Tu cuenta no está asociada a ningún vendedor.')
        return redirect('inicio')

    cotizaciones_pendientes = (
        Venta.objects.filter(id_vendedor=vendedor, estado='cotizacion').order_by('fecha')
    )

    ventas_info = (VentaVendedor.objects
                   .filter(id_vendedor=vendedor)
                   .select_related('id_venta')
                   .order_by('-id_venta__fecha'))
    total_neto = sum(v.neto for v in ventas_info)
    total_comision = sum(v.comision for v in ventas_info)

    return render(request, 'vendedores/mi_perfil.html', {
        'vendedor': vendedor,
        'cotizaciones_pendientes': cotizaciones_pendientes,
        'ventas_info': ventas_info,
        'total_neto': total_neto,
        'total_comision': total_comision,
    })


#####################################
#  HISTORIAL CHATBOT (admin)
#####################################

def _autodetectar_estado(mensajes):
    """Infiere el estado de compra analizando el contenido de los mensajes."""
    texto = ' '.join(m.contenido for m in mensajes).lower()
    # Compra concretada: bot confirmó pago/pedido
    if 'compra confirmada' in texto or 'pedido confirmado' in texto or 'venta registrada' in texto:
        return 'concretada'
    # Cotización enviada
    if '✅' in texto and ('cotización' in texto or 'cotizacion' in texto):
        return 'cotizacion_enviada'
    # Cart links = mostró oferta concreta
    if 'agregar_rapido' in texto or 'agregar_multiples' in texto:
        return 'interesado'
    # Solo habló de precios/productos sin llegar a link
    if any(w in texto for w in ['precio', 'extintor', 'pqs', 'co2', 'kg', 'cuánto', 'cuanto']):
        return 'en_consulta'
    return 'en_consulta'


@admin_required
def listar_ventas_chatbot(request):
    """Ventas originadas desde el chatbot (origen='chatbot'). Comisión = 0."""
    ventas = (Venta.objects
              .filter(origen='chatbot')
              .prefetch_related('detalleventa_set__id_producto')
              .order_by('-fecha'))

    # Totales globales
    total_neto       = sum(int(v.total / 1.19) for v in ventas)
    total_iva        = sum(v.total - int(v.total / 1.19) for v in ventas)
    total_general    = sum(v.total for v in ventas)
    ahorro_comisiones = round(total_neto * 0.20)   # lo que costaría con vendedor humano al 20%

    return render(request, 'chatbot/ventas_chatbot.html', {
        'ventas':             ventas,
        'total_neto':         total_neto,
        'total_iva':          total_iva,
        'total_general':      total_general,
        'ahorro_comisiones':  ahorro_comisiones,
    })


@admin_required
def listar_conversaciones(request):
    """Lista de contactos únicos con estado de compra."""
    from django.db.models import Max, Count
    from django.utils import timezone as tz
    import datetime

    ultimos = (ConversacionWhatsapp.objects
               .values('telefono')
               .annotate(ultima_fecha=Max('fecha'), total=Count('id'))
               .order_by('-ultima_fecha'))

    ahora = tz.now()
    contactos = []
    for row in ultimos:
        tel = row['telefono']
        mensajes    = list(ConversacionWhatsapp.objects.filter(telefono=tel).order_by('fecha'))
        ultimo_msg  = mensajes[-1] if mensajes else None

        # Estado manual guardado (o None si no existe)
        estado_obj  = ConversacionEstado.objects.filter(telefono=tel).first()

        # Si no hay estado manual, autodetectar
        if estado_obj:
            estado_compra = estado_obj.estado
        else:
            estado_compra = _autodetectar_estado(mensajes)

        # Auto-abandono: interesado sin actividad por 3 días → abandonada
        if estado_compra == 'interesado' and (ahora - row['ultima_fecha']) > datetime.timedelta(days=3):
            estado_obj, _ = ConversacionEstado.objects.get_or_create(telefono=tel)
            if estado_obj.estado in ('en_consulta', 'interesado'):
                estado_obj.estado = 'abandonada'
                estado_obj.save()
                estado_compra = 'abandonada'

        # Estado de actividad (para badge secundario)
        hace = ahora - row['ultima_fecha']
        if hace < datetime.timedelta(hours=1):
            actividad = 'reciente'
        elif ultimo_msg and ultimo_msg.rol == 'user':
            actividad = 'espera'
        else:
            actividad = 'respondido'

        contactos.append({
            'telefono':     tel,
            'ultimo_msg':   ultimo_msg,
            'total':        row['total'],
            'ultima_fecha': row['ultima_fecha'],
            'actividad':    actividad,
            'estado_compra': estado_compra,
            'tiene_estado_manual': bool(estado_obj),
        })

    return render(request, 'chatbot/lista.html', {
        'contactos': contactos,
        'opciones_estado': ConversacionEstado.ESTADOS,
    })


@admin_required
@require_POST
def enviar_recordatorio_whatsapp(request):
    """Envía un mensaje de recordatorio de carrito abandonado al cliente por WhatsApp."""
    telefono = request.POST.get('telefono', '').strip()
    if not telefono:
        messages.error(request, 'Teléfono no válido.')
        return redirect('listar_conversaciones')

    # Obtener los productos que el bot le ofreció (del historial)
    historial_msgs = ConversacionWhatsapp.objects.filter(telefono=telefono).order_by('fecha')
    texto_conv = ' '.join(m.contenido for m in historial_msgs)

    # Extraer nombre del cliente si aparece en la conversación
    nombre_match = re.search(
        r'(?:hola[,\s]+|buenas[,\s]+)([A-ZÁÉÍÓÚÑ][a-záéíóúñ]+)',
        texto_conv
    )
    nombre = nombre_match.group(1) if nombre_match else 'Cliente'

    site_url = request.build_absolute_uri('/').rstrip('/')
    mensaje = (
        f"¡Hola {nombre}! 👋 Te escribimos desde *Extintores REXFIRE*.\n\n"
        f"Notamos que hace unos días estuviste revisando nuestros extintores "
        f"pero no pudiste completar tu compra. 🛒\n\n"
        f"¿Podemos ayudarte a concretar? Nuestros precios siguen vigentes y "
        f"contamos con stock disponible 🔥\n\n"
        f"Recuerda que en compras de extintores nuevos incluimos:\n"
        f"✅ Instalación GRATIS\n"
        f"✅ Capacitación GRATIS\n\n"
        f"Escríbeme aquí mismo o visita nuestra tienda:\n"
        f"🌐 {site_url}\n"
        f"📞 +569 7555 5423"
    )

    try:
        from twilio.rest import Client as TwilioClient
        from django.conf import settings
        client = TwilioClient(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
        client.messages.create(
            from_=settings.TWILIO_WHATSAPP_FROM,
            to=telefono,
            body=mensaje,
        )
        # Guardar en historial
        ConversacionWhatsapp.objects.create(
            telefono=telefono, rol='assistant', contenido=mensaje
        )
        # Actualizar estado a "interesado" (relanzamos el proceso de venta)
        ConversacionEstado.objects.update_or_create(
            telefono=telefono,
            defaults={'estado': 'interesado'},
        )
        messages.success(request, f'✅ Recordatorio enviado a {telefono}.')
    except Exception as e:
        messages.error(request, f'Error al enviar: {e}')

    from urllib.parse import urlencode as _ue
    return redirect(f"{reverse('detalle_conversacion')}?{_ue({'tel': telefono})}")


@admin_required
@require_POST
def actualizar_estado_conversacion(request):
    """Actualiza manualmente el estado de compra de una conversación."""
    telefono = request.POST.get('telefono', '')
    estado   = request.POST.get('estado', '')
    notas    = request.POST.get('notas', '')
    if telefono and estado:
        ConversacionEstado.objects.update_or_create(
            telefono=telefono,
            defaults={'estado': estado, 'notas': notas},
        )
        messages.success(request, 'Estado actualizado.')
    from urllib.parse import urlencode as _ue
    return redirect(f"{reverse('detalle_conversacion')}?{_ue({'tel': telefono})}")


@admin_required
def detalle_conversacion(request):
    """Hilo completo de mensajes con un contacto (telefono viene como ?tel=...)."""
    telefono = request.GET.get('tel', '')
    if not telefono:
        return redirect('listar_conversaciones')
    mensajes   = ConversacionWhatsapp.objects.filter(telefono=telefono).order_by('fecha')
    estado_obj = ConversacionEstado.objects.filter(telefono=telefono).first()
    estado_compra = estado_obj.estado if estado_obj else _autodetectar_estado(list(mensajes))
    return render(request, 'chatbot/detalle.html', {
        'telefono':      telefono,
        'mensajes':      mensajes,
        'estado_compra': estado_compra,
        'notas':         estado_obj.notas if estado_obj else '',
        'opciones_estado': ConversacionEstado.ESTADOS,
    })


#####################################
#  CHATBOT WEB (AJAX en el sitio)
#####################################


def chatbot_web(request):
    """Endpoint AJAX para el chat embebido en el sitio."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido'}, status=405)

    try:
        data = json.loads(request.body)
        mensaje = data.get('mensaje', '').strip()
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'error': 'Datos inválidos'}, status=400)

    if not mensaje:
        return JsonResponse({'error': 'Mensaje vacío'}, status=400)

    from tienda.chatbot.agente import responder, _parse_cart_link
    from tienda.chatbot.cotizacion import enviar_cotizacion

    historial        = request.session.get('chat_web_historial', [])
    items_acumulados = request.session.get('chat_items_acumulados', {})
    site_url         = request.build_absolute_uri('/').rstrip('/')

    respuesta_visible, cotizacion_params = responder('web', mensaje, historial, site_url, items_acumulados)

    # Actualizar items acumulados con lo que el bot incluyó en su link
    nuevos = _parse_cart_link(respuesta_visible)
    if nuevos:
        for pid, cant in nuevos.items():
            items_acumulados[pid] = cant          # el bot ya calculó el total correcto
        request.session['chat_items_acumulados'] = items_acumulados

    if cotizacion_params:
        nombre = cotizacion_params.get('nombre', '')
        email  = cotizacion_params.get('email', '')
        items  = cotizacion_params.get('items', '')
        ya_enviado = request.session.get('cotizacion_email_enviado') == email
        if nombre and email and items and not ya_enviado:
            print(f"[COTIZACION] Enviando a {email} | items={items}")
            ok = enviar_cotizacion(nombre, email, items)
            if ok:
                request.session['cotizacion_email_enviado'] = email
                respuesta_visible += f'\n\n✅ ¡Cotización enviada a {email}! Revisa también spam.'
            else:
                respuesta_visible += '\n\n⚠️ No pude enviar el correo. Escríbenos a extintoresrexfire@gmail.com'

    historial.append({'role': 'user',      'content': mensaje})
    historial.append({'role': 'assistant', 'content': respuesta_visible})
    request.session['chat_web_historial'] = historial[-20:]
    request.session.modified = True

    return JsonResponse({'respuesta': respuesta_visible})


#####################################
#  CARRITO RÁPIDO (desde link de WhatsApp)
#####################################

def agregar_rapido(request, producto_id):
    """Agrega 1 unidad al carrito desde un link."""
    producto = get_object_or_404(Producto, id_producto=producto_id)
    pid = str(producto_id)
    carrito = request.session.get('carrito', {})
    carrito[pid] = int(carrito.get(pid, 0)) + 1
    request.session['carrito'] = carrito
    request.session['carrito_origen'] = 'chatbot'
    request.session.modified = True
    messages.success(request, f'✅ {producto.nombre} agregado al carrito.')
    return redirect('ver_carrito')


def agregar_multiples(request):
    """Agrega múltiples productos desde un link con ?items=ID:CANT,ID:CANT"""
    items_str = request.GET.get('items', '')
    carrito = request.session.get('carrito', {})
    agregados = []
    for item in items_str.split(','):
        item = item.strip()
        if ':' not in item:
            continue
        pid, cant_str = item.split(':', 1)
        pid = pid.strip()
        try:
            cant = max(1, int(cant_str.strip()))
            p = Producto.objects.get(id_producto=int(pid))
            carrito[pid] = int(carrito.get(pid, 0)) + cant
            agregados.append(f'{cant}× {p.nombre}')
        except (Producto.DoesNotExist, ValueError):
            continue
    request.session['carrito'] = carrito
    request.session.modified = True
    if agregados:
        request.session['carrito_origen'] = 'chatbot'
        messages.success(request, '✅ Agregado al carrito: ' + ', '.join(agregados))
    return redirect('ver_carrito')


#####################################
#  CHATBOT WHATSAPP
#####################################

from django.views.decorators.csrf import csrf_exempt
from django.http import HttpResponse

@csrf_exempt
@require_POST
def webhook_whatsapp(request):
    """Recibe mensajes de WhatsApp vía Twilio y responde con IA."""
    from tienda.chatbot.agente import responder
    from tienda.chatbot.cotizacion import enviar_cotizacion

    telefono = request.POST.get('From', '').strip()
    mensaje  = request.POST.get('Body', '').strip()

    if not telefono or not mensaje:
        return HttpResponse('', content_type='text/xml')

    # URL pública del sitio (para links de carrito en el chat)
    site_url = request.build_absolute_uri('/').rstrip('/')

    # Historial reciente (últimos 10 mensajes = 5 turnos)
    historial_qs = (ConversacionWhatsapp.objects
                    .filter(telefono=telefono)
                    .order_by('-fecha')[:10])
    historial = [
        {'role': m.rol, 'content': m.contenido}
        for m in reversed(list(historial_qs))
    ]

    # Guardar mensaje del usuario
    ConversacionWhatsapp.objects.create(telefono=telefono, rol='user', contenido=mensaje)

    # Obtener respuesta de la IA (ahora devuelve tupla)
    respuesta_visible, cotizacion_params = responder(telefono, mensaje, historial, site_url)

    # Enviar cotización por email si el bot recopiló los datos
    if cotizacion_params:
        nombre = cotizacion_params.get('nombre', '')
        email  = cotizacion_params.get('email', '')
        items  = cotizacion_params.get('items', '')
        if nombre and email and items:
            ok = enviar_cotizacion(nombre, email, items)
            if ok:
                respuesta_visible += f"\n\n✅ ¡Listo! Te envié la cotización a {email}. Revisa también tu carpeta de spam."
            else:
                respuesta_visible += "\n\n⚠️ Tuve un problema enviando el correo. Escríbenos a extintoresrexfire@gmail.com"

    # Guardar respuesta del bot
    ConversacionWhatsapp.objects.create(telefono=telefono, rol='assistant', contenido=respuesta_visible)

    # Responder a Twilio en formato TwiML
    from twilio.twiml.messaging_response import MessagingResponse
    twiml = MessagingResponse()
    twiml.message(respuesta_visible[:1600])
    return HttpResponse(str(twiml).encode('utf-8'), content_type='text/xml; charset=utf-8')


#####################################
#  IMPRESORA DE ETIQUETAS
#####################################

@admin_required
def impresora_etiquetas(request):
    from pathlib import Path

    docs_dir = Path(settings.BASE_DIR) / 'tienda' / 'static' / 'docs'
    try:
        doc_files = {f.name for f in docs_dir.iterdir() if f.is_file()}
    except FileNotFoundError:
        doc_files = set()

    base = settings.STATIC_URL  # e.g. '/static/'

    def doc_url(filename):
        return f'{base}docs/{filename}' if filename in doc_files else None

    SPEC_CANDIDATES = {
        '1KG':  ['Especificaciones1KG.pdf',  'Especificaciones 1KG.pdf'],
        '2KG':  ['Especificaciones 2KG.pdf', 'Especificaciones2KG.pdf'],
        '4KG':  ['Especificaciones 4KG.pdf', 'Especificaciones4KG.pdf'],
        '6KG':  ['Especificaciones 6KG.pdf', 'Especificaciones6KG.pdf'],
        '10KG': ['Especificaciones 10KG.pdf', 'Especificaciones10KG.pdf'],
        '25KG': ['Especificaciones 25KG.pdf', 'Especificaciones25KG.pdf'],
        '50KG': ['Especificaciones 50KG.pdf', 'Especificaciones50KG.pdf'],
    }

    MODELOS_DEF = [
        {'kg': '1KG',  'nombre': 'Extintor 1KG PQS',  'etiq': '1KG.pdf',  'img': 'img/extintor1kg.webp'},
        {'kg': '2KG',  'nombre': 'Extintor 2KG PQS',  'etiq': '2 KG.pdf', 'img': 'img/extintor2kg.webp'},
        {'kg': '4KG',  'nombre': 'Extintor 4KG PQS',  'etiq': '4KG.pdf',  'img': 'img/extintor4kg.webp'},
        {'kg': '6KG',  'nombre': 'Extintor 6KG PQS',  'etiq': '6KG.pdf',  'img': 'img/extintor6kg.webp'},
        {'kg': '10KG', 'nombre': 'Extintor 10KG PQS', 'etiq': '10KG.pdf', 'img': 'img/extintor10kg.webp'},
        {'kg': '25KG', 'nombre': 'Extintor 25KG PQS', 'etiq': '25KG.pdf', 'img': 'img/extintor25kg.webp'},
        {'kg': '50KG', 'nombre': 'Extintor 50KG PQS', 'etiq': '50KG.pdf', 'img': 'img/extintor50kg.png'},
    ]

    etiquetas_db = {
        e.producto.nombre: e
        for e in EtiquetaProducto.objects.select_related('producto').all()
    }

    modelos = []
    for m in MODELOS_DEF:
        spec_file = next((n for n in SPEC_CANDIDATES[m['kg']] if n in doc_files), None)
        etiq_db = etiquetas_db.get(m['nombre'])
        etiq_url = (etiq_db.archivo_delantera.url if etiq_db and etiq_db.archivo_delantera else None) or doc_url(m['etiq'])
        spec_url = (etiq_db.archivo_especificaciones.url if etiq_db and etiq_db.archivo_especificaciones else None) or (f"{base}docs/{spec_file}" if spec_file else None)
        modelos.append({
            'kg':       m['kg'],
            'nombre':   m['nombre'],
            'img_url':  f"{base}{m['img']}",
            'etiq_url': etiq_url,
            'spec_url': spec_url,
        })

    STANDALONE_DEF = [
        {'nombre': 'Etiqueta Frontal Chica', 'doc': 'Etiqueta FRONTALCHICA.pdf',  'color': '#dc3545', 'icono': 'bi-tag-fill'},
        {'nombre': 'Etiqueta Frontal Grande', 'doc': 'Etiqueta FRONTALGRANDE.pdf', 'color': '#c0392b', 'icono': 'bi-tag'},
        {'nombre': 'Fechador Chico',          'doc': 'fechadorCHICO.pdf',           'color': '#0d6efd', 'icono': 'bi-calendar-check-fill'},
        {'nombre': 'Fechador Grande',         'doc': 'fechadorGRANDE.pdf',          'color': '#0a58ca', 'icono': 'bi-calendar-check'},
    ]
    standalone = [{**s, 'url': doc_url(s['doc'])} for s in STANDALONE_DEF]

    return render(request, 'etiquetas/lista.html', {
        'modelos':    modelos,
        'standalone': standalone,
    })


@admin_required
def imprimir_etiqueta(request, pk):
    etiqueta = get_object_or_404(EtiquetaProducto, pk=pk)
    config = ConfiguracionEtiqueta.get()
    tipo = request.GET.get('tipo', 'delantera')
    archivo = etiqueta.archivo_delantera if tipo == 'delantera' else etiqueta.archivo_especificaciones
    return render(request, 'etiquetas/imprimir.html', {
        'etiqueta': etiqueta,
        'archivo': archivo,
        'tipo': tipo,
        'config': config,
    })


@admin_required
def ajuste_impresion(request):
    from pathlib import Path

    config = ConfiguracionEtiqueta.get()

    _MODELOS_KG = [
        {'kg': '1KG',  'nombre': 'Extintor 1KG PQS',  'img': 'img/extintor1kg.webp'},
        {'kg': '2KG',  'nombre': 'Extintor 2KG PQS',  'img': 'img/extintor2kg.webp'},
        {'kg': '4KG',  'nombre': 'Extintor 4KG PQS',  'img': 'img/extintor4kg.webp'},
        {'kg': '6KG',  'nombre': 'Extintor 6KG PQS',  'img': 'img/extintor6kg.webp'},
        {'kg': '10KG', 'nombre': 'Extintor 10KG PQS', 'img': 'img/extintor10kg.webp'},
        {'kg': '25KG', 'nombre': 'Extintor 25KG PQS', 'img': 'img/extintor25kg.webp'},
        {'kg': '50KG', 'nombre': 'Extintor 50KG PQS', 'img': 'img/extintor50kg.png'},
    ]

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'config':
            config.tipo_papel = request.POST.get('tipo_papel', 'carta')
            config.ancho_mm = request.POST.get('ancho_mm', 216)
            config.alto_mm = request.POST.get('alto_mm', 279)
            config.orientacion = request.POST.get('orientacion', 'portrait')
            config.save()
            messages.success(request, 'Configuración de papel guardada.')

        elif action == 'upload':
            nombre_producto = request.POST.get('nombre_producto')
            try:
                producto = Producto.objects.get(nombre=nombre_producto)
            except Producto.DoesNotExist:
                messages.error(request, 'Producto no encontrado.')
                return redirect('ajuste_impresion')

            etiqueta, _ = EtiquetaProducto.objects.get_or_create(producto=producto)
            if 'archivo_etiqueta' in request.FILES:
                etiqueta.archivo_delantera = request.FILES['archivo_etiqueta']
            if 'archivo_especificaciones' in request.FILES:
                etiqueta.archivo_especificaciones = request.FILES['archivo_especificaciones']
            etiqueta.save()
            messages.success(request, f'PDFs de {producto.nombre} actualizados.')

        return redirect('ajuste_impresion')

    base = settings.STATIC_URL
    etiquetas_db = {
        e.producto.nombre: e
        for e in EtiquetaProducto.objects.select_related('producto').all()
    }

    docs_dir = Path(settings.BASE_DIR) / 'tienda' / 'static' / 'docs'
    try:
        doc_files = {f.name for f in docs_dir.iterdir() if f.is_file()}
    except FileNotFoundError:
        doc_files = set()

    SPEC_CANDIDATES = {
        '1KG':  ['Especificaciones1KG.pdf',  'Especificaciones 1KG.pdf'],
        '2KG':  ['Especificaciones 2KG.pdf', 'Especificaciones2KG.pdf'],
        '4KG':  ['Especificaciones 4KG.pdf', 'Especificaciones4KG.pdf'],
        '6KG':  ['Especificaciones 6KG.pdf', 'Especificaciones6KG.pdf'],
        '10KG': ['Especificaciones 10KG.pdf', 'Especificaciones10KG.pdf'],
        '25KG': ['Especificaciones 25KG.pdf', 'Especificaciones25KG.pdf'],
        '50KG': ['Especificaciones 50KG.pdf', 'Especificaciones50KG.pdf'],
    }

    items = []
    for m in _MODELOS_KG:
        etiq_db = etiquetas_db.get(m['nombre'])
        spec_static = next((n for n in SPEC_CANDIDATES[m['kg']] if n in doc_files), None)
        items.append({
            'kg':       m['kg'],
            'nombre':   m['nombre'],
            'img_url':  f"{base}{m['img']}",
            'etiq_db':  etiq_db.archivo_delantera if etiq_db and etiq_db.archivo_delantera else None,
            'spec_db':  etiq_db.archivo_especificaciones if etiq_db and etiq_db.archivo_especificaciones else None,
            'etiq_static': m['kg'].replace(' ', '') + '.pdf' in doc_files or any(
                f"{m['kg']}.pdf" == f or f"{m['kg'].replace('KG',' KG')}.pdf" == f
                for f in doc_files
            ),
            'spec_static': spec_static is not None,
        })

    return render(request, 'etiquetas/ajuste.html', {
        'items':        items,
        'config':       config,
        'TIPOS_PAPEL':  ConfiguracionEtiqueta.TIPOS_PAPEL,
        'ORIENTACIONES': ConfiguracionEtiqueta.ORIENTACIONES,
    })


@admin_required
def impresora_certificados(request):
    return render(request, 'certificados/lista.html')


@admin_required
def certificado_recarga(request):
    return render(request, 'certificados/recarga.html')


@admin_required
def certificado_venta(request):
    return render(request, 'certificados/venta.html')


@admin_required
def certificado_capacitacion(request):
    return render(request, 'certificados/capacitacion.html')
