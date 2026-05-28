/*
 * BLE Latency Relay (Peripheral + Central bridge)
 *
 * Topology:  Sender-A  ──BLE──►  Relay-B  ──BLE──►  Receiver-C
 *                      ◄──────            ◄──────
 *
 * - Advertises as "LatencyRLY" (peripheral) so Sender-A can connect.
 * - Scans for "LatencyRX" (central) and connects to Receiver-C.
 * - Bridges NUS both ways:
 *     A writes PING → relay forwards write to C
 *     C notifies echo → relay forwards notification to A
 *
 * RTT is still measured entirely by Sender-A, covering the full
 * A→B→C→B→A round-trip path.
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

/* GPIO one-way timing outputs (both on Port 1) */
#define GPIO_B_FWD_PIN  11   /* pulse HIGH when PING arrives from A → wire to Sender P1.11 */
#define GPIO_B_RET_PIN  12   /* pulse HIGH when echo arrives from C → wire to Sender P1.12 */
static const struct device *gpio1_dev;

#define TARGET_NAME  "LatencyRX"   /* downstream receiver */
#define ROLE_NAME    "RELAY"

enum topo_mode {
	TOPO_CURRENT = 0,
	TOPO_SWAPPED,
};

/* NUS UUIDs (same as sender) */
static struct bt_uuid_128 nus_rx_uuid = BT_UUID_INIT_128(
	BT_UUID_128_ENCODE(0x6E400002, 0xB5A3, 0xF393, 0xE0A9, 0xE50E24DCCA9E));
static struct bt_uuid_128 nus_tx_uuid = BT_UUID_INIT_128(
	BT_UUID_128_ENCODE(0x6E400003, 0xB5A3, 0xF393, 0xE0A9, 0xE50E24DCCA9E));

/* ── Connection state ────────────────────────────────────────────── */

static struct bt_conn *conn_up = NULL;  /* upstream:   A → relay (peripheral) */
static struct bt_conn *conn_dn = NULL;  /* downstream: relay → C (central)    */
static uint16_t        dn_nus_rx_handle = 0;
static bool            dn_ready = false;  /* C discovered + subscribed */
static uint16_t        up_nus_rx_handle = 0;
static bool            up_ready = false;

/* Relay-side controller wait tracing for both links.
 * - SCED: B->C (downstream central link)
 * - SCEU: B->A (upstream peripheral link)
 */
static atomic_t pending_dn_seq;
static atomic_t pending_up_seq;
static uint16_t up_conn_handle = 0xFFFF;
static uint16_t dn_conn_handle = 0xFFFF;
static bool bt_stack_ready;
static bool run_started;
static char scan_target[32] = TARGET_NAME;
static enum topo_mode topo = TOPO_CURRENT;
static uint16_t relay_interval_units = 6;
static uint64_t last_dn_anchor_us;
static uint64_t last_up_anchor_us;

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

	sys_anchor_us = controller_to_sys_us(evt->anchor_point_us);

	if (evt->conn_handle == dn_conn_handle) {
		if (last_dn_anchor_us != 0U) {
			uint64_t delta = sys_anchor_us - last_dn_anchor_us;
			uint64_t exp_us = (uint64_t)relay_interval_units * 1250U;
			if (exp_us > 0U && delta > ((exp_us * 3U) / 2U)) {
				printk("ANCHOR_GAP dn delta=%llu us exp=%llu us\n", delta, exp_us);
			}
		}
		last_dn_anchor_us = sys_anchor_us;

		seq = (uint32_t)atomic_get(&pending_dn_seq);
		if (seq != 0U && atomic_cas(&pending_dn_seq, (atomic_val_t)seq, 0)) {
			printk("SCED %u %llu\n", seq, sys_anchor_us);
		}
		return true;
	}

	if (evt->conn_handle == up_conn_handle) {
		if (last_up_anchor_us != 0U) {
			uint64_t delta = sys_anchor_us - last_up_anchor_us;
			uint64_t exp_us = (uint64_t)relay_interval_units * 1250U;
			if (exp_us > 0U && delta > ((exp_us * 3U) / 2U)) {
				printk("ANCHOR_GAP up delta=%llu us exp=%llu us\n", delta, exp_us);
			}
		}
		last_up_anchor_us = sys_anchor_us;

		seq = (uint32_t)atomic_get(&pending_up_seq);
		if (seq != 0U && atomic_cas(&pending_up_seq, (atomic_val_t)seq, 0)) {
			printk("SCEU %u %llu\n", seq, sys_anchor_us);
		}
		return true;
	}

	return true;
}

