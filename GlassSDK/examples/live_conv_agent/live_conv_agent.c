#include "../common/call_ui.h"

#include "gm_plugin_libc.h"
#include "gm_plugin_lvgl_api.h"

#define CONV_CMD_CHANNEL 0x4341U   /* 17217 */
#define CONV_STATE_CHANNEL 0x4342U /* 17218 */
#define CONV_PROTOCOL_VERSION 1U

#define OP_SYNC_STATE 1U
#define OP_UPDATE_TRANSLATION 2U
#define OP_UPDATE_RESEARCH_STATUS 3U
#define OP_PUSH_ANSWER_CARD 4U
#define OP_CLEAR_HUD 5U

#define EVT_ACK 1U
#define EVT_USER_ACTION 2U
#define EVT_CONNECTION 3U

#define STATUS_OK 0U
#define STATUS_QUEUED_WHILE_PINNED 1U
#define STATUS_INVALID 2U

#define ACT_NONE 0U
#define ACT_PIN_TOGGLED 1U
#define ACT_NEXT_CARD 2U
#define ACT_MIC_TOGGLE_REQ 3U
#define ACT_RESET_HUD 4U

#define SCREEN_MARGIN 14
#define HEADER_H 24
#define FOOTER_H 22
#define ZONE_GAP 6

#define MAX_TRANS_BYTES 220U
#define MAX_STATUS_BYTES 96U
#define MAX_CARD_BYTES 320U
#define CARD_SLOTS 3U

typedef struct {
    const gm_plugin_host_api_t *host;
    const gm_plugin_lvgl_api_t *ui;
    const gm_plugin_libc_extension_api_t *libc;

    gm_plugin_lvgl_obj_t *screen;
    gm_plugin_lvgl_obj_t *header_label;
    gm_plugin_lvgl_obj_t *top_box;
    gm_plugin_lvgl_obj_t *top_label;
    gm_plugin_lvgl_obj_t *bottom_box;
    gm_plugin_lvgl_obj_t *research_label;
    gm_plugin_lvgl_obj_t *answer_label;
    gm_plugin_lvgl_obj_t *footer_label;

    bool phone_connected;
    bool mic_active;
    bool pinned;
    bool trans_is_final;

    uint8_t card_count;
    uint8_t latest_slot;
    uint8_t viewed_slot;
    uint8_t queued_unread;
    uint8_t rx_count;

    char header_buf[112];
    char trans_buf[MAX_TRANS_BYTES + 1U];
    char status_buf[MAX_STATUS_BYTES + 1U];
    char cards[CARD_SLOTS][MAX_CARD_BYTES + 1U];
    uint8_t tx_pkt[16];
} live_conv_t;

static live_conv_t s_conv;
static example_call_ui_t s_call_ui;

#define s_num gm_plugin_lvgl_style_number
#define s_col gm_plugin_lvgl_style_color

static void set_prop(live_conv_t *self, gm_plugin_lvgl_obj_t *obj,
                     gm_plugin_lvgl_style_prop_t prop,
                     gm_plugin_lvgl_style_value_t val)
{
    self->ui->style_set(obj, prop, val, GM_PLUGIN_LVGL_SELECTOR_MAIN);
}

static void style_card(live_conv_t *self, gm_plugin_lvgl_obj_t *obj,
                       uint8_t bg, uint8_t border_col, uint8_t border_w,
                       uint8_t radius, int32_t pad)
{
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_BG_COLOR, s_col(bg));
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_BG_OPA, s_num(255));
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_BORDER_COLOR, s_col(border_col));
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_BORDER_OPA, s_num(255));
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_BORDER_WIDTH, s_num(border_w));
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_RADIUS, s_num(radius));
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_PAD_TOP, s_num(pad));
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_PAD_BOTTOM, s_num(pad));
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_PAD_LEFT, s_num(pad + 4));
    set_prop(self, obj, GM_PLUGIN_LVGL_STYLE_PAD_RIGHT, s_num(pad + 4));
    self->ui->obj_clear_flag(obj, GM_PLUGIN_LVGL_FLAG_SCROLLABLE);
}

