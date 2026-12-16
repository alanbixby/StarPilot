from types import SimpleNamespace
from unittest.mock import patch

import pytest

from opendbc.can import CANParser
from opendbc.car import Bus, gen_empty_fingerprint, structs
from opendbc.car.hyundai import escc
from opendbc.car.hyundai.classic_long_aol import AOL_EXPERIENCE, LONG_AOL_WORDS, aol_word, independent_buttons_qualified, qualified
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.ordinary_classic_startup import CARS
from opendbc.car.hyundai.values import CAR, DBC, HyundaiFlags, HyundaiSafetyFlags
from opendbc.safety.tests.libsafety import libsafety_py

SONATA_HYBRID = CAR.HYUNDAI_SONATA_HYBRID
STOCK_RADAR_FRAMES = {0x38D, 0x483, 0x4A2, 0x7D0}  # FCA11, FCA12, FRT_RADAR11, radar UDS
SCC_FRAMES = {0x420, 0x421, 0x50A, 0x389}

def params(identity=SONATA_HYBRID, *, escc_dlc=8, fca=((0, 8),), alpha=True, lda=False):
  fingerprint = gen_empty_fingerprint()
  for bus, length in fca:
    fingerprint[bus][0x38D] = length
  if lda:
    fingerprint[0][0x391] = 8
  if escc_dlc is not None:
    fingerprint[0][escc.ESCC_ADDR] = escc_dlc
  return CarInterface.get_params(identity, fingerprint, [], alpha, False, False)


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


def test_sunnypilot_classic_detection():
  assert escc.enabled(params(fca=()))
  assert escc.enabled(params(escc_dlc=7))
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


def test_capnp_readers_see_the_same_profile():
  # openpilot processes such as radard read capnp CarParams, so only plain fields shared with the structs are used.
  def reader(identity, param, flags=HyundaiFlags.USE_FCA):
    return SimpleNamespace(carFingerprint=str(identity), openpilotLongitudinalControl=True, flags=int(flags),
                           safetyConfigs=[SimpleNamespace(safetyParam=param)])
  assert escc.enabled(reader(SONATA_HYBRID, 0x86))
  assert not escc.enabled(reader(SONATA_HYBRID, 0x06))
  # CAN FD reuses the bit for its alternate steering message.
  assert not escc.enabled(reader(CAR.KIA_EV6, 0x80))
  # Other cars are rejected on identity alone, so partial CarParams stand-ins in other tests keep working.
  assert not escc.enabled(SimpleNamespace(carFingerprint='TOYOTA_RAV4'))


def test_aol_words_and_independent_buttons():
  cp = params(lda=True)
  assert qualified(cp)
  assert aol_word(cp) == 0xC86
  assert aol_word(cp) in LONG_AOL_WORDS  # AOL runtime admission
  cp.safetyConfigs[0].safetyParam = aol_word(cp)
  cp.alternativeExperience = AOL_EXPERIENCE
  assert qualified(cp, marked_only=True)
  assert independent_buttons_qualified(cp)