static void forward_up_to_dn(const void *data, uint16_t len)
{
	if (gpio1_dev) {
		gpio_pin_set(gpio1_dev, GPIO_B_FWD_PIN, 1);
	}

	int64_t t_rx = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	char tmp[12];
	size_t tn = (len < sizeof(tmp) - 1U) ? len : sizeof(tmp) - 1U;
	memcpy(tmp, data, tn);
	tmp[tn] = '\0';
	unsigned int seq = 0;
	sscanf(tmp, "PING#%u", &seq);
	printk("[B FWD #%04u]\n", seq);

	char buf[64];
	uint16_t n = (len < sizeof(buf) - 14U) ? len : (uint16_t)(sizeof(buf) - 14U);
	memcpy(buf, data, n);
	int64_t t_tx = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	int db = (int)(t_tx - t_rx);
	int added = snprintf(buf + n, sizeof(buf) - n, " db=%d", db);
	uint16_t total = n + (uint16_t)((added > 0) ? added : 0);

	int err;
	if (topo == TOPO_CURRENT) {
		err = bt_gatt_write_without_response(conn_dn, dn_nus_rx_handle, buf, total, false);
	} else {
		err = bt_nus_send(conn_dn, buf, total);
	}

	if (!err) {
		printk("SQTD %u %lld\n", seq, t_tx);
		atomic_set(&pending_dn_seq, (atomic_val_t)seq);
	}

	if (gpio1_dev) {
		gpio_pin_set(gpio1_dev, GPIO_B_FWD_PIN, 0);
	}
}

static void forward_dn_to_up(const void *data, uint16_t length)
{
	if (gpio1_dev) {
		gpio_pin_set(gpio1_dev, GPIO_B_RET_PIN, 1);
	}

	int64_t t_rx = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	char tmp[12];
	size_t tn = (length < sizeof(tmp) - 1U) ? length : sizeof(tmp) - 1U;
	memcpy(tmp, data, tn);
	tmp[tn] = '\0';
	unsigned int seq = 0;
	sscanf(tmp, "PING#%u", &seq);
	printk("[B RET #%04u]\n", seq);

	char buf[64];
	uint16_t n = (length < sizeof(buf) - 16U) ? (uint16_t)length : (uint16_t)(sizeof(buf) - 16U);
	memcpy(buf, data, n);
	int64_t t_tx = (int64_t)k_ticks_to_us_floor64((uint64_t)k_uptime_ticks());
	int db2 = (int)(t_tx - t_rx);
	int added = snprintf(buf + n, sizeof(buf) - n, " db2=%d", db2);
	uint16_t total = n + (uint16_t)((added > 0) ? added : 0);

	int err;
	if (topo == TOPO_CURRENT) {
		err = bt_nus_send(conn_up, buf, total);
	} else {
		err = bt_gatt_write_without_response(conn_up, up_nus_rx_handle, buf, total, false);
	}

	if (!err) {
		printk("SQTU %u %lld\n", seq, t_tx);
		atomic_set(&pending_up_seq, (atomic_val_t)seq);
	}

	if (gpio1_dev) {
		gpio_pin_set(gpio1_dev, GPIO_B_RET_PIN, 0);
	}
}

