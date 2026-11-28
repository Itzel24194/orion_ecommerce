# importar_traducciones.py
# Guarda las traducciones (nombre_i18n / descripcion_i18n) en cada documento
# de productos, categorias, cupones y promociones. Lee traducciones_contenido.json
# de esta misma carpeta. Se corre UNA vez desde la raiz del proyecto.
# NO borra ni cambia ningun otro campo: solo agrega los dos campos i18n.
from pathlib import Path
import json
import os
import sys

from dotenv import load_dotenv
from pymongo import MongoClient
from bson import ObjectId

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
    sys.exit(1)

ARCHIVO = BASE_DIR / "traducciones_contenido.json"
if not ARCHIVO.exists():
    print("ERROR: no existe traducciones_contenido.json en esta carpeta.")
    print("Copialo junto a este script y vuelve a correrlo.")
    sys.exit(1)

with open(ARCHIVO, encoding="utf-8") as f:
    DATA = json.load(f)


def main():
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    client.admin.command("ping")
    db = client[MONGO_DBNAME]
    print("Conectado. Base de datos:", MONGO_DBNAME)
    for coleccion, items in DATA.items():
        actualizados = 0
        no_encontrados = 0
        for it in items:
            cambio = {}
            if "nombre_i18n" in it:
                cambio["nombre_i18n"] = it["nombre_i18n"]
            if "descripcion_i18n" in it:
                cambio["descripcion_i18n"] = it["descripcion_i18n"]
            r = db[coleccion].update_one(
                {"_id": ObjectId(it["_id"])}, {"$set": cambio}
            )
            if r.matched_count:
                actualizados += 1
            else:
                no_encontrados += 1
                print("AVISO: no existe _id " + it["_id"] + " en " + coleccion)
        print(
            coleccion
            + ": "
            + str(actualizados)
            + " actualizados, "
            + str(no_encontrados)
            + " no encontrados"
        )
    # Verificacion: lee un producto y muestra su nombre traducido
    ej = db["productos"].find_one({"nombre_i18n": {"$exists": True}})
    if ej:
        print("Ejemplo: " + str(ej.get("nombre")) + " -> EN: " + str(ej.get("nombre_i18n", {}).get("en")))
    print("Listo.")


if __name__ == "__main__":
    main()
