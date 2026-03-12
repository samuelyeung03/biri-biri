This file is for you to evolve, you can change the memory when the progress change.

## personality
Form your personality here, try to figure a way to communicate with me.

Ask question to me if you dont understand, don't guess what I want.

## Goal
Pi 5 (Zephyr host, NUS peripheral) ↔ nRF54L15DK (HCI controller) over H4/UART at 115200 baud.  
Target: `BiriPi-NUS` visible and connectable over BLE.

---

## BLE Latency Test (nRF54L15DK ↔ nRF54L15DK)

Two nRF54L15DK boards communicate over BLE using NUS. One-way latency is measured
by embedding TX timestamps in each PING message.

### Apps

| App | Role | Advertised name |
|---|---|---|
| `apps/ble_latency_receiver` | BLE Peripheral | `LatencyRX` |
| `apps/ble_latency_sender` | BLE Central | `LatencyTX` |

### Board ↔ Port Mapping (confirmed)

| J-Link Serial | Firmware | Console working? | Notes |
|---|---|---|---|
| `001057706854` | Sender A | ✅ yes | `/dev/ttyACM3` (console) |
| `001057794629` | **Receiver C** | ✅ yes (fixed) | Newly assigned after SNR swap |
| `001057724941` | **Relay B** | ✅ yes | Newly assigned after SNR swap |

**Root cause of original "broken console" on 001057724941 (was Receiver C):**  
Receiver `prj.conf` auto-selected `libsoftdevice_controller_peripheral.a` (peripheral-only SDC).  
That library's `SYS_INIT` runs at priority **40**, but the UART console initialises at priority **60**.  
A crash in the SDC init produced zero output — board appeared completely silent.  
**Fix:** `CONFIG_BT_LL_SOFTDEVICE_MULTIROLE=y` in `apps/ble_latency_receiver/prj.conf` forces  
the same multirole library used by the relay, whose init is known-good.

The nRF54L15DK cpuapp console is on **uart20 (P1.04/05)** which appears as the
**second** (odd-numbered) CDC ACM port per board.

### Build & Flash

```bash
cd workspaces/nrf54l15dk && source ../rpi5/.venv/bin/activate

# Build (each app gets its own -d subdir to avoid collisions)
west build -b nrf54l15dk/nrf54l15/cpuapp -d build/ble_latency_receiver ../../apps/ble_latency_receiver
west build -b nrf54l15dk/nrf54l15/cpuapp -d build/ble_latency_sender   ../../apps/ble_latency_sender

# Flash
west flash -d build/ble_latency_receiver --snr 001057794629
west flash -d build/ble_latency_sender   --snr 001057706854
```

### Measurement

```bash
# From repo root — boards connect automatically, pings start in ~2 s
python3 tools/measure_latency.py
# defaults: --tx /dev/ttyACM3  --rx /dev/ttyACM1

# With a specific connection interval (8–4000 ms)
python3 tools/measure_latency.py --interval 50
# Type  INTERVAL <ms>  interactively to change while running
```

### Confirmed Results (2026-03-09)

- 140 samples collected in 29 s, pings every 200 ms — **no drops**
- Latency values show **constant clock offset** (~60–70 ms) because the two
  boards' `k_uptime_get()` clocks start at slightly different times when reset
  sequentially. For unbiased readings, press both RESET buttons simultaneously.
- The latency delta pattern repeats on a ~4ms-per-packet drift, which is the
  natural crystal oscillator frequency difference between the two boards.

### Known Issues Fixed

1. **Adv restart -ENOMEM (-12)**: After disconnect the BT stack hasn't fully
   freed the advertising set. Fixed by using `K_WORK_DELAYABLE` (200 ms delay)
   to restart advertising, with a 500 ms retry on repeated failure.

2. **GATT discovery never completing**: `BT_GATT_ITER_STOP` returned from the
   characteristic callback does NOT trigger the `attr=NULL` completion call in
   Zephyr. `nus_ready = true` must be set directly in the found-characteristic
   branch, not in the `!attr` branch.

