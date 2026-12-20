import hashlib
import esphome.codegen as cg
from esphome.components import espnow, http_request, time as time_
import esphome.config_validation as cv
from esphome.const import CONF_ID

DEPENDENCIES = ["espnow", "http_request", "time"]
AUTO_LOAD = ["xxtea"]

CONF_ESPNOW_ID = "espnow_id"
CONF_HTTP_REQUEST_ID = "http_request_id"
CONF_TIME_ID = "time_id"
CONF_WEBHOOK_URL = "webhook_url"
CONF_ENCRYPTION_KEY = "encryption_key"
CONF_SG_OFFSET = "sg_offset"
CONF_SG_SCALE = "sg_scale"
CONF_TILT_REF = "tilt_ref"

vstat_dynamic_ns = cg.esphome_ns.namespace("vstat_dynamic")
VStatDynamic = vstat_dynamic_ns.class_("VStatDynamic", cg.PollingComponent)

CONFIG_SCHEMA = cv.polling_component_schema("30s").extend(
    {
        cv.GenerateID(): cv.declare_id(VStatDynamic),
        cv.Required(CONF_ESPNOW_ID): cv.use_id(espnow.ESPNowComponent),
        cv.Required(CONF_HTTP_REQUEST_ID): cv.use_id(http_request.HttpRequestComponent),
        cv.Required(CONF_TIME_ID): cv.use_id(time_.RealTimeClock),
        cv.Required(CONF_WEBHOOK_URL): cv.string,
        cv.Required(CONF_ENCRYPTION_KEY): cv.string,
        cv.Optional(CONF_SG_OFFSET, default=1.0): cv.float_,
        cv.Optional(CONF_SG_SCALE, default=0.0): cv.float_,
        cv.Optional(CONF_TILT_REF, default=0.0): cv.float_,
    }
)


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)

    espnow_var = await cg.get_variable(config[CONF_ESPNOW_ID])
    cg.add(var.set_espnow(espnow_var))
    http_var = await cg.get_variable(config[CONF_HTTP_REQUEST_ID])
    cg.add(var.set_http(http_var))
    time_var = await cg.get_variable(config[CONF_TIME_ID])
    cg.add(var.set_time(time_var))

    cg.add(var.set_webhook_url(config[CONF_WEBHOOK_URL]))
    digest = hashlib.sha256(config[CONF_ENCRYPTION_KEY].encode()).hexdigest()
    cg.add(var.set_encryption_key_hex(digest))
    cg.add(
        var.set_sg_calibration(
            config[CONF_SG_OFFSET],
            config[CONF_SG_SCALE],
            config[CONF_TILT_REF],
        )
    )
