#pragma once

/*
 * Offline voice notes, kept in the "storage" data partition as an append-only log.
 *
 * Layout: a 16-byte header ("SNOTES01", version, reserved), then records:
 *   uint16_t len; uint8_t type; uint8_t reserved; uint8_t payload[len]; padded to 4 bytes.
 * A record header of 0xFFFF marks the end of the log (erased flash).
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#define NOTE_STORE_REC_START 1 /* payload: uint64_t unix_ms (0 = clock not set) */
#define NOTE_STORE_REC_PKT   2 /* payload: one Opus packet */
#define NOTE_STORE_REC_END   3 /* payload: uint32_t duration_ms */

typedef esp_err_t (*note_store_visit_cb_t)(uint8_t type, const uint8_t *payload, uint16_t len, void *ctx);

esp_err_t note_store_init(void);
esp_err_t note_store_begin(uint64_t unix_ms);
/* Returns ESP_ERR_NO_MEM once the partition is full; the note so far stays readable. */
esp_err_t note_store_append(const uint8_t *data, uint16_t len);
esp_err_t note_store_end(uint32_t duration_ms);
uint32_t note_store_count(void);
size_t note_store_used(void);
size_t note_store_capacity(void);
/* Walks every record in order. Stops early if the callback returns an error. */
esp_err_t note_store_foreach(note_store_visit_cb_t cb, void *ctx);
esp_err_t note_store_clear(void);