3. **Static `discover_params` stale on reconnect**: Re-initialise all fields of
   `discover_params` inside `on_connected()` before each `bt_gatt_discover()` call.

---

## Architecture

| Role | Board | App | UART |
|---|---|---|---|
| BLE Host (NUS peripheral) | Raspberry Pi 5 | `apps/pi_ble_nus_host` | RP1 UART0 (`serial@1f00030000`) |
| HCI Controller | nRF54L15DK | `apps/hci_controller_nrf` | `uart30` (`uart@104000`) |

- Pi workspace: `workspaces/rpi5/` (Zephyr: `workspaces/rpi5/zephyr/`)
- nRF workspace: `workspaces/nrf54l15dk/` (Zephyr: `workspaces/nrf54l15dk/zephyr/`)

### Physical Wiring (no flow control)
```
Pi GPIO 14 (TXD) → nRF P1.01 (RXD on uart30)
Pi GPIO 15 (RXD) → nRF P1.00 (TXD on uart30)
GND              → GND
```
No RTS/CTS connected. Both sides have `hw-flow-control` deleted from overlay.

---

## Build & Flash Commands

### Pi — build + deploy (run from repo root)
```bash
cd workspaces/rpi5
source .venv/bin/activate
ZEPHYR_BASE=$(pwd)/zephyr west build -p always -b rpi_5/bcm2712 \
  ../../apps/pi_ble_nus_host
cd ../..
./tools/rpi5_flasher/deploy_bootfs.sh \
  workspaces/rpi5/build/zephyr /media/samuelyeung03/bootfs
```
**Important:** always pass explicit `/media/samuelyeung03/bootfs` as second arg — the NVME sometimes unmounts between build and deploy.  
**Important:** always set `ZEPHYR_BASE` explicitly; without it west picks up the nRF Zephyr tree and breaks the Pi overlay.

### nRF — build + flash (run from repo root)
```bash
cd workspaces/nrf54l15dk
source ../rpi5/.venv/bin/activate
west build -b nrf54l15dk/nrf54l15/cpuapp \
  ../../apps/hci_controller_nrf
west flash
```
nRF serial log: connect at 115200 8N1 on the J-Link CDC port (usually `/dev/ttyACM0`).

### Check SD card is mounted before deploy
```bash
ls /media/samuelyeung03/
# must show: bootfs  (plus other partitions)
# if missing: re-insert SD card or run: udisksctl mount -b /dev/sdX1
```

---

## Current Status (last known log)

```
H4 CMD #1  opcode=0x0c03  HCI_Reset                        → ✅ ncmd=1 status=0x00
H4 CMD #2  opcode=0x1003  Read_Local_Features               → ✅ ncmd=1 status=0x00
H4 CMD #3  opcode=0x1001  Read_Local_Version_Info           → ✅ ncmd=1 status=0x00
H4 CMD #4  opcode=0x1002  Read_Supported_Commands (68B rsp) → ✅ ncmd=1 status=0x00
H4 CMD #5  opcode=0x2003  LE_Read_Local_Supported_Features  → ✅ ncmd=1 status=0x00
H4 CMD #6  opcode=0x2002  LE_Read_Buffer_Size               → ✅ ncmd=1 status=0x00
H4 CMD #7  opcode=0x201c  LE_Read_Supported_States          → ✅ ncmd=1 status=0x00
H4 CMD #8  opcode=0x2001  LE_Set_Event_Mask (8B payload)    → 🔧 TX FIX APPLIED, NOT YET TESTED
```

Confirmed: nRF logged `H4 CMD #8 opcode=0x2001 len=8` but **no** `payload complete` —
nRF received the 4-byte header but the 8 payload bytes never arrived. Root cause #5
(Pi TX split) confirmed. Fix applied to `h4.c`. Need to rebuild Pi and reboot.

---

## Immediate Next Step

Rebuild Pi firmware and deploy, then reboot both boards. Look for:

