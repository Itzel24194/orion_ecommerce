# ================================================================
# app/controllers/pedido_controller.py
# COMPLETO — MSI SANDBOX + flujo Liverpool + DEVOLUCIONES
# ================================================================

from flask import (
    current_app, session, request, jsonify, render_template,
    flash, redirect, url_for, send_file
)
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from io import BytesIO
import random
import string
import sys
import re
import time
from app.models.pedidos_model import Pedido
from app.models.productos_model import Producto
from app.models.devoluciones_model import Devolucion

try:
    from app.models.marketplace_model import Vendedor
    MARKETPLACE_OK = True
except ImportError:
    Vendedor = None
    MARKETPLACE_OK = False
    print("ℹ️ Módulo Marketplace no disponible (opcional)")


CONEKTA_MSI_PLAZOS = [3, 6, 9, 12, 18, 24]
SANDBOX_MODE = True
DIAS_LIMITE_DEVOLUCION = 30

ESTADOS_DEV_BLOQUEANTES = ('solicitada', 'aprobada', 'en_transito', 'recibida', 'reembolsada')
ESTADOS_DEV_ACTIVOS     = ('solicitada', 'aprobada', 'en_transito', 'recibida')


# ================================================================
# ROLES
# ================================================================

def normalizar_rol(rol):
    if not rol:
        return 'cliente'
    rol = rol.lower().strip()
    if rol in ['administrador', 'admin', 'superadmin', 'root']:
        return 'admin'
    return rol


# ================================================================
# HELPERS GENERALES
# ================================================================

def _safe_items_list(pedido):
    if not pedido:
        return []
    raw = pedido.get('items')
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return list(raw.values())
    if raw is None or callable(raw):
        return []
    try:
        if hasattr(raw, '__iter__') and not isinstance(raw, str):
            return list(raw)
    except Exception:
        pass
    return []


def _enriquecer_items(items):
    if not items:
        return []
    for item in items:
        if not item.get('imagen'):
            item['imagen'] = 'default.jpg'
        if not item.get('foto'):
            item['foto'] = item['imagen']
        if not item.get('id') and item.get('producto_id'):
            item['id'] = item['producto_id']
        if not item.get('producto_id') and item.get('id'):
            item['producto_id'] = item['id']
        # ⭐ Nombre traducido del producto (la plantilla usa el español si
        # el producto ya no existe o no tiene traducción).
        if not item.get('nombre_i18n'):
            try:
                prod = Producto.obtener_por_id(item.get('id') or item.get('producto_id'))
                if prod:
                    item['nombre_i18n'] = prod.get('nombre_i18n') or {}
            except Exception:
                pass
    return items


def generar_codigo_recogida():
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))


def calcular_descuento_volumen(total_unidades, subtotal):
    porcentaje = 0
    if total_unidades >= 200: porcentaje = 25
    elif total_unidades >= 150: porcentaje = 20
    elif total_unidades >= 100: porcentaje = 15
    elif total_unidades >= 50: porcentaje = 10
    elif total_unidades >= 25: porcentaje = 7
    elif total_unidades >= 10: porcentaje = 5
    descuento = subtotal * (porcentaje / 100) if porcentaje > 0 else 0
    return descuento, porcentaje


def _generar_numero_pedido(year=None):
    db = current_app.db
    if year is None:
        year = datetime.utcnow().year

    contador_id = f'contador_pedidos_{year}'

    try:
        if not db.contadores.find_one({'_id': contador_id}):
            ultimo = db.pedidos.find_one(
                {'numero_pedido': {'$regex': f'^ORION-{year}-'}},
                sort=[('numero_pedido', -1)]
            )
            inicial = 0
            if ultimo and ultimo.get('numero_pedido'):
                try:
                    inicial = int(ultimo['numero_pedido'].rsplit('-', 1)[-1])
                except (ValueError, IndexError):
                    inicial = 0
            db.contadores.update_one(
                {'_id': contador_id},
                {'$setOnInsert': {'secuencia': inicial}},
                upsert=True
            )
    except Exception as e:
        print(f"⚠️ [Pedido] No se pudo inicializar contador: {e}", file=sys.stderr)

    try:
        resultado = db.contadores.find_one_and_update(
            {'_id': contador_id},
            {'$inc': {'secuencia': 1}},
            upsert=True,
            return_document=True
        )
        if resultado and 'secuencia' in resultado:
            numero = f"ORION-{year}-{str(resultado['secuencia']).zfill(4)}"
            if not db.pedidos.find_one({'numero_pedido': numero}):
                return numero

            for _ in range(50):
                resultado = db.contadores.find_one_and_update(
                    {'_id': contador_id},
                    {'$inc': {'secuencia': 1}},
                    return_document=True
                )
                numero = f"ORION-{year}-{str(resultado['secuencia']).zfill(4)}"
                if not db.pedidos.find_one({'numero_pedido': numero}):
                    return numero
    except Exception as e:
        print(f"⚠️ [Pedido] Error con contador atómico: {e}", file=sys.stderr)

    for _ in range(100):
        count = db.pedidos.count_documents({}) + 1
        numero = f"ORION-{year}-{str(count).zfill(4)}"
        if not db.pedidos.find_one({'numero_pedido': numero}):
            return numero

    return f"ORION-{year}-{int(time.time() * 1000) % 1000000:06d}"


# ================================================================
# MARKETPLACE — COMISIONES
# ================================================================

def _procesar_comisiones_marketplace(items, pedido_id=None, numero_pedido=None):
    if not MARKETPLACE_OK or Vendedor is None:
        return {'procesados': 0, 'vendedores': {}, 'errores': ['Marketplace no disponible']}
    if not items:
        return {'procesados': 0, 'vendedores': {}, 'errores': []}

    db = current_app.db
    resumen = {'procesados': 0, 'vendedores': {}, 'errores': []}
    agrupado = {}

    for item in items:
        vid = item.get('vendedor_id')
        if not vid:
            continue
        try:
            cantidad = int(item.get('cantidad', 1) or 1)
            precio = float(item.get('precio', 0) or 0)
        except (ValueError, TypeError):
            continue

        if vid not in agrupado:
            agrupado[vid] = {'ventas': 0, 'subtotal': 0.0, 'items': []}

        agrupado[vid]['ventas'] += cantidad
        agrupado[vid]['subtotal'] += precio * cantidad
        agrupado[vid]['items'].append({
            'nombre': item.get('nombre', ''),
            'cantidad': cantidad,
            'precio': precio,
        })

    if not agrupado:
        return resumen

    ahora = datetime.utcnow()

    for vid, data in agrupado.items():
        try:
            vendedor = Vendedor.obtener_por_id(db, vid)
            if not vendedor:
                resumen['errores'].append(f'Vendedor {vid} no encontrado')
                continue
            if vendedor.get('estado') != 'aprobado':
                resumen['errores'].append(f'Vendedor {vendedor.get("nombre_tienda")} no aprobado')
                continue

            comision_pct = float(vendedor.get('comision_pct', 15.0))
            subtotal = round(data['subtotal'], 2)
            comision = round(subtotal * (comision_pct / 100.0), 2)

            db[Vendedor.COLLECTION].update_one(
                {'_id': vendedor['_id']},
                {
                    '$inc': {
                        'metricas.ventas':     1,
                        'metricas.ingresos':   subtotal,
                        'metricas.comisiones': comision,
                    },
                    '$set': {'updated_at': ahora},
                }
            )

            try:
                db['comisiones_marketplace'].insert_one({
                    'vendedor_id':     str(vendedor['_id']),
                    'vendedor_nombre': vendedor.get('nombre_tienda', ''),
                    'pedido_id':       str(pedido_id) if pedido_id else None,
                    'numero_pedido':   numero_pedido,
                    'items':           data['items'],
                    'ventas':          data['ventas'],
                    'subtotal':        subtotal,
                    'comision_pct':    comision_pct,
                    'comision':        comision,
                    'neto_vendedor':   round(subtotal - comision, 2),
                    'estado':          'pendiente_pago',
                    'created_at':      ahora,
                })
            except Exception as e:
                print(f"ℹ️ [Marketplace] No se pudo registrar auditoría: {e}", file=sys.stderr)

            resumen['procesados'] += 1
            resumen['vendedores'][str(vendedor['_id'])] = {
                'nombre':   vendedor.get('nombre_tienda', ''),
                'ventas':   data['ventas'],
                'subtotal': subtotal,
                'comision': comision,
                'neto':     round(subtotal - comision, 2),
            }
        except Exception as e:
            resumen['errores'].append(f'Error vendedor {vid}: {e}')

    return resumen


# ================================================================
# LEALTAD
# ================================================================

def _obtener_beneficios_lealtad(usuario_id, subtotal, tipo_envio='domicilio'):
    try:
        from app.services.lealtad_service import LealtadService
        beneficios = LealtadService.calcular_beneficios_checkout(usuario_id, subtotal)
        envio_gratis = beneficios.get('envio_gratis', False) and tipo_envio == 'domicilio'
        return {
            'descuento_lealtad': beneficios.get('descuento_lealtad', 0),
            'envio_gratis': envio_gratis,
            'puntos_a_ganar': beneficios.get('puntos_a_ganar', 0),
            'multiplicador': beneficios.get('multiplicador', 1.0),
            'nivel': beneficios.get('nivel', 'Bronce'),
            'emoji_nivel': beneficios.get('emoji_nivel', '🥉'),
            'color_nivel': beneficios.get('color_nivel', '#CD7F32')
        }
    except Exception as e:
        print(f"[Lealtad] Error: {e}", file=sys.stderr)
        return {
            'descuento_lealtad': 0, 'envio_gratis': False, 'puntos_a_ganar': 0,
            'multiplicador': 1.0, 'nivel': 'Bronce',
            'emoji_nivel': '🥉', 'color_nivel': '#CD7F32'
        }


def _procesar_lealtad_compra(usuario_id, total, numero_pedido):
    try:
        from app.services.lealtad_service import LealtadService
        return LealtadService.procesar_compra(
            usuario_id=usuario_id, monto=total, numero_pedido=numero_pedido
        )
    except Exception as e:
        print(f"[Lealtad] Error: {e}", file=sys.stderr)
        return None


def _revertir_lealtad_pedido(usuario_id, puntos_a_revertir, motivo="Pedido cancelado"):
    try:
        from app.models.lealtad_model import Lealtad
        if puntos_a_revertir and puntos_a_revertir > 0:
            Lealtad.ajustar_puntos(usuario_id=usuario_id, puntos=-puntos_a_revertir, motivo=motivo)
            return True
    except Exception as e:
        print(f"[Lealtad] Error: {e}", file=sys.stderr)
    return False


def _procesar_cashback_monedero(usuario_id, total, nivel_cliente, pedido_id):
    try:
        from app.models.monedero_model import Monedero
        nivel_valido = nivel_cliente if nivel_cliente in Monedero.CASHBACK_POR_NIVEL else 'Bronce'
        return Monedero.aplicar_cashback(
            usuario_id=usuario_id, monto_compra=float(total or 0),
            nivel_cliente=nivel_valido, pedido_id=str(pedido_id)
        ) or 0
    except Exception as e:
        print(f"[Monedero] Error: {e}", file=sys.stderr)
        return 0


def _revertir_cashback_pedido(usuario_id, monto_cashback, motivo="Pedido cancelado"):
    try:
        from app.models.monedero_model import Monedero
        if not monto_cashback or monto_cashback <= 0:
            return False
        if not Monedero.obtener_por_usuario(usuario_id):
            return False
        Monedero.collection.update_one(
            {'usuario_id': str(usuario_id)},
            {'$inc': {'saldo': -float(monto_cashback),
                      'cashback_historico': -float(monto_cashback)},
             '$set': {'updated_at': datetime.utcnow()}}
        )
        Monedero._registrar_movimiento(usuario_id, 'cashback_revertido',
                                        -float(monto_cashback), motivo)
        return True
    except Exception as e:
        print(f"[Monedero] Error: {e}", file=sys.stderr)
        return False


# ================================================================
# CARRITO HELPERS
# ================================================================

def _obtener_carrito_usuario(usuario_id):
    db = current_app.db
    carrito_sesion = session.get('carrito', [])
    if carrito_sesion:
        return list(carrito_sesion)
    try:
        usuario_oid = usuario_id if isinstance(usuario_id, ObjectId) else ObjectId(str(usuario_id))
        carrito_db = list(db.carrito.find({'usuario_id': usuario_oid}))
        if carrito_db:
            return carrito_db
    except Exception:
        pass
    try:
        carrito_db_str = list(db.carrito.find({'usuario_id': str(usuario_id)}))
        if carrito_db_str:
            return carrito_db_str
    except Exception:
        pass
    return []


