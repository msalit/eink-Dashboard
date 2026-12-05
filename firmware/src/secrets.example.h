// Copy to secrets.h (gitignored) and fill in.
#pragma once

#define WIFI_SSID "your-ssid"
#define WIFI_PASSWORD "your-wifi-password"

// The hub on your LAN (a fixed IP is more reliable than mDNS from deep sleep).
#define HUB_URL "http://192.168.1.20:8077"
// Must match security.device_token in the hub config ("" if unset there).
#define HUB_TOKEN ""

// Must match display.orientation in the hub config; only used for the
// firmware's own status/error screens. 0 = portrait, 1 = portrait_flipped,
// 2 = landscape, 3 = landscape_flipped
#define ORIENTATION 0

// Optional static IP: speeds up wake-ups (no DHCP). Leave commented for DHCP.
// #define STATIC_IP 192, 168, 1, 60
// #define STATIC_GW 192, 168, 1, 1
// #define STATIC_MASK 255, 255, 255, 0
// #define STATIC_DNS 192, 168, 1, 1
