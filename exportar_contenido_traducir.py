# exportar_contenido_traducir.py
# Exporta los textos visibles de la tienda (productos, categorias, cupones y
# promociones) para traducirlos a los 7 idiomas. Se corre UNA vez desde la
# raiz del proyecto. NO modifica nada en la base de datos, solo lee y escribe
# archivos contenido_*.json en la misma carpeta.
from pathlib import Path
import json
import os
import sys

from dotenv import load_dotenv
from pymongo import MongoClient

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=BASE_DIR / ".env")

MONGO_URI = os.environ.get("MONGO_URI") or os.environ.get("MONGO_URL")
MONGO_DBNAME = (
    os.environ.get("MONGO_DBNAME")
    or os.environ.get("MONGO_DB_NAME")
    or os.environ.get("DB_NAME")
    or "orioon"
)

if not MONGO_URI:
    print("ERROR: no se encontro MONGO_URI ni MONGO_URL en el archivo .env")
    print("Revisa que el archivo .env este en la raiz del proyecto.")
    sys.exit(1)

# Campos de texto a exportar por coleccion (solo lo que se ve en pantalla)
CAMPOS = {
    "productos": ["nombre", "descripcion"],
    "categorias": ["nombre", "descripcion"],
    "cupones": ["codigo", "nombre", "descripcion"],
    "promociones": ["nombre", "descripcion"],
}
# Nombres alternativos por si alguna coleccion se llama distinto en tu BD
ALTERNATIVOS = {
    "categorias": ["categoria"],
    "cupones": ["cupon"],
    "promociones": ["promocion"],
}


def limpiar(valor):
    if valor is None:
        return ""
    return str(valor)


def main():
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    client.admin.command("ping")
    db = client[MONGO_DBNAME]
    print("Conectado. Base de datos:", MONGO_DBNAME)
    existentes = set(db.list_collection_names())
    print("Colecciones en la BD:", sorted(existentes))

    for coleccion, campos in CAMPOS.items():
        nombre_real = coleccion
        if coleccion not in existentes:
            for alt in ALTERNATIVOS.get(coleccion, []):
                if alt in existentes:
                    nombre_real = alt
                    break
            else:
                print("AVISO: no existe la coleccion '" + coleccion + "'. Se salta.")
                continue
        docs = list(db[nombre_real].find({}))
        salida = []
        for d in docs:
            item = {"_id": str(d.get("_id"))}
            for c in campos:
                if c in d and d[c] not in (None, ""):
                    item[c] = limpiar(d[c])
            salida.append(item)
        archivo = BASE_DIR / ("contenido_" + coleccion + ".json")
        with open(archivo, "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, indent=2)
        print(
            coleccion
            + " (coleccion real: "
            + nombre_real
            + "): "
            + str(len(salida))
            + " documentos -> "
            + archivo.name
        )

    print("Listo. Pasame los archivos contenido_*.json que se crearon en la raiz del proyecto.")


if __name__ == "__main__":
    main()
