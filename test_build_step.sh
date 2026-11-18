#!/usr/bin/env bash
ROOT=/Users/pjirawat/Downloads/_Work/Sith
HOME=/Users/pjirawat

# Test the build step in isolation
if [[ -f "$ROOT/plugins/aunda-parallels/wifi_scan_mac.swift" ]]; then
  MAC_HELPER_BIN="$HOME/.local/bin/wifi_scan_mac"
  mkdir -p "$HOME/.local/bin"
  echo "  Building wifi_scan_mac.swift..."
  if swiftc -module-cache-path /tmp/sith-wifi-swift-cache "$ROOT/plugins/aunda-parallels/wifi_scan_mac.swift" -o "$MAC_HELPER_BIN" 2>/dev/null; then
    echo "✓ Mac Wi-Fi scan helper built and configured at $MAC_HELPER_BIN"
    echo "  (Remember: grant Location Services to the actual Hermes launcher in System Settings > Privacy & Security > Location Services)"
  else
    echo "✗ Failed to build wifi_scan_mac.swift (see swiftc output above). Mac Wi-Fi scan will remain unsupported."
    exit 1
  fi
fi
echo "Exit: $?"