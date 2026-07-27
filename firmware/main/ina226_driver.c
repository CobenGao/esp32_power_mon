
/*
 * INA226 driver: interrupt-driven, conversion-ready sampling at ~862 Hz.
 * SPDX-License-Identifier: MIT
 * Copyright (c) 2026 Gaobin. See LICENSE for details.
 *
 * ina226_driver.c — INA226 严格 ISR 采样驱动
 *
 * 设计原则：
 *
 * 1. 只使用 INA226 conversion-ready ALERT ISR 作为采样事件。
 * 2. 如果长时间没有 ISR，则判定为异常并重新初始化。
 * 3. 每次 ISR 事件后优先读取 MASK/ENABLE 清除 CVRF，释放 ALERT。
 * 4. 时间戳使用 ISR 时刻，而不是 I2C 读完时刻。
 * 5. 录制期间冻结 NTP offset，避免 SNTP 二次同步造成时间戳跳变。
 * 6. missed edge / overrun / I2C error 改为累计统计。
 */

#include <string.h>
#include <limits.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"

#include "driver/i2c.h"
#include "driver/gpio.h"

#include "esp_log.h"
#include "esp_err.h"
#include "esp_timer.h"
#include "esp_intr_types.h"

#include "project_config.h"


static const char *TAG = "INA226";


#define I2C_PORT I2C_NUM_0

#define REG_CONFIG 0x00
#define REG_SHUNT_VOLTAGE 0x01
#define REG_BUS_VOLTAGE 0x02
#define REG_MASK_ENABLE 0x06
#define REG_MANUFACTURER_ID 0xFE
#define REG_DIE_ID 0xFF

#define INA226_MFG_ID 0x5449
#define INA226_DIE_ID 0x2260

#define INA226_MASK_CNVR 0x0400
#define INA226_MASK_VAL (INA226_MASK_CNVR)

#define DBG_EVERY 5000


static QueueHandle_t s_isr_queue;

static volatile bool s_present = false;
static volatile bool s_streaming = false;
static volatile uint32_t s_count = 0;

static volatile int64_t s_last_isr_us = 0;
static volatile uint32_t s_isr_drop = 0;

static volatile bool s_stream_time_abs = false;
static volatile int64_t s_abs_offset_us = 0;

static bool s_i2c_ok = false;

/* ───────────────────────── 统计量 ───────────────────────── */

static volatile uint32_t s_overrun_cnt = 0;
static volatile uint32_t s_missed_edge_cnt = 0;
static volatile uint32_t s_i2c_err_cnt = 0;
static volatile int32_t s_max_service_us = 0;
static volatile uint32_t s_queue_hwm = 0;


/* ───────────────────────── I2C ───────────────────────── */

static esp_err_t i2c_wr16(uint8_t reg, uint16_t v)
{
    uint8_t b[3] = {
        reg,
        (uint8_t)(v >> 8),
        (uint8_t)(v & 0xFF)
    };

    return i2c_master_write_to_device(
        I2C_PORT,
        INA226_I2C_ADDR,
        b,
        sizeof(b),
        pdMS_TO_TICKS(I2C_TIMEOUT_MS)
    );
}


static esp_err_t i2c_rd16(uint8_t reg, uint16_t *v)
{
    uint8_t rx[2];

    esp_err_t e = i2c_master_write_read_device(
        I2C_PORT,
        INA226_I2C_ADDR,
        &reg,
        1,
        rx,
        sizeof(rx),
        pdMS_TO_TICKS(I2C_TIMEOUT_MS)
    );

    if (e != ESP_OK) {
        return e;
}

    *v = ((uint16_t)rx[0] << 8) | rx[1];

    return ESP_OK;
}


static esp_err_t i2c_rd_shunt_bus(uint16_t *sh, uint16_t *bu)
{
    esp_err_t e;

    e = i2c_rd16(REG_SHUNT_VOLTAGE, sh);
    if (e != ESP_OK) {
        return e;
    }

    e = i2c_rd16(REG_BUS_VOLTAGE, bu);

    return e;
}


