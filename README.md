# Pi5 + nRF54L15 HCI-over-UART BLE NUS

This workspace now has a strict split Bluetooth design:

- **nRF54L15DK** runs a **Bluetooth HCI UART controller** app.
- **Raspberry Pi 5 (Zephyr)** runs the **Bluetooth host + NUS peripheral** app.
- Your phone connects to the **Pi-hosted NUS service** and receives `Hello World`.

## Apps

- nRF controller app: `apps/hci_controller_nrf`
- Pi host app: `apps/pi_ble_nus_host`

## Wiring (4-wire H4 + RTS/CTS)

### Data + ground

- Pi `GPIO14 (TX)` -> nRF `P0.1 (RX)`
- Pi `GPIO15 (RX)` <- nRF `P0.0 (TX)`
- Pi `GND` <-> nRF `GND`

### Flow control

- Pi `GPIO17 (RTS)` -> nRF `P0.3 (CTS)`
- Pi `GPIO16 (CTS)` <- nRF `P0.2 (RTS)`

## Build

### nRF HCI controller

```bash
cd /home/samuelyeung03/biri-biri
source workspaces/nrf54l15dk/zephyr/zephyr-env.sh
west build -p always -b nrf54l15dk/nrf54l15/cpuapp apps/hci_controller_nrf -d workspaces/nrf54l15dk/build/hci_controller_nrf
```

### Pi host + NUS peripheral

```bash
cd /home/samuelyeung03/biri-biri
source workspaces/rpi5/zephyr/zephyr-env.sh
west build -p always -b rpi_5/bcm2712 apps/pi_ble_nus_host -d workspaces/rpi5/build/pi_ble_nus_host
```

## Flash / Deploy

### Flash nRF

```bash
cd /home/samuelyeung03/biri-biri
source workspaces/nrf54l15dk/zephyr/zephyr-env.sh
west flash -d workspaces/nrf54l15dk/build/hci_controller_nrf/hci_controller_nrf
```

### Deploy Pi image to bootfs

```bash
cd /home/samuelyeung03/biri-biri
./tools/rpi5_flasher/deploy_bootfs.sh workspaces/rpi5/build/pi_ble_nus_host/zephyr /media/samuelyeung03/bootfs
```

Then power-cycle both boards.

## Phone test

1. Open your BLE terminal app.
2. Scan for **`BiriPi-NUS`**.
3. Connect and enable notifications for NUS TX characteristic.
4. Expect `Hello World` periodically.

> Important: in this strict HCI split, the nRF board is the controller transport endpoint.
> The phone should discover the **Pi host peripheral** (`BiriPi-NUS`), not a separate nRF peripheral name.

## nRF debug logs

`apps/hci_controller_nrf` is configured to print info-level logs to terminal (console UART), while HCI traffic remains on `uart30`.
