# ================================================================
# CONTROLLER: MARKETPLACE — COMPLETO Y CORREGIDO
# (tu archivo original, con dashboard() ya parchado:
#  devoluciones + graficos, e import de timedelta agregado)
# ================================================================
from datetime import datetime, timezone, timedelta
from flask import (
    render_template, request, redirect, url_for, session,
    jsonify, flash, abort, current_app
)
from app.models.marketplace_model import Vendedor
from app.models.productos_model import Producto
from bson import ObjectId
import sys


# ------------------------------------------------------------
# HELPERS
# ------------------------------------------------------------
def _db():
    """Devuelve la base de datos Mongo de forma robusta."""
    app = current_app
    db = getattr(app, 'db', None)
    if db is not None: return db

    mongo = getattr(app, 'mongo', None)
    if mongo is not None:
        db = getattr(mongo, 'db', None)
        if db is not None: return db

    try:
        extensions = getattr(app, 'extensions', {}) or {}
        for key in ('pymongo', 'mongo'):
            ext = extensions.get(key)
            if ext is not None:
                db = getattr(ext, 'db', None)
                if db is not None: return db
    except Exception: pass

    try:
        for key in ('DB', 'MONGO_DB', 'DATABASE'):
            db = app.config.get(key)
            if db is not None: return db
    except Exception: pass

    try:
        mongo_uri = app.config.get('MONGO_URI') or app.config.get('MONGO_URI_ATLAS')
        if mongo_uri:
            from pymongo import MongoClient
            client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
            db = client.get_default_database()
            try:
                app.db = db
                app.mongo_client = client
            except Exception: pass
            return db
    except Exception as e:
        print(f"⚠️ [_db] Fallo creando cliente Mongo con MONGO_URI: {e}", file=sys.stderr)

    raise RuntimeError("No hay conexión a MongoDB configurada.")


def _uid():
    return session.get('user_id')


def _es_admin():
    return session.get('rol') == 'admin'


def _vendedor_actual():
    if not _uid():
        return None
    return Vendedor.obtener_por_user(_db(), _uid())


def _vendedor_es_valido(v):
    return v and v.get('estado') == 'aprobado' and v.get('activo')


def _filtro_productos_vendedor(vendedor_id):
    """Filtro Mongo para productos de un vendedor (string u ObjectId)."""
    vid_str = str(vendedor_id)
    vids = [vid_str]
    if ObjectId.is_valid(vid_str):
        vids.append(ObjectId(vid_str))
    return {'vendedor_id': {'$in': vids}}


# ============================================================
# ⭐ HELPER: FILTRADO EN PYTHON (TOLERANTE)
# ============================================================
def _es_producto_visible(p):
    """Devuelve True si el producto debe mostrarse públicamente."""
    if p.get('activo') is False:
        return False

    estado_raw = p.get('estado')
    if estado_raw is None:
        return True

    estado = str(estado_raw).strip().lower()
    ESTADOS_EXCLUIDOS = {
        'inactivo', 'borrador', 'deshabilitado',
        'eliminado', 'rechazado', 'pausado', 'bloqueado',
    }
    return estado not in ESTADOS_EXCLUIDOS


