#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

esp_err_t audio_pipeline_init(void);
esp_err_t audio_pipeline_start(uint16_t stream_id, uint32_t initial_seq);
esp_err_t audio_pipeline_stop(bool wait_for_exit);
/* Records to the offline note store instead of streaming over BLE. */
esp_err_t audio_pipeline_start_offline(uint64_t unix_ms);
/* True if the last offline capture ran out of storage. */
bool audio_pipeline_store_full(void);
/* ms since reset when the first offline packet was stored (0 if none this boot). */
uint32_t audio_pipeline_first_packet_ms(void);
bool audio_pipeline_is_running(void);
uint16_t audio_pipeline_stream_id(void);
uint32_t audio_pipeline_next_seq(void);
