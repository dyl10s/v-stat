#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <esp_sleep.h>
#include <driver/gpio.h>
#include <mbedtls/sha256.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <Preferences.h>

#include <cmath>
#include <cstdint>
#include <cstring>

#include "secrets.h"

#ifndef NODE_NAME
#define NODE_NAME "vstat-node-1"
#endif

namespace {

constexpr uint8_t PIN_I2C_SDA = 8;
constexpr uint8_t PIN_I2C_SCL = 9;
constexpr uint8_t PIN_DALLAS = 5;
constexpr uint8_t PIN_BATT_ADC = 1;
constexpr uint8_t PIN_LED = 48;
constexpr float IMU_Z_SIGN = -1.0f;

constexpr uint8_t LSM6DS3_ADDR_PRIMARY = 0x6A;
constexpr uint8_t LSM6DS3_ADDR_ALT = 0x6B;
constexpr uint8_t REG_WHO_AM_I = 0x0F;
constexpr uint8_t REG_CTRL1_XL = 0x10;
constexpr uint8_t REG_CTRL2_G = 0x11;
constexpr uint8_t REG_CTRL3_C = 0x12;
constexpr uint8_t REG_CTRL6_C = 0x15;
constexpr uint8_t REG_OUTX_L_XL = 0x28;

constexpr uint8_t WIFI_CHANNEL = 6;
constexpr uint32_t DEFAULT_SLEEP_SECONDS = 10;
constexpr uint32_t MIN_SLEEP_SECONDS = 10;
constexpr uint32_t MAX_SLEEP_SECONDS = 86400;
constexpr uint32_t SEND_TIMEOUT_MS = 1000;
constexpr uint32_t LISTEN_TIMEOUT_MS = 250;
constexpr const char *PREF_NAMESPACE = "vstat";
constexpr const char *PREF_KEY_SLEEP = "sleep_s";

const uint8_t GATEWAY_MAC[6] = {0x98, 0x88, 0xE0, 0x71, 0x14, 0xC8};

struct ImuReading {
  float x = NAN;
  float y = NAN;
  float z = NAN;
};

uint32_t xxtea_key[8];
uint8_t lsm6ds_addr = LSM6DS3_ADDR_PRIMARY;
uint8_t lsm6ds_who = 0;
bool lsm6ds_found = false;
uint8_t dallas_devices = 0;
uint8_t dallas_ds18 = 0;
uint32_t sleep_seconds = DEFAULT_SLEEP_SECONDS;
volatile bool send_done = false;
volatile esp_now_send_status_t send_status = ESP_NOW_SEND_FAIL;
volatile bool config_received = false;
volatile uint32_t config_interval = 0;

void i2c_write(uint8_t reg, uint8_t value) {
  Wire.beginTransmission(lsm6ds_addr);
  Wire.write(reg);
  Wire.write(value);
  Wire.endTransmission();
}

bool i2c_read(uint8_t reg, uint8_t *buffer, size_t length) {
  Wire.beginTransmission(lsm6ds_addr);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0)
    return false;
  if (Wire.requestFrom(lsm6ds_addr, length) != length)
    return false;
  for (size_t i = 0; i < length; i++)
    buffer[i] = Wire.read();
  return true;
}

void init_xxtea_key() {
  uint8_t digest[32] = {};
  mbedtls_sha256(reinterpret_cast<const unsigned char *>(VSTAT_ESPNOW_KEY),
                 strlen(VSTAT_ESPNOW_KEY), digest, 0);
  for (size_t i = 0; i < 8; i++) {
    xxtea_key[i] = static_cast<uint32_t>(digest[i * 4]) |
                   (static_cast<uint32_t>(digest[i * 4 + 1]) << 8) |
                   (static_cast<uint32_t>(digest[i * 4 + 2]) << 16) |
                   (static_cast<uint32_t>(digest[i * 4 + 3]) << 24);
  }
}

