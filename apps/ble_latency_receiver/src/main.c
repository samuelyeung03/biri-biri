/*
 * BLE Latency Receiver (Peripheral)
 *
 * Advertises as "LatencyRX". When the Sender connects and writes a PING
 * via the NUS RX characteristic, this board immediately echoes it back via
 * NUS TX notification so the Sender can measure round-trip time with a
 * single board's clock (no cross-board sync required).
 */

#include <zephyr/kernel.h>
#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/bluetooth/hci.h>
#include <zephyr/bluetooth/uuid.h>
#include <zephyr/bluetooth/services/nus.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/console/console.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/timer/nrf_grtc_timer.h>
#include <bluetooth/hci_vs_sdc.h>
#include <string.h>
#include <stdio.h>

/* GPIO one-way timing: pulse HIGH when PING arrives, lets Sender timestamp it */
#define GPIO_C_RX_PIN  14   /* P1.14 (LED 3) → wire to Sender P1.14 */
static const struct device *gpio1_dev;

#define DEVICE_NAME     CONFIG_BT_DEVICE_NAME
#define DEVICE_NAME_LEN (sizeof(DEVICE_NAME) - 1)
#define ROLE_NAME "RECEIVER"
#define TARGET_NAME "LatencyRLY"

enum topo_mode {
	TOPO_CURRENT = 0,
	TOPO_SWAPPED,
};

static struct bt_uuid_128 nus_rx_uuid = BT_UUID_INIT_128(
	BT_UUID_128_ENCODE(0x6E400002, 0xB5A3, 0xF393, 0xE0A9, 0xE50E24DCCA9E));
static struct bt_uuid_128 nus_tx_uuid = BT_UUID_INIT_128(
	BT_UUID_128_ENCODE(0x6E400003, 0xB5A3, 0xF393, 0xE0A9, 0xE50E24DCCA9E));

static const struct bt_data ad[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA(BT_DATA_NAME_COMPLETE, DEVICE_NAME, DEVICE_NAME_LEN),
};

/* Receiver-side controller wait tracing for C->B link. */
static atomic_t pending_seq;
static uint16_t active_conn_handle = 0xFFFF;
static uint64_t pending_submit_us;
static bool bt_stack_ready;
static bool run_started;
static enum topo_mode topo = TOPO_CURRENT;
static struct bt_conn *default_conn;
static uint16_t relay_rx_handle;
static bool relay_ready;
static char target_name[32] = TARGET_NAME;
static uint16_t pending_interval_units;
static uint16_t active_interval_units = 6;
static uint64_t last_anchor_us;

static struct bt_gatt_discover_params discover_rx_params;
static struct bt_gatt_discover_params discover_tx_params;
static struct bt_gatt_subscribe_params sub_params;
static struct bt_gatt_exchange_params mtu_params;

static void begin_receiver_run(void);
static void start_scan(void);

#define IVAL_INT(u)   ((uint32_t)(u) * 5U / 4U)
#define IVAL_FRAC(u)  (((uint32_t)(u) * 5U % 4U) * 25U)

static void apply_interval(uint16_t units)
{
	struct bt_le_conn_param param =
		BT_LE_CONN_PARAM_INIT(units, units, 0, 400);
	int err = 0;

	pending_interval_units = units;
	if (topo == TOPO_SWAPPED && default_conn) {
		err = bt_conn_le_param_update(default_conn, &param);
	}

	printk("INTERVAL_UPDATE %u.%02u ms (units=%u) err=%d\n",
	       IVAL_INT(units), IVAL_FRAC(units), units, err);
}

static uint64_t controller_to_sys_us(uint64_t controller_us)
{
	return controller_us - z_nrf_grtc_timer_startup_value_get();
}

