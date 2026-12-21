# Build ONE service of docker-compose.v9.yml through the local dependency cache (Windows).
#
#   pwsh scripts/dev/local_build.ps1 raster-tiler-service           # probe + build
#   pwsh scripts/dev/local_build.ps1 -ProbeOnly                     # probe the build path only
#   pwsh scripts/dev/local_build.ps1 -Direct raster-tiler-service   # no cache (fallback/baseline)
#
# Same path as scripts/dev/local_build.sh: caches on network sahool-lcache; the buildx builder
# `sahool-lcache` (docker-container driver, --driver-opt network=sahool-lcache), selected per
# command with --builder and never with `buildx use`; a throwaway probe build before the service
# build. Dev machines only; production, CI and Railway never run it.
# Remove the builder with:  docker buildx rm sahool-lcache
# Runbook: docs/runbooks/ALIBABA_PYPI_MIRROR.md ("Local dependency cache for Docker builds").
param(
    [Parameter(Position = 0)] [string] $Service = "",
    [switch] $ProbeOnly,
    [switch] $Direct
)
$ErrorActionPreference = "Stop"

if ($ProbeOnly -and $Direct) { throw "-ProbeOnly and -Direct exclude each other" }
if (-not $ProbeOnly -and -not $Service) { throw "usage: local_build.ps1 [-ProbeOnly | -Direct] <service>" }
# Their Dockerfiles cannot use the plain-HTTP devpi: knowledge-graph and rag-retrieval declare no
# PIP_TRUSTED_HOST, model-registry-adapter declares no pip build argument at all.
if (-not $Direct -and $Service -match 'knowledge-graph|rag-retrieval|model-registry-adapter') {
    throw "$Service cannot use the local cache (its Dockerfile cannot trust the plain-HTTP devpi); build it without the cache: local_build.ps1 -Direct $Service"
}

$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$CacheCompose = Join-Path $Root "scripts\dev\compose.local-cache.yml"
$Network = "sahool-lcache"
$Builder = "sahool-lcache"
$BuildkitImage = "moby/buildkit:v0.35.1@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c"
$PipUrl = if ($env:LCACHE_PIP_INDEX_URL) { $env:LCACHE_PIP_INDEX_URL } else { "http://devpi:3141/root/pypi/+simple/" }
$PipHost = if ($env:LCACHE_PIP_TRUSTED_HOST) { $env:LCACHE_PIP_TRUSTED_HOST } else { "devpi" }
$AptUrl = if ($env:LCACHE_DEBIAN_MIRROR) { $env:LCACHE_DEBIAN_MIRROR } else { "http://apt-cacher-ng:3142/deb.debian.org" }
# The probe image is Debian, so the probe always uses the Debian form of the mirror.
$ProbeAptUrl = "http://apt-cacher-ng:3142/deb.debian.org"
$ProbeWheel = if ($env:LCACHE_PROBE_WHEEL) { $env:LCACHE_PROBE_WHEEL } else { "numpy==2.5.3" }
$ProbeImage = "python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70"

function Invoke-Checked {
    param([string[]] $Arguments)
    & docker @Arguments
    if ($LASTEXITCODE -ne 0) { throw "docker $($Arguments -join ' ') failed with exit $LASTEXITCODE" }
}

