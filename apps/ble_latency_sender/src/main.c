/*
 * BLE Latency Sender (Central)
 *
 * Scans for "LatencyRX", connects, then every SEND_INTERVAL_MS sends
 * "PING#NNNN ts=TTTT" to NUS RX (write without response).
 * Subscribes to NUS TX notifications — the receiver echoes each PING back.
 * Round-trip time = now - ts_in_echo.  One-way ≈ RTT / 2.
 * Both measurements use the sender's own k_uptime_get(), so no cross-board
 * clock sync is required.
 *
 * Output:
 *   [RTT #0001] rtt=8.75 ms  one_way~4.37 ms  (7.5 ms interval)
 *
 * Timestamps are in microseconds (k_ticks_to_us_floor64) for 0.01 ms precision.
 */

#include <zephyr/kernel.h>
#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/bluetooth/uuid.h>
#include <zephyr/sys/printk.h>
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <zephyr/console/console.h>

/* NUS RX characteristic: central writes here → peripheral receives */
static struct bt_uuid_128 nus_rx_uuid = BT_UUID_INIT_128(
	BT_UUID_128_ENCODE(0x6E400002, 0xB5A3, 0xF393, 0xE0A9, 0xE50E24DCCA9E));

/* NUS TX characteristic: peripheral notifies here → central receives echo */
static struct bt_uuid_128 nus_tx_uuid = BT_UUID_INIT_128(
	BT_UUID_128_ENCODE(0x6E400003, 0xB5A3, 0xF393, 0xE0A9, 0xE50E24DCCA9E));

#define TARGET_NAME      "LatencyRLY"
#define SEND_INTERVAL_MS  200

static struct bt_conn *default_conn;
static uint16_t        nus_rx_handle;   /* write target (RX on peripheral) */
static uint16_t        nus_tx_handle;   /* notify source (TX on peripheral) */
static bool            nus_ready;       /* RX handle found + TX subscribed */
static uint32_t        ping_count;
static uint32_t        rtt_count;

/* Connection interval — BLE unit = 1.25 ms; 0 = use stack default */
static uint16_t pending_interval_units;

/* 1 unit = 1.25 ms = 5/4 ms.  Use quarter-ms arithmetic for lossless display.
 *   int_ms  = units * 5 / 4
 *   frac_25 = (units * 5 % 4) * 25   →  0, 25, 50, or 75
 * Format with "%u.%02u ms" to get e.g. "7.50 ms" for 6 units. */
#define IVAL_INT(u)   ((uint32_t)(u) * 5U / 4U)
#define IVAL_FRAC(u)  (((uint32_t)(u) * 5U % 4U) * 25U)

/* ── Interval update helper ──────────────────────────────────────── */

static void apply_interval(uint16_t units)
{
	struct bt_le_conn_param param =
		BT_LE_CONN_PARAM_INIT(units, units, 0, 400);

	pending_interval_units = units;

	if (default_conn) {
		int err = bt_conn_le_param_update(default_conn, &param);

		printk("INTERVAL_UPDATE %u.%02u ms (units=%u) err=%d\n",
		       IVAL_INT(units), IVAL_FRAC(units), units, err);
	} else {
		printk("INTERVAL_PENDING %u.%02u ms (units=%u) — applies on next connect\n",
		       IVAL_INT(units), IVAL_FRAC(units), units);
	}
}

/* ── Console command thread ──────────────────────────────────────── */

#define CONSOLE_STACK_SIZE 1024
K_THREAD_STACK_DEFINE(console_stack, CONSOLE_STACK_SIZE);
static struct k_thread console_thread_data;