/* ── Upstream NUS (peripheral side) ─────────────────────────────── */
/* Called when Sender-A writes a PING to our NUS RX characteristic. */
static void nus_received(struct bt_conn *conn,
			 const void *data, uint16_t len, void *ctx)
{
	ARG_UNUSED(ctx);
	if (topo == TOPO_CURRENT) {
		if (!conn_up || !conn_dn || !dn_ready) {
			return;
		}
		forward_up_to_dn(data, len);
	} else {
		if (!conn_up || !conn_dn || !up_ready || !dn_ready) {
			return;
		}
		forward_dn_to_up(data, len);
	}
}

static struct bt_nus_cb nus_cb = {
	.received = nus_received,
};

/* ── Downstream GATT (central side) ─────────────────────────────── */

static struct bt_gatt_discover_params  dn_rx_params;
static struct bt_gatt_discover_params  dn_tx_params;
static struct bt_gatt_subscribe_params dn_sub_params;
static struct bt_gatt_exchange_params  dn_mtu_params;
static struct bt_gatt_discover_params  up_rx_params;
static struct bt_gatt_discover_params  up_tx_params;
static struct bt_gatt_subscribe_params up_sub_params;
static struct bt_gatt_exchange_params  up_mtu_params;
static void up_retry_work_fn(struct k_work *work);
static K_WORK_DELAYABLE_DEFINE(up_retry_work, up_retry_work_fn);

static void schedule_up_retry(uint32_t delay_ms)
{
	if (topo != TOPO_SWAPPED || !run_started) {
		return;
	}
	if (!conn_up || up_ready) {
		return;
	}
	k_work_reschedule(&up_retry_work, K_MSEC(delay_ms));
}

/* Notification from C — forward to A as NUS TX notification. */
static uint8_t on_notify_from_c(struct bt_conn *conn,
				struct bt_gatt_subscribe_params *params,
				const void *data, uint16_t length)
{
	if (!data || topo != TOPO_CURRENT || !conn_up) {
		return BT_GATT_ITER_STOP;
	}
	forward_dn_to_up(data, length);
	ARG_UNUSED(conn);
	ARG_UNUSED(params);
	return BT_GATT_ITER_CONTINUE;
}

static uint8_t on_notify_from_a(struct bt_conn *conn,
				struct bt_gatt_subscribe_params *params,
				const void *data, uint16_t length)
{
	if (!data || topo != TOPO_SWAPPED || !conn_dn) {
		return BT_GATT_ITER_STOP;
	}
	forward_up_to_dn(data, length);
	ARG_UNUSED(conn);
	ARG_UNUSED(params);
	return BT_GATT_ITER_CONTINUE;
}

static uint8_t discover_tx_func(struct bt_conn *conn,
				const struct bt_gatt_attr *attr,
				struct bt_gatt_discover_params *params)
{
	if (!attr) {
		if (dn_nus_rx_handle == 0) {
			printk("C: NUS TX not found!\n");
		}
		return BT_GATT_ITER_STOP;
	}

	const struct bt_gatt_chrc *chrc = attr->user_data;
	uint16_t tx_handle = chrc->value_handle;

	printk("C: NUS TX handle=0x%04x — subscribing\n", tx_handle);

	dn_sub_params.notify       = on_notify_from_c;
	dn_sub_params.value_handle = tx_handle;
	dn_sub_params.ccc_handle   = tx_handle + 1U;
	dn_sub_params.value        = BT_GATT_CCC_NOTIFY;

	int err = bt_gatt_subscribe(conn, &dn_sub_params);

	if (err && err != -EALREADY) {
		printk("C: subscribe failed: %d\n", err);
	} else {
		printk("C: subscribed — relay ready!\n");
		dn_ready = true;
	}
	return BT_GATT_ITER_STOP;
}

static uint8_t discover_rx_func(struct bt_conn *conn,
				const struct bt_gatt_attr *attr,
				struct bt_gatt_discover_params *params)
{
	if (!attr) {
		if (dn_nus_rx_handle == 0) {
			printk("C: NUS RX not found!\n");
		}
		return BT_GATT_ITER_STOP;
	}

