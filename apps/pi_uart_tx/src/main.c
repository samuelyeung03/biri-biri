#include <zephyr/device.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/kernel.h>

#define TX_UART_NODE DT_NODELABEL(rp1_uart0)
#define HEARTBEAT_LED_NODE DT_ALIAS(led0)

int main(void)
{
	const struct device *tx_uart = DEVICE_DT_GET(TX_UART_NODE);
	unsigned char ch;
#if DT_NODE_HAS_STATUS(HEARTBEAT_LED_NODE, okay)
	const struct gpio_dt_spec heartbeat_led = GPIO_DT_SPEC_GET(HEARTBEAT_LED_NODE, gpios);
#endif

	if (!device_is_ready(tx_uart)) {
		return 0;
	}

#if DT_NODE_HAS_STATUS(HEARTBEAT_LED_NODE, okay)
	if (gpio_is_ready_dt(&heartbeat_led)) {
		gpio_pin_configure_dt(&heartbeat_led, GPIO_OUTPUT_INACTIVE);
	}
#endif

	while (1) {
		if (uart_poll_in(tx_uart, &ch) == 0) {
			uart_poll_out(tx_uart, ch);

#if DT_NODE_HAS_STATUS(HEARTBEAT_LED_NODE, okay)
			if (gpio_is_ready_dt(&heartbeat_led)) {
				gpio_pin_set_dt(&heartbeat_led, 1);
				k_sleep(K_MSEC(5));
				gpio_pin_set_dt(&heartbeat_led, 0);
			}
#endif
		} else {
			k_sleep(K_MSEC(1));
		}
	}
}
