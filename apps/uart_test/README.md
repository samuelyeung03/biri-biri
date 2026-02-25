# UART Hello World test (RPi5 -> nRF54L15DK)

This setup sends `Hello World` from Raspberry Pi 5 UART to nRF54L15DK UART.
The nRF app prints received lines using `printk()` on the onboard debugger terminal.

## Apps

- nRF receiver: `apps/uart_test`
- RPi sender: `apps/pi_uart_tx`

RPi sender behavior:

- Sends `Hello World` every 1 second on UART
- Toggles `led0` heartbeat every 500 ms
- Uses hardware UART (`uart10`) at 230400 baud

## UART configuration

- Baud rate: `230400`
- nRF receiver UART: `uart30` (`RX=P0.1`, `TX=P0.0` from board pinctrl)
- nRF debug console UART: `uart20` (unchanged)
- RPi sender UART: `uart10`

## Wiring

Minimum wiring for one-way test:

- RPi TX -> nRF RX (`P0.1`)
- RPi GND -> nRF GND

Optional (if you also want nRF->RPi later):

- RPi RX -> nRF TX (`P0.0`)

For Raspberry Pi 5, `uart10` is enabled in the app overlay at 230400 baud.
Use `dtoverlay=uart0-pi5` in boot config to route UART to GPIO14/15 on the 40-pin header.

## Build and flash

### 1) Build + flash nRF receiver

From `workspaces/nrf54l15dk`:

```sh
west build -p -b nrf54l15dk/nrf54l15/cpuapp ../../apps/uart_test
west flash
```

Open nRF debug terminal (same one you normally use for `printk`) and you should see:

```text
UART receiver ready on uart30 @ 230400 baud
```

### 2) Build + run RPi sender

From `workspaces/rpi5`:

```sh
source .venv/bin/activate
west build -p -b rpi_5 ../../apps/pi_uart_tx
```

Deploy to mounted boot partition (NVMe bootfs):

```sh
../../tools/rpi5_flasher/deploy_bootfs.sh
```

If your mount path is different:

```sh
../../tools/rpi5_flasher/deploy_bootfs.sh /path/to/bootfs
```

Then unmount and reboot the Pi:

```sh
sync
sudo umount /path/to/bootfs
sudo reboot
```

The app sends:

```text
Hello World
```

every 1 second on UART.

## Expected nRF output

```text
Received: Hello World
Received: Hello World
...
```