def _vaciar_carrito_usuario(usuario_id):
    db = current_app.db
    session['carrito'] = []
    session['carrito_para_guardar'] = []
    session.modified = True
    try:
        usuario_oid = usuario_id if isinstance(usuario_id, ObjectId) else ObjectId(str(usuario_id))
        db.carrito.delete_many({'usuario_id': usuario_oid})
    except Exception:
        pass
    try:
        db.carrito.delete_many({'usuario_id': str(usuario_id)})
    except Exception:
        pass


def _normalizar_items_para_guardar(carrito_items):
    items = []
    for item in carrito_items:
        producto = None
        try:
            producto = Producto.obtener_por_id(item.get('id'))
        except Exception:
            pass
        imagen = 'default.jpg'
        if producto:
            fotos = producto.get('fotos', [])
            if fotos:
                imagen = fotos[0]
        atributos = item.get('atributos', {}) or {}
        for k, v in list(atributos.items()):
            if isinstance(v, str):
                atributos[k] = ' '.join(v.split())

        vendedor_id = None
        vendedor_nombre = ''
        if item.get('vendedor_id'):
            vendedor_id = item.get('vendedor_id')
            vendedor_nombre = item.get('vendedor_nombre', '')
        elif producto and producto.get('vendedor_id'):
            vendedor_id = producto.get('vendedor_id')
            vendedor_nombre = producto.get('vendedor_nombre', '')

        item_normalizado = {
            'id': str(item.get('id', '')),
            'producto_id': str(item.get('id', '')),
            'nombre': str(item.get('nombre', 'Producto')),
            'precio': float(item.get('precio', 0)),
            'cantidad': int(item.get('cantidad', 1)),
            'atributos': atributos,
            'imagen': item.get('imagen') or item.get('foto') or imagen,
            'foto': item.get('foto') or item.get('imagen') or imagen,
            'sku': str(item.get('sku', ''))
        }

        if vendedor_id:
            item_normalizado['vendedor_id'] = str(vendedor_id)
            item_normalizado['vendedor_nombre'] = vendedor_nombre

        items.append(item_normalizado)
    return items


def _es_oid_valido(s):
    try:
        ObjectId(str(s))
        return True
    except Exception:
        return False


def _buscar_tarjeta_guardada(usuario_id, tarjeta_id):
    db = current_app.db
    usuario_id_str = str(usuario_id)
    tarjeta_id = (tarjeta_id or '').strip()
    if not tarjeta_id:
        return None

    filtro_usuario = [{'usuario_id': usuario_id_str}]
    if _es_oid_valido(usuario_id_str):
        filtro_usuario.append({'usuario_id': ObjectId(usuario_id_str)})

    todas = list(db.metodos_pago.find({'$or': filtro_usuario}))

    for t in todas:
        if str(t.get('id') or '') == tarjeta_id:
            return t
        if str(t.get('_id') or '') == tarjeta_id:
            return t

    if len(tarjeta_id) >= 6:
        for t in todas:
            stored_id = str(t.get('id') or '')
            stored_oid = str(t.get('_id') or '')
            if stored_id and (tarjeta_id in stored_id or stored_id.startswith(tarjeta_id)):
                return t
            if stored_oid and (tarjeta_id in stored_oid or stored_oid.startswith(tarjeta_id)):
                return t

    if len(todas) == 1:
        return todas[0]

    return None


# ================================================================
# DEVOLUCIONES — HELPERS
# ================================================================

def _devolucion_reembolsada_previa(db, pedido_id):
    try:
        return db.devoluciones.find_one({
            'pedido_id': str(pedido_id),
            'estado': 'reembolsada',
        })
    except Exception:
        return None


def _cargar_devoluciones_por_pedido(usuario_id):
    db = current_app.db
    out = {}
    try:
        devs = Devolucion.listar_por_usuario(db, usuario_id, limite=200)
        for d in devs:
            d_fmt = Devolucion.formatear(d)
            pid = d_fmt.get('pedido_id')
            if pid and pid not in out:
                out[pid] = d_fmt
    except Exception as e:
        print(f'[Devoluciones] Error cargando: {e}', file=sys.stderr)
    return out


def _puede_devolver(pedido, devoluciones_por_pedido):
    if pedido.get('estado') != 'entregado':
        return False

    fecha_entrega = (pedido.get('fecha_entrega_real')
                     or pedido.get('fecha_entrega')
                     or pedido.get('updated_at'))
    if fecha_entrega:
        try:
            if isinstance(fecha_entrega, str):
                fecha_entrega = datetime.fromisoformat(fecha_entrega.replace('Z', '+00:00'))
            if datetime.utcnow() - fecha_entrega.replace(tzinfo=None) > timedelta(days=DIAS_LIMITE_DEVOLUCION):
                return False
        except Exception:
            pass

    dev = devoluciones_por_pedido.get(str(pedido.get('_id')))
    if dev and dev.get('estado') in ESTADOS_DEV_BLOQUEANTES:
        return False
    return True


def _get_pid(it):
    """Obtiene el id del producto sin importar la clave usada."""
    if not isinstance(it, dict):
        return ''
    return str(it.get('id') or it.get('producto_id') or '')


def _build_item_devolucion(base_item, cantidad, precio, subtotal):
    """
    ⭐ Construye un item de devolución conservando los datos del vendedor.
    El modelo Devolucion.crear() usa 'vendedor_id' para construir
    'vendedores_ids' y filtrar por seller en la vista del vendedor.
    """
    item = {
        'producto_id': _get_pid(base_item),
        'nombre': base_item.get('nombre') or 'Producto',
        'imagen': base_item.get('imagen') or base_item.get('foto') or '',
        'cantidad': cantidad,
        'precio': precio,
        'subtotal': subtotal,
    }
    vid = base_item.get('vendedor_id')
    if vid:
        item['vendedor_id'] = str(vid)
        item['vendedor_nombre'] = base_item.get('vendedor_nombre') or ''
    return item


def _revertir_comisiones_devolucion(db, devolucion):
    """
    ⭐ NUEVO: cuando una devolución se marca como 'reembolsada',
    revierte las comisiones de marketplace de los items devueltos.

    - Decrementa metricas.ventas / ingresos / comisiones del vendedor
    - Marca el registro en 'comisiones_marketplace' como 'reembolsada'
    """
    if not MARKETPLACE_OK or Vendedor is None:
        return {'procesados': 0, 'errores': ['Marketplace no disponible']}

    items = devolucion.get('items') or []
    if not items:
        return {'procesados': 0, 'errores': []}

    pedido_id = str(devolucion.get('pedido_id') or '')
    agrupado = {}

    for item in items:
        vid = item.get('vendedor_id')
        if not vid:
            continue
        try:
            cantidad = int(item.get('cantidad', 1) or 1)
            precio = float(item.get('precio', 0) or 0)
        except (ValueError, TypeError):
            continue
        if vid not in agrupado:
            agrupado[vid] = {'unidades': 0, 'subtotal': 0.0}
        agrupado[vid]['unidades'] += cantidad
        agrupado[vid]['subtotal'] += precio * cantidad

    if not agrupado:
        return {'procesados': 0, 'errores': []}

    ahora = datetime.utcnow()
    procesados = 0
    errores = []

    for vid, data in agrupado.items():
        try:
            vendedor = Vendedor.obtener_por_id(db, vid)
            if not vendedor:
                errores.append(f'Vendedor {vid} no encontrado')
                continue

            comision_pct = float(vendedor.get('comision_pct', 15.0))
            subtotal = round(data['subtotal'], 2)
            comision = round(subtotal * (comision_pct / 100.0), 2)

            db[Vendedor.COLLECTION].update_one(
                {'_id': vendedor['_id']},
                {
                    '$inc': {
                        'metricas.ventas':     -data['unidades'],
                        'metricas.ingresos':   -subtotal,
                        'metricas.comisiones': -comision,
                    },
                    '$set': {'updated_at': ahora},
                }
            )

            try:
                db['comisiones_marketplace'].update_one(
                    {
                        'vendedor_id': str(vendedor['_id']),
                        'pedido_id':   pedido_id,
                        'estado':      'pendiente_pago',
                    },
                    {'$set': {
                        'estado':               'reembolsada',
                        'reembolsado_en':       ahora,
                        'monto_reembolsado':    subtotal,
                        'comision_reembolsada': comision,
                    }}
                )
            except Exception as e:
                print(f'⚠️ [Comisiones] Auditoría: {e}', file=sys.stderr)

            procesados += 1
        except Exception as e:
            errores.append(f'Error vendedor {vid}: {e}')

    return {'procesados': procesados, 'errores': errores}


# ================================================================
# CARRITO Y CHECKOUT
# ================================================================


def _guardar_direccion_usuario(db, usuario_id, direccion):
    """
    ⭐ Guarda en usuario.direcciones la dirección registrada en el checkout,
    para que aparezca en "Mis direcciones" y no haya que escribirla de nuevo.
    No duplica: si ya existe una igual (calle+numero+colonia+cp+ciudad),
    no se guarda otra vez. La primera dirección queda como predeterminada.
    """
    if not direccion or not isinstance(direccion, dict):
        return False
    calle = str(direccion.get('calle') or '').strip()
    numero = str(direccion.get('numero') or '').strip()
    colonia = str(direccion.get('colonia') or '').strip()
    cp = str(direccion.get('cp') or '').strip()
    ciudad = str(direccion.get('ciudad') or '').strip()
    if not (calle and numero and colonia and cp):
        return False
    try:
        usuario = db.usuarios.find_one({'_id': ObjectId(str(usuario_id))})
    except Exception:
        return False
    if not usuario:
        return False
    existentes = usuario.get('direcciones') or []

    def _norm(s):
        return str(s or '').strip().lower()

    for d in existentes:
        if (_norm(d.get('calle')) == _norm(calle)
                and _norm(d.get('numero')) == _norm(numero)
                and _norm(d.get('colonia')) == _norm(colonia)
                and _norm(d.get('cp')) == _norm(cp)
                and _norm(d.get('ciudad')) == _norm(ciudad)):
            return False
    nueva = {
        'calle': calle,
        'numero': numero,
        'colonia': colonia,
        'cp': cp,
        'ciudad': ciudad,
        'estado': str(direccion.get('estado') or '').strip(),
        'referencias': str(direccion.get('referencias') or '').strip(),
        'nombre': 'Casa',
        'predeterminada': len(existentes) == 0,
    }
    try:
        db.usuarios.update_one(
            {'_id': usuario['_id']},
            {'$push': {'direcciones': nueva}}
        )
        print(f"[Checkout] Dirección guardada en Mis direcciones: {calle} {numero}, {colonia} (usuario {usuario_id})", file=sys.stderr)
        return True
    except Exception as e:
        print(f"⚠️ [Checkout] No se pudo guardar la dirección: {e}", file=sys.stderr)
        return False



# ================================================================
# STOCK — DESCONTAR AL COMPRAR Y DETECTAR AGOTADO
# ================================================================

def _indice_variante(vs, sku, color, tam, estricto=False):
    """
    Índice de la variante que corresponde al item del carrito.
    1) por SKU, 2) por color+talla, 3) por un solo atributo,
    4) si solo hay una variante es esa.
    Si no es estricto y nada coincidió, devuelve la variante con más
    stock, para que el total baje aunque el item no traiga atributos.
    """
    if not vs:
        return None
    if sku:
        for i, v in enumerate(vs):
            if isinstance(v, dict) and str(v.get('sku') or '').strip() == sku:
                return i
    if color or tam:
        for i, v in enumerate(vs):
            if not isinstance(v, dict):
                continue
            vc = str(v.get('color') or '').strip().lower()
            vt = str(v.get('tamano') or v.get('talla') or '').strip().lower()
            if color and tam:
                if vc == color and vt == tam:
                    return i
            elif color:
                if vc == color:
                    return i
            elif tam:
                if vt == tam:
                    return i
    if len(vs) == 1:
        return 0
    if estricto:
        return None
    mejor, mejor_stock = None, -1
    for i, v in enumerate(vs):
        if isinstance(v, dict):
            s = int(v.get('stock', 0) or 0)
            if s > mejor_stock:
                mejor, mejor_stock = i, s
    return mejor


def _stock_disponible_de_item(producto, item):
    """
    Stock disponible para un item del carrito.
    Devuelve None si el producto no lleva control de stock
    o si no se puede identificar su variante (en ese caso no se bloquea).
    """
    atributos = item.get('atributos') or {}
    sku = str(item.get('sku') or '').strip()
    color = str(atributos.get('color') or '').strip().lower()
    tam = str(atributos.get('tamano') or atributos.get('talla') or '').strip().lower()
    for key in ('variantes', 'variables'):
        vs = producto.get(key)
        if isinstance(vs, list) and vs:
            idx = _indice_variante(vs, sku, color, tam, estricto=True)
            if idx is not None and isinstance(vs[idx], dict):
                return int(vs[idx].get('stock', 0) or 0)
            if not (sku or color or tam):
                return sum(int(v.get('stock', 0) or 0) for v in vs if isinstance(v, dict))
            return None
    if 'stock' in producto:
        return int(producto.get('stock', 0) or 0)
    return None


