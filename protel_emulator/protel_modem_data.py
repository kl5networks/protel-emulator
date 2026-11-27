"""Explicit DD8822 <-> 73K212L modem data-plane boundary.

The 73K212L register-control bus is already connected to DD8822 through the
firmware/protocol-inferred Port-B bit-bang adapter.  The telephone payload path
is different: the modem has dedicated TXD/RXD pins, while the verified DD8822
image contains a serial-shaped transmit helper on PD0 and a receive routine
that polls $0010 bit 3.

Those observations are useful but they are not, by themselves, proof of the
physical PCB wiring.  This object therefore keeps the chip-side data interface
usable while making every firmware-side binding explicit:

* with no binding, observed firmware TX bits are recorded but never delivered
  to the modem and queued modem RX bits are not consumed by firmware;
* an ``experimental`` binding may be enabled for sandbox interoperability
  tests without claiming physical-board truth;
* ``verified`` is reserved for a binding backed by independent wiring/behavior
  evidence supplied by the caller.

No analog modulation is implemented here.  This is only the digital boundary
that a later Softmodem bridge can attach to.
"""

from __future__ import annotations

from .protel_devices import SSI73K212L


BINDING_STATES = frozenset(("experimental", "verified"))
UNWIRED = "unwired"
RX_STATUS_ENDPOINT = "$0010.3"
RX_STATUS_MASK = 0x08


class ProtelModemDataError(ValueError):
    pass