void xxtea_encrypt(uint32_t *v, size_t n, const uint32_t *k) {
  static constexpr uint32_t DELTA = 0x9e3779b9;
  if (n == 0)
    return;
  uint32_t z, y, sum, e;
  size_t p;
  size_t q = 6 + 52 / n;
  sum = 0;
  z = v[n - 1];
#define MX ((((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ ((sum ^ y) + (k[(p ^ e) & 7] ^ z)))
  while (q-- != 0) {
    sum += DELTA;
    e = sum >> 2;
    for (p = 0; p != n - 1; p++) {
      y = v[p + 1];
      z = v[p] += MX;
    }
    y = v[0];
    z = v[n - 1] += MX;
  }
#undef MX
}

void xxtea_decrypt(uint32_t *v, size_t n, const uint32_t *k) {
  static constexpr uint32_t DELTA = 0x9e3779b9;
  if (n == 0)
    return;
  uint32_t z, y, sum, e;
  size_t p;
  size_t q = 6 + 52 / n;
  sum = q * DELTA;
  y = v[0];
#define MX ((((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ ((sum ^ y) + (k[(p ^ e) & 7] ^ z)))
  while (q-- != 0) {
    e = sum >> 2;
    for (p = n - 1; p != 0; p--) {
      z = v[p - 1];
      y = v[p] -= MX;
    }
    z = v[n - 1];
    y = v[0] -= MX;
    sum -= DELTA;
  }
#undef MX
}

void load_sleep_seconds() {
  Preferences prefs;
  if (!prefs.begin(PREF_NAMESPACE, true))
    return;
  uint32_t saved = prefs.getUInt(PREF_KEY_SLEEP, DEFAULT_SLEEP_SECONDS);
  prefs.end();
  if (saved >= MIN_SLEEP_SECONDS && saved <= MAX_SLEEP_SECONDS)
    sleep_seconds = saved;
}

void save_sleep_seconds() {
  Preferences prefs;
  if (!prefs.begin(PREF_NAMESPACE, false))
    return;
  prefs.putUInt(PREF_KEY_SLEEP, sleep_seconds);
  prefs.end();
}

ImuReading read_imu() {
  ImuReading reading{};
  pinMode(PIN_I2C_SDA, INPUT_PULLUP);
  pinMode(PIN_I2C_SCL, INPUT_PULLUP);
  Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL, 100000);
  Wire.setTimeOut(50);

  Serial.println("I2C scan:");
  for (uint8_t addr = 0x08; addr < 0x78; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0)
      Serial.printf("  found 0x%02X\n", addr);
  }

  uint8_t who = 0;
  lsm6ds_addr = LSM6DS3_ADDR_PRIMARY;
  bool found = i2c_read(REG_WHO_AM_I, &who, 1) && who != 0x00 && who != 0xFF;
  if (!found) {
    lsm6ds_addr = LSM6DS3_ADDR_ALT;
    found = i2c_read(REG_WHO_AM_I, &who, 1) && who != 0x00 && who != 0xFF;
  }
  lsm6ds_who = who;
  lsm6ds_found = found;
  Serial.printf("IMU addr=0x%02X who=0x%02X found=%d\n", lsm6ds_addr, who, found ? 1 : 0);
  if (!found)
    return reading;

  // Auto-increment + block data update.
  i2c_write(REG_CTRL3_C, 0x44);
  // Accelerometer low-power mode (XL_HM_MODE = 1).
  i2c_write(REG_CTRL6_C, 0x10);
  // Gyroscope off.
  i2c_write(REG_CTRL2_G, 0x00);
  // Accelerometer 26 Hz, +/-2 g.
  i2c_write(REG_CTRL1_XL, 0x20);
  delay(60);

  uint8_t raw[6] = {};
  if (!i2c_read(REG_OUTX_L_XL, raw, sizeof(raw))) {
    i2c_write(REG_CTRL1_XL, 0x00);
    return reading;
  }
  auto axis = [](const uint8_t *p) -> float {
    int16_t value = static_cast<int16_t>(p[0] | (static_cast<uint16_t>(p[1]) << 8));
    return value * 0.061e-3f;
  };
  reading.x = axis(&raw[0]);
  reading.y = axis(&raw[2]);
  reading.z = IMU_Z_SIGN * axis(&raw[4]);

  // Power the IMU accelerometer down before deep sleep.
  i2c_write(REG_CTRL1_XL, 0x00);
  return reading;
}