static void console_thread(void *p1, void *p2, void *p3)
{
	ARG_UNUSED(p1); ARG_UNUSED(p2); ARG_UNUSED(p3);

	console_init();

	char line[64];
	size_t idx = 0;

	while (1) {
		int c = console_getchar();

		if (c < 0) {
			continue; /* error or no data */
		}
		if (c == '\r' || c == '\n') {
			if (idx == 0) {
				continue;
			}
			line[idx] = '\0';
			idx = 0;

			unsigned int units = 0;

			if (sscanf(line, "INTERVAL %u", &units) == 1) {
				if (units < 6 || units > 3200) {
					printk("INTERVAL out of range (6-3200 BLE units, 1 unit=1.25 ms)\n");
				} else {
					apply_interval((uint16_t)units);
				}
			} else {
				printk("Unknown cmd: '%s'\n", line);
				printk("  INTERVAL <units>  set connection interval (6-3200, 1 unit=1.25 ms)\n");
			}
		} else if (idx < sizeof(line) - 1) {
			line[idx++] = (char)c;
		}
	}
}

/* ── GATT discovery & subscription ──────────────────────────────── */

static struct bt_gatt_discover_params discover_rx_params;
static struct bt_gatt_discover_params discover_tx_params;
static struct bt_gatt_subscribe_params subscribe_params;

static uint8_t on_notify(struct bt_conn *conn,
			 struct bt_gatt_subscribe_params *params,
			 const void *data, uint16_t length)
{
	if (!data) {
		/* unsubscribed */
		return BT_GATT_ITER_STOP;
	}

	int64_t now_us = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());

	/* Echo payload is the original PING: "PING#NNNN ts=TTTT" */
	char echo[64];
	size_t copy_len = (length < sizeof(echo) - 1) ? length : sizeof(echo) - 1;
	memcpy(echo, data, copy_len);
	echo[copy_len] = '\0';

	/* Parse the ts= field (value is in microseconds) */
	const char *ts_ptr = strstr(echo, " ts=");

	if (!ts_ptr) {
		return BT_GATT_ITER_CONTINUE;
	}

	int64_t tx_us  = (int64_t)atoll(ts_ptr + 4);
	int64_t rtt_us = now_us - tx_us;
	int64_t ow_us  = rtt_us / 2;
	uint32_t n     = ++rtt_count;

	printk("[RTT #%04u] rtt=%lld.%02lld ms  one_way~%lld.%02lld ms  (%u.%02u ms interval)\n",
	       n,
	       rtt_us / 1000, (rtt_us % 1000) / 10,
	       ow_us  / 1000, (ow_us  % 1000) / 10,
	       IVAL_INT(pending_interval_units), IVAL_FRAC(pending_interval_units));

	/* Per-hop breakdown: parse db (B_fwd), dc (C_echo), db2 (B_ret) if relay present */
	const char *db_ptr  = strstr(echo, " db=");
	const char *dc_ptr  = strstr(echo, " dc=");
	const char *db2_ptr = strstr(echo, " db2=");

	if (db_ptr && dc_ptr && db2_ptr) {
		int db_us  = atoi(db_ptr  + 4);
		int dc_us  = atoi(dc_ptr  + 4);
		int db2_us = atoi(db2_ptr + 5);
		int64_t proc_us  = (int64_t)(db_us + dc_us + db2_us);
		int64_t sched_us = rtt_us - proc_us;

		printk("[BRK #%04u] sched+air=%lld.%02lld ms  "
		       "B_fwd=%d us  C_echo=%d us  B_ret=%d us\n",
		       n,
		       sched_us / 1000, (sched_us % 1000) / 10,
		       db_us, dc_us, db2_us);
	}

	return BT_GATT_ITER_CONTINUE;
}

static uint8_t discover_tx_func(struct bt_conn *conn,
				const struct bt_gatt_attr *attr,
				struct bt_gatt_discover_params *params)
{
	if (!attr) {
		if (nus_tx_handle == 0) {
			printk("NUS TX characteristic not found!\n");
		}
		return BT_GATT_ITER_STOP;
	}

	const struct bt_gatt_chrc *chrc = attr->user_data;

	nus_tx_handle = chrc->value_handle;
	printk("NUS TX handle=0x%04x — subscribing...\n", nus_tx_handle);

