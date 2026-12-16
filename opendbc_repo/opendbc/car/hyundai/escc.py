"""Enhanced SCC (ESCC) interceptor on classic-CAN radar-SCC cars.

The interceptor sits between the front radar and the vehicle CAN. While the host
transmits SCC11-SCC14 it blocks the radar's copies, so the radar stays online and
its FCA11/FCA12 (stock FCW/AEB) keep reaching the vehicle. Each radar SCC11 is
relayed to the host as ESCC (0x2AB). Wire protocol: sunnypilot/opendbc b4503632
(DevTekVE).

The host therefore never disables the radar or replaces its FCA11, FCA12 or
FRT_RADAR11, and the radar's SCC11-SCC14 never reach the host.
"""
from opendbc.car.hyundai.values import CAR, HyundaiSafetyFlags

ESCC_ADDR = 0x2AB
# Ordinary classic radar-SCC cars verified with an interceptor. Others need their own vehicle evidence.
ESCC_CARS = frozenset({CAR.HYUNDAI_SONATA_HYBRID})


def detected(fingerprint) -> bool:
  # Classic-CAN detection in sunnypilot/opendbc bce48b33.
  return ESCC_ADDR in fingerprint.get(0, {})


def eligible(cp) -> bool:
  return cp.carFingerprint in ESCC_CARS and cp.openpilotLongitudinalControl


def enabled(cp) -> bool:
  # Reads only fields that capnp CarParams readers share with the structs, and only the identity on other cars.
  return bool(eligible(cp) and len(cp.safetyConfigs) == 1 and int(cp.safetyConfigs[0].safetyParam) & int(HyundaiSafetyFlags.ESCC))