static gm_plugin_lvgl_obj_t *new_label(live_conv_t *self,
                                       gm_plugin_lvgl_obj_t *parent,
                                       const char *text,
                                       uint8_t shade,
                                       uint8_t align,
                                       bool use_large_font)
{
    gm_plugin_lvgl_obj_t *lbl = self->ui->label_create(parent);
    if (lbl == 0) return 0;
    self->ui->label_set_long_mode(lbl, GM_PLUGIN_LVGL_LABEL_WRAP);
    self->ui->label_set_text(lbl, text);
    set_prop(self, lbl, GM_PLUGIN_LVGL_STYLE_TEXT_COLOR, s_col(shade));
    set_prop(self, lbl, GM_PLUGIN_LVGL_STYLE_TEXT_ALIGN, s_num(align));
    if (use_large_font && self->ui->font_large != 0) {
        gm_plugin_lvgl_style_value_t fv = {0};
        fv.ptr = self->ui->font_large;
        set_prop(self, lbl, GM_PLUGIN_LVGL_STYLE_TEXT_FONT, fv);
    }
    return lbl;
}

static uint32_t read_u32_be(const uint8_t *src)
{
    return ((uint32_t)src[0] << 24) |
           ((uint32_t)src[1] << 16) |
           ((uint32_t)src[2] << 8) |
           (uint32_t)src[3];
}

static void write_u32_be(uint8_t *dst, uint32_t val)
{
    dst[0] = (uint8_t)((val >> 24) & 0xFFU);
    dst[1] = (uint8_t)((val >> 16) & 0xFFU);
    dst[2] = (uint8_t)((val >> 8) & 0xFFU);
    dst[3] = (uint8_t)(val & 0xFFU);
}

static void copy_str_bounded(live_conv_t *self, char *dst, size_t cap,
                             const uint8_t *src, uint32_t len)
{
    uint32_t n = len;
    if (n >= (uint32_t)cap) n = (uint32_t)cap - 1U;
    if (n > 0U) self->libc->memcpy(dst, src, n);
    dst[n] = '\0';
}

static void refresh_ui(live_conv_t *self)
{
    const char *link_tag = !self->phone_connected
                               ? "DISCONNECTED"
                               : (self->mic_active ? "MIC LIVE" : "STANDBY");

    if (self->header_label != 0) {
        if (self->queued_unread > 0U) {
            self->libc->snprintf(
                self->header_buf, sizeof(self->header_buf),
                "%s | %s (+%u NEW) | CARD %u/%u",
                link_tag,
                self->pinned ? "PINNED" : "LIVE",
                (unsigned int)self->queued_unread,
                (unsigned int)(self->card_count > 0U ? (self->viewed_slot + 1U) : 0U),
                (unsigned int)self->card_count);
        } else {
            self->libc->snprintf(
                self->header_buf, sizeof(self->header_buf),
                "%s | %s | CARD %u/%u",
                link_tag,
                self->pinned ? "PINNED" : "LIVE",
                (unsigned int)(self->card_count > 0U ? (self->viewed_slot + 1U) : 0U),
                (unsigned int)self->card_count);
        }
        self->ui->label_set_text(self->header_label, self->header_buf);
    }

    if (self->top_label != 0) {
        set_prop(self, self->top_label, GM_PLUGIN_LVGL_STYLE_TEXT_COLOR,
                 s_col(self->trans_is_final ? 0xD8 : 0xA8));
        self->ui->label_set_text(self->top_label, self->trans_buf);
    }

    if (self->research_label != 0) {
        self->ui->label_set_text(self->research_label, self->status_buf);
    }

    if (self->answer_label != 0) {
        if (self->card_count > 0U) {
            self->ui->label_set_text(self->answer_label,
                                     self->cards[self->viewed_slot]);
        } else {
            self->ui->label_set_text(
                self->answer_label,
                "Researched reply in speaker's language will appear here.");
        }
    }

    if (self->bottom_box != 0) {
        set_prop(self, self->bottom_box, GM_PLUGIN_LVGL_STYLE_BORDER_COLOR,
                 s_col(self->pinned ? 0xFF : 0x98));
        set_prop(self, self->bottom_box, GM_PLUGIN_LVGL_STYLE_BORDER_WIDTH,
                 s_num(self->pinned ? 3 : 2));
    }
}

static void reset_default_texts(live_conv_t *self)
{
    self->card_count = 0U;
    self->latest_slot = 0U;
    self->viewed_slot = 0U;
    self->queued_unread = 0U;
    self->pinned = false;
    self->trans_is_final = true;
    self->libc->strcpy(self->trans_buf,
                       "Live translation stream ready. Start mic or test from phone.");
    self->libc->strcpy(self->status_buf, "AGENT: Idle — listening for questions");
    self->cards[0][0] = '\0';
}

