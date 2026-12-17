"""Build the local processors hermetically, for tests that drive them directly.

Every local processor looks for its backend in ``__init__`` (topsStack/ISCE2,
GMTSAR), which a tier-2 machine does not have. These factories stub exactly
those lookups -- nothing else -- so the object under test is the real class
running its real code against a ``tmp_path`` workdir.

Shared by the golden-snapshot tests and the background-runner tests; import it
as ``_processors`` (conftest.py puts test/ on sys.path).
"""

from __future__ import annotations

from pathlib import Path

# Fixed fake install locations. They appear verbatim in generated scripts, so
# they are part of the golden snapshots and must not change casually.
FAKE_TOPSSTACK = Path("/opt/isce2/share/isce2/topsStack/stackSentinel.py")
FAKE_TOPSSTACK_PYTHONPATH = Path("/opt/isce2/share/isce2")
FAKE_TOPSAPP = Path("/opt/isce2/bin/topsApp.py")
FAKE_GMTSAR_ROOT = Path("/opt/gmtsar")
FAKE_GMTSAR_ENV_BIN = Path("/opt/gmtsar-env/bin")

GMTSAR_PAIR = (
    "S1A_IW_SLC__1SDV_20230105T133227_20230105T133254_046689_0598E1_1234.SAFE",
    "S1A_OPER_AUX_POEORB_OPOD_20230125T080000_V20230104T225942_20230106T005942.EOF",
    "S1A_IW_SLC__1SDV_20230117T133226_20230117T133253_046864_059EC5_ABCD.SAFE",
    "S1A_OPER_AUX_POEORB_OPOD_20230206T080000_V20230116T225942_20230118T005942.EOF",
)


def make_isce2(workdir: Path, monkeypatch, **config):
    from insarhub.config.defaultconfig import ISCE2_S1_Config
    from insarhub.processor import isce2_base
    from insarhub.processor.isce2_s1 import ISCE2_S1

    monkeypatch.setattr(isce2_base, "_find_topsstack",
                        lambda _home: (FAKE_TOPSSTACK, FAKE_TOPSSTACK_PYTHONPATH))
    monkeypatch.setattr(isce2_base, "_check_isce2", lambda _home: FAKE_TOPSAPP)
    cfg = ISCE2_S1_Config(workdir=str(workdir), **config)
    return ISCE2_S1(pairs=[("REF", "SEC")], config=cfg)


def make_isce3(workdir: Path, **config):
    from insarhub.config.defaultconfig import ISCE3_Burst_Config
    from insarhub.processor.isce3_burst import ISCE3_Burst

    workdir.mkdir(parents=True, exist_ok=True)
    return ISCE3_Burst(pairs=[], config=ISCE3_Burst_Config(workdir=str(workdir), **config))


def make_gmtsar(workdir: Path, monkeypatch, **config):
    from insarhub.config.defaultconfig import GMTSAR_S1_Config
    from insarhub.processor import gmtsar_s1

    monkeypatch.setattr(gmtsar_s1, "_find_gmtsar_root", lambda _r: FAKE_GMTSAR_ROOT)
    monkeypatch.setattr(gmtsar_s1, "_find_gmtsar_env_bin", lambda _r: FAKE_GMTSAR_ENV_BIN)
    cfg = GMTSAR_S1_Config(workdir=str(workdir), **config)
    return gmtsar_s1.GMTSAR_S1(pairs=[GMTSAR_PAIR], config=cfg)