def _verificar_stock_disponible(items):
    """
    Revisa que haya stock suficiente para cada item.
    Devuelve [(nombre, disponible, solicitado), ...] con los que no alcanzan.
    """
    problemas = []
    for item in items or []:
        try:
            pid = item.get('id') or item.get('producto_id')
            if not pid:
                continue
            cantidad = int(item.get('cantidad', 1) or 1)
            if cantidad <= 0:
                continue
            try:
                producto = Producto.obtener_por_id(pid)
            except Exception:
                producto = None
            if not producto:
                continue
            disponible = _stock_disponible_de_item(producto, item)
            if disponible is None:
                continue
            if cantidad > disponible:
                problemas.append((item.get('nombre') or 'Producto', disponible, cantidad))
        except Exception:
            continue
    return problemas


def _ajustar_stock(db, items, factor):
    """
    Ajusta el stock de los productos de un pedido.
    factor=-1 descuenta (compra), factor=+1 devuelve (cancelación).
    Descuenta la variante que corresponde (color+talla/SKU) y, si el
    producto también tiene stock a nivel producto, lo mantiene sincronizado.
    Nunca deja el stock en negativo. Devuelve cuántos productos se actualizaron.
    """
    actualizados = 0
    for item in items or []:
        try:
            pid = item.get('id') or item.get('producto_id')
            if not pid:
                continue
            cantidad = int(item.get('cantidad', 1) or 1)
            if cantidad <= 0:
                continue
            try:
                producto = Producto.obtener_por_id(pid)
            except Exception:
                producto = None
            if not producto:
                continue

            atributos = item.get('atributos') or {}
            sku = str(item.get('sku') or '').strip()
            color = str(atributos.get('color') or '').strip().lower()
            tam = str(atributos.get('tamano') or atributos.get('talla') or '').strip().lower()

            cambios = {}
            for key in ('variables', 'variantes'):
                vs = producto.get(key)
                if not isinstance(vs, list) or not vs:
                    continue
                idx = _indice_variante(vs, sku, color, tam)
                if idx is None:
                    continue
                nueva = [dict(v) if isinstance(v, dict) else v for v in vs]
                stock_v = int(nueva[idx].get('stock', 0) or 0)
                nueva[idx]['stock'] = max(0, stock_v + factor * cantidad)
                cambios[key] = nueva

            if 'stock' in producto:
                cambios['stock'] = max(0, int(producto.get('stock', 0) or 0) + factor * cantidad)

            if not cambios:
                continue
            cambios['updated_at'] = datetime.utcnow()
            db.productos.update_one({'_id': producto['_id']}, {'$set': cambios})
            actualizados += 1
            print(f"[Stock] {'-' if factor < 0 else '+'}{cantidad} {producto.get('nombre')} "
                  f"(variante {color}/{tam})", file=sys.stderr)
        except Exception as e:
            print(f"⚠️ [Stock] {e}", file=sys.stderr)
    return actualizados


def _descontar_stock(db, items):
    """Descuenta el stock al crear el pedido."""
    return _ajustar_stock(db, items, -1)


def _restaurar_stock(db, items):
    """Devuelve el stock cuando un pedido se cancela."""
    return _ajustar_stock(db, items, +1)


# ================================================================
# ⭐ IDIOMA / MONEDA ACTIVOS (nombres traducidos y precios)
# ================================================================
# Igual que en producto_controller.py: el idioma y la moneda vienen
# de la sesion (los pone actualizar_preferencias_idioma al guardar)
# y la tasa es la misma conversion en vivo de user_controller.
_MONEDAS_SIN_DECIMALES_CARRITO = ('JPY', 'CLP', 'COP', 'ARS')


def _moneda_activa_carrito():
    """Devuelve (moneda, simbolo, tasa, decimales) segun la sesion."""
    moneda = (session.get('moneda') or 'MXN').upper()
    try:
        from app.controllers.user_controller import (
            _obtener_tipos_cambio_reales, SIMBOLOS_MONEDA)
        tasas = _obtener_tipos_cambio_reales()
        simbolo = SIMBOLOS_MONEDA.get(moneda, '$')
    except Exception:
        tasas = {'MXN': 1.0}
        simbolo = '$'
    tasa = float(tasas.get(moneda, 1.0) or 1.0)
    decimales = 0 if moneda in _MONEDAS_SIN_DECIMALES_CARRITO else 2
    return moneda, simbolo, tasa, decimales


def _ctx_moneda_carrito():
    """Dict con las 4 variables de moneda para el render_template."""
    moneda, simbolo, tasa, decimales = _moneda_activa_carrito()
    return {'moneda': moneda, 'simbolo': simbolo,
            'tasa': tasa, 'decimales': decimales}


def carrito_checkout():
    if 'user_id' not in session:
        flash('Inicia sesión para realizar tu pedido', 'warning')
        return redirect(url_for('web.login'))

    db = current_app.db
    usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario:
        flash('Usuario no encontrado', 'danger')
        return redirect(url_for('web.login'))

    # ⭐ El carrito vive en sesión O en db.carrito: si solo se mira la sesión,
    # un cliente con productos guardados en la BD veía el catálogo en vez
    # del carrito. Y si está vacío de verdad, se muestra el carrito vacío
    # (la plantilla ya tiene ese estado), no se manda al catálogo.
    carrito_items = _obtener_carrito_usuario(session['user_id'])
    print(f"[carrito] usuario={session['user_id']} sesion={len(session.get('carrito') or [])} items={len(carrito_items)}", file=sys.stderr)

    items_enriquecidos = []
    for item in carrito_items:
        producto = Producto.obtener_por_id(item.get('id'))
        if producto:
            fotos = producto.get('fotos', [])
            imagen = fotos[0] if fotos else 'default.jpg'
            atributos = item.get('atributos', {})
            for k, v in list(atributos.items()):
                if isinstance(v, str):
                    atributos[k] = ' '.join(v.split())

            vend_id = item.get('vendedor_id') or producto.get('vendedor_id')
            vend_nombre = item.get('vendedor_nombre') or producto.get('vendedor_nombre', '')

            item_enr = {
                'id': item.get('id'), 'nombre': item.get('nombre', 'Producto'),
                'nombre_i18n': producto.get('nombre_i18n') or {},
                'precio': float(item.get('precio', 0)),
                'cantidad': int(item.get('cantidad', 1)),
                'atributos': atributos, 'imagen': imagen, 'foto': imagen,
                'sku': item.get('sku', '')
            }
            if vend_id:
                item_enr['vendedor_id'] = str(vend_id)
                item_enr['vendedor_nombre'] = vend_nombre

            items_enriquecidos.append(item_enr)
        else:
            items_enriquecidos.append(item)

    session['carrito_para_guardar'] = items_enriquecidos
    session.modified = True

    subtotal = sum(float(i.get('precio', 0)) * int(i.get('cantidad', 1)) for i in items_enriquecidos)
    iva = subtotal * 0.16
    total_unidades = sum(int(i.get('cantidad', 0)) for i in items_enriquecidos)

    cupon_aplicado = session.get('cupon_aplicado')
    promocion_aplicada = session.get('promocion_aplicada')
    descuento_cupon = cupon_aplicado.get('descuento', 0) if cupon_aplicado else 0
    descuento_promocion = promocion_aplicada.get('descuento', 0) if promocion_aplicada else 0

    beneficios_lealtad = _obtener_beneficios_lealtad(session['user_id'], subtotal, 'domicilio')
    descuento_lealtad = beneficios_lealtad.get('descuento_lealtad', 0)
    descuento_volumen, porcentaje_descuento = calcular_descuento_volumen(total_unidades, subtotal)
    descuento_total = descuento_volumen + descuento_lealtad + descuento_cupon + descuento_promocion

    subtotal_con_descuentos = subtotal - descuento_total
    envio = 0 if not items_enriquecidos else (199.00 if total_unidades >= 50 else 99.00)
    if beneficios_lealtad.get('envio_gratis'):
        envio = 0
    total_carrito = subtotal_con_descuentos + iva + envio

    if request.method == 'POST':
        return procesar_checkout()

    tiendas = []
    config = db.configuracion.find_one({'_id': 'tiendas'})
    if config:
        tiendas = config.get('tiendas', [])
    categorias = list(db.categorias.find({}))

    return render_template('tienda/carrito.html',
                         usuario=usuario,
                         carrito_items=items_enriquecidos,
                         tiendas=tiendas, categorias=categorias,
                         subtotal=subtotal, iva=iva, total_carrito=total_carrito,
                         envio=envio, total_unidades=total_unidades,
                         descuento_volumen=descuento_volumen,
                         porcentaje_descuento=porcentaje_descuento,
                         cupon_aplicado=cupon_aplicado, descuento_cupon=descuento_cupon,
                         promocion_aplicada=promocion_aplicada, descuento_promocion=descuento_promocion,
                         descuento_total=descuento_total,
                         subtotal_con_descuentos=subtotal_con_descuentos,
                         beneficios_lealtad=beneficios_lealtad,
                         descuento_lealtad=descuento_lealtad,
                         SANDBOX_MODE=True,
                         MSI_PLAZOS=CONEKTA_MSI_PLAZOS,
                         **_ctx_moneda_carrito())


