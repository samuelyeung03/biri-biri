#include <zephyr/device.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>

#define RX_UART_NODE DT_NODELABEL(uart30)
#define RX_BUF_SIZE 128
#define SELF_TEST_MODE 0

static void uart_send_string(const struct device *uart, const char *str)
{
	for (size_t index = 0; str[index] != '\0'; index++) {
		uart_poll_out(uart, (unsigned char)str[index]);
	}
}

int main(void)
{
	const struct device *rx_uart = DEVICE_DT_GET(RX_UART_NODE);
	const char *probe = "PING\r\n";
	char buffer[RX_BUF_SIZE];
	size_t index = 0;
	unsigned char ch;
	int64_t last_error_report_ms = 0;
	int64_t last_rx_ms = 0;
	int64_t last_tx_ms = 0;
	int64_t now_ms;
	uint32_t framing_errors = 0;
	uint32_t parity_errors = 0;
	uint32_t overrun_errors = 0;
	uint32_t last_reported_framing_errors = 0;
	uint32_t last_reported_parity_errors = 0;
	uint32_t last_reported_overrun_errors = 0;

	if (!device_is_ready(rx_uart)) {
		printk("RX UART device not ready\n");
		return 0;
	}

	printk("UART receiver ready on uart30 @ 115200 baud\n");
#if SELF_TEST_MODE
	printk("SELF_TEST_MODE enabled: short P0.0 (TX) to P0.1 (RX)\n");
#endif

	while (1) {
		now_ms = k_uptime_get();
		if ((now_ms - last_tx_ms) >= 1000) {
			uart_send_string(rx_uart, probe);
			last_tx_ms = now_ms;
		}

		int errors = uart_err_check(rx_uart);

		if (errors & UART_ERROR_FRAMING) {
			framing_errors++;
		}
		if (errors & UART_ERROR_PARITY) {
			parity_errors++;
		}
		if (errors & UART_ERROR_OVERRUN) {
			overrun_errors++;
		}

		now_ms = k_uptime_get();
		if ((framing_errors != last_reported_framing_errors ||
		     parity_errors != last_reported_parity_errors ||
		     overrun_errors != last_reported_overrun_errors) &&
		    (now_ms - last_error_report_ms) > 1000) {
			printk("UART errors: FE=%u PE=%u OE=%u\n",
			       framing_errors, parity_errors, overrun_errors);
			last_reported_framing_errors = framing_errors;
			last_reported_parity_errors = parity_errors;
			last_reported_overrun_errors = overrun_errors;
			last_error_report_ms = now_ms;
		}

#if SELF_TEST_MODE
		now_ms = k_uptime_get();
		if ((now_ms - last_tx_ms) >= 1000) {
			uart_send_string(rx_uart, "SELFTEST\r\n");
			last_tx_ms = now_ms;
		}
#endif

		while (uart_poll_in(rx_uart, &ch) == 0) {
			last_rx_ms = now_ms;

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

		if (index > 0 && (now_ms - last_rx_ms) > 30) {
			buffer[index] = '\0';
			printk("Received: %s\n", buffer);
			index = 0;
		}

		k_yield();
	}
}
