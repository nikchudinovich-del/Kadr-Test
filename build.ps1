param([string]$MakeNsis)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$build = Join-Path $root 'build-temp'
$dist = Join-Path $root 'build-output'
$icon = Join-Path $root 'source/kadr.ico'
$entry = Join-Path $root 'source/kadr.py'
$python = Join-Path $root '.venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $python)) {
    py -3.12 -m venv (Join-Path $root '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.12 x64 is required.' }
}
& $python -m pip install --no-index --find-links (Join-Path $root 'wheelhouse') -r (Join-Path $root 'requirements-build.txt')
if ($LASTEXITCODE -ne 0) { throw 'Could not install build dependencies.' }
& $python -m PyInstaller --noconfirm --onefile --windowed --name Kadr --icon $icon --add-data "${icon}:." --specpath $build --workpath $build --distpath $dist $entry
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed.' }
Copy-Item (Join-Path $root 'engine') -Destination $dist -Recurse -Force
Copy-Item (Join-Path $root 'Инструкция.txt') -Destination $dist -Force
if ($MakeNsis) {
    & $MakeNsis (Join-Path $root 'KadrSetup.nsi')
    if ($LASTEXITCODE -ne 0) { throw 'NSIS failed.' }
}
