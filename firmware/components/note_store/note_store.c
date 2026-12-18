#include "note_store.h"

#include <inttypes.h>
#include <string.h>

#include "esp_check.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

static const char *TAG = "note_store";

#define HEADER_SIZE 16
#define REC_HDR_SIZE 4
#define MAX_PAYLOAD 512
#define SECTOR 4096

static const char MAGIC[8] = {'S', 'N', 'O', 'T', 'E', 'S', '0', '1'};

static const esp_partition_t *s_part;
static SemaphoreHandle_t s_lock;
static size_t s_write_off;
static uint32_t s_count;
static bool s_full;

static size_t padded(size_t n)
{
    return (n + 3u) & ~3u;
}

static esp_err_t write_header(void)
{
    uint8_t hdr[HEADER_SIZE];
    memset(hdr, 0, sizeof(hdr));
    memcpy(hdr, MAGIC, sizeof(MAGIC));
    hdr[8] = 1; /* version */
    return esp_partition_write(s_part, 0, hdr, sizeof(hdr));
}

static esp_err_t erase_used(size_t used)
{
    size_t len = ((used + SECTOR - 1) / SECTOR) * SECTOR;
    if (len == 0 || len > s_part->size) {
        len = s_part->size;
    }
    ESP_LOGI(TAG, "erasing %u bytes", (unsigned)len);
    return esp_partition_erase_range(s_part, 0, len);
}

/* Scans the log to find the write offset and the note count. */
static void scan(void)
{
    size_t off = HEADER_SIZE;
    uint32_t count = 0;
    while (off + REC_HDR_SIZE <= s_part->size) {
        uint8_t rh[REC_HDR_SIZE];
        if (esp_partition_read(s_part, off, rh, sizeof(rh)) != ESP_OK) {
            break;
        }
        const uint16_t len = (uint16_t)(rh[0] | (rh[1] << 8));
        const uint8_t type = rh[2];
        if (len == 0xFFFF && type == 0xFF) {
            break; /* erased: end of log */
        }
        if (type < NOTE_STORE_REC_START || type > NOTE_STORE_REC_END || len > MAX_PAYLOAD ||
            off + REC_HDR_SIZE + padded(len) > s_part->size) {
            ESP_LOGW(TAG, "corrupt record at 0x%x; store is read-only until cleared", (unsigned)off);
            s_full = true;
            break;
        }
        if (type == NOTE_STORE_REC_START) {
            count++;
        }
        off += REC_HDR_SIZE + padded(len);
    }
    s_write_off = off;
    s_count = count;
}

esp_err_t note_store_init(void)
{
    if (s_part) {
        return ESP_OK;
    }
    s_part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, "storage");
    ESP_RETURN_ON_FALSE(s_part != NULL, ESP_ERR_NOT_FOUND, TAG, "no storage partition");
    s_lock = xSemaphoreCreateMutex();
    ESP_RETURN_ON_FALSE(s_lock != NULL, ESP_ERR_NO_MEM, TAG, "lock");

    char magic[sizeof(MAGIC)];
    ESP_RETURN_ON_ERROR(esp_partition_read(s_part, 0, magic, sizeof(magic)), TAG, "read header");
    if (memcmp(magic, MAGIC, sizeof(MAGIC)) != 0) {
        ESP_LOGI(TAG, "formatting %u-byte note store", (unsigned)s_part->size);
        ESP_RETURN_ON_ERROR(esp_partition_erase_range(s_part, 0, s_part->size), TAG, "erase");
        ESP_RETURN_ON_ERROR(write_header(), TAG, "write header");
    }
    scan();
    ESP_LOGI(TAG, "%" PRIu32 " notes, %u of %u bytes used", s_count, (unsigned)s_write_off,
             (unsigned)s_part->size);
    return ESP_OK;
}

