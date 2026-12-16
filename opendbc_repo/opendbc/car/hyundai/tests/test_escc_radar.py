import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.car import Bus, gen_empty_fingerprint
from opendbc.car.hyundai import escc
from opendbc.car.hyundai.escc_radar import EsccLead
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.radar_interface import RadarInterface
from opendbc.car.hyundai.values import CAR, DBC

SONATA_HYBRID = CAR.HYUNDAI_SONATA_HYBRID
MS = 1_000_000
# SCC11 from the stock radar in the public 2021 Sonata Hybrid CI route (7120aa90bbc3add7|2021-08-02--07-12-31).
SCC11_TARGET = bytes.fromhex("401491cdc0406a01")  # ObjValid 1, ACC_ObjStatus 2, 9.6 m, 0.0 m/s, 0.5 m
SCC11_NO_TARGET = bytes.fromhex("501490c8fc4f6a01")  # ObjValid 0, ACC_ObjStatus 2, at the 204.6 m no-target distance


def params(*, raw=False, interceptor=True):
  fingerprint = gen_empty_fingerprint()
  fingerprint[0][0x38D] = 8
  if interceptor:
    fingerprint[0][escc.ESCC_ADDR] = 8
  if raw:
    fingerprint[1].update(dict.fromkeys(range(0x500, 0x520), 8))
  return CarInterface.get_params(SONATA_HYBRID, fingerprint, [], True, False, False)


def interceptor_frame(scc11, aeb=None):
  """0x2AB as the ESCC interceptor builds it from a radar SCC11 (escc-h7 escc_rx_hook and send_escc_msg)."""
  aeb = aeb or {}
  dat = bytearray(8)
  dat[0] = (aeb.get("fca_cmd_act", 0) | aeb.get("warn_fca11", 0) << 1 | aeb.get("aeb_cmd_act", 0) << 3 |
            aeb.get("warn_scc12", 0) << 4 | aeb.get("deccmdact_scc12", 0) << 6 | aeb.get("deccmdact_fca11", 0) << 7)
  dat[1] = aeb.get("deccmd_scc12", 0)
  dat[2] = (scc11[2] & 0x1) | ((scc11[2] >> 6) & 0x3) << 1
  dat[3] = scc11[3]
  dat[4] = (scc11[4] & 0x1) | ((scc11[4] >> 1) & 0x7F) << 1
  dat[5] = (scc11[5] & 0xF) | ((scc11[5] >> 4) & 0xF) << 4
  dat[6] = scc11[6]
  dat[7] = aeb.get("deccmd_fca11", 0)
  return bytes(dat)


def test_interceptor_frame_layout():
  assert interceptor_frame(SCC11_TARGET).hex() == "000005cdc0406a00"
  assert interceptor_frame(SCC11_NO_TARGET).hex() == "000004c8fc4f6a00"

  aeb = {"fca_cmd_act": 1, "warn_fca11": 2, "aeb_cmd_act": 1, "warn_scc12": 3, "deccmdact_scc12": 1, "deccmdact_fca11": 1,
         "deccmd_scc12": 150, "deccmd_fca11": 200}
  parser = CANParser(DBC[SONATA_HYBRID][Bus.pt], [("ESCC", 50)], 0)
  parser.update([(1, [(escc.ESCC_ADDR, interceptor_frame(SCC11_TARGET, aeb), 0)])])
  msg = parser.vl["ESCC"]
  assert (msg["FCA_CmdAct"], msg["CF_VSM_Warn_FCA11"], msg["AEB_CmdAct"], msg["CF_VSM_Warn_SCC12"]) == (1, 2, 1, 3)
  assert (msg["CF_VSM_DecCmdAct_SCC12"], msg["CF_VSM_DecCmdAct_FCA11"]) == (1, 1)
  assert msg["CR_VSM_DecCmd_SCC12"] == pytest.approx(1.5) and msg["CR_VSM_DecCmd_FCA11"] == pytest.approx(2.0)
  assert (msg["ObjValid"], msg["ACC_ObjStatus"]) == (1, 2)
  assert msg["ACC_ObjDist"] == pytest.approx(9.6) and msg["ACC_ObjRelSpd"] == pytest.approx(0.0)
  assert msg["ACC_ObjLatPos"] == pytest.approx(0.5)


