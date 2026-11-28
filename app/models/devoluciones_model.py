# ================================================================
# app/models/devoluciones_model.py
# ================================================================
from datetime import datetime
from bson import ObjectId
import time


class Devolucion:
    COLLECTION = 'devoluciones'

    ESTADOS = [
        'solicitada',
        'aprobada',
        'rechazada',
        'en_transito',
        'recibida',
        'reembolsada',
        'cancelada',
    ]

    ESTADOS_ACTIVOS = {'solicitada', 'aprobada', 'en_transito', 'recibida'}
    ESTADOS_FINALES  = {'rechazada', 'reembolsada', 'cancelada'}

    # Transiciones válidas (desde → hacia)
    TRANSICIONES = {
        'solicitada':  {'aprobada', 'rechazada', 'cancelada'},
        'aprobada':    {'en_transito', 'cancelada', 'rechazada'},
        'en_transito': {'recibida', 'cancelada'},
        'recibida':    {'reembolsada', 'rechazada'},
        'reembolsada': set(),
        'rechazada':   set(),
        'cancelada':   set(),
    }

    MOTIVOS = {
        'producto_danado':       'Producto dañado o defectuoso',
        'producto_incorrecto':   'Recibí un producto diferente',
        'talla_no_corresponde':  'La talla no corresponde',
        'no_era_lo_esperado':    'No era lo que esperaba',
        'calidad_insuficiente':  'La calidad es insuficiente',
        'llego_tarde':           'Llegó demasiado tarde',
        'otro':                  'Otro motivo',
    }

    # ================================================================
    # GENERADOR DE NÚMERO
    # ================================================================
    @staticmethod
    def _generar_numero(db):
        """Genera un número único DEV-YYYY-NNNNN."""
        year = datetime.utcnow().year
        prefix = f'DEV-{year}-'

        # Contador atómico
        contador_id = f'contador_devoluciones_{year}'
        try:
            resultado = db.contadores.find_one_and_update(
                {'_id': contador_id},
                {'$inc': {'secuencia': 1}},
                upsert=True,
                return_document=True,  # pymongo >= 3
            )
            if resultado and 'secuencia' in resultado:
                numero = f"{prefix}{str(resultado['secuencia']).zfill(5)}"
                if not db[Devolucion.COLLECTION].find_one({'numero_devolucion': numero}):
                    return numero
        except Exception:
            pass

        # Fallback timestamp
        return f"{prefix}{int(time.time() * 1000) % 100000:05d}"

    # ================================================================
    # CREAR
    # ================================================================
    @staticmethod
    def crear(db, data):
        data = dict(data)
        ahora = datetime.utcnow()

        data['created_at'] = data.get('created_at') or ahora
        data['updated_at'] = ahora
        data.setdefault('estado', 'solicitada')
        data.setdefault('items', [])
        data.setdefault('activo', True)

        # Aliases de compatibilidad
        if 'total' in data and 'monto_total' not in data:
            data['monto_total'] = float(data['total'] or 0)
        if 'monto_total' in data and 'total' not in data:
            data['total'] = float(data['monto_total'] or 0)

        # Label del motivo
        if not data.get('motivo_label'):
            data['motivo_label'] = Devolucion.MOTIVOS.get(
                data.get('motivo', 'otro'), 'Otro motivo'
            )

        # Número de devolución
        if not data.get('numero_devolucion'):
            data['numero_devolucion'] = Devolucion._generar_numero(db)

        # Historial
        data.setdefault('historial_estados', [{
            'estado': data['estado'],
            'fecha': ahora,
            'por': 'cliente',
            'nota': '',
        }])

        # Defaults varios
        data.setdefault('notas_admin', '')
        data.setdefault('comentarios', '')
        data.setdefault('metodo_reembolso', 'original')
        data.setdefault('fecha_resolucion', None)

        result = db[Devolucion.COLLECTION].insert_one(data)
        return result.inserted_id

    # ================================================================
    # LECTURA
    # ================================================================
    @staticmethod
    def obtener_por_id(db, dev_id):
        try:
            return db[Devolucion.COLLECTION].find_one({'_id': ObjectId(str(dev_id))})
        except Exception:
            return None

    @staticmethod
    def obtener_activa_por_pedido(db, pedido_id, usuario_id=None):
        query = {
            'pedido_id': str(pedido_id),
            'estado': {'$in': list(Devolucion.ESTADOS_ACTIVOS)},
        }
        if usuario_id:
            query['usuario_id'] = str(usuario_id)
        return db[Devolucion.COLLECTION].find_one(query)

    @staticmethod
    def obtener_por_pedido(db, pedido_id):
        """Todas las devoluciones de un pedido (activas o no)."""
        try:
            return list(
                db[Devolucion.COLLECTION]
                .find({'pedido_id': str(pedido_id)})
                .sort('created_at', -1)
            )
        except Exception:
            return []

    @staticmethod
    def listar_por_usuario(db, usuario_id, limite=50):
        try:
            return list(
                db[Devolucion.COLLECTION]
                .find({'usuario_id': str(usuario_id)})
                .sort('created_at', -1)
                .limit(limite)
            )
        except Exception:
            return []

    @staticmethod
    def listar_todas(db, estado=None, limite=200):
        query = {}
        if estado and estado != 'todos':
            query['estado'] = estado
        try:
            return list(
                db[Devolucion.COLLECTION]
                .find(query)
                .sort('created_at', -1)
                .limit(limite)
            )
        except Exception:
            return []

    @staticmethod
    def contar_por_estado(db):
        try:
            base = {}
            base['todos'] = db[Devolucion.COLLECTION].count_documents({})
            for e in Devolucion.ESTADOS:
                base[e] = db[Devolucion.COLLECTION].count_documents({'estado': e})
            return base
        except Exception:
            return {}

    # ================================================================
    # ACTUALIZAR ESTADO
    # ================================================================
    @staticmethod
    def actualizar_estado(db, dev_id, nuevo_estado, motivo_admin=None,
                          admin_id=None, monto_reembolsado=None):
        if nuevo_estado not in Devolucion.ESTADOS:
            return False

        try:
            dev = db[Devolucion.COLLECTION].find_one({'_id': ObjectId(str(dev_id))})
            if not dev:
                return False

            estado_actual = dev.get('estado', 'solicitada')

            # Validar transición (si ya está en final, no permitir)
            if estado_actual in Devolucion.ESTADOS_FINALES:
                return False

            permitidas = Devolucion.TRANSICIONES.get(estado_actual, set())
            if nuevo_estado not in permitidas and nuevo_estado != estado_actual:
                # Permitir forzar desde admin vía motivo_admin (compatibilidad)
                # pero solo si viene con motivo explícito
                if not motivo_admin:
                    return False

            ahora = datetime.utcnow()
            update = {
                'estado': nuevo_estado,
                'updated_at': ahora,
                'activo': nuevo_estado in Devolucion.ESTADOS_ACTIVOS,
            }
            if motivo_admin:
                update['motivo_admin'] = motivo_admin
                update['notas_admin'] = motivo_admin
            if admin_id:
                update['admin_id'] = str(admin_id)
            if nuevo_estado in ('aprobada', 'rechazada', 'reembolsada'):
                update['fecha_resolucion'] = ahora
            if monto_reembolsado is not None:
                update['monto_reembolsado'] = float(monto_reembolsado)

            # Append al historial
            entrada_hist = {
                'estado': nuevo_estado,
                'fecha': ahora,
                'por': 'admin' if admin_id else 'sistema',
                'nota': motivo_admin or '',
            }

            result = db[Devolucion.COLLECTION].update_one(
                {'_id': ObjectId(str(dev_id))},
                {
                    '$set': update,
                    '$push': {'historial_estados': entrada_hist},
                }
            )
            return result.modified_count > 0
        except Exception:
            return False

    # ================================================================
    # FORMATEAR (para templates)
    # ================================================================
    @staticmethod
    def formatear(d):
        if not d:
            return {}
        d = dict(d)

        # IDs
        d['_id'] = str(d.get('_id') or '')
        d['pedido_id'] = str(d.get('pedido_id') or '')
        if d.get('usuario_id'):
            d['usuario_id'] = str(d['usuario_id'])
        if d.get('admin_id'):
            d['admin_id'] = str(d['admin_id'])

        # Defaults
        d.setdefault('estado', 'solicitada')
        d.setdefault('motivo', 'otro')
        d.setdefault('comentarios', '')
        d.setdefault('notas_admin', '')
        d.setdefault('historial_estados', [])
        d.setdefault('metodo_reembolso', 'original')

        # Items: si no viene, lista vacía
        items = d.get('items')
        if not isinstance(items, list):
            items = []
        d['items'] = items
        d['items_list'] = items          # ⭐ alias anti-colisión con dict.items

        # Label del motivo
        if not d.get('motivo_label'):
            d['motivo_label'] = Devolucion.MOTIVOS.get(
                d.get('motivo', 'otro'), 'Otro motivo'
            )

        # Aliases de número de pedido
        d['numero_pedido'] = d.get('numero_pedido') or d.get('pedido_numero') or ''

        # Monto total (aliases)
        try:
            monto = d.get('monto_total')
            if monto is None:
                monto = d.get('total') or 0
            monto = float(monto or 0)
        except (TypeError, ValueError):
            monto = 0.0
        d['monto_total'] = monto
        d.setdefault('total', monto)

        # Número de devolución
        if not d.get('numero_devolucion'):
            d['numero_devolucion'] = ''  # el template ya hace fallback a _id

        return d


        # ================================================================
    # ⭐ NUEVOS: VENDEDOR
    # ================================================================

    @staticmethod
    def _extraer_vendedores_ids(items):
        """Extrae los vendedores_ids únicos de los items."""
        if not isinstance(items, list):
            return []
        ids = set()
        for it in items:
            vid = it.get('vendedor_id')
            if vid:
                ids.add(str(vid))
        return list(ids)

    @staticmethod
    def listar_por_vendedor(db, vendedor_id, estado=None, limite=200):
        """
        Devuelve devoluciones que contienen al menos un item del vendedor.
        Filtra por 'estado' si se indica uno distinto de 'todos'.
        """
        query = {'vendedores_ids': str(vendedor_id)}
        if estado and estado != 'todos':
            query['estado'] = estado
        try:
            return list(
                db[Devolucion.COLLECTION]
                .find(query)
                .sort('created_at', -1)
                .limit(limite)
            )
        except Exception:
            return []

    @staticmethod
    def contar_por_estado_vendedor(db, vendedor_id):
        """Cuenta devoluciones del vendedor agrupadas por estado."""
        try:
            base_q = {'vendedores_ids': str(vendedor_id)}
            base = {'todos': db[Devolucion.COLLECTION].count_documents(base_q)}
            for e in Devolucion.ESTADOS:
                q = dict(base_q)
                q['estado'] = e
                base[e] = db[Devolucion.COLLECTION].count_documents(q)
            return base
        except Exception:
            return {}

    @staticmethod
    def marcar_recepcion_vendedor(db, dev_id, vendedor_id, notas=''):
        """
        Marca que el vendedor recibió físicamente el producto devuelto.
        Guarda en `recepciones_vendedor.<vendedor_id>` para que cada seller
        tenga su propio estado independiente.
        """
        try:
            ahora = datetime.utcnow()
            result = db[Devolucion.COLLECTION].update_one(
                {'_id': ObjectId(str(dev_id))},
                {
                    '$set': {
                        f'recepciones_vendedor.{str(vendedor_id)}': {
                            'recibida': True,
                            'fecha': ahora,
                            'notas': notas or '',
                        },
                        'updated_at': ahora,
                    },
                    '$push': {
                        'historial_estados': {
                            'estado': 'recepcion_vendedor',
                            'fecha': ahora,
                            'por': f'vendedor:{vendedor_id}',
                            'nota': notas or 'Producto recibido por el vendedor',
                        }
                    }
                }
            )
            return result.modified_count > 0
        except Exception as e:
            print(f'⚠️ [Devolucion] marcar_recepcion_vendedor: {e}')
            return False