def procesar_checkout():
    if 'user_id' not in session:
        flash('Inicia sesión para procesar tu pedido', 'warning')
        return redirect(url_for('web.login'))

    db = current_app.db
    try:
        usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
        if not usuario:
            flash('Usuario no encontrado', 'danger')
            return redirect(url_for('web.carrito_checkout'))

        carrito_items = _obtener_carrito_usuario(session['user_id'])
        if not carrito_items:
            flash('Tu carrito está vacío', 'warning')
            return redirect(url_for('web.ver_carrito'))

        items_para_guardar = _normalizar_items_para_guardar(carrito_items)

        # ⭐ No vender lo que ya no hay: si falta stock, no se crea el pedido.
        faltantes = _verificar_stock_disponible(items_para_guardar)
        if faltantes:
            detalle = '; '.join(f"{n} (quedan {d}, pediste {s})" for n, d, s in faltantes)
            flash(f'No hay suficiente stock: {detalle}', 'danger')
            return redirect(url_for('web.ver_carrito'))

        tipo_envio = request.form.get('tipo_envio', 'domicilio')
        metodo_pago = request.form.get('metodo_pago', 'tarjeta')
        notas = request.form.get('notas', '')

        subtotal = sum(float(i.get('precio', 0)) * int(i.get('cantidad', 1)) for i in items_para_guardar)
        iva = subtotal * 0.16
        total_unidades = sum(int(i.get('cantidad', 0)) for i in items_para_guardar)

        cupon_aplicado = session.get('cupon_aplicado')
        descuento_cupon = 0
        codigo_cupon = None
        if cupon_aplicado:
            descuento_cupon = cupon_aplicado.get('descuento', 0)
            codigo_cupon = cupon_aplicado.get('codigo')

        promocion_aplicada = session.get('promocion_aplicada')
        descuento_promocion = 0
        promocion_id = None
        if promocion_aplicada:
            descuento_promocion = promocion_aplicada.get('descuento', 0)
            promocion_id = promocion_aplicada.get('id')

        beneficios_lealtad = _obtener_beneficios_lealtad(session['user_id'], subtotal, tipo_envio)
        descuento_lealtad = beneficios_lealtad.get('descuento_lealtad', 0)
        nivel_cliente = beneficios_lealtad.get('nivel', 'Bronce')

        descuento_volumen, porcentaje_descuento = calcular_descuento_volumen(total_unidades, subtotal)
        descuento_total = descuento_volumen + descuento_cupon + descuento_promocion + descuento_lealtad
        subtotal_con_descuentos = subtotal - descuento_total

        if tipo_envio == 'click_collect':
            envio = 0
        else:
            envio = 199.00 if total_unidades >= 50 else 99.00
        if beneficios_lealtad.get('envio_gratis') and tipo_envio == 'domicilio':
            envio = 0

        total = subtotal_con_descuentos + iva + envio

        numero_pedido = _generar_numero_pedido()
        fecha_entrega = datetime.utcnow() + timedelta(days=1 if total_unidades >= 50 else 5)

        pedido = {
            'usuario_id': session['user_id'],
            'usuario_nombre': usuario.get('nombre', ''),
            'usuario_email': usuario.get('email', ''),
            'usuario_telefono': usuario.get('telefono', ''),
            'numero_pedido': numero_pedido,
            'items': items_para_guardar,
            'subtotal': round(subtotal, 2), 'iva': round(iva, 2), 'envio': round(envio, 2),
            'descuento_volumen': round(descuento_volumen, 2),
            'porcentaje_descuento': porcentaje_descuento,
            'descuento_cupon': round(descuento_cupon, 2), 'codigo_cupon': codigo_cupon,
            'descuento_promocion': round(descuento_promocion, 2), 'promocion_id': promocion_id,
            'descuento_lealtad': round(descuento_lealtad, 2), 'nivel_lealtad': nivel_cliente,
            'descuento_total': round(descuento_total, 2), 'total': round(total, 2),
            'metodo_pago': metodo_pago, 'tipo_envio': tipo_envio,
            'estado': 'pendiente', 'pago_estado': 'pendiente',
            'pago_confirmado': False,
            'stock_descontado': False,
            'notas': notas, 'total_unidades': total_unidades,
            'es_mayorista': total_unidades >= 50,
            'fecha_entrega_estimada': fecha_entrega,
            'created_at': datetime.utcnow(), 'updated_at': datetime.utcnow()
        }

        if tipo_envio == 'domicilio':
            pedido['direccion'] = {
                'calle': request.form.get('calle'),
                'numero': request.form.get('numero'),
                'colonia': request.form.get('colonia'),
                'ciudad': request.form.get('ciudad'),
                'estado': request.form.get('estado'),
                'cp': request.form.get('cp'),
                'pais': request.form.get('pais', 'México'),
                'referencias': request.form.get('referencias')
            }
        else:
            pedido['tienda_recogida'] = request.form.get('tienda_recogida')
            pedido['codigo_recogida'] = generar_codigo_recogida()

        r = db.pedidos.insert_one(pedido)
        pedido_id = str(r.inserted_id)

        # ⭐ Guardar la dirección del pago en "Mis direcciones" del cliente
        if pedido.get('direccion'):
            try:
                _guardar_direccion_usuario(db, session['user_id'], pedido['direccion'])
            except Exception as e:
                print(f"⚠️ [Checkout] No se pudo guardar la dirección: {e}", file=sys.stderr)

        # ⭐ Descontar el stock de lo comprado (y marcarlo en el pedido)
        try:
            descontados = _descontar_stock(db, items_para_guardar)
            if descontados > 0:
                db.pedidos.update_one({'_id': ObjectId(pedido_id)},
                                      {'$set': {'stock_descontado': True}})
                print(f"[Stock] Pedido {numero_pedido}: stock descontado en {descontados} producto(s)", file=sys.stderr)
        except Exception as e:
            print(f"⚠️ [Stock] No se pudo descontar: {e}", file=sys.stderr)

        try:
            _procesar_comisiones_marketplace(
                items=items_para_guardar,
                pedido_id=pedido_id,
                numero_pedido=numero_pedido,
            )
        except Exception as e:
            print(f"⚠️ [Marketplace] {e}", file=sys.stderr)

        if promocion_id:
            try:
                from app.models.promocion_model import Promocion
                Promocion.registrar_uso(promocion_id, session['user_id'], descuento_promocion)
            except Exception as e:
                print(f"⚠️ Promo: {e}", file=sys.stderr)

        resultado_lealtad = _procesar_lealtad_compra(session['user_id'], total, numero_pedido)
        if resultado_lealtad:
            db.pedidos.update_one(
                {'_id': ObjectId(pedido_id)},
                {'$set': {
                    'puntos_ganados': resultado_lealtad.get('puntos_ganados', 0),
                    'puntos_multiplicador': resultado_lealtad.get('multiplicador', 1.0),
                    'cupones_generados': resultado_lealtad.get('cupones_generados', 0)
                }}
            )

        cashback_ganado = _procesar_cashback_monedero(session['user_id'], total, nivel_cliente, pedido_id)
        if cashback_ganado > 0:
            db.pedidos.update_one(
                {'_id': ObjectId(pedido_id)},
                {'$set': {'cashback_ganado': round(cashback_ganado, 2)}}
            )

        session['carrito'] = []
        session['carrito_para_guardar'] = []
        session.pop('promocion_aplicada', None)
        session.modified = True

        mensaje = '¡Pedido creado! Confirma el pago para completar tu compra.'
        if resultado_lealtad and resultado_lealtad.get('puntos_ganados', 0) > 0:
            mensaje += f" Ganaste {resultado_lealtad['puntos_ganados']} puntos 👑"
        if cashback_ganado > 0:
            mensaje += f" y ${cashback_ganado:.2f} de cashback 💸"

        flash(mensaje, 'success')
        return redirect(url_for('web.ver_pedido', id=pedido_id))

    except Exception as e:
        print(f"❌ procesar_checkout: {str(e)}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        flash(f'Error: {str(e)}', 'danger')
        return redirect(url_for('web.ver_carrito'))


# ================================================================
# CONFIRMAR PAGO
# ================================================================

def confirmar_pago(pedido_id):
    if 'user_id' not in session:
        flash('Inicia sesión para confirmar tu pago', 'warning')
        return redirect(url_for('web.login'))

    db = current_app.db
    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(pedido_id)})
    except Exception:
        pedido = None

    if not pedido:
        flash('Pedido no encontrado', 'danger')
        return redirect(url_for('web.mis_pedidos_clientes'))

    if str(pedido.get('usuario_id')) != str(session['user_id']):
        usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
        if not usuario or normalizar_rol(usuario.get('rol')) != 'admin':
            flash('No puedes confirmar este pedido', 'danger')
            return redirect(url_for('web.mis_pedidos_clientes'))

    if pedido.get('pago_confirmado') or pedido.get('pago_estado') == 'pagado':
        flash('Este pedido ya está pagado', 'info')
        return redirect(url_for('web.ver_pedido', id=pedido_id))

    codigo_cupon = pedido.get('codigo_cupon')
    descuento_cupon = float(pedido.get('descuento_cupon', 0) or 0)

    try:
        db.pedidos.update_one(
            {'_id': ObjectId(pedido_id)},
            {'$set': {
                'estado': 'confirmado',
                'pago_estado': 'pagado',
                'pago_confirmado': True,
                'fecha_pago': datetime.utcnow(),
                'updated_at': datetime.utcnow(),
            }}
        )
    except Exception as e:
        flash(f'Error al confirmar pago: {e}', 'danger')
        return redirect(url_for('web.ver_pedido', id=pedido_id))

    if codigo_cupon:
        try:
            from app.models.cupon_model import CuponUsuario
            CuponUsuario.registrar_uso(
                usuario_id=session['user_id'],
                cupon_codigo=codigo_cupon,
                pedido_id=pedido_id,
                descuento_aplicado=descuento_cupon,
            )
        except Exception as e:
            print(f'⚠️ [Pago] No se pudo quemar cupón: {e}', file=sys.stderr)

        try:
            from app.controllers.carrito_controller import (
                _normalizar_codigo, _buscar_registro_lealtad,
            )
            registro = _buscar_registro_lealtad(session['user_id'])
            if registro:
                cupones = registro.get('cupones_personalizados') or []
                codigo_norm = _normalizar_codigo(codigo_cupon)
                modificado = False
                for i, c in enumerate(cupones):
                    if not isinstance(c, dict):
                        continue
                    cid = _normalizar_codigo(c.get('id') or c.get('codigo') or '')
                    if cid == codigo_norm and not c.get('usado'):
                        cupones[i]['usado'] = True
                        cupones[i]['usado_en'] = datetime.utcnow()
                        cupones[i]['pedido_id'] = str(pedido_id)
                        modificado = True
                        break
                if modificado:
                    db.lealtad.update_one(
                        {'_id': registro['_id']},
                        {'$set': {'cupones_personalizados': cupones}}
                    )
        except Exception as e:
            print(f'⚠️ [Pago] Error marcando lealtad: {e}', file=sys.stderr)

        session.pop('cupon_aplicado', None)
        session.modified = True

    flash('¡Pago confirmado! Tu pedido está en preparación.', 'success')
    return redirect(url_for('web.ver_pedido', id=pedido_id))


# ================================================================
# PEDIDOS CLIENTE
# ================================================================

def mis_pedidos_clientes():
    if 'user_id' not in session:
        flash('Inicia sesión para ver tus pedidos', 'warning')
        return redirect(url_for('web.login'))

    db = current_app.db
    pedidos = list(db.pedidos.find({'usuario_id': session['user_id']}).sort('created_at', -1))

    devoluciones_por_pedido = _cargar_devoluciones_por_pedido(session['user_id'])

    for pedido in pedidos:
        pedido['_id'] = str(pedido['_id'])
        pedido['items_list'] = _safe_items_list(pedido)
        _enriquecer_items(pedido['items_list'])
        pedido['items'] = pedido['items_list']
        pedido.setdefault('total', 0)
        pedido['puede_cancelar'] = pedido.get('estado') in ['pendiente', 'confirmado']
        pedido['puede_devolver'] = _puede_devolver(pedido, devoluciones_por_pedido)
        pedido['devolucion'] = devoluciones_por_pedido.get(pedido['_id'])

    categorias = list(db.categorias.find({}))

    return render_template(
        'tienda/mis_pedidos_clientes.html',
        pedidos=pedidos,
        categorias=categorias,
        devoluciones_por_pedido=devoluciones_por_pedido,
        MOTIVOS_DEVOLUCION=Devolucion.MOTIVOS,
        DIAS_LIMITE_DEVOLUCION=DIAS_LIMITE_DEVOLUCION,
    )


def ver_pedido(id):
    if 'user_id' not in session:
        flash('Inicia sesión para ver tus pedidos', 'warning')
        return redirect(url_for('web.login'))

    db = current_app.db
    try:
        pedido = None
        try:
            pedido = db.pedidos.find_one({'_id': ObjectId(id), 'usuario_id': session['user_id']})
        except Exception:
            pass
        if not pedido:
            pedido = db.pedidos.find_one({'numero_pedido': id, 'usuario_id': session['user_id']})
        if not pedido:
            pedido = db.pedidos.find_one({'_id': id, 'usuario_id': session['user_id']})
        if not pedido:
            flash('Pedido no encontrado', 'danger')
            return redirect(url_for('web.mis_pedidos_clientes'))

        pedido['_id'] = str(pedido['_id'])
        pedido['items_list'] = _safe_items_list(pedido)
        _enriquecer_items(pedido['items_list'])
        pedido['items'] = pedido['items_list']
        pedido.setdefault('total', 0)

        devolucion = None
        try:
            dev = Devolucion.obtener_activa_por_pedido(db, pedido['_id'], session['user_id'])
            if dev:
                devolucion = Devolucion.formatear(dev)
        except Exception:
            pass

        puede_devolver = _puede_devolver(
            pedido, {pedido['_id']: devolucion} if devolucion else {}
        )

        categorias = list(db.categorias.find({}))

        return render_template(
            'tienda/detalle_pedido.html',
            pedido=pedido,
            categorias=categorias,
            devolucion=devolucion,
            puede_devolver=puede_devolver,
            MOTIVOS_DEVOLUCION=Devolucion.MOTIVOS,
            **_ctx_moneda_carrito()
        )
    except Exception as e:
        flash(f'Error: {str(e)}', 'danger')
        return redirect(url_for('web.mis_pedidos_clientes'))


def cancelar_pedido(id):
    if 'user_id' not in session:
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401
    db = current_app.db
    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(id), 'usuario_id': session['user_id']})
        if not pedido:
            return jsonify({'success': False, 'message': 'Pedido no encontrado'}), 404
        if pedido.get('estado') not in ['pendiente', 'confirmado']:
            return jsonify({'success': False, 'message': 'No se puede cancelar'}), 400

        puntos = pedido.get('puntos_ganados', 0)
        cashback = pedido.get('cashback_ganado', 0)
        if puntos > 0:
            _revertir_lealtad_pedido(session['user_id'], puntos,
                f"Cancelación {pedido.get('numero_pedido')}")
        if cashback > 0:
            _revertir_cashback_pedido(session['user_id'], cashback,
                f"Cancelación {pedido.get('numero_pedido')}")

        if pedido.get('stock_descontado'):
            try:
                _restaurar_stock(db, _safe_items_list(pedido))
                print(f"[Stock] Pedido {pedido.get('numero_pedido')}: stock restaurado por cancelación", file=sys.stderr)
            except Exception as e:
                print(f"⚠️ [Stock] No se pudo restaurar: {e}", file=sys.stderr)

        db.pedidos.update_one({'_id': ObjectId(id)},
            {'$set': {'estado': 'cancelado', 'fecha_cancelacion': datetime.utcnow(),
                      'puntos_revertidos': puntos, 'cashback_revertido': cashback,
                      'stock_descontado': False}})
        return jsonify({'success': True, 'message': 'Pedido cancelado'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


def generar_codigo_recogida_api(id):
    if 'user_id' not in session:
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401
    db = current_app.db
    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(id), 'usuario_id': session['user_id']})
        if not pedido:
            return jsonify({'success': False, 'message': 'No encontrado'}), 404
        if pedido.get('tipo_envio') != 'click_collect':
            return jsonify({'success': False, 'message': 'No es Click & Collect'}), 400
        if pedido.get('estado') != 'confirmado':
            return jsonify({'success': False, 'message': 'Aún no está listo'}), 400
        codigo = generar_codigo_recogida()
        db.pedidos.update_one({'_id': ObjectId(id)},
            {'$set': {'codigo_recogida': codigo, 'estado': 'preparando',
                      'fecha_preparacion': datetime.utcnow()}})
        return jsonify({'success': True, 'codigo': codigo, 'tienda': pedido.get('tienda_recogida')})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


