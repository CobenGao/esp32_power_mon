
/*
 * System entry point + periodic heartbeat (Wi-Fi/NTP/ring-buffer/INA226 health).
 * SPDX-License-Identifier: MIT
 * Copyright (c) 2026 Gaobin. See LICENSE for details.
 *
 * app_main.c — 系统入口 + 心跳
 *
 * 心跳包含：
 * 1. Wi-Fi / NTP 状态；
 * 2. ring buffer 丢包计数；
 * 3. INA226 在位状态；
 * 4. 流式传输状态；
 * 5. 实时采样率；
 * 6. INA226 overrun 统计。
 */

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "esp_log.h"
#include "esp_timer.h"
#include "nvs_flash.h"

#include "project_config.h"


static const char *TAG = "MAIN";


void app_main(void)
{
    ESP_LOGI(TAG, "=== Power Monitor boot ===");

    esp_err_t r = nvs_flash_init();

    if (r == ESP_ERR_NVS_NO_FREE_PAGES ||
        r == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        r = nvs_flash_init();
    }

    ESP_ERROR_CHECK(r);

    ring_buffer_init();

    led_status_init();
    led_status_start();
    led_status_set(LED_STATE_BOOTING);

    wifi_time_init();

    if (!ina226_driver_init()) {
        ESP_LOGE(TAG, "INA226 absent, retrying in background");
    }

    ina226_start_task();
    udp_transport_start();

    ESP_LOGI(TAG, "=== Init done ===");

    /* 心跳：2s 周期，含实时采样率。*/
    uint32_t prev_cnt = 0;
    int64_t prev_t = esp_timer_get_time();

    while (1) {
        vTaskDelay(pdMS_TO_TICKS(2000));

        bool wifi = wifi_time_is_connected();
        bool ntp = wifi_time_is_time_synced();
        bool sens = ina226_is_present();
        bool strm = ina226_is_streaming();
        bool sc = wifi_time_is_smartconfig_active();

        uint32_t cnt = ina226_get_sample_count();

        int64_t t = esp_timer_get_time();
        int64_t dt = t - prev_t;

        uint32_t fs = (dt > 0)
            ? (uint32_t)((uint64_t)(cnt - prev_cnt) * 1000000ULL / dt)
            : 0;

        prev_cnt = cnt;
        prev_t = t;

        if (sc) {
            led_status_set(LED_STATE_SMARTCONFIG);
        } else if (!sens) {
            led_status_set(LED_STATE_ERROR);
        } else if (strm) {
            led_status_set(LED_STATE_RUNNING);
        } else if (wifi) {
            led_status_set(LED_STATE_WAITING_RELAY);
        } else {
            led_status_set(LED_STATE_CONNECTING);
        }

        ESP_LOGI(TAG,
                 "hb wifi=%d ntp=%d drop=%lu sens=%d strm=%d fs=%lu Hz",
                 wifi,
                 ntp,
                 (unsigned long)ring_buffer_drop_count(),
                 sens,
                 strm,
                 (unsigned long)fs);

        ESP_LOGI(TAG,
                 "ina ov=%lu miss=%lu isrdrop=%lu i2cerr=%lu maxsvc=%ldus qhwm=%lu",
                 (unsigned long)ina226_get_overrun_count(),
                 (unsigned long)ina226_get_missed_edge_count(),
                 (unsigned long)ina226_get_isr_drop_count(),
                 (unsigned long)ina226_get_i2c_err_count(),
                 (long)ina226_get_max_service_us(),
                 (unsigned long)ina226_get_queue_hwm());
    }
}