def radar_update(ri, t, scc11):
  return ri.update([(t, [(escc.ESCC_ADDR, interceptor_frame(scc11), 0)])])


def scc11(dist, rel_speed, obj_valid=1, status=2):
  packer = CANPacker(DBC[SONATA_HYBRID][Bus.pt])
  values = {"ObjValid": obj_valid, "ACC_ObjStatus": status, "ACC_ObjDist": dist, "ACC_ObjRelSpd": rel_speed, "ACC_ObjLatPos": 0.5}
  return bytes(packer.make_can_msg("SCC11", 0, values)[1])


def test_radar_reports_the_stock_acc_target():
  ri = RadarInterface(params())
  assert ri.update([(1, [(0x420, SCC11_TARGET, 0)])]) is None  # nothing until the interceptor frame

  ret = radar_update(ri, 2, SCC11_TARGET)
  assert not ret.errors.canError
  assert len(ret.points) == 1
  point = ret.points[0]
  assert point.dRel == pytest.approx(9.6) and point.vRel == pytest.approx(0.0) and point.yRel == 0.0

  assert len(radar_update(ri, 3, SCC11_NO_TARGET).points) == 0
  assert len(radar_update(ri, 4, scc11(30.0, -2.0, status=0)).points) == 0
  assert len(radar_update(ri, 5, scc11(30.0, -2.0, obj_valid=0)).points) == 0
  assert len(radar_update(ri, 6, scc11(204.6, 0.0)).points) == 0


def test_radar_rejects_a_malformed_frame():
  ri = RadarInterface(params())
  t = 1_000_000_000
  assert len(radar_update(ri, t, scc11(30.0, -1.0)).points) == 1
  # The frame carries no checksum: a truncated one would otherwise decode as a close, fast target.
  ret = ri.update([(t + 20_000_000, [(escc.ESCC_ADDR, interceptor_frame(scc11(10.0, -1.0))[:6], 0)])])
  assert ret.errors.canError and len(ret.points) == 0
  held = radar_update(ri, t + 40_000_000, scc11(30.0, -1.0))
  assert held.errors.canError and len(held.points) == 0
  recovered = radar_update(ri, t + 20_000_000 + EsccLead.MALFORMED_HOLD_NS, scc11(30.0, -1.0))
  assert not recovered.errors.canError and len(recovered.points) == 1


@pytest.mark.parametrize('phase', range(5))
def test_malformed_frame_reaches_radards_poll(phase):
  # card publishes every radar update, and radard reads only the latest one, at the model's 20 Hz.
  ri = RadarInterface(params())
  latest, faults_seen = None, 0
  for n in range(100):  # 1 s at 100 Hz, with the interceptor frame at 50 Hz
    frames = []
    if n % 2 == 0:
      frame = interceptor_frame(scc11(30.0, -1.0))
      frames.append((escc.ESCC_ADDR, frame[:7] if n == 20 else frame, 0))
    ret = ri.update([(1_000_000_000 + n * 10_000_000, frames)])
    latest = ret if ret is not None else latest
    if n % 5 == phase:
      faults_seen += latest.errors.canError
  assert faults_seen > 0


def test_radar_reports_an_interceptor_timeout():
  ri = RadarInterface(params())
  first = radar_update(ri, 1_000_000_000, scc11(30.0, -1.0)).points[0].trackId
  # 600 ms without the interceptor frame while other traffic continues
  results = [ri.update([(1_000_000_000 + n * 10_000_000, [(0x420, SCC11_TARGET, 0)])]) for n in range(1, 61)]
  assert all(ret is None for ret in results[:20])  # the 50 Hz frame's normal 200 ms timeout
  faults = [ret for ret in results if ret is not None]
  assert faults and results[30] is not None
  assert all(ret.errors.canError and len(ret.points) == 0 for ret in faults)

  recovered = radar_update(ri, 1_610_000_000, scc11(30.0, -1.0))
  assert not recovered.errors.canError
  assert recovered.points[0].trackId != first


def test_radar_reports_a_missing_interceptor_frame():
  # The fingerprint saw the interceptor, but its frame never reaches the radar interface.
  ri = RadarInterface(params())
  t = 1_000_000_000
  results = [ri.update([(t + n * 10 * MS, [(0x420, SCC11_TARGET, 0)])]) for n in range(150)]
  assert all(ret is None for ret in results[:101])  # within a second, the deadline
  assert all(ret.errors.canError and len(ret.points) == 0 for ret in results[101:])
  assert len(radar_update(ri, t + 1_500 * MS, scc11(30.0, -1.0)).points) == 1


