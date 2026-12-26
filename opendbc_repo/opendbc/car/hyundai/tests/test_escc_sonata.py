from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.car import Bus, gen_empty_fingerprint, structs
from opendbc.car.can_definitions import CanData
from opendbc.car.hyundai import escc, hyundaican
from opendbc.car.hyundai.hyundaican import hyundai_checksum
from opendbc.car.hyundai.classic_long_aol import AOL_EXPERIENCE, LONG_AOL_WORDS, aol_word, independent_buttons_qualified, qualified
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.values import CAR, DBC, HyundaiSafetyFlags
from opendbc.safety.tests.libsafety import libsafety_py

SONATA_HYBRID = CAR.HYUNDAI_SONATA_HYBRID
STOCK_RADAR_FRAMES = {0x38D, 0x483, 0x4A2, 0x7D0}  # FCA11, FCA12, FRT_RADAR11, radar UDS
SCC_FRAMES = {0x420, 0x421, 0x50A, 0x389}

# Consecutive FCA11 from a 2023 Sonata Hybrid's radar, CR_FCA_Alive 13, 14, 0 and 1: each frame carries its CRC8.
FCA11_RADAR = [bytes.fromhex(h) for h in ("00004900e87ffe45", "00004900f07ffe51", "00004900807ffe19", "00004900887ffe15")]
MS = 1_000_000
PACKERS = {}
RELAY = (escc.ADDRESS, bytes(8), 0)


def params(identity=SONATA_HYBRID, *, escc_dlc=8, fca=((0, 8),), alpha=True, lda=False, stock_scc=None):
  fingerprint = gen_empty_fingerprint()
  for bus, length in fca:
    fingerprint[bus][escc.FCA11_ADDR] = length
  if stock_scc is not None:
    fingerprint[0].update(dict.fromkeys(SCC_FRAMES, stock_scc))
  if lda:
    fingerprint[0][0x391] = 8
  if escc_dlc is not None:
    fingerprint[0][escc.ADDRESS] = escc_dlc
  return escc.prepare(CarInterface.get_params(identity, fingerprint, [], alpha, False, False), fingerprint)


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
  assert not escc.selected(SimpleNamespace(carFingerprint="TOYOTA_RAV4"))
  cp = params()
  assert cp.safetyConfigs[0].safetyParam == HyundaiSafetyFlags.LONG | HyundaiSafetyFlags.HYBRID_GAS | HyundaiSafetyFlags.ESCC | escc.DIRECT_FCA
  assert escc.selected(cp)
  assert not CarInterface.startup_required(cp)
  assert CarInterface.startup_owner(cp, SimpleNamespace(), requested=True) is None

  ordinary = params(escc_dlc=None)
  assert ordinary.safetyConfigs[0].safetyParam == HyundaiSafetyFlags.LONG | HyundaiSafetyFlags.HYBRID_GAS
  assert not escc.selected(ordinary)
  assert ordinary.radarUnavailable
  assert CarInterface.startup_required(ordinary)
  cp.safetyConfigs = [cp.safetyConfigs[0].to_dict()] * 2
  assert not escc.selected(cp)


@pytest.mark.parametrize('kwargs', [
  {'escc_dlc': 7},
  {'stock_scc': 7},
  {'stock_scc': 8, 'fca': ()},
  {'fca': ()},  # SCC12-AEB cars would lose stock AEB with the radar's SCC12 blocked
  {'fca': ((2, 8),)},  # the radar's FCA11 must reach the car side
  {'fca': ((0, 4),)},
])
def test_partial_evidence_keeps_factory_cruise(kwargs):
  # An interceptor is present, so ordinary LONG would disable the radar behind it and its stock AEB.
  cp = params(**kwargs)
  assert not escc.selected(cp)
  assert cp.alphaLongitudinalAvailable and not cp.openpilotLongitudinalControl and cp.pcmCruise
  assert cp.safetyConfigs[0].safetyParam == HyundaiSafetyFlags.HYBRID_GAS
  assert CarInterface.startup_owner(cp, SimpleNamespace(), requested=True) is None
  with patch('opendbc.car.hyundai.interface.disable_ecu') as disable:
    CarInterface.init(cp, list, lambda msgs: None)
  disable.assert_not_called()


@pytest.mark.parametrize('use_escc', [True, False])
def test_radar_disable_only_without_escc(use_escc):
  cp = params(escc_dlc=8 if use_escc else None)
  with patch('opendbc.car.hyundai.interface.disable_ecu') as disable:
    CarInterface.init(cp, list, lambda msgs: None)
    CarInterface.deinit(cp, list, lambda msgs: None)
  assert disable.call_count == (0 if use_escc else 2)