	/* NUS CCC descriptor is always value_handle + 1 */
	subscribe_params.notify      = on_notify;
	subscribe_params.value_handle = nus_tx_handle;
	subscribe_params.ccc_handle   = nus_tx_handle + 1U;
	subscribe_params.value        = BT_GATT_CCC_NOTIFY;

	int err = bt_gatt_subscribe(conn, &subscribe_params);

	if (err && err != -EALREADY) {
		printk("bt_gatt_subscribe failed: %d\n", err);
	} else {
		printk("Subscribed to NUS TX — ready!\n");
		nus_ready = true;
	}

	return BT_GATT_ITER_STOP;
}

static uint8_t discover_rx_func(struct bt_conn *conn,
				const struct bt_gatt_attr *attr,
				struct bt_gatt_discover_params *params)
{
	if (!attr) {
		if (nus_rx_handle == 0) {
			printk("NUS RX characteristic not found!\n");
		}
		return BT_GATT_ITER_STOP;
	}

	const struct bt_gatt_chrc *chrc = attr->user_data;

	nus_rx_handle = chrc->value_handle;
	printk("NUS RX handle=0x%04x — starting TX discovery...\n", nus_rx_handle);

	/* Phase 2: find NUS TX */
	discover_tx_params.uuid         = &nus_tx_uuid.uuid;
	discover_tx_params.func         = discover_tx_func;
	discover_tx_params.type         = BT_GATT_DISCOVER_CHARACTERISTIC;
	discover_tx_params.start_handle = BT_ATT_FIRST_ATTRIBUTE_HANDLE;
	discover_tx_params.end_handle   = BT_ATT_LAST_ATTRIBUTE_HANDLE;

	int err = bt_gatt_discover(conn, &discover_tx_params);

	if (err) {
		printk("TX discover failed: %d\n", err);
	}

	return BT_GATT_ITER_STOP;
}

/* ── MTU exchange ───────────────────────────────────────────────── */

static struct bt_gatt_exchange_params mtu_params;

static void start_nus_discovery(struct bt_conn *conn);

static void mtu_exchange_cb(struct bt_conn *conn, uint8_t att_err,
			    struct bt_gatt_exchange_params *params)
{
	if (att_err) {
		printk("MTU exchange failed: %u — continuing anyway\n", att_err);
	} else {
		printk("MTU exchange done: %u bytes\n", bt_gatt_get_mtu(conn));
	}
	start_nus_discovery(conn);
}

/* ── Scan ────────────────────────────────────────────────────────── */

static struct bt_le_scan_param scan_param = {
	.type     = BT_LE_SCAN_TYPE_ACTIVE,
	.options  = BT_LE_SCAN_OPT_NONE,
	.interval = BT_GAP_SCAN_FAST_INTERVAL,
	.window   = BT_GAP_SCAN_FAST_WINDOW,
};

static void start_scan(void);

static bool parse_ad_name(struct bt_data *data, void *user_data)
{
	bool *found = user_data;

	if ((data->type == BT_DATA_NAME_COMPLETE ||
	     data->type == BT_DATA_NAME_SHORTENED) &&
	    data->data_len == (sizeof(TARGET_NAME) - 1) &&
	    memcmp(data->data, TARGET_NAME, data->data_len) == 0) {
		*found = true;
	}
	return !(*found); /* stop iterating once found */
}

static void device_found(const bt_addr_le_t *addr, int8_t rssi,
			 uint8_t type, struct net_buf_simple *ad_buf)
{
	bool found = false;

	bt_data_parse(ad_buf, parse_ad_name, &found);
	if (!found || default_conn) {
		return;
	}

	printk("Found '%s' — connecting...\n", TARGET_NAME);
	bt_le_scan_stop();

	int err = bt_conn_le_create(addr,
				    BT_CONN_LE_CREATE_CONN,
				    BT_LE_CONN_PARAM_DEFAULT,
				    &default_conn);
	if (err) {
		printk("bt_conn_le_create failed: %d — restarting scan\n", err);
		start_scan();
	}
}

