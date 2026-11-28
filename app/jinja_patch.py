# app/jinja_patch.py
"""
Parche global de Jinja para Flask.

Problema: Jinja, al evaluar ``obj.atributo``, intenta primero ``getattr(obj, 'atributo')``
y solo después ``obj['atributo']``. Cuando ``obj`` es un ``dict`` de Mongo con una
clave llamada ``items`` (o ``get``, ``keys``, ``values``, ...), Jinja devuelve el
MÉTODO ``dict.items`` en lugar del valor, y al hacer ``|length`` revienta con:

    TypeError: el objeto de tipo 'builtin_function_or_method' no tiene len().

Solución: sobreescribir ``Environment.getattr`` para que, si el objeto es un
Mapping, se consulte primero la clave y después el atributo/método.
"""
from collections.abc import Mapping


def patch_jinja_dict_first(app):
    env = app.jinja_env
    _orig_getattr = env.getattr

    def _getattr_dict_first(obj, attribute):
        # 1) Para diccionarios: prioriza la CLAVE sobre el método/atributo.
        if isinstance(obj, Mapping):
            try:
                return obj[attribute]
            except (KeyError, TypeError):
                pass
            # 2) Si no existe la clave, deja pasar el método normal
            #    (ej: {{ mi_dict.keys() }} sigue funcionando).
            try:
                return getattr(obj, attribute)
            except AttributeError:
                pass
            return env.undefined(obj=obj, name=attribute)

        # 3) Cualquier otro objeto: comportamiento original de Jinja.
        return _orig_getattr(obj, attribute)

    env.getattr = _getattr_dict_first