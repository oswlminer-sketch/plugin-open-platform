#include "../common/call_ui.h"

#include "gm_plugin_libc.h"
#include "gm_plugin_lvgl_api.h"

#define LINK_CMD_CHANNEL 0x4C4BU
#define LINK_STATE_CHANNEL 0x4C4CU
#define LINK_PROTOCOL_VERSION 1U

#define OP_PING 1U
#define OP_SET_TOP_TRANSLATION 2U
#define OP_SET_BOTTOM_ANSWER 3U
#define OP_SET_PIN 4U

#define EVT_ACK_PONG 1U
#define EVT_BUTTON 2U
#define EVT_CONNECTION 3U

#define STATUS_OK 0U
#define STATUS_PINNED_LOCKED 1U
#define STATUS_INVALID 2U

#define BTN_CODE_NONE 0U
#define BTN_CODE_SINGLE 1U
#define BTN_CODE_DOUBLE 2U
#define BTN_CODE_TRIPLE 3U
#define BTN_CODE_LONG 4U
#define BTN_CODE_NAV 5U

#define SCREEN_MARGIN 16
#define TOP_BAR_H 28
#define FOOTER_BAR_H 24
#define ZONE_GAP 8
#define MAX_TOP_TEXT 192U
#define MAX_BOTTOM_TEXT 240U

typedef struct {
    const gm_plugin_host_api_t *host;
    const gm_plugin_lvgl_api_t *ui;
    const gm_plugin_libc_extension_api_t *libc;
    gm_plugin_lvgl_obj_t *screen;
    gm_plugin_lvgl_obj_t *header_label;
    gm_plugin_lvgl_obj_t *top_box;
    gm_plugin_lvgl_obj_t *top_label;
    gm_plugin_lvgl_obj_t *bottom_box;
    gm_plugin_lvgl_obj_t *bottom_label;
    gm_plugin_lvgl_obj_t *footer_label;
    uint32_t last_seq_id;
    uint8_t rx_count;
    uint8_t btn_count;
    uint8_t last_btn_code;
    bool pinned;
    bool phone_connected;
    char header_buf[96];
    char top_buf[MAX_TOP_TEXT + 1U];
    char bottom_buf[MAX_BOTTOM_TEXT + 1U];
    uint8_t tx_packet[16];
} link_check_t;

static link_check_t s_app;
static example_call_ui_t s_call_ui;

#define style_num gm_plugin_lvgl_style_number
#define style_col gm_plugin_lvgl_style_color

static void set_style(link_check_t *self, gm_plugin_lvgl_obj_t *object,
                      gm_plugin_lvgl_style_prop_t prop,
                      gm_plugin_lvgl_style_value_t value)
{
    self->ui->style_set(object, prop, value, GM_PLUGIN_LVGL_SELECTOR_MAIN);
}

static void style_panel(link_check_t *self, gm_plugin_lvgl_obj_t *object,
                        uint8_t bg, uint8_t border_shade, uint8_t border_w,
                        uint8_t radius, int32_t pad)
{
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_BG_COLOR, style_col(bg));
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_BG_OPA, style_num(255));
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_BORDER_COLOR,
              style_col(border_shade));
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_BORDER_OPA, style_num(255));
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_BORDER_WIDTH,
              style_num(border_w));
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_RADIUS, style_num(radius));
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_PAD_TOP, style_num(pad));
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_PAD_BOTTOM, style_num(pad));
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_PAD_LEFT, style_num(pad + 4));
    set_style(self, object, GM_PLUGIN_LVGL_STYLE_PAD_RIGHT, style_num(pad + 4));
    self->ui->obj_clear_flag(object, GM_PLUGIN_LVGL_FLAG_SCROLLABLE);
}

