
/*
 * Centralized configuration: pins, protocol, sensor range, system limits.
 * SPDX-License-Identifier: MIT
 * Copyright (c) 2026 Gaobin. See LICENSE for details.
 */
#ifndef PROJECT_CONFIG_H
#define PROJECT_CONFIG_H

#include <stdint.h>
#include <stdbool.h>
#include "driver/gpio.h"

/*
 * project_config.h — 全局配置与公共 API
 *
 * 本文件集中管理：
 *   1. 固件版本；
 *   2. 网络 / mDNS / UDP；
 *   3. Wi-Fi 重配；
 *   4. I2C / INA226；
 *   5. 采样与传输；
 *   6. 可靠传输；
 *   7. 协议结构体；
 *   8. 各模块 API。
 */

#define FIRMWARE_VERSION "2.4.0"

/* ───────────────────────── 网络 / mDNS / UDP ───────────────────────── */
#define MDNS_HOSTNAME       "powermon"
#define ESP32_LISTEN_PORT   8080
#define REGISTER_TIMEOUT_MS 60000

/* ───────────────────────── Wi-Fi 重配 ───────────────────────── */
#define WIFI_AUTH_FAIL_MAX     3
#define WIFI_NO_AP_TIMEOUT_MS  120000

/* ───────────────────────── I2C / INA226 ───────────────────────── */
#define I2C_MASTER_SDA_GPIO 4
#define I2C_MASTER_SCL_GPIO 3
#define INA226_ALERT_GPIO   6

/*
 * I2C 时钟。
 *
 * 400 kHz 是 ESP32-C3 legacy I2C 较稳妥的快速模式上限。
 * 600 kHz 属于超频使用，需要较短接线和合适上拉电阻。
 *
 * 若出现 i2cerr / missed_edges / INA226 not found 增加，
 * 应降回 400000 或尝试 500000。
 */
#define I2C_MASTER_FREQ_HZ 400000
#define I2C_TIMEOUT_MS     10
#define INA226_I2C_ADDR    0x40

/*
 * INA226 Configuration Register
 *
 * 默认使用 0x40DF：
 *
 *   D15     RST = 0
 *   D14     = 1 reserved, preserve default
 *   D13-D12 = 00
 *   D11-D9  = 000 AVG = 1 sample
 *   D8-D6   = 011 VBUSCT = 588 µs
 *   D5-D3   = 011 VSHCT = 588 µs
 *   D2-D0   = 111 continuous shunt and bus
 *
 * 理论周期：588 + 588 = 1176 µs
 * 理论采样率：约 850 Sa/s
 */
#define INA226_CFG_VAL      0x40DF
#define INA226_CFG_FALLBACK 0x4127
#define INA226_CFG_RSV_MASK 0x4000

/* 根据配置估算正常采样周期和标称采样率。*/
#if (INA226_CFG_VAL == 0x4097)
#define INA226_EXPECTED_PERIOD_US 660
#define INA226_NOMINAL_FS_HZ      1500
#elif (INA226_CFG_VAL == 0x40DF)
#define INA226_EXPECTED_PERIOD_US 1160
#define INA226_NOMINAL_FS_HZ      862
#elif (INA226_CFG_VAL == 0x424F)
#define INA226_EXPECTED_PERIOD_US 1700
#define INA226_NOMINAL_FS_HZ      610
#elif (INA226_CFG_VAL == 0x4127)
#define INA226_EXPECTED_PERIOD_US 2300
#define INA226_NOMINAL_FS_HZ      450
#else
#define INA226_EXPECTED_PERIOD_US 1000
#define INA226_NOMINAL_FS_HZ      1000
#endif

/* 严格 ISR 模式参数。*/
#define INA226_ISR_TIMEOUT_US      (INA226_EXPECTED_PERIOD_US * 5)
#define INA226_MISSED_THRESHOLD_US (INA226_EXPECTED_PERIOD_US + 350)
#define INA226_NO_ISR_REINIT_COUNT 3
#define INA226_QUEUE_LEN           512
#define INA226_ISR_DEBOUNCE_US     50

/*
 * Overrun 阈值。
 *
 * service_us 超过一个采样周期，说明 I2C/任务响应已经开始侵入下一采样窗口。
 * 但只有同时出现 missed_edges / isr_drop / queue_hwm 上升时，
 * 才说明发生了真实采样丢失。
 *
 * 这里增加 250us 余量，用于区分普通系统抖动和严重 overrun。
 */
#define INA226_OVERRUN_THRESHOLD_US (INA226_EXPECTED_PERIOD_US + 250)

/* ───────────────────────── 采样与传输 ───────────────────────── */
#define SAMPLES_PER_PACKET  100
#define RING_BUFFER_BYTES   (100 * 1024)
#define SAMPLE_STRUCT_BYTES 10

