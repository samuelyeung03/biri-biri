/*
 * Simple GPIO input test: read P0.01 every 200ms and log state changes.
 * Used to verify physical wiring from Pi GPIO14 → nRF P0.01.
 */
#include <zephyr/kernel.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/logging/log.h>

LOG_MODULE_REGISTER(gpio_test, LOG_LEVEL_INF);

/* P0.01 */
#define TEST_PORT DT_NODELABEL(gpio0)
#define TEST_PIN  1

int main(void)
{
	const struct device *gpio = DEVICE_DT_GET(TEST_PORT);
	if (!device_is_ready(gpio)) {
		LOG_ERR("GPIO device not ready");
		return -1;
	}

	int ret = gpio_pin_configure(gpio, TEST_PIN,
				     GPIO_INPUT | GPIO_PULL_DOWN);
	if (ret < 0) {
		LOG_ERR("Failed to configure P0.01 as input: %d", ret);
		return ret;
	}

	LOG_INF("GPIO test: reading P0.01 (pull-down), toggle Pi GPIO14 to test");

	int prev = -1;
	int count = 0;
	while (1) {
		int val = gpio_pin_get(gpio, TEST_PIN);
		if (val != prev) {
			LOG_INF("P0.01 = %d (change #%d)", val, ++count);
			prev = val;
		}
		k_msleep(50);
	}
	return 0;
}