static gm_plugin_lvgl_obj_t *make_label(link_check_t *self,
                                        gm_plugin_lvgl_obj_t *parent,
                                        const char *initial_text,
                                        uint8_t shade,
                                        uint8_t align_mode,
                                        bool large_font)
{
    gm_plugin_lvgl_obj_t *label = self->ui->label_create(parent);
    if (label == 0) return 0;
    self->ui->label_set_long_mode(label, GM_PLUGIN_LVGL_LABEL_WRAP);
    self->ui->label_set_text(label, initial_text);
    set_style(self, label, GM_PLUGIN_LVGL_STYLE_TEXT_COLOR, style_col(shade));
    set_style(self, label, GM_PLUGIN_LVGL_STYLE_TEXT_ALIGN,
              style_num(align_mode));
    if (large_font && self->ui->font_large != 0) {
        gm_plugin_lvgl_style_value_t font_val = {0};
        font_val.ptr = self->ui->font_large;
        set_style(self, label, GM_PLUGIN_LVGL_STYLE_TEXT_FONT, font_val);
    }
    return label;
}

static void refresh_header(link_check_t *self)
{
    if (self->header_label == 0) return;
    self->libc->snprintf(
        self->header_buf, sizeof(self->header_buf),
        "LINK %s | %s | RX:%u BTN:%u",
        self->phone_connected ? "ONLINE" : "READY",
        self->pinned ? "PINNED" : "LIVE",
        (unsigned int)self->rx_count,
        (unsigned int)self->btn_count);
    self->ui->label_set_text(self->header_label, self->header_buf);
    if (self->bottom_box != 0) {
        set_style(self, self->bottom_box, GM_PLUGIN_LVGL_STYLE_BORDER_COLOR,
                  style_col(self->pinned ? 0xFF : 0xA0));
        set_style(self, self->bottom_box, GM_PLUGIN_LVGL_STYLE_BORDER_WIDTH,
                  style_num(self->pinned ? 3 : 2));
    }
}

static void write_u32_be(uint8_t *dst, uint32_t val)
{
    dst[0] = (uint8_t)((val >> 24) & 0xFFU);
    dst[1] = (uint8_t)((val >> 16) & 0xFFU);
    dst[2] = (uint8_t)((val >> 8) & 0xFFU);
    dst[3] = (uint8_t)(val & 0xFFU);
}

static uint32_t read_u32_be(const uint8_t *src)
{
    return ((uint32_t)src[0] << 24) |
           ((uint32_t)src[1] << 16) |
           ((uint32_t)src[2] << 8) |
           (uint32_t)src[3];
}

static bool send_telemetry(link_check_t *self, uint8_t event_type,
                           uint8_t status_code, uint32_t echo_seq_id)
{
    uint8_t flags = self->pinned ? 0x01U : 0x00U;
    uint8_t battery = 100U;
    uint32_t now_ms = self->host->monotonic_ms != 0
                          ? self->host->monotonic_ms()
                          : 0U;

    if ((self->host->capabilities & GM_PLUGIN_CAP_DEVICE_STATE) != 0U) {
        if (self->host->wearing != 0 && self->host->wearing())
            flags |= 0x02U;
        if (self->host->battery_charging != 0 && self->host->battery_charging())
            flags |= 0x04U;
        if (self->host->battery_percent != 0)
            battery = self->host->battery_percent();
    }

    self->tx_packet[0] = LINK_PROTOCOL_VERSION;
    self->tx_packet[1] = event_type;
    self->tx_packet[2] = status_code;
    self->tx_packet[3] = flags;
    write_u32_be(&self->tx_packet[4], echo_seq_id);
    write_u32_be(&self->tx_packet[8], now_ms);
    self->tx_packet[12] = self->rx_count;
    self->tx_packet[13] = self->btn_count;
    self->tx_packet[14] = self->last_btn_code;
    self->tx_packet[15] = battery;

    return self->host->bt_send(LINK_STATE_CHANNEL, self->tx_packet,
                               sizeof(self->tx_packet)) == GM_PLUGIN_OK;
}

static void copy_utf8_payload(link_check_t *self, char *dst, size_t dst_cap,
                              const uint8_t *src, uint32_t src_len)
{
    uint32_t copy_len = src_len;
    if (copy_len >= (uint32_t)dst_cap) copy_len = (uint32_t)dst_cap - 1U;
    if (copy_len > 0U) self->libc->memcpy(dst, src, copy_len);
    dst[copy_len] = '\0';
}