static void i2c_init(void)
{
    i2c_config_t c = {
        .mode = I2C_MODE_MASTER,
        .sda_io_num = I2C_MASTER_SDA_GPIO,
        .scl_io_num = I2C_MASTER_SCL_GPIO,
        .sda_pullup_en = GPIO_PULLUP_DISABLE,
        .scl_pullup_en = GPIO_PULLUP_DISABLE,
        .master.clk_speed = I2C_MASTER_FREQ_HZ,
    };

    esp_err_t e = i2c_param_config(I2C_PORT, &c);

    if (e != ESP_OK) {
        ESP_LOGW(TAG,
                 "I2C %d Hz config failed: %s, fallback to 400000 Hz",
                 (int)I2C_MASTER_FREQ_HZ,
                 esp_err_to_name(e));

        c.master.clk_speed = 400000;
        ESP_ERROR_CHECK(i2c_param_config(I2C_PORT, &c));
    }

    if (!s_i2c_ok) {
        e = i2c_driver_install(I2C_PORT, c.mode, 0, 0, 0);

        if (e == ESP_OK || e == ESP_ERR_INVALID_STATE) {
            s_i2c_ok = true;
        } else {
            ESP_LOGE(TAG, "I2C driver install failed: %s", esp_err_to_name(e));
        }
    }
}


/* ───────────────────────── ALERT ISR ───────────────────────── */

static void IRAM_ATTR alert_isr(void *arg)
{
    if (s_isr_queue == NULL) {
        return;
    }

    int64_t now = esp_timer_get_time();

    if (INA226_ISR_DEBOUNCE_US > 0 &&
        now - s_last_isr_us < INA226_ISR_DEBOUNCE_US) {
        return;
    }

    s_last_isr_us = now;

    BaseType_t hp = pdFALSE;
    BaseType_t sent = xQueueSendFromISR(s_isr_queue, &now, &hp);

    /* 记录 ISR queue 高水位，用于判断 task 是否落后于 ISR。*/
    UBaseType_t waiting = uxQueueMessagesWaitingFromISR(s_isr_queue);
    if (waiting > s_queue_hwm) {
        s_queue_hwm = (uint32_t)waiting;
    }

    if (sent != pdTRUE) {
        s_isr_drop++;
    }

    if (hp) {
        portYIELD_FROM_ISR();
    }
}


static void gpio_init(void)
{
    static bool svc = false;
    static bool added = false;

    gpio_config_t io = {
        .pin_bit_mask = 1ULL << INA226_ALERT_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_NEGEDGE,
    };

    gpio_config(&io);

    if (!svc) {
        esp_err_t e = gpio_install_isr_service(ESP_INTR_FLAG_LEVEL3);

        if (e == ESP_OK || e == ESP_ERR_INVALID_STATE) {
            svc = true;
        } else {
            ESP_LOGE(TAG, "GPIO ISR service install failed: %s", esp_err_to_name(e));
            return;
        }
    }

    if (!added) {
        gpio_isr_handler_add(INA226_ALERT_GPIO, alert_isr, NULL);
        added = true;
    }
}


/* ───────────────────────── 物理量换算 ───────────────────────── */

static inline int32_t to_mv32(uint16_t raw_bus)
{
    /* INA226 Bus Voltage Register LSB = 1.25 mV */
    return ((int32_t)raw_bus * 125) / 100;
}


static inline int32_t to_ua(int16_t raw_shunt)
{
    /*
     * INA226 Shunt Voltage Register LSB = 2.5 µV
     * Rshunt = 100 mΩ
     *
     * I = raw * 2.5 µV / 0.1 Ω = raw * 25 µA
     */
    return (int32_t)raw_shunt * 25;
}


static inline int16_t mv_to_i16(int32_t mv)
{
    if (mv > 32767) {
        return 32767;
    }

    if (mv < -32768) {
        return -32768;
    }

    return (int16_t)mv;
}