static void send_uplink(live_conv_t *self, uint8_t event_type,
                        uint8_t status_code, uint32_t echo_seq,
                        uint8_t action_code)
{
    uint8_t flags = 0U;
    uint8_t bat = 100U;

    if (self->pinned) flags |= 0x01U;
    if (self->mic_active) flags |= 0x02U;
    if ((self->host->capabilities & GM_PLUGIN_CAP_DEVICE_STATE) != 0U) {
        if (self->host->wearing != 0 && self->host->wearing())
            flags |= 0x04U;
        if (self->host->battery_charging != 0 && self->host->battery_charging())
            flags |= 0x08U;
        if (self->host->battery_percent != 0)
            bat = self->host->battery_percent();
    }

    self->tx_pkt[0] = CONV_PROTOCOL_VERSION;
    self->tx_pkt[1] = event_type;
    self->tx_pkt[2] = status_code;
    self->tx_pkt[3] = flags;
    write_u32_be(&self->tx_pkt[4], echo_seq);
    self->tx_pkt[8] = action_code;
    self->tx_pkt[9] = self->viewed_slot;
    self->tx_pkt[10] = self->card_count;
    self->tx_pkt[11] = self->queued_unread;
    self->tx_pkt[12] = self->rx_count;
    self->tx_pkt[13] = bat;
    self->tx_pkt[14] = 0U;
    self->tx_pkt[15] = 0U;

    (void)self->host->bt_send(CONV_STATE_CHANNEL, self->tx_pkt,
                              sizeof(self->tx_pkt));
}

static gm_plugin_result_t live_conv_start(void *context)
{
    live_conv_t *self = context;
    gm_plugin_display_info_t display;
    gm_plugin_lvgl_obj_t *root;
    int16_t inner_w;
    int16_t body_h;
    int16_t top_h;
    int16_t bottom_h;
    gm_plugin_result_t call_res = example_call_ui_start(&s_call_ui);
    if (call_res != GM_PLUGIN_OK) return call_res;

    root = self->ui->root_get();
    if (root == 0 ||
        self->host->display_get_info(&display) != GM_PLUGIN_OK ||
        display.width < 260U || display.height < 200U) {
        example_call_ui_stop(&s_call_ui);
        return GM_PLUGIN_ESTATE;
    }

    if (self->trans_buf[0] == '\0') {
        reset_default_texts(self);
    }

    self->ui->obj_clean(root);
    self->screen = self->ui->obj_create(root);
    if (self->screen == 0) goto oom;
    self->ui->obj_set_size(self->screen, display.width, display.height);
    self->ui->obj_align(self->screen, GM_PLUGIN_LVGL_ALIGN_CENTER, 0, 0);
    style_card(self, self->screen, 0x00, 0x00, 0, 0, 0);

    inner_w = (int16_t)display.width - SCREEN_MARGIN * 2;
    body_h = (int16_t)display.height - SCREEN_MARGIN * 2 - HEADER_H -
             FOOTER_H - ZONE_GAP * 2;
    top_h = (int16_t)((body_h * 34) / 100);
    bottom_h = body_h - top_h - ZONE_GAP;

    self->header_label = new_label(self, self->screen, "", 0xB8,
                                   GM_PLUGIN_LVGL_TEXT_ALIGN_LEFT, false);
    self->top_box = self->ui->obj_create(self->screen);
    self->bottom_box = self->ui->obj_create(self->screen);
    self->footer_label = new_label(
        self, self->screen,
        "1x: Pin Answer | 2x: Cycle Card | 3x: Mic Pause | Hold: Clear",
        0x70, GM_PLUGIN_LVGL_TEXT_ALIGN_CENTER, false);
    if (self->header_label == 0 || self->top_box == 0 ||
        self->bottom_box == 0 || self->footer_label == 0)
        goto oom;

    self->ui->obj_set_size(self->header_label, inner_w, HEADER_H);
    self->ui->obj_align(self->header_label, GM_PLUGIN_LVGL_ALIGN_TOP_MID,
                        0, SCREEN_MARGIN - 4);

    self->ui->obj_set_size(self->top_box, inner_w, top_h);
    self->ui->obj_align(self->top_box, GM_PLUGIN_LVGL_ALIGN_TOP_MID,
                        0, SCREEN_MARGIN + HEADER_H);
    style_card(self, self->top_box, 0x08, 0x58, 1, 6, 6);

    self->ui->obj_set_size(self->bottom_box, inner_w, bottom_h);
    self->ui->obj_align(self->bottom_box, GM_PLUGIN_LVGL_ALIGN_TOP_MID,
                        0, SCREEN_MARGIN + HEADER_H + top_h + ZONE_GAP);
    style_card(self, self->bottom_box, 0x10, 0x98, 2, 8, 8);

    self->ui->obj_set_size(self->footer_label, inner_w, FOOTER_H);
    self->ui->obj_align(self->footer_label, GM_PLUGIN_LVGL_ALIGN_BOTTOM_MID,
                        0, -6);

    self->top_label = new_label(self, self->top_box, self->trans_buf, 0xD0,
                                GM_PLUGIN_LVGL_TEXT_ALIGN_LEFT, false);
    self->research_label = new_label(self, self->bottom_box, self->status_buf,
                                     0x98, GM_PLUGIN_LVGL_TEXT_ALIGN_LEFT, false);
    self->answer_label = new_label(self, self->bottom_box, "", 0xFF,
                                   GM_PLUGIN_LVGL_TEXT_ALIGN_LEFT, true);
    if (self->top_label == 0 || self->research_label == 0 ||
        self->answer_label == 0)
        goto oom;

    self->ui->obj_set_size(self->top_label, inner_w - 20, top_h - 12);
    self->ui->obj_align(self->top_label, GM_PLUGIN_LVGL_ALIGN_TOP_LEFT, 0, 0);

    self->ui->obj_set_size(self->research_label, inner_w - 24, 22);
    self->ui->obj_align(self->research_label, GM_PLUGIN_LVGL_ALIGN_TOP_LEFT, 0, 0);

    self->ui->obj_set_size(self->answer_label, inner_w - 24, bottom_h - 38);
    self->ui->obj_align(self->answer_label, GM_PLUGIN_LVGL_ALIGN_TOP_LEFT, 0, 24);

    refresh_ui(self);
    return GM_PLUGIN_OK;

oom:
    self->ui->obj_clean(root);
    self->screen = 0;
    self->header_label = 0;
    self->top_box = 0;
    self->top_label = 0;
    self->bottom_box = 0;
    self->research_label = 0;
    self->answer_label = 0;
    self->footer_label = 0;
    example_call_ui_stop(&s_call_ui);
    return GM_PLUGIN_ENOMEM;
}

