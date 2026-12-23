# Appends the public key uploaded as C:\build_ssh_key.pub to the keys sshd
# accepts for administrators.  Run by setup_build_ssh_key.
$ErrorActionPreference = "Stop"

$authorizedKeysFile = Join-Path $env:ProgramData "ssh\administrators_authorized_keys"
Add-Content -Encoding ascii -Path $authorizedKeysFile -Value (Get-Content "C:\build_ssh_key.pub")