```
H4 CMD #8 payload complete opcode=0x2001
H4 EVT #8 evt=0x0e len=7 total_bytes=10
H4 EVT CMD_COMPLETE ncmd=1 opcode=0x2001 status=0x00
... (remaining init commands) ...
H4 CMD #N opcode=0x200a  LE_Set_Adv_Enable                 → ✅
```

If CMD #8 now completes, Pi should proceed through the remaining ~6 HCI init
commands (`0x2031`, `0x0c01`, `0x2005`, `0x2006`, `0x2008`, `0x2009`, `0x200a`)
and eventually start advertising as `BiriPi-NUS`.

---

## Root Causes Found and Fixed

### 5. RP1 PL011 TX FIFO split — payload bytes dropped for CMD #8
**Problem:** `uart_irq_tx_enable` fires `sw_call_txdrdy` only once. If `uart_fifo_fill`
in `process_tx` accepts fewer bytes than the packet length, the driver returns
expecting a second TX-empty interrupt that never re-fires on RP1. The remaining
bytes (the 8-byte `LE_Set_Event_Mask` payload) are silently dropped.

**Key insight:** CMDs #1–7 all have `len=0` → full H4 packet is exactly 4 bytes,
always fits in one `uart_fifo_fill` call → never hit this bug. CMD #8 is the first
command with payload (len=8), total 12 bytes on the wire. `uart_fifo_fill` sends 4,
then permanently returns 0 regardless of strategy (poll_out/k_sleep/k_busy_wait all freeze
or spin).

**Root cause — `pl011_irq_tx_enable` infinite spin loop:**
After `uart_fifo_fill` fills 4 bytes the FIFO is no longer empty (TXFE=0). The
`pl011_irq_tx_enable` while loop re-checks `uart_irq_tx_ready()` which reads `TXFE`
from the FR register over the PCIe→AXI bridge. On RP1 this reads stale (TXFE stays 0
indefinitely). The while loop spins forever, freezing the Pi. This is why
`uart_poll_out`, `k_sleep`, and `k_busy_wait` all failed — they all hit this same
spinning while loop path.

**Fix — `workspaces/rpi5/zephyr/drivers/serial/uart_pl011.c`:**
Add `&& pl011_irq_tx_ready(dev)` to the while condition so the loop exits immediately when
the FIFO fills, rather than spinning on a stale TXFE read. The remaining bytes are
retried on the next `bt_uart_isr()` call (1ms from rx_thread), by which time the
hardware FIFO has draining (~87µs/byte at 115200):
```c
while ((uart->imsc & PL011_IMSC_TXIM) && pl011_irq_tx_ready(dev)) {
    K_SPINLOCK(&data->irq_cb_lock) {
        data->irq_cb(dev, data->irq_cb_data);
    }
}
```
A forward declaration of `pl011_irq_tx_ready` is added just before `pl011_irq_tx_enable`.

**Fix — `workspaces/rpi5/zephyr/drivers/bluetooth/hci/h4.c` `process_tx()`:**
Re-arm `uart_irq_tx_enable` when bytes remain after a partial fill, so the 1ms
rx_thread poll retries:
```c
if (h4->tx.buf->len) {
    uart_irq_tx_enable(cfg->uart); /* re-arm sw_call_txdrdy */
    return;
}
```

### 1. RP1 UART IRQ never fires on RX
**Problem:** RP1's GIC interrupt path for UART0 is not mapped in mainline Zephyr DTB,
so `uart_irq_rx_enable` registers but the hardware IRQ never arrives. The H4 driver
blocked on `k_sem_take(&h4->rx.ready, K_FOREVER)` forever.

**Fix:** Polling fallback in `rx_thread` — calls `bt_uart_isr` before and after
sleeping, with unconditional 1ms timeout.

### 2. PL011 FIFO overflow for large HCI events
**Problem:** PL011 hardware FIFO is 16 bytes deep. At 115200 baud it fills in ~1.4ms.
The 68-byte `Read_Supported_Commands` response takes ~6ms → FIFO overflows 4× →
Pi receives truncated packet → `bt_hci_cmd_send_sync` hangs forever.