static void push_card(live_conv_t *self, const uint8_t *src, uint32_t len,
                      uint8_t *out_status)
{
    uint8_t next_slot;
    if (self->card_count == 0U) {
        next_slot = 0U;
        self->card_count = 1U;
    } else {
        next_slot = (uint8_t)((self->latest_slot + 1U) % CARD_SLOTS);
        if (self->card_count < CARD_SLOTS) {
            self->card_count = (uint8_t)(self->card_count + 1U);
        }
    }
    copy_str_bounded(self, self->cards[next_slot],
                     sizeof(self->cards[next_slot]), src, len);
    self->latest_slot = next_slot;

    if (self->pinned) {
        if (self->queued_unread < CARD_SLOTS) {
            self->queued_unread = (uint8_t)(self->queued_unread + 1U);
        }
        *out_status = STATUS_QUEUED_WHILE_PINNED;
    } else {
        self->viewed_slot = next_slot;
        self->queued_unread = 0U;
        *out_status = STATUS_OK;
    }
}

static bool on_bt_message(live_conv_t *self, const gm_plugin_event_t *event)
{
    const uint8_t *buf = event->data.bt.data;
    uint32_t len = event->data.bt.length;
    uint8_t opcode;
    uint8_t p1;
    uint8_t p2;
    uint32_t seq;
    uint8_t status = STATUS_OK;

    if (event->data.bt.channel != CONV_CMD_CHANNEL) return false;
    if (buf == 0 || len < 8U || buf[0] != CONV_PROTOCOL_VERSION) {
        send_uplink(self, EVT_ACK, STATUS_INVALID, 0U, ACT_NONE);
        return true;
    }

    opcode = buf[1];
    p1 = buf[2];
    p2 = buf[3];
    seq = read_u32_be(&buf[4]);
    self->rx_count = (uint8_t)(self->rx_count + 1U);
    self->phone_connected = true;

    switch (opcode) {
    case OP_SYNC_STATE:
        self->mic_active = (p1 != 0U);
        if (p2 == 1U) {
            self->pinned = false;
            self->viewed_slot = self->latest_slot;
            self->queued_unread = 0U;
        } else if (p2 == 2U) {
            self->pinned = true;
        }
        break;

    case OP_UPDATE_TRANSLATION:
        self->trans_is_final = (p1 != 0U);
        copy_str_bounded(self, self->trans_buf, sizeof(self->trans_buf),
                         &buf[8], len - 8U);
        break;

    case OP_UPDATE_RESEARCH_STATUS:
        copy_str_bounded(self, self->status_buf, sizeof(self->status_buf),
                         &buf[8], len - 8U);
        break;

    case OP_PUSH_ANSWER_CARD:
        push_card(self, &buf[8], len - 8U, &status);
        break;

    case OP_CLEAR_HUD:
        reset_default_texts(self);
        break;

    default:
        status = STATUS_INVALID;
        break;
    }

    refresh_ui(self);
    send_uplink(self, EVT_ACK, status, seq, ACT_NONE);
    return true;
}

