# parche_vista_previa.py
# Hace que la vista previa de idioma (/mi-cuenta/idioma/vista-previa) muestre el
# NOMBRE DEL PRODUCTO TRADUCIDO segun el idioma activo, usando el campo
# nombre_i18n que ya se guardo en la base de datos. Si un producto no tiene
# traduccion en ese idioma, se muestra el nombre en espanol.
# Solo toca la funcion vista_previa_idioma de app/controllers/user_controller.py
# (que es la que realmente sirve esa ruta). NO toca cuenta_controller.py.
# Se corre UNA vez desde la raiz del proyecto.
from pathlib import Path
import py_compile
import shutil
import sys

BASE_DIR = Path(__file__).resolve().parent
ARCHIVO = BASE_DIR / "app" / "controllers" / "user_controller.py"
RESPALDO = BASE_DIR / "app" / "controllers" / "user_controller_backup_2026-11-27.py"

if not ARCHIVO.exists():
    print("ERROR: no existe " + str(ARCHIVO))
    sys.exit(1)

if not RESPALDO.exists():
    shutil.copy2(ARCHIVO, RESPALDO)
    print("Respaldo creado: " + RESPALDO.name)
else:
    print("Respaldo ya existe, no se sobrescribe: " + RESPALDO.name)

# Se lee conservando los saltos de linea originales y se trabaja con \n;
# al escribir se devuelve el mismo tipo de salto de linea del archivo.
with open(ARCHIVO, "r", encoding="utf-8", newline="") as f:
    original = f.read()
eol = "\r\n" if "\r\n" in original else "\n"
texto = original.replace("\r\n", "\n")

# --- Cambio 1: detectar el idioma activo antes de armar la vista ---
ancla1 = "    simbolo = SIMBOLOS_MONEDA.get(moneda, '$')\n    rates = _obtener_tipos_cambio_reales()"
nuevo1 = (
    "    simbolo = SIMBOLOS_MONEDA.get(moneda, '$')\n"
    "    # Idioma activo para el nombre traducido (campo nombre_i18n en Mongo).\n"
    "    # Prioridad: ?idioma= de la URL, luego el idioma guardado del usuario,\n"
    "    # luego la sesion, y si no hay nada, espanol.\n"
    "    idioma_req = (request.args.get('idioma')\n"
    "                  or (usuario.get('preferencias_idioma') or {}).get('idioma')\n"
    "                  or session.get('idioma') or 'es-MX')\n"
    "    lang = str(idioma_req).split('-')[0].lower()\n"
    "    rates = _obtener_tipos_cambio_reales()"
)
if texto.count(ancla1) != 1:
    print("ERROR: ancla 1 encontrada " + str(texto.count(ancla1)) + " veces (se esperaba 1). No se cambio nada.")
    sys.exit(1)
texto = texto.replace(ancla1, nuevo1)

# --- Cambio 2: nombre traducido con fallback a espanol ---
ancla2 = "            'nombre': p.get('nombre', 'Producto'),"
nuevo2 = "            'nombre': (p.get('nombre_i18n') or {}).get(lang, p.get('nombre', 'Producto')),"
if texto.count(ancla2) != 1:
    print("ERROR: ancla 2 encontrada " + str(texto.count(ancla2)) + " veces (se esperaba 1). No se cambio nada.")
    sys.exit(1)
texto = texto.replace(ancla2, nuevo2)

with open(ARCHIVO, "w", encoding="utf-8", newline="") as f:
    f.write(texto.replace("\n", eol))

py_compile.compile(str(ARCHIVO), doraise=True)
print("OK: vista_previa_idioma ahora devuelve el nombre traducido.")
print("Lineas cambiadas:")
print("  lang = str(idioma_req).split('-')[0].lower()")
print("  'nombre': (p.get('nombre_i18n') or {}).get(lang, p.get('nombre', 'Producto')),")
print("Reinicia Flask y abre el perfil en portugues: la vista previa debe mostrar")
print("los nombres traducidos (por ejemplo, el sueter como 'Suéter de lã' en portugues).")
