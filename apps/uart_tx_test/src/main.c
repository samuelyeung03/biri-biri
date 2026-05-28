/*
 * Simple UART TX test: send "HELLO\n" on P0.00 (uart30 TX) every second.
 * Used to verify nRF TX → Pi debug header RX path.
 */
#include <zephyr/kernel.h>
#include <zephyr/device.h>
#include <zephyr/drivers/uart.h>

#define UART_NODE DT_NODELABEL(uart30)

int main(void)
{
	const struct device *uart = DEVICE_DT_GET(UART_NODE);
	if (!device_is_ready(uart)) {
		printk("uart30 not ready\n");
		return -1;
	}

	printk("UART TX test: sending on uart30 (P0.00) at 115200\n");

	int count = 0;
	while (1) {
		char msg[32];
		int len = snprintf(msg, sizeof(msg), "HELLO %d\n", count++);
		for (int i = 0; i < len; i++) {
			uart_poll_out(uart, msg[i]);
		}
		k_msleep(1000);
	}
	return 0;
}
