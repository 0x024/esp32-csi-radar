#include <WiFi.h>
#include <HTTPClient.h>
#include "esp_wifi.h"
#include "esp_netif.h"
#include "ping/ping_sock.h"
#include "lwip/inet.h"
#include "lwip/netdb.h"
#include <math.h>

// ===== Wi-Fi & Cloud Server Configuration (see secrets.example.h) =====
#include "secrets.h"

// ===== CSI Buffer =====
static constexpr int MAX_SUBCARRIERS = 64;
struct CsiFrame {
  int8_t raw[MAX_SUBCARRIERS * 2];
  int len;
  int8_t rssi;
  uint8_t sig_mode;
  uint8_t rate;
  uint8_t mcs;
  uint8_t cwb;
  uint8_t sgi;
  uint32_t ts;
  volatile bool ready;
};

static CsiFrame g_frame = {};
static portMUX_TYPE g_csi_mux = portMUX_INITIALIZER_UNLOCKED;

// ===== Telemetry Snapshot shared with HTTP Upload Task =====
struct TelemetrySnapshot {
  float score;
  float raw_score;
  int8_t rssi;
  uint32_t pkts;
  float hz;
  float phy_mbps;
  float amp[MAX_SUBCARRIERS];
  int n_sc;
  bool valid;
};

static TelemetrySnapshot g_snap = {};
static portMUX_TYPE g_snap_mux = portMUX_INITIALIZER_UNLOCKED;

// ===== Signal Processing State =====
static float g_baseline[MAX_SUBCARRIERS] = {0};
static bool g_baseline_init = false;
static float g_score_ema = 0.0f;
static volatile float g_threshold = 7.5f;
static uint32_t g_pkt_count = 0;
static uint32_t g_hz_last_ms = 0;
static uint32_t g_hz_last_pkts = 0;
static float g_pkt_hz = 0.0f;

static inline bool isActiveSubcarrier(int idx) {
  if (idx <= 5 || idx >= 59) return false;
  if (idx >= 27 && idx <= 37) return false;
  return true;
}

// Convert ESP32 Wi-Fi RX control metadata to real PHY link rate in Mbps
static float calcPhyMbps(uint8_t sig_mode, uint8_t rate, uint8_t mcs, uint8_t cwb, uint8_t sgi) {
  if (sig_mode == 1) { // 802.11n HT (1x1 spatial stream, MCS 0..7)
    static const float ht20_lgi[8] = {6.5f, 13.0f, 19.5f, 26.0f, 39.0f, 52.0f, 58.5f, 65.0f};
    static const float ht20_sgi[8] = {7.2f, 14.4f, 21.7f, 28.9f, 43.3f, 57.8f, 65.0f, 72.2f};
    static const float ht40_lgi[8] = {13.5f, 27.0f, 40.5f, 54.0f, 81.0f, 108.0f, 121.5f, 135.0f};
    static const float ht40_sgi[8] = {15.0f, 30.0f, 45.0f, 60.0f, 90.0f, 120.0f, 135.0f, 150.0f};
    uint8_t idx = mcs & 0x07;
    if (cwb) return sgi ? ht40_sgi[idx] : ht40_lgi[idx];
    return sgi ? ht20_sgi[idx] : ht20_lgi[idx];
  }
  // 802.11b/g legacy rates
  switch (rate) {
    case 0x00: return 1.0f;
    case 0x01: return 2.0f;
    case 0x02: return 5.5f;
    case 0x03: return 11.0f;
    case 0x0B: return 6.0f;
    case 0x0F: return 9.0f;
    case 0x0A: return 12.0f;
    case 0x0E: return 18.0f;
    case 0x09: return 24.0f;
    case 0x0D: return 36.0f;
    case 0x08: return 48.0f;
    case 0x0C: return 54.0f;
    default:   return 0.0f;
  }
}

static void IRAM_ATTR wifi_csi_rx_cb(void* ctx, wifi_csi_info_t* info) {
  if (!info || !info->buf || info->len < 128) return;

  portENTER_CRITICAL_ISR(&g_csi_mux);
  int copy_len = info->len > (MAX_SUBCARRIERS * 2) ? (MAX_SUBCARRIERS * 2) : info->len;
  memcpy(g_frame.raw, info->buf, copy_len);
  g_frame.len = copy_len;
  g_frame.rssi = info->rx_ctrl.rssi;
  g_frame.sig_mode = info->rx_ctrl.sig_mode;
  g_frame.rate = info->rx_ctrl.rate;
  g_frame.mcs = info->rx_ctrl.mcs;
  g_frame.cwb = info->rx_ctrl.cwb;
  g_frame.sgi = info->rx_ctrl.sgi;
  g_frame.ts = millis();
  g_frame.ready = true;
  g_pkt_count++;
  portEXIT_CRITICAL_ISR(&g_csi_mux);
}