# ============================================================
# ⭐ HELPER: CALCULAR MÉTRICAS REALES DE UN VENDEDOR
# ============================================================
def _calcular_metricas_reales(vendedor_id, db=None):
    if db is None:
        db = _db()

    if not vendedor_id:
        return {'productos': 0, 'ventas': 0, 'ingresos': 0.0, 'comisiones': 0.0}

    vid_str = str(vendedor_id)

    # 1. Contar productos del vendedor
    total_productos = 0
    try:
        total_productos = db.productos.count_documents(_filtro_productos_vendedor(vendedor_id))
    except Exception as e:
        current_app.logger.warning(f'[_calcular_metricas_reales] Error contando productos: {e}')

    # 2. Contar ventas
    total_ventas = 0
    total_ingresos = 0.0
    try:
        filtro_pedidos = {
            '$or': [
                {'items.vendedor_id': vid_str},
                {'items_list.vendedor_id': vid_str},
            ],
            'estado': {'$ne': 'cancelado'},
        }
        if ObjectId.is_valid(vid_str):
            filtro_pedidos['$or'].append({'items.vendedor_id': ObjectId(vid_str)})
            filtro_pedidos['$or'].append({'items_list.vendedor_id': ObjectId(vid_str)})

        pedidos = list(db.pedidos.find(filtro_pedidos))

        for pedido in pedidos:
            items = pedido.get('items') or pedido.get('items_list') or []
            for item in items:
                item_vid = str(item.get('vendedor_id') or '')
                if item_vid == vid_str:
                    total_ventas += int(item.get('cantidad') or 1)
                    precio = float(item.get('precio') or 0)
                    cantidad = int(item.get('cantidad') or 1)
                    total_ingresos += precio * cantidad
    except Exception as e:
        current_app.logger.warning(f'[_calcular_metricas_reales] Error contando ventas: {e}')

    # 3. Comisiones
    comision_pct = 15.0
    try:
        v = Vendedor.obtener_por_id(db, vendedor_id)
        if v:
            comision_pct = float(v.get('comision_pct', 15.0))
    except Exception:
        pass

    total_comisiones = round(total_ingresos * (comision_pct / 100.0), 2)

    return {
        'productos':  total_productos,
        'ventas':     total_ventas,
        'ingresos':   round(total_ingresos, 2),
        'comisiones': total_comisiones,
    }


def _formatear_vendedor_con_metricas(v):
    if not v:
        return {}
    try:
        v_fmt = Vendedor.formatear(v)
    except Exception as e:
        current_app.logger.warning(f'[_formatear_vendedor_con_metricas] Error formateando: {e}')
        return {}

    vid = v_fmt.get('_id') or str(v.get('_id', ''))
    metricas_reales = _calcular_metricas_reales(vid)
    v_fmt['metricas'] = metricas_reales
    return v_fmt


def _precio_de_producto(p):
    variables = p.get('variables') or []
    if variables:
        con_stock = [var for var in variables if (var.get('stock') or 0) > 0]
        if con_stock:
            return float(con_stock[0].get('precio') or 0)
        return float(variables[0].get('precio') or 0)
    return float(p.get('precio') or 0)


def _normalizar_producto(p, cat_map=None, marca_map=None):
    p = dict(p)
    if '_id' in p and not isinstance(p['_id'], str):
        p['_id'] = str(p['_id'])

    p['precio_mostrado'] = _precio_de_producto(p)
    fotos = p.get('fotos') or []
    p['foto_principal'] = fotos[0] if fotos else None

    if cat_map is not None:
        cat_id = p.get('categoria_id')
        p['nombre_categoria'] = cat_map.get(str(cat_id), '') if cat_id else ''
    if marca_map is not None:
        marca_id = p.get('marca_id')
        p['nombre_marca'] = marca_map.get(str(marca_id), '') if marca_id else ''

    return p


