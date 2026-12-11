"""Enhanced SCC (ESCC) interceptor on classic-CAN radar-SCC cars.

The interceptor sits between the front radar and the vehicle CAN. While the host
transmits SCC11-SCC14 it blocks the radar's copies, so the radar stays online and
its FCA11/FCA12 (stock FCW/AEB) keep reaching the vehicle. Each radar SCC11 is
relayed to the host as ESCC (0x2AB). Wire protocol: sunnypilot/opendbc b4503632
(DevTekVE).

The host therefore never disables the radar or replaces its FCA11, FCA12 or
FRT_RADAR11, and the radar's SCC11-SCC14 never reach the host.
"""
from opendbc.can import CANParser
from opendbc.car import Bus, structs
from opendbc.car.hyundai.values import CAR, DBC, HyundaiFlags, HyundaiSafetyFlags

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
  return fingerprint.get(0, {}).get(ESCC_ADDR) == ESCC_LEN and fingerprint.get(0, {}).get(FCA11_ADDR) == 8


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


def relaying(can_packets) -> bool:
  return any(addr == ESCC_ADDR and src == 0 for _, frames in can_packets for addr, _, src in frames)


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

  def intact(self, dat) -> bool:
    if len(dat) != FCA11_LEN or self.checksum(dat[:7]) != dat[7]:
      return False
    alive = (dat[4] >> 3) & 0xF  # CR_FCA_Alive
    if alive >= FCA11_ALIVE_MOD:
      return False
    advanced = self.alive is None or 0 < (alive - self.alive) % FCA11_ALIVE_MOD <= FCA11_MAX_ALIVE_STEP
    self.alive = alive
    return advanced

  def filter(self, can_packets):
    return [(t, [f for f in frames if f[0] != FCA11_ADDR or f[2] != self.bus or self.intact(f[1])]) for t, frames in can_packets]


class EsccLead:
  """The stock radar's ACC target as a single radar point."""
  # Larger per-frame changes mean the radar selected a different target.
  TARGET_JUMP = 3.0  # m
  TARGET_VREL_JUMP = 2.0  # m/s
  # The radar reports 204.6 m when it has no target.
  MAX_TARGET_DIST = 204.5  # m
  # radard reads the conflated radarTracks at 20 Hz, so a fault from a single frame must outlast several of its polls.
  MALFORMED_HOLD_NS = 500_000_000
  # The interceptor relays each radar SCC11 at 50 Hz, so a first frame missing for a second is not coming.
  FIRST_FRAME_DEADLINE_NS = 1_000_000_000

  def __init__(self, CP):
    self.rcp = CANParser(DBC[CP.carFingerprint][Bus.pt], [("ESCC", 50)], 0)
    self.track_id = 0
    self.point = None
    self.seen = False
    self.first_ns = None
    self.malformed_until_ns = 0

  def _fault(self) -> structs.RadarDataT:
    self.point = None
    ret = structs.RadarData()
    ret.errors.canError = True
    return ret

  def _malformed(self, addr, dat, src) -> bool:
    # The frame has no checksum, so a wrong length is the only sign of a corrupt one.
    return addr == ESCC_ADDR and src == self.rcp.bus and len(dat) != ESCC_LEN

  def update(self, can_packets) -> structs.RadarDataT | None:
    if self.first_ns is None and can_packets:
      self.first_ns = can_packets[0][0]
    if any(self._malformed(*frame) for _, frames in can_packets for frame in frames):
      self.malformed_until_ns = can_packets[-1][0] + self.MALFORMED_HOLD_NS
      # Valid frames in the same batch still count, so a later timeout is reported.
      can_packets = [(t, [frame for frame in frames if not self._malformed(*frame)]) for t, frames in can_packets]

    updated = ESCC_ADDR in self.rcp.update(can_packets)
    can_valid = self.rcp.can_valid  # read on every update, so its debounce follows the frames
    self.seen = self.seen or updated
    now_ns = can_packets[-1][0] if can_packets else None
    if now_ns is not None and now_ns < self.malformed_until_ns:
      return self._fault()
    if not updated:
      # Once the frame has been seen or is overdue, report a timeout instead of going quiet, so no target is reused.
      overdue = self.seen or (now_ns is not None and now_ns - self.first_ns > self.FIRST_FRAME_DEADLINE_NS)
      return self._fault() if overdue and not can_valid else None

    # A frame that just arrived is valid: it has no checksum or counter.
    ret = structs.RadarData()
    msg = self.rcp.vl["ESCC"]
    if msg["ObjValid"] == 0 or msg["ACC_ObjStatus"] == 0 or not 0.0 < msg["ACC_ObjDist"] < self.MAX_TARGET_DIST:
      # No target. With no target the radar can still report ACC_ObjStatus 2,
      # with ObjValid 0 at the no-target distance.
      self.point = None
    else:
      d_rel, v_rel = msg["ACC_ObjDist"], msg["ACC_ObjRelSpd"]
      if (self.point is None or abs(d_rel - self.point.dRel) > self.TARGET_JUMP or
          abs(v_rel - self.point.vRel) > self.TARGET_VREL_JUMP):
        self.point = structs.RadarData.RadarPoint()
        self.point.trackId = self.track_id
        self.track_id += 1
      self.point.dRel = d_rel
      # The radar selected this target in its own path. ACC_ObjLatPos's sign is unverified.
      self.point.yRel = 0.0
      self.point.vRel = v_rel
      ret.points = [self.point]
    return ret
