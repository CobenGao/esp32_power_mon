
/**
 * Reliable UDP telemetry transport (ACK/NACK/RTO) to the PC relay.
 * SPDX-License-Identifier: MIT
 * Copyright (c) 2026 Gaobin. See LICENSE for details.
 *
 * udp_transport.c — UDP 遥测传输
 */

#include <string.h>
#include <errno.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <unistd.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "project_config.h"

static const char *TAG = "UDP";

static int s_sock = -1;
static volatile bool s_link = false;
static volatile bool s_have_cli = false;

static struct sockaddr_in s_cli;
static int64_t s_last_act = 0;

#define MAX_PKT (sizeof(TelemetryHeader_t) + SAMPLES_PER_PACKET * sizeof(PowerSample_t))

void udp_transport_notify_disconnected(void)
{
    s_link = false;
    s_have_cli = false;
    ina226_set_streaming(false);
}

void udp_transport_notify_reconnected(void)
{
    s_link = true;
}

bool udp_is_streaming(void)
{
    return s_have_cli && s_link && ina226_is_streaming();
}

static bool send_meta(const struct sockaddr_in *d, uint32_t np)
{
    char j[320];

    int n = snprintf(
        j,
        sizeof(j),
        "{\"type\":\"meta\",\"ver\":3,\"fs_hz\":%d,\"t_lsb_us\":10,"
        "\"v_unit\":\"mV\",\"v_lsb\":1.25,\"v_type\":\"int16\","
        "\"i_unit\":\"uA\",\"i_lsb\":25,\"i_type\":\"int32\","
        "\"shunt_mohm\":100,\"sample_bytes\":10,\"session_id\":%lld,"
        "\"next_page\":%lu}",
        (int)INA226_NOMINAL_FS_HZ,
        (long long)(esp_timer_get_time() / 1000000),
        (unsigned long)np
    );

    return sendto(s_sock, j, n, 0, (struct sockaddr *)d, sizeof(*d)) == n;
}

static int build(uint8_t *b, uint32_t pid, PowerSample_t *s,
                 uint16_t cnt, uint64_t base, uint32_t drops)
{
    TelemetryHeader_t h = {
        UDP_MAGIC_DATA,
        pid,
        cnt,
        base,
        drops
    };

    memcpy(b, &h, sizeof(h));
    memcpy(b + sizeof(h), s, cnt * sizeof(PowerSample_t));

    return (int)(sizeof(h) + cnt * sizeof(PowerSample_t));
}