# ============================================================
# ⭐ PÁGINA PRINCIPAL DEL MARKETPLACE
# ============================================================
def index():
    db = _db()
    q = (request.args.get('q') or '').strip()
    categoria_id = (request.args.get('categoria') or '').strip()
    marca_id = (request.args.get('marca') or '').strip()
    orden = (request.args.get('orden') or 'recientes').strip()

    # Vendedores
    try:
        vendedores_raw = list(
            db[Vendedor.COLLECTION].find({'estado': 'aprobado', 'activo': True}).sort('created_at', -1).limit(8)
        )
        vendedores = []
        for v in vendedores_raw:
            v_fmt = _formatear_vendedor_con_metricas(v)
            if v_fmt: vendedores.append(v_fmt)
    except Exception as e:
        current_app.logger.warning(f'[marketplace.index] vendedores: {e}')
        vendedores = []

    # Categorías y marcas
    try:
        categorias = list(db.categorias.find({}).sort('nombre', 1))
    except Exception:
        categorias = []

    try:
        marcas = list(db.marcas.find({
            '$or': [
                {'estado': 'aprobada'}, {'estado': 'aprobado'}, {'estado': 'activa'},
                {'estado': 'activo'}, {'activa': True}, {'estado': {'$exists': False}},
            ]
        }).sort('nombre_comercial', 1).limit(50))
    except Exception:
        marcas = []

    cat_map = {str(c['_id']): c.get('nombre', '') for c in categorias}
    marca_map = {str(m['_id']): m.get('nombre_comercial', m.get('nombre', '')) for m in marcas}

    # Productos
    try:
        productos_raw = list(db.productos.find({}).sort('created_at', -1))
    except Exception as e:
        current_app.logger.warning(f'[marketplace.index] productos: {e}')
        productos_raw = []

    productos_filtrados = []
    for p in productos_raw:
        if _es_producto_visible(p):
            if q and q.lower() not in (p.get('nombre') or '').lower() and q.lower() not in (p.get('descripcion') or '').lower():
                continue
            if categoria_id and str(p.get('categoria_id')) != str(categoria_id):
                continue
            if marca_id and str(p.get('marca_id')) != str(marca_id):
                continue
            productos_filtrados.append(p)

    productos = [_normalizar_producto(p, cat_map, marca_map) for p in productos_filtrados[:48]]

    # Stats
    total_vendedores = 0
    try:
        total_vendedores = db[Vendedor.COLLECTION].count_documents({'estado': 'aprobado', 'activo': True})
    except Exception: pass

    total_productos = len(productos_filtrados)

    stats = {'vendedores': total_vendedores, 'productos': total_productos}

    usuario = None
    if _uid():
        try:
            usuario = db.usuarios.find_one({'_id': ObjectId(_uid())})
            if usuario:
                usuario.pop('password', None)
                usuario.pop('password_hash', None)
                usuario.pop('contrasena', None)
        except Exception: pass

    vendedor_mkt = None
    if _uid():
        v_raw = _vendedor_actual()
        if _vendedor_es_valido(v_raw):
            vendedor_mkt = _formatear_vendedor_con_metricas(v_raw)

    return render_template(
        'tienda/marketplace/index.html',
        vendedores=vendedores, productos=productos, categorias=categorias, marcas=marcas,
        usuario=usuario, vendedor=vendedor_mkt, stats=stats,
        q=q, categoria_id=categoria_id, marca_id=marca_id, orden=orden,
    )


# ============================================================
# REGISTRO DE VENDEDOR
# ============================================================
def registro():
    if not _uid():
        flash('Debes iniciar sesión para registrarte como vendedor', 'warning')
        return redirect(url_for('web.login') + '?next=' + url_for('web.marketplace_registro'))

    db = _db()
    existing = Vendedor.obtener_por_user(db, _uid())
    if existing:
        estado = existing.get('estado', 'pendiente')
        if estado == 'aprobado':
            return redirect(url_for('web.marketplace_dashboard'))
        return redirect(url_for('web.marketplace_estado'))

    if request.method == 'POST':
        data = {
            'nombre_tienda':   request.form.get('nombre_tienda', '').strip(),
            'descripcion':     request.form.get('descripcion', '').strip(),
            'rfc':             request.form.get('rfc', '').strip(),
            'razon_social':    request.form.get('razon_social', '').strip(),
            'telefono':        request.form.get('telefono', '').strip(),
            'email_contacto':  request.form.get('email_contacto', '').strip(),
            'categorias':      request.form.getlist('categorias') or [],
            'comision_pct':    float(request.form.get('comision_pct', 15) or 15),
            'banco_nombre':    request.form.get('banco_nombre', '').strip(),
            'banco_clabe':     request.form.get('banco_clabe', '').strip(),
            'banco_titular':   request.form.get('banco_titular', '').strip(),
            'direccion': {
                'calle':       request.form.get('dir_calle', '').strip(),
                'numero':      request.form.get('dir_numero', '').strip(),
                'colonia':     request.form.get('dir_colonia', '').strip(),
                'cp':          request.form.get('dir_cp', '').strip(),
                'ciudad':      request.form.get('dir_ciudad', '').strip(),
                'estado':      request.form.get('dir_estado', '').strip(),
            },
        }

        if not data['nombre_tienda']:
            flash('El nombre de la tienda es obligatorio', 'danger')
            return render_template('tienda/marketplace/registro.html', form=data)
        if not data['rfc'] or len(data['rfc']) < 12:
            flash('El RFC es obligatorio (12-13 caracteres)', 'danger')
            return render_template('tienda/marketplace/registro.html', form=data)
        if not data['banco_clabe'] or len(data['banco_clabe']) != 18:
            flash('La CLABE debe tener 18 dígitos', 'danger')
            return render_template('tienda/marketplace/registro.html', form=data)

        try:
            Vendedor.crear(db, data, _uid())
            db.usuarios.update_one(
                {'_id': ObjectId(_uid())},
                {'$set': {'es_vendedor': True, 'updated_at': datetime.now(timezone.utc)}}
            )
            flash('¡Solicitud enviada! Un administrador revisará tu tienda pronto.', 'success')
            return redirect(url_for('web.marketplace_estado'))
        except Exception as e:
            current_app.logger.error(f'[marketplace_registro] ERROR: {e}')
            flash(f'Error al crear la tienda: {e}', 'danger')

    return render_template('tienda/marketplace/registro.html', form={})


