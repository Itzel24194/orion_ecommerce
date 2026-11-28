# ================================================================
# merge_batch_idiomas.ps1
# v2 (2026-11-27): rutas absolutas con $PSScriptRoot (la v1 resolvia las
# rutas relativas .NET contra C:\WINDOWS\system32 y fallaba) y 'es' se
# salta sin aviso porque el espanol es el idioma original.
# Rellena los msgstr VACIOS de TODOS los idiomas de la tanda i18n
# (es, en, pt, fr, de, it, ja, zh) con las traducciones de
# messages_batch_<lang>.po.
#
# - Solo toca los msgstr que estan VACIOS (msgstr ""). Los que ya
#   tienen traduccion NO se tocan.
# - Hace un backup de cada messages.po -> messages.po.bak.
# - Si un idioma no tiene su messages.po (nunca se inicializo),
#   lo avisa y lo salta: corre .\update_translations.ps1 primero.
# - Para es (espanol, idioma original): messages_batch_es.po trae
#   msgstr = msgid, asi que rellenar un vacio con esa entrada es
#   copiar el propio msgid (el texto en espanol). No se traduce nada.
# - NO compila el .mo: despues corre .\update_translations.ps1
#   (o: pybabel compile -d app\translations) para regenerar los .mo
#   y reinicia Flask.
#
# Uso (desde la RAIZ del proyecto, donde esta babel.cfg):
#   1. Copia messages_batch_<lang>.po (los 8) a la raiz del proyecto.
#   2. .\update_translations.ps1        (crea/actualiza los .po de cada idioma)
#   3. .\merge_batch_idiomas.ps1        (rellena las traducciones vacias)
#   4. .\update_translations.ps1        (o pybabel compile -d app\translations)
#   5. Reinicia Flask y recarga con Ctrl + Shift + R.
# ================================================================

$ErrorActionPreference = 'Stop'

# Anclar todas las rutas a la carpeta donde esta ESTE script (la raiz del
# proyecto). Sin esto, las llamadas .NET ([System.IO.File]) resuelven las
# rutas relativas contra C:\WINDOWS\system32 en vez de la carpeta actual.
Set-Location $PSScriptRoot
$ScriptRoot = $PSScriptRoot

$LANGUAGES = @("es", "en", "pt", "fr", "de", "it", "ja", "zh")

# ---------- helpers .po ----------
function Join-QuotedParts {
    param([string[]]$Lines)
    $sb = New-Object System.Text.StringBuilder
    foreach ($l in $Lines) {
        $t = $l.Trim()
        # Acepta tanto la linea con prefijo (msgid "..." / msgstr "...")
        # como las lineas de continuacion ("...").
        if ($t -match '^(?:msgid|msgstr)\s+"(.*)"\s*$') { [void]$sb.Append($Matches[1]) }
        elseif ($t -match '^"(.*)"\s*$') { [void]$sb.Append($Matches[1]) }
    }
    return $sb.ToString()
}