@pytest.mark.parametrize('sequence', ['separate batches', 'healthy before', 'same batch'])
def test_radar_never_goes_quiet_after_a_malformed_frame(sequence):
  # A malformed frame, one valid frame, and then no interceptor frames while other traffic continues.
  ri = RadarInterface(params())
  t = 1_000_000_000
  valid = (escc.ESCC_ADDR, interceptor_frame(scc11(30.0, -1.0)), 0)
  malformed = (escc.ESCC_ADDR, valid[1][:7], 0)
  if sequence == 'healthy before':
    for n in range(20):  # 200 ms at 100 Hz, with the interceptor frame at 50 Hz
      ret = ri.update([(t - 200 * MS + n * 10 * MS, [valid] if n % 2 == 0 else [(0x420, SCC11_TARGET, 0)])])
      assert ret is None or not ret.errors.canError
  if sequence == 'same batch':
    assert ri.update([(t, [malformed, valid])]).errors.canError
  else:
    assert ri.update([(t, [malformed])]).errors.canError
    assert ri.update([(t + 20 * MS, [valid])]).errors.canError
  results = [ri.update([(t + n * 10 * MS, [(0x420, SCC11_TARGET, 0)])]) for n in range(3, 99)]
  assert all(ret is not None and ret.errors.canError for ret in results)


def test_radar_target_identity():
  ri = RadarInterface(params())
  first = radar_update(ri, 1, scc11(40.0, -1.0)).points[0].trackId
  assert radar_update(ri, 2, scc11(39.0, -1.0)).points[0].trackId == first  # same target closing
  switched = radar_update(ri, 3, scc11(20.0, -1.0)).points[0].trackId  # a cut-in replaces the target
  assert switched != first
  assert len(radar_update(ri, 4, scc11(20.0, -1.0, obj_valid=0)).points) == 0
  reacquired = radar_update(ri, 5, scc11(20.0, -1.0)).points[0].trackId
  assert reacquired not in (first, switched)
  # A target at the same range but a different speed is a different target.
  assert radar_update(ri, 6, scc11(20.0, -4.0)).points[0].trackId not in (first, switched, reacquired)


def test_escc_preserves_raw_radar_tracks():
  cp = params(raw=True)
  assert escc.enabled(cp) and not cp.radarUnavailable
  ri = RadarInterface(cp)
  packer = CANPacker(DBC[SONATA_HYBRID][Bus.radar])
  raw = [packer.make_can_msg(f"RADAR_TRACK_{addr:x}", 1, {"STATE": 3, "LONG_DIST": 10 + addr - 0x500} if addr < 0x502 else {})
         for addr in range(0x500, 0x520)]
  ret = ri.update([(1_000_000_000, [*raw, (escc.ESCC_ADDR, interceptor_frame(SCC11_NO_TARGET), 0)])])
  assert not ret.errors.canError
  assert [point.dRel for point in ret.points] == pytest.approx([10., 11.])
  assert radar_update(ri, 1_020_000_000, SCC11_TARGET) is None


def test_escc_fallback_requires_an_interceptor():
  assert RadarInterface(params(interceptor=False)).escc_lead is None
  cp = params()
  assert cp.radarUnavailable  # No raw tracks for adjacent lanes.
  assert RadarInterface(cp).escc_lead is not None


@pytest.mark.parametrize('warm', [False, True])
def test_stale_target_cannot_clear_a_radar_fault(warm):
  ri = RadarInterface(params())
  t = 1_000_000_000
  other = (0x420, SCC11_TARGET, 0)
  for i in range(150):
    if warm:
      ret = radar_update(ri, t + i * 10 * MS, SCC11_TARGET)
    else:
      ret = ri.update([(t + i * 10 * MS, [other])])
  assert ret.errors.canError != warm
  target = (escc.ESCC_ADDR, interceptor_frame(scc11(30., -1.)), 0)
  ret = ri.update([(t + 1500 * MS, [target]), (t + 1950 * MS, [other])])
  assert ret.errors.canError and not ret.points
  recovered = radar_update(ri, t + 1960 * MS, SCC11_TARGET)
  assert not recovered.errors.canError and len(recovered.points) == 1
