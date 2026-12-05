// e-ink home dashboard firmware for the Xteink X4 Classic (ESP32-S3) and X4 / X3 (ESP32-C3).
//
// A thin client: the hub on your LAN renders each page as a ready-to-show 1-bpp
// framebuffer; this firmware fetches it, shows it, handles the buttons, and
// deep-sleeps between timed refreshes.
//
// Buttons:  Left/Right = previous/next page    Up/Down = move selection
//           Confirm    = run scene / toggle     Back    = full refresh
//           Power: short press = sleep now, hold 2 s = power off
//
// Hardware access goes through the FreeInk SDK (MIT), which handles X3/X4
// detection and the per-batch panel controllers (SSD1677 / UC8179 / UC8279).

#include <Arduino.h>
#include <BatteryMonitor.h>
#include <BoardConfig.h>
#include <FreeInkDisplay.h>
#include <HTTPClient.h>
#include <InputManager.h>
#include <PowerManager.h>
#include <SPI.h>
#include <WiFi.h>
#include <XteinkDetect.h>
#include <driver/gpio.h>
#include <esp_sleep.h>

#include "font.h"

using freeink::FreeInkDisplay;

#if __has_include("secrets.h")
#include "secrets.h"
#else
#error "Copy src/secrets.example.h to src/secrets.h and fill it in"
#endif

#ifndef ORIENTATION
#define ORIENTATION 0
#endif

// Pins come from the FreeInk board profile (BoardConfig::ACTIVE); the display
// constructor arguments are ignored by the SDK. The C3 boards (X4/X3) share the
// display SPI bus with the SD card and need SPI.begin() with these pins.
static constexpr int8_t C3_EPD_SCLK = 8, C3_EPD_MOSI = 10, C3_EPD_CS = 21, C3_SPI_MISO = 7;

static constexpr uint32_t INTERACTIVE_MS = 60 * 1000;  // stay awake this long after the last button press
static constexpr uint32_t WIFI_TIMEOUT_MS = 10000;
static constexpr uint32_t FULL_REFRESH_EVERY = 12;  // timed wakes between full (deghosting) refreshes
static constexpr uint32_t MIN_REFRESH_S = 60, MAX_REFRESH_S = 24 * 3600, DEFAULT_REFRESH_S = 300;
static constexpr uint32_t RTC_MAGIC = 0xE1A4D001;

FreeInkDisplay display(-1, -1, -1, -1, -1, -1);
InputManager input;

// Survives deep sleep (lost on power-off / reset).
struct RtcState {
  uint32_t magic;
  int16_t page;
  int16_t sel;
  uint32_t wakes;
  uint8_t fails;
  uint32_t refreshS;
  char hash[20];
  uint8_t bssid[6];
  int32_t channel;
};
RTC_DATA_ATTR RtcState rtc;

struct FrameInfo {
  int pageCount = 1;
  int pageIndex = 0;
  int itemCount = 0;
  uint32_t refreshS = DEFAULT_REFRESH_S;
  String hash;
  String error;
};

static bool g_isX3 = false;
static int g_battery = -1;
static FrameInfo g_frame;

// ---------------------------------------------------------------- drawing ---
// Minimal text renderer for the firmware's own status screens; dashboards are
// rendered by the hub. Coordinates are logical (in ORIENTATION).
static int logicalW() { return (ORIENTATION < 2) ? display.getDisplayHeight() : display.getDisplayWidth(); }
static int logicalH() { return (ORIENTATION < 2) ? display.getDisplayWidth() : display.getDisplayHeight(); }

static void setPixel(int x, int y) {
  const int W = display.getDisplayWidth(), H = display.getDisplayHeight();
  int px, py;
  switch (ORIENTATION) {
    case 0: px = y; py = H - 1 - x; break;          // portrait (matches hub + CrossPoint)
    case 1: px = W - 1 - y; py = x; break;          // portrait, flipped
    case 3: px = W - 1 - x; py = H - 1 - y; break;  // landscape, flipped
    default: px = x; py = y; break;                 // landscape (native)
  }
  if (px < 0 || py < 0 || px >= W || py >= H) return;
  uint8_t* fb = display.getFrameBuffer();
  fb[py * display.getDisplayWidthBytes() + (px >> 3)] &= ~(0x80 >> (px & 7));  // 0 = black
}

static int textWidth(const char* s, int scale) {
  int w = 0;
  for (; *s; ++s) {
    const char c = (*s < 32 || *s > 126) ? '?' : *s;
    w += FONT_GLYPHS[c - 32].width * scale;
  }
  return w;
}