static gm_plugin_result_t link_check_start(void *context)
{
    link_check_t *self = context;
    gm_plugin_display_info_t display;
    gm_plugin_lvgl_obj_t *host_root;
    int16_t inner_w;
    int16_t avail_h;
    int16_t top_h;
    int16_t bottom_h;
    gm_plugin_result_t call_result = example_call_ui_start(&s_call_ui);
    if (call_result != GM_PLUGIN_OK) return call_result;

    host_root = self->ui->root_get();
    if (host_root == 0 ||
        self->host->display_get_info(&display) != GM_PLUGIN_OK ||
        display.width < 240U || display.height < 180U) {
        example_call_ui_stop(&s_call_ui);
        return GM_PLUGIN_ESTATE;
    }

    self->ui->obj_clean(host_root);
    self->screen = self->ui->obj_create(host_root);
    if (self->screen == 0) goto no_memory;
    self->ui->obj_set_size(self->screen, display.width, display.height);
    self->ui->obj_align(self->screen, GM_PLUGIN_LVGL_ALIGN_CENTER, 0, 0);
    style_panel(self, self->screen, 0x00, 0x00, 0, 0, 0);

    inner_w = (int16_t)display.width - SCREEN_MARGIN * 2;
    avail_h = (int16_t)display.height - SCREEN_MARGIN * 2 - TOP_BAR_H -
              FOOTER_BAR_H - ZONE_GAP * 2;
    top_h = (int16_t)((avail_h * 36) / 100);
    bottom_h = avail_h - top_h - ZONE_GAP;

    self->header_label = make_label(
        self, self->screen, "LINK READY | LIVE | RX:0 BTN:0",
        0xB0, GM_PLUGIN_LVGL_TEXT_ALIGN_LEFT, false);
    self->top_box = self->ui->obj_create(self->screen);
    self->bottom_box = self->ui->obj_create(self->screen);
    self->footer_label = make_label(
        self, self->screen,
        "1x Click: Pin Answer | 2x Click: Ping Phone | Hold: Reset",
        0x78, GM_PLUGIN_LVGL_TEXT_ALIGN_CENTER, false);
    if (self->header_label == 0 || self->top_box == 0 ||
        self->bottom_box == 0 || self->footer_label == 0)
        goto no_memory;

    self->ui->obj_set_size(self->header_label, inner_w, TOP_BAR_H);
    self->ui->obj_align(self->header_label, GM_PLUGIN_LVGL_ALIGN_TOP_MID,
                        0, SCREEN_MARGIN - 4);

    self->ui->obj_set_size(self->top_box, inner_w, top_h);
    self->ui->obj_align(self->top_box, GM_PLUGIN_LVGL_ALIGN_TOP_MID,
                        0, SCREEN_MARGIN + TOP_BAR_H);
    style_panel(self, self->top_box, 0x08, 0x60, 1, 6, 8);

    self->ui->obj_set_size(self->bottom_box, inner_w, bottom_h);
    self->ui->obj_align(self->bottom_box, GM_PLUGIN_LVGL_ALIGN_TOP_MID,
                        0, SCREEN_MARGIN + TOP_BAR_H + top_h + ZONE_GAP);
    style_panel(self, self->bottom_box, 0x10, 0xA0, 2, 8, 10);

    self->ui->obj_set_size(self->footer_label, inner_w, FOOTER_BAR_H);
    self->ui->obj_align(self->footer_label, GM_PLUGIN_LVGL_ALIGN_BOTTOM_MID,
                        0, -8);

    if (self->top_buf[0] == '\0') {
        self->libc->strcpy(
            self->top_buf,
            "[TOP: Live Translation Zone]\nWaiting for Phone / Agent ping...");
    }
    if (self->bottom_buf[0] == '\0') {
        self->libc->strcpy(
            self->bottom_buf,
            "[BOTTOM: Original-Language Answer]\nOpen 'Agent Link Check' on phone to test RTT & HUD.");
    }

    self->top_label = make_label(
        self, self->top_box, self->top_buf,
        0xC8, GM_PLUGIN_LVGL_TEXT_ALIGN_LEFT, false);
    self->bottom_label = make_label(
        self, self->bottom_box, self->bottom_buf,
        0xFF, GM_PLUGIN_LVGL_TEXT_ALIGN_LEFT, true);
    if (self->top_label == 0 || self->bottom_label == 0) goto no_memory;

    self->ui->obj_set_size(self->top_label, inner_w - 24, top_h - 16);
    self->ui->obj_align(self->top_label, GM_PLUGIN_LVGL_ALIGN_TOP_LEFT, 0, 0);

    self->ui->obj_set_size(self->bottom_label, inner_w - 28, bottom_h - 20);
    self->ui->obj_align(self->bottom_label, GM_PLUGIN_LVGL_ALIGN_TOP_LEFT, 0, 0);

    refresh_header(self);
    return GM_PLUGIN_OK;

no_memory:
    self->ui->obj_clean(host_root);
    self->screen = 0;
    self->header_label = 0;
    self->top_box = 0;
    self->top_label = 0;
    self->bottom_box = 0;
    self->bottom_label = 0;
    self->footer_label = 0;
    example_call_ui_stop(&s_call_ui);
    return GM_PLUGIN_ENOMEM;
}

