# ================================================================
# app/controllers/devoluciones_controller.py
# Gestión de devoluciones (cliente + admin)
# ================================================================
# FIX 2026-11 (vendedor):
#   - `solicitar_devolucion()` guarda `vendedor_id` en cada item
#     de la devolución.
#   - Helper `_vendedor_id_del_producto()`.
#
# FIX 2026-11 (admin NO ve devoluciones de vendedores):
#   - El admin solo ve devoluciones que tengan al menos un producto
#     de ORION (sin vendedor) o que involucren a MÁS de un vendedor
#     (necesita un árbitro).
#   - Las devoluciones de UN SOLO vendedor las gestiona el vendedor
#     (ver devoluciones_vendedor_controller.py).
#   - En devoluciones mixtas (productos ORION + vendedor) el admin
#     solo ve y reembolsa SUS productos (items y monto filtrados).
#   - Lista, conteos, detalle y cambio de estado aplican el filtro.
# ================================================================

from datetime import datetime, timedelta
from flask import (
    render_template, request, redirect, url_for,
    session, jsonify, flash, abort, current_app
)
from bson import ObjectId

from app.models.devoluciones_model import Devolucion


DIAS_LIMITE_DEVOLUCION = 30

# Estados que NO permiten una nueva solicitud sobre el mismo pedido
ESTADOS_DEV_BLOQUEANTES = (
    'solicitada', 'aprobada', 'en_transito', 'recibida', 'reembolsada'
)
# Estados donde el cliente aún puede cancelar
ESTADOS_DEV_CANCELABLES_CLIENTE = ('solicitada', 'aprobada')


# ================================================================
# HELPERS
# ================================================================

def _db():
    return current_app.db


def _uid():
    """Retorna el user_id como string (o None si no hay sesión)."""
    uid = session.get('user_id')
    if uid is None:
        return None
    return str(uid)


def _to_oid(value):
    """Convierte a ObjectId si es válido, si no retorna None."""
    try:
        return ObjectId(str(value))
    except Exception:
        return None


def _normalizar_rol(rol):
    """Normaliza el rol al conjunto {admin, cliente, vendedor, ...}."""
    if not rol:
        return 'cliente'
    rol = str(rol).lower().strip()
    if rol in ('administrador', 'admin', 'superadmin', 'root'):
        return 'admin'
    return rol


def _usuario_logueado():
    """Retorna el documento del usuario logueado o None."""
    uid = _uid()
    if not uid:
        return None
    oid = _to_oid(uid)
    if not oid:
        return None
    try:
        return _db().usuarios.find_one({'_id': oid})
    except Exception:
        return None


def _es_admin():
    """
    Verifica rol admin.
    Prioriza lookup en DB (más confiable que session['rol'],
    que puede no existir en apps que solo guardan user_id).
    """
    rol_session = _normalizar_rol(session.get('rol'))
    if rol_session == 'admin':
        return True

    usuario = _usuario_logueado()
    if not usuario:
        return False

    return _normalizar_rol(usuario.get('rol')) == 'admin'


def _get_pid(item):
    """
    Obtiene el id del producto sin importar la clave usada en el pedido.
    Los items del pedido se guardan con 'id' (ver _normalizar_items_para_guardar),
    pero algunos pedidos viejos pueden tener 'producto_id'. Consultamos ambas.
    """
    if not isinstance(item, dict):
        return ''
    return str(item.get('id') or item.get('producto_id') or '')


def _vendedor_id_del_producto(db, producto_id):
    """
    Resuelve el vendedor dueño de un producto consultando la colección
    `productos`. Soporta varias claves legacy (`vendedor_id`, `owner_id`,
    `usuario_id`) y valores ObjectId o string.

    Retorna '' si no se puede resolver.
    """
    if not producto_id:
        return ''

    claves = ('vendedor_id', 'owner_id', 'usuario_id')
    oid = _to_oid(producto_id)

    prod = None
    if oid:
        try:
            prod = db.productos.find_one({'_id': oid})
        except Exception:
            prod = None
    if not prod:
        try:
            prod = db.productos.find_one({'_id': str(producto_id)})
        except Exception:
            prod = None

    if not prod:
        return ''

    for k in claves:
        v = prod.get(k)
        if v:
            return str(v)
    return ''