static void drawText(int x, int y, const char* s, int scale = 1) {
  for (; *s; ++s) {
    const char c = (*s < 32 || *s > 126) ? '?' : *s;
    const Glyph& g = FONT_GLYPHS[c - 32];
    const int rowBytes = (g.width + 7) / 8;
    for (int gy = 0; gy < FONT_HEIGHT; ++gy)
      for (int gx = 0; gx < g.width; ++gx)
        if (FONT_DATA[g.offset + gy * rowBytes + gx / 8] & (0x80 >> (gx & 7)))
          for (int sy = 0; sy < scale; ++sy)
            for (int sx = 0; sx < scale; ++sx) setPixel(x + gx * scale + sx, y + gy * scale + sy);
    x += g.width * scale;
  }
}

static void drawCentered(int y, const char* s, int scale = 1) {
  drawText((logicalW() - textWidth(s, scale)) / 2, y, s, scale);
}

static void fillRect(int x, int y, int w, int h) {
  for (int yy = y; yy < y + h; ++yy)
    for (int xx = x; xx < x + w; ++xx) setPixel(xx, yy);
}

static void statusScreen(const char* title, const char* line1, const char* line2, const char* line3,
                         FreeInkDisplay::RefreshMode mode = FreeInkDisplay::HALF_REFRESH) {
  display.clearScreen(0xFF);
  const int H = logicalH();
  fillRect(0, 0, logicalW(), 6);
  drawCentered(H / 2 - 120, title, 2);
  if (line1) drawCentered(H / 2 - 30, line1);
  if (line2) drawCentered(H / 2 + 10, line2);
  if (line3) drawCentered(H / 2 + 50, line3);
  fillRect(0, H - 6, logicalW(), 6);
  display.displayBuffer(mode);
}

// ---------------------------------------------------------------- network ---
static bool waitConnected(uint32_t timeoutMs) {
  const uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < timeoutMs) delay(50);
  return WiFi.status() == WL_CONNECTED;
}

static bool wifiConnect() {
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
#ifdef STATIC_IP
  WiFi.config(IPAddress(STATIC_IP), IPAddress(STATIC_GW), IPAddress(STATIC_MASK), IPAddress(STATIC_DNS));
#endif
  bool ok = false;
  if (rtc.channel > 0) {  // fast path: reuse the last AP/channel, skips the scan
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD, rtc.channel, rtc.bssid);
    ok = waitConnected(WIFI_TIMEOUT_MS / 2);
    if (!ok) {
      WiFi.disconnect();
      rtc.channel = 0;
    }
  }
  if (!ok) {
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    ok = waitConnected(WIFI_TIMEOUT_MS);
  }
  if (ok) {
    memcpy(rtc.bssid, WiFi.BSSID(), 6);
    rtc.channel = WiFi.channel();
  }
  return ok;
}

static String baseQuery() {
  String q = "?w=" + String(display.getDisplayWidth()) + "&h=" + String(display.getDisplayHeight());
  if (g_battery >= 0) q += "&bat=" + String(g_battery);
  return q;
}

// Streams the hub's framebuffer straight into the display's framebuffer.
static bool fetchFrame(int page, int sel, FrameInfo& fi) {
  fi.error = "";
  if (!wifiConnect()) {
    fi.error = "WiFi: can't join " WIFI_SSID;
    return false;
  }
  HTTPClient http;
  const String url = String(HUB_URL) + "/api/frame" + baseQuery() + "&page=" + page + "&sel=" + sel;
  http.begin(url);
  http.setTimeout(10000);
  http.setConnectTimeout(5000);
  if (strlen(HUB_TOKEN)) http.addHeader("X-Device-Token", HUB_TOKEN);
  const char* keys[] = {"X-Page-Count", "X-Page-Index", "X-Item-Count", "X-Refresh-Seconds", "X-Frame-Hash"};
  http.collectHeaders(keys, 5);
  const int code = http.GET();
  if (code != 200) {
    fi.error = code < 0 ? String("Hub: ") + HTTPClient::errorToString(code) : String("Hub: HTTP ") + code;
    http.end();
    return false;
  }
  const uint32_t need = display.getBufferSize();
  if (http.getSize() != static_cast<int>(need)) {
    fi.error = "Hub: frame size " + String(http.getSize()) + " != " + String(need);
    http.end();
    return false;
  }
  WiFiClient* stream = http.getStreamPtr();
  uint8_t* fb = display.getFrameBuffer();
  uint32_t got = 0, lastData = millis();
  while (got < need && millis() - lastData < 8000) {
    const int avail = stream->available();
    if (avail > 0) {
      got += stream->readBytes(fb + got, min<uint32_t>(avail, need - got));
      lastData = millis();
    } else {
      delay(2);
    }
  }
  fi.pageCount = max<int>(1, http.header("X-Page-Count").toInt());
  fi.pageIndex = http.header("X-Page-Index").toInt();
  fi.itemCount = http.header("X-Item-Count").toInt();
  fi.refreshS = constrain(static_cast<uint32_t>(http.header("X-Refresh-Seconds").toInt()), MIN_REFRESH_S, MAX_REFRESH_S);
  fi.hash = http.header("X-Frame-Hash");
  http.end();
  if (got != need) {
    fi.error = "Hub: frame truncated";
    return false;
  }
  return true;
}