def requested_accel(ci, t):
  # The acceleration that reaches SCC12 while StarPilot requests +0.5 m/s².
  scc12 = CANParser(DBC[SONATA_HYBRID][Bus.pt], [("SCC12", 50)], 0)
  cc = structs.CarControl(enabled=True, latActive=True, longActive=True)
  cc.actuators.accel = 0.5
  scc_frames = []
  for frame in range(2):  # SCC12 goes out every other frame
    actuators, sent = ci.CC.update(cc.as_reader(), ci.CS, t + frame * 10 * MS)
    scc_frames.extend(msg for msg in sent if msg[0] == 0x421)
  scc12.update([(t, scc_frames)])
  assert len(scc_frames) == 1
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
  ci.update([(t, [RELAY, fca11(0)])])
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
  cs = ci.update([(t + 80 * MS, [RELAY, fca11(4)])])
  assert not cs.stockAeb and requested_accel(ci, t + 80 * MS) == pytest.approx(0.5)


def test_braking_after_missed_frames_clamps_at_once():
  # The host misses up to two frames, and the radar starts braking in the next one.
  for missed in (1, 2):
    ci = CarInterface(params())
    t = 1_000_000_000
    ci.update([(t, [RELAY, fca11(0)])])
    cs = ci.update([(t + 20 * MS, [fca11(1 + missed, FCA_CmdAct=1)])])
    assert cs.stockAeb and requested_accel(ci, t + 20 * MS) == 0.0


def test_counter_rejection_and_recovery():
  admission = escc.Fca11Admission()
  invalid = fca11(0, CR_FCA_Alive=15)[1]
  assert not admission.intact(invalid, 0)
  assert admission.intact(fca11(6)[1], 0)
  assert not admission.intact(invalid, 20 * MS)
  assert not admission.intact(fca11(1)[1], 40 * MS)
  assert not admission.intact(fca11(12)[1], 160 * MS)
  assert admission.intact(fca11(13)[1], 180 * MS)


@pytest.mark.parametrize('braking,tail', [(10, [8, 9] * 10), (11, [7, 11])])
def test_stale_counter(braking, tail):
  # Old frames must neither release existing braking nor hide the next braking command.
  ci = CarInterface(params())
  ci.update([])
  normal = normal_frames(ci)
  for n, counter in enumerate([*range(11), *tail]):
    t = 1_000_000_000 + n * 20 * MS
    state = ci.update([(t, [*normal, fca11(counter, FCA_CmdAct=int(counter == braking))])])
    if n <= 12:
      assert state.canValid
    if n >= 12:
      assert state.stockAeb
      if n <= 13:
        assert requested_accel(ci, t) == 0.0
      else:
        # After the 60 ms freshness limit, send no SCC commands at all.
        _, sent = ci.CC.update(structs.CarControl(enabled=True, longActive=True).as_reader(), ci.CS, t)
        assert not SCC_FRAMES.intersection(addr for addr, _, _ in sent)
  assert state.canValid == (braking == 11)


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
  assert all(valid[:6])  # FCA11 expires after 60 ms, like ESCC.
  assert not any(valid[11:])


@pytest.mark.parametrize('dlc', [8, None])
def test_capnp_reader(dlc):
  cp = params(escc_dlc=dlc)
  with structs.CarParams.from_bytes(cp.to_bytes()) as reader:
    assert escc.selected(reader) == (dlc is not None)


def test_carstate_reads_the_radar_fca11():
  cp = params()
  ci = CarInterface(cp)
  assert ci.CS.use_escc
  # Registered up front, so losing the radar's FCA11 invalidates CAN after the 60 ms timeout and parser debounce.
  assert ci.can_parsers[Bus.pt].message_states[0x38D].frequency == 50
  for n, (warn, dec_act, cmd_act, dec_cmd, fcw, aeb) in enumerate((
      (0, 0, 0, 0.0, False, False), (2, 0, 0, 0.0, True, False), (2, 1, 0, 0.0, False, True), (1, 0, 1, 0.0, False, True),
      (0, 1, 0, 0.0, False, True), (0, 0, 0, 2.0, False, True), (0, 0, 0, 0.0, False, False))):  # braking is stock AEB, warned or not
    frame = fca11(n, CF_VSM_Warn=warn, CF_VSM_DecCmdAct=dec_act, FCA_CmdAct=cmd_act, CR_VSM_DecCmd=dec_cmd)
    cs = ci.update([(1_000_000_000 + n * 20 * MS, [RELAY, frame])])
    assert (cs.stockFcw, cs.stockAeb) == (fcw, aeb)
    assert requested_accel(ci, 1_000_000_000 + n * 20 * MS) == pytest.approx(0.0 if aeb else 0.5)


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
  cs = ci.update([(t + 20 * MS, [*normal, (escc.ADDRESS, bytes(8), 0)])])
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
    cs = ci.update([(1_000_000_000 + n * 20 * MS, [*normal, fca11(n), (escc.ADDRESS, bytes(8), 0)])])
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
      frames.append(CanData(escc.ADDRESS, bytes(8), 0))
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
  assert aol_word(cp) == 0x4C86
  assert aol_word(cp) in LONG_AOL_WORDS  # AOL runtime admission
  cp.safetyConfigs[0].safetyParam = aol_word(cp)
  cp.alternativeExperience = AOL_EXPERIENCE
  assert qualified(cp, marked_only=True)
  assert independent_buttons_qualified(cp)