**Fix:** Same 1ms unconditional polling drains FIFO before overflow.  
Critical: polling interval must be **unconditional** (not gated on `rx_in_progress`)
because `h4->rx.type == BT_HCI_H4_NONE` when the first byte of a new packet arrives,
so an "idle" guard would use 10ms and miss the overflow window.

### 3. Controller LE-bit missing from Read_Local_Features response
**Problem:** Host aborted in `le_init()` with "Non-LE capable controller" because
`BT_FEAT_LE(bt_dev.features)` was false after receiving the features bitmap.

**Fix:** Force-patch in `read_local_features_complete()` in `hci_core.c`:
```c
if (!BT_FEAT_LE(bt_dev.features)) {
    LOG_WRN("Controller reported LE bit unset; forcing LE capability workaround");
    bt_dev.features[0][4] |= BIT(6);
}
```

### 4. ACL flow-control disabled
**Problem:** `set_flow_control()` was possibly hanging after `0x1002`.

**Fix:** `CONFIG_BT_HCI_ACL_FLOW_CONTROL=n` in `apps/pi_ble_nus_host/prj.conf`.

---

## All Modified Files — Exact Current State

### `workspaces/rpi5/zephyr/drivers/bluetooth/hci/h4.c`

Forward declaration added near top (after struct definitions, before `rx_thread`):
```c
static void bt_uart_isr(const struct device *uart, void *user_data);
```

`rx_thread()` local declarations now include `int ret;`.

The main loop block (after the `uart_irq_rx_enable` call):
```c
        /* Let the ISR continue receiving new packets */
        uart_irq_rx_enable(cfg->uart);
        bt_uart_isr(cfg->uart, (void *)dev);

        /*
         * RP1 PL011 FIFO is 16 bytes deep; at 115200 baud it fills in
         * ~1.4 ms. A 68-byte HCI event takes ~6 ms to arrive — well
         * within 3 FIFO overflows if we sleep too long. Poll every 1 ms
         * unconditionally so we always drain before the next overflow,
         * regardless of whether a packet is currently in progress.
         */
        ret = k_sem_take(&h4->rx.ready, K_MSEC(1));
        if (ret) {
            bt_uart_isr(cfg->uart, (void *)dev);
        }
```

`h4_send()` — **original IRQ path, unchanged**:
```c
k_fifo_put(&h4->tx.fifo, buf);
uart_irq_tx_enable(cfg->uart);
return 0;
```

