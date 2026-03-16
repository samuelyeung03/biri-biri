#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>
#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/crypto.h>
#include <zephyr/bluetooth/hci.h>
#include <zephyr/bluetooth/services/nus.h>
#include <zephyr/random/random.h>
#include <errno.h>
#include <string.h>

#define DEVICE_NAME CONFIG_BT_DEVICE_NAME
#define DEVICE_NAME_LEN (sizeof(DEVICE_NAME) - 1)
#define BT_READY_TIMEOUT_MS 12000

static K_SEM_DEFINE(bt_ready_sem, 0, 1);
static int bt_ready_err = -EINPROGRESS;

static const struct bt_data ad[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA(BT_DATA_NAME_COMPLETE, DEVICE_NAME, DEVICE_NAME_LEN),
};

static const struct bt_data sd[] = {
	BT_DATA_BYTES(BT_DATA_UUID128_ALL, BT_UUID_NUS_SRV_VAL),
};

static void notif_enabled(bool enabled, void *ctx)
{
	ARG_UNUSED(ctx);
	printk("NUS notify %s\n", enabled ? "enabled" : "disabled");
}

static void received(struct bt_conn *conn, const void *data, uint16_t len, void *ctx)
{
	ARG_UNUSED(conn);
	ARG_UNUSED(ctx);
	printk("NUS RX: %.*s\n", len, (const char *)data);
}

static struct bt_nus_cb nus_listener = {
	.notif_enabled = notif_enabled,
	.received = received,
};

static void bt_ready(int err)
{
	bt_ready_err = err;
	k_sem_give(&bt_ready_sem);
}

static void report_bt_timeout_to_controller(void)
{
	int err;

	err = bt_hci_cmd_send_sync(BT_HCI_OP_RESET, NULL, NULL);
	printk("BT timeout marker: HCI Reset send err=%d\n", err);
}

int bt_rand(void *buf, size_t len)
{
	if (sys_csrand_get(buf, len) == 0) {
		return 0;
	}

	return -EIO;
}

int main(void)
{
	int err;
	const char *hello_world = "Hello World\r\n";

	printk("Pi BLE NUS host start\n");

	err = bt_nus_cb_register(&nus_listener, NULL);
	if (err) {
		printk("NUS callback register failed: %d\n", err);
		return err;
	}

	err = bt_enable(bt_ready);
	if (err) {
		printk("Bluetooth enable failed: %d\n", err);
		return err;
	}

	err = k_sem_take(&bt_ready_sem, K_MSEC(BT_READY_TIMEOUT_MS));
	if (err) {
		printk("Bluetooth enable timeout after %d ms\n", BT_READY_TIMEOUT_MS);
		report_bt_timeout_to_controller();
		return -ETIMEDOUT;
	}

	if (bt_ready_err) {
		printk("Bluetooth ready callback failed: %d\n", bt_ready_err);
		return bt_ready_err;
	}

	err = bt_le_adv_start(BT_LE_ADV_CONN_FAST_1, ad, ARRAY_SIZE(ad), sd, ARRAY_SIZE(sd));
	if (err) {
		printk("Advertising start failed: %d\n", err);
		return err;
	}

	printk("Advertising as %s\n", DEVICE_NAME);

	while (1) {
		k_sleep(K_SECONDS(1));
		err = bt_nus_send(NULL, hello_world, strlen(hello_world));
		if (err && err != -EAGAIN && err != -ENOTCONN) {
			printk("NUS send failed: %d\n", err);
		}
	}
}
