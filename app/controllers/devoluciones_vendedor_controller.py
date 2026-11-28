# ================================================================
# app/controllers/devoluciones_vendedor_controller.py
# Vista de devoluciones para VENDEDORES del marketplace
# Templates: app/templates/admin/marketplace/
#   - devoluciones.html
#   - devolucion_detalle.html
# ================================================================
# CORRECCIÓN PRINCIPAL (por qué NO aparecía ninguna devolución):
#
# 1) Devolucion.listar_por_vendedor() filtra EN MONGO por
#    items.vendedor_id == vendedor_id (id de la TIENDA, colección
#    `vendedores`). Pero en tu proyecto conviven DOS sistemas:
#      - Productos NATIVOS:  productos.vendedor_id = str(user_id)
#                            (id de `usuarios`, ver crear_producto)
#      - Productos MARKETPLACE: productos.vendedor_id = v['_id']
#                            (id de la tienda, ver vendedor_nuevo_producto)
#    Y las devoluciones legacy / nativas guardan en sus items solo
#    `producto_id` o `id`, SIN `vendedor_id`.
#    => La consulta de Mongo devolvía [] y el segundo filtro en
#       Python (el que sí resolvía por producto) NUNCA se ejecutaba.
#
# 2) contar_por_estado_vendedor() tenía el mismo filtro, por eso
#    los contadores también salían en 0.
#
# 3) _vendedor_actual() solo probaba Vendedor.obtener_por_usuario_id,
#    pero vendedor_controller.py usa Vendedor.obtener_por_user.
#    Si tu modelo solo tiene uno de los dos, devolvía None / otro doc.
#
# SOLUCIÓN APLICADA EN ESTE ARCHIVO:
# - Se trabaja con TODOS los ids del vendedor a la vez:
#   { tienda_id, usuario_id de la tienda, user_id de sesión }.
# - Se obtienen los producto_ids del vendedor buscando en
#   `productos` por TODOS esos ids (string y ObjectId).
# - Un item es del vendedor si:
#     item.vendedor_id in ids_del_vendedor
#     OR item.producto_id / item.id in producto_ids
#     OR (fallback) productos.vendedor_id resuelto por producto.
# - La lista NO depende solo de listar_por_vendedor(): se unen
#   (sin duplicar) listar_por_vendedor() por cada id + consultas
#   directas a `devoluciones` + barrido de las últimas 500 como
#   último recurso, y DESPUÉS se filtra en Python.
# - Los contadores se calculan en Python desde la lista ya filtrada.
# - Si el usuario es vendedor NATIVO y no tiene tienda en
#   `vendedores`, se crea un vendedor "puente" con _id = user_id,
#   para que sus productos/devoluciones sí aparezcan.
# ================================================================

import os
from datetime import datetime
from flask import (
    render_template, render_template_string, request, redirect, url_for,
    session, jsonify, flash, current_app
)
from jinja2 import TemplateNotFound
from bson import ObjectId

from app.models.devoluciones_model import Devolucion

try:
    from app.models.marketplace_model import Vendedor
    MARKETPLACE_OK = True
except ImportError:
    Vendedor = None
    MARKETPLACE_OK = False

TPL_LISTA = 'admin/marketplace/devoluciones.html'
TPL_DETALLE = 'admin/marketplace/devolucion_detalle.html'

TRANSICIONES_VENDEDOR = {
    'solicitada':  ('aprobada', 'rechazada'),
    'aprobada':    ('reembolsada',),
    'en_transito': ('reembolsada',),
    'recibida':    ('reembolsada',),
}

# ================================================================
# HELPERS BASE
# ================================================================

def _db():
    return current_app.db

def _uid():
    uid = session.get('user_id')
    return str(uid) if uid else None

def _to_oid(value):
    try:
        return ObjectId(str(value))
    except Exception:
        return None

def _variantes(valor):
    """[str, ObjectId] de un id, para consultar campos mixtos en Mongo."""
    out = []
    if valor is None or str(valor) == '':
        return out
    out.append(str(valor))
    oid = _to_oid(valor)
    if oid is not None:
        out.append(oid)
    return out