def native_packet(frame):
  return libsafety_py.make_CANPacket(frame[0], frame[2], frame[1])


def test_stock_scc_overlap_is_specific_to_the_sonata_hybrid():
  assert escc.selected(params(stock_scc=8))
  assert params(CAR.HYUNDAI_SONATA, stock_scc=8).pcmCruise
  assert params(stock_scc=8, alpha=False).pcmCruise


@pytest.mark.parametrize("word,experience", [(0x4086, 0), (0x4486, 32), (0x4C86, 32)])
def test_native_interceptor_handoff(word, experience):
  cp = params(stock_scc=8)
  safety = libsafety_py.libsafety
  safety.set_alternative_experience(experience)
  try:
    # The radar's SCC is still on bus 0 at the mode switch. init_tests() would skip this transition.
    assert safety.set_safety_hooks(structs.CarParams.SafetyModel.hyundai, word) == 0
    for addr in SCC_FRAMES:
      safety.safety_rx_hook(native_packet((addr, bytes(8), 0)))
    assert not safety.get_relay_malfunction()
    assert safety.safety_rx_hook(native_packet(RELAY))
    assert safety.safety_rx_hook(native_packet(fca11(0)))
    for enabled in (False, True):
      commands = hyundaican.create_acc_commands(packer(), enabled, 0., 1., 1, structs.CarControl().hudControl, 50,
                                               False, False, True, cp, escc_msg={})
      assert {addr for addr, _, _ in commands} == {0x420, 0x421, 0x389}
      for msg in commands:
        assert safety.safety_tx_hook(native_packet(msg)) == (not enabled)
    safety.init_tests()  # Advance past the relay transition.
    safety.set_alternative_experience(experience)
    assert not safety.get_relay_malfunction()
    safety.safety_rx_hook(native_packet((0x420, bytes(8), 0)))
    assert safety.get_relay_malfunction()
    assert not safety.safety_tx_hook(native_packet(commands[0]))
  finally:
    safety.set_alternative_experience(0)
    safety.set_safety_hooks(structs.CarParams.SafetyModel.hyundai, 0)