static bool on_vs_evt(struct net_buf_simple *buf)
{
	uint8_t *subevent_code;
	sdc_hci_subevent_vs_conn_anchor_point_update_report_t *evt = NULL;
	uint32_t seq;
	uint64_t sys_anchor_us;

	subevent_code = net_buf_simple_pull_mem(buf, sizeof(*subevent_code));
	if (*subevent_code != SDC_HCI_SUBEVENT_VS_CONN_ANCHOR_POINT_UPDATE_REPORT) {
		return false;
	}

	evt = (void *)buf->data;
	if (!evt) {
		return false;
	}

	if (evt->conn_handle != active_conn_handle) {
		return true;
	}

	sys_anchor_us = controller_to_sys_us(evt->anchor_point_us);
	if (last_anchor_us != 0U) {
		uint64_t delta = sys_anchor_us - last_anchor_us;
		uint64_t exp_us = (uint64_t)active_interval_units * 1250U;
		if (exp_us > 0U && delta > ((exp_us * 3U) / 2U)) {
			printk("ANCHOR_GAP cb delta=%llu us exp=%llu us\n", delta, exp_us);
		}
	}
	last_anchor_us = sys_anchor_us;

	seq = (uint32_t)atomic_get(&pending_seq);
	if (seq == 0U) {
		return true;
	}

	/* Ignore current-event anchors; we need the next anchor after submit. */
	if (sys_anchor_us <= pending_submit_us) {
		return true;
	}

	if (!atomic_cas(&pending_seq, (atomic_val_t)seq, 0)) {
		return true;
	}

	printk("SCEC %u %llu\n", seq, sys_anchor_us);
	return true;
}

/* ── Deferred advertising restart ───────────────────────────────── */

static void adv_start_work_fn(struct k_work *work);
static K_WORK_DELAYABLE_DEFINE(adv_start_work, adv_start_work_fn);

static void adv_start_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);
	if (!run_started) {
		return;
	}
	if (topo != TOPO_CURRENT) {
		return;
	}
	bt_le_adv_stop(); /* clear any stale set; ignore error */
	int ret = bt_le_adv_start(BT_LE_ADV_CONN_FAST_1,
				  ad, ARRAY_SIZE(ad), NULL, 0);
	if (ret) {
		printk("Adv restart failed: %d — retrying in 500 ms\n", ret);
		k_work_schedule(&adv_start_work, K_MSEC(500));
	} else {
		printk("Re-advertising as '%s'\n", DEVICE_NAME);
	}
}

/* ── NUS callbacks ───────────────────────────────────────────────── */

static void nus_received(struct bt_conn *conn,
			 const void *data, uint16_t len,
			 void *ctx)
{
	/* Pulse C_RX pin so Sender can timestamp arrival of this PING at C */
	if (gpio1_dev) {
		gpio_pin_set(gpio1_dev, GPIO_C_RX_PIN, 1);
	}

	int64_t t_rx = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());

	char tmp[12];
	size_t tn = (len < sizeof(tmp) - 1U) ? len : sizeof(tmp) - 1U;
	memcpy(tmp, data, tn);
	tmp[tn] = '\0';
	unsigned int seq = 0;
	sscanf(tmp, "PING#%u", &seq);
	printk("[C RX #%04u]\n", seq);

	/* Append echo-turnaround time then echo back so sender can break down RTT */
	char buf[64];
	uint16_t n = (len < sizeof(buf) - 14U) ? len : (uint16_t)(sizeof(buf) - 14U);

	memcpy(buf, data, n);

	int64_t t_tx = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	int dc = (int)(t_tx - t_rx);
	int added = snprintf(buf + n, sizeof(buf) - n, " dc=%d", dc);
	uint16_t total = n + (uint16_t)((added > 0) ? added : 0);

	int err = bt_nus_send(conn, buf, total);
	if (!err) {
		pending_submit_us = (uint64_t)t_tx;
		printk("SQTC %u %lld\n", seq, t_tx);
		atomic_set(&pending_seq, (atomic_val_t)seq);
	}

	if (gpio1_dev) {
		gpio_pin_set(gpio1_dev, GPIO_C_RX_PIN, 0);
	}

	if (err && err != -ENOTCONN) {
		printk("echo err=%d\n", err);
	}
}

static struct bt_nus_cb nus_cb = {
	.received = nus_received,
};

