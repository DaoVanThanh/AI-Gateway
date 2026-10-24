# Blocks only external ingress to the shared database/cache ports.
# Run Check first. Apply/Rollback require an elevated PowerShell session.
[CmdletBinding()]
param(
    [ValidateSet('Check','Apply','Rollback')][string]$Mode = 'Check',
    [string[]]$ExternalInterfaces = @('Wi-Fi','Ethernet','Tailscale')
)
$ErrorActionPreference = 'Stop'
$ruleName = 'LLMGateway-Block-SharedData-External-TCP'
$ruleGroup = 'LLMGateway scoped shared-data protection'
$protectedPorts = @('5432','6379','8001')
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$adapters = foreach ($alias in $ExternalInterfaces) {
    $adapter = Get-NetAdapter -Name $alias -IncludeHidden -ErrorAction Stop
    # Refuse virtual Docker, Hyper-V and VMware links; they carry internal clients.
    if (-not $adapter.HardwareInterface -and $adapter.InterfaceDescription -notmatch '^Tailscale') {
        throw "Interface is not a physical adapter or Tailscale: $alias"
    }
    $adapter
}
if ($ExternalInterfaces.Count -eq 0) { throw 'Explicit external interfaces required' }
$existing = Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
if ($existing -and $existing.Group -ne $ruleGroup) { throw 'Rule name belongs to a different owner' }
if ($Mode -ne 'Check' -and -not $isAdmin) { throw 'Use an elevated PowerShell session for Apply/Rollback' }
if ($Mode -eq 'Apply') {
    if ($existing) { Remove-NetFirewallRule -Name $ruleName }
    New-NetFirewallRule -Name $ruleName -DisplayName $ruleName -Group $ruleGroup `
        -Direction Inbound -Action Block -Enabled True -Profile Any -Protocol TCP `
        -LocalPort $protectedPorts -InterfaceAlias $ExternalInterfaces -RemoteAddress Any | Out-Null
}
if ($Mode -eq 'Rollback' -and $existing) { Remove-NetFirewallRule -Name $ruleName }
$current = Get-NetFirewallRule -Name $ruleName -PolicyStore ActiveStore -ErrorAction SilentlyContinue
[pscustomobject]@{
    Mode = $Mode; Administrator = $isAdmin; EffectiveRulePresent = [bool]$current
    Interfaces = @($adapters | Select-Object Name, Status, HardwareInterface)
    Rule = @($current | Select-Object Name, Enabled, Direction, Action, Profile)
    Ports = @($current | Get-NetFirewallPortFilter | Select-Object Protocol, LocalPort)
    InterfaceFilter = @($current | Get-NetFirewallInterfaceFilter | Select-Object InterfaceAlias)
    LocalTcp = @(foreach ($port in $protectedPorts) {
        $tcp = [Net.Sockets.TcpClient]::new()
        try {
            $connected = $tcp.ConnectAsync('127.0.0.1', [int]$port).Wait(2000) -and $tcp.Connected
            [pscustomobject]@{Port=$port; LoopbackReachable=$connected}
        } catch { [pscustomobject]@{Port=$port; LoopbackReachable=$false} }
        finally { $tcp.Dispose() }
    })
} | ConvertTo-Json -Depth 5