# ================================================================
# PLANTILLAS (sin cambios, ya funcionaba)
# ================================================================

_TPL_CACHE = {}

def _buscar_plantilla(nombre):
    cache = _TPL_CACHE.get(nombre)
    if cache and os.path.isfile(cache):
        return cache
    base = os.path.dirname(current_app.root_path)
    ignorar = {'.git', 'node_modules', 'venv', '.venv', 'env',
               '__pycache__', 'site-packages'}
    rel = nombre.replace('\\', '/').strip('/').lower()
    archivo = os.path.basename(rel)
    validos = {archivo, archivo + '.txt'}
    pide_admin = rel.startswith('admin/')
    exactos, por_nombre = [], []
    for raiz, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in ignorar]
        partes = [p.strip() for p in raiz.replace('\\', '/').lower().split('/')]
        for f in files:
            if f.strip().lower() not in validos:
                continue
            ruta = os.path.join(raiz, f)
            resto = None
            if 'templates' in partes:
                idx = len(partes) - 1 - partes[::-1].index('templates')
                resto = '/'.join(partes[idx + 1:] + [archivo])
            if resto == rel:
                exactos.append(ruta)
            elif pide_admin or 'admin' not in partes:
                por_nombre.append(ruta)
    elegido = None
    if exactos:
        elegido = sorted(exactos, key=len)[0]
    elif por_nombre:
        por_nombre.sort(key=lambda p: ('marketplace' not in p.lower(), len(p)))
        elegido = por_nombre[0]
    if elegido:
        _TPL_CACHE[nombre] = elegido
    return elegido

def _render(nombre, _prohibe=None, **ctx):
    try:
        return render_template(nombre, **ctx)
    except TemplateNotFound:
        try:
            buscadas = current_app.jinja_loader.searchpath
        except Exception:
            buscadas = '?'
        ruta = _buscar_plantilla(nombre)
        if not ruta:
            current_app.logger.error(
                f'[Plantilla] {nombre} NO existe. Flask busca en: {buscadas}. '
                f'Crea el archivo en app/templates/{nombre}')
            raise
        with open(ruta, encoding='utf-8') as f:
            fuente = f.read()
        if _prohibe:
            for marca in _prohibe:
                if marca in fuente:
                    _TPL_CACHE.pop(nombre, None)
                    msg = (f'La plantilla "{nombre}" no existe en el searchpath '
                           f'({buscadas}) y el archivo en disco ({ruta}) NO es '
                           f'la correcta (contiene "{marca}"). '
                           f'Crea app/templates/{nombre}.')
                    current_app.logger.error(f'[Plantilla] {msg}')
                    raise TemplateNotFound(msg)
        current_app.logger.warning(
            f'[Plantilla] Flask no encontró "{nombre}". Cargada desde: {ruta}')
        return render_template_string(fuente, **ctx)

# ================================================================
# VENDEDOR ACTUAL + SUS IDS
# ================================================================