static esp_err_t append_record(uint8_t type, const uint8_t *payload, uint16_t len)
{
    if (!s_part) {
        return ESP_ERR_INVALID_STATE;
    }
    if (len > MAX_PAYLOAD) {
        return ESP_ERR_INVALID_SIZE;
    }
    uint8_t buf[REC_HDR_SIZE + MAX_PAYLOAD + 3];
    const size_t total = REC_HDR_SIZE + padded(len);
    buf[0] = (uint8_t)(len & 0xFF);
    buf[1] = (uint8_t)(len >> 8);
    buf[2] = type;
    buf[3] = 0;
    if (len) {
        memcpy(buf + REC_HDR_SIZE, payload, len);
    }
    memset(buf + REC_HDR_SIZE + len, 0, total - REC_HDR_SIZE - len);

    xSemaphoreTake(s_lock, portMAX_DELAY);
    /* Always leave room for an END record so a note can be closed. */
    const size_t reserve = (type == NOTE_STORE_REC_END) ? 0 : REC_HDR_SIZE + 4;
    esp_err_t err;
    if (s_full || s_write_off + total + reserve > s_part->size) {
        s_full = true;
        err = ESP_ERR_NO_MEM;
    } else {
        err = esp_partition_write(s_part, s_write_off, buf, total);
        if (err == ESP_OK) {
            s_write_off += total;
            if (type == NOTE_STORE_REC_START) {
                s_count++;
            }
        }
    }
    xSemaphoreGive(s_lock);
    return err;
}

esp_err_t note_store_begin(uint64_t unix_ms)
{
    uint8_t p[8];
    memcpy(p, &unix_ms, sizeof(p));
    return append_record(NOTE_STORE_REC_START, p, sizeof(p));
}

esp_err_t note_store_append(const uint8_t *data, uint16_t len)
{
    return append_record(NOTE_STORE_REC_PKT, data, len);
}

esp_err_t note_store_end(uint32_t duration_ms)
{
    uint8_t p[4];
    memcpy(p, &duration_ms, sizeof(p));
    /* Bypass the full flag: the reserve kept room for this. */
    xSemaphoreTake(s_lock, portMAX_DELAY);
    const bool was_full = s_full;
    s_full = false;
    xSemaphoreGive(s_lock);
    esp_err_t err = append_record(NOTE_STORE_REC_END, p, sizeof(p));
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_full = s_full || was_full;
    xSemaphoreGive(s_lock);
    return err;
}

uint32_t note_store_count(void)
{
    return s_count;
}

size_t note_store_used(void)
{
    return s_write_off > HEADER_SIZE ? s_write_off - HEADER_SIZE : 0;
}

size_t note_store_capacity(void)
{
    return s_part ? s_part->size - HEADER_SIZE : 0;
}

esp_err_t note_store_foreach(note_store_visit_cb_t cb, void *ctx)
{
    if (!s_part) {
        return ESP_ERR_INVALID_STATE;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    const size_t end = s_write_off;
    xSemaphoreGive(s_lock);

    uint8_t buf[REC_HDR_SIZE + MAX_PAYLOAD + 3];
    size_t off = HEADER_SIZE;
    esp_err_t err = ESP_OK;
    while (off + REC_HDR_SIZE <= end) {
        err = esp_partition_read(s_part, off, buf, REC_HDR_SIZE);
        if (err != ESP_OK) {
            break;
        }
        const uint16_t len = (uint16_t)(buf[0] | (buf[1] << 8));
        const uint8_t type = buf[2];
        if (len > MAX_PAYLOAD || off + REC_HDR_SIZE + padded(len) > end) {
            break;
        }
        if (len) {
            err = esp_partition_read(s_part, off + REC_HDR_SIZE, buf + REC_HDR_SIZE, len);
            if (err != ESP_OK) {
                break;
            }
        }
        err = cb(type, buf + REC_HDR_SIZE, len, ctx);
        if (err != ESP_OK) {
            break;
        }
        off += REC_HDR_SIZE + padded(len);
    }
    return err;
}

esp_err_t note_store_clear(void)
{
    if (!s_part) {
        return ESP_ERR_INVALID_STATE;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    esp_err_t err = erase_used(s_full ? s_part->size : s_write_off);
    if (err == ESP_OK) {
        err = write_header();
    }
    if (err == ESP_OK) {
        s_write_off = HEADER_SIZE;
        s_count = 0;
        s_full = false;
    }
    xSemaphoreGive(s_lock);
    return err;
}