static String postAction(int page, int index) {
  if (!wifiConnect()) return "WiFi down";
  HTTPClient http;
  http.begin(String(HUB_URL) + "/api/action" + baseQuery() + "&page=" + page + "&index=" + index);
  http.setTimeout(15000);
  if (strlen(HUB_TOKEN)) http.addHeader("X-Device-Token", HUB_TOKEN);
  const int code = http.POST("");
  http.end();
  return code == 200 ? "" : "action failed (" + String(code) + ")";  // the hub shows details in its toast
}

// ------------------------------------------------------------------ power ---
static int readBattery() {
  // Uses the active profile: ADC divider on the X4, CW2017 gauge on the X4 Classic,
  // BQ27220 on the X3.
  const BatteryMonitor bat;
  uint16_t pct = 0;
  return bat.readPercentageChecked(pct) ? pct : -1;
}

static void setLatch(bool on) {
  // X4: GPIO13 battery MOSFET (LOW = battery off). X4 Classic: GPIO1 peripheral/panel
  // rail, held HIGH through sleep like CrossPoint does. X3: none.
  const int8_t latch = BoardConfig::ACTIVE.power.latch0;
  if (latch < 0) return;
  const auto g = static_cast<gpio_num_t>(latch);
  gpio_hold_dis(g);
  pinMode(latch, OUTPUT);
  digitalWrite(latch, on ? HIGH : LOW);
  gpio_hold_en(g);
}

[[noreturn]] static void sleepFor(uint32_t seconds) {
  WiFi.disconnect(true);
  WiFi.mode(WIFI_OFF);
  display.deepSleep();
  freeink::PowerManager::waitForPowerButtonRelease();
  // Unlike a reader's "sleep" (which cuts battery power), a dashboard must keep
  // the ESP32 powered so the RTC timer can wake it: hold the battery latch on.
  setLatch(true);
  if (seconds) esp_sleep_enable_timer_wakeup(static_cast<uint64_t>(seconds) * 1000000ULL);
  freeink::PowerManager::armPowerButtonWakeup();
  Serial.printf("sleeping %us\n", seconds);
  Serial.flush();
  freeink::PowerManager::deepSleep();
}

[[noreturn]] static void powerOff(const char* why) {
  statusScreen("Off", why, "Press power to turn on", nullptr, FreeInkDisplay::FULL_REFRESH);
  WiFi.mode(WIFI_OFF);
  display.deepSleep();
  freeink::PowerManager::waitForPowerButtonRelease();
#if FREEINK_MCU_C3
  setLatch(false);  // X4: battery off (stays in deep sleep if on USB power)
#else
  setLatch(true);  // X4 Classic: no software battery cut; just sleep with no timer
#endif
  freeink::PowerManager::armPowerButtonWakeup();
  freeink::PowerManager::deepSleep();
}

// --------------------------------------------------------------- show page --
static bool showPage(FreeInkDisplay::RefreshMode mode, bool skipIfUnchanged = false) {
  FrameInfo fi;
  if (!fetchFrame(rtc.page, rtc.sel, fi)) {
    ++rtc.fails;
    Serial.println(fi.error);
    g_frame.error = fi.error;
    return false;
  }
  rtc.fails = 0;
  rtc.page = fi.pageIndex;
  rtc.refreshS = fi.refreshS;
  if (rtc.sel >= fi.itemCount) rtc.sel = -1;
  g_frame = fi;
  if (skipIfUnchanged && fi.hash.length() && fi.hash == rtc.hash) return true;
  strlcpy(rtc.hash, fi.hash.c_str(), sizeof(rtc.hash));
  display.displayBuffer(mode);
  return true;
}

static void showError(const char* hint) {
  char retry[48];
  snprintf(retry, sizeof(retry), "Retrying every %u min", static_cast<unsigned>(rtc.refreshS / 60));
  statusScreen("No connection", g_frame.error.c_str(), HUB_URL, hint ? hint : retry);
}