def _vendedor_actual():
    """Tienda en `vendedores` del usuario logueado, o puente nativo."""
    uid = _uid()
    if not uid:
        return None
    db = _db()

    v = None
    if MARKETPLACE_OK and Vendedor is not None:
        # Probar AMBOS nombres de helper que usa tu proyecto
        for nombre_helper in ('obtener_por_usuario_id', 'obtener_por_user',
                              'obtener_por_id_usuario', 'obtener_por_user_id'):
            try:
                helper = getattr(Vendedor, nombre_helper, None)
                if callable(helper):
                    v = helper(db, uid)
                    if v:
                        break
            except Exception as e:
                current_app.logger.debug(f'[Vendedor] {nombre_helper} falló: {e}')
        if not v:
            try:
                col = db[getattr(Vendedor, 'COLLECTION', 'vendedores')]
            except Exception:
                col = db['vendedores']
            candidatos = []
            for campo in ('usuario_id', 'user_id', 'owner_id'):
                for valor in _variantes(uid):
                    candidatos.append((campo, valor))
            for campo, valor in candidatos:
                try:
                    v = col.find_one({campo: valor})
                    if v:
                        break
                except Exception:
                    pass
            if not v:
                try:
                    email = session.get('email')
                    user = db.usuarios.find_one({'email': email}) if email else None
                    if user:
                        for q in ({'usuario_id': user['_id']},
                                  {'usuario_id': str(user['_id'])}):
                            v = col.find_one(q)
                            if v:
                                break
                except Exception:
                    pass
    if v:
        return v

    # ⭐ PUENTE NATIVO: usuario vendedor sin tienda marketplace.
    # Sus productos guardan vendedor_id = user_id, así que ese es su id.
    try:
        oid = _to_oid(uid)
        user = db.usuarios.find_one({'_id': oid}) if oid else None
        if not user:
            user = db.usuarios.find_one({'_id': uid})
        if user and (user.get('rol') in ('vendedor', 'seller') or
                     user.get('es_vendedor') or user.get('nombre_tienda')):
            return {
                '_id': str(user['_id']),
                'usuario_id': str(user['_id']),
                'nombre_tienda': user.get('nombre_tienda') or user.get('nombre', 'Vendedor'),
                'nombre': user.get('nombre', ''),
                'logo': user.get('logo', ''),
                '_es_nativo': True,
            }
    except Exception as e:
        current_app.logger.debug(f'[Vendedor] Puente nativo falló: {e}')
    return None

def _ids_del_vendedor(vendedor):
    """TODOS los ids que identifican a este vendedor, como strings."""
    ids = set()
    if vendedor:
        for k in ('_id', 'usuario_id', 'user_id', 'owner_id'):
            if vendedor.get(k):
                ids.add(str(vendedor[k]))
    uid = _uid()
    if uid:
        ids.add(str(uid))
    return ids

def _producto_ids_del_vendedor(db, ids_vendedor):
    """producto_ids (strings) cuyos vendedor_id sea cualquiera de `ids`."""
    variantes = []
    for i in ids_vendedor:
        variantes.extend(_variantes(i))
    if not variantes:
        return set()
    try:
        prods = db.productos.find(
            {'vendedor_id': {'$in': variantes}}, {'_id': 1})
        return {str(p['_id']) for p in prods}
    except Exception as e:
        current_app.logger.warning(f'[Devoluciones] productos vendedor: {e}')
        return set()

# ================================================================
# NORMALIZACIÓN PARA TEMPLATES (sin cambios de fondo)
# ================================================================

def _normalizar_item(item):
    if not isinstance(item, dict):
        return None
    out = dict(item)
    try:
        out['cantidad'] = max(1, int(out.get('cantidad') or 1))
    except (TypeError, ValueError):
        out['cantidad'] = 1
    try:
        out['precio'] = float(out.get('precio') or 0)
    except (TypeError, ValueError):
        out['precio'] = 0.0
    if not out.get('subtotal'):
        out['subtotal'] = round(out['precio'] * out['cantidad'], 2)
    else:
        try:
            out['subtotal'] = float(out['subtotal'])
        except (TypeError, ValueError):
            out['subtotal'] = round(out['precio'] * out['cantidad'], 2)
    if not isinstance(out.get('atributos'), dict):
        out['atributos'] = {}
    out['nombre'] = str(out.get('nombre') or 'Producto')
    out['imagen'] = str(out.get('imagen') or out.get('foto') or '')
    out['sku'] = str(out.get('sku') or '')
    # ⭐ Las devoluciones nativas guardan el producto en `id`, no `producto_id`
    out['producto_id'] = str(out.get('producto_id') or out.get('id') or '')
    out['vendedor_id'] = str(out.get('vendedor_id') or '')
    return out

def _normalizar_historial(historial):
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
        item['por'] = str(item.get('por') or '')
        item['nota'] = str(item.get('nota') or '')
        out.append(item)
    return out

