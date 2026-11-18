// Supported public macOS API. Run only after a native human device selection.
import Foundation
import CoreWLAN
import CoreLocation

func emit(_ value: [String: Any], _ code: Int32 = 0) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])
    print(String(data: data, encoding: .utf8)!)
    exit(code)
}
let preparationStarted = ProcessInfo.processInfo.systemUptime
let authorization = CLLocationManager().authorizationStatus
if !CLLocationManager.locationServicesEnabled() || authorization == .denied || authorization == .restricted {
    emit(["status": "permission_denied", "error": "Enable Location Services for the actual launching application; no permission was requested automatically."], 2)
}
if authorization == .notDetermined {
    emit(["status": "permission_denied", "error": "Location authorization is undetermined for this launcher; authorize it before scanning."], 2)
}
guard let interface = CWWiFiClient.shared().interface(), interface.powerOn() else {
    emit(["status": "unavailable", "error": "No powered Wi-Fi interface available."], 2)
}
let preparationSeconds = ProcessInfo.processInfo.systemUptime - preparationStarted
let scanStarted = ProcessInfo.processInfo.systemUptime
do {
    let networks = try interface.scanForNetworks(withSSID: nil)
    var redacted = false
    let rows: [[String: Any]] = networks.map { network in
        if network.bssid == nil || network.ssid == nil { redacted = true }
        let channel = network.wlanChannel
        var security: [String] = []
        // Explicitly report capabilities, never assume WPA2 from privacy alone.
        for (kind, name): (CWSecurity, String) in [(.none, "Open"), (.WEP, "WEP"), (.wpaPersonal, "WPA-PSK"), (.wpa2Personal, "WPA2-PSK"), (.wpa3Personal, "WPA3-SAE"), (.wpaEnterprise, "WPA-Enterprise"), (.wpa2Enterprise, "WPA2-Enterprise"), (.wpa3Enterprise, "WPA3-Enterprise")] {
            if network.supportsSecurity(kind) { security.append(name) }
        }
        var band: Any = NSNull()
        var frequency: Any = NSNull()
        if let channel = channel {
            let number = channel.channelNumber
            if channel.channelBand == .band2GHz {
                band = "2.4 GHz"; frequency = number == 14 ? 2484 : 2407 + 5 * number
            } else if channel.channelBand == .band5GHz {
                band = "5 GHz"; frequency = 5000 + 5 * number
            } else if channel.channelBand.rawValue == 3 {
                band = "6 GHz"; frequency = 5950 + 5 * number
            }
        }
        return ["bssid": network.bssid as Any? ?? NSNull(), "ssid": network.ssid as Any? ?? NSNull(),
                "ssid_state": network.ssid == nil ? "unknown" : network.ssid!.isEmpty ? "hidden" : "visible",
                "channel": channel?.channelNumber as Any? ?? NSNull(), "band": band, "frequency_mhz": frequency,
                "signal": network.rssiValue, "security": security.isEmpty ? NSNull() : security.joined(separator: "/")]
    }
    emit(["status": redacted ? "metadata_redacted" : "ok", "aps": rows, "cleanup": "not_needed", "mode": "corewlan", "timings": ["preparation_seconds": preparationSeconds, "scan_seconds": ProcessInfo.processInfo.systemUptime - scanStarted]])
} catch let error as NSError {
    // Do not echo localized descriptions which may contain network names.
    emit(["status": "backend_error", "error": "CoreWLAN scan failed", "diagnostics": ["domain": error.domain, "code": error.code]], 3)
}
