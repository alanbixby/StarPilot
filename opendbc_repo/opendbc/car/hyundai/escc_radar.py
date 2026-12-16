"""Single ACC target for ESCC cars without a raw radar feed."""
from opendbc.can import CANParser
from opendbc.car import Bus, structs
from opendbc.car.hyundai.escc import ESCC_ADDR
from opendbc.car.hyundai.values import DBC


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
    self.source = self.rcp.message_states[ESCC_ADDR]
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
    return addr == ESCC_ADDR and src == self.rcp.bus and len(dat) != self.source.size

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

    # A batch can contain an old target followed by newer unrelated traffic.
    # Check the source timestamp even when the parser is still debouncing CAN validity.
    if now_ns is None or not self.source.valid(now_ns):
      return self._fault()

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