static void udp_task(void *arg)
{
    uint8_t tx[MAX_PKT];
    uint8_t rx[256];

    PowerSample_t smp[SAMPLES_PER_PACKET];

    uint32_t npid = 0;
    uint32_t rto = RTO_INITIAL_MS;

    int64_t last_tx = 0;
    bool wait_ack = false;

    int64_t srtt = RTO_INITIAL_MS;
    int64_t rttvar = RTO_INITIAL_MS / 2;

    uint32_t rto_cnt = 0;

    while (1) {
        if (s_sock < 0) {
            if (!wifi_time_is_connected()) {
                vTaskDelay(pdMS_TO_TICKS(500));
                continue;
            }

            s_sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_IP);

            if (s_sock < 0) {
                vTaskDelay(pdMS_TO_TICKS(1000));
                continue;
            }

            struct timeval tv = { 0, 20000 };
            setsockopt(s_sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

            struct sockaddr_in ba = {
                .sin_family = AF_INET,
                .sin_addr.s_addr = htonl(INADDR_ANY),
                .sin_port = htons(ESP32_LISTEN_PORT)
            };

            if (bind(s_sock, (struct sockaddr *)&ba, sizeof(ba)) != 0) {
                close(s_sock);
                s_sock = -1;
                vTaskDelay(pdMS_TO_TICKS(1000));
                continue;
            }

            int bs = 32768;
            setsockopt(s_sock, SOL_SOCKET, SO_RCVBUF, &bs, sizeof(bs));
            setsockopt(s_sock, SOL_SOCKET, SO_SNDBUF, &bs, sizeof(bs));

            s_have_cli = false;

            ESP_LOGI(TAG, "Listen :%d (%s.local)", ESP32_LISTEN_PORT, MDNS_HOSTNAME);
        }

        if (!s_link) {
            vTaskDelay(pdMS_TO_TICKS(200));
            continue;
        }

        struct sockaddr_in from;
        socklen_t fl = sizeof(from);

        int r = recvfrom(s_sock, rx, sizeof(rx), 0, (struct sockaddr *)&from, &fl);

        if (r > 0 && rx[0] == UDP_MAGIC_REGISTER) {
            s_cli = from;
            s_have_cli = true;
            s_last_act = esp_timer_get_time() / 1000;

            npid = ring_buffer_next_page_id();
            wait_ack = false;

            rto = RTO_INITIAL_MS;
            srtt = RTO_INITIAL_MS;
            rttvar = RTO_INITIAL_MS / 2;
            rto_cnt = 0;

            send_meta(&s_cli, npid);

        } else if (r >= (int)sizeof(ControlPacket_t) &&
            rx[0] == UDP_MAGIC_CTRL) {
            /* 即使 s_have_cli 已超时清除，也允许 CTRL 包重建会话。 */
            if (!s_have_cli) {
                s_cli = from;
                s_have_cli = true;
                ESP_LOGI(TAG, "Client re-registered via CTRL from %s:%d",
                         inet_ntoa(from.sin_addr), ntohs(from.sin_port));
            }
            s_last_act = esp_timer_get_time() / 1000;

            ControlPacket_t c;
            memcpy(&c, rx, sizeof(c));

            if (c.cmd == CMD_START_STREAM) {
                npid = ring_buffer_next_page_id();
                wait_ack = false;

                rto = RTO_INITIAL_MS;
                srtt = RTO_INITIAL_MS;
                rttvar = RTO_INITIAL_MS / 2;
                rto_cnt = 0;

                ina226_set_streaming(true);
                send_meta(&s_cli, npid);

                ESP_LOGI(TAG, "STREAM ON (page=%lu)", (unsigned long)npid);
            } else if (c.cmd == CMD_STOP_STREAM) {
                ina226_set_streaming(false);
                wait_ack = false;

                ESP_LOGI(TAG, "STREAM OFF");
            } else if (c.cmd == CMD_ACK && c.page_id == npid) {
                if (wait_ack) {
                    int64_t rtt = esp_timer_get_time() / 1000 - last_tx;

                    if (rtt > 0 && rtt < 5000) {
                        srtt = (7 * srtt + rtt) / 8;

                        int64_t d = srtt - rtt;
                        if (d < 0) {
                            d = -d;
                        }

                        rttvar = (3 * rttvar + d) / 4;

                        rto = (uint32_t)(srtt + 4 * rttvar);

                        if (rto < RTO_MIN_MS) {
                            rto = RTO_MIN_MS;
                        }

                        if (rto > RTO_MAX_MS) {
                            rto = RTO_MAX_MS;
                    }
                }
                }

                ring_buffer_ack(npid);
                npid++;
                wait_ack = false;
            } else if (c.cmd == CMD_NACK && c.page_id <= npid) {
                npid = c.page_id;
                wait_ack = false;
            }
        } else if (r < 0 && errno != EAGAIN && errno != EWOULDBLOCK) {
            close(s_sock);
            s_sock = -1;
            continue;
        }

        if (!s_have_cli) {
            vTaskDelay(pdMS_TO_TICKS(50));
            continue;
        }

        int64_t now = esp_timer_get_time() / 1000;

        if (now - s_last_act > REGISTER_TIMEOUT_MS) {
            s_have_cli = false;
            ina226_set_streaming(false);
            continue;
        }

        if (!ina226_is_streaming()) {
            vTaskDelay(pdMS_TO_TICKS(10));
            continue;
        }

        if (!wait_ack) {
            uint64_t base;
            uint16_t cnt = ring_buffer_get_page(npid, smp, &base);

            if (cnt > 0) {
                int pl = build(tx, npid, smp, cnt, base, ring_buffer_drop_count());

                if (sendto(s_sock, tx, pl, 0,
                           (struct sockaddr *)&s_cli, sizeof(s_cli)) == pl) {
                    wait_ack = true;
                    last_tx = now;
                }
            }
        } else if (now - last_tx >= (int64_t)rto) {
            uint64_t base;
            uint16_t cnt = ring_buffer_get_page(npid, smp, &base);

            if (cnt > 0) {
                int pl = build(tx, npid, smp, cnt, base, ring_buffer_drop_count());

                sendto(s_sock, tx, pl, 0,
                       (struct sockaddr *)&s_cli, sizeof(s_cli));
            }

            rto_cnt++;

            if (rto_cnt <= 3 || rto_cnt % 100 == 0) {
                ESP_LOGW(TAG,
                         "RTO p=%lu rto=%lu srtt=%lld #%lu",
                         (unsigned long)npid,
                         (unsigned long)rto,
                         (long long)srtt,
                         (unsigned long)rto_cnt);
            }

            last_tx = now;
            rto = (rto * 2 > RTO_MAX_MS) ? RTO_MAX_MS : rto * 2;
        }

        vTaskDelay(pdMS_TO_TICKS(1));
    }
}

void udp_transport_start(void)
{
    xTaskCreate(
        udp_task,
        "udp",
        6144,
        NULL,
        configMAX_PRIORITIES - 3,
        NULL
    );
}

