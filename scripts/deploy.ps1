# Copy the repo to the Pi (~/speak2listen) and optionally run the installer.
#   .\scripts\deploy.ps1                 copy code, restart both services
#   .\scripts\deploy.ps1 -Install        copy code, run install.sh (asks for nothing; sudo is passwordless)
param(
    [string]$PiHost = "ctxt@cortext-00.local",
    [switch]$Install
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$tgz = Join-Path $env:TEMP "speak2listen-deploy.tgz"
tar -czf $tgz -C $repo --exclude=.git --exclude=__pycache__ --exclude=mock_out --exclude=tools/clips s2l scripts systemd tests tools prompts sounddesign/wav models config.toml docs README.md
scp -q $tgz "${PiHost}:/tmp/speak2listen-deploy.tgz"
# s2l/ and tests/ are replaced whole, so files deleted from the repo do not linger on the Pi
$remote = "mkdir -p ~/speak2listen && rm -rf ~/speak2listen/s2l ~/speak2listen/tests && tar -xzf /tmp/speak2listen-deploy.tgz -C ~/speak2listen && rm /tmp/speak2listen-deploy.tgz && sed -i 's/\r`$//' ~/speak2listen/scripts/*.sh ~/speak2listen/scripts/s2l-admin && chmod +x ~/speak2listen/scripts/*.sh ~/speak2listen/scripts/s2l-admin && sync"
if ($Install) { $remote += " && cd ~/speak2listen && sudo ./scripts/install.sh" }
# a deliberate restart is not a crash: clear the resume marker so no call is resumed
else { $remote += " && sudo rm -f /run/speak2listen/started && (sudo systemctl restart s2l-leds 2>/dev/null || true) && (sudo systemctl restart speak2listen 2>/dev/null || true)" }
ssh $PiHost $remote
Remove-Item $tgz
Write-Host "deployed to $PiHost"