static uint8_t on_notify_from_relay(struct bt_conn *conn,
				    struct bt_gatt_subscribe_params *params,
				    const void *data, uint16_t length)
{
	if (!data || topo != TOPO_SWAPPED || !default_conn || !relay_rx_handle) {
		return BT_GATT_ITER_CONTINUE;
	}

	if (gpio1_dev) {
		gpio_pin_set(gpio1_dev, GPIO_C_RX_PIN, 1);
	}

	int64_t t_rx = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	char tmp[12];
	size_t tn = (length < sizeof(tmp) - 1U) ? length : sizeof(tmp) - 1U;
	memcpy(tmp, data, tn);
	tmp[tn] = '\0';
	unsigned int seq = 0;
	sscanf(tmp, "PING#%u", &seq);
	printk("[C RX #%04u]\n", seq);

	char buf[64];
	uint16_t n = (length < sizeof(buf) - 14U) ? length : (uint16_t)(sizeof(buf) - 14U);
	memcpy(buf, data, n);
	int64_t t_tx = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	int dc = (int)(t_tx - t_rx);
	int added = snprintf(buf + n, sizeof(buf) - n, " dc=%d", dc);
	uint16_t total = n + (uint16_t)((added > 0) ? added : 0);

	int err = bt_gatt_write_without_response(default_conn, relay_rx_handle,
						 buf, total, false);
	if (!err) {
		pending_submit_us = (uint64_t)t_tx;
		printk("SQTC %u %lld\n", seq, t_tx);
		atomic_set(&pending_seq, (atomic_val_t)seq);
	}
	if (gpio1_dev) {
		gpio_pin_set(gpio1_dev, GPIO_C_RX_PIN, 0);
	}
	return BT_GATT_ITER_CONTINUE;
}

static uint8_t discover_tx_func(struct bt_conn *conn,
				const struct bt_gatt_attr *attr,
				struct bt_gatt_discover_params *params)
{
	if (!attr) {
		return BT_GATT_ITER_STOP;
	}
	const struct bt_gatt_chrc *chrc = attr->user_data;
	uint16_t tx_handle = chrc->value_handle;
	sub_params.notify = on_notify_from_relay;
	sub_params.value_handle = tx_handle;
	sub_params.ccc_handle = tx_handle + 1U;
	sub_params.value = BT_GATT_CCC_NOTIFY;
	int err = bt_gatt_subscribe(conn, &sub_params);
	if (!err || err == -EALREADY) {
		relay_ready = true;
		printk("Relay subscribed — ready\n");
	}
	return BT_GATT_ITER_STOP;
}

static uint8_t discover_rx_func(struct bt_conn *conn,
				const struct bt_gatt_attr *attr,
				struct bt_gatt_discover_params *params)
{
	if (!attr) {
		return BT_GATT_ITER_STOP;
	}
	const struct bt_gatt_chrc *chrc = attr->user_data;
	relay_rx_handle = chrc->value_handle;
	discover_tx_params.uuid = &nus_tx_uuid.uuid;
	discover_tx_params.func = discover_tx_func;
	discover_tx_params.type = BT_GATT_DISCOVER_CHARACTERISTIC;
	discover_tx_params.start_handle = BT_ATT_FIRST_ATTRIBUTE_HANDLE;
	discover_tx_params.end_handle = BT_ATT_LAST_ATTRIBUTE_HANDLE;
	bt_gatt_discover(conn, &discover_tx_params);
	return BT_GATT_ITER_STOP;
}

static void mtu_cb(struct bt_conn *conn, uint8_t att_err,
		   struct bt_gatt_exchange_params *params)
{
	ARG_UNUSED(att_err);
	ARG_UNUSED(params);
	discover_rx_params.uuid = &nus_rx_uuid.uuid;
	discover_rx_params.func = discover_rx_func;
	discover_rx_params.type = BT_GATT_DISCOVER_CHARACTERISTIC;
	discover_rx_params.start_handle = BT_ATT_FIRST_ATTRIBUTE_HANDLE;
	discover_rx_params.end_handle = BT_ATT_LAST_ATTRIBUTE_HANDLE;
	bt_gatt_discover(conn, &discover_rx_params);
}

static struct bt_le_scan_param scan_param = {
	.type = BT_LE_SCAN_TYPE_ACTIVE,
	.options = BT_LE_SCAN_OPT_NONE,
	.interval = BT_GAP_SCAN_FAST_INTERVAL,
	.window = BT_GAP_SCAN_FAST_WINDOW,
};

static bool parse_ad_name(struct bt_data *data, void *user_data)
{
	bool *found = user_data;
	size_t target_len = strlen(target_name);
	if ((data->type == BT_DATA_NAME_COMPLETE || data->type == BT_DATA_NAME_SHORTENED) &&
	    data->data_len == target_len &&
	    memcmp(data->data, target_name, data->data_len) == 0) {
		*found = true;
	}
	return !(*found);
}

static void device_found(const bt_addr_le_t *addr, int8_t rssi,
			 uint8_t type, struct net_buf_simple *ad_buf)
{
	bool found = false;
	bt_data_parse(ad_buf, parse_ad_name, &found);
	if (!found || default_conn) {
		return;
	}
	bt_le_scan_stop();
	int err = bt_conn_le_create(addr, BT_CONN_LE_CREATE_CONN,
				    BT_LE_CONN_PARAM_DEFAULT, &default_conn);
	if (err) {
		start_scan();
	}
}

