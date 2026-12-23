#include "vstat_dynamic.h"

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstring>

#include "esphome/components/xxtea/xxtea.h"
#include "esphome/core/hal.h"
#include "esphome/core/log.h"

#if defined(USE_ESP32)
#include "esp_err.h"
#include "nvs.h"
#endif

namespace esphome::vstat_dynamic {

static const char *const TAG = "vstat_dynamic";

static constexpr uint16_t MAGIC_NUMBER = 0x4553;
static constexpr uint8_t KEY_ZERO_FILL = 0;
static constexpr uint8_t KEY_DATA = 1;
static constexpr uint8_t KEY_SENSOR = 2;
static constexpr uint8_t KEY_BINARY_SENSOR = 3;
static constexpr uint8_t KEY_PING = 4;
static constexpr uint8_t KEY_ROLLING_CODE = 5;
static constexpr size_t MAX_QUEUED_POSTS = 128;
static constexpr const char *NVS_NAMESPACE = "vstat";
static constexpr const char *NVS_KEY_WEBHOOK_URL = "webhook_url";
static constexpr const char *NVS_KEY_NODE_INTERVALS = "node_intervals";
static constexpr uint32_t MIN_REPORT_INTERVAL_S = 10;
static constexpr uint32_t MAX_REPORT_INTERVAL_S = 86400;

static std::string load_saved_webhook_url() {
#if defined(USE_ESP32)
  nvs_handle_t handle;
  if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &handle) != ESP_OK)
    return "";
  size_t length = 0;
  if (nvs_get_str(handle, NVS_KEY_WEBHOOK_URL, nullptr, &length) != ESP_OK) {
    nvs_close(handle);
    return "";
  }
  std::string value(length, '\0');
  if (nvs_get_str(handle, NVS_KEY_WEBHOOK_URL, value.data(), &length) != ESP_OK) {
    nvs_close(handle);
    return "";
  }
  nvs_close(handle);
  while (!value.empty() && value.back() == '\0')
    value.pop_back();
  return value;
#else
  return "";
#endif
}

static void save_webhook_url(const std::string &url) {
#if defined(USE_ESP32)
  nvs_handle_t handle;
  if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &handle) != ESP_OK)
    return;
  nvs_set_str(handle, NVS_KEY_WEBHOOK_URL, url.c_str());
  nvs_commit(handle);
  nvs_close(handle);
#endif
}

static std::string load_nvs_string(const char *key) {
#if defined(USE_ESP32)
  nvs_handle_t handle;
  if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &handle) != ESP_OK)
    return "";
  size_t length = 0;
  if (nvs_get_str(handle, key, nullptr, &length) != ESP_OK) {
    nvs_close(handle);
    return "";
  }
  std::string value(length, '\0');
  if (nvs_get_str(handle, key, value.data(), &length) != ESP_OK) {
    nvs_close(handle);
    return "";
  }
  nvs_close(handle);
  while (!value.empty() && value.back() == '\0')
    value.pop_back();
  return value;
#else
  return "";
#endif
}

static void save_nvs_string(const char *key, const std::string &value) {
#if defined(USE_ESP32)
  nvs_handle_t handle;
  if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &handle) != ESP_OK)
    return;
  nvs_set_str(handle, key, value.c_str());
  nvs_commit(handle);
  nvs_close(handle);
#endif
}

static bool valid_node_name(const std::string &name) {
  if (name.empty() || name.size() > 64)
    return false;
  for (char c : name) {
    if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-' || c == '_'))
      return false;
  }
  return true;
}

static uint32_t parse_interval_seconds(const std::string &text) {
  if (text.empty() || text.size() > 6)
    return 0;
  uint32_t value = 0;
  for (char c : text) {
    if (c < '0' || c > '9')
      return 0;
    value = value * 10 + static_cast<uint32_t>(c - '0');
  }
  if (value < MIN_REPORT_INTERVAL_S || value > MAX_REPORT_INTERVAL_S)
    return 0;
  return value;
}

static std::vector<std::string> split_string(const std::string &input, char delim) {
  std::vector<std::string> parts;
  size_t start = 0;
  while (start <= input.size()) {
    auto pos = input.find(delim, start);
    if (pos == std::string::npos)
      pos = input.size();
    if (pos > start)
      parts.push_back(input.substr(start, pos - start));
    start = pos + 1;
  }
  return parts;
}