def confirmar_pedido(id):
    if 'user_id' not in session:
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401
    db = current_app.db
    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(id), 'usuario_id': session['user_id']})
        if not pedido:
            return jsonify({'success': False, 'message': 'No encontrado'}), 404
        if pedido.get('estado') != 'enviado':
            return jsonify({'success': False, 'message': 'No enviado'}), 400
        db.pedidos.update_one({'_id': ObjectId(id)},
            {'$set': {'estado': 'entregado', 'fecha_entrega_real': datetime.utcnow()}})
        return jsonify({'success': True, 'message': 'Confirmado'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


def rastrear_pedido():
    db = current_app.db
    if request.method == 'POST':
        numero = request.form.get('numero_pedido')
        email = request.form.get('email')
        pedido = db.pedidos.find_one({'numero_pedido': numero, 'usuario_email': email})
        if pedido:
            pedido['_id'] = str(pedido['_id'])
            pedido['items'] = _safe_items_list(pedido)
            _enriquecer_items(pedido['items'])
            categorias = list(db.categorias.find({}))
            return render_template('tienda/rastrear_pedido.html', pedido=pedido, categorias=categorias)
        flash('Pedido no encontrado', 'danger')
    categorias = list(db.categorias.find({}))
    return render_template('tienda/rastrear_pedido.html', categorias=categorias)


# ================================================================
# DEVOLUCIONES — CLIENTE
# ================================================================

def solicitar_devolucion(pedido_id):
    """POST /pedido/<pedido_id>/devolucion"""
    if 'user_id' not in session:
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401

    db = current_app.db
    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(str(pedido_id))})
    except Exception:
        return jsonify({'success': False, 'message': 'ID inválido'}), 400

    if not pedido:
        return jsonify({'success': False, 'message': 'Pedido no encontrado'}), 404

    if str(pedido.get('usuario_id', '')) != str(session['user_id']):
        return jsonify({'success': False, 'message': 'Este pedido no te pertenece'}), 403

    if pedido.get('estado') != 'entregado':
        return jsonify({'success': False,
                        'message': 'Solo puedes devolver pedidos entregados'}), 400

    fecha_entrega = (pedido.get('fecha_entrega_real')
                     or pedido.get('fecha_entrega')
                     or pedido.get('updated_at')
                     or pedido.get('created_at'))
    if fecha_entrega:
        try:
            if isinstance(fecha_entrega, str):
                fecha_entrega = datetime.fromisoformat(fecha_entrega.replace('Z', '+00:00'))
            if datetime.utcnow() - fecha_entrega.replace(tzinfo=None) > timedelta(days=DIAS_LIMITE_DEVOLUCION):
                return jsonify({
                    'success': False,
                    'message': f'El plazo de {DIAS_LIMITE_DEVOLUCION} días ya expiró'
                }), 400
        except Exception:
            pass

    reembolsada = _devolucion_reembolsada_previa(db, pedido_id)
    if reembolsada:
        return jsonify({
            'success': False,
            'message': 'Este pedido ya fue reembolsado anteriormente y no admite otra devolución'
        }), 400

    existente = Devolucion.obtener_activa_por_pedido(db, pedido_id, session['user_id'])
    if existente:
        return jsonify({
            'success': False,
            'message': 'Ya tienes una devolución en proceso para este pedido',
            'devolucion_id': str(existente['_id'])
        }), 400

    data = request.get_json() or {}
    motivo = (data.get('motivo') or 'otro').strip()
    comentarios = (data.get('comentarios') or '').strip()
    items_dev = data.get('items') or []

    if motivo not in Devolucion.MOTIVOS:
        return jsonify({'success': False, 'message': 'Motivo inválido'}), 400

    items_pedido = pedido.get('items_list') or pedido.get('items') or []
    items_devolucion = []
    total = 0.0

    if items_dev:
        for item_dev in items_dev:
            pid = _get_pid(item_dev)
            original = next((it for it in items_pedido if _get_pid(it) == pid), None)
            if not original:
                continue
            cantidad = min(int(item_dev.get('cantidad') or 1),
                           int(original.get('cantidad') or 1))
            precio = float(original.get('precio') or 0)
            subtotal = precio * cantidad
            total += subtotal
            items_devolucion.append(
                _build_item_devolucion(original, cantidad, precio, subtotal)
            )
    else:
        for it in items_pedido:
            cantidad = int(it.get('cantidad') or 1)
            precio = float(it.get('precio') or 0)
            subtotal = precio * cantidad
            total += subtotal
            items_devolucion.append(
                _build_item_devolucion(it, cantidad, precio, subtotal)
            )

    if not items_devolucion:
        return jsonify({'success': False, 'message': 'No hay productos para devolver'}), 400

    try:
        dev_id = Devolucion.crear(db, {
            'pedido_id':        str(pedido_id),
            'pedido_numero':    pedido.get('numero_pedido') or '',
            'numero_pedido':    pedido.get('numero_pedido') or '',
            'usuario_id':       str(session['user_id']),
            'usuario_nombre':   pedido.get('usuario_nombre') or session.get('nombre', 'Cliente'),
            'usuario_email':    pedido.get('usuario_email') or session.get('email', ''),
            'motivo':           motivo,
            'motivo_label':     Devolucion.MOTIVOS.get(motivo, 'Otro'),
            'comentarios':      comentarios,
            'items':            items_devolucion,
            'total':            round(total, 2),
            'monto_total':      round(total, 2),
            'estado':           'solicitada',
            'metodo_reembolso': 'original',
        })
        print(f'✅ [Devoluciones] Nueva solicitud {dev_id} (pedido {pedido_id}, ${total:.2f})',
              file=sys.stderr)
        return jsonify({
            'success': True,
            'message': 'Solicitud enviada. Te contactaremos pronto.',
            'devolucion_id': str(dev_id)
        })
    except Exception as e:
        print(f'❌ [Devoluciones] {e}', file=sys.stderr)
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': 'Error al crear la solicitud'}), 500


def verificar_devolucion_pedido(pedido_id):
    if 'user_id' not in session:
        return jsonify({'success': False}), 401
    db = current_app.db
    dev = Devolucion.obtener_activa_por_pedido(db, pedido_id, session['user_id'])
    if not dev:
        return jsonify({'success': True, 'existe': False})
    return jsonify({
        'success': True,
        'existe': True,
        'devolucion': {
            'id': str(dev['_id']),
            'estado': dev.get('estado'),
            'fecha': dev.get('created_at').strftime('%d/%m/%Y') if dev.get('created_at') else '',
        }
    })


def cancelar_devolucion(dev_id):
    if 'user_id' not in session:
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401
    db = current_app.db
    dev = Devolucion.obtener_por_id(db, dev_id)
    if not dev:
        return jsonify({'success': False, 'message': 'Devolución no encontrada'}), 404
    if str(dev.get('usuario_id', '')) != str(session['user_id']):
        return jsonify({'success': False, 'message': 'No autorizado'}), 403
    if dev.get('estado') not in ('solicitada', 'aprobada'):
        return jsonify({'success': False,
                        'message': 'Ya no puedes cancelar (fue procesada)'}), 400
    ok = Devolucion.actualizar_estado(db, dev_id, 'cancelada', motivo_admin='Cancelada por cliente')
    if ok:
        return jsonify({'success': True, 'message': 'Devolución cancelada'})
    return jsonify({'success': False, 'message': 'No se pudo cancelar'}), 500


def mis_devoluciones():
    if 'user_id' not in session:
        return redirect(url_for('web.login'))
    db = current_app.db
    devs = [Devolucion.formatear(d) for d in Devolucion.listar_por_usuario(db, session['user_id'], 100)]
    categorias = list(db.categorias.find({}))
    return render_template(
        'tienda/mis_devoluciones.html',
        devoluciones=devs,
        motivos=Devolucion.MOTIVOS,
        categorias=categorias,
    )


# ================================================================
# APIs
# ================================================================

def api_pedidos():
    if 'user_id' not in session:
        return jsonify({'error': 'No autenticado'}), 401
    db = current_app.db
    pedidos = list(db.pedidos.find({'usuario_id': session['user_id']}).sort('created_at', -1))
    for pedido in pedidos:
        pedido['_id'] = str(pedido['_id'])
        pedido['usuario_id'] = str(pedido['usuario_id'])
        pedido['items'] = _safe_items_list(pedido)
        _enriquecer_items(pedido['items'])
    return jsonify({'pedidos': pedidos})


def api_pedido(id):
    if 'user_id' not in session:
        return jsonify({'error': 'No autenticado'}), 401
    db = current_app.db
    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(id), 'usuario_id': session['user_id']})
        if not pedido:
            return jsonify({'error': 'No encontrado'}), 404
        pedido['_id'] = str(pedido['_id'])
        pedido['usuario_id'] = str(pedido['usuario_id'])
        pedido['items'] = _safe_items_list(pedido)
        _enriquecer_items(pedido['items'])
        return jsonify(pedido)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ================================================================
# ADMIN — PEDIDOS
# ================================================================

def admin_listar_pedidos():
    if 'user_id' not in session:
        flash('Inicia sesión', 'warning')
        return redirect(url_for('web.login'))
    db = current_app.db
    usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario:
        session.clear()
        return redirect(url_for('web.login'))
    if normalizar_rol(usuario.get('rol')) != 'admin':
        flash('Sin permisos', 'danger')
        return redirect(url_for('web.raiz_tienda'))

    pedidos = list(db.pedidos.find().sort('created_at', -1))
    devoluciones_por_pedido = {}
    try:
        for d in Devolucion.listar_todas(db, estado=None, limite=500):
            d_fmt = Devolucion.formatear(d)
            pid = d_fmt.get('pedido_id')
            if pid and pid not in devoluciones_por_pedido:
                devoluciones_por_pedido[pid] = d_fmt
    except Exception as e:
        print(f'⚠️ [Admin Pedidos] Error cargando devoluciones: {e}', file=sys.stderr)

    for pedido in pedidos:
        pedido['_id'] = str(pedido['_id'])
        pedido['items_list'] = _safe_items_list(pedido)
        _enriquecer_items(pedido['items_list'])
        pedido['items'] = pedido['items_list']
        pedido['devolucion'] = devoluciones_por_pedido.get(pedido['_id'])

    return render_template('admin/pedidos.html',
                           pedidos=pedidos,
                           devoluciones_por_pedido=devoluciones_por_pedido,
                           MOTIVOS_DEVOLUCION=Devolucion.MOTIVOS)


def admin_ver_pedido(id):
    if 'user_id' not in session:
        flash('Inicia sesión', 'warning')
        return redirect(url_for('web.login'))
    db = current_app.db
    usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario or normalizar_rol(usuario.get('rol')) != 'admin':
        flash('Sin permisos', 'danger')
        return redirect(url_for('web.raiz_tienda'))

    pedido = db.pedidos.find_one({'_id': ObjectId(id)})
    if not pedido:
        flash('Pedido no encontrado', 'danger')
        return redirect(url_for('web.admin_listar_pedidos'))

    pedido['_id'] = str(pedido['_id'])
    pedido['items_list'] = _safe_items_list(pedido)
    _enriquecer_items(pedido['items_list'])
    pedido['items'] = pedido['items_list']

    devolucion = None
    try:
        dev = Devolucion.obtener_activa_por_pedido(db, pedido['_id'])
        if dev:
            devolucion = Devolucion.formatear(dev)
    except Exception:
        pass

    return render_template('admin/detalle_pedido_admin.html',
                           pedido=pedido,
                           devolucion=devolucion)


