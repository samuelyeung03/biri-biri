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
#include <zephyr/bluetooth/hci.h>
#include <zephyr/bluetooth/uuid.h>
#include <zephyr/bluetooth/services/nus.h>
#include <zephyr/sys/printk.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/drivers/timer/nrf_grtc_timer.h>
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <zephyr/console/console.h>
#include <zephyr/random/random.h>
#include <bluetooth/hci_vs_sdc.h>

/* GPIO one-way timing inputs */
#define PIN_B_FWD  11   /* Relay → Sender:   P1.11 (gpio1) — PING arrived at B from A */
#define PIN_B_RET  12   /* Relay → Sender:   P1.12 (gpio1) — echo arrived at B from C */
#define PIN_C_RX   14   /* Receiver P1.14 (LED 3, gpio1) → Sender P1.14 — PING arrived at C from B */

#define GPIO_EDGE_TIMEOUT_MS  1000  /* per-edge wait; soft fallback on timeout */
#define ECHO_TIMEOUT_MS       3000  /* max wait for BLE echo */

/* NUS RX characteristic: central writes here → peripheral receives */
static struct bt_uuid_128 nus_rx_uuid = BT_UUID_INIT_128(
	BT_UUID_128_ENCODE(0x6E400002, 0xB5A3, 0xF393, 0xE0A9, 0xE50E24DCCA9E));

/* NUS TX characteristic: peripheral notifies here → central receives echo */
static struct bt_uuid_128 nus_tx_uuid = BT_UUID_INIT_128(
	BT_UUID_128_ENCODE(0x6E400003, 0xB5A3, 0xF393, 0xE0A9, 0xE50E24DCCA9E));

#define TARGET_NAME      "LatencyRLY"
#define SEND_INTERVAL_MS       250
#define SEND_INTERVAL_JITTER_MS  230  /* sleep 20–480 ms to avoid phase-lock with CI */

#define ROLE_NAME "SENDER"

enum topo_mode {
	TOPO_CURRENT = 0,
	TOPO_SWAPPED,
};

static struct bt_conn *default_conn;
static uint16_t        nus_rx_handle;   /* write target (RX on peripheral) */
static uint16_t        nus_tx_handle;   /* notify source (TX on peripheral) */
static bool            nus_ready;       /* RX handle found + TX subscribed */
static uint32_t        ping_count;
static uint32_t        rtt_count;

/* Controller-wait tracing: packet seq waiting for next conn event callback. */
static atomic_t        pending_conn_event_seq;
static uint16_t        active_conn_handle = 0xFFFF;

/* Connection interval — BLE unit = 1.25 ms; 0 = use stack default */
static uint16_t pending_interval_units;
static bool bt_stack_ready;
static bool run_started;
static char target_name[32] = TARGET_NAME;
static enum topo_mode topo = TOPO_CURRENT;
static bool notif_ready;

static const struct bt_data ad[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA(BT_DATA_NAME_COMPLETE, CONFIG_BT_DEVICE_NAME,
		sizeof(CONFIG_BT_DEVICE_NAME) - 1),
};

static bool on_vs_evt(struct net_buf_simple *buf);
static void start_scan(void);
static void start_adv(void);
static void report_echo(const void *data, uint16_t length);
static void nus_server_received(struct bt_conn *conn,
				 const void *data, uint16_t len, void *ctx);
static void nus_server_notif_enabled(bool enabled, void *ctx);
static struct bt_nus_cb nus_server_cb = {
	.received = nus_server_received,
	.notif_enabled = nus_server_notif_enabled,
};

static void begin_sender_run(void)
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
	printk("START_OK role=%s topo=%s peer=%s\n", ROLE_NAME,
	       topo == TOPO_CURRENT ? "CURRENT" : "SWAPPED", target_name);
	if (topo == TOPO_CURRENT) {
		start_scan();
	} else {
		start_adv();
	}
}

/* 1 unit = 1.25 ms = 5/4 ms.  Use quarter-ms arithmetic for lossless display.
 *   int_ms  = units * 5 / 4
 *   frac_25 = (units * 5 % 4) * 25   →  0, 25, 50, or 75
 * Format with "%u.%02u ms" to get e.g. "7.50 ms" for 6 units. */
#define IVAL_INT(u)   ((uint32_t)(u) * 5U / 4U)
#define IVAL_FRAC(u)  (((uint32_t)(u) * 5U % 4U) * 25U)

/* ── GPIO one-way timing ─────────────────────────────────────────── */
static const struct device *gpio1_dev;  /* P1.11 B_FWD, P1.12 B_RET, P1.02 C_RX */
static volatile int64_t t_b_fwd_us;
static volatile int64_t t_c_rx_us;
static volatile int64_t t_b_ret_us;
static volatile int64_t g_echo_arrive_us;
static K_SEM_DEFINE(sem_b_fwd, 0, 1);
static K_SEM_DEFINE(sem_c_rx,  0, 1);
static K_SEM_DEFINE(sem_b_ret, 0, 1);
static K_SEM_DEFINE(sem_echo,  0, 1);
static struct gpio_callback cb_b_fwd, cb_c_rx, cb_b_ret;