static bool on_button(live_conv_t *self, const gm_plugin_event_t *event)
{
    uint8_t action = ACT_NONE;

    switch (event->data.button.action) {
    case GM_PLUGIN_BUTTON_ACTION_SINGLE:
        self->pinned = !self->pinned;
        if (!self->pinned && self->queued_unread > 0U) {
            self->viewed_slot = self->latest_slot;
            self->queued_unread = 0U;
        }
        action = ACT_PIN_TOGGLED;
        break;

    case GM_PLUGIN_BUTTON_ACTION_DOUBLE:
        if (self->card_count > 1U) {
            self->viewed_slot =
                (uint8_t)((self->viewed_slot + 1U) % self->card_count);
            if (self->viewed_slot == self->latest_slot) {
                self->queued_unread = 0U;
            }
        }
        action = ACT_NEXT_CARD;
        break;

    case GM_PLUGIN_BUTTON_ACTION_TRIPLE:
        action = ACT_MIC_TOGGLE_REQ;
        break;

    case GM_PLUGIN_BUTTON_ACTION_LONG:
        reset_default_texts(self);
        action = ACT_RESET_HUD;
        break;

    case GM_PLUGIN_BUTTON_ACTION_TRIGGER:
        if (event->data.button.button == GM_PLUGIN_BUTTON_RIGHT ||
            event->data.button.button == GM_PLUGIN_BUTTON_DOWN ||
            event->data.button.button == GM_PLUGIN_BUTTON_PAGE_DOWN) {
            if (self->card_count > 1U) {
                self->viewed_slot =
                    (uint8_t)((self->viewed_slot + 1U) % self->card_count);
                self->queued_unread = 0U;
            }
            action = ACT_NEXT_CARD;
        } else if (event->data.button.button == GM_PLUGIN_BUTTON_UP ||
                   event->data.button.button == GM_PLUGIN_BUTTON_LEFT) {
            self->pinned = !self->pinned;
            if (!self->pinned && self->queued_unread > 0U) {
                self->viewed_slot = self->latest_slot;
                self->queued_unread = 0U;
            }
            action = ACT_PIN_TOGGLED;
        } else {
            return false;
        }
        break;

    default:
        return false;
    }

    refresh_ui(self);
    send_uplink(self, EVT_USER_ACTION, STATUS_OK, 0U, action);
    return true;
}

static bool live_conv_event(void *context, const gm_plugin_event_t *event)
{
    live_conv_t *self = context;
    if (event == 0) return false;

    if (event->type == GM_PLUGIN_EVENT_CONNECTION) {
        self->phone_connected = event->data.connection.connected;
        if (!self->phone_connected) self->mic_active = false;
        refresh_ui(self);
        if (self->phone_connected) {
            send_uplink(self, EVT_CONNECTION, STATUS_OK, 0U, ACT_NONE);
        }
        return true;
    }
    if (event->type == GM_PLUGIN_EVENT_BT_MESSAGE) {
        return on_bt_message(self, event);
    }
    if (event->type == GM_PLUGIN_EVENT_BUTTON) {
        return on_button(self, event);
    }
    return false;
}

static void live_conv_stop(void *context)
{
    live_conv_t *self = context;
    gm_plugin_lvgl_obj_t *root = self->ui->root_get();
    example_call_ui_stop(&s_call_ui);
    if (root != 0) self->ui->obj_clean(root);
    self->screen = 0;
    self->header_label = 0;
    self->top_box = 0;
    self->top_label = 0;
    self->bottom_box = 0;
    self->research_label = 0;
    self->answer_label = 0;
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

    if (gm_plugin_libc_get(host, &s_conv.libc) != GM_PLUGIN_OK)
        return GM_PLUGIN_ENOTSUP;

    s_conv.host = host;
    s_conv.ui = host->graphics.lvgl;
    if (s_conv.ui->struct_size < GM_PLUGIN_LVGL_API_MIN_SIZE ||
        !GM_PLUGIN_VERSION_COMPATIBLE(s_conv.ui->api_version,
                                      GM_PLUGIN_LVGL_API_MIN_VERSION))
        return GM_PLUGIN_EVERSION;

    s_call_ui.host = host;
    plugin->abi_version = GM_PLUGIN_ABI_MIN_VERSION;
    plugin->context = &s_conv;
    plugin->on_start = live_conv_start;
    plugin->on_event = live_conv_event;
    plugin->on_stop = live_conv_stop;
    return GM_PLUGIN_OK;
}