static bool handle_bt_command(link_check_t *self,
                              const gm_plugin_event_t *event)
{
    const uint8_t *buf = event->data.bt.data;
    uint32_t len = event->data.bt.length;
    uint8_t opcode;
    uint8_t param;
    uint32_t seq_id;
    uint8_t status = STATUS_OK;

    if (event->data.bt.channel != LINK_CMD_CHANNEL) return false;
    if (buf == 0 || len < 8U || buf[0] != LINK_PROTOCOL_VERSION) {
        (void)send_telemetry(self, EVT_ACK_PONG, STATUS_INVALID, 0U);
        return true;
    }

    opcode = buf[1];
    param = buf[2];
    seq_id = read_u32_be(&buf[4]);
    self->last_seq_id = seq_id;
    self->rx_count = (uint8_t)(self->rx_count + 1U);
    self->phone_connected = true;

    switch (opcode) {
    case OP_PING:
        self->libc->snprintf(
            self->top_buf, sizeof(self->top_buf),
            "[PING #%u RECEIVED]\nPhone <-> Glasses Bluetooth link verified.",
            (unsigned int)seq_id);
        if (self->top_label != 0)
            self->ui->label_set_text(self->top_label, self->top_buf);
        break;

    case OP_SET_TOP_TRANSLATION:
        copy_utf8_payload(self, self->top_buf, sizeof(self->top_buf),
                          &buf[8], len - 8U);
        if (self->top_label != 0)
            self->ui->label_set_text(self->top_label, self->top_buf);
        break;

    case OP_SET_BOTTOM_ANSWER:
        if (self->pinned) {
            status = STATUS_PINNED_LOCKED;
        } else {
            copy_utf8_payload(self, self->bottom_buf, sizeof(self->bottom_buf),
                              &buf[8], len - 8U);
            if (self->bottom_label != 0)
                self->ui->label_set_text(self->bottom_label, self->bottom_buf);
        }
        break;

    case OP_SET_PIN:
        self->pinned = (param != 0U);
        break;

    default:
        status = STATUS_INVALID;
        break;
    }

    refresh_header(self);
    (void)send_telemetry(self, EVT_ACK_PONG, status, seq_id);
    return true;
}

