from types import SimpleNamespace
from unittest.mock import patch

import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.car import Bus, gen_empty_fingerprint, structs
from opendbc.car.hyundai import escc
from opendbc.car.hyundai.hyundaican import hyundai_checksum
from opendbc.car.hyundai.classic_long_aol import AOL_EXPERIENCE, LONG_AOL_WORDS, aol_word, independent_buttons_qualified, qualified
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.ordinary_classic_startup import CARS
from opendbc.car.hyundai.radar_interface import RadarInterface
from opendbc.car.hyundai.values import CAR, DBC, HyundaiFlags, HyundaiSafetyFlags
from opendbc.safety.tests.libsafety import libsafety_py

SONATA_HYBRID = CAR.HYUNDAI_SONATA_HYBRID
STOCK_RADAR_FRAMES = {0x38D, 0x483, 0x4A2, 0x7D0}  # FCA11, FCA12, FRT_RADAR11, radar UDS
SCC_FRAMES = {0x420, 0x421, 0x50A, 0x389}

# SCC11 from the stock radar in the public 2021 Sonata Hybrid CI route (7120aa90bbc3add7|2021-08-02--07-12-31).
SCC11_TARGET = bytes.fromhex("401491cdc0406a01")  # ObjValid 1, ACC_ObjStatus 2, 9.6 m, 0.0 m/s, 0.5 m
SCC11_NO_TARGET = bytes.fromhex("501490c8fc4f6a01")  # ObjValid 0, ACC_ObjStatus 2, at the 204.6 m no-target distance
# Consecutive FCA11 from a 2023 Sonata Hybrid's radar, CR_FCA_Alive 13, 14, 0 and 1: each frame carries its CRC8.
FCA11_RADAR = [bytes.fromhex(h) for h in ("00004900e87ffe45", "00004900f07ffe51", "00004900807ffe19", "00004900887ffe15")]
MS = 1_000_000
PACKERS = {}


def params(identity=SONATA_HYBRID, *, escc_dlc=8, fca=((0, 8),), alpha=True, lda=False):
  fingerprint = gen_empty_fingerprint()
  for bus, length in fca:
    fingerprint[bus][escc.FCA11_ADDR] = length
  if lda:
    fingerprint[0][0x391] = 8
  if escc_dlc is not None:
    fingerprint[0][escc.ESCC_ADDR] = escc_dlc
  return CarInterface.get_params(identity, fingerprint, [], alpha, False, False)


def packer(dbc_name=DBC[SONATA_HYBRID][Bus.pt]):
  return PACKERS.setdefault(dbc_name, CANPacker(dbc_name))


def fca11(n, **values):
  """The radar's FCA11, with its alive counter and checksum."""
  values = {"FCA_Status": 2, "CR_FCA_Alive": n % escc.FCA11_ALIVE_MOD, **values}
  dat = packer().make_can_msg("FCA11", 0, values)[1]
  values["CR_FCA_ChkSum"] = hyundai_checksum(dat[:7])
  return packer().make_can_msg("FCA11", 0, values)


def normal_frames(ci, skip=(escc.FCA11_ADDR,)):
  # One frame of every message the car interface has read so far. The radar's FCA11 needs its counter and checksum.
  return [packer(parser.dbc_name).make_can_msg(state.name, parser.bus, {})
          for parser in ci.can_parsers.values() for state in parser.message_states.values() if state.address not in skip]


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


def test_sonata_hybrid_profile():
  cp = params()
  assert cp.safetyConfigs[0].safetyParam == HyundaiSafetyFlags.LONG | HyundaiSafetyFlags.HYBRID_GAS | HyundaiSafetyFlags.ESCC
  assert escc.enabled(cp)
  assert not cp.radarUnavailable
  assert not CarInterface.startup_required(cp)
  assert CarInterface.startup_owner(cp, SimpleNamespace(), requested=True) is None

  ordinary = params(escc_dlc=None)
  assert ordinary.safetyConfigs[0].safetyParam == HyundaiSafetyFlags.LONG | HyundaiSafetyFlags.HYBRID_GAS
  assert not escc.enabled(ordinary)
  assert ordinary.radarUnavailable
  assert CarInterface.startup_required(ordinary)