def _devolucion_reembolsada_previa(db, pedido_id):
    """Retorna la devolución reembolsada previa (si existe) para un pedido."""
    try:
        return db.devoluciones.find_one({
            'pedido_id': str(pedido_id),
            'estado': 'reembolsada',
        })
    except Exception:
        return None


def _formatear_fecha(dt, fmt='%d/%m/%Y %H:%M'):
    """Formatea fecha de forma segura (acepta datetime o string)."""
    if not dt:
        return ''
    if isinstance(dt, str):
        return dt
    if hasattr(dt, 'strftime'):
        try:
            return dt.strftime(fmt)
        except Exception:
            return ''
    return str(dt)


# ================================================================
# 🏪 SEPARACIÓN ADMIN / VENDEDOR
# ================================================================
# Regla:
#   - Item "de ORION"   = item sin vendedor real (vendedor_id vacío o
#                         que no corresponde a un documento de `vendedores`).
#   - Item "de vendedor" = item cuyo vendedor_id existe en `vendedores`.
#
#   El admin ve una devolución si:
#       a) tiene al menos un item de ORION, o
#       b) involucra a más de un vendedor (árbitro).
#   Si solo involucra a UN vendedor → la gestiona el vendedor.
# ================================================================

def _es_vendedor_real(db, vid, cache):
    """True si `vid` es el _id de un documento en la colección de vendedores."""
    vid = str(vid or '')
    if not vid:
        return False
    if vid in cache:
        return cache[vid]

    existe = False
    oid = _to_oid(vid)
    for q in ([{'_id': oid}] if oid else []) + [{'_id': vid}]:
        try:
            if db['vendedores'].find_one(q, {'_id': 1}):
                existe = True
                break
        except Exception:
            continue

    cache[vid] = existe
    return existe


def _items_crudos(dev):
    """Lista de items (dict) de una devolución, tolerando tipos raros."""
    items = dev.get('items_list') or dev.get('items') or []
    if isinstance(items, dict):
        items = list(items.values())
    if not isinstance(items, list):
        return []
    return [it for it in items if isinstance(it, dict)]


def _vendedor_real_del_item(db, item, cache):
    """
    Retorna el vendedor_id (string) del item si pertenece a un vendedor
    real; '' si es un item de ORION.
    """
    v = (
        item.get('vendedor_id')
        or item.get('owner_id')
        or item.get('usuario_id_vendedor')
    )
    vid = str(v) if v else _vendedor_id_del_producto(
        db, item.get('producto_id') or item.get('id')
    )
    return vid if _es_vendedor_real(db, vid, cache) else ''


def _clasificar_devolucion(db, dev):
    """
    Retorna (items_orion, items_vendedor, vendedores_set) para una devolución.
    """
    cache = {}
    orion, vend, vendedores = [], [], set()
    for it in _items_crudos(dev):
        vid = _vendedor_real_del_item(db, it, cache)
        if vid:
            vend.append(it)
            vendedores.add(vid)
        else:
            orion.append(it)
    return orion, vend, vendedores


def _admin_ve_devolucion(db, dev):
    """True si la devolución debe aparecerle al admin."""
    orion, _vend, vendedores = _clasificar_devolucion(db, dev)
    if orion:
        return True
    return len(vendedores) > 1


def _items_visibles_admin(db, dev):
    """
    Items que el admin debe ver/reembolsar:
      - Si hay items de ORION → solo esos (los del vendedor no son suyos).
      - Si no hay (caso multi-vendedor) → todos.
    """
    orion, vend, _v = _clasificar_devolucion(db, dev)
    return orion if orion else vend


def _aplicar_vista_admin(db, dev_fmt):
    """
    Recorta items y montos de una devolución YA formateada para que el
    admin solo vea lo que le corresponde.
    """
    items = _items_visibles_admin(db, dev_fmt)
    total = 0.0
    for it in items:
        try:
            sub = it.get('subtotal')
            if sub in (None, ''):
                sub = float(it.get('precio') or 0) * int(it.get('cantidad') or 1)
            total += float(sub)
        except (TypeError, ValueError):
            continue

    dev_fmt['items'] = items
    dev_fmt['items_list'] = items
    dev_fmt['monto_total'] = round(total, 2)
    dev_fmt['total'] = round(total, 2)
    return dev_fmt