static bool handle_button(link_check_t *self, const gm_plugin_event_t *event)
{
    uint8_t code = BTN_CODE_NONE;

    switch (event->data.button.action) {
    case GM_PLUGIN_BUTTON_ACTION_SINGLE:
        code = BTN_CODE_SINGLE;
        self->pinned = !self->pinned;
        break;
    case GM_PLUGIN_BUTTON_ACTION_DOUBLE:
        code = BTN_CODE_DOUBLE;
        break;
    case GM_PLUGIN_BUTTON_ACTION_TRIPLE:
        code = BTN_CODE_TRIPLE;
        break;
    case GM_PLUGIN_BUTTON_ACTION_LONG:
        code = BTN_CODE_LONG;
        self->pinned = false;
        self->rx_count = 0U;
        self->btn_count = 0U;
        self->libc->strcpy(self->top_buf, "[TOP: Live Translation Zone]\nReset from glasses temple hold.");
        self->libc->strcpy(self->bottom_buf, "[BOTTOM: Original-Language Answer]\nReady for next message.");
        if (self->top_label != 0)
            self->ui->label_set_text(self->top_label, self->top_buf);
        if (self->bottom_label != 0)
            self->ui->label_set_text(self->bottom_label, self->bottom_buf);
        break;
    case GM_PLUGIN_BUTTON_ACTION_TRIGGER:
        code = BTN_CODE_NAV;
        break;
    default:
        return false;
    }

    self->btn_count = (uint8_t)(self->btn_count + 1U);
    self->last_btn_code = code;
    refresh_header(self);
    (void)send_telemetry(self, EVT_BUTTON, STATUS_OK, 0U);
    return true;
}

static bool link_check_event(void *context, const gm_plugin_event_t *event)
{
    link_check_t *self = context;
    if (event == 0) return false;

    if (event->type == GM_PLUGIN_EVENT_CONNECTION) {
        self->phone_connected = event->data.connection.connected;
        refresh_header(self);
        if (self->phone_connected) {
            (void)send_telemetry(self, EVT_CONNECTION, STATUS_OK, 0U);
        }
        return true;
    }
    if (event->type == GM_PLUGIN_EVENT_BT_MESSAGE) {
        return handle_bt_command(self, event);
    }
    if (event->type == GM_PLUGIN_EVENT_BUTTON) {
        return handle_button(self, event);
    }
    return false;
}

static void link_check_stop(void *context)
{
    link_check_t *self = context;
    gm_plugin_lvgl_obj_t *host_root = self->ui->root_get();
    example_call_ui_stop(&s_call_ui);
    if (host_root != 0) self->ui->obj_clean(host_root);
    self->screen = 0;
    self->header_label = 0;
    self->top_box = 0;
    self->top_label = 0;
    self->bottom_box = 0;
    self->bottom_label = 0;
    self->footer_label = 0;
}

gm_plugin_result_t gm_plugin_entry(const gm_plugin_host_api_t *host,
                                   gm_plugin_descriptor_t *plugin)
{
    const gm_plugin_capabilities_t required =
        GM_PLUGIN_CAP_BLUETOOTH | GM_PLUGIN_CAP_BUTTON;

    if (host == 0 || plugin == 0) return GM_PLUGIN_EINVAL;
    if (host->struct_size < GM_PLUGIN_HOST_API_MIN_SIZE ||
        plugin->struct_size < GM_PLUGIN_DESCRIPTOR_MIN_SIZE)
        return GM_PLUGIN_EINVAL;
    if (!GM_PLUGIN_VERSION_COMPATIBLE(host->abi_version,
                                      GM_PLUGIN_ABI_MIN_VERSION))
        return GM_PLUGIN_EVERSION;
    if ((host->capabilities & required) != required ||
        host->bt_send == 0 || host->log == 0 ||
        host->display_get_info == 0 || host->graphics.lvgl == 0)
        return GM_PLUGIN_ENOTSUP;

    if (gm_plugin_libc_get(host, &s_app.libc) != GM_PLUGIN_OK)
        return GM_PLUGIN_ENOTSUP;

    s_app.host = host;
    s_app.ui = host->graphics.lvgl;
    if (s_app.ui->struct_size < GM_PLUGIN_LVGL_API_MIN_SIZE ||
        !GM_PLUGIN_VERSION_COMPATIBLE(s_app.ui->api_version,
                                      GM_PLUGIN_LVGL_API_MIN_VERSION))
        return GM_PLUGIN_EVERSION;

    s_call_ui.host = host;
    plugin->abi_version = GM_PLUGIN_ABI_MIN_VERSION;
    plugin->context = &s_app;
    plugin->on_start = link_check_start;
    plugin->on_event = link_check_event;
    plugin->on_stop = link_check_stop;
    return GM_PLUGIN_OK;
}