def test_escc_cars_are_ordinary_classic_long_cars():
  assert escc.ESCC_CARS <= CARS


@pytest.mark.parametrize('identity', sorted(CARS, key=str))
def test_only_verified_cars_select_escc(identity):
  cp, ordinary = params(identity), params(identity, escc_dlc=None)
  assert escc.enabled(cp) == (identity in escc.ESCC_CARS)
  if escc.enabled(cp):
    assert cp.safetyConfigs[0].safetyParam == ordinary.safetyConfigs[0].safetyParam | HyundaiSafetyFlags.ESCC
    assert not CarInterface.startup_required(cp) and CarInterface.startup_required(ordinary)
  else:
    assert cp.safetyConfigs[0].safetyParam == ordinary.safetyConfigs[0].safetyParam
    assert cp.radarUnavailable == ordinary.radarUnavailable
  assert not escc.enabled(ordinary)


@pytest.mark.parametrize('kwargs', [
  {'escc_dlc': 7},
  {'fca': ()},  # SCC12-AEB cars would lose stock AEB with the radar's SCC12 blocked
  {'fca': ((2, 8),)},  # the radar's FCA11 must reach the car side
  {'fca': ((0, 4),)},
])
def test_partial_evidence_keeps_factory_cruise(kwargs):
  # An interceptor is present, so ordinary LONG would disable the radar behind it and its stock AEB.
  cp = params(**kwargs)
  assert not escc.enabled(cp)
  assert cp.alphaLongitudinalAvailable and not cp.openpilotLongitudinalControl and cp.pcmCruise
  assert cp.safetyConfigs[0].safetyParam == HyundaiSafetyFlags.HYBRID_GAS
  assert CarInterface.startup_owner(cp, SimpleNamespace(), requested=True) is None
  with patch('opendbc.car.hyundai.interface.disable_ecu') as disable:
    CarInterface.init(cp, list, lambda msgs: None)
  disable.assert_not_called()


@pytest.mark.parametrize('identity', sorted(CARS - escc.ESCC_CARS, key=str))
def test_partial_evidence_on_other_cars_changes_nothing(identity):
  cp, ordinary = params(identity, fca=()), params(identity, escc_dlc=None, fca=())
  assert cp.openpilotLongitudinalControl == ordinary.openpilotLongitudinalControl
  assert cp.safetyConfigs[0].safetyParam == ordinary.safetyConfigs[0].safetyParam
  assert not escc.missed(ordinary)  # nor does an interceptor that appears later


@pytest.mark.parametrize('identity,kwargs', [
  (SONATA_HYBRID, {'alpha': False}),
  (CAR.HYUNDAI_SONATA, {}),  # not verified with an interceptor
  (CAR.GENESIS_G90, {}),
  (CAR.HYUNDAI_KONA_2022, {}),  # camera SCC
  (CAR.HYUNDAI_ELANTRA, {}),  # legacy
  (CAR.HYUNDAI_BAYON_1ST_GEN_NON_SCC, {}),
  (CAR.KIA_EV6, {}),  # CAN-FD
])
def test_unsupported_configurations_keep_the_existing_profile(identity, kwargs):
  cp = params(identity, **kwargs)
  assert not escc.enabled(cp)
  config = cp.safetyConfigs[-1]
  if config.safetyModel == structs.CarParams.SafetyModel.hyundai:  # CAN-FD reuses the bit for another flag
    assert not config.safetyParam & HyundaiSafetyFlags.ESCC


def test_flag_on_ineligible_car_is_not_trusted():
  cp = params(escc_dlc=None, fca=())  # ordinary LONG without FCA11
  assert cp.openpilotLongitudinalControl
  cp.safetyConfigs[0].safetyParam |= HyundaiSafetyFlags.ESCC.value
  assert not escc.enabled(cp)
  assert not qualified(cp)