def estado_solicitud():
    if not _uid():
        return redirect(url_for('web.login'))
    v = _vendedor_actual()
    if not v:
        return redirect(url_for('web.marketplace_registro'))
    v = _formatear_vendedor_con_metricas(v)
    return render_template('tienda/marketplace/estado.html', vendedor=v)


# ============================================================
# DASHBOARD DEL VENDEDOR — ⭐ CORREGIDO (dev + graficos)
# ============================================================
def dashboard():
    if not _uid():
        flash('Inicia sesión', 'warning')
        return redirect(url_for('web.login'))

    v_raw = _vendedor_actual()
    if not v_raw:
        return redirect(url_for('web.marketplace_registro'))
    if v_raw.get('estado') != 'aprobado':
        return redirect(url_for('web.marketplace_estado'))

    v = _formatear_vendedor_con_metricas(v_raw)
    db = _db()

    try:
        productos = list(db.productos.find(_filtro_productos_vendedor(v['_id'])).sort('created_at', -1))
    except Exception:
        productos = []

    try:
        pedidos_recientes = list(
            db.pedidos.find({
                '$or': [
                    {'items.vendedor_id': v['_id']},
                    {'items_list.vendedor_id': v['_id']},
                ]
            }).sort('created_at', -1).limit(10)
        )
    except Exception:
        pedidos_recientes = []

    metricas = v.get('metricas', {}) or {}
    total_ventas     = metricas.get('ventas', 0)
    total_ingresos   = metricas.get('ingresos', 0)
    total_comisiones = metricas.get('comisiones', 0)
    saldo_neto       = round(total_ingresos - total_comisiones, 2)

    # ============================================================
    # ⭐ NUEVO: DEVOLUCIONES DEL VENDEDOR + DATOS PARA GRAFICAS
    # ============================================================
    ids_vendedor = {str(v['_id']), str(v_raw.get('_id', ''))}
    for _k in ('user_id', 'usuario_id', 'owner_id'):
        if v.get(_k):
            ids_vendedor.add(str(v[_k]))
        if v_raw.get(_k):
            ids_vendedor.add(str(v_raw[_k]))
    if _uid():
        ids_vendedor.add(str(_uid()))
    ids_vendedor.discard('')

    producto_ids = {str(p['_id']) for p in productos}
    _cache_prod = {}

    def _es_mio(item):
        if not isinstance(item, dict):
            return False
        if str(item.get('vendedor_id') or '') in ids_vendedor:
            return True
        pid = str(item.get('producto_id') or item.get('id') or '')
        if not pid:
            return False
        if pid in producto_ids:
            return True
        # Resolver el producto (la devolucion puede traer productos
        # que no salieron en la lista de `productos` de arriba)
        if pid not in _cache_prod:
            prod = None
            try:
                if ObjectId.is_valid(pid):
                    prod = db.productos.find_one({'_id': ObjectId(pid)})
            except Exception:
                prod = None
            _cache_prod[pid] = prod
        prod = _cache_prod[pid]
        return bool(prod) and str(prod.get('vendedor_id') or '') in ids_vendedor

    devoluciones = []
    try:
        for d in db.devoluciones.find({}).sort('created_at', -1).limit(300):
            mis, sub = [], 0.0
            for it in (d.get('items') or []):
                if _es_mio(it):
                    try:
                        precio = float(it.get('precio') or 0)
                        cant = int(it.get('cantidad') or 1)
                    except (TypeError, ValueError):
                        precio, cant = 0.0, 1
                    sub += precio * cant
                    mis.append({'nombre': it.get('nombre', 'Producto'),
                                'cantidad': cant, 'precio': precio})
            if mis:
                devoluciones.append({
                    '_id': str(d['_id']),
                    'numero_devolucion': d.get('numero_devolucion') or '',
                    'numero_pedido': d.get('numero_pedido') or d.get('pedido_numero') or '',
                    'pedido_id': str(d.get('pedido_id') or ''),
                    'estado': str(d.get('estado') or 'solicitada'),
                    'created_at': d.get('created_at'),
                    'mis_items': mis,
                    'mi_subtotal': round(sub, 2),
                    'monto_total': round(sub, 2),
                })
    except Exception as e:
        print(f"[Marketplace dashboard] ERROR devoluciones: {e}", file=sys.stderr)

    devoluciones_pendientes = sum(
        1 for d in devoluciones
        if d['estado'] in ('solicitada', 'aprobada', 'en_transito'))

    _orden = ['solicitada', 'aprobada', 'en_transito', 'recibida',
              'reembolsada', 'rechazada', 'cancelada']
    dev_labels, dev_data = [], []
    for _e in _orden:
        _n = sum(1 for d in devoluciones if d['estado'] == _e)
        if _n:
            dev_labels.append(_e.replace('_', ' ').title())
            dev_data.append(_n)

    # Grafica de ingresos: ultimos 7 dias, sumando SOLO los items
    # de este vendedor en cada pedido (igual que tus metricas).
    labels_7d, ingresos_7d = [], []
    try:
        pedidos_chart = list(db.pedidos.find({
            '$or': [
                {'items.vendedor_id': v['_id']},
                {'items_list.vendedor_id': v['_id']},
            ],
            'estado': {'$ne': 'cancelado'},
        }).sort('created_at', -1).limit(200))

        _hoy = datetime.now(timezone.utc)
        for _i in range(6, -1, -1):
            _dia = _hoy - timedelta(days=_i)
            _ini = datetime(_dia.year, _dia.month, _dia.day)
            _fin = _ini + timedelta(days=1)
            _tot = 0.0
            for _p in pedidos_chart:
                _f = _p.get('created_at')
                if not isinstance(_f, datetime):
                    continue
                if _f.tzinfo is not None:
                    _f = _f.astimezone(timezone.utc).replace(tzinfo=None)
                if _ini <= _f < _fin:
                    for _it in (_p.get('items') or _p.get('items_list') or []):
                        if isinstance(_it, dict) and str(_it.get('vendedor_id') or '') == str(v['_id']):
                            try:
                                _tot += float(_it.get('precio') or 0) * int(_it.get('cantidad') or 1)
                            except (TypeError, ValueError):
                                pass
            labels_7d.append(_dia.strftime('%a %d'))
            ingresos_7d.append(round(_tot, 2))
    except Exception as e:
        print(f"[Marketplace dashboard] ERROR grafica ingresos: {e}", file=sys.stderr)
        labels_7d, ingresos_7d = [], []

    print(f"[Marketplace dashboard] productos={len(productos)} "
          f"devoluciones={len(devoluciones)} pendientes={devoluciones_pendientes} "
          f"ingresos_7d={ingresos_7d}", file=sys.stderr)

    return render_template(
        'admin/marketplace/dashboard.html',
        vendedor=v, productos=productos, pedidos=pedidos_recientes,
        total_ventas=total_ventas, total_ingresos=total_ingresos,
        total_comisiones=total_comisiones, saldo_neto=saldo_neto,
        # ⭐ nuevo
        devoluciones=devoluciones,
        devoluciones_pendientes=devoluciones_pendientes,
        total_devoluciones=len(devoluciones),
        labels_7d=labels_7d,
        ingresos_7d=ingresos_7d,
        dev_labels=dev_labels,
        dev_data=dev_data,
    )