# ================================================================
# 🛡️ NORMALIZACIÓN PARA TEMPLATES
# ================================================================
# El template `admin/devolucion_detalle.html` (y `mis_devoluciones.html`)
# accede a claves como `devolucion.items`, `devolucion.historial_estados`,
# `devolucion.monto_total`, etc.
#
# Esta función "blinda" el dict antes de pasarlo al render: siempre deja
# listas, números y strings en el tipo correcto. Así, aunque el documento
# de Mongo venga incompleto o con tipos raros, el template nunca explota.
# ================================================================

def _normalizar_item(item):
    """Garantiza tipos consistentes dentro de un item de devolución."""
    if not isinstance(item, dict):
        return None

    out = dict(item)

    # Cantidad: entero >= 1
    try:
        out['cantidad'] = max(1, int(out.get('cantidad') or 1))
    except (TypeError, ValueError):
        out['cantidad'] = 1

    # Precio: float >= 0
    try:
        out['precio'] = float(out.get('precio') or 0)
    except (TypeError, ValueError):
        out['precio'] = 0.0

    # subtotal: si no viene, calcularlo
    if not out.get('subtotal'):
        out['subtotal'] = round(out['precio'] * out['cantidad'], 2)
    else:
        try:
            out['subtotal'] = float(out['subtotal'])
        except (TypeError, ValueError):
            out['subtotal'] = round(out['precio'] * out['cantidad'], 2)

    # Atributos: siempre dict (el template hace item.atributos.color, etc.)
    if not isinstance(out.get('atributos'), dict):
        out['atributos'] = {}

    # Strings seguros
    out['nombre'] = str(out.get('nombre') or 'Producto')
    out['imagen'] = str(out.get('imagen') or out.get('foto') or '')
    out['sku']    = str(out.get('sku') or '')
    out['producto_id'] = str(out.get('producto_id') or '')
    # ⭐ vendedor_id siempre string (aunque venga como ObjectId)
    out['vendedor_id'] = str(out.get('vendedor_id') or '')

    return out


def _normalizar_historial(historial):
    """Garantiza que historial_estados sea una lista de dicts con tipos sanos."""
    if isinstance(historial, dict):
        historial = list(historial.values())
    if not isinstance(historial, list):
        return []

    out = []
    for h in historial:
        if not isinstance(h, dict):
            continue
        item = dict(h)
        item['estado'] = str(item.get('estado') or 'sin estado')
        item['por']    = str(item.get('por') or '')
        item['nota']   = str(item.get('nota') or '')
        out.append(item)
    return out


def _asegurar_devolucion_para_template(dev):
    """
    Normaliza un dict de devolución para que el template NUNCA reciba tipos raros.
    Devuelve el mismo dict mutado (más rápido) o el original si no es dict.
    """
    if not isinstance(dev, dict):
        return dev

    # ---- items: SIEMPRE lista ----
    raw_items = dev.get('items')
    if isinstance(raw_items, dict):
        raw_items = list(raw_items.values())
    elif not isinstance(raw_items, list):
        raw_items = []

    items_norm = [x for x in (_normalizar_item(it) for it in raw_items) if x]
    dev['items'] = items_norm
    # Alias cómodo por si algún template usa 'items_list'
    dev['items_list'] = items_norm

    # ---- historial_estados: SIEMPRE lista ----
    dev['historial_estados'] = _normalizar_historial(dev.get('historial_estados'))

    # ---- monto_total: SIEMPRE float ----
    try:
        dev['monto_total'] = float(dev.get('monto_total') or dev.get('total') or 0)
    except (TypeError, ValueError):
        dev['monto_total'] = 0.0

    # ---- estado: SIEMPRE string válido ----
    if not dev.get('estado'):
        dev['estado'] = 'solicitada'
    else:
        dev['estado'] = str(dev['estado'])

    # ---- strings que el template imprime directo ----
    for k in (
        'numero_devolucion', 'numero_pedido', 'pedido_numero',
        'motivo', 'motivo_label', 'comentarios', 'notas_admin',
        'usuario_id', 'usuario_nombre', 'usuario_email',
    ):
        if dev.get(k) is None:
            dev[k] = ''
        elif not isinstance(dev.get(k), str):
            dev[k] = str(dev[k])

    # ---- _id: string (nunca ObjectId) ----
    if dev.get('_id') is not None and not isinstance(dev['_id'], str):
        dev['_id'] = str(dev['_id'])

    if dev.get('pedido_id') is not None and not isinstance(dev['pedido_id'], str):
        dev['pedido_id'] = str(dev['pedido_id'])

    return dev