float read_wine_temp(OneWire &one_wire, DallasTemperature &dallas) {
  dallas.requestTemperatures();
  float temp = dallas.getTempCByIndex(0);
  if (temp <= -100.0f || !std::isfinite(temp))
    return NAN;
  return temp;
}

float read_battery_voltage() {
  analogSetPinAttenuation(PIN_BATT_ADC, ADC_11db);
  uint32_t total = 0;
  for (int i = 0; i < 8; i++) {
    total += analogReadMilliVolts(PIN_BATT_ADC);
    delay(2);
  }
  float pin_volts = (total / 8.0f) / 1000.0f;
  return pin_volts * 2.0f;
}

float battery_percent(float battery_volts) {
  struct Point {
    float voltage;
    float percent;
  };
  static constexpr Point curve[] = {
      {3.60f, 0.0f},   {3.70f, 15.0f}, {3.80f, 45.0f}, {3.90f, 62.0f},
      {4.00f, 78.0f},  {4.10f, 90.0f}, {4.20f, 100.0f},
  };
  if (!std::isfinite(battery_volts))
    return NAN;
  if (battery_volts <= curve[0].voltage)
    return 0.0f;
  const size_t count = sizeof(curve) / sizeof(curve[0]);
  if (battery_volts >= curve[count - 1].voltage)
    return 100.0f;
  for (size_t i = 1; i < count; i++) {
    if (battery_volts <= curve[i].voltage) {
      float span_v = curve[i].voltage - curve[i - 1].voltage;
      float span_p = curve[i].percent - curve[i - 1].percent;
      float ratio = (battery_volts - curve[i - 1].voltage) / span_v;
      return curve[i - 1].percent + ratio * span_p;
    }
  }
  return 100.0f;
}

void on_espnow_sent(const esp_now_send_info_t *info, esp_now_send_status_t status) {
  (void) info;
  send_status = status;
  send_done = true;
}

void on_espnow_recv(const esp_now_recv_info_t *info, const uint8_t *data, int length) {
  if (info == nullptr || data == nullptr || length != 16)
    return;
  if (memcmp(info->src_addr, GATEWAY_MAC, 6) != 0)
    return;
  uint32_t words[4] = {};
  memcpy(words, data, sizeof(words));
  xxtea_decrypt(words, 4, xxtea_key);
  if (memcmp(&words[0], "VCFG", 4) != 0)
    return;
  uint32_t interval = words[1];
  if (interval < MIN_SLEEP_SECONDS || interval > MAX_SLEEP_SECONDS)
    return;
  config_interval = interval;
  config_received = true;
}

bool init_espnow() {
  WiFi.mode(WIFI_STA);
  delay(100);
  esp_wifi_set_channel(WIFI_CHANNEL, WIFI_SECOND_CHAN_NONE);
  if (esp_now_init() != ESP_OK)
    return false;
  esp_wifi_set_channel(WIFI_CHANNEL, WIFI_SECOND_CHAN_NONE);
  esp_wifi_set_ps(WIFI_PS_NONE);
  esp_now_register_send_cb(on_espnow_sent);
  esp_now_register_recv_cb(on_espnow_recv);

  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, GATEWAY_MAC, 6);
  peer.channel = WIFI_CHANNEL;
  peer.encrypt = false;
  peer.ifidx = WIFI_IF_STA;
  return esp_now_add_peer(&peer) == ESP_OK;
}

size_t build_packet(uint8_t *packet, const ImuReading &imu, float wine_temp,
                    float batt_v, float batt_pct) {
  size_t pos = 0;
  packet[pos++] = 0x53;  // MAGIC_NUMBER 0x4553, little-endian
  packet[pos++] = 0x45;
  const char *name = NODE_NAME;
  uint8_t name_len = static_cast<uint8_t>(strlen(name));
  packet[pos++] = name_len;
  memcpy(&packet[pos], name, name_len);
  pos += name_len;
  while (pos % 4 != 0)
    packet[pos++] = 0;

  size_t data_start = pos;
  packet[pos++] = 1;  // DATA_KEY
  auto add_sensor = [&](const char *id, float value) {
    packet[pos++] = 2;  // SENSOR_KEY
    memcpy(&packet[pos], &value, sizeof(value));
    pos += 4;
    uint8_t len = static_cast<uint8_t>(strlen(id));
    packet[pos++] = len;
    memcpy(&packet[pos], id, len);
    pos += len;
  };

  add_sensor("accel_x", imu.x);
  add_sensor("accel_y", imu.y);
  add_sensor("accel_z", imu.z);
  add_sensor("wine_temp", wine_temp);
  add_sensor("batt_v", batt_v);
  add_sensor("batt_pct", batt_pct);
  add_sensor("report_interval", static_cast<float>(sleep_seconds));

  while (pos % 4 != 0)
    packet[pos++] = 0;

  size_t data_len = pos - data_start;
  xxtea_encrypt(reinterpret_cast<uint32_t *>(&packet[data_start]), data_len / 4, xxtea_key);
  return pos;
}