# ============================================================
# ⭐ NUEVO: VENDEDOR — ACTUALIZAR ESTADO DE UN PEDIDO
#    (pendiente, confirmado, preparando, enviado, entregado, cancelado)
#    Usada por el select de "Mis pedidos" y el botón "Marcar entregado".
# ============================================================
ESTADOS_PEDIDO_VENDEDOR = {
    'pendiente', 'confirmado', 'preparando',
    'enviado', 'entregado', 'cancelado',
}
# Estados finales: una vez alcanzados el vendedor ya no los cambia
ESTADOS_PEDIDO_FINALES = {'entregado', 'cancelado'}


def actualizar_estado_pedido(pedido_id):
    if not _uid():
        return jsonify({'success': False, 'message': 'Inicia sesión'}), 401

    v_raw = _vendedor_actual()
    if not _vendedor_es_valido(v_raw):
        return jsonify({'success': False, 'message': 'Tienda no autorizada'}), 403

    data = request.get_json(silent=True) or {}
    nuevo = str(data.get('estado') or '').strip().lower()

    if nuevo not in ESTADOS_PEDIDO_VENDEDOR:
        return jsonify({'success': False, 'message': 'Estado no válido'}), 400

    if not ObjectId.is_valid(pedido_id):
        return jsonify({'success': False, 'message': 'ID de pedido inválido'}), 400

    db = _db()
    vid_str = str(v_raw['_id'])

    try:
        pedido = db.pedidos.find_one({'_id': ObjectId(pedido_id)})
    except Exception as e:
        current_app.logger.error(f'[actualizar_estado_pedido] Error buscando pedido: {e}')
        return jsonify({'success': False, 'message': 'Error al buscar el pedido'}), 500

    if not pedido:
        return jsonify({'success': False, 'message': 'Pedido no encontrado'}), 404

    # El pedido debe incluir al menos un producto de este vendedor
    items = pedido.get('items') or pedido.get('items_list') or []
    es_del_vendedor = any(str(i.get('vendedor_id') or '') == vid_str for i in items)
    if not es_del_vendedor:
        return jsonify({'success': False, 'message': 'Este pedido no incluye tus productos'}), 403

    actual = str(pedido.get('estado') or 'pendiente').lower()

    if actual == nuevo:
        return jsonify({'success': True, 'estado': nuevo, 'message': 'Sin cambios'})

    if actual in ESTADOS_PEDIDO_FINALES:
        return jsonify({
            'success': False,
            'message': f'El pedido ya está {actual} y no se puede modificar'
        }), 400

    ahora = datetime.now(timezone.utc)
    set_fields = {'estado': nuevo, 'updated_at': ahora}

    if nuevo == 'entregado':
        set_fields['fecha_entrega_real'] = ahora
    elif nuevo == 'cancelado':
        set_fields['fecha_cancelacion'] = ahora

    try:
        db.pedidos.update_one(
            {'_id': ObjectId(pedido_id)},
            {
                '$set': set_fields,
                '$push': {
                    'historial_estados': {
                        'de': actual,
                        'a': nuevo,
                        'fecha': ahora,
                        'por': 'vendedor',
                        'vendedor_id': vid_str,
                    }
                },
            }
        )
    except Exception as e:
        current_app.logger.error(f'[actualizar_estado_pedido] Error actualizando: {e}')
        return jsonify({'success': False, 'message': 'No se pudo actualizar el pedido'}), 500

    return jsonify({'success': True, 'estado': nuevo, 'message': f'Pedido marcado como {nuevo}'})