def admin_actualizar_estado_pedido(id):
    if 'user_id' not in session:
        return jsonify({'error': 'No autenticado'}), 401
    db = current_app.db
    usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario or normalizar_rol(usuario.get('rol')) != 'admin':
        return jsonify({'error': 'No autorizado'}), 403
    data = request.get_json() or {}
    nuevo_estado = data.get('estado')
    estados_validos = ['pendiente', 'confirmado', 'preparando', 'enviado', 'entregado', 'cancelado', 'reembolsado']
    if nuevo_estado not in estados_validos:
        return jsonify({'error': 'Estado inválido'}), 400
    try:
        restaurar_stock = False
        if nuevo_estado == 'cancelado':
            pedido = db.pedidos.find_one({'_id': ObjectId(id)})
            if pedido:
                if pedido.get('puntos_ganados', 0) > 0:
                    _revertir_lealtad_pedido(pedido.get('usuario_id'),
                        pedido.get('puntos_ganados', 0),
                        f"Cancelación admin {pedido.get('numero_pedido')}")
                if pedido.get('cashback_ganado', 0) > 0:
                    _revertir_cashback_pedido(pedido.get('usuario_id'),
                        pedido.get('cashback_ganado', 0),
                        f"Cancelación admin {pedido.get('numero_pedido')}")
                if pedido.get('stock_descontado'):
                    try:
                        _restaurar_stock(db, _safe_items_list(pedido))
                        restaurar_stock = True
                        print(f"[Stock] Pedido {pedido.get('numero_pedido')}: stock restaurado por cancelación (admin)", file=sys.stderr)
                    except Exception as e:
                        print(f"⚠️ [Stock] No se pudo restaurar: {e}", file=sys.stderr)

        update = {'estado': nuevo_estado, 'updated_at': datetime.utcnow()}
        if nuevo_estado == 'entregado':
            update['fecha_entrega_real'] = datetime.utcnow()
        if restaurar_stock:
            update['stock_descontado'] = False

        db.pedidos.update_one({'_id': ObjectId(id)}, {'$set': update})
        return jsonify({'success': True, 'message': f'Actualizado a {nuevo_estado}'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def admin_eliminar_pedido(id):
    if 'user_id' not in session:
        return jsonify({'error': 'No autenticado'}), 401
    db = current_app.db
    usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario or normalizar_rol(usuario.get('rol')) != 'admin':
        return jsonify({'error': 'No autorizado'}), 403
    try:
        db.pedidos.delete_one({'_id': ObjectId(id)})
        return jsonify({'success': True, 'message': 'Eliminado'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ================================================================
# ADMIN — DEVOLUCIONES
# ================================================================

def admin_lista_devoluciones():
    if 'user_id' not in session:
        flash('Inicia sesión', 'warning')
        return redirect(url_for('web.login'))
    db = current_app.db
    usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario or normalizar_rol(usuario.get('rol')) != 'admin':
        flash('Sin permisos', 'danger')
        return redirect(url_for('web.raiz_tienda'))

    estado_filtro = request.args.get('estado', 'todos')
    devs = [Devolucion.formatear(d) for d in Devolucion.listar_todas(db, estado=estado_filtro, limite=200)]
    try:
        counts = Devolucion.contar_por_estado(db)
    except Exception:
        counts = {}

    return render_template(
        'admin/devoluciones.html',
        devoluciones=devs,
        counts=counts,
        estado_filtro=estado_filtro,
        estados=Devolucion.ESTADOS,
        motivos=Devolucion.MOTIVOS,
    )


def admin_detalle_devolucion(dev_id):
    if 'user_id' not in session:
        flash('Inicia sesión', 'warning')
        return redirect(url_for('web.login'))
    db = current_app.db
    usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario or normalizar_rol(usuario.get('rol')) != 'admin':
        flash('Sin permisos', 'danger')
        return redirect(url_for('web.raiz_tienda'))

    dev = Devolucion.obtener_por_id(db, dev_id)
    if not dev:
        flash('Devolución no encontrada', 'danger')
        return redirect(url_for('web.admin_devoluciones'))

    dev = Devolucion.formatear(dev)

    pedido = None
    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(dev['pedido_id'])})
        if pedido:
            pedido['_id'] = str(pedido['_id'])
            pedido['items_list'] = _safe_items_list(pedido)
            _enriquecer_items(pedido['items_list'])
            pedido['items'] = pedido['items_list']
    except Exception:
        pass

    return render_template(
        'admin/devolucion_detalle.html',
        devolucion=dev,
        pedido=pedido,
        motivos=Devolucion.MOTIVOS,
        estados=Devolucion.ESTADOS,
    )


def admin_cambiar_estado_devolucion(dev_id):
    if 'user_id' not in session:
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401
    db = current_app.db
    usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario or normalizar_rol(usuario.get('rol')) != 'admin':
        return jsonify({'success': False, 'message': 'No autorizado'}), 403

    dev = Devolucion.obtener_por_id(db, dev_id)
    if not dev:
        return jsonify({'success': False, 'message': 'No encontrada'}), 404

    data = request.get_json() or {}
    nuevo_estado = (data.get('estado') or '').strip()
    motivo_admin = (data.get('motivo_admin') or data.get('notas') or '').strip()
    monto_reembolsado = data.get('monto_reembolsado')

    if nuevo_estado not in Devolucion.ESTADOS:
        return jsonify({'success': False, 'message': 'Estado inválido'}), 400

    if nuevo_estado == 'reembolsada' and not monto_reembolsado:
        monto_reembolsado = float(dev.get('monto_total') or dev.get('total') or 0)

    try:
        ok = Devolucion.actualizar_estado(
            db, dev_id, nuevo_estado,
            motivo_admin=motivo_admin,
            admin_id=session['user_id'],
            monto_reembolsado=monto_reembolsado,
        )
    except TypeError:
        try:
            ok = Devolucion.actualizar_estado(db, dev_id, nuevo_estado)
        except Exception as e:
            print(f'❌ [Devoluciones] {e}', file=sys.stderr)
            return jsonify({'success': False, 'message': str(e)}), 500
    except Exception as e:
        print(f'❌ [Devoluciones] {e}', file=sys.stderr)
        return jsonify({'success': False, 'message': str(e)}), 500

    if not ok:
        return jsonify({'success': False, 'message': 'No se pudo actualizar'}), 500

    if nuevo_estado == 'reembolsada':
        try:
            db.pedidos.update_one(
                {'_id': ObjectId(dev['pedido_id'])},
                {'$set': {
                    'estado': 'reembolsado',
                    'fecha_reembolso': datetime.utcnow(),
                    'updated_at': datetime.utcnow(),
                }}
            )
        except Exception as e:
            print(f'⚠️ [Devoluciones] Error actualizando pedido: {e}', file=sys.stderr)

        # ⭐ NUEVO: revertir comisiones de marketplace de los items devueltos
        try:
            resultado_rev = _revertir_comisiones_devolucion(db, dev)
            if resultado_rev.get('procesados', 0) > 0:
                print(f'✅ [Devoluciones] Comisiones revertidas: '
                      f'{resultado_rev["procesados"]} vendedor(es)', file=sys.stderr)
            for err in resultado_rev.get('errores', []):
                print(f'⚠️ [Devoluciones] {err}', file=sys.stderr)
        except Exception as e:
            print(f'⚠️ [Devoluciones] Error revirtiendo comisiones: {e}', file=sys.stderr)

    return jsonify({
        'success': True,
        'message': f'Devolución marcada como {nuevo_estado}',
    })


# ================================================================
# PDF MASIVO
# ================================================================

def exportar_pedidos_pdf():
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.lib.colors import HexColor, white
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether)
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT

    if 'user_id' not in session:
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401
    db = current_app.db
    usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario or normalizar_rol(usuario.get('rol')) != 'admin':
        return jsonify({'success': False, 'message': 'No autorizado'}), 403

    filtro = (request.args.get('filtro') or 'todos').strip().lower()
    query = {}
    if filtro and filtro not in ['todos', '']:
        query['estado'] = filtro
    pedidos = list(db.pedidos.find(query).sort('created_at', -1))

    PINK = HexColor('#e10098')
    DARK = HexColor('#1a1a2e')
    GRAY = HexColor('#888888')
    LIGHT = HexColor('#f8fafc')
    LINE = HexColor('#e8e8e8')

    styles = getSampleStyleSheet()
    style_title = ParagraphStyle('T', parent=styles['Heading1'], fontSize=22,
        textColor=PINK, alignment=TA_CENTER, fontName='Helvetica-Bold')
    style_sub = ParagraphStyle('S', parent=styles['Normal'], fontSize=11,
        textColor=DARK, alignment=TA_CENTER, fontName='Helvetica-Bold')
    style_info = ParagraphStyle('I', parent=styles['Normal'], fontSize=8,
        textColor=GRAY, alignment=TA_CENTER)
    style_ph = ParagraphStyle('PH', parent=styles['Normal'], fontSize=10,
        textColor=DARK, fontName='Helvetica-Bold')
    style_pi = ParagraphStyle('PI', parent=styles['Normal'], fontSize=8, textColor=GRAY)
    style_n = ParagraphStyle('N', parent=styles['Normal'], fontSize=8, textColor=DARK)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=15*mm, rightMargin=15*mm,
        topMargin=15*mm, bottomMargin=15*mm, title='Pedidos ORION')
    story = [Paragraph('ORION.', style_title),
             Paragraph('Reporte de Pedidos', style_sub),
             Paragraph(f'Generado el {datetime.now().strftime("%d/%m/%Y %H:%M")}', style_info),
             Paragraph(f'Filtro: {filtro.capitalize()}', style_info),
             Spacer(1, 8*mm)]

    total_pedidos = len(pedidos)
    total_monto = sum(float(p.get('total', 0)) for p in pedidos)
    resumen = Table([['PEDIDOS', 'MONTO TOTAL'], [str(total_pedidos), f'${total_monto:,.2f}']],
                    colWidths=[90*mm, 90*mm])
    resumen.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), LIGHT),
        ('TEXTCOLOR', (0, 0), (-1, 0), GRAY),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('TEXTCOLOR', (0, 1), (-1, 1), PINK),
        ('FONTNAME', (0, 1), (-1, 1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 1), (-1, 1), 16),
        ('GRID', (0, 0), (-1, -1), 0.5, LINE),
    ]))
    story.append(resumen)
    story.append(Spacer(1, 10*mm))

    for pedido in pedidos:
        elementos = []
        numero = pedido.get('numero_pedido') or str(pedido.get('_id', ''))[:8]
        fecha = pedido.get('created_at')
        fecha_str = fecha.strftime('%d/%m/%Y %H:%M') if hasattr(fecha, 'strftime') else str(fecha or 'N/A')
        items = _safe_items_list(pedido)
        header = Table([[
            Paragraph(f'<b>#{numero}</b>', style_ph),
            Paragraph(f'<b>{(pedido.get("estado") or "pendiente").capitalize()}</b>', style_ph)
        ],[
            Paragraph(fecha_str, style_pi),
            Paragraph(f'Total: <font color="#e10098"><b>${float(pedido.get("total", 0)):,.2f}</b></font>', style_pi)
        ]], colWidths=[90*mm, 90*mm])
        header.setStyle(TableStyle([
            ('VALIGN', (0,0),(-1,-1),'TOP'),
            ('ALIGN', (1,0),(1,-1),'RIGHT'),
            ('LEFTPADDING', (0,0),(-1,-1),0),
            ('RIGHTPADDING', (0,0),(-1,-1),0),
        ]))
        elementos.append(header)
        elementos.append(Spacer(1, 3*mm))
        if items:
            prod_data = [['Producto', 'Cant.', 'Precio', 'Subtotal']]
            for item in items:
                prod_data.append([
                    Paragraph(str(item.get('nombre', ''))[:60], style_n),
                    str(item.get('cantidad', 1)),
                    f'${float(item.get("precio", 0)):,.2f}',
                    f'${float(item.get("precio", 0))*int(item.get("cantidad", 1)):,.2f}'
                ])
            prod_table = Table(prod_data, colWidths=[95*mm, 20*mm, 27*mm, 28*mm])
            prod_table.setStyle(TableStyle([
                ('BACKGROUND', (0,0),(-1,0), DARK),
                ('TEXTCOLOR', (0,0),(-1,0), white),
                ('FONTNAME', (0,0),(-1,0), 'Helvetica-Bold'),
                ('GRID', (0,0),(-1,-1), 0.3, LINE),
                ('ALIGN', (1,0),(-1,-1), 'RIGHT'),
                ('ROWBACKGROUNDS', (0,1),(-1,-1), [white, LIGHT]),
            ]))
            elementos.append(prod_table)
        box = Table([[elementos]], colWidths=[180*mm])
        box.setStyle(TableStyle([
            ('BOX', (0,0),(-1,-1), 1, PINK),
            ('LEFTPADDING', (0,0),(-1,-1), 6),
            ('RIGHTPADDING', (0,0),(-1,-1), 6),
            ('TOPPADDING', (0,0),(-1,-1), 6),
            ('BOTTOMPADDING', (0,0),(-1,-1), 6),
        ]))
        story.append(KeepTogether(box))
        story.append(Spacer(1, 5*mm))

    doc.build(story)
    buffer.seek(0)
    return send_file(buffer, mimetype='application/pdf', as_attachment=True,
                     download_name=f'orion-pedidos-{datetime.now().strftime("%Y-%m-%d")}.pdf')


