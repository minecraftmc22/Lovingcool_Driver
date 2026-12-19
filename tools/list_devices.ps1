# Read-only inventory of LOVINGCOOL-related USB devices currently present on this machine.
# Lists PnP state, bound driver, COM ports and HID info for VID 33C3 / 125F / 5111 / 1A86 / A012 / AA12.
$ErrorActionPreference = 'SilentlyContinue'

$vids = '33C3|125F|5111|1A86|A012|AA12|1A2C|0DB0|12B7|AAAA'
$devs = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match "USB\\VID_($vids)" }

Write-Output '=== PnP devices (present) ==='
foreach ($d in $devs) {
    $hw  = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName 'DEVPKEY_Device_HardwareIds').Data -join ' ; '
    $cmp = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName 'DEVPKEY_Device_CompatibleIds').Data -join ' ; '
    $svc = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName 'DEVPKEY_Device_Service').Data
    $cls = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName 'DEVPKEY_Device_ClassGuid').Data
    $loc = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName 'DEVPKEY_Device_LocationInfo').Data
    $drv = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName 'DEVPKEY_Device_DriverInfPath').Data
    $prob = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName 'DEVPKEY_Device_ProblemCode').Data
    Write-Output ("InstanceId : " + $d.InstanceId)
    Write-Output ("  Friendly : " + $d.FriendlyName + "   Class=" + $d.Class + "  Status=" + $d.Status + "  Problem=" + $prob)
    Write-Output ("  HWIDs    : " + $hw)
    Write-Output ("  CompIDs  : " + $cmp)
    Write-Output ("  Service  : " + $svc + "   Inf=" + $drv + "   ClassGuid=" + $cls)
    Write-Output ("  Location : " + $loc)
}

Write-Output ''
Write-Output '=== Serial ports (Win32_SerialPort) ==='
Get-CimInstance Win32_SerialPort | ForEach-Object {
    Write-Output ("COM" + $_.DeviceID + "  " + $_.Name + "  PNP=" + $_.PNPDeviceID + "  Desc=" + $_.Description)
}
Write-Output ''
Write-Output '=== HKLM\HARDWARE\DEVICEMAP\SERIALCOMM ==='
Get-ItemProperty 'HKLM:\HARDWARE\DEVICEMAP\SERIALCOMM' | Format-List

Write-Output ''
Write-Output '=== Ports class devices (COM) ==='
Get-PnpDevice -Class Ports -PresentOnly | ForEach-Object {
    $svc = (Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName 'DEVPKEY_Device_Service').Data
    $drv = (Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName 'DEVPKEY_Device_DriverInfPath').Data
    Write-Output ($_.InstanceId + "  |  " + $_.FriendlyName + "  |  svc=" + $svc + "  inf=" + $drv)
}

Write-Output ''
Write-Output '=== USB device descriptors (bInterfaceClass etc.) ==='
Get-CimInstance -Namespace root\wmi -ClassName MSUsb_DeviceInformation | ForEach-Object {
    Write-Output ("Device=" + $_.DeviceDescription + "  PNP=" + $_.PNPDeviceID + "  USB\Device" + $_.USBDeviceDescriptor)
}
Get-CimInstance -Namespace root\wmi -ClassName MSUsb_InterfaceInformation | ForEach-Object {
    Write-Output ("If " + $_.DeviceInterface + "  classSubProto=" + ($_.bInterfaceClass) + "/" + ($_.bInterfaceSubClass) + "/" + ($_.bInterfaceProtocol))
}
