
/**
 * Wi-Fi provisioning (SmartConfig/NVS), SNTP sync, and mDNS advertisement.
 * SPDX-License-Identifier: MIT
 * Copyright (c) 2026 Gaobin. See LICENSE for details.
 *
 * wifi_time.c — Wi-Fi (SmartConfig/NVS) + SNTP + mDNS
 * 凭证策略: 旧凭证永不自动擦除; 新凭证仅在获得 IP 后写入 NVS。
 */
#include <string.h>
#include <time.h>
#include <sys/time.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/event_groups.h"
#include "esp_wifi.h"
#include "esp_smartconfig.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_log.h"
#include "esp_sntp.h"
#include "esp_timer.h"
#include "mdns.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "project_config.h"

static const char *TAG = "WIFI";

#define WIFI_BIT  BIT0
#define NTP_BIT   BIT1

static EventGroupHandle_t s_eg;
static volatile bool s_connected = false, s_synced = false, s_sc_active = false;
static volatile uint32_t s_auth_fail = 0;
static volatile int64_t s_no_ap_since = 0;
static wifi_config_t s_pending_cfg;
static volatile bool s_have_pending = false;
static int64_t g_ntp_base_us = 0, g_esp_base_us = 0;

/* ── NVS ── */
static bool nvs_load(wifi_config_t *out)
{
    nvs_handle_t h;
    if (nvs_open("wifi_creds", NVS_READONLY, &h) != ESP_OK) return false;
    size_t sl = sizeof(out->sta.ssid), pl = sizeof(out->sta.password);
    esp_err_t e1 = nvs_get_blob(h, "ssid", out->sta.ssid, &sl);
    esp_err_t e2 = nvs_get_blob(h, "pass", out->sta.password, &pl);
    nvs_close(h);
    return e1 == ESP_OK && e2 == ESP_OK && strlen((char *)out->sta.ssid) > 0;
}

