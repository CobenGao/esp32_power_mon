
/**
 * Onboard LED status indicator task.
 * SPDX-License-Identifier: MIT
 * Copyright (c) 2026 Gaobin. See LICENSE for details.
 *
 * led_status.c — GPIO8 板载 LED 状态指示
 */
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "project_config.h"

static const char *TAG = "LED";
static volatile led_state_t s_state = LED_STATE_OFF;

static void set(bool on) { gpio_set_level(LED_GPIO, on ? LED_ACTIVE_LEVEL : LED_INACTIVE_LEVEL); }

static void blink(uint32_t on_ms, uint32_t off_ms)
{
    set(true);  vTaskDelay(pdMS_TO_TICKS(on_ms));
    set(false); vTaskDelay(pdMS_TO_TICKS(off_ms));
}

void led_status_init(void)
{
    gpio_config_t io = {
        .pin_bit_mask = 1ULL << LED_GPIO,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&io);
    set(false);
}

void led_status_set(led_state_t st) { s_state = st; }

static void led_status_task(void *arg)
{
    while (1) {
        switch (s_state) {
            case LED_STATE_OFF:           set(false); vTaskDelay(pdMS_TO_TICKS(200)); break;
            case LED_STATE_BOOTING:       blink(100, 400); break;
            case LED_STATE_SMARTCONFIG:   blink(50, 50);   break;
            case LED_STATE_CONNECTING:    blink(200, 200); break;
            case LED_STATE_WAITING_RELAY: blink(100, 200); break;
            case LED_STATE_RUNNING:       set(true); vTaskDelay(pdMS_TO_TICKS(200)); break;
            case LED_STATE_ERROR:         blink(80, 120);  break;
            default:                      set(false); vTaskDelay(pdMS_TO_TICKS(200)); break;
        }
    }
}

void led_status_start(void)
{
    xTaskCreate(led_status_task, "led", 2048, NULL, tskIDLE_PRIORITY + 1, NULL);
    ESP_LOGI(TAG, "started");
}