static void start_scan(void)
{
	if (topo != TOPO_SWAPPED) {
		return;
	}
	int err = bt_le_scan_start(&scan_param, device_found);
	if (!err) {
		printk("Scanning for '%s'\n", target_name);
	}
}

/* ── Console command thread ─────────────────────────────────────── */

#define RX_CONSOLE_STACK 1024
K_THREAD_STACK_DEFINE(rx_console_stack, RX_CONSOLE_STACK);
static struct k_thread rx_console_thread_data;

static void begin_receiver_run(void)
{
	if (!bt_stack_ready) {
		printk("START_WAIT bt_not_ready\n");
		return;
	}
	if (run_started) {
		printk("START_OK already_running\n");
		return;
	}
	run_started = true;
	printk("START_OK role=%s topo=%s\n", ROLE_NAME,
	       topo == TOPO_CURRENT ? "CURRENT" : "SWAPPED");
	if (topo == TOPO_CURRENT) {
		k_work_schedule(&adv_start_work, K_NO_WAIT);
	} else {
		start_scan();
	}
}

static void rx_console_thread(void *p1, void *p2, void *p3)
{
	ARG_UNUSED(p1);
	ARG_UNUSED(p2);
	ARG_UNUSED(p3);

	console_init();

	char line[64];
	size_t idx = 0;

	while (1) {
		int c = console_getchar();
		unsigned int units = 0;
		char arg[32];

		if (c < 0) {
			continue;
		}
		if (c == '\r' || c == '\n') {
			if (idx == 0) {
				continue;
			}
			line[idx] = '\0';
			idx = 0;

			if (sscanf(line, "ROLE %31s", arg) == 1) {
				if (strcmp(arg, ROLE_NAME) == 0) {
					printk("ROLE_OK %s\n", ROLE_NAME);
				} else {
					printk("ROLE_ERR expected=%s got=%s\n", ROLE_NAME, arg);
				}
			} else if (sscanf(line, "INTERVAL %u", &units) == 1) {
				if (units < 6 || units > 3200) {
					printk("INTERVAL out of range (6-3200)\n");
				} else {
					apply_interval((uint16_t)units);
				}
			} else if (sscanf(line, "TOPO %31s", arg) == 1) {
				if (strcmp(arg, "CURRENT") == 0) {
					topo = TOPO_CURRENT;
					printk("TOPO_OK CURRENT\n");
				} else if (strcmp(arg, "SWAPPED") == 0) {
					topo = TOPO_SWAPPED;
					printk("TOPO_OK SWAPPED\n");
				} else {
					printk("TOPO_ERR expected=CURRENT|SWAPPED got=%s\n", arg);
				}
			} else if (sscanf(line, "PEER %31s", arg) == 1) {
				strncpy(target_name, arg, sizeof(target_name) - 1);
				target_name[sizeof(target_name) - 1] = '\0';
				printk("PEER_OK %s\n", target_name);
			} else if (strcmp(line, "START") == 0) {
				begin_receiver_run();
			} else {
				printk("Unknown cmd: '%s'\n", line);
				printk("  ROLE RECEIVER\n");
				printk("  INTERVAL <units>  (6-3200, 1 unit=1.25 ms)\n");
				printk("  TOPO CURRENT|SWAPPED\n");
				printk("  PEER <name>\n");
				printk("  START\n");
			}
		} else if (idx < sizeof(line) - 1) {
			line[idx++] = (char)c;
		}
	}
}

/* ── Connection callbacks ────────────────────────────────────────── */

static void on_connected(struct bt_conn *conn, uint8_t err)
{
	struct bt_conn_info info;
	uint16_t conn_handle;

	if (err) {
		printk("Connection error: 0x%02x\n", err);
		if (default_conn) {
			bt_conn_unref(default_conn);
			default_conn = NULL;
		}
		return;
	}

	if (!bt_hci_get_conn_handle(conn, &conn_handle)) {
		active_conn_handle = conn_handle;
	}
	bt_conn_get_info(conn, &info);
	if (info.role == BT_CONN_ROLE_CENTRAL) {
		printk("=== Connected to relay (central mode) ===\n");
		if (pending_interval_units != 0) {
			apply_interval(pending_interval_units);
		}
		mtu_params.func = mtu_cb;
		int ret = bt_gatt_exchange_mtu(conn, &mtu_params);
		if (ret) {
			mtu_cb(conn, 0, &mtu_params);
		}
	} else {
		printk("=== Sender connected ===\n");
	}
}