	const struct bt_gatt_chrc *chrc = attr->user_data;

	dn_nus_rx_handle = chrc->value_handle;
	printk("C: NUS RX handle=0x%04x — finding TX...\n", dn_nus_rx_handle);

	dn_tx_params.uuid         = &nus_tx_uuid.uuid;
	dn_tx_params.func         = discover_tx_func;
	dn_tx_params.type         = BT_GATT_DISCOVER_CHARACTERISTIC;
	dn_tx_params.start_handle = BT_ATT_FIRST_ATTRIBUTE_HANDLE;
	dn_tx_params.end_handle   = BT_ATT_LAST_ATTRIBUTE_HANDLE;

	int err = bt_gatt_discover(conn, &dn_tx_params);

	if (err) {
		printk("C: TX discover failed: %d\n", err);
	}
	return BT_GATT_ITER_STOP;
}

static uint8_t discover_up_tx_func(struct bt_conn *conn,
				   const struct bt_gatt_attr *attr,
				   struct bt_gatt_discover_params *params)
{
	if (!attr) {
		printk("A: NUS TX not found, retrying discovery\n");
		schedule_up_retry(300);
		return BT_GATT_ITER_STOP;
	}
	const struct bt_gatt_chrc *chrc = attr->user_data;
	uint16_t tx_handle = chrc->value_handle;
	up_sub_params.notify = on_notify_from_a;
	up_sub_params.value_handle = tx_handle;
	up_sub_params.ccc_handle = tx_handle + 1U;
	up_sub_params.value = BT_GATT_CCC_NOTIFY;
	int err = bt_gatt_subscribe(conn, &up_sub_params);
	if (!err || err == -EALREADY) {
		up_ready = true;
		printk("A: subscribed — upstream ready\n");
		k_work_cancel_delayable(&up_retry_work);
	} else {
		printk("A: subscribe failed: %d, retrying\n", err);
		schedule_up_retry(300);
	}
	return BT_GATT_ITER_STOP;
}

static uint8_t discover_up_rx_func(struct bt_conn *conn,
				   const struct bt_gatt_attr *attr,
				   struct bt_gatt_discover_params *params)
{
	if (!attr) {
		printk("A: NUS RX not found, retrying discovery\n");
		schedule_up_retry(300);
		return BT_GATT_ITER_STOP;
	}
	const struct bt_gatt_chrc *chrc = attr->user_data;
	up_nus_rx_handle = chrc->value_handle;
	up_tx_params.uuid = &nus_tx_uuid.uuid;
	up_tx_params.func = discover_up_tx_func;
	up_tx_params.type = BT_GATT_DISCOVER_CHARACTERISTIC;
	up_tx_params.start_handle = BT_ATT_FIRST_ATTRIBUTE_HANDLE;
	up_tx_params.end_handle = BT_ATT_LAST_ATTRIBUTE_HANDLE;
	int err = bt_gatt_discover(conn, &up_tx_params);
	if (err) {
		printk("A: TX discover start failed: %d, retrying\n", err);
		schedule_up_retry(300);
	}
	return BT_GATT_ITER_STOP;
}

static int start_up_discovery(struct bt_conn *conn)
{
	up_rx_params.uuid = &nus_rx_uuid.uuid;
	up_rx_params.func = discover_up_rx_func;
	up_rx_params.type = BT_GATT_DISCOVER_CHARACTERISTIC;
	up_rx_params.start_handle = BT_ATT_FIRST_ATTRIBUTE_HANDLE;
	up_rx_params.end_handle = BT_ATT_LAST_ATTRIBUTE_HANDLE;
	int err = bt_gatt_discover(conn, &up_rx_params);
	if (err) {
		printk("A: RX discover start failed: %d\n", err);
	}
	return err;
}

