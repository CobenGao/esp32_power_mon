

idf_component_register(
    SRCS
        "app_main.c"
        "wifi_time.c"
        "ina226_driver.c"
        "ring_buffer.c"
        "udp_transport.c"
        "led_status.c"
    INCLUDE_DIRS "."
    REQUIRES
        esp_wifi
        esp_netif
        nvs_flash
        driver
        mdns
        lwip
        esp_timer
        esp_event
        esp-tls
        json
)


