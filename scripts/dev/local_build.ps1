# Build ONE service of docker-compose.v9.yml through the local dependency cache (Windows).
#
#   pwsh scripts/dev/local_build.ps1 raster-tiler-service           # probe + build
#   pwsh scripts/dev/local_build.ps1 -ProbeOnly                     # probe the build path only
#   pwsh scripts/dev/local_build.ps1 -Direct raster-tiler-service   # no cache (fallback/baseline)
#
# Same path as scripts/dev/local_build.sh: caches on network sahool-lcache, the `docker`-driver
# builder, a temporary untracked override with `build.network: sahool-lcache`, and a throwaway
# probe build before the service build. Dev machines only; production, CI and Railway never
# run it. Runbook: docs/runbooks/ALIBABA_PYPI_MIRROR.md ("Local dependency cache for Docker builds").
param(
    [Parameter(Position = 0)] [string] $Service = "",
    [switch] $ProbeOnly,
    [switch] $Direct
)
$ErrorActionPreference = "Stop"

$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$CacheCompose = Join-Path $Root "scripts\dev\compose.local-cache.yml"
$Network = "sahool-lcache"
$PipUrl = if ($env:LCACHE_PIP_INDEX_URL) { $env:LCACHE_PIP_INDEX_URL } else { "http://devpi:3141/root/pypi/+simple/" }
$PipHost = if ($env:LCACHE_PIP_TRUSTED_HOST) { $env:LCACHE_PIP_TRUSTED_HOST } else { "devpi" }
$AptUrl = if ($env:LCACHE_DEBIAN_MIRROR) { $env:LCACHE_DEBIAN_MIRROR } else { "http://apt-cacher-ng:3142/deb.debian.org" }
$ProbeWheel = if ($env:LCACHE_PROBE_WHEEL) { $env:LCACHE_PROBE_WHEEL } else { "numpy==2.5.3" }
$ProbeImage = "python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70"

if (-not $ProbeOnly -and -not $Service) {
    Write-Error "usage: local_build.ps1 [-ProbeOnly | -Direct] <service>"
}

function Invoke-Checked {
    param([string[]] $Arguments)
    & docker @Arguments
    if ($LASTEXITCODE -ne 0) { throw "docker $($Arguments -join ' ') failed with exit $LASTEXITCODE" }
}

$env:BUILDX_BUILDER = "default"
$env:COMPOSE_PARALLEL_LIMIT = "1"
$env:DOCKER_BUILDKIT = "1"
# docker-compose.v9.yml requires both for the immutable build identity.
if (-not $env:TESTED_SHA) { $env:TESTED_SHA = (git -C $Root rev-parse HEAD).Trim() }
if (-not $env:SAHOOL_BUILD_ID) { $env:SAHOOL_BUILD_ID = "local-" + $env:TESTED_SHA.Substring(0, 12) }

$Tmp = Join-Path ([IO.Path]::GetTempPath()) ("sahool-lcache-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path (Join-Path $Tmp "probe") | Out-Null

# LF line endings: these files are read by Linux tools inside the build.
function Write-Lf([string] $Path, [string] $Text) {
    [IO.File]::WriteAllText($Path, ($Text -replace "`r`n", "`n"), [Text.UTF8Encoding]::new($false))
}

try {
    $driver = (docker buildx inspect default 2>$null | Select-String -Pattern '^Driver:\s+(\S+)' |
        Select-Object -First 1).Matches.Groups[1].Value
    if ($driver -ne "docker") {
        throw "builder 'default' uses driver '$driver', expected 'docker' (build.network on a user-defined network is used through the docker driver only)."
    }

    if (-not $Direct) {
        Invoke-Checked @("compose", "-f", $CacheCompose, "up", "-d", "--build", "--wait")

        Write-Lf (Join-Path $Tmp "probe\Dockerfile") @"
FROM $ProbeImage
ARG DEBIAN_MIRROR
ARG PIP_INDEX_URL
ARG PIP_TRUSTED_HOST
RUN sed -i -e "s|http://deb.debian.org/debian-security|`${DEBIAN_MIRROR%/}/debian-security|g" \
           -e "s|http://deb.debian.org/debian|`${DEBIAN_MIRROR%/}/debian|g" \
           /etc/apt/sources.list.d/debian.sources \
 && apt-get update
RUN pip download --no-deps --dest /tmp/w --index-url "`$PIP_INDEX_URL" \
      --trusted-host "`$PIP_TRUSTED_HOST" "$ProbeWheel" && ls -l /tmp/w
"@
        Write-Lf (Join-Path $Tmp "probe\compose.yml") @"
name: sahool-lcache-probe
services:
  probe:
    build:
      context: .
      network: $Network
      args:
        DEBIAN_MIRROR: "$AptUrl"
        PIP_INDEX_URL: "$PipUrl"
        PIP_TRUSTED_HOST: "$PipHost"
    image: sahool-lcache-probe:local
networks:
  default:
    name: $Network
    external: true
"@
        Write-Host "probe: RUN steps on network $Network -> $AptUrl and $PipUrl ($ProbeWheel)"
        Invoke-Checked @("compose", "-f", (Join-Path $Tmp "probe\compose.yml"), "build", "--no-cache", "--progress", "plain", "probe")
        Write-Host "probe: OK"
    }

    if ($ProbeOnly) { return }

    $files = @("-f", (Join-Path $Root "docker-compose.v9.yml"))
    if ($Direct) {
        $buildArgs = @("--build-arg", "PIP_INDEX_URL=https://pypi.org/simple",
                       "--build-arg", "PIP_TRUSTED_HOST=", "--build-arg", "DEBIAN_MIRROR=")
        $mode = "direct"
    } else {
        $override = Join-Path $Tmp "override.yml"
        Write-Lf $override "services:`n  ${Service}:`n    build:`n      network: $Network`n"
        $files += @("-f", $override)
        # PIP_TRUSTED_HOST is needed only because the local devpi endpoint is plain HTTP.
        # Upstream (devpi -> pypi.org) stays HTTPS with certificate verification.
        $buildArgs = @("--build-arg", "PIP_INDEX_URL=$PipUrl",
                       "--build-arg", "PIP_TRUSTED_HOST=$PipHost",
                       "--build-arg", "DEBIAN_MIRROR=$AptUrl")
        $mode = "cache"
    }
    $sw = [Diagnostics.Stopwatch]::StartNew()
    Invoke-Checked (@("compose", "--project-directory", $Root) + $files + @("build", "--progress", "plain") + $buildArgs + @($Service))
    $sw.Stop()
    Write-Host ("elapsed: {0:N0} s  (service={1} mode={2})" -f $sw.Elapsed.TotalSeconds, $Service, $mode)
}
finally {
    Remove-Item -Recurse -Force $Tmp -ErrorAction SilentlyContinue
}
