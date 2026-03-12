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
#include <zephyr/bluetooth/services/nus.h>
#include <zephyr/sys/printk.h>
#include <zephyr/drivers/gpio.h>
#include <string.h>
#include <stdio.h>

/* GPIO one-way timing: pulse HIGH when PING arrives, lets Sender timestamp it */
#define GPIO_C_RX_PIN  14   /* P1.14 (LED 3) → wire to Sender P1.14 */
static const struct device *gpio1_dev;

#define DEVICE_NAME     CONFIG_BT_DEVICE_NAME
#define DEVICE_NAME_LEN (sizeof(DEVICE_NAME) - 1)

static const struct bt_data ad[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA(BT_DATA_NAME_COMPLETE, DEVICE_NAME, DEVICE_NAME_LEN),
};

/* ── Deferred advertising restart ───────────────────────────────── */

static void adv_start_work_fn(struct k_work *work);
static K_WORK_DELAYABLE_DEFINE(adv_start_work, adv_start_work_fn);

static void adv_start_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);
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

/* ── Connection callbacks ────────────────────────────────────────── */

static void on_connected(struct bt_conn *conn, uint8_t err)
{
	if (err) {
		printk("Connection error: 0x%02x\n", err);
		return;
	}
	printk("=== Sender connected ===\n");
}

static void on_disconnected(struct bt_conn *conn, uint8_t reason)
{
	printk("Disconnected (reason=0x%02x) — scheduling re-advertise\n", reason);
	/* Defer restart: give the BT stack 200 ms to fully release the
	 * advertising set that was consumed when the connection formed. */
	k_work_schedule(&adv_start_work, K_MSEC(200));
}

static void on_phy_updated(struct bt_conn *conn,
			   struct bt_conn_le_phy_info *info)
{
	printk("PHY updated: TX=%s RX=%s\n",
	       info->tx_phy == BT_GAP_LE_PHY_2M ? "2M" : "1M",
	       info->rx_phy == BT_GAP_LE_PHY_2M ? "2M" : "1M");
}

BT_CONN_CB_DEFINE(conn_callbacks) = {
	.connected    = on_connected,
	.disconnected = on_disconnected,
	.le_phy_updated = on_phy_updated,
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

	/* GPIO one-way timing init — P2.10 output for C_RX pulse */
	gpio1_dev = DEVICE_DT_GET(DT_NODELABEL(gpio1));
	if (!device_is_ready(gpio1_dev)) {
		printk("gpio1 not ready — GPIO timing disabled\n");
		gpio1_dev = NULL;
	} else {
		gpio_pin_configure(gpio1_dev, GPIO_C_RX_PIN, GPIO_OUTPUT_LOW);
		printk("GPIO timing: P1.%d (C_RX) ready\n", GPIO_C_RX_PIN);
	}

	err = bt_le_adv_start(BT_LE_ADV_CONN_FAST_1,
			      ad, ARRAY_SIZE(ad), NULL, 0);
	if (err) {
		printk("Advertising start failed: %d\n", err);
		return err;
	}

	printk("Advertising as '%s' — waiting for sender...\n", DEVICE_NAME);

	while (1) {
		k_sleep(K_FOREVER);
	}
}