class Protel73K212LDataPlane:
    """Gate firmware-side TXD/RXD candidates into the modem chip model."""

    def __init__(self, modem: SSI73K212L, trace=None):
        self.modem = modem
        self.trace = trace if trace is not None else []
        self.tx_binding = None
        self.rx_binding = None
        self.tx_candidate_bits = 0
        self.tx_forwarded_bits = 0
        self.rx_fed_bits = 0
        self.rx_sampled_bits = 0
        self.rx_hidden_samples = 0
        self.rx_status_overlays = 0
        self.trace.append({
            "kind": "73k212l-data-plane",
            "state": UNWIRED,
        })

    @staticmethod
    def _binding(endpoint, status, evidence=""):
        status = str(status or "").strip().lower()
        if status not in BINDING_STATES:
            raise ProtelModemDataError(
                "data-plane binding status must be experimental or verified"
            )
        endpoint = str(endpoint or "").strip()
        if not endpoint:
            raise ProtelModemDataError("data-plane binding endpoint is required")
        evidence = str(evidence or "").strip()
        if status == "verified" and not evidence:
            raise ProtelModemDataError(
                "verified data-plane bindings require an evidence note"
            )
        return {
            "endpoint": endpoint,
            "status": status,
            "evidence": evidence,
        }

    def bind_txd(self, source, status="experimental", evidence=""):
        self.tx_binding = self._binding(source, status, evidence)
        self.trace.append({
            "kind": "73k212l-data-bind",
            "direction": "txd",
            **self.tx_binding,
        })
        return dict(self.tx_binding)

    def bind_rxd(self, sink, status="experimental", evidence=""):
        self.rx_binding = self._binding(sink, status, evidence)
        self.trace.append({
            "kind": "73k212l-data-bind",
            "direction": "rxd",
            **self.rx_binding,
        })
        return dict(self.rx_binding)

    def unbind_txd(self):
        old = self.tx_binding
        self.tx_binding = None
        self.trace.append({"kind": "73k212l-data-unbind", "direction": "txd"})
        return old

    def unbind_rxd(self):
        old = self.rx_binding
        self.rx_binding = None
        self.trace.append({"kind": "73k212l-data-unbind", "direction": "rxd"})
        return old

    def observe_firmware_txd(self, bit, source="firmware-candidate"):
        """Record a candidate firmware TX bit and forward only when bound."""
        bit = 1 if int(bit) else 0
        self.tx_candidate_bits += 1
        forwarded = self.tx_binding is not None
        if forwarded:
            self.modem.txd(bit)
            self.tx_forwarded_bits += 1
        self.trace.append({
            "kind": "73k212l-data-txd-candidate",
            "bit": bit,
            "source": str(source),
            "forwarded": forwarded,
            "binding": dict(self.tx_binding) if self.tx_binding else None,
        })
        return forwarded

    def feed_modem_rxd(self, bits, source="external-modem-path"):
        """Queue chip-side RXD bits without asserting a firmware-side sink."""
        data = [1 if int(bit) else 0 for bit in bits]
        self.modem.feed_rxd(data)
        self.rx_fed_bits += len(data)
        self.trace.append({
            "kind": "73k212l-data-rxd-feed",
            "bits": len(data),
            "source": str(source),
            "firmware_binding": dict(self.rx_binding) if self.rx_binding else None,
        })
        return len(data)

    def sample_firmware_rxd(self, default=1, source="firmware-candidate"):
        """Return modem RXD only when an explicit firmware-side binding exists.

        When unbound, return the caller's idle/default level *without consuming*
        the modem queue.  This is important during reverse engineering: merely
        asking a diagnostic question must not destroy received data or turn an
        unproven $0010 hypothesis into behavior.
        """
        if self.rx_binding is None:
            self.rx_hidden_samples += 1
            bit = 1 if int(default) else 0
            self.trace.append({
                "kind": "73k212l-data-rxd-hidden",
                "bit": bit,
                "source": str(source),
            })
            return bit
        bit = self.modem.rxd(default=default)
        self.rx_sampled_bits += 1
        self.trace.append({
            "kind": "73k212l-data-rxd-sample",
            "bit": bit,
            "source": str(source),
            "binding": dict(self.rx_binding),
        })
        return bit

    def overlay_status_0010(self, value):
        """Experimentally project modem RXD onto DD8822's $0010 bit 3.

        This method is inert unless the RX binding endpoint is exactly
        ``$0010.3``.  It preserves every other bit of the underlying RAM byte.
        The queued modem bit is consumed only for a bound read, making the
        experiment reversible simply by unbinding RXD.
        """
        value = int(value) & 0xFF
        binding = self.rx_binding
        if binding is None or binding.get("endpoint") != RX_STATUS_ENDPOINT:
            return value
        default = 1 if value & RX_STATUS_MASK else 0
        bit = self.sample_firmware_rxd(
            default=default,
            source="%s experimental read overlay" % RX_STATUS_ENDPOINT,
        )
        out = (value & ~RX_STATUS_MASK) | (RX_STATUS_MASK if bit else 0)
        self.rx_status_overlays += 1
        self.trace.append({
            "kind": "73k212l-data-rxd-overlay",
            "endpoint": RX_STATUS_ENDPOINT,
            "old": value,
            "value": out,
            "bit": bit,
            "binding": dict(binding),
        })
        return out

    @property
    def state(self):
        if self.tx_binding is None and self.rx_binding is None:
            return UNWIRED
        states = {
            binding["status"]
            for binding in (self.tx_binding, self.rx_binding)
            if binding is not None
        }
        return "verified" if states == {"verified"} else "experimental"

    def snapshot(self):
        return {
            "state": self.state,
            "tx_binding": dict(self.tx_binding) if self.tx_binding else None,
            "rx_binding": dict(self.rx_binding) if self.rx_binding else None,
            "tx_candidate_bits": self.tx_candidate_bits,
            "tx_forwarded_bits": self.tx_forwarded_bits,
            "rx_fed_bits": self.rx_fed_bits,
            "rx_sampled_bits": self.rx_sampled_bits,
            "rx_hidden_samples": self.rx_hidden_samples,
            "rx_status_overlays": self.rx_status_overlays,
            "queued_modem_txd_bits": len(self.modem.txd_bits),
            "queued_modem_rxd_bits": len(self.modem.rxd_bits),
            "supported_experimental_rx_sink": RX_STATUS_ENDPOINT,
            "analog_path": "not modeled here; attach Softmodem separately",
            "warning": (
                "firmware-side TXD/RXD wiring remains unproven unless an "
                "explicit verified binding with evidence is present"
            ),
        }