static void nvs_save(const wifi_config_t *cfg)
{
    nvs_handle_t h;
    if (nvs_open("wifi_creds", NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_blob(h, "ssid", cfg->sta.ssid, sizeof(cfg->sta.ssid));
    nvs_set_blob(h, "pass", cfg->sta.password, sizeof(cfg->sta.password));
    nvs_commit(h);
    nvs_close(h);
    ESP_LOGI(TAG, "Credentials saved");
}

/* ── SNTP ── */
static void sntp_cb(struct timeval *tv)
{
    g_ntp_base_us = (int64_t)tv->tv_sec * 1000000LL + tv->tv_usec;
    g_esp_base_us = esp_timer_get_time();
    s_synced = true;
    xEventGroupSetBits(s_eg, NTP_BIT);
    ESP_LOGI(TAG, "NTP synced: base_us=%lld", (long long)g_ntp_base_us);
}

static void init_sntp_mdns(void)
{
    if (esp_sntp_enabled()) esp_sntp_stop();
    esp_sntp_setoperatingmode(SNTP_OPMODE_POLL);
    esp_sntp_setservername(0, "pool.ntp.org");
    esp_sntp_setservername(1, "ntp.aliyun.com");
    sntp_set_time_sync_notification_cb(sntp_cb);
    esp_sntp_init();

    mdns_free();
    if (mdns_init() == ESP_OK) {
        mdns_hostname_set(MDNS_HOSTNAME);
        mdns_instance_name_set("Power Monitor");
        mdns_service_add(NULL, "_powermon", "_udp", ESP32_LISTEN_PORT, NULL, 0);
        ESP_LOGI(TAG, "mDNS: %s.local :%d", MDNS_HOSTNAME, ESP32_LISTEN_PORT);
    }
}

/* ── SmartConfig ── */
static bool sc_start(void)
{
    if (s_sc_active) return true;
    esp_smartconfig_set_type(SC_TYPE_ESPTOUCH);
    smartconfig_start_config_t cfg = SMARTCONFIG_START_CONFIG_DEFAULT();
    esp_err_t e = esp_smartconfig_start(&cfg);
    if (e != ESP_OK && e != ESP_ERR_INVALID_STATE) return false;
    s_sc_active = true;
    ESP_LOGI(TAG, "SmartConfig started");
    return true;
}

static void enter_sc(const char *why)
{
    if (s_sc_active) return;
    ESP_LOGW(TAG, "Re-enter SmartConfig (%s)", why);
    s_auth_fail = 0;
    s_no_ap_since = 0;
    if (sc_start()) esp_wifi_disconnect();
    else { vTaskDelay(pdMS_TO_TICKS(2000)); esp_wifi_connect(); }
}

static bool is_auth_fail(uint8_t r)
{
    return r == WIFI_REASON_AUTH_FAIL || r == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT ||
           r == WIFI_REASON_HANDSHAKE_TIMEOUT || r == WIFI_REASON_802_1X_AUTH_FAILED ||
           r == WIFI_REASON_ASSOC_FAIL;
}

static bool is_no_ap(uint8_t r)
{
    return r == WIFI_REASON_NO_AP_FOUND || r == WIFI_REASON_BEACON_TIMEOUT;
}

/* ── 事件处理 ── */
static void evt_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        wifi_config_t cfg = {0};
        s_auth_fail = 0;
        s_no_ap_since = 0;
        if (nvs_load(&cfg)) {
            ESP_LOGI(TAG, "Connecting '%s'", cfg.sta.ssid);
            esp_wifi_set_config(WIFI_IF_STA, &cfg);
            esp_wifi_connect();
        } else {
            ESP_LOGI(TAG, "No creds, SmartConfig");
            sc_start();
        }

    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        s_connected = false;
        xEventGroupClearBits(s_eg, WIFI_BIT);
        udp_transport_notify_disconnected();

        if (s_sc_active) return;

        wifi_event_sta_disconnected_t *d = data;
        uint8_t reason = d ? d->reason : 0;
        int64_t now = esp_timer_get_time() / 1000;

        ESP_LOGW(TAG, "STA disconnected: reason=%u", (unsigned)reason);

        if (is_auth_fail(reason)) {
            if (++s_auth_fail >= WIFI_AUTH_FAIL_MAX) { enter_sc("auth fail x3"); return; }
        } else if (is_no_ap(reason)) {
            if (s_no_ap_since == 0) s_no_ap_since = now;
            if (now - s_no_ap_since >= WIFI_NO_AP_TIMEOUT_MS) { enter_sc("AP timeout"); return; }
        } else {
            s_auth_fail = 0;
            s_no_ap_since = 0;
        }
        vTaskDelay(pdMS_TO_TICKS(2000));
        esp_wifi_connect();

    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        s_connected = true;
        s_auth_fail = 0;
        s_no_ap_since = 0;
        xEventGroupSetBits(s_eg, WIFI_BIT);
        if (s_sc_active) { s_sc_active = false; esp_smartconfig_stop(); }
        if (s_have_pending) { nvs_save(&s_pending_cfg); s_have_pending = false; }
        ESP_LOGI(TAG, "Got IP");
        init_sntp_mdns();
        udp_transport_notify_reconnected();

    } else if (base == SC_EVENT && id == SC_EVENT_GOT_SSID_PSWD) {
        smartconfig_event_got_ssid_pswd_t *e = data;
        wifi_config_t cfg = {0};
        memcpy(cfg.sta.ssid, e->ssid, sizeof(cfg.sta.ssid));
        memcpy(cfg.sta.password, e->password, sizeof(cfg.sta.password));
        s_pending_cfg = cfg;
        s_have_pending = true;
        s_auth_fail = 0;
        s_no_ap_since = 0;
        esp_wifi_disconnect();
        esp_wifi_set_config(WIFI_IF_STA, &cfg);
        esp_wifi_connect();

    } else if (base == SC_EVENT && id == SC_EVENT_SEND_ACK_DONE) {
        s_sc_active = false;
        esp_smartconfig_stop();
    }
}

/* ── 公共 API ── */
bool wifi_time_is_time_synced(void)        { return s_synced; }
bool wifi_time_is_connected(void)          { return s_connected; }
bool wifi_time_is_smartconfig_active(void) { return s_sc_active; }

int64_t get_absolute_time_us(void)
{
    if (!s_synced) return esp_timer_get_time();
    return g_ntp_base_us + (esp_timer_get_time() - g_esp_base_us);
}

void wifi_time_init(void)
{
    s_eg = xEventGroupCreate();
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t icfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&icfg));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &evt_handler, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &evt_handler, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(SC_EVENT, ESP_EVENT_ANY_ID, &evt_handler, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_ERROR_CHECK(esp_wifi_start());

    ESP_LOGI(TAG, "Waiting for Wi-Fi (30s)...");
    xEventGroupWaitBits(s_eg, WIFI_BIT, pdFALSE, pdFALSE, pdMS_TO_TICKS(30000));

    ESP_LOGI(TAG, "Waiting for NTP (15s)...");
    xEventGroupWaitBits(s_eg, NTP_BIT, pdFALSE, pdFALSE, pdMS_TO_TICKS(15000));
    if (!s_synced) ESP_LOGW(TAG, "NTP pending");
}