/* ───────────────────────── 可靠传输 ───────────────────────── */
#define RTO_INITIAL_MS 200
#define RTO_MIN_MS     50
#define RTO_MAX_MS     1000

/* ───────────────────────── 协议 ───────────────────────── */
#define UDP_MAGIC_DATA     0xAA
#define UDP_MAGIC_CTRL     0xBB
#define UDP_MAGIC_REGISTER 0xCC
#define CMD_ACK            0x01
#define CMD_NACK           0x02
#define CMD_STOP           0x03
#define CMD_START_STREAM   0x04
#define CMD_STOP_STREAM    0x05

/* ───────────────────────── LED ───────────────────────── */
#define LED_GPIO           GPIO_NUM_8
#define LED_ACTIVE_LEVEL   0
#define LED_INACTIVE_LEVEL 1

/* ───────────────────────── 协议结构体 ───────────────────────── */
typedef struct __attribute__((packed)) {
    uint8_t  magic;
    uint32_t page_id;
    uint16_t sample_count;
    uint64_t base_abs_time_us;
    uint32_t drop_count;
} TelemetryHeader_t;

typedef struct __attribute__((packed)) {
    uint8_t  magic;
    uint8_t  cmd;
    uint32_t page_id;
} ControlPacket_t;

/*
 * 线上样本编码（共 10 字节，packed，little-endian）：
 *
 *   voltage_mv      uint16
 *   current_ua      int32   采样电流，µA。升为 int32（量程 ±2.147 A），
 *                           修复旧 int16 在 |I| > 32.767 mA 时的绕回溢出。
 *   reserved        int16   占位，当前置 0。与 current_ua 互换宽度，
 *                           使线上格式仍为 10 字节，PC 侧 SAMPLE_FMT 同步。
 *   delta_time_10us uint16  页内偏移，不是累积差分。
 *
 *   sample_timestamp_us = base_abs_time_us + delta_time_10us * 10
 *
 * 字段顺序与宽度须与 pc_relay.py 的 SAMPLE_FMT ("<HihH") 严格一致；
 * 调整任一侧时，另一侧必须同步，否则样本将整体错位。
 */
typedef struct __attribute__((packed)) {
    uint16_t voltage_mv;
    int32_t  current_ua;
    int16_t  reserved;
    uint16_t delta_time_10us;
} PowerSample_t;

_Static_assert(sizeof(TelemetryHeader_t) == 19, "TelemetryHeader_t must be 19 bytes");
_Static_assert(sizeof(PowerSample_t) == 10, "PowerSample_t must be 10 bytes");
_Static_assert(sizeof(ControlPacket_t) == 6, "ControlPacket_t must be 6 bytes");

/* ───────────────────────── API: wifi_time ───────────────────────── */
void    wifi_time_init(void);
int64_t get_absolute_time_us(void);
bool    wifi_time_is_time_synced(void);
bool    wifi_time_is_connected(void);
bool    wifi_time_is_smartconfig_active(void);

/* ───────────────────────── API: ina226 ───────────────────────── */
bool     ina226_driver_init(void);
void     ina226_start_task(void);
bool     ina226_is_present(void);
void     ina226_set_streaming(bool on);
bool     ina226_is_streaming(void);
uint32_t ina226_get_sample_count(void);
uint32_t ina226_get_overrun_count(void);
uint32_t ina226_get_missed_edge_count(void);
uint32_t ina226_get_isr_drop_count(void);
uint32_t ina226_get_i2c_err_count(void);
int32_t  ina226_get_max_service_us(void);
uint32_t ina226_get_queue_hwm(void);
void     ina226_reset_stats(void);

/* ───────────────────────── API: ring_buffer ───────────────────────── */
void     ring_buffer_init(void);
void     ring_buffer_reset(void);
void     ring_buffer_push(int64_t abs_us, int16_t mv, int32_t ua);
uint16_t ring_buffer_get_page(uint32_t id, PowerSample_t *out, uint64_t *base);
void     ring_buffer_ack(uint32_t id);
uint32_t ring_buffer_drop_count(void);
uint64_t ring_buffer_write_count(void);
uint32_t ring_buffer_next_page_id(void);

/* ───────────────────────── API: udp_transport ───────────────────────── */
void udp_transport_start(void);
void udp_transport_notify_disconnected(void);
void udp_transport_notify_reconnected(void);
bool udp_is_streaming(void);

/* ───────────────────────── API: led_status ───────────────────────── */
typedef enum {
    LED_STATE_OFF = 0,
    LED_STATE_BOOTING,
    LED_STATE_SMARTCONFIG,
    LED_STATE_CONNECTING,
    LED_STATE_WAITING_RELAY,
    LED_STATE_RUNNING,
    LED_STATE_ERROR
} led_state_t;

void led_status_init(void);
void led_status_start(void);
void led_status_set(led_state_t state);

#endif /* PROJECT_CONFIG_H */