static void up_mtu_cb(struct bt_conn *conn, uint8_t att_err,
		      struct bt_gatt_exchange_params *params)
{
	ARG_UNUSED(att_err);
	ARG_UNUSED(params);
	if (start_up_discovery(conn)) {
		schedule_up_retry(300);
	}
}

static void up_retry_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);
	if (topo != TOPO_SWAPPED || !run_started) {
		return;
	}
	if (!conn_up || up_ready) {
		return;
	}
	if (start_up_discovery(conn_up)) {
		schedule_up_retry(500);
	}
}

static void start_dn_discovery(struct bt_conn *conn)
{
	dn_rx_params.uuid         = &nus_rx_uuid.uuid;
	dn_rx_params.func         = discover_rx_func;
	dn_rx_params.type         = BT_GATT_DISCOVER_CHARACTERISTIC;
	dn_rx_params.start_handle = BT_ATT_FIRST_ATTRIBUTE_HANDLE;
	dn_rx_params.end_handle   = BT_ATT_LAST_ATTRIBUTE_HANDLE;

	int err = bt_gatt_discover(conn, &dn_rx_params);

	if (err) {
		printk("C: RX discover failed: %d\n", err);
	}
}

static void dn_mtu_cb(struct bt_conn *conn, uint8_t att_err,
		      struct bt_gatt_exchange_params *params)
{
	if (att_err) {
		printk("C: MTU exchange failed: %u\n", att_err);
	} else {
		printk("C: MTU=%u\n", bt_gatt_get_mtu(conn));
	}
	start_dn_discovery(conn);
}

/* ── Advertising (upstream peripheral) ─────────────────────────── */

static K_WORK_DELAYABLE_DEFINE(adv_work, NULL);

static const struct bt_data ad[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA(BT_DATA_NAME_COMPLETE, CONFIG_BT_DEVICE_NAME,
		sizeof(CONFIG_BT_DEVICE_NAME) - 1),
};

static void start_adv(void)
{
	bt_le_adv_stop(); /* clear stale set if previous connection consumed it */
	int err = bt_le_adv_start(BT_LE_ADV_CONN_FAST_1, ad, ARRAY_SIZE(ad),
				  NULL, 0);

	if (err && err != -EALREADY) {
		printk("adv start failed: %d — retrying\n", err);
		k_work_reschedule(&adv_work, K_MSEC(500));
	} else if (!err) {
		printk("Advertising as '%s'\n", CONFIG_BT_DEVICE_NAME);
	}
}

static void adv_work_fn(struct k_work *work)
{
	start_adv();
}

/* ── Scanning (downstream central) ──────────────────────────────── */

static struct bt_le_scan_param scan_param = {
	.type     = BT_LE_SCAN_TYPE_ACTIVE,
	.options  = BT_LE_SCAN_OPT_NONE,
	.interval = BT_GAP_SCAN_FAST_INTERVAL,
	.window   = BT_GAP_SCAN_FAST_WINDOW,
};

static void start_scan(void);
static void apply_interval(uint16_t units);

static void begin_relay_run(void)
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
	       topo == TOPO_CURRENT ? "CURRENT" : "SWAPPED", scan_target);
	if (topo == TOPO_CURRENT) {
		/* Deterministic bring-up: lock B<->C first, then expose A<->B.
		 * This avoids racing both links at once, which can land on a
		 * bad relative phase and increase 2-CI waits. */
		start_scan();
	} else {
		start_adv();
		start_scan();
	}
}

static bool parse_ad_name(struct bt_data *data, void *user_data)
{
	bool *found = user_data;
	size_t target_len = strlen(scan_target);

	if ((data->type == BT_DATA_NAME_COMPLETE ||
	     data->type == BT_DATA_NAME_SHORTENED) &&
	    data->data_len == target_len &&
	    memcmp(data->data, scan_target, data->data_len) == 0) {
		*found = true;
	}
	return !(*found);
}