@pytest.mark.parametrize("word,experience", [(0x4086, 0), (0x4486, 32), (0x4C86, 32)])
def test_native_stock_braking_and_freshness(word, experience):
  cp = params(lda=bool(word & 0x800))
  cp.safetyConfigs[0].safetyParam = word
  cp.alternativeExperience = experience
  assert escc.selected(cp)
  from opendbc.safety.tests.test_hyundai_classic_long_aol import ClassicLongAolFixture
  fixture = ClassicLongAolFixture()
  fixture.setUp()
  safety = fixture.safety
  try:
    fixture.reset(word, experience)
    safety.init_tests()  # Already past the relay transition.
    safety.set_alternative_experience(experience)
    safety.set_timer(fixture.now)
    cached = (escc.ADDRESS, bytes.fromhex("fd9605cdc0406ac8"), 0)
    assert safety.safety_rx_hook(native_packet(cached))
    ci = CarInterface(cp)
    state = ci.update([(1_000_000_000, [cached, fca11(0)])])
    assert not state.stockAeb
    cc = structs.CarControl(enabled=True, longActive=True)
    cc.actuators.accel = 0.5
    _, sent = ci.CC.update(cc.as_reader(), ci.CS, 1_000_000_000)
    assert SCC_FRAMES <= {addr for addr, _, _ in sent}
    assert not STOCK_RADAR_FRAMES.intersection(addr for addr, _, _ in sent)
    scc12 = next(msg for msg in sent if msg[0] == 0x421)
    assert scc12[1][0] == scc12[1][2] == 0 and scc12[1][6] == 0x20
    assert requested_accel(ci, 1_000_000_000) == 0.0  # Relay braking vetoes acceleration even with clear FCA11.
    assert not safety.safety_tx_hook(native_packet(next(msg for msg in sent if msg[0] == 0x420)))  # No direct FCA11 yet
    for n, button in enumerate([0] * 6 + [2, 0]):
      safety.set_timer(fixture.now)
      assert safety.safety_rx_hook(native_packet(cached))
      assert safety.safety_rx_hook(native_packet(fca11(n)))
      fixture.feed(word, button=button)
    if experience:
      assert fixture.request(3) == 3
    assert safety.safety_tx_hook(native_packet(scc12))
    # A correctly checksummed copy of the cached SCC12 request is still forbidden.
    parser = CANParser(DBC[SONATA_HYBRID][Bus.pt], [("ESCC", 50)], 0)
    parser.update([(1, [cached])])
    hyundaican_acc = params(CAR.HYUNDAI_SONATA)
    mirrored = hyundaican.create_acc_commands(packer(), True, 0., 1., 1, structs.CarControl().hudControl, 50, False, False, True,
                                             hyundaican_acc, escc_msg=parser.vl["ESCC"])[1]
    assert mirrored[1][2] and not safety.safety_tx_hook(native_packet(mirrored))
    for addr in STOCK_RADAR_FRAMES:
      assert not safety.safety_tx_hook(native_packet((addr, bytes(2 if addr == 0x4A2 else 8), 0)))
    positive = hyundaican.create_acc_commands(packer(), True, 0.5, 1., 1, structs.CarControl().hudControl, 50, False, False, True,
                                             cp, escc_msg={})[1]
    assert not safety.safety_tx_hook(native_packet(positive))
    assert safety.safety_rx_hook(native_packet(RELAY))
    assert safety.safety_tx_hook(native_packet(positive))
    assert safety.safety_rx_hook(native_packet(fca11(8, FCA_CmdAct=1)))
    assert not safety.safety_tx_hook(native_packet(positive))
    assert safety.safety_rx_hook(native_packet(fca11(8)))
    assert not safety.safety_tx_hook(native_packet(positive))
    assert safety.safety_rx_hook(native_packet(fca11(9)))
    assert safety.safety_tx_hook(native_packet(positive))
    safety.set_timer(fixture.now + 60_001)
    assert safety.safety_rx_hook(native_packet(RELAY))
    assert not safety.safety_tx_hook(native_packet(positive))
    assert not safety.safety_rx_hook(native_packet((escc.FCA11_ADDR, bytes(8), 0)))
    # If the interceptor resumes forwarding radar SCC after a dropout, fresh inputs cannot re-arm TX.
    safety.set_timer(fixture.now + 200_000)
    safety.safety_rx_hook(native_packet((0x421, bytes(8), 0)))
    assert safety.get_relay_malfunction()
    assert safety.safety_rx_hook(native_packet(RELAY))
    assert safety.safety_rx_hook(native_packet(fca11(10)))
    assert not safety.safety_tx_hook(native_packet(positive))
  finally:
    fixture.tearDown()
    safety.set_safety_hooks(structs.CarParams.SafetyModel.hyundai, 0)


@pytest.mark.parametrize('experience,expected', [(0, {0x4086}), (1, set()), (32, {0x4486, 0x4C86}), (34, set())])
def test_direct_fca_only_on_exact_sonata_words(experience, expected):
  safety = libsafety_py.libsafety
  safety.set_alternative_experience(experience)
  try:
    admitted = set()
    idle = native_packet(packer().make_can_msg("LKAS11", 0, {"CR_Lkas_StrToqReq": 0}))
    for word in range(0x4000, 0x10000):
      if word & 0x4080 == 0x4080:
        assert safety.set_safety_hooks(structs.CarParams.SafetyModel.hyundai, word) == 0
        if safety.safety_tx_hook(idle):
          admitted.add(word)
    assert admitted == expected
  finally:
    safety.set_alternative_experience(0)
    safety.set_safety_hooks(structs.CarParams.SafetyModel.hyundai, 0)


def test_release_denies_direct_fca_profiles(tmp_path):
  release = libsafety_py.ffi.dlopen(libsafety_py._build_libsafety(release=True, output_dir=tmp_path))
  for experience in (0, 32):
    release.set_alternative_experience(experience)
    for word in (0x4086, 0x4486, 0x4C86):
      assert release.set_safety_hooks(structs.CarParams.SafetyModel.hyundai, word) == 0
      assert release.get_rx_checks_len() == 0
      for addr in SCC_FRAMES | {0x340}:
        assert not release.safety_tx_hook(native_packet((addr, bytes(8), 0)))
