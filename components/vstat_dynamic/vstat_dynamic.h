#pragma once

#include <array>
#include <cstdint>
#include <deque>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include "esphome/components/espnow/espnow_component.h"
#include "esphome/components/http_request/http_request.h"
#include "esphome/components/time/real_time_clock.h"
#include "esphome/core/component.h"

namespace esphome::vstat_dynamic {

class VStatDynamic : public PollingComponent, public espnow::ESPNowReceivedPacketHandler {
 public:
  void setup() override;
  void loop() override;
  void update() override;
  void dump_config() override;

  void set_espnow(espnow::ESPNowComponent *espnow) { this->espnow_ = espnow; }
  void set_http(http_request::HttpRequestComponent *http) { this->http_ = http; }
  void set_time(time::RealTimeClock *time) { this->time_ = time; }
  void set_webhook_url(const std::string &url) { this->webhook_urls_ = {url}; }
  void set_encryption_key_hex(const std::string &hex);
  void set_sg_calibration(float offset, float scale, float tilt_ref) {
    this->sg_offset_ = offset;
    this->sg_scale_ = scale;
    this->tilt_ref_ = tilt_ref;
  }

  bool on_receive(const espnow::ESPNowRecvInfo &info, const uint8_t *data, uint16_t size) override;
  void handle_config_udp(const std::vector<uint8_t> &data);

 protected:
  struct NodeState {
    std::map<std::string, float> values;
    std::string last_seen_iso;
    std::string mac;
    bool seen_logged{false};
  };

  struct PostTask {
    std::string body;
    size_t attempts{0};
  };

  std::string now_iso_() const;
  void queue_webhook_(const std::string &body);
  void queue_node_update_(const std::string &node_name, NodeState &state);
  void queue_heartbeat_();
  void send_next_post_();
  void send_report_interval_(const uint8_t *peer, uint32_t seconds);
  std::string build_node_payload_(const std::string &node_name, const std::string &mac,
                                  const std::string &timestamp,
                                  const std::map<std::string, float> &values);
  static std::string slugify_(const std::string &input);
  static std::string friendly_name_(const std::string &node_name, const std::string &suffix);
  static std::string json_escape_(const std::string &input);
  static std::string format_state_(float value, int decimals);

  espnow::ESPNowComponent *espnow_{nullptr};
  http_request::HttpRequestComponent *http_{nullptr};
  time::RealTimeClock *time_{nullptr};
  std::vector<std::string> webhook_urls_;
  size_t active_url_{0};
  std::array<uint32_t, 8> encryption_key_{};
  float sg_offset_{1.0f};
  float sg_scale_{0.0f};
  float tilt_ref_{0.0f};
  std::map<std::string, NodeState> nodes_;
  std::map<std::string, uint32_t> node_report_intervals_;
  std::deque<PostTask> posts_;
  std::shared_ptr<http_request::HttpContainer> active_request_;
  PostTask active_task_;
  bool request_in_flight_{false};
};

}  // namespace esphome::vstat_dynamic