@pytest.mark.parametrize('use_escc', [True, False])
def test_radar_disable_only_without_escc(use_escc):
  cp = params(escc_dlc=8 if use_escc else None)
  with patch('opendbc.car.hyundai.interface.disable_ecu') as disable:
    CarInterface.init(cp, list, lambda msgs: None)
    CarInterface.deinit(cp, list, lambda msgs: None)
  assert disable.call_count == (0 if use_escc else 2)


def controller_frames(cp, frames=200):
  ci = CarInterface(cp)
  ci.update([])
  sent = []
  for frame in range(frames):
    cc = structs.CarControl(enabled=True, latActive=True, longActive=True)
    cc.actuators.accel = 0.5
    _, packets = ci.CC.update(cc.as_reader(), ci.CS, 10_000_000_000 + frame * 10_000_000)
    sent.extend(packets)
  return sent


def test_controller_never_replaces_stock_radar_frames():
  cp = params()
  sent = controller_frames(cp)
  addresses = {address for address, _, _ in sent}
  assert SCC_FRAMES <= addresses
  assert not addresses & STOCK_RADAR_FRAMES

  safety = libsafety_py.libsafety
  safety.set_alternative_experience(0)
  assert safety.set_safety_hooks(structs.CarParams.SafetyModel.hyundai, cp.safetyConfigs[0].safetyParam) == 0
  safety.init_tests()
  safety.set_controls_allowed(True)
  for address, data, bus in sent:
    assert safety.safety_tx_hook(libsafety_py.make_CANPacket(address, bus, data)), hex(address)

  # Without the interceptor the radar is disabled and these frames replace its own.
  assert STOCK_RADAR_FRAMES <= {address for address, _, _ in controller_frames(params(escc_dlc=None))}


def test_controller_never_accelerates_against_stock_braking():
  ci = CarInterface(params())
  for n, (values, accel) in enumerate((({}, 0.5), ({"CF_VSM_DecCmdAct": 1}, 0.0), ({"FCA_CmdAct": 1}, 0.0),
                                       ({"CR_VSM_DecCmd": 2.0}, 0.0), ({}, 0.5))):
    t = 1_000_000_000 + n * 20 * MS
    ci.update([(t, [fca11(n, **values)])])
    assert requested_accel(ci, t) == pytest.approx(accel)


def requested_accel(ci, t):
  # The acceleration that reaches SCC12 while StarPilot requests +0.5 m/s².
  scc12 = CANParser(DBC[SONATA_HYBRID][Bus.pt], [("SCC12", 50)], 0)
  cc = structs.CarControl(enabled=True, latActive=True, longActive=True)
  cc.actuators.accel = 0.5
  for frame in range(2):  # SCC12 goes out every other frame
    actuators, sent = ci.CC.update(cc.as_reader(), ci.CS, t + frame * 10 * MS)
    scc12.update([(t, [msg for msg in sent if msg[0] == 0x421])])
  assert actuators.accel == pytest.approx(scc12.vl["SCC12"]["aReqValue"])
  return actuators.accel


def test_radar_fca11_format():
  admission = escc.Fca11Admission()
  assert all(admission.intact(dat) for dat in FCA11_RADAR)  # across the counter's wrap from 14 to 0
  assert all(admission.intact(fca11(n)[1]) for n in range(2, 40))
  # Copies on other buses, a frame behind, are left alone and do not disturb the radar's counter.
  packets = [(n, [(escc.FCA11_ADDR, dat, 0)] + ([(escc.FCA11_ADDR, FCA11_RADAR[n - 1], 2)] if n else []))
             for n, dat in enumerate(FCA11_RADAR)]
  assert escc.Fca11Admission().filter(packets) == packets


