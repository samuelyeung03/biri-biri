#include <zephyr/device.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>

#define RX_UART_NODE DT_NODELABEL(uart30)
#define RX_BUF_SIZE 128
#define SELF_TEST_MODE 0

int main(void)
{
	const struct device *rx_uart = DEVICE_DT_GET(RX_UART_NODE);
	char buffer[RX_BUF_SIZE];
	size_t index = 0;
	unsigned char ch;

	if (!device_is_ready(rx_uart)) {
		printk("RX UART device not ready\n");
		return 0;
	}

	printk("UART receiver ready on uart30 @ 230400 baud\n");
#if SELF_TEST_MODE
	printk("SELF_TEST_MODE enabled: short P0.0 (TX) to P0.1 (RX)\n");
#endif

	while (1) {
#if SELF_TEST_MODE
		int64_t now_ms = k_uptime_get();
		if ((now_ms - last_tx_ms) >= 1000) {
			uart_send_string(rx_uart, "SELFTEST\r\n");
			last_tx_ms = now_ms;
		}
#endif

		while (uart_poll_in(rx_uart, &ch) == 0) {
			if (ch == '\n' || ch == '\r') {
				if (index > 0) {
					buffer[index] = '\0';
					printk("Received: %s\n", buffer);
					index = 0;
				}
				continue;
			}

			if (index < (RX_BUF_SIZE - 1)) {
				buffer[index++] = (char)ch;
			} else {
				buffer[index] = '\0';
				printk("Received (truncated): %s\n", buffer);
				index = 0;
			}
		}

		k_sleep(K_MSEC(10));
	}
}