def _actualizar_estado_seguro(db, dev_id, nuevo_estado, **kwargs):
    """
    Llama a Devolucion.actualizar_estado tolerando firmas más simples
    (por si el modelo no acepta motivo_admin / admin_id / monto_reembolsado).
    """
    try:
        return Devolucion.actualizar_estado(db, dev_id, nuevo_estado, **kwargs)
    except TypeError:
        try:
            return Devolucion.actualizar_estado(db, dev_id, nuevo_estado)
        except Exception as e:
            current_app.logger.error(f'[devoluciones] actualizar_estado fallback: {e}')
            return False
    except Exception as e:
        current_app.logger.error(f'[devoluciones] actualizar_estado: {e}')
        return False


# ================================================================
# 🟢 CLIENTE — Solicitar devolución
# ================================================================

def solicitar_devolucion(pedido_id):
    """
    POST /pedido/<pedido_id>/devolucion
    Payload JSON: { motivo, comentarios, items?: [{producto_id, cantidad}] }
    """
    if not _uid():
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401

    db = _db()

    # 1. Verificar pedido
    oid = _to_oid(pedido_id)
    if not oid:
        return jsonify({'success': False, 'message': 'ID de pedido inválido'}), 400

    pedido = db.pedidos.find_one({'_id': oid})
    if not pedido:
        return jsonify({'success': False, 'message': 'Pedido no encontrado'}), 404

    if str(pedido.get('usuario_id', '')) != str(_uid()):
        return jsonify({'success': False, 'message': 'Este pedido no te pertenece'}), 403

    if pedido.get('estado') != 'entregado':
        return jsonify({
            'success': False,
            'message': 'Solo puedes devolver pedidos entregados'
        }), 400

    # 2. Validar plazo
    fecha_entrega = (
        pedido.get('fecha_entrega_real')
        or pedido.get('fecha_entrega')
        or pedido.get('updated_at')
        or pedido.get('created_at')
    )
    if fecha_entrega:
        try:
            if isinstance(fecha_entrega, str):
                fecha_entrega = datetime.fromisoformat(fecha_entrega.replace('Z', '+00:00'))
            delta = datetime.utcnow() - fecha_entrega.replace(tzinfo=None)
            if delta > timedelta(days=DIAS_LIMITE_DEVOLUCION):
                return jsonify({
                    'success': False,
                    'message': f'El plazo de {DIAS_LIMITE_DEVOLUCION} días para devoluciones ya expiró'
                }), 400
        except Exception:
            pass  # Si no se puede parsear, no bloqueamos

    # 3. ⭐ Anti-fraude: bloquear si ya fue reembolsado previamente
    reembolsada = _devolucion_reembolsada_previa(db, pedido_id)
    if reembolsada:
        return jsonify({
            'success': False,
            'message': 'Este pedido ya fue reembolsado anteriormente y no admite otra devolución'
        }), 400

    # 4. Bloquear si ya hay devolución activa
    existente = Devolucion.obtener_activa_por_pedido(db, pedido_id, _uid())
    if existente:
        return jsonify({
            'success': False,
            'message': 'Ya tienes una devolución en proceso para este pedido',
            'devolucion_id': str(existente['_id'])
        }), 400

    # 5. Leer payload
    data = request.get_json() or {}
    motivo = (data.get('motivo') or 'otro').strip()
    comentarios = (data.get('comentarios') or '').strip()
    items_dev = data.get('items') or []

    if motivo not in Devolucion.MOTIVOS:
        return jsonify({'success': False, 'message': 'Motivo inválido'}), 400

    # 6. Tomar items del pedido
    items_pedido = pedido.get('items_list') or pedido.get('items') or []
    items_devolucion = []
    total = 0.0

    def _resolver_vendedor(original, pid):
        """
        ⭐ Resuelve el vendedor del item:
          1) Campo directo en el item del pedido.
          2) Lookup en la colección productos.
        """
        v = (
            original.get('vendedor_id')
            or original.get('owner_id')
            or original.get('usuario_id_vendedor')
        )
        if v:
            return str(v)
        return _vendedor_id_del_producto(db, pid)

    if items_dev:
        # Devolución parcial: validar contra items del pedido
        for item_dev in items_dev:
            pid = _get_pid(item_dev)
            if not pid:
                continue

            original = next(
                (it for it in items_pedido if _get_pid(it) == pid),
                None
            )
            if not original:
                continue

            cantidad_pedida = int(item_dev.get('cantidad') or 1)
            cantidad_max = int(original.get('cantidad') or 1)
            cantidad = max(1, min(cantidad_pedida, cantidad_max))

            precio = float(original.get('precio') or 0)
            subtotal = precio * cantidad
            total += subtotal

            items_devolucion.append({
                'producto_id': pid,
                'vendedor_id': _resolver_vendedor(original, pid),
                'nombre': original.get('nombre') or 'Producto',
                'imagen': original.get('imagen') or original.get('foto') or '',
                'cantidad': cantidad,
                'precio': precio,
                'subtotal': subtotal,
            })
    else:
        # Devolución total del pedido
        for it in items_pedido:
            pid = _get_pid(it)
            cantidad = int(it.get('cantidad') or 1)
            precio = float(it.get('precio') or 0)
            subtotal = precio * cantidad
            total += subtotal

            items_devolucion.append({
                'producto_id': pid,
                'vendedor_id': _resolver_vendedor(it, pid),
                'nombre': it.get('nombre') or 'Producto',
                'imagen': it.get('imagen') or it.get('foto') or '',
                'cantidad': cantidad,
                'precio': precio,
                'subtotal': subtotal,
            })

    if not items_devolucion:
        return jsonify({'success': False, 'message': 'No hay productos para devolver'}), 400

    # 7. Crear la devolución
    try:
        dev_data = {
            'pedido_id':         str(pedido_id),
            'pedido_numero':     pedido.get('numero_pedido') or '',
            'numero_pedido':     pedido.get('numero_pedido') or '',
            'usuario_id':        str(_uid()),
            'usuario_nombre':    pedido.get('usuario_nombre') or session.get('nombre', 'Cliente'),
            'usuario_email':     pedido.get('usuario_email') or session.get('email', ''),
            'motivo':            motivo,
            'motivo_label':      Devolucion.MOTIVOS.get(motivo, 'Otro'),
            'comentarios':       comentarios,
            'items':             items_devolucion,
            'total':             round(total, 2),
            'monto_total':       round(total, 2),
            'estado':            'solicitada',
            'metodo_reembolso':  'original',
            # ⭐ Lista de vendedores involucrados: acelera queries y conteos
            'vendedores':        sorted({
                it['vendedor_id'] for it in items_devolucion if it.get('vendedor_id')
            }),
        }
        dev_id = Devolucion.crear(db, dev_data)

        current_app.logger.info(
            '[devoluciones] Nueva solicitud %s para pedido %s (monto $%.2f, vendedores=%s)',
            dev_id, pedido_id, total, dev_data['vendedores']
        )

        return jsonify({
            'success': True,
            'message': 'Solicitud de devolución enviada. Te contactaremos pronto.',
            'devolucion_id': str(dev_id)
        })

    except Exception as e:
        current_app.logger.error(f'[devoluciones] Error creando: {e}', exc_info=True)
        return jsonify({'success': False, 'message': 'Error al crear la solicitud'}), 500


