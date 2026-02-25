#include <zephyr/device.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/kernel.h>

#define TX_UART_NODE DT_NODELABEL(uart10)
#define HEARTBEAT_LED_NODE DT_ALIAS(led0)
static void uart_send_string(const struct device *uart, const char *str)
{
	for (size_t index = 0; str[index] != '\0'; index++) {
		uart_poll_out(uart, (unsigned char)str[index]);
	}
}

int main(void)
{
	const struct device *tx_uart = DEVICE_DT_GET(TX_UART_NODE);
	bool led_on = false;
	uint32_t tick_count = 0;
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
		if ((tick_count % 2U) == 0U) {
			uart_send_string(tx_uart, "Hello World\r\n");
		}

#if DT_NODE_HAS_STATUS(HEARTBEAT_LED_NODE, okay)
		if (gpio_is_ready_dt(&heartbeat_led)) {
			led_on = !led_on;
			gpio_pin_set_dt(&heartbeat_led, led_on ? 1 : 0);
		}
#endif

		tick_count++;
		k_sleep(K_MSEC(500));
	}
}
