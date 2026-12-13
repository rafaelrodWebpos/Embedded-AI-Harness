# Fork rafaelrodWebpos/Embedded-AI-Harness

Fork of `SensorsIot/Embedded-AI-Harness` at `db6a093`. It adds bench
capabilities and changes nothing else. villa-1 added the first two; villa-2
(this change, not installed until the independent read-only review S6 passes)
adds four more, listed in the second table.

| Capability | API | What it does |
|---|---|---|
| `bench-ap-internet` | `GET`/`POST /api/wifi/internet` `{"enabled": bool}` | Internet egress for SoftAP clients through the uplink (`eth0`), **public addresses only** |
| `bench-sntp-block` | `POST /api/wifi/sntp_block` `{"blocked": bool}` | Drops UDP/123 from the AP network (an SNTP attempt times out) |

| Capability (villa-2) | API | What it does |
|---|---|---|
| `bench-dns-override` (CR-TB-05) | `GET`/`POST /api/wifi/dns_override` `{"enabled": bool, "host": "github.com"}` | The AP's dnsmasq answers that one name with 192.168.4.1; an HTTPS server with a self-signed certificate (generated on the Pi, never in git) listens on 192.168.4.1:443 and answers 404 to everything |
| `bench-mqtt-auth` (CR-TB-03) | `POST /api/mqtt/start` `{"user": …, "pass": …}` | Test broker with `allow_anonymous false` and a temporary password file (0600, hashed in place with `mosquitto_passwd -U`, deleted on stop) |
| `bench-traffic-capture` (CR-TB-04) | `POST /api/capture/start` `{"mac": …, "seconds": 1-600}`, `GET /api/capture/result`, `POST /api/capture/stop` | `tcpdump` on the AP interface only, frames from that MAC only; returns a summary per destination (proto, address, port, unicast/broadcast/multicast, packets), never payloads; nothing written to disk |
| `bench-serial-write` | `POST /api/serial/write` (FR-030, already in the original) | Only reported in `capabilities` now |

All are reported by `GET /api/info` (`capabilities`, plus `build` = installed git
sha) and by `GET /api/wifi/internet` (`internet`, `sntp_blocked`, `lan_blocked`,
`rules_ok`, `rules`). `GET /api/wifi/ap_status` also carries `internet` and
`sntp_blocked`.

## Safety

* **Off by default**: at portal start-up and on every `ap_stop`.
* Rules live in dedicated chains (`HARNESS_AP_FWD`, `HARNESS_AP_NAT`,
  `HARNESS_AP_FWD6`) hooked at **position 1** of `FORWARD`/`POSTROUTING`, ahead
  of anything older. Rewritten atomically (`iptables-restore --noflush`).
* With egress on, every private, link-local, CGNAT, loopback, multicast and
  reserved destination is dropped before the uplink `ACCEPT`; only the AP's own
  subnet is allowed. Nothing new enters the AP from outside. IPv6 forwarding to
  or from the AP is always dropped.
* AP clients resolve names through dnsmasq on the Pi, with public resolvers
  (`1.1.1.1`, `8.8.8.8`) while on and no upstream while off — never the LAN's.
* The old `internet: true` of `ap_start` / `enter-portal` and the sniffer use
  the same chains: no path NATs the AP into the LAN any more.

`pi/ap_egress.py` holds the rule sets as pure functions; `pytest/host/test_ap_egress.py`
checks them (exact order, every private range dropped, SNTP block, idempotence,
ip_forward restored, closed state on failure).

### villa-2 safety

* `bench-dns-override` and the capture are **off by default**: at portal start-up
  and on every `ap_stop`. The DNS override only changes what the AP's own
  dnsmasq answers (an `addn-hosts` file that is empty while off); the HTTPS
  server binds to the AP address only, never `0.0.0.0`, and serves nothing.
* The capture listens on `wlan0` only, never the uplink, and only to frames
  whose source MAC is the DUT's.
* The test broker's password file exists only while a broker started with
  credentials runs; the password never appears on a command line.