static void isr_b_fwd(const struct device *dev, struct gpio_callback *cb,
		      uint32_t pins)
{
	ARG_UNUSED(dev); ARG_UNUSED(cb); ARG_UNUSED(pins);
	t_b_fwd_us = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	k_sem_give(&sem_b_fwd);
}

static void isr_c_rx(const struct device *dev, struct gpio_callback *cb,
		     uint32_t pins)
{
	ARG_UNUSED(dev); ARG_UNUSED(cb); ARG_UNUSED(pins);
	t_c_rx_us = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	k_sem_give(&sem_c_rx);
}

static void isr_b_ret(const struct device *dev, struct gpio_callback *cb,
		      uint32_t pins)
{
	ARG_UNUSED(dev); ARG_UNUSED(cb); ARG_UNUSED(pins);
	t_b_ret_us = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	k_sem_give(&sem_b_ret);
}

static void report_echo(const void *data, uint16_t length)
{
	int64_t now_us = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	char echo[64];
	size_t copy_len = (length < sizeof(echo) - 1) ? length : sizeof(echo) - 1;
	memcpy(echo, data, copy_len);
	echo[copy_len] = '\0';

	const char *ts_ptr = strstr(echo, " ts=");
	if (!ts_ptr) {
		return;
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

	g_echo_arrive_us = now_us;
	k_sem_give(&sem_echo);
}

static void nus_server_received(struct bt_conn *conn,
				 const void *data, uint16_t len, void *ctx)
{
	ARG_UNUSED(conn);
	ARG_UNUSED(ctx);
	if (topo != TOPO_SWAPPED) {
		return;
	}
	report_echo(data, len);
}

static void nus_server_notif_enabled(bool enabled, void *ctx)
{
	ARG_UNUSED(ctx);
	notif_ready = enabled;
	printk("NUS notify %s\n", enabled ? "enabled" : "disabled");
}

/* ── Interval update helper ──────────────────────────────────────── */

static void apply_interval(uint16_t units)
{
	struct bt_le_conn_param param =
		BT_LE_CONN_PARAM_INIT(units, units, 0, 400);

	pending_interval_units = units;
	if (topo == TOPO_SWAPPED) {
		/* In swapped mode relay is central for A<->B and owns CI updates.
		 * Emit a confirmation marker so host tooling can proceed. */
		printk("INTERVAL_UPDATE %u.%02u ms (units=%u) err=%d\n",
		       IVAL_INT(units), IVAL_FRAC(units), units, 0);
		return;
	}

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
			char arg[32];

			if (sscanf(line, "INTERVAL %u", &units) == 1) {
				if (units < 6 || units > 3200) {
					printk("INTERVAL out of range (6-3200 BLE units, 1 unit=1.25 ms)\n");
				} else {
					apply_interval((uint16_t)units);
				}
			} else if (sscanf(line, "ROLE %31s", arg) == 1) {
				if (strcmp(arg, ROLE_NAME) == 0) {
					printk("ROLE_OK %s\n", ROLE_NAME);
				} else {
					printk("ROLE_ERR expected=%s got=%s\n", ROLE_NAME, arg);
				}
			} else if (sscanf(line, "PEER %31s", arg) == 1) {
				strncpy(target_name, arg, sizeof(target_name) - 1);
				target_name[sizeof(target_name) - 1] = '\0';
				printk("PEER_OK %s\n", target_name);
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
			} else if (strcmp(line, "START") == 0) {
				begin_sender_run();
			} else {
				printk("Unknown cmd: '%s'\n", line);
				printk("  INTERVAL <units>  set connection interval (6-3200, 1 unit=1.25 ms)\n");
				printk("  ROLE SENDER\n");
				printk("  TOPO CURRENT|SWAPPED\n");
				printk("  PEER <name>\n");
				printk("  START\n");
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

	report_echo(data, length);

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

static bool parse_ad_name(struct bt_data *data, void *user_data)
{
	bool *found = user_data;
	size_t target_len = strlen(target_name);

	if ((data->type == BT_DATA_NAME_COMPLETE ||
	     data->type == BT_DATA_NAME_SHORTENED) &&
	    data->data_len == target_len &&
	    memcmp(data->data, target_name, data->data_len) == 0) {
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

	printk("Found '%s' — connecting...\n", target_name);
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
		printk("Scanning for '%s'...\n", target_name);
	}
}

static void start_adv(void)
{
	int err = bt_le_adv_start(BT_LE_ADV_CONN_FAST_1, ad, ARRAY_SIZE(ad), NULL, 0);
	if (err && err != -EALREADY) {
		printk("adv start failed: %d\n", err);
	} else if (!err) {
		printk("Advertising as '%s'\n", CONFIG_BT_DEVICE_NAME);
	}
}

/* ── Connection callbacks ────────────────────────────────────────── */

static struct k_work rescan_work;

static void rescan_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);
	if (!run_started) {
		return;
	}
	if (topo == TOPO_CURRENT) {
		start_scan();
	} else {
		start_adv();
	}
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
	struct bt_conn_info info;
	uint16_t conn_handle;

	if (err) {
		printk("Connection failed: 0x%02x\n", err);
		bt_conn_unref(default_conn);
		default_conn = NULL;
		k_work_submit(&rescan_work);
		return;
	}

	bt_conn_get_info(conn, &info);
	if (info.role == BT_CONN_ROLE_PERIPHERAL) {
		default_conn = bt_conn_ref(conn);
		nus_ready = true;
		notif_ready = false;
		printk("=== Connected (peripheral mode) ===\n");
	} else {
		printk("=== Connected to receiver ===\n");
	}

	/* Request 2M PHY for lower on-air time */
	bt_conn_le_phy_update(conn, BT_CONN_LE_PHY_PARAM_2M);

	if (!bt_hci_get_conn_handle(conn, &conn_handle)) {
		active_conn_handle = conn_handle;
	}

	if (pending_interval_units != 0) {
		apply_interval(pending_interval_units);
	}

	if (info.role == BT_CONN_ROLE_CENTRAL) {
		mtu_params.func = mtu_exchange_cb;
		int ret = bt_gatt_exchange_mtu(conn, &mtu_params);

		if (ret) {
			printk("MTU exchange start failed: %d — discovering directly\n", ret);
			start_nus_discovery(conn);
		}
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
	notif_ready   = false;
	ping_count    = 0;
	rtt_count     = 0;
	atomic_set(&pending_conn_event_seq, 0);
	active_conn_handle = 0xFFFF;

	if (run_started) {
		k_work_submit(&rescan_work);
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

	if (!bt_conn_get_info(conn, &info)) {
		role = (info.role == BT_CONN_ROLE_CENTRAL) ? "CENTRAL" : "PERIPHERAL";
	}

	printk("LE param updated: role=%s topo=%s int=%u.%02u ms (u=%u) lat=%u to=%u\n",
	       role,
	       topo == TOPO_CURRENT ? "CURRENT" : "SWAPPED",
	       IVAL_INT(interval), IVAL_FRAC(interval), interval,
	       latency, timeout);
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

	seq = (uint32_t)atomic_get(&pending_conn_event_seq);
	if (seq == 0U) {
		return true;
	}

	if (!atomic_cas(&pending_conn_event_seq, (atomic_val_t)seq, 0)) {
		return true;
	}

	sys_anchor_us = controller_to_sys_us(evt->anchor_point_us);
	printk("SCE %u %llu\n", seq, sys_anchor_us);

	return true;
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
	err = bt_nus_cb_register(&nus_server_cb, NULL);
	if (err) {
		printk("NUS cb register failed: %d\n", err);
		return err;
	}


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
	/* ── GPIO one-way timing init ─────────────────────────────── */
	gpio1_dev = DEVICE_DT_GET(DT_NODELABEL(gpio1));
	if (!device_is_ready(gpio1_dev)) {
		printk("gpio1 not ready — GPIO timing disabled\n");
		gpio1_dev = NULL;
	} else {
		int gerr;

		gerr = gpio_pin_configure(gpio1_dev, PIN_B_FWD, GPIO_INPUT | GPIO_PULL_DOWN);
		printk("GPIO cfg B_FWD: %d\n", gerr);
		gerr = gpio_pin_configure(gpio1_dev, PIN_B_RET, GPIO_INPUT | GPIO_PULL_DOWN);
		printk("GPIO cfg B_RET: %d\n", gerr);
		gerr = gpio_pin_configure(gpio1_dev, PIN_C_RX,  GPIO_INPUT | GPIO_PULL_DOWN);
		printk("GPIO cfg C_RX:  %d\n", gerr);

		gerr = gpio_pin_interrupt_configure(gpio1_dev, PIN_B_FWD, GPIO_INT_EDGE_RISING);
		printk("GPIO int B_FWD: %d\n", gerr);
		gerr = gpio_pin_interrupt_configure(gpio1_dev, PIN_B_RET, GPIO_INT_EDGE_RISING);
		printk("GPIO int B_RET: %d\n", gerr);
		gerr = gpio_pin_interrupt_configure(gpio1_dev, PIN_C_RX,  GPIO_INT_EDGE_RISING);
		printk("GPIO int C_RX:  %d\n", gerr);

		gpio_init_callback(&cb_b_fwd, isr_b_fwd, BIT(PIN_B_FWD));
		gpio_init_callback(&cb_b_ret, isr_b_ret, BIT(PIN_B_RET));
		gpio_init_callback(&cb_c_rx,  isr_c_rx,  BIT(PIN_C_RX));
		gpio_add_callback(gpio1_dev, &cb_b_fwd);
		gpio_add_callback(gpio1_dev, &cb_b_ret);
		gpio_add_callback(gpio1_dev, &cb_c_rx);

		printk("GPIO timing: P1.%d(B_FWD) P1.%d(B_RET) P1.%02d(C_RX) ready\n",
		       PIN_B_FWD, PIN_B_RET, PIN_C_RX);
	}
	printk("READY %s\n", ROLE_NAME);

	char msg[40];

	while (1) {
		if (!nus_ready || !default_conn) {
			k_sleep(K_MSEC(SEND_INTERVAL_MS));
			continue;
		}
		if (topo == TOPO_SWAPPED && !notif_ready) {
			k_sleep(K_MSEC(SEND_INTERVAL_MS));
			continue;
		}

		/* Reset semaphores before this round */
		k_sem_reset(&sem_b_fwd);
		k_sem_reset(&sem_c_rx);
		k_sem_reset(&sem_b_ret);
		k_sem_reset(&sem_echo);

		uint32_t n     = ++ping_count;
		int64_t  tx_us = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());

		snprintf(msg, sizeof(msg), "PING#%04u ts=%lld", n, tx_us);

		if (topo == TOPO_CURRENT) {
			err = bt_gatt_write_without_response(
				default_conn, nus_rx_handle,
				msg, (uint16_t)strlen(msg), false);
		} else {
			err = bt_nus_send(default_conn, msg, (uint16_t)strlen(msg));
		}
		if (!err) {
			atomic_set(&pending_conn_event_seq, (atomic_val_t)n);
		}

		if (err && err != -ENOTCONN && err != -ENOMEM) {
			printk("write failed: %d\n", err);
		}

		if (gpio1_dev == NULL) {
			/* GPIO not wired — original fire-and-forget pacing */
			k_sleep(K_MSEC(SEND_INTERVAL_MS - SEND_INTERVAL_JITTER_MS
				       + (int32_t)(sys_rand32_get() % (2 * SEND_INTERVAL_JITTER_MS + 1))));
			continue;
		}

		/* One-at-a-time: wait for B_FWD → C_RX → B_RET edges */
		bool g_ok = true;

		if (k_sem_take(&sem_b_fwd, K_MSEC(GPIO_EDGE_TIMEOUT_MS)) != 0) {
			printk("[GPIO #%04u] B_FWD timeout  pin_level=%d\n",
			       n, gpio_pin_get(gpio1_dev, PIN_B_FWD));
			g_ok = false;
		}
		if (g_ok && k_sem_take(&sem_c_rx, K_MSEC(GPIO_EDGE_TIMEOUT_MS)) != 0) {
			printk("[GPIO #%04u] C_RX  timeout  pin_level=%d\n",
			       n, gpio_pin_get(gpio1_dev, PIN_C_RX));
			g_ok = false;
		}
		if (g_ok && k_sem_take(&sem_b_ret, K_MSEC(GPIO_EDGE_TIMEOUT_MS)) != 0) {
			printk("[GPIO #%04u] B_RET timeout  pin_level=%d\n",
			       n, gpio_pin_get(gpio1_dev, PIN_B_RET));
			g_ok = false;
		}

		/* Wait for BLE echo (on_notify prints [RTT]/[BRK] and gives sem_echo) */
		bool e_ok = (k_sem_take(&sem_echo, K_MSEC(ECHO_TIMEOUT_MS)) == 0);

		if (g_ok && e_ok) {
			int64_t ab   = t_b_fwd_us       - tx_us;
			int64_t bc   = t_c_rx_us        - t_b_fwd_us;
			int64_t cb   = t_b_ret_us       - t_c_rx_us;
			int64_t ba   = g_echo_arrive_us - t_b_ret_us;

			printk("[GPIO #%04u] "
			       "A->B=%lld.%02lld "
			       "B->C=%lld.%02lld "
			       "C->B=%lld.%02lld "
			       "B->A=%lld.%02lld ms\n",
			       n,
			       ab / 1000, (ab % 1000) / 10,
			       bc / 1000, (bc % 1000) / 10,
			       cb / 1000, (cb % 1000) / 10,
			       ba / 1000, (ba % 1000) / 10);
		}

		k_sleep(K_MSEC(SEND_INTERVAL_MS - SEND_INTERVAL_JITTER_MS
			       + (int32_t)(sys_rand32_get() % (2 * SEND_INTERVAL_JITTER_MS + 1))));
	}
}