static void on_disconnected(struct bt_conn *conn, uint8_t reason)
{
	printk("Disconnected (reason=0x%02x) — scheduling re-advertise\n", reason);
	active_conn_handle = 0xFFFF;
	atomic_set(&pending_seq, 0);
	pending_submit_us = 0;
	/* Defer restart: give the BT stack 200 ms to fully release the
	 * advertising set that was consumed when the connection formed. */
	if (run_started) {
		if (topo == TOPO_CURRENT) {
			k_work_schedule(&adv_start_work, K_MSEC(200));
		} else {
			if (default_conn) {
				bt_conn_unref(default_conn);
				default_conn = NULL;
			}
			relay_ready = false;
			relay_rx_handle = 0;
			start_scan();
		}
	}
}

static void on_phy_updated(struct bt_conn *conn,
			   struct bt_conn_le_phy_info *info)
{
	printk("PHY updated: TX=%s RX=%s\n",
	       info->tx_phy == BT_GAP_LE_PHY_2M ? "2M" : "1M",
	       info->rx_phy == BT_GAP_LE_PHY_2M ? "2M" : "1M");
}

static void on_le_param_updated(struct bt_conn *conn, uint16_t interval,
				      uint16_t latency, uint16_t timeout)
{
	struct bt_conn_info info;
	const char *role = "?";
	active_interval_units = interval;

	if (!bt_conn_get_info(conn, &info)) {
		role = (info.role == BT_CONN_ROLE_CENTRAL) ? "CENTRAL" : "PERIPHERAL";
	}

	printk("LE param updated: role=%s topo=%s int=%u.%02u ms (u=%u) lat=%u to=%u\n",
	       role,
	       topo == TOPO_CURRENT ? "CURRENT" : "SWAPPED",
	       IVAL_INT(interval), IVAL_FRAC(interval), interval,
	       latency, timeout);
}

BT_CONN_CB_DEFINE(conn_callbacks) = {
	.connected    = on_connected,
	.disconnected = on_disconnected,
	.le_phy_updated = on_phy_updated,
	.le_param_updated = on_le_param_updated,
};

/* ── Main ────────────────────────────────────────────────────────── */

int main(void)
{
	int err;

	printk("=== BLE Latency Receiver (Peripheral) ===\n");
	printk("Echo mode: each PING is echoed back for RTT measurement.\n");

	err = bt_nus_cb_register(&nus_cb, NULL);
	if (err) {
		printk("NUS cb register failed: %d\n", err);
		return err;
	}

	err = bt_enable(NULL);
	if (err) {
		printk("bt_enable failed: %d\n", err);
		return err;
	}

	err = bt_hci_register_vnd_evt_cb(on_vs_evt);
	if (err) {
		printk("VS evt cb register failed: %d\n", err);
	}

	if (!err) {
		sdc_hci_cmd_vs_conn_anchor_point_update_event_report_enable_t enable_params = {
			.enable = true,
		};

		err = hci_vs_sdc_conn_anchor_point_update_event_report_enable(&enable_params);
		if (err) {
			printk("anchor report enable failed: %d\n", err);
		}
	}
	bt_stack_ready = true;

	/* GPIO one-way timing init — P2.10 output for C_RX pulse */
	gpio1_dev = DEVICE_DT_GET(DT_NODELABEL(gpio1));
	if (!device_is_ready(gpio1_dev)) {
		printk("gpio1 not ready — GPIO timing disabled\n");
		gpio1_dev = NULL;
	} else {
		gpio_pin_configure(gpio1_dev, GPIO_C_RX_PIN, GPIO_OUTPUT_LOW);
		printk("GPIO timing: P1.%d (C_RX) ready\n", GPIO_C_RX_PIN);
	}

	k_thread_create(&rx_console_thread_data, rx_console_stack,
			K_THREAD_STACK_SIZEOF(rx_console_stack),
			rx_console_thread, NULL, NULL, NULL,
			K_PRIO_PREEMPT(10), 0, K_NO_WAIT);

	printk("READY %s\n", ROLE_NAME);

	while (1) {
		k_sleep(K_FOREVER);
	}
}