// ------------------------------------------------------------------- main ---
void setup() {
  BoardConfig::holdPowerRails();
  Serial.begin(115200);
  const auto cause = esp_sleep_get_wakeup_cause();
  const bool timerWake = cause == ESP_SLEEP_WAKEUP_TIMER;
  if (rtc.magic != RTC_MAGIC) {
    memset(&rtc, 0, sizeof(rtc));
    rtc.magic = RTC_MAGIC;
    rtc.sel = -1;
    rtc.refreshS = DEFAULT_REFRESH_S;
  }

  // Board + panel detection, in the order CrossPoint uses.
#if FREEINK_MCU_C3
  g_isX3 = freeink::detectXteinkIsX3();
  BoardConfig::selectDevice(g_isX3 ? BoardConfig::Board::XteinkX3 : BoardConfig::Board::XteinkX4);
  freeink::applyXteinkDisplayController();
  if (g_isX3 && BoardConfig::ACTIVE.displayController == BoardConfig::DisplayController::UC8279) {
    BoardConfig::selectDevice(BoardConfig::Board::XteinkX3Uc8279);
  }
  SPI.begin(C3_EPD_SCLK, C3_SPI_MISO, C3_EPD_MOSI, C3_EPD_CS);
  if (g_isX3) display.setDisplayX3();
#else
  // X4 Classic / X4 Pro: probe SSD1677 vs UC8179 vs UC8279 before begin().
  freeink::applyXteinkDisplayController();
#endif
  display.begin();
  if (!timerWake) display.requestResync();
  input.begin();
  g_battery = readBattery();
  Serial.printf("wake cause %d, %s, battery %d%%\n", static_cast<int>(cause), BoardConfig::ACTIVE.name, g_battery);

  if (g_battery >= 0 && g_battery < 3) powerOff("Battery empty - please charge");

  if (timerWake) {
    // Background refresh: draw and go straight back to sleep.
    ++rtc.wakes;
    const bool full = rtc.wakes % FULL_REFRESH_EVERY == 0;
    rtc.sel = -1;
    if (!showPage(full ? FreeInkDisplay::FULL_REFRESH : FreeInkDisplay::HALF_REFRESH, !full) && rtc.fails >= 3) {
      showError(nullptr);
    }
    // Back off when the hub is unreachable for a while.
    sleepFor(rtc.fails >= 3 ? min<uint32_t>(rtc.refreshS * 2, 1800) : rtc.refreshS);
  }
  // Power-button wake or cold boot: interactive mode, handled in loop().
  if (!showPage(FreeInkDisplay::HALF_REFRESH)) showError("Press any button to retry");
}

void loop() {
  static uint32_t lastInput = millis();
  static bool powerArmed = false;  // ignore the press that woke us until it's released
  input.update();
  if (!powerArmed && !input.isPressed(InputManager::BTN_POWER)) powerArmed = true;

  bool any = false;
  const bool ok = g_frame.error.isEmpty();
  if (input.wasPressed(InputManager::BTN_RIGHT) || input.wasPressed(InputManager::BTN_LEFT)) {
    const int dir = input.wasPressed(InputManager::BTN_RIGHT) ? 1 : -1;
    rtc.page = (rtc.page + dir + g_frame.pageCount) % g_frame.pageCount;
    rtc.sel = -1;
    any = true;
    if (!showPage(FreeInkDisplay::HALF_REFRESH)) showError("Press any button to retry");
  } else if (ok && (input.wasPressed(InputManager::BTN_DOWN) || input.wasPressed(InputManager::BTN_UP))) {
    any = true;
    if (g_frame.itemCount > 0) {
      const int n = g_frame.itemCount;
      rtc.sel = input.wasPressed(InputManager::BTN_DOWN) ? (rtc.sel + 1) % n : (rtc.sel <= 0 ? n - 1 : rtc.sel - 1);
      showPage(FreeInkDisplay::FAST_REFRESH);
    }
  } else if (input.wasPressed(InputManager::BTN_CONFIRM)) {
    any = true;
    if (ok && rtc.sel >= 0) postAction(rtc.page, rtc.sel);
    if (!showPage(FreeInkDisplay::FAST_REFRESH)) showError("Press any button to retry");
  } else if (input.wasPressed(InputManager::BTN_BACK)) {
    any = true;
    if (!showPage(FreeInkDisplay::FULL_REFRESH)) showError("Press any button to retry");
  } else if (powerArmed && input.isPressed(InputManager::BTN_POWER) && input.getPowerButtonHeldTime() > 2000) {
    powerOff("Powered off");
  } else if (powerArmed && input.wasReleased(InputManager::BTN_POWER)) {
    sleepFor(rtc.refreshS);
  }

  if (any) lastInput = millis();
  if (millis() - lastInput > INTERACTIVE_MS) {
    rtc.sel = -1;
    if (g_frame.itemCount > 0 && g_frame.error.isEmpty()) showPage(FreeInkDisplay::FAST_REFRESH);  // drop the cursor
    sleepFor(rtc.refreshS);
  }
  delay(10);
}
