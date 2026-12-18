"""NISAR L1 RSLC (radar-coordinate SLC) search + download via ASF.

RSLC is the rawest InSAR input -- the L1 radar SLC (both frequency A and B).
GMTSAR's NISAR path (pre_proc_nsr / p2p_processing_nsr, SAT=NSR_A) turns it into
interferograms. Search/grouping/download come from ASF_Base_Downloader; no orbit
download (NISAR carries its own state vectors). Filters mirror the ASF website's
NISAR facets (flight direction, main/side-band polarization, range bandwidth,
frame coverage, path/frame).
"""
from insarhub.config import NISAR_RSLC_Config
from .asf_base import ASF_Base_Downloader


class NISAR_RSLC(ASF_Base_Downloader):
    name = "NISAR_RSLC"
    description = "NISAR L1 RSLC (radar SLC) search and download via ASF."
    default_config = NISAR_RSLC_Config
    product_label = "RSLCs"
    # GUI paste-box placeholder (see ASF_Base_Downloader.granule_example).
    # Real ASF granule over Parowan (track 157, frame 69), confirmed with
    # asf.granule_search.
    granule_example = ("NISAR_L1_PR_RSLC_037_157_D_069_4005_DHDH_A_"
                       "20261210T022249_20261210T022324_P05036_N_F_J_001")

    # ASFProduct.stack() needs a baseline-stack reference that NISAR
    # granules do not carry -- it raises "'NoneType' object is not
    # iterable" from inside asf_search -- so no perpendicular baseline
    # can be derived. select_pairs() warns on this rather than producing
    # a pair graph that looks Sentinel-1-like but has no bperp behind it.
    has_perpendicular_baseline = False

    # Hidden from the GUI's downloader list: this product can be searched
    # and downloaded, but no processor consumes it yet, so offering it in
    # the UI leads the user to a dead end after the download completes.
    # Still fully available from the Python API and the CLI
    # (`insarhub downloader -N NISAR_RSLC ...`). Remove this flag once a
    # processor supports it.
    gui_hidden = True

    search_filter_schema = [
        {"name": "flightDirection", "label": "Flight Direction", "kind": "select",
         "group": "Additional Filters", "choices": ["ASCENDING", "DESCENDING"]},
        {"name": "mainBandPolarization", "label": "Polarization (main band)",
         "kind": "select", "group": "Additional Filters",
         "choices": ["HH+HV", "HH+VV", "HH+HV+VH+VV", "VV", "VV+VH", "RH+RV", "LH+LV"]},
        {"name": "sideBandPolarization", "label": "Polarization (side band)",
         "kind": "select", "group": "Additional Filters",
         "choices": ["HH+HV", "HH+VV", "HH+HV+VH+VV", "VV", "VV+VH", "RH+RV", "LH+LV"]},
        {"name": "rangeBandwidth", "label": "Range Bandwidth (MHz)",
         "kind": "select", "group": "Additional Filters",
         "choices": ["80+5", "40+5", "20+5", "5"]},
        {"name": "frameCoverage", "label": "Frame Coverage", "kind": "select",
         "group": "Additional Filters", "choices": ["FULL", "PARTIAL"]},
        {"name": "relativeOrbit", "label": "Path", "kind": "range",
         "group": "Path and Frame Filters"},
        {"name": "frame", "label": "Frame", "kind": "range",
         "group": "Path and Frame Filters"},
    ]