# ============================================================
# ADMIN
# ============================================================
def admin_lista():
    if not _es_admin():
        abort(403)
    db = _db()
    estado_filtro = request.args.get('estado', 'todos')
    vendedores_raw = Vendedor.listar(db, estado=estado_filtro, solo_activos=False, limite=200)

    vendedores = []
    for v in vendedores_raw:
        v_fmt = _formatear_vendedor_con_metricas(v)
        if v_fmt: vendedores.append(v_fmt)

    counts = {
        'todos':      db[Vendedor.COLLECTION].count_documents({}),
        'pendiente':  db[Vendedor.COLLECTION].count_documents({'estado': 'pendiente'}),
        'aprobado':   db[Vendedor.COLLECTION].count_documents({'estado': 'aprobado'}),
        'rechazado':  db[Vendedor.COLLECTION].count_documents({'estado': 'rechazado'}),
        'suspendido': db[Vendedor.COLLECTION].count_documents({'estado': 'suspendido'}),
    }

    return render_template(
        'admin/marketplace/vendedores.html',
        vendedores=vendedores, counts=counts, estado_filtro=estado_filtro,
    )


def admin_detalle(vid):
    if not _es_admin():
        abort(403)
    v_raw = Vendedor.obtener_por_id(_db(), vid)
    if not v_raw:
        abort(404)

    v = _formatear_vendedor_con_metricas(v_raw)
    db = _db()

    try:
        productos = list(db.productos.find(_filtro_productos_vendedor(v['_id'])))
    except Exception:
        productos = []

    usuario = None
    if v.get('user_id'):
        try:
            usuario = db.usuarios.find_one({'_id': ObjectId(v['user_id'])})
            if usuario:
                usuario['_id'] = str(usuario['_id'])
                usuario.pop('password', None)
        except Exception:
            pass

    return render_template(
        'admin/marketplace/vendedor_detalle.html',
        vendedor=v, productos=productos, usuario=usuario,
    )


