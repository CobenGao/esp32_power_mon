
/*
 * Lock-free triple-pointer ring buffer (~100 KB, 16 B/sample).
 * SPDX-License-Identifier: MIT
 * Copyright (c) 2026 Gaobin. See LICENSE for details.
 *
 * ring_buffer.c — 三指针环形缓冲区
 *
 * 内部存储：
 *     Entry = 16 bytes/sample
 *
 * 线上编码：
 *     PowerSample_t = 10 bytes/sample
 *
 * 关键原则：
 *     页只是分包。
 *     PowerSample_t.delta_time_10us 是页内偏移，不是累积差分。
 *     sample_timestamp_us = base_abs_time_us + delta_time_10us * 10
 */

#include <string.h>
#include <stdlib.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"

#include "esp_log.h"
#include "esp_heap_caps.h"

#include "project_config.h"


static const char *TAG = "RING";


typedef struct {
    int64_t us;
    int16_t mv;
    int32_t ua;
} Entry;


#define ESZ ((int)sizeof(Entry))


static Entry *s_buf = NULL;
static uint32_t s_cap = 0;

static uint64_t s_wr = 0;
static uint64_t s_ack = 0;
static uint32_t s_drop = 0;

static SemaphoreHandle_t s_mtx = NULL;


void ring_buffer_init(void)
{
    if (s_buf != NULL) {
        return;
    }

    s_cap = RING_BUFFER_BYTES / ESZ;

    if (s_cap < SAMPLES_PER_PACKET * 4) {
        ESP_LOGE(TAG, "Ring buffer too small: cap=%lu", (unsigned long)s_cap);
        s_cap = 0;
        return;
    }

    s_buf = heap_caps_malloc((size_t)s_cap * ESZ, MALLOC_CAP_8BIT);

    if (s_buf == NULL) {
        s_buf = malloc((size_t)s_cap * ESZ);
    }

    if (s_buf == NULL) {
        ESP_LOGE(TAG,
                 "Cannot allocate ring buffer: %lu bytes",
                 (unsigned long)((size_t)s_cap * ESZ));
        s_cap = 0;
        return;
    }

    memset(s_buf, 0, (size_t)s_cap * ESZ);

    s_wr = 0;
    s_ack = 0;
    s_drop = 0;

    if (s_mtx == NULL) {
        s_mtx = xSemaphoreCreateMutex();
    }

    ESP_LOGI(TAG,
             "Ring buffer ready: cap=%lu samples, entry=%d bytes",
             (unsigned long)s_cap,
             ESZ);
}


/*
 * 跳过尚未 ACK 的旧页。
 *
 * 新 capture 开始时调用，避免上一次运行残留在 ring buffer 中的页面
 * 被新 session 继续发送。
 */
void ring_buffer_reset(void)
{
    if (s_mtx == NULL) {
        return;
    }

    if (xSemaphoreTake(s_mtx, portMAX_DELAY) != pdTRUE) {
        return;
    }

    uint64_t boundary = (s_wr / SAMPLES_PER_PACKET) * SAMPLES_PER_PACKET;

    if (boundary > s_ack) {
        s_ack = boundary;
    }

    xSemaphoreGive(s_mtx);

    ESP_LOGI(TAG, "Ring buffer reset: ack=%lu", (unsigned long)s_ack);
}


void ring_buffer_push(int64_t us, int16_t mv, int32_t ua)
{
    if (s_buf == NULL || s_mtx == NULL) {
        return;
    }

    if (xSemaphoreTake(s_mtx, pdMS_TO_TICKS(2)) != pdTRUE) {
        s_drop++;
        return;
        }

    if (s_wr - s_ack >= (uint64_t)s_cap) {
        s_drop++;
        xSemaphoreGive(s_mtx);
        return;
    }

    uint32_t idx = (uint32_t)(s_wr % s_cap);

    s_buf[idx].us = us;
    s_buf[idx].mv = mv;
    s_buf[idx].ua = ua;

    s_wr++;

    xSemaphoreGive(s_mtx);
}


uint16_t ring_buffer_get_page(uint32_t id, PowerSample_t *out, uint64_t *base)
{
    if (s_buf == NULL || s_mtx == NULL || out == NULL || base == NULL) {
        return 0;
    }

    uint64_t st = (uint64_t)id * SAMPLES_PER_PACKET;

    if (xSemaphoreTake(s_mtx, portMAX_DELAY) != pdTRUE) {
        return 0;
    }

    if (st >= s_wr || st < s_ack || st + SAMPLES_PER_PACKET > s_wr) {
        xSemaphoreGive(s_mtx);
        return 0;
    }

    uint32_t first_idx = (uint32_t)(st % s_cap);
    int64_t page_base_us = s_buf[first_idx].us;

    *base = (uint64_t)page_base_us;

    for (uint16_t i = 0; i < SAMPLES_PER_PACKET; i++) {
        uint32_t idx = (uint32_t)((st + i) % s_cap);
        Entry e = s_buf[idx];

        if (i == 0) {
            out[i].delta_time_10us = 0;
        } else {
            int64_t off_us = e.us - page_base_us;

            if (off_us < 0) {
                off_us = 0;
            }

            if (off_us > 655350) {
                off_us = 655350;
            }

            out[i].delta_time_10us = (uint16_t)((off_us + 5) / 10);
        }

        out[i].voltage_mv = e.mv;
        out[i].current_ua = e.ua;
        out[i].reserved = 0;
    }

    xSemaphoreGive(s_mtx);

    return SAMPLES_PER_PACKET;
}


void ring_buffer_ack(uint32_t id)
{
    if (s_mtx == NULL) {
        return;
    }

    uint64_t end = (uint64_t)(id + 1) * SAMPLES_PER_PACKET;

    if (xSemaphoreTake(s_mtx, portMAX_DELAY) != pdTRUE) {
        return;
    }

    if (end > s_wr) {
        end = s_wr;
    }

    if (end > s_ack) {
        s_ack = end;
    }

    xSemaphoreGive(s_mtx);
}


uint32_t ring_buffer_drop_count(void)
{
    return s_drop;
}


uint64_t ring_buffer_write_count(void)
{
    if (s_mtx == NULL) {
        return 0;
    }

    if (xSemaphoreTake(s_mtx, portMAX_DELAY) != pdTRUE) {
        return 0;
    }

    uint64_t v = s_wr;

    xSemaphoreGive(s_mtx);

    return v;
}


/*
 * 返回下一个应发送的 page id。
 *
 * 这里会主动跳过尚未 ACK 的旧页，
 * 确保 register / START_STREAM 后从当前采样位置开始传输。
 */
uint32_t ring_buffer_next_page_id(void)
{
    if (s_mtx == NULL) {
        return 0;
    }

    if (xSemaphoreTake(s_mtx, portMAX_DELAY) != pdTRUE) {
        return 0;
    }

    uint64_t boundary = (s_wr / SAMPLES_PER_PACKET) * SAMPLES_PER_PACKET;

    if (boundary > s_ack) {
        s_ack = boundary;
    }

    uint32_t page = (uint32_t)(s_ack / SAMPLES_PER_PACKET);

    xSemaphoreGive(s_mtx);

    return page;
}