@pytest.mark.parametrize('corrupt', ['checksum', 'truncated', 'repeated', 'stale', 'same batch'])
def test_corrupt_fca11_keeps_the_clamp(corrupt):
  # The radar commands braking, and a frame that is not intact then reports that braking has ended.
  ci = CarInterface(params())
  t = 1_000_000_000
  ci.update([(t, [fca11(0)])])
  braking = fca11(1, FCA_CmdAct=1)
  address, dat, bus = fca11(2)
  frames = {'checksum': [(address, dat[:7] + bytes([dat[7] ^ 1]), bus)], 'truncated': [(address, dat[:7], bus)],
            'repeated': [fca11(1)], 'stale': [fca11(0)], 'same batch': [braking, (address, dat[:7] + bytes([dat[7] ^ 1]), bus)]}[corrupt]
  if corrupt != 'same batch':
    assert ci.update([(t + 20 * MS, [braking])]).stockAeb
  cs = ci.update([(t + 40 * MS, frames)])
  assert cs.stockAeb and requested_accel(ci, t + 40 * MS) == 0.0
  # The next intact frames are admitted again.
  cs = ci.update([(t + 60 * MS, [fca11(3)])])
  cs = ci.update([(t + 80 * MS, [fca11(4)])])
  assert not cs.stockAeb and requested_accel(ci, t + 80 * MS) == pytest.approx(0.5)


def test_braking_after_missed_frames_clamps_at_once():
  # The host misses up to two frames, and the radar starts braking in the next one.
  for missed in (1, 2):
    ci = CarInterface(params())
    t = 1_000_000_000
    ci.update([(t, [fca11(0)])])
    cs = ci.update([(t + 20 * MS, [fca11(1 + missed, FCA_CmdAct=1)])])
    assert cs.stockAeb and requested_accel(ci, t + 20 * MS) == 0.0


def test_radar_fca11_counter_skips_15():
  values = {"FCA_Status": 2, "CR_FCA_Alive": 15}
  values["CR_FCA_ChkSum"] = hyundai_checksum(packer().make_can_msg("FCA11", 0, values)[1][:7])
  frame = packer().make_can_msg("FCA11", 0, values)[1]
  admission = escc.Fca11Admission()
  assert not admission.intact(frame)  # not even as the first frame
  assert admission.intact(fca11(6)[1])
  assert not admission.intact(frame)
  assert not admission.intact(fca11(1)[1])  # the rejected frame never set the sequence


def test_radar_fca11_resyncs_after_a_long_gap():
  admission = escc.Fca11Admission()
  assert admission.intact(fca11(0)[1]) and admission.intact(fca11(1)[1])
  assert not admission.intact(fca11(8)[1])  # six frames missed: the sequence restarts here
  assert admission.intact(fca11(9)[1])


def test_persistently_corrupt_fca11_invalidates_can():
  ci = CarInterface(params())
  ci.update([])
  normal = normal_frames(ci)
  t = 1_000_000_000
  for n in range(10):
    assert ci.update([(t + n * 20 * MS, [*normal, fca11(n)])]).canValid
  address, dat, bus = fca11(10)
  corrupt = (address, dat[:7] + bytes([dat[7] ^ 1]), bus)
  valid = [ci.update([(t + 180 * MS + n * 10 * MS, [*normal, corrupt])]).canValid for n in range(1, 31)]
  assert all(valid[:20])  # FCA11's 200 ms timeout
  assert not any(valid[25:])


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
  recovered = radar_update(ri, t + 20_000_000 + escc.EsccLead.MALFORMED_HOLD_NS, scc11(30.0, -1.0))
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


def test_capnp_readers_see_the_same_profile():
  # openpilot processes such as radard read capnp CarParams, so only plain fields shared with the structs are used.
  def reader(identity, param, flags=HyundaiFlags.USE_FCA):
    return SimpleNamespace(carFingerprint=str(identity), openpilotLongitudinalControl=True, flags=int(flags),
                           safetyConfigs=[SimpleNamespace(safetyParam=param)])
  assert escc.enabled(reader(SONATA_HYBRID, 0x86))
  assert not escc.enabled(reader(SONATA_HYBRID, 0x06))
  assert not escc.enabled(reader(SONATA_HYBRID, 0x86, flags=0))
  # CAN FD reuses the bit for its alternate steering message.
  assert not escc.enabled(reader(CAR.KIA_EV6, 0x80))
  # Other cars are rejected on identity alone, so partial CarParams stand-ins in other tests keep working.
  assert not escc.enabled(SimpleNamespace(carFingerprint='TOYOTA_RAV4'))