static std::string join_string(const std::vector<std::string> &parts, char delim) {
  std::string out;
  for (size_t i = 0; i < parts.size(); i++) {
    if (i != 0)
      out.push_back(delim);
    out += parts[i];
  }
  return out;
}

static std::map<std::string, uint32_t> parse_interval_map(const std::string &text) {
  std::map<std::string, uint32_t> result;
  for (const auto &token : split_string(text, ',')) {
    auto eq = token.find('=');
    if (eq == std::string::npos)
      continue;
    std::string node = token.substr(0, eq);
    if (!valid_node_name(node))
      continue;
    uint32_t seconds = parse_interval_seconds(token.substr(eq + 1));
    if (seconds == 0)
      continue;
    result[node] = seconds;
  }
  return result;
}

static std::string format_interval_map(const std::map<std::string, uint32_t> &intervals) {
  std::vector<std::string> parts;
  parts.reserve(intervals.size());
  char buf[80];
  for (const auto &kv : intervals) {
    snprintf(buf, sizeof(buf), "%s=%u", kv.first.c_str(), (unsigned) kv.second);
    parts.emplace_back(buf);
  }
  return join_string(parts, ',');
}

static int hex_nibble(char c) {
  if (c >= '0' && c <= '9')
    return c - '0';
  if (c >= 'a' && c <= 'f')
    return c - 'a' + 10;
  if (c >= 'A' && c <= 'F')
    return c - 'A' + 10;
  return -1;
}

void VStatDynamic::set_encryption_key_hex(const std::string &hex) {
  std::array<uint8_t, 32> bytes{};
  for (size_t i = 0; i < 32 && i * 2 + 1 < hex.size(); i++) {
    int hi = hex_nibble(hex[i * 2]);
    int lo = hex_nibble(hex[i * 2 + 1]);
    bytes[i] = static_cast<uint8_t>((hi < 0 ? 0 : hi) << 4 | (lo < 0 ? 0 : lo));
  }
  for (size_t i = 0; i < 8; i++) {
    this->encryption_key_[i] = static_cast<uint32_t>(bytes[i * 4]) |
                               (static_cast<uint32_t>(bytes[i * 4 + 1]) << 8) |
                               (static_cast<uint32_t>(bytes[i * 4 + 2]) << 16) |
                               (static_cast<uint32_t>(bytes[i * 4 + 3]) << 24);
  }
}