def verificar_devolucion_pedido(pedido_id):
    """GET /api/pedido/<pedido_id>/devolucion — verifica si existe una devolución activa."""
    if not _uid():
        return jsonify({'success': False}), 401

    db = _db()
    dev = Devolucion.obtener_activa_por_pedido(db, pedido_id, _uid())
    if not dev:
        return jsonify({'success': True, 'existe': False})

    return jsonify({
        'success': True,
        'existe': True,
        'devolucion': {
            'id': str(dev['_id']),
            'estado': dev.get('estado'),
            'fecha': _formatear_fecha(dev.get('created_at'), '%d/%m/%Y'),
        }
    })


def cancelar_devolucion(dev_id):
    """POST /devolucion/<dev_id>/cancelar — cancelación por el cliente."""
    if not _uid():
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401

    db = _db()
    dev = Devolucion.obtener_por_id(db, dev_id)
    if not dev:
        return jsonify({'success': False, 'message': 'Devolución no encontrada'}), 404

    if str(dev.get('usuario_id', '')) != str(_uid()):
        return jsonify({'success': False, 'message': 'No autorizado'}), 403

    if dev.get('estado') not in ESTADOS_DEV_CANCELABLES_CLIENTE:
        return jsonify({
            'success': False,
            'message': 'Ya no puedes cancelar esta devolución (fue procesada)'
        }), 400

    ok = _actualizar_estado_seguro(
        db, dev_id, 'cancelada',
        motivo_admin='Cancelada por el cliente',
        admin_id=_uid(),
    )

    if ok:
        return jsonify({'success': True, 'message': 'Devolución cancelada'})
    return jsonify({'success': False, 'message': 'No se pudo cancelar'}), 500