# ================================================================
# FACTURA INDIVIDUAL
# ================================================================

def _numero_a_letras(n):
    U = ['', 'UN', 'DOS', 'TRES', 'CUATRO', 'CINCO', 'SEIS', 'SIETE', 'OCHO', 'NUEVE',
         'DIEZ', 'ONCE', 'DOCE', 'TRECE', 'CATORCE', 'QUINCE', 'DIECISÉIS', 'DIECISIETE',
         'DIECIOCHO', 'DIECINUEVE', 'VEINTE']
    D = ['', '', 'VEINTE', 'TREINTA', 'CUARENTA', 'CINCUENTA', 'SESENTA', 'SETENTA', 'OCHENTA', 'NOVENTA']
    C = ['', 'CIENTO', 'DOSCIENTOS', 'TRESCIENTOS', 'CUATROCIENTOS', 'QUINIENTOS',
         'SEISCIENTOS', 'SETECIENTOS', 'OCHOCIENTOS', 'NOVECIENTOS']

    def td(num):
        if num == 0: return ''
        if num == 100: return 'CIEN'
        c, d, u = num // 100, (num % 100) // 10, num % 10
        p = []
        if c: p.append(C[c])
        if d < 2:
            if num % 100: p.append(U[num % 100])
        else:
            dec = D[d]
            if u: dec += ' Y ' + U[u]
            p.append(dec)
        return ' '.join(x for x in p if x)

    entero = int(n)
    cent = int(round((n - entero) * 100))
    if entero == 0:
        letras = 'CERO'
    else:
        mill = entero // 1_000_000
        miles = (entero % 1_000_000) // 1000
        resto = entero % 1000
        parts = []
        if mill == 1: parts.append('UN MILLÓN')
        elif mill > 1: parts.append(td(mill) + ' MILLONES')
        if miles == 1: parts.append('MIL')
        elif miles > 1: parts.append(td(miles) + ' MIL')
        if resto: parts.append(td(resto))
        letras = ' '.join(parts)
    return f"{letras} PESOS {cent:02d}/100 M.N."


def _buscar_pedido_por_id(id):
    db = current_app.db
    pedido = None
    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(id)})
    except Exception:
        pass
    if not pedido:
        pedido = db.pedidos.find_one({'numero_pedido': id})
    if not pedido:
        pedido = db.pedidos.find_one({'_id': id})
    return pedido


def _obtener_usuario_de_pedido(pedido):
    db = current_app.db
    try:
        uid = pedido.get('usuario_id')
        if isinstance(uid, str):
            try:
                return db.usuarios.find_one({'_id': ObjectId(uid)})
            except Exception:
                return None
        elif isinstance(uid, ObjectId):
            return db.usuarios.find_one({'_id': uid})
    except Exception:
        return None
    return None


def _generar_factura_pdf_interno(pedido, usuario):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.lib.colors import HexColor, white
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle)
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT

    df = (usuario or {}).get('datos_fiscales', {}) or {}
    PINK = HexColor('#e10098')
    DARK = HexColor('#1a1a2e')
    GRAY = HexColor('#64748b')
    LIGHT = HexColor('#f8fafc')
    LINE = HexColor('#e8e8e8')
    styles = getSampleStyleSheet()

    def ps(name, **kw): return ParagraphStyle(name, parent=styles['Normal'], **kw)

    numero = pedido.get('numero_pedido') or str(pedido.get('_id', ''))[:8]
    fecha = pedido.get('created_at')
    fecha_str = fecha.strftime('%d/%m/%Y %H:%M') if hasattr(fecha, 'strftime') else str(fecha or 'N/A')

    cliente_nombre = pedido.get('usuario_nombre') or (usuario or {}).get('nombre', 'Cliente')
    cliente_email = pedido.get('usuario_email') or (usuario or {}).get('email', '')

    rfc = df.get('rfc', 'XAXX010101000')
    razon = df.get('razon_social', cliente_nombre)
    uso = df.get('uso_cfdi', 'G03')

    metodo = (pedido.get('metodo_pago') or 'N/A').title()
    items = _safe_items_list(pedido)
    subtotal = float(pedido.get('subtotal', 0) or 0)
    iva = float(pedido.get('iva', 0) or 0)
    envio = float(pedido.get('envio', 0) or 0)
    desc = float(pedido.get('descuento_total', 0) or 0)
    total = float(pedido.get('total', 0) or 0)
    letras = _numero_a_letras(total)

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15*mm, rightMargin=15*mm,
        topMargin=15*mm, bottomMargin=15*mm, title=f'Factura {numero}')
    story = []

    left = [Paragraph('ORION.', ps('E', fontSize=20, textColor=PINK, fontName='Helvetica-Bold')),
            Paragraph('Tecnología y Estilo S.A. de C.V.', ps('ES', fontSize=8, textColor=GRAY)),
            Paragraph('RFC: ORN240101ABC', ps('ES2', fontSize=8, textColor=GRAY))]
    right = [Paragraph('FACTURA', ps('F', fontSize=14, textColor=DARK,
                                     fontName='Helvetica-Bold', alignment=TA_RIGHT)),
             Paragraph(f'Folio: <b>{numero}</b>', ps('FS', fontSize=8, textColor=GRAY, alignment=TA_RIGHT)),
             Paragraph(f'Fecha: {fecha_str}', ps('FS2', fontSize=8, textColor=GRAY, alignment=TA_RIGHT))]
    h = Table([[left, right]], colWidths=[110*mm, 70*mm])
    h.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),0),
                           ('RIGHTPADDING',(0,0),(-1,-1),0)]))
    story += [h, Spacer(1, 5*mm)]
    story.append(Table([['']], colWidths=[180*mm], rowHeights=[1.2],
                        style=TableStyle([('BACKGROUND',(0,0),(-1,-1),PINK)])))
    story.append(Spacer(1, 5*mm))

    story.append(Paragraph('DATOS DEL RECEPTOR', ps('S', fontSize=9, textColor=DARK, fontName='Helvetica-Bold')))
    rec = [
        [Paragraph('<b>Razón social:</b>', ps('N', fontSize=8.5)), Paragraph(str(razon), ps('N2', fontSize=8.5))],
        [Paragraph('<b>RFC:</b>', ps('N3', fontSize=8.5)), Paragraph(str(rfc), ps('N4', fontSize=8.5))],
        [Paragraph('<b>Email:</b>', ps('N5', fontSize=8.5)), Paragraph(cliente_email or '—', ps('N6', fontSize=8.5))],
        [Paragraph('<b>Uso CFDI:</b>', ps('N7', fontSize=8.5)), Paragraph(str(uso), ps('N8', fontSize=8.5))],
    ]
    rt = Table(rec, colWidths=[35*mm, 145*mm])
    rt.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),LIGHT),('BOX',(0,0),(-1,-1),0.5,LINE),
                            ('LEFTPADDING',(0,0),(-1,-1),8),('RIGHTPADDING',(0,0),(-1,-1),8),
                            ('TOPPADDING',(0,0),(-1,-1),4),('BOTTOMPADDING',(0,0),(-1,-1),4)]))
    story += [rt, Spacer(1, 5*mm)]

    story.append(Paragraph('CONCEPTOS', ps('S2', fontSize=9, textColor=DARK, fontName='Helvetica-Bold')))
    rows = [[Paragraph('Descripción', ps('TH', fontSize=8, textColor=white, fontName='Helvetica-Bold', alignment=TA_LEFT)),
             Paragraph('Cant.', ps('TH2', fontSize=8, textColor=white, fontName='Helvetica-Bold', alignment=TA_CENTER)),
             Paragraph('P.Unit', ps('TH3', fontSize=8, textColor=white, fontName='Helvetica-Bold', alignment=TA_CENTER)),
             Paragraph('Importe', ps('TH4', fontSize=8, textColor=white, fontName='Helvetica-Bold', alignment=TA_CENTER))]]
    for it in items:
        c = int(it.get('cantidad', 1) or 1)
        p = float(it.get('precio', 0) or 0)
        rows.append([Paragraph(str(it.get('nombre', ''))[:80], ps('I', fontSize=8.5)),
                     Paragraph(str(c), ps('I2', fontSize=8.5)),
                     Paragraph(f'${p:,.2f}', ps('I3', fontSize=8.5)),
                     Paragraph(f'${p*c:,.2f}', ps('I4', fontSize=8.5))])
    it_t = Table(rows, colWidths=[100*mm, 15*mm, 32.5*mm, 32.5*mm])
    it_t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),DARK),('GRID',(0,0),(-1,-1),0.3,LINE),
                              ('LEFTPADDING',(0,0),(-1,-1),6),('RIGHTPADDING',(0,0),(-1,-1),6),
                              ('TOPPADDING',(0,0),(-1,-1),4),('BOTTOMPADDING',(0,0),(-1,-1),4),
                              ('ROWBACKGROUNDS',(0,1),(-1,-1),[white, LIGHT])]))
    story += [it_t, Spacer(1, 5*mm)]

    tot = [[Paragraph('Subtotal', ps('T1', fontSize=8.5)), Paragraph(f'${subtotal:,.2f}', ps('T2', fontSize=8.5))]]
    if desc > 0:
        tot.append([Paragraph('Descuentos', ps('T3', fontSize=8.5)), Paragraph(f'-${desc:,.2f}', ps('T4', fontSize=8.5))])
    tot.append([Paragraph('IVA (16%)', ps('T5', fontSize=8.5)), Paragraph(f'${iva:,.2f}', ps('T6', fontSize=8.5))])
    tot.append([Paragraph('Envío', ps('T7', fontSize=8.5)), Paragraph(f'${envio:,.2f}', ps('T8', fontSize=8.5))])
    tt = Table(tot, colWidths=[40*mm, 40*mm], hAlign='RIGHT')
    tt.setStyle(TableStyle([('ALIGN',(0,0),(-1,-1),'RIGHT'),('TOPPADDING',(0,0),(-1,-1),3),
                            ('BOTTOMPADDING',(0,0),(-1,-1),3),('LINEBELOW',(0,0),(-1,-2),0.3,LINE)]))
    story += [tt, Spacer(1, 3*mm)]

    tb = Table([[Paragraph('<b>TOTAL</b>', ps('TL', fontSize=11, textColor=white, fontName='Helvetica-Bold', alignment=TA_RIGHT)),
                 Paragraph(f'<b>${total:,.2f} MXN</b>', ps('TV', fontSize=14, textColor=white, fontName='Helvetica-Bold', alignment=TA_RIGHT))]],
               colWidths=[40*mm, 40*mm], hAlign='RIGHT')
    tb.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),PINK),('TOPPADDING',(0,0),(-1,-1),6),
                            ('BOTTOMPADDING',(0,0),(-1,-1),6),('LEFTPADDING',(0,0),(-1,-1),8),
                            ('RIGHTPADDING',(0,0),(-1,-1),8)]))
    story += [tb, Spacer(1, 3*mm)]
    story.append(Paragraph(f'<b>Importe con letra:</b> {letras}',
                            ps('L', fontSize=8, textColor=GRAY, alignment=TA_RIGHT)))
    story.append(Spacer(1, 5*mm))

    pago = Table([[Paragraph(
        f'<b>Método de pago:</b> {metodo}<br/>'
        f'<b>Moneda:</b> MXN<br/>'
        f'<b>Estado:</b> {(pedido.get("estado") or "pendiente").capitalize()}',
        ps('P', fontSize=8.5))]], colWidths=[180*mm])
    pago.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),LIGHT),('BOX',(0,0),(-1,-1),0.5,LINE),
                              ('LEFTPADDING',(0,0),(-1,-1),10),('RIGHTPADDING',(0,0),(-1,-1),10),
                              ('TOPPADDING',(0,0),(-1,-1),8),('BOTTOMPADDING',(0,0),(-1,-1),8)]))
    story += [pago, Spacer(1, 6*mm)]

    story.append(Paragraph('Este documento es una representación impresa de un CFDI.',
                            ps('LG', fontSize=7, textColor=GRAY, alignment=TA_CENTER)))

    doc.build(story)
    buf.seek(0)
    return send_file(buf, mimetype='application/pdf', as_attachment=False,
                     download_name=f'factura-{numero}.pdf')