static void startRouterPing() {
  IPAddress gw = WiFi.gatewayIP();
  ip_addr_t target_addr;
  memset(&target_addr, 0, sizeof(target_addr));
  target_addr.type = IPADDR_TYPE_V4;
  target_addr.u_addr.ip4.addr = (uint32_t)gw;

  esp_ping_config_t ping_config = ESP_PING_DEFAULT_CONFIG();
  ping_config.target_addr = target_addr;
  ping_config.count = 0;
  ping_config.interval_ms = 40; // 25 Hz
  ping_config.timeout_ms = 1000;
  ping_config.data_size = 32;

  esp_ping_callbacks_t cbs = {};
  esp_ping_handle_t ping_handle = nullptr;
  esp_err_t err = esp_ping_new_session(&ping_config, &cbs, &ping_handle);
  if (err == ESP_OK && ping_handle) {
    esp_ping_start(ping_handle);
    Serial.printf("INFO,Ping started -> %s (25Hz)\n", gw.toString().c_str());
  }
}

static void initCsi() {
  ESP_ERROR_CHECK(esp_wifi_set_promiscuous(false));

  wifi_csi_config_t csi_config = {};
  csi_config.lltf_en = true;
  csi_config.htltf_en = true;
  csi_config.stbc_htltf2_en = true;
  csi_config.ltf_merge_en = true;
  csi_config.channel_filter_en = true;
  csi_config.manu_scale = false;
  csi_config.shift = 0;

  ESP_ERROR_CHECK(esp_wifi_set_csi_config(&csi_config));
  ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(wifi_csi_rx_cb, nullptr));
  ESP_ERROR_CHECK(esp_wifi_set_csi(true));
  Serial.println("INFO,CSI_READY");
}

static void setStatusLed(bool motion) {
#ifdef RGB_BUILTIN
  if (motion) {
    neopixelWrite(RGB_BUILTIN, 45, 0, 0);
  } else {
    neopixelWrite(RGB_BUILTIN, 0, 20, 10);
  }
#endif
}

// Background task that pushes CSI telemetry to cloud server over Wi-Fi (~4 Hz)
static void cloudUploadTask(void* pvParameters) {
  HTTPClient http;
  http.setReuse(true);
  http.setTimeout(2500);

  String json;
  json.reserve(900);

  while (true) {
    vTaskDelay(pdMS_TO_TICKS(240));

    if (WiFi.status() != WL_CONNECTED) {
      continue;
    }

    TelemetrySnapshot snap;
    portENTER_CRITICAL(&g_snap_mux);
    snap = g_snap;
    portEXIT_CRITICAL(&g_snap_mux);

    if (!snap.valid) continue;

    json = "{\"device\":\"ESP32-S3\",\"mac\":\"";
    json += WiFi.macAddress();
    json += "\",\"ssid\":\"";
    json += WIFI_SSID;
    json += "\",\"ip\":\"";
    json += WiFi.localIP().toString();
    json += "\",\"gw\":\"";
    json += WiFi.gatewayIP().toString();
    json += "\",\"channel\":";
    json += String(WiFi.channel());
    json += ",\"rssi\":";
    json += String((int)snap.rssi);
    json += ",\"uptime_s\":";
    json += String(millis() / 1000);
    json += ",\"free_heap\":";
    json += String(ESP.getFreeHeap());
    json += ",\"pkts\":";
    json += String(snap.pkts);
    json += ",\"hz\":";
    json += String(snap.hz, 1);
    json += ",\"phy_mbps\":";
    json += String(snap.phy_mbps, 1);
    json += ",\"score\":";
    json += String(snap.score, 2);
    json += ",\"raw\":";
    json += String(snap.raw_score, 2);
    json += ",\"amp\":[";
    for (int i = 0; i < snap.n_sc; i++) {
      if (i > 0) json += ",";
      json += String(snap.amp[i], 1);
    }
    json += "]}";

    http.begin(SERVER_URL);
    http.addHeader("Content-Type", "application/json");
    int code = http.POST(json);
    if (code == 200) {
      String resp = http.getString();
      int idx = resp.indexOf("\"threshold\":");
      if (idx >= 0) {
        float t = resp.substring(idx + 12).toFloat();
        if (t >= 1.0f && t <= 50.0f) {
          g_threshold = t;
        }
      }
    } else {
      Serial.printf("WARN,HTTP POST failed: %d\n", code);
      http.end();
    }
  }
}

