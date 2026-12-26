import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.car import Bus, gen_empty_fingerprint
from opendbc.car.hyundai import escc
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.radar_interface import ESCC_MALFORMED_HOLD_NS, RadarInterface
from opendbc.car.hyundai.values import CAR, DBC

SONATA_HYBRID = CAR.HYUNDAI_SONATA_HYBRID
MS = 1_000_000
# SCC11 from the stock radar in the public 2021 Sonata Hybrid CI route (7120aa90bbc3add7|2021-08-02--07-12-31).
SCC11_TARGET = bytes.fromhex("401491cdc0406a01")  # ObjValid 1, ACC_ObjStatus 2, 9.6 m, 0.0 m/s, 0.5 m
SCC11_NO_TARGET = bytes.fromhex("501490c8fc4f6a01")  # ObjValid 0, ACC_ObjStatus 2, at the 204.6 m no-target distance


def params(*, car=SONATA_HYBRID, raw=False, interceptor=True):
  fingerprint = gen_empty_fingerprint()
  fingerprint[0][0x38D] = 8
  if interceptor:
    fingerprint[0][escc.ADDRESS] = 8
  if raw:
    fingerprint[1].update(dict.fromkeys(range(0x500, 0x520), 8))
  cp = CarInterface.get_params(car, fingerprint, [], True, False, False)
  return escc.prepare(cp, fingerprint)


def interceptor_frame(scc11):
  # The interceptor repacks the SCC11 validity bits and copies the four target bytes.
  flags = (scc11[2] & 1) | ((scc11[2] >> 6) << 1)
  return bytes([0, 0, flags]) + scc11[3:7] + bytes(1)


def test_interceptor_frame_layout():
  assert interceptor_frame(SCC11_TARGET).hex() == "000005cdc0406a00"
  assert interceptor_frame(SCC11_NO_TARGET).hex() == "000004c8fc4f6a00"
  parser = CANParser(DBC[SONATA_HYBRID][Bus.pt], [("ESCC", 50)], 0)
  parser.update([(1, [(escc.ADDRESS, bytes.fromhex("fd9605cdc0406ac8"), 0)])])
  msg = parser.vl["ESCC"]
  assert (msg["FCA_CmdAct"], msg["CF_VSM_Warn_FCA11"], msg["AEB_CmdAct"], msg["CF_VSM_Warn_SCC12"]) == (1, 2, 1, 3)
  assert (msg["CF_VSM_DecCmdAct_SCC12"], msg["CF_VSM_DecCmdAct_FCA11"]) == (1, 1)
  assert msg["CR_VSM_DecCmd_SCC12"] == pytest.approx(1.5) and msg["CR_VSM_DecCmd_FCA11"] == pytest.approx(2.0)
  assert (msg["ObjValid"], msg["ACC_ObjStatus"]) == (1, 2)
  assert msg["ACC_ObjDist"] == pytest.approx(9.6) and msg["ACC_ObjRelSpd"] == pytest.approx(0.0)
  assert msg["ACC_ObjLatPos"] == pytest.approx(0.5)


def radar_update(ri, t, scc11):
  return ri.update([(t, [(escc.ADDRESS, interceptor_frame(scc11), 0)])])


def scc11(dist, rel_speed, obj_valid=1, status=2):
  packer = CANPacker(DBC[SONATA_HYBRID][Bus.pt])
  values = {"ObjValid": obj_valid, "ACC_ObjStatus": status, "ACC_ObjDist": dist, "ACC_ObjRelSpd": rel_speed, "ACC_ObjLatPos": 0.5}
  return bytes(packer.make_can_msg("SCC11", 0, values)[1])


def test_radar_reports_the_stock_acc_target():
  ri = RadarInterface(params())
  assert ri.update([(1, [(0x420, SCC11_TARGET, 0)])]).errors.canError

  ret = radar_update(ri, 2, SCC11_TARGET)
  assert not ret.errors.canError
  assert len(ret.points) == 1
  point = ret.points[0]
  assert point.dRel == pytest.approx(9.6) and point.vRel == pytest.approx(0.0) and point.yRel == 0.0

  assert len(radar_update(ri, 3, SCC11_NO_TARGET).points) == 0
  assert len(radar_update(ri, 4, scc11(30.0, -2.0, status=0)).points) == 0
  assert len(radar_update(ri, 5, scc11(30.0, -2.0, obj_valid=0)).points) == 0
  assert len(radar_update(ri, 6, scc11(204.6, 0.0)).points) == 0
  assert len(radar_update(ri, 7, scc11(0.0, 0.0)).points) == 0


def test_malformed_frame_reaches_every_poll_phase():
  ri = RadarInterface(params())
  t = 1_000_000_000
  assert radar_update(ri, t, SCC11_TARGET).points
  t += 20 * MS
  bad = (escc.ADDRESS, interceptor_frame(SCC11_TARGET)[:6], 0)
  latest = ri.update([(t - 10 * MS, [bad]), (t, [(0x420, SCC11_TARGET, 0)])])
  # Every possible 20 Hz reader phase must see a fault despite new 50 Hz targets.
  for n in range(5):
    if n:
      ret = radar_update(ri, t + n * 10 * MS, SCC11_TARGET) if n % 2 == 0 else ri.update([(t + n * 10 * MS, [])])
      latest = ret if ret is not None else latest
    assert latest.errors.canError and not latest.points
  assert radar_update(ri, t + ESCC_MALFORMED_HOLD_NS - 1, SCC11_TARGET).errors.canError
  recovered = radar_update(ri, t + ESCC_MALFORMED_HOLD_NS, SCC11_TARGET)
  assert not recovered.errors.canError and recovered.points