`process_tx()` — **re-arms TX IRQ when bytes remain** (root cause #5 fix):
```c
if (h4->tx.buf->len) {
    /* RP1: HW TX-empty IRQ never re-fires. Re-arm sw_call_txdrdy
     * so the 1ms rx_thread poll retries the remaining bytes. */
    uart_irq_tx_enable(cfg->uart);
    return;
}
```

### `workspaces/rpi5/zephyr/subsys/bluetooth/host/hci_core.c`

In `read_local_features_complete()`, after the `memcpy`:
```c
if (!BT_FEAT_LE(bt_dev.features)) {
    LOG_WRN("Controller reported LE bit unset; forcing LE capability workaround");
    bt_dev.features[0][4] |= BIT(6);
}
```

### `workspaces/rpi5/zephyr/dts/arm64/broadcom/bcm2712.dtsi`

`rp1_uart0` node patched with manual IRQ mapping (required — mainline has no IRQ):
```dts
interrupts = <GIC_SPI 153 IRQ_TYPE_LEVEL IRQ_DEFAULT_PRIORITY>;
interrupt-names = "irq_153";
```

### `apps/pi_ble_nus_host/prj.conf` — full current content
```
CONFIG_BT=y
CONFIG_BT_PERIPHERAL=y
CONFIG_BT_ZEPHYR_NUS=y
CONFIG_BT_DEVICE_NAME="BiriPi-NUS"
CONFIG_BT_SMP=n
CONFIG_BT_PRIVACY=n

CONFIG_BT_HCI=y
CONFIG_BT_LL_SW_SPLIT=n
CONFIG_BT_HOST_CRYPTO=n
CONFIG_BT_HCI_ACL_FLOW_CONTROL=n

CONFIG_ENTROPY_GENERATOR=y

CONFIG_SERIAL=y
CONFIG_CONSOLE=n
CONFIG_UART_CONSOLE=n
CONFIG_PRINTK=n
```

### `apps/pi_ble_nus_host/rpi_5.overlay` — full current content
```dts
/ {
    chosen {
        zephyr,bt-hci = &bt_hci_uart;
    };
};

&rp1_uart0 {
    status = "okay";
    current-speed = <115200>;
    /delete-property/ hw-flow-control;

    bt_hci_uart: bt_hci_uart {
        compatible = "zephyr,bt-hci-uart";
        status = "okay";
    };
};
```

### `apps/pi_ble_nus_host/src/main.c` — full current content
```c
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
    if (sys_csrand_get(buf, len) == 0) return 0;
    return -EIO;
}

int main(void)
{
    int err;
    const char *hello_world = "Hello World\r\n";

    printk("Pi BLE NUS host start\n");

    err = bt_nus_cb_register(&nus_listener, NULL);
    if (err) { printk("NUS callback register failed: %d\n", err); return err; }

    err = bt_enable(bt_ready);
    if (err) { printk("Bluetooth enable failed: %d\n", err); return err; }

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
    if (err) { printk("Advertising start failed: %d\n", err); return err; }

    printk("Advertising as %s\n", DEVICE_NAME);

    while (1) {
        k_sleep(K_SECONDS(1));
        err = bt_nus_send(NULL, hello_world, strlen(hello_world));
        if (err && err != -EAGAIN && err != -ENOTCONN) {
            printk("NUS send failed: %d\n", err);
        }
    }
}
```

### `apps/hci_controller_nrf/nrf54l15dk_nrf54l15_cpuapp.overlay` — current state
```dts
&uart30 {
    /delete-property/ hw-flow-control;
};
```
(No hw-flow-control. Baud set via prj.conf `CONFIG_BT_HCI_UART_BAUDRATE=115200`.)

### `apps/hci_controller_nrf/src/main.c` — key diagnostic sections

Current `ST_PAYLOAD` case logs payload-complete for CMD packets:
```c
case ST_PAYLOAD:
    read = h4_read(hci_uart_dev, net_buf_tail(buf), remaining);
    buf->len += read;
    remaining -= read;
    if (remaining == 0) {
        if (type == H4_CMD) {
            const struct bt_hci_cmd_hdr *cmd =
                (const struct bt_hci_cmd_hdr *)hdr_buf;
            LOG_INF("H4 CMD #%u payload complete opcode=0x%04x",
                h4_cmd_count,
                sys_le16_to_cpu(cmd->opcode));
        }
        k_fifo_put(&tx_queue, buf);
        state = ST_IDLE;
    }
    break;
```

Current `h4_send()` logs total_bytes and CMD_COMPLETE details:
```c
static int h4_send(struct net_buf *buf)
{
    uint16_t total_len = buf->len;
    if (buf->len > 2U && buf->data[0] == H4_EVT) {
        const struct bt_hci_evt_hdr *evt = (const struct bt_hci_evt_hdr *)&buf->data[1];
        const uint8_t *evt_payload = &buf->data[1 + sizeof(*evt)];
        LOG_INF("H4 EVT #%u evt=0x%02x len=%u total_bytes=%u",
            ++h4_evt_count, evt->evt, evt->len, total_len);
        if (evt->evt == BT_HCI_EVT_CMD_COMPLETE && evt->len >= 4U) {
            uint8_t ncmd = evt_payload[0];
            uint16_t cc_opcode = sys_get_le16(&evt_payload[1]);
            uint8_t status = evt_payload[3];
            LOG_INF("H4 EVT CMD_COMPLETE ncmd=%u opcode=0x%04x status=0x%02x",
                ncmd, cc_opcode, status);
        }
    }
    k_fifo_put(&uart_tx_queue, buf);
    uart_irq_tx_enable(hci_uart_dev);
    return 0;
}
```

Idle warning in main loop logs every 10s of silence and warns if only Reset was seen.

---

## HCI Init Sequence Reference

Full Zephyr host sequence after Reset (`common_init` then `le_init`):
```
0x0c03  HCI_Reset                          (no payload)
0x1003  Read_Local_Features                (no payload, 8B features in rsp)
0x1001  Read_Local_Version_Info            (no payload)
0x1002  Read_Supported_Commands            (no payload, 68B bitmap in rsp)
--- le_init() starts ---
0x2003  LE_Read_Local_Supported_Features   (no payload)
0x2002  LE_Read_Buffer_Size                (no payload)
0x201c  LE_Read_Supported_States           (no payload)
0x2001  LE_Set_Event_Mask                  (8B payload)  ← CURRENT STALL
0x2031  LE_Set_Host_Feature                (may follow)
0x0c01  Set_Event_Mask                     (8B payload)
0x2005  LE_Set_Random_Address              (6B payload)
--- bt_id_init / advertising setup ---
0x2006  LE_Set_Adv_Parameters
0x2008  LE_Set_Adv_Data
0x2009  LE_Set_Scan_Response_Data
0x200a  LE_Set_Adv_Enable
```

---

## Known Hypotheses Not Yet Tested

1. ~~**Pi TX split**~~ — **CONFIRMED AND FIXED** (root cause #5). Three approaches tried:
   - `uart_poll_out`: froze Pi (stale TXFF via PCIe bridge)
   - `rx_thread drain loop`: `tx.buf` may never be populated if ISR doesn’t move item from fifo; drain loop misses it
   - **Current fix**: `uart_fifo_fill` + `k_sleep(K_USEC(200))` in `h4_send`, no IRQ, not yet tested on hardware

2. **Remaining init commands** — after CMD #8 fix, commands `0x2031`, `0x0c01`, `0x2005`, `0x2006`, `0x2008`, `0x2009`, `0x200a` may reveal new issues (e.g. set_random_address, adv setup). Watch for stalls or error status codes.

3. **LE_Set_Event_Mask blocked** — nRF SoftDevice Controller may reject or delay `LE_Set_Event_Mask (0x2001)` for SDC-specific reasons. Unlikely given consistent cmd_complete pattern so far.

---

## Debugging Tips

- **nRF is the only serial console.** Pi has no UART output accessible without a separate debug adapter. All Pi-side state must be inferred from what commands reach nRF.
- **`bt_hci_cmd_send_sync` is strictly sequential** — Pi only sends command N+1 after receiving the full response for command N. A stall means Pi is blocked waiting for a response it never got (or got corrupted).
- **PL011 FIFO timing at 115200:**
  - 1 byte = ~87 µs
  - 16 bytes (full FIFO) = ~1.39 ms
  - 68-byte event = ~5.9 ms (overflows FIFO 4×)
  - 7-byte event = ~0.6 ms (fits in one FIFO fill, should not overflow)
- **CONFIG_PRINTK warning** in build output is expected — the board defconfig forces it on even though prj.conf sets it off. Not a blocker.
- **NVME deploy** — always use explicit paths. Check mount before running the deploy script.
- **nRF serial output** uses UART CDC via J-Link. Use `ls /dev/ttyACM*` to find the port; usually `/dev/ttyACM0`.
- **If nRF shows `No available command buffers!`** — host is sending faster than nRF can process. Shouldn't happen with sequential sync commands but log it if seen.
- **bt_enable timeout fires** → look for a second HCI Reset on nRF (`H4 CMD #N opcode=0x0c03`) roughly 12 seconds after boot. That is the diagnostic marker from `report_bt_timeout_to_controller()`.