def test_carstate_reads_the_radar_fca11():
  cp = params()
  ci = CarInterface(cp)
  assert ci.CS.escc
  # Registered up front, so losing the radar's FCA11 invalidates CAN within 200 ms.
  assert ci.can_parsers[Bus.pt].message_states[0x38D].frequency == 50
  for n, (warn, dec_act, cmd_act, dec_cmd, fcw, aeb) in enumerate((
      (0, 0, 0, 0.0, False, False), (2, 0, 0, 0.0, True, False), (2, 1, 0, 0.0, False, True), (1, 0, 1, 0.0, False, True),
      (0, 1, 0, 0.0, False, True), (0, 0, 0, 2.0, False, True))):  # braking is stock AEB, warned or not
    frame = fca11(n, CF_VSM_Warn=warn, CF_VSM_DecCmdAct=dec_act, FCA_CmdAct=cmd_act, CR_VSM_DecCmd=dec_cmd)
    cs = ci.update([(1_000_000_000 + n * 20 * MS, [frame])])
    assert (cs.stockFcw, cs.stockAeb) == (fcw, aeb)


def startup(cp):
  # The deferred ordinary LONG takeover, as card runs it, up to the radar disable.
  owner = CarInterface.startup_owner(cp, (list, [].extend), requested=True)
  ci = CarInterface(owner.prepare_when_controls_ready(admission=lambda: True))
  ci.update([])
  owner.configure(ci)
  owner.seal_publication()
  return owner, ci


def test_late_interceptor_blocks_the_radar_disable():
  # No interceptor frame reached the fingerprint, so the profile is ordinary LONG and the radar is disabled before control.
  owner, ci = startup(params(escc_dlc=None))
  assert ci.CS.escc_missed
  t = owner.floor_ns
  normal = normal_frames(ci, skip=())
  assert ci.update([(t + 10 * MS, normal)]).canValid and owner.sources_current(ci, t + 10 * MS)
  # The interceptor starts relaying before the takeover.
  cs = ci.update([(t + 20 * MS, [*normal, (escc.ESCC_ADDR, interceptor_frame(SCC11_TARGET), 0)])])
  assert not cs.canValid and not owner.sources_current(ci, t + 20 * MS)
  # Held for the drive, so StarPilot cannot engage on the profile.
  assert not ci.update([(t + 1_000 * MS, normal)]).canValid
  with pytest.raises(RuntimeError):
    owner.commit_pending(ci, sources_current=False, control_current=True)
  assert not owner.disable_attempted


@pytest.mark.parametrize('kwargs', [{}, {'alpha': False}, {'escc_dlc': 7}])
def test_interceptor_frames_never_invalidate_other_profiles(kwargs):
  # ESCC itself, factory cruise with the toggle off, and factory cruise on incomplete evidence.
  ci = CarInterface(params(**kwargs))
  assert not ci.CS.escc_missed
  ci.update([])
  normal = normal_frames(ci)
  for n in range(10):
    cs = ci.update([(1_000_000_000 + n * 20 * MS, [*normal, fca11(n), (escc.ESCC_ADDR, interceptor_frame(SCC11_TARGET), 0)])])
  assert cs.canValid


def test_aol_words_and_independent_buttons():
  cp = params(lda=True)
  assert qualified(cp)
  assert aol_word(cp) == 0xC86
  assert aol_word(cp) in LONG_AOL_WORDS  # AOL runtime admission
  cp.safetyConfigs[0].safetyParam = aol_word(cp)
  cp.alternativeExperience = AOL_EXPERIENCE
  assert qualified(cp, marked_only=True)
  assert independent_buttons_qualified(cp)