static void device_found(const bt_addr_le_t *addr, int8_t rssi,
			 uint8_t type, struct net_buf_simple *ad_buf)
{
	bool found = false;
	struct bt_conn **central_conn = (topo == TOPO_CURRENT) ? &conn_dn : &conn_up;

	bt_data_parse(ad_buf, parse_ad_name, &found);
	if (!found || *central_conn) {
		return;
	}

	printk("Found '%s' — connecting...\n", scan_target);
	bt_le_scan_stop();

	static const struct bt_le_conn_param fast_param =
		BT_LE_CONN_PARAM_INIT(6, 6, 0, 400);
	int err = bt_conn_le_create(addr, BT_CONN_LE_CREATE_CONN,
				    &fast_param, central_conn);
	if (err) {
		printk("bt_conn_le_create failed: %d\n", err);
		start_scan();
	}
}

static void start_scan(void)
{
	int err = bt_le_scan_start(&scan_param, device_found);

	if (err) {
		printk("bt_le_scan_start failed: %d\n", err);
	} else {
		printk("Scanning for '%s'...\n", scan_target);
	}
}

/* ── Connection callbacks ────────────────────────────────────────── */

static K_WORK_DEFINE(rescan_work_item, NULL);

static void rescan_work_fn(struct k_work *work)
{
	if (!run_started) {
		return;
	}
	start_scan();
}

static void on_connected(struct bt_conn *conn, uint8_t err)
{
	struct bt_conn_info info;
	uint16_t conn_handle;

	bt_conn_get_info(conn, &info);

	if (err) {
		if (info.role == BT_CONN_ROLE_CENTRAL) {
			printk("central connect failed: 0x%02x\n", err);
			if (topo == TOPO_CURRENT && conn_dn) {
				bt_conn_unref(conn_dn);
				conn_dn = NULL;
			}
			if (topo == TOPO_SWAPPED && conn_up) {
				bt_conn_unref(conn_up);
				conn_up = NULL;
			}
			k_work_submit(&rescan_work_item);
		} else {
			printk("peripheral connect failed: 0x%02x\n", err);
		}
		return;
	}

	if (info.role == BT_CONN_ROLE_PERIPHERAL && topo == TOPO_CURRENT) {
		conn_up = bt_conn_ref(conn);
		if (!bt_hci_get_conn_handle(conn, &conn_handle)) {
			up_conn_handle = conn_handle;
		}
		printk("=== Sender-A connected (upstream) ===\n");
		bt_conn_le_phy_update(conn, BT_CONN_LE_PHY_PARAM_2M);
	} else if (info.role == BT_CONN_ROLE_CENTRAL && topo == TOPO_CURRENT) {
		if (!bt_hci_get_conn_handle(conn, &conn_handle)) {
			dn_conn_handle = conn_handle;
		}
		printk("=== Connected to Receiver-C (downstream) ===\n");
		bt_conn_le_phy_update(conn, BT_CONN_LE_PHY_PARAM_2M);
		if (relay_interval_units) {
			apply_interval(relay_interval_units);
		}
		if (!conn_up) {
			start_adv();
		}
		dn_mtu_params.func = dn_mtu_cb;
		int ret = bt_gatt_exchange_mtu(conn, &dn_mtu_params);

		if (ret) {
			printk("C: MTU exchange start failed: %d\n", ret);
			start_dn_discovery(conn);
		}
	} else if (info.role == BT_CONN_ROLE_CENTRAL && topo == TOPO_SWAPPED) {
		if (!bt_hci_get_conn_handle(conn, &conn_handle)) {
			up_conn_handle = conn_handle;
		}
		printk("=== Connected to Sender-A (upstream central) ===\n");
		bt_conn_le_phy_update(conn, BT_CONN_LE_PHY_PARAM_2M);
		if (relay_interval_units) {
			apply_interval(relay_interval_units);
		}
		up_mtu_params.func = up_mtu_cb;
		int ret = bt_gatt_exchange_mtu(conn, &up_mtu_params);
		if (ret) {
			printk("A: MTU exchange start failed: %d\n", ret);
			if (start_up_discovery(conn)) {
				schedule_up_retry(300);
			}
		}
	} else if (info.role == BT_CONN_ROLE_PERIPHERAL && topo == TOPO_SWAPPED) {
		conn_dn = bt_conn_ref(conn);
		if (!bt_hci_get_conn_handle(conn, &conn_handle)) {
			dn_conn_handle = conn_handle;
		}
		printk("=== Receiver-C connected (downstream peripheral) ===\n");
		bt_conn_le_phy_update(conn, BT_CONN_LE_PHY_PARAM_2M);
		dn_ready = true;
	}
}