std::string VStatDynamic::slugify_(const std::string &input) {
  std::string out;
  bool last_underscore = false;
  for (char c : input) {
    if ((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9')) {
      out.push_back(c);
      last_underscore = false;
    } else if (c >= 'A' && c <= 'Z') {
      out.push_back(static_cast<char>(c - 'A' + 'a'));
      last_underscore = false;
    } else if (!out.empty() && !last_underscore) {
      out.push_back('_');
      last_underscore = true;
    }
  }
  while (!out.empty() && out.back() == '_')
    out.pop_back();
  return out;
}

std::string VStatDynamic::friendly_name_(const std::string &node_name, const std::string &suffix) {
  std::string out;
  bool cap = true;
  for (char c : node_name) {
    if (c == '-' || c == '_') {
      if (!out.empty() && out.back() != ' ')
        out.push_back(' ');
      cap = true;
    } else if (cap) {
      if (c >= 'a' && c <= 'z')
        out.push_back(static_cast<char>(c - 'a' + 'A'));
      else
        out.push_back(c);
      cap = false;
    } else {
      out.push_back(c);
    }
  }
  if (out.rfind("Vstat", 0) == 0)
    out.replace(0, 5, "V-Stat");
  if (!suffix.empty()) {
    out.push_back(' ');
    out += suffix;
  }
  return out;
}

std::string VStatDynamic::json_escape_(const std::string &input) {
  std::string out;
  out.reserve(input.size() + 8);
  for (char c : input) {
    switch (c) {
      case '"':
        out += "\\\"";
        break;
      case '\\':
        out += "\\\\";
        break;
      case '\n':
        out += "\\n";
        break;
      case '\r':
        out += "\\r";
        break;
      case '\t':
        out += "\\t";
        break;
      default:
        out.push_back(c);
        break;
    }
  }
  return out;
}

std::string VStatDynamic::format_state_(float value, int decimals) {
  char buf[32];
  snprintf(buf, sizeof(buf), "%.*f", decimals, value);
  return std::string(buf);
}

std::string VStatDynamic::now_iso_() const {
  if (this->time_ == nullptr)
    return "";
  auto now = this->time_->utcnow();
  if (!now.is_valid())
    return "";
  return now.strftime("%Y-%m-%dT%H:%M:%SZ");
}

void VStatDynamic::setup() {
  if (this->espnow_ == nullptr) {
    ESP_LOGE(TAG, "ESP-NOW component not set");
    this->mark_failed();
    return;
  }
  if (this->http_ == nullptr) {
    ESP_LOGE(TAG, "http_request component not set");
    this->mark_failed();
    return;
  }
  std::string saved_url = load_saved_webhook_url();
  if (!saved_url.empty()) {
    auto saved_urls = split_string(saved_url, '|');
    if (!saved_urls.empty()) {
      ESP_LOGI(TAG, "Using saved webhook configuration");
      this->webhook_urls_ = std::move(saved_urls);
    }
  }
  std::string saved_intervals = load_nvs_string(NVS_KEY_NODE_INTERVALS);
  if (!saved_intervals.empty()) {
    this->node_report_intervals_ = parse_interval_map(saved_intervals);
    ESP_LOGI(TAG, "Loaded node report intervals: %s", saved_intervals.c_str());
  }
  this->espnow_->register_receive_handler(this);
  ESP_LOGI(TAG, "Dynamic V-Stat receiver ready");
}

void VStatDynamic::handle_config_udp(const std::vector<uint8_t> &data) {
  std::string msg(reinterpret_cast<const char *>(data.data()), data.size());
  while (!msg.empty() && (msg.back() == '\0' || msg.back() == '\n' || msg.back() == '\r'))
    msg.pop_back();
  if (msg.rfind("VSTAT2 ", 0) == 0) {
    auto intervals = parse_interval_map(msg.substr(7));
    if (intervals.empty() || intervals == this->node_report_intervals_)
      return;
    this->node_report_intervals_ = std::move(intervals);
    std::string formatted = format_interval_map(this->node_report_intervals_);
    save_nvs_string(NVS_KEY_NODE_INTERVALS, formatted);
    ESP_LOGI(TAG, "Node report intervals updated from Home Assistant: %s", formatted.c_str());
    return;
  }
  if (msg.rfind("VSTAT1 ", 0) != 0)
    return;
  std::string rest = msg.substr(7);
  auto sep = rest.rfind(' ');
  if (sep == std::string::npos)
    return;
  std::string urls_part = rest.substr(0, sep);
  std::string webhook_id = rest.substr(sep + 1);
  if (webhook_id.empty())
    return;
  for (char c : webhook_id) {
    bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '-';
    if (!ok)
      return;
  }

  std::vector<std::string> new_urls;
  for (std::string base : split_string(urls_part, '|')) {
    while (!base.empty() && base.back() == '/')
      base.pop_back();
    if (base.rfind("http://", 0) != 0 && base.rfind("https://", 0) != 0)
      continue;
    new_urls.push_back(base + "/api/webhook/" + webhook_id);
  }
  if (new_urls.empty())
    return;
  // Try HTTPS endpoints before plain HTTP: an unreachable LAN candidate can
  // stall the connector for the full timeout before falling back.
  std::stable_partition(new_urls.begin(), new_urls.end(),
                        [](const std::string &url) { return url.rfind("https://", 0) == 0; });
  if (new_urls == this->webhook_urls_)
    return;
  this->webhook_urls_ = std::move(new_urls);
  this->active_url_ = 0;
  save_webhook_url(join_string(this->webhook_urls_, '|'));
  ESP_LOGI(TAG, "Webhook configuration updated from Home Assistant (%u URL candidates)",
           (unsigned) this->webhook_urls_.size());
}

void VStatDynamic::dump_config() {
  ESP_LOGCONFIG(TAG, "V-Stat dynamic receiver:");
  for (const auto &url : this->webhook_urls_)
    ESP_LOGCONFIG(TAG, "  Webhook URL: %s", url.c_str());
  ESP_LOGCONFIG(TAG, "  SG calibration: offset=%.4f scale=%.4f tilt_ref=%.2f", this->sg_offset_, this->sg_scale_,
                this->tilt_ref_);
}

bool VStatDynamic::on_receive(const espnow::ESPNowRecvInfo &info, const uint8_t *data, uint16_t size) {
  if (data == nullptr || size < 4)
    return false;

  std::vector<uint8_t> buf(data, data + size);
  uint16_t magic = static_cast<uint16_t>(buf[0] | (buf[1] << 8));
  if (magic != MAGIC_NUMBER)
    return false;

  size_t pos = 2;
  uint8_t name_len = buf[pos++];
  if (name_len == 0 || pos + name_len > buf.size())
    return false;
  std::string node_name(reinterpret_cast<const char *>(&buf[pos]), name_len);
  pos += name_len;

  if (pos % 4 != 0)
    pos += 4 - (pos % 4);
  if (pos >= buf.size())
    return false;
  size_t enc_len = buf.size() - pos;
  if (enc_len % 4 != 0)
    return false;

  xxtea::decrypt(reinterpret_cast<uint32_t *>(&buf[pos]), enc_len / 4, this->encryption_key_.data());

  size_t p = pos;
  if (p >= buf.size())
    return false;
  uint8_t key = buf[p++];
  if (key == KEY_ROLLING_CODE) {
    if (p + 8 > buf.size())
      return false;
    p += 8;
  } else if (key != KEY_DATA) {
    return false;
  }

  std::map<std::string, float> sensors;
  while (p < buf.size()) {
    uint8_t tag = buf[p++];
    if (tag == KEY_ZERO_FILL)
      continue;
    if (tag == KEY_PING) {
      if (p + 4 > buf.size())
        break;
      p += 4;
      continue;
    }
    if (tag == KEY_BINARY_SENSOR) {
      if (p + 2 > buf.size())
        break;
      p += 1;
      uint8_t len = buf[p++];
      if (p + len > buf.size())
        break;
      p += len;
      continue;
    }
    if (tag != KEY_SENSOR)
      break;
    if (p + 5 > buf.size())
      break;
    uint32_t u = static_cast<uint32_t>(buf[p]) | (static_cast<uint32_t>(buf[p + 1]) << 8) |
                 (static_cast<uint32_t>(buf[p + 2]) << 16) | (static_cast<uint32_t>(buf[p + 3]) << 24);
    p += 4;
    float f;
    memcpy(&f, &u, sizeof(f));
    uint8_t len = buf[p++];
    if (len == 0 || p + len > buf.size())
      break;
    std::string sid(reinterpret_cast<const char *>(&buf[p]), len);
    p += len;
    sensors[sid] = f;
  }

  if (sensors.empty())
    return false;

  uint32_t target_interval = 0;
  auto desired = this->node_report_intervals_.find(node_name);
  if (desired != this->node_report_intervals_.end()) {
    target_interval = desired->second;
  } else {
    auto reported = sensors.find("report_interval");
    if (reported != sensors.end() && std::isfinite(reported->second) && reported->second >= MIN_REPORT_INTERVAL_S &&
        reported->second <= MAX_REPORT_INTERVAL_S) {
      target_interval = static_cast<uint32_t>(lroundf(reported->second));
    }
  }
  auto reported = sensors.find("report_interval");
  std::string reported_str = reported != sensors.end() ? format_state_(reported->second, 0) : "none";
  ESP_LOGD(TAG, "Packet from '%s': reported interval=%s, target=%u s", node_name.c_str(),
           reported_str.c_str(), (unsigned) target_interval);
  if (target_interval > 0) {
    this->send_report_interval_(info.src_addr, target_interval);
  }

  auto &state = this->nodes_[node_name];
  if (!state.seen_logged) {
    state.seen_logged = true;
    char mac_buf[18];
    snprintf(mac_buf, sizeof(mac_buf), "%02X:%02X:%02X:%02X:%02X:%02X", info.src_addr[0], info.src_addr[1],
             info.src_addr[2], info.src_addr[3], info.src_addr[4], info.src_addr[5]);
    state.mac = mac_buf;
    ESP_LOGI(TAG, "New V-Stat node '%s' from %s", node_name.c_str(), state.mac.c_str());
  } else {
    ESP_LOGD(TAG, "Packet from '%s' (%u bytes, %u sensors)", node_name.c_str(), size, (unsigned) sensors.size());
  }

  for (const auto &kv : sensors)
    state.values[kv.first] = kv.second;
  state.last_seen_iso = this->now_iso_();
  this->queue_node_update_(node_name, state);

  return false;
}

void VStatDynamic::loop() {
  this->send_next_post_();
}

void VStatDynamic::send_report_interval_(const uint8_t *peer, uint32_t seconds) {
  if (this->espnow_ == nullptr)
    return;
  std::array<uint32_t, 4> words{};
  words[0] = 0x47464356;  // "VCFG"
  words[1] = seconds;
  xxtea::encrypt(words.data(), words.size(), this->encryption_key_.data());
  esp_err_t err = this->espnow_->send(peer, reinterpret_cast<const uint8_t *>(words.data()), sizeof(words));
  if (err != ESP_OK) {
    ESP_LOGW(TAG, "Failed to send report interval to node: %s", esp_err_to_name(err));
  } else {
    ESP_LOGD(TAG, "Sent report interval %u s to node", (unsigned) seconds);
  }
}

void VStatDynamic::queue_node_update_(const std::string &node_name, NodeState &state) {
  std::string payload = this->build_node_payload_(node_name, state.mac, state.last_seen_iso, state.values);
  if (!payload.empty())
    this->queue_webhook_(payload);
}

std::string VStatDynamic::build_node_payload_(const std::string &node_name, const std::string &mac,
                                              const std::string &timestamp,
                                              const std::map<std::string, float> &values) {
  auto get_value = [&values](const char *id, float &out) -> bool {
    auto it = values.find(id);
    if (it == values.end() || std::isnan(it->second))
      return false;
    out = it->second;
    return true;
  };

  std::string body = "{\"type\":\"node\",\"node\":\"" + json_escape_(node_name) + "\",\"mac\":\"" +
                     json_escape_(mac) + "\",\"timestamp\":\"" + json_escape_(timestamp) + "\",\"sensors\":{";
  bool first = true;
  auto add_sensor = [&body, &first](const std::string &id, const std::string &name, const std::string &value,
                                    const std::vector<std::pair<std::string, std::string>> &attrs) {
    if (!first)
      body.push_back(',');
    first = false;
    body += "\"" + json_escape_(id) + "\":{\"state\":\"" + json_escape_(value) + "\",\"name\":\"" +
            json_escape_(name) + "\"";
    for (const auto &attr : attrs)
      body += ",\"" + json_escape_(attr.first) + "\":\"" + json_escape_(attr.second) + "\"";
    body.push_back('}');
  };

  float ax, ay, az;
  std::string tilt_state = "nan";
  std::string sg_state = "nan";
  if (get_value("accel_x", ax) && get_value("accel_y", ay) && get_value("accel_z", az)) {
    float tilt = atan2f(sqrtf(ay * ay + az * az), -ax) * 180.0f / 3.14159265358979323846f;
    tilt_state = format_state_(tilt, 2);
    float sg = sg_offset_ + sg_scale_ * (tilt - tilt_ref_);
    sg_state = format_state_(sg, 4);
  }
  add_sensor("tilt", "Tilt", tilt_state, {{"unit_of_measurement", "\u00b0"}, {"state_class", "measurement"}});
  add_sensor("specific_gravity", "Specific Gravity", sg_state, {{"state_class", "measurement"}});

  float temp;
  std::string temp_state = "nan";
  if (get_value("wine_temp", temp) || get_value("beer_temp", temp))
    temp_state = format_state_(temp, 2);
  add_sensor("wine_temperature", "Wine Temperature", temp_state,
             {{"unit_of_measurement", "\u00b0C"},
              {"device_class", "temperature"},
              {"state_class", "measurement"}});

  float batt_pct;
  std::string batt_pct_state = "nan";
  if (get_value("batt_pct", batt_pct))
    batt_pct_state = format_state_(batt_pct, 0);
  add_sensor("battery", "Battery", batt_pct_state,
             {{"unit_of_measurement", "%"}, {"device_class", "battery"}, {"state_class", "measurement"}});

  float batt_v;
  std::string batt_v_state = "nan";
  if (get_value("batt_v", batt_v))
    batt_v_state = format_state_(batt_v, 2);
  add_sensor("battery_voltage", "Battery Voltage", batt_v_state,
             {{"unit_of_measurement", "V"}, {"device_class", "voltage"}, {"state_class", "measurement"}});

  for (const auto &kv : values) {
    const std::string &id = kv.first;
    if (id == "accel_x" || id == "accel_y" || id == "accel_z" || id == "wine_temp" || id == "beer_temp" ||
        id == "batt_pct" || id == "batt_v" || id == "report_interval" || std::isnan(kv.second))
      continue;
    std::string id_slug = slugify_(id);
    if (id_slug.empty())
      continue;
    add_sensor(id_slug, friendly_name_(id, ""), format_state_(kv.second, 2), {});
  }

  if (!timestamp.empty()) {
    add_sensor("last_update", "Last Update", timestamp,
               {{"device_class", "timestamp"}, {"icon", "mdi:clock-outline"}});
  }

  body += "}}";
  return body;
}

void VStatDynamic::update() { this->queue_heartbeat_(); }

void VStatDynamic::queue_heartbeat_() {
  std::string iso = this->now_iso_();
  if (iso.empty()) {
    ESP_LOGW(TAG, "Skipping gateway heartbeat: time not synced yet");
    return;
  }
  this->queue_webhook_("{\"type\":\"heartbeat\",\"timestamp\":\"" + json_escape_(iso) + "\"}");
}

void VStatDynamic::queue_webhook_(const std::string &body) {
  if (this->posts_.size() >= MAX_QUEUED_POSTS) {
    ESP_LOGW(TAG, "Post queue full; dropping webhook update");
    return;
  }
  this->posts_.push_back(PostTask{body, 0});
}

void VStatDynamic::send_next_post_() {
  if (this->http_ == nullptr || this->webhook_urls_.empty())
    return;
  if (this->active_url_ >= this->webhook_urls_.size())
    this->active_url_ = 0;

  if (this->request_in_flight_) {
    auto progress = this->active_request_->poll();
    if (progress == http_request::HttpRequestProgress::HTTP_REQUEST_PROGRESS_PENDING)
      return;

    int status = this->active_request_->status_code;
    bool ok = progress == http_request::HttpRequestProgress::HTTP_REQUEST_PROGRESS_DONE &&
              status >= 200 && status < 300;
    this->active_request_->end();
    this->active_request_.reset();
    this->request_in_flight_ = false;

    if (ok) {
      ESP_LOGD(TAG, "Webhook POST -> %d", status);
      return;
    }

    ESP_LOGW(TAG, "Webhook POST failed (%s, HTTP %d)", this->webhook_urls_[this->active_url_].c_str(), status);
    this->active_task_.attempts++;
    if (this->active_task_.attempts < this->webhook_urls_.size()) {
      this->active_url_ = (this->active_url_ + 1) % this->webhook_urls_.size();
      this->posts_.push_front(std::move(this->active_task_));
    }
    return;
  }

  if (this->posts_.empty())
    return;
  PostTask task = std::move(this->posts_.front());
  this->posts_.pop_front();

  std::vector<http_request::Header> headers;
  headers.push_back(http_request::Header{"Content-Type", "application/json"});

  uint32_t timeout = this->http_->get_timeout();
  auto container = this->http_->begin(this->webhook_urls_[this->active_url_].c_str(), "POST",
                                       std::string(task.body), headers, {}, timeout);
  if (container == nullptr) {
    ESP_LOGW(TAG, "Webhook POST failed to start (%s)", this->webhook_urls_[this->active_url_].c_str());
    task.attempts++;
    if (task.attempts < this->webhook_urls_.size()) {
      this->active_url_ = (this->active_url_ + 1) % this->webhook_urls_.size();
      this->posts_.push_front(std::move(task));
    }
    return;
  }

  this->active_task_ = std::move(task);
  this->active_request_ = std::move(container);
  this->request_in_flight_ = true;
}

}  // namespace esphome::vstat_dynamic