* The egress chains of villa-1 are not touched: the LAN stays blocked.
* New package on the Pi: `tcpdump` (owner's decision D6, H-86).

### villa-2: opening a native-USB port no longer resets the DUT (upstream #86, 2026-11-18)

* `pi/plain_rfc2217_server.py` takes the #86 part of upstream PR #87 unchanged:
  open with DTR held high and always drop RTS before DTR (also on client
  disconnect), so the lines never pass through DTR=0/RTS=1, the
  USB-Serial/JTAG chip-reset combination. Before, the proxy rebooted a running
  ESP32 ~2 s after every hotplug add. The PR's #85 part (relay redirects) is not
  taken. Host test: `pytest/host/test_rfc2217_open_no_reset.py`.

### villa-2: every flash_args option applied (upstream #52, 2026-11-18)

* `/api/flash` reads a `flash_args` part with `pi/flash_args.py`, which applies
  every `--flash-mode/--flash-freq/--flash-size` on every line (also the
  `--flash_freq` and `--flash-freq=80m` forms). Before, only the first option of
  a line was read, so ESP-IDF's one-line options flashed at the default 40m with
  the size kept. `testbench_driver.flash(..., flash_args=...)` sends the option
  lines; without it the defaults (dio, 40m, keep) still apply. Host test:
  `pytest/host/test_flash_args.py`.
* Review of 2026-11-18 (A-1..A-3): what reaches esptool is checked against
  closed lists and answered with 400 otherwise — flash_mode in
  {qio, qout, dio, dout, keep}, flash_freq `<n>m`/keep, flash_size
  `<n>MB`/keep/detect (flash_args and form fields alike); every offset
  (flash_args and `bin@`) hex or decimal without sign or `_`, aligned to
  0x1000 (0x0 allowed) and below the flash size (128 MB bound when the size is
  keep/detect); a flash_args line with tokens left over, an unknown option or
  an option without a value is rejected.

### villa-2: uploads kept byte-exact (2026-11-15)

* The four multipart handlers (`_parse_multipart`, `/api/firmware/upload`,
  `/api/flash`, `/api/ota`) split the body with `pi/multipart_body.py`, which
  removes only the line break that belongs to each delimiter. Before, every
  part went through `bytes.strip()` (inherited from upstream `1e3695f`), so a
  binary ending in `\n`, `\r`, space, tab, `\x0b` or `\x0c` lost those bytes;
  esptool padded with `0xFF` and the bootloader rejected the image ("Image hash
  failed"). Host test: `pytest/host/test_multipart_body.py` (all 256 final bytes).

### villa-2 after the S6 review (H-87)

* **API token (S6-01).** Every `/api/*` request needs the header
  `X-Harness-Token: <token>`, except `GET /api/info`, which without the token
  only returns `ok`, `build` and `capabilities` (no address, name or slots).
  The token is generated on the Pi by `install.sh` in
  `/etc/rfc2217/api-token` (root, 0600, kept across updates) and never leaves
  the Pi except into the laptop's `.env` as `TESTBENCH_TOKEN`; it is never in
  git, in a log or in a response. The portal fails closed: with no valid token
  file every protected route answers 401. `testbench_driver` sends it from
  `TESTBENCH_TOKEN` (or its `token=` argument); the web UI asks for it once and
  keeps it in the browser; the udev and dnsmasq helper scripts read it from the
  file and pass it on stdin, never on a command line. CORS
  (`Access-Control-Allow-Origin: *`) is gone.
* **Test broker on the uplink (S6-02).** mosquitto keeps listening on every
  interface (192.168.4.1 only exists while the AP is up, and tests start the
  broker first), but chain `HARNESS_MQTT_IN`, hooked in `INPUT` for
  `-i eth0 -p tcp --dport 1883`, accepts only the laptop's address from
  `/etc/rfc2217/mqtt-allow` (root, one IPv4, never in git) and drops the rest;
  without the file it drops everything (fail closed). AP clients and `lo` are
  not affected. `GET /api/wifi/internet` reports `mqtt_lan_allowed`.
* **INPUT guard (S6-04).** Chain `HARNESS_AP_IN`, hooked at position 1 of
  `INPUT` for `-i eth0`, drops anything from the uplink addressed to
  192.168.4.0/24, always: a LAN machine routing the AP subnet through the Pi
  reaches nothing there.
* **Root files out of /tmp (S6-03).** The DNS-override hosts file, the test
  broker's `mosquitto.conf` and its password file live under `/run/harness`
  (root, 0711: traversable so dnsmasq and mosquitto, possibly without root, can
  read their own file; not listable, not writable) and `/run/harness/mqtt`
  (root:mosquitto, 0750); files are created `O_EXCL|O_NOFOLLOW` and renamed in
  place; a directory that is a symlink, foreign-owned or writable by others is
  refused.
* **Capture (S6-05)** only while the bench AP is up, and every AP stop (API,
  bench reset, shutdown) stops it.
* **S6-06** the DNS override switch holds the Wi-Fi lock and every `ap_start`
  begins with it off; **S6-07** starting the broker with other credentials (or
  another auth mode) while it runs answers 409; **S6-08** all input regexes use
  full matches (no trailing newline); **S6-09** the HTTPS test server does each
  TLS handshake in its own thread with a 5 s timeout.

### villa-3: `bench-dac` (CR-TB-20, 2026-12-02) — not installed

| Capability (villa-3) | API | What it does |
|---|---|---|
| `bench-dac` | `GET /api/dac/status`, `POST /api/dac/set` `{"channel": 0-3, "volts": x}`, `POST /api/dac/reset` | Programmable voltages from a generic MCP4728 4-channel DAC on the Pi's I²C (12 bits; per channel VDD or internal 4.096 V reference) |

* `pi/dac_mcp4728.py`; config `/etc/rfc2217/dac.json` (installed **disabled** from
  `pi/config/dac.json`). What each channel drives and its `max_v` are bench wiring
  facts written there by the owner; the example is the CR-TB-20 wiring (pressure
  0–5 V, battery-voltage input, loop reference through an MCP6002 follower at 3.3 V — channel 2, label `vref lazos`, `max_v` 3.3: 5 V is refused with 400 and nothing is written).
* The cap lives only in `max_v`: with the internal reference a channel can reach
  4.096 V, above the MCP6002's 3.6 V input limit. When installing or editing
  `/etc/rfc2217/dac.json` on the bench, check channel 2 (`vref lazos`) keeps
  `max_v` ≤ 3.3 and that `GET /api/dac/status` shows it; the 10 kΩ series
  resistor at the follower's input is the second defence.
* Only configured channels can be set; a value above `max_v` or below 0 is refused
  (400), never clamped. Rounding to a DAC code never goes above `max_v`.
* Accuracy: a `vdd` channel is exactly as good as VDD (write the measured 5 V rail
  in `vdd_v`; the 0–5 V pressure channel needs it). Every channel that feeds a
  3.3 V circuit uses `"reference": "internal"` (2.048 V × 2, independent of VDD,
  max 4.096 V), so `max_v` does not move with the 5 V rail.
* At portal start-up and on `POST /api/dac/reset` every configured channel goes to
  its `default_v` and the others to 0 V. Only the volatile registers are written
  (no EEPROM). The capability is reported only if the config is valid and the DAC
  answered that reset.
* The DAC holds its last output while powered, also with the portal stopped; the
  way back sets every channel to 0 V before deleting the module.
* Before connecting the DAC board (owner's conditions, CR-TB-20): measure the
  voltage of its I²C pull-ups (at 5 V it needs a level shifter or the pull-ups
  removed); no DAC output goes straight to a 3.3 V input (follower or divider).
  The MCP4728 factory address 0x60 is also the Si5351's, and the signal generator
  probes bus 1, 0x60 unless its config says otherwise: the portal refuses the DAC
  while the Si5351 is enabled on the same bus and address. The bench has no
  Si5351 (owner, 2026-12-02): when the DAC is installed, `/etc/rfc2217/signalgen.json`
  gets `"si5351": {"enabled": false, ...}`, which also stops the signal generator
  from probing 0x60 (the GPCLK backend is unchanged).
* Electrical design of the bench (owner, 2026-12-02; shared with the 4066 CRs
  CR-TB-16/17/18 and with CR-TB-22): one hardware I²C bus (bus 1, no overlay, no
  change to the Pi's config) split by the HiLetgo level shifter.

  | Side | Devices | I²C address |
  |---|---|---|
  | 3.3 V | Raspberry Pi (master) | — |
  | 3.3 V | MCP23017 reading the DUT outputs (CR-TB-22) | 0x22 (A2..A0 = 010) |
  | 5 V | MCP4728 DAC (CR-TB-20) | 0x60 (factory) |
  | 5 V | MCP23017 #1, CD4066BE of the 8 loops (CR-TB-16), loops 1–4 | 0x20 (000) |
  | 5 V | MCP23017 #2, CD4066BE of the 8 loops (CR-TB-16), loops 5–8 | 0x21 (001) |
  | 5 V | MCP23017 #3, CD4066BE of the valve limits (force and cut, CR-TB-17), float, mains, button (CR-TB-18) and meter (CR-TB-27) — 8 switches | 0x23 (011) |

  Switch count (owner, 2026-12-02): 24 for the loops (3 per loop: series =
  open, parallel resistor = wet, short) + 4 for the valve limits + float + mains
  + button = 31; one expander per side of the 80–90 % rule, so a third one on
  the 5 V side. One MCP23017 of the five bought is a spare.
  CR-TB-27 (2026-12-04) adds the meter switch on 0x23 pin 7 (confirmed by the
  owner, 2026-12-04): 32 switches, 0x23 at 8 of 16 pins.

  The CD4066BE run at 5 V, driven by the 5 V MCP23017s. No two devices share an
  address (MCP23017 range 0x20–0x27, MCP4728 0x60–0x67); the four MCP23017s (0x20, 0x21, 0x22, 0x23) must
  have their A0–A2 pins strapped as above. The DAC's pull-ups are measured by the
  owner on arrival; with the level shifter, 5 V on the DAC side is correct.

  **Board requirement (owner, 2026-12-02):** a 10 kΩ pull-down to GND on every
  CD4066 control input (31 resistors, one per switch, next to the CD4066). After
  a power cut the MCP23017 pins are inputs until the portal starts; the
  pull-downs keep every switch off (loops `abierta`, limits `cortado`, inputs
  `abierto`) instead of floating. With 5 V on an output a 10 kΩ load draws
  0.5 mA, well inside the MCP23017's 25 mA per pin.
* Writes are serialised (one lock per DAC); after a power cycle the outputs are
  whatever the DAC's EEPROM holds (0 V from the factory) until the portal starts —
  check that once on a second-hand board.
* New dependency on the Pi: `smbus2` (already used by the signal generator).
* Host tests: `pytest/host/test_dac_mcp4728.py` (frames against the datasheet,
  config and request checks, reset and zero plans with a fake bus).

### villa-3: `bench-salidas-dut` (CR-TB-22, 2026-12-02) — not installed

| Capability (villa-3) | API | What it does |
|---|---|---|
| `bench-salidas-dut` | `GET /api/dut_outputs/state`, `GET /api/dut_outputs/changes?since=<epoch>&until=<epoch>` | Reads the DUT's outputs through the MCP23017 at 0x22 (3.3 V side) and records every change with the bench clock |

* `pi/dut_outputs.py`; config `/etc/rfc2217/dut_outputs.json` (installed
  **disabled**): bus, address, `poll_ms` (1–100, default 5) and the named pins
  (`in1`, `in2`, `rele`, `zumbador`, `led_rojo`, `led_verde` in the example),
  each optionally `active_low`.
* The expander only listens: at start-up all 16 pins are written as inputs with
  the pull-ups off; nothing else is ever written. Polled every `poll_ms`; the
  first reading is the baseline. The last 20 000 changes are kept (`dropped`
  counts what fell off); read errors are counted in `errors`.
* The capability is reported only with a valid enabled config and an expander
  that answered its set-up. Host tests: `pytest/host/test_dut_outputs.py`.

### villa-3: `bench-lazos-fuga` (CR-TB-16, 2026-12-02) — not installed

| Capability (villa-3) | API | What it does |
|---|---|---|
| `bench-lazos-fuga` | `GET /api/stim/loops`, `POST /api/stim/loop {"loop": 1-8, "state": "seca"\|"mojada"\|"abierta"\|"corto"}`, `POST /api/stim/reset` | Puts each of the 8 supervised leak loops in one of its four states with CD4066 switches |

* `pi/stim_switches.py`; config `/etc/rfc2217/stim.json` (installed
  **disabled**): bus, `reset_state` (default `seca`) and, per loop, the
  expander address and the pins of its three switches. Example: loops 1–4 on
  0x20, loops 5–8 on 0x21, pins 0–11 (series, wet, short per loop).
* Three switches per loop: **series** (off → `abierta`), **wet** (a 4.3 kΩ ±1 %
  resistor across the 10 kΩ EOL: 3.0 kΩ, fraction 0.23, inside the agua FSD
  `mojada` band 0.05–0.40; FR-SON-01 asks for 3 kΩ) and **short** (on → `corto`).
  `seca` = series on; `mojada` = series + wet; `corto` = series + short.
* CD4066 on-resistance: 125–270 Ω typical at 5 V, up to ~500 Ω worst case.
  `mojada` stays inside its band (≈ 0.27 with 500 Ω in both the series and
  the wet switch); `corto` at 500 Ω gives
  ≈ 0.045 (500 Ω across the 10.5 kΩ loop), close to the 0.05 edge — measure Ron when the parts arrive.
* A loop's three switches sit on one expander and its new state goes out in one
  OLAT write; `reset` writes each expander once. At start-up the latch is set to
  `reset_state` before the direction register, and only the configured pins
  become outputs. 0x22 (the DUT-outputs expander) is refused.
* After a power cut the MCP23017 pins are inputs until the portal starts: the
  CD4066 control inputs need the 10 kΩ pull-downs (board requirement above; all off = every loop
  `abierta`). If the portal stops or crashes the expanders keep their last
  state; the way back turns them off.
* Way back: `stim_switches.py --off` drives every configured pin low and returns
  them to inputs. Host tests: `pytest/host/test_stim_switches.py`.

### villa-3: `bench-finales-valvula` (CR-TB-17, 2026-12-02) — not installed

| Capability (villa-3) | API | What it does |
|---|---|---|
| `bench-finales-valvula` | `GET /api/stim/limits`, `POST /api/stim/limit {"limit": "abierta"\|"cerrada", "state": "real"\|"activo"\|"cortado"}` | With the real valve: each limit switch seen as the real contact, forced active, or cut (never arrives) |

* Same module and config as CR-TB-16 (`pi/stim_switches.py`, `stim.json`,
  section `limits`); example: 0x23, pins 0–1 (`abierta`: cut, force) and 2–3
  (`cerrada`). Each kind is reported as a capability only when configured.
* Two switches per limit: **cut** in series with the real contact (off → the
  limit never arrives) and **force** across the node's limit input (on → active).
  `real` = cut on; `activo` = cut + force; `cortado` = both off.
* Reset (start-up and `POST /api/stim/reset`): every limit `real`, every loop
  `reset_state`. After a power cut, before the portal starts, the pull-downs
  leave every limit `cortado`.
* The agua bench helper maps its «abierta», «cerrada», «sigue» onto these states;
  «sigue» = both limits `real`.
* An existing `/etc/rfc2217/stim.json` is not overwritten by `install.sh`: add
  the `limits` section by hand on a bench that already has the CR-TB-16 one.
* Start-up is all or nothing across kinds: if one configured expander does not
  answer, no stimulus capability is reported (leave a section out of
  `stim.json` until its parts are wired).

### villa-3: `bench-entradas-digitales` (CR-TB-18, 2026-12-02) — not installed

| Capability (villa-3) | API | What it does |
|---|---|---|
| `bench-entradas-digitales` | `GET /api/stim/inputs`, `POST /api/stim/input {"input": "flotador"\|"red"\|"boton", "state": "cerrado"\|"abierto"}`, `POST /api/stim/pulse {"input": ..., "ms": 10-60000}` | Float, mains-present and local-button inputs of the DUT, each a switch across the input's contact; timed pulse for the button |

* Same module and config (`stim.json`, section `inputs`); example: 0x23,
  pins 4 (`flotador`), 5 (`red`), 6 (`boton`). Each input has a `reset` (its
  idle state: `abierto` by default; `red` = `cerrado` in the example, mains
  present). What `cerrado` means for the node is wiring; the agua bench helper
  maps «con agua», «red presente» onto these states.
* `pulse`: the opposite of the input's idle state (button: a press; `red` with
  idle `cerrado`: a timed mains cut), answers at once, and a timer puts the
  input back to its `reset` after `ms` (409 while a pulse runs on that input;
  `reset` or setting the input ends it). If a reset write fails, a pulse it
  ended stays where it was (the state shows it); if the portal stops mid-pulse
  the latch keeps the pulse state until the next start-up or the way back. Timing is the Pi's timer plus one I²C write (a few ms): fine for the
  ≥ 3 s long press, not a timing reference. A pulse end the expander did not
  acknowledge is counted in `pulse_errors` and the state shows the truth.
* After a power cut, before the portal starts, the pull-downs leave every input
  `abierto` (for `red` in the example: mains absent).

### villa-3: `bench-pulsos-medidor` (CR-TB-27, 2026-12-04) — not installed

| Capability (villa-3) | API | What it does |
|---|---|---|
| `bench-pulsos-medidor` | `POST /api/stim/meter {"count": 1-1000, "close_ms": 3-1000, "period_ms": 4-60000, "bounces": 0-5, "bounce_ms": 2-5}` → `duration_s`; `GET /api/stim/meter` → `running`, `count`, `sent`, `max_error_ms`, `late`, `errors`, `tolerance_ms`; `POST /api/stim/meter/stop` | A train of dry-contact closures on the DUT's meter input (GPIO18 to GND), with programmable bounces at each edge |

* Same module and config: a fourth input `medidor` in `stim.json` (example: 0x23
  pin 7), a CD4066 switch across GPIO18 and the DUT's GND. Its control comes
  from the MCP23017 on the 5 V side (the CD4066 at 5 V needs ≥ 3.5 V on its
  control, which a Pi GPIO cannot give); the contact is isolated from the Pi.
  `reset` must be `abierto` (a meter's reed is open at rest).
* A bounce is an opening of `bounce_ms` then a closing of `bounce_ms`, after
  the leading edge and before the trailing one, inside `close_ms`
  (`4 × bounces × bounce_ms < close_ms`). `close_ms < period_ms`; a train is
  at most 1 h.
* Timing: each edge at an absolute deadline from the train's start (no drift);
  the thread sleeps until 2 ms before it and then spins. The error of every edge
  is measured after its I²C write is acknowledged: `max_error_ms` is the worst,
  `late` counts edges more than 2 ms late (CR-TB-27 asks ± 2 ms).
  `duration_s` is `count × period_ms`: the last opening comes `period_ms −
  close_ms` earlier, so it is an upper bound. A test must
  read `late == 0` before trusting a count near the 50 ms threshold; Linux is not
  real time and the bench says so instead of hiding it.
* One train at a time (409); no `pulse` on `medidor` while it runs. Setting
  `medidor`, `meter/stop` and `reset` end it (contact open). A failed write
  stops the train, counts in `errors` and tries to leave the contact open.
* Not yet measured on the bench: the real edge error under load is the first
  thing to check when the parts arrive (agua `llegada-piezas.md` §7).

### villa-3 after the S6 review (2026-12-04)

Independent read-only review of villa-3 (6dffd70..32ea866): nothing critical or
high; no LAN or Pi service opened to the DUTs; every new route behind the token.
Fixed:

* **Si5351 off by default (medium).** The signal generator's Si5351 is used only
  when `signalgen.json` says `"si5351": {"enabled": true}`; without that its
  address (0x60, also the MCP4728's) is never probed or written. A bench that
  really has a Si5351 must set it, and then a DAC at the same bus and address
  is refused.
* **One I²C address, one owner (medium + low).** `pi/bench_i2c.py`: at portal
  start-up the Si5351 (if enabled), the DAC, the DUT-outputs expander and the
  stimulus expanders are compared; every villa-3 device sharing a (bus,
  address) with another is refused and its capability not reported (the fixed
  reserved lists stay as well).
* **Way back zeroes a disabled DAC (low).** `dac_mcp4728.py --zero <dac.json>
  [<signalgen.json>]` zeroes the DAC at the bus and address in `dac.json` even
  when it is disabled (bus 1, 0x60 if missing or invalid); if no DAC answers it
  says so and goes on. It writes nothing when the Si5351 is enabled at that
  same pair. A Si5351 wired at 0x60 but left disabled would receive those four
  frames: enable it in `signalgen.json` if one is ever wired.

Known and accepted (low):

* **Meter train catch-up.** If the train's thread is held back (load, a long
  I²C transfer), the overdue edges are written back to back, not at their
  period; each counts in `late`, so a test sees it. The last 2 ms before each
  edge spin on the CPU: a 1 h train at a short period keeps one core busy.
  The lock is taken per write only, so the portal never hangs.
* **VDD-referenced DAC channels trust `vdd_v`.** A channel with the VDD
  reference scales with the real supply: if VDD is above the configured
  `vdd_v`, the output can pass `max_v` by the same ratio. Measure VDD when
  wiring; channels that feed 3.3 V circuits use the internal reference.

### villa: `bench-i2c-health` (hardware health, part A, 2026-12-13) — not installed

Read-only: which I²C addresses answer on the Pi's bus, against a list kept on the Pi.

* `pi/i2c_health.py`; config `/etc/rfc2217/i2c_health.json` (installed **disabled**
  from `pi/config/i2c_health.json`; install.sh never overwrites the Pi's own file).
  Each entry: `address`, `label`, `expect` = `present` or `absent` (an address that must
  not answer here, e.g. a chip that now lives on the DUT's bus: if it answers, the
  buses are joined). The shipped list: 0x60 (red MCP4728) present; 0x48, 0x49 and 0x4A
  (blue ADS1115, now on the DUT's own I²C bus) absent.
* `GET /api/i2c/health` (token as every route; 501 when off): `result` = `ok`,
  `falla` (a probed address does not match) or `incompleto` (an address was not
  probed); `missing`, `unexpected`, one row per address and `checked_at` with its
  UTC offset.
* **Never writes:** each probe is an SMBus receive byte (a read transfer). No
  quick-write (i2cdetect's default), no register pointer, no data byte.
* **One owner per address:** an address claimed by a configured device is not
  probed from here. The DAC answers for its own address (`Mcp4728.probe`, the same
  read under its lock); an enabled Si5351 or an expander address is reported as
  "not probed" with its owner.
* **One miss is not a fault:** absent only after 3 reads in a row without ACK,
  20 ms apart; one ACK = present.
* Host tests: `pytest/host/test_i2c_health.py` (a bus that fails the test on any
  write; retries; owner rules; wiring of route, capability, install and way back).

### villa: `bench-gpio-read` (2026-12-13) — not installed

Read-only state of the DUT-control GPIOs (16–27), as `pinctrl get` sees them.

* `GET /api/gpio/read?pins=23,24,25-26` (default: all 16–27; any other pin → 400; no
  `pinctrl` on the Pi → 501): per pin `func` (ip/op/a0…/no), `pull` (pu/pd/pn), `level`
  (hi/lo) and the `raw` line.
* Why: `/api/gpio/status` lists only lines the portal requested, and reading through
  `/api/gpio/set` `"z"` re-requests the line as an input and can change its pull. This
  route never requests a line and never writes: one `pinctrl get <pin>` per pin.
* One miss is not a fault: up to 3 attempts per pin (3 s timeout each); a pin that never
  answers reports `error`, the others still answer.
* Module `pi/gpio_lectura.py`; host tests `pytest/host/test_gpio_lectura.py` (only
  `pinctrl get <pin>` may run; retries; parsing; wiring of route, capability, install and
  way back).

## Install on the Pi

0. **Snapshot** (needed by the way back), as root on the Pi:

   ```bash
   sudo mkdir -p /var/backups/harness
   sudo sh -c 'iptables-save > /var/backups/harness/iptables-antes.rules; ip6tables-save > /var/backups/harness/ip6tables-antes.rules'
   sysctl -n net.ipv4.ip_forward | sudo tee /var/backups/harness/ip_forward-antes
   # every file install.sh --update writes
   sudo tar czf /var/backups/harness/archivos-antes.tgz --ignore-failed-read -C / \
     usr/local/bin/rfc2217-portal usr/local/bin/plain_rfc2217_server.py usr/local/bin/wifi_controller.py \
     usr/local/bin/ble_controller.py usr/local/bin/bcm_gpio.py usr/local/bin/gpclk.py usr/local/bin/morse.py \
     usr/local/bin/si5351.py usr/local/bin/pe4302.py usr/local/bin/signal_generator.py usr/local/bin/sdr_controller.py \
     usr/local/bin/debug_controller.py usr/local/bin/mqtt_controller.py usr/local/bin/netscan_controller.py \
     usr/local/bin/tls_mirror_controller.py usr/local/bin/sniffer.py usr/local/bin/rfc2217-learn-slots \
     usr/local/bin/rfc2217-udev-notify.sh usr/local/bin/wifi-lease-notify.sh usr/local/bin/espota.py \
     etc/rtl_433/rtl_433.conf etc/systemd/system/rfc2217-portal.service etc/udev/rules.d/99-rfc2217-hotplug.rules \
     etc/udev/rules.d/60-openocd.rules etc/dhcpcd.conf etc/hostname etc/hosts
   ```

1. `git clone https://github.com/rafaelrodWebpos/Embedded-AI-Harness.git` and check
   out the tag to install.
2. `sudo bash pi/install.sh --update`
3. Check over HTTP: `GET /api/info` lists the two capabilities and a `build`;
   `GET /api/wifi/internet` says `internet: false`, `rules_ok: true`.

### Installing villa-2 over villa-1 — exact steps (one at a time)

Only after the S6 review. The snapshot of step 0 must be the one taken before
villa-1 (it already exists in `/var/backups/harness`; never overwrite it), so the
way back still returns to the original bench. `<COMMIT>` is the villa-2 commit
the owner approved; `<LAPTOP_IP>` is the LAN address of the laptop as the Pi sees
it (in Windows: `ipconfig`, the IPv4 of the network adapter; WSL runs in mirrored
mode). Neither the token nor the laptop address is ever written in git.

On the Pi (SSH), one step at a time; each must finish without error before the next:

1. Snapshot still there: `sudo ls -l /var/backups/harness` — must list
   `archivos-antes.tgz`, `ip_forward-antes`, `iptables-antes.rules`.
2. `sudo apt-get install -y tcpdump`
3. Laptop address for the test broker (S6-02), before installing so the portal
   reads it at start-up:
   `echo '<LAPTOP_IP>' | sudo tee /etc/rfc2217/mqtt-allow >/dev/null && sudo chmod 600 /etc/rfc2217/mqtt-allow`
4. Fresh clone of the approved commit:
   `rm -rf /tmp/villa-2 && git clone --branch villa-2 https://github.com/rafaelrodWebpos/Embedded-AI-Harness.git /tmp/villa-2 && git -C /tmp/villa-2 rev-parse --short HEAD`
   — must print `<COMMIT>`; if not, stop.
5. `sudo bash /tmp/villa-2/pi/install.sh --update`
6. Token (S6-01): `sudo cat /etc/rfc2217/api-token` — copy the value into the
   laptop's `.env` as `TESTBENCH_TOKEN=<value>` (the `.env` is never committed;
   do not paste it anywhere else). Open the bench web UI once and enter it when
   asked.
7. Checks, from the laptop (Claude runs them with the token from `.env`):
   * `GET /api/info` without the token: `build` = `<COMMIT>`; capabilities
     `bench-ap-internet`, `bench-sntp-block`, `bench-dns-override`,
     `bench-mqtt-auth`, `bench-traffic-capture`, `bench-serial-write`; no
     `host_ip`.
   * `GET /api/wifi/internet` without the token: 401; with it: `internet: false`,
     `rules_ok: true`, `mqtt_lan_allowed: true`.
   * `GET /api/wifi/dns_override`: `enabled: false`.
   * The test broker reachable from the laptop (an MQTT subscription works).
8. `rm -rf /tmp/villa-2` (the installed files live in /usr/local; the way back
   does not need the clone).

If the laptop's address changes later, repeat step 3 with the new one and
`sudo systemctl restart rfc2217-portal`; until then the laptop cannot reach the
broker (fail closed).

## Way back (one command)

```bash
sudo harness-volver-original
```

Stops the portal, removes the `HARNESS_*` chains and their jumps, restores
`net.ipv4.ip_forward` and the snapshot's files, deletes `ap_egress.py`,
`dns_override.py`, `capture_controller.py`, `api_auth.py`, `run_dir.py`, the
`HARNESS_AP_IN` chain and its `INPUT` jump, the API token, `/run/harness`, the
DNS-override certificate, the broker's temporary password file and the build
marker, stops a running capture, restarts the portal and checks that no `HARNESS` rule is left and
`/api/info` no longer lists the capabilities. It lives in `/usr/local/sbin`, so it
works even if the fork's clone is deleted.

## Pushing to this fork

`tools/git-hooks/pre-push` blocks a push whose commits carry a secret
(gitleaks), any value of the owner's local environment file (and the /24 of
any IPv4 in it), or a MAC address. It fails closed without
`git config harness.envfile <path>`. Enable with
`git config core.hooksPath tools/git-hooks`.