def admin_cambiar_estado(vid):
    if not _es_admin():
        return jsonify({'success': False, 'error': 'No autorizado'}), 403
    data = request.get_json() or {}
    nuevo_estado = data.get('estado', '').strip()
    motivo = (data.get('motivo') or '').strip()

    if nuevo_estado not in Vendedor.ESTADOS:
        return jsonify({'success': False, 'error': 'Estado inválido'}), 400

    ok = Vendedor.cambiar_estado(_db(), vid, nuevo_estado, motivo)
    if ok:
        return jsonify({'success': True, 'message': f'Vendedor marcado como {nuevo_estado}'})
    return jsonify({'success': False, 'error': 'No se pudo actualizar'}), 500


def admin_actualizar_comision(vid):
    if not _es_admin():
        return jsonify({'success': False, 'error': 'No autorizado'}), 403
    data = request.get_json() or {}
    try:
        pct = float(data.get('comision_pct', 15))
    except (ValueError, TypeError):
        return jsonify({'success': False, 'error': 'Comisión inválida'}), 400

    if pct < 0 or pct > 50:
        return jsonify({'success': False, 'error': 'La comisión debe estar entre 0 y 50'}), 400

    ok = Vendedor.actualizar(_db(), vid, {'comision_pct': pct})
    if ok:
        return jsonify({'success': True, 'message': f'Comisión actualizada a {pct}%'})
    return jsonify({'success': False, 'error': 'No se pudo actualizar'}), 500


def admin_eliminar(vid):
    if not _es_admin():
        return jsonify({'success': False, 'error': 'No autorizado'}), 403
    ok = Vendedor.eliminar(_db(), vid)
    if ok:
        return jsonify({'success': True, 'message': 'Vendedor eliminado'})
    return jsonify({'success': False, 'error': 'No se pudo eliminar'}), 500