void go_to_sleep() {
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, LOW);
  gpio_hold_en(GPIO_NUM_48);
  gpio_deep_sleep_hold_en();
  Serial.flush();
  esp_sleep_enable_timer_wakeup(static_cast<uint64_t>(sleep_seconds) * 1000000ULL);
  esp_deep_sleep_start();
}

}  // namespace

void setup() {
  Serial.begin(115200);
  gpio_deep_sleep_hold_dis();
  gpio_hold_dis(GPIO_NUM_48);
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, LOW);

  init_xxtea_key();
  load_sleep_seconds();

  OneWire one_wire(PIN_DALLAS);
  DallasTemperature dallas(&one_wire);
  for (uint8_t attempt = 0; attempt < 3; attempt++) {
    if (attempt > 0)
      delay(200);
    dallas.begin();
    if (dallas.getDeviceCount() > 0)
      break;
  }
  dallas.setResolution(10);
  dallas_devices = dallas.getDeviceCount();
  dallas_ds18 = dallas.getDS18Count();
#ifdef VSTAT_DEBUG
  Serial.printf("DS18B20 devices=%u ds18=%u\n", dallas_devices, dallas_ds18);
  for (uint8_t i = 0; i < dallas_devices; i++) {
    DeviceAddress addr = {};
    if (dallas.getAddress(addr, i)) {
      Serial.printf("  ROM %02X%02X%02X%02X%02X%02X%02X%02X\n", addr[0], addr[1], addr[2], addr[3],
                    addr[4], addr[5], addr[6], addr[7]);
    }
  }
#endif

  ImuReading imu = read_imu();
  float wine_temp = read_wine_temp(one_wire, dallas);
  float batt_v = read_battery_voltage();
  float batt_pct = battery_percent(batt_v);

  if (!init_espnow()) {
    Serial.println("ESP-NOW init failed");
    go_to_sleep();
  }

  uint8_t packet[250] = {};
  size_t packet_len = build_packet(packet, imu, wine_temp, batt_v, batt_pct);
  send_done = false;
  config_received = false;
  esp_now_send(GATEWAY_MAC, packet, packet_len);

  uint32_t started = millis();
  while (!send_done && millis() - started < SEND_TIMEOUT_MS)
    delay(5);

  uint32_t listen_started = millis();
  while (!config_received && millis() - listen_started < LISTEN_TIMEOUT_MS)
    delay(2);
  if (config_received && config_interval != sleep_seconds) {
    sleep_seconds = config_interval;
    save_sleep_seconds();
  }

  Serial.printf("sent=%s status=%d name=%s interval=%us imu=%.4f,%.4f,%.4f temp=%.2f batt=%.2f/%.0f%%\n",
                send_done ? "yes" : "no", static_cast<int>(send_status), NODE_NAME,
                (unsigned) sleep_seconds, imu.x, imu.y, imu.z, wine_temp, batt_v, batt_pct);
#ifdef VSTAT_DEBUG
  for (int i = 0; i < 8; i++) {
    Serial.printf("debug hold %d: interval=%us IMU addr=0x%02X who=0x%02X found=%d DS18B20 devices=%u ds18=%u temp=%.2f\n",
                  i, (unsigned) sleep_seconds, lsm6ds_addr, lsm6ds_who, lsm6ds_found ? 1 : 0,
                  dallas_devices, dallas_ds18, wine_temp);
    Serial.flush();
    delay(1000);
  }
#endif
  go_to_sleep();
}

void loop() {}