static void on_disconnected(struct bt_conn *conn, uint8_t reason)
{
	struct bt_conn_info info;

	bt_conn_get_info(conn, &info);

	if (info.role == BT_CONN_ROLE_PERIPHERAL) {
		if (topo == TOPO_CURRENT) {
			printk("Sender-A disconnected (0x%02x) — re-advertising\n", reason);
			if (conn_up) {
				bt_conn_unref(conn_up);
				conn_up = NULL;
			}
			up_conn_handle = 0xFFFF;
			atomic_set(&pending_up_seq, 0);
			k_work_reschedule(&adv_work, K_MSEC(200));
		} else {
			printk("Receiver-C disconnected (0x%02x) — re-advertising\n", reason);
			if (conn_dn) {
				bt_conn_unref(conn_dn);
				conn_dn = NULL;
			}
			dn_conn_handle = 0xFFFF;
			dn_ready = false;
			k_work_reschedule(&adv_work, K_MSEC(200));
		}
	} else {
		if (topo == TOPO_CURRENT) {
			printk("Receiver-C disconnected (0x%02x) — rescanning\n", reason);
			if (conn_dn) {
				bt_conn_unref(conn_dn);
				conn_dn = NULL;
			}
			dn_conn_handle = 0xFFFF;
			atomic_set(&pending_dn_seq, 0);
			dn_nus_rx_handle = 0;
			dn_ready = false;
		} else {
			printk("Sender-A disconnected (0x%02x) — rescanning\n", reason);
			if (conn_up) {
				bt_conn_unref(conn_up);
				conn_up = NULL;
			}
			up_conn_handle = 0xFFFF;
			atomic_set(&pending_up_seq, 0);
			up_nus_rx_handle = 0;
			up_ready = false;
			k_work_cancel_delayable(&up_retry_work);
		}
		if (run_started) {
			k_work_submit(&rescan_work_item);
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

	if (!bt_conn_get_info(conn, &info)) {
		role = (info.role == BT_CONN_ROLE_CENTRAL) ? "CENTRAL" : "PERIPHERAL";
	}

	printk("LE param updated: role=%s topo=%s int=%u.%02u ms (u=%u) lat=%u to=%u\n",
	       role,
	       topo == TOPO_CURRENT ? "CURRENT" : "SWAPPED",
	       ((uint32_t)interval * 5U / 4U),
	       (((uint32_t)interval * 5U % 4U) * 25U), interval,
	       latency, timeout);
}

BT_CONN_CB_DEFINE(conn_cb) = {
	.connected    = on_connected,
	.disconnected = on_disconnected,
	.le_phy_updated = on_phy_updated,
	.le_param_updated = on_le_param_updated,
};

/* ── Interval update ─────────────────────────────────────────────── */

#define IVAL_INT(u)   ((uint32_t)(u) * 5U / 4U)
#define IVAL_FRAC(u)  (((uint32_t)(u) * 5U % 4U) * 25U)

static void apply_interval(uint16_t units)
{
	struct bt_le_conn_param param =
		BT_LE_CONN_PARAM_INIT(units, units, 0, 400);
	int err_dn = 0;
	bool applied = false;
	relay_interval_units = units;

	/* Update the link where relay is central for the active topology. */
	if (topo == TOPO_CURRENT && conn_dn) {
		err_dn = bt_conn_le_param_update(conn_dn, &param);
		applied = true;
	}
	if (topo == TOPO_SWAPPED && conn_up) {
		err_dn = bt_conn_le_param_update(conn_up, &param);
		applied = true;
	}
	if (!applied) {
		printk("INTERVAL_PENDING %u.%02u ms (units=%u) — applies on next central link\n",
		       IVAL_INT(units), IVAL_FRAC(units), units);
		return;
	}
	printk("INTERVAL_UPDATE %u.%02u ms (units=%u) dn_err=%d\n",
	       IVAL_INT(units), IVAL_FRAC(units), units, err_dn);
}

/* ── Console command thread ──────────────────────────────────────── */

#define RELAY_CONSOLE_STACK 1024
K_THREAD_STACK_DEFINE(relay_console_stack, RELAY_CONSOLE_STACK);
static struct k_thread relay_console_thread_data;

static void relay_console_thread(void *p1, void *p2, void *p3)
{
	ARG_UNUSED(p1); ARG_UNUSED(p2); ARG_UNUSED(p3);

	console_init();

	char line[64];
	size_t idx = 0;

	while (1) {
		int c = console_getchar();

		if (c < 0) {
			continue;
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
					printk("INTERVAL out of range (6-3200)\n");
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
				strncpy(scan_target, arg, sizeof(scan_target) - 1);
				scan_target[sizeof(scan_target) - 1] = '\0';
				printk("PEER_OK %s\n", scan_target);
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
				begin_relay_run();
			} else {
				printk("Unknown cmd: '%s'\n", line);
				printk("  INTERVAL <units>  (6-3200, 1 unit=1.25 ms)\n");
				printk("  ROLE RELAY\n");
				printk("  TOPO CURRENT|SWAPPED\n");
				printk("  PEER <name>\n");
				printk("  START\n");
			}
		} else if (idx < sizeof(line) - 1) {
			line[idx++] = (char)c;
		}
	}
}

/* ── Main ────────────────────────────────────────────────────────── */

int main(void)
{
	printk("=== BLE Latency Relay ===\n");
	printk("  Upstream  (peripheral): advertise as '%s'\n", CONFIG_BT_DEVICE_NAME);
	printk("  Downstream (central)  : connect to '%s'\n", TARGET_NAME);

	k_work_init_delayable(&adv_work, adv_work_fn);
	k_work_init(&rescan_work_item, rescan_work_fn);

	int err = bt_nus_cb_register(&nus_cb, NULL);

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

	/* GPIO one-way timing init — P1.11 (B_FWD) and P1.12 (B_RET) outputs */
	gpio1_dev = DEVICE_DT_GET(DT_NODELABEL(gpio1));
	if (!device_is_ready(gpio1_dev)) {
		printk("gpio1 not ready — GPIO timing disabled\n");
		gpio1_dev = NULL;
	} else {
		gpio_pin_configure(gpio1_dev, GPIO_B_FWD_PIN, GPIO_OUTPUT_LOW);
		gpio_pin_configure(gpio1_dev, GPIO_B_RET_PIN, GPIO_OUTPUT_LOW);
		printk("GPIO timing: P1.%d (B_FWD) P1.%d (B_RET) ready\n",
		       GPIO_B_FWD_PIN, GPIO_B_RET_PIN);
	}

	printk("READY %s\n", ROLE_NAME);

	k_thread_create(&relay_console_thread_data, relay_console_stack,
			K_THREAD_STACK_SIZEOF(relay_console_stack),
			relay_console_thread, NULL, NULL, NULL,
			K_PRIO_PREEMPT(10), 0, K_NO_WAIT);

	/* Nothing to do in main loop — everything is event-driven. */
	while (1) {
		k_sleep(K_SECONDS(10));
		printk("relay: up=%s  dn=%s  ready=%s\n",
		       conn_up  ? "connected" : "waiting",
		       conn_dn  ? "connected" : "waiting",
		       dn_ready ? "yes"       : "no");
	}
}
