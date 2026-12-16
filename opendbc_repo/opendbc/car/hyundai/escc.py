"""Enhanced SCC (ESCC) interceptor on classic-CAN radar-SCC cars.

The interceptor sits between the front radar and the vehicle CAN. While the host
transmits SCC11-SCC14 it blocks the radar's copies, so the radar stays online and
its FCA11/FCA12 (stock FCW/AEB) keep reaching the vehicle. Each radar SCC11 is
relayed to the host as ESCC (0x2AB). Wire protocol: sunnypilot/opendbc b4503632
(DevTekVE).

The host therefore never disables the radar or replaces its FCA11, FCA12 or
FRT_RADAR11, and the radar's SCC11-SCC14 never reach the host.
"""
from opendbc.car.hyundai.values import CAR, HyundaiFlags, HyundaiSafetyFlags

ESCC_ADDR = 0x2AB
ESCC_LEN = 8
FCA11_ADDR = 0x38D
FCA11_LEN = 8
# The Sonata Hybrid's radar signs each FCA11 with CRC8 and counts CR_FCA_Alive 0-14 (route 228).
FCA11_ALIVE_MOD = 15
# A frame may follow up to two the host missed, so braking that starts across the gap still clamps at once.
FCA11_MAX_ALIVE_STEP = 3
# Ordinary classic radar-SCC cars verified with an interceptor. Others need their own vehicle evidence.
ESCC_CARS = frozenset({CAR.HYUNDAI_SONATA_HYBRID})


def detected(fingerprint) -> bool:
  # The radar's own FCA11 must reach the car side: it is the only stock AEB source left.
  return fingerprint.get(0, {}).get(ESCC_ADDR) == ESCC_LEN and fingerprint.get(0, {}).get(FCA11_ADDR) == FCA11_LEN


def incomplete(candidate, fingerprint) -> bool:
  # An interceptor is relaying, but the rest of the evidence is missing. Ordinary LONG would
  # disable the radar behind it and its stock AEB, so the car keeps factory cruise instead.
  return candidate in ESCC_CARS and ESCC_ADDR in fingerprint.get(0, {}) and not detected(fingerprint)


def eligible(cp) -> bool:
  # ESCC replaces the ordinary classic LONG radar disable. FCA11 cars only:
  # SCC12-AEB cars would lose stock AEB with the radar's SCC12 blocked.
  return bool(cp.carFingerprint in ESCC_CARS and cp.openpilotLongitudinalControl and int(cp.flags) & int(HyundaiFlags.USE_FCA))


def enabled(cp) -> bool:
  # Reads only fields that capnp CarParams readers share with the structs, and only the identity on other cars.
  return bool(eligible(cp) and len(cp.safetyConfigs) == 1 and int(cp.safetyConfigs[0].safetyParam) & int(HyundaiSafetyFlags.ESCC))


def missed(cp) -> bool:
  # Ordinary LONG on an ESCC car. An interceptor that only starts relaying after fingerprinting would lose its radar to the disable.
  return bool(cp.carFingerprint in ESCC_CARS and cp.openpilotLongitudinalControl and not enabled(cp))


def relaying(frames) -> bool:
  return any(addr == ESCC_ADDR and src == 0 for addr, _, src in frames)


class Fca11Admission:
  """Passes on only the radar's intact FCA11 frames.

  A corrupt, repeated or stale frame would otherwise refresh stock AEB and could release the braking clamp.
  Without intact frames, FCA11 times out and invalidates CAN.
  """
  def __init__(self, bus=0):
    from opendbc.car.hyundai.hyundaican import hyundai_checksum  # hyundaican imports this module
    self.checksum = hyundai_checksum
    self.bus = bus
    self.alive = None
    self.last_seen_ns = None

  def intact(self, dat, now_ns) -> bool:
    if len(dat) != FCA11_LEN or self.checksum(dat[:7]) != dat[7]:
      return False
    alive = (dat[4] >> 3) & 0xF  # CR_FCA_Alive
    if alive >= FCA11_ALIVE_MOD:
      return False
    advanced = self.alive is None or 0 < (alive - self.alive) % FCA11_ALIVE_MOD <= FCA11_MAX_ALIVE_STEP
    # A rejected counter must not move the reference for the next frame. Re-seed only
    # after an actual gap in the 50 Hz stream, never on a continuous stale sequence.
    gap = self.last_seen_ns is not None and now_ns - self.last_seen_ns > FCA11_MAX_ALIVE_STEP * 20_000_000
    self.last_seen_ns = now_ns
    if advanced or gap:
      self.alive = alive
    return advanced

  def filter(self, can_packets):
    return [(t, [f for f in frames if f[0] != FCA11_ADDR or f[2] != self.bus or self.intact(f[1], t)]) for t, frames in can_packets]