def mis_devoluciones():
    """
    GET /mis-devoluciones — lista de devoluciones del cliente.

    ⚠️ FIX: el template vive en `tienda/mis_devoluciones.html`,
    NO en la raíz de templates. Ese era el `TemplateNotFound`.
    """
    if not _uid():
        return redirect(url_for('web.login'))

    db = _db()
    devs_raw = Devolucion.listar_por_usuario(db, _uid(), limite=50)
    devoluciones = [
        _asegurar_devolucion_para_template(Devolucion.formatear(d))
        for d in devs_raw
    ]

    try:
        categorias = list(db.categorias.find({}))
    except Exception:
        categorias = []

    carrito_items = session.get('carrito', []) or []

    return render_template(
        'tienda/mis_devoluciones.html',
        devoluciones=devoluciones,
        motivos=Devolucion.MOTIVOS,
        categorias=categorias,
        carrito_items=carrito_items,
    )


# ================================================================
# 🔴 ADMIN — Gestión de devoluciones
# ================================================================

def admin_lista_devoluciones():
    if not _es_admin():
        flash('Sin permisos', 'danger')
        return redirect(url_for('web.raiz_tienda'))

    db = _db()
    estado_filtro = request.args.get('estado', 'todos')

    # 1) Traer TODAS y quedarnos solo con las que le corresponden al admin
    todas_raw = Devolucion.listar_todas(db, estado='todos', limite=1000)
    visibles_raw = [d for d in todas_raw if _admin_ve_devolucion(db, d)]

    # 2) Conteos calculados sobre lo que el admin realmente ve
    counts = {'todos': len(visibles_raw)}
    for d in visibles_raw:
        est = str(d.get('estado') or 'solicitada')
        counts[est] = counts.get(est, 0) + 1

    # 3) Filtro por estado
    if estado_filtro and estado_filtro != 'todos':
        visibles_raw = [
            d for d in visibles_raw
            if str(d.get('estado') or 'solicitada') == estado_filtro
        ]

    # 4) Formatear + recortar items/monto a lo que es del admin
    devoluciones = []
    for d in visibles_raw[:200]:
        fmt = _asegurar_devolucion_para_template(Devolucion.formatear(d))
        devoluciones.append(_aplicar_vista_admin(db, fmt))

    return render_template(
        'admin/devoluciones.html',
        devoluciones=devoluciones,
        counts=counts,
        estado_filtro=estado_filtro,
        motivos=Devolucion.MOTIVOS,
        estados=Devolucion.ESTADOS,
    )


