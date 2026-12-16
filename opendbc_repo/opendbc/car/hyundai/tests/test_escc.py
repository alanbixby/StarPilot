from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.car import Bus, gen_empty_fingerprint, structs
from opendbc.car.can_definitions import CanData
from opendbc.car.hyundai import escc
from opendbc.car.hyundai.hyundaican import hyundai_checksum
from opendbc.car.hyundai.classic_long_aol import AOL_EXPERIENCE, LONG_AOL_WORDS, aol_word, independent_buttons_qualified, qualified
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.ordinary_classic_startup import CARS
from opendbc.car.hyundai.values import CAR, DBC, HyundaiFlags, HyundaiSafetyFlags
from opendbc.safety.tests.libsafety import libsafety_py

SONATA_HYBRID = CAR.HYUNDAI_SONATA_HYBRID
STOCK_RADAR_FRAMES = {0x38D, 0x483, 0x4A2, 0x7D0}  # FCA11, FCA12, FRT_RADAR11, radar UDS
SCC_FRAMES = {0x420, 0x421, 0x50A, 0x389}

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


def test_sonata_hybrid_profile():
  cp = params()
  assert cp.safetyConfigs[0].safetyParam == HyundaiSafetyFlags.LONG | HyundaiSafetyFlags.HYBRID_GAS | HyundaiSafetyFlags.ESCC
  assert escc.enabled(cp)
  assert cp.radarUnavailable
  assert not CarInterface.startup_required(cp)
  assert CarInterface.startup_owner(cp, SimpleNamespace(), requested=True) is None

  ordinary = params(escc_dlc=None)
  assert ordinary.safetyConfigs[0].safetyParam == HyundaiSafetyFlags.LONG | HyundaiSafetyFlags.HYBRID_GAS
  assert not escc.enabled(ordinary)
  assert ordinary.radarUnavailable
  assert CarInterface.startup_required(ordinary)


def test_interceptor_on_another_bus_is_ignored():
  assert not escc.detected({2: {escc.ESCC_ADDR: 8}})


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

  # Match sunnypilot/opendbc bce48b33 on the wire. The radar owns the actual braking request.
  parser = CANParser(DBC[SONATA_HYBRID][Bus.pt], [("SCC12", 50)], 0)
  for frame in sent:
    if frame[0] == 0x421:
      parser.update([(1, [frame])])
      msg = parser.vl["SCC12"]
      assert msg["AEB_Status"] == 2
      assert all(msg[key] == 0 for key in ("AEB_CmdAct", "CF_VSM_Warn", "CF_VSM_DecCmdAct", "CR_VSM_DecCmd"))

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
  assert all(admission.intact(dat, n * 20 * MS) for n, dat in enumerate(FCA11_RADAR))  # across the counter's wrap from 14 to 0
  assert all(admission.intact(fca11(n)[1], (n + 2) * 20 * MS) for n in range(2, 40))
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
  assert not admission.intact(frame, 0)  # not even as the first frame
  assert admission.intact(fca11(6)[1], 0)
  assert not admission.intact(frame, 0)
  assert not admission.intact(fca11(1)[1], 20 * MS)  # the rejected frame never set the sequence


def test_radar_fca11_resyncs_after_a_long_gap():
  admission = escc.Fca11Admission()
  assert admission.intact(fca11(0)[1], 0 * MS) and admission.intact(fca11(1)[1], 20 * MS)
  assert not admission.intact(fca11(8)[1], 160 * MS)  # six frames missed: the sequence restarts here
  assert admission.intact(fca11(9)[1], 180 * MS)


@pytest.mark.parametrize('braking', [True, False], ids=['stale_pair_releases_clamp', 'stale_frame_hides_braking'])
def test_stale_counter(braking):
  ci = CarInterface(params())
  ci.update([])
  normal = normal_frames(ci)
  frames = [fca11(n, FCA_CmdAct=int(n == 10 and braking)) for n in range(11)]
  frames += [frames[8], frames[9]] if braking else [frames[7], fca11(11, FCA_CmdAct=1)]
  for n, frame in enumerate(frames):
    t = 1_000_000_000 + n * 20 * MS
    state = ci.update([(t, [*normal, frame])])
    assert state.canValid
    if n == 10:
      assert state.stockAeb == braking
  assert (state.stockAeb, requested_accel(ci, t)) == (True, 0.0)


def test_continuous_stale_pairs_cannot_resync():
  ci = CarInterface(params())
  ci.update([])
  normal = normal_frames(ci)
  for n, counter in enumerate([*range(11), *([8, 9] * 10)]):
    t = 1_000_000_000 + n * 20 * MS
    state = ci.update([(t, [*normal, fca11(counter, FCA_CmdAct=int(counter == 10))])])
  assert not state.canValid and state.stockAeb
  assert requested_accel(ci, t) == 0.0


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
  cs = ci.update([(t + 20 * MS, [*normal, (escc.ESCC_ADDR, bytes(8), 0)])])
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
    cs = ci.update([(1_000_000_000 + n * 20 * MS, [*normal, fca11(n), (escc.ESCC_ADDR, bytes(8), 0)])])
  assert cs.canValid


@pytest.mark.parametrize('phase', ['initial drain', 'session reply', 'command drain', 'after command'])
def test_diagnostic_window(phase):
  owner, ci = startup(params(escc_dlc=None))
  t = owner.floor_ns + 10 * MS
  assert ci.update([(t, normal_frames(ci, skip=()))]).canValid and owner.sources_current(ci, t)
  sent = []
  observed = []

  def recv(wait_for_one=False):
    if wait_for_one:
      stage = 'session reply' if len(sent) == 1 else 'after command'
    else:
      stage = 'initial drain' if not sent else 'command drain'
    frames = []
    if phase == stage and not observed:
      frames.append(CanData(escc.ESCC_ADDR, bytes(8), 0))
      observed.append(stage)
    if wait_for_one:
      request = sent[-1].dat
      response = bytes([2, request[1] + 0x40, request[2] & 0x7f]) + bytes(5)
      frames.append(CanData(0x7d8, response, 0))
    return [frames]

  owner.callbacks = (recv, sent.extend)
  owner.keeper_factory = Mock()
  try:
    with pytest.raises(RuntimeError):
      owner.commit_pending(ci, sources_current=owner.sources_current(ci, t), control_current=True)
    assert observed == [phase]
    assert owner.disable_attempted == (phase == 'after command')
    assert not owner.session_attempted or owner.restored
    owner.keeper_factory.assert_not_called()
  finally:
    owner.close()


def test_aol_words_and_independent_buttons():
  cp = params(lda=True)
  assert qualified(cp)
  assert aol_word(cp) == 0xC86
  assert aol_word(cp) in LONG_AOL_WORDS  # AOL runtime admission
  cp.safetyConfigs[0].safetyParam = aol_word(cp)
  cp.alternativeExperience = AOL_EXPERIENCE
  assert qualified(cp, marked_only=True)
  assert independent_buttons_qualified(cp)