def admin_generar_factura_pdf(id):
    if 'user_id' not in session:
        flash('Inicia sesión', 'warning')
        return redirect(url_for('web.login'))
    db = current_app.db
    usuario_admin = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario_admin or normalizar_rol(usuario_admin.get('rol')) != 'admin':
        flash('Sin permisos', 'danger')
        return redirect(url_for('web.raiz_tienda'))
    pedido = _buscar_pedido_por_id(id)
    if not pedido:
        flash('Pedido no encontrado', 'danger')
        return redirect(url_for('web.admin_listar_pedidos'))
    usuario = _obtener_usuario_de_pedido(pedido)
    return _generar_factura_pdf_interno(pedido, usuario)


def cliente_generar_factura_pdf(id):
    if 'user_id' not in session:
        flash('Inicia sesión', 'warning')
        return redirect(url_for('web.login'))
    db = current_app.db
    usuario_actual = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
    if not usuario_actual:
        session.clear()
        return redirect(url_for('web.login'))
    pedido = _buscar_pedido_por_id(id)
    if not pedido:
        flash('Pedido no encontrado', 'danger')
        return redirect(url_for('web.mis_pedidos_clientes'))
    es_admin = normalizar_rol(usuario_actual.get('rol')) == 'admin'
    es_mio = str(pedido.get('usuario_id')) == str(session['user_id'])
    if not (es_admin or es_mio):
        flash('No autorizado', 'danger')
        return redirect(url_for('web.mis_pedidos_clientes'))
    usuario_factura = usuario_actual if es_mio else _obtener_usuario_de_pedido(pedido)
    return _generar_factura_pdf_interno(pedido, usuario_factura)


# ================================================================
# DEBUG
# ================================================================

def debug_pedido(id):
    if 'user_id' not in session:
        return jsonify({'error': 'No autenticado'}), 401
    db = current_app.db
    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(id)})
        if not pedido:
            return jsonify({'error': 'No encontrado'}), 404
        raw = pedido.get('items')
        return jsonify({
            'numero_pedido': pedido.get('numero_pedido'),
            'total': pedido.get('total'),
            'items_type': str(type(raw)),
            'items_is_list': isinstance(raw, list),
            'items_value': raw if isinstance(raw, (list, dict)) else str(raw)[:200],
            'all_keys': list(pedido.keys()),
        }), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def test_admin_pedidos():
    return "OK"


# ================================================================
# MSI SANDBOX
# ================================================================

def procesar_checkout_msi():
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Debes iniciar sesión'}), 401

    try:
        data = request.get_json() or {}
        token_id            = (data.get('token_id') or '').strip()
        tarjeta_guardada_id = (data.get('tarjeta_guardada_id') or '').strip()
        meses_msi           = int(data.get('meses_msi', 0))

        if meses_msi not in CONEKTA_MSI_PLAZOS and meses_msi != 0:
            return jsonify({'success': False,
                            'error': f'Plazo MSI inválido. Válidos: {CONEKTA_MSI_PLAZOS}'}), 400

        if not token_id and not tarjeta_guardada_id:
            return jsonify({'success': False,
                            'error': 'Falta token o ID de tarjeta'}), 400

        db = current_app.db
        carrito = _obtener_carrito_usuario(session['user_id'])
        if not carrito:
            return jsonify({'success': False, 'error': 'El carrito está vacío'}), 400

        items_normalizados = _normalizar_items_para_guardar(carrito)

        # ⭐ No vender lo que ya no hay: si falta stock, no se crea el pedido.
        faltantes = _verificar_stock_disponible(items_normalizados)
        if faltantes:
            detalle = '; '.join(f"{n} (quedan {d}, pediste {s})" for n, d, s in faltantes)
            return jsonify({'success': False,
                            'error': f'No hay suficiente stock: {detalle}'}), 400

        subtotal = sum(float(i.get('precio', 0)) * int(i.get('cantidad', 1))
                       for i in items_normalizados)
        iva = subtotal * 0.16

        cupon_aplicado = session.get('cupon_aplicado') or {}
        descuento_cupon = float(cupon_aplicado.get('descuento', 0) or 0)
        codigo_cupon = cupon_aplicado.get('codigo')

        promocion_aplicada = session.get('promocion_aplicada') or {}
        descuento_promocion = float(promocion_aplicada.get('descuento', 0) or 0)
        promocion_id = promocion_aplicada.get('id')

        beneficios = _obtener_beneficios_lealtad(session['user_id'], subtotal, 'domicilio')
        descuento_lealtad = float(beneficios.get('descuento_lealtad', 0) or 0)

        total_unidades = sum(int(i.get('cantidad', 0)) for i in items_normalizados)
        descuento_volumen, _ = calcular_descuento_volumen(total_unidades, subtotal)

        descuento_total = descuento_volumen + descuento_cupon + descuento_promocion + descuento_lealtad
        subtotal_con_descuentos = subtotal - descuento_total

        tipo_envio_final = data.get('tipo_envio', 'domicilio')
        if tipo_envio_final == 'click_collect':
            envio = 0
        else:
            envio = 199.00 if total_unidades >= 50 else 99.00

        total = round(subtotal_con_descuentos + iva + envio, 2)

        tarjeta = None
        if tarjeta_guardada_id and not token_id:
            tarjeta = _buscar_tarjeta_guardada(session['user_id'], tarjeta_guardada_id)
            if not tarjeta:
                return jsonify({'success': False,
                                'error': f'No encontramos la tarjeta (ID: {tarjeta_guardada_id})'}), 404

        order_id = f"ord_sandbox_{int(time.time() * 1000)}"

        usuario = db.usuarios.find_one({'_id': ObjectId(session['user_id'])})
        numero_pedido = _generar_numero_pedido(datetime.now(timezone.utc).year)
        dias_entrega = 1 if total_unidades >= 50 else 5
        fecha_entrega_estimada = datetime.now(timezone.utc) + timedelta(days=dias_entrega)

        pedido = {
            'usuario_id':        session['user_id'],
            'usuario_nombre':    usuario.get('nombre', '') if usuario else '',
            'usuario_email':     usuario.get('email', '') if usuario else '',
            'usuario_telefono':  usuario.get('telefono', '') if usuario else '',
            'numero_pedido':     numero_pedido,
            'items':             items_normalizados,
            'subtotal':          round(subtotal, 2),
            'iva':               round(iva, 2),
            'envio':             round(envio, 2),
            'descuento_volumen': round(descuento_volumen, 2),
            'descuento_cupon':   round(descuento_cupon, 2),
            'codigo_cupon':      codigo_cupon,
            'descuento_promocion': round(descuento_promocion, 2),
            'promocion_id':      promocion_id,
            'descuento_lealtad': round(descuento_lealtad, 2),
            'descuento_total':   round(descuento_total, 2),
            'total':             total,
            'msi_meses':         meses_msi,
            'metodo_pago':       'tarjeta_credito',
            'tipo_envio':        tipo_envio_final,
            'sandbox_order_id':  order_id,
            'sandbox_status':    'paid',
            'estado':            'confirmado',
            'pago_estado':       'pagado',
            'pago_confirmado':   True,
            'stock_descontado':  False,
            'fecha_pago':        datetime.now(timezone.utc),
            'notas':             data.get('notas', ''),
            'direccion':         data.get('direccion', {}) or {},
            'tienda_recogida':   data.get('tienda_recogida') or None,
            'total_unidades':    total_unidades,
            'fecha_entrega_estimada': fecha_entrega_estimada,
            'created_at':        datetime.now(timezone.utc),
            'updated_at':        datetime.now(timezone.utc),
        }

        if tipo_envio_final == 'click_collect':
            pedido['codigo_recogida'] = generar_codigo_recogida()

        r = db.pedidos.insert_one(pedido)
        pedido_id = str(r.inserted_id)

        # ⭐ Guardar la dirección del pago en "Mis direcciones" del cliente
        if pedido.get('direccion'):
            try:
                _guardar_direccion_usuario(db, session['user_id'], pedido['direccion'])
            except Exception as e:
                print(f"⚠️ [MSI] No se pudo guardar la dirección: {e}", file=sys.stderr)

        # ⭐ Descontar el stock de lo comprado (y marcarlo en el pedido)
        try:
            descontados = _descontar_stock(db, items_normalizados)
            if descontados > 0:
                db.pedidos.update_one({'_id': ObjectId(pedido_id)},
                                      {'$set': {'stock_descontado': True}})
                print(f"[Stock] Pedido {numero_pedido}: stock descontado en {descontados} producto(s)", file=sys.stderr)
        except Exception as e:
            print(f"⚠️ [MSI] No se pudo descontar: {e}", file=sys.stderr)

        try:
            _procesar_comisiones_marketplace(
                items=items_normalizados,
                pedido_id=pedido_id,
                numero_pedido=numero_pedido,
            )
        except Exception as e:
            print(f"⚠️ [MSI] Marketplace: {e}", file=sys.stderr)

        if codigo_cupon:
            try:
                from app.models.cupon_model import CuponUsuario
                CuponUsuario.registrar_uso(
                    usuario_id=session['user_id'],
                    cupon_codigo=codigo_cupon,
                    pedido_id=pedido_id,
                    descuento_aplicado=descuento_cupon,
                )
            except Exception as e:
                print(f'⚠️ [MSI] Cupón: {e}', file=sys.stderr)

            try:
                from app.controllers.carrito_controller import (
                    _normalizar_codigo, _buscar_registro_lealtad,
                )
                registro = _buscar_registro_lealtad(session['user_id'])
                if registro:
                    cupones = registro.get('cupones_personalizados') or []
                    codigo_norm = _normalizar_codigo(codigo_cupon)
                    modificado = False
                    for i, c in enumerate(cupones):
                        if not isinstance(c, dict):
                            continue
                        cid = _normalizar_codigo(c.get('id') or c.get('codigo') or '')
                        if cid == codigo_norm and not c.get('usado'):
                            cupones[i]['usado'] = True
                            cupones[i]['usado_en'] = datetime.utcnow()
                            cupones[i]['pedido_id'] = pedido_id
                            modificado = True
                            break
                    if modificado:
                        db.lealtad.update_one(
                            {'_id': registro['_id']},
                            {'$set': {'cupones_personalizados': cupones}}
                        )
            except Exception as e:
                print(f'⚠️ [MSI] Lealtad: {e}', file=sys.stderr)

        try:
            guardar_tarjeta = bool(data.get('guardar_tarjeta', False))
            tarjeta_info = data.get('tarjeta_info') or {}
            if guardar_tarjeta and tarjeta_info.get('ultimos4') and token_id:
                usuario_id_str = str(session['user_id'])
                nuevo_metodo = {
                    'id': str(ObjectId()),
                    'usuario_id': usuario_id_str,
                    'tipo': 'tarjeta',
                    'marca': tarjeta_info.get('marca', 'Tarjeta'),
                    'ultimos4': tarjeta_info.get('ultimos4', ''),
                    'titular': tarjeta_info.get('titular', ''),
                    'expira': tarjeta_info.get('expira', ''),
                    'sandbox': True,
                    'sandbox_token_id': token_id,
                    'predeterminado': False,
                    'created_at': datetime.now(timezone.utc),
                }
                if db.metodos_pago.count_documents({'usuario_id': usuario_id_str}) == 0:
                    nuevo_metodo['predeterminado'] = True
                db.metodos_pago.insert_one(nuevo_metodo)
        except Exception as e:
            print(f"⚠️ [MSI] No se pudo guardar tarjeta: {e}", file=sys.stderr)

        resultado_lealtad = _procesar_lealtad_compra(session['user_id'], total, numero_pedido)
        if resultado_lealtad:
            db.pedidos.update_one(
                {'_id': ObjectId(pedido_id)},
                {'$set': {
                    'puntos_ganados': resultado_lealtad.get('puntos_ganados', 0),
                    'puntos_multiplicador': resultado_lealtad.get('multiplicador', 1.0),
                    'cupones_generados': resultado_lealtad.get('cupones_generados', 0)
                }}
            )

        nivel_cliente = beneficios.get('nivel', 'Bronce')
        cashback_ganado = _procesar_cashback_monedero(session['user_id'], total, nivel_cliente, pedido_id)
        if cashback_ganado > 0:
            db.pedidos.update_one(
                {'_id': ObjectId(pedido_id)},
                {'$set': {'cashback_ganado': round(cashback_ganado, 2)}}
            )

        _vaciar_carrito_usuario(session['user_id'])
        session.pop('cupon_aplicado', None)
        session.pop('promocion_aplicada', None)
        session.modified = True

        return jsonify({
            'success': True,
            'message': 'Pago exitoso (sandbox)',
            'pedido_id': pedido_id,
            'numero_pedido': numero_pedido,
            'redirect': url_for('web.ver_pedido', id=pedido_id),
            'msi_meses': meses_msi,
            'sandbox': True,
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