def admin_detalle_devolucion(dev_id):
    if not _es_admin():
        flash('Sin permisos', 'danger')
        return redirect(url_for('web.raiz_tienda'))

    db = _db()
    dev_raw = Devolucion.obtener_por_id(db, dev_id)
    if not dev_raw:
        flash('Devolución no encontrada', 'danger')
        return redirect(url_for('web.admin_devoluciones'))

    # 🏪 Si es de un solo vendedor, la gestiona el vendedor, no el admin
    if not _admin_ve_devolucion(db, dev_raw):
        flash('Esta devolución es de un vendedor y la gestiona él', 'warning')
        return redirect(url_for('web.admin_devoluciones'))

    dev = _asegurar_devolucion_para_template(Devolucion.formatear(dev_raw))
    dev = _aplicar_vista_admin(db, dev)

    pedido = None
    try:
        oid = _to_oid(dev.get('pedido_id'))
        if oid:
            pedido = db.pedidos.find_one({'_id': oid})
            if pedido:
                pedido['_id'] = str(pedido['_id'])
                raw = pedido.get('items')
                if isinstance(raw, dict):
                    pedido['items_list'] = list(raw.values())
                elif isinstance(raw, list):
                    pedido['items_list'] = raw
                else:
                    pedido['items_list'] = []
                pedido['items'] = pedido['items_list']
    except Exception as e:
        current_app.logger.warning(f'[devoluciones] No se pudo cargar pedido {dev.get("pedido_id")}: {e}')

    return render_template(
        'admin/devolucion_detalle.html',
        devolucion=dev,
        pedido=pedido,
        motivos=Devolucion.MOTIVOS,
        estados=Devolucion.ESTADOS,
    )


def admin_cambiar_estado_devolucion(dev_id):
    """
    POST /admin/devoluciones/<dev_id>/estado
    Payload JSON: { estado, notas | motivo_admin, monto_reembolsado? }
    """
    if not _es_admin():
        return jsonify({'success': False, 'message': 'No autorizado'}), 403

    db = _db()
    dev = Devolucion.obtener_por_id(db, dev_id)
    if not dev:
        return jsonify({'success': False, 'message': 'Devolución no encontrada'}), 404

    # 🏪 El admin no puede tocar devoluciones de un solo vendedor
    if not _admin_ve_devolucion(db, dev):
        return jsonify({
            'success': False,
            'message': 'Esta devolución pertenece a un vendedor y la gestiona él'
        }), 403

    data = request.get_json() or {}
    nuevo_estado = (data.get('estado') or '').strip()

    motivo_admin = (
        data.get('motivo_admin')
        or data.get('notas')
        or ''
    ).strip()

    monto_reembolsado = data.get('monto_reembolsado')

    if nuevo_estado not in Devolucion.ESTADOS:
        return jsonify({
            'success': False,
            'message': f'Estado inválido. Válidos: {Devolucion.ESTADOS}'
        }), 400

    if nuevo_estado == 'reembolsada' and not monto_reembolsado:
        # 💰 Solo el monto de lo que es del admin (no el de los vendedores)
        vista = _aplicar_vista_admin(
            db, _asegurar_devolucion_para_template(Devolucion.formatear(dict(dev)))
        )
        monto_reembolsado = float(
            vista.get('monto_total')
            or dev.get('monto_total')
            or dev.get('total')
            or 0
        )

    ok = _actualizar_estado_seguro(
        db, dev_id, nuevo_estado,
        motivo_admin=motivo_admin,
        admin_id=_uid(),
        monto_reembolsado=monto_reembolsado,
    )

    if not ok:
        return jsonify({'success': False, 'message': 'No se pudo actualizar'}), 500

    if nuevo_estado == 'reembolsada':
        try:
            oid = _to_oid(dev.get('pedido_id'))
            if oid:
                db.pedidos.update_one(
                    {'_id': oid},
                    {'$set': {
                        'estado': 'reembolsado',
                        'fecha_reembolso': datetime.utcnow(),
                        'updated_at': datetime.utcnow(),
                    }}
                )
        except Exception as e:
            current_app.logger.warning(
                f'[devoluciones] No se pudo actualizar pedido tras reembolso: {e}'
            )

    return jsonify({
        'success': True,
        'message': f'Devolución marcada como {nuevo_estado}',
    })


# ================================================================
# ⭐ ALIAS DE COMPATIBILIDAD
# ================================================================

admin_cambiar_estado            = admin_cambiar_estado_devolucion
admin_actualizar_estado_devolucion = admin_cambiar_estado_devolucion
admin_actualizar_estado         = admin_cambiar_estado_devolucion