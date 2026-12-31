param([switch]$RebuildRuntime)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cache = Join-Path $root 'build\portable'
New-Item -ItemType Directory -Path $cache -Force | Out-Null

function Get-PortableInput([string]$Name, [string]$Uri, [string]$Digest) {
    $file = Join-Path $cache $Name
    if (-not (Test-Path -LiteralPath $file)) {
        Invoke-WebRequest -UseBasicParsing -Uri $Uri -OutFile "$file.part" -TimeoutSec 600
        if ((Get-FileHash -LiteralPath "$file.part").Hash -ne $Digest) { throw "SHA256 mismatch: $Name" }
        Move-Item -LiteralPath "$file.part" -Destination $file
    }
    if ((Get-FileHash -LiteralPath $file).Hash -ne $Digest) { throw "SHA256 mismatch: $Name" }
}

$embed = 'python-3.10.11-embed-amd64.zip'
Get-PortableInput $embed "https://www.python.org/ftp/python/3.10.11/$embed" '608619f8619075629c9c69f361352a0da6ed7e62f83a0e19c63e0ea32eb7629d'
$hostDir = Join-Path $cache 'host'
Expand-Archive -LiteralPath (Join-Path $cache $embed) -DestinationPath $hostDir -Force
$python = Join-Path $hostDir 'python.exe'
$build = Join-Path $PSScriptRoot 'build_portable.py'
if ($RebuildRuntime -or -not (Test-Path -LiteralPath (Join-Path $root 'dist\Runtime-Python-CPU-v1.zip'))) {
    Get-PortableInput 'torch-2.11.0+cpu-cp310-cp310-win_amd64.whl' 'https://download-r2.pytorch.org/whl/cpu/torch-2.11.0%2Bcpu-cp310-cp310-win_amd64.whl' 'fe708aa0c1df5cce9962df806065534ae9af5eb29ee6145a705176266427c931'
    & $python -B -X utf8 $build --runtime
    if ($LASTEXITCODE -ne 0) { throw 'Runtime build failed' }
}
& $python -B -X utf8 $build
if ($LASTEXITCODE -ne 0) { throw 'Application build failed' }
