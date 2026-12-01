# Send the last COMMITTED code to the Pi and install it. Run on the PC.
#
#   deploy\deploy.ps1                 install and restart the station
#   deploy\deploy.ps1 -Bootstrap      first time on a fresh Pi: packages, users, folders, services; then install
#   deploy\deploy.ps1 -Tests          also run the whole test suite on the Pi before installing
#   deploy\deploy.ps1 -TestsOnly      run the tests on the Pi and install nothing
#   deploy\deploy.ps1 -Force          install even if the station says a job is armed or running
#
# Only committed files are sent (git archive), so what runs on the Pi always has a
# commit behind it and always has Linux line endings.
param(
    [string]$Pi = $(if ($env:LASER_PI) { $env:LASER_PI } else { "pi@laser-pi.local" }),
    [switch]$Bootstrap,
    [switch]$Tests,
    [switch]$TestsOnly,
    [switch]$Force
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot

$dirty = git -C $repo status --porcelain -- station deploy
if ($dirty) {
    Write-Warning "There are uncommitted changes under station/ or deploy/. They are NOT sent: only the last commit is."
}
$hash = (git -C $repo rev-parse --short=10 HEAD).Trim()
$stamp = (git -C $repo show -s --format=%cd --date=format:%Y%m%d-%H%M%S HEAD).Trim()
$version = "$stamp-$hash"
$name = "laser-station-$version"
$tar = Join-Path $env:TEMP "$name.tar"

Write-Host "Packing commit $hash as $name"
git -C $repo archive --format=tar --prefix="$name/" -o $tar HEAD station/src station/config station/tests station/pyproject.toml deploy
if ($LASTEXITCODE -ne 0) { throw "git archive failed." }
scp -q $tar "${Pi}:/tmp/$name.tar"
if ($LASTEXITCODE -ne 0) { throw "Could not copy the release to $Pi." }
Remove-Item $tar

$steps = @(
    "set -eu",
    "rm -rf /tmp/$name",
    "tar -xf /tmp/$name.tar -C /tmp",
    "rm -f /tmp/$name.tar",
    "echo $version > /tmp/$name/VERSION",
    "cd /tmp/$name"
)
if ($Bootstrap) { $steps += "sudo sh deploy/bootstrap.sh" }
if ($Tests -or $TestsOnly) {
    # As the login user, never as the station's user, and never against real USB.
    # One pytest process per test folder: one process for the whole suite outgrows the
    # Pi's 1 GB (see run-tests.sh).
    $steps += "sh deploy/run-tests.sh"
}
if (-not $TestsOnly) {
    $installArgs = if ($Force) { " --force" } else { "" }
    $steps += "sudo sh deploy/install.sh$installArgs"
}
$steps += "cd /"
$steps += "rm -rf /tmp/$name"
$script = ($steps -join "`n") + "`n"

# PowerShell adds a Windows line ending after whatever it pipes to a program, so bash on
# the Pi would get a last line holding only a carriage return and fail on it ("command
# not found", exit 127) after everything else had worked. tr removes every carriage return.
$script | ssh -o BatchMode=yes $Pi "tr -d '\r' | bash -s"
if ($LASTEXITCODE -ne 0) { throw "The Pi reported a failure (exit code $LASTEXITCODE). Nothing above this line should be trusted as installed." }
Write-Host "Done: release $version."