# ============================================================
# ⭐ VISTA PÚBLICA — TIENDA DE UN VENDEDOR (CORREGIDO)
# ============================================================
def ver_tienda_publica(slug):
    """
    Vista pública de la tienda de un vendedor.
    ✅ FIX: Muestra TODOS los productos del vendedor para que aparezcan
    en la tienda pública, sin importar su estado o si están activos.
    """
    db = _db()
    v_raw = Vendedor.obtener_por_slug(db, slug)
    if not v_raw:
        abort(404)
    if v_raw.get('estado') != 'aprobado' or not v_raw.get('activo', True):
        abort(404)

    v = _formatear_vendedor_con_metricas(v_raw)

    # 1. Cargar TODOS los productos del vendedor (sin filtro de estado)
    try:
        filtro_vendedor = _filtro_productos_vendedor(v['_id'])
        productos_raw = list(db.productos.find(filtro_vendedor).sort('created_at', -1))
    except Exception as e:
        current_app.logger.warning(f'[ver_tienda_publica] Error buscando productos: {e}')
        productos_raw = []

    # 2. Mostrar todos los productos (sin filtrar por activo/estado)
    productos = productos_raw[:48]

    # 3. Normalizar para el template
    for p in productos:
        p['_id'] = str(p['_id'])
        p['precio_mostrado'] = _precio_de_producto(p)
        fotos = p.get('fotos') or []
        p['foto_principal'] = fotos[0] if fotos else None

    # 4. Categorías del vendedor
    try:
        categorias_ids = db.productos.distinct(
            'categoria_id',
            dict(_filtro_productos_vendedor(v['_id']), categoria_id={'$ne': None})
        )
        categorias = list(db.categorias.find({
            '_id': {'$in': [ObjectId(cid) for cid in categorias_ids if cid]}
        }))
    except Exception:
        categorias = []

    return render_template(
        'tienda/marketplace/vendedor_tienda.html',
        vendedor=v, productos=productos, categorias=categorias,
    )


# ============================================================
# ⭐ API — LISTAR VENDEDORES (JSON)
# ============================================================
def api_vendedores():
    try:
        db = _db()
        limite = min(int(request.args.get('limite', 24)), 100)
        categoria = (request.args.get('categoria') or '').strip()
        solo_destacados = request.args.get('destacados') == '1'
        q = (request.args.get('q') or '').strip()

        query = {'estado': 'aprobado', 'activo': True}
        if categoria: query['categorias'] = categoria
        if solo_destacados: query['destacado'] = True
        if q: query['nombre_tienda'] = {'$regex': q, '$options': 'i'}

        vendedores_raw = list(db[Vendedor.COLLECTION].find(query).sort('created_at', -1).limit(limite))
        vendedores = []
        for v in vendedores_raw:
            v_fmt = _formatear_vendedor_con_metricas(v)
            if v_fmt: vendedores.append(v_fmt)

        return jsonify({'success': True, 'total': len(vendedores), 'vendedores': vendedores})
    except Exception as e:
        current_app.logger.error(f'[api_vendedores] ERROR: {e}')
        return jsonify({'success': False, 'error': str(e)}), 500


# ============================================================
# ⭐ API — DETALLE DE UN VENDEDOR (JSON)
# ============================================================
def api_vendedor(vid):
    try:
        db = _db()
        v_raw = Vendedor.obtener_por_id(db, vid)
        if not v_raw:
            return jsonify({'success': False, 'error': 'Vendedor no encontrado'}), 404
        if v_raw.get('estado') != 'aprobado' or not v_raw.get('activo', True):
            return jsonify({'success': False, 'error': 'Vendedor no disponible'}), 404

        v = _formatear_vendedor_con_metricas(v_raw)

        try:
            productos_raw = list(db.productos.find(_filtro_productos_vendedor(v['_id'])).limit(20).sort('created_at', -1))
            productos = productos_raw

            for p in productos:
                p['_id'] = str(p['_id'])
                p['precio_mostrado'] = _precio_de_producto(p)
                fotos = p.get('fotos') or []
                p['foto_principal'] = fotos[0] if fotos else None
        except Exception:
            productos = []

        return jsonify({'success': True, 'vendedor': v, 'productos': productos})
    except Exception as e:
        current_app.logger.error(f'[api_vendedor] ERROR: {e}')
        return jsonify({'success': False, 'error': str(e)}), 500
