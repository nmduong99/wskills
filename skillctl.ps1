[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $SkillCtlArgs
)

$ErrorActionPreference = 'Stop'
$python = Get-Command python3 -ErrorAction SilentlyContinue
if (-not $python) {
    $python = Get-Command python -ErrorAction SilentlyContinue
}
if (-not $python) {
    throw 'Python 3 is required but was not found on PATH.'
}

& $python.Source (Join-Path $PSScriptRoot 'skillctl.py') @SkillCtlArgs
exit $LASTEXITCODE