/* ───────────────────────── 统计接口 ───────────────────────── */

uint32_t ina226_get_overrun_count(void) { return s_overrun_cnt; }
uint32_t ina226_get_missed_edge_count(void) { return s_missed_edge_cnt; }
uint32_t ina226_get_isr_drop_count(void) { return s_isr_drop; }
uint32_t ina226_get_i2c_err_count(void) { return s_i2c_err_cnt; }
int32_t ina226_get_max_service_us(void) { return s_max_service_us; }
uint32_t ina226_get_queue_hwm(void) { return s_queue_hwm; }


void ina226_reset_stats(void)
{
    s_overrun_cnt = 0;
    s_missed_edge_cnt = 0;
    s_i2c_err_cnt = 0;
    s_max_service_us = 0;
    s_queue_hwm = 0;
    s_isr_drop = 0;
    }


/* ───────────────────────── 初始化 ───────────────────────── */

bool ina226_driver_init(void)
{
    i2c_init();

    uint16_t mfg = 0;
    uint16_t die = 0;

    if (i2c_rd16(REG_MANUFACTURER_ID, &mfg) != ESP_OK) {
        ESP_LOGE(TAG, "I2C read failed - INA226 not responding");
        s_present = false;
        return false;
    }

    if (mfg != INA226_MFG_ID) {
        ESP_LOGE(TAG,
                 "Bad manufacturer ID 0x%04X, expected 0x%04X",
                 (unsigned)mfg,
                 (unsigned)INA226_MFG_ID);
        s_present = false;
        return false;
    }

    if (i2c_rd16(REG_DIE_ID, &die) == ESP_OK) {
        if (die != INA226_DIE_ID) {
            ESP_LOGW(TAG,
                     "Unexpected Die ID 0x%04X, expected 0x%04X. Wrong part or clone?",
                     (unsigned)die,
                     (unsigned)INA226_DIE_ID);
        }
    } else {
        ESP_LOGW(TAG, "Cannot read Die ID");
    }

    esp_err_t e = i2c_wr16(REG_CONFIG, INA226_CFG_VAL);

    if (e != ESP_OK) {
        ESP_LOGE(TAG, "Config write failed: %s", esp_err_to_name(e));
        s_present = false;
        return false;
    }

    uint16_t rd = 0;

    e = i2c_rd16(REG_CONFIG, &rd);

    if (e != ESP_OK) {
        ESP_LOGE(TAG, "Config readback failed: %s", esp_err_to_name(e));
        s_present = false;
        return false;
    }

    if (rd != INA226_CFG_VAL) {
        ESP_LOGW(TAG,
                 "Config verify fail: wrote 0x%04X read 0x%04X, fallback to 0x%04X",
                 (unsigned)INA226_CFG_VAL,
                 (unsigned)rd,
                 (unsigned)INA226_CFG_FALLBACK);

        e = i2c_wr16(REG_CONFIG, INA226_CFG_FALLBACK);

        if (e != ESP_OK) {
            ESP_LOGE(TAG, "Fallback config write failed: %s", esp_err_to_name(e));
            s_present = false;
            return false;
        }

        e = i2c_rd16(REG_CONFIG, &rd);

        if (e != ESP_OK || rd != INA226_CFG_FALLBACK) {
            ESP_LOGE(TAG,
                     "Fallback config verify failed: rd=0x%04X err=%s",
                     (unsigned)rd,
                     esp_err_to_name(e));
            s_present = false;
            return false;
        }
    }

    e = i2c_wr16(REG_MASK_ENABLE, INA226_MASK_VAL);

    if (e != ESP_OK) {
        ESP_LOGE(TAG, "MASK/ENABLE write failed: %s", esp_err_to_name(e));
        s_present = false;
        return false;
    }

    if (s_isr_queue == NULL) {
        s_isr_queue = xQueueCreate(INA226_QUEUE_LEN, sizeof(int64_t));
    } else {
        xQueueReset(s_isr_queue);
    }

    s_last_isr_us = 0;
    s_isr_drop = 0;

    gpio_init();

    /* 释放可能已经锁存的 ALERT / CVRF。*/
    uint16_t dummy = 0;
    i2c_rd16(REG_MASK_ENABLE, &dummy);

    s_present = true;

    ESP_LOGI(TAG,
             "OK mfg=0x%04X die=0x%04X cfg=0x%04X rd=0x%04X expected_period=%dus fs~%dHz",
             (unsigned)mfg,
             (unsigned)die,
             (unsigned)INA226_CFG_VAL,
             (unsigned)rd,
             (int)INA226_EXPECTED_PERIOD_US,
             (int)INA226_NOMINAL_FS_HZ);

    return true;
}


