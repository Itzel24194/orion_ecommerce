# ============================================================
# update_translations.ps1
# v3 (2026-11-27): busca pybabel solo (PATH, venvs del proyecto, o lo
# instala con py -m pip install Babel). Si la extraccion falla, el
# script SE DETIENE y no actualiza nada con un .pot viejo.
#
# Extrae los textos _() de las plantillas y del codigo, actualiza
# los archivos .po de cada idioma y compila los .mo.
#
# - Extrae con pybabel + babel.cfg -> app\translations\messages.pot
# - Por cada idioma (en, pt, fr, de, it, ja, zh):
#     si ya existe su messages.po -> pybabel update (conserva lo traducido)
#     si no existe -> pybabel init (lo crea)
# - Compila todos los .mo con pybabel compile.
#
# Uso: desde la RAIZ del proyecto (donde estan babel.cfg y app\):
#   .\update_translations.ps1
#
# Despues de correrlo, los textos nuevos quedan en cada .po con el
# msgstr vacio. Rellenalos con .\merge_batch_idiomas.ps1 (o a mano) y
# vuelve a correr este script para regenerar los .mo.
# ============================================================

$ErrorActionPreference = 'Stop'

# Trabajar siempre desde la carpeta de este script (la raiz del proyecto).
Set-Location $PSScriptRoot

if (-not (Test-Path 'babel.cfg')) {
    Write-Host "No se encontro babel.cfg en esta carpeta." -ForegroundColor Red
    Write-Host "Corre este script desde la raiz del proyecto (donde esta babel.cfg)." -ForegroundColor Yellow
    exit 1
}

function Find-PyBabel {
    $c = Get-Command pybabel -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    foreach ($cand in @("venv\Scripts\pybabel.exe", ".venv\Scripts\pybabel.exe", "env\Scripts\pybabel.exe")) {
        if (Test-Path $cand) { return (Resolve-Path $cand).Path }
    }
    return $null
}

$PyBabel = Find-PyBabel

if (-not $PyBabel -and (Get-Command py -ErrorAction SilentlyContinue)) {
    Write-Host "pybabel no esta instalado. Instalando Babel..." -ForegroundColor Yellow
    py -m pip install Babel
    $PyBabel = Find-PyBabel
    if (-not $PyBabel) {
        $scriptsDir = py -c "import sys, os; print(os.path.join(os.path.dirname(sys.executable), 'Scripts'))"
        $cand = Join-Path $scriptsDir 'pybabel.exe'
        if (Test-Path $cand) { $PyBabel = $cand }
    }
}

if (-not $PyBabel) {
    Write-Host "No encontre pybabel en este PowerShell." -ForegroundColor Red
    Write-Host "Activa el entorno donde corres Flask (por ejemplo .\venv\Scripts\Activate.ps1) y vuelve a correr este script." -ForegroundColor Yellow
    exit 1
}

Write-Host "Usando pybabel: $PyBabel" -ForegroundColor Gray

$LANGUAGES = @("en", "pt", "fr", "de", "it", "ja", "zh")

Write-Host ""
Write-Host "=== Extrayendo textos _() ===" -ForegroundColor Cyan
& $PyBabel extract -F babel.cfg -k _ -o app\translations\messages.pot app
if ($LASTEXITCODE -ne 0) {
    Write-Host "La extraccion FALLO (mira el error de arriba). No se actualizo nada." -ForegroundColor Red
    Write-Host "Causa comun: babel.cfg tiene jinja2.ext.autoescape, que ya no existe en Jinja2 3.1." -ForegroundColor Yellow
    Write-Host "Quitalo de la linea extensions= de babel.cfg y vuelve a correr este script." -ForegroundColor Yellow
    exit 1
}
Write-Host "  Listo: app\translations\messages.pot" -ForegroundColor Gray

foreach ($lang in $LANGUAGES) {
    $po = "app\translations\$lang\LC_MESSAGES\messages.po"
    Write-Host ""
    Write-Host "=== Idioma: $lang ===" -ForegroundColor Cyan
    if (Test-Path $po) {
        Write-Host "  Actualizando $po (se conservan las traducciones que ya tiene)..." -ForegroundColor Gray
        & $PyBabel update -i app\translations\messages.pot -d app\translations -l $lang
    } else {
        Write-Host "  No existe $po. Creandolo..." -ForegroundColor Yellow
        & $PyBabel init -i app\translations\messages.pot -d app\translations -l $lang
    }
}

Write-Host ""
Write-Host "=== Compilando .mo ===" -ForegroundColor Cyan
& $PyBabel compile -d app\translations
if ($LASTEXITCODE -ne 0) {
    Write-Host "La compilacion de .mo FALLO (mira el error de arriba)." -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "Listo." -ForegroundColor Green
Write-Host "Abre los archivos .po de cada idioma y traduce los msgstr." -ForegroundColor White
Write-Host "O corre .\merge_batch_idiomas.ps1 para rellenar los vacios con las traducciones de la tanda, y luego este script otra vez." -ForegroundColor Gray
