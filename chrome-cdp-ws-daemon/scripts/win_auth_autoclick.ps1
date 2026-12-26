param([int]$TimeoutSec = 15)
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$deadline = (Get-Date).AddSeconds($TimeoutSec)
$total = 0
while ((Get-Date) -lt $deadline) {
  $winCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ClassNameProperty, 'Chrome_WidgetWin_1')
  $wins = [System.Windows.Automation.AutomationElement]::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, $winCond)
  $btnCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)
  foreach ($w in $wins) {
    try {
      $btns = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $btnCond)
      foreach ($b in $btns) {
        try {
          $n = $b.Current.Name
          if ($n -eq '允许' -or $n -eq 'Allow') {
            $b.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
            $total++
          }
        } catch {}
      }
    } catch {}
  }
  Start-Sleep -Milliseconds 250
}
Write-Output "auth-autoclick-done clicked=$total"