# Saved and restored in `finally`, so a dot-sourced run leaves the caller's session unchanged.
$SavedEnv = @{}
foreach ($name in @("COMPOSE_PARALLEL_LIMIT", "TESTED_SHA", "SAHOOL_BUILD_ID")) {
    $SavedEnv[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
}
$Tmp = Join-Path ([IO.Path]::GetTempPath()) ("sahool-lcache-" + [guid]::NewGuid().ToString("N"))

# LF line endings: the Dockerfile is read by Linux tools inside the build.
function Write-Lf([string] $Path, [string] $Text) {
    [IO.File]::WriteAllText($Path, ($Text -replace "`r`n", "`n"), [Text.UTF8Encoding]::new($false))
}

try {
    $env:COMPOSE_PARALLEL_LIMIT = "1"
    # docker-compose.v9.yml requires both for the immutable build identity.
    if (-not $env:TESTED_SHA) {
        $sha = git -C $Root rev-parse HEAD
        if ($LASTEXITCODE -ne 0) { throw "git rev-parse HEAD failed; set TESTED_SHA" }
        $env:TESTED_SHA = $sha.Trim()
    }
    if (-not $env:SAHOOL_BUILD_ID) { $env:SAHOOL_BUILD_ID = "local-" + $env:TESTED_SHA.Substring(0, 12) }

    if (-not $Direct) {
        Invoke-Checked @("compose", "-f", $CacheCompose, "up", "-d", "--build", "--wait")

        # A user-defined network cannot be a `build.network` (BuildKit accepts only default,
        # host and none there). The builder container joins the cache network instead, and its
        # RUN steps share its network namespace, so Docker's DNS resolves `devpi`.
        $info = docker buildx inspect $Builder 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Host "creating buildx builder $Builder (remove later with: docker buildx rm $Builder)"
            Invoke-Checked @("buildx", "create", "--name", $Builder, "--driver", "docker-container",
                "--driver-opt", "network=$Network", "--driver-opt", "image=$BuildkitImage",
                "--buildkitd-flags", "--oci-worker-net=host")
            $info = docker buildx inspect --bootstrap $Builder
            if ($LASTEXITCODE -ne 0) { throw "docker buildx inspect --bootstrap $Builder failed with exit $LASTEXITCODE" }
        }
        $text = ($info | Out-String)
        if ($text -notmatch '(?m)^Driver:\s+docker-container' -or $text -notmatch "network=`"?$Network") {
            throw "builder $Builder is not a docker-container builder on network $Network; remove it with 'docker buildx rm $Builder' and run again."
        }
        # Not every buildx version prints the daemon flags; when it does, they must carry
        # --oci-worker-net=host. When it does not, a wrong builder shows up as a probe failure.
        if ($text -match '(?m)^BuildKit daemon flags:' -and $text -notmatch '--oci-worker-net=host') {
            throw "builder $Builder lacks --oci-worker-net=host, so RUN steps cannot resolve devpi; remove it with 'docker buildx rm $Builder' and run again."
        }

        New-Item -ItemType Directory -Path (Join-Path $Tmp "probe") | Out-Null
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
        Write-Host "probe: RUN steps via builder $Builder -> $ProbeAptUrl and $PipUrl ($ProbeWheel)"
        & docker buildx build --builder $Builder --no-cache --progress plain `
            --build-arg "DEBIAN_MIRROR=$ProbeAptUrl" --build-arg "PIP_INDEX_URL=$PipUrl" `
            --build-arg "PIP_TRUSTED_HOST=$PipHost" (Join-Path $Tmp "probe")
        if ($LASTEXITCODE -ne 0) {
            throw "probe: FAILED (exit $LASTEXITCODE): RUN steps did not reach the caches through builder $Builder. Check the caches, then recreate the builder: docker buildx rm $Builder"
        }
        Write-Host "probe: OK"
    }

    if ($ProbeOnly) { return }

    if ($Direct) {
        $buildArgs = @("--build-arg", "PIP_INDEX_URL=https://pypi.org/simple", "--build-arg", "DEBIAN_MIRROR=")
        $mode = "direct"
    } else {
        # PIP_TRUSTED_HOST is needed only because the local devpi endpoint is plain HTTP.
        # Upstream (devpi -> pypi.org) stays HTTPS with certificate verification.
        $buildArgs = @("--builder", $Builder,
                       "--build-arg", "PIP_INDEX_URL=$PipUrl",
                       "--build-arg", "PIP_TRUSTED_HOST=$PipHost",
                       "--build-arg", "DEBIAN_MIRROR=$AptUrl")
        $mode = "cache"
    }
    $sw = [Diagnostics.Stopwatch]::StartNew()
    Invoke-Checked (@("compose", "--project-directory", $Root, "-f", (Join-Path $Root "docker-compose.v9.yml"),
        "build", "--progress", "plain") + $buildArgs + @($Service))
    $sw.Stop()
    Write-Host ("elapsed: {0:N0} s  (service={1} mode={2})" -f $sw.Elapsed.TotalSeconds, $Service, $mode)
}
finally {
    foreach ($name in $SavedEnv.Keys) {
        [Environment]::SetEnvironmentVariable($name, $SavedEnv[$name], "Process")
    }
    Remove-Item -Recurse -Force $Tmp -ErrorAction SilentlyContinue
}