def _normalizar_recepciones(recepciones):
    if not isinstance(recepciones, dict):
        return {}
    out = {}
    for vid, rec in recepciones.items():
        if not isinstance(rec, dict):
            rec = {}
        out[str(vid)] = {
            'recibida': bool(rec.get('recibida')),
            'notas': str(rec.get('notas') or ''),
            'fecha': rec.get('fecha'),
            'fecha_str': str(rec.get('fecha_str') or ''),
        }
    return out

def _asegurar_devolucion_para_template(dev):
    if not isinstance(dev, dict):
        return dev
    raw_items = dev.get('items')
    if isinstance(raw_items, dict):
        raw_items = list(raw_items.values())
    elif not isinstance(raw_items, list):
        raw_items = []
    items_norm = [x for x in (_normalizar_item(it) for it in raw_items) if x]
    dev['items'] = items_norm
    dev['items_list'] = items_norm
    dev['historial_estados'] = _normalizar_historial(dev.get('historial_estados'))
    dev['recepciones_vendedor'] = _normalizar_recepciones(dev.get('recepciones_vendedor'))
    try:
        dev['monto_total'] = float(dev.get('monto_total') or dev.get('total') or 0)
    except (TypeError, ValueError):
        dev['monto_total'] = 0.0
    dev['estado'] = str(dev.get('estado') or 'solicitada')
    for k in ('numero_devolucion', 'numero_pedido', 'pedido_numero',
              'motivo', 'motivo_label', 'comentarios', 'notas_admin',
              'usuario_id', 'usuario_nombre', 'usuario_email'):
        dev[k] = '' if dev.get(k) is None else str(dev[k])
    if dev.get('_id') is not None and not isinstance(dev['_id'], str):
        dev['_id'] = str(dev['_id'])
    if dev.get('pedido_id') is not None and not isinstance(dev['pedido_id'], str):
        dev['pedido_id'] = str(dev['pedido_id'])
    return dev

def _actualizar_estado_seguro(db, dev_id, nuevo_estado, **kwargs):
    try:
        return Devolucion.actualizar_estado(db, dev_id, nuevo_estado, **kwargs)
    except TypeError:
        try:
            return Devolucion.actualizar_estado(db, dev_id, nuevo_estado)
        except Exception as e:
            current_app.logger.error(f'[devoluciones-vendedor] actualizar_estado: {e}')
            return False
    except Exception as e:
        current_app.logger.error(f'[devoluciones-vendedor] actualizar_estado: {e}')
        return False

# ================================================================
# PERTENENCIA: ¿este item / esta devolución es de este vendedor?
# ================================================================

def _vendedor_id_del_producto(db, producto_id):
    if not producto_id:
        return ''
    prod = None
    oid = _to_oid(producto_id)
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
    for k in ('vendedor_id', 'owner_id', 'usuario_id'):
        if prod.get(k):
            return str(prod[k])
    return ''

def _item_es_del_vendedor(db, item, ids_vendedor, producto_ids):
    if not isinstance(item, dict):
        return False
    vid = item.get('vendedor_id') or item.get('owner_id') or item.get('usuario_id_vendedor')
    if vid and str(vid) in ids_vendedor:
        return True
    pid = str(item.get('producto_id') or item.get('id') or '')
    if pid and pid in producto_ids:
        return True
    # Fallback legacy: resolver por el documento del producto
    if pid:
        return _vendedor_id_del_producto(db, pid) in ids_vendedor
    return False

def _lista_items(dev):
    items = dev.get('items_list') or dev.get('items') or []
    if isinstance(items, dict):
        items = list(items.values())
    if not isinstance(items, list):
        return []
    return [it for it in items if isinstance(it, dict)]

def _items_del_vendedor(dev, ids_vendedor, producto_ids, db=None):
    db = db if db is not None else _db()
    return [it for it in _lista_items(dev)
            if _item_es_del_vendedor(db, it, ids_vendedor, producto_ids)]

def _todos_los_items_son_del_vendedor(dev, ids_vendedor, producto_ids, db=None):
    db = db if db is not None else _db()
    items = _lista_items(dev)
    if not items:
        return False
    return all(_item_es_del_vendedor(db, it, ids_vendedor, producto_ids)
               for it in items)