def test_radar_reports_an_interceptor_timeout():
  ri = RadarInterface(params())
  t = 1_000_000_000
  first = radar_update(ri, t, scc11(30.0, -1.0)).points[0].trackId
  other = (0x420, SCC11_TARGET, 0)
  assert ri.update([(t + 60 * MS, [other])]) is None
  for age in (60 * MS + 1, 70 * MS, 600 * MS):
    ret = ri.update([(t + age, [other])])
    assert ret.errors.canError and not ret.points

  recovered = radar_update(ri, t + 610 * MS, scc11(30.0, -1.0))
  assert not recovered.errors.canError
  assert recovered.points[0].trackId != first


def test_radar_reports_a_missing_interceptor_frame():
  # The fingerprint saw the interceptor, but the radar interface receives only wrong-bus or unrelated traffic.
  ri = RadarInterface(params())
  t = 1_000_000_000
  for age in (0, 10 * MS, 1500 * MS):
    ret = ri.update([(t + age, [(escc.ADDRESS, interceptor_frame(SCC11_TARGET), 2), (0x420, SCC11_TARGET, 0)])])
    assert ret.errors.canError and not ret.points
  assert len(radar_update(ri, t + 1520 * MS, SCC11_TARGET).points) == 1


@pytest.mark.parametrize('sequence', ['cold', 'warm', 'separate batches', 'valid then malformed'])
def test_malformed_batch_stays_faulted_through_timeout(sequence):
  ri = RadarInterface(params())
  t = 1_000_000_000
  valid = (escc.ADDRESS, interceptor_frame(SCC11_TARGET), 0)
  if sequence == "warm":
    assert ri.update([(t - 20 * MS, [valid])]).points
    assert ri.update([(t - 10 * MS, [(0x420, SCC11_TARGET, 0)])]) is None
  bad = (escc.ADDRESS, valid[1][:7], 0)
  if sequence == "separate batches":
    assert ri.update([(t, [bad])]).errors.canError
    t += 20 * MS
    assert ri.update([(t, [valid])]).errors.canError
  else:
    frames = [valid, bad] if sequence == "valid then malformed" else [bad, valid]
    assert ri.update([(t, frames)]).errors.canError
  for n in range(1, 100):
    assert ri.update([(t + n * 10 * MS, [(0x420, SCC11_TARGET, 0)])]).errors.canError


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
  assert escc.selected(cp) and not cp.radarUnavailable
  ri = RadarInterface(cp)
  packer = CANPacker(DBC[SONATA_HYBRID][Bus.radar])
  raw = [packer.make_can_msg(f"RADAR_TRACK_{addr:x}", 1, {"STATE": 3, "LONG_DIST": 10 + addr - 0x500} if addr < 0x502 else {})
         for addr in range(0x500, 0x520)]
  ret = ri.update([(1_000_000_000, [*raw, (escc.ADDRESS, interceptor_frame(SCC11_NO_TARGET), 0)])])
  assert not ret.errors.canError
  assert [point.dRel for point in ret.points] == pytest.approx([10., 11.])
  assert radar_update(ri, 1_020_000_000, SCC11_TARGET) is None


@pytest.mark.parametrize("last_size", [None, 7])
def test_partial_raw_bank_uses_relay(last_size):
  fp = gen_empty_fingerprint()
  fp[0].update({0x38D: 8, escc.ADDRESS: 8})
  fp[1].update(dict.fromkeys(range(0x500, 0x51F), 8))
  if last_size:
    fp[1][0x51F] = last_size
  cp = escc.prepare(CarInterface.get_params(SONATA_HYBRID, fp, [], True, False, False), fp)
  assert cp.radarUnavailable
  assert len(radar_update(RadarInterface(cp), 1, SCC11_TARGET).points) == 1


def test_non_hybrid_sonata_keeps_upstream_escc_lead():
  cp = params(car=CAR.HYUNDAI_SONATA, raw=True)
  assert escc.selected(cp) and not cp.radarUnavailable
  ri = RadarInterface(cp)
  point, = radar_update(ri, 1, SCC11_TARGET).points
  assert point.yRel == pytest.approx(0.5)


def test_escc_fallback_requires_an_interceptor():
  ordinary = params(interceptor=False)
  assert not escc.selected(ordinary) and not RadarInterface(ordinary).use_escc
  cp = params()
  assert cp.radarUnavailable  # No raw tracks for adjacent lanes.
  assert escc.selected(cp) and RadarInterface(cp).use_escc


@pytest.mark.parametrize('warm', [False, True])
def test_stale_target_cannot_clear_a_radar_fault(warm):
  ri = RadarInterface(params())
  t = 1_000_000_000
  other = (0x420, SCC11_TARGET, 0)
  if warm:
    assert radar_update(ri, t, SCC11_TARGET).points
  else:
    assert ri.update([(t, [other])]).errors.canError
  target = (escc.ADDRESS, interceptor_frame(scc11(30., -1.)), 0)
  ret = ri.update([(t + 20 * MS, [target]), (t + 80 * MS + 1, [other])])
  assert ret.errors.canError and not ret.points
  recovered = radar_update(ri, t + 90 * MS, SCC11_TARGET)
  assert not recovered.errors.canError and len(recovered.points) == 1