function Unescape-Po {
    param([string]$S)
    # Des-escapa para usarlo como clave logica (igual en ambos archivos).
    $ph = [char]0x0001
    $S = $S.Replace('\\', $ph)
    $S = $S.Replace('\"', '"')
    $S = $S.Replace('\n', "`n")
    $S = $S.Replace('\t', "`t")
    $S = $S.Replace('\r', "`r")
    return $S.Replace($ph, '\')
}

# Lee un .po y devuelve un hashtable: msgid-logico -> msgstr-escapado (ya unido).
function Read-PoLookup {
    param([string]$Path)
    $map = @{}
    $lines = [System.IO.File]::ReadAllLines($Path)
    $i = 0
    $curId = $null; $inWhat = $null
    $idParts = @(); $strParts = @()
    while ($i -lt $lines.Count) {
        $l = $lines[$i]; $t = $l.Trim()
        if ($t -match '^msgid\s+"(.*)"\s*$') {
            # Cerrar entrada anterior
            if ($null -ne $curId) {
                $key = Unescape-Po (Join-QuotedParts $idParts)
                if ($key -ne '') { $map[$key] = (Join-QuotedParts $strParts) }
            }
            $inWhat = 'id'; $idParts = @($l); $strParts = @(); $curId = $t
        } elseif ($t -match '^msgstr\s+"(.*)"\s*$') {
            $inWhat = 'str'; $strParts = @($l)
        } elseif ($t -match '^".*"\s*$') {
            if ($inWhat -eq 'id') { $idParts += $l }
            elseif ($inWhat -eq 'str') { $strParts += $l }
        } elseif ($t -eq '' -or $t.StartsWith('#')) {
            if ($t -eq '' -and $null -ne $curId) {
                $key = Unescape-Po (Join-QuotedParts $idParts)
                if ($key -ne '') { $map[$key] = (Join-QuotedParts $strParts) }
                $curId = $null; $inWhat = $null; $idParts = @(); $strParts = @()
            }
        }
        $i++
    }
    if ($null -ne $curId) {
        $key = Unescape-Po (Join-QuotedParts $idParts)
        if ($key -ne '') { $map[$key] = (Join-QuotedParts $strParts) }
    }
    return $map
}

# ---------- procesar cada idioma ----------
$totalRellenados = 0; $totalYaTenian = 0; $totalSinTrad = 0

foreach ($lang in $LANGUAGES) {
    $MiPo    = Join-Path $ScriptRoot "messages_batch_$lang.po"
    $Destino = Join-Path $ScriptRoot "app\translations\$lang\LC_MESSAGES\messages.po"

    Write-Host ""
    Write-Host "=== Idioma: $lang ===" -ForegroundColor Cyan

    if (-not (Test-Path $MiPo)) {
        Write-Host "  No esta '$MiPo' en la raiz. Se salta este idioma." -ForegroundColor Yellow
        continue
    }
    if ($lang -eq 'es' -and -not (Test-Path $Destino)) {
        Write-Host "  El espanol es el idioma original: no necesita messages.po, se salta." -ForegroundColor Gray
        continue
    }
    if (-not (Test-Path $Destino)) {
        Write-Host "  No existe '$Destino'." -ForegroundColor Yellow
        Write-Host "  Corre .\update_translations.ps1 para inicializar el idioma '$lang' y vuelve a correr este script." -ForegroundColor Yellow
        continue
    }

    $lookup = Read-PoLookup $MiPo
    Write-Host "  Traducciones de la tanda cargadas: $($lookup.Count)" -ForegroundColor Gray

    $bak = "$Destino.bak"
    Copy-Item $Destino $bak -Force
    Write-Host "  Backup creado: $bak" -ForegroundColor Gray

    $lines = [System.IO.File]::ReadAllLines($Destino)
    $out = New-Object System.Collections.Generic.List[string]
    $rellenados = 0; $yaTenian = 0; $sinTraduccion = 0; $total = 0
    $i = 0
    while ($i -lt $lines.Count) {
        $l = $lines[$i]; $t = $l.Trim()
        if ($t -match '^msgid\s+') {
            $idLines = @($l); $j = $i + 1
            while ($j -lt $lines.Count -and $lines[$j].Trim() -match '^".*"\s*$') { $idLines += $lines[$j]; $j++ }
            if ($j -lt $lines.Count -and $lines[$j].Trim() -match '^msgstr\s+') {
                $strLines = @($lines[$j]); $k = $j + 1
                while ($k -lt $lines.Count -and $lines[$k].Trim() -match '^".*"\s*$') { $strLines += $lines[$k]; $k++ }
            } else {
                $strLines = @(); $k = $j
            }
            $key = Unescape-Po (Join-QuotedParts $idLines)
            $curStr = Unescape-Po (Join-QuotedParts $strLines)
            if ($key -ne '') {
                $total++
                if ($curStr -eq '') {
                    if ($lookup.ContainsKey($key)) {
                        $out.AddRange([string[]]$idLines)
                        $out.Add('msgstr "' + $lookup[$key] + '"')
                        $rellenados++
                    } else {
                        $out.AddRange([string[]]$idLines); $out.AddRange([string[]]$strLines)
                        $sinTraduccion++
                    }
                } else {
                    $out.AddRange([string[]]$idLines); $out.AddRange([string[]]$strLines)
                    $yaTenian++
                }
            } else {
                # Entrada de cabecera (msgid ""): se deja tal cual.
                $out.AddRange([string[]]$idLines); $out.AddRange([string[]]$strLines)
            }
            $i = $k
        } else {
            $out.Add($l)
            $i++
        }
    }

    [System.IO.File]::WriteAllLines($Destino, $out, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "  Entradas: $total | Ya tenian: $yaTenian | Rellenadas: $rellenados | Sin traduccion: $sinTraduccion" -ForegroundColor White
    $totalRellenados += $rellenados; $totalYaTenian += $yaTenian; $totalSinTrad += $sinTraduccion
}

Write-Host ""
Write-Host "════════════════════════════════════════════════════════" -ForegroundColor Cyan
Write-Host "  TOTAL: rellenadas $totalRellenados | ya tenian $totalYaTenian | sin traduccion $totalSinTrad" -ForegroundColor Green
Write-Host "════════════════════════════════════════════════════════" -ForegroundColor Cyan
Write-Host ""
Write-Host "Siguiente paso: compila los .mo y reinicia Flask:" -ForegroundColor White
Write-Host "  .\update_translations.ps1" -ForegroundColor Cyan
Write-Host "  (o: pybabel compile -d app\translations)" -ForegroundColor Gray
