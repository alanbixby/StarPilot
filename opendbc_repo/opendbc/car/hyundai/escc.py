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