void setup() {
  Serial.begin(115200);
  delay(800);
  Serial.println("\nINFO,ESP32-S3 Cloud Wi-Fi CSI Radar Starting...");

#ifdef RGB_BUILTIN
  neopixelWrite(RGB_BUILTIN, 0, 0, 30);
#endif

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  Serial.printf("INFO,Connecting to Wi-Fi: %s\n", WIFI_SSID);
  int tries = 0;
  while (WiFi.status() != WL_CONNECTED) {
    delay(300);
    Serial.print(".");
    if (++tries > 60) {
      Serial.println("\nERR,Wi-Fi connect timeout, retrying...");
      WiFi.disconnect();
      WiFi.begin(WIFI_SSID, WIFI_PASS);
      tries = 0;
    }
  }

  Serial.printf("\nINFO,WIFI_CONNECTED,%s,%s,CH=%d,RSSI=%d\n",
                WiFi.localIP().toString().c_str(),
                WiFi.gatewayIP().toString().c_str(),
                WiFi.channel(),
                WiFi.RSSI());

  initCsi();
  startRouterPing();
  setStatusLed(false);
  g_hz_last_ms = millis();

  // Start HTTP upload task pinned to Core 0 (loop runs on Core 1)
  xTaskCreatePinnedToCore(cloudUploadTask, "cloud_upload", 8192, nullptr, 1, nullptr, 0);
  Serial.printf("INFO,Cloud push target -> %s\n", SERVER_URL);
}

void loop() {
  CsiFrame local;
  bool has_frame = false;

  portENTER_CRITICAL(&g_csi_mux);
  if (g_frame.ready) {
    memcpy(&local, &g_frame, sizeof(CsiFrame));
    g_frame.ready = false;
    has_frame = true;
  }
  uint32_t pkts_now = g_pkt_count;
  portEXIT_CRITICAL(&g_csi_mux);

  if (!has_frame) {
    delay(5);
    return;
  }

  uint32_t now = millis();
  if (now - g_hz_last_ms >= 1000) {
    float dt_s = (now - g_hz_last_ms) / 1000.0f;
    g_pkt_hz = (pkts_now - g_hz_last_pkts) / dt_s;
    g_hz_last_ms = now;
    g_hz_last_pkts = pkts_now;
  }

  int n_sc = local.len / 2;
  if (n_sc > MAX_SUBCARRIERS) n_sc = MAX_SUBCARRIERS;

  float amp[MAX_SUBCARRIERS];
  float mean_amp = 0.0f;
  int active_cnt = 0;

  for (int i = 0; i < n_sc; i++) {
    float im = (float)local.raw[2 * i];
    float re = (float)local.raw[2 * i + 1];
    amp[i] = sqrtf(im * im + re * re);
    if (isActiveSubcarrier(i)) {
      mean_amp += amp[i];
      active_cnt++;
    }
  }

  if (active_cnt == 0 || mean_amp < 1.0f) return;
  mean_amp /= (float)active_cnt;

  float diff_sum = 0.0f;
  for (int i = 0; i < n_sc; i++) {
    float norm = amp[i] / mean_amp;
    if (!g_baseline_init) {
      g_baseline[i] = norm;
    } else if (isActiveSubcarrier(i)) {
      float d = fabsf(norm - g_baseline[i]);
      diff_sum += d;
      g_baseline[i] = g_baseline[i] * 0.92f + norm * 0.08f;
    }
  }
  g_baseline_init = true;

  float instant_score = (diff_sum / (float)active_cnt) * 100.0f;
  g_score_ema = g_score_ema * 0.65f + instant_score * 0.35f;
  setStatusLed(g_score_ema > g_threshold);

  float phy_mbps = calcPhyMbps(local.sig_mode, local.rate, local.mcs, local.cwb, local.sgi);

  portENTER_CRITICAL(&g_snap_mux);
  g_snap.score = g_score_ema;
  g_snap.raw_score = instant_score;
  g_snap.rssi = local.rssi;
  g_snap.pkts = pkts_now;
  g_snap.hz = g_pkt_hz;
  if (phy_mbps > 0.0f) g_snap.phy_mbps = phy_mbps;
  g_snap.n_sc = n_sc;
  memcpy(g_snap.amp, amp, sizeof(float) * n_sc);
  g_snap.valid = true;
  portEXIT_CRITICAL(&g_snap_mux);
}