bool ina226_is_present(void)
{
    return s_present;
}


void ina226_set_streaming(bool on)
{
    if (on) {
        /*
         * 录制开始时冻结 NTP offset。
         *
         * 这样即使 SNTP 后续再次同步，
         * 本次 trace 内部时间戳也不会跳变。
         */
        if (wifi_time_is_time_synced()) {
            s_abs_offset_us = get_absolute_time_us() - esp_timer_get_time();
            s_stream_time_abs = true;
        } else {
            s_stream_time_abs = false;
        }

        /* 新 capture 使用独立统计。*/
        ina226_reset_stats();
    }

    s_streaming = on;
}


bool ina226_is_streaming(void)
{
    return s_streaming;
}


uint32_t ina226_get_sample_count(void)
{
    return s_count;
}


/* ───────────────────────── 采样任务 ───────────────────────── */

static void task(void *arg)
{
    int64_t ts = 0;
    int64_t last_isr_us = 0;
    int64_t last_warn_us = 0;

    uint32_t no_isr_cnt = 0;
    uint32_t backoff_ms = 500;
    uint32_t dbg_n = 0;
    uint32_t err_cnt = 0;
    uint32_t last_drop = 0;

    while (1) {
        if (!s_present) {
            vTaskDelay(pdMS_TO_TICKS(backoff_ms));

            if (ina226_driver_init()) {
                backoff_ms = 500;
                last_isr_us = 0;
                no_isr_cnt = 0;
                s_missed_edge_cnt = 0;
            } else {
                backoff_ms = (backoff_ms < 5000) ? (backoff_ms * 2) : 5000;
            }

            continue;
        }

        if (s_isr_drop != last_drop) {
            ESP_LOGE(TAG,
                     "ISR queue overflow detected: total drops=%lu",
                     (unsigned long)s_isr_drop);
            last_drop = s_isr_drop;
        }

        /*
         * 严格 ISR 模式：
         *
         * 只从 conversion-ready ISR queue 获取采样事件。
         * 不做 GPIO 电平轮询，不做超时补样。
         */
        if (xQueueReceive(s_isr_queue, &ts, pdMS_TO_TICKS(10)) != pdTRUE) {
            int64_t now = esp_timer_get_time();

            if (last_isr_us != 0 &&
                now - last_isr_us > INA226_ISR_TIMEOUT_US) {
                if (now - last_warn_us > 200000) {
                    ESP_LOGE(TAG,
                             "No CNVR ISR for %lld us (timeout=%lld us)",
                             (long long)(now - last_isr_us),
                             (long long)INA226_ISR_TIMEOUT_US);
                    last_warn_us = now;
            no_isr_cnt++;
                }

                if (no_isr_cnt >= INA226_NO_ISR_REINIT_COUNT) {
                    ESP_LOGE(TAG, "CNVR interrupt lost, will re-init INA226");
                    s_present = false;
                    no_isr_cnt = 0;
            }
        }

            continue;
        }

        no_isr_cnt = 0;

        /* 检测可能丢失的 conversion-ready 周期。*/
        if (last_isr_us != 0) {
            int64_t gap = ts - last_isr_us;

            if (gap > INA226_MISSED_THRESHOLD_US) {
                uint32_t periods =
                    (uint32_t)((gap + INA226_EXPECTED_PERIOD_US / 2) /
                               INA226_EXPECTED_PERIOD_US);

                if (periods > 1) {
                    s_missed_edge_cnt += (periods - 1);
                } else {
                    s_missed_edge_cnt += 1;
                }
            }
        }

        last_isr_us = ts;

        /*
         * 优先读取 MASK/ENABLE：
         * 清除 CVRF，释放开漏 ALERT。
         */
        uint16_t diag = 0;

        if (i2c_rd16(REG_MASK_ENABLE, &diag) != ESP_OK) {
            s_i2c_err_cnt++;
            err_cnt++;

            if (err_cnt >= 10) {
                ESP_LOGE(TAG,
                         "Too many MASK/ENABLE errors (%lu), will re-init",
                         (unsigned long)err_cnt);
                s_present = false;
                err_cnt = 0;
            } else {
                vTaskDelay(pdMS_TO_TICKS(2));
            }

            continue;
        }

        uint16_t raw_sh = 0;
        uint16_t raw_bu = 0;

        if (i2c_rd_shunt_bus(&raw_sh, &raw_bu) != ESP_OK) {
            s_i2c_err_cnt++;
            err_cnt++;

            if (err_cnt >= 10) {
                ESP_LOGE(TAG,
                         "Too many I2C sample errors (%lu), will re-init",
                         (unsigned long)err_cnt);
                s_present = false;
                err_cnt = 0;
            } else {
                vTaskDelay(pdMS_TO_TICKS(2));
            }

            continue;
        }

        err_cnt = 0;

        int32_t mv32 = to_mv32(raw_bu);
        int32_t ua32 = to_ua((int16_t)raw_sh);

        /*
         * Overrun 统计：
         *
         * service_us = 完成 I2C 读取时刻 - CNVR ISR 时刻。
         * 若 service_us 超过一个转换周期，说明本次读取已侵入下一次采样窗口。
         */
        {
            int64_t done_us = esp_timer_get_time();
            int64_t service_us = done_us - ts;

            if (service_us > 0) {
                if (service_us > (int64_t)INA226_OVERRUN_THRESHOLD_US) {
                    s_overrun_cnt++;
                }

                if (service_us > s_max_service_us) {
                    s_max_service_us =
                        (service_us > INT32_MAX) ? INT32_MAX : (int32_t)service_us;
                }
            }

            UBaseType_t pending = uxQueueMessagesWaiting(s_isr_queue);
            if (pending > s_queue_hwm) {
                s_queue_hwm = (uint32_t)pending;
            }
        }

        if (++dbg_n % DBG_EVERY == 1) {
            ESP_LOGI(TAG,
                     "RAW sh=0x%04X(%d) bus=0x%04X(%u) mv=%ld ua=%ld missed_edges=%lu",
                     (unsigned)raw_sh,
                     (int)(int16_t)raw_sh,
                     (unsigned)raw_bu,
                     (unsigned)raw_bu,
                     (long)mv32,
                     (long)ua32,
                     (unsigned long)s_missed_edge_cnt);
        }

        if (!s_streaming) {
            continue;
        }

        int16_t mv = mv_to_i16(mv32);
        int32_t ua = ua32;

        int64_t abs_ts;

        if (s_stream_time_abs) {
            abs_ts = ts + s_abs_offset_us;
        } else {
            abs_ts = ts;
        }

        ring_buffer_push(abs_ts, mv, ua);
        s_count++;
    }
}


void ina226_start_task(void)
{
    if (s_isr_queue == NULL) {
        s_isr_queue = xQueueCreate(INA226_QUEUE_LEN, sizeof(int64_t));
    }

    xTaskCreate(
        task,
        "ina226",
        4096,
        NULL,
        configMAX_PRIORITIES - 2,
        NULL
    );
}