def _devolucion_pertenece_al_vendedor(dev, ids_vendedor, producto_ids, db=None):
    db = db if db is not None else _db()
    # También vale si la devolución trae vendedor_id a nivel documento
    if dev.get('vendedor_id') and str(dev['vendedor_id']) in ids_vendedor:
        return True
    return bool(_items_del_vendedor(dev, ids_vendedor, producto_ids, db=db))

def _formatear_para_vendedor(dev, vendedor, ids_vendedor, producto_ids):
    db = _db()
    d = _asegurar_devolucion_para_template(Devolucion.formatear(dev))
    mis_items = [x for x in (_normalizar_item(it) for it in
                 _items_del_vendedor(d, ids_vendedor, producto_ids, db=db)) if x]
    mi_subtotal = sum(float(it.get('precio') or 0) * int(it.get('cantidad') or 1)
                      for it in mis_items)
    recepciones = d.get('recepciones_vendedor') or {}
    mi_recepcion = {}
    ya_recibi = False
    for vid in ids_vendedor:  # la recepción pudo guardarse con otro de sus ids
        if recepciones.get(vid, {}).get('recibida'):
            mi_recepcion, ya_recibi = recepciones[vid], True
            break
    d['mis_items'] = mis_items
    d['mi_subtotal'] = round(mi_subtotal, 2)
    d['ya_recibi'] = ya_recibi
    d['mi_recepcion'] = mi_recepcion
    d['puede_gestionar'] = _todos_los_items_son_del_vendedor(
        d, ids_vendedor, producto_ids, db=db)
    return d

# ================================================================
# ⭐ CANDIDATAS: unión de todas las vías, sin duplicar
# ================================================================

def _coleccion_devoluciones(db):
    nombre = getattr(Devolucion, 'COLLECTION', None) or 'devoluciones'
    try:
        return db[nombre]
    except Exception:
        return db['devoluciones']

def _listar_candidatas(db, ids_vendedor, producto_ids):
    vistas, out = set(), []

    def agregar(devs):
        for d in (devs or []):
            if not isinstance(d, dict) or d.get('_id') is None:
                continue
            clave = str(d['_id'])
            if clave not in vistas:
                vistas.add(clave)
                out.append(d)

    # 1) Método del modelo, por CADA id del vendedor y sin filtro de estado
    for vid in ids_vendedor:
        try:
            agregar(Devolucion.listar_por_vendedor(db, vid, estado='todos', limite=200))
        except TypeError:
            try:
                agregar(Devolucion.listar_por_vendedor(db, vid))
            except Exception:
                pass
        except Exception as e:
            current_app.logger.debug(f'[Devoluciones] listar_por_vendedor({vid}): {e}')

    # 2) Consultas directas según cómo se guardaron realmente los items
    col = _coleccion_devoluciones(db)
    vids, pids = [], []
    for i in ids_vendedor:
        vids.extend(_variantes(i))
    for p in producto_ids:
        pids.extend(_variantes(p))
    consultas = []
    if vids:
        consultas += [{'items.vendedor_id': {'$in': vids}},
                      {'vendedor_id': {'$in': vids}}]
    if pids:
        consultas += [{'items.producto_id': {'$in': pids}},
                      {'items.id': {'$in': pids}}]
    for q in consultas:
        try:
            agregar(list(col.find(q).sort('created_at', -1).limit(200)))
        except Exception as e:
            current_app.logger.debug(f'[Devoluciones] query {q}: {e}')

    # 3) Último recurso: barrido reciente y filtrado en Python.
    #    Necesario si la devolución no guarda ni vendedor_id ni
    #    producto_id reconocible en el item (se resuelve por producto).
    if not out:
        try:
            agregar(list(col.find({}).sort('created_at', -1).limit(500)))
        except Exception as e:
            current_app.logger.warning(f'[Devoluciones] barrido falló: {e}')

    out.sort(key=lambda d: d.get('created_at') or datetime.min, reverse=True)
    return out

