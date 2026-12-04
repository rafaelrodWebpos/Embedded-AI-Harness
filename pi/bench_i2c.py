"""villa-3 (S6): one I²C address, one owner.

The signal generator's Si5351 (only when its config says "enabled": true), the
MCP4728 DAC (bench-dac), the DUT-outputs expander (bench-salidas-dut) and the
stimulus expanders (bench-lazos-fuga, -finales-valvula, -entradas-digitales,
-pulsos-medidor) each claim (bus, address) pairs. If two owners claim the same
pair, every villa-3 owner involved is refused at portal start-up (its
capability is not reported): no chip is ever written as if it were another.
The signal generator itself is not stopped here; the villa-3 device that
collides with it is.

Pure functions over the parsed configs (None = absent or disabled).
"""

SIGGEN = "signal generator Si5351"
DAC = "DAC"
DUT_OUTPUTS = "DUT outputs"
STIM = "stimulus switches"


def claims(siggen=None, dac=None, dut=None, stim=None):
    """[(owner, bus, address)] for every configured chip."""
    out = []
    si = siggen.get("si5351") if isinstance(siggen, dict) else None
    if isinstance(si, dict) and si.get("enabled") is True:
        out.append((SIGGEN, si.get("bus", 1), si.get("address", 0x60)))
    if dac:
        out.append((DAC, dac["bus"], dac["address"]))
    if dut:
        out.append((DUT_OUTPUTS, dut["bus"], dut["address"]))
    if stim:
        addrs = {ch["address"] for key in ("loops", "limits", "inputs") for ch in (stim.get(key) or {}).values()}
        out.extend((STIM, stim["bus"], a) for a in sorted(addrs))
    return out


def safe_clashes(siggen=None, dac=None, dut=None, stim=None):
    """clashes(), but never raises: if the configs cannot be compared (e.g. a
    malformed bus or address in signalgen.json), every villa-3 device is refused
    and the portal still starts."""
    try:
        return clashes(siggen, dac, dut, stim)
    except Exception as e:
        reason = f"I2C addresses cannot be checked ({type(e).__name__}): fix the configs"
        return {DAC: reason, DUT_OUTPUTS: reason, STIM: reason}


def clashes(siggen=None, dac=None, dut=None, stim=None):
    """{owner: "reason"} for every owner sharing a (bus, address) with another owner."""
    seen = {}
    for owner, bus, addr in claims(siggen, dac, dut, stim):
        seen.setdefault((bus, addr), set()).add(owner)
    out = {}
    for (bus, addr), owners in sorted(seen.items()):
        if len(owners) > 1:
            for o in owners:
                others = ", ".join(sorted(owners - {o}))
                out[o] = f"I2C bus {bus} address 0x{addr:02x} is also used by {others}"
    return out
