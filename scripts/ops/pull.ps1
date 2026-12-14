$ErrorActionPreference='Stop'
Set-Location -LiteralPath $PSScriptRoot
$remote=$env:PLANE_BACKUP_SSH_HOST
if (!$remote -or $remote -notmatch '^[a-zA-Z0-9][a-zA-Z0-9_@.-]+$') {throw 'Set SSH host or alias'}
$flags=@('-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=20')
$dir=$env:PLANE_BACKUP_REMOTE_DIR
if (!$dir -or $dir -notmatch '^/[a-zA-Z0-9_./-]+$') {throw 'Set remote backup directory'}
$list = @(ssh.exe @flags $remote "cd $dir && sha256sum plane-*.tar.age")
if ($LASTEXITCODE -or !$list.Count) {throw 'Cannot find encrypted snapshots'}
foreach ($line in $list) {
    if ($line -notmatch '^([0-9a-f]{64})  (plane-\d{8}T\d{6}Z\.tar\.age)$') {throw 'Unexpected manifest'}
    $digest=$Matches[1]
    $name=$Matches[2]
    if ((Test-Path -LiteralPath $name) -and (Get-FileHash -LiteralPath $name).Hash -eq $digest) {continue}
    scp.exe -q @flags "${remote}:$dir/$name" "$name.part"
    if ($LASTEXITCODE -or (Get-FileHash -LiteralPath "$name.part").Hash -ne $digest) {throw "Transfer failed $name"}
    & .\age\age.exe -d -i .\recovery.key "$name.part" > $null
    if ($LASTEXITCODE) {throw 'Cannot authenticate archive'}
    Move-Item -LiteralPath "$name.part" -Destination $name -Force
}
$local = @(Get-ChildItem -File -Filter 'plane-*.tar.age' | Where-Object {$_.Name -match '^plane-\d{8}T\d{6}Z\.tar\.age$'} | Sort-Object Name -Descending)
if (!$local.Count -or [DateTime]::ParseExact($local[0].Name.Substring(6,15),'yyyyMMdd\THHmmss',$null) -lt [DateTime]::UtcNow.AddHours(-36)) {throw 'No fresh snapshot in 36h'}
$local | Select-Object -Skip 30 | ForEach-Object {Remove-Item -LiteralPath $_.FullName}
"$(Get-Date -Format o) $($local[0].Name)" | Set-Content -Encoding ascii -LiteralPath last-ok.txt