def _contexto_vendedor(vendedor):
    db = _db()
    ids = _ids_del_vendedor(vendedor)
    producto_ids = _producto_ids_del_vendedor(db, ids)
    return db, ids, producto_ids

# ================================================================
# LISTA
# ================================================================

def vendedor_lista_devoluciones():
    """GET /vendedor/devoluciones"""
    vendedor = _vendedor_actual()
    if not vendedor:
        flash('Inicia sesión como vendedor', 'warning')
        return redirect(url_for('web.login'))

    db, ids, producto_ids = _contexto_vendedor(vendedor)
    estado_filtro = request.args.get('estado', 'todos')

    candidatas = _listar_candidatas(db, ids, producto_ids)

    todas = []
    for d in candidatas:
        if _devolucion_pertenece_al_vendedor(d, ids, producto_ids, db=db):
            todas.append(_formatear_para_vendedor(d, vendedor, ids, producto_ids))

    current_app.logger.info(
        f'[Devoluciones vendedor] ids={ids} productos={len(producto_ids)} '
        f'candidatas={len(candidatas)} propias={len(todas)}')

    # ⭐ Contadores en Python (el método del modelo usaba el filtro roto)
    counts = {'todos': len(todas)}
    for est in Devolucion.ESTADOS:
        clave = est if isinstance(est, str) else str(est)
        counts[clave] = sum(1 for d in todas if d.get('estado') == clave)

    devoluciones = todas if estado_filtro in ('', 'todos') else \
        [d for d in todas if d.get('estado') == estado_filtro]

    return _render(
        TPL_LISTA,
        _prohibe=['devolucion.numero_devolucion', 'devolucion.mis_items'],
        vendedor=vendedor,
        devoluciones=devoluciones,
        counts=counts,
        estado_filtro=estado_filtro,
        estados=Devolucion.ESTADOS,
        motivos=Devolucion.MOTIVOS,
    )

# ================================================================
# DETALLE
# ================================================================

def vendedor_detalle_devolucion(dev_id):
    """GET /vendedor/devoluciones/<dev_id>"""
    vendedor = _vendedor_actual()
    if not vendedor:
        flash('Inicia sesión como vendedor', 'warning')
        return redirect(url_for('web.login'))

    db, ids, producto_ids = _contexto_vendedor(vendedor)
    dev_raw = Devolucion.obtener_por_id(db, dev_id)
    if not dev_raw:
        flash('Devolución no encontrada', 'danger')
        return redirect(url_for('web.vendedor_devoluciones'))
    if not _devolucion_pertenece_al_vendedor(dev_raw, ids, producto_ids, db=db):
        flash('Esta devolución no te pertenece', 'danger')
        return redirect(url_for('web.vendedor_devoluciones'))

    dev = _formatear_para_vendedor(dev_raw, vendedor, ids, producto_ids)

    pedido = None
    try:
        oid = _to_oid(dev.get('pedido_id'))
        if oid:
            pedido_raw = db.pedidos.find_one({'_id': oid})
            if pedido_raw:
                pedido = {'_id': str(pedido_raw['_id']),
                          'numero_pedido': pedido_raw.get('numero_pedido') or '',
                          'created_at': pedido_raw.get('created_at'),
                          'direccion': pedido_raw.get('direccion') or {}}
    except Exception:
        pass

    return _render(TPL_DETALLE, vendedor=vendedor, devolucion=dev,
                   pedido=pedido, motivos=Devolucion.MOTIVOS,
                   estados=Devolucion.ESTADOS)

# ================================================================
# MARCAR RECIBIDA
# ================================================================