static void start_scan(void)
{
	int err = bt_le_scan_start(&scan_param, device_found);

	if (err) {
		printk("bt_le_scan_start failed: %d\n", err);
	} else {
		printk("Scanning for '%s'...\n", TARGET_NAME);
	}
}

/* ── Connection callbacks ────────────────────────────────────────── */

static struct k_work rescan_work;

static void rescan_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);
	start_scan();
}

static void start_nus_discovery(struct bt_conn *conn)
{
	/* Phase 1: discover NUS RX */
	discover_rx_params.uuid         = &nus_rx_uuid.uuid;
	discover_rx_params.func         = discover_rx_func;
	discover_rx_params.type         = BT_GATT_DISCOVER_CHARACTERISTIC;
	discover_rx_params.start_handle = BT_ATT_FIRST_ATTRIBUTE_HANDLE;
	discover_rx_params.end_handle   = BT_ATT_LAST_ATTRIBUTE_HANDLE;

	int ret = bt_gatt_discover(conn, &discover_rx_params);

	if (ret) {
		printk("RX discover failed: %d\n", ret);
	}
}

static void on_connected(struct bt_conn *conn, uint8_t err)
{
	if (err) {
		printk("Connection failed: 0x%02x\n", err);
		bt_conn_unref(default_conn);
		default_conn = NULL;
		k_work_submit(&rescan_work);
		return;
	}

	printk("=== Connected to receiver ===\n");

	/* Request 2M PHY for lower on-air time */
	bt_conn_le_phy_update(conn, BT_CONN_LE_PHY_PARAM_2M);

	if (pending_interval_units != 0) {
		apply_interval(pending_interval_units);
	}

	/* Request larger MTU so long timestamps fit (default MTU=23 → 20B payload) */
	mtu_params.func = mtu_exchange_cb;
	int ret = bt_gatt_exchange_mtu(conn, &mtu_params);

	if (ret) {
		printk("MTU exchange start failed: %d — discovering directly\n", ret);
		start_nus_discovery(conn);
	}
}

static void on_disconnected(struct bt_conn *conn, uint8_t reason)
{
	printk("Disconnected (reason=0x%02x) — restarting scan\n", reason);

	bt_conn_unref(default_conn);
	default_conn  = NULL;
	nus_rx_handle = 0;
	nus_tx_handle = 0;
	nus_ready     = false;
	ping_count    = 0;
	rtt_count     = 0;

	k_work_submit(&rescan_work);
}

BT_CONN_CB_DEFINE(conn_callbacks) = {
	.connected    = on_connected,
	.disconnected = on_disconnected,
};

/* ── Main ────────────────────────────────────────────────────────── */

int main(void)
{
	printk("=== BLE Latency Sender (Central) ===\n");
	printk("RTT mode: one-way = rtt/2, no clock sync needed.\n");

	k_work_init(&rescan_work, rescan_work_fn);

	/* Start console command thread (reads INTERVAL <ms> from serial) */
	k_thread_create(&console_thread_data, console_stack,
			K_THREAD_STACK_SIZEOF(console_stack),
			console_thread, NULL, NULL, NULL,
			K_PRIO_PREEMPT(10), 0, K_NO_WAIT);
	k_thread_name_set(&console_thread_data, "console_cmd");

	int err = bt_enable(NULL);

	if (err) {
		printk("bt_enable failed: %d\n", err);
		return err;
	}

	start_scan();

	char msg[40];

	while (1) {
		k_sleep(K_MSEC(SEND_INTERVAL_MS));

		if (!nus_ready || !default_conn) {
			continue;
		}

		uint32_t n      = ++ping_count;
		int64_t  tx_us  = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());

		snprintf(msg, sizeof(msg), "PING#%04u ts=%lld", n, tx_us);  /* ts in µs */

		err = bt_gatt_write_without_response(
			default_conn, nus_rx_handle,
			msg, (uint16_t)strlen(msg), false);

		if (err && err != -ENOTCONN && err != -ENOMEM) {
			printk("write failed: %d\n", err);
		}
	}
}