def vendedor_marcar_recibida(dev_id):
    """POST /vendedor/devoluciones/<dev_id>/recibir"""
    vendedor = _vendedor_actual()
    if not vendedor:
        return jsonify({'success': False, 'message': 'Inicia sesión como vendedor'}), 401

    db, ids, producto_ids = _contexto_vendedor(vendedor)
    vendedor_id = str(vendedor['_id'])

    dev_raw = Devolucion.obtener_por_id(db, dev_id)
    if not dev_raw:
        return jsonify({'success': False, 'message': 'Devolución no encontrada'}), 404
    if not _devolucion_pertenece_al_vendedor(dev_raw, ids, producto_ids, db=db):
        return jsonify({'success': False, 'message': 'Esta devolución no te pertenece'}), 403

    estado_actual = dev_raw.get('estado')
    if estado_actual not in ('aprobada', 'en_transito'):
        return jsonify({'success': False,
                        'message': f'No puedes marcar recepción en estado "{estado_actual}"'}), 400

    recepciones = _normalizar_recepciones(dev_raw.get('recepciones_vendedor'))
    if any((recepciones.get(v) or {}).get('recibida') for v in ids):
        return jsonify({'success': False, 'message': 'Ya marcaste esta devolución como recibida'}), 400

    data = request.get_json(silent=True) or {}
    notas = (data.get('notas') or '').strip()
    ok = Devolucion.marcar_recepcion_vendedor(db, dev_id, vendedor_id, notas=notas)
    if ok:
        return jsonify({'success': True, 'message': 'Recepción registrada.'})
    return jsonify({'success': False, 'message': 'No se pudo registrar la recepción'}), 500

# ================================================================
# CAMBIAR ESTADO (solo devoluciones 100% del vendedor)
# ================================================================

def vendedor_cambiar_estado_devolucion(dev_id):
    """POST /vendedor/devoluciones/<dev_id>/estado  {estado, notas?}"""
    vendedor = _vendedor_actual()
    if not vendedor:
        return jsonify({'success': False, 'message': 'Inicia sesión como vendedor'}), 401

    db, ids, producto_ids = _contexto_vendedor(vendedor)
    vendedor_id = str(vendedor['_id'])

    dev_raw = Devolucion.obtener_por_id(db, dev_id)
    if not dev_raw:
        return jsonify({'success': False, 'message': 'Devolución no encontrada'}), 404
    if not _devolucion_pertenece_al_vendedor(dev_raw, ids, producto_ids, db=db):
        return jsonify({'success': False, 'message': 'Esta devolución no te pertenece'}), 403
    if not _todos_los_items_son_del_vendedor(dev_raw, ids, producto_ids, db=db):
        return jsonify({'success': False,
                        'message': 'Esta devolución incluye productos de otros y la gestiona el administrador'}), 403

    data = request.get_json(silent=True) or {}
    nuevo_estado = (data.get('estado') or '').strip()
    notas = (data.get('notas') or '').strip()
    estado_actual = str(dev_raw.get('estado') or 'solicitada')
    permitidos = TRANSICIONES_VENDEDOR.get(estado_actual, ())

    if nuevo_estado not in permitidos:
        return jsonify({'success': False,
                        'message': f'No puedes pasar de "{estado_actual}" a "{nuevo_estado}"'}), 400
    if nuevo_estado == 'rechazada' and not notas:
        return jsonify({'success': False, 'message': 'Indica el motivo del rechazo'}), 400
    if nuevo_estado == 'reembolsada':
        recepciones = _normalizar_recepciones(dev_raw.get('recepciones_vendedor'))
        ya = any((recepciones.get(v) or {}).get('recibida') for v in ids)
        if estado_actual != 'recibida' and not ya:
            return jsonify({'success': False,
                            'message': 'Primero marca el producto como recibido'}), 400

    monto = None
    if nuevo_estado == 'reembolsada':
        try:
            monto = float(dev_raw.get('monto_total') or dev_raw.get('total') or 0)
        except (TypeError, ValueError):
            monto = 0.0

    ok = _actualizar_estado_seguro(db, dev_id, nuevo_estado,
                                   motivo_admin=notas, admin_id=_uid(),
                                   monto_reembolsado=monto)
    if not ok:
        return jsonify({'success': False, 'message': 'No se pudo actualizar'}), 500
    return jsonify({'success': True, 'message': f'Devolución marcada como {nuevo_estado}'})
